"""Disputed grades: message -> second look -> raised at once, or a person decides (app/disputes)."""

import asyncio
from datetime import timedelta

import httpx
import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

import app.main as main
from app.ai.factory import AIProviderError, AISpendLimitError, AIUnavailableError
from app.ai.parsing import parse_ai_response
from app.config import settings
from app.db.models import (
    AdminAccessLogDB,
    AIUsageDB,
    GradeDisputeDB,
    IssueType,
    SubmissionDB,
    SubmissionStatus,
    UserDB,
)
from app.disputes import service
from app.models import DISPUTE_NOTE_MAX, DisputeResult
from app.notifications import take_digest_message
from app.retention import erase_user_data

# Fixtures: db (sqlite + user + private task), app (signed in as USER_ID)
from tests.test_submission_reservation import (  # noqa: F401
    FIXTURE_TASK_PDF,
    PRIVATE_ID,
    USER_ID,
    app,
    db,
    started,
)

SUB = "omj00001"
URL = f"/api/submissions/{SUB}/dispute"
MESSAGE = "Przecież to uzasadnienie jest w drugiej linijce."


class StubProvider:
    def __init__(self, result=None, error=None):
        self.result = result or DisputeResult(answer="Ocena zostaje.", meta={"estimated_cost": 0.1})
        self.error = error
        self.reviews = []

    async def review_grade(self, review):
        self.reviews.append(review)
        if self.error:
            raise self.error
        return self.result


RAISE = DisputeResult(raises=True, score=6, answer="Masz rację.", meta={"estimated_cost": 0.1})


@pytest.fixture
def spawned(db, monkeypatch):
    """Checks do not start on their own; run_all() runs them like the event loop would."""
    pending = []

    def spawn(coro):
        frame = coro.cr_frame.f_locals
        pending.append((frame["dispute_id"], frame["usage_id"]))
        coro.close()

    monkeypatch.setattr(service, "spawn", spawn)
    monkeypatch.setattr(service, "session_factory", sessionmaker(bind=db.get_bind()))
    monkeypatch.setattr(service, "get_task_pdf_path", lambda year, etap: FIXTURE_TASK_PDF)
    monkeypatch.setattr(service, "get_solution_pdf_path", lambda year, etap: None)
    return pending


@pytest.fixture
def graded(db):
    """A stage 2 solution graded 5 of 6."""
    return add_submission(db)


def add_submission(db, id=SUB, **fields):
    row = SubmissionDB(**{
        "id": id, "user_id": USER_ID, "year": "2024", "etap": "etap2", "task_number": 1, "images": [],
        "solution_text": "Dowód", "status": SubmissionStatus.COMPLETED, "score": 5, "feedback": "Brakuje kroku.",
        **fields,
    })
    db.add(row)
    db.commit()
    return row


def run_all(db, monkeypatch, spawned, provider):
    monkeypatch.setattr(service, "create_ai_provider", lambda: provider)
    while spawned:
        asyncio.run(service.run(*spawned.pop(0)))
    db.expire_all()
    return provider


async def call(app, method, url, **kwargs):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.request(method, url, **kwargs)


def send(app, message=MESSAGE, url=URL):
    return asyncio.run(call(app, "POST", url, json={"message": message}))


def get(app, url=URL):
    return asyncio.run(call(app, "GET", url))


@pytest.fixture
def admin(app, monkeypatch, db):
    monkeypatch.setattr(settings, "admin_emails", "kid@example.com")
    monkeypatch.setattr("app.db.SessionLocal", sessionmaker(bind=db.get_bind()))
    return app


def decide(app, dispute_id, score, **extra):
    """score None keeps the grade."""
    body = {"score": score, **extra}
    return asyncio.run(call(app, "POST", f"/api/admin/disputes/{dispute_id}/decision", json=body))


# --------------------------------------------------------------------- student


def test_nothing_sent_yet(app, graded, spawned):
    body = get(app).json()
    assert body["can_send"] is True and body["messages"] == [] and body["person_next"] is False


