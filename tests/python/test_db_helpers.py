"""
Tests for the SQLAlchemy storage helpers — async→sync URL bridging.
"""

import os

import pytest
import sqlalchemy as sa

from pubby._model import Interaction, InteractionType
from pubby.storage.adapters.db import (
    DbActivityPubStorage,
    init_db_storage,
    to_sync_url,
    upgrade_interaction_type,
)
from pubby.storage.adapters.db._helpers import _is_insufficient_privilege


class TestIsInsufficientPrivilege:
    def _make_error(self, **attrs):
        class FakeOrig(Exception):
            pass

        orig = FakeOrig("permission denied")
        for key, value in attrs.items():
            setattr(orig, key, value)
        return sa.exc.DBAPIError("ALTER TYPE x", {}, orig)

    def test_pgcode_42501_detected(self):
        assert _is_insufficient_privilege(self._make_error(pgcode="42501"))

    def test_sqlstate_42501_detected(self):
        assert _is_insufficient_privilege(self._make_error(sqlstate="42501"))

    def test_other_errors_not_detected(self):
        assert not _is_insufficient_privilege(self._make_error(pgcode="42P01"))
        assert not _is_insufficient_privilege(self._make_error())


class TestToSyncUrl:
    def test_aiosqlite_maps_to_sqlite(self):
        assert (
            to_sync_url("sqlite+aiosqlite:////tmp/pubby.db")
            == "sqlite:////tmp/pubby.db"
        )

    def test_asyncpg_maps_to_psycopg2(self):
        assert (
            to_sync_url("postgresql+asyncpg://user:pass@db.example.com/mydb")
            == "postgresql+psycopg2://user:pass@db.example.com/mydb"
        )

    @pytest.mark.parametrize(
        "url",
        [
            "sqlite:///:memory:",
            "sqlite:////tmp/pubby.db",
            "postgresql://user:pass@db.example.com/mydb",
            "postgresql+psycopg2://user:pass@db.example.com/mydb",
            "postgresql+psycopg://user:pass@db.example.com/mydb",
            "mysql+pymysql://user:pass@db.example.com/mydb",
        ],
    )
    def test_sync_urls_pass_through_unchanged(self, url):
        assert to_sync_url(url) == url

    def test_unknown_async_driver_raises(self):
        with pytest.raises(ValueError, match="asyncmy"):
            to_sync_url("mysql+asyncmy://user:pass@db.example.com/mydb")

    def test_driver_map_extends_defaults(self):
        assert (
            to_sync_url(
                "mysql+aiomysql://user:pass@db.example.com/mydb",
                driver_map={"mysql+aiomysql": "mysql+pymysql"},
            )
            == "mysql+pymysql://user:pass@db.example.com/mydb"
        )

    def test_driver_map_overrides_defaults(self):
        assert (
            to_sync_url(
                "postgresql+asyncpg://user:pass@db.example.com/mydb",
                driver_map={"postgresql+asyncpg": "postgresql+psycopg"},
            )
            == "postgresql+psycopg://user:pass@db.example.com/mydb"
        )

    def test_password_is_preserved(self):
        url = to_sync_url("postgresql+asyncpg://user:s3cret@db.example.com/mydb")
        assert "user:s3cret@db.example.com" in url

    def test_init_db_storage_accepts_async_url(self):
        """A known async driver URL is converted before create_engine."""
        storage = init_db_storage("sqlite+aiosqlite:///:memory:")
        assert isinstance(storage, DbActivityPubStorage)

    def test_init_db_storage_rejects_unknown_async_url(self):
        with pytest.raises(ValueError, match="aiomysql"):
            init_db_storage("mysql+aiomysql://user:pass@db.example.com/mydb")


class TestUpgradeInteractionType:
    def test_sqlite_is_noop(self):
        engine = sa.create_engine("sqlite:///:memory:")
        assert upgrade_interaction_type(engine) is False

    def test_sqlite_dislike_roundtrip(self):
        """On SQLite the enum is plain text — `dislike` stores directly."""
        storage = init_db_storage("sqlite:///:memory:")
        storage.store_interaction(
            Interaction(
                source_actor_id="https://lemmy.example/users/alice",
                target_resource="https://blog.example.com/post/1",
                interaction_type=InteractionType.DISLIKE,
            )
        )
        interactions = storage.get_interactions(
            "https://blog.example.com/post/1",
            interaction_type=InteractionType.DISLIKE,
        )
        assert len(interactions) == 1
        assert interactions[0].interaction_type == InteractionType.DISLIKE


# NOTE: this URL must point at a disposable database — the tests drop
# and recreate the `ap_interactions` table and the `interaction_type`
# enum on it.
POSTGRES_URL = os.environ.get("PUBBY_TEST_POSTGRES_URL")


def _require_disposable_postgres(url: str) -> None:
    """Refuse to run the destructive Postgres tests against a database
    whose name does not look disposable.  These tests drop the
    ``ap_interactions`` table and the ``interaction_type`` enum — a
    developer accidentally pointing ``PUBBY_TEST_POSTGRES_URL`` at a
    real database must get a loud failure, not data loss.  Set
    ``PUBBY_TEST_POSTGRES_DESTRUCTIVE=1`` to override."""
    database = sa.engine.make_url(url).database or ""
    if "test" in database or os.environ.get("PUBBY_TEST_POSTGRES_DESTRUCTIVE") == "1":
        return
    pytest.fail(
        f"PUBBY_TEST_POSTGRES_URL points at database {database!r}, whose "
        "name does not contain 'test'. These tests drop tables and enum "
        "types — refusing to run against a database that does not look "
        "disposable. Use a test database or set "
        "PUBBY_TEST_POSTGRES_DESTRUCTIVE=1."
    )


