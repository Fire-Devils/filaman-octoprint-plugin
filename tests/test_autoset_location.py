# coding=utf-8
import pytest

from conftest import FilaManSim, gcode, make_plugin, raw_spool


@pytest.fixture
def sim(server):
    s = FilaManSim()
    server.responder = s
    return s


def mk(tmp_path, server, **kw):
    kw.setdefault("tools", 2)
    return make_plugin(tmp_path, server, **kw)


def configure(p, **settings):
    for k, v in settings.items():
        p._settings.set([k], v)
    p._reload_config()


# ---- autoset ---------------------------------------------------------------------------------


def test_first_poll_only_sets_baseline(tmp_path, server, sim):
    p = mk(tmp_path, server, autoset_mode="auto")
    sim.add_event(7, 2)
    p.poll_autoset_once()
    assert p._autoset_baseline == 7
    assert p._selected == {} and p._suggestion is None


def test_empty_history_baseline_zero_then_first_event_counts(tmp_path, server, sim):
    p = mk(tmp_path, server, autoset_mode="auto")
    p.poll_autoset_once()
    assert p._autoset_baseline == 0
    sim.add_event(1, 2)
    p.poll_autoset_once()
    assert p._selected == {0: 2}


def test_auto_assigns_newest_weighing_to_configured_tool(tmp_path, server, sim):
    p = mk(tmp_path, server, autoset_mode="auto", autoset_tool=1)
    p.poll_autoset_once()
    sim.add_event(5, 1)
    sim.add_event(6, 2)  # newest wins
    p.poll_autoset_once()
    assert p._selected == {1: 2}
    assert p._plugin_manager.notices("autoset_assigned")[0]["data"] == {"tool": 1, "spool_id": 2}
    p.poll_autoset_once()  # nothing new
    assert p._selected == {1: 2}


def test_only_weighing_events_with_device_count(tmp_path, server, sim):
    p = mk(tmp_path, server, autoset_mode="auto")
    p.poll_autoset_once()
    sim.add_event(1, 1, event_type="consumption")
    sim.add_event(2, 1, event_type="measurement", device_id=None)
    sim.add_event(3, None)
    p.poll_autoset_once()
    assert p._selected == {}
    sim.add_event(4, 3, event_type="spool_full")
    p.poll_autoset_once()
    assert p._selected == {0: 3}


def test_device_filter(tmp_path, server, sim):
    p = mk(tmp_path, server, autoset_mode="auto", autoset_device_id="scale-2")
    p.poll_autoset_once()
    sim.add_event(1, 1, device_id="scale-1")
    p.poll_autoset_once()
    assert p._selected == {}
    sim.add_event(2, 2, device_id="scale-2")
    sim.add_event(3, 3, device_id="scale-1")
    p.poll_autoset_once()
    assert p._selected == {0: 2}


def test_same_spool_already_in_tool_gives_no_suggestion(tmp_path, server, sim):
    p = mk(tmp_path, server, autoset_mode="confirm")
    p.select_spool(0, 2)
    p.poll_autoset_once()
    sim.add_event(1, 2)
    p.poll_autoset_once()
    assert p._suggestion is None


def test_confirm_creates_single_replaceable_suggestion(tmp_path, server, sim):
    p = mk(tmp_path, server, autoset_mode="confirm", autoset_tool=1)
    p.poll_autoset_once()
    sim.add_event(1, 2)
    p.poll_autoset_once()
    s1 = dict(p._suggestion)
    assert s1["spool_id"] == 2 and s1["tool"] == 1 and s1["spool"]["id"] == 2 and s1["id"] and s1["expires_at"]
    assert p._selected == {}
    sim.add_event(2, 3)
    p.poll_autoset_once()
    assert p._suggestion["spool_id"] == 3 and p._suggestion["id"] != s1["id"]


def test_auto_during_print_behaves_like_confirm(tmp_path, server, sim):
    p = mk(tmp_path, server, autoset_mode="auto")
    p.poll_autoset_once()
    p.on_event("PrintStarted", {"name": "x"})
    sim.add_event(1, 2)
    p.poll_autoset_once()
    assert p._selected == {} and p._suggestion["spool_id"] == 2
    p.on_event("PrintPaused", {})
    sim.add_event(2, 3)
    p.poll_autoset_once()
    assert p._selected == {} and p._suggestion["spool_id"] == 3  # paused still counts as active
    p.on_event("PrintDone", {})
    sim.add_event(3, 1)
    p.poll_autoset_once()
    assert p._selected == {0: 1}


def test_mode_off_does_nothing(tmp_path, server, sim):
    p = mk(tmp_path, server)
    n = len(server.requests)
    p.poll_autoset_once()
    assert len(server.requests) == n


