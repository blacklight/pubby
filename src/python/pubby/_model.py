from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

# ---------- Enums ----------


class ActivityType(str, Enum):
    """Supported ActivityPub activity types."""

    CREATE = "Create"
    UPDATE = "Update"
    DELETE = "Delete"
    FOLLOW = "Follow"
    UNDO = "Undo"
    ACCEPT = "Accept"
    REJECT = "Reject"
    LIKE = "Like"
    DISLIKE = "Dislike"
    ANNOUNCE = "Announce"
    QUOTE_REQUEST = "QuoteRequest"

    @classmethod
    def from_raw(cls, raw: str) -> "ActivityType":
        normalized = raw.strip()
        for member in cls:
            if member.value.lower() == normalized.lower():
                return member
        raise ValueError(f"Unknown activity type: {raw}")


class ObjectType(str, Enum):
    """Supported ActivityPub object types."""

    NOTE = "Note"
    ARTICLE = "Article"
    IMAGE = "Image"
    VIDEO = "Video"
    AUDIO = "Audio"
    PAGE = "Page"
    EVENT = "Event"
    TOMBSTONE = "Tombstone"

    @classmethod
    def from_raw(cls, raw: str) -> "ObjectType":
        normalized = raw.strip()
        for member in cls:
            if member.value.lower() == normalized.lower():
                return member
        raise ValueError(f"Unknown object type: {raw}")


class InteractionType(str, Enum):
    """Types of interactions received from the fediverse."""

    REPLY = "reply"
    LIKE = "like"
    DISLIKE = "dislike"
    BOOST = "boost"
    MENTION = "mention"
    QUOTE = "quote"

    @classmethod
    def from_activity_type(cls, activity_type: str) -> "InteractionType":
        mapping = {
            "create": cls.REPLY,
            "like": cls.LIKE,
            "dislike": cls.DISLIKE,
            "announce": cls.BOOST,
        }
        result = mapping.get(activity_type.lower())
        if result is None:
            raise ValueError(
                f"Cannot map activity type '{activity_type}' to interaction type"
            )
        return result


class InteractionStatus(str, Enum):
    """Status of a stored interaction."""

    PENDING = "pending"
    CONFIRMED = "confirmed"
    DELETED = "deleted"


class DeliveryStatus(str, Enum):
    """Status of outbound activity delivery."""

    PENDING = "pending"
    DELIVERED = "delivered"
    FAILED = "failed"


class FollowPolicy(str, Enum):
    """How an incoming ``Follow`` for a local target is handled.

    ``ACCEPT`` stores the follower and replies ``Accept`` immediately.
    ``MANUAL`` stores a pending :class:`FollowRequest` and sends no reply —
    the requester stays "pending" until the application calls
    :func:`pubby.accept_follow_request` or
    :func:`pubby.reject_follow_request`. ``REJECT`` replies ``Reject`` and
    stores nothing.
    """

    ACCEPT = "accept"
    MANUAL = "manual"
    REJECT = "reject"


class ActivityDisposition(str, Enum):
    """What the inbox dispatcher does after an ``on_activity`` hook ran."""

    HANDLED = "handled"
    PASS_THROUGH = "pass_through"


class NodeInfoStats:
    """Usage statistics for the NodeInfo document."""

    def __init__(
        self, users: int = 1, posts: int = 0, open_registrations: bool = False
    ):
        self.users = users
        self.posts = posts
        self.open_registrations = open_registrations

    REJECT = "reject"


# ---------- Helper ----------


def _normalize(value: Any) -> Any:
    """Recursively normalize a value for JSON serialization."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, list):
        return [_normalize(v) for v in value]
    if isinstance(value, tuple):
        return [_normalize(v) for v in value]
    if isinstance(value, dict):
        return {k: _normalize(v) for k, v in value.items()}
    return value


def _parse_language(data: dict) -> str | None:
    """Extract language from ``contentMap`` keys or explicit ``language`` field."""
    content_map = data.get("contentMap")
    if isinstance(content_map, dict) and content_map:
        return next(iter(content_map))
    return data.get("language")


def _parse_dt(value: object) -> datetime | None:
    """Parse a datetime from various input formats."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        # Python <3.11 doesn't accept trailing 'Z' in fromisoformat
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    elif isinstance(value, (int, float)):
        dt = datetime.fromtimestamp(value, tz=timezone.utc)
    else:
        return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _normalize_audience(value: Any) -> list[str]:
    """Normalize an ActivityStreams ``audience`` value to a list of URIs.

    Accepts a bare URI string, a list of URI strings or ``{"id": …}``
    references, or a single reference object; unknown or empty shapes
    yield no entries.
    """
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, dict):
        ref = value.get("id")
        return [ref] if isinstance(ref, str) and ref else []
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            out.extend(_normalize_audience(item))
        return out
    return []


