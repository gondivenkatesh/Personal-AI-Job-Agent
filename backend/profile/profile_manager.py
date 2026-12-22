import io
import re
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

import pymupdf as fitz
from sqlalchemy.orm import Session

from backend.config import settings
from backend.models import Profile
from backend.schemas import ProfileUpdate

MAX_RESUME_BYTES = 15 * 1024 * 1024
MAX_DOCX_UNCOMPRESSED_BYTES = 60 * 1024 * 1024
MAX_DOCX_MEMBERS = 1500
STAGED_RESUME_TTL_SECONDS = 60 * 60


class ResumeFileError(ValueError):
    pass


def get_or_create_profile(db: Session) -> Profile:
    profile = db.get(Profile, 1)
    if profile is None:
        profile = Profile(id=1)
        db.add(profile)
        db.commit()
        db.refresh(profile)
    return profile


_PROFILE_LIST_FIELDS = {
    "education_entries",
    "skills",
    "programming_languages",
    "frameworks",
    "databases",
    "internships",
    "work_experience",
    "projects",
    "certifications",
}


def update_profile(
    db: Session,
    data: ProfileUpdate,
    clear_fields: tuple[str, ...] | list[str] = (),
) -> Profile:
    allowed_fields = set(ProfileUpdate.model_fields)
    unknown_fields = set(clear_fields) - allowed_fields
    if unknown_fields:
        raise ValueError(f"Unknown profile field(s) to clear: {', '.join(sorted(unknown_fields))}")

    profile = db.get(Profile, 1)
    if profile is None:
        profile = Profile(id=1)
        db.add(profile)
    for key, value in data.model_dump(exclude_unset=True, exclude={"clear_fields"}).items():
        if value is None or value == "" or value == []:
            continue
        setattr(profile, key, value)
    for key in clear_fields:
        setattr(profile, key, [] if key in _PROFILE_LIST_FIELDS else None)

    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(profile)
    return profile


def _extract_pdf_text(content: bytes) -> str:
    if not content.startswith(b"%PDF"):
        raise ResumeFileError("The uploaded file does not have a valid PDF signature.")
    try:
        with fitz.open(stream=content, filetype="pdf") as document:
            if document.needs_pass:
                raise ResumeFileError("Password-protected PDFs are not supported. Remove the password and upload again.")
            if len(document) > 300:
                raise ResumeFileError("PDF resumes must have 300 pages or fewer.")
            return "\n".join(page.get_text() for page in document).strip()
    except ResumeFileError:
        raise
    except Exception as exc:
        raise ResumeFileError("The PDF is corrupted or could not be read.") from exc


