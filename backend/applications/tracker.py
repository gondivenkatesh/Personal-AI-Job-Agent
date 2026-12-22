from sqlalchemy import case
from sqlalchemy.orm import Session

from backend.ai.job_matcher import match_job, match_status
from backend.models import Application


def list_applications(db: Session, status: str | None = None) -> list[Application]:
    query = db.query(Application)
    if status and status.upper() != "ALL":
        query = query.filter(Application.status == status.upper())
    return query.order_by(
        case((Application.match_score.is_(None), 1), else_=0),
        Application.match_score.desc(),
        Application.created_at.desc(),
    ).all()


def refresh_application_matches(db: Session, profile) -> None:
    applications = db.query(Application).filter(Application.job_description.is_not(None)).all()
    for application in applications:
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
        if application.status in {"MATCHED", "NOT_MATCHED", "READY_TO_APPLY"}:
            application.status = match_status(result["match_score"])
    if applications:
        db.commit()


def get_application(db: Session, application_id: str) -> Application | None:
    return db.get(Application, application_id)