def test_autoset_tool_missing_on_printer_is_ignored(tmp_path, server, sim):
    p = mk(tmp_path, server, autoset_mode="auto", autoset_tool=5, tools=1)
    p.poll_autoset_once()
    sim.add_event(1, 2)
    p.poll_autoset_once()
    assert p._selected == {} and p._suggestion is None


def test_changing_url_or_key_resets_baseline_and_suggestion(tmp_path, server, sim, second_server):
    p = mk(tmp_path, server, autoset_mode="confirm")
    sim.add_event(4, 1)
    p.poll_autoset_once()
    assert p._autoset_baseline == 4
    sim.add_event(5, 2)
    p.poll_autoset_once()
    assert p._suggestion is not None
    p.on_settings_save({"autoset_interval": 7})  # unrelated: keeps the baseline
    assert p._autoset_baseline == 5 and p._suggestion is not None
    p.on_settings_save({"api_key": "another-key"})
    assert p._autoset_baseline is None and p._suggestion is None
    p.poll_autoset_once()
    assert p._autoset_baseline == 5
    p.on_settings_save({"url": second_server.url})
    assert p._autoset_baseline is None
    p.on_settings_save({"verify_tls": False})
    assert p._autoset_baseline is None


def test_poll_errors_propagate_to_loop_but_keep_baseline(tmp_path, server, sim):
    p = mk(tmp_path, server, autoset_mode="auto")
    sim.add_event(4, 1)
    p.poll_autoset_once()
    server.responder = lambda r: ("json", 500, {})
    with pytest.raises(Exception):
        p.poll_autoset_once()
    assert p._autoset_baseline == 4


def test_old_event_ids_are_not_replayed(tmp_path, server, sim):
    p = mk(tmp_path, server, autoset_mode="auto")
    sim.add_event(10, 1)
    p.poll_autoset_once()
    sim.add_event(9, 2)  # older id appears later: ignored
    p.poll_autoset_once()
    assert p._selected == {}


# ---- location -----------------------------------------------------------------------------------


def run_tasks(p):
    while p._tasks:
        p._tasks.popleft()()


def test_select_moves_spool_and_deselect_moves_back(tmp_path, server, sim):
    sim.spools[1]["location_id"] = 1
    p = mk(tmp_path, server, location_id=2)
    p.select_spool(0, 1)
    assert sim.spools[1]["location_id"] == 1  # network runs in the worker, not inline
    run_tasks(p)
    assert sim.moves == [(1, 2)] and p._prev_loc == {1: 1}
    p.select_spool(0, None)
    run_tasks(p)
    assert sim.moves == [(1, 2), (1, 1)] and p._prev_loc == {}


def test_replacing_a_spool_moves_old_back_and_new_in(tmp_path, server, sim):
    sim.spools[1]["location_id"] = 1
    sim.spools[2]["location_id"] = None
    p = mk(tmp_path, server, location_id=2)
    p.select_spool(0, 1); run_tasks(p)
    p.select_spool(0, 2); run_tasks(p)
    assert sim.moves == [(1, 2), (1, 1), (2, 2)]
    p.select_spool(0, None); run_tasks(p)
    assert sim.moves[-1] == (2, None)  # back to "no location"


def test_no_move_when_already_there_and_nothing_to_restore(tmp_path, server, sim):
    sim.spools[1]["location_id"] = 2
    p = mk(tmp_path, server, location_id=2)
    p.select_spool(0, 1); run_tasks(p)
    p.select_spool(0, None); run_tasks(p)
    assert sim.moves == [] and p._prev_loc == {}


def test_not_restored_when_user_moved_it_elsewhere(tmp_path, server, sim):
    sim.spools[1]["location_id"] = 1
    p = mk(tmp_path, server, location_id=2)
    p.select_spool(0, 1); run_tasks(p)
    sim.spools[1]["location_id"] = 1 + 1 + 1  # someone moved it to location 3
    p.select_spool(0, None); run_tasks(p)
    assert sim.moves == [(1, 2)] and p._prev_loc == {}


def test_restore_location_off(tmp_path, server, sim):
    sim.spools[1]["location_id"] = 1
    p = mk(tmp_path, server, location_id=2, restore_location=False)
    p.select_spool(0, 1); run_tasks(p)
    p.select_spool(0, None); run_tasks(p)
    assert sim.moves == [(1, 2)]


def test_no_location_configured_no_moves(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1); run_tasks(p)
    p.select_spool(0, None); run_tasks(p)
    assert sim.moves == []


def test_move_failure_never_blocks_selection_and_shows_notice(tmp_path, server, sim):
    sim.fail_moves = True
    sim.spools[1]["location_id"] = 1
    p = mk(tmp_path, server, location_id=2)
    assert p.select_spool(0, 1) == (0, None)
    run_tasks(p)
    assert p._selected == {0: 1}
    n = p._plugin_manager.notices("move_failed")
    assert len(n) == 1 and n[0]["data"]["spool_id"] == 1


