"""Phone reminders about due patterns: the decisions, the daily run and the API."""

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
import requests
from pywebpush import WebPushException
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.db.models import PatternDB, PushSubscriptionDB, ReminderSettingsDB, UserDB
from app.push import routes as push_routes
from app.push import service
from test_pattern_api import (  # noqa: F401 - fixtures
    OTHER_USER_ID,
    USER_ID,
    client,
    create,
    current_user,
    db,
    omj,
    today,
)

APPLE = "https://web.push.apple.com/QGx1c3QtYS10ZXN0LXRva2Vu"
FCM = "https://fcm.googleapis.com/fcm/send/abc123:def"
KEYS = {"p256dh": "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QTpQtUbVlUls0VJXg7A8u-Ts1XbjhazAkj7I99e8QcYP7DkM", "auth": "tBHItJI5svbpez7KI4CCXg"}

OTHER_KEYS = {"p256dh": "B" + "A" * 86, "auth": "Q" * 22}

# 2026-10-20 is a Tuesday, 2026-10-24 a Saturday
TUESDAY = date(2026, 10, 20)
SATURDAY = date(2026, 10, 24)


def at(day: date, hh: int, mm: int) -> datetime:
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=service.WARSAW)


@pytest.fixture
def vapid(monkeypatch):
    monkeypatch.setattr(settings, "vapid_public_key", "BPUBLICKEY")
    monkeypatch.setattr(settings, "vapid_private_key", "private")
    push_routes._last_test.clear()


@pytest.fixture(autouse=True)
def fresh_retries():
    service._retries.clear()


class FakeSender:
    """``during``: called with (call number, user id) while a message is on its way."""

    def __init__(self, result=service.OK, during=None):
        self.result = result
        self.during = during
        self.sent = []

    def __call__(self, subscription, payload):
        self.sent.append((subscription.endpoint, payload))
        if self.during:
            self.during(len(self.sent), subscription.user_id)
        return self.result


def in_parallel(db, action):
    """What another request does and commits, in its own session."""
    other = sessionmaker(bind=db.get_bind())()
    action(other)
    other.commit()
    other.close()


def add_pattern(db, user_id=USER_ID, due=TUESDAY, trigger="Iloczyn kilku kolejnych liczb", category="algebra", **kw):
    pid = f"p{len(db.query(PatternDB).all()):011d}"
    db.add(PatternDB(id=pid, user_id=user_id, trigger=trigger, action="Szukaj podzielności",
                     category=category, skills=[], origin="own", refinement=[], due_on=due, **kw))
    db.commit()
    return pid


def add_device(db, user_id=USER_ID, endpoint=APPLE):
    service.subscribe(db, user_id, endpoint, KEYS["p256dh"], KEYS["auth"])


