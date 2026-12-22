from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from backend.browser.form_detector import detect_form_fields
from backend.browser.form_filler import fill_supported_fields
from backend.browser.resume_uploader import upload_resume


@dataclass
class SiteAdapter:
    """Override these hooks for a job portal with a known, supported form layout."""

    async def detect_fields(self, page) -> list[dict[str, Any]]:
        return await detect_form_fields(page)

    async def fill_fields(self, page, fields: list[dict[str, Any]], profile) -> dict[str, Any]:
        return await fill_supported_fields(page, fields, profile)

    async def upload_resume(self, page, profile) -> str | None:
        return await upload_resume(page, profile.resume_path)


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, SiteAdapter] = {}
        self._default = SiteAdapter()

    def register(self, domain: str, adapter: SiteAdapter) -> None:
        self._adapters[domain.lower().lstrip(".")] = adapter

    def for_url(self, url: str) -> SiteAdapter:
        hostname = (urlsplit(url).hostname or "").lower()
        for domain, adapter in self._adapters.items():
            if hostname == domain or hostname.endswith(f".{domain}"):
                return adapter
        return self._default


adapter_registry = AdapterRegistry()
