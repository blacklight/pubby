"""
Tests for consent-respecting quotes (FEP-044f): revocation of issued
authorizations, inbound Reject/Delete callbacks and quoting-post validation.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from pubby.cache import quote_authorization_key
from pubby.handlers import ActivityPubHandler
from pubby.handlers._inbox import InboxProcessor
from pubby.storage import ActivityPubStorage
from pubby.storage.adapters.db import init_db_storage
from pubby.storage.adapters.file import FileActivityPubStorage

QUOTER = "https://remote.example.com/users/bob"
QUOTED = "https://blog.example.com/post/1"
REMOTE_QUOTED = "https://mastodon.example.org/users/carol/statuses/9"
OTHER = "https://other.example.net/users/eve"
LOCAL_ACTOR = "https://blog.example.com/ap/actor"


def _serve_remote(mock_requests, quoted=QUOTED, quoting_author=QUOTER):
    """Serve the quoter's actor and its quoting post as remote documents."""

    def get(url, **_kwargs):
        if url == QUOTER:
            doc = {"id": QUOTER, "type": "Person", "inbox": f"{QUOTER}/inbox"}
        elif url == OTHER:
            doc = {"id": OTHER, "type": "Person", "inbox": f"{OTHER}/inbox"}
        elif url.startswith(f"{QUOTER}/statuses/"):
            doc = {
                "id": url,
                "type": "Note",
                "attributedTo": quoting_author,
                "quote": quoted,
            }
        else:
            raise ValueError(f"unexpected fetch {url}")
        resp = MagicMock(status_code=200)
        resp.json.return_value = doc
        resp.raise_for_status = MagicMock()
        return resp

    mock_requests.get.side_effect = get
    mock_requests.post.return_value = MagicMock(status_code=202)


def _quote_request(instrument=None):
    return {
        "id": f"{QUOTER}/statuses/1/quote",
        "type": "QuoteRequest",
        "actor": QUOTER,
        "object": QUOTED,
        "instrument": instrument if instrument is not None else f"{QUOTER}/statuses/1",
    }


def _processor(private_key, storage=None, **kwargs):
    if storage is None:
        storage = MagicMock()
        storage.get_cached_actor.return_value = None
        storage.is_quote_revoked.return_value = False
    return InboxProcessor(
        storage=storage,
        actor_id=LOCAL_ACTOR,
        private_key=private_key,
        key_id=f"{LOCAL_ACTOR}#main-key",
        **kwargs,
    )


@pytest.fixture(params=["file", "db"])
def storage(request, tmp_path):
    if request.param == "file":
        return FileActivityPubStorage(data_dir=tmp_path)
    return init_db_storage(
        "sqlite:///:memory:", quote_revocations_table="ap_quote_revocations"
    )


@pytest.fixture
def handler(tmp_path, private_key):
    return ActivityPubHandler(
        storage=FileActivityPubStorage(data_dir=tmp_path),
        actor_config={
            "base_url": "https://blog.example.com",
            "username": "blog",
            "name": "Blog",
        },
        private_key=private_key,
        async_delivery=False,
    )


class TestDeleteQuoteAuthorization:
    def test_delete_removes_the_stored_authorization(self, storage):
        auth_id = f"{LOCAL_ACTOR}/quote_authorizations/1"
        storage.store_quote_authorization(auth_id, {"id": auth_id})

        assert storage.delete_quote_authorization(auth_id) is True
        assert storage.get_quote_authorization(auth_id) is None
        assert storage.delete_quote_authorization(auth_id) is False

    def test_base_default_refuses_rather_than_keeping_quotes_valid(self):
        with pytest.raises(NotImplementedError):
            ActivityPubStorage.delete_quote_authorization(object(), f"{OTHER}/q/1")


