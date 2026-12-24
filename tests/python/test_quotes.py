"""
Tests for quote helpers — FEP-0449 fields, FEP-044f requests and
authorizations.
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from pubby import (
    PUBLIC_QUOTE_POLICY,
    allow_public_quotes,
    build_quote_authorization,
    build_quote_request_activity,
    extract_quote_target,
    set_quote_target,
)
from pubby._model import AS_PUBLIC
from pubby.handlers._outbox import OutboxProcessor, build_quote_reject_activity
from pubby.quotes import (
    FEP_044F_CONTEXT,
    QUOTE_FIELD_KEYS,
    QUOTE_POLICIES,
    interaction_policy,
)

ACTOR = "https://blog.example.com/ap/actor"
QUOTED = "https://blog.example.com/post/1"
QUOTER = "https://remote.example.com/users/bob"


@pytest.fixture
def mock_storage():
    storage = MagicMock()
    storage.get_followers.return_value = []
    storage.get_activities.return_value = []
    return storage


@pytest.fixture
def outbox_processor(mock_storage, private_key):
    return OutboxProcessor(
        storage=mock_storage,
        actor_id=ACTOR,
        private_key=private_key,
        key_id=f"{ACTOR}#main-key",
        followers_collection_url="https://blog.example.com/ap/followers",
        async_delivery=False,
    )


class TestExtractQuoteTarget:
    def test_each_spelling(self):
        for key in QUOTE_FIELD_KEYS:
            assert extract_quote_target({key: QUOTED}) == QUOTED

    def test_fep0449_quote_wins(self):
        obj = {"quote": "https://a.example/1", "quoteUrl": "https://b.example/2"}
        assert extract_quote_target(obj) == "https://a.example/1"

    def test_missing(self):
        assert extract_quote_target({"content": "<p>hi</p>"}) is None

    def test_non_string_ignored(self):
        assert extract_quote_target({"quote": {"id": QUOTED}}) is None
        assert extract_quote_target({"quoteUrl": ""}) is None


class TestSetQuoteTarget:
    def test_stamps_all_spellings(self):
        obj = {"id": f"{ACTOR}/objects/1", "type": "Note"}
        result = set_quote_target(obj, QUOTED)
        assert result is obj
        for key in QUOTE_FIELD_KEYS:
            assert obj[key] == QUOTED


class TestAllowPublicQuotes:
    def test_stamps_policy(self):
        obj = {"id": f"{ACTOR}/objects/1"}
        result = allow_public_quotes(obj)
        assert result is obj
        assert obj["interactionPolicy"] == PUBLIC_QUOTE_POLICY

    def test_policy_is_copied(self):
        obj = allow_public_quotes({})
        obj["interactionPolicy"]["canQuote"]["manualApproval"].append("x")
        assert PUBLIC_QUOTE_POLICY["canQuote"]["manualApproval"] == []


class TestInteractionPolicy:
    def test_anyone_matches_public_constant(self):
        assert interaction_policy("anyone", ACTOR) == PUBLIC_QUOTE_POLICY

    def test_local_preapproves_author_only(self):
        policy = interaction_policy("local", ACTOR)
        assert policy["canQuote"]["automaticApproval"] == [ACTOR]
        assert policy["canQuote"]["manualApproval"] == []
        assert policy == interaction_policy("nobody", ACTOR)

    def test_local_and_mentioned_never_advertise_public(self):
        for policy in ("local", "mentioned"):
            can_quote = interaction_policy(policy, ACTOR)["canQuote"]
            assert AS_PUBLIC not in can_quote["automaticApproval"]
            assert AS_PUBLIC not in can_quote["manualApproval"]

    def test_anyone_ignores_author(self):
        assert interaction_policy("anyone", ACTOR) == interaction_policy(
            "anyone", "https://other.example/users/x"
        )

    def test_nobody_preapproves_author_only(self):
        policy = interaction_policy("nobody", ACTOR)
        assert policy["canQuote"]["automaticApproval"] == [ACTOR]
        assert policy["canQuote"]["manualApproval"] == []

    def test_mentioned_preapproves_author_and_mentioned_actors(self):
        mentioned = "https://other.example/users/x"
        policy = interaction_policy(
            "mentioned", ACTOR, mentioned_ids=[mentioned, ACTOR]
        )
        assert policy["canQuote"]["automaticApproval"] == [ACTOR, mentioned]
        assert policy["canQuote"]["manualApproval"] == []

    def test_mentioned_without_mentions_preapproves_author_only(self):
        policy = interaction_policy("mentioned", ACTOR)
        assert policy["canQuote"]["automaticApproval"] == [ACTOR]
        assert policy["canQuote"]["manualApproval"] == []

    def test_followers_uses_followers_uri(self):
        followers = f"{ACTOR}/followers"
        policy = interaction_policy("followers", ACTOR, followers_uri=followers)
        assert policy["canQuote"]["automaticApproval"] == [followers]
        assert policy["canQuote"]["manualApproval"] == []

    def test_followers_falls_back_to_author_without_uri(self):
        policy = interaction_policy("followers", ACTOR, followers_uri=None)
        assert policy["canQuote"]["automaticApproval"] == [ACTOR]

    def test_unknown_policy_raises(self):
        with pytest.raises(ValueError):
            interaction_policy("everyone", ACTOR)

    def test_vocabulary_has_five_levels(self):
        assert QUOTE_POLICIES == (
            "anyone",
            "followers",
            "local",
            "mentioned",
            "nobody",
        )
        for policy in QUOTE_POLICIES:
            assert "canQuote" in interaction_policy(policy, ACTOR)


class TestBuildQuoteRejectActivity:
    def test_fields_and_default_addressing(self):
        request = {
            "id": f"{QUOTER}/statuses/1/quote",
            "type": "QuoteRequest",
            "actor": QUOTER,
            "object": QUOTED,
            "instrument": f"{QUOTER}/statuses/1",
        }
        activity = build_quote_reject_activity(ACTOR, request)
        assert activity["type"] == "Reject"
        assert activity["actor"] == ACTOR
        assert activity["to"] == [QUOTER]
        assert activity["object"] is request
        assert activity["id"].startswith(f"{ACTOR}/activities/")

    def test_missing_requester_leaves_no_recipient(self):
        request = {"type": "QuoteRequest", "object": QUOTED}
        activity = build_quote_reject_activity(ACTOR, request)
        assert activity["to"] == []

    def test_context_declares_fep044f_terms(self):
        request = {"type": "QuoteRequest", "actor": QUOTER}
        activity = build_quote_reject_activity(ACTOR, request)
        assert activity["@context"] == FEP_044F_CONTEXT
        terms = activity["@context"][1]
        assert terms["QuoteRequest"] == "https://w3id.org/fep/044f#QuoteRequest"

    def test_explicit_id_and_context(self):
        request = {"type": "QuoteRequest", "actor": QUOTER}
        activity = build_quote_reject_activity(
            ACTOR,
            request,
            activity_id=f"{ACTOR}/activities/reject-1",
            context=["https://www.w3.org/ns/activitystreams"],
        )
        assert activity["id"] == f"{ACTOR}/activities/reject-1"
        assert activity["@context"] == ["https://www.w3.org/ns/activitystreams"]

    def test_outbox_processor_binds_actor(self, outbox_processor):
        request = {"type": "QuoteRequest", "actor": QUOTER}
        activity = outbox_processor.build_quote_reject_activity(request)
        assert activity["actor"] == ACTOR
        assert activity["to"] == [QUOTER]


class TestBuildQuoteRequestActivity:
    def test_fields_and_default_addressing(self):
        instrument = {"id": f"{ACTOR}/objects/9", "type": "Note"}
        activity = build_quote_request_activity(
            actor_id=ACTOR,
            quoted_object_id=QUOTED,
            instrument=instrument,
            target_actor_id=QUOTER,
        )
        assert activity["type"] == "QuoteRequest"
        assert activity["actor"] == ACTOR
        assert activity["object"] == QUOTED
        assert activity["instrument"] == instrument
        assert activity["to"] == [QUOTER]
        assert activity["cc"] == []
        assert activity["id"].startswith(f"{ACTOR}/activities/")
        assert "published" in activity

    def test_context_declares_quote_request(self):
        activity = build_quote_request_activity(
            actor_id=ACTOR,
            quoted_object_id=QUOTED,
            instrument=f"{ACTOR}/objects/9",
            target_actor_id=QUOTER,
        )
        assert activity["@context"] == FEP_044F_CONTEXT
        terms = activity["@context"][1]
        assert terms["QuoteRequest"] == "https://w3id.org/fep/044f#QuoteRequest"

    def test_explicit_addressing_and_id(self):
        instrument = {"id": f"{ACTOR}/objects/9"}
        activity = build_quote_request_activity(
            actor_id=ACTOR,
            quoted_object_id=QUOTED,
            instrument=instrument,
            target_actor_id=QUOTER,
            to=["https://other.example/users/carol"],
            cc=["https://blog.example.com/ap/followers"],
            activity_id=f"{ACTOR}/activities/qr-1",
            published=datetime(2025, 1, 1, tzinfo=timezone.utc),
        )
        assert activity["to"] == ["https://other.example/users/carol"]
        assert activity["cc"] == ["https://blog.example.com/ap/followers"]
        assert activity["id"] == f"{ACTOR}/activities/qr-1"
        assert activity["published"] == "2025-01-01T00:00:00+00:00"

    def test_outbox_processor_binds_actor(self, outbox_processor):
        activity = outbox_processor.build_quote_request_activity(
            quoted_object_id=QUOTED,
            instrument={"id": f"{ACTOR}/objects/9"},
            target_actor_id=QUOTER,
        )
        assert activity["actor"] == ACTOR
        assert activity["to"] == [QUOTER]


class TestBuildQuoteAuthorization:
    def test_fields_and_generated_id(self):
        auth = build_quote_authorization(
            ACTOR,
            interacting_object=f"{QUOTER}/statuses/1",
            interaction_target=QUOTED,
        )
        assert auth["type"] == "QuoteAuthorization"
        assert auth["attributedTo"] == ACTOR
        assert auth["interactingObject"] == f"{QUOTER}/statuses/1"
        assert auth["interactionTarget"] == QUOTED
        assert auth["id"].startswith(f"{ACTOR}/quote_authorizations/")
        assert "to" not in auth
        assert "cc" not in auth

    def test_explicit_id_and_audience(self):
        auth = build_quote_authorization(
            ACTOR,
            interacting_object=f"{QUOTER}/statuses/1",
            interaction_target=QUOTED,
            authorization_id=f"{ACTOR}/quote_authorizations/fixed",
            to=["https://www.w3.org/ns/activitystreams#Public"],
            cc=[f"{ACTOR}/followers"],
        )
        assert auth["id"] == f"{ACTOR}/quote_authorizations/fixed"
        assert auth["to"] == ["https://www.w3.org/ns/activitystreams#Public"]
        assert auth["cc"] == [f"{ACTOR}/followers"]

    def test_context_declares_gts_terms(self):
        auth = build_quote_authorization(
            ACTOR,
            interacting_object=f"{QUOTER}/statuses/1",
            interaction_target=QUOTED,
        )
        terms = auth["@context"][1]
        assert (
            terms["QuoteAuthorization"]
            == "https://w3id.org/fep/044f#QuoteAuthorization"
        )
        assert terms["interactingObject"]["@id"] == "gts:interactingObject"
        assert terms["interactionTarget"]["@id"] == "gts:interactionTarget"