def _validate_docx_archive(content: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            members = archive.infolist()
            if len(members) > MAX_DOCX_MEMBERS:
                raise ResumeFileError("The DOCX file contains too many internal parts.")
            if sum(item.file_size for item in members) > MAX_DOCX_UNCOMPRESSED_BYTES:
                raise ResumeFileError("The DOCX expands beyond the allowed processing size.")
            names = {item.filename for item in members}
            if "[Content_Types].xml" not in names or "word/document.xml" not in names:
                raise ResumeFileError("The uploaded file is not a valid DOCX document.")
            if archive.testzip() is not None:
                raise ResumeFileError("The DOCX file is corrupted.")
    except ResumeFileError:
        raise
    except Exception as exc:
        raise ResumeFileError("The DOCX file is corrupted or could not be read.") from exc


def _extract_docx_text(content: bytes) -> str:
    _validate_docx_archive(content)
    try:
        from docx import Document
        from docx.table import Table
        from docx.text.paragraph import Paragraph
        from docx.oxml.table import CT_Tbl
        from docx.oxml.text.paragraph import CT_P

        document = Document(io.BytesIO(content))
        parts: list[str] = []
        for child in document.element.body.iterchildren():
            if isinstance(child, CT_P):
                paragraph = Paragraph(child, document)
                if paragraph.text.strip():
                    parts.append(paragraph.text.strip())
            elif isinstance(child, CT_Tbl):
                table = Table(child, document)
                for row in table.rows:
                    cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                    if cells:
                        parts.append(" | ".join(cells))
        for section in document.sections:
            for block in (section.header, section.footer):
                parts.extend(p.text.strip() for p in block.paragraphs if p.text.strip())
        return "\n".join(parts).strip()
    except ResumeFileError:
        raise
    except Exception as exc:
        raise ResumeFileError("The DOCX file is corrupted or could not be read.") from exc


def extract_resume_document(filename: str, content: bytes) -> tuple[str, str]:
    if len(content) > MAX_RESUME_BYTES:
        raise ResumeFileError("Resume must be 15 MB or smaller.")
    suffix = Path(filename).suffix.casefold()
    if suffix not in {".pdf", ".docx"}:
        raise ResumeFileError("Unsupported resume format. Upload a PDF or DOCX file.")
    if suffix == ".pdf":
        return "pdf", _extract_pdf_text(content)
    if content.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
        raise ResumeFileError("Password-protected DOCX files are not supported. Remove the password and upload again.")
    if not content.startswith(b"PK"):
        raise ResumeFileError("The uploaded file does not have a valid DOCX signature.")
    return "docx", _extract_docx_text(content)


def _staged_directory() -> Path:
    directory = settings.resume_dir / ".staged"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _remove_expired_staged_files() -> None:
    expiration = time.time() - STAGED_RESUME_TTL_SECONDS
    directory = _staged_directory()
    for path in directory.iterdir():
        if path.is_file() and path.stat().st_mtime < expiration:
            path.unlink()


def stage_resume_file(file_type: str, content: bytes) -> str:
    if file_type not in {"pdf", "docx"}:
        raise ResumeFileError("Unsupported resume format.")
    _remove_expired_staged_files()
    staged_id = uuid.uuid4().hex
    path = _staged_directory() / f"{staged_id}.{file_type}"
    path.write_bytes(content)
    return staged_id


def _staged_path(staged_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", staged_id):
        raise ResumeFileError("The review upload has expired. Upload the resume again.")
    directory = _staged_directory()
    candidates = [directory / f"{staged_id}.{suffix}" for suffix in ("pdf", "docx")]
    path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if path is None or path.stat().st_mtime < time.time() - STAGED_RESUME_TTL_SECONDS:
        for candidate in candidates:
            candidate.unlink(missing_ok=True)
        raise ResumeFileError("The review upload has expired. Upload the resume again.")
    return path


def discard_staged_resume(staged_id: str) -> None:
    if not re.fullmatch(r"[a-f0-9]{32}", staged_id):
        return
    directory = _staged_directory()
    for suffix in ("pdf", "docx"):
        (directory / f"{staged_id}.{suffix}").unlink(missing_ok=True)


def _remove_replaced_resume(old_path: str | None, new_path: Path) -> None:
    if not old_path:
        return
    previous = Path(old_path)
    if previous.resolve().parent == settings.resume_dir.resolve() and previous.resolve() != new_path.resolve():
        previous.unlink(missing_ok=True)


def save_staged_resume(db: Session, staged_id: str, data: ProfileUpdate) -> Profile:
    staged_path = _staged_path(staged_id)
    content = staged_path.read_bytes()
    file_type, extracted = extract_resume_document(staged_path.name, content)
    profile = get_or_create_profile(db)
    old_path = profile.resume_path
    destination = settings.resume_dir / f"resume-{uuid.uuid4().hex}.{file_type}"
    for key, value in data.model_dump(exclude_unset=True).items():
        if value is None or value == "" or value == []:
            continue
        setattr(profile, key, value)
    profile.resume_path = str(destination)
    profile.resume_text = extracted

    staged_path.replace(destination)
    try:
        db.commit()
    except Exception:
        db.rollback()
        if destination.exists():
            destination.replace(staged_path)
        raise
    db.refresh(profile)
    _remove_replaced_resume(old_path, destination)
    return profile


def save_resume(db: Session, filename: str, content: bytes) -> tuple[Profile, str]:
    file_type, extracted = extract_resume_document(filename, content)
    safe_name = Path(filename).name
    destination = settings.resume_dir / f"resume-{uuid.uuid4().hex}.{file_type}"
    destination.write_bytes(content)

    profile = get_or_create_profile(db)
    old_path = profile.resume_path
    profile.resume_path = str(destination)
    profile.resume_text = extracted
    try:
        db.commit()
    except Exception:
        db.rollback()
        destination.unlink(missing_ok=True)
        raise
    db.refresh(profile)
    _remove_replaced_resume(old_path, destination)
    return profile, safe_name


def profile_facts(profile: Profile) -> dict[str, Any]:
    return {
        "full_name": profile.full_name,
        "email": profile.email,
        "phone": profile.phone,
        "location": profile.location,
        "education": profile.education,
        "education_entries": getattr(profile, "education_entries", None) or [],
        "college": profile.college,
        "graduation_year": profile.graduation_year,
        "experience_years": getattr(profile, "experience_years", None),
        "skills": profile.skills or [],
        "programming_languages": profile.programming_languages or [],
        "frameworks": profile.frameworks or [],
        "databases": profile.databases or [],
        "internships": profile.internships or [],
        "work_experience": getattr(profile, "work_experience", None) or [],
        "projects": profile.projects or [],
        "certifications": profile.certifications or [],
        "employment_status": profile.employment_status,
        "notice_period": profile.notice_period,
        "expected_salary": profile.expected_salary,
        "resume_text": profile.resume_text or "",
    }