class TestRevokeQuoteAuthorization:
    @patch("pubby.handlers._outbox.requests")
    @patch("pubby.handlers._inbox.requests")
    @patch("pubby.handlers._outbox.deliver_activity", return_value=202)
    def test_revoked_authorization_is_no_longer_served(
        self, mock_deliver, mock_inbox_requests, mock_outbox_requests, handler
    ):
        _serve_remote(mock_inbox_requests)
        _serve_remote(mock_outbox_requests)
        auth_id = handler.inbox.process(_quote_request(), skip_verification=True)[
            "result"
        ]
        assert handler.get_quote_authorization(auth_id) is not None

        assert handler.revoke_quote_authorization(auth_id, QUOTER) is True

        assert handler.get_quote_authorization(auth_id) is None

    @patch("pubby.handlers._outbox.requests")
    @patch("pubby.handlers._inbox.requests")
    @patch("pubby.handlers._outbox.deliver_activity", return_value=202)
    def test_revoking_an_already_revoked_authorization_resends_the_delete(
        self, mock_deliver, mock_inbox_requests, mock_outbox_requests, handler
    ):
        """A failed delivery can be retried: the second call on a revoked
        stamp sends the Delete again instead of returning False."""
        _serve_remote(mock_inbox_requests)
        _serve_remote(mock_outbox_requests)
        auth_id = handler.inbox.process(_quote_request(), skip_verification=True)[
            "result"
        ]

        assert handler.revoke_quote_authorization(auth_id, QUOTER) is True
        assert handler.revoke_quote_authorization(auth_id, QUOTER) is True

        assert mock_deliver.call_count == 2
        for call in mock_deliver.call_args_list:
            delete = call[0][0]
            assert delete["type"] == "Delete"
            assert delete["object"] == auth_id

    @patch("pubby.handlers._outbox.requests")
    @patch("pubby.handlers._inbox.requests")
    @patch("pubby.handlers._outbox.deliver_activity", return_value=202)
    def test_delete_names_only_the_authorization_id(
        self, mock_deliver, mock_inbox_requests, mock_outbox_requests, handler
    ):
        _serve_remote(mock_inbox_requests)
        _serve_remote(mock_outbox_requests)
        auth_id = handler.inbox.process(_quote_request(), skip_verification=True)[
            "result"
        ]

        handler.revoke_quote_authorization(auth_id, QUOTER)

        mock_deliver.assert_called_once()
        delete, inbox_url = mock_deliver.call_args[0][:2]
        assert inbox_url == f"{QUOTER}/inbox"
        assert delete["type"] == "Delete"
        assert delete["actor"] == handler.actor_id
        assert delete["to"] == [QUOTER]
        assert delete["object"] == auth_id
        assert "instrument" not in json.dumps(delete)
        assert QUOTED not in json.dumps(delete)

    @patch("pubby.handlers._outbox.requests")
    @patch("pubby.handlers._inbox.requests")
    @patch("pubby.handlers._outbox.deliver_activity", return_value=202)
    def test_revocation_invalidates_the_cached_authorization(
        self, mock_deliver, mock_inbox_requests, mock_outbox_requests, handler
    ):
        _serve_remote(mock_inbox_requests)
        _serve_remote(mock_outbox_requests)
        auth_id = handler.inbox.process(_quote_request(), skip_verification=True)[
            "result"
        ]

        with patch.object(handler, "_invalidate_cached_documents") as invalidate:
            handler.revoke_quote_authorization(auth_id, QUOTER)

        invalidate.assert_called_once_with(quote_authorization_key(auth_id))

    def test_refuses_to_revoke_an_authorization_issued_by_someone_else(self, handler):
        auth_id = f"{OTHER}/quote_authorizations/1"
        handler.storage.store_quote_authorization(
            auth_id, {"id": auth_id, "attributedTo": OTHER}
        )

        with pytest.raises(ValueError):
            handler.revoke_quote_authorization(auth_id, QUOTER)
        assert handler.get_quote_authorization(auth_id) is not None

    def test_unknown_authorization_returns_false(self, handler):
        assert (
            handler.revoke_quote_authorization(
                f"{LOCAL_ACTOR}/quote_authorizations/missing", QUOTER
            )
            is False
        )


