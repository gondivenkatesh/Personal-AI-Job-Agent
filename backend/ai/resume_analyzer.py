import json
import re
from typing import Any

from backend.ai.client import create_groq_client
from backend.ai.errors import AIServiceError, describe_provider_error
from backend.config import settings
from backend.profile.profile_manager import profile_facts

_FIELD_LABELS = {
    "full_name": "Candidate name",
    "email": "Email",
    "phone": "Phone",
    "education": "Education",
    "skills": "Skills",
    "work_experience": "Work experience",
    "projects": "Projects",
    "certifications": "Certifications",
}
_SKILL_SECTION_END = re.compile(
    r"^(?:education|experience|work experience|employment|projects?|certifications?|"
    r"achievements|interests|references|summary|professional summary)\b",
    re.I,
)


def _normalize_text(value: str) -> str:
    return " ".join(value.casefold().split())


def _grounded_text(value: Any, source: str, limit: int = 1000) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    result = " ".join(value.strip().split())[:limit]
    return result if _normalize_text(result) in _normalize_text(source) else None


def _grounded_list(value: Any, source: str) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        clean = _grounded_text(item, source, 300)
        if clean and clean.casefold() not in seen:
            seen.add(clean.casefold())
            result.append(clean)
    return result


def _grounded_objects(
    value: Any,
    source: str,
    string_fields: tuple[str, ...],
    list_fields: tuple[str, ...] = (),
    int_fields: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value[:50]:
        if not isinstance(item, dict):
            continue
        clean: dict[str, Any] = {}
        for field in string_fields:
            value_text = _grounded_text(item.get(field), source)
            if value_text:
                clean[field] = value_text
        for field in list_fields:
            values = _grounded_list(item.get(field), source)
            if values:
                clean[field] = values
        for field in int_fields:
            number = item.get(field)
            if isinstance(number, int) and 1900 <= number <= 2200 and str(number) in source:
                clean[field] = number
        if clean:
            result.append(clean)
    return result


def _missing_fields(fields: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    for key in ("full_name", "email", "phone"):
        if not fields.get(key):
            missing.append(_FIELD_LABELS[key])
    if not (fields.get("education") or fields.get("education_entries")):
        missing.append(_FIELD_LABELS["education"])
    if not any(fields.get(key) for key in ("skills", "programming_languages", "frameworks", "databases")):
        missing.append(_FIELD_LABELS["skills"])
    for key in ("work_experience", "projects", "certifications"):
        if not fields.get(key):
            missing.append(_FIELD_LABELS[key])
    return missing


def _empty_profile_fields() -> dict[str, Any]:
    return {
        "full_name": None,
        "email": None,
        "phone": None,
        "education": None,
        "college": None,
        "graduation_year": None,
        "education_entries": [],
        "skills": [],
        "programming_languages": [],
        "frameworks": [],
        "databases": [],
        "work_experience": [],
        "projects": [],
        "certifications": [],
    }


def _local_extract(text: str) -> dict[str, Any]:
    fields = _empty_profile_fields()
    email = re.search(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", text, re.I)
    if email:
        fields["email"] = email.group(0)

    for line in text.splitlines():
        if re.search(r"\b(?:phone|mobile|telephone|tel)\b", line, re.I):
            phone = re.search(r"\+?\d[\d\s().-]{5,}\d", line)
            if phone and 7 <= len(re.sub(r"\D", "", phone.group(0))) <= 15:
                fields["phone"] = phone.group(0).strip()
                break

    in_skills_section = False
    for line in text.splitlines():
        value = line.strip().lstrip("•*- \t")
        if not value:
            continue
        if re.match(r"^(?:technical\s+)?skills?\s*:?\s*$", value, re.I):
            in_skills_section = True
            continue
        if in_skills_section and _SKILL_SECTION_END.match(value):
            break
        if in_skills_section:
            for skill in re.split(r"[,;|]", value):
                skill = skill.strip()
                if skill and len(skill) <= 100 and skill.casefold() not in {
                    item.casefold() for item in fields["skills"]
                }:
                    fields["skills"].append(skill)
    return fields


def _groq_extract(text: str) -> dict[str, Any]:
    client = create_groq_client()
    if client is None:
        raise AIServiceError("Groq extraction was requested but GROQ_API_KEY is not configured.")
    prompt = (
        "Extract resume facts as JSON. Include keys full_name, email, phone, education, college, "
        "graduation_year, education_entries, skills, programming_languages, frameworks, databases, "
        "work_experience, projects, certifications. For education_entries use objects with degree, "
        "field, institution, graduation_year. For work_experience use title, company, start_date, "
        "end_date, description. For projects use name, description, technologies. Use null for "
        "unknown scalars and [] for unknown lists. Copy values from the resume verbatim where possible; "
        "do not infer dates, duration, proficiency, seniority, skills, titles, impact, or missing facts. "
        "Return no explanatory prose.\n\nResume text:\n" + text[:30000]
    )
    try:
        from openai import OpenAIError

        response = client.chat.completions.create(
            model=settings.groq_model,
            response_format={"type": "json_object"},
            temperature=0,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Extract only facts explicitly present in the supplied resume text. "
                        "Never invent or infer a missing fact. Return a JSON object only."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
        )
        data = json.loads(response.choices[0].message.content or "{}")
    except json.JSONDecodeError as exc:
        raise AIServiceError("Groq returned invalid resume JSON; retry or review the resume manually.") from exc
    except Exception as exc:
        from openai import OpenAIError

        if isinstance(exc, OpenAIError):
            raise describe_provider_error(exc) from exc
        raise
    if not isinstance(data, dict):
        raise AIServiceError("Groq returned an invalid resume response.")
    return data


def extract_resume_profile(text: str, *, use_ai: bool) -> dict[str, Any]:
    source = text[:30000]
    raw = _groq_extract(source) if use_ai else _local_extract(source)
    fields = _empty_profile_fields()

    for key in ("full_name", "education", "college"):
        fields[key] = _grounded_text(raw.get(key), source, 300)
    email = _grounded_text(raw.get("email"), source, 320)
    if email and re.fullmatch(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", email, re.I):
        fields["email"] = email
    phone = _grounded_text(raw.get("phone"), source, 80)
    if phone and 7 <= len(re.sub(r"\D", "", phone)) <= 15:
        fields["phone"] = phone
    fields["education_entries"] = _grounded_objects(
        raw.get("education_entries"),
        source,
        ("degree", "field", "institution"),
        int_fields=("graduation_year",),
    )
    year = raw.get("graduation_year")
    if isinstance(year, int) and 1900 <= year <= 2200 and str(year) in source:
        fields["graduation_year"] = year
    if fields["education_entries"]:
        first = fields["education_entries"][0]
        fields["education"] = fields["education"] or " ".join(
            first[key] for key in ("degree", "field") if first.get(key)
        ) or None
        fields["college"] = fields["college"] or first.get("institution")
        if fields["graduation_year"] is None:
            fields["graduation_year"] = first.get("graduation_year")

    for key in ("skills", "programming_languages", "frameworks", "databases", "certifications"):
        fields[key] = _grounded_list(raw.get(key), source)
    fields["work_experience"] = _grounded_objects(
        raw.get("work_experience"),
        source,
        ("title", "company", "start_date", "end_date", "description"),
    )
    fields["projects"] = _grounded_objects(
        raw.get("projects"),
        source,
        ("name", "description"),
        ("technologies",),
    )
    return {
        "fields": fields,
        "missing_fields": _missing_fields(fields),
        "ai_used": use_ai,
    }


def summarize_resume(profile) -> dict[str, object]:
    facts = profile_facts(profile)
    return {
        "has_resume": bool(profile.resume_path),
        "text_available": bool(profile.resume_text),
        "profile_facts": {key: value for key, value in facts.items() if value and key != "resume_text"},
    }
