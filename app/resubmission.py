"""Sending the same solution again, or a photo meant for another task.

Two things a student does by accident, seen in production (2026-12):

* The same photo sent again for the same task. Grading is not deterministic, so
  the same page once got 5 points and the next day 2 - a contradiction the
  student cannot make sense of - and every repeat is a paid grading. A
  submission whose photos AND typed text exactly match a graded submission of
  the same task is refused (409 "already_graded"); one matching a submission
  still being graded too (409 "already_grading" - a second tab, a reload).
  Adding or replacing a page is a new solution and is graded.
* A photo already sent for another task (wrong task picked, or a page of one
  solution attached to another). The student is asked to confirm (409
  "photo_from_other_task"); resending with confirm_other_task=1 goes through.

Both checks run before reserve_submission, so neither costs a daily slot.
Matching is by the SHA-256 of the uploaded bytes (submissions.photo_hashes).
Rows from before that column have no hashes and never match.
"""

from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session, load_only

from .db.models import PrivateTaskDB, SubmissionDB, SubmissionStatus
from .db.repositories import SUBMISSION_TIMEOUT_SECONDS

_WARSAW = ZoneInfo("Europe/Warsaw")
_ETAP_ROMAN = {"etap1": "I", "etap2": "II", "etap3": "III"}
_TITLE_MAX = 60


def is_confirmed(value: Optional[str]) -> bool:
    """The confirm_other_task form field: "1"/"true" after the student agreed."""
    return (value or "").strip().lower() in ("1", "true", "yes")


def _max_score(etap: Optional[str]) -> int:
    return 3 if etap == "etap1" else 6


def _date(ts: Optional[datetime]) -> str:
    if ts is None:
        return ""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(_WARSAW).strftime("%d.%m.%Y")


def _task_label(db: Session, row: SubmissionDB) -> str:
    """How the student knows the other task, e.g. "zadania 1 z II etapu (2023)"."""
    if row.private_task_id is None:
        roman = _ETAP_ROMAN.get(row.etap or "", row.etap or "")
        return f"zadania {row.task_number} z {roman} etapu ({row.year})"
    task = db.get(PrivateTaskDB, row.private_task_id)
    if task is None:
        return "innego zadania"
    if task.origin == "exercise":
        return "ćwiczenia do wzorca"
    title = task.title or ""
    if len(title) > _TITLE_MAX:
        title = title[: _TITLE_MAX - 1].rstrip() + "…"
    return f"zadania „{title}” z Moich zadań"


def check_resubmission(
    db: Session,
    user_id: str,
    photo_hashes: list[str],
    solution_text: Optional[str],
    *,
    year: Optional[str] = None,
    etap: Optional[str] = None,
    task_number: Optional[int] = None,
    private_task_id: Optional[str] = None,
    confirmed_other_task: bool = False,
) -> Optional[JSONResponse]:
    """409 for a repeat of a graded solution or an unconfirmed photo from another task, else None.

    The task is either an OMJ task (year, etap, task_number) or a private task.
    """
    # Only the columns compared here - scoring_meta (AI thinking) and feedback stay unloaded
    rows = (
        db.query(SubmissionDB)
        .options(
            load_only(
                SubmissionDB.id,
                SubmissionDB.status,
                SubmissionDB.timestamp,
                SubmissionDB.year,
                SubmissionDB.etap,
                SubmissionDB.task_number,
                SubmissionDB.private_task_id,
                SubmissionDB.images,
                SubmissionDB.solution_text,
                SubmissionDB.photo_hashes,
                SubmissionDB.score,
            )
        )
        .filter(SubmissionDB.user_id == user_id, SubmissionDB.status != SubmissionStatus.FAILED)
        .order_by(SubmissionDB.timestamp.desc())
        .all()
    )
    # A pending row older than the longest grading belongs to a worker that died
    in_flight_since = datetime.now(timezone.utc) - timedelta(seconds=SUBMISSION_TIMEOUT_SECONDS)

    def in_flight(row: SubmissionDB) -> bool:
        if row.status not in (SubmissionStatus.PENDING, SubmissionStatus.PROCESSING):
            return False
        ts = row.timestamp
        if ts is not None and ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts is None or ts >= in_flight_since

    def same_task(row: SubmissionDB) -> bool:
        if private_task_id is not None:
            return row.private_task_id == private_task_id
        return (
            row.private_task_id is None
            and row.year == year
            and row.etap == etap
            and row.task_number == task_number
        )

    wanted = sorted(photo_hashes)
    for row in rows:
        graded = row.status == SubmissionStatus.COMPLETED
        if not same_task(row) or not (graded or in_flight(row)):
            continue
        # A text-only row has no photos to hash: [] whether or not it predates the column
        row_hashes = row.photo_hashes if row.photo_hashes is not None else (None if row.images else [])
        if row_hashes is None:
            continue
        if sorted(row_hashes) != wanted or (row.solution_text or None) != (solution_text or None):
            continue
        if not graded:
            return JSONResponse(
                {
                    "error": "To rozwiązanie jest właśnie oceniane – wynik pojawi się w historii "
                    "rozwiązań za chwilę.",
                    "code": "already_grading",
                    "submission_id": row.id,
                },
                status_code=status.HTTP_409_CONFLICT,
            )
        when = _date(row.timestamp)
        score = f"{row.score}/{_max_score(row.etap)} pkt" if row.score is not None else "oceniono"
        return JSONResponse(
            {
                "error": f"To rozwiązanie zostało już ocenione {when} ({score}) – ocenę "
                "znajdziesz w historii rozwiązań. Jeśli coś w nim poprawisz, wyślij "
                "nowe zdjęcie albo tekst.",
                "code": "already_graded",
                "submission_id": row.id,
            },
            status_code=status.HTTP_409_CONFLICT,
        )

    if confirmed_other_task or not photo_hashes:
        return None
    sent = set(photo_hashes)
    for row in rows:
        if same_task(row) or not row.photo_hashes:
            continue
        if sent.intersection(row.photo_hashes):
            noun = "To zdjęcie było" if len(photo_hashes) == 1 else "Jedno z tych zdjęć było"
            return JSONResponse(
                {
                    "error": f"{noun} już wysłane jako rozwiązanie {_task_label(db, row)}. "
                    "Sprawdź, czy to na pewno rozwiązanie tego zadania.",
                    "code": "photo_from_other_task",
                },
                status_code=status.HTTP_409_CONFLICT,
            )
    return None
