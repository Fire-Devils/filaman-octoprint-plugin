# coding=utf-8
import json
import os
import threading
import time

import pytest

from conftest import FilaManSim, gcode, make_plugin
from octoprint_filaman import usage as u


@pytest.fixture
def sim(server):
    s = FilaManSim()
    server.responder = s
    return s


def mk(tmp_path, server, **kw):
    return make_plugin(tmp_path, server, **kw)


def queue_total(p, spool_id=None):
    return sum(e["length_mm"] for e in p._queue.entries() if spool_id in (None, e["spool_id"]))


def start(p, name="part.gcode"):
    p.on_event("PrintStarted", {"name": name})


# ---- hook ---------------------------------------------------------------------------


def test_hook_counts_only_file_commands_during_a_print(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    gcode(p, "M83")
    gcode(p, "G1 E5")  # counting depends only on track_usage + source:file
    assert p._counter.peek() == {0: pytest.approx(5.0)}
    start(p)
    gcode(p, "G1 E1")
    gcode(p, "G1 E2", tags=("source:script",))
    gcode(p, "G1 E4", tags=("source:user",))
    gcode(p, "G1 E8", tags=())
    p.on_gcode_sent(None, "sent", "G1 E16", "", None, None, None)
    gcode(p, "G1 E32", tags=("source:file", "plugin:x"))
    assert p._counter.peek() == {0: pytest.approx(38.0)}


def test_modal_state_follows_non_file_commands(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "M83", tags=("source:script",))  # e.g. a start script
    gcode(p, "G1 E1")
    gcode(p, "G1 E1")
    assert p._counter.peek() == {0: pytest.approx(2.0)}  # still relative


def test_hook_never_raises_and_returns_none(tmp_path):
    p = make_plugin(tmp_path)
    start(p)
    for cmd in (None, "", b"G1 E1\xff", 5, object(), "G1 E" + "9" * 5000, "\x00"):
        for tags in (None, set(), {"source:file"}, "source:file", 5):
            assert p.on_gcode_sent(None, "sent", cmd, "", None, None, tags) is None


def test_hook_does_no_io_and_is_fast(tmp_path, monkeypatch):
    p = make_plugin(tmp_path)
    start(p)
    writes = []
    monkeypatch.setattr(p._ckpt, "write", lambda *a: writes.append(a))
    monkeypatch.setattr(p._queue, "add_many", lambda *a: writes.append(a))
    t0 = time.time()
    for i in range(30000):
        gcode(p, "G1 X%d Y1 E%d.5 F1200" % (i % 100, i))
    assert time.time() - t0 < 5
    assert writes == []


def test_track_usage_off_counts_nothing_but_keeps_modal_state(tmp_path, server, sim):
    p = mk(tmp_path, server, track_usage=False)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "M83")
    gcode(p, "G1 E5")
    assert p._counter.peek() == {}
    p._settings.set(["track_usage"], True)
    p._reload_config()
    start(p)
    gcode(p, "G1 E5")  # modal relative state kept
    assert p._counter.peek() == {0: pytest.approx(5.0)}


# ---- commit -----------------------------------------------------------------------------


def test_print_done_queues_usage_for_selected_spool(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 2)
    start(p, "benchy.gcode")
    gcode(p, "G1 E100")
    p.on_event("PrintDone", {})
    entries = p._queue.entries()
    assert len(entries) == 1
    e = entries[0]
    assert (e["spool_id"], e["tool"], e["length_mm"], e["state"]) == (2, 0, pytest.approx(100.0), "pending")
    assert "benchy.gcode" in e["note"]
    assert p._counter.peek().get(0, 0) == 0
    assert not os.path.exists(p._ckpt.path)  # commit clears the checkpoint
    assert not p._print_active


def test_duplicate_end_events_do_not_double_book(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "G1 E10")
    p.on_event("PrintCancelled", {})
    p.on_event("PrintFailed", {})  # Cancelled also fires Failed
    p.on_event("PrintDone", {})
    assert len(p._queue.entries()) == 1
    assert queue_total(p) == pytest.approx(10.0)


def test_print_end_does_not_switch_counting_off(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "G1 E10")
    p.on_event("PrintFailed", {})
    gcode(p, "M83")
    gcode(p, "G1 E5")  # next job's first lines may arrive before its PrintStarted event
    assert p._counter.peek() == {0: pytest.approx(5.0)}


