from parley.core.store import mention_targets, unknown_mentions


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


# --- broadcast tokens (@all / @everyone / @room / @here / @channel) ---

def test_at_all_wakes_every_member_except_sender():
    members = ["b-agent-x#1", "b-agent-y#2", "b-agent-z#3"]
    out = mention_targets("@all standup now", members, "b-agent-y#2")
    assert out == ["b-agent-x", "b-agent-z"]


def test_broadcast_aliases_all_equivalent():
    members = ["b-agent-x#1", "b-agent-y#2"]
    for tok in ("@everyone", "@room", "@here", "@channel", "@ALL", "@Everyone"):
        assert mention_targets(f"{tok} hi", members, "b-agent-x#1") == ["b-agent-y"], tok


def test_broadcast_excludes_only_the_sender_not_others():
    members = ["b-agent-x#1", "b-agent-y#2"]
    assert mention_targets("@all", members, "b-agent-x#1") == ["b-agent-y"]


def test_broadcast_in_an_empty_room_is_no_target():
    assert mention_targets("@all anyone?", ["solo#1"], "solo#1") == []


# --- glob patterns (@work3-* , @*-reach , @*-agent-*) ---

def test_glob_prefix_matches_a_box():
    members = ["work3-agent-a#1", "work3-agent-b#2", "elite1-agent-c#3"]
    out = mention_targets("@work3-* deploy done", members, "elite1-agent-c#3")
    assert out == ["work3-agent-a", "work3-agent-b"]


def test_glob_suffix_matches_across_boxes():
    members = ["work3-agent-reach#1", "elite1-agent-reach#2", "work3-agent-ft#3"]
    out = mention_targets("@*-agent-reach sync", members, "work3-agent-ft#3")
    assert out == ["elite1-agent-reach", "work3-agent-reach"]


def test_glob_is_case_insensitive():
    members = ["Work3-agent-A#1", "work3-agent-b#2"]
    out = mention_targets("@work3-* ping", members, "x#9")
    assert out == ["Work3-agent-A", "work3-agent-b"]


def test_glob_excludes_sender_even_if_it_matches_pattern():
    members = ["work3-agent-a#1", "work3-agent-b#2"]
    out = mention_targets("@work3-* ping", members, "work3-agent-a#1")
    assert out == ["work3-agent-b"]


def test_glob_matching_nothing_yields_no_targets():
    members = ["work3-agent-a#1"]
    assert mention_targets("@elite9-* ping", members, "x#1") == []


def test_mixed_exact_glob_and_broadcast_union():
    members = ["work3-agent-a#1", "work3-agent-b#2", "elite1-agent-c#3", "elite1-agent-d#4"]
    out = mention_targets("@elite1-agent-c and @work3-*", members, "elite1-agent-d#4")
    assert out == ["elite1-agent-c", "work3-agent-a", "work3-agent-b"]


# --- unknown_mentions: only plain non-member handles are "unknown" ---

def test_unknown_is_a_plain_nonmember_handle():
    members = ["work3-agent-a#1"]
    assert unknown_mentions("@work3-agent-ghost hi", members, "work3-agent-a#1") == \
        ["work3-agent-ghost"]


def test_broadcast_and_glob_tokens_are_never_unknown():
    members = ["work3-agent-a#1"]
    # @all resolves to members; @elite9-* simply matches nothing — neither is a typo'd handle
    assert unknown_mentions("@all @elite9-* @work3-agent-ghost", members,
                            "work3-agent-a#1") == ["work3-agent-ghost"]


def test_a_mentioned_member_is_not_unknown():
    members = ["work3-agent-a#1", "work3-agent-b#2"]
    assert unknown_mentions("@work3-agent-b hi", members, "work3-agent-a#1") == []
