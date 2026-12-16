"""
Embedded activity proofs — LD-Signature and FEP-8b32 verification.

Mirrors the Rust test suite in ``src/rust/src/crypto/proofs.rs``; the
shared fixtures under ``tests/fixtures/jsonld/`` and the expected
canonical hashes are common to both SDKs.
"""

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from pubby import jsonld as _jsonld
from pubby.crypto import (
    generate_ed25519_private_key,
    generate_rsa_keypair,
    sign_integrity_proof,
    sign_ld_signature,
    verify_embedded_proof,
    verify_integrity_proof,
    verify_ld_signature,
)
from pubby.crypto._proofs import _base58btc_decode, _base58btc_encode
from pubby._exceptions import SignatureVerificationError

FIXTURES = Path(__file__).parent.parent / "fixtures" / "jsonld"


@pytest.fixture(scope="module", autouse=True)
def _offline_contexts():
    """Pre-seed the standard contexts so tests never hit the network."""
    _jsonld.preseed_context(
        "https://www.w3.org/ns/activitystreams",
        json.loads((FIXTURES / "activitystreams.jsonld").read_text()),
    )
    _jsonld.preseed_context(
        "https://w3id.org/security/v1",
        json.loads((FIXTURES / "security-v1.jsonld").read_text()),
    )


def sample_activity():
    return {
        "@context": [
            "https://www.w3.org/ns/activitystreams",
            "https://w3id.org/security/v1",
        ],
        "id": "https://example.com/activities/1",
        "type": "Create",
        "actor": "https://example.com/users/alice",
        "object": {
            "id": "https://example.com/notes/1",
            "type": "Note",
            "content": "Hello world",
            "attributedTo": "https://example.com/users/alice",
        },
    }


