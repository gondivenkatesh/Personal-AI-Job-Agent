import asyncio
import ipaddress
import logging
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.ai.answer_generator import generate_answer
from backend.ai.errors import AIServiceError
from backend.ai.job_matcher import match_job, match_status
from backend.ai.resume_analyzer import extract_resume_profile
from backend.applications.approval_manager import record_decision
from backend.applications.bulk_processor import process_application, schedule_application
from backend.applications.task_queue import task_queue
from backend.applications.tracker import get_application, list_applications, refresh_application_matches
from backend.browser.browser_agent import BrowserNavigationError, browser_agent
from backend.config import ROOT_DIR, settings
from backend.database import SessionLocal, get_db, init_db
from backend.models import Application, Profile, ReusableAnswer
from backend.profile.profile_manager import (
    MAX_RESUME_BYTES,
    ResumeFileError,
    discard_staged_resume,
    extract_resume_document,
    get_or_create_profile,
    profile_facts,
    save_staged_resume,
    stage_resume_file,
    update_profile,
)
from backend.schemas import (
    AnswerRequest,
    AnswerResponse,
    ApplicationRead,
    ApprovalRequest,
    BulkJobsRequest,
    BulkJobsResponse,
    ProfileRead,
    ProfileUpdate,
    ProfileUpdateRequest,
    ReusableAnswerRequest,
    ResumeParseResponse,
    ResumeSaveRequest,
)

logging.basicConfig(
    filename=settings.logs_dir / "application.log",
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("personal_job_agent")


def _normalize_url(value: str) -> str:
    value = value.strip()
    if len(value) > 2048:
        raise ValueError("URL is longer than 2048 characters.")
    parts = urlsplit(value)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise ValueError("URL must begin with http:// or https:// and include a hostname.")
    if parts.username or parts.password:
        raise ValueError("URLs containing embedded credentials are not allowed.")
    host = parts.hostname.lower()
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("Local and private network URLs are not allowed.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError("Local and private network URLs are not allowed.")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("URL contains an invalid port.") from exc
    netloc = f"{host}:{port}" if port else host
    path = parts.path or "/"
    if path != "/":
        path = path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), netloc, path, parts.query, ""))


def _profile_read(profile) -> ProfileRead:
    data = {
        key: getattr(profile, key)
        for key in ProfileUpdate.model_fields
    }
    data.update(
        resume_filename=Path(profile.resume_path).name if profile.resume_path else None,
        resume_text_available=bool(profile.resume_text),
        resume_text=profile.resume_text,
        updated_at=profile.updated_at,
    )
    return ProfileRead(**data)


def _application_or_404(db: Session, application_id: str) -> Application:
    application = get_application(db, application_id)
    if application is None:
        raise HTTPException(status_code=404, detail="Application task not found.")
    return application


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    with SessionLocal() as db:
        profile = db.get(Profile, 1)
        if profile is not None:
            refresh_application_matches(db, profile)
        db.query(Application).filter(Application.status == "ANALYZING").update(
            {Application.status: "PENDING"}, synchronize_session=False
        )
        db.query(Application).filter(Application.status == "FILLING_FORM").update(
            {
                Application.status: "NEEDS_MANUAL_ACTION",
                Application.error_details: "The application was being prepared when the server stopped. Review and prepare it again.",
            },
            synchronize_session=False,
        )
        db.query(Application).filter(Application.status == "WAITING_FOR_APPROVAL").update(
            {
                Application.status: "NEEDS_MANUAL_ACTION",
                Application.approved: False,
                Application.error_details: "The prepared browser form did not survive the server restart. Re-prepare and review it before approving.",
            },
            synchronize_session=False,
        )
        db.commit()
        pending_ids = [
            row.id for row in db.query(Application.id).filter(Application.status == "PENDING").all()
        ]
    for application_id in pending_ids:
        schedule_application(application_id)
    yield
    await task_queue.close()
    await browser_agent.close()


