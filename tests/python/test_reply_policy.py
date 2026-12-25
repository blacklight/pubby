"""
Tests for the ``canReply`` interaction-policy builder — GoToSocial's
reply sub-policy beside FEP-044f's ``canQuote``.
"""

import pytest

from pubby import interaction_policy, reply_interaction_policy
from pubby._model import AS_PUBLIC
from pubby.quotes import QUOTE_POLICIES

ACTOR = "https://blog.example.com/ap/actor"
FOLLOWERS = f"{ACTOR}/followers"
MENTIONED = "https://remote.example.com/users/bob"


class TestReplyInteractionPolicy:
    def test_anyone_advertises_public(self):
        assert reply_interaction_policy("anyone", ACTOR) == {
            "canReply": {
                "automaticApproval": [AS_PUBLIC],
                "manualApproval": [],
            }
        }

    def test_followers_uses_followers_uri(self):
        policy = reply_interaction_policy("followers", ACTOR, followers_uri=FOLLOWERS)
        assert policy == {
            "canReply": {
                "automaticApproval": [FOLLOWERS],
                "manualApproval": [],
            }
        }

    def test_followers_falls_back_to_author_without_uri(self):
        policy = reply_interaction_policy("followers", ACTOR, followers_uri=None)
        assert policy["canReply"]["automaticApproval"] == [ACTOR]

    def test_mentioned_preapproves_author_and_mentioned_actors(self):
        policy = reply_interaction_policy(
            "mentioned", ACTOR, mentioned_ids=[MENTIONED, ACTOR]
        )
        assert policy == {
            "canReply": {
                "automaticApproval": [ACTOR, MENTIONED],
                "manualApproval": [],
            }
        }

    def test_mentioned_without_mentions_preapproves_author_only(self):
        policy = reply_interaction_policy("mentioned", ACTOR, mentioned_ids=[])
        assert policy["canReply"]["automaticApproval"] == [ACTOR]

    def test_local_preapproves_author_only(self):
        assert reply_interaction_policy("local", ACTOR) == {
            "canReply": {
                "automaticApproval": [ACTOR],
                "manualApproval": [],
            }
        }

    def test_nobody_preapproves_author_only(self):
        assert reply_interaction_policy("nobody", ACTOR) == {
            "canReply": {
                "automaticApproval": [ACTOR],
                "manualApproval": [],
            }
        }

    def test_unknown_policy_raises(self):
        with pytest.raises(ValueError):
            reply_interaction_policy("everyone", ACTOR)

    def test_vocabulary_has_five_levels(self):
        assert QUOTE_POLICIES == (
            "anyone",
            "followers",
            "local",
            "mentioned",
            "nobody",
        )
        for policy in QUOTE_POLICIES:
            assert "canReply" in reply_interaction_policy(policy, ACTOR)

    def test_mapping_matches_canquote(self):
        for policy in QUOTE_POLICIES:
            reply = reply_interaction_policy(policy, ACTOR, followers_uri=FOLLOWERS)
            quote = interaction_policy(policy, ACTOR, followers_uri=FOLLOWERS)
            assert (
                reply["canReply"]["automaticApproval"]
                == quote["canQuote"]["automaticApproval"]
            )

    def test_interaction_policy_output_unchanged(self):
        assert interaction_policy("followers", ACTOR, followers_uri=FOLLOWERS) == {
            "canQuote": {
                "automaticApproval": [FOLLOWERS],
                "manualApproval": [],
            }
        }
        assert interaction_policy("mentioned", ACTOR, mentioned_ids=[MENTIONED]) == {
            "canQuote": {
                "automaticApproval": [ACTOR, MENTIONED],
                "manualApproval": [],
            }
        }
