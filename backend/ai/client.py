from __future__ import annotations

from typing import TYPE_CHECKING

from backend.config import settings

if TYPE_CHECKING:
    from openai import OpenAI

GROQ_BASE_URL = "https://api.groq.com/openai/v1"


def create_groq_client() -> OpenAI | None:
    if not settings.groq_api_key:
        return None
    from openai import OpenAI

    return OpenAI(api_key=settings.groq_api_key, base_url=GROQ_BASE_URL)
