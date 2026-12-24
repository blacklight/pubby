//! Inbox processing — dispatch incoming activities by type. Mirrors
//! `pubby.handlers._inbox`.

use std::collections::HashMap;
use std::sync::Arc;

use chrono::Utc;
use serde_json::{json, Value};

use crate::attribution::{attribution_matches, validate as validate_attribution};
use crate::audience::{is_public, mentioned_actors};
use crate::cache::{self, DocumentCache};
use crate::crypto::keys::{load_any_public_key, load_public_key};
use crate::crypto::rfc9421;
use crate::crypto::signatures::{signature_key_id, verify_request, SignOptions};
use crate::crypto::{sign_outgoing, Ed25519Identity, SignatureScheme};
use crate::error::{ActivityPubError, Result};
use crate::http::{HttpClient, ACTIVITYPUB_ACCEPT};
use crate::model::{
    ap_context, Activity, ActivityType, Actor, FollowPolicy, FollowRequest, Follower, Interaction,
    InteractionStatus, InteractionType, Object,
};
use crate::moderation::{extract_domain, is_domain_blocked};
use crate::quotes::{extract_quote_target, FEP_044F_CONTEXT};
use crate::storage::ActivityPubStorage;

use super::client::get_default_user_agent;
use super::outbox::{
    build_quote_authorization, build_quote_reject_activity, quote_authorization_id,
};

/// Whether `raw` names an ActivityStreams activity type.  This is the
/// full activity vocabulary, broader than the SDK's own [`ActivityType`]
/// enum (it adds `Add`, `Remove`, `Block`, `Flag`, …).  `Question` is
/// deliberately excluded: Mastodon uses it as the type of poll
/// *objects*, so it must fall through to the bare-object path.
/// Case-insensitive, mirroring the Python SDK. Keep in sync with
/// `_ACTIVITY_TYPES` in `src/python/pubby/handlers/_inbox.py`.
fn is_activity_type(raw: &str) -> bool {
    const ACTIVITY_TYPES: &[&str] = &[
        "Accept",
        "Add",
        "Announce",
        "Arrive",
        "Block",
        "Create",
        "Delete",
        "Dislike",
        "Flag",
        "Follow",
        "Ignore",
        "Invite",
        "Join",
        "Leave",
        "Like",
        "Listen",
        "Move",
        "Offer",
        "Read",
        "Reject",
        "Remove",
        "TentativeAccept",
        "TentativeReject",
        "Travel",
        "Undo",
        "Update",
        "View",
        "QuoteRequest",
    ];
    let normalized = raw.trim();
    ACTIVITY_TYPES
        .iter()
        .any(|t| t.eq_ignore_ascii_case(normalized))
}

/// Every key an actor document advertises: `publicKey` (object or array)
/// followed by `additionalPublicKeys` (Misskey-style Ed25519 keys).
fn advertised_keys(actor: &Value) -> Vec<&Value> {
    fn entries(value: Option<&Value>) -> Vec<&Value> {
        match value {
            Some(Value::Array(a)) => a.iter().collect(),
            Some(entry @ Value::Object(_)) => vec![entry],
            _ => Vec::new(),
        }
    }
    let mut keys = entries(actor.get("publicKey"));
    keys.extend(entries(actor.get("additionalPublicKeys")));
    keys
}

/// PEM of a standalone key document: some software (e.g. tags.pub) uses
/// the `CryptographicKey` document URL itself as `keyId`, so the fetched
/// "actor" is the key — a top-level `publicKeyPem` plus `owner`, with no
/// `publicKey`/`additionalPublicKeys` wrapper.
fn key_document_pem(doc: &Value) -> Option<String> {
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

/// The PEM of the advertised key whose `id` is `key_id`. Falls back to the
/// first `publicKey` entry when no id matches, which keeps actors whose
/// key ids differ from their `keyId` working.
fn public_key_pem_for(actor: &Value, key_id: &str) -> Option<String> {
    if let Some(pem) = key_document_pem(actor) {
        return Some(pem);
    }
    let keys = advertised_keys(actor);
    keys.iter()
        .find(|k| k.get("id").and_then(Value::as_str) == Some(key_id))
        .or_else(|| keys.first())
        .and_then(|k| k.get("publicKeyPem"))
        .and_then(Value::as_str)
        .filter(|pem| !pem.is_empty())
        .map(String::from)
}

/// Callback invoked when an interaction is received.
pub type OnInteractionReceived = Arc<dyn Fn(&Interaction) + Send + Sync>;

/// What the inbox dispatcher should do after an [`OnActivityReceived`]
/// hook ran.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActivityDisposition {
    /// The hook fully handled the activity; skip built-in processing.
    Handled,
    /// Continue into the built-in per-type handlers.
    PassThrough,
}

/// Hook invoked for every verified inbound activity before the
/// built-in dispatch — the host seam for activity types Pubby does
/// not handle natively (`Move`, `Add`, `Remove`, `Block`, `Flag`, …).
/// `Err` behaves like [`ActivityDisposition::PassThrough`].
pub type OnActivityReceived =
    Arc<dyn Fn(&Activity, &Value) -> Result<ActivityDisposition> + Send + Sync>;

/// Callback invoked when an inbound `Accept`/`Reject` settles one of
/// this actor's outbound `Follow`s — `(target_actor_id, accepted)`.
pub type OnFollowResponse = Arc<dyn Fn(&str, bool) + Send + Sync>;

/// Callback invoked when a remote quoted author rejects a `QuoteRequest`
/// this actor sent — `(quoted_object_uri, quoting_object_uri, responder_actor_id)`.
pub type OnQuoteRejected = Arc<dyn Fn(&str, &str, &str) + Send + Sync>;

/// Callback invoked when a remote author revokes a `QuoteAuthorization`
/// it issued to this actor — `(authorization_id, actor_id)`.
pub type OnQuoteRevoked = Arc<dyn Fn(&str, &str) + Send + Sync>;

/// Callback deciding how an incoming `Follow` is handled.
/// Called with `(target_actor_id, requester_actor_id)` and returns an
/// optional [`FollowPolicy`]; `None`/unknown resolve to `Accept`.
/// A callback that fails resolves to `Manual` — a policy failure must not
/// silently grant a follow.
pub type FollowPolicyFn = Arc<dyn Fn(&str, &str) -> Option<FollowPolicy> + Send + Sync>;

/// The outcome of a `quote_policy` callback for one inbound
/// `QuoteRequest`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum QuotePolicyDecision {
    /// Build and deliver the `QuoteAuthorization`/`Accept` as usual.
    Approve,
    /// Build and deliver a `Reject(QuoteRequest)`; store nothing.
    Reject,
}

/// Callback deciding how an incoming `QuoteRequest` is handled.
/// Called with `(quoted_object_uri, quoting_object_uri, requester_actor_id)`
/// and returns an optional [`QuotePolicyDecision`]; `None` falls back to
/// the `auto_approve_quotes` default. A callback that panics or returns
/// an unknown value sends no answer — a policy failure must not silently
/// approve a quote.
pub type QuotePolicyFn = Arc<dyn Fn(&str, &str, &str) -> Option<QuotePolicyDecision> + Send + Sync>;

/// What an inbound `QuoteRequest` is answered with once the policy hook ran.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum QuoteVerdict {
    /// Build and deliver the `QuoteAuthorization`/`Accept`.
    Approve,
    /// Build and deliver a `Reject(QuoteRequest)`; store nothing.
    Reject,
    /// Send nothing.
    Drop,
}

/// The ID of an embedded object, or a bare ID string; empty otherwise.
fn object_id(value: Option<&Value>) -> String {
    match value {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Object(m)) => m
            .get("id")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string(),
        _ => String::new(),
    }
}

/// Whether two URLs share an authority (host and port).
fn same_host(url: &str, other: &str) -> bool {
    match (url::Url::parse(url), url::Url::parse(other)) {
        (Ok(a), Ok(b)) => {
            a.host_str().is_some()
                && a.host_str() == b.host_str()
                && a.port_or_known_default() == b.port_or_known_default()
        }
        _ => false,
    }
}

/// Whether `instrument` is the requester's post quoting `quoted_uri`: it
/// has the advertised `quoting_uri` as its ID, is attributed to the
/// requester (any `attributedTo` form the attribution helper accepts —
/// string, dict or list), lives on the requester's host and carries the
/// quote target. A missing `attributedTo` is refused.
fn is_valid_quoting_instrument(
    instrument: Option<&Value>,
    requester: &str,
    quoting_uri: &str,
    quoted_uri: &str,
) -> bool {
    let Some(instrument) = instrument else {
        return false;
    };
    instrument.get("id").and_then(Value::as_str) == Some(quoting_uri)
        && attribution_matches(
            instrument.get("attributedTo").unwrap_or(&Value::Null),
            requester,
        )
        && same_host(quoting_uri, requester)
        && extract_quote_target(instrument).as_deref() == Some(quoted_uri)
}

