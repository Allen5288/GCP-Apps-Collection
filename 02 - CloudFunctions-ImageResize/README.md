# ImageResize on GCP — Cloud Functions (2nd gen), GCS trigger

The same thumbnail pipeline as the Azure case
(`Azure-Apps-Collection/02 - Functions-BlobTrigger-ThumbnailPipeline`),
rebuilt on Google Cloud. The social app / cafe uploads photos to
Cloud Storage for feeds and lists; the feed needs small images
(128 px for list rows, 256 px for cards, 512 px for detail views),
and generating them by hand does not scale — so the upload itself
is the trigger, and the three thumbnails appear under `thumbs/`
in the same bucket without anyone asking for them.

## Why this shape

Thumbnails are a derived copy of an upload, not a second upload:
the user uploads once, and the system derives the rest. Making
the client upload three sizes would triple the upload work and
trust the client to get the sizes right; making a human generate
them does not scale past a dozen photos. A storage trigger keeps
the rule in one place — upload an image, get three thumbnails —
and the function only ever runs when there is work to do.

## Architecture

```
upload to bucket  ──>  Cloud Function (2nd gen, resize_image)
                           │  parse event → should it be resized?
                           │  yes: download, resize with Pillow,
                           │       upload thumbs/128, /256, /512
                           │  poison file: copy to quarantine/ +
                           │       write quarantine/*.report.json
                           │  transient failure: raise, so the
                           │       event is retried
                           └── no: log the skip reason, return
```

One bucket holds both the originals and the thumbnails. The
thumbnails live under `thumbs/<size>/` with a flat basename
(`uploads/cafe/menu.jpg` → `thumbs/128/menu.jpg`), so the feed
reads `thumbs/128/` as a flat list and never has to guess which
subfolder a thumbnail landed in. Poison files land under
`quarantine/` the same way (`quarantine/menu.jpg` plus its
`quarantine/menu.jpg.report.json`), so one listing shows the bad
file and its reason side by side.

## Files (commit 5 of 5 — case finished)

- `resize.py` — the pure rules, no GCP imports: target sizes
  (128, 256, 512), the 10 MiB source limit, the three image
  content types, `parse_event`, `should_process`, `output_key`.
  A source already under `thumbs/` is never re-processed. From
  commit 2 it also holds the Pillow resize itself:
  `resize_image_bytes` — aspect ratio kept, never upscaled,
  EXIF orientation honoured, JPEG quality 85, PNG stays PNG,
  `ValueError` on bytes that are not a readable image. From
  commit 3, `should_process` also rejects anything already under
  `quarantine/` as `'already-quarantined'`.
- `quarantine.py` — the poison-file helpers, pure and stdlib-only:
  `quarantine_key` / `report_key` (`quarantine/<basename>` and
  `quarantine/<basename>.report.json`, refusing `thumbs/` and
  `quarantine/` sources), `build_report` / `report_json` (source,
  bucket, reason, detail, UTC timestamp). No GCP imports, no I/O.
- `main.py` — the `resize_image` CloudEvent entry point. Parses
  the event, applies the rules, then downloads the original,
  resizes it to 128/256/512 and uploads the thumbnails, returning
  the output blob names + dimensions. Storage is behind the
  `StorageClient` seam (`download` / `upload`): `LocalStorage`
  is a filesystem fake used by default in tests and local runs,
  `GcsStorage` is the real client, imported lazily so no test
  ever needs credentials. From commit 3: bytes Pillow cannot read
  are quarantined (copy + JSON report, original left in place,
  result `status: "quarantined"`) instead of crashing, and a
  transient download/upload failure raises so the event is
  retried — except a missing object, which is gone for good and
  is still logged and dropped.
- `deploy.sh` — the deploy (commit 4): creates the runtime
  service account if missing, grants it least-privilege IAM (see
  below), and deploys with `--retry` so commit 3's raised
  transient failures actually redeliver. `PROJECT_ID` and
  `IMAGE_RESIZE_BUCKET` come from the environment; nothing in
  the script holds a real project id, bucket name or secret.
  `--dry-run` prints every gcloud command and runs none of
  them. Preflight checks fail early with the fix spelled out if
  the bucket does not exist or an API is not enabled.
- `requirements.txt` — functions-framework (pinned to the same
  version as the 00 case) + google-cloud-storage + Pillow 13.0.0
  (pinned, tested locally — see below).
