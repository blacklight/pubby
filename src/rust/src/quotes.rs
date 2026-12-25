//! Quote helpers — FEP-0449 quote fields and FEP-044f interaction
//! policies. Mirrors `pubby.quotes`.
//!
//! `quote` is the FEP-0449 field; `quoteUri` and `quoteUrl` are emitted by
//! Fedibird, Akkoma and Mastodon; `_misskey_quote` is Misskey's variant.
//! Readers should accept all four spellings ([`extract_quote_target`]);
//! writers should emit all of them ([`set_quote_target`]) so every
//! compatible server recognizes the quote.

use std::sync::LazyLock;

use serde_json::{json, Value};

use crate::error::ActivityPubError;
use crate::model::AS_PUBLIC;

/// Quote field spellings recognized on inbound objects, in precedence
/// order — the FEP-0449 `quote` field wins when several are present.
pub const QUOTE_FIELD_KEYS: &[&str] = &["quote", "quoteUri", "quoteUrl", "_misskey_quote"];

/// FEP-044f extension terms for `QuoteRequest` and `QuoteAuthorization`
/// documents.
pub static FEP_044F_TERMS: LazyLock<Value> = LazyLock::new(|| {
    json!({
        "QuoteAuthorization": "https://w3id.org/fep/044f#QuoteAuthorization",
        "QuoteRequest": "https://w3id.org/fep/044f#QuoteRequest",
        "gts": "https://gotosocial.org/ns#",
        "interactingObject": {
            "@id": "gts:interactingObject",
            "@type": "@id",
        },
        "interactionTarget": {
            "@id": "gts:interactionTarget",
            "@type": "@id",
        },
    })
});

/// JSON-LD `@context` for FEP-044f payloads (`QuoteRequest` activities,
/// `QuoteAuthorization` documents and their `Accept`).
pub static FEP_044F_CONTEXT: LazyLock<Value> = LazyLock::new(|| {
    json!([
        "https://www.w3.org/ns/activitystreams",
        FEP_044F_TERMS.clone(),
    ])
});

/// FEP-044f `interactionPolicy` value allowing anyone to quote without
/// manual approval.
pub static PUBLIC_QUOTE_POLICY: LazyLock<Value> = LazyLock::new(|| {
    json!({
        "canQuote": {
            "automaticApproval": [AS_PUBLIC],
            "manualApproval": [],
        }
    })
});

/// The five policy strings of the quote-policy vocabulary, in
/// canonical order — derived from [`QuotePolicy::variants`], mirroring
/// `pubby.quotes.QUOTE_POLICIES`.
pub static QUOTE_POLICIES: LazyLock<Vec<&'static str>> =
    LazyLock::new(|| QuotePolicy::variants().iter().map(|p| p.as_str()).collect());

/// How broadly quoting is allowed on an object — the five levels of the
/// quote-policy vocabulary. Mirrors `pubby.quotes`.
///
/// The policy is advisory per FEP-044f: it is advertised on the object
/// and enforced through the `QuoteRequest`/`Accept`/`Reject` exchange,
/// never by blocking bare `Create` quotes.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum QuotePolicy {
    /// Anyone may quote.
    Anyone,
    /// Only the author's followers may quote.
    Followers,
    /// Only same-domain actors may quote. Advertised like
    /// [`QuotePolicy::Nobody`] (author-only automatic approval); the
    /// receiving application decides same-domain requests.
    Local,
    /// Only actors mentioned by the quoted post may quote.
    Mentioned,
    /// Nobody may quote.
    Nobody,
}

impl QuotePolicy {
    /// The lowercase policy string used on the wire and in storage.
    pub fn as_str(&self) -> &'static str {
        match self {
            QuotePolicy::Anyone => "anyone",
            QuotePolicy::Followers => "followers",
            QuotePolicy::Local => "local",
            QuotePolicy::Mentioned => "mentioned",
            QuotePolicy::Nobody => "nobody",
        }
    }

    /// All variants of the enum, in declaration order.
    pub fn variants() -> &'static [QuotePolicy] {
        &[
            QuotePolicy::Anyone,
            QuotePolicy::Followers,
            QuotePolicy::Local,
            QuotePolicy::Mentioned,
            QuotePolicy::Nobody,
        ]
    }

    /// Case-insensitive lookup of a raw policy string.
    pub fn from_raw(raw: &str) -> Option<Self> {
        let normalized = raw.trim();
        Self::variants()
            .iter()
            .find(|v| v.as_str().eq_ignore_ascii_case(normalized))
            .copied()
    }
}

