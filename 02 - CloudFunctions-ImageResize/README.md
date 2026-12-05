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

## Files (commit 1 of 5)

- `resize.py` — the pure rules, no GCP imports: target sizes
  (128, 256, 512), the 10 MiB source limit, the three image
  content types, `parse_event`, `should_process`, `output_key`.
  A source already under `thumbs/` is never re-processed.
- `main.py` — the `resize_image` CloudEvent entry point. Thin:
  parse the event, apply the rules, log the skip reason for a
  skipped event. For a due event it logs "would resize ..." and
  returns — the Pillow resize + GCS download/upload land in
  commit 2.
- `requirements.txt` — functions-framework (pinned to the same
  version as the 00 case) + google-cloud-storage (listed now so
  the deploy surface is visible; first used in commit 2).
- `tests/test_resize.py` — 24 tests for the pure rules.
- `tests/test_main.py` — 7 tests for the handler, with fake
  CloudEvents. No GCP credentials, no network.
- `.gitignore` — `__pycache__/`, `*.pyc`, `.venv/`, `.pytest_cache/`.
- `README.md` — this file.

## Run it locally

```bash
cd "02 - CloudFunctions-ImageResize"
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m pytest tests/ -v   # 31 tests, no GCP credentials needed
```

The handler can also be run under the Functions Framework for a
smoke test, but without credentials the resize path (commit 2)
cannot download anything — that is expected locally:

```bash
functions-framework --target resize_image --signature-type cloudevent --debug
```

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

## What I will add next

- Commit 1 (done 2026-12-06): scaffold + pure rules — `resize.py`
  (sizes, 10 MiB limit, content types, `parse_event` /
  `should_process` / `output_key`, thumbnail guard), `main.py`
  (thin handler, logs the decision, no resize yet), tests:
  31/31 passing with no GCP credentials.
- Commit 2: Pillow resize + GCS download/upload — the handler
  downloads the original, resizes to 128/256/512, uploads the
  thumbnails, and the "would resize" log line becomes real work.
- Commit 3: poison-file report + retries — a file that fails the
  resize is logged and quarantined instead of retried forever.
- Commit 4: `deploy.sh` + IAM least-privilege (runtime service
  account: Storage Object Viewer on the source + Object Creator
  on `thumbs/`, nothing else).
- Commit 5: cost notes at real volume + case finished.

## Case status — day 1 of 5

The scaffold is in place and the rules are tested: an image
upload is recognised, a non-image / empty / oversize / thumbnail
upload is skipped with a logged reason, and a malformed event
never crashes the function. No real resize happens yet — that
is commit 2.

Honest limits: no real deploy, no bucket created, no real
resize yet, Pillow not wired in. The cost notes in commit 5
will be quota arithmetic from the code, not a measured bill,
until the function has served a real upload.