class TestDecisions:
    @pytest.mark.parametrize("count,phrase", [
        (1, "1 wzorzec czeka"), (2, "2 wzorce czekają"), (4, "4 wzorce czekają"),
        (5, "5 wzorców czeka"), (12, "12 wzorców czeka"), (22, "22 wzorce czekają"),
        (25, "25 wzorców czeka"),
    ])
    def test_polish_plural(self, count, phrase):
        assert service.waiting_phrase(count) == phrase

    def test_payload_has_trigger_and_opens_review(self):
        payload = service.reminder_payload(3, "  Iloczyn\n kolejnych   liczb ")
        assert payload["title"] == "Powtórka wzorców"
        assert payload["body"] == "3 wzorce czekają na powtórkę. Na początek: „Iloczyn kolejnych liczb”"
        assert payload["url"] == "/wzorce/powtorka"

    def test_long_trigger_is_cut(self):
        body = service.reminder_payload(1, "x" * 200)["body"]
        assert body.endswith("…”") and len(body) < 140

    @pytest.mark.parametrize("endpoint,ok", [
        (APPLE, True), (FCM, True),
        ("https://updates.push.services.mozilla.com/wpush/v2/x", True),
        ("https://db5p.notify.windows.com/w/?token=x", True),
        ("https://api.push.apple.com/x", True),
        ("http://fcm.googleapis.com/fcm/send/x", False),
        ("https://fcm.googleapis.com:8443/x", False),
        ("https://user:pw@fcm.googleapis.com/x", False),
        ("https://evil.example/fcm.googleapis.com", False),
        ("https://fcm.googleapis.com.evil.example/x", False),
        ("https://localhost/x", False),
        ("https://169.254.169.254/latest", False),
        # Read as an allowed host by urlsplit, as another one by the library that sends
        ("https://evil.example\\.push.apple.com/x", False),
        ("https://127.0.0.1\\.push.apple.com/x", False),
        ("https://evil.example\\@web.push.apple.com/x", False),
        ("https://web.push.\tapple.com/x", False),
        (" https://web.push.apple.com/x", False),
        ("https://web.push.apple.com/x\n", False),
        ("https://evil.example%2f.push.apple.com/x", False),
        ("https://.push.apple.com/x", False),
        ("https://\uff57eb.push.apple.com/x", False),
        ("https://WEB.push.apple.com/x", True),
        ("https://web.push.apple.com:443/x", True),
        ("https://fcm.googleapis.com/" + "x" * 1100, False),
        ("", False),
    ])
    def test_endpoint_allowlist(self, endpoint, ok):
        assert service.valid_endpoint(endpoint) is ok

    @pytest.mark.parametrize("value,ok", [
        ("16:30", True), ("06:00", True), ("21:00", True), ("05:55", False),
        ("21:05", False), ("16:31", False), ("7:00", False), ("24:00", False), ("ab:cd", False),
    ])
    def test_slots(self, value, ok):
        assert (service.parse_slot(value) is not None) is ok

    def test_weekday_and_weekend_slots(self):
        args = (service.DEFAULT_WEEKDAY_TIME, service.DEFAULT_WEEKEND_TIME, None)
        assert not service.should_run(at(TUESDAY, 16, 29), *args)
        assert service.should_run(at(TUESDAY, 16, 30), *args)
        assert service.should_run(at(TUESDAY, 21, 29), *args)
        assert not service.should_run(at(TUESDAY, 21, 30), *args)
        # The latest slot one can pick still fires
        assert service.should_run(at(TUESDAY, 21, 0), "21:00", "21:00", None)
        assert service.should_run(at(SATURDAY, 10, 0), *args)
        assert not service.should_run(at(SATURDAY, 9, 59), *args)
        assert not service.should_run(at(TUESDAY, 17, 0), "16:30", "10:00", TUESDAY)


class TestSend:
    @pytest.fixture
    def posted(self, monkeypatch, vapid):
        calls = []
        monkeypatch.setattr("pywebpush.webpush", lambda **kw: calls.append(kw["subscription_info"]["endpoint"]))
        return calls

    def test_posts_to_the_push_service(self, db, posted):
        add_device(db)
        assert service.send(db.query(PushSubscriptionDB).one(), service.TEST_PAYLOAD) == service.OK
        assert posted == [APPLE]

    def test_a_saved_address_that_is_not_allowed_is_forgotten_unsent(self, db, posted):
        """Saved before the check got stricter."""
        add_device(db, endpoint="https://evil.example\\.push.apple.com/x")
        devices = service.live_device_ids(db, db.get(UserDB, USER_ID))
        counts = service.deliver(db, USER_ID, devices, service.TEST_PAYLOAD, service.send)
        assert posted == [] and counts[service.GONE] == 1
        assert db.query(PushSubscriptionDB).count() == 0


    @pytest.mark.parametrize("code, result", [
        (400, service.REFUSED), (401, service.REFUSED), (403, service.REFUSED), (413, service.REFUSED),
        (404, service.GONE), (410, service.GONE),
        (408, service.FAILED), (429, service.FAILED), (500, service.FAILED), (503, service.FAILED),
    ])
    def test_a_refusal_differs_from_an_outage(self, db, vapid, monkeypatch, code, result):
        def answer(**kw):
            raise WebPushException("x", response=SimpleNamespace(status_code=code))

        monkeypatch.setattr("pywebpush.webpush", answer)
        add_device(db)
        assert service.send(db.query(PushSubscriptionDB).one(), service.TEST_PAYLOAD) == result

    @pytest.mark.parametrize("error, result", [
        (requests.ConnectionError(), service.FAILED),
        (requests.Timeout(), service.FAILED),
        # Ours: an unusable device key or VAPID key fails the same way every time
        (ValueError("not on the curve"), service.REFUSED),
        (WebPushException("VAPID dict missing 'private_key'"), service.REFUSED),
    ])
    def test_no_connection_is_an_outage_a_bad_key_is_not(self, db, vapid, monkeypatch, error, result):
        def answer(**kw):
            raise error

        monkeypatch.setattr("pywebpush.webpush", answer)
        add_device(db)
        assert service.send(db.query(PushSubscriptionDB).one(), service.TEST_PAYLOAD) == result


