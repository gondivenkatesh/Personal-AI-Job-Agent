import asyncio
import ipaddress
import re
import socket
from urllib.parse import urlsplit

from backend.browser.form_detector import detect_form_fields
from backend.browser.form_filler import find_unfilled_fields
from backend.browser.site_adapters import adapter_registry
from backend.config import settings


class BrowserNavigationError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def _is_login_gate(url: str, title: str, text: str) -> bool:
    login_paths = {"login", "log-in", "signin", "sign-in", "authenticate", "authentication"}
    path_segments = {segment.casefold() for segment in urlsplit(url).path.split("/") if segment}
    if path_segments & login_paths:
        return True

    content = f"{title}\n{text}".casefold()
    patterns = (
        r"\b(?:sign in|log in|login|sign-in|log-in)\s+to\s+(?:view|continue|access|see)\b",
        r"\b(?:please\s+)?(?:sign in|log in)\s+to\s+continue\b",
        r"\byou\s+(?:must|need to)\s+(?:sign in|log in)\b",
        r"\bauthentication required\b",
        r"\baccess denied\b",
    )
    return any(re.search(pattern, content) for pattern in patterns)


class BrowserAgent:
    def __init__(self) -> None:
        self._playwright = None
        self._context = None
        self._lock = asyncio.Lock()
        self._prepared_pages = {}

    async def _ensure_context(self):
        if self._context:
            return self._context
        async with self._lock:
            if self._context:
                return self._context
            try:
                from playwright.async_api import async_playwright

                self._playwright = await async_playwright().start()
                settings.browser_profile_dir.mkdir(parents=True, exist_ok=True)
                self._context = await self._playwright.chromium.launch_persistent_context(
                    user_data_dir=str(settings.browser_profile_dir),
                    headless=settings.headless,
                )
                await self._context.route("**/*", self._guard_request)
            except Exception as exc:
                self._playwright = None
                self._context = None
                raise RuntimeError(
                    "Could not start Chromium. Run `playwright install chromium` and try again."
                ) from exc
        return self._context

    async def _guard_request(self, route) -> None:
        request_url = route.request.url
        if urlsplit(request_url).scheme in {"http", "https"}:
            try:
                self._assert_public_http_url(request_url)
            except BrowserNavigationError:
                await route.abort()
                return
        await route.continue_()

    @staticmethod
    def _assert_public_http_url(url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise BrowserNavigationError("Only HTTP and HTTPS job URLs are supported.")
        host = parts.hostname.lower()
        if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
            raise BrowserNavigationError("Local and private network URLs are blocked.")
        try:
            addresses = [ipaddress.ip_address(host)]
        except ValueError:
            try:
                addresses = [
                    ipaddress.ip_address(result[4][0])
                    for result in socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80))
                ]
            except OSError as exc:
                raise BrowserNavigationError(
                    "The job host could not be resolved.",
                    retryable=True,
                ) from exc
        if not addresses or any(not address.is_global for address in addresses):
            raise BrowserNavigationError("Local and private network URLs are blocked.")

    async def _goto(self, page, url: str) -> None:
        self._assert_public_http_url(url)
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=35000)
            if response and response.status >= 400:
                raise BrowserNavigationError(
                    f"The job page returned HTTP {response.status}.",
                    retryable=response.status >= 500,
                )
            await page.wait_for_timeout(800)
            self._assert_public_http_url(page.url)
        except BrowserNavigationError:
            raise
        except Exception as exc:
            raise BrowserNavigationError(
                "The job page could not be opened in the browser.",
                retryable=True,
            ) from exc

    async def read_job_page(self, url: str) -> tuple[str, str]:
        context = await self._ensure_context()
        page = await context.new_page()
        try:
            await self._goto(page, url)
            title = await page.title()
            text = await page.locator("body").inner_text(timeout=12000)
            if _is_login_gate(page.url, title, text):
                raise BrowserNavigationError(
                    "This job page requires sign-in or denied access. Open it manually, then retry."
                )
            if len(text.strip()) < 50:
                raise BrowserNavigationError("The page did not expose enough readable job information.")
            return title, text
        finally:
            await page.close()

    async def prepare_application(self, url: str, profile, application_id: str) -> dict:
        context = await self._ensure_context()
        old_page = self._prepared_pages.pop(application_id, None)
        if old_page:
            await old_page.close()
        page = await context.new_page()
        try:
            await self._goto(page, url)
            adapter = adapter_registry.for_url(url)
            fields = await adapter.detect_fields(page)
            if not fields:
                raise BrowserNavigationError("No supported application form was detected.")
            entered = await adapter.fill_fields(page, fields, profile)
            uploaded = await adapter.upload_resume(page, profile)
            unsupported_fields = find_unfilled_fields(fields, entered, bool(uploaded))
            screenshot = settings.screenshots_dir / f"{application_id}.png"
            await page.screenshot(path=str(screenshot), full_page=True)
            self._prepared_pages[application_id] = page
            return {
                "entered_data": entered,
                "unsupported_fields": unsupported_fields,
                "fields": fields,
                "resume_used": uploaded,
                "screenshot_path": str(screenshot),
            }
        except Exception:
            await page.close()
            raise

    async def submit_application(self, application_id: str) -> None:
        page = self._prepared_pages.get(application_id)
        if page is None or page.is_closed():
            raise BrowserNavigationError("The reviewed form is no longer open. Prepare it again before submitting.")
        try:
            body_text = (await page.locator("body").inner_text()).casefold()
            if any(term in body_text for term in ("captcha", "enter verification code", "one-time password", "security check")):
                raise BrowserNavigationError("A CAPTCHA, OTP, or security check is present. Complete it manually; automated submission stopped.")
            buttons = page.get_by_role("button", name=re.compile(r"submit|apply|send application", re.I))
            count = await buttons.count()
            if count != 1 or not await buttons.first.is_visible() or not await buttons.first.is_enabled():
                raise BrowserNavigationError("Could not identify one unambiguous enabled final submission button.")
            await buttons.first.click()
            await page.wait_for_timeout(1200)
        finally:
            self._prepared_pages.pop(application_id, None)
            await page.close()

    async def apply_reviewed_answers(self, application_id: str, answers: list[dict]) -> dict[str, str]:
        page = self._prepared_pages.get(application_id)
        if page is None or page.is_closed():
            raise BrowserNavigationError("The reviewed form is no longer open. Prepare it again before approval.")
        fields = await detect_form_fields(page)
        entered: dict[str, str] = {}
        blocked = re.compile(
            r"captcha|one.?time|otp|password|work authorization|sponsor|visa|right to work|"
            r"disability|veteran|race|ethnicity|gender|assessment|security question|ssn",
            re.I,
        )
        for answer in answers:
            question = answer.get("question", "")
            value = answer.get("answer")
            if not isinstance(question, str) or not isinstance(value, str) or not value.strip() or blocked.search(question):
                continue
            normalized_question = " ".join(question.casefold().split())
            for field in fields:
                label = " ".join(
                    str(field.get(part, "")).casefold()
                    for part in ("label", "name", "id", "placeholder")
                ).strip()
                if (
                    len(label) < 8
                    or field.get("disabled")
                    or field.get("type") in {"hidden", "submit", "button", "file", "password", "checkbox", "radio"}
                    or blocked.search(label)
                    or not (label in normalized_question or normalized_question in label)
                ):
                    continue
                locator = page.locator("input, textarea, select").nth(field["index"])
                if field.get("tag") != "select":
                    await locator.fill(value.strip())
                    entered[field.get("label") or field.get("name") or f"field_{field['index']}"] = value.strip()
                break
        screenshot = settings.screenshots_dir / f"{application_id}.png"
        await page.screenshot(path=str(screenshot), full_page=True)
        return entered

    async def discard_prepared(self, application_id: str) -> None:
        page = self._prepared_pages.pop(application_id, None)
        if page and not page.is_closed():
            await page.close()

    async def close(self) -> None:
        self._prepared_pages.clear()
        if self._context:
            await self._context.close()
            self._context = None
        if self._playwright:
            await self._playwright.stop()
            self._playwright = None


browser_agent = BrowserAgent()
