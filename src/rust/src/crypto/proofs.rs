//! Embedded activity proofs — verification of forwarded activities.
//!
//! An HTTP signature proves *who delivered* an activity. When the
//! delivering key owner differs from `activity.actor`, the delivery is
//! a *forward*: a third-party server re-delivering an activity it
//! received (Mastodon does this for replies to local posts and for
//! boosts, signing with the local account's key). The actor's identity
//! then has to be established by a proof embedded in the activity
//! itself:
//!
//! - **LD-Signature** (`signature.type = RsaSignature2017`) — the
//!   legacy Linked-Data Signature Mastodon still generates on every
//!   outgoing activity. The signed bytes are SHA-256 digests of the
//!   URDNA2015 canonical form of the signature options (interpreted
//!   against `https://w3id.org/identity/v1`) and of the document
//!   without its `signature` member.
//! - **FEP-8b32 Object Integrity Proof** (`proof.type =
//!   DataIntegrityProof`) — the modern replacement. This module
//!   supports the `eddsa-jcs-2022` cryptosuite (Ed25519 over RFC 8785
//!   canonicalizations); `mldsa44-jcs-2024` is recognized but not
//!   supported.
//!
//! A forwarded activity is accepted only when the embedded proof
//! verifies **and** the proof's key is advertised by the claimed
//! actor's document — the same anti-spoofing bar the direct-delivery
//! path applies, so a forwarder cannot attribute an activity to an
//! actor it does not control.
//!
//! Mirrors `pubby.crypto.proofs` on the Python side.

use base64::Engine;
use chrono::{DateTime, Utc};
use rsa::pkcs1v15::{Signature as RsaSignature, VerifyingKey};
use rsa::signature::Verifier;
use rsa::RsaPublicKey;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use crate::error::{ActivityPubError, Result};
use crate::jcs;
use crate::jsonld::{self, ContextLoader};

use super::keys::load_public_key;

/// Actor-document members that may advertise keys a proof can be
/// verified against. `publicKey`/`additionalPublicKeys` carry the
/// RSA signing keys; `assertionMethod`/`authentication`/
/// `verificationMethod` carry the Multikey entries FEP-8b32 proofs
/// reference (Hubzilla, fedizen-style servers).
const KEY_SLOTS: &[&str] = &[
    "publicKey",
    "additionalPublicKeys",
    "assertionMethod",
    "authentication",
    "verificationMethod",
];

/// Every key entry an actor document advertises across [`KEY_SLOTS`].
/// Entries may be objects or bare key-id strings (a string reference
/// is resolved by fetching the key document itself).
fn key_entries(actor: &Value) -> Vec<&Value> {
    fn entries(value: Option<&Value>) -> Vec<&Value> {
        match value {
            Some(Value::Array(a)) => a.iter().collect(),
            Some(entry @ Value::Object(_)) => vec![entry],
            _ => Vec::new(),
        }
    }
    KEY_SLOTS
        .iter()
        .flat_map(|slot| entries(actor.get(slot)))
        .collect()
}

/// The advertised key entry whose `id` is `key_id`.
fn key_entry_for<'a>(actor: &'a Value, key_id: &str) -> Option<&'a Value> {
    key_entries(actor)
        .into_iter()
        .find(|k| k.get("id").and_then(Value::as_str) == Some(key_id))
}

/// The document a key id resolves to: the URL without its fragment.
fn key_document_url(key_id: &str) -> &str {
    key_id.split('#').next().unwrap_or(key_id)
}

/// PEM of a standalone key document: some software uses the
/// `CryptographicKey` document URL itself as a key id, so the fetched
/// document is the key — a top-level `publicKeyPem` plus `owner`, with
/// no `publicKey` wrapper.
fn standalone_key_pem(doc: &Value) -> Option<String> {
    let is_key_type = |t: &Value| {
        t.as_str()
            .is_some_and(|s| s == "CryptographicKey" || s == "Key")
    };
    let is_key_doc = doc.get("owner").is_some()
        || doc.get("type").is_some_and(|t| match t {
            Value::Array(types) => types.iter().any(is_key_type),
            t => is_key_type(t),
        });
    if !is_key_doc {
        return None;
    }
    doc.get("publicKeyPem")
        .and_then(Value::as_str)
        .filter(|pem| !pem.is_empty())
        .map(String::from)
}