class TestRetries:
    @staticmethod
    def evening(db, sender, day=TUESDAY):
        """The loop's passes from the slot to the end of the day; the minutes with a message."""
        minutes = []
        for minute in range(5 * 60):
            before = len(sender.sent)
            service.run_reminders(db, at(day, 16, 30) + timedelta(minutes=minute), sender)
            if len(sender.sent) > before:
                minutes.append(minute)
        return minutes

    def test_a_refused_device_is_tried_once_a_day(self, db):
        add_pattern(db)
        add_device(db)
        sender = FakeSender(service.REFUSED)
        assert self.evening(db, sender) == [0]
        assert self.evening(db, sender, TUESDAY + timedelta(days=1)) == [0]
        # Our keys may be the reason, so the device is kept
        assert db.query(PushSubscriptionDB).count() == 1

    def test_an_outage_is_retried_less_and_less_often(self, db):
        add_pattern(db)
        add_device(db)
        assert self.evening(db, FakeSender(service.FAILED)) == [
            0, 1, 3, 7, 15, 31, 63, 123, 183, 243,
            295,  # 21:25, the last try: another hour would be past LATEST_SEND
        ]
        # The next day starts over
        assert self.evening(db, FakeSender(service.FAILED), TUESDAY + timedelta(days=1))[:3] == [0, 1, 3]

    def test_a_device_switched_on_again_does_not_inherit_the_wait(self, db):
        add_pattern(db)
        add_device(db)
        for minute in (0, 1, 3, 7):
            service.run_reminders(db, at(TUESDAY, 16, 30 + minute), FakeSender(service.FAILED))
        add_device(db, endpoint=FCM)
        sender = FakeSender()
        service.run_reminders(db, at(TUESDAY, 16, 38), sender)
        assert FCM in {endpoint for endpoint, _ in sender.sent}

    def test_an_error_before_sending_does_not_use_up_the_day(self, db, monkeypatch):
        add_pattern(db)
        add_device(db)

        def broken(*args):
            raise RuntimeError("connection lost")

        with monkeypatch.context() as m:
            m.setattr(service, "live_device_ids", broken)
            assert service.run_reminders(db, at(TUESDAY, 16, 30), FakeSender()) == 0
        assert service.run_reminders(db, at(TUESDAY, 16, 31), FakeSender()) == 1

    def test_the_reminder_arrives_once_after_an_outage(self, db):
        add_pattern(db)
        add_device(db)
        for minute in (0, 1):
            service.run_reminders(db, at(TUESDAY, 16, 30 + minute), FakeSender(service.FAILED))
        sender = FakeSender()
        assert len(self.evening(db, sender)) == 1
        assert service._retries == {}