def test_message_is_checked_and_the_grade_stays(app, db, graded, spawned, monkeypatch):
    response = send(app)
    assert response.status_code == 202
    assert response.json()["messages"][0]["status"] == "checking"
    assert response.json()["can_send"] is False

    provider = run_all(db, monkeypatch, spawned, StubProvider())

    review = provider.reviews[0]
    assert (review.score, review.max_score, review.feedback, review.message) == (5, 6, "Brakuje kroku.", MESSAGE)
    assert (review.etap, review.task_number, review.solution_text) == ("etap2", 1, "Dowód")
    body = get(app).json()
    assert body["messages"][0]["status"] == "answered"
    assert body["messages"][0]["answer"] == "Ocena zostaje."
    assert body["can_send"] is True and body["person_next"] is True and body["score"] == 5
    assert db.query(AIUsageDB).one().meta == {"estimated_cost": 0.1}
    assert take_digest_message() is None


def test_a_raise_changes_the_score_at_once(app, db, spawned, monkeypatch):
    add_submission(db, scoring_meta={"model": "m"})
    send(app)
    run_all(db, monkeypatch, spawned, StubProvider(RAISE))

    sub = db.get(SubmissionDB, SUB)
    assert sub.score == 6 and sub.feedback == "Brakuje kroku."
    assert sub.scoring_meta == {"model": "m", "before_dispute": {"score": 5, "issue_type": "none"}}
    body = get(app).json()
    [message] = body["messages"]
    assert (message["status"], message["score_before"], message["new_score"]) == ("approved", 5, 6)
    assert message["by_person"] is False
    assert body["score"] == 6 and body["can_send"] is False and body["dispute_state"] == "approved"
    assert take_digest_message() is None


def test_the_same_grade_kept_twice_goes_to_a_person(app, db, graded, spawned, monkeypatch):
    for _ in range(2):
        assert send(app).status_code == 202
        run_all(db, monkeypatch, spawned, StubProvider())
    body = get(app).json()
    assert [m["status"] for m in body["messages"]] == ["answered", "waiting"]
    assert body["messages"][1]["answer"] == "Ocena zostaje."
    assert body["score"] == 5 and body["can_send"] is False and body["dispute_state"] == "waiting"
    assert send(app).status_code == 409
    digest = take_digest_message()
    assert "1 disputed grade waiting" in digest and SUB not in digest and "started" not in digest


def test_a_raise_on_the_second_message_needs_no_person(app, db, graded, spawned, monkeypatch):
    for provider in (StubProvider(), StubProvider(RAISE)):
        send(app)
        run_all(db, monkeypatch, spawned, provider)
    assert get(app).json()["score"] == 6 and take_digest_message() is None


def test_the_last_message_goes_to_a_person_when_the_grade_stays(app, db, spawned, monkeypatch):
    """Two raises, then a first "keep": there is no message left to disagree with it."""
    add_submission(db, score=0)
    for score in (2, 5):
        send(app)
        run_all(db, monkeypatch, spawned, StubProvider(DisputeResult(raises=True, score=score, answer="Tak.")))
    assert get(app).json()["person_next"] is True
    send(app)
    run_all(db, monkeypatch, spawned, StubProvider())
    assert get(app).json()["messages"][-1]["status"] == "waiting"
    assert "1 disputed grade" in take_digest_message()


@pytest.mark.parametrize("result", [RAISE, None])
def test_an_answer_about_a_grade_that_changed_meanwhile_is_dropped(app, db, graded, spawned, monkeypatch, result):
    send(app)
    graded.score = 2
    db.commit()
    run_all(db, monkeypatch, spawned, StubProvider(result))
    assert db.get(SubmissionDB, SUB).score == 2
    [message] = get(app).json()["messages"]
    assert message["status"] == "failed" and message["answer"] is None


