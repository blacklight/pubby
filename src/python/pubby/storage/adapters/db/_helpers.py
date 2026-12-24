import logging
import threading
from typing import Mapping

import sqlalchemy as sa
from sqlalchemy.orm import declarative_base, sessionmaker

from ._model import (
    DbActivity,
    DbActorCache,
    DbFollower,
    DbFollowRequest,
    DbInteraction,
    DbQuoteRevocation,
)
from ._storage import DbActivityPubStorage

logger = logging.getLogger(__name__)

# Mapping from async SQLAlchemy drivers to their synchronous equivalents.
DEFAULT_ASYNC_DRIVER_MAP: Mapping[str, str] = {
    "sqlite+aiosqlite": "sqlite",
    "postgresql+asyncpg": "postgresql+psycopg2",
}


def _is_async_driver(drivername: str) -> bool:
    """Heuristic check for async DBAPI drivers (aiosqlite, asyncpg, …)."""
    driver = drivername.split("+", 1)[1] if "+" in drivername else ""
    return "async" in driver or driver.startswith("aio")


def to_sync_url(url: str, driver_map: Mapping[str, str] | None = None) -> str:
    """
    Return a sync-driver equivalent of an async SQLAlchemy URL.

    ``DbActivityPubStorage`` is synchronous; applications on an async
    database stack (``asyncpg``, ``aiosqlite``, …) can use this helper to
    derive a sync URL for :func:`init_db_storage`.

    Already-sync URLs are returned unchanged.  Async drivers with no entry
    in the (merged) driver map raise :exc:`ValueError`.

    :param url: SQLAlchemy database URL.
    :param driver_map: Optional map of ``async_driver -> sync_driver`` that
        extends or overrides :data:`DEFAULT_ASYNC_DRIVER_MAP` (e.g.
        ``{"postgresql+asyncpg": "postgresql+psycopg"}`` for psycopg3).
    :return: A SQLAlchemy URL using a synchronous driver.
    :raises ValueError: If the URL uses an unknown async driver.
    """
    parsed = sa.make_url(url)
    mapping = {**DEFAULT_ASYNC_DRIVER_MAP, **(driver_map or {})}

    if parsed.drivername in mapping:
        parsed = parsed.set(drivername=mapping[parsed.drivername])
        return parsed.render_as_string(hide_password=False)

    if _is_async_driver(parsed.drivername):
        raise ValueError(
            f"Unsupported async database driver: {parsed.drivername}. "
            "Pass a driver_map entry mapping it to a synchronous driver."
        )

    return url


def _is_insufficient_privilege(exc: sa.exc.DBAPIError) -> bool:
    """Whether a DBAPI error is Postgres ``insufficient_privilege``
    (SQLSTATE 42501).  psycopg2 exposes ``pgcode``, psycopg3
    ``sqlstate``."""
    orig = getattr(exc, "orig", None)
    return "42501" in (
        getattr(orig, "pgcode", None),
        getattr(orig, "sqlstate", None),
    )