class TestMeanwhile:
    """Somebody switches a device off, or leaves, while messages are being sent."""

    def test_a_device_switched_off_after_its_message(self, db):
        add_pattern(db)
        for endpoint in (APPLE, FCM):
            add_device(db, endpoint=endpoint)

        def during(call, user_id):
            if call == 2:
                in_parallel(db, lambda s: service.unsubscribe(s, USER_ID, sender.sent[0][0]))

        sender = FakeSender(during=during)
        assert service.run_reminders(db, at(TUESDAY, 17, 0), sender) == 1
        [left] = db.query(PushSubscriptionDB).all()
        assert left.endpoint == sender.sent[1][0] and left.last_success_at is not None

    def test_a_device_switched_off_before_its_message_gets_none(self, db):
        add_pattern(db)
        for endpoint in (APPLE, FCM):
            add_device(db, endpoint=endpoint)

        def during(call, user_id):
            other = ({APPLE, FCM} - {sender.sent[0][0]}).pop()
            in_parallel(db, lambda s: service.unsubscribe(s, USER_ID, other))

        sender = FakeSender(during=during)
        assert service.run_reminders(db, at(TUESDAY, 17, 0), sender) == 1
        assert len(sender.sent) == 1

    @pytest.mark.parametrize("change", [
        # The same browser on a shared phone, now signed in to another account
        lambda s, endpoint: add_device(s, OTHER_USER_ID, endpoint),
        # A password reset
        lambda s, endpoint: setattr(s.get(UserDB, USER_ID), "session_version", 1),
    ])
    def test_a_device_no_longer_of_this_session_gets_none(self, db, change):
        add_pattern(db)
        for endpoint in (APPLE, FCM):
            add_device(db, endpoint=endpoint)

        def during(call, user_id):
            if call == 1:
                other = ({APPLE, FCM} - {sender.sent[0][0]}).pop()
                in_parallel(db, lambda s: change(s, other))

        sender = FakeSender(during=during)
        service.deliver(db, USER_ID, service.live_device_ids(db, db.get(UserDB, USER_ID)), {}, sender)
        assert len(sender.sent) == 1

    @pytest.fixture
    def two_users(self, db):
        for user_id, endpoint in ((USER_ID, APPLE), (OTHER_USER_ID, FCM)):
            add_pattern(db, user_id=user_id)
            add_device(db, user_id, endpoint)

    def test_an_account_deleted_meanwhile_does_not_stop_the_others(self, db, two_users):
        def during(call, user_id):
            if call == 1:
                in_parallel(db, lambda s: s.delete(s.get(UserDB, user_id)))

        sender = FakeSender(during=during)
        service.run_reminders(db, at(TUESDAY, 17, 0), sender)
        assert {endpoint for endpoint, _ in sender.sent} == {APPLE, FCM}

    def test_an_error_for_one_user_does_not_stop_the_others(self, db, two_users, caplog):
        def during(call, user_id):
            if call == 1:
                raise RuntimeError("Tajne dane")

        sender = FakeSender(during=during)
        assert service.run_reminders(db, at(TUESDAY, 17, 0), sender) == 1
        assert len(sender.sent) == 2
        assert "RuntimeError" in caplog.text and "Tajne dane" not in caplog.text


class TestDailyRun:
    def test_sends_once_a_day_when_due(self, db):
        add_pattern(db, due=TUESDAY - timedelta(days=2), trigger="Najstarszy")
        add_pattern(db, trigger="Drugi", category="geometria")
        add_device(db)
        sender = FakeSender()
        assert service.run_reminders(db, at(TUESDAY, 16, 31), sender) == 1
        assert sender.sent == [(APPLE, service.reminder_payload(2, "Najstarszy"))]
        assert service.run_reminders(db, at(TUESDAY, 18, 0), sender) == 0
        assert len(sender.sent) == 1
        assert db.get(PushSubscriptionDB, 1).last_success_at is not None

    def test_nothing_before_slot_and_after_latest(self, db):
        add_pattern(db)
        add_device(db)
        sender = FakeSender()
        service.run_reminders(db, at(TUESDAY, 16, 0), sender)
        service.run_reminders(db, at(TUESDAY, 21, 45), sender)
        assert sender.sent == []

    def test_nothing_when_nothing_due(self, db):
        add_pattern(db, due=TUESDAY + timedelta(days=1))
        add_pattern(db, archived_at=datetime(2026, 10, 1))
        add_device(db)
        sender = FakeSender()
        service.run_reminders(db, at(TUESDAY, 17, 0), sender)
        assert sender.sent == []
        # The day is spent: a pattern becoming due later today does not trigger a second look
        assert db.get(ReminderSettingsDB, USER_ID).last_run_on == TUESDAY

    def test_custom_times(self, db):
        add_pattern(db, due=SATURDAY)
        add_device(db)
        service.save_times(db, USER_ID, "16:30", "08:00")
        sender = FakeSender()
        service.run_reminders(db, at(SATURDAY, 8, 5), sender)
        assert len(sender.sent) == 1

    def test_users_without_devices_are_skipped(self, db):
        add_pattern(db)
        sender = FakeSender()
        service.run_reminders(db, at(TUESDAY, 17, 0), sender)
        assert sender.sent == [] and db.get(ReminderSettingsDB, USER_ID) is None

    def test_gone_device_is_forgotten(self, db):
        add_pattern(db)
        add_device(db)
        service.run_reminders(db, at(TUESDAY, 17, 0), FakeSender(service.GONE))
        assert db.query(PushSubscriptionDB).count() == 0

    def test_only_own_patterns(self, db):
        add_pattern(db, user_id=OTHER_USER_ID)
        add_device(db)
        sender = FakeSender()
        service.run_reminders(db, at(TUESDAY, 17, 0), sender)
        assert sender.sent == []