/// Options for [`InboxProcessor::with_options`] — groups the
/// constructor's parameters so call sites stay readable.
pub struct InboxOptions {
    /// Storage backend.
    pub storage: Arc<dyn ActivityPubStorage>,
    /// This server's actor ID (URL).
    pub actor_id: String,
    /// RSA private key for signing outgoing Accept responses.
    pub private_key: rsa::RsaPrivateKey,
    /// Key ID for HTTP signatures (e.g. `actor_id#main-key`).
    pub key_id: String,
    /// Document cache for dereference endpoints.
    pub document_cache: Option<Arc<DocumentCache>>,
    /// Optional callback when an interaction is stored.
    pub on_interaction_received: Option<OnInteractionReceived>,
    /// User-Agent for outgoing HTTP requests (default derived from
    /// `actor_id`).
    pub user_agent: Option<String>,
    /// Timeout for outgoing HTTP requests.
    pub http_client: HttpClient,
    /// Auto-approve quote requests targeting local objects.
    pub auto_approve_quotes: bool,
    /// Only store interactions targeting local resources.
    pub store_local_only: bool,
    /// Base URLs considered "local". Defaults to the actor's base URL.
    pub local_base_urls: Vec<String>,
    /// Allow-list of remote instance domains.
    pub allowed_instances: Option<Vec<String>>,
    /// Block-list of remote instance domains.
    pub blocked_instances: Option<Vec<String>>,
    /// Validate inbound `Create`/`Update` object attribution.
    pub strict_attribution: bool,
    /// Callback deciding how an incoming `Follow` is handled.
    pub follow_policy: Option<FollowPolicyFn>,
    /// Callback deciding how an incoming `QuoteRequest` is handled.
    /// When unset (or when it returns `None`), `auto_approve_quotes`
    /// decides — the back-compat default.
    pub quote_policy: Option<QuotePolicyFn>,
    /// Hook invoked for every verified inbound activity before the
    /// built-in dispatch (see [`OnActivityReceived`]).
    pub on_activity: Option<OnActivityReceived>,
    /// Callback for `Accept`/`Reject` of this actor's outbound
    /// `Follow`s — `(target_actor_id, accepted)`.
    pub on_follow_response: Option<OnFollowResponse>,
    /// Callback for a remote quoted author rejecting a `QuoteRequest`
    /// this actor sent (see [`OnQuoteRejected`]).
    pub on_quote_rejected: Option<OnQuoteRejected>,
    /// Callback for a remote author revoking a `QuoteAuthorization`
    /// it issued (see [`OnQuoteRevoked`]).
    pub on_quote_revoked: Option<OnQuoteRevoked>,
    /// Wire format for outgoing signed requests (actor fetches and
    /// `Accept`/`Reject` deliveries). Inbound verification accepts both.
    pub signature_scheme: SignatureScheme,
    /// Ed25519 identity used for outgoing RFC 9421 requests when the
    /// scheme is [`SignatureScheme::Rfc9421`].
    pub ed25519: Option<Ed25519Identity>,
}

impl InboxOptions {
    /// Create options with the required fields; all optional fields
    /// default (no callbacks, 15s HTTP timeout, quote auto-approval on,
    /// attribution checks off).
    pub fn new(
        storage: Arc<dyn ActivityPubStorage>,
        actor_id: impl Into<String>,
        private_key: rsa::RsaPrivateKey,
        key_id: impl Into<String>,
    ) -> Self {
        InboxOptions {
            storage,
            actor_id: actor_id.into(),
            private_key,
            key_id: key_id.into(),
            document_cache: None,
            on_interaction_received: None,
            user_agent: None,
            http_client: HttpClient::new(std::time::Duration::from_secs(15)),
            auto_approve_quotes: true,
            store_local_only: false,
            local_base_urls: Vec::new(),
            allowed_instances: None,
            blocked_instances: None,
            strict_attribution: false,
            follow_policy: None,
            quote_policy: None,
            on_activity: None,
            on_follow_response: None,
            on_quote_rejected: None,
            on_quote_revoked: None,
            signature_scheme: SignatureScheme::default(),
            ed25519: None,
        }
    }
}

/// Processes incoming ActivityPub activities.
///
/// Dispatches by activity type and performs HTTP signature verification.
pub struct InboxProcessor {
    /// Storage backend.
    pub storage: Arc<dyn ActivityPubStorage>,
    /// This server's actor ID (URL).
    pub actor_id: String,
    /// Document cache for dereference endpoints.
    pub document_cache: Option<Arc<DocumentCache>>,
    /// RSA private key for signing outgoing Accept responses.
    pub private_key: rsa::RsaPrivateKey,
    /// Key ID for HTTP signatures (e.g. `actor_id#main-key`).
    pub key_id: String,
    /// Optional callback when an interaction is stored.
    pub on_interaction_received: Option<OnInteractionReceived>,
    /// Timeout for outgoing HTTP requests.
    pub http_client: HttpClient,
    /// Shared JSON-LD context loader (remote contexts cached for the
    /// processor's lifetime; the identity context is bundled).
    pub context_loader: Arc<crate::jsonld::ContextLoader>,
    /// User-Agent for outgoing HTTP requests.
    pub user_agent: String,
    /// Auto-approve quote requests targeting local objects.
    pub auto_approve_quotes: bool,
    /// Only store interactions targeting local resources.
    pub store_local_only: bool,
    /// Base URLs considered "local". Defaults to the actor's base URL.
    pub local_base_urls: Vec<String>,
    /// Allow-list of remote instance domains.
    pub allowed_instances: Option<Vec<String>>,
    /// Block-list of remote instance domains.
    pub blocked_instances: Option<Vec<String>>,
    /// Validate inbound `Create`/`Update` object attribution.
    pub strict_attribution: bool,
    /// Callback deciding how an incoming `Follow` is handled.
    pub follow_policy: Option<FollowPolicyFn>,
    /// Callback deciding how an incoming `QuoteRequest` is handled.
    /// When unset (or when it returns `None`), `auto_approve_quotes`
    /// decides — the back-compat default.
    pub quote_policy: Option<QuotePolicyFn>,
    /// Hook invoked for every verified inbound activity before the
    /// built-in dispatch (see [`OnActivityReceived`]).
    pub on_activity: Option<OnActivityReceived>,
    /// Callback for `Accept`/`Reject` of this actor's outbound
    /// `Follow`s — `(target_actor_id, accepted)`.
    pub on_follow_response: Option<OnFollowResponse>,
    /// Callback for quoted-author rejections (see [`InboxOptions`]).
    pub on_quote_rejected: Option<OnQuoteRejected>,
    /// Callback for quote revocations (see [`InboxOptions`]).
    pub on_quote_revoked: Option<OnQuoteRevoked>,
    /// Wire format for outgoing signed requests (see [`InboxOptions`]).
    pub signature_scheme: SignatureScheme,
    /// Ed25519 identity for outgoing RFC 9421 requests (see [`InboxOptions`]).
    pub ed25519: Option<Ed25519Identity>,
}

impl InboxProcessor {
    #[allow(clippy::too_many_arguments)]
    /// Create an inbox processor.
    pub fn new(
        storage: Arc<dyn ActivityPubStorage>,
        actor_id: impl Into<String>,
        private_key: rsa::RsaPrivateKey,
        key_id: impl Into<String>,
        on_interaction_received: Option<OnInteractionReceived>,
        user_agent: Option<String>,
        http_client: HttpClient,
        auto_approve_quotes: bool,
        store_local_only: bool,
        local_base_urls: Vec<String>,
        allowed_instances: Option<Vec<String>>,
        blocked_instances: Option<Vec<String>>,
        strict_attribution: bool,
        follow_policy: Option<FollowPolicyFn>,
        document_cache: Option<Arc<DocumentCache>>,
    ) -> Self {
        let mut opts = InboxOptions::new(storage, actor_id, private_key, key_id);
        opts.document_cache = document_cache;
        opts.on_interaction_received = on_interaction_received;
        opts.user_agent = user_agent;
        opts.http_client = http_client;
        opts.auto_approve_quotes = auto_approve_quotes;
        opts.store_local_only = store_local_only;
        opts.local_base_urls = local_base_urls;
        opts.allowed_instances = allowed_instances;
        opts.blocked_instances = blocked_instances;
        opts.strict_attribution = strict_attribution;
        opts.follow_policy = follow_policy;
        Self::with_options(opts)
    }

    /// Create an inbox processor from an [`InboxOptions`] struct.
    pub fn with_options(opts: InboxOptions) -> Self {
        let actor_id = opts.actor_id;
        let context_loader = Arc::new(crate::jsonld::ContextLoader::new(opts.http_client.clone()));
        InboxProcessor {
            storage: opts.storage,
            document_cache: opts.document_cache,
            private_key: opts.private_key,
            key_id: opts.key_id,
            on_interaction_received: opts.on_interaction_received,
            http_client: opts.http_client,
            context_loader,
            user_agent: opts
                .user_agent
                .unwrap_or_else(|| get_default_user_agent(&actor_id)),
            auto_approve_quotes: opts.auto_approve_quotes,
            store_local_only: opts.store_local_only,
            local_base_urls: opts.local_base_urls,
            allowed_instances: opts.allowed_instances,
            blocked_instances: opts.blocked_instances,
            strict_attribution: opts.strict_attribution,
            follow_policy: opts.follow_policy,
            quote_policy: opts.quote_policy,
            on_activity: opts.on_activity,
            on_follow_response: opts.on_follow_response,
            on_quote_rejected: opts.on_quote_rejected,
            on_quote_revoked: opts.on_quote_revoked,
            signature_scheme: opts.signature_scheme,
            ed25519: opts.ed25519,
            actor_id,
        }
    }

    fn invalidate_cached_documents(&self, prefixes: &[Vec<String>]) {
        if let Some(cache) = &self.document_cache {
            cache.invalidate_prefix(prefixes);
        }
    }

    fn is_local_target(&self, target_resource: &str) -> bool {
        let base_urls = if self.local_base_urls.is_empty() {
            vec![self
                .actor_id
                .rsplit_once('/')
                .map(|(b, _)| b.to_string())
                .unwrap_or_else(|| self.actor_id.clone())]
        } else {
            self.local_base_urls.clone()
        };
        base_urls.iter().any(|b| target_resource.starts_with(b))
    }

    /// Whether a `Follow` target is a local actor or object.
    fn is_local_follow_target(&self, target_actor_id: &str) -> bool {
        if target_actor_id == self.actor_id {
            return true;
        }
        // Compare the full authority (host + port), like Python's
        // `urlparse(...).netloc` — same hostname on a different port is
        // a different instance.
        let netloc =
            |u: &url::Url| u[url::Position::BeforeHost..url::Position::AfterPort].to_lowercase();
        let same_host = url::Url::parse(target_actor_id)
            .ok()
            .zip(url::Url::parse(&self.actor_id).ok())
            .map(|(a, b)| a.host().is_some() && netloc(&a) == netloc(&b))
            .unwrap_or(false);
        same_host || self.is_local_target(target_actor_id)
    }

    fn should_store_interaction(&self, target_resource: &str, mentions_actor: bool) -> bool {
        if !self.store_local_only {
            return true;
        }
        self.is_local_target(target_resource) || mentions_actor
    }

