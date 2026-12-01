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

## Files (commit 1 of 5)

- `main.py` — the HTTP function: validates, writes to Firestore,
  publishes to Pub/Sub, returns 202.
- `requirements.txt` — functions-framework + Firestore + Pub/Sub.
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

## What I will add next

- Commit 2: tests for validation + the 202 path (with fakes).
- Commit 3: the Pub/Sub subscriber — welcome email + profile setup.
- Commit 4: `deploy.sh` + IAM least-privilege notes.
- Commit 5: cost notes (per-signup write count) + a load-test sketch.
