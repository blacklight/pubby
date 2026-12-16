"""
Embedded activity proofs — verification of forwarded activities.

An HTTP signature proves *who delivered* an activity. When the
delivering key owner differs from ``activity.actor``, the delivery is
a *forward*: a third-party server re-delivering an activity it
received (Mastodon does this for replies to local posts and for
boosts, signing with the local account's key). The actor's identity
then has to be established by a proof embedded in the activity
itself:

- **LD-Signature** (``signature.type = RsaSignature2017``) — the
  legacy Linked-Data Signature Mastodon still generates on every
  outgoing activity. The signed bytes are SHA-256 digests of the
  URDNA2015 canonical form of the signature options (interpreted
  against ``https://w3id.org/identity/v1``) and of the document
  without its ``signature`` member.
- **FEP-8b32 Object Integrity Proof** (``proof.type =
  DataIntegrityProof``) — the modern replacement. This module
  supports the ``eddsa-jcs-2022`` cryptosuite (Ed25519 over RFC 8785
  canonicalizations); ``mldsa44-jcs-2024`` is recognized but not
  supported.

A forwarded activity is accepted only when the embedded proof
verifies **and** the proof's key is advertised by the claimed actor's
document — the same anti-spoofing bar the direct-delivery path
applies, so a forwarder cannot attribute an activity to an actor it
does not control.

Mirrors ``pubby_sdk::crypto::proofs`` on the Rust side.
"""

import base64
import hashlib
from datetime import datetime, timezone
from typing import Callable, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ed25519, padding
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from jcs import canonicalize as jcs_canonicalize

from .. import jsonld as _jsonld
from .._exceptions import SignatureVerificationError
from ._keys import load_public_key

#: Actor-document members that may advertise keys a proof can be
#: verified against. ``publicKey``/``additionalPublicKeys`` carry the
#: RSA signing keys; ``assertionMethod``/``authentication``/
#: ``verificationMethod`` carry the Multikey entries FEP-8b32 proofs
#: reference (Hubzilla, fedizen-style servers).
_KEY_SLOTS = (
    "publicKey",
    "additionalPublicKeys",
    "assertionMethod",
    "authentication",
    "verificationMethod",
)

_BASE58_ALPHABET = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _key_entries(actor_data: dict):
    """Every key entry an actor document advertises across the key
    slots."""
    entries = []
    for slot in _KEY_SLOTS:
        value = actor_data.get(slot)
        if isinstance(value, list):
            entries.extend(value)
        elif isinstance(value, dict):
            entries.append(value)
    return entries


def _key_entry_for(actor_data: dict, key_id: str) -> Optional[dict]:
    """The advertised key entry whose ``id`` is *key_id*."""
    for entry in _key_entries(actor_data):
        if isinstance(entry, dict) and entry.get("id") == key_id:
            return entry
    return None


def _key_document_url(key_id: str) -> str:
    """The document a key id resolves to: the URL without its
    fragment."""
    return key_id.split("#", 1)[0]


def _first_advertised_pem(actor_data: dict) -> Optional[str]:
    """The PEM of the actor's first advertised RSA key — the "main
    key" fallback for fragment-less ``creator`` key ids (PeerTube signs
    LD-Signatures with the bare actor URL as ``creator``)."""
    for entry in _key_entries(actor_data):
        pem = _entry_pem(entry)
        if pem:
            return pem
    return None


def _key_belongs_to_actor(
    key_id: str, actor_data: dict, fetch_actor: Callable[[str], Optional[dict]]
) -> bool:
    """Whether *key_id* is advertised by *actor_data* — either
    directly, by the key's own document when that document *is* the
    actor's (standalone ``CryptographicKey``/Multikey documents), or by
    naming the actor itself: a creator whose document URL is the
    actor's id (PeerTube signs LD-Signatures with the bare actor URL as
    ``creator``) is the actor's main key, the way Mastodon resolves a
    fragment-less ``keyId``."""
    if _key_entry_for(actor_data, key_id) is not None:
        return True
    actor_id = actor_data.get("id") or ""
    if actor_id and _key_document_url(key_id) == actor_id:
        return True
    doc_url = _key_document_url(key_id)
    if doc_url == key_id:
        return False
    doc = fetch_actor(doc_url)
    if doc is None:
        return False
    doc_id = doc.get("id") or ""
    controller = doc.get("controller") or doc.get("owner") or ""
    actor_id = actor_data.get("id") or ""
    return (doc_id == key_id or _key_entry_for(doc, key_id) is not None) and (
        controller == actor_id or doc_url == actor_id
    )