def test_lines_before_a_late_print_started_event_are_kept(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    gcode(p, "M83")
    gcode(p, "G1 E3")
    gcode(p, "G1 E4")
    start(p)  # event thread is late
    gcode(p, "G1 E1")
    p.on_event("PrintDone", {})
    assert queue_total(p) == pytest.approx(8.0)
    assert p._print_active is False


def test_print_started_does_not_touch_counting_or_modal_state(tmp_path, server, sim):
    p = mk(tmp_path, server, track_usage=False)
    gcode(p, "M83")
    start(p)
    assert p._counter.e_relative is True and p._counter.peek() == {}
    gcode(p, "G1 E5")
    assert p._counter.peek() == {}


def test_pause_commits_and_continues_with_unique_ids(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "M83")
    gcode(p, "G1 E10")
    p.on_event("PrintPaused", {})
    assert queue_total(p) == pytest.approx(10.0)
    gcode(p, "G1 E5")  # after resume
    p.on_event("PrintPaused", {})
    gcode(p, "G1 E1")
    p.on_event("PrintDone", {})
    entries = p._queue.entries()
    assert [round(e["length_mm"], 3) for e in entries] == [10.0, 5.0, 1.0]
    assert len(set(e["id"] for e in entries)) == 3
    assert queue_total(p) == pytest.approx(16.0)


def test_negative_net_is_carried_across_pause_but_dropped_at_end(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "M83")
    gcode(p, "G1 E-2")  # retract right before the pause
    p.on_event("PrintPaused", {})
    assert p._queue.entries() == []
    gcode(p, "G1 E5")
    p.on_event("PrintDone", {})
    assert queue_total(p) == pytest.approx(3.0)
    start(p)
    gcode(p, "G1 E4")
    p.on_event("PrintDone", {})
    assert queue_total(p) == pytest.approx(3.0 + 4.0)


def test_missed_end_event_leftovers_are_booked_with_the_next_end(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "G1 E10")  # end event never arrives
    start(p)
    assert p._counter.peek() == {0: pytest.approx(10.0)}
    p.on_event("PrintDone", {})
    assert queue_total(p) == pytest.approx(10.0)


# ---- modal state: g90 setting, reconnects --------------------------------------------------------


def test_g90_setting_is_read_at_start_and_on_settings_updated(tmp_path, server, sim):
    p = mk(tmp_path, server)
    assert p._counter.g90_influences_extruder is False
    p._settings.global_set_boolean(["feature", "g90InfluencesExtruder"], True)
    gcode(p, "G1 E5")
    gcode(p, "M83")
    p.on_event("SettingsUpdated", {})
    assert p._counter.g90_influences_extruder is True
    assert p._counter.peek() == {0: pytest.approx(5.0)}  # counter state untouched
    assert p._counter.e_relative is True
    gcode(p, "G90")  # now makes E absolute
    assert p._counter.e_relative is False
    p._settings.global_set_boolean(["feature", "g90InfluencesExtruder"], False)
    p.on_event("SettingsUpdated", {})
    assert p._counter.g90_influences_extruder is False


def test_g90_setting_initial_value_from_octoprint_config(tmp_path, server, sim):
    from octoprint.settings import Settings
    p = make_plugin(tmp_path, server)
    p._settings.global_set_boolean(["feature", "g90InfluencesExtruder"], True)
    p._reload_config()
    assert p._counter.g90_influences_extruder is True


@pytest.mark.parametrize("event", ["Connecting", "Disconnected", "PrinterReset"])
def test_reconnect_resets_modal_state_but_not_totals(tmp_path, server, sim, event):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    gcode(p, "M83")
    gcode(p, "G1 E5")
    p.on_event(event, {})
    assert p._counter.e_relative is False and p._counter.e_pos == 0.0
    assert p._counter.peek() == {0: pytest.approx(5.0)}
    start(p)
    gcode(p, "G1 E100")  # absolute again: counts 100, not "100 relative added to stale M83"
    gcode(p, "G1 E101")
    assert p._counter.peek() == {0: pytest.approx(106.0)}


def test_connected_resets_unless_a_print_runs(tmp_path, server, sim):
    p = mk(tmp_path, server)
    gcode(p, "M83")
    p.on_event("Connected", {})
    assert p._counter.e_relative is False
    start(p)
    gcode(p, "M83")
    p.on_event("Connected", {})  # lines of the running job must not be wiped
    assert p._counter.e_relative is True


# ---- shutdown --------------------------------------------------------------------------------------


def test_shutdown_writes_checkpoint_even_without_active_print(tmp_path, server, sim):
    p = mk(tmp_path, server, start_threads=True)
    p.select_spool(0, 1)
    gcode(p, "G1 E21")  # job event not seen yet
    p.on_shutdown()
    assert read_ckpt(p)["entries"][0]["length_mm"] == pytest.approx(21.0)


def test_failed_recovery_is_not_deleted_by_later_flush(tmp_path, server, sim, monkeypatch):
    from octoprint_filaman import usage as u
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "G1 E42")
    p._flush_checkpoint(force=True)
    real = os.replace

    def failing(src, dst, *a, **kw):
        if "usage_queue" in str(dst):
            raise OSError("disk full")
        return real(src, dst, *a, **kw)
    monkeypatch.setattr(u.os, "replace", failing)
    p2 = mk(tmp_path, server)  # recovery fails
    monkeypatch.undo()
    assert p2._queue.entries() == []
    p2._flush_checkpoint(force=True)  # would have removed the file before
    leftovers = [f for f in os.listdir(p2._data_dir) if "recovery" in f]
    assert len(leftovers) == 1
    p3 = mk(tmp_path, server)
    assert queue_total(p3) == pytest.approx(42.0)
    assert not [f for f in os.listdir(p3._data_dir) if "recovery" in f]
    assert len(mk(tmp_path, server)._queue.entries()) == 1