class TestInboundRejection:
    def test_reject_from_the_quoted_author_fires_the_callback(self, private_key):
        rejected = MagicMock()
        processor = _processor(private_key, on_quote_rejected=rejected)
        reject = {
            "type": "Reject",
            "actor": "https://mastodon.example.org/users/carol",
            "object": {
                "type": "QuoteRequest",
                "actor": LOCAL_ACTOR,
                "object": REMOTE_QUOTED,
                "instrument": f"{LOCAL_ACTOR}/statuses/1",
            },
        }

        processor.process(reject, skip_verification=True)

        rejected.assert_called_once_with(
            REMOTE_QUOTED,
            f"{LOCAL_ACTOR}/statuses/1",
            "https://mastodon.example.org/users/carol",
        )

    def test_reject_from_a_third_party_is_ignored(self, private_key):
        rejected = MagicMock()
        processor = _processor(private_key, on_quote_rejected=rejected)
        reject = {
            "type": "Reject",
            "actor": OTHER,
            "object": {
                "type": "QuoteRequest",
                "actor": LOCAL_ACTOR,
                "object": REMOTE_QUOTED,
                "instrument": f"{LOCAL_ACTOR}/statuses/1",
            },
        }

        processor.process(reject, skip_verification=True)

        rejected.assert_not_called()


class TestInboundRevocation:
    def test_delete_of_an_authorization_fires_the_callback(self, private_key):
        revoked = MagicMock()
        auth_id = f"{OTHER}/quote_authorizations/1"
        processor = _processor(private_key, on_quote_revoked=revoked)

        processor.process(
            {"type": "Delete", "actor": OTHER, "object": auth_id},
            skip_verification=True,
        )

        revoked.assert_called_once_with(auth_id, OTHER)

    def test_delete_naming_an_id_on_another_host_is_ignored(self, private_key):
        revoked = MagicMock()
        processor = _processor(private_key, on_quote_revoked=revoked)

        processor.process(
            {
                "type": "Delete",
                "actor": OTHER,
                "object": f"{LOCAL_ACTOR}/quote_authorizations/1",
            },
            skip_verification=True,
        )

        revoked.assert_not_called()

    def test_deleting_the_actor_does_not_fire_the_callback(self, private_key):
        revoked = MagicMock()
        processor = _processor(private_key, on_quote_revoked=revoked)

        processor.process(
            {"type": "Delete", "actor": OTHER, "object": OTHER},
            skip_verification=True,
        )

        revoked.assert_not_called()


class TestQuoteRequestInstrument:
    @patch("pubby.handlers._inbox.requests")
    def test_bare_instrument_is_dereferenced_and_accepted(
        self, mock_requests, private_key
    ):
        _serve_remote(mock_requests)
        processor = _processor(private_key)

        result = processor.process(_quote_request(), skip_verification=True)

        assert result is not None
        assert result["type"] == "Accept"

    @pytest.mark.parametrize(
        "quoting_author, quoted",
        [
            pytest.param(OTHER, QUOTED, id="attributed-to-someone-else"),
            pytest.param(QUOTER, f"{LOCAL_ACTOR}/x", id="quotes-another-object"),
        ],
    )
    @patch("pubby.handlers._inbox.requests")
    def test_quoting_post_must_be_theirs_and_quote_the_target(
        self, mock_requests, private_key, quoting_author, quoted
    ):
        _serve_remote(mock_requests, quoted=quoted, quoting_author=quoting_author)
        storage = MagicMock()
        storage.is_quote_revoked.return_value = False
        processor = _processor(
            private_key, storage, quote_policy=MagicMock(return_value="approve")
        )

        result = processor.process(_quote_request(), skip_verification=True)

        assert result is None
        storage.store_quote_authorization.assert_not_called()
        mock_requests.post.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_instrument_on_another_host_is_refused(self, mock_requests, private_key):
        embedded = {
            "id": f"{OTHER}/statuses/1",
            "type": "Note",
            "attributedTo": QUOTER,
            "quote": QUOTED,
        }
        storage = MagicMock()
        processor = _processor(private_key, storage)

        result = processor.process(
            _quote_request(instrument=embedded), skip_verification=True
        )

        assert result is None
        storage.store_quote_authorization.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_undereferenceable_instrument_is_refused(self, mock_requests, private_key):
        mock_requests.get.side_effect = ConnectionError("unreachable")
        storage = MagicMock()
        processor = _processor(private_key, storage)

        result = processor.process(_quote_request(), skip_verification=True)

        assert result is None
        storage.store_quote_authorization.assert_not_called()