def _entry_pem(entry: dict) -> Optional[str]:
    """The PEM of an advertised key entry (RSA keys)."""
    pem = entry.get("publicKeyPem")
    return pem if isinstance(pem, str) and pem else None


def _entry_ed25519_key(entry: dict) -> Optional[bytes]:
    """Decode the raw key bytes of a Multikey entry
    (``publicKeyMultibase``, base58btc ``z`` multibase, optionally
    prefixed by the ``ed25519-pub`` multicodec ``0xed 0x01``)."""
    multibase = entry.get("publicKeyMultibase")
    if not isinstance(multibase, str) or not multibase:
        return None
    raw = _base58btc_decode(multibase[1:] if multibase.startswith("z") else multibase)
    if raw is None:
        return None
    if raw[:2] == b"\xed\x01":
        raw = raw[2:]
    return raw if len(raw) == 32 else None


def _base58btc_decode(value: str) -> Optional[bytes]:
    """base58btc (Bitcoin alphabet) decode."""
    num = bytearray()
    for char in value.encode():
        try:
            digit = _BASE58_ALPHABET.index(char)
        except ValueError:
            return None
        carry = digit
        for i in range(len(num) - 1, -1, -1):
            x = num[i] * 58 + carry
            num[i] = x & 0xFF
            carry = x >> 8
        while carry > 0:
            num.insert(0, carry & 0xFF)
            carry >>= 8
    leading_zeros = len(value) - len(value.lstrip("1"))
    return b"\x00" * leading_zeros + bytes(num)


def _base58btc_encode(data: bytes) -> str:
    """base58btc (Bitcoin alphabet) encode."""
    num = bytearray(data)
    out = bytearray()
    while any(num):
        carry = 0
        for i in range(len(num)):
            x = (carry << 8) | num[i]
            num[i] = x // 58
            carry = x % 58
        out.append(_BASE58_ALPHABET[carry])
        while num and num[0] == 0:
            num.pop(0)
    leading_zeros = len(data) - len(data.lstrip(b"\x00"))
    return "1" * leading_zeros + out[::-1].decode()


