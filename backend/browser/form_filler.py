import re
from typing import Any


SENSITIVE_OR_UNSUPPORTED = re.compile(
    r"captcha|one.?time|otp|password|work authorization|sponsor|visa|"
    r"right to work|disability|veteran|race|ethnicity|gender|assessment|"
    r"security question|ssn|social security",
    re.IGNORECASE,
)


def _profile_value(field: dict[str, Any], profile) -> str | None:
    key = " ".join(
        str(field.get(part, ""))
        for part in ("label", "name", "id", "placeholder")
    ).casefold()
    if SENSITIVE_OR_UNSUPPORTED.search(key):
        return None
    fields = (
        (("first name", "given name"), (profile.full_name or "").split(" ", 1)[0]),
        (("last name", "family name", "surname"), (profile.full_name or "").split(" ", 1)[-1] if " " in (profile.full_name or "") else ""),
        (("full name", "your name", "candidate name"), profile.full_name),
        (("email",), profile.email),
        (("phone", "mobile", "telephone"), profile.phone),
        (("location", "city", "address"), profile.location),
        (("notice period",), profile.notice_period),
        (("expected salary", "salary expectation", "compensation expectation"), profile.expected_salary),
    )
    for fragments, value in fields:
        if value and any(fragment in key for fragment in fragments):
            return str(value)
    return None


def find_unfilled_fields(
    fields: list[dict[str, Any]],
    filled: dict[str, Any],
    resume_uploaded: bool,
) -> list[dict[str, Any]]:
    filled_names = set(filled)
    sensitive = re.compile(
        r"captcha|one.?time|otp|password|work authorization|sponsor|visa|"
        r"right to work|disability|veteran|race|ethnicity|gender|assessment|"
        r"security question|ssn|social security",
        re.I,
    )
    unsupported = []
    for field in fields:
        if field.get("disabled") or field.get("type") in {"hidden", "submit", "button"}:
            continue
        label = field.get("label") or field.get("name") or field.get("id") or f"Unlabeled field {field['index'] + 1}"
        if field.get("type") == "file" and resume_uploaded:
            continue
        if label in filled_names:
            continue
        unsupported.append({
            "label": label,
            "type": field.get("type") or field.get("tag"),
            "required": bool(field.get("required")),
            "reason": (
                "Sensitive or security-related field; complete manually."
                if sensitive.search(label)
                else "No verified profile value matched; review and complete manually."
            ),
        })
    return unsupported


async def fill_supported_fields(page, fields: list[dict[str, Any]], profile) -> dict[str, Any]:
    filled: dict[str, Any] = {}
    for field in fields:
        if field.get("disabled") or field.get("type") in {"hidden", "submit", "button", "file", "password"}:
            continue
        value = _profile_value(field, profile)
        if not value:
            continue
        locator = page.locator("input, textarea, select").nth(field["index"])
        try:
            if field.get("tag") == "select":
                matching_option = next((option for option in field.get("options", []) if value.casefold() in option.casefold()), None)
                if matching_option:
                    await locator.select_option(label=matching_option)
                    filled[field.get("label") or field.get("name") or f"field_{field['index']}"] = value
            elif field.get("type") not in {"checkbox", "radio"}:
                await locator.fill(value)
                filled[field.get("label") or field.get("name") or f"field_{field['index']}"] = value
        except Exception as exc:
            raise RuntimeError(f"Could not fill supported field at index {field['index']}.") from exc
    return filled
