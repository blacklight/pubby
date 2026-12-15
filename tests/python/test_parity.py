"""
Rust/Python SDK parity harness.

Loads the shared fixtures under ``tests/fixtures/parity/`` — the same
files ``tests/rust/tests/parity.rs`` iterates — and checks that parsing
and building produce the canonical, key-order-independent JSON output
in both SDKs.  Every fixture ``kind`` and ``builder`` must be handled
here and in the Rust harness; adding a case to a fixture without
support in one of the harnesses fails CI.

Fixture conventions:

- ``@context`` is stripped recursively from actual output before
  comparison (both SDKs emit the same ``AP_CONTEXT``; embedding it in
  every fixture would be noise).
- ``object_roundtrip``/``activity_roundtrip``/``actor_roundtrip`` cases
  parse ``input`` through the model and compare the re-emitted document
  with ``expected``.
- ``build_activity`` cases call the named module-level builder with the
  given ``args`` and compare with ``expected``.
- ``actor_document`` cases build a handler from the given ``config``
  (an ``ActorConfig`` dict) with the shared test key
  (``tests/fixtures/parity/test_key.pem``) and compare the emitted actor
  document with ``expected``.
- ``inbox_interaction`` cases process ``activities`` in order through a
  fresh inbox processor (signature verification skipped, ``cached_actors``
  pre-seeded so no HTTP happens) and compare the final stored
  interactions across ``query_targets`` with ``expected`` — a list of
  ``{"target", "interaction_type"}`` entries.
- ``activity_vocabulary`` cases embed each type in ``types`` in an
  ``Announce`` (without ``actor``/``object`` keys, so only vocabulary
  membership drives the classification) and compare the sorted list of
  types stored as boosts with ``expected``.  This pins the nested-
  activity vocabulary — the full ActivityStreams activity list, which
  both SDKs duplicate — so the two implementations cannot drift.
"""

import json
import tempfile
from pathlib import Path

import pytest

from pubby._model import Activity, Actor, InteractionType, Object
from pubby.handlers import ActivityPubHandler, _outbox
from pubby.handlers._inbox import InboxProcessor
from pubby.storage.adapters.file import FileActivityPubStorage

FIXTURES = Path(__file__).parent.parent / "fixtures" / "parity"
TEST_KEY_PEM = (FIXTURES / "test_key.pem").read_text()
ACTOR_ID = "https://blog.example.com/ap/actor"


def _strip_context(value):
    if isinstance(value, dict):
        return {k: _strip_context(v) for k, v in value.items() if k != "@context"}
    if isinstance(value, list):
        return [_strip_context(v) for v in value]
    return value


def _canonical(value):
    """Canonical key-sorted JSON for comparison."""
    return json.dumps(_strip_context(value), sort_keys=True)


def _load_cases():
    cases = []
    for path in sorted(FIXTURES.glob("*.json")):
        doc = json.loads(path.read_text())
        for case in doc["cases"]:
            cases.append((path.name, doc["kind"], case))
    return cases


def _run_case(kind, case):
    if kind == "object_roundtrip":
        return Object.build(case["input"]).to_dict()
    if kind == "activity_roundtrip":
        return Activity.build(case["input"]).to_dict()
    if kind == "actor_roundtrip":
        return Actor.build(case["input"]).to_dict()
    if kind == "build_activity":
        builder = getattr(_outbox, case["builder"], None)
        assert builder is not None, f"unknown builder: {case['builder']}"
        return builder(**case["args"])
    if kind == "interaction_mapping":
        try:
            return InteractionType.from_activity_type(case["input"]).value
        except ValueError:
            return None
    if kind == "actor_document":
        with tempfile.TemporaryDirectory() as tmp:
            storage = FileActivityPubStorage(data_dir=tmp)
            handler = ActivityPubHandler(
                storage=storage,
                actor_config=case["config"],
                private_key=TEST_KEY_PEM,
                async_delivery=False,
            )
            return handler.get_actor_document()
    if kind == "inbox_interaction":
        return _run_inbox_case(case)
    if kind == "proof_verification":
        return _run_proof_case(case)
    if kind == "activity_vocabulary":
        return _run_vocabulary_case(case)
    raise AssertionError(f"unknown fixture kind: {kind}")


def _run_proof_case(case):
    """Verify the case's embedded proof against the pre-seeded actor
    documents and return ``"valid"``/``"invalid"``."""
    from pubby.crypto import verify_embedded_proof
    from pubby._exceptions import ActivityPubError

    cached = case.get("cached_actors", {})

    def fetch_actor(actor_id):
        return cached.get(actor_id)

    try:
        verify_embedded_proof(case["activity"], case["expected_actor"], fetch_actor)
        return "valid"
    except ActivityPubError:
        return "invalid"


def _run_inbox_case(case):
    """Process activities through a real inbox processor on file storage
    and return the final interaction state as a sorted, canonical list."""
    with tempfile.TemporaryDirectory() as tmp:
        storage = FileActivityPubStorage(data_dir=tmp)
        for actor_id, doc in case.get("cached_actors", {}).items():
            storage.cache_remote_actor(actor_id, doc)
        processor = InboxProcessor(
            storage=storage,
            actor_id=ACTOR_ID,
            private_key=TEST_KEY_PEM,
            key_id=f"{ACTOR_ID}#main-key",
        )
        for activity in case["activities"]:
            processor.process(activity, skip_verification=True)
        found = []
        for target in case["query_targets"]:
            for interaction in storage.get_interactions(target):
                found.append(
                    {
                        "target": interaction.target_resource,
                        "interaction_type": interaction.interaction_type.value,
                    }
                )
    return found


def _run_vocabulary_case(case):
    """Classify each embedded type through a fresh inbox processor and
    return the sorted list of types stored as boosts.  Types in the
    activity vocabulary are dropped; bare object types are stored."""
    target = "https://blog.example.com/objects/vocab"
    stored = []
    for type_name in case["types"]:
        with tempfile.TemporaryDirectory() as tmp:
            storage = FileActivityPubStorage(data_dir=tmp)
            for actor_id, doc in case.get("cached_actors", {}).items():
                storage.cache_remote_actor(actor_id, doc)
            processor = InboxProcessor(
                storage=storage,
                actor_id=ACTOR_ID,
                private_key=TEST_KEY_PEM,
                key_id=f"{ACTOR_ID}#main-key",
            )
            processor.process(
                {
                    "id": "https://lemmy.example/c/selfhost/activities/announce-v",
                    "type": "Announce",
                    "actor": "https://lemmy.example/c/selfhost",
                    "object": {"type": type_name, "id": target},
                },
                skip_verification=True,
            )
            if storage.get_interactions(target):
                stored.append(type_name)
    return sorted(stored)


def _sorted_if_interaction_list(value):
    """Order-insensitive comparison for inbox_interaction result lists."""
    if isinstance(value, list) and all(
        isinstance(v, dict) and "target" in v for v in value
    ):
        return sorted(value, key=lambda v: (v["target"], v["interaction_type"]))
    return value


@pytest.mark.parametrize(
    "fixture,kind,case",
    _load_cases(),
    ids=[f"{fixture}::{case['name']}" for fixture, _, case in _load_cases()],
)
def test_parity(fixture, kind, case):
    actual = _run_case(kind, case)
    assert _canonical(_sorted_if_interaction_list(actual)) == _canonical(
        _sorted_if_interaction_list(case["expected"])
    )