impl std::fmt::Display for QuotePolicy {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.as_str())
    }
}

impl std::str::FromStr for QuotePolicy {
    type Err = ActivityPubError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        Self::from_raw(s)
            .ok_or_else(|| ActivityPubError::InvalidValue(format!("unknown QuotePolicy: {s}")))
    }
}

/// Automatic-approval URIs shared by the `canQuote` and `canReply`
/// builders — the two sub-policies map the same five-level vocabulary
/// to the same wire URIs, so they must not drift apart. Mirrors
/// `pubby.quotes._automatic_approval`.
fn automatic_approval<'a>(
    policy: QuotePolicy,
    author_id: &'a str,
    followers_uri: Option<&'a str>,
    mentioned_ids: &[&'a str],
) -> Vec<&'a str> {
    match policy {
        QuotePolicy::Anyone => vec![AS_PUBLIC],
        QuotePolicy::Followers => {
            vec![followers_uri.filter(|s| !s.is_empty()).unwrap_or(author_id)]
        }
        QuotePolicy::Mentioned => {
            let mut ids = vec![author_id];
            for id in mentioned_ids {
                if !ids.contains(id) {
                    ids.push(id);
                }
            }
            ids
        }
        QuotePolicy::Local | QuotePolicy::Nobody => vec![author_id],
    }
}

/// Build the FEP-044f `interactionPolicy.canQuote` sub-policy for
/// `policy`.
///
/// Wire mapping (mirrors `pubby.quotes.interaction_policy`):
///
/// - `anyone` advertises `as:Public`.
/// - `followers` advertises the author's followers collection, falling
///   back to the author id when the collection URI is unknown or empty.
/// - `mentioned` pre-approves the author and each `mentioned_ids` actor,
///   with no manual approval: the SDK has no review queue.
/// - `local` and `nobody` pre-approve only the author. Empty arrays are
///   lost by JSON-LD canonicalization, so the author stands in for "no
///   automatic approval".
pub fn interaction_policy(
    policy: QuotePolicy,
    author_id: &str,
    followers_uri: Option<&str>,
    mentioned_ids: &[&str],
) -> Value {
    let automatic = automatic_approval(policy, author_id, followers_uri, mentioned_ids);
    json!({
        "canQuote": {
            "automaticApproval": automatic,
            "manualApproval": [],
        }
    })
}

/// Build the `interactionPolicy.canReply` sub-policy for `policy`.
///
/// Replies have no FEP-044f equivalent — the FEP covers only `canQuote`
/// — so this follows GoToSocial's `canReply` vocabulary, which Bonfire
/// and Catodon also emit. Advertisement is advisory: a reply is a plain
/// `Create` activity, and the receiving application decides whether to
/// store it. The wire mapping is identical to
/// [`interaction_policy`] (mirrors
/// `pubby.quotes.reply_interaction_policy`).
pub fn reply_interaction_policy(
    policy: QuotePolicy,
    author_id: &str,
    followers_uri: Option<&str>,
    mentioned_ids: &[&str],
) -> Value {
    let automatic = automatic_approval(policy, author_id, followers_uri, mentioned_ids);
    json!({
        "canReply": {
            "automaticApproval": automatic,
            "manualApproval": [],
        }
    })
}

/// Build the tombstone stored in place of a revoked `QuoteAuthorization`.
///
/// Revocation must outlive the authorization document: while the stamp is
/// deleted so it is no longer served, the storage adapters keep this
/// marker under the authorization's own ID so a repeated `QuoteRequest`
/// for the same quoting post is refused instead of silently approved
/// again. [`is_quote_revocation_marker`] recognizes it. Mirrors
/// `pubby.quotes.quote_revocation_marker`.
pub fn quote_revocation_marker(authorization_id: &str) -> Value {
    json!({"id": authorization_id, "type": "Tombstone"})
}

/// Whether `doc` is a [`quote_revocation_marker`] tombstone.
pub fn is_quote_revocation_marker(doc: Option<&Value>) -> bool {
    matches!(doc, Some(v) if v.get("type").and_then(Value::as_str) == Some("Tombstone") && v.get("id").is_some())
}