- `tests/test_resize.py` — 26 tests for the pure rules.
- `tests/test_resize_pillow.py` — 16 tests for the Pillow resize.
- `tests/test_main.py` — 22 tests for the handler, with fake
  CloudEvents and `LocalStorage`. No GCP credentials, no network.
- `tests/test_quarantine.py` — 11 tests for the quarantine
  helpers. Stdlib only.
- `tests/test_deploy.py` — 10 tests for `deploy.sh` (commit 4).
  Stdlib only: they run the script in `--dry-run` mode and
  assert on the commands it would run — the deploy command
  carries `--retry`, the IAM grants are least-privilege, and
  missing config fails loudly. No GCP credentials, no network,
  and dry-run never invokes gcloud at all (proven by a trap
  `gcloud` on PATH). From commit 5 the script-presence test
  asserts bash-runnability (shebang + `set -euo pipefail` +
  `bash -n`) instead of the executable bit — the GitHub web UI
  drops the bit on upload, which failed that test in CI on
  PR #15 (84/85); see the day-5 section.
- `.gitignore` — `__pycache__/`, `*.pyc`, `.venv/`, `.pytest_cache/`.
- `README.md` — this file.

## Run it locally

```bash
cd "02 - CloudFunctions-ImageResize"
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m pytest tests/ -v   # 85 tests, no GCP credentials needed
```

The handler can also be run under the Functions Framework for a
smoke test. Point it at a local directory and it resizes for real
— no bucket, no credentials:

```bash
export IMAGE_RESIZE_LOCAL_ROOT=/tmp/resize-demo
mkdir -p /tmp/resize-demo/cafe-uploads/uploads
# put a JPEG at /tmp/resize-demo/cafe-uploads/uploads/menu.jpg, then:
functions-framework --target resize_image --signature-type cloudevent --debug
```

Without `IMAGE_RESIZE_LOCAL_ROOT` the handler builds a real
`GcsStorage` client, which needs Application Default Credentials —
that is expected in the deployed function, not locally.

## Deploy

```bash
PROJECT_ID=my-gcp-project IMAGE_RESIZE_BUCKET=my-photo-bucket ./deploy.sh
```

Before the first deploy, enable the APIs the function needs
(Cloud Functions, Cloud Run, Cloud Storage, Eventarc, Cloud
Build) and create the bucket — the script checks both and fails
early with the exact fix if either is missing, but it creates
neither. `deploy.sh` creates the runtime service account
(`resize-image-runner`) if it is missing, grants it the
least-privilege roles in the IAM section below, and deploys
`resize-image` (gen2, Python 3.12, Sydney region) with
`--trigger-bucket` on your bucket and `--retry`. Defaults:
512 MiB memory, 60 s timeout, max 10 instances — a 10 MiB
source decodes and resizes three times in well under a minute,
and the instance cap bounds the bill if retries ever multiply
executions. All of it is overridable by environment variable
(`REGION`, `FUNCTION_NAME`, `SERVICE_ACCOUNT_NAME`, `MEMORY`,
`TIMEOUT`, `MAX_INSTANCES`); `./deploy.sh --dry-run` prints
every command first so you can read the deploy before running
it. **Not run yet** — no real GCP project, bucket or deploy has
been used for this case; the script and its tests are the
deliverable, the first real deploy is still to come.

## IAM — least privilege (commit 4)

The function runs as its own service account, not as the
deployer, and the account gets only the roles the handler's two
storage calls need. Nothing in this case gets Owner or Editor —
a compromised function should not be able to redeploy itself,
delete objects, or read the whole project.

| Identity | Roles | Why |
| --- | --- | --- |
| `resize-image-runner` runtime service account | Storage Object Viewer (`roles/storage.objectViewer`) on the bucket; Storage Object User (`roles/storage.objectUser`) on the bucket, conditioned to `thumbs/` or `quarantine/` prefixes | Read the source upload; write thumbnails and quarantine reports. Object User (not Creator) so a retried event can overwrite its own thumbnail; the condition confines write/delete to those prefixes, and there is no bucket admin. |
| Eventarc trigger service account (Compute Engine default SA) | Cloud Run Invoker (`roles/run.invoker`) on the function | Lets the trigger invoke the function. gcloud normally grants this when the trigger is created; the script states it explicitly so the deploy does not depend on that side effect. |
| Whoever runs `deploy.sh` | Cloud Functions Developer (`roles/cloudfunctions.developer`), Service Account User (`roles/iam.serviceAccountUser`) on the runtime account | Deploy the function and attach the runtime account — but not run as it, and not grant roles. Granted by an admin, not by this script. |

