"""Edge-case tests for the shared Amazon Kids state helpers."""

from unittest.mock import MagicMock

from custom_components.alexa_media.amazon_kids import AmazonKidsState


def _state() -> AmazonKidsState:
    return AmazonKidsState(MagicMock(), MagicMock(email="test@example.com"))


def test_state_of_unknown_serial_is_default_without_caching():
    """Reading an untracked device returns the unknown shape and does not add it."""
    state = _state()

    assert state.state("missing") == {
        "kids": None,
        "child": None,
        "last_child": None,
    }
    assert "missing" not in state.devices


def test_discovery_pending_tracks_active_setup_and_background_work():
    """The repair scan waits only for Kids discovery that actually runs."""
    state = _state()
    assert state.discovery_pending is False

    # Waiters on an account without Kids devices never start discovery.
    state._dashboard_waiters.append(lambda: None)
    assert state.discovery_pending is False

    state._started = True
    state.dashboard_available = None
    assert state.discovery_pending is True

    state.dashboard_available = False
    assert state.discovery_pending is False

    state.dashboard_available = True
    assert state.discovery_pending is True
    state._dashboard_waiters.clear()
    assert state.discovery_pending is False

    task = MagicMock()
    task.done.return_value = False
    state._refresh_tasks.add(task)
    assert state.discovery_pending is True
    task.done.return_value = True
    assert state.discovery_pending is False


def test_child_options_skip_missing_ids_and_make_every_label_unique():
    """Duplicate, reserved and missing names still map one label per child."""
    state = _state()
    state._set_children(
        [
            {"directedId": "", "firstName": "Ignored"},
            {"directedId": "aaaa-1234", "firstName": "Alex"},
            {"directedId": "bbbb-1234", "firstName": "Alex"},
            {"directedId": "cccc-1234", "firstName": "Alex"},
            {"directedId": "dddd-5678", "firstName": "None"},
            {"directedId": "eeee-9999", "firstName": "   "},
        ]
    )

    assert state.child_options == [
        "Alex",
        "Alex (1234)",
        "Alex (1234-2)",
        "None (5678)",
        "eeee-9999",
    ]
    assert state.child_id("Alex") == "aaaa-1234"
    assert state.child_id("Alex (1234)") == "bbbb-1234"
    assert state.child_id("Alex (1234-2)") == "cccc-1234"
    assert state.child_id("None (5678)") == "dddd-5678"
    assert state.child_id("eeee-9999") == "eeee-9999"
    assert state.child_id("None") is None
    assert state.child_id("not-a-child") is None


def test_child_lookups_handle_empty_and_unknown_labels():
    """Empty selections and unknown directed ids resolve to None."""
    state = _state()
    state._set_children([{"directedId": "child-1", "firstName": "Kid"}])

    assert state.child_id(None) is None
    assert state.child_id("") is None
    assert state.child_id("unknown") is None

    assert state.child_option(None) is None
    assert state.child_option("") is None
    assert state.child_option("missing") is None
    assert state.child_option("child-1") == "Kid"


def test_default_child_prefers_current_then_last_then_household_child():
    """Restoring a device skips deleted children but keeps unknown-list assignments."""
    state = _state()
    state._set_children(
        [
            {"directedId": "first", "firstName": "First"},
            {"directedId": "second", "firstName": "Second"},
        ]
    )

    state.devices["A"] = {"kids": True, "child": "second", "last_child": "first"}
    assert state.default_child_id("A") == "second"

    state.devices["A"] = {"kids": False, "child": None, "last_child": "second"}
    assert state.default_child_id("A") == "second"

    state.devices["A"] = {"kids": True, "child": "gone", "last_child": "also-gone"}
    assert state.default_child_id("A") == "first"

    assert state.default_child_id("never-seen") == "first"

    # Without a profile list the device's existing assignment is all we know.
    state._set_children([])
    state.devices["A"] = {"kids": True, "child": "assigned", "last_child": None}
    assert state.default_child_id("A") == "assigned"

    state.devices["A"] = {"kids": False, "child": None, "last_child": None}
    assert state.default_child_id("A") is None
