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

## Files (commit 5 of 5)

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
- `deploy.sh` — deploys both functions with gcloud (commit 4).
  The project comes from `PROJECT_ID`; no real project id or secret
  is in the script.
- `firestore.rules` — Firestore security rules (commit 4): a client
  may create a `users` document only with the exact shape the
  function writes, and may not read any user's document.
- `load_test_sketch.py` — a load-test sketch (commit 5): stdlib
  only, sends N unique signups concurrently and reports 202s /
  409s / errors plus p50/p95 latency. `--dry-run` runs it
  against a local stub that mimics the function's status codes,
  so the sketch itself can be exercised with no GCP at all.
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

## Deploy (commit 4)

One script deploys both functions — run it from this folder:

```bash
PROJECT_ID=my-gcp-project ./deploy.sh
```

It deploys `register-user` (HTTP trigger, public) and
`send-welcome` (Pub/Sub trigger on the `user-registered` topic),
both 2nd gen, Python 3.12, in `australia-southeast1` (Sydney)
unless `REGION` says otherwise. The topic name comes from
`USER_REGISTERED_TOPIC` (default `user-registered`); create it
first if it does not exist:

```bash
gcloud pubsub topics create user-registered --project "$PROJECT_ID"
```

Before the first deploy, enable the APIs the functions need
(Cloud Functions, Cloud Run, Firestore, Pub/Sub) and create the
Firestore database in Native mode — the deploy itself does not do
that, and the first signup would fail without it. `deploy.sh`
checks that `gcloud` exists and that `PROJECT_ID` is set, and
stops (`set -euo pipefail`) instead of deploying half the API.
It never deploys from a half-finished state: if the HTTP function
deploys and the subscriber fails, re-run it — both deploys are
idempotent, so a second run finishes the job instead of
duplicating anything.

The Firestore rules are deployed separately, with the Firebase
CLI — gcloud does not deploy rules:

```bash
firebase deploy --only firestore:rules
```

## Cost notes (commit 5)

The cost question for this API is "how many operations per
signup" — Firestore charges per document read/write, not per
hour of provisioned capacity. The counts below are read off
`main.py`, not estimated: every operation is a line of code
you can point at.

One signup, happy path, end to end:

| Step | Firestore reads | Firestore writes | Pub/Sub |
| --- | --- | --- | --- |
| `register_user`: duplicate check (`doc_ref.get()`) | 1 | — | — |
| `register_user`: write the user document | — | 1 | — |
| `register_user`: publish `user-registered` | — | — | 1 publish |
| `send_welcome`: check the welcome record exists | 1 | — | — |
| `send_welcome`: write the welcome record | — | 1 | — |
| `send_welcome`: read the user document | 1 | — | — |
| `send_welcome`: move the user `pending` → `welcomed` | — | 1 | — |
| **Total per signup** | **3** | **3** | **1 publish** |

Two paths cost less. A duplicate signup (409) is 1 read, 0
writes, 0 publishes — the duplicate check fires before anything
is written. A Pub/Sub redelivery is 1 read, 0 writes — the
welcome check finds the record and the function returns. The
fast path the user waits on is 1 read + 1 write + 1 publish;
the other 2 reads + 2 writes happen in the subscriber, after
the user already has their 202.

Against the free quotas (checked against Google's pricing pages
on 5 Dec 2026 — re-check them before promising these numbers
to anyone, quotas change):

| Service | Free quota | Signups it allows |
| --- | --- | --- |
| Firestore (Spark plan) | 50,000 reads/day, 20,000 writes/day, 1 GiB storage | Writes bind first: 20,000 ÷ 3 ≈ 6,600 signups/day (reads allow ≈ 16,600/day) |
| Pub/Sub | 10 GiB of messages/month | One message per signup, ~50 bytes each — far more than any clinic volume |
| Cloud Functions (2nd gen) | 2M invocations/month, 400,000 GB-seconds, 200,000 vCPU-seconds | 2 invocations per signup → ≈ 1M signups/month on invocations |

A clinic doing tens of signups a day is orders of magnitude
inside all three — $0, with no bill to generate: on the Spark
plan, exceeding a quota stops that product until the quota
resets instead of charging. Two caveats. First, the quotas are
per project and shared with anything else in the same project —
if this API ever shares a project with a busier service, the
arithmetic above stops applying. Second, the GB-seconds cannot
be derived from the code — they depend on the memory setting
and the actual run time — so the invocation count is the number
to watch, and the pricing calculator is the place to check the
compute side for a real deployment.

No real billing data exists for this case yet: `deploy.sh` has
never been run against a real GCP project, so nothing above is
a measured bill — it is quota arithmetic from the code, which
is the honest thing to have before the first deploy.

## Load-test sketch (commit 5)

`load_test_sketch.py` sends N unique signups concurrently and
reports what came back: how many 202s, how many 409s, how many
errors, and the p50/p95 latency from its own timings. It is a
sketch, not a benchmark — it proves the shape works under a
little concurrency and gives numbers to compare against the
cost notes above; it does not prove the function handles
production load.

```bash
# Against the local stub — no GCP, no credentials, safe anywhere:
python load_test_sketch.py --dry-run
python load_test_sketch.py --dry-run --count 100 --workers 10

# Against a deployed function — only when you mean it:
BASE_URL=https://...cloudfunctions.net/register-user \
    python load_test_sketch.py --count 50 --workers 5
```