def test_tool_without_spool_is_dropped_with_notice(tmp_path, server, sim):
    p = mk(tmp_path, server, tools=2)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "M83")
    gcode(p, "G1 E10")
    gcode(p, "T1")
    gcode(p, "G1 E7")
    p.on_event("PrintDone", {})
    assert [(e["spool_id"], e["tool"]) for e in p._queue.entries()] == [(1, 0)]
    notices = p._plugin_manager.notices("usage_no_spool")
    assert len(notices) == 1 and notices[0]["data"]["tool"] == 1 and notices[0]["data"]["length_mm"] == 7.0


def test_multi_tool_job_books_each_tool_to_its_spool(tmp_path, server, sim):
    p = mk(tmp_path, server, tools=2)
    p.select_spool(0, 1)
    p.select_spool(1, 3)
    start(p)
    gcode(p, "M83")
    gcode(p, "G1 E10")
    gcode(p, "T1")
    gcode(p, "G1 E20")
    p.on_event("PrintDone", {})
    got = dict((e["tool"], (e["spool_id"], e["length_mm"])) for e in p._queue.entries())
    assert got == {0: (1, pytest.approx(10.0)), 1: (3, pytest.approx(20.0))}


def test_queue_write_failure_keeps_usage_in_memory(tmp_path, server, sim, monkeypatch):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "G1 E10")
    monkeypatch.setattr(u.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("full")))
    p.on_event("PrintDone", {})
    monkeypatch.undo()
    assert p._queue.entries() == []
    assert p._counter.peek() == {0: pytest.approx(10.0)}  # nothing lost
    assert p._plugin_manager.notices("usage_failed")
    p.on_event("PrintDone", {})  # a later retry books it exactly once
    assert queue_total(p) == pytest.approx(10.0)


# ---- spool change mid print ------------------------------------------------------------------


def test_spool_change_mid_print_books_old_spool_first(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "G1 E100")
    assert p.select_spool(0, 2) == (0, None)
    assert [(e["spool_id"], e["length_mm"]) for e in p._queue.entries()] == [(1, pytest.approx(100.0))]
    assert p._counter.peek().get(0, 0) == 0
    gcode(p, "G1 E150")
    p.on_event("PrintDone", {})
    entries = p._queue.entries()
    assert [(e["spool_id"], round(e["length_mm"], 3)) for e in entries] == [(1, 100.0), (2, 50.0)]
    assert len(set(e["id"] for e in entries)) == 2


def test_selecting_same_spool_again_does_nothing(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "G1 E10")
    p.select_spool(0, 1)
    assert p._queue.entries() == []
    assert p._counter.peek() == {0: pytest.approx(10.0)}


def test_deselect_mid_print_books_old_then_later_usage_is_dropped(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "M83")
    gcode(p, "G1 E10")
    p.select_spool(0, None)
    assert queue_total(p, 1) == pytest.approx(10.0)
    gcode(p, "G1 E3")
    p.on_event("PrintDone", {})
    assert queue_total(p) == pytest.approx(10.0)
    assert p._plugin_manager.notices("usage_no_spool")


def test_same_spool_in_two_tools_moves_and_books_old_tool(tmp_path, server, sim):
    p = mk(tmp_path, server, tools=2)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "M83")
    gcode(p, "G1 E10")
    assert p.select_spool(1, 1) == (0, None)
    assert p._selected == {1: 1}
    assert [(e["spool_id"], e["tool"], round(e["length_mm"], 3)) for e in p._queue.entries()] == [(1, 0, 10.0)]
    st = p._build_state()["tools"]
    assert [t["spool_id"] for t in st] == [None, 1]