/// Extract the quoted object URL from an object, if present.
///
/// Checks every spelling in [`QUOTE_FIELD_KEYS`].
pub fn extract_quote_target(obj_data: &Value) -> Option<String> {
    for key in QUOTE_FIELD_KEYS {
        if let Some(s) = obj_data.get(*key).and_then(|v| v.as_str()) {
            if !s.is_empty() {
                return Some(s.to_string());
            }
        }
    }
    None
}

/// Stamp `quoted_uri` on `obj` under every recognized quote field.
///
/// Emits all spellings in [`QUOTE_FIELD_KEYS`] so FEP-0449, Mastodon,
/// Fedibird, Akkoma and Misskey readers all recognize the quote.
/// Mutates `obj` (no-op when `obj` is not a JSON object).
pub fn set_quote_target(obj: &mut Value, quoted_uri: &str) {
    if let Some(m) = obj.as_object_mut() {
        for key in QUOTE_FIELD_KEYS {
            m.insert(key.to_string(), json!(quoted_uri));
        }
    }
}

/// Stamp the public-quote `interactionPolicy` on an object document.
/// Mutates `obj` (no-op when `obj` is not a JSON object).
pub fn allow_public_quotes(obj: &mut Value) {
    if let Some(m) = obj.as_object_mut() {
        // The author id and followers URI are unused by `Anyone`, so the
        // stamp stays byte-identical to the fixed public policy.
        m.insert(
            "interactionPolicy".to_string(),
            interaction_policy(QuotePolicy::Anyone, "", None, &[]),
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const AUTHOR: &str = "https://a.example/ap/actor";
    const FOLLOWERS: &str = "https://a.example/ap/actor/followers";

    #[test]
    fn anyone_builds_the_public_policy() {
        assert_eq!(
            interaction_policy(QuotePolicy::Anyone, AUTHOR, None, &[]),
            *PUBLIC_QUOTE_POLICY
        );
    }

    #[test]
    fn followers_builds_the_followers_collection_policy() {
        assert_eq!(
            interaction_policy(QuotePolicy::Followers, AUTHOR, Some(FOLLOWERS), &[]),
            json!({
                "canQuote": {
                    "automaticApproval": [FOLLOWERS],
                    "manualApproval": [],
                }
            })
        );
    }

    #[test]
    fn followers_falls_back_to_the_author_when_the_collection_is_unknown() {
        assert_eq!(
            interaction_policy(QuotePolicy::Followers, AUTHOR, None, &[]),
            json!({
                "canQuote": {
                    "automaticApproval": [AUTHOR],
                    "manualApproval": [],
                }
            })
        );
    }

    #[test]
    fn followers_falls_back_to_the_author_when_the_collection_is_empty() {
        assert_eq!(
            interaction_policy(QuotePolicy::Followers, AUTHOR, Some(""), &[]),
            interaction_policy(QuotePolicy::Followers, AUTHOR, None, &[])
        );
    }

    #[test]
    fn local_preapproves_the_author_only_and_never_advertises_public() {
        assert_eq!(
            interaction_policy(QuotePolicy::Local, AUTHOR, Some(FOLLOWERS), &[]),
            json!({
                "canQuote": {
                    "automaticApproval": [AUTHOR],
                    "manualApproval": [],
                }
            })
        );
        assert_eq!(
            interaction_policy(QuotePolicy::Local, AUTHOR, None, &[]),
            interaction_policy(QuotePolicy::Nobody, AUTHOR, None, &[])
        );
    }

    #[test]
    fn mentioned_preapproves_the_author_and_each_mentioned_actor() {
        const MENTIONED: &str = "https://b.example/users/x";
        assert_eq!(
            interaction_policy(QuotePolicy::Mentioned, AUTHOR, None, &[MENTIONED, AUTHOR]),
            json!({
                "canQuote": {
                    "automaticApproval": [AUTHOR, MENTIONED],
                    "manualApproval": [],
                }
            })
        );
    }

    #[test]
    fn mentioned_without_mentions_preapproves_the_author_only() {
        assert_eq!(
            interaction_policy(QuotePolicy::Mentioned, AUTHOR, None, &[]),
            interaction_policy(QuotePolicy::Nobody, AUTHOR, None, &[])
        );
    }

    #[test]
    fn nobody_advertises_the_author_as_sole_automatic_approval() {
        // Empty arrays are lost by JSON-LD canonicalization, so the
        // author stands in for "no automatic approval".
        assert_eq!(
            interaction_policy(QuotePolicy::Nobody, AUTHOR, None, &[]),
            json!({
                "canQuote": {
                    "automaticApproval": [AUTHOR],
                    "manualApproval": [],
                }
            })
        );
    }

    #[test]
    fn policy_strings_round_trip() {
        for policy in QuotePolicy::variants() {
            assert_eq!(policy.as_str().parse::<QuotePolicy>().unwrap(), *policy);
        }
        assert_eq!(QuotePolicy::from_raw("ANYONE"), Some(QuotePolicy::Anyone));
        assert!("maybe".parse::<QuotePolicy>().is_err());
    }

    #[test]
    fn allow_public_quotes_output_is_unchanged() {
        let mut obj = json!({"id": "https://a.example/ap/objects/1"});
        allow_public_quotes(&mut obj);
        assert_eq!(obj["interactionPolicy"], *PUBLIC_QUOTE_POLICY);
    }

    #[test]
    fn reply_anyone_advertises_public() {
        assert_eq!(
            reply_interaction_policy(QuotePolicy::Anyone, AUTHOR, None, &[]),
            json!({
                "canReply": {
                    "automaticApproval": [AS_PUBLIC],
                    "manualApproval": [],
                }
            })
        );
    }

    #[test]
    fn reply_followers_uses_the_followers_collection() {
        assert_eq!(
            reply_interaction_policy(QuotePolicy::Followers, AUTHOR, Some(FOLLOWERS), &[]),
            json!({
                "canReply": {
                    "automaticApproval": [FOLLOWERS],
                    "manualApproval": [],
                }
            })
        );
    }

    #[test]
    fn reply_followers_falls_back_to_the_author_without_collection() {
        assert_eq!(
            reply_interaction_policy(QuotePolicy::Followers, AUTHOR, None, &[]),
            json!({
                "canReply": {
                    "automaticApproval": [AUTHOR],
                    "manualApproval": [],
                }
            })
        );
    }

    #[test]
    fn reply_mentioned_preapproves_the_author_and_each_mentioned_actor() {
        const MENTIONED: &str = "https://b.example/users/x";
        assert_eq!(
            reply_interaction_policy(QuotePolicy::Mentioned, AUTHOR, None, &[MENTIONED, AUTHOR]),
            json!({
                "canReply": {
                    "automaticApproval": [AUTHOR, MENTIONED],
                    "manualApproval": [],
                }
            })
        );
    }

    #[test]
    fn reply_local_and_nobody_preapprove_the_author_only() {
        for policy in [QuotePolicy::Local, QuotePolicy::Nobody] {
            assert_eq!(
                reply_interaction_policy(policy, AUTHOR, Some(FOLLOWERS), &[]),
                json!({
                    "canReply": {
                        "automaticApproval": [AUTHOR],
                        "manualApproval": [],
                    }
                })
            );
        }
    }

    #[test]
    fn reply_mapping_matches_canquote_for_every_policy() {
        for policy in QuotePolicy::variants() {
            assert_eq!(
                reply_interaction_policy(
                    *policy,
                    AUTHOR,
                    Some(FOLLOWERS),
                    &["https://b.example/users/x"]
                )["canReply"]["automaticApproval"],
                interaction_policy(
                    *policy,
                    AUTHOR,
                    Some(FOLLOWERS),
                    &["https://b.example/users/x"]
                )["canQuote"]["automaticApproval"],
            );
        }
    }

    #[test]
    fn interaction_policy_output_is_unchanged() {
        assert_eq!(
            interaction_policy(QuotePolicy::Followers, AUTHOR, Some(FOLLOWERS), &[]),
            json!({
                "canQuote": {
                    "automaticApproval": [FOLLOWERS],
                    "manualApproval": [],
                }
            })
        );
        assert_eq!(
            interaction_policy(QuotePolicy::Mentioned, AUTHOR, None, &[AUTHOR]),
            json!({
                "canQuote": {
                    "automaticApproval": [AUTHOR],
                    "manualApproval": [],
                }
            })
        );
    }
}
