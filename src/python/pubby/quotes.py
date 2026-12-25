"""
Quote helpers — FEP-0449 quote fields and FEP-044f interaction policies.

Stdlib-only helpers for reading and stamping the quote fields of an
ActivityStreams object.  ``quote`` is the FEP-0449 field; ``quoteUri``
and ``quoteUrl`` are emitted by Fedibird, Akkoma and Mastodon;
``_misskey_quote`` is Misskey's variant.  Readers should accept all
four spellings (:func:`extract_quote_target`); writers should emit all
of them (:func:`set_quote_target`) so every compatible server
recognizes the quote.
"""

from typing import Any, Dict, Iterable, List, Optional

from ._model import AS_PUBLIC

#: Quote field spellings recognized on inbound objects, in precedence
#: order — the FEP-0449 ``quote`` field wins when several are present.
QUOTE_FIELD_KEYS = ("quote", "quoteUri", "quoteUrl", "_misskey_quote")

#: FEP-044f extension terms for ``QuoteRequest`` and
#: ``QuoteAuthorization`` documents.
FEP_044F_TERMS: Dict[str, Any] = {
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
}

#: JSON-LD ``@context`` for FEP-044f payloads (``QuoteRequest``
#: activities, ``QuoteAuthorization`` documents and their ``Accept``).
FEP_044F_CONTEXT: List[Any] = [
    "https://www.w3.org/ns/activitystreams",
    FEP_044F_TERMS,
]

#: The five quote-policy levels, from most permissive to most
#: restrictive. ``followers`` needs the author's followers collection
#: URI and ``mentioned`` needs the mentioned actors
#: (:func:`interaction_policy`); ``local`` cannot be told apart from
#: ``nobody`` on the wire and is enforced by the receiving application.
QUOTE_POLICIES = ("anyone", "followers", "local", "mentioned", "nobody")


def _automatic_approval(
    policy: str,
    author_id: str,
    followers_uri: Optional[str] = None,
    mentioned_ids: Optional[Iterable[str]] = None,
) -> List[str]:
    """
    Automatic-approval URIs shared by the ``canQuote`` and ``canReply``
    builders — the two sub-policies map the same five-level vocabulary
    to the same wire URIs, so they must not drift apart.
    """
    if policy == "anyone":
        return [AS_PUBLIC]
    if policy == "followers":
        return [followers_uri if followers_uri else author_id]
    if policy == "mentioned":
        return list(dict.fromkeys([author_id, *(mentioned_ids or ())]))
    return [author_id]