/// The PEM of the actor's first advertised RSA key — the "main key"
/// fallback for fragment-less `creator` key ids (PeerTube signs
/// LD-Signatures with the bare actor URL as `creator`).
fn first_advertised_pem(actor_data: &Value) -> Option<String> {
    key_entries(actor_data)
        .into_iter()
        .find_map(|entry| entry_pem(entry).map(String::from))
}

/// Whether `key_id` is advertised by `actor_data` — either directly,
/// by the key's own document when that document *is* the actor's
/// (standalone `CryptographicKey` documents, Multikey documents), or
/// by naming the actor itself: a creator whose document URL is the
/// actor's id (PeerTube signs LD-Signatures with the bare actor URL as
/// `creator`) is the actor's main key, the way Mastodon resolves a
/// fragment-less `keyId`.
fn key_belongs_to_actor(
    key_id: &str,
    actor_data: &Value,
    fetch_actor: &dyn Fn(&str) -> Option<Value>,
) -> bool {
    if key_entry_for(actor_data, key_id).is_some() {
        return true;
    }
    let actor_id = actor_data.get("id").and_then(Value::as_str).unwrap_or("");
    if !actor_id.is_empty() && key_document_url(key_id) == actor_id {
        return true;
    }
    // A standalone key document: its `owner`/`controller` must name
    // the claimed actor, and its id must match the key id.
    let doc_url = key_document_url(key_id);
    if doc_url == key_id {
        return false;
    }
    let Some(doc) = fetch_actor(doc_url) else {
        return false;
    };
    let doc_id = doc.get("id").and_then(Value::as_str).unwrap_or("");
    let controller = doc
        .get("controller")
        .or_else(|| doc.get("owner"))
        .and_then(Value::as_str)
        .unwrap_or("");
    (doc_id == key_id || key_entry_for(&doc, key_id).is_some())
        && (controller == actor_data.get("id").and_then(Value::as_str).unwrap_or("")
            || doc_url == actor_data.get("id").and_then(Value::as_str).unwrap_or(""))
}

/// Extract the PEM of an advertised key entry (RSA keys).
fn entry_pem(entry: &Value) -> Option<&str> {
    entry
        .get("publicKeyPem")
        .and_then(Value::as_str)
        .filter(|pem| !pem.is_empty())
}

/// Decode the raw key bytes of a Multikey entry (`publicKeyMultibase`,
/// base58btc `z` multibase, optionally prefixed by the `ed25519-pub`
/// multicodec `0xed 0x01`).
fn entry_ed25519_key(entry: &Value) -> Option<[u8; 32]> {
    let mb = entry.get("publicKeyMultibase").and_then(Value::as_str)?;
    let raw = base58btc_decode(mb.strip_prefix('z').unwrap_or(mb))?;
    let stripped = raw.strip_prefix(&[0xed, 0x01][..]).unwrap_or(&raw);
    stripped.try_into().ok()
}

/// base58btc (Bitcoin alphabet) decode.
fn base58btc_decode(s: &str) -> Option<Vec<u8>> {
    const ALPHABET: &[u8] = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
    // Big-endian bignum in base 256, multiplied by 58 per input digit.
    let mut num: Vec<u8> = Vec::with_capacity(s.len());
    for c in s.bytes() {
        let digit = ALPHABET.iter().position(|a| *a == c)? as u32;
        let mut carry = digit;
        for byte in num.iter_mut().rev() {
            let x = (*byte as u32) * 58 + carry;
            *byte = (x & 0xff) as u8;
            carry = x >> 8;
        }
        while carry > 0 {
            num.insert(0, (carry & 0xff) as u8);
            carry >>= 8;
        }
    }
    let leading_zeros = s.bytes().take_while(|c| *c == b'1').count();
    let mut out = vec![0u8; leading_zeros];
    out.extend(num);
    Some(out)
}

/// base58btc (Bitcoin alphabet) encode.
fn base58btc_encode(bytes: &[u8]) -> String {
    const ALPHABET: &[u8] = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
    let mut num: Vec<u8> = bytes.to_vec();
    let mut out = Vec::new();
    while !num.iter().all(|b| *b == 0) {
        let mut carry = 0u32;
        for byte in num.iter_mut() {
            let x = (carry << 8) | (*byte as u32);
            *byte = (x / 58) as u8;
            carry = x % 58;
        }
        out.push(ALPHABET[carry as usize]);
        while num.first() == Some(&0) {
            num.remove(0);
        }
    }
    let leading_zeros = bytes.iter().take_while(|b| **b == 0).count();
    let mut result = vec![b'1'; leading_zeros];
    result.extend(out.into_iter().rev());
    String::from_utf8(result).unwrap_or_default()
}