    /// Fetch a remote actor document, using cache if available.
    pub fn fetch_actor(&self, actor_id: &str) -> Option<Value> {
        if let Ok(Some(cached)) = self.storage.get_cached_actor(actor_id, 86400.0) {
            return Some(cached);
        }
        let data = self.fetch_signed_json(actor_id)?;
        let _ = self.storage.cache_remote_actor(actor_id, &data, None);
        Some(data)
    }

    /// Dereference a remote object by ID, for a quoting post sent as a bare URI.
    fn fetch_object(&self, object_id: &str) -> Option<Value> {
        self.fetch_signed_json(object_id).filter(Value::is_object)
    }

    /// Signed GET of a remote ActivityPub document. `None` on any failure.
    fn fetch_signed_json(&self, url: &str) -> Option<Value> {
        let base_headers: HashMap<String, String> = [
            ("Accept".into(), ACTIVITYPUB_ACCEPT.into()),
            ("User-Agent".into(), self.user_agent.clone()),
        ]
        .into_iter()
        .collect();
        let opts = SignOptions {
            headers: base_headers.clone(),
            signed_headers: None,
        };
        let headers = match sign_outgoing(
            self.signature_scheme,
            &self.private_key,
            &self.key_id,
            self.ed25519.as_ref(),
            "GET",
            url,
            None,
            &opts,
        ) {
            Ok(mut h) => {
                h.extend(base_headers);
                h
            }
            Err(_) => return None,
        };
        match self.http_client.get(url, &headers) {
            Ok(resp) if resp.is_success() => resp.json().ok(),
            Ok(resp) => {
                if resp.status == 410 {
                    log::debug!("Gone (deleted): {url}");
                } else {
                    log::warn!("Failed to fetch {url}: status {}", resp.status);
                }
                None
            }
            Err(e) => {
                log::warn!("Failed to fetch {url}: {e}");
                None
            }
        }
    }

    /// Verify the HTTP signature on an incoming request.
    ///
    /// `expected_actor`, when given, is the actor the request claims to act
    /// as (`activity.actor`). The verified key owner must equal it, or the
    /// claimed actor's document must advertise the signing key.
    ///
    /// :return: The actor ID (key owner) from the signature.
    pub fn verify_signature(
        &self,
        method: &str,
        path: &str,
        headers: &HashMap<String, String>,
        body: Option<&[u8]>,
        expected_actor: Option<&str>,
    ) -> Result<String> {
        let lower: HashMap<String, String> = headers
            .iter()
            .map(|(k, v)| (k.to_lowercase(), v.clone()))
            .collect();

        let (key_id, rfc9421_sig) = match rfc9421::parse_signatures(&lower)?.into_iter().next() {
            Some(sig) => {
                let key_id = sig.key_id().ok_or_else(|| {
                    ActivityPubError::SignatureVerification("No keyid in Signature-Input".into())
                })?;
                (key_id.to_string(), Some(sig))
            }
            None => {
                let sig_header = lower.get("signature").ok_or_else(|| {
                    ActivityPubError::SignatureVerification("Missing Signature header".into())
                })?;
                let key_id = signature_key_id(sig_header).ok_or_else(|| {
                    ActivityPubError::SignatureVerification("No keyId in Signature header".into())
                })?;
                (key_id, None)
            }
        };

        let actor_url = key_id.split('#').next().unwrap_or_default().to_string();

        let actor_data = self.fetch_actor(&actor_url).ok_or_else(|| {
            ActivityPubError::SignatureVerification(format!(
                "Cannot fetch actor for key verification: {actor_url}"
            ))
        })?;

        let public_key_pem = public_key_pem_for(&actor_data, &key_id).unwrap_or_default();
        if public_key_pem.is_empty() {
            return Err(ActivityPubError::SignatureVerification(format!(
                "No public key found for actor: {actor_url}"
            )));
        }

        match &rfc9421_sig {
            Some(sig) => {
                let public_key = load_any_public_key(&public_key_pem)?;
                rfc9421::verify_request(&public_key, sig, method, path, &lower, body)?;
            }
            None => {
                let public_key = load_public_key(&public_key_pem)?;
                verify_request(&public_key, method, path, headers, body)?;
            }
        }

        if let Some(expected) = expected_actor {
            if expected != actor_url {
                self.verify_actor_binding(&key_id, expected, body)?;
            }
        }

        Ok(actor_url)
    }

    /// Bind the verified signer to the claimed activity actor.
    ///
    /// A signer that differs from `activity.actor` is a *forwarded*
    /// activity — a third-party server re-delivering an activity it
    /// received (Mastodon does this for replies to local posts and for
    /// boosts, signing with the local account's key). Those are
    /// accepted only when the activity carries an embedded proof
    /// (LD-Signature or FEP-8b32 integrity proof) that establishes the
    /// claimed actor's authorship; without one, the strict
    /// key-ownership check applies and the activity is rejected.
    fn verify_actor_binding(
        &self,
        key_id: &str,
        expected_actor: &str,
        body: Option<&[u8]>,
    ) -> Result<()> {
        let embedded_proof = body
            .and_then(|body| serde_json::from_slice::<Value>(body).ok())
            .filter(|activity| {
                activity.get("signature").is_some_and(Value::is_object)
                    || activity.get("proof").is_some_and(Value::is_object)
            });
        if let Some(activity) = embedded_proof {
            return crate::crypto::proofs::verify_embedded_proof(
                &activity,
                expected_actor,
                &|actor_id| self.fetch_actor(actor_id),
                &self.context_loader,
            );
        }
        self.verify_key_ownership(key_id, expected_actor)
    }

    /// Check that `expected_actor`'s document delegates to `key_id`.
    fn verify_key_ownership(&self, key_id: &str, expected_actor: &str) -> Result<()> {
        let actor_data = self.fetch_actor(expected_actor).ok_or_else(|| {
            ActivityPubError::SignatureVerification(format!(
                "Cannot fetch expected actor for key ownership check: {expected_actor}"
            ))
        })?;
        let owned = advertised_keys(&actor_data)
            .iter()
            .any(|k| k.get("id").and_then(|v| v.as_str()) == Some(key_id));
        if owned {
            return Ok(());
        }
        Err(ActivityPubError::SignatureVerification(format!(
            "Signature key {key_id} is not owned by activity actor {expected_actor}"
        )))
    }