class TestSubscriptions:
    def test_shared_device_moves_to_new_account(self, db):
        add_device(db, USER_ID)
        add_device(db, OTHER_USER_ID)
        rows = db.query(PushSubscriptionDB).all()
        assert [r.user_id for r in rows] == [OTHER_USER_ID]

    def test_cap_drops_oldest(self, db):
        for i in range(service.MAX_SUBSCRIPTIONS_PER_USER + 2):
            add_device(db, endpoint=f"{FCM}{i}")
        endpoints = {r.endpoint for r in db.query(PushSubscriptionDB).all()}
        assert len(endpoints) == service.MAX_SUBSCRIPTIONS_PER_USER
        assert f"{FCM}0" not in endpoints and f"{FCM}11" in endpoints

    @staticmethod
    def just_before_insert(db, action):
        """The other request commits between our SELECT and our INSERT."""
        event.listen(db, "before_flush", lambda *_: in_parallel(db, action), once=True)

    def test_the_same_device_registered_twice_at_once(self, db):
        self.just_before_insert(db, lambda s: add_device(s))
        add_device(db)
        assert db.query(PushSubscriptionDB).one().user_id == USER_ID

    def test_registered_at_once_by_an_account_without_its_keys(self, db):
        self.just_before_insert(db, lambda s: add_device(s, OTHER_USER_ID))
        with pytest.raises(service.EndpointTaken):
            service.subscribe(db, USER_ID, APPLE, OTHER_KEYS["p256dh"], OTHER_KEYS["auth"])
        assert db.query(PushSubscriptionDB).one().user_id == OTHER_USER_ID

    def test_times_saved_twice_at_once(self, db):
        self.just_before_insert(db, lambda s: service.save_times(s, USER_ID, "17:00", "09:00"))
        service.save_times(db, USER_ID, "18:00", "11:00")
        assert service.times_for(db, USER_ID).weekday_time == "18:00"

    def test_deleted_with_account(self, db):
        add_device(db)
        service.save_times(db, USER_ID, "17:00", "10:00")
        db.delete(db.get(UserDB, USER_ID))
        db.commit()
        assert db.query(PushSubscriptionDB).count() == 0
        assert db.query(ReminderSettingsDB).count() == 0