One correction to the plan: the commit-4 sketch said Object
Creator on `thumbs/` only, but commit 3's quarantine path also
writes — the quarantined copy and its JSON report under
`quarantine/`. A thumbs/-only grant would make a poison file's
quarantine upload fail with 403, the handler would raise, and
Eventarc would retry a file that can never succeed — the exact
loop commit 3 was built to avoid. So the create grant carries
an IAM condition allowing both prefixes (`thumbs/` or
`quarantine/`) and nothing else. The condition is the boundary
that makes "Object User" least-privilege here: without it
the function could write anywhere in the bucket, including
over the originals.

## 2026-12-07 — Day 2: Pillow resize + GCS download/upload

The "would resize" log line from day 1 is now real work. For a
due event the handler downloads the original from the bucket,
calls `resize_image_bytes` once per target size (128, 256, 512),
and uploads each thumbnail to `thumbs/<size>/<basename>` with
the matching content type. It returns the three output blob
names, their dimensions and their formats — Cloud Functions
ignores the return value, but tests and local runs assert on it.

Three design points worth knowing:

- **The resize is bytes in, bytes out.** `resize_image_bytes`
  takes the source bytes and returns resized bytes; it knows
  nothing about buckets. That is why it can be tested with
  images built in memory and no fixture files, and why a bad
  file raises `ValueError` instead of producing a corrupt
  thumbnail — the handler catches that, logs it, and returns
  without crashing (a crash would be retried forever).
- **Never upscale, honour orientation.** A 64 px source asked
  for 512 px stays 64 px — upscaling a thumbnail invents pixels
  nobody asked for. EXIF orientation is applied before sizing,
  so a phone photo stored sideways comes out the right way up
  instead of a correctly-sized sideways thumbnail.
- **Storage is a seam, not a dependency.** The handler only
  ever calls `download` / `upload` on a `StorageClient`. Tests
  use `LocalStorage` (plain files under a root directory, with
  a guard against blob names escaping it); the deployed
  function uses `GcsStorage`, whose `google.cloud.storage`
  import is lazy so importing `main.py` never needs the GCP
  libraries. `IMAGE_RESIZE_LOCAL_ROOT` selects the local fake
  without a code change.

Honest limits: no real GCP project, no bucket, no real deploy —
the GCS path is a seam with a local fake plus a stubbed-client
test, not a live upload. The source is decoded once per target
size (three decodes for three thumbnails); at ≤10 MiB per image
that is simpler than sharing one decoded image, and the cost
notes in commit 5 will say so with numbers.

## 2026-12-08 — Day 3: poison-file report + retries

Day 2 left two loose ends, and both are about the same question:
what happens when the function *fails*? A file Pillow cannot
read was logged and dropped — nobody would ever see it unless
they read the logs, and the file sat in the bucket untouched.
A download or upload failing on a network error was also logged
and dropped, which silently loses a good file. Both are fixed
now, in opposite directions, because the two failures are
opposites:

- **Permanent failure → quarantine, never raise.** Bytes that
  will never resize get copied to `quarantine/<basename>` with a
  JSON report next to them (`quarantine/<basename>.report.json`:
  source, bucket, reason `unreadable-image`, the error detail,
  UTC timestamp), and the handler returns
  `status: "quarantined"`. Raising would retry a file that can
  never succeed — a loop. The original is left in place on
  purpose: deleting a user's upload is destructive, and the cafe
  may want to re-upload a fixed version. Quarantine is
  idempotent (same keys on a retry), and a file already under
  `quarantine/` is skipped by `should_process` — that guard is
  load-bearing, because the quarantined copy *is* a valid image
  with a valid content type, so without it its own upload would
  trigger the function again and re-quarantine itself forever.