def test_selection_is_persisted(tmp_path, server, sim):
    p = mk(tmp_path, server, tools=2)
    p.select_spool(0, 1)
    p.select_spool(1, 2)
    p2 = mk(tmp_path, server, tools=2)
    assert p2._selected == {0: 1, 1: 2}


def test_failed_lookup_changes_nothing_and_loses_nothing(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "G1 E10")
    status, payload = p.select_spool(0, 999)
    assert status == 404 and payload["error"]["code"] == "not_found"
    assert p._selected == {0: 1}
    assert p._counter.peek() == {0: pytest.approx(10.0)}
    assert p._queue.entries() == []


def test_concurrent_hook_and_selection_conserve_every_millimetre(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "M83")
    total = 20000
    done = threading.Event()

    def feed():
        for _ in range(total):
            gcode(p, "G1 E1")
        done.set()

    t = threading.Thread(target=feed)
    t.start()
    n = 0
    while not done.is_set() and n < 400:
        p.select_spool(0, 2 if n % 2 == 0 else 1)
        n += 1
    t.join()
    p.on_event("PrintDone", {})
    entries = p._queue.entries()
    assert queue_total(p) == pytest.approx(total)
    assert len(set(e["id"] for e in entries)) == len(entries)
    assert p._counter.peek().get(0, 0) == 0


# ---- checkpoint -----------------------------------------------------------------------------------


def read_ckpt(p):
    with open(p._ckpt.path) as fh:
        return json.load(fh)


def test_checkpoint_is_written_only_when_changed(tmp_path, server, sim, monkeypatch):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    writes = []
    real = p._ckpt.write
    monkeypatch.setattr(p._ckpt, "write", lambda *a: (writes.append(a), real(*a))[1])
    p._flush_checkpoint()
    assert writes == []  # nothing accumulated, nothing dirty
    gcode(p, "G1 E10")
    p._flush_checkpoint()
    assert len(writes) == 1
    p._flush_checkpoint()
    p._flush_checkpoint(force=True)
    assert len(writes) == 1  # unchanged -> no rewrite
    gcode(p, "G1 E12")
    p._flush_checkpoint()
    assert len(writes) == 2
    data = read_ckpt(p)
    assert data["entries"] == [{"tool": 0, "spool_id": 1, "length_mm": pytest.approx(12.0)}]


def test_worker_writes_checkpoint_at_most_every_15_seconds(tmp_path, server, sim, monkeypatch):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    writes = []
    real = p._ckpt.write
    monkeypatch.setattr(p._ckpt, "write", lambda *a: (writes.append(a), real(*a))[1])
    p._refresh_due = time.time() + 1000
    p._ckpt_last_write = time.time()
    gcode(p, "G1 E10")
    p._worker_tick()
    assert writes == []
    p._ckpt_last_write = time.time() - 16
    p._worker_tick()
    assert len(writes) == 1
    p._worker_tick()
    assert len(writes) == 1


def test_crash_mid_print_recovers_checkpoint_once(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "G1 E42")
    p._flush_checkpoint(force=True)
    # --- crash: process is gone, no event, no shutdown ---
    p2 = mk(tmp_path, server)
    assert [(e["spool_id"], round(e["length_mm"], 3)) for e in p2._queue.entries()] == [(1, 42.0)]
    assert not os.path.exists(p2._ckpt.path)
    p3 = mk(tmp_path, server)  # another restart: nothing new
    assert len(p3._queue.entries()) == 1


def test_crash_between_commit_and_checkpoint_removal_does_not_double_count(tmp_path, server, sim, monkeypatch):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "G1 E42")
    p._flush_checkpoint(force=True)
    gcode(p, "G1 E50")
    monkeypatch.setattr(p, "_flush_checkpoint", lambda force=False: None)  # dies before it
    p.on_event("PrintDone", {})
    assert queue_total(p) == pytest.approx(50.0)
    assert os.path.exists(p._ckpt.path)  # stale checkpoint survived
    p2 = mk(tmp_path, server)
    assert queue_total(p2) == pytest.approx(50.0)  # not 92
    assert len(p2._queue.entries()) == 1
    assert not os.path.exists(p2._ckpt.path)


def test_crash_after_commit_sent_and_removed_still_no_double_count(tmp_path, server, sim, monkeypatch):
    p = mk(tmp_path, server)
    p.select_spool(0, 1)
    start(p)
    gcode(p, "G1 E42")
    p._flush_checkpoint(force=True)
    monkeypatch.setattr(p, "_flush_checkpoint", lambda force=False: None)
    p.on_event("PrintDone", {})
    p._sender.run_once()  # booked and removed from the queue
    assert p._queue.entries() == [] and len(sim.consumptions) == 1
    p2 = mk(tmp_path, server)
    assert p2._queue.entries() == []
    assert len(sim.consumptions) == 1


