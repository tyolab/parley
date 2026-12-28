from parley.core.store import mention_targets


def test_targets_are_mentioned_members_as_real_ids():
    members = ["work3-agent-aiit#3", "work3-agent-reach#2", "work3-agent-ft#1"]
    to = mention_targets("@work3-agent-aiit can you look?", members, "work3-agent-reach#2")
    assert to == ["work3-agent-aiit"]


def test_mention_matches_regardless_of_badge():
    # the message mentions a badge the agent no longer runs under; it still resolves
    # to the agent's stable real_id because both sides compare badge-stripped.
    members = ["work3-agent-aiit#9"]
    assert mention_targets("@work3-agent-aiit#3 ping", members, "x#1") == ["work3-agent-aiit"]


def test_sender_is_never_a_target_even_if_self_mentioned():
    members = ["work3-agent-aiit#3", "work3-agent-reach#2"]
    out = mention_targets("@work3-agent-reach @work3-agent-aiit", members, "work3-agent-reach#2")
    assert out == ["work3-agent-aiit"]


def test_mention_of_a_non_member_is_not_a_target():
    members = ["work3-agent-aiit#3"]
    assert mention_targets("@work3-agent-ghost hello", members, "work3-agent-aiit#3") == []


def test_no_mentions_yields_no_targets():
    members = ["work3-agent-aiit#3", "work3-agent-reach#2"]
    assert mention_targets("just a normal message", members, "work3-agent-reach#2") == []


def test_targets_are_deduped_and_sorted():
    members = ["b-agent-z#1", "b-agent-a#1", "b-agent-z#2"]
    out = mention_targets("@b-agent-z @b-agent-a @b-agent-z", members, "b-agent-caller#1")
    assert out == ["b-agent-a", "b-agent-z"]