/// Whether an `expires` timestamp, when present, is still in the
/// future.
fn not_expired(options: &Value, what: &str) -> Result<()> {
    match options.get("expires").and_then(Value::as_str) {
        None => Ok(()),
        Some(expires) => {
            let expires = DateTime::parse_from_rfc3339(expires).map_err(|_| {
                ActivityPubError::SignatureVerification(format!(
                    "embedded proof has an unparseable expires: {expires}"
                ))
            })?;
            if expires.with_timezone(&Utc) < Utc::now() {
                return Err(ActivityPubError::SignatureVerification(format!(
                    "{what} has expired"
                )));
            }
            Ok(())
        }
    }
}

/// Verify the embedded proof(s) of a forwarded activity.
///
/// Tries the LD-Signature first, then the FEP-8b32 integrity proof —
/// the order Mastodon's `ProcessActivityService` uses. Returns `Ok`
/// when a proof establishes the claimed actor's authorship; every
/// failure is a [`ActivityPubError::SignatureVerification`].
pub fn verify_embedded_proof(
    activity: &Value,
    expected_actor: &str,
    fetch_actor: &dyn Fn(&str) -> Option<Value>,
    context_loader: &ContextLoader,
) -> Result<()> {
    let has_ld_signature = activity.get("signature").is_some_and(Value::is_object);
    let has_integrity_proof = activity.get("proof").is_some_and(Value::is_object);

    let mut first_error = ActivityPubError::SignatureVerification(
        "no embedded signature or proof to establish the claimed actor".into(),
    );

    if has_ld_signature {
        match verify_ld_signature(activity, expected_actor, fetch_actor, context_loader) {
            Ok(()) => return Ok(()),
            Err(e) => first_error = e,
        }
    }
    if has_integrity_proof {
        match verify_integrity_proof(activity, expected_actor, fetch_actor) {
            Ok(()) => return Ok(()),
            Err(e) => first_error = e,
        }
    }
    Err(first_error)
}

/// Verify an embedded LD-Signature (`RsaSignature2017`) on behalf of
/// `expected_actor`.
pub fn verify_ld_signature(
    activity: &Value,
    expected_actor: &str,
    fetch_actor: &dyn Fn(&str) -> Option<Value>,
    context_loader: &ContextLoader,
) -> Result<()> {
    let signature = activity
        .get("signature")
        .filter(|v| v.is_object())
        .ok_or_else(|| {
            ActivityPubError::SignatureVerification("activity has no LD-Signature".into())
        })?;

    if signature.get("type").and_then(Value::as_str) != Some("RsaSignature2017") {
        return Err(ActivityPubError::SignatureVerification(
            "unsupported LD-Signature type".into(),
        ));
    }
    let creator = signature
        .get("creator")
        .and_then(Value::as_str)
        .filter(|c| !c.is_empty())
        .ok_or_else(|| {
            ActivityPubError::SignatureVerification("LD-Signature has no creator".into())
        })?;
    let signature_value = signature
        .get("signatureValue")
        .and_then(Value::as_str)
        .ok_or_else(|| {
            ActivityPubError::SignatureVerification("LD-Signature has no signatureValue".into())
        })?;
    not_expired(signature, &format!("LD-Signature by {creator}"))?;

    // The creator's key must belong to the claimed actor.
    let actor_data = fetch_actor(expected_actor).ok_or_else(|| {
        ActivityPubError::SignatureVerification(format!(
            "Cannot fetch expected actor for embedded proof verification: {expected_actor}"
        ))
    })?;
    if !key_belongs_to_actor(creator, &actor_data, fetch_actor) {
        return Err(ActivityPubError::SignatureVerification(format!(
            "LD-Signature creator key {creator} is not owned by activity actor {expected_actor}"
        )));
    }

    // Resolve the creator's public key PEM: the advertised entry, the
    // creator key's own document, or — when the creator names the
    // actor itself (fragment-less `creator`) — the actor's main key.
    let creator_names_actor =
        key_document_url(creator) == actor_data.get("id").and_then(Value::as_str).unwrap_or("");
    let pem = key_entry_for(&actor_data, creator)
        .and_then(entry_pem)
        .map(String::from)
        .or_else(|| {
            let doc = fetch_actor(key_document_url(creator))?;
            key_entry_for(&doc, creator)
                .and_then(entry_pem)
                .map(String::from)
        })
        .or_else(|| fetch_actor(key_document_url(creator)).and_then(|doc| standalone_key_pem(&doc)))
        .or_else(|| {
            if creator_names_actor {
                first_advertised_pem(&actor_data)
            } else {
                None
            }
        })
        .ok_or_else(|| {
            ActivityPubError::SignatureVerification(format!(
                "no public key found for LD-Signature creator {creator}"
            ))
        })?;
    let public_key: RsaPublicKey = load_public_key(&pem)?;

    // Signed bytes: SHA-256 hex of the canonical options (against the
    // identity context) followed by SHA-256 hex of the canonical
    // document without its signature.
    let mut options = signature.clone();
    if let Some(map) = options.as_object_mut() {
        map.remove("type");
        map.remove("id");
        map.remove("signatureValue");
        map.insert("@context".into(), json!(jsonld::IDENTITY_CONTEXT));
    }
    let mut document = activity.clone();
    if let Some(map) = document.as_object_mut() {
        map.remove("signature");
    }
    let options_hash = sha256_hex(&jsonld::canonicalize_with(&options, context_loader)?)?;
    let document_hash = sha256_hex(&jsonld::canonicalize_with(&document, context_loader)?)?;
    let to_be_verified = format!("{options_hash}{document_hash}");

    let sig_bytes = base64::engine::general_purpose::STANDARD
        .decode(signature_value)
        .map_err(|_| {
            ActivityPubError::SignatureVerification("LD-Signature value is not base64".into())
        })?;
    let verifying_key = VerifyingKey::<Sha256>::new(public_key);
    let signature = RsaSignature::try_from(&sig_bytes[..]).map_err(|_| {
        ActivityPubError::SignatureVerification("invalid LD-Signature length".into())
    })?;
    verifying_key
        .verify(to_be_verified.as_bytes(), &signature)
        .map_err(|_| {
            ActivityPubError::SignatureVerification(format!(
                "LD-Signature by {creator} did not verify (claimed actor: {expected_actor})"
            ))
        })
}