- **Transient failure → raise, so the event retries.** A
  download or thumbnail upload failing on a network or
  permissions error now raises after logging, instead of
  returning `None` and looking like a success. That only
  redelivers when the function is deployed with retry enabled —
  commit 4 wires `--retry` into `deploy.sh` — but even without
  it the failed execution shows up as an error in logs and
  metrics instead of silently dropping a good file. Uploads are
  idempotent (same keys rewritten), so a retry finishes the
  thumbnails the first attempt missed. The one download failure
  that still returns `None` is a missing object: the file was
  deleted between trigger and download, so there is nothing to
  resize, nothing to quarantine, and retrying will not bring it
  back.

Honest limits: no real GCP project, no bucket, no real deploy —
the retry behaviour is the handler raising, verified with a
failing-storage fake; whether Eventarc actually redelivers
depends on the `--retry` flag commit 4 adds, which is not
deployed or tested against a real function yet.

## 2026-12-09 — Day 4: deploy.sh + --retry + IAM

Day 3 ended with the retry half-built: the handler raises on a
transient failure, but nothing had told Eventarc to redeliver —
that is a deploy-time decision, and it lands now. `deploy.sh`
deploys `resize-image` with `--retry`, so a raised transient
failure is redelivered with backoff instead of dropping a good
file, while poison files still quarantine instead of raising
and never consume a retry. The script also creates the runtime
service account and grants it only what the handler needs:
read the bucket, create under `thumbs/` or `quarantine/` and
nowhere else (IAM condition), plus the trigger's invoke
permission on the function. The deployer still needs its own
roles (Functions Developer + Service Account User) granted by
an admin — the script never grants roles to its caller.

Three design points worth knowing:

- **The retry is a deploy flag, not code.** The handler cannot
  retry itself — it can only raise and let the platform decide.
  That is why the test for `--retry` reads the deploy command
  the script would run, not the handler: `tests/test_deploy.py`
  runs `deploy.sh --dry-run` and asserts the printed
  `gcloud functions deploy` line carries `--retry` (plus
  `--gen2`, the trigger bucket, the entry point, the runtime
  and the service account). A comment mentioning `--retry`
  would pass a naive grep; the test checks the command line.
- **Dry-run is the test seam.** The script's `run` helper
  prints commands instead of executing them in `--dry-run`
  mode, and dry-run uses only bash builtins — no `gcloud`, no
  `dirname`, no network — so the tests prove it two ways: with
  an empty PATH, and with a trap `gcloud` on PATH that fails
  loudly if called. The same mode lets a human read the whole
  deploy before running it.
- **The IAM condition had to cover quarantine too.** The plan
  said Object Creator on `thumbs/` only, but the handler writes
  quarantine reports as well. Writing the condition from the
  handler's actual calls — not from the plan — is what caught
  it; a thumbs/-only grant would have turned every poison file
  into an infinite retry loop.

Honest limits: no real GCP project, no bucket, no real deploy —
`deploy.sh` has never run against gcloud (no gcloud in this
environment, so the exact `--condition` flag spelling and the
trigger-SA invoker grant are from the gcloud docs, not a live
run). The full suite was re-run locally on 9 Dec 2026: **85/85
passing** (75 existing handler/rule tests + 10 new deploy
tests), no GCP credentials needed. Retry behaviour itself is
still only proven by a real transient failure on a real upload.

## 2026-12-10 — Day 5: cost notes + CI fix + case finished

### What it costs per image (indicative — check current pricing)

Cloud Functions 2nd gen bills like Cloud Run (request-based
billing): three meters — requests, vCPU-time, memory-time —
plus GCS storage, operations and egress. The rates below are
published us-central1 indicative rates (they agree across
Google's pricing pages and third-party trackers checked
Oct–Dec 2026); the function deploys to australia-southeast1
(Sydney), a Tier 2 region, so its rates are higher — **check
current pricing** before quoting a number to anyone.

| Meter | Indicative rate (us-central1) | Free tier / month |
| --- | --- | --- |
| Requests | $0.40 per million after free tier | 2,000,000 |
| vCPU-time | $0.000024 per vCPU-second | 180,000 vCPU-seconds |
| Memory-time | $0.0000025 per GiB-second | 360,000 GiB-seconds |
| GCS Standard storage | ~$0.020 per GB-month | 5 GB (Always Free) |
| GCS operations | ~$0.05 per 10,000 Class A (writes), ~$0.004 per 10,000 Class B (reads) | 5,000 Class A / 50,000 Class B |
| Egress to the internet | ~$0.12/GB general; ~$0.19/GiB to Australian destinations | 100 GiB/month from North America only — no free egress allowance to Australia |