@pytest.mark.skipif(not POSTGRES_URL, reason="PUBBY_TEST_POSTGRES_URL not set")
class TestUpgradeInteractionTypePostgres:
    """Against a real Postgres: seed the pre-`dislike` enum, then upgrade."""

    @pytest.fixture(autouse=True)
    def _disposable_db_guard(self):
        _require_disposable_postgres(POSTGRES_URL)

    @pytest.fixture()
    def pg_engine(self):
        engine = sa.create_engine(POSTGRES_URL)
        with engine.begin() as conn:
            conn.execute(sa.text("DROP TABLE IF EXISTS ap_interactions"))
            conn.execute(sa.text("DROP TYPE IF EXISTS interaction_type"))
            # The pre-Dislike enum, as created by pubby <= 0.6.19.
            conn.execute(
                sa.text(
                    "CREATE TYPE interaction_type AS ENUM "
                    "('REPLY', 'LIKE', 'BOOST', 'MENTION', 'QUOTE')"
                )
            )
            conn.execute(
                sa.text(
                    "CREATE TABLE ap_interactions ("
                    " id serial PRIMARY KEY,"
                    " source_actor_id varchar NOT NULL,"
                    " target_resource varchar NOT NULL,"
                    " interaction_type interaction_type NOT NULL)"
                )
            )
        yield engine
        with engine.begin() as conn:
            conn.execute(sa.text("DROP TABLE IF EXISTS ap_interactions"))
            conn.execute(sa.text("DROP TYPE IF EXISTS interaction_type"))
        engine.dispose()

    def test_upgrade_adds_dislike_label(self, pg_engine):
        # Sanity: DISLIKE is rejected before the upgrade.
        with pg_engine.begin() as conn:
            with pytest.raises(sa.exc.DBAPIError):
                conn.execute(
                    sa.text(
                        "INSERT INTO ap_interactions"
                        " (source_actor_id, target_resource, interaction_type)"
                        " VALUES ('a', 't', 'DISLIKE')"
                    )
                )

        assert upgrade_interaction_type(pg_engine) is True

        with pg_engine.connect() as conn:
            labels = {
                row[0]
                for row in conn.execute(
                    sa.text(
                        "SELECT e.enumlabel FROM pg_enum e"
                        " JOIN pg_type t ON e.enumtypid = t.oid"
                        " WHERE t.typname = 'interaction_type'"
                    )
                )
            }
        assert "DISLIKE" in labels

        # A dislike row now stores — in the same or a later transaction.
        with pg_engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO ap_interactions"
                    " (source_actor_id, target_resource, interaction_type)"
                    " VALUES ('a', 't', 'DISLIKE')"
                )
            )

    def test_upgrade_is_idempotent(self, pg_engine):
        assert upgrade_interaction_type(pg_engine) is True
        assert upgrade_interaction_type(pg_engine) is True

    def test_upgrade_skipped_without_permission(self, pg_engine):
        """When the enum exists but the connecting role does not own it,
        the upgrade is skipped with a warning instead of crashing
        startup (insufficient_privilege, SQLSTATE 42501)."""
        url = sa.engine.make_url(POSTGRES_URL)
        role = "pubby_unprivileged"
        with pg_engine.begin() as conn:
            # Clean up leftovers from a previously failed run: the grant
            # must be revoked before the role can be dropped.
            role_exists = conn.execute(
                sa.text("SELECT 1 FROM pg_roles WHERE rolname = :role"),
                {"role": role},
            ).scalar()
            if role_exists:
                conn.execute(
                    sa.text(f"REVOKE CONNECT ON DATABASE {url.database} FROM {role}")
                )
                conn.execute(sa.text(f"DROP ROLE IF EXISTS {role}"))
            conn.execute(sa.text(f"CREATE ROLE {role} LOGIN PASSWORD 'unprivileged'"))
            conn.execute(sa.text(f"GRANT CONNECT ON DATABASE {url.database} TO {role}"))
        limited_url = url.set(username=role, password="unprivileged")
        limited = sa.create_engine(limited_url)
        try:
            assert upgrade_interaction_type(limited) is False
        finally:
            limited.dispose()
            with pg_engine.begin() as conn:
                conn.execute(
                    sa.text(f"REVOKE CONNECT ON DATABASE {url.database} FROM {role}")
                )
                conn.execute(sa.text(f"DROP ROLE IF EXISTS {role}"))

    def test_upgrade_skipped_when_type_absent(self):
        """A host-managed schema without the native enum must not crash
        startup — the upgrade is skipped with a warning instead."""
        engine = sa.create_engine(POSTGRES_URL)
        try:
            with engine.begin() as conn:
                conn.execute(sa.text("DROP TYPE IF EXISTS interaction_type"))
            assert upgrade_interaction_type(engine) is False
        finally:
            engine.dispose()
