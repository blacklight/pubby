"""
Inbox processing — dispatch incoming activities by type.
"""

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Collection, Dict, List, Optional, Union
from urllib.parse import urlparse

import requests

from .._http import ACTIVITYPUB_ACCEPT, is_safe_outbound_url

from .._model import (
    Activity,
    ActivityDisposition,
    ActivityType,
    Actor,
    Follower,
    FollowPolicy,
    FollowRequest,
    Interaction,
    InteractionStatus,
    InteractionType,
    Object,
    AP_CONTEXT,
)
from .._exceptions import (
    ActivityPubError,
    AttributionMismatch,
    SignatureVerificationError,
)
from .. import cache as _cache
from ..attribution import _attribution_matches, validate as _validate_attribution
from ..audience import is_public, mentioned_actors
from ..crypto import (
    SignatureScheme,
    parse_signatures_rfc9421,
    sign_request,
    sign_request_rfc9421,
    signing_identity,
    verify_embedded_proof,
    verify_request,
    verify_request_rfc9421,
)
from ..crypto._keys import load_any_public_key, load_public_key
from ..crypto._signatures import Ed25519Identity
from ..moderation import extract_domain, is_domain_blocked
from ..quotes import FEP_044F_CONTEXT, extract_quote_target
from ..storage import ActivityPubStorage
from ._client import get_default_user_agent
from ._outbox import (
    build_quote_authorization,
    build_quote_reject_activity,
    quote_authorization_id,
)

if TYPE_CHECKING:
    from ..cache import DocumentCache

logger = logging.getLogger(__name__)

# Activity types that may not legitimately be embedded in an
# ``Announce``.  A nested activity is unsigned by its claimed actor, so
# it is never dispatched or recorded — only ``Create`` is meaningful
# (FEP-1b12), and only as a wrapper whose inner object is the boost
# target.  This is the full ActivityStreams activity vocabulary, which
# is broader than the SDK's own ``ActivityType`` enum (it adds ``Add``,
# ``Remove``, ``Block``, ``Flag``, …).  ``Question`` is deliberately
# excluded: Mastodon uses it as the type of poll *objects*, so it must
# fall through to the bare-object path.  Lowercase keys — matching is
# case-insensitive, mirroring the Rust SDK.  Keep in sync with
# ``is_activity_type`` in ``src/rust/src/handlers/inbox.rs``.
_ACTIVITY_TYPES = frozenset(
    t.lower()
    for t in (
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
    )
)


def _advertised_keys(actor: dict) -> list[dict]:
    """
    Every key an actor document advertises: ``publicKey`` (object or list)
    followed by ``additionalPublicKeys`` (Misskey-style Ed25519 keys).
    """
    keys: list[dict] = []
    for field_name in ("publicKey", "additionalPublicKeys"):
        value = actor.get(field_name)
        entries = value if isinstance(value, list) else [value]
        keys.extend(entry for entry in entries if isinstance(entry, dict))
    return keys


def _key_document_pem(doc: dict) -> str:
    """
    PEM of a standalone key document: some software (e.g. tags.pub) uses
    the ``CryptographicKey`` document URL itself as ``keyId``, so the
    fetched "actor" is the key — a top-level ``publicKeyPem`` plus
    ``owner``, with no ``publicKey``/``additionalPublicKeys`` wrapper.
    """
    key_types = {"CryptographicKey", "Key"}
    doc_type = doc.get("type")
    types = doc_type if isinstance(doc_type, list) else [doc_type]
    is_key_doc = "owner" in doc or any(t in key_types for t in types)
    if not is_key_doc:
        return ""
    pem = doc.get("publicKeyPem")
    return pem if isinstance(pem, str) and pem else ""


def _public_key_pem_for(actor: dict, key_id: str) -> str:
    """
    The PEM of the advertised key whose ``id`` is ``key_id``. Falls back to
    the first ``publicKey`` entry when no id matches, which keeps actors
    whose key ids differ from their ``keyId`` working.
    """
    pem = _key_document_pem(actor)
    if pem:
        return pem
    keys = _advertised_keys(actor)
    match = next((k for k in keys if k.get("id") == key_id), None)
    if match is None and keys:
        match = keys[0]
    if match is None:
        return ""
    return match.get("publicKeyPem", "") or ""


def _object_id(value: Any) -> str:
    """The ID of an embedded object, or a bare ID string; ``""`` otherwise."""
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) else ""


def _same_host(url: str, other: str) -> bool:
    host = urlparse(url).netloc.lower()
    return bool(host) and host == urlparse(other).netloc.lower()


def _is_valid_quoting_instrument(
    instrument: Any, requester: str, quoting_uri: str, quoted_uri: str
) -> bool:
    """
    Whether ``instrument`` is the requester's post quoting ``quoted_uri``:
    it has the advertised ``quoting_uri`` as its ID, is attributed to the
    requester (any ``attributedTo`` form the attribution helper accepts —
    string, dict or list), lives on the requester's host and carries the
    quote target. A missing ``attributedTo`` is refused.
    """
    return (
        isinstance(instrument, dict)
        and instrument.get("id") == quoting_uri
        and _attribution_matches(instrument.get("attributedTo"), requester)
        and _same_host(quoting_uri, requester)
        and extract_quote_target(instrument) == quoted_uri
    )