class TestQuoteRevocationState:
    """Revocations must outlive the deleted stamp (review-03 B1/W1)."""

    def test_mark_revoked_hides_the_document_and_persists(self, storage):
        auth_id = f"{LOCAL_ACTOR}/quote_authorizations/1"
        storage.store_quote_authorization(auth_id, {"id": auth_id})

        assert storage.mark_quote_revoked(auth_id) is True
        assert storage.is_quote_revoked(auth_id) is True
        assert storage.get_quote_authorization(auth_id) is None
        assert storage.delete_quote_authorization(auth_id) is False

    def test_mark_revoked_without_a_stored_authorization_returns_false(self, storage):
        assert (
            storage.mark_quote_revoked(f"{LOCAL_ACTOR}/quote_authorizations/x") is False
        )
        assert (
            storage.is_quote_revoked(f"{LOCAL_ACTOR}/quote_authorizations/x") is False
        )

    def test_clear_revoked_allows_approval_again(self, storage):
        auth_id = f"{LOCAL_ACTOR}/quote_authorizations/2"
        storage.store_quote_authorization(auth_id, {"id": auth_id})
        storage.mark_quote_revoked(auth_id)

        assert storage.clear_quote_revoked(auth_id) is True
        assert storage.is_quote_revoked(auth_id) is False
        assert storage.clear_quote_revoked(auth_id) is False

    def test_storing_does_not_resurrect_a_revoked_authorization(self, storage):
        """A redelivered approval must not overwrite the tombstone
        (review-05 W3): the file adapter refuses the write, SQL keeps the
        stamp hidden behind the marker."""
        auth_id = f"{LOCAL_ACTOR}/quote_authorizations/3"
        storage.store_quote_authorization(auth_id, {"id": auth_id})
        storage.mark_quote_revoked(auth_id)

        storage.store_quote_authorization(auth_id, {"id": auth_id})

        assert storage.is_quote_revoked(auth_id) is True
        assert storage.get_quote_authorization(auth_id) is None

    def test_base_default_refuses_to_forget_a_revocation(self):
        with pytest.raises(NotImplementedError):
            ActivityPubStorage.mark_quote_revoked(object(), f"{OTHER}/q/1")


class TestDbRevocationStorage:
    """The SQL adapter tracks revocations out of the box (review-04 W2/W3)."""

    def test_db_revocation_model_is_exported(self):
        from pubby.storage.adapters.db import DbQuoteRevocation

        assert hasattr(DbQuoteRevocation, "authorization_id")

    def test_init_db_storage_creates_the_revocation_table_by_default(self):
        storage = init_db_storage("sqlite:///:memory:")
        auth_id = f"{LOCAL_ACTOR}/quote_authorizations/1"
        storage.store_quote_authorization(auth_id, {"id": auth_id})

        assert storage.mark_quote_revoked(auth_id) is True
        assert storage.is_quote_revoked(auth_id) is True
        assert storage.get_quote_authorization(auth_id) is None

    def test_init_db_storage_can_disable_revocation_tracking(self):
        storage = init_db_storage("sqlite:///:memory:", quote_revocations_table=None)
        auth_id = f"{LOCAL_ACTOR}/quote_authorizations/1"
        storage.store_quote_authorization(auth_id, {"id": auth_id})

        assert storage.is_quote_revoked(auth_id) is False
        assert storage.get_quote_authorization(auth_id) is not None
        with pytest.raises(NotImplementedError):
            storage.mark_quote_revoked(auth_id)

    def test_failed_marker_write_rolls_back_the_delete(self):
        """The marker write and the delete share one transaction: a marker
        write that fails must not leave the authorization deleted but the
        revocation unrecorded (review-04 W6). Only the marker insert fails
        — the delete is staged in the same flush — so a passing test means
        the transaction really rolled back (review-05 W4)."""
        import sqlalchemy as sa

        storage = init_db_storage("sqlite:///:memory:")
        auth_id = f"{LOCAL_ACTOR}/quote_authorizations/1"
        storage.store_quote_authorization(auth_id, {"id": auth_id})

        # Fail only the marker insert, not every commit.
        with storage.engine.connect() as conn:
            conn.execute(
                sa.text(
                    "CREATE TRIGGER fail_marker_insert BEFORE INSERT ON "
                    "ap_quote_revocations "
                    "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
                )
            )
            conn.commit()

        with pytest.raises(sa.exc.IntegrityError):
            storage.mark_quote_revoked(auth_id)

        assert (
            storage.get_quote_authorization(auth_id) is not None
        ), "the delete must roll back with the failed marker write"
        assert storage.is_quote_revoked(auth_id) is False

    def test_documented_revocation_schema_works_with_create_tables_false(
        self, tmp_path
    ):
        """A host-managed schema built to the CHANGELOG's documented
        columns must work (review-06 W2): the model maps exactly those
        columns, so `create_tables=False` needs no extra ones."""
        import sqlalchemy as sa

        url = f"sqlite:///{tmp_path}/host.sqlite"
        init_db_storage(url).engine.dispose()
        # Replace the created table with one built to the documented
        # columns, then open the storage the way a host-managed schema does.
        engine = sa.create_engine(url)
        with engine.connect() as conn:
            conn.execute(sa.text("DROP TABLE ap_quote_revocations"))
            conn.execute(
                sa.text(
                    "CREATE TABLE ap_quote_revocations ("
                    "authorization_id TEXT NOT NULL PRIMARY KEY, "
                    "authorization_data JSON NOT NULL, "
                    "created_at DATETIME NOT NULL)"
                )
            )
            conn.commit()
        engine.dispose()

        storage = init_db_storage(url, create_tables=False)
        auth_id = f"{LOCAL_ACTOR}/quote_authorizations/1"
        storage.store_quote_authorization(auth_id, {"id": auth_id})

        assert storage.is_quote_revoked(auth_id) is False
        assert storage.mark_quote_revoked(auth_id) is True
        assert storage.is_quote_revoked(auth_id) is True
        assert storage.get_quote_authorization(auth_id) is None
        assert storage.clear_quote_revoked(auth_id) is True