def _emit_audience(audience: list[str]) -> Any:
    """Emit an ``audience`` list in canonical form: exactly one value
    becomes a plain JSON string, several values an array.  Lemmy
    deserializes ``Page.audience`` as a single object ID, so a
    one-element array would be rejected there."""
    if len(audience) == 1:
        return audience[0]
    return list(audience)


# The ActivityStreams Public collection — objects addressed to this URI
# (in ``to`` or ``cc``) are considered publicly visible.
AS_PUBLIC = "https://www.w3.org/ns/activitystreams#Public"

# ---------- Dataclasses ----------


AP_CONTEXT = [
    "https://www.w3.org/ns/activitystreams",
    "https://w3id.org/security/v1",
    {
        "schema": "http://schema.org#",
        "PropertyValue": "schema:PropertyValue",
        "value": "schema:value",
        "gts": "https://gotosocial.org/ns#",
        "interactionPolicy": {"@id": "gts:interactionPolicy", "@type": "@id"},
        "canQuote": {"@id": "gts:canQuote", "@type": "@id"},
        "automaticApproval": {"@id": "gts:automaticApproval", "@type": "@id"},
        "manualApproval": {"@id": "gts:manualApproval", "@type": "@id"},
    },
]


@dataclass
class ActorConfig:
    """
    Configuration for an ActivityPub actor.

    :param base_url: Public base URL of your site (e.g. ``https://example.com``).
    :param username: Actor username, used in WebFinger ``acct:`` URIs.
    :param name: Display name shown on remote instances.
    :param summary: Short bio / description (HTML allowed).
    :param icon_url: URL to an avatar image.
    :param image_url: URL to a banner/header image (``image`` on the actor document).
    :param actor_path: URL path to the actor endpoint (appended to *base_url*).
    :param type: ActivityPub actor type (``Person``, ``Application``, ``Service``, etc.).
    :param manually_approves_followers: If ``True``, follow requests require
        explicit approval.
    :param url: Human-readable profile URL.  When set, the actor's ``url``
        field uses this instead of *base_url*.  Useful for Mastodon profile-link
        verification (the ``url`` must differ from the attachment link).
    :param attributed_to: ``attributedTo`` — typically the URL of the
        moderators collection for group actors (FEP-1b12).  Emitted on the
        actor document when set.
    :param discoverable: ``discoverable`` flag on the actor document.
        Defaults to ``True``, matching the previously hardcoded behavior.
    """

    base_url: str
    username: str = "blog"
    name: str | None = None
    summary: str = ""
    icon_url: str = ""
    image_url: str = ""
    actor_path: str = "/ap/actor"
    type: str = "Person"
    manually_approves_followers: bool = False
    attachment: list[dict] = field(default_factory=list)
    tag: list[dict] = field(default_factory=list)
    url: str | None = None
    liked: str | None = None
    featured: str | None = None
    moved_to: str | None = None
    also_known_as: list[str] = field(default_factory=list)
    inbox_path: str | None = None
    outbox_path: str | None = None
    followers_path: str | None = None
    following_path: str | None = None
    attributed_to: str | None = None
    discoverable: bool = True

    def __post_init__(self) -> None:
        self.base_url = self.base_url.rstrip("/")
        if self.name is None:
            self.name = self.username
        # An empty or non-string ``attributed_to`` means "no moderators
        # collection" — normalize it away so the key is omitted from
        # the actor document, mirroring the Rust SDK (whose
        # ``as_str()`` drops non-string values).
        if not isinstance(self.attributed_to, str) or not self.attributed_to:
            self.attributed_to = None

    @classmethod
    def from_dict(cls, d: dict) -> "ActorConfig":
        """Create from a plain dict (backwards compatibility)."""
        return cls(
            base_url=d["base_url"],
            username=d.get("username", "blog"),
            name=d.get("name"),
            summary=d.get("summary", ""),
            icon_url=d.get("icon_url", ""),
            image_url=d.get("image_url", ""),
            actor_path=d.get("actor_path", "/ap/actor"),
            type=d.get("type", "Person"),
            manually_approves_followers=d.get("manually_approves_followers", False),
            attachment=d.get("attachment", []),
            tag=d.get("tag", []),
            url=d.get("url"),
            liked=d.get("liked"),
            featured=d.get("featured"),
            moved_to=d.get("moved_to"),
            also_known_as=d.get("also_known_as") or [],
            inbox_path=d.get("inbox_path"),
            outbox_path=d.get("outbox_path"),
            followers_path=d.get("followers_path"),
            following_path=d.get("following_path"),
            attributed_to=d.get("attributed_to"),
            # Strictly bools only — a truthy string like "false" must not
            # silently enable discovery.  Mirrors Rust's `get_bool`.
            discoverable=(
                d["discoverable"] if isinstance(d.get("discoverable"), bool) else True
            ),
        )