def upgrade_interaction_type(engine: sa.Engine) -> bool:
    """
    Add the ``DISLIKE`` label to the Postgres ``interaction_type`` enum.

    SQLAlchemy's ``Enum(InteractionType)`` creates a native Postgres enum
    whose labels are the member *names* (``REPLY``, ``LIKE``, ``BOOST``,
    ``MENTION``, ``QUOTE``), and ``create_all`` never alters an existing
    type — so a database created before ``Dislike`` support rejects the
    new interaction kind.  This helper runs
    ``ALTER TYPE interaction_type ADD VALUE IF NOT EXISTS 'DISLIKE'`` on
    an ``AUTOCOMMIT`` connection, which is valid on every supported
    Postgres version (it sidesteps both the pre-12 in-transaction error
    and the commit-before-use rule), and is a no-op on other dialects
    (SQLite stores the enum as plain text).

    Hosts that pass ``create_tables=False`` to :func:`init_db_storage`
    and manage their own migrations must run this upgrade themselves (or
    replicate the ``ALTER TYPE`` in their migration chain) before storing
    ``dislike`` interactions.

    If the ``interaction_type`` enum does not exist on this database —
    for example a host-managed schema that stores interactions as plain
    ``VARCHAR``, or a non-default ``search_path`` — the upgrade is
    skipped with a warning instead of raising, so startup is not broken
    by a schema this helper does not own.  The same applies when the
    enum exists but the connecting role does not own it
    (``insufficient_privilege``): the ``ALTER TYPE`` is skipped with a
    warning rather than breaking startup.

    :param engine: SQLAlchemy engine.
    :return: ``True`` when the upgrade ran (Postgres with the enum type
        present), ``False`` otherwise.
    """
    if engine.dialect.name != "postgresql":
        return False
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        type_exists = conn.execute(
            sa.text("SELECT to_regtype('interaction_type') IS NOT NULL")
        ).scalar()
        if not type_exists:
            logger.warning(
                "Postgres enum type interaction_type not found — skipping "
                "the DISLIKE label upgrade. Host-managed schemas that store "
                "interactions without the native enum do not need it."
            )
            return False
        try:
            conn.execute(
                sa.text("ALTER TYPE interaction_type ADD VALUE IF NOT EXISTS 'DISLIKE'")
            )
        except sa.exc.DBAPIError as exc:
            if _is_insufficient_privilege(exc):
                logger.warning(
                    "Permission denied altering the interaction_type enum — "
                    "skipping the DISLIKE label upgrade. The connecting role "
                    "does not own the type; run the ALTER TYPE as the type "
                    "owner before storing dislike interactions."
                )
                return False
            raise
    logger.info("Postgres interaction_type enum upgraded with DISLIKE label")
    return True


def init_db_storage(
    engine: str | sa.Engine,
    *args,
    followers_table: str = "ap_followers",
    interactions_table: str = "ap_interactions",
    activities_table: str = "ap_activities",
    actor_cache_table: str = "ap_actor_cache",
    follow_requests_table: str = "ap_follow_requests",
    quote_revocations_table: str = "ap_quote_revocations",
    driver_map: Mapping[str, str] | None = None,
    create_tables: bool = True,
    **kwargs,
) -> DbActivityPubStorage:
    """
    Helper function that initializes a database storage for ActivityPub.

    Use this if you want to use a dedicated SQLAlchemy engine.
    Otherwise, extend the Db* models with your own table names, register
    them to your engine, and initialize a ``DbActivityPubStorage`` directly.

    The returned storage owns its engine and connection pool: create it
    once at startup and reuse the instance for the lifetime of the process
    (or use :func:`get_db_storage`, which memoizes by configuration). Each
    ``init_db_storage`` call builds a new engine — and, unless
    ``create_tables`` is disabled, runs ``create_all`` — so calling it per
    request leaks a connection pool per call.

    :param engine: SQLAlchemy engine (string URL or Engine instance).
        String URLs that use a known async driver are converted to their
        sync equivalent via :func:`to_sync_url` before ``create_engine``.
    :param followers_table: Table name for followers.
    :param interactions_table: Table name for interactions.
    :param activities_table: Table name for activities.
    :param actor_cache_table: Table name for the actor cache.
    :param follow_requests_table: Table name for pending follow requests.
    :param quote_revocations_table: Table name for recorded quote-authorization
        revocations (FEP-044f), created as ``ap_quote_revocations`` by default.
        Pass ``None`` to disable revocation tracking — revocation then raises
        ``NotImplementedError`` while serving stamps keeps working. With
        ``create_tables=False`` the table must exist in the application's own
        migrations (or pass ``None``) before stamps are served or revoked.
    :param driver_map: Optional async→sync driver overrides/extensions,
        forwarded to :func:`to_sync_url` when ``engine`` is a string URL.
    :param create_tables: Run ``Base.metadata.create_all`` on the engine
        (default ``True``). Pass ``False`` when tables are managed by the
        application's own migrations, or to skip the DDL round-trip when a
        storage is (re)created against an already-migrated database.
    :param args: Positional arguments for ``sa.create_engine``.
    :param kwargs: Keyword arguments for ``sa.create_engine``. Pool-bounding
        options (``pool_size``, ``max_overflow``, ``pool_timeout``,
        ``pool_recycle``, ``pool_pre_ping``) are worth passing explicitly
        on server databases: the default ``QueuePool`` size is
        ``pool_size=5, max_overflow=10`` per storage instance.
    :return: Configured DbActivityPubStorage instance.
    """
    Base = declarative_base()

    class DefaultDbFollower(Base, DbFollower):  # type: ignore
        __tablename__ = followers_table

    class DefaultDbInteraction(Base, DbInteraction):  # type: ignore
        __tablename__ = interactions_table

    class DefaultDbActivity(Base, DbActivity):  # type: ignore
        __tablename__ = activities_table

    class DefaultDbActorCache(Base, DbActorCache):  # type: ignore
        __tablename__ = actor_cache_table

    class DefaultDbFollowRequest(Base, DbFollowRequest):  # type: ignore
        __tablename__ = follow_requests_table

    quote_revocation_model = None
    if quote_revocations_table is not None:

        class DefaultDbQuoteRevocation(Base, DbQuoteRevocation):  # type: ignore
            __tablename__ = quote_revocations_table

        quote_revocation_model = DefaultDbQuoteRevocation

    if isinstance(engine, str):
        engine = sa.create_engine(to_sync_url(engine, driver_map), *args, **kwargs)

    if create_tables:
        Base.metadata.create_all(engine)
        upgrade_interaction_type(engine)
    return DbActivityPubStorage(
        engine=engine,
        follower_model=DefaultDbFollower,
        interaction_model=DefaultDbInteraction,
        activity_model=DefaultDbActivity,
        actor_cache_model=DefaultDbActorCache,
        follow_request_model=DefaultDbFollowRequest,
        quote_revocation_model=quote_revocation_model,
        session_factory=sessionmaker(bind=engine),
    )


