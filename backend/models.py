from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from backend.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Profile(Base):
    __tablename__ = "profile"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    full_name: Mapped[str | None] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(320))
    phone: Mapped[str | None] = mapped_column(String(80))
    location: Mapped[str | None] = mapped_column(String(200))
    education: Mapped[str | None] = mapped_column(Text)
    college: Mapped[str | None] = mapped_column(String(300))
    graduation_year: Mapped[int | None] = mapped_column(Integer)
    experience_years: Mapped[float | None] = mapped_column(Float)
    education_entries: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    skills: Mapped[list[str]] = mapped_column(JSON, default=list)
    programming_languages: Mapped[list[str]] = mapped_column(JSON, default=list)
    frameworks: Mapped[list[str]] = mapped_column(JSON, default=list)
    databases: Mapped[list[str]] = mapped_column(JSON, default=list)
    internships: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    work_experience: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    projects: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    certifications: Mapped[list[str]] = mapped_column(JSON, default=list)
    employment_status: Mapped[str | None] = mapped_column(String(100))
    notice_period: Mapped[str | None] = mapped_column(String(100))
    expected_salary: Mapped[str | None] = mapped_column(String(100))
    resume_path: Mapped[str | None] = mapped_column(String(500))
    resume_text: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Application(Base):
    __tablename__ = "applications"
    __table_args__ = (UniqueConstraint("normalized_url", name="uq_application_normalized_url"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    normalized_url: Mapped[str] = mapped_column(Text, index=True)
    status: Mapped[str] = mapped_column(String(40), default="PENDING", index=True)
    company: Mapped[str | None] = mapped_column(String(300))
    job_title: Mapped[str | None] = mapped_column(String(300))
    job_description: Mapped[str | None] = mapped_column(Text)
    required_skills: Mapped[list[str]] = mapped_column(JSON, default=list)
    mandatory_skills: Mapped[list[str]] = mapped_column(JSON, default=list)
    preferred_skills: Mapped[list[str]] = mapped_column(JSON, default=list)
    matched_preferred_skills: Mapped[list[str]] = mapped_column(JSON, default=list)
    missing_preferred_skills: Mapped[list[str]] = mapped_column(JSON, default=list)
    partial_skill_matches: Mapped[list[dict[str, str]]] = mapped_column(JSON, default=list)
    partial_preferred_matches: Mapped[list[dict[str, str]]] = mapped_column(JSON, default=list)
    experience_requirements: Mapped[str | None] = mapped_column(Text)
    education_requirements: Mapped[str | None] = mapped_column(Text)
    job_location: Mapped[str | None] = mapped_column(String(300))
    application_questions: Mapped[list[str]] = mapped_column(JSON, default=list)
    match_score: Mapped[int | None] = mapped_column(Integer)
    match_category: Mapped[str | None] = mapped_column(String(32))
    match_explanation: Mapped[str | None] = mapped_column(Text)
    score_breakdown: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    matching_skills: Mapped[list[str]] = mapped_column(JSON, default=list)
    missing_skills: Mapped[list[str]] = mapped_column(JSON, default=list)
    experience_compatibility: Mapped[str | None] = mapped_column(Text)
    education_compatibility: Mapped[str | None] = mapped_column(Text)
    answers: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    entered_data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    screenshot_path: Mapped[str | None] = mapped_column(String(500))
    resume_used: Mapped[str | None] = mapped_column(String(500))
    error_details: Mapped[str | None] = mapped_column(Text)
    retries: Mapped[int] = mapped_column(Integer, default=0)
    approved: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ReusableAnswer(Base):
    __tablename__ = "reusable_answers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    question: Mapped[str] = mapped_column(Text, unique=True)
    answer: Mapped[str] = mapped_column(Text)
    approved: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