/// Verify an embedded FEP-8b32 Object Integrity Proof
/// (`eddsa-jcs-2022`) on behalf of `expected_actor`.
pub fn verify_integrity_proof(
    activity: &Value,
    expected_actor: &str,
    fetch_actor: &dyn Fn(&str) -> Option<Value>,
) -> Result<()> {
    let proof = activity
        .get("proof")
        .filter(|v| v.is_object())
        .ok_or_else(|| {
            ActivityPubError::SignatureVerification("activity has no integrity proof".into())
        })?;

    if proof.get("type").and_then(Value::as_str) != Some("DataIntegrityProof") {
        return Err(ActivityPubError::SignatureVerification(
            "unsupported integrity proof type".into(),
        ));
    }
    match proof.get("cryptosuite").and_then(Value::as_str) {
        Some("eddsa-jcs-2022") => {}
        Some("mldsa44-jcs-2024") => {
            return Err(ActivityPubError::SignatureVerification(
                "mldsa44-jcs-2024 integrity proofs are not supported".into(),
            ))
        }
        _ => {
            return Err(ActivityPubError::SignatureVerification(
                "unsupported integrity proof cryptosuite".into(),
            ))
        }
    }
    if proof.get("proofPurpose").and_then(Value::as_str) != Some("assertionMethod") {
        return Err(ActivityPubError::SignatureVerification(
            "unsupported integrity proof purpose".into(),
        ));
    }
    let verification_method = proof
        .get("verificationMethod")
        .and_then(Value::as_str)
        .filter(|vm| !vm.is_empty())
        .ok_or_else(|| {
            ActivityPubError::SignatureVerification(
                "integrity proof has no verificationMethod".into(),
            )
        })?;
    let proof_value = proof
        .get("proofValue")
        .and_then(Value::as_str)
        .ok_or_else(|| {
            ActivityPubError::SignatureVerification("integrity proof has no proofValue".into())
        })?;
    not_expired(proof, &format!("integrity proof by {verification_method}"))?;

    // The verification method's key must belong to the claimed actor.
    let actor_data = fetch_actor(expected_actor).ok_or_else(|| {
        ActivityPubError::SignatureVerification(format!(
            "Cannot fetch expected actor for embedded proof verification: {expected_actor}"
        ))
    })?;
    if !key_belongs_to_actor(verification_method, &actor_data, fetch_actor) {
        return Err(ActivityPubError::SignatureVerification(format!(
            "proof verification method {verification_method} is not owned by activity actor {expected_actor}"
        )));
    }

    // Resolve the Ed25519 key: the advertised Multikey entry, or the
    // verification method's own document.
    let key_bytes = key_entry_for(&actor_data, verification_method)
        .and_then(entry_ed25519_key)
        .or_else(|| {
            fetch_actor(key_document_url(verification_method)).and_then(|doc| {
                key_entry_for(&doc, verification_method).and_then(entry_ed25519_key)
            })
        })
        // A verification method that *is* a Multikey URI
        // (`...#z6Mk...`) carries the key in its own fragment.
        .or_else(|| {
            let fragment = verification_method.split('#').nth(1)?;
            let raw = base58btc_decode(fragment.strip_prefix('z')?)?;
            let stripped = raw.strip_prefix(&[0xed, 0x01][..]).unwrap_or(&raw);
            stripped.try_into().ok()
        })
        .ok_or_else(|| {
            ActivityPubError::SignatureVerification(format!(
                "no Ed25519 key found for verification method {verification_method}"
            ))
        })?;
    let verifying_key = ed25519_dalek::VerifyingKey::from_bytes(&key_bytes).map_err(|e| {
        ActivityPubError::SignatureVerification(format!("invalid Ed25519 key: {e}"))
    })?;

    // To-be-signed: SHA-256 of the JCS proof configuration (proof
    // without `proofValue`) followed by SHA-256 of the JCS document
    // without its `proof`.
    let mut proof_options = proof.clone();
    if let Some(map) = proof_options.as_object_mut() {
        map.remove("proofValue");
    }
    let mut unsecured = activity.clone();
    if let Some(map) = unsecured.as_object_mut() {
        map.remove("proof");
        // A dual-signed activity (LD-Signature + integrity proof, the
        // Hubzilla style) carries each proof over the bare document —
        // strip the other proof too, the way Mastodon verifies
        // FEP-8b32 proofs on `original_json.without("signature")`.
        map.remove("signature");
    }
    // VC-DI-EdDSA §4.2 (Mastodon parity): when the proof pins its own
    // `@context`, the document must extend it, and the document is
    // canonicalized with exactly the proof's context.
    if let Some(proof_context) = proof_options.get("@context") {
        let matches = unsecured
            .get("@context")
            .and_then(Value::as_array)
            .zip(proof_context.as_array())
            .is_some_and(|(doc_ctx, proof_ctx)| {
                doc_ctx.len() >= proof_ctx.len() && doc_ctx[..proof_ctx.len()] == proof_ctx[..]
            });
        if !matches {
            return Err(ActivityPubError::SignatureVerification(format!(
                "integrity proof by {verification_method}: document @context \
                 does not extend the proof @context"
            )));
        }
        if let Some(map) = unsecured.as_object_mut() {
            map.insert("@context".into(), proof_context.clone());
        }
    }
    let config_digest: [u8; 32] = Sha256::digest(jcs::canonicalize(&proof_options)?).into();
    let transformed_digest: [u8; 32] = Sha256::digest(jcs::canonicalize(&unsecured)?).into();
    let mut to_be_verified = Vec::with_capacity(64);
    to_be_verified.extend_from_slice(&config_digest);
    to_be_verified.extend_from_slice(&transformed_digest);

    let sig_bytes = decode_proof_value(proof_value).ok_or_else(|| {
        ActivityPubError::SignatureVerification("integrity proof value is not decodable".into())
    })?;
    let signature = ed25519_dalek::Signature::from_slice(&sig_bytes).map_err(|e| {
        ActivityPubError::SignatureVerification(format!("invalid proof value: {e}"))
    })?;
    verifying_key
        .verify(&to_be_verified, &signature)
        .map_err(|_| {
            ActivityPubError::SignatureVerification(format!(
                "integrity proof by {verification_method} did not verify \
                 (claimed actor: {expected_actor})"
            ))
        })
}

