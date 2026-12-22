import os
import ipaddress
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")


def _int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return max(minimum, min(value, maximum))


def _localhost_host() -> str:
    requested = os.getenv("HOST", "127.0.0.1").strip()
    if requested.lower() == "localhost":
        return "127.0.0.1"
    try:
        return requested if ipaddress.ip_address(requested).is_loopback else "127.0.0.1"
    except ValueError:
        return "127.0.0.1"


class Settings:
    app_name = "Personal AI Job Agent"
    host = _localhost_host()
    port = _int_env("PORT", 8000, 1, 65535)
    max_concurrency = _int_env("MAX_CONCURRENCY", 2, 1, 8)
    max_retries = _int_env("MAX_RETRIES", 2, 0, 5)
    groq_api_key = os.getenv("GROQ_API_KEY", "").strip()
    groq_model = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
    headless = os.getenv("HEADLESS", "false").strip().lower() == "true"
    data_dir = ROOT_DIR / "data"
    resume_dir = data_dir / "resumes"
    profile_dir = data_dir / "profile"
    logs_dir = ROOT_DIR / "logs"
    screenshots_dir = ROOT_DIR / "screenshots"
    browser_profile_dir = ROOT_DIR / "browser-profile"
    database_url = f"sqlite:///{(data_dir / 'applications.db').as_posix()}"


settings = Settings()

for directory in (
    settings.data_dir,
    settings.resume_dir,
    settings.profile_dir,
    settings.logs_dir,
    settings.screenshots_dir,
):
    directory.mkdir(parents=True, exist_ok=True)