class TestRevocationLifecycle:
    @patch("pubby.handlers._outbox.requests")
    @patch("pubby.handlers._inbox.requests")
    @patch("pubby.handlers._outbox.deliver_activity", return_value=202)
    def test_repeated_request_resolves_to_one_stamp_and_revocation_sticks(
        self, mock_deliver, mock_inbox_requests, mock_outbox_requests, handler
    ):
        _serve_remote(mock_inbox_requests)
        _serve_remote(mock_outbox_requests)
        first = handler.inbox.process(_quote_request(), skip_verification=True)
        second = handler.inbox.process(_quote_request(), skip_verification=True)
        auth_id = first["result"]
        assert second["result"] == auth_id

        assert handler.revoke_quote_authorization(auth_id, QUOTER) is True

        again = handler.inbox.process(_quote_request(), skip_verification=True)
        assert again["type"] == "Reject"
        assert handler.get_quote_authorization(auth_id) is None

        assert handler.storage.clear_quote_revoked(auth_id) is True
        cleared = handler.inbox.process(_quote_request(), skip_verification=True)
        assert cleared["type"] == "Accept"
        assert cleared["result"] == auth_id

    @patch("pubby.handlers._outbox.requests")
    @patch("pubby.handlers._inbox.requests")
    @patch("pubby.handlers._outbox.deliver_activity", return_value=202)
    def test_redelivery_racing_a_revocation_is_rejected(
        self,
        mock_deliver,
        mock_inbox_requests,
        mock_outbox_requests,
        tmp_path,
        private_key,
    ):
        """A QuoteRequest that races the author's revocation must not
        resurrect the quote (review-05 W3): the approval path re-checks
        the revocation after storing."""
        _serve_remote(mock_inbox_requests)
        _serve_remote(mock_outbox_requests)
        state = {}

        def quote_policy(quoted, quoting, requester):
            if state.get("id"):
                handler.revoke_quote_authorization(state["id"], QUOTER)
            return "approve"

        handler = ActivityPubHandler(
            storage=FileActivityPubStorage(data_dir=tmp_path),
            actor_config={
                "base_url": "https://blog.example.com",
                "username": "blog",
                "name": "Blog",
            },
            private_key=private_key,
            async_delivery=False,
            quote_policy=quote_policy,
        )
        state["id"] = handler.inbox.process(_quote_request(), skip_verification=True)[
            "result"
        ]

        racing = handler.inbox.process(_quote_request(), skip_verification=True)

        assert racing["type"] == "Reject"
        assert handler.get_quote_authorization(state["id"]) is None
        assert handler.storage.is_quote_revoked(state["id"]) is True