The stub is a tiny `http.server` in the same file that mimics
the real function's status codes (202 for a new email, 409 for
one it has already seen, 400 for a bad body), so the sketch
itself — the concurrency, the counting, the percentiles — can
be exercised and tested without GCP. It is not the function: it
does not touch Firestore or Pub/Sub, and its latencies are
localhost numbers that say nothing about the deployed function.

Two things to know before running it against a real deployment.
First, a second run returns 409s, not 202s: the sketch uses
the same email addresses each run (`loadtest-00001@example.com`
…), and the email is the document id, so a re-run is a duplicate
signup by design — use a fresh `--prefix` for a clean run. Second,
a real run creates real user documents in Firestore and real
welcome records: run it against a throwaway project, or accept
the test users. The latencies it reports are client-side (network
+ function time), not server-side execution time alone.

## Firestore rules (commit 4)

`firestore.rules` is the client-side boundary: it binds only
clients talking to Firestore directly (a browser or phone SDK).
The two functions run with a service account through the Admin
SDK, which bypasses these rules entirely — so the rules can be
strict, because no client ever needs to read or write here.

- `users`: a client may create a document only when the document
  id IS the email and the document has exactly the shape the
  function writes — `name` (a non-empty string), `email` (a valid
  email), `status` exactly `"pending"`, and no other fields.
  No client reads, updates or deletes: one user must never be
  able to read another user's registration.
- `welcomes`: no client access at all — the subscriber owns them.
- Everything else: default deny.

The rules are the second line of defence, not the first: the
function already validates the same shape (400 on a bad email,
409 on a duplicate), so a client that ignores the rules still
cannot register a bad user through the API — the rules exist for
the client that skips the API entirely.

## IAM — least privilege (commit 4)

The functions run as service accounts, not as the deployer, and
each account gets only the roles its function needs. Nothing in
this case gets Owner or Editor — a compromised function should
not be able to redeploy itself or read the whole project.

| Identity | Roles | Why |
| --- | --- | --- |
| `register-user` runtime service account | Firestore User (`roles/datastore.user`), Pub/Sub Publisher (`roles/pubsub.publisher`) | Read one user doc (the duplicate check) + write it, and publish one event. Nothing else. |
| `send-welcome` runtime service account | Firestore User (`roles/datastore.user`), Pub/Sub Subscriber (`roles/pubsub.subscriber`) | Read/write the user and welcome docs, and receive from the subscription. It never publishes. |
| Whoever runs `deploy.sh` | Cloud Functions Developer (`roles/cloudfunctions.developer`), Service Account User (`roles/iam.serviceAccountUser`) on the two runtime accounts | Deploy functions and attach the runtime accounts — but not run as them, and not grant roles. |

Two things worth remembering. First, Firestore User is the
smallest Firestore role that still lets the function read and
write documents — Viewer would block the write, and Datastore
Owner would let the function delete the database. Second, IAM
is the boundary that actually limits the functions, because the
Admin SDK bypasses the Firestore rules: the rules stop a
malicious *client*, IAM stops a compromised *function*.

## What I will add next

- Commit 2 (done 2026-12-02): tests for validation + the 202 path (with fakes) — 9 tests in `test_main.py`, all passing with no GCP credentials.
- Commit 3 (done 2026-12-03): the Pub/Sub subscriber — `send_welcome` records the welcome in Firestore, idempotent by Pub/Sub message id, and moves the user `pending` → `welcomed`. Tests: 20 (9 existing + 11 new in `test_subscriber.py`).
- Commit 4 (done 2026-12-04): `deploy.sh` (both functions, project from `PROJECT_ID`, region defaults to Sydney) + `firestore.rules` (create-only with the exact shape, no client reads) + IAM least-privilege notes (runtime accounts: Firestore User + Pub/Sub Publisher/Subscriber; deployer: Functions Developer + Service Account User). Tests: 20/20 still passing, `bash -n deploy.sh` clean.
- Commit 5 (done 2026-12-05): cost notes (per-signup operation
  counts read off `main.py`: 3 reads + 3 writes + 1 publish,
  free-quota arithmetic) + `load_test_sketch.py` (stdlib only,
  `--dry-run` against a local stub; 50/50 202s locally, a re-run
  returns 409s by design). Tests: 20/20 still passing.

## Case status — FINISHED (commit 5 of 5)

The case works end to end for its stated purpose: a user
registers once and gets an immediate 202, the welcome email
step happens in the background via Pub/Sub, the welcome is
recorded exactly once (idempotent by message id), and the user
document moves `pending` → `welcomed`. Deploy with one script
(`deploy.sh`, both functions, Sydney region), the client-side
boundary is set (`firestore.rules`, create-only with the exact
shape), the functions run least-privilege (Firestore User +
Pub/Sub Publisher/Subscriber, no Owner or Editor), and the cost
at clinic volume is $0 inside the free quotas.

Honest limits, carried over: `deploy.sh` has never been run
against a real GCP project, so the API has not served a real
signup yet; `firestore.rules` has not been validated with the
Firebase CLI; and the cost notes are quota arithmetic from the
code, not a measured bill. The next step for this API is a real
deploy and one real signup — not more code.
