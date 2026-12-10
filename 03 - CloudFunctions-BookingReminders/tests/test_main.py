"""Tests for the booking-reminder handler (main.py).

Stdlib + the two local fakes only — no GCP imports, no network, no
credentials. The handler is exercised through ``run_reminders``
(direct, no HTTP object) and through the HTTP entry point with a
minimal fake request. Run:  python -m pytest tests/test_main.py -v
"""

import json
from datetime import datetime, timedelta, timezone

import main
import reminders

NOW = datetime(2026, 12, 11, 9, 0, 0, tzinfo=timezone.utc)


def booking(id, hours_away, **overrides):
    data = {
        "id": id,
        "patient_name": f"Patient {id}",
        "contact": f"{id}@example.com",
        "service": "Physio — follow-up",
        "start_time": (NOW + timedelta(hours=hours_away)).isoformat(),
        "status": "confirmed",
    }
    data.update(overrides)
    return data


def test_sends_due_reminders_and_skips_the_rest():
    store = main.InMemoryStore(
        [
            booking("bk-24h", 20),  # due 24h
            booking("bk-2h", 1),  # due 2h
            booking("bk-early", 30),  # too early — list_upcoming drops it
            booking("bk-cancelled", 5, status="cancelled"),  # skip
        ]
    )
    publisher = main.LocalPublisher()
    summary = main.run_reminders(NOW, store, publisher)
    assert summary["sent"] == 2
    assert summary["skipped"] == 1
    assert summary["errors"] == 0
    assert summary["skip_reasons"] == {"cancelled": 1}
    assert len(publisher.published) == 2
    windows = {p["booking_id"]: p["window"] for p in publisher.published}
    assert windows == {"bk-24h": "24h", "bk-2h": "2h"}
    # The same dicts are recorded in the store — publish and record agree.
    assert set(store.recorded) == {"bk-24h__24h", "bk-2h__2h"}
    assert store.recorded["bk-24h__24h"]["window"] == "24h"


def test_second_run_sends_nothing():
    store = main.InMemoryStore([booking("bk-001", 20)])
    publisher = main.LocalPublisher()
    assert main.run_reminders(NOW, store, publisher)["sent"] == 1
    second = main.run_reminders(NOW, store, publisher)
    assert second["sent"] == 0
    assert second["skipped"] == 1
    assert second["skip_reasons"] == {"already-sent": 1}
    assert len(publisher.published) == 1


def test_empty_bookings_sends_nothing():
    store = main.InMemoryStore([])
    publisher = main.LocalPublisher()
    assert main.run_reminders(NOW, store, publisher) == {
        "sent": 0,
        "skipped": 0,
        "errors": 0,
        "skip_reasons": {},
    }


def test_bad_booking_does_not_abort_run():
    store = main.InMemoryStore(
        [
            booking("bk-good", 20),
            booking("bk-bad", 20, start_time="not a time"),
            booking("bk-good2", 1),
        ]
    )
    publisher = main.LocalPublisher()
    summary = main.run_reminders(NOW, store, publisher)
    assert summary["sent"] == 2
    assert summary["errors"] == 0
    # The unparseable booking is dropped by list_upcoming, so the
    # run still completes for the good ones.
    assert {p["booking_id"] for p in publisher.published} == {
        "bk-good",
        "bk-good2",
    }


def test_publish_failure_counts_as_error_and_retries_next_run():
    class FailingPublisher(main.ReminderPublisher):
        def publish(self, reminder):
            raise RuntimeError("pubsub unavailable")

    store = main.InMemoryStore([booking("bk-001", 20)])
    summary = main.run_reminders(NOW, store, FailingPublisher())
    assert summary == {
        "sent": 0,
        "skipped": 0,
        "errors": 1,
        "skip_reasons": {},
    }
    # Nothing recorded, so the next run retries it.
    assert store.recorded == {}
    publisher = main.LocalPublisher()
    retry = main.run_reminders(NOW, store, publisher)
    assert retry["sent"] == 1
    assert len(publisher.published) == 1


def test_record_failure_counts_as_error():
    class FailingStore(main.InMemoryStore):
        def record_reminder(self, reminder):
            raise RuntimeError("firestore unavailable")

    store = FailingStore([booking("bk-001", 20)])
    publisher = main.LocalPublisher()
    summary = main.run_reminders(NOW, store, publisher)
    assert summary["errors"] == 1
    assert summary["sent"] == 0


