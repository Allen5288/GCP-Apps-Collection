# WaitlistApi — Cloud Run container (day 4).
#
# Slim Python, stdlib HTTP server (main.py), one runtime dependency
# (google-cloud-firestore, pinned in requirements.txt). The service
# listens on $PORT — Cloud Run injects it; 8080 is the local
# default — and config.py validates the environment at startup, so
# a bad PORT / WAITLIST_USE_LOCAL / WAITLIST_COLLECTION stops the
# container with a named error instead of serving wrongly.
#
# Only the three runtime modules are copied: tests and seed.py stay
# out of the image (see .dockerignore). Runs as a non-root user;
# nothing in the service writes to disk.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

WORKDIR /app

# Dependencies first, so a code-only change reuses this layer.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config.py main.py waitlist.py .

RUN useradd --create-home --shell /bin/bash appuser
USER appuser

EXPOSE 8080

# main.py reads $PORT via config.load_config(); no shell needed.
CMD ["python", "main.py"]