app = FastAPI(title=settings.app_name, version="1.0.0", lifespan=lifespan)


@app.middleware("http")
async def protect_local_api(request, call_next):
    client_host = request.client.host if request.client else ""
    try:
        local_client = ipaddress.ip_address(client_host).is_loopback
    except ValueError:
        local_client = client_host == "testclient"
    if not local_client:
        return JSONResponse(status_code=403, content={"detail": "This private application is only available from localhost."})
    origin = request.headers.get("origin")
    if origin:
        origin_parts = urlsplit(origin)
        if origin_parts.netloc.lower() != request.headers.get("host", "").lower():
            return JSONResponse(status_code=403, content={"detail": "Cross-origin requests are not allowed."})
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path in {"/docs", "/redoc"}:
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data: https://fastapi.tiangolo.com; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
    else:
        response.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    return response


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "mode": "AI enabled" if settings.groq_api_key else "demo mode (no Groq API key)",
        "model": settings.groq_model if settings.groq_api_key else None,
    }


@app.get("/api/profile", response_model=ProfileRead)
def read_profile(db: Session = Depends(get_db)):
    return _profile_read(get_or_create_profile(db))


@app.put("/api/profile", response_model=ProfileRead)
def write_profile(data: ProfileUpdateRequest, db: Session = Depends(get_db)):
    try:
        profile = update_profile(db, data, data.clear_fields)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    refresh_application_matches(db, profile)
    return _profile_read(profile)


@app.post("/api/profile/resume", response_model=ResumeParseResponse)
@app.post("/api/profile/resume/parse", response_model=ResumeParseResponse)
async def parse_profile_resume(
    file: UploadFile = File(...),
    use_ai: bool = Form(False),
):
    content = await file.read(MAX_RESUME_BYTES + 1)
    if len(content) > MAX_RESUME_BYTES:
        raise HTTPException(status_code=413, detail="Resume must be 15 MB or smaller.")
    try:
        file_type, extracted_text = extract_resume_document(file.filename or "", content)
        extraction = extract_resume_profile(extracted_text, use_ai=use_ai)
        staged_id = stage_resume_file(file_type, content)
    except ResumeFileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except AIServiceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return ResumeParseResponse(
        staged_id=staged_id,
        filename=Path(file.filename or f"resume.{file_type}").name,
        file_type=file_type,
        fields=extraction["fields"],
        missing_fields=extraction["missing_fields"],
        text_preview=extracted_text[:5000],
        ai_used=extraction["ai_used"],
    )


@app.post("/api/profile/resume/save", response_model=ProfileRead)
def save_profile_resume(data: ResumeSaveRequest, db: Session = Depends(get_db)):
    try:
        profile = save_staged_resume(db, data.staged_id, data.profile)
    except ResumeFileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    refresh_application_matches(db, profile)
    return _profile_read(profile)


@app.delete("/api/profile/resume/stage/{staged_id}")
def discard_profile_resume(staged_id: str):
    discard_staged_resume(staged_id)
    return {"status": "discarded"}


@app.post("/api/jobs/bulk", response_model=BulkJobsResponse)
async def submit_bulk_jobs(data: BulkJobsRequest, db: Session = Depends(get_db)):
    created: list[str] = []
    duplicates: list[str] = []
    invalid: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw_url in data.urls:
        try:
            normalized = _normalize_url(raw_url)
        except ValueError as exc:
            invalid.append({"url": raw_url[:2048], "reason": str(exc)})
            continue
        if normalized in seen or db.query(Application.id).filter_by(normalized_url=normalized).first():
            duplicates.append(raw_url.strip())
            continue
        seen.add(normalized)
        application = Application(id=str(uuid.uuid4()), url=raw_url.strip(), normalized_url=normalized)
        db.add(application)
        try:
            db.commit()
            created.append(application.id)
        except IntegrityError:
            db.rollback()
            duplicates.append(raw_url.strip())
    for application_id in created:
        schedule_application(application_id)
    return BulkJobsResponse(created=created, duplicates=duplicates, invalid=invalid)


