"""Tests for the booking-reminder sender (sender.py, day 3).

Stdlib + the in-memory store only — no GCP imports, no network, no
credentials, and the logging sender sends nothing to anyone. The
behaviours under test are the redelivery ones: dedupe on the
reminder key, transient failures raised so Pub/Sub redelivers,
poison and permanent failures acked. Run:
python -m pytest tests/test_sender.py -v
"""

import base64
import json
from datetime import datetime, timedelta, timezone

import pytest

import main
import reminders
import sender

NOW = datetime(2026, 12, 13, 9, 0, 0, tzinfo=timezone.utc)


def booking(id="bk-001", hours_away=20, **overrides):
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


def payload(window="24h", **overrides):
    return reminders.build_reminder(booking(**overrides), window, NOW)


def store_with(reminder):
    store = main.InMemoryStore()
    store.record_reminder(dict(reminder))
    return store


class FakeCloudEvent:
    """The shape Functions Framework hands an event function."""

    def __init__(self, payload_dict=None, raw=None, message_id="msg-1"):
        data = raw
        if data is None and payload_dict is not None:
            data = base64.b64encode(json.dumps(payload_dict).encode()).decode()
        self.data = {"message": {"data": data, "messageId": message_id}}


def test_delivers_and_flips_pending_to_sent():
    reminder = payload()
    store = store_with(reminder)
    logging_sender = sender.LoggingSender()
    result = sender.deliver_reminder(
        reminder, store, logging_sender, now=NOW, message_id="msg-9"
    )
    assert result == {
        "status": "sent",
        "reminder_key": "bk-001__24h",
        "provider_id": "log-1",
    }
    doc = store.get_reminder("bk-001__24h")
    assert doc["status"] == "sent"
    assert doc["sent_at"] == "2026-12-13T09:00:00Z"
    assert doc["channel"] == "email"
    assert doc["provider_id"] == "log-1"
    assert doc["message_id"] == "msg-9"
    assert doc["attempts"] == 1
    # The idempotency key handed to the sender is the reminder key.
    assert logging_sender.sent[0]["idempotency_key"] == "bk-001__24h"


def test_redelivery_of_sent_reminder_is_a_noop():
    reminder = payload()
    store = store_with(reminder)
    logging_sender = sender.LoggingSender()
    sender.deliver_reminder(reminder, store, logging_sender, now=NOW)
    again = sender.deliver_reminder(reminder, store, logging_sender, now=NOW)
    assert again == {
        "status": "duplicate",
        "reminder_key": "bk-001__24h",
        "previous_status": "sent",
    }
    assert len(logging_sender.sent) == 1  # patient contacted once


def test_missing_document_is_recorded_then_sent():
    # The scan publishes before it records, so the message can win
    # that race — the sender records the payload itself.
    reminder = payload()
    store = main.InMemoryStore()
    result = sender.deliver_reminder(
        reminder, store, sender.LoggingSender(), now=NOW
    )
    assert result["status"] == "sent"
    assert store.get_reminder("bk-001__24h")["status"] == "sent"


def test_transient_failure_raises_for_redelivery_and_counts_attempt():
    class FlakySender(sender.MessageSender):
        def send(self, reminder, *, idempotency_key):
            raise sender.TransientSendError("provider 503")

    reminder = payload()
    store = store_with(reminder)
    with pytest.raises(sender.TransientSendError):
        sender.deliver_reminder(reminder, store, FlakySender(), now=NOW)
    doc = store.get_reminder("bk-001__24h")
    assert doc["status"] == "pending"  # not failed — will be retried
    assert doc["attempts"] == 1
    # Redelivery with a working sender then succeeds.
    result = sender.deliver_reminder(
        reminder, store, sender.LoggingSender(), now=NOW
    )
    assert result["status"] == "sent"
    assert store.get_reminder("bk-001__24h")["attempts"] == 2