    /// Process an incoming activity.
    ///
    /// :param activity_data: The parsed activity JSON-LD document.
    /// :param method: HTTP method of the incoming request.
    /// :param path: Request path.
    /// :param headers: Request headers (for signature verification). Required
    ///     unless `skip_verification` is set.
    /// :param body: Raw request body.
    /// :param skip_verification: Skip HTTP signature verification (testing).
    /// :return: Response value or `None`.
    pub fn process(
        &self,
        activity_data: &Value,
        method: &str,
        path: &str,
        headers: Option<&HashMap<String, String>>,
        body: Option<&[u8]>,
        skip_verification: bool,
    ) -> Result<Option<Value>> {
        // Instance allow/block check — runs before signature verification
        // so rejected instances are dropped without fetching the key.
        let actor_value = activity_data.get("actor").and_then(|v| {
            if v.is_object() {
                v.get("id").and_then(|i| i.as_str())
            } else {
                v.as_str()
            }
        });
        if let Some(actor) = actor_value {
            if is_domain_blocked(
                actor,
                self.allowed_instances.as_deref(),
                self.blocked_instances.as_deref(),
            ) {
                log::info!(
                    "Dropping inbound activity {} from blocked instance {}",
                    activity_data
                        .get("id")
                        .and_then(|v| v.as_str())
                        .unwrap_or(""),
                    extract_domain(actor),
                );
                return Ok(None);
            }
        }

        if !skip_verification {
            let Some(headers) = headers else {
                return Err(ActivityPubError::SignatureVerification(
                    "Cannot verify signature: no request headers provided. \
                     Pass skip_verification=true to process unauthenticated \
                     activities."
                        .into(),
                ));
            };
            self.verify_signature(method, path, headers, body, actor_value)?;
        }

        if !activity_data.is_object() {
            return Err(ActivityPubError::General(
                "Invalid activity: expected object, got array".into(),
            ));
        }

        let activity = Activity::from_json(activity_data);
        let activity_type_str = activity.activity_type.trim().to_string();

        // Host hook — runs after signature verification and the
        // domain-block gate, before the built-in dispatch.
        if let Some(cb) = &self.on_activity {
            match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                cb(&activity, activity_data)
            })) {
                Ok(Ok(ActivityDisposition::Handled)) => return Ok(None),
                Ok(Err(e)) => {
                    log::warn!("on_activity hook failed for {activity_type_str}: {e}")
                }
                Err(_) => log::warn!("on_activity hook panicked for {activity_type_str}"),
                _ => {}
            }
        }

        let activity_type = match ActivityType::from_raw(&activity_type_str) {
            Some(t) => t,
            None => {
                log::info!("Ignoring unknown activity type: {activity_type_str}");
                return Ok(None);
            }
        };

        match activity_type {
            ActivityType::Follow => self.handle_follow(&activity, activity_data),
            ActivityType::Undo => self.handle_undo(&activity, activity_data),
            ActivityType::Create => self.handle_create(&activity, activity_data),
            ActivityType::Like => self.handle_like(&activity),
            ActivityType::Dislike => self.handle_dislike(&activity),
            ActivityType::Announce => self.handle_announce(&activity),
            ActivityType::Delete => self.handle_delete(&activity),
            ActivityType::Update => self.handle_update(&activity),
            ActivityType::QuoteRequest => self.handle_quote_request(&activity, activity_data),
            ActivityType::Accept => self.handle_follow_response(&activity, true),
            ActivityType::Reject => self.handle_reject(&activity),
        }
    }

    /// Handle `Reject`: a rejected `QuoteRequest` this actor sent, or a
    /// rejected `Follow`.
    fn handle_reject(&self, activity: &Activity) -> Result<Option<Value>> {
        match activity.object.get("type").and_then(Value::as_str) {
            Some(t) if t.eq_ignore_ascii_case("quoterequest") => {
                self.handle_quote_rejection(activity)
            }
            _ => self.handle_follow_response(activity, false),
        }
    }

    /// Handle a `Reject` of a `QuoteRequest` this actor sent (FEP-044f).
    ///
    /// The embedded request must name this actor as its requester and
    /// carry a non-empty instrument, and only a responder on the quoted
    /// object's host may reject, so a third party cannot cancel someone
    /// else's quote. The responder is not checked against the quoted
    /// author itself — the application should compare it with the author
    /// it stored for the request.
    fn handle_quote_rejection(&self, activity: &Activity) -> Result<Option<Value>> {
        let requester = object_id(activity.object.get("actor"));
        let quoted = object_id(activity.object.get("object"));
        let quoting = object_id(activity.object.get("instrument"));
        if requester != self.actor_id
            || quoted.is_empty()
            || quoting.is_empty()
            || !same_host(&quoted, &activity.actor)
        {
            log::info!("Ignoring QuoteRequest Reject from {}", activity.actor);
            return Ok(None);
        }
        log::info!(
            "Quote of {quoted} by {quoting} rejected by {}",
            activity.actor
        );
        if let Some(cb) = &self.on_quote_rejected {
            let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                cb(&quoted, &quoting, &activity.actor)
            }));
        }
        Ok(None)
    }

    /// Handle `Accept`/`Reject` of a `Follow` this actor sent.
    ///
    /// Only settles when the embedded Follow's `actor` is this actor —
    /// i.e. the response targets one of *our* outbound follows. A pending
    /// follow request left by the host (if it records outgoing follows
    /// through `store_follow_request`) is removed, then
    /// `on_follow_response(target, accepted)` fires.
    fn handle_follow_response(&self, activity: &Activity, accepted: bool) -> Result<Option<Value>> {
        let inner = match &activity.object {
            Value::Object(m) => m,
            _ => return Ok(None),
        };
        if inner
            .get("type")
            .and_then(|v| v.as_str())
            .map(|t| !t.eq_ignore_ascii_case("follow"))
            .unwrap_or(true)
        {
            return Ok(None);
        }
        let inner_actor = match inner.get("actor") {
            Some(Value::String(s)) => s.clone(),
            Some(Value::Object(m)) => m
                .get("id")
                .and_then(|v| v.as_str())
                .unwrap_or_default()
                .to_string(),
            _ => String::new(),
        };
        if inner_actor != self.actor_id {
            log::debug!(
                "Ignoring {} of a Follow not issued by this actor",
                activity.activity_type
            );
            return Ok(None);
        }
        let target = match inner.get("object") {
            Some(Value::String(s)) => s.clone(),
            Some(Value::Object(m)) => m
                .get("id")
                .and_then(|v| v.as_str())
                .unwrap_or_default()
                .to_string(),
            _ => String::new(),
        };
        if target.is_empty() {
            return Ok(None);
        }
        let _ = self.storage.remove_follow_request(&self.actor_id, &target);
        if let Some(cb) = &self.on_follow_response {
            let _ =
                std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| cb(&target, accepted)));
        }
        log::info!(
            "{} Follow of {target} (from {})",
            if accepted { "Accepted" } else { "Rejected" },
            activity.actor
        );
        Ok(None)
    }

    fn handle_follow(&self, activity: &Activity, raw: &Value) -> Result<Option<Value>> {
        let actor_id = &activity.actor;
        log::info!("Processing Follow from {actor_id}");

        let target_actor_id = match &activity.object {
            Value::Object(m) => m
                .get("id")
                .and_then(|v| v.as_str())
                .unwrap_or_default()
                .to_string(),
            Value::String(s) => s.clone(),
            _ => String::new(),
        };
        let target_actor_id = if target_actor_id.is_empty() {
            self.actor_id.clone()
        } else {
            target_actor_id
        };

        if !self.is_local_follow_target(&target_actor_id) {
            log::info!("Ignoring Follow of non-local target {target_actor_id} from {actor_id}");
            return Ok(None);
        }

        let Some(actor_data) = self.fetch_actor(actor_id) else {
            log::warn!("Cannot fetch actor for Follow: {actor_id}");
            return Ok(None);
        };

        let actor = Actor::from_json(&actor_data);
        let inbox = actor.inbox.clone();
        let shared_inbox = actor
            .endpoints
            .get("sharedInbox")
            .and_then(|v| v.as_str())
            .unwrap_or_default()
            .to_string();

        let policy = self.resolve_follow_policy(&target_actor_id, actor_id);

        if policy == FollowPolicy::Reject {
            let reject_activity = json!({
                "@context": ap_context(),
                "id": format!("{}#reject-{}", self.actor_id, activity.id),
                "type": "Reject",
                "actor": self.actor_id,
                "object": raw,
            });
            let _ = self.deliver_to_inbox(&inbox, &reject_activity);
            return Ok(Some(reject_activity));
        }

        if policy == FollowPolicy::Manual {
            let request = FollowRequest {
                actor_id: actor_id.clone(),
                target_actor_id: target_actor_id.clone(),
                inbox: inbox.clone(),
                shared_inbox: shared_inbox.clone(),
                actor_data: actor_data.as_object().cloned().unwrap_or_default(),
                activity: raw.as_object().cloned().unwrap_or_default(),
                requested_at: Some(Utc::now()),
            };
            match self.storage.store_follow_request(&request) {
                Err(ActivityPubError::Unsupported(_)) => {
                    log::warn!(
                        "Storage does not support follow requests; auto-accepting Follow from {actor_id}"
                    );
                }
                Err(e) => return Err(e),
                Ok(()) => {
                    log::info!("Follow from {actor_id} to {target_actor_id} is pending approval");
                    return Ok(None);
                }
            }
        }

        let follower = Follower {
            actor_id: actor_id.clone(),
            inbox: inbox.clone(),
            shared_inbox,
            followed_at: Some(Utc::now()),
            actor_data: actor_data.as_object().cloned().unwrap_or_default(),
            target_actor_id,
        };
        self.storage.store_follower(&follower)?;
        self.invalidate_cached_documents(&[cache::followers_key()]);

        let accept_activity = json!({
            "@context": ap_context(),
            "id": format!("{}#accept-{}", self.actor_id, activity.id),
            "type": "Accept",
            "actor": self.actor_id,
            "object": raw,
        });
        let _ = self.deliver_to_inbox(&inbox, &accept_activity);
        Ok(Some(accept_activity))
    }

    /// Evaluate the configured `follow_policy` callback.
    fn resolve_follow_policy(
        &self,
        target_actor_id: &str,
        requester_actor_id: &str,
    ) -> FollowPolicy {
        let Some(cb) = &self.follow_policy else {
            return FollowPolicy::Accept;
        };
        match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            cb(target_actor_id, requester_actor_id)
        })) {
            Ok(Some(policy)) => policy,
            Ok(None) => FollowPolicy::Accept,
            Err(_) => {
                log::warn!(
                    "follow_policy callback failed for {requester_actor_id} -> {target_actor_id}; marking the request pending"
                );
                FollowPolicy::Manual
            }
        }
    }

    /// Evaluate the configured `quote_policy` callback. A callback that
    /// returns `None`, or no callback at all, defers to `auto_approve_quotes`.
    /// A callback that panics or returns an unknown value gets no answer.
    fn resolve_quote_verdict(
        &self,
        quoted_uri: &str,
        quoting_uri: &str,
        requester_actor_id: &str,
    ) -> QuoteVerdict {
        let default = if self.auto_approve_quotes {
            QuoteVerdict::Approve
        } else {
            QuoteVerdict::Drop
        };
        let Some(cb) = &self.quote_policy else {
            return default;
        };
        match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            cb(quoted_uri, quoting_uri, requester_actor_id)
        })) {
            Ok(None) => default,
            Ok(Some(QuotePolicyDecision::Approve)) => QuoteVerdict::Approve,
            Ok(Some(QuotePolicyDecision::Reject)) => QuoteVerdict::Reject,
            Err(_) => {
                log::warn!(
                    "quote_policy callback failed for {requester_actor_id} on {quoted_uri}; no answer sent"
                );
                QuoteVerdict::Drop
            }
        }
    }

    fn handle_undo(&self, activity: &Activity, _: &Value) -> Result<Option<Value>> {
        let Some(inner) = activity.object.as_object() else {
            return Ok(None);
        };
        let inner_type = inner.get("type").and_then(|v| v.as_str()).unwrap_or("");

        if inner_type == "Follow" {
            let actor_id = &activity.actor;
            log::info!("Processing Undo Follow from {actor_id}");

            let target_actor_id = match inner.get("object") {
                Some(Value::Object(m)) => m
                    .get("id")
                    .and_then(|v| v.as_str())
                    .unwrap_or_default()
                    .to_string(),
                Some(Value::String(s)) => s.clone(),
                _ => String::new(),
            };
            let target_actor_id = if target_actor_id.is_empty() {
                self.actor_id.clone()
            } else {
                target_actor_id
            };

            self.storage.remove_follower(actor_id, &target_actor_id)?;
            self.invalidate_cached_documents(&[cache::followers_key()]);
            // A withdrawn request may still be awaiting approval.
            let _ = self
                .storage
                .remove_follow_request(actor_id, &target_actor_id);
        } else if matches!(inner_type, "Like" | "Dislike" | "Announce") {
            self.handle_undo_interaction(activity, inner)?;
        } else {
            log::info!("Ignoring Undo of type: {inner_type}");
        }
        Ok(None)
    }

    /// Handle Undo of a Like, Dislike or Announce.
    fn handle_undo_interaction(
        &self,
        activity: &Activity,
        inner: &serde_json::Map<String, Value>,
    ) -> Result<()> {
        let actor_id = &activity.actor;
        let inner_type = inner.get("type").and_then(|v| v.as_str()).unwrap_or("");
        let interaction_type = match inner_type {
            "Like" => InteractionType::Like,
            "Dislike" => InteractionType::Dislike,
            "Announce" => InteractionType::Boost,
            _ => return Ok(()),
        };
        let target = match inner.get("object") {
            Some(Value::String(s)) => s.clone(),
            Some(Value::Object(m)) => m
                .get("id")
                .and_then(|v| v.as_str())
                .unwrap_or_default()
                .to_string(),
            _ => String::new(),
        };
        if !target.is_empty() {
            self.storage
                .delete_interaction(actor_id, &target, interaction_type)?;
            log::info!("Removed {inner_type} from {actor_id} on {target}");
        }
        Ok(())
    }

    /// Check if a Create activity is a direct mention of our actor.
    fn is_mention_of_actor(&self, activity: &Activity, obj_data: &Value) -> bool {
        if activity
            .to
            .iter()
            .chain(activity.cc.iter())
            .any(|r| r == &self.actor_id)
        {
            return true;
        }
        if let Some(Value::Array(tags)) = obj_data.get("tag") {
            for tag in tags {
                if tag.get("type").and_then(|v| v.as_str()) == Some("Mention")
                    && tag.get("href").and_then(|v| v.as_str()) == Some(&self.actor_id)
                {
                    return true;
                }
            }
        }
        false
    }

    fn author_fields(&self, actor_id: &str) -> (Option<Value>, String, String, String) {
        let actor_data = self.fetch_actor(actor_id);
        let mut name = String::new();
        let mut url = String::new();
        let mut photo = String::new();
        if let Some(data) = &actor_data {
            name = data
                .get("name")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .or_else(|| data.get("preferredUsername").and_then(|v| v.as_str()))
                .unwrap_or_default()
                .to_string();
            url = data
                .get("url")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .or_else(|| data.get("id").and_then(|v| v.as_str()))
                .unwrap_or_default()
                .to_string();
            match data.get("icon") {
                Some(Value::Object(m)) => {
                    photo = m
                        .get("url")
                        .and_then(|v| v.as_str())
                        .unwrap_or_default()
                        .to_string()
                }
                Some(Value::String(s)) => photo = s.clone(),
                _ => {}
            }
        }
        (actor_data, name, url, photo)
    }

    #[allow(clippy::too_many_arguments)]
    fn make_interaction(
        &self,
        activity: &Activity,
        obj: &Object,
        obj_data: &Value,
        interaction_type: InteractionType,
        effective_target: &str,
        actor_name: &str,
        actor_url_f: &str,
        actor_photo: &str,
    ) -> Interaction {
        let mut metadata = serde_json::Map::new();
        metadata.insert("raw_object".to_string(), obj_data.clone());
        Interaction {
            source_actor_id: activity.actor.clone(),
            target_resource: effective_target.to_string(),
            interaction_type,
            activity_id: activity.id.clone(),
            object_id: obj.id.clone(),
            content: obj.content.clone(),
            author_name: actor_name.to_string(),
            author_url: actor_url_f.to_string(),
            author_photo: actor_photo.to_string(),
            published: obj.published.or(Some(Utc::now())),
            status: InteractionStatus::Confirmed,
            metadata,
            mentioned_actors: mentioned_actors(obj_data),
            created_at: Some(Utc::now()),
            updated_at: Some(Utc::now()),
        }
    }

    fn handle_create(&self, activity: &Activity, _: &Value) -> Result<Option<Value>> {
        if !activity.object.is_object() {
            return Ok(None);
        }
        let obj_data_v = activity.object.clone();

        if self.strict_attribution {
            if let Err(e) = validate_attribution(&activity.actor, &obj_data_v) {
                log::warn!("Dropping Create from {}: {e}", activity.actor);
                return Ok(None);
            }
        }

        let obj = Object::from_json(&obj_data_v);
        let quote_target = extract_quote_target(&obj_data_v);
        let target = obj.in_reply_to.clone();

        // Determine interaction type: quote > reply > mention
        let (interaction_type, effective_target) = if let Some(qt) = quote_target {
            (InteractionType::Quote, qt)
        } else if let Some(t) = &target {
            (InteractionType::Reply, t.clone())
        } else if self.is_mention_of_actor(activity, &obj_data_v) {
            // Direct mention to the actor (guestbook entry): keyed to
            // the local actor, not the remote object's own URL.
            (InteractionType::Mention, self.actor_id.clone())
        } else {
            log::debug!(
                "Ignoring Create from {} — not a reply, quote or mention",
                activity.actor
            );
            return Ok(None);
        };

        let (_, author_name, author_url, author_photo) = self.author_fields(&activity.actor);

        let interaction = self.make_interaction(
            activity,
            &obj,
            &obj_data_v,
            interaction_type,
            &effective_target,
            &author_name,
            &author_url,
            &author_photo,
        );

        if let Some(cb) = &self.on_interaction_received {
            cb(&interaction);
        }

        let mentions_local_actor = interaction.mentioned_actors.contains(&self.actor_id);
        if !is_public(&obj_data_v) {
            log::debug!(
                "Skipped storing {} from {} on {effective_target} (not publicly addressed)",
                interaction_type.as_str(),
                activity.actor
            );
        } else if self.should_store_interaction(&effective_target, mentions_local_actor) {
            self.storage.store_interaction(&interaction)?;
            log::info!(
                "Stored {} from {} on {effective_target}",
                interaction_type.as_str(),
                activity.actor
            );
        }

        Ok(None)
    }

    fn handle_like(&self, activity: &Activity) -> Result<Option<Value>> {
        self.record_vote(activity, InteractionType::Like)
    }

    /// Handle an incoming `Dislike` — mirrors [`handle_like`](Self::handle_like).
    fn handle_dislike(&self, activity: &Activity) -> Result<Option<Value>> {
        self.record_vote(activity, InteractionType::Dislike)
    }

    /// Store a vote interaction (like/dislike) for `activity`.
    fn record_vote(
        &self,
        activity: &Activity,
        interaction_type: InteractionType,
    ) -> Result<Option<Value>> {
        let target = match &activity.object {
            Value::String(s) => s.clone(),
            Value::Object(m) => m
                .get("id")
                .and_then(|v| v.as_str())
                .unwrap_or_default()
                .to_string(),
            _ => String::new(),
        };
        if target.is_empty() {
            return Ok(None);
        }

        let (_, author_name, author_url, author_photo) = self.author_fields(&activity.actor);
        let interaction = Interaction {
            source_actor_id: activity.actor.clone(),
            target_resource: target.clone(),
            interaction_type,
            activity_id: activity.id.clone(),
            author_name,
            author_url,
            author_photo,
            published: activity.published.or(Some(Utc::now())),
            status: InteractionStatus::Confirmed,
            created_at: Some(Utc::now()),
            updated_at: Some(Utc::now()),
            ..Default::default()
        };

        if let Some(cb) = &self.on_interaction_received {
            cb(&interaction);
        }

        if self.should_store_interaction(&target, false) {
            self.storage.store_interaction(&interaction)?;
            log::info!(
                "Stored {} from {} on {target}",
                interaction_type.as_str(),
                activity.actor
            );
        }
        Ok(None)
    }

    fn handle_announce(&self, activity: &Activity) -> Result<Option<Value>> {
        let target = match &activity.object {
            Value::String(s) => s.clone(),
            Value::Object(m) => {
                // JSON-LD allows `type` to be a list; a non-string type
                // is treated as unknown (bare-object path), mirroring
                // the Python SDK. Trim so padded values match
                // case-insensitively.
                let inner_type = m.get("type").and_then(|v| v.as_str()).unwrap_or("").trim();
                if inner_type.eq_ignore_ascii_case("create") {
                    // FEP-1b12 `Announce{Create{object}}` — the boost
                    // targets the inner object, not the wrapping Create.
                    match m.get("object") {
                        Some(Value::String(s)) => s.clone(),
                        Some(Value::Object(o)) => o
                            .get("id")
                            .and_then(|v| v.as_str())
                            .unwrap_or_default()
                            .to_string(),
                        _ => String::new(),
                    }
                } else if is_activity_type(inner_type)
                    || (!inner_type.is_empty()
                        && m.contains_key("actor")
                        && m.contains_key("object"))
                {
                    // Any other nested activity (`Update`, `Delete`,
                    // `Like`, …): it is unsigned by its claimed actor, so
                    // Pubby never dispatches or records it — authority
                    // checks belong to the host.  Unknown types carrying
                    // both `actor` and `object` have the shape of an
                    // activity rather than a bare object, so they are
                    // dropped too.
                    log::debug!(
                        "Ignoring Announce of nested {inner_type} activity from {}",
                        activity.actor
                    );
                    return Ok(None);
                } else {
                    // Bare embedded object — target it directly.  Object
                    // types the SDK does not enumerate (`Question`,
                    // `Document`, `Person`, …) land here too.
                    m.get("id")
                        .and_then(|v| v.as_str())
                        .unwrap_or_default()
                        .to_string()
                }
            }
            _ => String::new(),
        };
        if target.is_empty() {
            return Ok(None);
        }

        let (_, author_name, author_url, author_photo) = self.author_fields(&activity.actor);
        let interaction = Interaction {
            source_actor_id: activity.actor.clone(),
            target_resource: target.clone(),
            interaction_type: InteractionType::Boost,
            activity_id: activity.id.clone(),
            author_name,
            author_url,
            author_photo,
            published: activity.published.or(Some(Utc::now())),
            status: InteractionStatus::Confirmed,
            created_at: Some(Utc::now()),
            updated_at: Some(Utc::now()),
            ..Default::default()
        };

        if let Some(cb) = &self.on_interaction_received {
            cb(&interaction);
        }

        if self.should_store_interaction(&target, false) {
            self.storage.store_interaction(&interaction)?;
            log::info!("Stored boost from {} on {target}", activity.actor);
        }
        Ok(None)
    }

    fn handle_delete(&self, activity: &Activity) -> Result<Option<Value>> {
        let target = match &activity.object {
            Value::Object(m) => m
                .get("id")
                .and_then(|v| v.as_str())
                .unwrap_or_default()
                .to_string(),
            Value::String(s) => s.clone(),
            _ => return Ok(None),
        };

        if let Some(cb) = &self.on_quote_revoked {
            if !target.is_empty() && target != activity.actor && same_host(&target, &activity.actor)
            {
                let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    cb(&target, &activity.actor)
                }));
            }
        }

        if target == activity.actor {
            // The remote actor deleted its own actor document — it can no
            // longer follow this local actor, so drop the follow record.
            self.storage
                .remove_follower(&activity.actor, &self.actor_id)?;
            self.invalidate_cached_documents(&[cache::followers_key()]);
            log::info!(
                "Removed follower {} for actor {} (actor deleted)",
                activity.actor,
                self.actor_id
            );
        }

        let found = self
            .storage
            .delete_interaction_by_object_id(&activity.actor, &target)?;

        if !found {
            for itype in InteractionType::variants() {
                self.storage
                    .delete_interaction(&activity.actor, &target, *itype)?;
            }
        }

        log::info!("Processed Delete from {} for {target}", activity.actor);
        Ok(None)
    }

    fn handle_update(&self, activity: &Activity) -> Result<Option<Value>> {
        if !activity.object.is_object() {
            return Ok(None);
        }
        let obj_data_v = activity.object.clone();

        if self.strict_attribution {
            if let Err(e) = validate_attribution(&activity.actor, &obj_data_v) {
                log::warn!("Dropping Update from {}: {e}", activity.actor);
                return Ok(None);
            }
        }

        let obj = Object::from_json(&obj_data_v);
        let Some(target) = obj.in_reply_to.clone() else {
            return Ok(None);
        };

        let (_, author_name, author_url, author_photo) = self.author_fields(&activity.actor);
        let mut metadata = serde_json::Map::new();
        metadata.insert("raw_object".to_string(), obj_data_v);

        let interaction = Interaction {
            source_actor_id: activity.actor.clone(),
            target_resource: target.clone(),
            interaction_type: InteractionType::Reply,
            activity_id: activity.id.clone(),
            object_id: obj.id.clone(),
            content: obj.content.clone(),
            author_name,
            author_url,
            author_photo,
            published: obj.published.or(Some(Utc::now())),
            status: InteractionStatus::Confirmed,
            metadata,
            created_at: Some(Utc::now()),
            updated_at: Some(Utc::now()),
            ..Default::default()
        };

        self.storage.store_interaction(&interaction)?;
        log::info!("Updated reply from {} on {target}", activity.actor);
        Ok(None)
    }

    /// Handle an incoming `QuoteRequest` activity (FEP-044f).
    fn handle_quote_request(&self, activity: &Activity, raw: &Value) -> Result<Option<Value>> {
        let quoted_uri = object_id(Some(&activity.object));
        let quoting_uri = object_id(raw.get("instrument"));

        if quoted_uri.is_empty() || quoting_uri.is_empty() {
            log::info!("QuoteRequest missing object or instrument — ignoring");
            return Ok(None);
        }

        // Only requests quoting a *local* object are approved: the
        // authorization is attributed to this actor, which is only valid
        // when this actor authored the quoted post. Same-host objects
        // count as local even when their path prefix differs from the
        // actor's (mirrors Python's ``_is_local_follow_target``).
        if !self.is_local_follow_target(&quoted_uri) {
            log::info!("QuoteRequest for non-local object {quoted_uri} — ignoring");
            return Ok(None);
        }

        // Dereferencing happens only after the host check: a foreign
        // instrument could never be accepted, so it is never fetched.
        let instrument = match raw.get("instrument") {
            Some(Value::String(s)) => {
                if !same_host(s, &activity.actor) {
                    log::warn!(
                        "QuoteRequest {} from {}: quoting post {quoting_uri} is not on the requester's host; ignoring",
                        activity.id,
                        activity.actor
                    );
                    return Ok(None);
                }
                self.fetch_object(s)
            }
            Some(v @ Value::Object(_)) => Some(v.clone()),
            _ => None,
        };
        if !is_valid_quoting_instrument(
            instrument.as_ref(),
            &activity.actor,
            &quoting_uri,
            &quoted_uri,
        ) {
            log::warn!(
                "QuoteRequest {} from {}: quoting post {quoting_uri} does not quote {quoted_uri} as its author; ignoring",
                activity.id,
                activity.actor
            );
            return Ok(None);
        }

        let auth_id = quote_authorization_id(&self.actor_id, &quoting_uri, &quoted_uri);
        if self.storage.is_quote_revoked(&auth_id)? {
            log::info!(
                "QuoteRequest {} from {}: quote of {quoted_uri} was revoked; rejecting",
                activity.id,
                activity.actor
            );
            return self.reject_quote_request(activity, raw);
        }

        match self.resolve_quote_verdict(&quoted_uri, &quoting_uri, &activity.actor) {
            QuoteVerdict::Reject => {
                return self.reject_quote_request(activity, raw);
            }
            QuoteVerdict::Approve => {}
            QuoteVerdict::Drop => {
                log::info!("QuoteRequest from {} not answered", activity.actor);
                return Ok(None);
            }
        }

        let Some(actor_data) = self.fetch_actor(&activity.actor) else {
            log::warn!("Cannot fetch actor for QuoteRequest: {}", activity.actor);
            return Ok(None);
        };

        let actor = Actor::from_json(&actor_data);
        let inbox_url = actor.inbox;
        if inbox_url.is_empty() {
            log::warn!("Cannot send Accept: no inbox for {}", activity.actor);
            return Ok(None);
        }

        let authorization = build_quote_authorization(
            &self.actor_id,
            &quoting_uri,
            &quoted_uri,
            Some(&auth_id),
            None,
            None,
            None,
        );

        self.storage
            .store_quote_authorization(&auth_id, &authorization)?;

        // The author may have revoked the quote while this request was in
        // flight (policy callback, actor fetch): a redelivered request
        // must not resurrect it. The file adapter refuses to overwrite
        // the tombstone; SQL backends keep the stamp hidden behind the
        // marker — either way the re-check catches it.
        if self.storage.is_quote_revoked(&auth_id)? {
            log::info!(
                "QuoteRequest {}: quote of {quoted_uri} was revoked while the request was in flight; rejecting",
                activity.id
            );
            return self.reject_quote_request(activity, raw);
        }

        let accept_activity = json!({
            "@context": FEP_044F_CONTEXT.clone(),
            "type": "Accept",
            "id": format!("{}/activities/{}", self.actor_id, uuid::Uuid::new_v4()),
            "actor": self.actor_id,
            "to": activity.actor,
            "object": raw,
            "result": auth_id,
        });

        log::info!(
            "Accepting QuoteRequest {} with authorization {auth_id} → {inbox_url}",
            activity.id
        );
        let _ = self.deliver_to_inbox(&inbox_url, &accept_activity);
        Ok(Some(accept_activity))
    }

    /// Build and deliver a `Reject` answering a `QuoteRequest`.
    fn reject_quote_request(&self, activity: &Activity, raw: &Value) -> Result<Option<Value>> {
        let Some(actor_data) = self.fetch_actor(&activity.actor) else {
            log::warn!(
                "Cannot fetch actor to reject QuoteRequest: {}",
                activity.actor
            );
            return Ok(None);
        };
        let inbox = Actor::from_json(&actor_data).inbox;
        if inbox.is_empty() {
            log::warn!("Cannot send Reject: no inbox for {}", activity.actor);
            return Ok(None);
        }
        let reject_activity = build_quote_reject_activity(&self.actor_id, raw, None);
        log::info!(
            "Rejecting QuoteRequest {} from {} → {inbox}",
            activity.id,
            activity.actor
        );
        let _ = self.deliver_to_inbox(&inbox, &reject_activity);
        Ok(Some(reject_activity))
    }

    /// Deliver an activity to a remote inbox.
    pub fn deliver_to_inbox(&self, inbox_url: &str, activity: &Value) -> bool {
        let body = match serde_json::to_vec(activity) {
            Ok(b) => b,
            Err(_) => return false,
        };
        let opts = SignOptions {
            headers: [(
                "Content-Type".to_string(),
                "application/activity+json".to_string(),
            )]
            .into_iter()
            .collect(),
            signed_headers: None,
        };
        let result = (|| -> Result<bool> {
            let mut headers = sign_outgoing(
                self.signature_scheme,
                &self.private_key,
                &self.key_id,
                self.ed25519.as_ref(),
                "POST",
                inbox_url,
                Some(&body),
                &opts,
            )?;
            headers.insert("Content-Type".into(), "application/activity+json".into());
            headers.insert("User-Agent".into(), self.user_agent.clone());
            let resp = self.http_client.post(inbox_url, &headers, &body)?;
            if !resp.is_success() {
                log::warn!("Delivery to {inbox_url} returned status {}", resp.status);
                return Ok(false);
            }
            Ok(true)
        })();
        match result {
            Ok(b) => b,
            Err(e) => {
                log::warn!("Failed to deliver to {inbox_url}: {e}");
                false
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::crypto::keys::{export_public_key_pem, generate_rsa_keypair};
    use crate::storage::file::FileActivityPubStorage;
    use serde_json::json;

    const ACTOR: &str = "https://remote.example/ap/actor";
    const KEY_ID: &str = "https://remote.example/ap/actor#main-key";
    const INBOX: &str = "https://yonder.example/ap/inbox";
    const BODY: &[u8] = br#"{"type":"Follow"}"#;

    #[test]
    fn verifies_both_signature_schemes_on_the_inbox() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let (remote_key, remote_public) = generate_rsa_keypair(1024).unwrap();
        let actor = json!({
            "id": ACTOR,
            "publicKey": {"id": KEY_ID, "publicKeyPem": export_public_key_pem(&remote_public).unwrap()},
        });
        storage.cache_remote_actor(ACTOR, &actor, None).unwrap();
        let (local_key, _) = generate_rsa_keypair(1024).unwrap();
        let inbox = InboxProcessor::with_options(InboxOptions::new(
            storage.clone(),
            "https://yonder.example/ap/actor",
            local_key,
            "https://yonder.example/ap/actor#main-key",
        ));

        for scheme in [SignatureScheme::DraftCavage, SignatureScheme::Rfc9421] {
            let mut headers = sign_outgoing(
                scheme,
                &remote_key,
                KEY_ID,
                None,
                "POST",
                INBOX,
                Some(BODY),
                &SignOptions::default(),
            )
            .unwrap();
            headers.insert("Host".into(), "yonder.example".into());

            let verified = inbox
                .verify_signature("POST", "/ap/inbox", &headers, Some(BODY), Some(ACTOR))
                .unwrap();
            assert_eq!(verified, ACTOR, "{scheme:?}");
            assert!(
                inbox
                    .verify_signature("POST", "/ap/inbox", &headers, Some(b"{}"), Some(ACTOR))
                    .is_err(),
                "{scheme:?} accepted a tampered body"
            );
        }
    }
    #[test]
    fn verifies_rfc9421_ed25519_actor_on_the_inbox() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let remote_key = ed25519_dalek::SigningKey::from_bytes(&[9u8; 32]);
        let remote_pem = {
            use ed25519_dalek::pkcs8::EncodePublicKey;
            remote_key
                .verifying_key()
                .to_public_key_pem(rsa::pkcs8::LineEnding::LF)
                .unwrap()
        };
        let actor = json!({
            "id": ACTOR,
            "publicKey": {"id": KEY_ID, "publicKeyPem": remote_pem},
        });
        storage.cache_remote_actor(ACTOR, &actor, None).unwrap();
        let (local_key, _) = generate_rsa_keypair(1024).unwrap();
        let inbox = InboxProcessor::with_options(InboxOptions::new(
            storage.clone(),
            "https://yonder.example/ap/actor",
            local_key,
            "https://yonder.example/ap/actor#main-key",
        ));

        let mut headers = crate::crypto::rfc9421::sign_request_ed25519(
            &remote_key,
            KEY_ID,
            "POST",
            INBOX,
            Some(BODY),
            &SignOptions::default(),
        )
        .unwrap();
        headers.insert("Host".into(), "yonder.example".into());

        let verified = inbox
            .verify_signature("POST", "/ap/inbox", &headers, Some(BODY), Some(ACTOR))
            .unwrap();
        assert_eq!(verified, ACTOR);
        assert!(inbox
            .verify_signature("POST", "/ap/inbox", &headers, Some(b"{}"), Some(ACTOR))
            .is_err());
    }
    #[test]
    fn verifies_ed25519_key_listed_in_additional_public_keys() {
        // Misskey-style actor: RSA key under `publicKey`, Ed25519 key only
        // under `additionalPublicKeys`.
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let remote_rsa = generate_rsa_keypair(1024).unwrap().0;
        let remote_ed = ed25519_dalek::SigningKey::from_bytes(&[9u8; 32]);
        let actor = json!({
            "id": ACTOR,
            "publicKey": {
                "id": KEY_ID,
                "publicKeyPem": export_public_key_pem(&rsa::RsaPublicKey::from(&remote_rsa)).unwrap(),
            },
            "additionalPublicKeys": [{
                "id": format!("{ACTOR}#ed25519-key"),
                "type": "Key",
                "owner": ACTOR,
                "publicKeyPem": crate::crypto::export_ed25519_public_key_pem(&remote_ed.verifying_key()).unwrap(),
            }],
        });
        storage.cache_remote_actor(ACTOR, &actor, None).unwrap();
        let (local_key, _) = generate_rsa_keypair(1024).unwrap();
        let inbox = InboxProcessor::with_options(InboxOptions::new(
            storage.clone(),
            "https://yonder.example/ap/actor",
            local_key,
            "https://yonder.example/ap/actor#main-key",
        ));
        let ed_key_id = format!("{ACTOR}#ed25519-key");
        let mut headers = crate::crypto::rfc9421::sign_request_ed25519(
            &remote_ed,
            &ed_key_id,
            "POST",
            INBOX,
            Some(BODY),
            &SignOptions::default(),
        )
        .unwrap();
        headers.insert("Host".into(), "yonder.example".into());
        assert_eq!(
            inbox
                .verify_signature("POST", "/ap/inbox", &headers, Some(BODY), Some(ACTOR))
                .unwrap(),
            ACTOR
        );
    }
    #[test]
    fn verifies_key_id_pointing_at_key_document() {
        // tags.pub style: `keyId` is the CryptographicKey document URL
        // itself (no `#fragment`), so the fetched "actor" is the key doc.
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let (remote_key, remote_public) = generate_rsa_keypair(1024).unwrap();
        let pem = export_public_key_pem(&remote_public).unwrap();
        let key_doc_url = "https://remote.example/ap/actor/publickey";
        storage
            .cache_remote_actor(
                key_doc_url,
                &json!({
                    "id": key_doc_url,
                    "type": "CryptographicKey",
                    "owner": ACTOR,
                    "publicKeyPem": pem,
                }),
                None,
            )
            .unwrap();
        storage
            .cache_remote_actor(
                ACTOR,
                &json!({
                    "id": ACTOR,
                    "publicKey": {"id": key_doc_url, "publicKeyPem": pem},
                }),
                None,
            )
            .unwrap();
        let (local_key, _) = generate_rsa_keypair(1024).unwrap();
        let inbox = InboxProcessor::with_options(InboxOptions::new(
            storage.clone(),
            "https://yonder.example/ap/actor",
            local_key,
            "https://yonder.example/ap/actor#main-key",
        ));

        for scheme in [SignatureScheme::DraftCavage, SignatureScheme::Rfc9421] {
            let mut headers = sign_outgoing(
                scheme,
                &remote_key,
                key_doc_url,
                None,
                "POST",
                INBOX,
                Some(BODY),
                &SignOptions::default(),
            )
            .unwrap();
            headers.insert("Host".into(), "yonder.example".into());

            inbox
                .verify_signature("POST", "/ap/inbox", &headers, Some(BODY), Some(ACTOR))
                .unwrap_or_else(|e| panic!("{scheme:?} rejected key-document keyId: {e}"));
            assert!(
                inbox
                    .verify_signature("POST", "/ap/inbox", &headers, Some(b"{}"), Some(ACTOR))
                    .is_err(),
                "{scheme:?} accepted a tampered body"
            );
        }
    }

    // ---------- QuoteRequest policy tests ----------

    const LOCAL_ACTOR: &str = "https://yonder.example/ap/actor";
    const QUOTED: &str = "https://yonder.example/ap/objects/1";
    const QUOTING: &str = "https://remote.example/ap/objects/9";

    /// A processor whose requester actor is cached with a loopback
    /// inbox: delivery fails fast (private targets are blocked by
    /// default) without touching the network.
    fn quote_processor(
        storage: Arc<dyn ActivityPubStorage>,
        auto_approve: bool,
        policy: Option<QuotePolicyFn>,
    ) -> InboxProcessor {
        storage
            .cache_remote_actor(
                ACTOR,
                &json!({
                    "id": ACTOR,
                    "inbox": "http://127.0.0.1:9/inbox",
                }),
                None,
            )
            .unwrap();
        let (local_key, _) = generate_rsa_keypair(1024).unwrap();
        let mut opts = InboxOptions::new(
            storage,
            LOCAL_ACTOR,
            local_key,
            format!("{LOCAL_ACTOR}#main-key"),
        );
        opts.auto_approve_quotes = auto_approve;
        opts.quote_policy = policy;
        InboxProcessor::with_options(opts)
    }

    fn quote_request() -> (Activity, Value) {
        quote_request_with(json!({
            "id": "https://remote.example/ap/objects/9",
            "type": "Note",
            "attributedTo": ACTOR,
            "quote": QUOTED,
        }))
    }

    fn quote_request_with(instrument: Value) -> (Activity, Value) {
        let raw = json!({
            "id": "https://remote.example/ap/activities/qr-1",
            "type": "QuoteRequest",
            "actor": ACTOR,
            "object": QUOTED,
            "instrument": instrument,
        });
        let activity = Activity {
            id: raw["id"].as_str().unwrap().to_string(),
            activity_type: "QuoteRequest".to_string(),
            actor: ACTOR.to_string(),
            object: json!(QUOTED),
            ..Default::default()
        };
        (activity, raw)
    }

    fn stored_authorization_count(dir: &std::path::Path) -> usize {
        std::fs::read_dir(dir.join("quote_authorizations"))
            .map(|entries| entries.count())
            .unwrap_or(0)
    }

    #[test]
    fn quote_policy_reject_returns_a_reject_activity_and_stores_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let policy: QuotePolicyFn = Arc::new(|quoted: &str, quoting: &str, requester: &str| {
            assert_eq!(quoted, QUOTED);
            assert_eq!(quoting, QUOTING);
            assert_eq!(requester, ACTOR);
            Some(QuotePolicyDecision::Reject)
        });
        let inbox = quote_processor(storage, true, Some(policy));
        let (activity, raw) = quote_request();

        let reject = inbox
            .handle_quote_request(&activity, &raw)
            .unwrap()
            .unwrap();
        assert_eq!(reject["type"], "Reject");
        assert_eq!(reject["actor"], LOCAL_ACTOR);
        assert_eq!(reject["to"], json!([ACTOR]));
        assert_eq!(reject["object"], raw);
        assert_eq!(stored_authorization_count(dir.path()), 0);
    }

    #[test]
    fn quote_policy_approve_overrides_a_disabled_auto_approve() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let policy: QuotePolicyFn =
            Arc::new(|_: &str, _: &str, _: &str| Some(QuotePolicyDecision::Approve));
        let inbox = quote_processor(storage.clone(), false, Some(policy));
        let (activity, raw) = quote_request();

        let accept = inbox
            .handle_quote_request(&activity, &raw)
            .unwrap()
            .unwrap();
        assert_eq!(accept["type"], "Accept");
        assert_eq!(accept["object"], raw);
        let auth_id = accept["result"].as_str().unwrap();
        assert!(storage.get_quote_authorization(auth_id).unwrap().is_some());
    }

    #[test]
    fn quote_policy_none_falls_back_to_the_auto_approve_default() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let policy: QuotePolicyFn = Arc::new(|_: &str, _: &str, _: &str| None);
        let (activity, raw) = quote_request();

        // Default on: the request is accepted as before.
        let inbox = quote_processor(storage.clone(), true, Some(policy));
        assert_eq!(
            inbox
                .handle_quote_request(&activity, &raw)
                .unwrap()
                .unwrap()["type"],
            "Accept"
        );

        // Default off: the request is ignored, as before.
        let inbox = quote_processor(
            storage,
            false,
            Some(Arc::new(|_: &str, _: &str, _: &str| None)),
        );
        assert!(inbox
            .handle_quote_request(&activity, &raw)
            .unwrap()
            .is_none());
    }

    #[test]
    fn quote_policy_unset_keeps_the_auto_approve_back_compat() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let (activity, raw) = quote_request();

        let inbox = quote_processor(storage.clone(), true, None);
        let accept = inbox
            .handle_quote_request(&activity, &raw)
            .unwrap()
            .unwrap();
        assert_eq!(accept["type"], "Accept");
        let auth_id = accept["result"].as_str().unwrap();
        assert!(storage.get_quote_authorization(auth_id).unwrap().is_some());

        let inbox = quote_processor(storage, false, None);
        assert!(inbox
            .handle_quote_request(&activity, &raw)
            .unwrap()
            .is_none());
    }

    #[test]
    fn quote_policy_panic_sends_no_answer_even_with_auto_approve() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let policy: QuotePolicyFn = Arc::new(|_: &str, _: &str, _: &str| panic!("boom"));
        let inbox = quote_processor(storage, true, Some(policy));
        let (activity, raw) = quote_request();

        assert!(inbox
            .handle_quote_request(&activity, &raw)
            .unwrap()
            .is_none());
        assert_eq!(stored_authorization_count(dir.path()), 0);
    }

    #[test]
    fn instrument_attributed_to_someone_else_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let inbox = quote_processor(storage, true, None);
        let (activity, raw) = quote_request_with(json!({
            "id": "https://remote.example/ap/objects/9",
            "type": "Note",
            "attributedTo": "https://remote.example/ap/users/eve",
            "quote": QUOTED,
        }));

        assert!(inbox
            .handle_quote_request(&activity, &raw)
            .unwrap()
            .is_none());
        assert_eq!(stored_authorization_count(dir.path()), 0);
    }

    #[test]
    fn instrument_quoting_another_object_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let inbox = quote_processor(storage, true, None);
        let (activity, raw) = quote_request_with(json!({
            "id": "https://remote.example/ap/objects/9",
            "type": "Note",
            "attributedTo": ACTOR,
            "quote": "https://yonder.example/ap/objects/2",
        }));

        assert!(inbox
            .handle_quote_request(&activity, &raw)
            .unwrap()
            .is_none());
        assert_eq!(stored_authorization_count(dir.path()), 0);
    }

    #[test]
    fn instrument_on_another_host_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let inbox = quote_processor(storage, true, None);
        let (activity, raw) = quote_request_with(json!({
            "id": "https://elsewhere.example/ap/objects/9",
            "type": "Note",
            "attributedTo": ACTOR,
            "quote": QUOTED,
        }));

        assert!(inbox
            .handle_quote_request(&activity, &raw)
            .unwrap()
            .is_none());
        assert_eq!(stored_authorization_count(dir.path()), 0);
    }

    #[test]
    fn undereferenceable_bare_instrument_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let inbox = quote_processor(storage, true, None);
        let (activity, raw) = quote_request_with(json!("http://127.0.0.1:9/objects/9"));

        assert!(inbox
            .handle_quote_request(&activity, &raw)
            .unwrap()
            .is_none());
        assert_eq!(stored_authorization_count(dir.path()), 0);
    }

    #[test]
    fn quoted_author_rejection_fires_the_callback() {
        const REMOTE_AUTHOR: &str = "https://remote.example/ap/actor";
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let seen = Arc::new(std::sync::Mutex::new(Vec::<(String, String, String)>::new()));
        let sink = seen.clone();
        let inbox = callback_processor(storage, move |opts| {
            opts.on_quote_rejected =
                Some(Arc::new(move |quoted: &str, quoting: &str, by: &str| {
                    sink.lock()
                        .unwrap()
                        .push((quoted.into(), quoting.into(), by.into()));
                }));
        });
        let rejection = Activity {
            id: "https://remote.example/ap/activities/rej-1".into(),
            activity_type: "Reject".into(),
            actor: REMOTE_AUTHOR.into(),
            object: json!({
                "type": "QuoteRequest",
                "actor": LOCAL_ACTOR,
                "object": "https://remote.example/ap/objects/1",
                "instrument": format!("{LOCAL_ACTOR}/statuses/1"),
            }),
            ..Default::default()
        };

        inbox.handle_reject(&rejection).unwrap();

        assert_eq!(
            *seen.lock().unwrap(),
            vec![(
                "https://remote.example/ap/objects/1".to_string(),
                format!("{LOCAL_ACTOR}/statuses/1"),
                REMOTE_AUTHOR.to_string(),
            )]
        );
    }

    #[test]
    fn rejection_from_a_third_party_is_ignored() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let counter = calls.clone();
        let inbox = callback_processor(storage, move |opts| {
            opts.on_quote_rejected = Some(Arc::new(move |_: &str, _: &str, _: &str| {
                counter.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            }));
        });
        let rejection = Activity {
            id: "https://evil.example/ap/activities/rej-1".into(),
            activity_type: "Reject".into(),
            actor: "https://evil.example/ap/actor".into(),
            object: json!({
                "type": "QuoteRequest",
                "object": "https://remote.example/ap/objects/1",
                "instrument": format!("{LOCAL_ACTOR}/statuses/1"),
            }),
            ..Default::default()
        };

        inbox.handle_reject(&rejection).unwrap();

        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 0);
    }

    #[test]
    fn rejection_of_another_actors_request_is_ignored() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let counter = calls.clone();
        let inbox = callback_processor(storage, move |opts| {
            opts.on_quote_rejected = Some(Arc::new(move |_: &str, _: &str, _: &str| {
                counter.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            }));
        });
        let rejection = Activity {
            id: "https://remote.example/ap/activities/rej-2".into(),
            activity_type: "Reject".into(),
            actor: ACTOR.into(),
            object: json!({
                "type": "QuoteRequest",
                "actor": "https://third.example/ap/actor",
                "object": "https://remote.example/ap/objects/1",
                "instrument": "https://third.example/statuses/1",
            }),
            ..Default::default()
        };

        inbox.handle_reject(&rejection).unwrap();

        assert_eq!(
            calls.load(std::sync::atomic::Ordering::SeqCst),
            0,
            "a rejection of a request this actor never sent must not fire"
        );
    }

    #[test]
    fn rejection_without_an_instrument_is_ignored() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let counter = calls.clone();
        let inbox = callback_processor(storage, move |opts| {
            opts.on_quote_rejected = Some(Arc::new(move |_: &str, _: &str, _: &str| {
                counter.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            }));
        });
        let rejection = Activity {
            id: "https://remote.example/ap/activities/rej-3".into(),
            activity_type: "Reject".into(),
            actor: ACTOR.into(),
            object: json!({
                "type": "QuoteRequest",
                "actor": LOCAL_ACTOR,
                "object": "https://remote.example/ap/objects/1",
            }),
            ..Default::default()
        };

        inbox.handle_reject(&rejection).unwrap();

        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 0);
    }

    #[test]
    fn list_attributedto_instrument_is_accepted() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let inbox = quote_processor(storage.clone(), true, None);
        let (activity, raw) = quote_request_with(json!({
            "id": QUOTING,
            "type": "Note",
            "attributedTo": [{"id": ACTOR}],
            "quote": QUOTED,
        }));

        let accept = inbox
            .handle_quote_request(&activity, &raw)
            .unwrap()
            .expect("a list attributedTo naming the requester is valid");
        assert_eq!(accept["type"], "Accept");
        assert!(storage
            .get_quote_authorization(accept["result"].as_str().unwrap())
            .unwrap()
            .is_some());
    }

    #[test]
    fn delete_of_an_authorization_from_its_issuer_fires_the_callback() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let seen = Arc::new(std::sync::Mutex::new(Vec::<(String, String)>::new()));
        let sink = seen.clone();
        let inbox = callback_processor(storage, move |opts| {
            opts.on_quote_revoked = Some(Arc::new(move |id: &str, by: &str| {
                sink.lock().unwrap().push((id.into(), by.into()));
            }));
        });
        let auth = "https://remote.example/ap/actor/quote_authorizations/1";
        let delete = Activity {
            id: "https://remote.example/ap/activities/del-1".into(),
            activity_type: "Delete".into(),
            actor: ACTOR.into(),
            object: json!(auth),
            ..Default::default()
        };

        inbox.handle_delete(&delete).unwrap();

        assert_eq!(
            *seen.lock().unwrap(),
            vec![(auth.to_string(), ACTOR.to_string())]
        );
    }

    #[test]
    fn delete_naming_an_id_on_another_host_is_ignored() {
        let dir = tempfile::tempdir().unwrap();
        let storage: Arc<dyn ActivityPubStorage> =
            Arc::new(FileActivityPubStorage::new(dir.path(), true).unwrap());
        let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let counter = calls.clone();
        let inbox = callback_processor(storage, move |opts| {
            opts.on_quote_revoked = Some(Arc::new(move |_: &str, _: &str| {
                counter.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            }));
        });
        let delete = Activity {
            id: "https://remote.example/ap/activities/del-1".into(),
            activity_type: "Delete".into(),
            actor: ACTOR.into(),
            object: json!(format!("{LOCAL_ACTOR}/quote_authorizations/1")),
            ..Default::default()
        };

        inbox.handle_delete(&delete).unwrap();

        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 0);
    }

    fn callback_processor(
        storage: Arc<dyn ActivityPubStorage>,
        configure: impl FnOnce(&mut InboxOptions),
    ) -> InboxProcessor {
        let (local_key, _) = generate_rsa_keypair(1024).unwrap();
        let mut opts = InboxOptions::new(
            storage,
            LOCAL_ACTOR,
            local_key,
            format!("{LOCAL_ACTOR}#main-key"),
        );
        configure(&mut opts);
        InboxProcessor::with_options(opts)
    }
}