def test_second_message_carries_the_conversation(app, db, graded, spawned, monkeypatch):
    send(app)
    run_all(db, monkeypatch, spawned, StubProvider())
    send(app, "A co z trzecią linijką?")
    provider = run_all(db, monkeypatch, spawned, StubProvider())
    assert provider.reviews[0].history == [{"message": MESSAGE, "answer": "Ocena zostaje."}]


def test_a_second_message_while_checking_is_refused(app, db, graded, spawned):
    assert send(app).status_code == 202
    assert send(app).status_code == 409
    assert len(spawned) == 1 and db.query(AIUsageDB).count() == 1


def test_only_one_open_row_per_grade_in_the_database(db, graded):
    for _ in range(2):
        db.add(GradeDisputeDB(submission_id=SUB, message="m", status="checking", score_before=5))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_one_check_at_a_time_per_student(app, db, spawned, monkeypatch):
    """The checks share the slots with everybody's gradings."""
    add_submission(db)
    add_submission(db, id="omj00002")
    assert send(app).status_code == 202
    response = send(app, url="/api/submissions/omj00002/dispute")
    assert response.status_code == 409 and response.json()["detail"] == service.BUSY_ELSEWHERE
    assert db.query(GradeDisputeDB).count() == 1 and db.query(AIUsageDB).count() == 1

    # One waiting for a person does not block the next
    run_all(db, monkeypatch, spawned, StubProvider())
    send(app)
    run_all(db, monkeypatch, spawned, StubProvider())
    assert get(app).json()["dispute_state"] == "waiting"
    assert send(app, url="/api/submissions/omj00002/dispute").status_code == 202


