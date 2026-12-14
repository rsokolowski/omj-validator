"""Re-sending a graded solution, and a photo sent for another task (app/resubmission.py).

Seen in production: the same photo was graded 5 points one day and 2 the next,
and one photo went to three different tasks. Both are caught before a daily slot
is reserved.
"""

import io
from datetime import datetime, timezone

import httpx
import pytest
from PIL import Image

from app.db.models import PrivateTaskDB, SubmissionDB, SubmissionStatus
from app.uploads import SUBMISSION_TEXT_MIN_CHARS

# Fixtures: db (sqlite + user + private task), started (fake grading), app
from tests.test_submission_reservation import (  # noqa: F401
    PRIVATE_ID,
    PRIVATE_URL,
    USER_ID,
    app,
    db,
    started,
)

OMJ_URL = "/task/2024/etap2/1/submit"
OTHER_OMJ_URL = "/task/2023/etap2/1/submit"
TEXT = "Niech $n = 2k$. Wtedy $n^2 = 4k^2$, więc $4 \\mid n^2$, co kończy dowód."


def jpeg(color: str) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buffer, "JPEG")
    return buffer.getvalue()


PAGE_1 = jpeg("white")
PAGE_2 = jpeg("gray")


async def post(app, url: str, photos: list[bytes] = (), text: str | None = None, confirm: bool = False):
    data = {}
    if text is not None:
        data["solution_text"] = text
    if confirm:
        data["confirm_other_task"] = "1"
    files = [("images", (f"{i}.jpg", photo, "image/jpeg")) for i, photo in enumerate(photos)]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(url, files=files or None, data=data)


def grade_all(db, score: int = 5):
    """What the grading worker would do: every pending row becomes COMPLETED."""
    for row in db.query(SubmissionDB).filter(SubmissionDB.status == SubmissionStatus.PENDING):
        row.status = SubmissionStatus.COMPLETED
        row.score = score
        row.timestamp = datetime(2026, 12, 13, 19, 0)
    db.commit()


def rows(db) -> int:
    return db.query(SubmissionDB).count()


@pytest.mark.asyncio
async def test_same_photo_same_task_is_refused_without_a_slot(app, db, started):
    assert (await post(app, OMJ_URL, [PAGE_1])).status_code == 200
    grade_all(db, score=5)

    response = await post(app, OMJ_URL, [PAGE_1])

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "already_graded"
    assert "13.12.2026 (5/6 pkt)" in body["error"]
    assert rows(db) == 1 and len(started) == 1


@pytest.mark.asyncio
async def test_hashes_are_stored_and_the_saved_photo_is_whole(app, db, started):
    assert (await post(app, OMJ_URL, [PAGE_1])).status_code == 200
    row = db.query(SubmissionDB).one()
    assert len(row.photo_hashes) == 1 and len(row.photo_hashes[0]) == 64
    # Fingerprinting rewound the upload: the sanitized photo decodes
    with Image.open(started[0]["image_paths"][0]) as img:
        assert img.size == (64, 48)


@pytest.mark.asyncio
async def test_page_order_does_not_matter(app, db, started):
    assert (await post(app, OMJ_URL, [PAGE_1, PAGE_2])).status_code == 200
    grade_all(db)
    assert (await post(app, OMJ_URL, [PAGE_2, PAGE_1])).json()["code"] == "already_graded"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second",
    [
        {"photos": [PAGE_1, PAGE_2]},  # a page added
        {"photos": [PAGE_2]},  # a new photo
        {"photos": [PAGE_1], "text": TEXT},  # same photo, text added
    ],
)
async def test_a_changed_solution_is_graded(app, db, started, second):
    assert (await post(app, OMJ_URL, [PAGE_1])).status_code == 200
    grade_all(db)
    assert (await post(app, OMJ_URL, **second)).status_code == 200
    assert len(started) == 2


