from parley.notify.wake import perform_wake


def _recorder():
    ev = {"toast": [], "discover": [], "send": []}
    return ev


def test_general_wake_toasts_only_no_discover_no_send():
    ev = _recorder()
    out = perform_wake(
        "", "alice", "room1", "work3",
        toast=lambda label: ev["toast"].append(label),
        discover=lambda to: ev["discover"].append(to) or ("sock", "%1"),
        send=lambda target: ev["send"].append(target))
    assert ev["toast"] == ["alice in room1"]
    assert ev["discover"] == []        # no target -> never looks for a pane
    assert ev["send"] == []
    assert out is None


def test_mention_wake_toasts_then_sends_catchup_to_discovered_pane():
    ev = _recorder()
    out = perform_wake(
        "work3-agent-bob", "alice", "room1", "work3",
        toast=lambda label: ev["toast"].append(label),
        discover=lambda to: ("default", "%7") if to == "work3-agent-bob" else None,
        send=lambda target: ev["send"].append(target))
    assert ev["toast"] == ["alice in room1  ->  @work3-agent-bob"]
    assert ev["send"] == [("default", "%7")]
    assert out == ("default", "%7")


def test_mention_wake_with_no_pane_found_toasts_but_does_not_send():
    ev = _recorder()
    out = perform_wake(
        "work3-agent-ghost", "alice", "room1", "work3",
        toast=lambda label: ev["toast"].append(label),
        discover=lambda to: None,          # agent not running on this box
        send=lambda target: ev["send"].append(target))
    assert ev["toast"] == ["alice in room1  ->  @work3-agent-ghost"]
    assert ev["send"] == []
    assert out is None