def interaction_policy(
    policy: str,
    author_id: str,
    followers_uri: Optional[str] = None,
    mentioned_ids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """
    Build the FEP-044f ``interactionPolicy`` ``canQuote`` sub-policy for
    one of the five quote-policy levels.

    The wire mapping approximates the policy within what FEP-044f can
    express. Advertisement is advisory: a quote is only granted by the
    ``QuoteRequest``/``Accept`` exchange, which the receiving application
    decides.

    - ``anyone`` advertises ``as:Public``.
    - ``followers`` advertises the author's followers collection, falling
      back to the author when that URI is unknown.
    - ``mentioned`` pre-approves the author and each mentioned actor. No
      manual approval is advertised: the SDK has no review queue.
    - ``local`` and ``nobody`` pre-approve only the author. Same-domain
      restriction for ``local`` is enforced by the receiving application,
      not advertised.

    :param policy: One of :data:`QUOTE_POLICIES`.
    :param author_id: The actor ID (URL) of the quoted object's author.
    :param followers_uri: The author's followers collection URL, used
        only by the ``followers`` policy.
    :param mentioned_ids: Actor IDs mentioned by the quoted object, used
        only by the ``mentioned`` policy.
    :return: The ``interactionPolicy`` value as a JSON-LD dictionary.
    :raises ValueError: If ``policy`` is not in :data:`QUOTE_POLICIES`.
    """
    if policy not in QUOTE_POLICIES:
        raise ValueError(
            f"Unknown interaction policy {policy!r}; expected one of {QUOTE_POLICIES}"
        )
    return {
        "canQuote": {
            "automaticApproval": _automatic_approval(
                policy, author_id, followers_uri, mentioned_ids
            ),
            "manualApproval": [],
        }
    }


def reply_interaction_policy(
    policy: str,
    author_id: str,
    followers_uri: Optional[str] = None,
    mentioned_ids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """
    Build the ``interactionPolicy`` ``canReply`` sub-policy for one of
    the five quote-policy levels.

    Replies have no FEP-044f equivalent — the FEP covers only
    ``canQuote`` — so this follows GoToSocial's ``canReply`` vocabulary,
    which Bonfire and Catodon also emit. Advertisement is advisory: a
    reply is a plain ``Create`` activity, and the receiving application
    decides whether to store it.

    - ``anyone`` advertises ``as:Public``.
    - ``followers`` advertises the author's followers collection, falling
      back to the author when that URI is unknown.
    - ``mentioned`` pre-approves the author and each mentioned actor. No
      manual approval is advertised: the SDK has no review queue.
    - ``local`` and ``nobody`` pre-approve only the author. Same-domain
      restriction for ``local`` is enforced by the receiving application,
      not advertised.

    :param policy: One of :data:`QUOTE_POLICIES`.
    :param author_id: The actor ID (URL) of the replied-to object's author.
    :param followers_uri: The author's followers collection URL, used
        only by the ``followers`` policy.
    :param mentioned_ids: Actor IDs mentioned by the replied-to object,
        used only by the ``mentioned`` policy.
    :return: The ``canReply`` sub-policy as a JSON-LD dictionary.
    :raises ValueError: If ``policy`` is not in :data:`QUOTE_POLICIES`.
    """
    if policy not in QUOTE_POLICIES:
        raise ValueError(
            f"Unknown interaction policy {policy!r}; expected one of {QUOTE_POLICIES}"
        )
    return {
        "canReply": {
            "automaticApproval": _automatic_approval(
                policy, author_id, followers_uri, mentioned_ids
            ),
            "manualApproval": [],
        }
    }


#: FEP-044f ``interactionPolicy`` value allowing anyone to quote without
#: manual approval.  Mastodon reads ``canQuote`` to decide whether its
#: Quote action is enabled and whether an incoming quote needs a
#: ``QuoteAuthorization`` stamp to leave its pending state.
PUBLIC_QUOTE_POLICY: Dict[str, Any] = interaction_policy("anyone", "")


def quote_revocation_marker(authorization_id: str) -> Dict[str, Any]:
    """
    Build the tombstone stored in place of a revoked ``QuoteAuthorization``.

    Revocation must outlive the authorization document: while the stamp is
    deleted so it is no longer served, the storage adapters keep this
    marker under the authorization's own ID so a repeated ``QuoteRequest``
    for the same quoting post is refused instead of silently approved
    again. :func:`is_quote_revocation_marker` recognizes it.

    :param authorization_id: The ID (URL) of the revoked authorization.
    :return: The marker document.
    """
    return {"id": authorization_id, "type": "Tombstone"}


def is_quote_revocation_marker(doc: Any) -> bool:
    """
    Whether ``doc`` is a :func:`quote_revocation_marker` tombstone.

    :param doc: A stored document.
    :return: ``True`` when the document marks a revoked authorization.
    """
    return (
        isinstance(doc, dict)
        and doc.get("type") == "Tombstone"
        and isinstance(doc.get("id"), str)
    )


def extract_quote_target(obj_data: Dict[str, Any]) -> Optional[str]:
    """
    Extract the quoted object URL from an object, if present.

    Checks every spelling in :data:`QUOTE_FIELD_KEYS` — the FEP-0449
    ``quote`` field, the ``quoteUri``/``quoteUrl`` forms Fedibird,
    Akkoma and Mastodon emit, and Misskey's ``_misskey_quote``.

    :param obj_data: An ActivityStreams object mapping.
    :return: The quoted object URL, or ``None`` when absent.
    """
    for key in QUOTE_FIELD_KEYS:
        value = obj_data.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def set_quote_target(obj: Dict[str, Any], quoted_uri: str) -> Dict[str, Any]:
    """
    Stamp ``quoted_uri`` on ``obj`` under every recognized quote field.

    Emits all spellings in :data:`QUOTE_FIELD_KEYS` so FEP-0449,
    Mastodon, Fedibird, Akkoma and Misskey readers all recognize the
    quote.  Mutates and returns ``obj`` for chaining.

    :param obj: The object document to mark as a quote.
    :param quoted_uri: The URL of the object being quoted.
    :return: ``obj``.
    """
    for key in QUOTE_FIELD_KEYS:
        obj[key] = quoted_uri
    return obj


def allow_public_quotes(obj: Dict[str, Any]) -> Dict[str, Any]:
    """
    Stamp the public-quote ``interactionPolicy`` on an object document.

    Sets ``interactionPolicy`` to :func:`interaction_policy` output for
    the ``anyone`` policy — quoting allowed for everyone, without manual
    approval.  A fresh mapping is built on every call so callers may
    keep mutating ``obj`` without aliasing :data:`PUBLIC_QUOTE_POLICY`.
    Returns ``obj`` for chaining.

    :param obj: The object document to stamp.
    :return: ``obj``.
    """
    obj["interactionPolicy"] = interaction_policy("anyone", "")
    return obj


__all__ = [
    "FEP_044F_CONTEXT",
    "FEP_044F_TERMS",
    "PUBLIC_QUOTE_POLICY",
    "QUOTE_FIELD_KEYS",
    "QUOTE_POLICIES",
    "allow_public_quotes",
    "extract_quote_target",
    "interaction_policy",
    "is_quote_revocation_marker",
    "quote_revocation_marker",
    "reply_interaction_policy",
    "set_quote_target",
]