def _not_expired(options: dict, what: str) -> None:
    """Raise when an ``expires`` timestamp is present and past."""
    expires = options.get("expires")
    if not expires:
        return
    parsed = datetime.fromisoformat(expires.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if parsed < datetime.now(timezone.utc):
        raise SignatureVerificationError(f"{what} has expired")


def _sha256_hex(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def verify_embedded_proof(
    activity: dict,
    expected_actor: str,
    fetch_actor: Callable[[str], Optional[dict]],
) -> None:
    """
    Verify the embedded proof(s) of a forwarded activity.

    Tries the LD-Signature first, then the FEP-8b32 integrity proof —
    the order Mastodon's ``ProcessActivityService`` uses. Returns
    ``None`` when a proof establishes the claimed actor's authorship;
    every failure raises :class:`SignatureVerificationError`.
    """
    has_ld_signature = isinstance(activity.get("signature"), dict)
    has_integrity_proof = isinstance(activity.get("proof"), dict)

    first_error = SignatureVerificationError(
        "no embedded signature or proof to establish the claimed actor"
    )

    if has_ld_signature:
        try:
            return verify_ld_signature(activity, expected_actor, fetch_actor)
        except SignatureVerificationError as e:
            first_error = e

    if has_integrity_proof:
        try:
            return verify_integrity_proof(activity, expected_actor, fetch_actor)
        except SignatureVerificationError as e:
            first_error = e

    raise first_error


def verify_ld_signature(
    activity: dict,
    expected_actor: str,
    fetch_actor: Callable[[str], Optional[dict]],
) -> None:
    """
    Verify an embedded LD-Signature (``RsaSignature2017``) on behalf
    of *expected_actor*.
    """
    signature = activity.get("signature")
    if not isinstance(signature, dict):
        raise SignatureVerificationError("activity has no LD-Signature")

    if signature.get("type") != "RsaSignature2017":
        raise SignatureVerificationError("unsupported LD-Signature type")

    creator = signature.get("creator")
    if not creator:
        raise SignatureVerificationError("LD-Signature has no creator")

    signature_value = signature.get("signatureValue")
    if not signature_value:
        raise SignatureVerificationError("LD-Signature has no signatureValue")

    _not_expired(signature, f"LD-Signature by {creator}")

    # The creator's key must belong to the claimed actor.
    actor_data = fetch_actor(expected_actor)
    if actor_data is None:
        raise SignatureVerificationError(
            f"Cannot fetch expected actor for embedded proof verification: "
            f"{expected_actor}"
        )
    if not _key_belongs_to_actor(creator, actor_data, fetch_actor):
        raise SignatureVerificationError(
            f"LD-Signature creator key {creator} is not owned by "
            f"activity actor {expected_actor}"
        )

    # Resolve the creator's public key PEM: the advertised entry, the
    # creator key's own document, or — when the creator names the
    # actor itself (fragment-less ``creator``) — the actor's main key.
    creator_names_actor = _key_document_url(creator) == (actor_data.get("id") or "")
    pem = _entry_pem(_key_entry_for(actor_data, creator) or {})
    if not pem:
        key_doc = fetch_actor(_key_document_url(creator))
        if key_doc is not None:
            pem = _entry_pem(_key_entry_for(key_doc, creator) or {})
    if not pem and creator_names_actor:
        pem = _first_advertised_pem(actor_data)
    if not pem:
        raise SignatureVerificationError(
            f"no public key found for LD-Signature creator {creator}"
        )
    public_key: RSAPublicKey = load_public_key(pem)

    # Signed bytes: SHA-256 hex of the canonical options (against the
    # identity context) followed by SHA-256 hex of the canonical
    # document without its signature.
    options = {
        k: v for k, v in signature.items() if k not in ("type", "id", "signatureValue")
    }
    options["@context"] = _jsonld.IDENTITY_CONTEXT
    document = {k: v for k, v in activity.items() if k != "signature"}
    options_hash = _sha256_hex(_jsonld.canonicalize(options))
    document_hash = _sha256_hex(_jsonld.canonicalize(document))
    to_be_verified = (options_hash + document_hash).encode("ascii")

    try:
        sig_bytes = base64.b64decode(signature_value)
    except Exception as e:
        raise SignatureVerificationError("LD-Signature value is not base64") from e
    try:
        public_key.verify(
            sig_bytes,
            to_be_verified,
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except InvalidSignature as e:
        raise SignatureVerificationError(
            f"LD-Signature by {creator} did not verify "
            f"(claimed actor: {expected_actor})"
        ) from e


def verify_integrity_proof(
    activity: dict,
    expected_actor: str,
    fetch_actor: Callable[[str], Optional[dict]],
) -> None:
    """
    Verify an embedded FEP-8b32 Object Integrity Proof
    (``eddsa-jcs-2022``) on behalf of *expected_actor*.
    """
    proof = activity.get("proof")
    if not isinstance(proof, dict):
        raise SignatureVerificationError("activity has no integrity proof")

    if proof.get("type") != "DataIntegrityProof":
        raise SignatureVerificationError("unsupported integrity proof type")

    cryptosuite = proof.get("cryptosuite")
    if cryptosuite == "mldsa44-jcs-2024":
        raise SignatureVerificationError(
            "mldsa44-jcs-2024 integrity proofs are not supported"
        )
    if cryptosuite != "eddsa-jcs-2022":
        raise SignatureVerificationError("unsupported integrity proof cryptosuite")

    if proof.get("proofPurpose") != "assertionMethod":
        raise SignatureVerificationError("unsupported integrity proof purpose")

    verification_method = proof.get("verificationMethod")
    if not verification_method:
        raise SignatureVerificationError("integrity proof has no verificationMethod")

    proof_value = proof.get("proofValue")
    if not proof_value:
        raise SignatureVerificationError("integrity proof has no proofValue")

    _not_expired(proof, f"integrity proof by {verification_method}")

    # The verification method's key must belong to the claimed actor.
    actor_data = fetch_actor(expected_actor)
    if actor_data is None:
        raise SignatureVerificationError(
            f"Cannot fetch expected actor for embedded proof verification: "
            f"{expected_actor}"
        )
    if not _key_belongs_to_actor(verification_method, actor_data, fetch_actor):
        raise SignatureVerificationError(
            f"proof verification method {verification_method} is not owned by "
            f"activity actor {expected_actor}"
        )

    # Resolve the Ed25519 key: the advertised Multikey entry, or the
    # verification method's own document.
    key_bytes = _entry_ed25519_key(
        _key_entry_for(actor_data, verification_method) or {}
    )
    if key_bytes is None:
        key_doc = fetch_actor(_key_document_url(verification_method))
        if key_doc is not None:
            key_bytes = _entry_ed25519_key(
                _key_entry_for(key_doc, verification_method) or {}
            )
    if key_bytes is None:
        # A verification method that *is* a Multikey URI
        # (``...#z6Mk...``) carries the key in its own fragment.
        fragment = (
            verification_method.split("#", 1)[1] if "#" in verification_method else ""
        )
        raw = _base58btc_decode(fragment[1:] if fragment.startswith("z") else fragment)
        if raw is not None:
            if raw[:2] == b"\xed\x01":
                raw = raw[2:]
            if len(raw) == 32:
                key_bytes = raw
    if key_bytes is None:
        raise SignatureVerificationError(
            f"no Ed25519 key found for verification method {verification_method}"
        )
    public_key = ed25519.Ed25519PublicKey.from_public_bytes(key_bytes)

    # To-be-signed: SHA-256 of the JCS proof configuration (proof
    # without ``proofValue``) followed by SHA-256 of the JCS document
    # without its ``proof``.
    proof_options = {k: v for k, v in proof.items() if k != "proofValue"}
    unsecured = {k: v for k, v in activity.items() if k != "proof"}
    # A dual-signed activity (LD-Signature + integrity proof, the
    # Hubzilla style) carries each proof over the bare document —
    # strip the other proof too, the way Mastodon verifies FEP-8b32
    # proofs on ``original_json.without("signature")``.
    unsecured.pop("signature", None)
    # VC-DI-EdDSA §4.2 (Mastodon parity): when the proof pins its own
    # ``@context``, the document must extend it, and the document is
    # canonicalized with exactly the proof's context.
    proof_context = proof_options.get("@context")
    if proof_context is not None:
        doc_context = unsecured.get("@context")
        extends = (
            isinstance(doc_context, list)
            and isinstance(proof_context, list)
            and len(doc_context) >= len(proof_context)
            and doc_context[: len(proof_context)] == proof_context
        )
        if not extends:
            raise SignatureVerificationError(
                f"integrity proof by {verification_method}: document "
                f"@context does not extend the proof @context"
            )
        unsecured["@context"] = proof_context
    config_digest = hashlib.sha256(jcs_canonicalize(proof_options)).digest()
    transformed_digest = hashlib.sha256(jcs_canonicalize(unsecured)).digest()
    to_be_verified = config_digest + transformed_digest

    raw_value = proof_value[1:] if proof_value.startswith("z") else proof_value
    sig_bytes = _base58btc_decode(raw_value)
    if sig_bytes is None:
        raise SignatureVerificationError("integrity proof value is not decodable")
    try:
        public_key.verify(sig_bytes, to_be_verified)
    except InvalidSignature as e:
        raise SignatureVerificationError(
            f"integrity proof by {verification_method} did not verify "
            f"(claimed actor: {expected_actor})"
        ) from e
    except ValueError as e:
        raise SignatureVerificationError(f"invalid proof value: {e}") from e


def sign_ld_signature(
    activity: dict,
    private_key,
    key_id: str,
) -> dict:
    """
    Attach an LD-Signature (``RsaSignature2017``) to an activity — the
    signing counterpart of :func:`verify_ld_signature`, mirroring
    Mastodon's ``LinkedDataSignature#sign!``. The caller is
    responsible for the activity's ``@context`` advertising the terms
    it uses.
    """
    from cryptography.hazmat.primitives.asymmetric import padding as _padding
    from datetime import timedelta

    now = datetime.now(timezone.utc)
    created = now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    expires = (now + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    options_for_hash = {
        "creator": key_id,
        "created": created,
        "expires": expires,
        "@context": _jsonld.IDENTITY_CONTEXT,
    }
    options_hash = _sha256_hex(_jsonld.canonicalize(options_for_hash))
    document_hash = _sha256_hex(_jsonld.canonicalize(activity))
    to_be_signed = (options_hash + document_hash).encode("ascii")

    signature = private_key.sign(to_be_signed, _padding.PKCS1v15(), hashes.SHA256())
    signed = dict(activity)
    signed["signature"] = {
        "type": "RsaSignature2017",
        "creator": key_id,
        "created": created,
        "expires": expires,
        "signatureValue": base64.b64encode(signature).decode(),
    }
    return signed


def sign_integrity_proof(activity: dict, signing_key, key_id: str) -> dict:
    """
    Attach a FEP-8b32 ``eddsa-jcs-2022`` integrity proof to an
    activity.
    """
    now = datetime.now(timezone.utc)
    created = now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    proof_options = {
        "type": "DataIntegrityProof",
        "cryptosuite": "eddsa-jcs-2022",
        "verificationMethod": key_id,
        "proofPurpose": "assertionMethod",
        "created": created,
    }
    config_digest = hashlib.sha256(jcs_canonicalize(proof_options)).digest()
    transformed_digest = hashlib.sha256(jcs_canonicalize(activity)).digest()
    to_be_signed = config_digest + transformed_digest

    signature = signing_key.sign(to_be_signed)
    signed = dict(activity)
    signed["proof"] = {
        **proof_options,
        "proofValue": "z" + _base58btc_encode(signature),
    }
    return signed