def test_permanent_failure_marks_failed_and_acks():
    class BadNumberSender(sender.MessageSender):
        def send(self, reminder, *, idempotency_key):
            raise sender.PermanentSendError("invalid phone number")

    reminder = payload(contact="+61 400 100 001")
    store = store_with(reminder)
    result = sender.deliver_reminder(reminder, store, BadNumberSender(), now=NOW)
    assert result["status"] == "failed"
    doc = store.get_reminder("bk-001__24h")
    assert doc["status"] == "failed"
    assert doc["failure_reason"] == "invalid phone number"
    assert doc["failed_at"] == "2026-12-13T09:00:00Z"
    # A redelivery does not try the bad number again.
    again = sender.deliver_reminder(
        reminder, store, sender.LoggingSender(), now=NOW
    )
    assert again["status"] == "duplicate"
    assert again["previous_status"] == "failed"


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "not a dict",
        {},
        {"reminder_key": "bk-001__24h"},  # missing the rest
        # Key disagrees with its own booking/window.
        dict(payload(), reminder_key="bk-999__24h"),
        dict(payload(), window="2h"),  # key says 24h, window says 2h
        dict(payload(), start_time="not a time"),
        dict(payload(), contact=""),
    ],
)
def test_poison_payloads_are_dropped_not_retried(bad):
    store = main.InMemoryStore()
    logging_sender = sender.LoggingSender()
    result = sender.deliver_reminder(bad, store, logging_sender, now=NOW)
    assert result["status"] == "dropped"
    assert logging_sender.sent == []
    assert store.recorded == {}


def test_mark_sent_failure_propagates_for_redelivery():
    class UpdateFailsStore(main.InMemoryStore):
        def update_reminder(self, key, fields):
            raise RuntimeError("firestore unavailable")

    reminder = payload()
    store = UpdateFailsStore()
    store.record_reminder(dict(reminder))
    # Send succeeded but could not be recorded: raise, so Pub/Sub
    # redelivers (the provider idempotency key covers the resend).
    with pytest.raises(RuntimeError):
        sender.deliver_reminder(reminder, store, sender.LoggingSender(), now=NOW)


def test_format_message_and_channel():
    reminder = payload(contact="+61 400 100 001")
    message = sender.format_message(reminder)
    assert "Patient bk-001" in message
    assert "Physio — follow-up" in message
    assert reminder["start_time"] in message
    assert sender.channel_for("a@example.com") == "email"
    assert sender.channel_for("+61 400 100 001") == "sms"
    assert sender.channel_for("") == "sms"


def test_logging_sender_records_without_sending():
    logging_sender = sender.LoggingSender()
    reminder = payload()
    assert logging_sender.send(reminder, idempotency_key="k") == "log-1"
    assert logging_sender.sent[0]["channel"] == "email"
    assert logging_sender.sent[0]["contact"] == "bk-001@example.com"


def test_provider_sender_without_provider_is_transient_not_fake_success():
    with pytest.raises(sender.SenderNotConfigured):
        sender.ProviderSender().send(payload(), idempotency_key="k")
    # And through deliver_reminder it raises for redelivery.
    reminder = payload()
    store = store_with(reminder)
    with pytest.raises(sender.TransientSendError):
        sender.deliver_reminder(reminder, store, sender.ProviderSender(), now=NOW)
    assert store.get_reminder("bk-001__24h")["status"] == "pending"


def test_provider_sender_routes_by_channel_and_maps_errors():
    class FakeProvider:
        def __init__(self, error=None):
            self.calls = []
            self.error = error

        def send_sms(self, contact, message, *, idempotency_key):
            self.calls.append(("sms", contact, idempotency_key))
            if self.error:
                raise self.error
            return "sms-1"

        def send_email(self, contact, message, *, idempotency_key):
            self.calls.append(("email", contact, idempotency_key))
            if self.error:
                raise self.error
            return "email-1"

    provider = FakeProvider()
    provider_sender = sender.ProviderSender(provider)
    assert provider_sender.send(payload(), idempotency_key="k1") == "email-1"
    sms = payload(contact="+61 400 100 001")
    assert provider_sender.send(sms, idempotency_key="k2") == "sms-1"
    assert provider.calls == [
        ("email", "bk-001@example.com", "k1"),
        ("sms", "+61 400 100 001", "k2"),
    ]

    class InvalidRecipientError(Exception):
        pass

    with pytest.raises(sender.PermanentSendError):
        sender.ProviderSender(FakeProvider(InvalidRecipientError("bad"))).send(
            payload(), idempotency_key="k"
        )
    with pytest.raises(sender.TransientSendError):
        sender.ProviderSender(FakeProvider(RuntimeError("boom"))).send(
            payload(), idempotency_key="k"
        )