# Storage instances memoized by :func:`get_db_storage`, keyed on the full
# initialization configuration (engine URL + create_engine args + table
# names). Each storage owns an engine with a connection pool, so repeated
# ``init_db_storage`` calls would leak one pool per call — enough to exhaust
# the database's ``max_connections`` during a federation traffic burst on
# its own.
_storage_cache: dict = {}
_storage_lock = threading.Lock()


def _storage_cache_key(engine, args, kwargs) -> tuple:
    engine_key = engine if isinstance(engine, str) else id(engine)
    return (
        engine_key,
        repr(args),
        repr(sorted((k, repr(v)) for k, v in kwargs.items())),
    )


def get_db_storage(engine: str | sa.Engine, *args, **kwargs) -> DbActivityPubStorage:
    """
    Return a shared ``DbActivityPubStorage``, creating it on first use.

    Memoized variant of :func:`init_db_storage`: all arguments are forwarded
    verbatim (table names, ``driver_map``, ``create_tables``, engine kwargs
    — including pool bounds such as ``pool_size``/``max_overflow``), and the
    result is cached per unique argument combination. Tests or applications
    that need a fresh backend can reset with :func:`reset_db_storage`.

    :param engine: SQLAlchemy engine (string URL or Engine instance).
    :return: The shared ``DbActivityPubStorage`` for the given arguments.
    """
    key = _storage_cache_key(engine, args, kwargs)
    if key not in _storage_cache:
        with _storage_lock:
            if key not in _storage_cache:
                _storage_cache[key] = init_db_storage(engine, *args, **kwargs)
    return _storage_cache[key]


def reset_db_storage() -> None:
    """Drop every memoized storage instance, disposing their engines.

    For tests and config reloads: the dropped storages' connection pools
    are disposed so they do not keep database connections open past their
    usefulness.
    """
    with _storage_lock:
        storages = list(_storage_cache.values())
        _storage_cache.clear()
    for storage in storages:
        storage.engine.dispose()
