from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ProfileUpdate(BaseModel):
    full_name: str | None = None
    email: str | None = None
    phone: str | None = None
    location: str | None = None
    education: str | None = None
    college: str | None = None
    graduation_year: int | None = Field(default=None, ge=1900, le=2200)
    experience_years: float | None = Field(default=None, ge=0, le=80)
    education_entries: list[dict[str, Any]] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    programming_languages: list[str] = Field(default_factory=list)
    frameworks: list[str] = Field(default_factory=list)
    databases: list[str] = Field(default_factory=list)
    internships: list[dict[str, Any]] = Field(default_factory=list)
    work_experience: list[dict[str, Any]] = Field(default_factory=list)
    projects: list[dict[str, Any]] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    employment_status: str | None = None
    notice_period: str | None = None
    expected_salary: str | None = None


class ProfileUpdateRequest(ProfileUpdate):
    clear_fields: list[str] = Field(default_factory=list)


class ProfileRead(ProfileUpdate):
    model_config = ConfigDict(from_attributes=True)
    resume_filename: str | None = None
    resume_text_available: bool = False
    resume_text: str | None = None
    updated_at: datetime | None = None


class ResumeParseResponse(BaseModel):
    staged_id: str
    filename: str
    file_type: Literal["pdf", "docx"]
    fields: dict[str, Any]
    missing_fields: list[str]
    text_preview: str
    ai_used: bool


class ResumeSaveRequest(BaseModel):
    staged_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    profile: ProfileUpdate


class BulkJobsRequest(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=100)


class BulkJobsResponse(BaseModel):
    created: list[str]
    duplicates: list[str]
    invalid: list[dict[str, str]]


class ApplicationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    url: str
    status: str
    company: str | None
    job_title: str | None
    job_description: str | None
    required_skills: list[str]
    mandatory_skills: list[str] = Field(default_factory=list)
    preferred_skills: list[str] = Field(default_factory=list)
    matched_preferred_skills: list[str] = Field(default_factory=list)
    missing_preferred_skills: list[str] = Field(default_factory=list)
    partial_skill_matches: list[dict[str, str]] = Field(default_factory=list)
    partial_preferred_matches: list[dict[str, str]] = Field(default_factory=list)
    experience_requirements: str | None
    education_requirements: str | None
    job_location: str | None
    application_questions: list[str]
    match_score: int | None
    match_category: str | None = None
    match_explanation: str | None = None
    score_breakdown: dict[str, Any] = Field(default_factory=dict)
    matching_skills: list[str]
    missing_skills: list[str]
    experience_compatibility: str | None
    education_compatibility: str | None
    answers: list[dict[str, Any]]
    entered_data: dict[str, Any]
    screenshot_path: str | None
    resume_used: str | None
    error_details: str | None
    retries: int
    approved: bool
    created_at: datetime
    processed_at: datetime | None


class AnswerRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


class ReusableAnswerRequest(AnswerRequest):
    answer: str = Field(min_length=1, max_length=5000)


class AnswerResponse(BaseModel):
    answer: str | None
    needs_user_input: bool
    missing_information: list[str] = Field(default_factory=list)
    grounded_in: list[str] = Field(default_factory=list)


class ApprovalRequest(BaseModel):
    decision: Literal["approve", "reject"]
    answers: list[dict[str, Any]] | None = None
