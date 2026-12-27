# Changelog

All notable changes to this project will be documented in this file.

## Unreleased

### Added

- `build_follow_activity()` builder (Python and Rust `pubby-sdk`,
  module-level and on the outbox handler): builds the outbound `Follow`
  for actor follows, Tier-A collection follows and relay subscriptions
  (FEP-ae0c) — `object` may be a remote actor URI, a collection URI or
  the Public pseudo-collection URI; `to` defaults to the followed URI,
  pass an empty list for the Mastodon relay form. Undo a subscription
  with the existing `build_undo_activity()`.

## 0.7.11

### Added

- `quotes`: `reply_interaction_policy()` builds the
  `interactionPolicy.canReply` sub-policy (GoToSocial's reply vocabulary,
  which Bonfire and Catodon also emit) for the same five policy levels
  as `interaction_policy()`, with the same URI mapping. Replies are
  plain `Create` activities with no FEP-044f handshake, so advertisement
  is advisory and enforcement is the application's job. Available in
  both the Python and Rust (`pubby-sdk`) SDKs.

## 0.7.10

### Fixed
- `rust`: Implement `FromStr` alongside `TryFrom` for the string enums,
  satisfying clippy 1.101's `try_from_instead_of_from_str` lint without
  breaking the existing `try_from` API
  ([`8a30817`](https://git.platypush.tech/blacklight/pubby/commit/8a308172a871267bae3ad458e9aacaa035361726)).

## 0.7.9

### Fixed
- `tests`: Regenerate the parity fixture's LD-signature proofs with a
  10-year expiry — the previous ones expired on 2026-12-17, making
  `ld_signature_valid` fail everywhere
  ([`b748632`](https://git.platypush.tech/blacklight/pubby/commit/b7486326f031e7a86ed21d1191fd29d7e0e3a186)).

## 0.7.8

### Added

- `quotes`: FEP-044f quote-policy vocabulary — `interaction_policy()`
  builds the `interactionPolicy.canQuote` sub-policy for the five
  policy levels `anyone`/`followers`/`local`/`mentioned`/`nobody`
  (`QUOTE_POLICIES`), in both the Python and the Rust SDK;
  `allow_public_quotes` is a wrapper over `interaction_policy`
  with unchanged output. `local` is advertised like `nobody`
  (author-only automatic approval) and `mentioned` pre-approves the
  author plus the mentioned actors (`mentioned_ids=`) with no manual
  approval; neither advertises `as:Public`. Mastodon sends a
  `QuoteRequest` for every remote quote, so both are enforced in the
  `quote_policy` callback.
- `handlers`: a `quote_policy` callback on `ActivityPubHandler` /
  `InboxProcessor` (both SDKs) decides inbound `QuoteRequest`s per
  object — called with
  `(quoted_object_uri, quoting_object_uri, requester_actor_id)`,
  returning approve, reject, or `None` to defer to the
  `auto_approve_quotes` default; a rejection answers with a
  `Reject(QuoteRequest)` built by the new `build_quote_reject_activity`
  helper, and no `QuoteAuthorization` is stored. A callback that raises
  or returns an unknown value sends no answer, so a policy failure never
  grants a quote.
- `handlers`: `revoke_quote_authorization()` (both SDKs) revokes an
  issued `QuoteAuthorization` — the stored authorization is removed, its
  cached document invalidated, and a `Delete` naming only its ID is
  delivered to the quoting author (`build_quote_revoke_activity`),
  plus any `extra_recipients` likely to have accessed the quote post.
  The revocation is recorded in storage, so a repeated request for the
  same quoting post is refused instead of approved again;
  `clear_quote_revoked()` lets the author accept it again. Calling it
  again on an already-revoked authorization resends the `Delete`, so a
  failed delivery can be retried.
- `handlers`: `on_quote_rejected` and `on_quote_revoked` callbacks (both
  SDKs) report a remote author's `Reject` of a quote request this actor
  sent and a `Delete` revoking an authorization it issued, so the
  application can update its own quote records. The rejection must name
  this actor as the request's requester and carry a non-empty
  instrument.
- `handlers`: approved `QuoteRequest`s are idempotent — the
  `QuoteAuthorization` ID is derived with UUIDv5 from the
  `(quoting, quoted)` pair (`quote_authorization_id`), so a redelivered
  or repeated request resolves to the same stamp instead of minting a
  second valid authorization for the same quote. This applies to
  approvals made after upgrading: stamps issued by earlier versions
  keep their random IDs, so a redelivered request after the upgrade
  creates a second stamp for a pre-upgrade quote — applications that
  revoke quotes should revoke every stored stamp for the quote.
- `storage`: quote-authorization state on the storage API (both SDKs) —
  `store_quote_authorization()`, `get_quote_authorization()`,
  `delete_quote_authorization()`, `mark_quote_revoked()`,
  `is_quote_revoked()` and `clear_quote_revoked()`, with file and SQL
  adapter implementations. The base `delete_quote_authorization()` and
  `mark_quote_revoked()` defaults raise `NotImplementedError`, so
  backends without them fail loudly on revocation instead of keeping
  the quote valid or forgetting it; `is_quote_revoked()` and
  `clear_quote_revoked()` default to `False`. Revocations are kept as
  tombstones (`quote_revocation_marker`) under the authorization's own
  ID; the SQL adapters keep them out of the outbox listing, record the
  marker and delete the authorization in one transaction, and create
  the revocation table (`ap_quote_revocations`) by default via
  `init_db_storage` (pass `quote_revocations_table=None` to disable
  revocation tracking). The file adapters refuse to overwrite a
  tombstone, and a re-delivered `QuoteRequest` that races the author's
  revocation is answered with a `Reject` — a redelivered approval can
  no longer resurrect a revoked quote.
  > **Upgrading (SQL, `create_tables=False`).** The storage now queries
  > `ap_quote_revocations` on every stamp lookup, so a host-managed
  > schema must add the table before upgrading:
  > `authorization_id` (string, primary key), `authorization_data`
  > (JSON), `created_at` (datetime) — or pass
  > `quote_revocations_table=None`, which keeps serving stamps but makes
  > revocation raise `NotImplementedError`.
- `outbox`: `deliver_addressed()` now uses the same delivery dispatch as
  `publish()` — the custom `deliver` hook when configured, else the
  background thread, else the blocking fan-out — so protocol messages
  such as a revoking `Delete` reach the application's delivery queue.

### Fixed

- `handlers`: a `QuoteRequest` is only answered when its quoting post
  (`instrument`) is attributed to the requester (any `attributedTo`
  form — string, dict or list), lives on the requester's host and quotes
  the requested object. A bare-URI instrument is dereferenced only after
  its host is checked, so a request is never fetched from a foreign
  server. Before this, an allowed requester could obtain an
  authorization for a post written by someone else.

## 0.7.7

### Fixed

- `crypto`: Dual-signed activities (an LD-Signature and a FEP-8b32
  integrity proof on the same document, the Hubzilla style) now
  verify — each embedded proof covers the bare activity, so the other
  proof member is stripped before verification, as Mastodon does; the
  proof's own `@context` is also handled per VC-DI-EdDSA §4.2
  ([`e2ceddd`](https://git.platypush.tech/blacklight/pubby/commit/e2cedddedceb8ddfd483318df5da40c08e665dd9)).

## 0.7.6

### Fixed

- `crypto`: LD-Signatures whose `creator` is the bare actor URL (no
  `#main-key` fragment — the PeerTube and Wafrn signing style) now
  resolve to the actor's main key instead of being rejected as
  "not owned", matching Mastodon's fragment-less `keyId` resolution;
  forwarded PeerTube and Wafrn content is no longer dropped
  ([`4d29f45`](https://git.platypush.tech/blacklight/pubby/commit/4d29f455b7949a64e33a083b20365877088c45b1)).

## 0.7.5

### Fixed

- `crypto`: Proof-verification errors now include the proof creator key ID (or
  verification method) and the claimed actor, making rejected forwarded
  activities easier to diagnose (spoofing vs canonicalization differences).

## 0.7.3

### Added

- **Embedded activity proofs — forwarded activities are now accepted**
  (both the Python and the Rust SDK, kept in parity by a new shared
  `proof_verification` fixture). An HTTP signature proves *who
  delivered* an activity; when the delivering key owner differs from
  `activity.actor`, the delivery is a *forward* — Mastodon re-delivers
  replies to local posts and boosts signed with the local account's
  key. Those deliveries were previously rejected outright, silently
  dropping a large share of federation content. They are now accepted
  when the activity carries an embedded proof made by the claimed
  actor:

  - **LD-Signature** (`RsaSignature2017`) — verified through URDNA2015
    canonicalization (new `pubby.jsonld` module / `pubby_sdk::jsonld`,
    built on `pyld` and the `json-ld` + `rdf-canon` crates
    respectively) against the `https://w3id.org/identity/v1` context,
    which is now **bundled** in both SDKs: its origin
    (`web-payments.org`) is unreachable from a growing number of
    networks and the document has been frozen since 2016. Validated
    byte-for-byte against real Mastodon signatures.
  - **FEP-8b32 Object Integrity Proof** (`eddsa-jcs-2022`) — Ed25519
    over RFC 8785 JCS canonicalizations (new `jcs` module in the Rust
    SDK, the `jcs` package on the Python side), with Multikey
    (`publicKeyMultibase`) key resolution across `publicKey`,
    `additionalPublicKeys`, `assertionMethod`, `authentication` and
    `verificationMethod`. `mldsa44-jcs-2024` is recognized but not
    supported. Validated against real Hubzilla/fedizen proofs.

  In both cases the proof's key must be advertised by the claimed
  actor's document — the same anti-spoofing bar the direct-delivery
  path applies — so a forwarder cannot attribute an activity to an
  actor it does not control. Forwarded activities without a
  verifiable embedded proof are still rejected.

  New API: `pubby.crypto.verify_embedded_proof()` /
  `verify_ld_signature()` / `verify_integrity_proof()` /
  `sign_ld_signature()` / `sign_integrity_proof()` (Python),
  `pubby_sdk::crypto::proofs::*` (Rust).

### Changed

- `pyld` and `jcs` are new Python SDK dependencies; `json-ld`,
  `rdf-canon` and `oxrdf` are new Rust SDK dependencies.

## 0.7.1

### Fixed

- Remote document and actor fetches now send exactly
  `Accept: application/activity+json` in both SDKs. Some ActivityPub
  implementations — notably Lemmy — do not parse multi-type Accept headers
  correctly and return their HTML frontend instead of the requested object.

## 0.7.0

### Added

- **Threadiverse federation primitives** (FEP-1b12, both the Python and
  the Rust SDK, kept in parity by new shared fixtures):

  - `Object.audience` and `Activity.audience` — the ActivityStreams
    `audience` property. String, list and `{"id": …}` reference forms
    are accepted on input; emission is canonical: a single value is a
    plain JSON string (the shape Lemmy expects for `Page.audience` —
    a one-element array would be rejected there), several values an
    array, no value no key.
  - `ActorConfig.attributed_to` and `ActorConfig.discoverable` — the
    actor document can now advertise an `attributedTo` moderators
    collection (FEP-1b12 group actors) and control `discoverable`
    instead of the previously hardcoded `true`. `Actor` also round-trips
    `attributedTo` on parse/emit.
  - `build_announce_activity_nested` — build an `Announce` wrapping a
    full inner object or activity verbatim (the FEP-1b12 group-
    federation form `Announce{Create{Page}}`).
  - `Dislike` — first-class support mirroring `Like`: `Dislike` in
    `ActivityType`/`InteractionType`, `build_dislike_activity`, inbox
    handling (`_handle_dislike`/`handle_dislike`), `Undo{Dislike}`, and
    a `downvotes` counter in the rendered interactions summary (only
    shown when at least one dislike exists, so hosts that never
    receive one don't gain a permanent `👎 0` in the summary line).
  - Inbound `Announce` of a nested activity: `Announce{Create{…}}` now
    stores the boost against the inner *object* instead of the wrapping
    `Create` activity. Nested activities (`Update`, `Delete`, `Like`,
    `Block`, … — matched against the full ActivityStreams activity
    vocabulary, or anything carrying both `actor` and `object`) produce
    no interaction and no callback — a nested activity is unsigned by
    its claimed actor, so dispatching it would let the announcer
    impersonate third parties; authority checks belong to the host.
    Bare embedded objects keep the previous behavior even for types the
    SDK does not enumerate (`Question`, `Document`, `Person`, …).

- **Shared Rust/Python parity fixtures** under `tests/fixtures/parity/`,
  iterated by both `tests/python/test_parity.py` and
  `tests/rust/tests/parity.rs`; a case handled by only one harness fails
  CI. The Python-written file-storage fixture read by the Rust suite now
  also covers a `dislike` interaction.

- `pubby.storage.adapters.db.upgrade_interaction_type(engine)` — adds
  the `DISLIKE` label to the PostgreSQL `interaction_type` enum
  (autocommit, idempotent, no-op on other dialects, skipped with a
  warning when the enum type is absent — e.g. host-managed schemas —
  or when the connecting role doesn't own it).
  `init_db_storage(create_tables=True)` runs it automatically. The
  PostgreSQL upgrade tests run in CI against a service container.

### Upgrade notes

- **PostgreSQL databases created before this release** need the
  `interaction_type` enum upgrade before `dislike` interactions can be
  stored — SQLAlchemy's `create_all` never alters an existing enum.
  `init_db_storage(create_tables=True)` performs the upgrade
  automatically; applications passing `create_tables=False` that manage
  their own migrations must replicate
  `ALTER TYPE interaction_type ADD VALUE IF NOT EXISTS 'DISLIKE'`
  (or call `upgrade_interaction_type(engine)`) themselves. SQLite and
  file storage are unaffected. When several workers boot concurrently
  against the same database, each may run the idempotent `ALTER TYPE`
  at startup — harmless, but it can queue briefly behind other lock
  holders.

## 0.6.19

### Fixed

- Inbound RFC 9421 signature verification now accepts signatures that
  bind the request target with `@target-uri` (or `@scheme`/`@request-target`)
  instead of requiring the `@authority` + `@path` pair. Some senders —
  e.g. tags.pub's activitypub-bot — sign the full target URI. Verification
  tries both `https` and `http` schemes for these components since the
  inbound handler cannot independently observe the request scheme.

## 0.6.18

### Fixed

- Inbound HTTP signature verification now accepts `keyId` values that
  point at a standalone `CryptographicKey` document (e.g. tags.pub's
  `…/publickey` URLs) instead of `actor#main-key`. The fetched document's
  top-level `publicKeyPem` is used directly; actor binding is still
  enforced by requiring the claimed actor's document to advertise the
  `keyId`.

## 0.6.17

### Fixed

- Rust SDK: PEM loading now re-wraps base64 bodies to 64 columns before
  parsing. `publicKeyPem` documents with non-canonical wrapping — e.g.
  BirdsiteLive's 72-column keys — no longer fail inbound signature
  verification.

## 0.6.16

### Changed

- Directed deliveries (activities addressed to specific actors via
  `to`/`cc`, and the `client` inbox-resolution helpers) now prefer the
  actor's required `inbox` endpoint over the optional
  `endpoints.sharedInbox`. Some implementations only partially support
  their shared inbox — e.g. BirdsiteLive (bird.makeup) silently drops
  `Follow`/`Undo` delivered there. Follower fan-out still prefers shared
  inboxes to keep delivery volume low.

## 0.6.15

### Fixed

- Rust SDK (axum adapter): `dispatch`/`dispatch_multi` are synchronous and
  may perform blocking `ureq` fetches; the axum routes now run them on the
  tokio blocking pool (`spawn_blocking`) instead of occupying a runtime
  worker thread, which could starve the runtime under concurrent remote
  fetches. Calls fall back to inline execution when no tokio runtime is
  present (e.g. `futures::executor` in tests).
- Python SDK (Tornado adapters): handlers ran the synchronous
  `ActivityPubHandler`/storage work directly on the IOLoop thread, stalling
  every connection during remote fetches. Handler bodies now offload
  blocking work to the default executor via `run_in_executor`.

## 0.6.14

### Added

- RFC 9421 HTTP Message Signatures (Rust SDK): `crypto::rfc9421` signs
  requests with `rsa-v1_5-sha256` (`Signature-Input`, `Signature`,
  `Content-Digest` for bodies) and verifies them, checking the covered
  components, `created`/`expires` and the digest. Inbound verification
  detects RFC 9421 requests from `Signature-Input` and accepts them on the
  inbox, fetch-authorization and actor-fetch paths alongside draft-cavage.
- `HandlerOptions.signature_scheme` / `ResolveInboxOptions.signature_scheme`
  / `FollowResponseOptions.signature_scheme` and `crypto::sign_outgoing()`
  select the outbound format (`SignatureScheme::DraftCavage` by default,
  or `SignatureScheme::Rfc9421`).
- RFC 9421 HTTP Message Signatures (Python SDK): `pubby.crypto` gains
  `SignatureScheme`, `sign_request_rfc9421()`, `verify_request_rfc9421()`,
  `parse_signatures_rfc9421()` and `build_content_digest()`, with the same
  behaviour as the Rust SDK. `ActivityPubHandler`, `InboxProcessor`,
  `OutboxProcessor`, `deliver_activity()` and `resolve_actor_inbox()` accept
  a `signature_scheme` keyword (default `"draft-cavage"`, so existing callers
  are unaffected). Inbound verification detects RFC 9421 requests in both SDKs.
- Ed25519 (`alg="ed25519"`) RFC 9421 signatures in both SDKs: verification
  accepts Ed25519 keys published as SPKI PEM (`publicKeyPem`), checking
  `alg` against the key type. Signing with an Ed25519 key is available
  through `sign_request_ed25519()` (Rust) and `sign_request_rfc9421()`
  with an `Ed25519PrivateKey` (Python). Handlers keep their RSA key unless
  an Ed25519 key is configured (see below).
- Per-actor Ed25519 keys in both SDKs: `ed25519_private_key` (Python) and
  `HandlerOptions.ed25519_key` (Rust) attach an Ed25519 key to an actor. It is
  advertised in `additionalPublicKeys` (`<actor_id>#ed25519-key`), used to
  sign RFC 9421 deliveries and actor fetches when `signature_scheme` is
  `rfc9421`, and found by `keyId` on inbound verification (both `publicKey`
  and `additionalPublicKeys` are searched). Draft-cavage stays RSA-only.
  Python: `ActivityPubHandler`, `InboxProcessor`, `OutboxProcessor`,
  `deliver_activity()` and `resolve_actor_inbox()` gain keyword arguments with
  defaults, so existing callers are unaffected. Rust: `deliver_activity()`
  takes an `ed25519` identity argument after `scheme`, and `sign_outgoing()`
  takes an `ed25519` argument.

### Changed

- Rust: `handlers::outbox::deliver_activity()` takes a trailing
  `scheme: SignatureScheme` argument.

## 0.6.13

### Fixed

- `InboxProcessor` (Python and Rust SDK): incoming `QuoteRequest`
  activities quoting a non-local object are now ignored instead of being
  auto-approved — the issued `QuoteAuthorization` is attributed to the
  processing actor, which is only valid when that actor authored the
  quoted post. Approvals for remote objects produced authorizations
  remote verifiers (e.g. Mastodon) reject, leaving quotes pending.

## 0.6.12

### Fixed

- `dispatch_multi` (Rust): a per-actor GET requested with a username
  casing different from the actor's canonical one (e.g. after a
  case-only rename) now serves the actor document under the requested
  actor id — every self-reference rewritten — with `movedTo` pointing
  at the canonical actor. Previously the document kept the canonical
  `id`, which remote servers reject as a mismatched id, leaving stale
  pre-rename actor records frozen forever.
- `MultiActorHandler.actor_document(username)` (Rust and Python): new
  method returning the actor document for a requested username. When
  the casing differs from the actor's canonical one (e.g. after a
  case-only rename), the document is served under the requested actor
  id — every self-reference rewritten — with `movedTo` pointing at the
  canonical actor, so remotes migrate the stale record instead of
  rejecting it as a mismatched id. `dispatch_multi` now routes its
  per-actor GET through it; Python applications serving per-user actor
  documents should do the same (the bundled adapters only serve the
  instance actor).

## 0.6.11

### Added

- `Object` now accepts `replies`, `likes`, `shares` and `quotes` fields
  (collection URL string or `Collection`/`OrderedCollection` reference),
  emitted verbatim in `to_dict()` and round-tripped through `build()`.
  These let applications advertise an object's interaction collections
  so remote servers can discover replies/likes/boosts/quotes.

## 0.6.10

### Added

- `HttpResponse.headers` + `HttpResponse.header(name)` (Rust): response
  headers are now collected into a lowercased `HashMap` with
  comma-joined duplicate fields, exposing `Link` pagination and
  `Retry-After`/rate-limit signals to consumers. Mirrors the Python
  side, where `requests.Response.headers` was already available.

## 0.6.9

### Changed

- `render_post_html` / `render_bio_html` (Rust and Python): hashtag
  names now follow Mastodon's `Tag::HASHTAG_NAME_PAT` — Unicode
  letters, combining marks, digits and `_` in any script (umlauts,
  accents, CJK, Arabic, Indic), `·`/`・`/ZWNJ/ZWJ as mid-tag
  separators, and the fullwidth `＃` marker. The ASCII-only pattern
  previously truncated `#Scheinkünstler` at the `ü`. A letter is still
  required (`#123` stays text) and names start/end on a word char.

## 0.6.8

### Added

- `ActorConfig.tag` / `Actor.tag` (Rust and Python): actor `tag` entries
  (`Hashtag`, `Emoji`, …) are emitted on the actor document and parsed
  back by `Actor.from_json`/`build`. Mastodon renders remote-profile
  custom emojis and indexes bio hashtags from this array.

### Changed

- **Breaking** — `render_bio_html` (Rust and Python): takes a
  `hashtag_url` callback (same contract as `render_post_html`) and
  returns `RenderedContent` instead of a bare HTML string. Hashtag
  anchors in actor `summary` now carry absolute URLs — relative
  `/tags/{name}` links were silently stripped by Mastodon's remote
  sanitizer. Callers should emit `summary = render_bio_html(bio,
  hashtag_url).html` and advertise `tag = build_hashtag_tags(rendered.
  hashtags, hashtag_url)` on the actor config.

## 0.6.7

### Added

- `ActorConfig.image_url` (Rust and Python): banner/header image URL
  emitted as `image` on the actor document — Mastodon-style profile
  banners now federate. `Actor.from_json`/`from_dict` also parse
  inbound `image` values, and the Mastodon-compatible API maps it to
  `header`/`header_static`.

### Fixed

- Minor LINT/style fixes.

## 0.6.6

### Added

- `content` (Rust) / `content` (Python): `render_bio_html` now linkifies
  `#hashtags` to `/tags/{name}` (`rel="tag"`) and `@user@domain` handles
  to `https://{domain}/@{user}`, matching Mastodon's `summary`
  serialization. Bare URLs still become scheme-less anchors and all
  other text stays HTML-escaped.

## 0.6.5

### Fixed

- This is a minor patch release that addresses a format warning that prevented
  the cargo release.

## 0.6.4

### Fixed

- `http` (Rust) / `_http` (Python): redirect hops recompute `Host`
  and drop `Signature`/`Authorization` when the origin changes.
  Replaying the signed-fetch headers verbatim sent the previous
  hop's authority to the redirect target — canonical-domain
  redirects (web permalink → AP domain) looped until the hop budget
  ran out — and leaked the request signature to a different domain.

## 0.6.3

### Added

- `http` (Rust): `HttpResponse::final_url` reports the URL the
  response was actually served from — the last redirect hop for
  `HttpClient::get`, or the request URL when no redirect was followed.
  Lets consumers verify a fetched object's `id` against the effective
  serving origin, covering domain-split servers that redirect web
  permalinks to their canonical ActivityPub domain.

### Changed

- `client`/`webfinger` (Python): `resolve_actor_inbox` and
  `resolve_actor_url` fetch through `guarded_get`, giving outbound
  requests the same per-hop-validated redirect handling as the Rust
  client; the response `url` attribute is the effective
  (post-redirect) URL. `guarded_get` detects redirects by status
  range like the Rust client and forwards extra kwargs (e.g.
  `params`) to the session.

## 0.6.2

### Fixed

- `crypto` (Rust): `load_public_key`/`load_private_key` normalize the
  PEM envelope before parsing — line endings become LF and anything
  outside the first `BEGIN`/`END` block is dropped. Fixes HTTP
  signature verification against actors whose `publicKeyPem` the
  strict RFC 7468 parser rejects (e.g. Akkoma appends a trailing
  blank line).

## 0.6.1

### Added

- `http` (Rust): `HttpClient::max_body_bytes` builder-style setter to
  override the per-client response body cap (default `MAX_BODY_BYTES`,
  16 MiB) for callers fetching bulk remote media; all in-crate callers
  keep the default
  ([`06ec880`](https://git.platypush.tech/blacklight/pubby/commit/06ec880c4d3068269031bb7cd4d079870b38ab05)).

## 0.6.0

### Added

- `ActorConfig` gains optional `inbox_path`/`outbox_path`/
  `followers_path`/`following_path` fields (both SDKs): multi-actor
  hosts advertise per-actor endpoint URLs in actor documents; defaults
  keep the `/ap/*` routes unchanged for single-actor deployments.
- Storage: `get_following(actor_id, limit, offset)` with an
  empty-default implementation on the trait/ABC — backends tracking
  outbound follows override it, and `get_following_collection()`
  renders the results.
- WebFinger accepts URL resources: `get_webfinger_response` and
  `is_valid_webfinger_resource` resolve the actor document URL (and the
  configured profile `url`) in addition to `acct:` URIs, single- and
  multi-actor alike.
- Rust: `InboxOptions` + `InboxProcessor::with_options` group the
  processor's constructor parameters; `InboxProcessor::new` delegates
  to it and remains for compatibility.
- `get_outbox_collection_for_actor` (both SDKs) building an outbox
  `OrderedCollection` scoped to a single actor.

### Fixed

- `ActivityPubHandler::get_outbox` now returns only the configured
  actor's activities via `get_activities_for_actor` — under
  `dispatch_multi`, `{tpl}/outbox` no longer leaks other local actors'
  activities. Single-actor output is unchanged.

## 0.5.1

### Changed

- Minor LINT/style fixes.

## 0.5.0

### Added

- Multi-actor deployments: `MultiActorHandler` + `ActorResolver` with
  per-username actor resolution, `dispatch_multi` and
  `activitypub_router_multi` (Rust) / `pubby.handlers.MultiActorHandler`
  (Python). Actor path templates (e.g. `/ap/users/{username}`) drive
  per-actor actor/outbox/followers/following/liked/featured/activities
  routes plus a shared inbox that resolves the addressed actor.
- Authorized-fetch mode: `DispatchOptions::authorized_fetch` /
  `activitypub_router(..., authorized_fetch)` require a valid HTTP
  signature on AP dereference GET routes; `/.well-known` and `/nodeinfo`
  endpoints stay unsigned.
- `/.well-known/host-meta` (XRD) and `/.well-known/host-meta.json` (JRD)
  endpoints via `build_host_meta`/`build_host_meta_xrd`.
- Inbox: native `Accept`/`Reject` of this actor's outbound `Follow`s
  (settles pending requests, fires `on_follow_response`), plus the
  `on_activity` hook (`ActivityDisposition::Handled`/`PassThrough`) that
  runs before built-in dispatch on every verified activity.
- Outbox: `on_delivery_result` callback receiving a `DeliveryOutcome`
  per delivery attempt (observe-only seam for delivery ledgers);
  `DeliveryContext::deliver_status` returns the HTTP status.
- Storage: `get_activities_for_actor(actor_id, limit, offset)` with a
  filtering default implementation on the trait/ABC.
- NodeInfo: `nodeinfo_stats` handler option (`NodeInfoStats`) supplying
  real usage numbers instead of the hardcoded single-user report.
- Model: optional `liked`/`featured`/`movedTo`/`alsoKnownAs` on `Actor`
  and `ActorConfig` (both SDKs).
- Cache: per-actor key helpers (`actor_document_key_for`,
  `followers_key_for`, `following_key_for`, `outbox_key_for`,
  `document_key_for` in Rust; keyword args on the Python equivalents)
  and `RedisDocumentStore::with_prefix`.
- HTTP: `HttpClient::new_relaxed`/`allow_private_targets` on the Rust
  client and `HandlerOptions::allow_private_targets` — loopback/private
  targets for development and tests only.

### Security

- Python: outbound federation fetches now reject unsafe targets
  (loopback/private/link-local IP literals, `localhost`, `*.local`,
  `*.internal`, `*.lan`, cloud metadata hosts) via
  `pubby._http.is_safe_outbound_url`, matching the Rust SDK's guard;
  `resolve_actor_inbox` accepts `allow_private_targets` for tests.

## 0.4.3

### Fixed

- Make the Rust Python-fixture compatibility test independent of cache age so
  the checked-in actor fixture does not expire during CI.

## 0.4.2

### Fixed

- Isolate release-version tests from the repository changelog so builds still
  pass after a release consumes the `0.4.2` heading.

## 0.4.1

### Fixed

- Keep Python and Rust release versions synchronized with bumpversion,
  including the `pubby-sdk` lockfile entry; align the Rust crate with Python
  at `0.4.0`.

## 0.4.0

### Added

- **Rust SDK** (`src/rust`, published as the `pubby-sdk` crate) — a
  feature-parity Rust implementation of the Pubby API: data model and
  enums, RSA key management and draft-cavage HTTP Signatures, inbox and
  outbox processing, `ActivityPubHandler` facade, WebFinger and
  NodeInfo, file-based storage (byte-compatible with the Python layout,
  schema v4) and a SQLite adapter, document cache with single-flight
  request coalescing (in-memory + Redis backends), content renderers,
  quote support (FEP-044f), Mastodon-compatible API, a framework-agnostic
  `server::dispatch` core and an `axum` adapter. Cargo features: `db`,
  `redis`, `axum`, `async`.
- `tests/rust` — integration tests for the Rust crate.
- `.github/workflows/publish-crates.yml` — crates.io publishing on `v*`
  tags, authenticated with the `CI CRATES_TOKEN` secret.
- CI `rust` job in `build.yml` running `cargo fmt --check`,
  `cargo clippy -D warnings` and `cargo test` across the workspace.

### Changed

- Python tests moved from `tests/` to `tests/python/` (imports updated
  to `tests.python.conftest`); pytest/Makefile/CI updated accordingly.

### Fixed (Rust SDK hardening pass)

- `render`: three XSS vectors closed — `safe_url` output is now
  auto-escaped and rejects quote/whitespace/angle-bracket injection in
  URLs; `sanitize_html` HTML-entity-decodes `href` values before scheme
  validation (blocks `jav&#x61;script:`-style smuggling) and rejects
  protocol-relative URLs; custom templates now get HTML autoescape
  (`select_autoescape(default_for_string=True)` parity).
- `cache`: fixed a lost-wakeup race in `get_or_render` waiters, the
  generation-counter race letting invalidated results be re-cached, the
  Redis TTL overstatement (`set_ex` now takes the correct relative
  expiry), `Duration::from_secs_f64` panics on negative/NaN
  `wait_timeout`, and `Vec<u8>` payloads now survive Redis round-trips.
  `CachedResponse` bodies/ETags now match Python (`json.dumps` +
  SHA-1), and `get_or_render_async` is implemented behind the `async`
  feature.
- `HandlerOptions::default()` now matches the Python constructor
  defaults (`http_timeout=15`, `max_retries=3`,
  `max_delivery_workers=10`, `auto_approve_quotes`,
  `async_delivery`, `software_name="pubby"`).
- `inbox`: direct-mention interactions now key to the local actor (not
  the remote object's own URL); follow-target locality compares the
  full `netloc` (host + port) so same-host different-port instances are
  not treated as local; embedded `actor` objects in activities resolve
  to their `id`.
- `attribution`: strict attribution no longer lets falsy-but-nonempty
  `attributedTo` scalars (`false`, `0`, `0.0`) bypass validation.
- `crypto`/`http`: HTTP signature verification now requires a signed,
  matching `Digest` when a body is present and rejects requests whose
  signed `Date` is outside a 5-minute window; `is_safe_outbound_url`
  guards outbound fetches against loopback/link-local/private/CGNAT
  targets and redirects are followed manually with per-hop validation;
  PKCS#1 keys are accepted alongside PKCS#8; generated private-key
  files are created with `0600` atomically.
- `storage`: file-storage writes now emit `ensure_ascii`, `indent=2`
  JSON byte-compatible with Python, index files are written
  atomically, writes are fsynced, and locks are striped instead of an
  unbounded per-path map; the SQLite adapter uses the Python column
  names (`meta`, `mentioned_actor_url`), enforces the
  `uix_actor_resource_type_object` UNIQUE constraint, and stores quote
  authorizations in the `activities` table.
- `server`/`axum`: storage failures surface as 500s instead of 404/200
  fallthroughs, axum uses `OriginalUri` for the signature
  `(request-target)` and `ConnectInfo` for rate-limit buckets, inbox
  bodies are size-capped, NodeInfo `/2.0`, `/2.0.json` and `/2.1.json`
  aliases are registered, an empty WebFinger `resource` returns 400,
  `only_media` is coerced case-insensitively, and `MastodonAPI` accepts
  the Python constructor overrides (`title`, `description`,
  `contact_email`, `software_name`, `software_version`).
- `model`: `dt_to_iso` omits the fraction for whole seconds (Python
  `isoformat` parity), `parse_dt` handles negative fractional
  timestamps correctly, `Interaction::from_json` rejects unknown
  type/status values instead of silently coercing them, and
  `format_duration` errors on non-finite input.
- `storage/db`: `get_interactions_mentioning` referenced the renamed
  `actor_url` column (regression from the schema-parity fix) — now uses
  `mentioned_actor_url` and is covered by the SQLite storage test.
- `http`/`webfinger`: outbound URL validation now also covers the
  *initial* request target — `HttpClient::get`/`post` and
  `resolve_actor_url` reject loopback/private/link-local/unsafe hosts
  before the first request, not just redirect hops.

## 0.3.13

### Added

- `pubby.content`: `property_value_attachment(..., render_html=False)`
  emits the bare URL as `value` instead of a `rel="me"` HTML anchor —
  the shape Funkwhale emits and the only one its `AttachmentSerializer`
  (`value` as `URLField`) accepts on actor documents up to 2.0.x.
## 0.3.12

### Added

- `pubby.content`: `parse_duration` — the inverse of `format_duration`,
  parses `xsd:duration` dayTime strings (`PnDTnHnMnS`) into seconds; also
  accepts bare int/float/numeric-string seconds for legacy producers.
- `pubby.collections`: `OrderedCollection` document helpers —
  `ordered_collection` builds a flat collection document;
  `ordered_collection_index`/`ordered_collection_page` build the index +
  `?page=N` page pair (`first`/`last`/`next`/`prev`/`partOf`) for paged
  collections such as outboxes.

### Changed

- `ActivityPubHandler.get_followers_collection` and
  `get_following_collection` now build their documents through
  `pubby.collections.ordered_collection` (same wire shape).

## 0.3.11

### Added

- `pubby.cache`: `DocumentCache` — a short-TTL dereference-document cache
  with single-flight request coalescing (`get_or_render` for threads,
  `get_or_render_async` for asyncio). When a post is boosted, hundreds of
  remote instances dereference the same actor/object/collection URLs at
  once; the cache folds concurrent fetches of a key into one render,
  caches `None` misses briefly, serves slightly expired entries when a
  re-render fails (`stale_factor`, stale-if-error) and guarantees an
  invalidation landing mid-render is not re-populated by stale data
  (generation guard). Cache keys are tuples — prefix/segment invalidation
  is element-exact, unlike flat `a:b:c` strings.
- `DocumentStore` backends for `DocumentCache`: `InMemoryDocumentStore`
  (bounded LRU + TTL, default) and `RedisDocumentStore` (duck-typed
  redis-py client — shares entries and therefore invalidations across
  processes).
- `CachedResponse` (immutable serialized response fragment with
  precomputed ETag) and the `cache_headers`/`etag_matches` HTTP helpers
  (`Cache-Control`, `Vary: Accept`, `ETag`, `If-None-Match` → `304`).
- `document_cache` parameter on `ActivityPubHandler` (forwarded to the
  inbox/outbox processors and `accept_follow_request`) and on
  `bind_activitypub` in the Flask, FastAPI and Tornado adapters. With a
  cache configured, all dereference GET routes (actor, WebFinger,
  NodeInfo, outbox, followers, following, quote authorizations) are
  cached and coalesced; local mutations — `publish_actor_update`,
  published activities, follower add/remove, accepted follow requests —
  invalidate the corresponding entries. A cache passed to
  `bind_activitypub` is also assigned to the handler when it has none.
- `rate_limit_key` parameter on `bind_activitypub`: a callable mapping
  the incoming request to the rate-limit bucket key, for deployments
  behind a reverse proxy where the client IP is the proxy's.
- `init_db_storage(..., create_tables=False)` to skip
  `Base.metadata.create_all` when tables are managed by the
  application's own migrations, plus memoized `get_db_storage()` /
  `reset_db_storage()` helpers — each `init_db_storage` call creates an
  engine with its own connection pool, so calling it per request leaks
  pools until the database refuses connections.
- `DocumentCache.ttl_remaining(key)` — remaining fresh TTL of a cached
  entry. The adapters emit it as `max-age` on cache hits so a cached
  response does not restart the TTL clock downstream.
- `DocumentCache(wait_timeout=…)` — bound for sync-path waiters (default
  30 s); on timeout a waiter falls back to stale data or the owner's
  error instead of blocking indefinitely.
- `ActivityPubHandler.is_valid_webfinger_resource()` — the WebFinger
  resource validation the adapters now run *before* cache lookup, so a
  malformed `resource` (bare `user@domain`, leading `@` without `acct:`,
  whitespace) is rejected uncached and cannot negative-cache the valid
  account's entry under the same key.
- `cache_headers(..., stale=…)` — explicit freshness policy when no
  freshness remains: `max-age=0, must-revalidate` for a stale or
  otherwise not provably fresh representation, `no-store` when caching is
  disabled. `Vary` and `ETag` are always emitted so a `304` keeps its
  validator and downstream caches keep negotiating variants.

### Changed

- `ActivityPubHandler.document_cache` is now a property whose setter
  propagates the cache to the inbox/outbox processors — a cache attached
  after construction (e.g. only to `bind_activitypub`) is honored by
  handler-side invalidation.
- Built-in route cache keys are namespaced under `("pubby", …)`
  (`route_key`), so a `DocumentCache` shared between pubby's adapter
  routes and application code cannot mix value types or cross-invalidate.
- `DocumentCache` contains store failures: a backend `get` error counts
  as a miss, a `set` error skips the write, invalidation errors are
  logged — a broken Redis degrades to uncached renders instead of
  failing requests.
- The async store done-callback holds the cache lock across the
  generation check and the store write, mirroring the sync path: a
  threaded invalidation can no longer slip in between the two and be
  overwritten by the stale result.
- NodeInfo discovery/document routes serve `application/json` again
  instead of the ActivityStreams media type the shared serving helpers
  defaulted to.
- `RedisDocumentStore` documents its weaker distributed guarantee: a
  shared store shares completed invalidations, but generation counters
  are per cache instance, so an in-flight render in another process can
  still repopulate a deleted entry.
- `requires-python` is now `>= 3.10` (the codebase already uses PEP 604
  union syntax at runtime).

### Fixed

- Sync `get_or_render` re-checks entry freshness while holding the
  single-flight lock — a caller arriving just as the owner's render lands
  no longer renders the same key twice.
- Sync-path owner error handling catches `Exception` instead of
  `BaseException`, so `KeyboardInterrupt`/`SystemExit` are no longer
  swallowed by the stale-if-error fallback.
- Removed dead `_wants_activity_json` helper from the Flask adapter.

## 0.3.10

### Fixed

- Removed dead JSON-LD spec (https://w3id.org/fep/0449).

## 0.3.9

### Added

- Follow approval policies for incoming `Follow` activities. A new
  `follow_policy` callback on `InboxProcessor` and `ActivityPubHandler`
  is called with `(target_actor_id, requester_actor_id)` and returns a
  `FollowPolicy`: `ACCEPT` (store follower, send `Accept` — the default),
  `MANUAL` (store a pending `FollowRequest`, send no reply), or `REJECT`
  (send `Reject`, store nothing). When unset and the actor config has
  `manually_approves_followers=True`, follows are held for manual
  approval, so the advertised `manuallyApprovesFollowers` actor flag is
  now enforced. A failing callback resolves to `MANUAL` (fail closed).
- Pending `FollowRequest` storage: `store_follow_request()`,
  `get_follow_requests()`, `get_follow_request()` and
  `remove_follow_request()` on `ActivityPubStorage` (backward-compatible
  defaults; backends without support fall back to auto-accept), a new
  `ap_follow_requests` table / `DbFollowRequest` model in the DB adapter,
  and a `follow_requests/` directory in the file adapter.
- `pubby.follows` helpers `accept_follow_request()`,
  `reject_follow_request()` and `build_follow_response()` to resolve a
  pending request: the former promotes it to a stored follower, both
  deliver an `Accept`/`Reject` embedding the original `Follow` via the
  built-in signed POST or an application-supplied `deliver` callback.
- `Undo(Follow)` now removes a pending follow request in addition to the
  accepted follower.
- Extended `ActivityPubStorage.get_followers_of_targets(target_ids)`
  implementation also to `FileActivityPubStorage`.

## 0.3.8

### Added

- `ActivityPubStorage.get_followers_of_targets(target_ids)` returns the
  followers of a set of local targets — actor URLs or object ids — in one
  query (`IN` on the DB adapter, filtered `get_followers()` by default).
  Supports object-scoped follows (FEP-efda "followable objects"), e.g.
  Friendica thread subscriptions sent as `Follow` on a thread's root
  item. Unassigned legacy followers are excluded.

### Fixed

- Incoming `Follow` activities targeting *remote* actors or objects are
  now dropped without an `Accept` instead of being stored as followers —
  the remote server owns those collections. Locality is checked against
  the bound actor's host plus `local_base_urls`, so object URLs need not
  share a path prefix with the actor URL.

### Changed

- NodeInfo `software.version` now defaults to pubby's `__version__`
  instead of the hardcoded `"0.0.1"`; the default outgoing
  `User-Agent` likewise resolves to `pubby/{__version__}` when
  `user_agent` is not provided. Downstream applications can still
  override both via `ActivityPubHandler` parameters.

## 0.3.7

### Added

- `InboxProcessor` now recognizes the `quoteUri` field — emitted by
  Fedibird, Akkoma and other fediverse servers — when detecting inbound
  quote posts, alongside `quote`, `quoteUrl` and `_misskey_quote`.
- New `pubby.quotes` helpers module for FEP-0449/FEP-044f quoting:
  `extract_quote_target` (quoted-object detection across every field
  spelling, now also used by `InboxProcessor`), `set_quote_target`
  (stamps all spellings on an outgoing object), `PUBLIC_QUOTE_POLICY`
  and `allow_public_quotes` (stamp the `interactionPolicy` allowing
  public quoting without manual approval), and the shared
  `FEP_044F_CONTEXT`/`FEP_044F_TERMS` JSON-LD context.
- `pubby.build_quote_request_activity` (also available as
  `handler.outbox.build_quote_request_activity`) builds an outgoing
  FEP-044f `QuoteRequest` activity: the quoting object is embedded in
  `instrument` and the request is addressed to the quoted post's author
  by default.
- `pubby.build_quote_authorization` builds a dereferenceable FEP-044f
  `QuoteAuthorization` document for applications that approve a quote
  of their own post themselves; `InboxProcessor` now uses it internally
  when auto-approving incoming `QuoteRequest` activities.

## 0.3.6

### Fixed

- HTTP signature verification now binds the verified signer to the
  activity: when the signature's `keyId` resolves to a different actor
  than `activity.actor`, the claimed actor's document must advertise the
  signing key (`publicKey.id == keyId`; `publicKey` may be a list).
  Previously a valid signature from any actor could attribute activities
  — including `Delete`s that retract follows and interactions — to
  another actor.

### Changed

- `InboxProcessor.process` (and
  `ActivityPubHandler.process_inbox_activity`) now raise
  `SignatureVerificationError` when
  called without request headers and `skip_verification` is unset —
  previously the signature check was silently skipped, processing
  unauthenticated activities as verified. Pass
  `skip_verification=True` to process activities outside an HTTP
  context.
- `verify_signature` accepts an optional `expected_actor` parameter for
  the signer-binding check.

## 0.3.5

### Added

- New `pubby.audience` module with `PUBLIC_URIS`, `addressees`,
  `is_public`, and `mentioned_actors` — pure, reusable parsers for
  ActivityPub audience fields (`to`/`cc`/`bto`/`bcc`) and `Mention` tags.
  Re-exported from the top-level package; `InboxProcessor`'s internal
  audience checks now delegate to it.
- New `pubby.attribution` module with `validate(actor, obj)` and the
  `AttributionMismatch` exception: rejects inbound objects whose
  `attributedTo` does not name the delivering actor or whose `id` is
  hosted on a different authority.
- New opt-in `strict_attribution` parameter on `ActivityPubHandler` and
  `InboxProcessor` (default `False`): inbound `Create`/`Update` objects
  failing `pubby.attribution.validate` are logged and dropped before the
  interaction callback or storage.

### Fixed

- A `Delete` activity targeting the sender's own actor document now also
  removes the `(remote_actor, local_actor)` follower record — a deleted
  actor can no longer be a follower. Interaction cleanup still runs.
- The public-addressing check now also inspects `bto`/`bcc`, matching the
  audience fields `addressees` reads.

## 0.3.4

### Fixed

- `render_post_html` and `render_bio_html` now convert newlines (`\n`,
  `\r\n`, `\r`) to `<br>` elements: ActivityPub `content`/`summary` are
  HTML fields, and remote servers such as Mastodon collapse literal
  newlines into spaces, silently stripping line breaks from federated
  posts and bios.

## 0.3.3

### Added

- New module-level `pubby.build_update_activity` builder for `Update`
  activities wrapping a full object document, with explicit `actor_id`,
  `to`/`cc`, `activity_id`, `published`, `updated`, and `@context`
  parameters. The embedded object's `to`/`cc` are synced to the envelope's
  audience and `updated` is stamped (defaulting to `published`).
- `OutboxProcessor.build_update_activity` is now a thin wrapper around the
  module-level builder, preserving its explicit-addressing and
  `followers_collection_url` defaults.

## 0.3.2

### Added

- New module-level `pubby.build_delete_activity` builder for `Delete(Tombstone)`
  activities, with explicit `actor_id`, `to`/`cc`, `activity_id`, `published`,
  and `@context` parameters.
- `OutboxProcessor.build_delete_activity` is now a thin wrapper around the
  module-level builder, preserving `followers_collection_url` as the default
  `cc` audience.

## 0.3.1

### Added

- New module `pubby.client` with `extract_actor_inbox` and
  `resolve_actor_inbox` for one-off remote actor inbox resolution.
- `pubby.resolve_actor_inbox` and `pubby.extract_actor_inbox` are now
  re-exported from the top-level package.
- `pubby.build_like_activity`, `pubby.build_announce_activity`, and
  `pubby.build_undo_activity` module-level builders, accepting explicit
  `actor_id`, `to`/`cc`, `activity_id`, `published`, and `@context`.
- `OutboxProcessor.build_like_activity`, `build_announce_activity`, and
  `build_undo_activity` are now thin wrappers around the new module-level
  builders.

## 0.3.0

### Added

- **Instance allow/block lists**: new `pubby.moderation` module with
  `normalize_domain`, `extract_domain`, and `is_domain_blocked` helpers, plus
  `allowed_instances`/`blocked_instances` parameters on `ActivityPubHandler`.
  Incoming activities from blocked (or non-allowed) actor domains are dropped
  before signature verification, and outbound delivery skips inboxes on
  blocked/non-allowed domains.
- **Async→sync database URL bridging**: `to_sync_url` and
  `DEFAULT_ASYNC_DRIVER_MAP` in `pubby.storage.adapters.db` convert async
  SQLAlchemy URLs (`sqlite+aiosqlite`, `postgresql+asyncpg`) to their sync
  equivalents. `init_db_storage` accepts async string URLs directly and a
  `driver_map` parameter to extend or override the default mapping.
- `pubby.crypto.ensure_private_key_file` generates and persists an RSA-2048
  PEM private key (mode `0o600`, parents created) when the file is missing or
  empty, returning the resolved path for `ActivityPubHandler`'s
  `private_key_path` parameter.
- **Federated media object support**: `Object.url` now accepts a list of
  `Link` dicts and `Object.attributed_to` a list of actor URLs (in addition
  to the existing plain-string forms), and a new `duration` field is emitted
  verbatim — covering the `Audio`/`Video` shapes used by media-hosting
  servers.
- `pubby.content.format_duration` formats seconds as an ISO-8601
  `PT[h]H[m]M[s]S` duration string, and `pubby.content.set_object_content`
  renders plain text into an object dict's `content` field while merging
  detected hashtags into its `tag` list without duplicating existing tags.
- The Mastodon `activity_to_status` mapper now extracts a single displayable
  URL from objects whose `url` is a list of `Link` dicts, preferring
  `text/html`/`rel="alternate"` entries.
- **Pluggable delivery seam**: `ActivityPubHandler` and `OutboxProcessor`
  accept a `deliver` callable invoked once per collected inbox as
  `deliver(inbox_url, activity)` instead of the built-in
  `ThreadPoolExecutor` fan-out, so applications can route deliveries through
  a task queue while keeping inbox collection, deduplication, and instance
  allow/block filtering.
- `pubby.collect_inboxes(followers)` exposes the shared-inbox-preferred,
  deduplicated inbox collection used by `publish()`, and
  `pubby.deliver_activity(activity, inbox_url, key_id=..., private_key=...)`
  performs a single signed POST and returns the HTTP status code (4xx/5xx
  statuses are returned, not raised) for use inside custom delivery workers.
- `publish_actor_update(document=None)` accepts an optional prebuilt actor
  document used as the activity's `object` instead of the document built
  from `actor_config`.

## 0.2.23

### Added

- New `pubby.content` module for rendering plain text into safe ActivityPub
  HTML and `Hashtag` tag dicts. Includes `RenderedContent`,
  `render_post_html`, `render_bio_html`, `build_hashtag_tags`,
  `render_verified_link`, `property_value_attachment`, `is_linkable_url`,
  `display_url`, and `render_link_anchor`.

## 0.2.22

### Added

- **Multi-actor / per-actor follower isolation**: `Follower` and `DbFollower`
  now include a `target_actor_id` field that records which local actor is being
  followed. `InboxProcessor._handle_follow()` extracts the target from
  `Follow.object` and `OutboxProcessor.publish()` fans out only to the
  publishing actor's followers. `ActivityPubHandler.get_followers_collection()`
  accepts an optional `actor_id` parameter.
- `ActivityPubStorage.get_followers()` accepts an optional `actor_id` filter.
- `ActivityPubStorage.remove_follower()` accepts an optional `target_actor_id`
  parameter for per-actor unfollows.

### Changed

- **File storage schema bumped to v4**: follower files may now be keyed by
  `target_actor_id` so the same remote actor can follow multiple local actors.
  Existing unassigned followers are treated as visible to all actors until
  backfilled.
- **DB storage**: `DbFollower` replaces the unique constraint on `actor_id`
  with a unique constraint on `(actor_id, target_actor_id)`.

### Fixed

- `Undo/Follow` now removes only the follow record for the correct target actor
  instead of all follows from the same remote actor.
- `FileActivityPubStorage.remove_follower()` without `target_actor_id` now
  removes all matching follower files (matching DB behavior) instead of only the
  legacy unassigned file, and warns when this happens.
- `DbActivityPubStorage.store_follower()` no longer redundantly updates
  `target_actor_id` during conflict resolution; the unique key already includes it.

### Docs

- Documented the legacy-follower backfill process in `README.md` and updated
  storage/docstring warnings that `remove_follower()` without `target_actor_id`
  removes all follow records from a remote actor.

## 0.2.21

### Fixed

- **Multiple replies from the same actor overwritten**: The file storage
  adapter used `{type}-{actor}.json` as the filename for all interaction types,
  causing multiple replies (or quotes) from the same actor to the same target
  to overwrite each other. Only the last reply was retained. Replies and quotes
  now use `{type}-{object_id}.json` so each reply gets its own file. A schema
  migration (v3) automatically renames existing files on startup.
- **Same bug in DB storage**: The unique constraint
  `(source_actor_id, target_resource, interaction_type)` caused the same
  one-reply-per-actor behavior via upsert. The constraint now includes
  `object_id`, allowing multiple replies with distinct object IDs.

#### DB migration (existing databases)

Existing databases require a manual schema migration to replace the unique
constraint:

```sql
-- SQLite
DROP INDEX IF EXISTS uix_actor_resource_type;
CREATE UNIQUE INDEX uix_actor_resource_type_object
    ON ap_interactions (source_actor_id, target_resource, interaction_type, object_id);

-- PostgreSQL
ALTER TABLE ap_interactions DROP CONSTRAINT IF EXISTS uix_actor_resource_type;
ALTER TABLE ap_interactions ADD CONSTRAINT uix_actor_resource_type_object
    UNIQUE (source_actor_id, target_resource, interaction_type, object_id);
```

## 0.2.20

### Fixed

- Inbox processor now rejects malformed activity payloads (e.g., JSON arrays
  instead of objects) with a proper 400 error instead of crashing.

## 0.2.19

### Fixed
- Outbox now respects explicitly provided `to`/`cc` fields (including
  preserving an intentionally empty `cc`) and only applies default addressing
  when posts are unaddressed.
- Prevented unintended follower inbox fanout for direct messages by only
  delivering to follower inboxes when the activity targets followers and/or
  `as:Public`.

## 0.2.18

### Fixed

- **Private interactions filtered**: `Create` activities that are not publicly
  addressed (i.e., lacking `https://www.w3.org/ns/activitystreams#Public` or
  its aliases in `to`/`cc`) are no longer stored. This prevents private/direct
  messages from appearing in public contexts like blog comments or guestbooks.
  The `on_interaction_received` callback is still invoked for these
  interactions, allowing notifications to be sent.

## 0.2.17

### Fixed
- Signed outgoing **GET** requests when fetching remote actors in
  **InboxProcessor** and **OutboxProcessor**, preventing `401 Unauthorized`
  responses from instances that require HTTP Signatures.
- Extended test coverage to ensure `sign_request` is invoked for actor fetches
  and that signed headers (`Signature`, `Date`, `Host`, etc.) are included in
  the request.

## 0.2.16

### Added
- `async_delivery` parameter for `ActivityPubHandler` and `OutboxProcessor`.
  When `True` (now the default), delivery fan-out runs in a background daemon
  thread so `publish()` returns immediately without blocking on slow or
  unreachable inboxes.

## 0.2.15

### Added
- `OutboxProcessor.build_like_activity(object_url, *, activity_id=None,
  published=None)` — build an outbound `Like` activity.
- `OutboxProcessor.build_announce_activity(object_url, *, activity_id=None,
  published=None)` — build an outbound `Announce` (boost) activity.
- `OutboxProcessor.build_undo_activity(inner_activity)` — wrap any activity
  in an `Undo` envelope (works for Like, Announce, Follow, etc.).
- `ActivityPubHandler.publish_activity(activity)` — publish a pre-built
  activity dict without Create/Update wrapping, for activity types like
  `Like`, `Announce`, `Undo`, and `Follow`.

## 0.2.14

### Added
- **Mention delivery** — `OutboxProcessor.publish()` now delivers activities to
  actors in the `to` and `cc` fields, not just followers. This enables
  notifications for mentioned users (e.g., `@user@domain` mentions in posts).
  Actor inboxes are fetched via HTTP (with caching) and deliveries are
  deduplicated to avoid sending twice if a mentioned actor is also a follower.

## 0.2.13

### Added
- File storage schema versioning via a `.schema_version` file, with automatic
  migrations on `FileActivityPubStorage` initialization.
- New `auto_migrate` option for `FileActivityPubStorage` to opt out of
  automatic migrations.
- Migration/backfill support for the `_object_ids/` index (v2) to enable fast
  `get_interaction_by_object_id()` lookups on existing data.
- New migration helper `backfill_object_id_index(storage, dry_run=False)`
  exported from `pubby.storage`.

## 0.2.12

### Added
- Added `ActivityPubStorage.get_interaction_by_object_id(object_id,
  status=CONFIRMED)` to look up interactions by remote object URL.
- Implemented efficient object-id lookup in both adapters:
  - DB: indexed query on `object_id` + `status`
  - File: new `interactions/_object_ids/` index for O(1) lookups
- Added file-storage tests covering object-id lookup and status filtering.

### Changed
- File storage `delete_interaction_by_object_id()` now uses the `_object_ids/` index instead of scanning the whole interactions directory.
- Updated README and architecture docs to document the new API and file index layout.
- Refined contributor/agent execution style guidance in `AGENTS.md`.

## 0.2.11

### Docs
- Added missing **AGPL-3.0** license text (`LICENSE.txt`).
- Enhanced `README.md` with additional project badges and a generated table of
  contents with section anchors.

### Chore
- Updated pre-commit configuration to auto-generate/maintain the README TOC via
  the `md-toc` hook (GitHub style, max depth 6).

## 0.2.10

## Changed
- Outbox delivery retry logs now include the exception type and message for
  failed attempts, while omitting full stack traces.

## 0.2.9

### Changed
- Removed `max-height` from expanded interactions

## 0.2.8

### Changed
- Removed `max-height` from expanded interactions

## 0.2.7

### Fixed
- **File storage:** Made `delete_interaction_by_object_id` more robust when
  scanning `data_dir/interactions/*/*.json` by skipping non-dict JSON files
  (e.g., reverse-mention index files stored as JSON lists), preventing
  `AttributeError: 'list' object has no attribute 'get'`.
- **Mention index consistency:** When deleting an interaction by `object_id`,
  its entries are now also removed from `interactions/_mentions`, matching the
  behavior of `delete_interaction`.

## 0.2.6

### Added

- **Mention indexing** — Interactions now track which actors they mention via
  the `mentioned_actors` field. Mentions are automatically extracted from
  ActivityPub `tag` arrays when processing incoming `Create` activities.
- **`get_interactions_mentioning(actor_url)`** — New storage method to retrieve
  all interactions that mention a given actor URL. Implemented in both file and
  DB storage adapters.
- **`DbInteractionMention`** — New SQLAlchemy model for the mention join table.
  Pass `interaction_mention_model` to `DbActivityPubStorage` to enable the
  mention index for DB storage.
- **`backfill_mentions(storage)`** — Migration utility to populate
  `mentioned_actors` for existing interactions by extracting mentions from
  stored `raw_object` metadata.
- **`store_local_only`** parameter on `ActivityPubHandler` — When `True`, only
  stores interactions targeting local URLs or mentioning the local actor.
  Useful for filtering out interactions on remote resources.
- **`local_base_urls`** parameter on `ActivityPubHandler` — List of base URLs
  considered "local" for the `store_local_only` filter.

### Changed

- DB storage now uses idempotent upsert operations (`INSERT ... ON CONFLICT DO
  UPDATE`) for SQLite and PostgreSQL, improving performance and replay safety.

## 0.2.5

### Changed
- Collapsed long interaction bodies (reply/quote/mention) over 1000 characters with a “show more/less” toggle to improve rendering readability.

## 0.2.4

### Fixed
- **ActivityPub QuoteAuthorization routing:** QuoteAuthorization resources are
  now served under `actor_path` (`/ap/actor/quote_authorizations/...`) instead
  of the server prefix (`/ap/quote_authorizations/...`), preventing 404s when
  remote servers dereference authorization IDs (per FEP-044f). Applied across
  **Flask**, **FastAPI**, and **Tornado**.

### Tests
- Added regression tests ensuring stored QuoteAuthorizations are resolvable at
  `{actor_path}/quote_authorizations/{id}` and missing ones return **404**.
- Adapter test clients now expose the bound handler to support adapter-agnostic tests.

## 0.2.3

### Fixed
- Inbox actor fetching now treats **HTTP 410 Gone** (deleted remote actors) as non-fatal: returns `None` and logs at **DEBUG** instead of warning.

## 0.2.2

### Fixed
- Always render the content of an interaction when available, even if
  the type is unknown.
- Minor style fix for FQN rendering in the interaction component.

## 0.2.1

### Changed
- Treat incoming ActivityPub `Create` activities that directly mention the
  local actor as interactions (guestbook entries).

### Added
- Detection of direct mentions via `to`/`cc` recipients and `tag` objects of
  type `Mention` targeting the actor.

### Updated
- Interaction classification precedence is now: **quote > reply > mention**;
  `Create` activities without any of these signals are ignored.

## _0.2.0_

### Added

- **Mastodon-compatible API layer** — read-only subset of the Mastodon REST
  API backed by Pubby's handler and storage. New `bind_mastodon_api()` adapter
  function for Flask, FastAPI, and Tornado:
  - `GET /api/v1/instance` — instance metadata (v1)
  - `GET /api/v2/instance` — instance metadata (v2)
  - `GET /api/v1/instance/peers` — peer domains from followers
  - `GET /api/v1/accounts/lookup` — resolve `acct:user@domain` to Account
  - `GET /api/v1/accounts/:id` — account by ID
  - `GET /api/v1/accounts/:id/statuses` — paginated statuses with cursor
    pagination and filtering (`limit`, `max_id`, `since_id`, `only_media`,
    `tagged`)
  - `GET /api/v1/accounts/:id/followers` — paginated followers list
  - `GET /api/v1/statuses/:id` — single status lookup
- **NodeInfo aliases** — `GET /nodeinfo/2.0`, `/nodeinfo/2.0.json`, and
  `/nodeinfo/2.1.json` registered by the Mastodon API adapter for
  compatibility with older clients.
- `pubby.server.mastodon` subpackage with framework-agnostic mappers
  (`actor_to_account`, `activity_to_status`, `follower_to_account`,
  `tag_to_mastodon_tag`) and route logic (`MastodonAPI`).

## _0.1.9_

### Fixed

- **render**: Render interactions by creation date (descending)

## _0.1.8_

### Fixed

- **webfinger**: Accept leading `@` in `acct` resource identifiers.
- **outbox**: Sign `Content-Type` and `Content-Length` headers for ActivityPub payloads.

## 0.1.7

### Added

- **Profile metadata fields** — `ActorConfig` now supports `attachment`
  list for `PropertyValue` profile metadata (verified links, custom
  fields) displayed on Mastodon and other Fediverse platforms.
- **Actor URL override** — optional `url` field in `ActorConfig` for
  custom human-readable profile URLs, separate from the ActivityPub
  actor `id`. Useful for Mastodon profile-link verification.
- **Actor profile updates** — `publish_actor_update()` method to broadcast
  actor profile changes (name, summary, icon, fields) to all followers
  via `Update` activity, following the standard Mastodon profile-edit
  mechanism.
- Schema.org context mappings for `PropertyValue` and `value` fields
  in `AP_CONTEXT`.

## 0.1.6

### Added

- `QUOTE` member on `InteractionType` enum — incoming quotes (via
  `quote`, `quoteUrl`, or `_misskey_quote` fields on `Create`
  activities) are now stored as `InteractionType.QUOTE`.
- `QUOTE_REQUEST` member on `ActivityType` enum.
- **QuoteAuthorization** ([FEP-044f](https://codeberg.org/fediverse/fep/src/branch/main/fep/044f/fep-044f.md))
  — incoming `QuoteRequest` activities are answered with an `Accept`
  whose `result` points to a dereferenceable `QuoteAuthorization`
  object, so Mastodon (and other servers) clear the "pending" state.
- `GET <prefix>/quote_authorizations/<id>` endpoint in all three
  server adapters (Flask, FastAPI, Tornado) to serve stored
  `QuoteAuthorization` objects.
- `store_quote_authorization` / `get_quote_authorization` on
  `ActivityPubStorage` (with implementations in file and DB adapters).
- `auto_approve_quotes` parameter on `ActivityPubHandler` and
  `InboxProcessor` (default `True`). Set to `False` to ignore
  incoming `QuoteRequest` activities.

## [0.1.5]

### Added

- Default HTTP `User-Agent` header set to `pubby/{version} (+{actor_id})`
  for all outgoing requests when no custom user-agent is configured.

### Fixed

- Incoming `Delete` activities now correctly remove interactions. Previously
  the handler passed the deleted object's URL as `target_resource`, which
  never matched the storage key (keyed by article URL). Added
  `delete_interaction_by_object_id()` to file and DB storage adapters,
  which looks up interactions by their `object_id` field. The inbox handler
  tries this first and falls back to the brute-force approach.

## [0.1.4]

### Added

- `language` field on `Object` — when set, `to_dict()` emits `contentMap`
  (and `summaryMap` if a summary is present), allowing Mastodon, Pleroma,
  and Akkoma to detect the post language instead of showing a "Translate"
  button. `Object.build()` parses language from incoming `contentMap` keys
  or an explicit `language` field.
- Summary header in the interactions container template showing counters
  for replies (💬), boosts (🔁), likes (⭐), and mentions (📣). Only
  non-zero counters are displayed.
- Actor FQN (`@user@domain`) shown next to author name in interaction
  cards, derived from the actor URL via `actor_fqn()` template helper.
- "original post ↗" link in the interaction footer for replies and
  mentions, linking to the source `object_id`.

### Fixed

- Interaction reply content now rendered as HTML instead of escaped text.
  Added `_sanitize_html()` allowlist-based sanitizer and `sanitize_html()`
  Jinja2 template helper to safely render federated HTML content.

## 0.1.3

### Added

- `ActorConfig` dataclass for typed actor configuration. Replaces the
  plain-dict `actor_config` parameter with documented, IDE-friendly
  fields. Plain dicts are still accepted for backwards compatibility
  (auto-converted via `ActorConfig.from_dict()`).
- `pubby.webfinger` module with WebFinger client utilities:
  - `resolve_actor_url(username, domain)` — resolve an ActivityPub
    actor URL via WebFinger (RFC 7033), with fallback.
  - `extract_mentions(text)` — find all `@user@domain` patterns in
    text and resolve each via WebFinger. Returns `Mention` objects.
  - `Mention` dataclass with `username`, `domain`, `actor_url`,
    `.acct` property, and `.to_tag()` for ActivityPub tag dicts.

## [0.1.2]

### Added

- `media_type` field on `Object` — serialized as `mediaType` in the
  ActivityPub JSON-LD output. Allows specifying the content type
  (e.g. `text/html`) for the object's `content` field.
  Also parsed from incoming objects via `Object.build()`.

## [0.1.1]

### Fixed

- `export_private_key_pem` is now exported from `pubby.crypto` (was missing
  from the package `__init__`).

## [0.1.0]

### Added

- **README.md** with full documentation: installation, quick start (Flask/FastAPI/Tornado),
  publishing, key management, custom storage, configuration reference, rendering,
  rate limiting, interaction callbacks.
- SVG banner image (`img/pubby-banner.svg`).
- **FastAPI server adapter** (`pubby.server.adapters.fastapi`) with `bind_activitypub()`.
- **Tornado server adapter** (`pubby.server.adapters.tornado`) with `bind_activitypub()`.
- Shared parametrized test suite for all three framework adapters (Flask, FastAPI, Tornado).
- Concurrent fan-out delivery via `ThreadPoolExecutor` in `OutboxProcessor.publish()`.
  Deliveries to follower inboxes now run in parallel (default 10 workers) instead
  of sequentially.
- New `max_delivery_workers` parameter on `OutboxProcessor` and `ActivityPubHandler`
  to control the thread pool size.