class TestApi:
    def test_config_disabled_without_keys(self, client, monkeypatch):
        monkeypatch.setattr(settings, "vapid_public_key", None)
        body = client.get("/api/push/config").json()
        assert body["enabled"] is False and body["public_key"] is None
        assert client.post("/api/push/subscriptions", json={"endpoint": APPLE, "keys": KEYS}).status_code == 503

    def test_subscribe_settings_unsubscribe(self, client, vapid):
        body = client.get("/api/push/config").json()
        assert body == {"enabled": True, "public_key": "BPUBLICKEY", "weekday_time": "16:30",
                        "weekend_time": "10:00", "devices": 0}
        assert client.post("/api/push/subscriptions", json={"endpoint": APPLE, "keys": KEYS}).json()["devices"] == 1
        saved = client.put("/api/push/settings", json={"weekday_time": "17:15", "weekend_time": "09:00"}).json()
        assert (saved["weekday_time"], saved["weekend_time"]) == ("17:15", "09:00")
        assert client.post("/api/push/subscriptions/delete", json={"endpoint": APPLE}).json()["devices"] == 0

    def test_rejects_foreign_endpoint_and_bad_keys(self, client, vapid):
        r = client.post("/api/push/subscriptions", json={"endpoint": "https://evil.example/x", "keys": KEYS})
        assert r.status_code == 400
        for keys in ({"p256dh": "a b", "auth": "x"}, {"p256dh": "AAAA", "auth": KEYS["auth"]},
                     {"p256dh": KEYS["p256dh"], "auth": "AAAA"}):
            r = client.post("/api/push/subscriptions", json={"endpoint": APPLE, "keys": keys})
            assert r.status_code == 400, keys

    def test_rejects_bad_time(self, client, vapid):
        r = client.put("/api/push/settings", json={"weekday_time": "23:00", "weekend_time": "10:00"})
        assert r.status_code == 422

    def test_cannot_unsubscribe_someone_elses_device(self, client, db, vapid):
        add_device(db, OTHER_USER_ID)
        client.post("/api/push/subscriptions/delete", json={"endpoint": APPLE})
        assert db.query(PushSubscriptionDB).count() == 1

    def test_test_notification(self, client, db, vapid, monkeypatch):
        sender = FakeSender()
        monkeypatch.setattr(service, "send", sender)
        assert client.post("/api/push/test").status_code == 409
        add_device(db)
        assert client.post("/api/push/test").json() == {"sent": 1, "failed": 0}
        assert sender.sent[0][1] == service.TEST_PAYLOAD
        assert client.post("/api/push/test").status_code == 429

    def test_test_notification_reports_a_refusal(self, client, db, vapid, monkeypatch):
        monkeypatch.setattr(service, "send", FakeSender(service.REFUSED))
        add_device(db)
        assert client.post("/api/push/test").json() == {"sent": 0, "failed": 1}


class TestSecurityFixes:
    def test_endpoint_of_another_account_needs_its_keys(self, db):
        add_device(db, OTHER_USER_ID)
        with pytest.raises(service.EndpointTaken):
            service.subscribe(db, USER_ID, APPLE, OTHER_KEYS["p256dh"], OTHER_KEYS["auth"])
        assert db.query(PushSubscriptionDB).one().user_id == OTHER_USER_ID

    def test_api_answers_409_for_a_foreign_endpoint(self, client, db, vapid):
        add_device(db, OTHER_USER_ID)
        r = client.post("/api/push/subscriptions",
                        json={"endpoint": APPLE, "keys": OTHER_KEYS})
        assert r.status_code == 409

    def test_password_reset_silences_old_devices(self, db):
        add_pattern(db)
        add_device(db)
        db.get(UserDB, USER_ID).session_version += 1
        db.commit()
        sender = FakeSender()
        service.run_reminders(db, at(TUESDAY, 17, 0), sender)
        assert sender.sent == [] and db.query(PushSubscriptionDB).count() == 0

    def test_pending_account_gets_nothing(self, db):
        add_pattern(db)
        add_device(db)
        db.get(UserDB, USER_ID).status = "pending_parent"
        db.commit()
        sender = FakeSender()
        service.run_reminders(db, at(TUESDAY, 17, 0), sender)
        assert sender.sent == []


class TestReviewFixes:
    def test_ttl_ends_before_night(self):
        assert service.ttl_seconds(at(TUESDAY, 12, 0)) == service.TTL_SECONDS
        assert service.ttl_seconds(at(TUESDAY, 21, 0)) == 60 * 60
        assert service.ttl_seconds(at(TUESDAY, 23, 0)) == 60

    def test_all_failed_is_retried_next_run(self, db):
        add_pattern(db)
        add_device(db)
        service.run_reminders(db, at(TUESDAY, 16, 30), FakeSender(service.FAILED))
        sender = FakeSender()
        service.run_reminders(db, at(TUESDAY, 16, 31), sender)
        assert len(sender.sent) == 1

    def test_relinked_device_survives_the_cap(self, db):
        add_device(db, OTHER_USER_ID, endpoint=f"{FCM}old")
        for i in range(service.MAX_SUBSCRIPTIONS_PER_USER):
            add_device(db, endpoint=f"{FCM}{i}")
        add_device(db, endpoint=f"{FCM}old")  # same keys: the shared phone moves here
        endpoints = {r.endpoint for r in service.subscriptions_of(db, USER_ID)}
        assert f"{FCM}old" in endpoints and len(endpoints) == service.MAX_SUBSCRIPTIONS_PER_USER