@dataclass
class Actor:
    """
    An ActivityPub Actor (Person, Application, Service, etc.).
    """

    id: str
    type: str = "Person"
    preferred_username: str = ""
    name: str = ""
    summary: str = ""
    inbox: str = ""
    outbox: str = ""
    followers: str = ""
    following: str = ""
    icon: dict | None = None
    image: dict | None = None
    public_key_pem: str = ""
    manually_approves_followers: bool = False
    discoverable: bool = True
    url: str = ""
    endpoints: dict = field(default_factory=dict)
    attachment: list[dict] = field(default_factory=list)
    tag: list[dict] = field(default_factory=list)
    liked: str | None = None
    featured: str | None = None
    moved_to: str | None = None
    also_known_as: list[str] = field(default_factory=list)
    attributed_to: str | None = None

    def to_dict(self) -> dict:
        """Return the ActivityPub JSON-LD representation."""
        doc: dict[str, Any] = {
            "@context": AP_CONTEXT,
            "id": self.id,
            "type": self.type,
            "preferredUsername": self.preferred_username,
            "name": self.name,
            "summary": self.summary,
            "inbox": self.inbox,
            "outbox": self.outbox,
            "followers": self.followers,
            "following": self.following,
            "url": self.url or self.id,
            "manuallyApprovesFollowers": self.manually_approves_followers,
            "discoverable": self.discoverable,
        }

        if self.icon:
            doc["icon"] = self.icon
        if self.image:
            doc["image"] = self.image

        if self.public_key_pem:
            doc["publicKey"] = {
                "id": f"{self.id}#main-key",
                "owner": self.id,
                "publicKeyPem": self.public_key_pem,
            }

        if self.endpoints:
            doc["endpoints"] = self.endpoints

        if self.attachment:
            doc["attachment"] = self.attachment
        if self.tag:
            doc["tag"] = self.tag
        if self.liked:
            doc["liked"] = self.liked
        if self.featured:
            doc["featured"] = self.featured
        if self.moved_to:
            doc["movedTo"] = self.moved_to
        if self.also_known_as:
            doc["alsoKnownAs"] = self.also_known_as
        if self.attributed_to:
            doc["attributedTo"] = self.attributed_to

        return doc

    @classmethod
    def build(cls, data: dict) -> "Actor":
        """Build an Actor from an ActivityPub JSON-LD document."""
        public_key_pem = ""
        pk = data.get("publicKey")
        if isinstance(pk, dict):
            public_key_pem = pk.get("publicKeyPem", "")

        icon = data.get("icon")
        if isinstance(icon, str):
            icon = {"type": "Image", "url": icon}
        image = data.get("image")
        if isinstance(image, str):
            image = {"type": "Image", "url": image}

        attributed_to = data.get("attributedTo")
        if isinstance(attributed_to, dict):
            attributed_to = attributed_to.get("id")
        if not isinstance(attributed_to, str) or not attributed_to:
            attributed_to = None

        return cls(
            id=data.get("id", ""),
            type=data.get("type", "Person"),
            preferred_username=data.get("preferredUsername", ""),
            name=data.get("name", ""),
            summary=data.get("summary", ""),
            inbox=data.get("inbox", ""),
            outbox=data.get("outbox", ""),
            followers=data.get("followers", ""),
            following=data.get("following", ""),
            icon=icon,
            image=image,
            public_key_pem=public_key_pem,
            manually_approves_followers=data.get("manuallyApprovesFollowers", False),
            discoverable=data.get("discoverable", True),
            url=data.get("url", ""),
            endpoints=data.get("endpoints", {}),
            attachment=data.get("attachment", []),
            tag=data.get("tag", []),
            liked=data.get("liked"),
            featured=data.get("featured"),
            moved_to=data.get("movedTo"),
            also_known_as=data.get("alsoKnownAs") or [],
            attributed_to=attributed_to,
        )


