"""
Tests for inbox processing — Follow, Undo, Create, Like, Announce, Delete.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from pubby._exceptions import SignatureVerificationError
from pubby._model import (
    FollowPolicy,
    InteractionType,
)
from pubby.crypto import sign_request
from pubby.crypto._keys import export_public_key_pem, generate_rsa_keypair
from pubby.handlers._inbox import InboxProcessor


@pytest.fixture
def mock_storage():
    storage = MagicMock()
    storage.get_cached_actor.return_value = None
    storage.get_followers.return_value = []
    storage.is_quote_revoked.return_value = False
    return storage


@pytest.fixture
def inbox_processor(mock_storage, private_key):
    return InboxProcessor(
        storage=mock_storage,
        actor_id="https://blog.example.com/ap/actor",
        private_key=private_key,
        key_id="https://blog.example.com/ap/actor#main-key",
    )


def _remote_actor_data(actor_id="https://remote.example.com/users/alice"):
    return {
        "id": actor_id,
        "type": "Person",
        "preferredUsername": "alice",
        "name": "Alice",
        "inbox": f"{actor_id}/inbox",
        "outbox": f"{actor_id}/outbox",
        "followers": f"{actor_id}/followers",
        "following": f"{actor_id}/following",
        "url": actor_id,
        "publicKey": {
            "id": f"{actor_id}#main-key",
            "owner": actor_id,
            "publicKeyPem": "-----BEGIN PUBLIC KEY-----\ntest\n-----END PUBLIC KEY-----",
        },
        "icon": {"type": "Image", "url": "https://remote.example.com/avatar.png"},
        "endpoints": {"sharedInbox": "https://remote.example.com/inbox"},
    }


class TestHandleFollow:
    @patch("pubby.handlers._inbox.requests")
    def test_follow_stores_follower_and_sends_accept(
        self, mock_requests, inbox_processor, mock_storage
    ):
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        # Mock fetching the actor
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp
        mock_requests.post.return_value = MagicMock(status_code=202)

        activity = {
            "id": f"{actor_id}/activities/follow-1",
            "type": "Follow",
            "actor": actor_id,
            "object": "https://blog.example.com/ap/actor",
        }

        result = inbox_processor.process(activity, skip_verification=True)

        # Should store follower
        mock_storage.store_follower.assert_called_once()
        follower = mock_storage.store_follower.call_args[0][0]
        assert follower.actor_id == actor_id
        assert follower.inbox == f"{actor_id}/inbox"
        assert follower.shared_inbox == "https://remote.example.com/inbox"
        assert follower.target_actor_id == "https://blog.example.com/ap/actor"

        # Should send Accept
        assert result is not None
        assert result["type"] == "Accept"

        # Should POST to the follower's inbox
        mock_requests.post.assert_called_once()

    @patch("pubby.handlers._inbox.requests")
    def test_follow_local_object_stored_scoped_to_object(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """A Follow of a local object (thread subscription) is stored under the object id."""
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp
        mock_requests.post.return_value = MagicMock(status_code=202)

        object_id = "https://blog.example.com/post/42"
        activity = {
            "id": f"{actor_id}/activities/follow-obj",
            "type": "Follow",
            "actor": actor_id,
            "object": object_id,
        }

        result = inbox_processor.process(activity, skip_verification=True)

        mock_storage.store_follower.assert_called_once()
        follower = mock_storage.store_follower.call_args[0][0]
        assert follower.actor_id == actor_id
        assert follower.target_actor_id == object_id
        assert result is not None and result["type"] == "Accept"

    @patch("pubby.handlers._inbox.requests")
    def test_follow_remote_target_dropped(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """A Follow of a remote actor or object is ignored — no follower, no Accept."""
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/follow-remote",
            "type": "Follow",
            "actor": actor_id,
            "object": "https://other.example.com/users/carol",
        }

        result = inbox_processor.process(activity, skip_verification=True)

        mock_storage.store_follower.assert_not_called()
        mock_requests.post.assert_not_called()
        assert result is None


class TestFollowPolicy:
    def _processor(self, mock_storage, private_key, follow_policy):
        return InboxProcessor(
            storage=mock_storage,
            actor_id="https://blog.example.com/ap/actor",
            private_key=private_key,
            key_id="https://blog.example.com/ap/actor#main-key",
            follow_policy=follow_policy,
        )

    def _mock_actor_fetch(self, mock_requests, actor_id):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = _remote_actor_data(actor_id)
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

    def _follow_activity(self, actor_id):
        return {
            "id": f"{actor_id}/activities/follow-1",
            "type": "Follow",
            "actor": actor_id,
            "object": "https://blog.example.com/ap/actor",
        }

    @patch("pubby.handlers._inbox.requests")
    def test_manual_policy_stores_request_without_accept(
        self, mock_requests, mock_storage, private_key
    ):
        actor_id = "https://remote.example.com/users/alice"
        self._mock_actor_fetch(mock_requests, actor_id)

        processor = self._processor(
            mock_storage, private_key, lambda *_: FollowPolicy.MANUAL
        )
        result = processor.process(
            self._follow_activity(actor_id), skip_verification=True
        )

        assert result is None
        mock_storage.store_follower.assert_not_called()
        mock_storage.store_follow_request.assert_called_once()
        request = mock_storage.store_follow_request.call_args[0][0]
        assert request.actor_id == actor_id
        assert request.target_actor_id == "https://blog.example.com/ap/actor"
        assert request.inbox == f"{actor_id}/inbox"
        assert request.shared_inbox == "https://remote.example.com/inbox"
        assert request.activity["type"] == "Follow"
        mock_requests.post.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_manual_policy_accepts_string_value(
        self, mock_requests, mock_storage, private_key
    ):
        actor_id = "https://remote.example.com/users/alice"
        self._mock_actor_fetch(mock_requests, actor_id)

        processor = self._processor(mock_storage, private_key, lambda *_: "manual")
        processor.process(self._follow_activity(actor_id), skip_verification=True)

        mock_storage.store_follow_request.assert_called_once()
        mock_requests.post.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_manual_policy_falls_back_to_accept_when_unsupported(
        self, mock_requests, mock_storage, private_key
    ):
        actor_id = "https://remote.example.com/users/alice"
        self._mock_actor_fetch(mock_requests, actor_id)
        mock_requests.post.return_value = MagicMock(status_code=202)
        mock_storage.store_follow_request.side_effect = NotImplementedError

        processor = self._processor(
            mock_storage, private_key, lambda *_: FollowPolicy.MANUAL
        )
        result = processor.process(
            self._follow_activity(actor_id), skip_verification=True
        )

        mock_storage.store_follower.assert_called_once()
        assert result is not None and result["type"] == "Accept"

    @patch("pubby.handlers._inbox.requests")
    def test_reject_policy_sends_reject_without_storing(
        self, mock_requests, mock_storage, private_key
    ):
        actor_id = "https://remote.example.com/users/alice"
        self._mock_actor_fetch(mock_requests, actor_id)
        mock_requests.post.return_value = MagicMock(status_code=202)

        processor = self._processor(
            mock_storage, private_key, lambda *_: FollowPolicy.REJECT
        )
        result = processor.process(
            self._follow_activity(actor_id), skip_verification=True
        )

        mock_storage.store_follower.assert_not_called()
        mock_storage.store_follow_request.assert_not_called()
        assert result is not None and result["type"] == "Reject"
        assert result["object"]["type"] == "Follow"
        mock_requests.post.assert_called_once()

    @patch("pubby.handlers._inbox.requests")
    def test_policy_callback_error_resolves_to_manual(
        self, mock_requests, mock_storage, private_key
    ):
        actor_id = "https://remote.example.com/users/alice"
        self._mock_actor_fetch(mock_requests, actor_id)

        def failing(*_):
            raise RuntimeError("boom")

        processor = self._processor(mock_storage, private_key, failing)
        result = processor.process(
            self._follow_activity(actor_id), skip_verification=True
        )

        assert result is None
        mock_storage.store_follow_request.assert_called_once()
        mock_storage.store_follower.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_policy_unknown_value_resolves_to_accept(
        self, mock_requests, mock_storage, private_key
    ):
        actor_id = "https://remote.example.com/users/alice"
        self._mock_actor_fetch(mock_requests, actor_id)
        mock_requests.post.return_value = MagicMock(status_code=202)

        processor = self._processor(mock_storage, private_key, lambda *_: "bogus")
        result = processor.process(
            self._follow_activity(actor_id), skip_verification=True
        )

        mock_storage.store_follower.assert_called_once()
        assert result is not None and result["type"] == "Accept"

    @patch("pubby.handlers._inbox.requests")
    def test_policy_none_resolves_to_accept(
        self, mock_requests, mock_storage, private_key
    ):
        actor_id = "https://remote.example.com/users/alice"
        self._mock_actor_fetch(mock_requests, actor_id)
        mock_requests.post.return_value = MagicMock(status_code=202)

        processor = self._processor(mock_storage, private_key, lambda *_: None)
        result = processor.process(
            self._follow_activity(actor_id), skip_verification=True
        )

        mock_storage.store_follower.assert_called_once()
        assert result is not None and result["type"] == "Accept"


class TestHandleUndoFollow:
    def test_undo_follow_removes_follower(self, inbox_processor, mock_storage):
        actor_id = "https://remote.example.com/users/alice"
        activity = {
            "id": f"{actor_id}/activities/undo-1",
            "type": "Undo",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/activities/follow-1",
                "type": "Follow",
                "actor": actor_id,
                "object": "https://blog.example.com/ap/actor",
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.remove_follower.assert_called_once_with(
            actor_id,
            "https://blog.example.com/ap/actor",
        )

    def test_undo_follow_local_object_removes_object_follower(
        self, inbox_processor, mock_storage
    ):
        """An Undo(Follow) of a local object removes the object-scoped follower."""
        actor_id = "https://remote.example.com/users/alice"
        object_id = "https://blog.example.com/post/42"
        activity = {
            "id": f"{actor_id}/activities/undo-obj",
            "type": "Undo",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/activities/follow-obj",
                "type": "Follow",
                "actor": actor_id,
                "object": object_id,
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.remove_follower.assert_called_once_with(actor_id, object_id)

    def test_undo_follow_removes_pending_request(self, inbox_processor, mock_storage):
        """A withdrawn Follow clears a pending approval as well."""
        actor_id = "https://remote.example.com/users/alice"
        activity = {
            "id": f"{actor_id}/activities/undo-pending",
            "type": "Undo",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/activities/follow-1",
                "type": "Follow",
                "actor": actor_id,
                "object": "https://blog.example.com/ap/actor",
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.remove_follow_request.assert_called_once_with(
            actor_id,
            "https://blog.example.com/ap/actor",
        )


class TestHandleUndoLike:
    def test_undo_like_deletes_interaction(self, inbox_processor, mock_storage):
        actor_id = "https://remote.example.com/users/alice"
        target = "https://blog.example.com/post/1"
        activity = {
            "id": f"{actor_id}/activities/undo-like-1",
            "type": "Undo",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/activities/like-1",
                "type": "Like",
                "object": target,
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.delete_interaction.assert_called_once_with(
            actor_id, target, InteractionType.LIKE
        )


class TestHandleUndoBoost:
    def test_undo_announce_deletes_interaction(self, inbox_processor, mock_storage):
        actor_id = "https://remote.example.com/users/alice"
        target = "https://blog.example.com/post/1"
        activity = {
            "id": f"{actor_id}/activities/undo-boost-1",
            "type": "Undo",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/activities/announce-1",
                "type": "Announce",
                "object": target,
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.delete_interaction.assert_called_once_with(
            actor_id, target, InteractionType.BOOST
        )


class TestHandleUndoUnknown:
    def test_undo_unknown_type_ignored(self, inbox_processor, mock_storage):
        actor_id = "https://remote.example.com/users/alice"
        activity = {
            "id": f"{actor_id}/activities/undo-1",
            "type": "Undo",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/activities/unknown-1",
                "type": "Create",
                "object": "https://blog.example.com/post/1",
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.delete_interaction.assert_not_called()
        mock_storage.remove_follower.assert_not_called()


class TestHandleCreate:
    @patch("pubby.handlers._inbox.requests")
    def test_create_note_stores_reply(
        self, mock_requests, inbox_processor, mock_storage
    ):
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/create-1",
            "type": "Create",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/notes/1",
                "type": "Note",
                "content": "<p>Great post!</p>",
                "attributedTo": actor_id,
                "inReplyTo": "https://blog.example.com/post/1",
                "published": "2024-01-01T00:00:00Z",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
                "cc": [f"{actor_id}/followers"],
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.source_actor_id == actor_id
        assert interaction.target_resource == "https://blog.example.com/post/1"
        assert interaction.interaction_type == InteractionType.REPLY
        assert interaction.content == "<p>Great post!</p>"
        assert interaction.author_name == "Alice"

    @patch("pubby.handlers._inbox.requests")
    def test_create_without_reply_to_ignored(self, inbox_processor, mock_storage):
        activity = {
            "id": "https://remote.example.com/activities/1",
            "type": "Create",
            "actor": "https://remote.example.com/users/alice",
            "object": {
                "id": "https://remote.example.com/notes/1",
                "type": "Note",
                "content": "Just a random note",
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_private_reply_not_stored(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """A private reply (no public audience) should not be stored."""
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/create-dm",
            "type": "Create",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/notes/dm1",
                "type": "Note",
                "content": "<p>This is a private message</p>",
                "attributedTo": actor_id,
                "inReplyTo": "https://blog.example.com/post/1",
                "to": ["https://blog.example.com/ap/actor"],
                "cc": [],
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_private_mention_not_stored(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """A direct mention (no public audience) should not be stored."""
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/create-dm2",
            "type": "Create",
            "actor": actor_id,
            "to": ["https://blog.example.com/ap/actor"],
            "object": {
                "id": f"{actor_id}/notes/dm2",
                "type": "Note",
                "content": "<p>Private mention</p>",
                "attributedTo": actor_id,
                "to": ["https://blog.example.com/ap/actor"],
                "cc": [],
                "tag": [
                    {
                        "type": "Mention",
                        "href": "https://blog.example.com/ap/actor",
                        "name": "@blog@blog.example.com",
                    }
                ],
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_private_mention_callback_still_invoked(
        self, mock_requests, mock_storage, private_key
    ):
        """on_interaction_received should fire even for private mentions."""
        callback = MagicMock()
        processor = InboxProcessor(
            storage=mock_storage,
            actor_id="https://blog.example.com/ap/actor",
            private_key=private_key,
            key_id="https://blog.example.com/ap/actor#main-key",
            on_interaction_received=callback,
        )

        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/create-dm3",
            "type": "Create",
            "actor": actor_id,
            "to": ["https://blog.example.com/ap/actor"],
            "object": {
                "id": f"{actor_id}/notes/dm3",
                "type": "Note",
                "content": "<p>Private DM</p>",
                "attributedTo": actor_id,
                "to": ["https://blog.example.com/ap/actor"],
                "cc": [],
                "tag": [
                    {
                        "type": "Mention",
                        "href": "https://blog.example.com/ap/actor",
                    }
                ],
            },
        }

        processor.process(activity, skip_verification=True)
        callback.assert_called_once()
        mock_storage.store_interaction.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_unlisted_reply_is_stored(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """An unlisted reply (Public in cc) should still be stored."""
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/create-unlisted",
            "type": "Create",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/notes/unlisted1",
                "type": "Note",
                "content": "<p>Unlisted reply</p>",
                "attributedTo": actor_id,
                "inReplyTo": "https://blog.example.com/post/1",
                "to": [f"{actor_id}/followers"],
                "cc": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()


class TestHandleQuote:
    """Tests for incoming quotes (Create) and QuoteRequest approval."""

    @patch("pubby.handlers._inbox.requests")
    def test_create_with_quote_stores_quote_interaction(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """A Create with a quoteUrl should store a QUOTE interaction."""
        actor_id = "https://remote.example.com/users/alice"
        _mock_actor_fetch(mock_requests, actor_id)

        activity = {
            "id": f"{actor_id}/activities/create-q1",
            "type": "Create",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/notes/q1",
                "type": "Note",
                "content": "<p>Quoting this!</p>",
                "attributedTo": actor_id,
                "quoteUrl": "https://blog.example.com/post/1",
                "published": "2024-01-01T00:00:00Z",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.interaction_type == InteractionType.QUOTE
        assert interaction.target_resource == "https://blog.example.com/post/1"
        assert interaction.object_id == f"{actor_id}/notes/q1"

    @patch("pubby.handlers._inbox.requests")
    def test_create_with_quote_does_not_send_authorization(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """Create with quoteUrl stores interaction but does NOT deliver anything."""
        actor_id = "https://remote.example.com/users/alice"
        _mock_actor_fetch(mock_requests, actor_id)

        activity = {
            "id": f"{actor_id}/activities/create-q2",
            "type": "Create",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/notes/q2",
                "type": "Note",
                "content": "<p>Quoting your article</p>",
                "attributedTo": actor_id,
                "quoteUrl": "https://blog.example.com/article/test",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()
        # Create no longer sends anything — approval goes through QuoteRequest
        mock_requests.post.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_create_with_fep0449_quote_field(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """The FEP-044f 'quote' field should also be recognized."""
        actor_id = "https://remote.example.com/users/alice"
        _mock_actor_fetch(mock_requests, actor_id)

        activity = {
            "id": f"{actor_id}/activities/create-q4",
            "type": "Create",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/notes/q4",
                "type": "Note",
                "content": "<p>FEP quote</p>",
                "attributedTo": actor_id,
                "quote": "https://blog.example.com/post/2",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.interaction_type == InteractionType.QUOTE
        assert interaction.target_resource == "https://blog.example.com/post/2"

    @patch("pubby.handlers._inbox.requests")
    def test_create_with_misskey_quote_field(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """Misskey's '_misskey_quote' field should also be recognized."""
        actor_id = "https://remote.example.com/users/alice"
        _mock_actor_fetch(mock_requests, actor_id)

        activity = {
            "id": f"{actor_id}/activities/create-q5",
            "type": "Create",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/notes/q5",
                "type": "Note",
                "content": "<p>Misskey quote</p>",
                "attributedTo": actor_id,
                "_misskey_quote": "https://blog.example.com/post/3",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.interaction_type == InteractionType.QUOTE
        assert interaction.target_resource == "https://blog.example.com/post/3"

    @patch("pubby.handlers._inbox.requests")
    def test_quote_takes_precedence_over_reply(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """When both inReplyTo and quoteUrl are present, it's a QUOTE."""
        actor_id = "https://remote.example.com/users/alice"
        _mock_actor_fetch(mock_requests, actor_id)

        activity = {
            "id": f"{actor_id}/activities/create-q6",
            "type": "Create",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/notes/q6",
                "type": "Note",
                "content": "<p>Both reply and quote</p>",
                "attributedTo": actor_id,
                "inReplyTo": "https://blog.example.com/post/1",
                "quoteUrl": "https://blog.example.com/post/2",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.interaction_type == InteractionType.QUOTE
        assert interaction.target_resource == "https://blog.example.com/post/2"


class TestHandleQuoteRequest:
    """Tests for incoming QuoteRequest activities (FEP-044f)."""

    @patch("pubby.handlers._inbox.requests")
    def test_quote_request_sends_accept_with_authorization(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """QuoteRequest should produce an Accept with result pointing to a
        stored QuoteAuthorization."""
        actor_id = "https://remote.example.com/users/bob"
        _mock_actor_fetch(mock_requests, actor_id)
        mock_requests.post.return_value = MagicMock(status_code=202)

        activity = {
            "id": f"{actor_id}/statuses/1/quote",
            "type": "QuoteRequest",
            "actor": actor_id,
            "object": "https://blog.example.com/post/1",
            "instrument": f"{actor_id}/statuses/1",
        }

        result = inbox_processor.process(activity, skip_verification=True)

        # Should return the Accept activity
        assert result is not None
        assert result["type"] == "Accept"
        assert result["actor"] == "https://blog.example.com/ap/actor"
        assert result["to"] == actor_id
        assert result["object"] == activity

        # result should be a QuoteAuthorization URL
        auth_id = result["result"]
        assert "quote_authorizations" in auth_id

        # QuoteAuthorization should be stored
        mock_storage.store_quote_authorization.assert_called_once()
        stored_id, stored_data = mock_storage.store_quote_authorization.call_args[0]
        assert stored_id == auth_id
        assert stored_data["type"] == "QuoteAuthorization"
        assert stored_data["attributedTo"] == "https://blog.example.com/ap/actor"
        assert stored_data["interactionTarget"] == "https://blog.example.com/post/1"
        assert stored_data["interactingObject"] == f"{actor_id}/statuses/1"

        # Accept should be POSTed to the actor's inbox
        import json

        mock_requests.post.assert_called_once()
        call_kwargs = mock_requests.post.call_args
        posted_url = call_kwargs[0][0]
        assert posted_url == f"{actor_id}/inbox"
        payload = json.loads(call_kwargs[1]["data"])
        assert payload["type"] == "Accept"
        assert payload["result"] == auth_id

    @patch("pubby.handlers._inbox.requests")
    def test_quote_request_with_embedded_instrument(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """QuoteRequest with instrument as an embedded object."""
        actor_id = "https://remote.example.com/users/bob"
        _mock_actor_fetch(mock_requests, actor_id)
        mock_requests.post.return_value = MagicMock(status_code=202)

        activity = {
            "id": f"{actor_id}/statuses/2/quote",
            "type": "QuoteRequest",
            "actor": actor_id,
            "object": "https://blog.example.com/post/2",
            "instrument": {
                "type": "Note",
                "id": f"{actor_id}/statuses/2",
                "attributedTo": actor_id,
                "content": "<p>Quoting your post</p>",
                "quote": "https://blog.example.com/post/2",
            },
        }

        result = inbox_processor.process(activity, skip_verification=True)
        assert result is not None
        assert result["type"] == "Accept"

        mock_storage.store_quote_authorization.assert_called_once()
        _, stored_data = mock_storage.store_quote_authorization.call_args[0]
        assert stored_data["interactingObject"] == f"{actor_id}/statuses/2"

    @patch("pubby.handlers._inbox.requests")
    def test_quote_request_remote_object_ignored(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """QuoteRequest quoting a non-local object is ignored — the
        authorization would be attributed to this actor, which did not
        author the quoted post (FEP-044f verification would fail)."""
        actor_id = "https://remote.example.com/users/bob"
        _mock_actor_fetch(mock_requests, actor_id)

        activity = {
            "id": f"{actor_id}/statuses/9/quote",
            "type": "QuoteRequest",
            "actor": actor_id,
            "object": "https://elsewhere.example.net/post/1",
            "instrument": f"{actor_id}/statuses/9",
        }

        result = inbox_processor.process(activity, skip_verification=True)
        assert result is None
        mock_requests.post.assert_not_called()
        mock_storage.store_quote_authorization.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_quote_request_ignored_when_disabled(
        self, mock_requests, mock_storage, private_key
    ):
        """When auto_approve_quotes is False, QuoteRequest is ignored."""
        processor = InboxProcessor(
            storage=mock_storage,
            actor_id="https://blog.example.com/ap/actor",
            private_key=private_key,
            key_id="https://blog.example.com/ap/actor#main-key",
            auto_approve_quotes=False,
        )

        actor_id = "https://remote.example.com/users/bob"

        activity = {
            "id": f"{actor_id}/statuses/3/quote",
            "type": "QuoteRequest",
            "actor": actor_id,
            "object": "https://blog.example.com/post/1",
            "instrument": f"{actor_id}/statuses/3",
        }

        result = processor.process(activity, skip_verification=True)
        assert result is None
        mock_requests.post.assert_not_called()
        mock_storage.store_quote_authorization.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_quote_request_missing_instrument_ignored(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """QuoteRequest without instrument is ignored."""
        actor_id = "https://remote.example.com/users/bob"
        _mock_actor_fetch(mock_requests, actor_id)

        activity = {
            "id": f"{actor_id}/statuses/4/quote",
            "type": "QuoteRequest",
            "actor": actor_id,
            "object": "https://blog.example.com/post/1",
        }

        result = inbox_processor.process(activity, skip_verification=True)
        assert result is None
        mock_storage.store_quote_authorization.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_quote_authorization_context_matches_fep044f(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """Stored QuoteAuthorization should have the FEP-044f context."""
        actor_id = "https://remote.example.com/users/bob"
        _mock_actor_fetch(mock_requests, actor_id)
        mock_requests.post.return_value = MagicMock(status_code=202)

        activity = {
            "id": f"{actor_id}/statuses/5/quote",
            "type": "QuoteRequest",
            "actor": actor_id,
            "object": "https://blog.example.com/post/1",
            "instrument": f"{actor_id}/statuses/5",
        }

        inbox_processor.process(activity, skip_verification=True)
        _, stored_data = mock_storage.store_quote_authorization.call_args[0]

        ctx = stored_data["@context"]
        assert ctx[0] == "https://www.w3.org/ns/activitystreams"
        ext = ctx[1]
        assert (
            ext["QuoteAuthorization"] == "https://w3id.org/fep/044f#QuoteAuthorization"
        )
        assert "interactingObject" in ext
        assert "interactionTarget" in ext


def _quote_policy_processor(
    mock_storage, private_key, quote_policy=None, auto_approve_quotes=True
):
    return InboxProcessor(
        storage=mock_storage,
        actor_id="https://blog.example.com/ap/actor",
        private_key=private_key,
        key_id="https://blog.example.com/ap/actor#main-key",
        auto_approve_quotes=auto_approve_quotes,
        quote_policy=quote_policy,
    )


def _quote_request_activity(
    actor_id="https://remote.example.com/users/bob", quoted=None
):
    return {
        "id": f"{actor_id}/statuses/1/quote",
        "type": "QuoteRequest",
        "actor": actor_id,
        "object": quoted or "https://blog.example.com/post/1",
        "instrument": f"{actor_id}/statuses/1",
    }


def _mock_actor_fetch(mock_requests, actor_id="https://remote.example.com/users/bob"):
    """
    Serve the requester's actor document and its quoting posts
    (``{actor_id}/statuses/N``), each quoting ``blog.example.com/post/1``.
    """

    def get(url, **_kwargs):
        if url == actor_id:
            doc = _remote_actor_data(actor_id)
        elif url.startswith(f"{actor_id}/statuses/"):
            doc = {
                "type": "Note",
                "id": url,
                "attributedTo": actor_id,
                "quote": "https://blog.example.com/post/1",
            }
        else:
            raise ValueError(f"unexpected fetch {url}")
        resp = MagicMock(status_code=200)
        resp.json.return_value = doc
        resp.raise_for_status = MagicMock()
        return resp

    mock_requests.get.side_effect = get
    mock_requests.post.return_value = MagicMock(status_code=202)


class TestQuotePolicyCallback:
    """Tests for the quote_policy decision hook on QuoteRequest."""

    @patch("pubby.handlers._inbox.requests")
    def test_reject_delivers_reject_activity(
        self, mock_requests, mock_storage, private_key
    ):
        """A "reject" decision answers with Reject(QuoteRequest), stores
        nothing and delivers it to the requester's inbox."""
        _mock_actor_fetch(mock_requests)
        processor = _quote_policy_processor(
            mock_storage, private_key, quote_policy=lambda *args: "reject"
        )
        actor_id = "https://remote.example.com/users/bob"
        activity = _quote_request_activity(actor_id)

        result = processor.process(activity, skip_verification=True)

        assert result is not None
        assert result["type"] == "Reject"
        assert result["actor"] == "https://blog.example.com/ap/actor"
        assert result["to"] == [actor_id]
        assert result["object"] == activity
        assert "result" not in result

        mock_storage.store_quote_authorization.assert_not_called()
        mock_requests.post.assert_called_once()
        posted_url = mock_requests.post.call_args[0][0]
        assert posted_url == f"{actor_id}/inbox"
        payload = json.loads(mock_requests.post.call_args[1]["data"])
        assert payload["type"] == "Reject"
        assert payload["object"] == activity

    @patch("pubby.handlers._inbox.requests")
    def test_callback_receives_quoted_and_quoting_uri_and_requester(
        self, mock_requests, mock_storage, private_key
    ):
        _mock_actor_fetch(mock_requests)
        calls = []
        processor = _quote_policy_processor(
            mock_storage,
            private_key,
            quote_policy=lambda quoted, quoting, requester: calls.append(
                (quoted, quoting, requester)
            )
            or "approve",
        )

        processor.process(_quote_request_activity(), skip_verification=True)

        assert calls == [
            (
                "https://blog.example.com/post/1",
                "https://remote.example.com/users/bob/statuses/1",
                "https://remote.example.com/users/bob",
            )
        ]

    @patch("pubby.handlers._inbox.requests")
    def test_approve_overrides_disabled_auto_approve(
        self, mock_requests, mock_storage, private_key
    ):
        """With a callback configured, "approve" takes the authorization
        path even when auto_approve_quotes is False."""
        _mock_actor_fetch(mock_requests)
        processor = _quote_policy_processor(
            mock_storage,
            private_key,
            quote_policy=lambda *args: "approve",
            auto_approve_quotes=False,
        )

        result = processor.process(_quote_request_activity(), skip_verification=True)

        assert result is not None
        assert result["type"] == "Accept"
        mock_storage.store_quote_authorization.assert_called_once()

    @patch("pubby.handlers._inbox.requests")
    def test_none_decision_defers_to_flag(
        self, mock_requests, mock_storage, private_key
    ):
        """A callback returning None has no opinion — the
        auto_approve_quotes flag decides (False here: ignored)."""
        _mock_actor_fetch(mock_requests)
        processor = _quote_policy_processor(
            mock_storage,
            private_key,
            quote_policy=lambda *args: None,
            auto_approve_quotes=False,
        )

        result = processor.process(_quote_request_activity(), skip_verification=True)

        assert result is None
        mock_storage.store_quote_authorization.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_none_decision_defers_to_flag_approve(
        self, mock_requests, mock_storage, private_key
    ):
        """A callback returning None with auto_approve_quotes=True takes
        the authorization path."""
        _mock_actor_fetch(mock_requests)
        processor = _quote_policy_processor(
            mock_storage,
            private_key,
            quote_policy=lambda *args: None,
            auto_approve_quotes=True,
        )

        result = processor.process(_quote_request_activity(), skip_verification=True)

        assert result is not None
        assert result["type"] == "Accept"
        mock_storage.store_quote_authorization.assert_called_once()

    @patch("pubby.handlers._inbox.requests")
    def test_callback_exception_sends_no_answer(
        self, mock_requests, mock_storage, private_key
    ):
        """A raising callback is dropped even with auto_approve_quotes=True:
        a policy failure must never grant a quote."""
        _mock_actor_fetch(mock_requests)

        def boom(*args):
            raise RuntimeError("policy backend down")

        processor = _quote_policy_processor(
            mock_storage, private_key, quote_policy=boom
        )

        result = processor.process(_quote_request_activity(), skip_verification=True)

        assert result is None
        mock_requests.post.assert_not_called()
        mock_storage.store_quote_authorization.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_callback_exception_follows_default_ignore(
        self, mock_requests, mock_storage, private_key
    ):
        """A raising callback falls back to auto_approve_quotes=False —
        the request is ignored, not rejected."""
        _mock_actor_fetch(mock_requests)

        def boom(*args):
            raise RuntimeError("policy backend down")

        processor = _quote_policy_processor(
            mock_storage,
            private_key,
            quote_policy=boom,
            auto_approve_quotes=False,
        )

        result = processor.process(_quote_request_activity(), skip_verification=True)

        assert result is None
        mock_requests.post.assert_not_called()
        mock_storage.store_quote_authorization.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_unknown_decision_follows_default(
        self, mock_requests, mock_storage, private_key
    ):
        """An unknown decision value sends no answer, even when
        auto_approve_quotes would otherwise approve."""
        _mock_actor_fetch(mock_requests)
        processor = _quote_policy_processor(
            mock_storage,
            private_key,
            quote_policy=lambda *args: "maybe",
        )

        result = processor.process(_quote_request_activity(), skip_verification=True)

        assert result is None
        mock_requests.post.assert_not_called()
        mock_storage.store_quote_authorization.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_no_callback_auto_approve_still_accepts(
        self, mock_requests, mock_storage, private_key
    ):
        """Back-compat: no callback + auto_approve_quotes=True accepts."""
        _mock_actor_fetch(mock_requests)
        processor = _quote_policy_processor(
            mock_storage, private_key, quote_policy=None
        )

        result = processor.process(_quote_request_activity(), skip_verification=True)

        assert result is not None
        assert result["type"] == "Accept"
        mock_storage.store_quote_authorization.assert_called_once()

    @patch("pubby.handlers._inbox.requests")
    def test_no_callback_auto_approve_false_still_ignores(
        self, mock_requests, mock_storage, private_key
    ):
        """Back-compat: no callback + auto_approve_quotes=False ignores."""
        _mock_actor_fetch(mock_requests)
        processor = _quote_policy_processor(
            mock_storage,
            private_key,
            quote_policy=None,
            auto_approve_quotes=False,
        )

        result = processor.process(_quote_request_activity(), skip_verification=True)

        assert result is None
        mock_requests.post.assert_not_called()
        mock_storage.store_quote_authorization.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_reject_not_consulted_for_non_local_object(
        self, mock_requests, mock_storage, private_key
    ):
        """The callback only decides local objects, like the accept path."""
        calls = []
        processor = _quote_policy_processor(
            mock_storage,
            private_key,
            quote_policy=lambda quoted, requester: calls.append(quoted) or "reject",
        )

        activity = _quote_request_activity(
            quoted="https://elsewhere.example.net/post/1"
        )
        result = processor.process(activity, skip_verification=True)

        assert result is None
        assert calls == []
        mock_requests.post.assert_not_called()


class TestHandleLike:
    @patch("pubby.handlers._inbox.requests")
    def test_like_stores_interaction(
        self, mock_requests, inbox_processor, mock_storage
    ):
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/like-1",
            "type": "Like",
            "actor": actor_id,
            "object": "https://blog.example.com/post/1",
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.interaction_type == InteractionType.LIKE
        assert interaction.target_resource == "https://blog.example.com/post/1"


class TestHandleAnnounce:
    @patch("pubby.handlers._inbox.requests")
    def test_announce_stores_boost(self, mock_requests, inbox_processor, mock_storage):
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/announce-1",
            "type": "Announce",
            "actor": actor_id,
            "object": "https://blog.example.com/post/2",
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.interaction_type == InteractionType.BOOST
        assert interaction.target_resource == "https://blog.example.com/post/2"


class TestHandleDislike:
    @patch("pubby.handlers._inbox.requests")
    def test_dislike_stores_interaction(
        self, mock_requests, inbox_processor, mock_storage
    ):
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/dislike-1",
            "type": "Dislike",
            "actor": actor_id,
            "object": "https://blog.example.com/post/1",
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.interaction_type == InteractionType.DISLIKE
        assert interaction.target_resource == "https://blog.example.com/post/1"
        assert interaction.author_name == "Alice"

    def test_undo_dislike_deletes_interaction(self, inbox_processor, mock_storage):
        actor_id = "https://remote.example.com/users/alice"
        target = "https://blog.example.com/post/1"
        activity = {
            "id": f"{actor_id}/activities/undo-dislike-1",
            "type": "Undo",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/activities/dislike-1",
                "type": "Dislike",
                "object": target,
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.delete_interaction.assert_called_once_with(
            actor_id, target, InteractionType.DISLIKE
        )


class TestHandleNestedAnnounce:
    """FEP-1b12 nested announces — the boost targets the inner object of a
    nested Create; any other nested activity is never recorded."""

    @patch("pubby.handlers._inbox.requests")
    def test_announce_create_targets_inner_object(
        self, mock_requests, inbox_processor, mock_storage
    ):
        actor_id = "https://remote.example.com/c/selfhost"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/announce-1",
            "type": "Announce",
            "actor": actor_id,
            "object": {
                "id": "https://lemmy.example.com/activities/create/1",
                "type": "Create",
                "actor": "https://lemmy.example.com/u/poster",
                "object": {
                    "id": "https://blog.example.com/post/9",
                    "type": "Page",
                    "attributedTo": "https://lemmy.example.com/u/poster",
                },
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.interaction_type == InteractionType.BOOST
        # The target is the inner object id — never the Create activity id.
        assert interaction.target_resource == "https://blog.example.com/post/9"

    @patch("pubby.handlers._inbox.requests")
    def test_announce_create_string_inner_object(
        self, mock_requests, inbox_processor, mock_storage
    ):
        actor_id = "https://remote.example.com/c/selfhost"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/announce-2",
            "type": "Announce",
            "actor": actor_id,
            "object": {
                "id": "https://lemmy.example.com/activities/create/2",
                "type": "Create",
                "actor": "https://lemmy.example.com/u/poster",
                "object": "https://blog.example.com/post/10",
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.target_resource == "https://blog.example.com/post/10"

    @pytest.mark.parametrize(
        "nested_type", ["Like", "Delete", "Update", "Undo", "Block"]
    )
    def test_announce_nested_non_create_activity_dropped(
        self, nested_type, inbox_processor, mock_storage
    ):
        """A nested non-Create activity is unsigned by its claimed actor —
        no interaction, no callback, no dispatch."""
        actor_id = "https://remote.example.com/c/selfhost"
        callback = MagicMock()
        inbox_processor.on_interaction_received = callback

        activity = {
            "id": f"{actor_id}/activities/announce-3",
            "type": "Announce",
            "actor": actor_id,
            "object": {
                "id": f"https://lemmy.example.com/activities/{nested_type.lower()}/1",
                "type": nested_type,
                "actor": "https://lemmy.example.com/u/poster",
                "object": "https://blog.example.com/post/1",
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_not_called()
        callback.assert_not_called()

    @pytest.mark.parametrize(
        "object_type", ["Note", "Question", "Document", "Person", "Group"]
    )
    @patch("pubby.handlers._inbox.requests")
    def test_announce_embedded_bare_object_unchanged(
        self, mock_requests, object_type, inbox_processor, mock_storage
    ):
        """A bare embedded object (no activity wrapper) still boosts its
        id — including object types the SDK does not enumerate, such as
        ``Question`` (Mastodon polls), ``Document``, ``Person`` and
        ``Group``."""
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/announce-4",
            "type": "Announce",
            "actor": actor_id,
            "object": {
                "id": "https://blog.example.com/post/11",
                "type": object_type,
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()
        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.interaction_type == InteractionType.BOOST
        assert interaction.target_resource == "https://blog.example.com/post/11"

    def test_announce_unknown_activity_shaped_type_dropped(
        self, inbox_processor, mock_storage
    ):
        """An unknown type carrying both ``actor`` and ``object`` has the
        shape of an activity, not a bare object — it is unsigned by its
        claimed actor, so it is dropped."""
        actor_id = "https://remote.example.com/c/selfhost"
        callback = MagicMock()
        inbox_processor.on_interaction_received = callback

        activity = {
            "id": f"{actor_id}/activities/announce-5",
            "type": "Announce",
            "actor": actor_id,
            "object": {
                "id": "https://lemmy.example.com/activities/lock/1",
                "type": "Lock",
                "actor": "https://lemmy.example.com/u/poster",
                "object": "https://blog.example.com/post/1",
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_not_called()
        callback.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_announce_list_typed_inner_object_boosted(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """JSON-LD allows ``type`` to be a list. A list-typed bare object
        is treated as unknown and boosted, mirroring the Rust SDK — it
        must not raise."""
        actor_id = "https://remote.example.com/users/alice"
        callback = MagicMock()
        inbox_processor.on_interaction_received = callback

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = _remote_actor_data(actor_id)
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/announce-6",
            "type": "Announce",
            "actor": actor_id,
            "object": {
                "id": "https://blog.example.com/post/12",
                "type": ["Note"],
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()
        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.interaction_type == InteractionType.BOOST
        assert interaction.target_resource == "https://blog.example.com/post/12"

    @pytest.mark.parametrize("padded_type", [" Like ", " create "])
    @patch("pubby.handlers._inbox.requests")
    def test_announce_whitespace_padded_type(
        self, mock_requests, padded_type, inbox_processor, mock_storage
    ):
        """Whitespace-padded nested types match case-insensitively after
        stripping, mirroring the Rust SDK: a padded ``Like`` is dropped,
        a padded ``Create`` targets the inner object."""
        actor_id = "https://remote.example.com/c/selfhost"
        callback = MagicMock()
        inbox_processor.on_interaction_received = callback

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = _remote_actor_data(actor_id)
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        inner = {
            "id": "https://lemmy.example.com/activities/x/1",
            "type": padded_type,
            "actor": "https://lemmy.example.com/u/poster",
            "object": "https://blog.example.com/post/13",
        }
        if padded_type == " create ":
            inner["object"] = {
                "id": "https://blog.example.com/post/13",
                "type": "Page",
            }

        activity = {
            "id": f"{actor_id}/activities/announce-7",
            "type": "Announce",
            "actor": actor_id,
            "object": inner,
        }

        inbox_processor.process(activity, skip_verification=True)
        if padded_type == " Like ":
            mock_storage.store_interaction.assert_not_called()
            callback.assert_not_called()
        else:
            mock_storage.store_interaction.assert_called_once()
            interaction = mock_storage.store_interaction.call_args[0][0]
            assert interaction.interaction_type == InteractionType.BOOST
            assert interaction.target_resource == "https://blog.example.com/post/13"

    def test_announce_non_string_id_ignored(self, inbox_processor, mock_storage):
        """A bare object whose ``id`` is not a string is treated as
        having no id — no interaction, mirroring the Rust SDK."""
        actor_id = "https://remote.example.com/users/alice"
        callback = MagicMock()
        inbox_processor.on_interaction_received = callback

        activity = {
            "id": f"{actor_id}/activities/announce-8",
            "type": "Announce",
            "actor": actor_id,
            "object": {
                "id": {"href": "https://blog.example.com/post/14"},
                "type": "Note",
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_not_called()
        callback.assert_not_called()


class TestHandleDelete:
    def test_delete_removes_interactions_by_object_id(
        self, inbox_processor, mock_storage
    ):
        actor_id = "https://remote.example.com/users/alice"
        object_id = f"{actor_id}/notes/1"
        activity = {
            "id": f"{actor_id}/activities/delete-1",
            "type": "Delete",
            "actor": actor_id,
            "object": {
                "id": object_id,
                "type": "Tombstone",
            },
        }

        # When object_id lookup succeeds, don't fall back to brute-force
        mock_storage.delete_interaction_by_object_id.return_value = True
        inbox_processor.process(activity, skip_verification=True)
        mock_storage.delete_interaction_by_object_id.assert_called_once_with(
            actor_id, object_id
        )
        mock_storage.delete_interaction.assert_not_called()

    def test_delete_falls_back_to_brute_force(self, inbox_processor, mock_storage):
        actor_id = "https://remote.example.com/users/alice"
        object_id = f"{actor_id}/notes/1"
        activity = {
            "id": f"{actor_id}/activities/delete-1",
            "type": "Delete",
            "actor": actor_id,
            "object": {
                "id": object_id,
                "type": "Tombstone",
            },
        }

        # When object_id lookup fails, fall back to trying all types
        mock_storage.delete_interaction_by_object_id.return_value = False
        inbox_processor.process(activity, skip_verification=True)
        assert mock_storage.delete_interaction.call_count == len(InteractionType)

    def test_delete_with_string_object(self, inbox_processor, mock_storage):
        actor_id = "https://remote.example.com/users/alice"
        object_id = f"{actor_id}/notes/1"
        activity = {
            "id": f"{actor_id}/activities/delete-2",
            "type": "Delete",
            "actor": actor_id,
            "object": object_id,  # string, not dict
        }

        mock_storage.delete_interaction_by_object_id.return_value = True
        inbox_processor.process(activity, skip_verification=True)
        mock_storage.delete_interaction_by_object_id.assert_called_once_with(
            actor_id, object_id
        )
        mock_storage.remove_follower.assert_not_called()

    def test_delete_actor_string_removes_follower(self, inbox_processor, mock_storage):
        actor_id = "https://remote.example.com/users/alice"
        activity = {
            "id": f"{actor_id}/activities/delete-self",
            "type": "Delete",
            "actor": actor_id,
            "object": actor_id,  # the actor document itself
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.remove_follower.assert_called_once_with(
            actor_id, "https://blog.example.com/ap/actor"
        )

    @pytest.mark.parametrize("obj_type", ["Person", "Tombstone"])
    def test_delete_actor_dict_removes_follower(
        self, inbox_processor, mock_storage, obj_type
    ):
        actor_id = "https://remote.example.com/users/alice"
        activity = {
            "id": f"{actor_id}/activities/delete-self",
            "type": "Delete",
            "actor": actor_id,
            "object": {"id": actor_id, "type": obj_type},
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.remove_follower.assert_called_once_with(
            actor_id, "https://blog.example.com/ap/actor"
        )

    def test_delete_actor_also_removes_interactions(
        self, inbox_processor, mock_storage
    ):
        actor_id = "https://remote.example.com/users/alice"
        activity = {
            "id": f"{actor_id}/activities/delete-self",
            "type": "Delete",
            "actor": actor_id,
            "object": {"id": actor_id, "type": "Tombstone"},
        }

        mock_storage.delete_interaction_by_object_id.return_value = True
        inbox_processor.process(activity, skip_verification=True)
        mock_storage.remove_follower.assert_called_once_with(
            actor_id, "https://blog.example.com/ap/actor"
        )
        mock_storage.delete_interaction_by_object_id.assert_called_once_with(
            actor_id, actor_id
        )

    def test_delete_unrelated_actor_typed_object_keeps_follower(
        self, inbox_processor, mock_storage
    ):
        """A Delete of another actor's document must not remove the sender's follow."""
        actor_id = "https://remote.example.com/users/alice"
        other_actor = "https://remote.example.com/users/bob"
        activity = {
            "id": f"{actor_id}/activities/delete-3",
            "type": "Delete",
            "actor": actor_id,
            "object": {"id": other_actor, "type": "Person"},
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.remove_follower.assert_not_called()


class TestHandleUpdate:
    @patch("pubby.handlers._inbox.requests")
    def test_update_note_updates_interaction(
        self, mock_requests, inbox_processor, mock_storage
    ):
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/update-1",
            "type": "Update",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/notes/1",
                "type": "Note",
                "content": "<p>Updated reply</p>",
                "inReplyTo": "https://blog.example.com/post/1",
            },
        }

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.content == "<p>Updated reply</p>"


class TestUnknownActivity:
    def test_unknown_type_ignored(self, inbox_processor, mock_storage):
        activity = {
            "id": "https://example.com/activity/1",
            "type": "Add",
            "actor": "https://example.com/actor",
            "object": "something",
        }

        result = inbox_processor.process(activity, skip_verification=True)
        assert result is None
        mock_storage.store_follower.assert_not_called()
        mock_storage.store_interaction.assert_not_called()


class TestInteractionCallback:
    @patch("pubby.handlers._inbox.requests")
    def test_callback_called_on_like(self, mock_requests, mock_storage, private_key):
        callback = MagicMock()
        processor = InboxProcessor(
            storage=mock_storage,
            actor_id="https://blog.example.com/ap/actor",
            private_key=private_key,
            key_id="https://blog.example.com/ap/actor#main-key",
            on_interaction_received=callback,
        )

        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/like-1",
            "type": "Like",
            "actor": actor_id,
            "object": "https://blog.example.com/post/1",
        }

        processor.process(activity, skip_verification=True)
        callback.assert_called_once()

    @patch("pubby.handlers._inbox.requests")
    def test_callback_called_on_quote(self, mock_requests, mock_storage, private_key):
        callback = MagicMock()
        processor = InboxProcessor(
            storage=mock_storage,
            actor_id="https://blog.example.com/ap/actor",
            private_key=private_key,
            key_id="https://blog.example.com/ap/actor#main-key",
            on_interaction_received=callback,
        )

        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp
        mock_requests.post.return_value = MagicMock(status_code=202)

        activity = {
            "id": f"{actor_id}/activities/create-q-cb",
            "type": "Create",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/notes/q-cb",
                "type": "Note",
                "content": "<p>Quoted!</p>",
                "attributedTo": actor_id,
                "quoteUrl": "https://blog.example.com/post/1",
            },
        }

        processor.process(activity, skip_verification=True)
        callback.assert_called_once()
        interaction = callback.call_args[0][0]
        assert interaction.interaction_type == InteractionType.QUOTE


class TestFetchActorGone:
    """Tests for _fetch_actor handling of 410 Gone responses."""

    @patch("pubby.handlers._inbox.requests")
    def test_fetch_actor_410_returns_none(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """410 Gone should return None without raising."""
        import requests as real_requests

        actor_id = "https://remote.example.com/users/deleted"

        mock_resp = MagicMock()
        mock_resp.status_code = 410
        mock_resp.raise_for_status.side_effect = real_requests.HTTPError(
            response=mock_resp
        )
        mock_requests.get.return_value = mock_resp
        mock_requests.HTTPError = real_requests.HTTPError

        result = inbox_processor._fetch_actor(actor_id)

        assert result is None
        mock_storage.cache_remote_actor.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    @patch("pubby.handlers._inbox.logger")
    def test_fetch_actor_410_logs_debug_not_warning(
        self, mock_logger, mock_requests, inbox_processor
    ):
        """410 Gone should log at DEBUG level, not WARNING."""
        import requests as real_requests

        actor_id = "https://remote.example.com/users/deleted"

        mock_resp = MagicMock()
        mock_resp.status_code = 410
        mock_resp.raise_for_status.side_effect = real_requests.HTTPError(
            response=mock_resp
        )
        mock_requests.get.return_value = mock_resp
        mock_requests.HTTPError = real_requests.HTTPError

        inbox_processor._fetch_actor(actor_id)

        mock_logger.debug.assert_called_once()
        assert "gone" in mock_logger.debug.call_args[0][0].lower()
        mock_logger.warning.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    @patch("pubby.handlers._inbox.logger")
    def test_fetch_actor_other_http_error_logs_warning(
        self, mock_logger, mock_requests, inbox_processor
    ):
        """Non-410 HTTP errors should still log WARNING with traceback."""
        import requests as real_requests

        actor_id = "https://remote.example.com/users/error"

        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.raise_for_status.side_effect = real_requests.HTTPError(
            response=mock_resp
        )
        mock_requests.get.return_value = mock_resp
        mock_requests.HTTPError = real_requests.HTTPError

        result = inbox_processor._fetch_actor(actor_id)

        assert result is None
        mock_logger.warning.assert_called_once()
        mock_logger.debug.assert_not_called()


class TestFetchActorSignedRequest:
    """Tests for _fetch_actor using HTTP Signatures on GET requests."""

    @patch("pubby.handlers._inbox.sign_request")
    @patch("pubby.handlers._inbox.requests")
    def test_fetch_actor_signs_get_request(
        self, mock_requests, mock_sign_request, inbox_processor
    ):
        """_fetch_actor should sign the GET request for authorized fetch."""
        actor_id = "https://remote.example.com/users/alice"

        mock_sign_request.return_value = {
            "Signature": "sig",
            "Date": "now",
            "Host": "remote.example.com",
            "Accept": "application/activity+json",
        }

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"id": actor_id, "type": "Person"}
        mock_requests.get.return_value = mock_resp

        result = inbox_processor._fetch_actor(actor_id)

        assert result is not None
        mock_sign_request.assert_called_once()
        kwargs = mock_sign_request.call_args.kwargs
        assert kwargs["method"] == "GET"
        assert kwargs["url"] == actor_id
        assert "Accept" in kwargs["headers"]

    @patch("pubby.handlers._inbox.sign_request")
    @patch("pubby.handlers._inbox.requests")
    def test_fetch_actor_includes_signed_headers(
        self, mock_requests, mock_sign_request, inbox_processor
    ):
        """Signed headers should be included in the GET request."""
        actor_id = "https://remote.example.com/users/alice"

        mock_sign_request.return_value = {
            "Signature": "test-sig",
            "Date": "Wed, 01 Jan 2025 00:00:00 GMT",
            "Host": "remote.example.com",
            "Accept": "application/activity+json",
        }

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"id": actor_id, "type": "Person"}
        mock_requests.get.return_value = mock_resp

        inbox_processor._fetch_actor(actor_id)

        call_kwargs = mock_requests.get.call_args.kwargs
        assert "Signature" in call_kwargs["headers"]
        assert "Date" in call_kwargs["headers"]
        assert "Host" in call_kwargs["headers"]


class TestStoreLocalOnly:
    """Tests for the store_local_only filtering feature."""

    @pytest.fixture
    def local_only_processor(self, mock_storage, private_key):
        return InboxProcessor(
            storage=mock_storage,
            actor_id="https://blog.example.com/ap/actor",
            private_key=private_key,
            key_id="https://blog.example.com/ap/actor#main-key",
            store_local_only=True,
            local_base_urls=["https://blog.example.com/"],
        )

    @patch("pubby.handlers._inbox.requests")
    def test_create_local_target_is_stored(
        self, mock_requests, local_only_processor, mock_storage
    ):
        """Create activity with local target_resource should be stored."""
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/create-1",
            "type": "Create",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/notes/1",
                "type": "Note",
                "content": "Nice post!",
                "inReplyTo": "https://blog.example.com/posts/1",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        }

        local_only_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

    @patch("pubby.handlers._inbox.requests")
    def test_create_remote_target_is_not_stored(
        self, mock_requests, local_only_processor, mock_storage
    ):
        """Create activity with non-local target_resource should not be stored."""
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/create-1",
            "type": "Create",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/notes/1",
                "type": "Note",
                "content": "Nice post!",
                "inReplyTo": "https://other.example.com/posts/1",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        }

        local_only_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_create_mention_of_actor_is_stored(
        self, mock_requests, local_only_processor, mock_storage
    ):
        """Create with remote target but mentioning actor should be stored."""
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        # Mention the actor directly (no inReplyTo)
        activity = {
            "id": f"{actor_id}/activities/create-1",
            "type": "Create",
            "actor": actor_id,
            "to": ["https://blog.example.com/ap/actor"],
            "object": {
                "id": f"{actor_id}/notes/1",
                "type": "Note",
                "content": "@blog Hello!",
                "to": [
                    "https://www.w3.org/ns/activitystreams#Public",
                    "https://blog.example.com/ap/actor",
                ],
                "tag": [
                    {
                        "type": "Mention",
                        "href": "https://blog.example.com/ap/actor",
                        "name": "@blog@blog.example.com",
                    }
                ],
            },
        }

        local_only_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

    @patch("pubby.handlers._inbox.requests")
    def test_like_remote_target_not_stored(
        self, mock_requests, local_only_processor, mock_storage
    ):
        """Like of non-local object should not be stored."""
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/like-1",
            "type": "Like",
            "actor": actor_id,
            "object": "https://other.example.com/posts/1",
        }

        local_only_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_announce_local_target_is_stored(
        self, mock_requests, local_only_processor, mock_storage
    ):
        """Announce of local object should be stored."""
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/announce-1",
            "type": "Announce",
            "actor": actor_id,
            "object": "https://blog.example.com/posts/1",
        }

        local_only_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

    @patch("pubby.handlers._inbox.requests")
    def test_callback_invoked_for_non_stored_interaction(
        self, mock_requests, mock_storage, private_key
    ):
        """on_interaction_received should be called even for non-stored interactions."""
        callback = MagicMock()
        processor = InboxProcessor(
            storage=mock_storage,
            actor_id="https://blog.example.com/ap/actor",
            private_key=private_key,
            key_id="https://blog.example.com/ap/actor#main-key",
            store_local_only=True,
            local_base_urls=["https://blog.example.com/"],
            on_interaction_received=callback,
        )

        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/like-1",
            "type": "Like",
            "actor": actor_id,
            "object": "https://other.example.com/posts/1",
        }

        processor.process(activity, skip_verification=True)

        # Callback should still be invoked
        callback.assert_called_once()
        # But interaction should not be stored
        mock_storage.store_interaction.assert_not_called()


class TestMentionExtraction:
    """Tests for extracting mentioned actors from tags."""

    def test_extract_mentioned_actors_from_tags(self):
        """Should extract href from Mention tags."""
        obj_data = {
            "type": "Note",
            "content": "Hello @alice @bob",
            "tag": [
                {"type": "Mention", "href": "https://example.com/users/alice"},
                {"type": "Mention", "href": "https://example.com/users/bob"},
                {"type": "Hashtag", "name": "#test"},
            ],
        }
        result = InboxProcessor._extract_mentioned_actors(obj_data)
        assert result == [
            "https://example.com/users/alice",
            "https://example.com/users/bob",
        ]

    def test_extract_mentioned_actors_empty_tags(self):
        """Should return empty list when no tags."""
        obj_data = {"type": "Note", "content": "Hello"}
        result = InboxProcessor._extract_mentioned_actors(obj_data)
        assert result == []

    def test_extract_mentioned_actors_no_mentions(self):
        """Should return empty list when no Mention tags."""
        obj_data = {
            "type": "Note",
            "tag": [{"type": "Hashtag", "name": "#test"}],
        }
        result = InboxProcessor._extract_mentioned_actors(obj_data)
        assert result == []

    def test_extract_mentioned_actors_invalid_tags(self):
        """Should handle invalid tag structures gracefully."""
        obj_data = {
            "type": "Note",
            "tag": [
                {"type": "Mention"},  # Missing href
                {"type": "Mention", "href": ""},  # Empty href
                {"type": "Mention", "href": "https://example.com/users/valid"},
                "not a dict",
            ],
        }
        result = InboxProcessor._extract_mentioned_actors(obj_data)
        assert result == ["https://example.com/users/valid"]

    @patch("pubby.handlers._inbox.requests")
    def test_create_populates_mentioned_actors(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """Create activity should populate mentioned_actors on interaction."""
        actor_id = "https://remote.example.com/users/alice"
        actor_data = _remote_actor_data(actor_id)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = actor_data
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        activity = {
            "id": f"{actor_id}/activities/create-1",
            "type": "Create",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/notes/1",
                "type": "Note",
                "content": "Hello @blog @other",
                "inReplyTo": "https://blog.example.com/posts/1",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
                "tag": [
                    {
                        "type": "Mention",
                        "href": "https://blog.example.com/ap/actor",
                    },
                    {
                        "type": "Mention",
                        "href": "https://other.example.com/users/bob",
                    },
                ],
            },
        }

        inbox_processor.process(activity, skip_verification=True)

        mock_storage.store_interaction.assert_called_once()
        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.mentioned_actors == [
            "https://blog.example.com/ap/actor",
            "https://other.example.com/users/bob",
        ]


class TestStrictAttribution:
    """Tests for the opt-in strict_attribution inbox policy."""

    @pytest.fixture
    def strict_processor(self, mock_storage, private_key):
        callback = MagicMock()
        processor = InboxProcessor(
            storage=mock_storage,
            actor_id="https://blog.example.com/ap/actor",
            private_key=private_key,
            key_id="https://blog.example.com/ap/actor#main-key",
            strict_attribution=True,
            on_interaction_received=callback,
        )
        processor.callback = callback
        return processor

    @staticmethod
    def _mock_actor_fetch(mock_requests, actor_id):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = _remote_actor_data(actor_id)
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

    @staticmethod
    def _create_activity(actor_id, obj):
        return {
            "id": f"{actor_id}/activities/create-strict",
            "type": "Create",
            "actor": actor_id,
            "object": obj,
        }

    @patch("pubby.handlers._inbox.requests")
    def test_default_processor_accepts_mismatch(
        self, mock_requests, inbox_processor, mock_storage
    ):
        """Without strict_attribution, mismatched objects flow as before."""
        actor_id = "https://remote.example.com/users/alice"
        self._mock_actor_fetch(mock_requests, actor_id)

        activity = self._create_activity(
            actor_id,
            {
                "id": "https://victim.example.com/notes/1",
                "type": "Note",
                "content": "Forged",
                "attributedTo": "https://victim.example.com/users/bob",
                "inReplyTo": "https://blog.example.com/posts/1",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        )

        inbox_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

    @patch("pubby.handlers._inbox.requests")
    def test_strict_create_rejects_attribution_mismatch(
        self, mock_requests, strict_processor, mock_storage, caplog
    ):
        actor_id = "https://remote.example.com/users/alice"
        self._mock_actor_fetch(mock_requests, actor_id)

        activity = self._create_activity(
            actor_id,
            {
                "id": f"{actor_id}/notes/1",
                "type": "Note",
                "content": "Forged",
                "attributedTo": "https://other.example.com/users/mallory",
                "inReplyTo": "https://blog.example.com/posts/1",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        )

        with caplog.at_level("WARNING"):
            result = strict_processor.process(activity, skip_verification=True)

        assert result is None
        mock_storage.store_interaction.assert_not_called()
        strict_processor.callback.assert_not_called()
        assert any("Dropping Create" in record.message for record in caplog.records)

    @patch("pubby.handlers._inbox.requests")
    def test_strict_create_rejects_foreign_host(
        self, mock_requests, strict_processor, mock_storage
    ):
        actor_id = "https://remote.example.com/users/alice"
        self._mock_actor_fetch(mock_requests, actor_id)

        activity = self._create_activity(
            actor_id,
            {
                "id": "https://victim.example.com/notes/1",
                "type": "Note",
                "content": "Forged",
                "inReplyTo": "https://blog.example.com/posts/1",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        )

        strict_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_not_called()
        strict_processor.callback.assert_not_called()

    @patch("pubby.handlers._inbox.requests")
    def test_strict_create_accepts_matching_object(
        self, mock_requests, strict_processor, mock_storage
    ):
        actor_id = "https://remote.example.com/users/alice"
        self._mock_actor_fetch(mock_requests, actor_id)

        activity = self._create_activity(
            actor_id,
            {
                "id": f"{actor_id}/notes/1",
                "type": "Note",
                "content": "Legit",
                "attributedTo": actor_id,
                "inReplyTo": "https://blog.example.com/posts/1",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        )

        strict_processor.process(activity, skip_verification=True)
        strict_processor.callback.assert_called_once()
        mock_storage.store_interaction.assert_called_once()

    @patch("pubby.handlers._inbox.requests")
    def test_strict_update_rejects_mismatch(
        self, mock_requests, strict_processor, mock_storage, caplog
    ):
        actor_id = "https://remote.example.com/users/alice"
        self._mock_actor_fetch(mock_requests, actor_id)

        activity = {
            "id": f"{actor_id}/activities/update-strict",
            "type": "Update",
            "actor": actor_id,
            "object": {
                "id": "https://victim.example.com/notes/1",
                "type": "Note",
                "content": "Forged edit",
                "inReplyTo": "https://blog.example.com/posts/1",
            },
        }

        with caplog.at_level("WARNING"):
            result = strict_processor.process(activity, skip_verification=True)

        assert result is None
        mock_storage.store_interaction.assert_not_called()
        assert any("Dropping Update" in record.message for record in caplog.records)

    @patch("pubby.handlers._inbox.requests")
    def test_strict_update_accepts_matching_object(
        self, mock_requests, strict_processor, mock_storage
    ):
        actor_id = "https://remote.example.com/users/alice"
        self._mock_actor_fetch(mock_requests, actor_id)

        activity = {
            "id": f"{actor_id}/activities/update-strict",
            "type": "Update",
            "actor": actor_id,
            "object": {
                "id": f"{actor_id}/notes/1",
                "type": "Note",
                "content": "Legit edit",
                "inReplyTo": "https://blog.example.com/posts/1",
            },
        }

        strict_processor.process(activity, skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

    def test_strict_bare_string_object_passes(self, strict_processor, mock_storage):
        """Bare-string objects have no comparable fields; they are not dropped."""
        actor_id = "https://remote.example.com/users/alice"
        activity = {
            "id": f"{actor_id}/activities/create-str",
            "type": "Create",
            "actor": actor_id,
            "object": "https://victim.example.com/notes/1",
        }

        result = strict_processor.process(activity, skip_verification=True)
        assert result is None  # ignored as before, not rejected as spoofed

    def test_handler_forwards_strict_attribution(self, private_key):
        """ActivityPubHandler must forward the flag to its inbox processor."""
        from pubby.handlers import ActivityPubHandler

        handler = ActivityPubHandler(
            storage=MagicMock(),
            actor_config={
                "base_url": "https://blog.example.com",
                "username": "blog",
            },
            private_key=private_key,
            strict_attribution=True,
        )
        assert handler.inbox.strict_attribution is True

    def test_handler_strict_attribution_defaults_off(self, private_key):
        from pubby.handlers import ActivityPubHandler

        handler = ActivityPubHandler(
            storage=MagicMock(),
            actor_config={
                "base_url": "https://blog.example.com",
                "username": "blog",
            },
            private_key=private_key,
        )
        assert handler.inbox.strict_attribution is False


class TestSignatureVerification:
    """
    HTTP signature handling in ``process``: verification is required by
    default, and the verified key owner must be the activity's actor (or a
    key that actor's document advertises).
    """

    ACTOR = "https://remote.example.com/users/alice"
    MALLORY = "https://evil.example.com/users/mallory"
    INSTANCE = "https://remote.example.com/ap/actor"
    INBOX_URL = "https://blog.example.com/ap/inbox"
    INBOX_PATH = "/ap/inbox"

    @staticmethod
    def _actor_doc(actor_id, pem, key_id=None):
        return {
            "id": actor_id,
            "type": "Person",
            "preferredUsername": actor_id.rstrip("/").rsplit("/", 1)[-1],
            "inbox": f"{actor_id}/inbox",
            "publicKey": {
                "id": key_id or f"{actor_id}#main-key",
                "owner": actor_id,
                "publicKeyPem": pem,
            },
        }

    @staticmethod
    def _like(actor):
        return {
            "id": f"{actor}/activities/like-1",
            "type": "Like",
            "actor": actor,
            "object": "https://blog.example.com/post/1",
        }

    def _signed(self, private_key, key_id, activity):
        """Produce real signature headers + body for a POST to the inbox."""
        body = json.dumps(activity).encode()
        headers = sign_request(
            private_key,
            key_id,
            method="POST",
            url=self.INBOX_URL,
            body=body,
        )
        return headers, body

    @staticmethod
    def _patch_fetch(processor, docs):
        return patch.object(
            processor, "_fetch_actor", side_effect=lambda url: docs.get(url)
        )

    def test_missing_headers_rejected(self, inbox_processor):
        """No headers means nothing verifiable — fail closed by default."""
        activity = self._like(self.ACTOR)
        with pytest.raises(SignatureVerificationError, match="no request headers"):
            inbox_processor.process(activity)

    def test_empty_headers_rejected(self, inbox_processor):
        with pytest.raises(SignatureVerificationError):
            inbox_processor.process(self._like(self.ACTOR), headers={})

    def test_skip_verification_allows_missing_headers(
        self, inbox_processor, mock_storage
    ):
        """The explicit opt-out still processes unauthenticated input."""
        inbox_processor.process(self._like(self.ACTOR), skip_verification=True)
        mock_storage.store_interaction.assert_called_once()

    def test_valid_signature_accepted(self, inbox_processor, mock_storage, rsa_keypair):
        """A signature whose keyId resolves to activity.actor is accepted."""
        private_key, public_key = rsa_keypair
        doc = self._actor_doc(self.ACTOR, export_public_key_pem(public_key))
        activity = self._like(self.ACTOR)
        headers, body = self._signed(private_key, f"{self.ACTOR}#main-key", activity)

        with self._patch_fetch(inbox_processor, {self.ACTOR: doc}):
            inbox_processor.process(
                activity,
                path=self.INBOX_PATH,
                headers=headers,
                body=body,
            )

        mock_storage.store_interaction.assert_called_once()
        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.source_actor_id == self.ACTOR

    def test_signer_actor_mismatch_rejected(
        self, inbox_processor, mock_storage, rsa_keypair
    ):
        """A valid signature from mallory cannot attribute a Like to alice."""
        private_key, public_key = rsa_keypair
        victim_private, victim_public = generate_rsa_keypair()
        docs = {
            self.MALLORY: self._actor_doc(
                self.MALLORY, export_public_key_pem(public_key)
            ),
            self.ACTOR: self._actor_doc(
                self.ACTOR, export_public_key_pem(victim_public)
            ),
        }
        activity = self._like(self.ACTOR)
        headers, body = self._signed(private_key, f"{self.MALLORY}#main-key", activity)

        with self._patch_fetch(inbox_processor, docs):
            with pytest.raises(SignatureVerificationError, match="not owned by"):
                inbox_processor.process(
                    activity,
                    path=self.INBOX_PATH,
                    headers=headers,
                    body=body,
                )

        mock_storage.store_interaction.assert_not_called()

    def test_forged_actor_delete_rejected(
        self, inbox_processor, mock_storage, rsa_keypair
    ):
        """Regression: a Delete claiming another actor cannot wipe follows."""
        private_key, public_key = rsa_keypair
        victim_private, victim_public = generate_rsa_keypair()
        docs = {
            self.MALLORY: self._actor_doc(
                self.MALLORY, export_public_key_pem(public_key)
            ),
            self.ACTOR: self._actor_doc(
                self.ACTOR, export_public_key_pem(victim_public)
            ),
        }
        activity = {
            "id": f"{self.MALLORY}/activities/delete-1",
            "type": "Delete",
            "actor": self.ACTOR,
            "object": {"id": self.ACTOR, "type": "Person"},
        }
        headers, body = self._signed(private_key, f"{self.MALLORY}#main-key", activity)

        with self._patch_fetch(inbox_processor, docs):
            with pytest.raises(SignatureVerificationError):
                inbox_processor.process(
                    activity,
                    path=self.INBOX_PATH,
                    headers=headers,
                    body=body,
                )

        mock_storage.remove_follower.assert_not_called()
        mock_storage.delete_interaction_by_object_id.assert_not_called()

    def test_delegated_key_accepted(self, inbox_processor, mock_storage, rsa_keypair):
        """An actor whose document advertises the signing key is accepted."""
        private_key, public_key = rsa_keypair
        key_id = f"{self.INSTANCE}#main-key"
        docs = {
            self.INSTANCE: self._actor_doc(
                self.INSTANCE, export_public_key_pem(public_key), key_id
            ),
            self.ACTOR: self._actor_doc(self.ACTOR, "unused", key_id),
        }
        activity = self._like(self.ACTOR)
        headers, body = self._signed(private_key, key_id, activity)

        with self._patch_fetch(inbox_processor, docs):
            inbox_processor.process(
                activity,
                path=self.INBOX_PATH,
                headers=headers,
                body=body,
            )

        mock_storage.store_interaction.assert_called_once()
        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.source_actor_id == self.ACTOR

    def test_delegated_key_in_publickey_list(
        self, inbox_processor, mock_storage, rsa_keypair
    ):
        """``publicKey`` may be a list; any entry may match the keyId."""
        private_key, public_key = rsa_keypair
        key_id = f"{self.INSTANCE}#main-key"
        actor_doc = self._actor_doc(self.ACTOR, "unused", key_id)
        actor_doc["publicKey"] = [
            {"id": f"{self.ACTOR}#other-key", "publicKeyPem": "unused"},
            actor_doc["publicKey"],
        ]
        docs = {
            self.INSTANCE: self._actor_doc(
                self.INSTANCE, export_public_key_pem(public_key), key_id
            ),
            self.ACTOR: actor_doc,
        }
        activity = self._like(self.ACTOR)
        headers, body = self._signed(private_key, key_id, activity)

        with self._patch_fetch(inbox_processor, docs):
            inbox_processor.process(
                activity,
                path=self.INBOX_PATH,
                headers=headers,
                body=body,
            )

        mock_storage.store_interaction.assert_called_once()

    def test_delegated_key_unfetchable_actor_rejected(
        self, inbox_processor, mock_storage, rsa_keypair
    ):
        """A claimed actor whose document cannot be fetched is rejected."""
        private_key, public_key = rsa_keypair
        key_id = f"{self.INSTANCE}#main-key"
        docs = {
            self.INSTANCE: self._actor_doc(
                self.INSTANCE, export_public_key_pem(public_key), key_id
            ),
        }
        activity = self._like(self.ACTOR)
        headers, body = self._signed(private_key, key_id, activity)

        with self._patch_fetch(inbox_processor, docs):
            with pytest.raises(SignatureVerificationError, match="Cannot fetch"):
                inbox_processor.process(
                    activity,
                    path=self.INBOX_PATH,
                    headers=headers,
                    body=body,
                )

        mock_storage.store_interaction.assert_not_called()

    def test_key_id_pointing_at_key_document(
        self, inbox_processor, mock_storage, rsa_keypair
    ):
        """tags.pub style: ``keyId`` is the CryptographicKey document URL
        itself (no ``#fragment``), so the fetched "actor" is the key doc."""
        private_key, public_key = rsa_keypair
        pem = export_public_key_pem(public_key)
        key_doc_url = f"{self.ACTOR}/publickey"
        docs = {
            key_doc_url: {
                "id": key_doc_url,
                "type": "CryptographicKey",
                "owner": self.ACTOR,
                "publicKeyPem": pem,
            },
            self.ACTOR: self._actor_doc(self.ACTOR, pem, key_doc_url),
        }
        activity = self._like(self.ACTOR)
        headers, body = self._signed(private_key, key_doc_url, activity)

        with self._patch_fetch(inbox_processor, docs):
            inbox_processor.process(
                activity,
                path=self.INBOX_PATH,
                headers=headers,
                body=body,
            )

        mock_storage.store_interaction.assert_called_once()
        interaction = mock_storage.store_interaction.call_args[0][0]
        assert interaction.source_actor_id == self.ACTOR

    def test_verify_signature_returns_key_owner(self, inbox_processor, rsa_keypair):
        """verify_signature returns the keyId owner when it is the actor."""
        private_key, public_key = rsa_keypair
        doc = self._actor_doc(self.ACTOR, export_public_key_pem(public_key))
        activity = self._like(self.ACTOR)
        headers, body = self._signed(private_key, f"{self.ACTOR}#main-key", activity)

        with self._patch_fetch(inbox_processor, {self.ACTOR: doc}):
            actor_url = inbox_processor.verify_signature(
                "POST",
                self.INBOX_PATH,
                headers,
                body,
                expected_actor=self.ACTOR,
            )

        assert actor_url == self.ACTOR
