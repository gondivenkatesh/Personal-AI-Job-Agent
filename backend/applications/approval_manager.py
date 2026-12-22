from sqlalchemy.orm import Session

from backend.models import Application
from backend.schemas import ApprovalRequest


def record_decision(db: Session, application: Application, request: ApprovalRequest) -> Application:
    if application.status != "WAITING_FOR_APPROVAL":
        raise ValueError("This application is not waiting for approval.")
    if request.decision == "approve":
        application.approved = True
        if request.answers is not None:
            application.answers = request.answers
    else:
        application.approved = False
        application.status = "REJECTED"
    db.commit()
    db.refresh(application)
    return application