@app.get("/api/applications", response_model=list[ApplicationRead])
def applications(status: str | None = None, db: Session = Depends(get_db)):
    if status and not re.fullmatch(r"[A-Za-z_]+", status):
        raise HTTPException(status_code=400, detail="Invalid status filter.")
    return list_applications(db, status)


@app.get("/api/applications/{application_id}", response_model=ApplicationRead)
def application_detail(application_id: str, db: Session = Depends(get_db)):
    return _application_or_404(db, application_id)


@app.post("/api/applications/{application_id}/retry", response_model=ApplicationRead)
async def retry_application(application_id: str, db: Session = Depends(get_db)):
    application = _application_or_404(db, application_id)
    if application.status not in {"FAILED", "NEEDS_MANUAL_ACTION"}:
        raise HTTPException(status_code=409, detail="Only failed or manual-action tasks can be retried.")
    application.status = "PENDING"
    application.retries = 0
    application.error_details = None
    db.commit()
    db.refresh(application)
    schedule_application(application_id)
    return application


@app.post("/api/applications/{application_id}/reprocess", response_model=ApplicationRead)
def reprocess_application(application_id: str, db: Session = Depends(get_db)):
    application = _application_or_404(db, application_id)
    if application.status not in {
        "MATCHED",
        "NOT_MATCHED",
        "READY_TO_APPLY",
        "FAILED",
        "NEEDS_MANUAL_ACTION",
    }:
        raise HTTPException(
            status_code=409,
            detail="This job cannot be reprocessed while its application is active or submitted.",
        )
    if not application.job_description or not application.job_description.strip():
        raise HTTPException(
            status_code=409,
            detail="No saved job description is available. Retry analysis to fetch the job page first.",
        )

    profile = get_or_create_profile(db)
    result = match_job(
        {
            "required_skills": application.required_skills or [],
            "mandatory_skills": application.mandatory_skills or [],
            "preferred_skills": application.preferred_skills or [],
            "education_requirements": application.education_requirements,
            "experience_requirements": application.experience_requirements,
        },
        profile,
    )
    for key, value in result.items():
        setattr(application, key, value)
    application.status = match_status(result["match_score"])
    db.commit()
    db.refresh(application)
    return application


@app.post("/api/applications/{application_id}/prepare", response_model=ApplicationRead)
async def prepare_application(application_id: str, db: Session = Depends(get_db)):
    application = _application_or_404(db, application_id)
    if application.status not in {"READY_TO_APPLY", "MATCHED", "WAITING_FOR_APPROVAL"}:
        raise HTTPException(status_code=409, detail="This application is not ready to prepare.")
    profile = get_or_create_profile(db)
    application.status = "FILLING_FORM"
    application.approved = False
    application.error_details = None
    db.commit()
    try:
        result = await browser_agent.prepare_application(application.url, profile, application.id)
        answers = []
        for question in application.application_questions:
            saved_answer = db.query(ReusableAnswer).filter_by(question=question, approved=True).first()
            answer = (
                {"answer": saved_answer.answer, "needs_user_input": False, "missing_information": [], "grounded_in": ["approved reusable answer"]}
                if saved_answer
                else await asyncio.to_thread(generate_answer, question, profile_facts(profile), None)
            )
            answers.append({"question": question, **answer})
        application.entered_data = {
            **result["entered_data"],
            "unsupported_fields": result["unsupported_fields"],
        }
        application.resume_used = result["resume_used"]
        application.screenshot_path = result["screenshot_path"]
        application.answers = answers
        application.status = "WAITING_FOR_APPROVAL"
        application.processed_at = datetime.now(timezone.utc)
    except BrowserNavigationError as exc:
        application.status = "NEEDS_MANUAL_ACTION"
        application.approved = False
        application.error_details = str(exc)
    except Exception as exc:
        application.status = "FAILED"
        application.approved = False
        application.error_details = f"Form preparation failed ({type(exc).__name__}). Check the browser and application page."
        logger.error("Application form preparation failed for task %s (%s).", application.id, type(exc).__name__)
    db.commit()
    db.refresh(application)
    return application