def test_previous_location_survives_restart(tmp_path, server, sim):
    sim.spools[1]["location_id"] = 1
    p = mk(tmp_path, server, location_id=2)
    p.select_spool(0, 1); run_tasks(p)
    p2 = mk(tmp_path, server, location_id=2)
    assert p2._prev_loc == {1: 1}
    p2.select_spool(0, None); run_tasks(p2)
    assert sim.moves[-1] == (1, 1)


def test_moving_spool_between_tools_does_not_move_it(tmp_path, server, sim):
    sim.spools[1]["location_id"] = 1
    p = mk(tmp_path, server, location_id=2)
    p.select_spool(0, 1); run_tasks(p)
    p.select_spool(1, 1); run_tasks(p)
    assert sim.moves == [(1, 2)] and p._prev_loc == {1: 1}


def test_corrupt_prev_location_file_is_ignored(tmp_path, server, sim):
    p = mk(tmp_path, server)
    with open(p._prev_loc_path(), "w") as fh:
        fh.write("{nope")
    assert mk(tmp_path, server)._prev_loc == {}


# ---- baseline lifecycle, single poller -------------------------------------------------------------


def test_switching_autoset_off_and_on_sets_a_new_baseline(tmp_path, server, sim):
    p = mk(tmp_path, server, autoset_mode="auto")
    p.poll_autoset_once()
    assert p._autoset_baseline == 0
    configure(p, autoset_mode="off")
    assert p._autoset_baseline is None
    sim.add_event(1, 2)  # weighed while autoset was off
    configure(p, autoset_mode="auto")
    p.poll_autoset_once()
    assert p._selected == {} and p._autoset_baseline == 1
    sim.add_event(2, 3)
    p.poll_autoset_once()
    assert p._selected == {0: 3}


def test_unconfigured_resets_baseline(tmp_path, server, sim):
    p = mk(tmp_path, server, autoset_mode="confirm")
    p.poll_autoset_once()
    configure(p, url="")
    assert p._autoset_baseline is None


def test_poll_gap_longer_than_ten_minutes_sets_a_new_baseline(tmp_path, server, sim, monkeypatch):
    import octoprint_filaman as m
    p = mk(tmp_path, server, autoset_mode="auto")
    now = [1000.0]
    monkeypatch.setattr(m.time, "time", lambda: now[0])
    p.poll_autoset_once()
    now[0] += 599
    sim.add_event(1, 2)
    p.poll_autoset_once()
    assert p._selected == {0: 2}  # short gap: normal
    p.select_spool(0, None)
    now[0] += 5
    p.poll_autoset_once()
    now[0] += 601  # FilaMan unreachable for > 10 min, then back
    sim.add_event(2, 3)
    p.poll_autoset_once()
    assert p._selected == {} and p._autoset_baseline == 2
    now[0] += 5
    sim.add_event(3, 1)
    p.poll_autoset_once()
    assert p._selected == {0: 1}


def test_failed_polls_do_not_refresh_the_gap_clock(tmp_path, server, sim, monkeypatch):
    import octoprint_filaman as m
    p = mk(tmp_path, server, autoset_mode="auto")
    now = [1000.0]
    monkeypatch.setattr(m.time, "time", lambda: now[0])
    p.poll_autoset_once()
    good = server.responder
    server.responder = lambda r: ("json", 500, {})
    for _ in range(5):
        now[0] += 200
        with pytest.raises(Exception):
            p.poll_autoset_once()
    server.responder = good
    sim.add_event(1, 2)
    p.poll_autoset_once()
    assert p._selected == {} and p._autoset_baseline == 1


def test_stopped_poll_does_not_touch_state(tmp_path, server, sim):
    import threading
    p = mk(tmp_path, server, autoset_mode="auto")
    stop = threading.Event()
    stop.set()
    p.poll_autoset_once(stop)
    assert p._autoset_baseline is None


def test_quick_off_on_never_runs_two_pollers_at_once(tmp_path, server, sim):
    import threading, time
    p = mk(tmp_path, server, autoset_mode="confirm", start_threads=True)
    active, peak, lock = [0], [0], threading.Lock()

    def slow_poll(stop=None):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.15)
        with lock:
            active[0] -= 1
    p.poll_autoset_once = slow_poll
    try:
        for _ in range(5):
            configure(p, autoset_mode="off")
            configure(p, autoset_mode="confirm")
            time.sleep(0.02)
        time.sleep(0.6)
        assert peak[0] == 1
    finally:
        p.on_shutdown()