@dataclass
class Object:
    """
    An ActivityPub Object (Note, Article, Image, etc.).

    ``url`` accepts either a plain string or a list of ``Link`` dicts
    (e.g. an ``Audio`` object carrying both a stream link and an HTML page
    link). ``attributed_to`` accepts a single actor URL or a list of actor
    URLs. ``duration`` is emitted verbatim and should be an ISO-8601
    duration string (see ``pubby.content.format_duration``).

    ``replies``, ``likes``, ``shares`` and ``quotes`` are emitted verbatim
    — set them to a collection URL string or a ``Collection``/
    ``OrderedCollection`` reference (e.g. ``{"id": ..., "type":
    "OrderedCollection", "totalItems": n, "first": ...}``) so remote
    servers can discover this object's interactions.

    ``audience`` accepts a URI string, a list of URI strings or
    ``{"id": …}`` references; it is normalized to a list of URI strings
    and emitted as a single plain string when exactly one value is
    present (the form Lemmy expects for ``Page.audience``).
    """

    id: str
    type: str = "Note"
    name: str | None = None
    content: str = ""
    url: str | list[dict] = ""
    attributed_to: str | list[str] = ""
    in_reply_to: str | None = None
    published: datetime | None = None
    updated: datetime | None = None
    summary: str | None = None
    sensitive: bool = False
    tag: list[dict] = field(default_factory=list)
    attachment: list[dict] = field(default_factory=list)
    to: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    media_type: str | None = None
    language: str | None = None
    quote_control: dict | None = None
    quote_policy: str | None = None
    interaction_policy: dict | None = None
    duration: str | None = None
    replies: dict | str | None = None
    likes: dict | str | None = None
    shares: dict | str | None = None
    quotes: dict | str | None = None
    # Annotated with the accepted input forms (bare URI string, list of
    # URI strings or ``{"id": …}`` references, or a single reference
    # object); ``__post_init__`` always normalizes it to a ``list[str]``.
    audience: str | list[str] | dict | None = field(default_factory=list)

    def __post_init__(self) -> None:
        self.audience = _normalize_audience(self.audience)

    def to_dict(self) -> dict:
        """Return the ActivityPub JSON-LD representation."""
        doc: dict[str, Any] = {
            "id": self.id,
            "type": self.type,
            "content": self.content,
            "attributedTo": self.attributed_to,
            "to": self.to,
            "cc": self.cc,
        }

        if self.language:
            doc["contentMap"] = {self.language: self.content}
            if self.summary is not None:
                doc["summaryMap"] = {self.language: self.summary}

        if self.name is not None:
            doc["name"] = self.name
        if self.url:
            doc["url"] = self.url
        if self.in_reply_to:
            doc["inReplyTo"] = self.in_reply_to
        if self.published:
            doc["published"] = self.published.isoformat()
        if self.updated:
            doc["updated"] = self.updated.isoformat()
        if self.summary is not None:
            doc["summary"] = self.summary
        if self.sensitive:
            doc["sensitive"] = True
        if self.tag:
            doc["tag"] = self.tag
        if self.attachment:
            doc["attachment"] = self.attachment
        if self.media_type:
            doc["mediaType"] = self.media_type
        if self.quote_control is not None:
            doc["quoteControl"] = self.quote_control
        if self.quote_policy is not None:
            doc["quotePolicy"] = self.quote_policy
        if self.interaction_policy is not None:
            doc["interactionPolicy"] = self.interaction_policy
        if self.duration:
            doc["duration"] = self.duration
        if self.replies is not None:
            doc["replies"] = self.replies
        if self.likes is not None:
            doc["likes"] = self.likes
        if self.shares is not None:
            doc["shares"] = self.shares
        if self.quotes is not None:
            doc["quotes"] = self.quotes
        if self.audience:
            doc["audience"] = _emit_audience(self.audience)

        return doc

    @classmethod
    def build(cls, data: dict) -> "Object":
        """Build an Object from an ActivityPub JSON-LD document."""
        if isinstance(data, str):
            return cls(id=data)

        return cls(
            id=data.get("id", ""),
            type=data.get("type", "Note"),
            name=data.get("name"),
            content=data.get("content", ""),
            url=data.get("url", ""),
            attributed_to=data.get("attributedTo", ""),
            in_reply_to=data.get("inReplyTo"),
            published=_parse_dt(data.get("published")),
            updated=_parse_dt(data.get("updated")),
            summary=data.get("summary"),
            sensitive=data.get("sensitive", False),
            tag=data.get("tag", []),
            attachment=data.get("attachment", []),
            to=(
                data.get("to", [])
                if isinstance(data.get("to"), list)
                else [data["to"]] if data.get("to") else []
            ),
            cc=(
                data.get("cc", [])
                if isinstance(data.get("cc"), list)
                else [data["cc"]] if data.get("cc") else []
            ),
            media_type=data.get("mediaType"),
            language=_parse_language(data),
            quote_control=data.get("quoteControl"),
            quote_policy=data.get("quotePolicy"),
            interaction_policy=data.get("interactionPolicy"),
            duration=data.get("duration"),
            replies=data.get("replies"),
            likes=data.get("likes"),
            shares=data.get("shares"),
            quotes=data.get("quotes"),
            audience=data.get("audience"),
        )