def test_daily_limit_across_grades(app, db, spawned, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_disputes_per_user_per_day", 1)
    add_submission(db)
    add_submission(db, id="omj00002")
    assert send(app).status_code == 202
    run_all(db, monkeypatch, spawned, StubProvider())
    response = send(app, url="/api/submissions/omj00002/dispute")
    assert response.status_code == 429
    # Refused: no message is left behind
    assert get(app, "/api/submissions/omj00002/dispute").json()["messages"] == []


@pytest.mark.parametrize("error", [AIProviderError("x"), RuntimeError("x"), AIUnavailableError("x", kind="timeout")])
def test_a_failed_check_does_not_use_up_a_message(app, db, graded, spawned, monkeypatch, error):
    send(app)
    run_all(db, monkeypatch, spawned, StubProvider(error=error))
    body = get(app).json()
    assert body["messages"][-1]["status"] == "failed" and body["messages"][-1]["message"] == MESSAGE
    assert body["person_next"] is False and body["can_send"] is True

    send(app)
    run_all(db, monkeypatch, spawned, StubProvider())
    assert [m["status"] for m in get(app).json()["messages"]] == ["answered"]


def test_a_call_that_was_made_counts_toward_the_daily_limit(app, db, graded, spawned, monkeypatch):
    send(app)
    run_all(db, monkeypatch, spawned, StubProvider(error=AIProviderError("x")))
    assert db.query(AIUsageDB).count() == 1


def test_an_unusable_answer_is_paid_for(app, db, graded, spawned, monkeypatch):
    send(app)
    error = AIProviderError("x")
    error.usage_meta = {"estimated_cost": 0.2}
    run_all(db, monkeypatch, spawned, StubProvider(error=error))
    assert db.query(AIUsageDB).one().meta == {"estimated_cost": 0.2}


def test_a_crash_while_reserving_leaves_no_open_check(app, db, graded, spawned, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(service, "reserve_ai_calls", broken)
    with pytest.raises(RuntimeError):
        send(app)
    assert db.query(GradeDisputeDB).count() == 0 and get(app).json()["can_send"] is True


@pytest.mark.parametrize("issue, told", [(IssueType.INJECTION, False), (IssueType.WRONG_TASK, True)])
def test_a_flagged_student_is_not_told_what_was_detected(app, db, spawned, monkeypatch, issue, told):
    add_submission(db, score=0, issue_type=issue)
    send(app)
    run_all(db, monkeypatch, spawned, StubProvider(DisputeResult(answer="W pracy jest dopisek dla oceniającego.")))
    [message] = get(app).json()["messages"]
    assert message["status"] == "answered"
    assert (message["answer"] == "W pracy jest dopisek dla oceniającego.") is told
    assert told or message["answer"] == service.FLAGGED_KEPT_ANSWER

    send(app)
    run_all(db, monkeypatch, spawned, StubProvider(DisputeResult(answer="W pracy jest dopisek dla oceniającego.")))
    last = get(app).json()["messages"][-1]
    assert last["status"] == "waiting"
    assert told or last["answer"] == service.FLAGGED_WAITING_ANSWER


@pytest.mark.parametrize("cause", ["queue", "spend cap", "file gone", "no provider"])
def test_a_check_that_never_reached_the_model_gives_the_daily_slot_back(
    app, db, graded, spawned, monkeypatch, cause
):
    send(app)
    provider = StubProvider()
    if cause == "queue":
        monkeypatch.setattr(settings, "ai_grading_queue_timeout", 0)
        monkeypatch.setattr("app.websocket.handler._grading_semaphore", lambda: asyncio.Semaphore(0))
    elif cause == "spend cap":
        def capped(db):
            raise AISpendLimitError("x")

        monkeypatch.setattr(service, "check_spend_limit", capped)
    elif cause == "file gone":
        monkeypatch.setattr(service, "get_task_pdf_path", lambda year, etap: None)
    if cause == "no provider":
        def broken():
            raise AIProviderError("x")

        monkeypatch.setattr(service, "create_ai_provider", broken)
        asyncio.run(service.run(*spawned.pop()))
        db.expire_all()
    else:
        run_all(db, monkeypatch, spawned, provider)
    assert provider.reviews == []
    assert get(app).json()["messages"][-1]["status"] == "failed"
    assert db.query(AIUsageDB).count() == 0


def test_nothing_is_sent_for_a_work_deleted_while_queued(app, db, graded, spawned, monkeypatch):
    send(app)
    db.delete(db.get(SubmissionDB, SUB))
    db.commit()
    assert run_all(db, monkeypatch, spawned, StubProvider()).reviews == []
    assert db.query(AIUsageDB).count() == 0


@pytest.mark.parametrize("age, released_at_once", [(120, True), (20, False)])
def test_a_check_killed_by_a_restart_is_released(app, db, graded, spawned, monkeypatch, age, released_at_once):
    send(app)
    row = db.query(GradeDisputeDB).one()
    row.created_at = row.created_at - timedelta(seconds=age)
    db.commit()
    seen = []

    async def grace(seconds):
        db.expire_all()
        seen.append((seconds, get_status(db)))

    monkeypatch.setattr(service.asyncio, "sleep", grace)
    asyncio.run(service.release_interrupted())
    db.expire_all()
    assert seen == [(service.RESTART_GRACE_SECONDS, "failed" if released_at_once else "checking")]
    assert get_status(db) == "failed"


def test_the_restart_release_leaves_new_checks_alone(app, db, graded, spawned, monkeypatch):
    async def sent_during_the_grace(seconds):
        db.add(GradeDisputeDB(
            submission_id=SUB, message="m", status="checking", score_before=5,
            created_at=service._now() + timedelta(seconds=1),
        ))
        db.commit()

    monkeypatch.setattr(service.asyncio, "sleep", sent_during_the_grace)
    asyncio.run(service.release_interrupted())
    db.expire_all()
    assert get_status(db) == "checking"


def get_status(db):
    return db.query(GradeDisputeDB).one().status


def test_a_check_that_never_ended_expires(app, db, graded, spawned):
    send(app)
    row = db.query(GradeDisputeDB).one()
    row.created_at = row.created_at - timedelta(seconds=service.stale_after_seconds() + 5)
    db.commit()
    assert send(app).status_code == 202


@pytest.mark.parametrize("message", ["", "  ", "a", "x" * 501])
def test_message_length(app, db, graded, spawned, message):
    assert send(app, message).status_code == 422
    assert db.query(GradeDisputeDB).count() == 0


@pytest.mark.parametrize("fields", [
    {"score": 6},
    {"score": 3, "etap": "etap1"},
    {"status": SubmissionStatus.FAILED, "score": None},
    {"status": SubmissionStatus.PROCESSING, "score": None},
])
def test_grades_that_cannot_be_disputed(app, db, spawned, fields):
    add_submission(db, **fields)
    assert get(app).json()["can_send"] is False
    assert send(app).status_code == 409


def test_somebody_elses_grade_is_404(app, db, spawned):
    db.add(UserDB(id="user-2", google_sub="user-2", email="b@example.com"))
    add_submission(db, user_id="user-2")
    assert get(app).status_code == 404
    assert send(app).status_code == 404
    assert get(app, "/api/submissions/nothere1/dispute").status_code == 404


def test_missing_photo_is_refused_before_any_call(app, db, spawned):
    add_submission(db, images=["user-1/2024/etap2/1/gone.jpg"])
    response = send(app)
    assert response.status_code == 409 and "plików" in response.json()["detail"]
    assert not spawned and db.query(AIUsageDB).count() == 0


def test_private_task_uses_the_text_it_was_graded_against(app, db, spawned, monkeypatch):
    add_submission(
        db, year=None, etap=None, task_number=None, private_task_id=PRIVATE_ID,
        scoring_meta={"task_snapshot": {"title": "Stary", "content": "Stara treść"}},
    )
    send(app)
    [review] = run_all(db, monkeypatch, spawned, StubProvider()).reviews
    assert (review.etap, review.task_title, review.task_content) == (None, "Stary", "Stara treść")


# ----------------------------------------------------------------------- admin


def waiting(app, db, spawned, monkeypatch, **fields):
    """The model kept the grade twice."""
    add_submission(db, **fields)
    for _ in range(2):
        send(app)
        run_all(db, monkeypatch, spawned, StubProvider())
    take_digest_message()
    return get(app).json()["messages"][-1]["id"]


def test_admin_raises_the_grade(admin, db, spawned, monkeypatch):
    dispute_id = waiting(admin, db, spawned, monkeypatch, score=2, scoring_meta={"model": "m"})
    [item] = asyncio.run(call(admin, "GET", "/api/admin/disputes")).json()["disputes"]
    assert item["score_options"] == [5, 6] and item["message"] == MESSAGE and len(item["history"]) == 1
    assert item["submission"]["score"] == 2 and item["submission"]["solution_text"] == "Dowód"

    assert decide(admin, dispute_id, 5).json()["status"] == "approved"

    db.expire_all()
    sub = db.get(SubmissionDB, SUB)
    assert sub.score == 5 and sub.feedback == "Brakuje kroku."
    assert sub.scoring_meta == {"model": "m", "before_dispute": {"score": 2, "issue_type": "none"}}
    body = get(admin).json()
    last = body["messages"][-1]
    assert (body["score"], last["score_before"], last["new_score"], last["by_person"]) == (5, 2, 5, True)
    # A person decided: closed, although 5 is not the maximum
    assert body["can_send"] is False and send(admin).status_code == 409
    assert decide(admin, dispute_id, None).status_code == 409
    assert asyncio.run(call(admin, "GET", "/api/admin/disputes")).json()["disputes"] == []
    latest = asyncio.run(call(admin, "GET", "/api/admin/disputes?waiting=false")).json()["disputes"]
    assert len(latest) == 2 and latest[0]["score_options"] == []


def test_admin_keeps_the_grade_and_the_dispute_is_closed(admin, db, spawned, monkeypatch):
    dispute_id = waiting(admin, db, spawned, monkeypatch)
    assert decide(admin, dispute_id, None).json()["status"] == "rejected"
    body = get(admin).json()
    last = body["messages"][-1]
    assert body["score"] == 5 and last["status"] == "rejected" and last["by_person"] and body["can_send"] is False


@pytest.mark.parametrize("score", [None, 6])
def test_the_student_gets_the_note_of_the_person_who_decided(admin, db, spawned, monkeypatch, score):
    dispute_id = waiting(admin, db, spawned, monkeypatch)
    assert decide(admin, dispute_id, score, note="  Pierwsza część jest dobra.\r\nDopisz przykład. ").status_code == 200
    first, last = get(admin).json()["messages"]
    assert last["note"] == "Pierwsza część jest dobra.\nDopisz przykład."
    assert last["answer"] == "Ocena zostaje." and first["note"] is None
    # The comment of the grade itself stays the grader's
    assert db.get(SubmissionDB, SUB).feedback == "Brakuje kroku."
    latest = asyncio.run(call(admin, "GET", "/api/admin/disputes?waiting=false")).json()["disputes"]
    assert latest[0]["note"] == last["note"]


@pytest.mark.parametrize("extra", [{}, {"note": None}, {"note": " \n "}])
def test_a_decision_needs_no_note(admin, db, spawned, monkeypatch, extra):
    dispute_id = waiting(admin, db, spawned, monkeypatch)
    assert decide(admin, dispute_id, None, **extra).json()["status"] == "rejected"
    assert get(admin).json()["messages"][-1]["note"] is None


@pytest.mark.parametrize("length, code", [(DISPUTE_NOTE_MAX, 200), (DISPUTE_NOTE_MAX + 1, 422)])
def test_a_note_that_is_too_long_decides_nothing(admin, db, spawned, monkeypatch, length, code):
    dispute_id = waiting(admin, db, spawned, monkeypatch)
    response = decide(admin, dispute_id, 6, note="ż" * length)
    assert response.status_code == code
    db.expire_all()
    assert db.get(SubmissionDB, SUB).score == (6 if code == 200 else 5)
    if code == 422:
        assert response.json()["detail"] == service.NOTE_TOO_LONG
        assert get(admin).json()["dispute_state"] == "waiting"


def test_the_note_is_not_logged(admin, db, spawned, monkeypatch, caplog):
    dispute_id = waiting(admin, db, spawned, monkeypatch)
    with caplog.at_level("DEBUG"):
        decide(admin, dispute_id, None, note="Tajna uwaga")
    assert f"[Dispute {dispute_id}] rejected" in caplog.text and "Tajna uwaga" not in caplog.text


@pytest.mark.parametrize("etap, score, wrong", [("etap2", 5, 5), ("etap2", 5, 2), ("etap2", 2, 4), ("etap1", 1, 6)])
def test_admin_can_only_pick_a_higher_score_of_the_stage(admin, db, spawned, monkeypatch, etap, score, wrong):
    dispute_id = waiting(admin, db, spawned, monkeypatch, etap=etap, score=score)
    assert decide(admin, dispute_id, wrong).status_code == 422
    db.expire_all()
    assert db.get(SubmissionDB, SUB).score == score
    assert get(admin).json()["dispute_state"] == "waiting"


def test_a_decision_without_a_score_field_is_refused(admin, db, spawned, monkeypatch):
    dispute_id = waiting(admin, db, spawned, monkeypatch)
    response = asyncio.run(call(admin, "POST", f"/api/admin/disputes/{dispute_id}/decision", json={"accept": True}))
    assert response.status_code == 422 and get(admin).json()["dispute_state"] == "waiting"


@pytest.mark.parametrize("by_person", [False, True])
@pytest.mark.parametrize("fields", [
    {"score": 0, "issue_type": IssueType.INJECTION, "abuse_score": 95, "feedback": "Nie udało się przeanalizować."},
    {"score": 0, "feedback": parse_ai_response("no json here", "Gemini").feedback},
])
def test_a_raise_replaces_a_comment_that_said_the_work_could_not_be_graded(
    admin, db, spawned, monkeypatch, fields, by_person
):
    if by_person:
        decide(admin, waiting(admin, db, spawned, monkeypatch, **fields), 6)
    else:
        add_submission(db, **fields)
        send(admin)
        run_all(db, monkeypatch, spawned, StubProvider(RAISE))
    db.expire_all()
    sub = db.get(SubmissionDB, SUB)
    assert (sub.score, sub.issue_type, sub.abuse_score or 0) == (6, IssueType.NONE, 0)
    assert sub.feedback == (service.PERSON_RAISED_FEEDBACK if by_person else "Masz rację.")
    assert sub.scoring_meta["before_dispute"] == {
        "score": 0, "issue_type": fields.get("issue_type", IssueType.NONE).value, "feedback": fields["feedback"],
    }
    # The admin still sees the comment the student disputed
    items = asyncio.run(call(admin, "GET", "/api/admin/disputes?waiting=false")).json()["disputes"]
    assert items[0]["submission"]["feedback"] == fields["feedback"]


def test_the_admin_sees_the_comment_of_the_grade_that_waits(admin, db, spawned, monkeypatch):
    """Raised from an unreadable 0 to 5 with a new comment, then the 5 is kept twice."""
    add_submission(db, score=0, issue_type=IssueType.INJECTION, feedback="Nie udało się przeanalizować.")
    raised = DisputeResult(raises=True, score=5, answer="Teraz 5, brakuje jednego kroku.")
    for result in (raised, None, None):
        send(admin)
        run_all(db, monkeypatch, spawned, StubProvider(result))
    [item] = asyncio.run(call(admin, "GET", "/api/admin/disputes")).json()["disputes"]
    assert item["score_before"] == 5 and item["submission"]["feedback"] == raised.answer


def test_a_second_raise_keeps_the_first_grade_on_record(app, db, spawned, monkeypatch):
    add_submission(db, score=0, issue_type=IssueType.INJECTION, feedback="Nie udało się przeanalizować.")
    for score in (5, 6):
        assert send(app).status_code == 202
        run_all(db, monkeypatch, spawned, StubProvider(DisputeResult(raises=True, score=score, answer=f"Na {score}.")))
    sub = db.get(SubmissionDB, SUB)
    assert sub.score == 6
    assert sub.scoring_meta["before_dispute"] == {
        "score": 0, "issue_type": "injection", "feedback": "Nie udało się przeanalizować.",
    }


def test_admin_endpoints_are_admin_only(app, db, spawned, monkeypatch):
    dispute_id = waiting(app, db, spawned, monkeypatch)
    assert asyncio.run(call(app, "GET", "/api/admin/disputes")).status_code == 403
    assert decide(app, dispute_id, 6).status_code == 403
    assert db.get(SubmissionDB, SUB).score == 5


def test_admin_access_is_logged(admin, db, spawned, monkeypatch):
    dispute_id = waiting(admin, db, spawned, monkeypatch, user_id=USER_ID)
    # The admin's own data is not an audit event, so somebody else looks
    monkeypatch.setattr(main, "get_current_user", lambda r: {"user_id": "adm", "email": "kid@example.com"})
    asyncio.run(call(admin, "GET", "/api/admin/disputes"))
    decide(admin, dispute_id, 6)
    db.expire_all()
    rows = {(r.resource, r.subject_user_id, r.resource_id) for r in db.query(AdminAccessLogDB)}
    assert rows == {("admin_disputes_list", None, None), ("admin_dispute_decision", USER_ID, SUB)}


# ------------------------------------------------------------------ lists, RODO


def test_history_lists_carry_the_state(app, db, spawned, monkeypatch):
    waiting(app, db, spawned, monkeypatch)
    add_submission(db, id="omj00002", task_number=2)
    assert get(app).json()["dispute_state"] == "waiting"
    items = asyncio.run(call(app, "GET", "/api/my-submissions")).json()["submissions"]
    assert {i["id"]: i["dispute_state"] for i in items} == {SUB: "waiting", "omj00002": None}


def test_messages_are_erased_with_the_account(app, db, graded, spawned):
    send(app)
    erase_user_data(db, USER_ID)
    assert db.query(GradeDisputeDB).count() == 0