def test_pubsub_event_end_to_end_and_redelivery():
    reminder = payload()
    store = store_with(reminder)
    logging_sender = sender.LoggingSender()
    event = FakeCloudEvent(reminder, message_id="msg-42")
    result = sender.handle_pubsub_event(event, store, logging_sender, now=NOW)
    assert result["status"] == "sent"
    assert store.get_reminder("bk-001__24h")["message_id"] == "msg-42"
    # Same event redelivered (same message id): no second send.
    again = sender.handle_pubsub_event(event, store, logging_sender, now=NOW)
    assert again["status"] == "duplicate"
    assert len(logging_sender.sent) == 1


@pytest.mark.parametrize(
    "event",
    [
        FakeCloudEvent(raw="!!!not-base64-json!!!"),
        FakeCloudEvent(raw=base64.b64encode(b"[1, 2]").decode()),
        FakeCloudEvent(),  # no data at all
    ],
)
def test_malformed_pubsub_events_are_acked_as_dropped(event):
    result = sender.handle_pubsub_event(
        event, main.InMemoryStore(), sender.LoggingSender(), now=NOW
    )
    assert result["status"] == "dropped"


def test_entry_point_wires_store_and_sender():
    reminder = payload()
    store = store_with(reminder)
    result = main.deliver_booking_reminder(
        FakeCloudEvent(reminder), store=store, sender=sender.LoggingSender()
    )
    assert result["status"] == "sent"
    assert store.get_reminder("bk-001__24h")["status"] == "sent"


def test_scan_then_deliver_end_to_end():
    # Day 1 + day 3 together: the scan publishes and records
    # pending; the sender consumes the published payload and flips
    # the same document to sent. A second scan + redelivery sends
    # nothing more.
    store = main.InMemoryStore([booking("bk-001", 20), booking("bk-002", 1)])
    publisher = main.LocalPublisher()
    summary = main.run_reminders(NOW, store, publisher)
    assert summary["sent"] == 2
    assert all(
        doc["status"] == "pending" for doc in store.recorded.values()
    )
    logging_sender = sender.LoggingSender()
    for message in publisher.published:
        result = sender.handle_pubsub_event(
            FakeCloudEvent(message), store, logging_sender, now=NOW
        )
        assert result["status"] == "sent"
    assert all(doc["status"] == "sent" for doc in store.recorded.values())
    assert len(logging_sender.sent) == 2
    assert main.run_reminders(NOW, store, publisher)["sent"] == 0
    for message in publisher.published:
        result = sender.handle_pubsub_event(
            FakeCloudEvent(message), store, logging_sender, now=NOW
        )
        assert result["status"] == "duplicate"
    assert len(logging_sender.sent) == 2


def test_inmemory_get_and_update_reminder():
    store = main.InMemoryStore()
    assert store.get_reminder("nope__24h") is None
    with pytest.raises(KeyError):
        store.update_reminder("nope__24h", {"status": "sent"})
    reminder = payload()
    store.record_reminder(dict(reminder))
    copy = store.get_reminder("bk-001__24h")
    copy["status"] = "tampered"
    assert store.get_reminder("bk-001__24h")["status"] == "pending"
    store.update_reminder("bk-001__24h", {"status": "sent"})
    assert store.get_reminder("bk-001__24h")["status"] == "sent"


def test_firestore_get_and_update_use_lazy_client():
    """FirestoreStore sender methods with an injected fake client."""

    class FakeSnapshot:
        def __init__(self, data):
            self.exists = data is not None
            self._data = data

        def to_dict(self):
            return dict(self._data)

    class FakeDocRef:
        def __init__(self, docs, key):
            self._docs, self._key = docs, key

        def get(self):
            return FakeSnapshot(self._docs.get(self._key))

        def update(self, fields):
            if self._key not in self._docs:
                raise RuntimeError("NotFound")
            self._docs[self._key].update(fields)

    class FakeCollection:
        def __init__(self, docs):
            self._docs = docs

        def document(self, key):
            return FakeDocRef(self._docs, key)

    class FakeFirestore:
        def __init__(self):
            self.docs = {"bk-001__24h": {"status": "pending"}}

        def collection(self, name):
            assert name == "reminders"
            return FakeCollection(self.docs)

    store = main.FirestoreStore(client=FakeFirestore())
    assert store.get_reminder("bk-001__24h") == {"status": "pending"}
    assert store.get_reminder("missing__24h") is None
    store.update_reminder("bk-001__24h", {"status": "sent"})
    assert store.get_reminder("bk-001__24h")["status"] == "sent"
    with pytest.raises(RuntimeError):
        store.update_reminder("missing__24h", {"status": "sent"})
