"""Booking reminders on GCP — Cloud Functions (2nd gen), Scheduler trigger.

A Cloud Scheduler job calls this HTTP function every 15 minutes.
The function scans the clinic's Firestore ``bookings`` for
appointments in the next 24 hours and, for each one due a reminder,
publishes one message to the ``booking-reminders`` Pub/Sub topic and
records the reminder in Firestore so it is never sent twice. The
actual sending (SMS / email) is a second function subscribed to the
topic — day 3. This function only decides and publishes.

Why Scheduler -> HTTP instead of a Pub/Sub-scheduled trigger: the
job needs to run on a clock, not on an event, and Scheduler's HTTP
target with an OIDC token is the documented way to invoke a 2nd-gen
function on a schedule. The schedule and the invoker auth are
deploy-time concerns — day 4 wires them in ``deploy.sh``. Day 1 is
the decision + publish flow, tested end to end against fakes.

Why publish instead of sending directly: sending (SMS/email) is
slow, flaky and third-party. Doing it inside the scan would make
one bad phone number fail the whole run and would couple the
schedule to the sender's latency. Publishing one message per
reminder keeps the scan fast and lets the sender retry on its own
(see day 3). The Firestore reminder document is the dedupe: the
handler checks it before publishing, so a Scheduler retry or a
re-run after a crash resends nothing.

Storage and publishing sit behind two small seams — ``BookingStore``
and ``ReminderPublisher`` — so the handler never imports
``google.cloud`` at module level and never needs credentials to be
tested: ``InMemoryStore`` / ``LocalPublisher`` are what the tests
and local runs use, ``FirestoreStore`` / ``PubSubPublisher`` are the
real clients, imported lazily inside their constructors. Set
``BOOKING_REMINDERS_USE_LOCAL=1`` to run the handler locally
against the in-memory fakes. The local store is one per process, so
a second call in the same process sees the first call's recorded
reminders — that is what makes the local dedupe real. Seed it with
``BOOKING_REMINDERS_SEED_FILE=seed_bookings.json`` (written by
``python seed.py --out seed_bookings.json`` just before the run);
without a seed file it starts empty.

Deploy (day 4 adds deploy.sh):
    gcloud functions deploy send-booking-reminders --gen2 \\
        --runtime python312 --trigger-http --entry-point send_booking_reminders
    # plus a Cloud Scheduler job calling it every 15 minutes with an
    # OIDC token for the runtime service account.
"""

import json
import logging
import os
from datetime import datetime, timezone

import reminders

try:
    import functions_framework
except ImportError:  # pragma: no cover - local runs without the framework
    # The deployed function always has functions-framework installed
    # (see requirements.txt). Locally, tests run without it, so the
    # decorator degrades to a no-op instead of failing the import.
    class _NoFramework:
        @staticmethod
        def http(func):
            return func

    functions_framework = _NoFramework()

logger = logging.getLogger(__name__)

BOOKINGS_COLLECTION = os.environ.get("BOOKINGS_COLLECTION", "bookings")
REMINDERS_COLLECTION = os.environ.get("REMINDERS_COLLECTION", "reminders")
REMINDERS_TOPIC = os.environ.get("REMINDERS_TOPIC", "booking-reminders")
PROJECT = os.environ.get("GCP_PROJECT")

# The cached local-mode store (see _default_store). Module-level on
# purpose: one store per process is what makes the local dedupe real.
_local_store = None


class BookingStore:
    """The booking seam: what the handler needs from Firestore.

    ``list_upcoming(now)`` returns booking dicts with appointments
    starting after ``now`` and within the next 24 hours (the longest
    window — anything later cannot be due). ``reminder_exists(key)``
    and ``record_reminder(reminder)`` are the dedupe read/write on
    the reminders collection. Any implementation honouring those
    three is a valid backend.
    """

    def list_upcoming(self, now):
        """Return bookings starting in (now, now + 24h]."""
        raise NotImplementedError

    def reminder_exists(self, key):
        """True if a reminder document with this key already exists."""
        raise NotImplementedError

    def record_reminder(self, reminder):
        """Store the reminder document (id = reminder_key)."""
        raise NotImplementedError