@app.post("/api/applications/{application_id}/approval", response_model=ApplicationRead)
async def application_approval(application_id: str, decision: ApprovalRequest, db: Session = Depends(get_db)):
    application = _application_or_404(db, application_id)
    if application.status != "WAITING_FOR_APPROVAL":
        raise HTTPException(status_code=409, detail="This application is not waiting for approval.")
    if decision.decision == "approve":
        try:
            filled_answers = await browser_agent.apply_reviewed_answers(
                application.id, decision.answers if decision.answers is not None else application.answers
            )
            application.entered_data = {**(application.entered_data or {}), **filled_answers}
        except BrowserNavigationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    try:
        result = record_decision(db, application, decision)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if decision.decision == "reject":
        await browser_agent.discard_prepared(application.id)
    return result


@app.post("/api/applications/{application_id}/submit", response_model=ApplicationRead)
async def submit_approved_application(application_id: str, db: Session = Depends(get_db)):
    application = _application_or_404(db, application_id)
    if application.status != "WAITING_FOR_APPROVAL" or not application.approved:
        raise HTTPException(status_code=409, detail="Explicit approval is required before submission.")
    try:
        await browser_agent.submit_application(application.id)
        application.status = "SUBMITTED"
        application.error_details = None
        application.processed_at = datetime.now(timezone.utc)
    except BrowserNavigationError as exc:
        application.status = "NEEDS_MANUAL_ACTION"
        application.error_details = str(exc)
        db.commit()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        application.status = "FAILED"
        application.error_details = f"Submission failed ({type(exc).__name__}). Check the application form."
        logger.error("Application submission failed for task %s (%s).", application.id, type(exc).__name__)
        db.commit()
        raise HTTPException(status_code=500, detail="Submission failed. Check the application status and browser page.") from exc
    db.commit()
    db.refresh(application)
    return application


@app.post("/api/answers/generate", response_model=AnswerResponse)
def answer_question(data: AnswerRequest, db: Session = Depends(get_db)):
    profile = get_or_create_profile(db)
    return generate_answer(data.question, profile, db)


@app.put("/api/answers/reusable")
def save_reusable_answer(data: ReusableAnswerRequest, db: Session = Depends(get_db)):
    if not data.answer.strip():
        raise HTTPException(status_code=400, detail="Answer must contain non-whitespace text.")
    existing = db.query(ReusableAnswer).filter_by(question=data.question.strip()).first()
    if existing:
        existing.answer = data.answer.strip()
        existing.approved = True
    else:
        db.add(ReusableAnswer(question=data.question.strip(), answer=data.answer.strip(), approved=True))
    db.commit()
    return {"saved": True}


@app.get("/api/browser/launch")
async def launch_browser():
    try:
        await browser_agent._ensure_context()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"opened": True, "message": "Browser opened. Sign in manually if the job portal requires it."}


@app.get("/api/screenshots/{application_id}")
def screenshot(application_id: str, db: Session = Depends(get_db)):
    application = _application_or_404(db, application_id)
    if not application.screenshot_path:
        raise HTTPException(status_code=404, detail="No screenshot is available.")
    path = Path(application.screenshot_path).resolve()
    if path.parent != settings.screenshots_dir.resolve() or not path.is_file():
        raise HTTPException(status_code=404, detail="No screenshot is available.")
    return FileResponse(path, media_type="image/png")


frontend_dir = ROOT_DIR / "frontend"
app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="frontend")