Per image, one upload = one invocation:

- **Request fee:** $0.40 / 1,000,000 = $0.0000004.
- **Memory-time:** 512 MiB = 0.5 GiB. Execution time is NOT
  measured (no real deploy yet) — assume ~2 s for a ≤10 MiB
  image decoded three times: 0.5 × 2 = 1 GiB-second, so
  $0.0000025 per image.
- **vCPU-time:** also metered ($0.000024/vCPU-second
  indicative); the vCPU allocated to a 512 MiB gen2 function
  is set by the platform and is not stated here — check the
  Cloud Run pricing page or your first bill. It is the same
  order of magnitude as memory-time, not zero, so the totals
  below are memory + requests only and understate the real
  figure slightly.
- **Storage:** a 2 MiB original + ~0.5 MiB of thumbnails is
  ~2.5 MiB stored until deleted → ~$0.00005 per image-month.
- **Operations:** 1 download + 3 thumbnail uploads per image
  (a quarantine write only on poison files) → ~$0.000015 per
  image. Negligible next to compute.
- **Egress:** downloads from the bucket to the function in the
  same region are not charged. Egress is charged when the feed
  serves thumbnails to browsers — that meter grows with
  readers, not uploads, and at ~$0.19/GiB to Australian
  destinations it is the largest per-GB rate in this case.
  Serving thumbnails through a CDN is the lever if that ever
  matters; at cafe volumes it does not.

Worked totals (memory-time + requests only, indicative,
excluding vCPU-time — add it from your bill):

| Uploads / month | Compute (GiB-s) | Billable after free tier | Indicative cost |
| --- | --- | --- | --- |
| 1,000 | 1,000 | $0 (inside free tier) | $0 |
| 10,000 | 10,000 | $0 | $0 |
| 100,000 | 100,000 | $0 | $0 |
| 500,000 | 500,000 | 140,000 GiB-s | ~$0.35 |
| 1,000,000 | 1,000,000 | 640,000 GiB-s | ~$1.60 |

The free tier is the whole story at cafe volumes: 360,000
GiB-seconds covers roughly 360,000 images a month at the
assumed 1 GiB-second each, and the 2M-request allowance is
never the binding limit. A cafe uploading 5,000 photos a month
pays $0 for the function and ~$0.25/month to store them
(5,000 × 2.5 MiB ≈ 12.5 GB × $0.020). The bill only starts
when uploads pass a few hundred thousand a month — and even at
a million images a month the function itself is a couple of
dollars, before vCPU-time. Egress to readers, not invocations,
is what to watch.

Two things that would change the numbers: the three-decodes-
per-image design (day 2) costs ~3× the decode CPU of sharing
one decoded image — at the assumed 2 s per invocation, sharing
the decode might save ~1 s, i.e. ~$0.0000012 per image, which
is not worth the added complexity until uploads pass the free
tier; and the 10 MiB source limit caps the worst case — a
10 MiB source is the most expensive single image, and the cap
is what bounds it.

### The CI fix (PR #15: 84/85)

PR #15's CI run failed one test,
`test_deploy_script_exists_and_is_strict`, on
`assert os.access(DEPLOY_SH, os.X_OK)`. The cause was not the
script: files created through the GitHub web UI are uploaded
without the executable bit, so git records `deploy.sh` as mode
100644 and the bit is absent in the CI checkout. The test was
asserting a property of how the file was uploaded, not of
whether the script is correct. The fix, in this commit: the
test now asserts bash-runnability instead — the shebang is
`#!/usr/bin/env bash` (or `#!/bin/bash`), `set -euo pipefail`
is present, and `bash -n` passes. The executable bit is not
required to deploy: the deploy runs as `bash deploy.sh`, and
anyone who wants `./deploy.sh` to work locally runs
`chmod +x deploy.sh` once. No other file changed for this fix —
the assertion lived in exactly one test. The general lesson
travels beyond this repo: a test must never assert on file
metadata the upload path does not preserve — assert on what
the file does, not on how it arrived.

### Load-test sketch (how to prove the numbers)

The costs above are quota arithmetic, not a measured bill. To
prove them on the first real deploy: upload 100 known images,
read the function's average execution time from Cloud Run
metrics, multiply out the three meters, and compare against
the billing report after 24 hours. If the average execution
time is far from the assumed 2 s, the per-image figure moves
linearly with it — that one metric is the whole estimate.
Retries multiply invocations (a transient failure that
succeeds on retry costs two invocations, not one), so the
retry rate is the second number to watch; poison files cost
one invocation plus one quarantine write each and never retry.