class InMemoryStore(BookingStore):
    """In-memory booking store for tests and local runs.

    Bookings are plain dicts kept in a list; reminders in a dict
    keyed by reminder key. ``list_upcoming`` filters in Python on
    ``start_time`` — the same filter the Firestore implementation
    applies after its range query (see ``FirestoreStore``).
    """

    def __init__(self, bookings=None):
        self._bookings = list(bookings or [])
        self._reminders = {}

    def add_booking(self, booking):
        self._bookings.append(booking)

    def list_upcoming(self, now):
        upcoming = []
        for booking in self._bookings:
            try:
                start = reminders.parse_time(booking.get("start_time"))
            except (ValueError, TypeError):
                continue
            now_utc = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
            seconds = (start - now_utc.astimezone(timezone.utc)).total_seconds()
            if 0 < seconds <= 24 * 60 * 60:
                upcoming.append(booking)
        return upcoming

    def reminder_exists(self, key):
        return key in self._reminders

    def record_reminder(self, reminder):
        self._reminders[reminder["reminder_key"]] = reminder

    @property
    def recorded(self):
        """All recorded reminders, for tests and local inspection."""
        return dict(self._reminders)


class FirestoreStore(BookingStore):
    """The real Firestore store, for the deployed function.

    The ``google.cloud.firestore`` import is lazy (inside the
    constructor) so importing this module never pulls in the GCP
    libraries — tests and local runs stay credential-free.

    The query is a range on ``start_time`` only, and status is
    filtered in Python afterwards. A query filtering on both
    ``status`` and a ``start_time`` range would need a composite
    index Firestore does not create by itself; the range query alone
    returns at most a day's bookings for one clinic, which is small
    enough to filter in memory, and it works with no index setup.
    """

    def __init__(self, client=None, project=None):
        if client is None:
            from google.cloud import firestore

            client = firestore.Client(project=project or PROJECT)
        self._db = client

    def list_upcoming(self, now):
        from datetime import timedelta

        end = now + timedelta(hours=24)
        query = (
            self._db.collection(BOOKINGS_COLLECTION)
            .where("start_time", ">", now.isoformat())
            .where("start_time", "<=", end.isoformat())
        )
        return [doc.to_dict() | {"id": doc.id} for doc in query.stream()]

    def reminder_exists(self, key):
        return (
            self._db.collection(REMINDERS_COLLECTION).document(key).get().exists
        )

    def record_reminder(self, reminder):
        self._db.collection(REMINDERS_COLLECTION).document(
            reminder["reminder_key"]
        ).set(reminder)


class ReminderPublisher:
    """The publish seam: one method, one message per reminder."""

    def publish(self, reminder):
        """Publish the reminder dict. Returns a message id."""
        raise NotImplementedError


class LocalPublisher(ReminderPublisher):
    """In-memory publisher for tests and local runs."""

    def __init__(self):
        self.published = []

    def publish(self, reminder):
        self.published.append(dict(reminder))
        return f"local-{len(self.published)}"


class PubSubPublisher(ReminderPublisher):
    """The real Pub/Sub publisher, for the deployed function.

    ``google.cloud.pubsub_v1`` is imported lazily so importing this
    module never needs the GCP libraries. A pre-built client can be
    injected for tests that want to stub the Pub/Sub surface without
    credentials.
    """

    def __init__(self, client=None, project=None):
        if client is None:
            from google.cloud import pubsub_v1

            client = pubsub_v1.PublisherClient()
        self._client = client
        self._topic_path = self._client.topic_path(
            project or PROJECT, REMINDERS_TOPIC
        )

    def publish(self, reminder):
        future = self._client.publish(
            self._topic_path, json.dumps(reminder).encode("utf-8")
        )
        return future.result()


def _load_seed_bookings(path):
    """Load seed bookings from a JSON file (a list of booking dicts).

    Used only by the local-mode store, so the Functions Framework
    smoke test (day 2) can start from realistic bookings. The file
    is generated by ``seed.py --out`` just before the run, so the
    start times are fresh — a committed seed file would go stale
    within a day. Raises ``ValueError`` on anything but a JSON list
    of objects, so a bad seed file fails loudly instead of silently
    scanning an empty store.
    """
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, list) or not all(
        isinstance(item, dict) for item in data
    ):
        raise ValueError(
            f"seed file {path!r} must contain a JSON list of booking objects"
        )
    return data


