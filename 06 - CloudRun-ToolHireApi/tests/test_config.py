"""Tests for config.py — env validation at startup (day 4).

The point is fail-fast: a typo in the Cloud Run env vars stops the
container naming the variable, instead of a silent fall-back (an
unrecognised TOOLHIRE_USE_LOCAL quietly meaning Firestore, or
a deployed service running on the in-memory store and losing
every hire on scale-to-zero). Pure mapping in, Config or
ConfigError out — no os.environ mutation, no GCP, no network.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config, ConfigError, load_config  # noqa: E402
from main import FirestoreStore  # noqa: E402


def test_defaults_are_cloud_run_shaped():
    cfg = load_config({})
    assert cfg == Config(port=8080, use_local=False,
                         collection_prefix="toolhire_", project=None)


def test_port_from_cloud_run_env():
    assert load_config({"PORT": "9090"}).port == 9090
    assert load_config({"PORT": " 8080 "}).port == 8080
    assert load_config({"PORT": ""}).port == 8080


@pytest.mark.parametrize("raw", ["eighty", "0", "-1", "65536", "80.5"])
def test_bad_port_is_named(raw):
    with pytest.raises(ConfigError, match="PORT"):
        load_config({"PORT": raw})


@pytest.mark.parametrize("raw,expected", [
    ("1", True), ("true", True), ("TRUE", True),
    ("0", False), ("false", False), ("", False),
])
def test_use_local_accepts_only_known_values(raw, expected):
    assert load_config({"TOOLHIRE_USE_LOCAL": raw}).use_local is expected


@pytest.mark.parametrize("raw", ["yes", "on", "local", "2"])
def test_use_local_typo_fails_instead_of_guessing(raw):
    # The dangerous case: "yes" meaning local in someone's head
    # while the old `== "1"` check silently meant Firestore.
    with pytest.raises(ConfigError, match="TOOLHIRE_USE_LOCAL"):
        load_config({"TOOLHIRE_USE_LOCAL": raw})


def test_collection_prefix_override_and_default():
    env = {"TOOLHIRE_COLLECTION_PREFIX": "toolhire_"}
    assert load_config(env).collection_prefix == "toolhire_"
    # Empty means the default, never the bare generic names.
    assert load_config(
        {"TOOLHIRE_COLLECTION_PREFIX": ""}).collection_prefix == "toolhire_"


@pytest.mark.parametrize("raw", ["__reserved", "has space", "a/b", "x" * 33])
def test_bad_collection_prefix_is_named(raw):
    with pytest.raises(ConfigError, match="TOOLHIRE_COLLECTION_PREFIX"):
        load_config({"TOOLHIRE_COLLECTION_PREFIX": raw})


def test_project_optional_but_validated_when_set():
    assert load_config({"GCP_PROJECT": "my-library-123"}).project == "my-library-123"
    assert load_config({"GCP_PROJECT": ""}).project is None
    for raw in ("My_Project", "abc", "-leading-hyphen", "has space"):
        with pytest.raises(ConfigError, match="GCP_PROJECT"):
            load_config({"GCP_PROJECT": raw})


def test_full_deployed_env():
    # Exactly what deploy.sh sets (and never TOOLHIRE_USE_LOCAL).
    cfg = load_config({
        "PORT": "8080",
        "GCP_PROJECT": "demo-project",
        "TOOLHIRE_COLLECTION_PREFIX": "toolhire_",
    })
    assert cfg == Config(port=8080, use_local=False,
                         collection_prefix="toolhire_",
                         project="demo-project")


class _FakeClient:
    """Records the collection names FirestoreStore asks for."""

    def __init__(self):
        self.names = []

    def collection(self, name):
        self.names.append(name)
        return object()


def test_prefix_reaches_every_firestore_collection():
    # The generic names could collide with other cases in the
    # same project, so the prefix must hit all three collections.
    # _collections is lazy, so touch it to force construction.
    client = _FakeClient()
    FirestoreStore(client=client, prefix="toolhire_")._collections
    assert client.names == [
        "toolhire_tools",
        "toolhire_hires",
        "toolhire_reservations",
    ]
    default = _FakeClient()
    FirestoreStore(client=default)._collections
    assert default.names == client.names
