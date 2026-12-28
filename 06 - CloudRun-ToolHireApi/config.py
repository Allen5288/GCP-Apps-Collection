"""Environment config for the tool hire API — validated, fail-fast.

Day 4 wires the service for Cloud Run, which injects ``$PORT`` and
runs the container with whatever env vars ``deploy.sh`` sets. A
typo there (``PORT=eighty``, ``TOOLHIRE_USE_LOCAL=yes``) should
stop the container at startup with a message naming the variable,
not surface later as connection refused, a silent fall-back to
Firestore, or — worst — a deployed service quietly running on the
in-memory store and losing every hire on scale-to-zero. Days 1-3
had exactly that silent fall-back (no ``GCP_PROJECT`` meant
in-memory); this module removes it. Local runs now say so
explicitly: ``TOOLHIRE_USE_LOCAL=1 python3 main.py``.

``load_config`` is pure: it takes a mapping (``os.environ`` by
default) and returns a frozen ``Config`` or raises ``ConfigError``.
No GCP imports, so tests cover every branch with no credentials.

Variables:
    PORT                          Port to listen on. Cloud Run
                                  injects this (8080 by default
                                  there); locally it defaults to
                                  8080. Integer 1-65535.
    TOOLHIRE_USE_LOCAL            ``1``/``true`` forces the
                                  in-memory store (local runs);
                                  ``0``/``false``/unset means
                                  Firestore. Anything else is an
                                  error, not a guess.
    TOOLHIRE_COLLECTION_PREFIX    Prefix for the three Firestore
                                  collections (``tools``, ``hires``,
                                  ``reservations``). Defaults to
                                  ``toolhire_`` (also when set but
                                  empty) so this case cannot
                                  collide with generic collection
                                  names other cases in the same
                                  project may use. Letters, digits,
                                  ``-`` and ``_``, up to 32 chars,
                                  not starting with ``__``
                                  (reserved by Firestore).
    GCP_PROJECT                   Optional project id for the
                                  Firestore client. Unset means
                                  "let the client library discover
                                  it" (on Cloud Run that is the
                                  service's own project).
                                  ``deploy.sh`` sets it explicitly.
                                  If set it must look like a
                                  project id: lowercase letters,
                                  digits and hyphens, 6-30 chars,
                                  starting with a letter.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Mapping

DEFAULT_PORT = 8080
DEFAULT_COLLECTION_PREFIX = "toolhire_"

_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")

_TRUE = {"1", "true"}
_FALSE = {"0", "false", ""}


class ConfigError(ValueError):
    """Raised with an operator-safe message when env config is bad."""


@dataclass(frozen=True)
class Config:
    port: int = DEFAULT_PORT
    use_local: bool = False
    collection_prefix: str = DEFAULT_COLLECTION_PREFIX
    project: str | None = None


def _parse_port(raw: str | None) -> int:
    if raw is None or raw.strip() == "":
        return DEFAULT_PORT
    try:
        port = int(raw.strip(), 10)
    except ValueError:
        raise ConfigError(
            f"PORT must be an integer between 1 and 65535, got {raw!r}"
        ) from None
    if not 1 <= port <= 65535:
        raise ConfigError(
            f"PORT must be an integer between 1 and 65535, got {raw!r}"
        )
    return port


def _parse_use_local(raw: str | None) -> bool:
    if raw is None:
        return False
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(
        "TOOLHIRE_USE_LOCAL must be 1/true (in-memory store) or "
        f"0/false/unset (Firestore), got {raw!r}"
    )


def _parse_collection_prefix(raw: str | None) -> str:
    if raw is None or raw.strip() == "":
        return DEFAULT_COLLECTION_PREFIX
    value = raw.strip()
    if value.startswith("__") or not _PREFIX_RE.match(value):
        raise ConfigError(
            "TOOLHIRE_COLLECTION_PREFIX must be up to 32 characters "
            "of letters, digits, '-' or '_' and not start with '__', "
            f"got {raw!r}"
        )
    return value


def _parse_project(raw: str | None) -> str | None:
    if raw is None or raw.strip() == "":
        return None
    value = raw.strip()
    if not _PROJECT_RE.match(value):
        raise ConfigError(
            "GCP_PROJECT must be a project id (6-30 lowercase "
            f"letters, digits and hyphens), got {raw!r}"
        )
    return value


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Validate ``env`` (default ``os.environ``) into a ``Config``."""
    source = os.environ if env is None else env
    return Config(
        port=_parse_port(source.get("PORT")),
        use_local=_parse_use_local(source.get("TOOLHIRE_USE_LOCAL")),
        collection_prefix=_parse_collection_prefix(
            source.get("TOOLHIRE_COLLECTION_PREFIX")
        ),
        project=_parse_project(source.get("GCP_PROJECT")),
    )
