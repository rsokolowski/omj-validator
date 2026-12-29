"""HTTP API for disputed grades. Somebody else's submission id is a 404."""

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.orm import Session

from ..auth import current_member_id, is_allowlisted
from ..db import get_db
from ..models import DisputeRequest
from . import service

router = APIRouter(prefix="/api/submissions", tags=["disputes"])


@router.get("/{submission_id}/dispute")
async def get_dispute(request: Request, submission_id: str, db: Session = Depends(get_db)):
    """The conversation about one grade; polled while a message is being checked."""
    user_id = await current_member_id(request)
    return service.view(db, service.owned_submission(db, submission_id, user_id))


@router.post("/{submission_id}/dispute", status_code=status.HTTP_202_ACCEPTED)
async def send_dispute(
    request: Request, submission_id: str, payload: DisputeRequest, db: Session = Depends(get_db)
):
    """Send a message about a grade; the answer arrives through GET."""
    user_id = await current_member_id(request)
    submission = service.owned_submission(db, submission_id, user_id)
    service.start(db, submission, payload.message, is_allowlisted(request))
    return service.view(db, submission)