/// Decode a `proofValue` multibase string (base58btc `z` form).
fn decode_proof_value(value: &str) -> Option<Vec<u8>> {
    let raw = value.strip_prefix('z')?;
    base58btc_decode(raw)
}

fn sha256_hex(data: &str) -> Result<String> {
    Ok(hex_encode(&Sha256::digest(data.as_bytes())))
}

/// Lowercase hex encoding (avoids a dedicated `hex` dependency).
fn hex_encode(bytes: &[u8]) -> String {
    const HEX: &[u8] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

/// Attach an LD-Signature (`RsaSignature2017`) to an activity — the
/// signing counterpart of [`verify_ld_signature`], mirroring
/// Mastodon's `LinkedDataSignature#sign!`. The caller is responsible
/// for the activity's `@context` advertising the terms it uses.
pub fn sign_ld_signature(
    activity: &Value,
    private_key: &rsa::RsaPrivateKey,
    key_id: &str,
    context_loader: &ContextLoader,
) -> Result<Value> {
    use rsa::signature::{SignatureEncoding, Signer};

    let created = Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Millis, true);
    let expires = (Utc::now() + chrono::Duration::days(2))
        .to_rfc3339_opts(chrono::SecondsFormat::Millis, true);
    let options_for_hash = json!({
        "creator": key_id,
        "created": created,
        "expires": expires,
        "@context": jsonld::IDENTITY_CONTEXT,
    });
    let options_hash = sha256_hex(&jsonld::canonicalize_with(
        &options_for_hash,
        context_loader,
    )?)?;
    let document_hash = sha256_hex(&jsonld::canonicalize_with(activity, context_loader)?)?;
    let to_be_signed = format!("{options_hash}{document_hash}");

    let signing_key = rsa::pkcs1v15::SigningKey::<Sha256>::new(private_key.clone());
    let signature = signing_key.sign(to_be_signed.as_bytes());
    let signature_value = base64::engine::general_purpose::STANDARD.encode(signature.to_bytes());

    let mut signed = activity.clone();
    if let Some(map) = signed.as_object_mut() {
        map.insert(
            "signature".into(),
            json!({
                "type": "RsaSignature2017",
                "creator": key_id,
                "created": created,
                "expires": expires,
                "signatureValue": signature_value,
            }),
        );
    }
    Ok(signed)
}