class TestRevocationDelivery:
    @patch("pubby.handlers._inbox.requests")
    def test_revocation_goes_through_the_custom_delivery_hook(
        self, mock_inbox_requests, tmp_path, private_key
    ):
        _serve_remote(mock_inbox_requests)
        delivered = []
        handler = ActivityPubHandler(
            storage=FileActivityPubStorage(data_dir=tmp_path),
            actor_config={
                "base_url": "https://blog.example.com",
                "username": "blog",
                "name": "Blog",
            },
            private_key=private_key,
            async_delivery=False,
            deliver=lambda inbox_url, activity: delivered.append((inbox_url, activity)),
        )
        auth_id = handler.inbox.process(_quote_request(), skip_verification=True)[
            "result"
        ]
        delivered.clear()

        assert handler.revoke_quote_authorization(auth_id, QUOTER) is True

        assert len(delivered) == 1
        inbox_url, delete = delivered[0]
        assert inbox_url == f"{QUOTER}/inbox"
        assert delete["type"] == "Delete"
        assert delete["object"] == auth_id

    @patch("pubby.handlers._outbox.requests")
    @patch("pubby.handlers._inbox.requests")
    @patch("pubby.handlers._outbox.deliver_activity", return_value=202)
    def test_revocation_addresses_the_extra_recipients(
        self, mock_deliver, mock_inbox_requests, mock_outbox_requests, handler
    ):
        _serve_remote(mock_inbox_requests)
        _serve_remote(mock_outbox_requests)
        auth_id = handler.inbox.process(_quote_request(), skip_verification=True)[
            "result"
        ]

        handler.revoke_quote_authorization(
            auth_id, QUOTER, extra_recipients=[OTHER, QUOTER]
        )

        assert mock_deliver.call_count == 2
        deletes = [call[0][0] for call in mock_deliver.call_args_list]
        inboxes = [call[0][1] for call in mock_deliver.call_args_list]
        assert sorted(inboxes) == sorted([f"{QUOTER}/inbox", f"{OTHER}/inbox"])
        for delete in deletes:
            assert delete["type"] == "Delete"
            assert delete["to"] == [QUOTER, OTHER]
            assert delete["object"] == auth_id


class TestInboundRejectionGating:
    def test_reject_of_another_actors_request_is_ignored(self, private_key):
        rejected = MagicMock()
        processor = _processor(private_key, on_quote_rejected=rejected)
        reject = {
            "type": "Reject",
            "actor": "https://mastodon.example.org/users/carol",
            "object": {
                "type": "QuoteRequest",
                "actor": OTHER,
                "object": REMOTE_QUOTED,
                "instrument": f"{OTHER}/statuses/1",
            },
        }

        processor.process(reject, skip_verification=True)

        rejected.assert_not_called()

    def test_reject_without_an_instrument_is_ignored(self, private_key):
        rejected = MagicMock()
        processor = _processor(private_key, on_quote_rejected=rejected)
        reject = {
            "type": "Reject",
            "actor": "https://mastodon.example.org/users/carol",
            "object": {
                "type": "QuoteRequest",
                "actor": LOCAL_ACTOR,
                "object": REMOTE_QUOTED,
            },
        }

        processor.process(reject, skip_verification=True)

        rejected.assert_not_called()


class TestQuoteRequestInstrumentHost:
    @patch("pubby.handlers._inbox.requests")
    def test_foreign_bare_instrument_is_never_fetched(self, mock_requests, private_key):
        storage = MagicMock()
        storage.is_quote_revoked.return_value = False
        processor = _processor(private_key, storage)

        result = processor.process(
            _quote_request(instrument=f"{OTHER}/statuses/1"), skip_verification=True
        )

        assert result is None
        mock_requests.get.assert_not_called()
        storage.store_quote_authorization.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_list_attributedto_instrument_is_accepted(self, mock_requests, private_key):
        _serve_remote(mock_requests)
        storage = MagicMock()
        storage.is_quote_revoked.return_value = False
        processor = _processor(private_key, storage)
        embedded = {
            "id": f"{QUOTER}/statuses/1",
            "type": "Note",
            "attributedTo": [{"id": QUOTER}],
            "quote": QUOTED,
        }

        result = processor.process(
            _quote_request(instrument=embedded), skip_verification=True
        )

        assert result is not None
        assert result["type"] == "Accept"