def _default_store():
    """The default store for the handler.

    With ``BOOKING_REMINDERS_USE_LOCAL`` set, one in-memory store is
    built per process and reused for every request in that process —
    that is what makes the local dedupe real: a second Scheduler-style
    call in the same process must see the reminders the first call
    recorded, exactly as the deployed function sees them in Firestore.
    The seed file (``BOOKING_REMINDERS_SEED_FILE``, written by
    ``seed.py --out``) is loaded once, when the store is first built.
    Without the flag, the real Firestore client is used and nothing
    is cached.
    """
    global _local_store
    if os.environ.get("BOOKING_REMINDERS_USE_LOCAL"):
        if _local_store is None:
            seed_file = os.environ.get("BOOKING_REMINDERS_SEED_FILE")
            bookings = _load_seed_bookings(seed_file) if seed_file else []
            _local_store = InMemoryStore(bookings)
        return _local_store
    return FirestoreStore()


def _reset_local_store():
    """Drop the cached local store (tests only)."""
    global _local_store
    _local_store = None


def _default_publisher():
    if os.environ.get("BOOKING_REMINDERS_USE_LOCAL"):
        return LocalPublisher()
    return PubSubPublisher()


def run_reminders(now, store, publisher):
    """One scan: decide, publish, record. Returns a summary dict.

    Pure orchestration over the seams — no HTTP, no GCP calls — so
    tests exercise the whole flow without a request object. A bad
    booking (unparseable time, missing id) is skipped with its
    reason and counted, never raised: one bad row must not fail the
    run for every other patient. A publish/record failure for one
    booking is likewise counted as an error and the scan continues;
    the reminder is not recorded, so the next run retries it.
    """
    summary = {"sent": 0, "skipped": 0, "errors": 0, "skip_reasons": {}}
    for booking in store.list_upcoming(now):
        booking_id = booking.get("id", "")
        already_sent = set()
        for name, _ in reminders.WINDOWS:
            try:
                key = reminders.reminder_key(booking_id, name)
            except ValueError:
                continue
            if store.reminder_exists(key):
                already_sent.add(key)
        ok, window, reason = reminders.should_remind(booking, now, already_sent)
        if not ok:
            summary["skipped"] += 1
            summary["skip_reasons"][reason] = (
                summary["skip_reasons"].get(reason, 0) + 1
            )
            logger.info(
                "send_booking_reminders: skip booking %s: %s",
                booking_id or "<no id>",
                reason,
            )
            continue
        reminder = reminders.build_reminder(booking, window, now)
        try:
            message_id = publisher.publish(reminder)
            store.record_reminder(reminder)
        except Exception as exc:  # noqa: BLE001 - one booking must not kill the run
            summary["errors"] += 1
            logger.error(
                "send_booking_reminders: failed to send %s reminder for %s: %s",
                window,
                booking_id,
                exc,
            )
            continue
        summary["sent"] += 1
        logger.info(
            "send_booking_reminders: sent %s reminder for booking %s (message %s)",
            window,
            booking_id,
            message_id,
        )
    return summary


@functions_framework.http
def send_booking_reminders(request, store=None, publisher=None):
    """HTTP entry point — the Cloud Scheduler job calls this.

    Returns ``(json, 200)`` with ``{"sent": n, "skipped": n,
    "errors": n, "skip_reasons": {...}}``. The return value is for
    Scheduler logs and local runs — Scheduler only cares about the
    2xx status. ``store`` / ``publisher`` are injectable for tests;
    when omitted the defaults above apply (Firestore + Pub/Sub, or
    the in-memory fakes when ``BOOKING_REMINDERS_USE_LOCAL`` is set).
    """
    now = datetime.now(timezone.utc)
    summary = run_reminders(
        now,
        store if store is not None else _default_store(),
        publisher if publisher is not None else _default_publisher(),
    )
    return json.dumps(summary), 200, {"Content-Type": "application/json"}
