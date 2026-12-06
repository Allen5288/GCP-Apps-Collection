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
                           └── no: log the skip reason, return
```

One bucket holds both the originals and the thumbnails. The
thumbnails live under `thumbs/<size>/` with a flat basename
(`uploads/cafe/menu.jpg` → `thumbs/128/menu.jpg`), so the feed
reads `thumbs/128/` as a flat list and never has to guess which
subfolder a thumbnail landed in.

## Files (commit 2 of 5)

- `resize.py` — the pure rules, no GCP imports: target sizes
  (128, 256, 512), the 10 MiB source limit, the three image
  content types, `parse_event`, `should_process`, `output_key`.
  A source already under `thumbs/` is never re-processed. From
  commit 2 it also holds the Pillow resize itself:
  `resize_image_bytes` — aspect ratio kept, never upscaled,
  EXIF orientation honoured, JPEG quality 85, PNG stays PNG,
  `ValueError` on bytes that are not a readable image.
- `main.py` — the `resize_image` CloudEvent entry point. Parses
  the event, applies the rules, then downloads the original,
  resizes it to 128/256/512 and uploads the thumbnails, returning
  the output blob names + dimensions. Storage is behind the
  `StorageClient` seam (`download` / `upload`): `LocalStorage`
  is a filesystem fake used by default in tests and local runs,
  `GcsStorage` is the real client, imported lazily so no test
  ever needs credentials.
- `requirements.txt` — functions-framework (pinned to the same
  version as the 00 case) + google-cloud-storage + Pillow 13.0.0
  (pinned, tested locally — see below).
- `tests/test_resize.py` — 24 tests for the pure rules.
- `tests/test_resize_pillow.py` — 15 tests for the Pillow resize.
- `tests/test_main.py` — 13 tests for the handler, with fake
  CloudEvents and `LocalStorage`. No GCP credentials, no network.
- `.gitignore` — `__pycache__/`, `*.pyc`, `.venv/`, `.pytest_cache/`.
- `README.md` — this file.

## Run it locally

```bash
cd "02 - CloudFunctions-ImageResize"
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m pytest tests/ -v   # 56 tests, no GCP credentials needed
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

## Deploy (sketch — NOT RUN yet)

```bash
gcloud functions deploy resize-image --gen2 --runtime python312 \
    --trigger-bucket <bucket> --entry-point resize_image \
    --region australia-southeast1
```

The deploy script + IAM least-privilege land in commit 4. Before
the first deploy, enable the APIs the function needs (Cloud
Functions, Cloud Run, Cloud Storage) and create the bucket — the
deploy itself does not do that, and the first upload would
trigger nothing without it.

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

## What I will add next

- Commit 1 (done 2026-12-06): scaffold + pure rules — `resize.py`
  (sizes, 10 MiB limit, content types, `parse_event` /
  `should_process` / `output_key`, thumbnail guard), `main.py`
  (thin handler, logs the decision, no resize yet), tests:
  31/31 passing with no GCP credentials.
- Commit 2 (done 2026-12-07): Pillow resize + GCS download/upload
  — the handler downloads the original, resizes to 128/256/512,
  uploads the thumbnails; tests 56/56 passing with no GCP
  credentials.
- Commit 3: poison-file report + retries — a file that fails the
  resize is logged and quarantined instead of retried forever.
- Commit 4: `deploy.sh` + IAM least-privilege (runtime service
  account: Storage Object Viewer on the source + Object Creator
  on `thumbs/`, nothing else).
- Commit 5: cost notes at real volume + case finished.

## Case status — day 2 of 5

The resize is real and tested: a due upload produces three
thumbnails with the right sizes and formats, a non-image /
empty / oversize / thumbnail upload is still skipped with a
logged reason, and a file Pillow cannot read is logged and
dropped instead of crashing the function. What is still missing
is everything that touches real GCP: the deploy, the bucket, the
IAM, and the poison-file quarantine in commit 3.

Honest limits: no real deploy, no bucket created, no live GCS
upload yet — the GCS path is a seam with a local fake. The cost
notes in commit 5 will be quota arithmetic from the code, not a
measured bill, until the function has served a real upload.
