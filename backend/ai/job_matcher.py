import re
from typing import Any

from backend.profile.profile_manager import profile_facts

_WEIGHTS = {
    "mandatory_skills": 65,
    "preferred_skills": 15,
    "education": 10,
    "experience": 10,
}

_SKILL_ALIASES = {
    "amazon web services": "aws",
    "aws": "aws",
    "js": "javascript",
    "javascript": "javascript",
    "nodejs": "node.js",
    "node.js": "node.js",
    "k8s": "kubernetes",
    "kubernetes": "kubernetes",
    "postgres": "postgresql",
    "postgresql": "postgresql",
}

_DEGREE_LEVELS = (
    ("doctorate", re.compile(r"\b(?:ph\.?d\.?|doctorate|doctoral)\b", re.I)),
    ("master", re.compile(r"\b(?:master(?:'s)?|m\.?s\.?|m\.?a\.?|m\.?b\.?a\.?)\b", re.I)),
    ("bachelor", re.compile(r"\b(?:bachelor(?:'s)?|b\.?s\.?|b\.?a\.?|b\.?sc\.?|b\.?eng\.?)\b", re.I)),
    ("associate", re.compile(r"\b(?:associate(?:'s)?|a\.?s\.?|a\.?a\.?)\b", re.I)),
)

_EDUCATION_STOPWORDS = {
    "a", "an", "and", "degree", "diploma", "of", "in", "the", "or", "related",
    "field", "preferred", "required", "bachelor", "master", "associate", "doctorate",
    "equivalent", "similar", "doctoral", "phd", "ba", "bs", "bsc", "beng", "ma",
    "ms", "mba", "aa", "as",
}