@dataclass
class Activity:
    """
    An ActivityPub Activity (Create, Follow, Like, etc.).
    """

    id: str
    type: str
    actor: str
    object: dict | str | None = None
    to: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    published: datetime | None = None
    signature: dict | None = None
    # Annotated with the accepted input forms (bare URI string, list of
    # URI strings or ``{"id": …}`` references, or a single reference
    # object); ``__post_init__`` always normalizes it to a ``list[str]``.
    audience: str | list[str] | dict | None = field(default_factory=list)

    def __post_init__(self) -> None:
        self.audience = _normalize_audience(self.audience)

    def to_dict(self) -> dict:
        """Return the ActivityPub JSON-LD representation."""
        doc: dict[str, Any] = {
            "@context": AP_CONTEXT,
            "id": self.id,
            "type": self.type,
            "actor": self.actor,
            "to": self.to,
            "cc": self.cc,
        }

        if self.object is not None:
            if isinstance(self.object, dict):
                doc["object"] = self.object
            else:
                doc["object"] = self.object

        if self.published:
            doc["published"] = self.published.isoformat()
        if self.signature:
            doc["signature"] = self.signature
        if self.audience:
            doc["audience"] = _emit_audience(self.audience)

        return doc

    @classmethod
    def build(cls, data: dict) -> "Activity":
        """Build an Activity from an ActivityPub JSON-LD document."""
        to = data.get("to", [])
        if isinstance(to, str):
            to = [to]
        cc = data.get("cc", [])
        if isinstance(cc, str):
            cc = [cc]

        return cls(
            id=data.get("id", ""),
            type=data.get("type", ""),
            actor=data.get("actor", ""),
            object=data.get("object"),
            to=to,
            cc=cc,
            published=_parse_dt(data.get("published")),
            signature=data.get("signature"),
            audience=data.get("audience"),
        )


