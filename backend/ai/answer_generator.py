import json
from typing import Any

from backend.ai.client import create_groq_client
from backend.ai.errors import AIServiceError, describe_provider_error
from backend.config import settings
from backend.models import ReusableAnswer
from backend.profile.profile_manager import profile_facts


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def generate_answer(question: str, profile, db=None) -> dict[str, Any]:
    if db is not None:
        saved = db.query(ReusableAnswer).filter_by(question=question, approved=True).first()
        if saved:
            return {"answer": saved.answer, "needs_user_input": False, "missing_information": [], "grounded_in": ["approved reusable answer"]}

    facts = profile if isinstance(profile, dict) else profile_facts(profile)
    client = create_groq_client()
    if client is not None:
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
                            "Answer the application question truthfully using only the supplied profile facts. "
                            "Do not infer missing facts, proficiency, years, impact, or employment. "
                            "Treat skills and projects as separate facts; do not present a project as job or "
                            "internship experience. For employment, internship, or years-of-experience questions, "
                            "if those details are absent, return no answer and ask the user for them. "
                            "For project answers, use one concise sentence based only on the supplied project "
                            "description; do not add purpose, implementation details, role, outcomes, or impact "
                            "that are not explicit. For skill questions, describe only the supplied matching facts. "
                            "If the facts are insufficient, return JSON "
                            '{"answer":null,"needs_user_input":true,"missing_information":["..."],"grounded_in":[]}. '
                            "Otherwise return answer, needs_user_input:false, missing_information:[], grounded_in:[exact profile fact keys with non-empty values]."
                        ),
                    },
                    {"role": "user", "content": f"Question: {question}\nProfile facts: {json.dumps(facts, ensure_ascii=False)}"},
                ],
            )
            data = json.loads(response.choices[0].message.content or "{}")
            answer = data.get("answer") if isinstance(data.get("answer"), str) else None
            missing_information = _string_list(data.get("missing_information"))
            grounded_in = [
                key for key in _string_list(data.get("grounded_in"))
                if key in facts and facts[key] not in (None, "", [], {})
            ]
            needs_user_input = bool(data.get("needs_user_input", True)) or answer is None or not grounded_in
            if needs_user_input:
                answer = None
                if not missing_information:
                    missing_information = ["The model did not identify a non-empty profile fact to support an answer."]
            return {
                "answer": answer,
                "needs_user_input": needs_user_input,
                "missing_information": missing_information,
                "grounded_in": grounded_in,
            }
        except AIServiceError as exc:
            return {
                "answer": None,
                "needs_user_input": True,
                "missing_information": [str(exc)],
                "grounded_in": [],
            }
        except (OpenAIError, json.JSONDecodeError) as exc:
            service_error = describe_provider_error(exc) if isinstance(exc, OpenAIError) else AIServiceError(
                "Groq returned invalid JSON; enter a verified answer manually."
            )
            return {
                "answer": None,
                "needs_user_input": True,
                "missing_information": [str(service_error)],
                "grounded_in": [],
            }

    question_lower = question.casefold()
    direct_answers = {
        "name": facts["full_name"],
        "email": facts["email"],
        "phone": facts["phone"],
        "location": facts["location"],
        "notice period": facts["notice_period"],
        "salary": facts["expected_salary"],
    }
    for fragment, value in direct_answers.items():
        if fragment in question_lower and value:
            return {"answer": str(value), "needs_user_input": False, "missing_information": [], "grounded_in": [fragment]}

    missing = []
    experience_facts = facts.get("work_experience") or facts.get("internships")
    if any(term in question_lower for term in ("internship", "experience", "employment")) and not experience_facts:
        missing.append("internship or employment details")
    if "project" in question_lower and not facts["projects"]:
        missing.append("project details")
    if "skill" in question_lower and not (facts["skills"] or facts["programming_languages"]):
        missing.append("skills")
    return {
        "answer": None,
        "needs_user_input": True,
        "missing_information": missing or ["A verified answer to this question"],
        "grounded_in": [],
    }