def _unique_strings(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        normalized = value.strip().casefold()
        if normalized not in seen:
            seen.add(normalized)
            result.append(value.strip())
    return result


def _canonical_skill(value: str) -> str:
    normalized = re.sub(r"\s+", " ", value.casefold()).strip(" .")
    return _SKILL_ALIASES.get(normalized, normalized)


def _skill_tokens(value: str) -> list[str]:
    return re.findall(r"[a-z0-9]+(?:[+#.][a-z0-9]+)*|[a-z0-9]+[+#]+", value.casefold())


def _contains_phrase(shorter: list[str], longer: list[str]) -> bool:
    if not shorter or len(shorter) >= len(longer):
        return False
    width = len(shorter)
    return any(longer[index:index + width] == shorter for index in range(len(longer) - width + 1))


def _match_skill_group(
    requirements: list[str],
    candidate_skills: list[str],
) -> tuple[list[str], list[str], list[dict[str, str]], float | None]:
    candidate_by_key = {_canonical_skill(skill): skill for skill in candidate_skills}
    matched: list[str] = []
    missing: list[str] = []
    partial: list[dict[str, str]] = []
    credit = 0.0

    for requirement in requirements:
        key = _canonical_skill(requirement)
        if key in candidate_by_key:
            matched.append(requirement)
            credit += 1.0
            continue

        required_tokens = _skill_tokens(key)
        candidate = next(
            (
                skill for skill in candidate_skills
                if (
                    (tokens := _skill_tokens(_canonical_skill(skill)))
                    and (
                        _contains_phrase(required_tokens, tokens)
                        or _contains_phrase(tokens, required_tokens)
                    )
                )
            ),
            None,
        )
        if candidate:
            matched.append(requirement)
            partial.append({"required_skill": requirement, "candidate_skill": candidate})
            credit += 0.5
        else:
            missing.append(requirement)

    ratio = credit / len(requirements) if requirements else None
    return matched, missing, partial, ratio


def _education_level(value: str) -> str | None:
    for level, pattern in _DEGREE_LEVELS:
        if pattern.search(value):
            return level
    return None


def _education_terms(value: str) -> set[str]:
    terms = set(re.findall(r"[a-z]+", value.casefold())) - _EDUCATION_STOPWORDS
    if re.search(r"\bcs\b", value, re.I):
        terms.update({"computer", "science"})
    return terms


def _education_score(requirement: str | None, candidate: str) -> tuple[float | None, str]:
    if not requirement:
        return None, "No education requirement was stated; excluded from scoring."
    if not candidate:
        return None, "Candidate education is not listed; excluded from scoring."

    required_level = _education_level(requirement)
    candidate_level = _education_level(candidate)
    required_terms = _education_terms(requirement)
    candidate_terms = _education_terms(candidate)

    if required_level:
        if not candidate_level:
            return None, f"Profile does not state the degree level; job asks for {required_level}."
        if required_level != candidate_level:
            return 0.0, f"Mismatch: job asks for {required_level}; profile lists {candidate_level}."
    if required_terms:
        if not candidate_terms:
            return None, "Education field is not specified in the profile; excluded from scoring."
        if not required_terms.issubset(candidate_terms):
            return 0.0, "Mismatch: the listed education field does not contain the job's stated field."
    if required_level and candidate_level == required_level:
        return 1.0, f"Compatible: both job and profile indicate {required_level}."
    if required_terms and required_terms.issubset(candidate_terms):
        return 1.0, "Compatible: the profile lists the education field stated by the job."
    return None, "Education requirement could not be compared from explicit profile details."


def _required_years(requirement: str | None) -> float | None:
    if not requirement:
        return None
    match = re.search(
        r"\b(\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten)"
        r"\s*\+?\s*(?:years?|yrs?)\b",
        requirement,
        re.I,
    )
    if not match:
        return None
    amount = match.group(1).casefold()
    word_numbers = {
        "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
        "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    }
    return float(word_numbers[amount]) if amount in word_numbers else float(amount)


def _experience_score(
    requirement: str | None,
    candidate_years: float | int | None,
) -> tuple[float | None, str]:
    if not requirement:
        return None, "No experience requirement was stated; excluded from scoring."
    years = _required_years(requirement)
    if years is None:
        return None, "No explicit numeric experience threshold was stated; excluded from scoring."
    if candidate_years is None:
        return None, f"Profile does not state years of experience; job asks for {years:g}+ years."
    candidate_value = float(candidate_years)
    if candidate_value >= years:
        return 1.0, f"Compatible: profile lists {candidate_value:g} years; job asks for {years:g}+."
    return 0.0, f"Mismatch: profile lists {candidate_value:g} years; job asks for {years:g}+."


def _category(score: int | None) -> str | None:
    if score is None:
        return None
    if score >= 85:
        return "Excellent Match"
    if score >= 70:
        return "Good Match"
    if score >= 40:
        return "Partial Match"
    return "Poor Match"


def match_status(score: int | None) -> str:
    if score is not None and score < 25:
        return "NOT_MATCHED"
    if score is not None and score >= 75:
        return "MATCHED"
    return "READY_TO_APPLY"


def _project_skill_values(projects: Any) -> list[str]:
    if not isinstance(projects, list):
        return []
    values: list[str] = []
    for project in projects:
        if not isinstance(project, dict):
            continue
        for field in (
            "skills",
            "technologies",
            "tools",
            "programming_languages",
            "frameworks",
            "databases",
        ):
            project_values = project.get(field)
            if isinstance(project_values, str):
                values.append(project_values)
            elif isinstance(project_values, list):
                values.extend(value for value in project_values if isinstance(value, str))
    return values


def match_job(job: dict[str, Any], profile) -> dict[str, Any]:
    facts = profile if isinstance(profile, dict) else profile_facts(profile)
    candidate_skill_values: list[str] = []
    for key in ("skills", "programming_languages", "frameworks", "databases"):
        values = facts.get(key)
        if isinstance(values, list):
            candidate_skill_values.extend(skill for skill in values if isinstance(skill, str))
    candidate_skill_values.extend(_project_skill_values(facts.get("projects")))
    candidate_skills = _unique_strings(candidate_skill_values)
    required = _unique_strings(job.get("required_skills"))
    mandatory = _unique_strings(job.get("mandatory_skills"))
    preferred = _unique_strings(job.get("preferred_skills"))
    if not mandatory and not preferred:
        mandatory = required
    elif not mandatory and not required:
        mandatory = []

    matching, missing, partial_matches, mandatory_ratio = _match_skill_group(mandatory, candidate_skills)
    matched_preferred, missing_preferred, partial_preferred, preferred_ratio = _match_skill_group(
        preferred, candidate_skills
    )

    education_details = [
        str(value or "") for value in (facts.get("education"), facts.get("college"))
    ]
    education_details.extend(
        " ".join(str(entry.get(key) or "") for key in ("degree", "field", "institution"))
        for entry in (facts.get("education_entries") or [])
        if isinstance(entry, dict)
    )
    candidate_education = " ".join(education_details).strip()
    education_ratio, education_detail = _education_score(
        job.get("education_requirements"), candidate_education
    )
    candidate_years = facts.get("experience_years")
    experience_ratio, experience_detail = _experience_score(
        job.get("experience_requirements"), candidate_years
    )

    values = {
        "mandatory_skills": (mandatory_ratio, _WEIGHTS["mandatory_skills"]),
        "preferred_skills": (preferred_ratio, _WEIGHTS["preferred_skills"]),
        "education": (education_ratio, _WEIGHTS["education"]),
        "experience": (experience_ratio, _WEIGHTS["experience"]),
    }
    components: dict[str, dict[str, Any]] = {}
    total_points = 0.0
    scored_weight = 0
    for name, (ratio, weight) in values.items():
        if ratio is None:
            components[name] = {
                "weight": weight,
                "score_percent": None,
                "contribution_points": 0.0,
                "included": False,
            }
            continue
        contribution = ratio * weight
        total_points += contribution
        scored_weight += weight
        components[name] = {
            "weight": weight,
            "score_percent": round(ratio * 100, 1),
            "contribution_points": round(contribution, 2),
            "included": True,
        }

    score = round(total_points / scored_weight * 100) if scored_weight else None
    category = _category(score)
    details = [
        f"Mandatory skills: {len(matching) - len(partial_matches)} exact, "
        f"{len(partial_matches)} partial, {len(missing)} not listed "
        f"(weight {_WEIGHTS['mandatory_skills']}%)."
    ] if mandatory else ["No mandatory skills were explicitly identified."]
    if mandatory and not candidate_skills:
        details.append(
            "No candidate skills were saved in the profile skill fields or structured project technologies."
        )
    if preferred:
        details.append(
            f"Preferred skills: {len(matched_preferred) - len(partial_preferred)} exact, "
            f"{len(partial_preferred)} partial, {len(missing_preferred)} not listed "
            f"(weight {_WEIGHTS['preferred_skills']}%)."
        )
    else:
        details.append("No preferred skills were explicitly identified.")
    details.extend((
        f"Education: {education_detail} (weight {_WEIGHTS['education']}%).",
        f"Experience: {experience_detail} (weight {_WEIGHTS['experience']}%).",
    ))
    if scored_weight < sum(_WEIGHTS.values()) and score is not None:
        details.append("Unknown or unstated criteria were excluded and remaining weights rescaled.")
    explanation = (
        f"{score}/100 ({category}). " + " ".join(details)
        if score is not None
        else "Unscored: no comparable explicit requirements and profile details were available. "
        + " ".join(details)
    )

    return {
        "match_score": score,
        "match_category": category,
        "match_explanation": explanation,
        "score_breakdown": {
            "formula": "mandatory skills 65%, preferred skills 15%, education 10%, experience 10%; "
            "unknown components are excluded and remaining weights are rescaled",
            "scored_weight": scored_weight,
            "components": components,
        },
        "mandatory_skills": mandatory,
        "preferred_skills": preferred,
        "matching_skills": matching,
        "missing_skills": missing,
        "matched_preferred_skills": matched_preferred,
        "missing_preferred_skills": missing_preferred,
        "partial_skill_matches": partial_matches,
        "partial_preferred_matches": partial_preferred,
        "experience_compatibility": experience_detail,
        "education_compatibility": education_detail,
    }