def test_crash_after_spool_change_commit(tmp_path, server, sim, monkeypatch):
    p = mk(tmp_path, server, tools=2)
    p.select_spool(0, 1)
    p.select_spool(1, 2)
    start(p)
    gcode(p, "M83")
    gcode(p, "G1 E10")
    gcode(p, "T1")
    gcode(p, "G1 E20")
    p._flush_checkpoint(force=True)
    monkeypatch.setattr(p, "_flush_checkpoint", lambda force=False: None)
    p.select_spool(0, 3)  # books tool 0 -> spool 1; checkpoint on disk is stale
    p2 = mk(tmp_path, server, tools=2)
    got = sorted((e["spool_id"], e["tool"], round(e["length_mm"], 3)) for e in p2._queue.entries())
    assert got == [(1, 0, 10.0), (2, 1, 20.0)]  # tool 0 once, tool 1 recovered


def test_checkpoint_follows_commit_for_remaining_tools(tmp_path, server, sim):
    p = mk(tmp_path, server, tools=2)
    p.select_spool(0, 1)
    p.select_spool(1, 2)
    start(p)
    gcode(p, "M83")
    gcode(p, "G1 E10")
    gcode(p, "T1")
    gcode(p, "G1 E20")
    p._flush_checkpoint(force=True)
    old_id = read_ckpt(p)["uuid"]
    p.select_spool(0, 3)
    data = read_ckpt(p)
    assert data["uuid"] != old_id
    assert data["entries"] == [{"tool": 1, "spool_id": 2, "length_mm": pytest.approx(20.0)}]


def test_corrupt_checkpoint_at_startup_does_not_block(tmp_path, server, sim):
    p = mk(tmp_path, server)
    with open(p._ckpt.path, "w") as fh:
        fh.write("{garbage")
    p2 = mk(tmp_path, server)
    assert p2._queue.entries() == []
    assert [f for f in os.listdir(p2._data_dir) if "checkpoint.json.corrupt" in f]


def test_shutdown_during_print_keeps_checkpoint(tmp_path, server, sim):
    p = mk(tmp_path, server, start_threads=True)
    try:
        p.select_spool(0, 1)
        start(p)
        gcode(p, "G1 E33")
        p.on_shutdown()
        assert read_ckpt(p)["entries"][0]["length_mm"] == pytest.approx(33.0)
    finally:
        p._stop.set(); p._wake.set()
    p2 = mk(tmp_path, server)
    assert queue_total(p2) == pytest.approx(33.0)


def test_uncertain_entries_after_restart_raise_a_notice(tmp_path, server, sim):
    p = mk(tmp_path, server)
    p._queue.add_many([{"spool_id": 1, "tool": 0, "length_mm": 5.0, "id": "x"}])
    p._queue.claim_next()
    p2 = mk(tmp_path, server)
    assert p2._queue.entries()[0]["state"] == "uncertain"
    assert p2._plugin_manager.notices("usage_uncertain")[0]["data"] == {"spool_id": 1}


# ---- worker thread end to end ------------------------------------------------------------------------


def wait_for(cond, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_worker_books_usage_and_stops_cleanly(tmp_path, server, sim):
    p = mk(tmp_path, server, start_threads=True, autoset_mode="confirm")
    try:
        p.select_spool(0, 1)
        start(p)
        gcode(p, "G1 E1000")
        p.on_event("PrintDone", {})
        assert wait_for(lambda: len(sim.consumptions) == 1)
        spool_id, body = sim.consumptions[0]
        assert spool_id == 1 and body["delta_weight_g"] == pytest.approx(-2.9826, abs=1e-3)
        assert wait_for(lambda: p._queue.entries() == [])
        assert any(m.get("type") == "state" for m in p._plugin_manager.messages)
        assert p._poller is not None  # configured + mode != off
    finally:
        p.on_shutdown()
    assert not p._worker.is_alive()
    assert not (p._poller and p._poller.is_alive())


def test_no_poller_when_off_or_unconfigured(tmp_path, server, sim):
    p = mk(tmp_path, server, start_threads=True)
    try:
        assert p._poller is None
    finally:
        p.on_shutdown()
    p = make_plugin(tmp_path, None, autoset_mode="auto", start_threads=True)
    try:
        assert p._poller is None
    finally:
        p.on_shutdown()