/// Attach a FEP-8b32 `eddsa-jcs-2022` integrity proof to an activity.
pub fn sign_integrity_proof(
    activity: &Value,
    signing_key: &ed25519_dalek::SigningKey,
    key_id: &str,
) -> Result<Value> {
    let created = Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Millis, true);
    let proof_options = json!({
        "type": "DataIntegrityProof",
        "cryptosuite": "eddsa-jcs-2022",
        "verificationMethod": key_id,
        "proofPurpose": "assertionMethod",
        "created": created,
    });
    let config_digest: [u8; 32] = Sha256::digest(jcs::canonicalize(&proof_options)?).into();
    let transformed_digest: [u8; 32] = Sha256::digest(jcs::canonicalize(activity)?).into();
    let mut to_be_signed = Vec::with_capacity(64);
    to_be_signed.extend_from_slice(&config_digest);
    to_be_signed.extend_from_slice(&transformed_digest);

    let signature = ed25519_dalek::Signer::sign(signing_key, &to_be_signed);
    let proof = json!({
        "type": "DataIntegrityProof",
        "cryptosuite": "eddsa-jcs-2022",
        "verificationMethod": key_id,
        "proofPurpose": "assertionMethod",
        "created": created,
        "proofValue": format!("z{}", base58btc_encode(&signature.to_bytes())),
    });
    let mut signed = activity.clone();
    if let Some(map) = signed.as_object_mut() {
        map.insert("proof".into(), proof);
    }
    Ok(signed)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::jsonld::ContextLoader;
    use serde_json::json;

    fn offline_loader() -> ContextLoader {
        let loader = ContextLoader::new(crate::http::HttpClient::new(
            std::time::Duration::from_secs(10),
        ));
        loader
            .preseed(
                "https://www.w3.org/ns/activitystreams",
                serde_json::from_str(include_str!(
                    "../../../../tests/fixtures/jsonld/activitystreams.jsonld"
                ))
                .unwrap(),
            )
            .unwrap();
        loader
            .preseed(
                "https://w3id.org/security/v1",
                serde_json::from_str(include_str!(
                    "../../../../tests/fixtures/jsonld/security-v1.jsonld"
                ))
                .unwrap(),
            )
            .unwrap();
        loader
    }

    fn test_activity() -> Value {
        json!({
            "@context": [
                "https://www.w3.org/ns/activitystreams",
                "https://w3id.org/security/v1"
            ],
            "id": "https://example.com/activities/1",
            "type": "Create",
            "actor": "https://example.com/users/alice",
            "object": {
                "id": "https://example.com/notes/1",
                "type": "Note",
                "content": "Hello world",
                "attributedTo": "https://example.com/users/alice"
            }
        })
    }

    /// An actor document advertising the given RSA public key.
    fn rsa_actor_doc(actor_id: &str, public_key: &RsaPublicKey) -> Value {
        json!({
            "@context": "https://w3id.org/security/v1",
            "id": actor_id,
            "type": "Person",
            "publicKey": {
                "id": format!("{actor_id}#main-key"),
                "owner": actor_id,
                "publicKeyPem": crate::crypto::keys::export_public_key_pem(public_key).unwrap(),
            }
        })
    }

    /// An actor document advertising the given Ed25519 key as a Multikey.
    fn ed25519_actor_doc(actor_id: &str, verifying_key: &ed25519_dalek::VerifyingKey) -> Value {
        let mut payload = vec![0xed, 0x01];
        payload.extend_from_slice(verifying_key.as_bytes());
        json!({
            "@context": "https://w3id.org/security/v1",
            "id": actor_id,
            "type": "Person",
            "assertionMethod": [{
                "id": format!("{actor_id}#ed25519-key"),
                "type": "Multikey",
                "controller": actor_id,
                "publicKeyMultibase": format!("z{}", base58btc_encode(&payload)),
            }]
        })
    }

    #[test]
    fn ld_signature_round_trip() {
        let loader = offline_loader();
        let (private_key, public_key) = crate::crypto::keys::generate_rsa_keypair(2048).unwrap();
        let actor_id = "https://example.com/users/alice";
        let actor_doc = rsa_actor_doc(actor_id, &public_key);
        let fetch = |_id: &str| Some(actor_doc.clone());

        let activity = test_activity();
        let signed = sign_ld_signature(
            &activity,
            &private_key,
            &format!("{actor_id}#main-key"),
            &loader,
        )
        .unwrap();
        assert!(signed.get("signature").is_some());

        verify_ld_signature(&signed, actor_id, &fetch, &loader).unwrap();
    }

    #[test]
    fn ld_signature_rejects_tampered_document() {
        let loader = offline_loader();
        let (private_key, public_key) = crate::crypto::keys::generate_rsa_keypair(2048).unwrap();
        let actor_id = "https://example.com/users/alice";
        let actor_doc = rsa_actor_doc(actor_id, &public_key);
        let fetch = |_id: &str| Some(actor_doc.clone());

        let signed = sign_ld_signature(
            &test_activity(),
            &private_key,
            &format!("{actor_id}#main-key"),
            &loader,
        )
        .unwrap();

        let mut tampered = signed.clone();
        tampered["object"]["content"] = json!("tampered");
        assert!(verify_ld_signature(&tampered, actor_id, &fetch, &loader).is_err());
    }

    #[test]
    fn ld_signature_rejects_foreign_creator() {
        let loader = offline_loader();
        let (attacker_key, attacker_public) =
            crate::crypto::keys::generate_rsa_keypair(2048).unwrap();
        let (_victim_key, victim_public) = crate::crypto::keys::generate_rsa_keypair(2048).unwrap();
        let actor_id = "https://example.com/users/victim";
        let attacker_id = "https://evil.example/users/attacker";

        // The claimed actor's document does not advertise the
        // attacker's key — the proof must be rejected even though it
        // is cryptographically valid.
        let victim_doc = rsa_actor_doc(actor_id, &victim_public);
        let attacker_doc = rsa_actor_doc(attacker_id, &attacker_public);
        let fetch = move |id: &str| {
            if id.starts_with("https://evil.example") {
                Some(attacker_doc.clone())
            } else {
                Some(victim_doc.clone())
            }
        };

        let signed = sign_ld_signature(
            &test_activity(),
            &attacker_key,
            &format!("{attacker_id}#main-key"),
            &loader,
        )
        .unwrap();
        assert!(verify_ld_signature(&signed, actor_id, &fetch, &loader).is_err());
    }

    /// PeerTube signs LD-Signatures with the bare actor URL as
    /// `creator` while the actor document advertises `#main-key` —
    /// the fragment-less creator must resolve to the actor's main key
    /// (Mastodon's `keyId` resolution).
    #[test]
    fn ld_signature_accepts_fragment_less_creator() {
        let loader = offline_loader();
        let (private_key, public_key) = crate::crypto::keys::generate_rsa_keypair(2048).unwrap();
        let actor_id = "https://tilvids.example/accounts/peertube";
        let actor_doc = rsa_actor_doc(actor_id, &public_key);
        let fetch = |_id: &str| Some(actor_doc.clone());

        let activity = test_activity();
        let signed = sign_ld_signature(&activity, &private_key, actor_id, &loader).unwrap();

        verify_ld_signature(&signed, actor_id, &fetch, &loader).unwrap();
    }

    #[test]
    fn integrity_proof_round_trip() {
        let signing_key = crate::crypto::keys::generate_ed25519_key();
        let actor_id = "https://example.com/users/alice";
        let actor_doc = ed25519_actor_doc(actor_id, &signing_key.verifying_key());
        let fetch = |_id: &str| Some(actor_doc.clone());

        let signed = sign_integrity_proof(
            &test_activity(),
            &signing_key,
            &format!("{actor_id}#ed25519-key"),
        )
        .unwrap();
        assert!(signed.get("proof").is_some());

        verify_integrity_proof(&signed, actor_id, &fetch).unwrap();
    }

    #[test]
    fn integrity_proof_rejects_tampered_document() {
        let signing_key = crate::crypto::keys::generate_ed25519_key();
        let actor_id = "https://example.com/users/alice";
        let actor_doc = ed25519_actor_doc(actor_id, &signing_key.verifying_key());
        let fetch = |_id: &str| Some(actor_doc.clone());

        let signed = sign_integrity_proof(
            &test_activity(),
            &signing_key,
            &format!("{actor_id}#ed25519-key"),
        )
        .unwrap();
        let mut tampered = signed.clone();
        tampered["object"]["content"] = json!("tampered");
        assert!(verify_integrity_proof(&tampered, actor_id, &fetch).is_err());
    }

    /// Real-world ground truth: a `Create` activity delivered by
    /// chitter.xyz (Mastodon), with the LD-Signature Mastodon attaches
    /// to its outgoing activities. The signature itself expires, so
    /// the permanent assertion is the canonical document hash — the
    /// exact bytes Mastodon's own canonicalization produces.
    #[test]
    fn real_mastodon_activity_canonical_document_hash() {
        let fixture: Value = serde_json::from_str(include_str!(
            "../../../../tests/fixtures/jsonld/mastodon_create_signed.json"
        ))
        .unwrap();
        let unsigned: Value = {
            let mut doc = fixture.clone();
            doc.as_object_mut().unwrap().remove("signature");
            doc
        };
        let canonical = jsonld::canonicalize_with(&unsigned, &offline_loader()).unwrap();
        let hash = sha256_hex(&canonical).unwrap();
        assert_eq!(
            hash,
            "451ff766b60e3b4bfd327dce8fce5963bf76fac08ef8fd582a2bfc4453265acb"
        );
    }

    /// Real-world ground truth: a FEP-8b32 `eddsa-jcs-2022` proof
    /// delivered by fedizen.net. The proof carries no `expires`, so
    /// full verification stays valid indefinitely.
    #[test]
    fn real_fep8b32_proof_verifies() {
        let fixture: Value = serde_json::from_str(include_str!(
            "../../../../tests/fixtures/jsonld/fep8b32_delete_signed.json"
        ))
        .unwrap();
        let actor_doc: Value = serde_json::from_str(include_str!(
            "../../../../tests/fixtures/jsonld/fep8b32_actor.json"
        ))
        .unwrap();
        let actor_id = fixture["actor"].as_str().unwrap().to_string();
        let fetch = move |_id: &str| Some(actor_doc.clone());
        verify_integrity_proof(&fixture, &actor_id, &fetch).unwrap();
    }

    #[test]
    fn verify_embedded_proof_requires_a_proof() {
        let loader = offline_loader();
        let fetch = |_id: &str| None::<Value>;
        let err = verify_embedded_proof(
            &test_activity(),
            "https://example.com/users/alice",
            &fetch,
            &loader,
        );
        assert!(err.is_err());
    }

    #[test]
    fn base58_roundtrip() {
        let bytes: &[u8] = b"hello world";
        let encoded = base58btc_encode(bytes);
        assert_eq!(base58btc_decode(&encoded).unwrap(), bytes);
        // Leading zeros map to '1's.
        let with_zeros = [0u8, 0, 1, 2, 3];
        let encoded = base58btc_encode(&with_zeros);
        assert_eq!(base58btc_decode(&encoded).unwrap(), with_zeros);
    }

    #[test]
    fn multibase_ed25519_key_extraction() {
        // A real Multikey payload: 0xed 0x01 multicodec + 32 key bytes.
        let mut key = [0u8; 32];
        key[0] = 0xAA;
        key[31] = 0xBB;
        let mut payload = vec![0xed, 0x01];
        payload.extend_from_slice(&key);
        let multibase = format!("z{}", base58btc_encode(&payload));
        let entry = json!({
            "id": "https://example.com/actor#z6Mktest",
            "type": "Multikey",
            "publicKeyMultibase": multibase,
        });
        let extracted = entry_ed25519_key(&entry).unwrap();
        assert_eq!(extracted, key);
    }
}
