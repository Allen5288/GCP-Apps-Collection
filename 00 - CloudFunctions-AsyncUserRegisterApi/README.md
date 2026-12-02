# AsyncUserRegisterApi on GCP — Cloud Functions (2nd gen) + Firestore + Pub/Sub

The same async user-registration API as the AWS case
(`AWS-Apps-Collection/00 - AsyncUserRegisterApi`) and the Azure case
(`Azure-Apps-Collection`), rebuilt on Google Cloud. A user registers
once, gets an immediate 202, and the welcome email + profile setup
happen in the background — the request never waits on the slow work.

## Why this shape

Registration has two speeds: the part the user waits for (validate,
store, answer) and the part they do not (send the welcome email,
create the profile, log the event). Doing both in one request makes
the slow part the user's problem — a slow email provider becomes a
slow signup. So the function does the fast part, publishes one event,
and returns. A second function picks the event up and does the slow
work. If the email step fails, the user is already registered; the
event retries on its own.

## AWS → GCP mapping

| AWS (the original case) | GCP (this case) |
| --- | --- |
| Lambda (handler) | Cloud Functions (2nd gen), Python 3.12 |
| API Gateway | Cloud Functions HTTP trigger (or API Gateway) |
| DynamoDB | Firestore (Native mode) |
| SQS | Pub/Sub topic `user-registered` |
| SQS consumer Lambda | 2nd function, Pub/Sub trigger |
| CloudWatch Logs | Cloud Logging |
| AWS SAM / CDK | gcloud CLI + `deploy.sh` (commit 4) |

## Azure → GCP mapping

| Azure (the parallel case) | GCP (this case) |
| --- | --- |
| Function App (HTTP trigger) | Cloud Functions (2nd gen), HTTP trigger |
| Cosmos DB | Firestore |
| Service Bus queue | Pub/Sub topic `user-registered` |
| Queue-triggered function | 2nd function, Pub/Sub trigger |
| Application Insights | Cloud Logging + Cloud Monitoring |
| Bicep / az CLI | gcloud CLI + `deploy.sh` (commit 4) |

## The one difference that matters

Firestore charges per document read/write, not per hour of
provisioned capacity — so the cost question for this API is "how
many writes per signup", not "how big is the database". One
registration = 1 Firestore write + 1 Pub/Sub publish. That is why
the design keeps exactly one write on the fast path: the function
does not also write a log document or a counter — those would
double the cost of every signup for data nobody reads in real time.

## Files (commit 3 of 5)

- `main.py` — the HTTP function (validates, writes to Firestore,
  publishes to Pub/Sub, returns 202) and the Pub/Sub subscriber
  `send_welcome` (records the welcome, idempotent by message id).
- `requirements.txt` — functions-framework + Firestore + Pub/Sub.
- `test_main.py` — 9 tests, no GCP credentials needed: the Google
  SDKs are stubbed in `sys.modules` before `main` is imported, and
  the tests use a dict-backed fake Firestore and a fake publisher
  that records publishes.
- `test_subscriber.py` — 11 tests for the subscriber, same stubbing
  pattern: a fake Firestore and fake Pub/Sub CloudEvents.
- `README.md` — this file.

## Run it locally

```bash
cd "00 - CloudFunctions-AsyncUserRegisterApi"
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
functions-framework --target register_user --debug
curl -X POST http://localhost:8080 \
  -H "Content-Type: application/json" \
  -d '{"name": "Norah", "email": "norah@example.com"}'
```

Without GCP credentials the Firestore/Pub/Sub calls fail — that is
expected locally. The validation path (400s) works with no
credentials at all, and the tests (commit 2) cover it.

## Run the tests

```bash
cd "00 - CloudFunctions-AsyncUserRegisterApi"
pip install pytest
python -m pytest -v   # 20 tests (9 in test_main.py + 11 in test_subscriber.py), no GCP credentials needed
```

The tests stub `functions_framework` and `google.cloud` in
`sys.modules` before importing `main`, so they run with no Google
libraries installed and no credentials: a dict-backed fake
Firestore, a fake publisher that records what it was asked to
publish, and a fake request. They cover the 202 path (one document,
one publish, event carries only email + name), the 400s (missing
name, bad email, non-JSON, non-dict), GET → 405, the duplicate
409, and the retry-after-a-network-cut case (same email twice is
one user and one event, not two). The subscriber tests cover the
welcome record + `pending` → `welcomed`, the redelivery no-op
(same message id twice is one welcome), two messages for one user,
a message for an unknown user, and malformed messages (bad base64,
bad JSON, no email, no message id, non-dict payload, no data),
which write nothing.

## The subscriber (commit 3)

`send_welcome` is a second Cloud Function in the same file, triggered
by the `user-registered` topic — not by HTTP. When a registration
event arrives it:

1. Decodes the message (base64 JSON: email + name).
2. Checks the `welcomes` collection for a document with the Pub/Sub
   message id. If it is already there, this is a redelivery and the
   function does nothing — Pub/Sub delivers at least once, so a
   retry after a slow ack must not send a second welcome.
3. Writes the welcome record (`status: "welcome-sent"`, with the
   message id and a timestamp) and moves the user document from
   `pending` to `welcomed`, so the book shows the registration
   finished end to end.

Deploy it alongside the HTTP function (same file, same
`requirements.txt`, different trigger and entry point):

```bash
gcloud functions deploy send-welcome --gen2 --runtime python312 \
    --trigger-topic user-registered --entry-point send_welcome
```

Cost note: the subscriber adds 2 Firestore writes per signup (the
welcome record + the user status update), both off the fast path —
the signup itself still costs 1 write + 1 publish. The total per
signup is now 3 writes + 1 publish; the fast path is unchanged,
which is the part the user waits on.

## What I will add next

- Commit 2 (done 2026-12-02): tests for validation + the 202 path (with fakes) — 9 tests in `test_main.py`, all passing with no GCP credentials.
- Commit 3 (done 2026-12-03): the Pub/Sub subscriber — `send_welcome` records the welcome in Firestore, idempotent by Pub/Sub message id, and moves the user `pending` → `welcomed`. Tests: 20 (9 existing + 11 new in `test_subscriber.py`).
- Commit 4: `deploy.sh` + Firestore rules + IAM least-privilege notes.
- Commit 5: cost notes (per-signup write count) + a load-test sketch.
