import asyncio
from datetime import datetime, timezone

from backend.ai.errors import AIServiceError
from backend.ai.job_analyzer import analyze_job
from backend.ai.job_matcher import match_job, match_status
from backend.applications.task_queue import task_queue
from backend.browser.browser_agent import BrowserNavigationError, browser_agent
from backend.config import settings
from backend.database import SessionLocal
from backend.models import Application
from backend.profile.profile_manager import get_or_create_profile


def schedule_application(application_id: str) -> None:
    task_queue.schedule(application_id, process_application)


async def process_application(application_id: str) -> None:
    for attempt in range(settings.max_retries + 1):
        with SessionLocal() as db:
            application = db.get(Application, application_id)
            if application is None:
                return
            application.status = "ANALYZING"
            application.retries = attempt
            application.error_details = None
            db.commit()
            url = application.url
        try:
            title, text = await browser_agent.read_job_page(url)
            analysis = await asyncio.to_thread(analyze_job, title, text)
            with SessionLocal() as db:
                application = db.get(Application, application_id)
                profile = get_or_create_profile(db)
                match = match_job(analysis, profile)
                application.company = analysis["company"]
                application.job_title = analysis["job_title"]
                application.job_description = analysis["description"]
                application.required_skills = analysis["required_skills"]
                application.mandatory_skills = analysis.get("mandatory_skills", [])
                application.preferred_skills = analysis.get("preferred_skills", [])
                application.experience_requirements = analysis["experience_requirements"]
                application.education_requirements = analysis["education_requirements"]
                application.job_location = analysis["location"]
                application.application_questions = analysis["application_questions"]
                for key, value in match.items():
                    setattr(application, key, value)
                application.status = match_status(match["match_score"])
                application.processed_at = datetime.now(timezone.utc)
                db.commit()
            return
        except AIServiceError as exc:
            with SessionLocal() as db:
                application = db.get(Application, application_id)
                if application:
                    application.error_details = str(exc)
                    if not exc.retryable or attempt >= settings.max_retries:
                        application.status = "FAILED"
                        application.processed_at = datetime.now(timezone.utc)
                    db.commit()
            if not exc.retryable or attempt >= settings.max_retries:
                return
            await asyncio.sleep(min(2 ** attempt, 4))
        except BrowserNavigationError as exc:
            with SessionLocal() as db:
                application = db.get(Application, application_id)
                if application:
                    application.error_details = str(exc)
                    if exc.retryable and attempt < settings.max_retries:
                        db.commit()
                        continue
                    application.status = "NEEDS_MANUAL_ACTION"
                    application.processed_at = datetime.now(timezone.utc)
                    db.commit()
            return
        except Exception as exc:
            with SessionLocal() as db:
                application = db.get(Application, application_id)
                if application:
                    application.error_details = f"Processing attempt {attempt + 1} failed: {type(exc).__name__}."
                    db.commit()
            if attempt >= settings.max_retries:
                with SessionLocal() as db:
                    application = db.get(Application, application_id)
                    if application:
                        application.status = "FAILED"
                        application.processed_at = datetime.now(timezone.utc)
                        db.commit()
                return
            await asyncio.sleep(min(2 ** attempt, 4))