@dataclass
class Interaction:
    """
    A stored interaction from a remote fediverse actor (reply, like, boost).

    Analogous to a Webmention — maps AP interactions to a displayable format.
    """

    source_actor_id: str
    target_resource: str
    interaction_type: InteractionType
    activity_id: str = ""
    object_id: str = ""
    content: str = ""
    author_name: str = ""
    author_url: str = ""
    author_photo: str = ""
    published: datetime | None = None
    status: InteractionStatus = InteractionStatus.CONFIRMED
    metadata: dict = field(default_factory=dict)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    mentioned_actors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """Return a JSON-serializable dictionary."""
        return _normalize(asdict(self))

    def __hash__(self):
        return hash((self.source_actor_id, self.target_resource, self.interaction_type))

    @classmethod
    def build(cls, data: dict) -> "Interaction":
        """Build an Interaction from a dictionary."""
        interaction_type = data.get("interaction_type", InteractionType.MENTION)
        if isinstance(interaction_type, str):
            interaction_type = InteractionType(interaction_type)

        status = data.get("status", InteractionStatus.CONFIRMED)
        if isinstance(status, str):
            status = InteractionStatus(status)

        return cls(
            source_actor_id=data.get("source_actor_id", ""),
            target_resource=data.get("target_resource", ""),
            interaction_type=interaction_type,
            activity_id=data.get("activity_id", ""),
            object_id=data.get("object_id", ""),
            content=data.get("content", ""),
            author_name=data.get("author_name", ""),
            author_url=data.get("author_url", ""),
            author_photo=data.get("author_photo", ""),
            published=_parse_dt(data.get("published")),
            status=status,
            metadata=data.get("metadata", {}),
            created_at=_parse_dt(data.get("created_at")),
            updated_at=_parse_dt(data.get("updated_at")),
            mentioned_actors=data.get("mentioned_actors", []),
        )


@dataclass
class FollowRequest:
    """
    A pending follow request awaiting approval.

    Stored when the inbox policy resolves to
    :attr:`FollowPolicy.MANUAL`; the raw ``Follow`` activity is kept in
    ``activity`` so a later ``Accept``/``Reject`` can embed it verbatim.

    :param actor_id: The remote actor requesting the follow.
    :param target_actor_id: The local actor or object URL being followed.
    :param inbox: The requester's inbox URL (Accept/Reject destination).
    :param shared_inbox: The requester's shared inbox URL, if any.
    :param actor_data: The requester's cached actor document.
    :param activity: The raw incoming ``Follow`` activity.
    :param requested_at: When the request was received.
    """

    actor_id: str
    target_actor_id: str
    inbox: str
    shared_inbox: str = ""
    actor_data: dict = field(default_factory=dict)
    activity: dict = field(default_factory=dict)
    requested_at: datetime | None = None

    def to_dict(self) -> dict:
        """Return a JSON-serializable dictionary."""
        return _normalize(asdict(self))

    @classmethod
    def build(cls, data: dict) -> "FollowRequest":
        """Build a FollowRequest from a dictionary."""
        return cls(
            actor_id=data.get("actor_id", ""),
            target_actor_id=data.get("target_actor_id", ""),
            inbox=data.get("inbox", ""),
            shared_inbox=data.get("shared_inbox", ""),
            actor_data=data.get("actor_data", {}),
            activity=data.get("activity", {}),
            requested_at=_parse_dt(data.get("requested_at")),
        )


@dataclass
class Follower:
    """
    A stored follower record.

    :param target_actor_id: The local resource URL being followed —
        normally an actor URL, but it may also be a local object id when a
        remote actor follows an object (e.g. a thread subscription, see
        FEP-efda "followable objects"). Empty string means the follower is
        not assigned to a specific actor (legacy or unassigned).
    """

    actor_id: str
    inbox: str
    shared_inbox: str = ""
    followed_at: datetime | None = None
    actor_data: dict = field(default_factory=dict)
    target_actor_id: str = ""

    def to_dict(self) -> dict:
        """Return a JSON-serializable dictionary."""
        return _normalize(asdict(self))

    @classmethod
    def build(cls, data: dict) -> "Follower":
        """Build a Follower from a dictionary."""
        return cls(
            actor_id=data.get("actor_id", ""),
            inbox=data.get("inbox", ""),
            shared_inbox=data.get("shared_inbox", ""),
            followed_at=_parse_dt(data.get("followed_at")),
            actor_data=data.get("actor_data", {}),
            target_actor_id=data.get("target_actor_id", ""),
        )