### Case finished — what it does end-to-end

Upload an image to the bucket and three thumbnails (128, 256,
512 px) appear under `thumbs/` with no further action; a file
Pillow cannot read is quarantined under `quarantine/` with a
JSON report instead of looping forever; a transient failure
raises so Eventarc redelivers it (`--retry` in the deploy);
the deploy itself is scripted, dry-runnable, and grants the
function least-privilege IAM (read the bucket, create only
under `thumbs/` / `quarantine/`). 85 tests, no GCP credentials
needed, no real project touched.

Honest limits, carried over and still true at close: `deploy.sh`
has never run against a real GCP project, bucket or upload, so
the trigger firing, the thumbnails landing, and a transient
failure actually redelivering are all still unproven live; the
GCS path is a seam tested only against the injected local fake
and a stubbed client; Firestore is not part of this case (no
`firestore.rules` file), so there is nothing to validate there;
the ~2 s execution time behind every cost number is an
assumption, not a measurement; and the Sydney Tier 2 rates
were not verified — check current pricing. The first real
deploy is the remaining work, and it is a deployment task, not
a code task.

## What I will add next

Nothing — the case is finished. The five commits below are the
complete record; the next case starts in a new folder when the
next day's work begins.

- Commit 1 (done 2026-12-06): scaffold + pure rules — `resize.py`
  (sizes, 10 MiB limit, content types, `parse_event` /
  `should_process` / `output_key`, thumbnail guard), `main.py`
  (thin handler, logs the decision, no resize yet), tests:
  31/31 passing with no GCP credentials.
- Commit 2 (done 2026-12-07): Pillow resize + GCS download/upload
  — the handler downloads the original, resizes to 128/256/512,
  uploads the thumbnails; tests 56/56 passing with no GCP
  credentials.
- Commit 3 (done 2026-12-08): poison-file report + retries — a
  file Pillow cannot read is quarantined under `quarantine/`
  with a JSON report (original left in place), a file already
  under `quarantine/` is skipped so it cannot re-trigger itself,
  and transient download/upload failures raise so the event is
  retried; 75 tests total, no GCP credentials needed (11 new
  quarantine-helper tests, 6 new handler tests, 2 new rule
  tests).
- Commit 4 (done 2026-12-09): `deploy.sh` + IAM least-privilege
  (runtime service account: Storage Object Viewer on the bucket
  + Object User conditioned to `thumbs/`/`quarantine/` only;
  trigger SA gets Run Invoker; deployer needs Functions
  Developer + Service Account User) + `--retry` so transient
  failures redeliver; 10 new deploy tests (dry-run assertions,
  no gcloud, no credentials) — 85 tests total, **85/85 passing
  locally on 9 Dec 2026**. The script has
  NOT been run against a real project yet.
- Commit 5 (done 2026-12-10): cost notes at real volume +
  CI fix + case finished — per-image cost table (free tier
  covers ~360,000 images/month at the assumed 1 GiB-second
  each; ~$1.60 per million images after the free tier,
  memory + requests only, indicative), the
  `test_deploy_script_exists_and_is_strict` fix (bash-runnability
  instead of the executable bit the web UI drops; PR #15 was
  84/85 in CI), and the load-test sketch. 85 tests total, no
  GCP credentials needed.

## Case status — day 5 of 5: FINISHED

Everything that can be built without a real project is now
built and closed: the resize is real and tested, failure has
two honest outcomes (quarantine for poison files,
raise-and-retry for transient failures), the deploy that makes
the retry real is scripted, least-privilege, and tested in
dry-run, the cost of running it is worked out with the free
tier doing the heavy lifting at cafe volumes, and the one CI
failure the case ever had is fixed at its root cause instead
of worked around. What is still missing is everything that
touches real GCP: running `deploy.sh`, the bucket, and a real
upload to prove the trigger fires, the thumbnails land, and a
transient failure actually redelivers.

Honest limits: no real deploy, no bucket created, no live GCS
upload yet — the GCS path is a seam with a local fake. The cost
notes above are quota arithmetic from the code and published
indicative rates, not a measured bill, until the function has
served a real upload.