def rsa_actor_doc(actor_id, key):
    if hasattr(key, "public_key"):
        key = key.public_key()
    pem = key.public_bytes(
        encoding=__import__(
            "cryptography"
        ).hazmat.primitives.serialization.Encoding.PEM,
        format=__import__(
            "cryptography"
        ).hazmat.primitives.serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return {
        "@context": "https://w3id.org/security/v1",
        "id": actor_id,
        "type": "Person",
        "publicKey": {
            "id": f"{actor_id}#main-key",
            "owner": actor_id,
            "publicKeyPem": pem.decode(),
        },
    }


def ed25519_actor_doc(actor_id, public_key):
    raw = public_key.public_bytes(
        encoding=__import__(
            "cryptography"
        ).hazmat.primitives.serialization.Encoding.Raw,
        format=__import__(
            "cryptography"
        ).hazmat.primitives.serialization.PublicFormat.Raw,
    )
    multibase = "z" + _base58btc_encode(b"\xed\x01" + raw)
    return {
        "@context": "https://w3id.org/security/v1",
        "id": actor_id,
        "type": "Person",
        "assertionMethod": [
            {
                "id": f"{actor_id}#ed25519-key",
                "type": "Multikey",
                "controller": actor_id,
                "publicKeyMultibase": multibase,
            }
        ],
    }


def test_ld_signature_round_trip():
    private_key, _ = generate_rsa_keypair(2048)
    actor_id = "https://example.com/users/alice"
    actor_doc = rsa_actor_doc(actor_id, private_key)

    def fetch(_id):
        return actor_doc

    signed = sign_ld_signature(sample_activity(), private_key, f"{actor_id}#main-key")
    assert "signature" in signed

    verify_ld_signature(signed, actor_id, fetch)


def test_ld_signature_rejects_tampered_document():
    private_key, _ = generate_rsa_keypair(2048)
    actor_id = "https://example.com/users/alice"
    actor_doc = rsa_actor_doc(actor_id, private_key)

    def fetch(_id):
        return actor_doc

    signed = sign_ld_signature(sample_activity(), private_key, f"{actor_id}#main-key")
    tampered = json.loads(json.dumps(signed))
    tampered["object"]["content"] = "tampered"
    with pytest.raises(SignatureVerificationError):
        verify_ld_signature(tampered, actor_id, fetch)


def test_ld_signature_rejects_foreign_creator():
    attacker_key, _ = generate_rsa_keypair(2048)
    _victim_key, victim_public = generate_rsa_keypair(2048)
    actor_id = "https://example.com/users/victim"
    attacker_id = "https://evil.example/users/attacker"

    victim_doc = rsa_actor_doc(actor_id, victim_public)
    attacker_doc = rsa_actor_doc(attacker_id, attacker_key)

    def fetch(id_):
        return attacker_doc if id_.startswith("https://evil.example") else victim_doc

    signed = sign_ld_signature(
        sample_activity(), attacker_key, f"{attacker_id}#main-key"
    )
    with pytest.raises(SignatureVerificationError):
        verify_ld_signature(signed, actor_id, fetch)


def test_ld_signature_accepts_fragment_less_creator():
    """PeerTube signs LD-Signatures with the bare actor URL as
    ``creator`` while the actor document advertises ``#main-key`` —
    the fragment-less creator must resolve to the actor's main key
    (Mastodon's ``keyId`` resolution)."""
    private_key, _ = generate_rsa_keypair(2048)
    actor_id = "https://tilvids.example/accounts/peertube"
    actor_doc = rsa_actor_doc(actor_id, private_key)
    fetch = lambda _id: actor_doc  # noqa: E731

    signed = sign_ld_signature(sample_activity(), private_key, actor_id)
    verify_ld_signature(signed, actor_id, fetch)


def test_integrity_proof_round_trip():
    signing_key = generate_ed25519_private_key()
    actor_id = "https://example.com/users/alice"
    actor_doc = ed25519_actor_doc(actor_id, signing_key.public_key())

    def fetch(_id):
        return actor_doc

    signed = sign_integrity_proof(
        sample_activity(), signing_key, f"{actor_id}#ed25519-key"
    )
    assert "proof" in signed

    verify_integrity_proof(signed, actor_id, fetch)


def test_integrity_proof_rejects_tampered_document():
    signing_key = generate_ed25519_private_key()
    actor_id = "https://example.com/users/alice"
    actor_doc = ed25519_actor_doc(actor_id, signing_key.public_key())

    def fetch(_id):
        return actor_doc

    signed = sign_integrity_proof(
        sample_activity(), signing_key, f"{actor_id}#ed25519-key"
    )
    tampered = json.loads(json.dumps(signed))
    tampered["object"]["content"] = "tampered"
    with pytest.raises(SignatureVerificationError):
        verify_integrity_proof(tampered, actor_id, fetch)


def test_real_mastodon_activity_canonical_document_hash():
    """Real-world ground truth: a ``Create`` activity delivered by
    chitter.xyz (Mastodon), with the LD-Signature Mastodon attaches to
    its outgoing activities. The signature itself expires, so the
    permanent assertion is the canonical document hash — the exact
    bytes Mastodon's own canonicalization produces (shared with the
    Rust test suite)."""
    fixture = json.loads((FIXTURES / "mastodon_create_signed.json").read_text())
    unsigned = {k: v for k, v in fixture.items() if k != "signature"}
    canonical = _jsonld.canonicalize(unsigned)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert digest == "451ff766b60e3b4bfd327dce8fce5963bf76fac08ef8fd582a2bfc4453265acb"

    # Full verification while the fixture signature is unexpired.
    expires = fixture["signature"].get("expires")
    unexpired = True
    if expires:
        expiry = datetime.fromisoformat(expires.replace("Z", "+00:00"))
        unexpired = expiry > datetime.now(timezone.utc)
    if unexpired:
        actor_doc = json.loads((FIXTURES / "mastodon_actor.json").read_text())
        actor_id = fixture["actor"]

        def fetch(_id):
            return actor_doc

        verify_ld_signature(fixture, actor_id, fetch)


def test_real_fep8b32_proof_verifies():
    """Real-world ground truth: a FEP-8b32 ``eddsa-jcs-2022`` proof
    delivered by fedizen.net. The proof carries no ``expires``, so
    full verification stays valid indefinitely."""
    fixture = json.loads((FIXTURES / "fep8b32_delete_signed.json").read_text())
    actor_doc = json.loads((FIXTURES / "fep8b32_actor.json").read_text())

    def fetch(_id):
        return actor_doc

    verify_integrity_proof(fixture, fixture["actor"], fetch)


def test_verify_embedded_proof_requires_a_proof():
    with pytest.raises(SignatureVerificationError):
        verify_embedded_proof(
            sample_activity(), "https://example.com/users/alice", lambda _id: None
        )  # noqa: E731


def test_base58_roundtrip():
    data = b"hello world"
    assert _base58btc_decode(_base58btc_encode(data)) == data
    with_zeros = b"\x00\x00\x01\x02\x03"
    assert _base58btc_decode(_base58btc_encode(with_zeros)) == with_zeros


def test_multibase_ed25519_key_extraction():
    from pubby.crypto._proofs import _entry_ed25519_key

    key = bytes(range(32))
    multibase = "z" + _base58btc_encode(b"\xed\x01" + key)
    entry = {
        "id": "https://example.com/actor#z6Mktest",
        "type": "Multikey",
        "publicKeyMultibase": multibase,
    }
    assert _entry_ed25519_key(entry) == key