def test_inmemory_list_upcoming_window():
    store = main.InMemoryStore(
        [
            booking("bk-in", 24),
            booking("bk-out", 25),
            booking("bk-past", -1),
            booking("bk-bad", 5, start_time="garbage"),
        ]
    )
    ids = {b["id"] for b in store.list_upcoming(NOW)}
    # Exactly 24h away is in; 25h, past, and unparseable are out.
    assert ids == {"bk-in"}


def test_local_publisher_returns_ids_and_copies():
    publisher = main.LocalPublisher()
    reminder = reminders.build_reminder(booking("bk-001", 20), "24h", NOW)
    assert publisher.publish(reminder) == "local-1"
    assert publisher.publish(reminder) == "local-2"
    publisher.published[0]["window"] = "tampered"
    assert publisher.published[0]["window"] == "tampered"
    # The stored copy is independent of the caller's dict.
    assert reminder["window"] == "24h"


class _FakeRequest:
    """Minimal stand-in for a functions-framework HTTP request."""

    headers = {}
    remote_addr = "127.0.0.1"


def test_http_entry_point_returns_json_summary():
    # The HTTP entry point uses the real wall clock, so the booking
    # must be relative to now — not to the fixed NOW above.
    live = booking("bk-001", 20)
    live["start_time"] = (
        datetime.now(timezone.utc) + timedelta(hours=20)
    ).isoformat()
    store = main.InMemoryStore([live])
    publisher = main.LocalPublisher()
    body, status, headers = main.send_booking_reminders(
        _FakeRequest(), store=store, publisher=publisher
    )
    assert status == 200
    assert headers == {"Content-Type": "application/json"}
    assert json.loads(body)["sent"] == 1


def test_pubsub_publisher_uses_lazy_client():
    """PubSubPublisher with an injected fake client never imports GCP libs."""

    class FakeFuture:
        def result(self):
            return "msg-123"

    class FakePublisher:
        def __init__(self):
            self.calls = []

        def topic_path(self, project, topic):
            return f"projects/{project}/topics/{topic}"

        def publish(self, topic_path, data):
            self.calls.append((topic_path, data))
            return FakeFuture()

    fake = FakePublisher()
    publisher = main.PubSubPublisher(client=fake, project="test-project")
    reminder = reminders.build_reminder(booking("bk-001", 20), "24h", NOW)
    assert publisher.publish(reminder) == "msg-123"
    topic_path, data = fake.calls[0]
    assert topic_path == "projects/test-project/topics/booking-reminders"
    assert json.loads(data)["reminder_key"] == "bk-001__24h"


def test_firestore_store_uses_lazy_client():
    """FirestoreStore with an injected fake client never imports GCP libs."""

    class FakeDoc:
        def __init__(self, id, data):
            self.id = id
            self._data = data

        def to_dict(self):
            return dict(self._data)

    class FakeDocRef:
        def __init__(self, store, key):
            self._store = store
            self._key = key

        def get(self):
            exists = self._key in self._store

            class Snap:
                pass

            snap = Snap()
            snap.exists = exists
            return snap

        def set(self, data):
            self._store[self._key] = data

    class FakeCollection:
        def __init__(self, docs, store):
            self._docs = docs
            self._store = store

        def where(self, *args):
            return self

        def stream(self):
            return [FakeDoc(d["id"], d) for d in self._docs]

        def document(self, key):
            return FakeDocRef(self._store, key)

    class FakeFirestore:
        def __init__(self):
            self._reminders = {}
            self._docs = [
                {"id": "bk-001", "start_time": booking("bk-001", 20)["start_time"]}
            ]

        def collection(self, name):
            if name == "bookings":
                return FakeCollection(self._docs, self._reminders)
            return FakeCollection([], self._reminders)

    store = main.FirestoreStore(client=FakeFirestore())
    upcoming = store.list_upcoming(NOW)
    assert [b["id"] for b in upcoming] == ["bk-001"]
    assert store.reminder_exists("bk-001__24h") is False
    store.record_reminder({"reminder_key": "bk-001__24h"})
    assert store.reminder_exists("bk-001__24h") is True