@pytest.mark.asyncio
async def test_a_failed_submission_can_be_sent_again(app, db, started):
    assert (await post(app, OMJ_URL, [PAGE_1])).status_code == 200
    db.query(SubmissionDB).one().status = SubmissionStatus.FAILED
    db.commit()
    assert (await post(app, OMJ_URL, [PAGE_1])).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [SubmissionStatus.PENDING, SubmissionStatus.PROCESSING])
async def test_same_photo_while_still_grading_is_refused(app, db, started, status):
    assert (await post(app, OMJ_URL, [PAGE_1])).status_code == 200
    db.query(SubmissionDB).one().status = status
    db.commit()
    response = await post(app, OMJ_URL, [PAGE_1])
    assert response.status_code == 409
    assert response.json()["code"] == "already_grading"
    assert rows(db) == 1


@pytest.mark.asyncio
async def test_a_stale_pending_row_does_not_block(app, db, started):
    """A worker that died leaves the row PENDING; past the grading timeout it is no longer in flight."""
    assert (await post(app, OMJ_URL, [PAGE_1])).status_code == 200
    row = db.query(SubmissionDB).one()
    row.timestamp = datetime(2026, 1, 1)
    db.commit()
    assert (await post(app, OMJ_URL, [PAGE_1])).status_code == 200


@pytest.mark.asyncio
async def test_same_text_only_solution_is_refused(app, db, started):
    assert (await post(app, OMJ_URL, text=TEXT)).status_code == 200
    grade_all(db)
    assert (await post(app, OMJ_URL, text=TEXT + "  ")).json()["code"] == "already_graded"


@pytest.mark.asyncio
async def test_photo_from_another_task_asks_first(app, db, started):
    assert (await post(app, OTHER_OMJ_URL, [PAGE_1])).status_code == 200
    grade_all(db)

    response = await post(app, OMJ_URL, [PAGE_1])
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "photo_from_other_task"
    assert "zadania 1 z II etapu (2023)" in body["error"]
    assert rows(db) == 1

    assert (await post(app, OMJ_URL, [PAGE_1], confirm=True)).status_code == 200
    assert rows(db) == 2


@pytest.mark.asyncio
async def test_photo_from_omj_sent_to_private_task(app, db, started):
    assert (await post(app, OMJ_URL, [PAGE_1])).status_code == 200
    grade_all(db)
    body = (await post(app, PRIVATE_URL, [PAGE_1])).json()
    assert body["code"] == "photo_from_other_task"
    assert "zadania 1 z II etapu (2024)" in body["error"]


@pytest.mark.asyncio
async def test_private_task_repeat_and_label(app, db, started):
    assert (await post(app, PRIVATE_URL, [PAGE_1])).status_code == 200
    grade_all(db)
    assert (await post(app, PRIVATE_URL, [PAGE_1])).json()["code"] == "already_graded"
    body = (await post(app, OMJ_URL, [PAGE_1])).json()
    assert body["code"] == "photo_from_other_task"
    assert "„T” z Moich zadań" in body["error"]


@pytest.mark.asyncio
async def test_rows_without_hashes_never_match(app, db, started):
    db.add(SubmissionDB(
        id="legacy01", user_id=USER_ID, year="2024", etap="etap2", task_number=1,
        status=SubmissionStatus.COMPLETED, images=["old.jpg"], score=6,
        timestamp=datetime(2026, 11, 1, tzinfo=timezone.utc),
    ))
    db.commit()
    assert (await post(app, OMJ_URL, [PAGE_1])).status_code == 200


@pytest.mark.asyncio
async def test_too_short_text_alone_is_refused(app, db, started):
    response = await post(app, OMJ_URL, text="GDZIE TY WIDZISZ TE BLEDY")
    assert response.status_code == 400
    assert f"co najmniej {SUBMISSION_TEXT_MIN_CHARS} znaków" in response.json()["error"]
    assert rows(db) == 0
    # A short note next to a photo is fine
    assert (await post(app, OMJ_URL, [PAGE_1], text="Rysunek obok")).status_code == 200
