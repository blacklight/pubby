"""
JSON-LD → RDF canonicalization (URDNA2015).

The building block for Linked-Data Signature (``RsaSignature2017``)
verification: the signed bytes are SHA-256 digests of the URDNA2015
canonical N-Quads form of the document and of its signature options.
This mirrors Mastodon's ``JsonLdHelper#canonicalize``
(``JSON::LD::API.toRdf`` + ``graph.dump(:normalize)``) and the Rust
SDK's ``pubby_sdk::jsonld`` module.

Remote contexts are fetched through :func:`pubby._http.guarded_get`
(with the same SSRF guards as every other fetch) and cached for the
process lifetime. The ``https://w3id.org/identity/v1`` context — the
one LD-signature options are interpreted against — is bundled: its
home (``web-payments.org``) is unreachable from a growing number of
networks, and the document has been frozen since 2016.
"""

import json
import logging
import threading
from pathlib import Path

from pyld import jsonld

from ._exceptions import ActivityPubError
from ._http import guarded_get

logger = logging.getLogger(__name__)

#: The context LD-signature options are canonicalized against.
IDENTITY_CONTEXT = "https://w3id.org/identity/v1"

#: The bundled ``identity/v1`` context document.
with (Path(__file__).parent / "contexts" / "identity-v1.jsonld").open(
    "r", encoding="utf-8"
) as _f:
    IDENTITY_CONTEXT_DOCUMENT = json.load(_f)

_CONTEXT_CACHE: dict = {}
_CONTEXT_CACHE_LOCK = threading.Lock()


def _load_document(url, options):
    """pyld document loader — bundled identity context, guarded GET
    for everything else, process-lifetime positive cache."""
    bare = url.rstrip("/")
    if bare in (IDENTITY_CONTEXT, IDENTITY_CONTEXT.replace("https", "http")):
        return {
            "document": dict(IDENTITY_CONTEXT_DOCUMENT),
            "documentUrl": url,
            "contextUrl": None,
        }
    with _CONTEXT_CACHE_LOCK:
        cached = _CONTEXT_CACHE.get(url)
    if cached is not None:
        return {
            "document": json.loads(json.dumps(cached)),
            "documentUrl": url,
            "contextUrl": None,
        }
    resp = guarded_get(
        url,
        headers={"Accept": "application/ld+json"},
        timeout=15,
    )
    if resp.status_code != 200:
        raise jsonld.JsonLdError(
            "Could not retrieve a JSON-LD document from the URL.",
            "jsonld.LoadDocumentError",
            code="loading document failed",
            details={"url": url},
        )
    try:
        document = resp.json()
    except ValueError as e:
        raise jsonld.JsonLdError(
            "Could not retrieve a JSON-LD document from the URL.",
            "jsonld.LoadDocumentError",
            code="loading document failed",
            details={"url": url},
        ) from e
    with _CONTEXT_CACHE_LOCK:
        _CONTEXT_CACHE[url] = document
    return {
        "document": json.loads(json.dumps(document)),
        "documentUrl": url,
        "contextUrl": None,
    }


jsonld.set_document_loader(_load_document)


def canonicalize(value) -> str:
    """
    Serialize a JSON-LD document (dict) to its URDNA2015 canonical
    N-Quads form.

    Raises :class:`ActivityPubError` when the document cannot be
    processed (unreachable context, unsupported JSON-LD feature).
    """
    try:
        return jsonld.normalize(
            value, {"algorithm": "URDNA2015", "format": "application/n-quads"}
        )
    except jsonld.JsonLdError as e:
        raise ActivityPubError(f"JSON-LD canonicalization failed: {e}") from e


def preseed_context(url: str, document) -> None:
    """
    Pre-seed the context cache — for hosts that pin contexts, and for
    offline tests.
    """
    with _CONTEXT_CACHE_LOCK:
        _CONTEXT_CACHE[url] = json.loads(json.dumps(document))