class InboxProcessor:
    """
    Processes incoming ActivityPub activities.

    Dispatches by activity type and performs HTTP signature verification.

    :param storage: Storage backend.
    :param actor_id: This server's actor ID (URL).
    :param private_key: RSA private key for signing outgoing Accept responses.
    :param key_id: Key ID for HTTP signatures (e.g. ``actor_id#main-key``).
    :param on_interaction_received: Optional callback when an interaction is stored.
    :param user_agent: User-Agent for outgoing HTTP requests. Default:
        ``pubby/{version} (+{actor_id})``
    :param http_timeout: Timeout for outgoing HTTP requests.
    :param store_local_only: If ``True``, only store interactions whose
        ``target_resource`` starts with a configured base URL, or that
        mention the local actor. The ``on_interaction_received`` callback
        is still invoked for all interactions.
    :param local_base_urls: List of base URLs considered "local". If empty,
        defaults to the actor's base URL (derived from ``actor_id``).
    :param allowed_instances: Optional allow-list of remote instance domains.
        When non-empty, only activities from actors on these domains are
        processed.
    :param blocked_instances: Optional block-list of remote instance domains.
        Activities from actors on these domains are dropped before signature
        verification.
    :param strict_attribution: If ``True``, ``Create`` and ``Update``
        objects are validated via :func:`pubby.attribution.validate` before
        any callback or storage: a non-empty ``attributedTo`` must name the
        delivering actor and the object ``id`` must share its authority.
        Mismatched objects are logged and dropped. Defaults to ``False`` —
        deployments behind relays or account migration may legitimately
        receive cross-host objects.
    :param follow_policy: Optional callback deciding how an incoming
        ``Follow`` is handled. Called with ``(target_actor_id,
        requester_actor_id)`` and should return a :class:`FollowPolicy`
        (or its string value): ``ACCEPT`` stores the follower and replies
        ``Accept`` (the default when the callback is unset, returns
        ``None``, or returns an unknown value), ``MANUAL`` stores a
        pending :class:`FollowRequest` and sends no reply, ``REJECT``
        replies ``Reject`` and stores nothing. A callback that raises
        resolves to ``MANUAL`` — a policy failure must not silently
        grant a follow.
    :param quote_policy: Optional callback deciding how an incoming
        ``QuoteRequest`` for a local object is handled. Called with
        ``(quoted_object_uri, quoting_object_uri, requester_actor_id)``
        and should return ``"approve"`` (the
        ``QuoteAuthorization``/``Accept`` path is taken), ``"reject"``
        (a ``Reject`` is delivered to the requester and nothing is
        stored) or ``None`` (no opinion — the ``auto_approve_quotes``
        default decides). When the callback is unset the
        ``auto_approve_quotes`` flag alone decides. A callback that
        raises or returns an unknown value gets no answer: the request
        is logged and dropped, so a policy failure never grants a quote.
    :param on_quote_rejected: Optional callback fired when a remote
        quoted author rejects a ``QuoteRequest`` this actor sent. Called
        with ``(quoted_object_uri, quoting_object_uri, responder_actor_id)``.
        Only fires when the embedded request names this actor as its
        requester, carries a non-empty instrument, and the responder is
        on the quoted object's host — the application should still
        compare the responder with the quoted author it stored.
    :param on_quote_revoked: Optional callback fired when a remote author
        revokes a ``QuoteAuthorization`` it issued to this actor, by
        sending ``Delete`` with the authorization ID. Called with
        ``(authorization_id, actor_id)``. Only fires when the authorization
        ID is on the sender's host. The callback receives every such
        ``Delete``, not only authorizations: the application matches the
        ID against its own quote records.
    """

    def __init__(
        self,
        storage: ActivityPubStorage,
        actor_id: str,
        private_key: object,
        key_id: str,
        *,
        on_interaction_received: Optional[Callable[[Interaction], None]] = None,
        user_agent: Optional[str] = None,
        http_timeout: float = 15.0,
        auto_approve_quotes: bool = True,
        store_local_only: bool = False,
        local_base_urls: Optional[List[str]] = None,
        allowed_instances: Optional[Collection[str]] = None,
        blocked_instances: Optional[Collection[str]] = None,
        strict_attribution: bool = False,
        follow_policy: Optional[
            Callable[[str, str], Optional[Union[FollowPolicy, str]]]
        ] = None,
        quote_policy: Optional[Callable[[str, str, str], Optional[str]]] = None,
        on_quote_rejected: Optional[Callable[[str, str, str], None]] = None,
        on_quote_revoked: Optional[Callable[[str, str], None]] = None,
        document_cache: Optional["DocumentCache"] = None,
        on_activity=None,
        on_follow_response=None,
        allow_private_targets: bool = False,
        signature_scheme: SignatureScheme | str = SignatureScheme.DRAFT_CAVAGE,
        ed25519: Ed25519Identity | None = None,
    ):
        self.storage = storage
        self.actor_id = actor_id
        self.document_cache = document_cache
        self.private_key = private_key
        self.key_id = key_id
        self.on_interaction_received = on_interaction_received
        self.http_timeout = http_timeout
        self.user_agent = user_agent or get_default_user_agent(actor_id)
        self.auto_approve_quotes = auto_approve_quotes
        self.store_local_only = store_local_only
        self.local_base_urls = local_base_urls or []
        self.allowed_instances = allowed_instances
        self.blocked_instances = blocked_instances
        self.strict_attribution = strict_attribution
        self.follow_policy = follow_policy
        self.quote_policy = quote_policy
        self.on_quote_rejected = on_quote_rejected
        self.on_quote_revoked = on_quote_revoked
        self.on_activity = on_activity
        self.on_follow_response = on_follow_response
        self.allow_private_targets = allow_private_targets
        self.signature_scheme = SignatureScheme(signature_scheme)
        self.ed25519 = ed25519

    def _invalidate_cached_documents(self, *prefixes) -> None:
        """Drop cached dereference documents when followers change."""
        cache = self.document_cache
        if cache is not None:
            cache.invalidate_prefix(*prefixes)

    def _is_local_target(self, target_resource: str) -> bool:
        """Check if target_resource is considered local."""
        base_urls = self.local_base_urls or [self.actor_id.rsplit("/", 1)[0]]
        return any(target_resource.startswith(base) for base in base_urls)

    def _is_local_follow_target(self, target_actor_id: str) -> bool:
        """
        Check whether a ``Follow`` target is a local actor or object.

        The actor itself and anything on its host or under
        ``local_base_urls`` counts as local; URL layouts are not assumed —
        actor URLs and object URLs may live on different path prefixes.
        """
        if target_actor_id == self.actor_id:
            return True
        try:
            same_host = (
                urlparse(target_actor_id).netloc.lower()
                == urlparse(self.actor_id).netloc.lower()
            )
        except Exception:
            same_host = False
        return same_host or self._is_local_target(target_actor_id)

    def _should_store_interaction(
        self,
        target_resource: str,
        mentions_actor: bool = False,
    ) -> bool:
        """Determine if an interaction should be stored based on store_local_only."""
        if not self.store_local_only:
            return True
        return self._is_local_target(target_resource) or mentions_actor

    def _get_signed_json(self, url: str) -> Optional[dict]:
        """
        Signed GET of a remote ActivityPub document. Returns ``None`` for an
        unsafe URL; HTTP and network errors propagate to the caller.
        """
        base_headers = {"Accept": ACTIVITYPUB_ACCEPT}
        signer = (
            sign_request_rfc9421
            if self.signature_scheme is SignatureScheme.RFC9421
            else sign_request
        )
        key, key_id = signing_identity(
            self.signature_scheme,
            self.private_key,  # type: ignore
            self.key_id,
            self.ed25519,
        )
        signed_headers = signer(
            private_key=key,
            key_id=key_id,
            method="GET",
            url=url,
            headers=base_headers,
        )
        if not is_safe_outbound_url(url) and not self.allow_private_targets:
            logger.warning("Refusing unsafe outbound URL: %s", url)
            return None
        resp = requests.get(
            url,
            headers={
                **signed_headers,
                "Accept": ACTIVITYPUB_ACCEPT,
                "User-Agent": self.user_agent,
            },
            timeout=self.http_timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def _fetch_object(self, object_id: str) -> Optional[dict]:
        """Dereference a remote object by ID; ``None`` when it cannot be fetched."""
        try:
            data = self._get_signed_json(object_id)
        except Exception:
            logger.warning("Failed to fetch object %s", object_id, exc_info=True)
            return None
        return data if isinstance(data, dict) else None

    def _fetch_actor(self, actor_id: str) -> Optional[dict]:
        """Fetch a remote actor document, using cache if available."""
        cached = self.storage.get_cached_actor(actor_id)
        if cached is not None:
            return cached

        try:
            actor_data = self._get_signed_json(actor_id)
            if actor_data is not None:
                self.storage.cache_remote_actor(actor_id, actor_data)
            return actor_data
        except requests.HTTPError as e:
            # 410 Gone is expected when an actor has been deleted
            if e.response is not None and e.response.status_code == 410:
                logger.debug("Actor gone (deleted): %s", actor_id)
            else:
                logger.warning("Failed to fetch actor %s", actor_id, exc_info=True)
            return None
        except Exception:
            logger.warning("Failed to fetch actor %s", actor_id, exc_info=True)
            return None

    def verify_signature(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: Optional[bytes] = None,
        expected_actor: Optional[str] = None,
    ) -> str:
        """
        Verify the HTTP signature on an incoming request.

        :param method: HTTP method.
        :param path: Request path.
        :param headers: Request headers.
        :param body: Request body.
        :param expected_actor: When given, the actor the request claims to
            act as (``activity.actor``). The verified key owner must equal
            it, or the claimed actor's document must advertise the signing
            key — its ``publicKey.id`` must equal the signature's
            ``keyId``. This binds the authenticated signer to the claimed
            actor so a valid signature from one actor cannot be used to
            attribute activities to another.
        :return: The actor ID (key owner) from the signature.
        :raises SignatureVerificationError: If the signature is invalid or
            the signer is not the expected actor.
        """
        lower_headers = {k.lower(): v for k, v in headers.items()}
        rfc9421_sigs = parse_signatures_rfc9421(lower_headers)
        if rfc9421_sigs:
            rfc9421_sig = rfc9421_sigs[0]
            key_id = rfc9421_sig.key_id
            if not key_id:
                raise SignatureVerificationError("No keyid in Signature-Input")
        else:
            rfc9421_sig = None
            # Parse the Signature header to find keyId
            sig_header = lower_headers.get("signature", "")
            if not sig_header:
                raise SignatureVerificationError("Missing Signature header")

            # Extract keyId
            key_id = ""
            for part in sig_header.split(","):
                part = part.strip()
                if part.startswith("keyId="):
                    key_id = part.split("=", 1)[1].strip('"')
                    break

            if not key_id:
                raise SignatureVerificationError("No keyId in Signature header")

        # Derive actor URL from keyId (strip fragment)
        actor_url = key_id.split("#")[0]

        # Fetch the actor to get their public key
        actor_data = self._fetch_actor(actor_url)
        if actor_data is None:
            raise SignatureVerificationError(
                f"Cannot fetch actor for key verification: {actor_url}"
            )

        public_key_pem = _public_key_pem_for(actor_data, key_id)

        if not public_key_pem:
            raise SignatureVerificationError(
                f"No public key found for actor: {actor_url}"
            )

        if rfc9421_sig is not None:
            verify_request_rfc9421(
                load_any_public_key(public_key_pem),
                rfc9421_sig,
                method,
                path,
                lower_headers,
                body,
            )
        else:
            verify_request(load_public_key(public_key_pem), method, path, headers, body)

        if expected_actor and expected_actor != actor_url:
            self._verify_actor_binding(key_id, expected_actor, body)

        return actor_url

    def _verify_actor_binding(
        self,
        key_id: str,
        expected_actor: str,
        body: Optional[bytes],
    ) -> None:
        """
        Bind the verified signer to the claimed activity actor.

        A signer that differs from ``activity.actor`` is a *forwarded*
        activity — a third-party server re-delivering an activity it
        received (Mastodon does this for replies to local posts and
        for boosts, signing with the local account's key). Those are
        accepted only when the activity carries an embedded proof
        (LD-Signature or FEP-8b32 integrity proof) that establishes
        the claimed actor's authorship; without one, the strict
        key-ownership check applies and the activity is rejected.
        """
        try:
            activity = json.loads(body) if body else None
        except (TypeError, ValueError):
            activity = None
        if isinstance(activity, dict) and (
            isinstance(activity.get("signature"), dict)
            or isinstance(activity.get("proof"), dict)
        ):
            verify_embedded_proof(activity, expected_actor, self._fetch_actor)
            return
        self._verify_key_ownership(key_id, expected_actor)

    def _verify_key_ownership(self, key_id: str, expected_actor: str) -> None:
        """
        Check that ``expected_actor``'s document delegates to ``key_id``.

        Called when the signature's ``keyId`` resolves to a different
        actor than the one the activity claims — legitimate when the actor
        advertises that key itself (e.g. an instance-level signing key).
        Raises :class:`SignatureVerificationError` when the claimed
        actor's document cannot be fetched or lists no ``publicKey`` entry
        whose ``id`` matches ``key_id``.
        """
        actor_data = self._fetch_actor(expected_actor)
        if actor_data is None:
            raise SignatureVerificationError(
                f"Cannot fetch expected actor for key ownership check: "
                f"{expected_actor}"
            )

        if any(key.get("id") == key_id for key in _advertised_keys(actor_data)):
            return

        raise SignatureVerificationError(
            f"Signature key {key_id} is not owned by activity actor "
            f"{expected_actor}"
        )

    def process(
        self,
        activity_data: dict,
        method: str = "POST",
        path: str = "/ap/inbox",
        headers: Optional[Dict[str, str]] = None,
        body: Optional[bytes] = None,
        skip_verification: bool = False,
    ) -> Optional[dict]:
        """
        Process an incoming activity.

        :param activity_data: The parsed activity JSON-LD document.
        :param method: HTTP method of the incoming request.
        :param path: Request path of the incoming request.
        :param headers: Request headers (for signature verification).
            Required unless ``skip_verification`` is set — the HTTP
            signature is what authenticates ``activity.actor``.
        :param body: Raw request body (for signature verification).
        :param skip_verification: Skip HTTP signature verification
            (for testing only).
        :return: Response data or None.
        :raises SignatureVerificationError: If signature verification is
            enabled but no request headers were provided, or the verified
            signer does not match ``activity.actor``.
        """
        # Instance allow/block check — runs before signature verification so
        # rejected instances are dropped without fetching the actor's key.
        actor_value = (
            activity_data.get("actor") if isinstance(activity_data, dict) else None
        )
        if isinstance(actor_value, dict):
            actor_value = actor_value.get("id")
        if isinstance(actor_value, str) and is_domain_blocked(
            actor_value,
            allowed=self.allowed_instances,
            blocked=self.blocked_instances,
        ):
            logger.info(
                "Dropping inbound activity %s from blocked instance %s",
                activity_data.get("id", ""),
                extract_domain(actor_value),
            )
            return None

        if not skip_verification:
            if not headers:
                raise SignatureVerificationError(
                    "Cannot verify signature: no request headers provided. "
                    "Pass skip_verification=True to process unauthenticated "
                    "activities."
                )
            expected_actor = actor_value if isinstance(actor_value, str) else None
            self.verify_signature(
                method, path, headers, body, expected_actor=expected_actor
            )

        if not isinstance(activity_data, dict):
            raise ActivityPubError("Invalid activity: expected object, got array")

        activity = Activity.build(activity_data)
        activity_type_str = activity.type.strip()

        if self.on_activity is not None:
            try:
                if (
                    self.on_activity(activity, activity_data)
                    == ActivityDisposition.HANDLED
                ):
                    return None
            except Exception:
                logger.exception("on_activity hook failed for %s", activity_type_str)

        try:
            activity_type = ActivityType.from_raw(activity_type_str)
        except ValueError:
            logger.info("Ignoring unknown activity type: %s", activity_type_str)
            return None

        handler_map = {
            ActivityType.FOLLOW: self._handle_follow,
            ActivityType.UNDO: self._handle_undo,
            ActivityType.CREATE: self._handle_create,
            ActivityType.LIKE: self._handle_like,
            ActivityType.DISLIKE: self._handle_dislike,
            ActivityType.ANNOUNCE: self._handle_announce,
            ActivityType.DELETE: self._handle_delete,
            ActivityType.UPDATE: self._handle_update,
            ActivityType.QUOTE_REQUEST: self._handle_quote_request,
            ActivityType.ACCEPT: self._handle_accept,
            ActivityType.REJECT: self._handle_reject,
        }

        handler = handler_map.get(activity_type)
        if handler is None:
            logger.info("No handler for activity type: %s", activity_type_str)
            return None

        return handler(activity, activity_data)

    def _handle_follow_response(
        self, activity: Activity, accepted: bool
    ) -> Optional[dict]:
        """Handle Accept/Reject of a Follow this actor issued."""
        inner = activity.object if isinstance(activity.object, dict) else None
        if inner is None or str(inner.get("type", "")).lower() != "follow":
            return None
        inner_actor = inner.get("actor")
        if isinstance(inner_actor, dict):
            inner_actor = inner_actor.get("id")
        if inner_actor != self.actor_id:
            return None
        target = inner.get("object")
        if isinstance(target, dict):
            target = target.get("id")
        if not target:
            return None
        try:
            self.storage.remove_follow_request(self.actor_id, target)
        except Exception:
            logger.debug("No pending follow request to settle", exc_info=True)
        if self.on_follow_response is not None:
            try:
                self.on_follow_response(target, accepted)
            except Exception:
                logger.exception("on_follow_response failed")
        logger.info(
            "%s Follow of %s (from %s)",
            "Accepted" if accepted else "Rejected",
            target,
            activity.actor,
        )
        return None

    def _handle_accept(self, activity: Activity, raw: dict) -> Optional[dict]:
        return self._handle_follow_response(activity, True)

    def _handle_reject(self, activity: Activity, raw: dict) -> Optional[dict]:
        inner = activity.object
        if (
            isinstance(inner, dict)
            and str(inner.get("type", "")).lower() == "quoterequest"
        ):
            return self._handle_quote_rejection(activity, inner)
        return self._handle_follow_response(activity, False)

    def _handle_quote_rejection(self, activity: Activity, request: dict) -> None:
        """
        Handle a ``Reject`` of a ``QuoteRequest`` this actor sent (FEP-044f).

        The quote must be treated as rejected, so the application is told
        through ``on_quote_rejected``. The embedded request must name this
        actor as its requester and carry a non-empty instrument, and only
        a responder on the quoted object's host may reject, so a third
        party cannot cancel someone else's quote. The responder is not
        checked against the quoted author itself — the application should
        compare it with the author it stored for the request.
        """
        requester = request.get("actor")
        if isinstance(requester, dict):
            requester = requester.get("id")
        quoted_uri = _object_id(request.get("object"))
        quoting_uri = _object_id(request.get("instrument"))
        if (
            requester != self.actor_id
            or not quoted_uri
            or not quoting_uri
            or not _same_host(quoted_uri, activity.actor)
        ):
            logger.info("Ignoring QuoteRequest Reject from %s", activity.actor)
            return None
        logger.info(
            "Quote of %s by %s rejected by %s", quoted_uri, quoting_uri, activity.actor
        )
        if self.on_quote_rejected is not None:
            try:
                self.on_quote_rejected(quoted_uri, quoting_uri, activity.actor)
            except Exception:
                logger.exception("on_quote_rejected failed")
        return None

    def _handle_follow(self, activity: Activity, raw: dict) -> Optional[dict]:
        """Handle an incoming Follow activity."""
        actor_id = activity.actor
        logger.info("Processing Follow from %s", actor_id)

        # The Follow object identifies the local resource being followed.
        # This is usually an actor, but it may also be a local object —
        # e.g. Friendica sends ``Follow`` on a thread's root item for
        # conversation subscriptions (FEP-efda "followable objects").
        # Object follows are stored scoped to the object's own id.
        target = activity.object
        if isinstance(target, dict):
            target_actor_id = target.get("id", "")
        elif isinstance(target, str):
            target_actor_id = target
        else:
            target_actor_id = ""
        target_actor_id = target_actor_id or self.actor_id

        # Follows of remote actors or objects are meaningless here — the
        # remote server owns their followers collection and delivery — so
        # they are dropped without an Accept (checked before fetching the
        # actor, saving a request for irrelevant Follows).
        if not self._is_local_follow_target(target_actor_id):
            logger.info(
                "Ignoring Follow of non-local target %s from %s",
                target_actor_id,
                actor_id,
            )
            return None

        # Fetch actor info to get their inbox
        actor_data = self._fetch_actor(actor_id)
        if actor_data is None:
            logger.warning("Cannot fetch actor for Follow: %s", actor_id)
            return None

        actor = Actor.build(actor_data)
        inbox = actor.inbox
        shared_inbox = actor.endpoints.get("sharedInbox", "")

        policy = self._resolve_follow_policy(target_actor_id, actor_id)

        if policy is FollowPolicy.REJECT:
            reject_activity = {
                "@context": AP_CONTEXT,
                "id": f"{self.actor_id}#reject-{activity.id}",
                "type": "Reject",
                "actor": self.actor_id,
                "object": raw,
            }
            self._deliver_to_inbox(inbox, reject_activity)
            return reject_activity

        if policy is FollowPolicy.MANUAL:
            request = FollowRequest(
                actor_id=actor_id,
                target_actor_id=target_actor_id,
                inbox=inbox,
                shared_inbox=shared_inbox,
                actor_data=actor_data,
                activity=raw,
                requested_at=datetime.now(timezone.utc),
            )
            try:
                self.storage.store_follow_request(request)
            except NotImplementedError:
                # Backends without pending-request support keep the
                # historical auto-accept behavior.
                logger.warning(
                    "Storage does not support follow requests; "
                    "auto-accepting Follow from %s",
                    actor_id,
                )
            else:
                logger.info(
                    "Follow from %s to %s is pending approval",
                    actor_id,
                    target_actor_id,
                )
                return None

        follower = Follower(
            actor_id=actor_id,
            inbox=inbox,
            shared_inbox=shared_inbox,
            followed_at=datetime.now(timezone.utc),
            actor_data=actor_data,
            target_actor_id=target_actor_id,
        )
        self.storage.store_follower(follower)
        self._invalidate_cached_documents(_cache.followers_key())

        # Send Accept back
        accept_activity = {
            "@context": AP_CONTEXT,
            "id": f"{self.actor_id}#accept-{activity.id}",
            "type": "Accept",
            "actor": self.actor_id,
            "object": raw,
        }

        self._deliver_to_inbox(inbox, accept_activity)
        return accept_activity

    def _resolve_follow_policy(
        self, target_actor_id: str, requester_actor_id: str
    ) -> FollowPolicy:
        """
        Evaluate the configured ``follow_policy`` callback.

        No callback, ``None`` and unknown values resolve to
        :attr:`FollowPolicy.ACCEPT`; a callback that raises resolves to
        :attr:`FollowPolicy.MANUAL` — a policy failure must not silently
        grant a follow.
        """
        if self.follow_policy is None:
            return FollowPolicy.ACCEPT
        try:
            decision = self.follow_policy(target_actor_id, requester_actor_id)
        except Exception:
            logger.warning(
                "follow_policy callback failed for %s -> %s; "
                "marking the request pending",
                requester_actor_id,
                target_actor_id,
                exc_info=True,
            )
            return FollowPolicy.MANUAL
        if decision is None:
            return FollowPolicy.ACCEPT
        try:
            return FollowPolicy(decision)
        except ValueError:
            logger.warning(
                "follow_policy returned unknown value %r; treating as ACCEPT",
                decision,
            )
            return FollowPolicy.ACCEPT

    def _handle_undo(self, activity: Activity, _: dict) -> Optional[dict]:
        """Handle an incoming Undo activity."""
        inner = activity.object
        if isinstance(inner, dict):
            inner_type = inner.get("type", "")
        elif isinstance(inner, str):
            inner_type = ""
        else:
            return None

        if inner_type == "Follow":
            actor_id = activity.actor
            logger.info("Processing Undo Follow from %s", actor_id)

            # Identify the target actor from the inner Follow activity.
            target_actor_id = ""
            if isinstance(inner, dict):
                target = inner.get("object", "")
                if isinstance(target, dict):
                    target_actor_id = target.get("id", "")
                elif isinstance(target, str):
                    target_actor_id = target
            target_actor_id = target_actor_id or self.actor_id

            self.storage.remove_follower(actor_id, target_actor_id)
            self._invalidate_cached_documents(_cache.followers_key())
            # A withdrawn request may still be awaiting approval.
            self.storage.remove_follow_request(actor_id, target_actor_id)
        elif inner_type in ("Like", "Dislike", "Announce") and isinstance(inner, dict):
            self._handle_undo_interaction(activity, inner)
        else:
            logger.info("Ignoring Undo of type: %s", inner_type)

        return None

    def _handle_undo_interaction(self, activity: Activity, inner: dict) -> None:
        """Handle Undo of a Like, Dislike or Announce."""
        actor_id = activity.actor
        inner_type = inner.get("type", "")

        # Determine interaction type
        if inner_type == "Like":
            interaction_type = InteractionType.LIKE
        elif inner_type == "Dislike":
            interaction_type = InteractionType.DISLIKE
        elif inner_type == "Announce":
            interaction_type = InteractionType.BOOST
        else:
            return

        # Find the target resource
        obj = inner.get("object", "")
        target = (
            obj
            if isinstance(obj, str)
            else obj.get("id", "") if isinstance(obj, dict) else ""
        )

        if target:
            self.storage.delete_interaction(actor_id, target, interaction_type)
            logger.info(
                "Removed %s from %s on %s", interaction_type.value, actor_id, target
            )

    def _is_mention_of_actor(self, activity: Activity, obj_data: dict) -> bool:
        """Check if this Create activity is a direct mention of our actor."""
        # Check if actor is in to/cc fields
        to_list = activity.to or []
        cc_list = activity.cc or []
        all_recipients = to_list + cc_list

        if self.actor_id in all_recipients:
            return True

        # Check tag field for Mention objects targeting our actor
        tags = obj_data.get("tag", [])
        if isinstance(tags, list):
            for tag in tags:
                if isinstance(tag, dict):
                    if (
                        tag.get("type") == "Mention"
                        and tag.get("href") == self.actor_id
                    ):
                        return True

        return False

    @staticmethod
    def _is_publicly_addressed(obj_data: dict) -> bool:
        """
        Check if an object is addressed to a public audience.

        Returns ``True`` if the ActivityStreams Public collection
        (``https://www.w3.org/ns/activitystreams#Public``) or one of its
        common aliases (``Public``, ``as:Public``) appears in the
        object's ``to``, ``cc``, ``bto`` or ``bcc`` fields. Delegates to
        :func:`pubby.audience.is_public`.
        """
        return is_public(obj_data)

    @staticmethod
    def _extract_mentioned_actors(obj_data: dict) -> list[str]:
        """Extract actor URLs from Mention tags in the object data."""
        return mentioned_actors(obj_data)

    def _handle_create(self, activity: Activity, _: dict) -> Optional[dict]:
        """Handle an incoming Create activity (reply/comment, quote, or mention)."""
        obj_data = activity.object
        if not isinstance(obj_data, dict):
            return None

        if self.strict_attribution:
            try:
                _validate_attribution(activity.actor, obj_data)
            except AttributionMismatch as exc:
                logger.warning(
                    "Dropping Create from %s: %s", activity.actor, exc.message
                )
                return None

        obj = Object.build(obj_data)
        quote_target = extract_quote_target(obj_data)
        target = obj.in_reply_to

        # Determine interaction type: quote > reply > mention
        if quote_target:
            interaction_type = InteractionType.QUOTE
            effective_target = quote_target
        elif target:
            interaction_type = InteractionType.REPLY
            effective_target = target
        elif self._is_mention_of_actor(activity, obj_data):
            # Direct mention to the actor (guestbook entry)
            interaction_type = InteractionType.MENTION
            effective_target = self.actor_id
        else:
            logger.info("Create without inReplyTo, quote, or mention — ignoring")
            return None

        actor_data = self._fetch_actor(activity.actor)
        author_name = ""
        author_url = ""
        author_photo = ""
        if actor_data:
            author_name = actor_data.get("name", "") or actor_data.get(
                "preferredUsername", ""
            )
            author_url = actor_data.get("url", "") or actor_data.get("id", "")
            icon = actor_data.get("icon")
            if isinstance(icon, dict):
                author_photo = icon.get("url", "")
            elif isinstance(icon, str):
                author_photo = icon

        mentioned_actors = self._extract_mentioned_actors(obj_data)

        interaction = Interaction(
            source_actor_id=activity.actor,
            target_resource=effective_target or "",
            interaction_type=interaction_type,
            activity_id=activity.id,
            object_id=obj.id,
            content=obj.content,
            author_name=author_name,
            author_url=author_url,
            author_photo=author_photo,
            published=obj.published or datetime.now(timezone.utc),
            status=InteractionStatus.CONFIRMED,
            metadata={"raw_object": obj_data},
            mentioned_actors=mentioned_actors,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

        if self.on_interaction_received:
            self.on_interaction_received(interaction)

        mentions_local_actor = self.actor_id in mentioned_actors
        if not self._is_publicly_addressed(obj_data):
            logger.debug(
                "Skipped storing %s from %s on %s (not publicly addressed)",
                interaction_type.value,
                activity.actor,
                effective_target,
            )
        elif self._should_store_interaction(
            effective_target or "", mentions_local_actor
        ):
            self.storage.store_interaction(interaction)
            logger.info(
                "Stored %s from %s on %s",
                interaction_type.value,
                activity.actor,
                effective_target,
            )
        else:
            logger.debug(
                "Skipped storing %s from %s on %s (non-local)",
                interaction_type.value,
                activity.actor,
                effective_target,
            )

        return None

    def _handle_like(self, activity: Activity, _: dict) -> Optional[dict]:
        """Handle an incoming Like activity."""
        return self._record_vote(activity, InteractionType.LIKE, "like")

    def _handle_dislike(self, activity: Activity, _: dict) -> Optional[dict]:
        """Handle an incoming Dislike activity — mirrors ``_handle_like``."""
        return self._record_vote(activity, InteractionType.DISLIKE, "dislike")

    def _record_vote(
        self,
        activity: Activity,
        interaction_type: InteractionType,
        label: str,
    ) -> Optional[dict]:
        """Store a vote interaction (like/dislike) for ``activity``."""
        obj = activity.object
        target = (
            obj
            if isinstance(obj, str)
            else obj.get("id", "") if isinstance(obj, dict) else ""
        )

        if not target:
            return None

        actor_data = self._fetch_actor(activity.actor)
        author_name = ""
        author_url = ""
        author_photo = ""
        if actor_data:
            author_name = actor_data.get("name", "") or actor_data.get(
                "preferredUsername", ""
            )
            author_url = actor_data.get("url", "") or actor_data.get("id", "")
            icon = actor_data.get("icon")
            if isinstance(icon, dict):
                author_photo = icon.get("url", "")
            elif isinstance(icon, str):
                author_photo = icon

        interaction = Interaction(
            source_actor_id=activity.actor,
            target_resource=target,
            interaction_type=interaction_type,
            activity_id=activity.id,
            author_name=author_name,
            author_url=author_url,
            author_photo=author_photo,
            published=activity.published or datetime.now(timezone.utc),
            status=InteractionStatus.CONFIRMED,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

        if self.on_interaction_received:
            self.on_interaction_received(interaction)

        if self._should_store_interaction(target):
            self.storage.store_interaction(interaction)
            logger.info("Stored %s from %s on %s", label, activity.actor, target)
        else:
            logger.debug(
                "Skipped storing %s from %s on %s (non-local)",
                label,
                activity.actor,
                target,
            )

        return None

    def _handle_announce(self, activity: Activity, _: dict) -> Optional[dict]:
        """Handle an incoming Announce (boost) activity."""
        obj = activity.object
        target = ""
        if isinstance(obj, str):
            target = obj
        elif isinstance(obj, dict):
            # JSON-LD allows ``type`` to be a list; a non-string type is
            # treated as unknown (bare-object path), mirroring the Rust
            # SDK.  Strip so padded values match case-insensitively.
            raw_type = obj.get("type")
            inner_type = raw_type.strip().lower() if isinstance(raw_type, str) else ""
            if inner_type == "create":
                # FEP-1b12 ``Announce{Create{object}}`` — the boost targets
                # the inner object, not the wrapping Create.
                inner_obj = obj.get("object")
                if isinstance(inner_obj, str):
                    target = inner_obj
                elif isinstance(inner_obj, dict):
                    inner_id = inner_obj.get("id")
                    target = inner_id if isinstance(inner_id, str) else ""
            elif inner_type in _ACTIVITY_TYPES or (
                inner_type and "actor" in obj and "object" in obj
            ):
                # Any other nested activity (``Update``, ``Delete``,
                # ``Like``, …): it is unsigned by its claimed actor, so
                # Pubby never dispatches or records it — authority checks
                # belong to the host.  Unknown types carrying both
                # ``actor`` and ``object`` have the shape of an activity
                # rather than a bare object, so they are dropped too.
                logger.debug(
                    "Ignoring Announce of nested %s activity from %s",
                    obj.get("type"),
                    activity.actor,
                )
                return None
            else:
                # Bare embedded object — target it directly.  Object
                # types the SDK does not enumerate (``Question``,
                # ``Document``, ``Person``, …) land here too.  A
                # non-string ``id`` is treated as absent, mirroring the
                # Rust SDK.
                inner_id = obj.get("id")
                target = inner_id if isinstance(inner_id, str) else ""

        if not target:
            return None

        actor_data = self._fetch_actor(activity.actor)
        author_name = ""
        author_url = ""
        author_photo = ""
        if actor_data:
            author_name = actor_data.get("name", "") or actor_data.get(
                "preferredUsername", ""
            )
            author_url = actor_data.get("url", "") or actor_data.get("id", "")
            icon = actor_data.get("icon")
            if isinstance(icon, dict):
                author_photo = icon.get("url", "")
            elif isinstance(icon, str):
                author_photo = icon

        interaction = Interaction(
            source_actor_id=activity.actor,
            target_resource=target,
            interaction_type=InteractionType.BOOST,
            activity_id=activity.id,
            author_name=author_name,
            author_url=author_url,
            author_photo=author_photo,
            published=activity.published or datetime.now(timezone.utc),
            status=InteractionStatus.CONFIRMED,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

        if self.on_interaction_received:
            self.on_interaction_received(interaction)

        if self._should_store_interaction(target):
            self.storage.store_interaction(interaction)
            logger.info("Stored boost from %s on %s", activity.actor, target)
        else:
            logger.debug(
                "Skipped storing boost from %s on %s (non-local)",
                activity.actor,
                target,
            )

        return None

    def _handle_delete(self, activity: Activity, _: dict) -> Optional[dict]:
        """Handle an incoming Delete activity."""
        obj = activity.object
        if isinstance(obj, dict):
            target = obj.get("id", "")
        elif isinstance(obj, str):
            target = obj
        else:
            return None

        if (
            self.on_quote_revoked is not None
            and target
            and target != activity.actor
            and _same_host(target, activity.actor)
        ):
            try:
                self.on_quote_revoked(target, activity.actor)
            except Exception:
                logger.exception("on_quote_revoked failed")

        if target == activity.actor:
            # The remote actor deleted its own actor document — it can no
            # longer follow this local actor, so drop the follow record.
            # `activity.actor` is the authenticated (signature-verified)
            # sender, so this ID equality is the authorization boundary:
            # a delivery can only retract the sender's own follow.
            # The scope is (remote_actor, local_actor): which actors the
            # remote followed on other deployments is unknown here.
            self.storage.remove_follower(activity.actor, self.actor_id)
            self._invalidate_cached_documents(_cache.followers_key())
            logger.info(
                "Removed follower %s for actor %s (actor deleted)",
                activity.actor,
                self.actor_id,
            )

        # Try to delete by object_id first (the common case: we know the
        # deleted object's URL but not which article it targeted).
        found = self.storage.delete_interaction_by_object_id(activity.actor, target)

        if not found:
            # Fallback: try interpreting target as a target_resource
            for itype in InteractionType:
                self.storage.delete_interaction(activity.actor, target, itype)

        logger.info("Processed Delete from %s for %s", activity.actor, target)
        return None

    def _handle_update(self, activity: Activity, _: dict) -> Optional[dict]:
        """Handle an incoming Update activity."""
        obj_data = activity.object
        if not isinstance(obj_data, dict):
            return None

        if self.strict_attribution:
            try:
                _validate_attribution(activity.actor, obj_data)
            except AttributionMismatch as exc:
                logger.warning(
                    "Dropping Update from %s: %s", activity.actor, exc.message
                )
                return None

        obj = Object.build(obj_data)
        target = obj.in_reply_to
        if not target:
            return None

        # Update the stored reply
        actor_data = self._fetch_actor(activity.actor)
        author_name = ""
        author_url = ""
        author_photo = ""
        if actor_data:
            author_name = actor_data.get("name", "") or actor_data.get(
                "preferredUsername", ""
            )
            author_url = actor_data.get("url", "") or actor_data.get("id", "")
            icon = actor_data.get("icon")
            if isinstance(icon, dict):
                author_photo = icon.get("url", "")
            elif isinstance(icon, str):
                author_photo = icon

        interaction = Interaction(
            source_actor_id=activity.actor,
            target_resource=target,
            interaction_type=InteractionType.REPLY,
            activity_id=activity.id,
            object_id=obj.id,
            content=obj.content,
            author_name=author_name,
            author_url=author_url,
            author_photo=author_photo,
            published=obj.published or datetime.now(timezone.utc),
            status=InteractionStatus.CONFIRMED,
            metadata={"raw_object": obj_data},
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

        self.storage.store_interaction(interaction)
        logger.info("Updated reply from %s on %s", activity.actor, target)
        return None

    def _handle_quote_request(self, activity: Activity, raw: dict) -> Optional[dict]:
        """Handle an incoming QuoteRequest activity (FEP-044f).

        The quoting post (``instrument``) must be attributed to the
        requester, live on the requester's host, and quote the requested
        object; a bare-URI instrument is dereferenced only after its host
        is checked, so a request is never fetched from a foreign server.
        A request that fails these checks is ignored. The ``quote_policy``
        callback then decides: ``"reject"`` answers with a ``Reject``
        delivered to the requester, ``"approve"`` takes the authorization
        path below, and ``None`` defers to the ``auto_approve_quotes``
        flag. A callback failure or unknown value sends no answer.

        An approved request builds a ``QuoteAuthorization`` whose ID is
        derived from the ``(quoting, quoted)`` pair — a repeated request
        resolves to the same stamp instead of minting a second one —
        stores it so it can be served via HTTP GET, and sends an
        ``Accept`` activity (with the authorization URL as ``result``)
        back to the quoting actor's inbox. A request for a quote whose
        authorization was revoked is answered with a ``Reject`` until the
        application clears the revocation.

        Only requests quoting a *local* object can be approved: the
        authorization is attributed to this actor, which is only valid
        when this actor authored the quoted post.
        """
        # Per FEP-044f: object = the quoted post, instrument = the quoting post
        quoted_uri = _object_id(activity.object)
        quoting_uri = _object_id(raw.get("instrument"))

        if not quoted_uri or not quoting_uri:
            logger.info("QuoteRequest missing object or instrument — ignoring")
            return None

        # Same-host objects count as local even when their path prefix
        # differs from the actor's (``_is_local_follow_target`` exists
        # precisely because URL layouts are not assumed).
        if not self._is_local_follow_target(quoted_uri):
            logger.info("QuoteRequest for non-local object %s — ignoring", quoted_uri)
            return None

        # The authorization vouches that the requester's quoting post
        # quotes this object, so the quoting post must really be theirs.
        # Dereferencing happens only after the host check: a foreign
        # instrument could never be accepted, so it is never fetched.
        instrument = raw.get("instrument")
        if isinstance(instrument, str):
            if not _same_host(instrument, activity.actor):
                logger.warning(
                    "QuoteRequest %s from %s: quoting post %s is not on the "
                    "requester's host; ignoring",
                    activity.id,
                    activity.actor,
                    quoting_uri,
                )
                return None
            instrument = self._fetch_object(instrument)
        if not _is_valid_quoting_instrument(
            instrument, activity.actor, quoting_uri, quoted_uri
        ):
            logger.warning(
                "QuoteRequest %s from %s: quoting post %s does not quote %s as "
                "its author; ignoring",
                activity.id,
                activity.actor,
                quoting_uri,
                quoted_uri,
            )
            return None

        auth_id = quote_authorization_id(self.actor_id, quoting_uri, quoted_uri)
        if self.storage.is_quote_revoked(auth_id):
            logger.info(
                "QuoteRequest %s from %s: quote of %s was revoked; rejecting",
                activity.id,
                activity.actor,
                quoted_uri,
            )
            return self._reject_quote_request(activity, raw)

        decision = self._resolve_quote_policy(quoted_uri, quoting_uri, activity.actor)
        if decision == "reject":
            return self._reject_quote_request(activity, raw)
        if decision != "approve":
            logger.info("QuoteRequest from %s not answered", activity.actor)
            return None

        actor_data = self._fetch_actor(activity.actor)
        if not actor_data:
            logger.warning("Cannot fetch actor for QuoteRequest: %s", activity.actor)
            return None

        actor = Actor.build(actor_data)
        inbox_url = actor.inbox
        if not inbox_url:
            logger.warning("Cannot send Accept: no inbox for %s", activity.actor)
            return None

        # Build a dereferenceable QuoteAuthorization
        authorization = build_quote_authorization(
            self.actor_id,
            interacting_object=quoting_uri,
            interaction_target=quoted_uri,
            authorization_id=auth_id,
        )
        auth_id = authorization["id"]

        # Store so it can be served via HTTP GET
        self.storage.store_quote_authorization(auth_id, authorization)

        # The author may have revoked the quote while this request was in
        # flight (policy callback, actor fetch): a redelivered request
        # must not resurrect it. The file adapter refuses to overwrite
        # the tombstone; SQL backends keep the stamp hidden behind the
        # marker — either way the re-check catches it.
        if self.storage.is_quote_revoked(auth_id):
            logger.info(
                "QuoteRequest %s: quote of %s was revoked while the request "
                "was in flight; rejecting",
                activity.id,
                quoted_uri,
            )
            return self._reject_quote_request(activity, raw)

        # Wrap in an Accept and deliver to the quoting actor
        accept_activity = {
            "@context": FEP_044F_CONTEXT,
            "type": "Accept",
            "id": f"{self.actor_id}/activities/{uuid.uuid4()}",
            "actor": self.actor_id,
            "to": activity.actor,
            "object": raw,
            "result": auth_id,
        }

        logger.info(
            "Accepting QuoteRequest %s with authorization %s → %s",
            activity.id,
            auth_id,
            inbox_url,
        )

        self._deliver_to_inbox(inbox_url, accept_activity)
        return accept_activity

    def _resolve_quote_policy(
        self, quoted_object_uri: str, quoting_object_uri: str, requester_actor_id: str
    ) -> str:
        """
        Evaluate the configured ``quote_policy`` callback.

        Returns ``"approve"``, ``"reject"``, or ``"drop"`` (no answer).
        A callback returning ``None``, or no callback at all, defers to
        ``auto_approve_quotes``. A callback that raises or returns an
        unknown value is dropped, so a policy failure never grants a quote.
        """
        default = "approve" if self.auto_approve_quotes else "drop"
        if self.quote_policy is None:
            return default
        try:
            decision = self.quote_policy(
                quoted_object_uri, quoting_object_uri, requester_actor_id
            )
        except Exception:
            logger.warning(
                "quote_policy callback failed for %s quoting %s; no answer sent",
                requester_actor_id,
                quoted_object_uri,
                exc_info=True,
            )
            return "drop"
        if decision is None:
            return default
        if decision in ("approve", "reject"):
            return decision
        logger.warning(
            "quote_policy returned unknown value %r; no answer sent", decision
        )
        return "drop"

    def _reject_quote_request(self, activity: Activity, raw: dict) -> Optional[dict]:
        """Build and deliver a ``Reject`` answering a QuoteRequest."""
        actor_data = self._fetch_actor(activity.actor)
        if not actor_data:
            logger.warning(
                "Cannot fetch actor to reject QuoteRequest: %s", activity.actor
            )
            return None

        actor = Actor.build(actor_data)
        inbox_url = actor.inbox
        if not inbox_url:
            logger.warning("Cannot send Reject: no inbox for %s", activity.actor)
            return None

        reject_activity = build_quote_reject_activity(self.actor_id, raw)

        logger.info(
            "Rejecting QuoteRequest %s from %s → %s",
            activity.id,
            activity.actor,
            inbox_url,
        )

        self._deliver_to_inbox(inbox_url, reject_activity)
        return reject_activity

    def _deliver_to_inbox(self, inbox_url: str, activity: dict) -> bool:
        """Deliver an activity to a remote inbox."""
        import json

        body = json.dumps(activity).encode("utf-8")

        try:
            signer = (
                sign_request_rfc9421
                if self.signature_scheme is SignatureScheme.RFC9421
                else sign_request
            )
            key, key_id = signing_identity(
                self.signature_scheme,
                self.private_key,  # type: ignore
                self.key_id,
                self.ed25519,
            )
            signed_headers = signer(
                private_key=key,
                key_id=key_id,
                method="POST",
                url=inbox_url,
                body=body,
                headers={"Content-Type": "application/activity+json"},
            )

            resp = requests.post(
                inbox_url,
                data=body,
                headers={
                    **signed_headers,
                    "Content-Type": "application/activity+json",
                    "User-Agent": self.user_agent,
                },
                timeout=self.http_timeout,
            )

            if resp.status_code < 200 or resp.status_code >= 300:
                logger.warning(
                    "Delivery to %s returned status %d", inbox_url, resp.status_code
                )
                return False

            return True
        except Exception:
            logger.warning("Failed to deliver to %s", inbox_url, exc_info=True)
            return False
