import json
import re
from typing import Any

from backend.ai.client import create_groq_client
from backend.ai.errors import AIServiceError, describe_provider_error
from backend.config import settings


def _groq_json(prompt: str) -> dict[str, Any] | None:
    client = create_groq_client()
    if client is None:
        return None

    try:
        response = client.chat.completions.create(
            model=settings.groq_model,
            response_format={"type": "json_object"},
            messages=[
                {
                    "role": "system",
                    "content": "Extract only facts explicitly present in the supplied page. Use null for unknown strings and [] for unknown lists. Never infer or fabricate.",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0,
        )
        content = response.choices[0].message.content or "{}"
        result = json.loads(content)
    except json.JSONDecodeError as exc:
        raise AIServiceError("Groq returned invalid JSON; retry or check the configured model.") from exc
    except Exception as exc:
        from openai import OpenAIError

        if isinstance(exc, OpenAIError):
            raise describe_provider_error(exc) from exc
        raise
    return result if isinstance(result, dict) else None


def analyze_job(page_title: str, page_text: str) -> dict[str, Any]:
    prompt = (
        "Return JSON with keys company, job_title, description, required_skills, "
        "mandatory_skills, preferred_skills, experience_requirements, education_requirements, "
        "location, application_questions. required_skills should contain all explicit skills. "
        "Put skills in mandatory_skills only when the page says they are required, must-have, or equivalent. "
        "Put skills in preferred_skills only when the page says preferred, nice-to-have, bonus, or equivalent. "
        "Do not infer a skill's priority. Use [] when the page does not state skills in a category. "
        "Use strings or null for scalar fields and arrays of strings for list fields.\n"
        f"Page title: {page_title[:500]}\nPage text:\n{page_text[:18000]}"
    )
    result = _groq_json(prompt)
    if result:
        return _clean_analysis(result, page_title, page_text)

    # Local fallback is intentionally conservative: it extracts visible content without guessing.
    lines = [re.sub(r"\s+", " ", line).strip() for line in page_text.splitlines()]
    lines = [line for line in lines if line]
    title = page_title.strip() or (lines[0] if lines else None)
    desc = "\n".join(lines[:80])[:12000] or None
    questions = [
        line for line in lines
        if "?" in line and len(line) < 500
    ][:30]
    return {
        "company": None,
        "job_title": title[:300] if title else None,
        "description": desc,
        "required_skills": [],
        "mandatory_skills": [],
        "preferred_skills": [],
        "experience_requirements": None,
        "education_requirements": None,
        "location": None,
        "application_questions": questions,
    }


def _clean_analysis(data: dict[str, Any], page_title: str, page_text: str) -> dict[str, Any]:
    def text(key: str) -> str | None:
        value = data.get(key)
        return value.strip()[:12000] if isinstance(value, str) and value.strip() else None

    def strings(key: str) -> list[str]:
        value = data.get(key)
        return [item.strip()[:500] for item in value if isinstance(item, str) and item.strip()][:100] if isinstance(value, list) else []

    required_skills = strings("required_skills")
    preferred_skills = strings("preferred_skills")
    if isinstance(data.get("mandatory_skills"), list):
        mandatory_skills = strings("mandatory_skills")
    else:
        mandatory_skills = required_skills
    if not mandatory_skills and not preferred_skills:
        mandatory_skills = required_skills

    def unique(items: list[str]) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for item in items:
            normalized = item.casefold()
            if normalized not in seen:
                seen.add(normalized)
                result.append(item)
        return result

    mandatory_skills = unique(mandatory_skills)
    preferred_skills = unique(preferred_skills)
    required_skills = unique(required_skills + mandatory_skills + preferred_skills)

    return {
        "company": text("company"),
        "job_title": text("job_title") or (page_title[:300] if page_title else None),
        "description": text("description") or page_text[:12000] or None,
        "required_skills": required_skills,
        "mandatory_skills": mandatory_skills,
        "preferred_skills": preferred_skills,
        "experience_requirements": text("experience_requirements"),
        "education_requirements": text("education_requirements"),
        "location": text("location"),
        "application_questions": strings("application_questions"),
    }
