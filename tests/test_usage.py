# coding=utf-8
import json
import os

import pytest

from octoprint_filaman import client as fc
from octoprint_filaman import usage as u
from octoprint_filaman.client import FilaManClient, NotSent, Rejected, Uncertain

from conftest import free_port


class Clock(object):
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def item(spool_id=1, tool=0, length=1000.0, **kw):
    d = {"spool_id": spool_id, "tool": tool, "length_mm": length}
    d.update(kw)
    return d


@pytest.fixture
def qpath(tmp_path):
    return str(tmp_path / "usage_queue.json")


def disk(path):
    with open(path) as fh:
        return json.load(fh)


# ---- queue basics + persistence ---------------------------------------------------


def test_add_persists_and_reloads(qpath):
    q = u.UsageQueue(qpath)
    added = q.add_many([item(1, 0, 10.0), item(2, 1, 20.0, note="x")])
    assert len(added) == 2
    q2 = u.UsageQueue(qpath)
    assert [(e["spool_id"], e["tool"], e["length_mm"], e["state"]) for e in q2.entries()] == [
        (1, 0, 10.0, "pending"), (2, 1, 20.0, "pending")]
    assert q2.pending_count() == 2


def test_entry_fields(qpath):
    q = u.UsageQueue(qpath)
    e = q.add_many([item()])[0]
    assert set(e) == {"id", "spool_id", "tool", "length_mm", "created_at", "note", "state", "attempts", "next_try", "error"}
    assert e["created_at"].endswith("+00:00")


def test_add_is_atomic_when_one_item_invalid(qpath):
    q = u.UsageQueue(qpath)
    with pytest.raises(ValueError):
        q.add_many([item(), item(length=float("nan"))])
    assert q.entries() == []
    assert not os.path.exists(qpath)


@pytest.mark.parametrize("length", [0, -1, float("nan"), float("inf"), "x", None])
def test_invalid_length_rejected(qpath, length):
    q = u.UsageQueue(qpath)
    with pytest.raises(Exception):
        q.add_many([item(length=length)])


def test_known_ids_ignored(qpath):
    q = u.UsageQueue(qpath)
    assert len(q.add_many([item(id="a")])) == 1
    assert q.add_many([item(id="a")]) == []
    assert len(q.entries()) == 1


def test_ids_remembered_after_done_and_discard_and_across_restart(qpath):
    q = u.UsageQueue(qpath)
    q.add_many([item(id="a"), item(id="b")])
    q.claim_next()
    q.mark_done("a")
    q.discard("b")
    assert q.entries() == []
    assert q.add_many([item(id="a"), item(id="b")]) == []
    q2 = u.UsageQueue(qpath)
    assert q2.add_many([item(id="a"), item(id="b")]) == []


def test_seen_ids_bounded(qpath):
    q = u.UsageQueue(qpath)
    for i in range(u.MAX_SEEN_IDS + 20):
        q.add_many([item(id="i%d" % i)])
        q.claim_next()
        q.mark_done("i%d" % i)
    assert len(disk(qpath)["seen_ids"]) == u.MAX_SEEN_IDS


# ---- state machine --------------------------------------------------------------------


def test_claim_persists_sending_before_returning(qpath):
    q = u.UsageQueue(qpath)
    q.add_many([item(id="a")])
    e = q.claim_next()
    assert e["state"] == "sending" and e["attempts"] == 1
    assert disk(qpath)["entries"][0]["state"] == "sending"
    assert q.claim_next() is None  # sending is not claimable again


def test_claim_respects_next_try_and_order(qpath):
    clock = Clock()
    q = u.UsageQueue(qpath, clock=clock)
    q.add_many([item(id="a"), item(id="b")])
    a = q.claim_next()
    q.mark_pending(a["id"], "err")
    b = q.claim_next()
    assert b["id"] == "b"  # a is backing off
    assert q.claim_next() is None
    clock.t += 5.0
    assert q.claim_next()["id"] == "a"


def test_backoff_doubles_to_cap(qpath):
    clock = Clock()
    q = u.UsageQueue(qpath, clock=clock)
    q.add_many([item(id="a")])
    delays = []
    for _ in range(9):
        e = q.claim_next(clock.t)
        q.mark_pending("a", "x")
        delays.append(q.get("a")["next_try"] - clock.t)
        clock.t += 1000
    assert delays == [5, 10, 20, 40, 80, 160, 300, 300, 300]


def test_next_due_in(qpath):
    clock = Clock()
    q = u.UsageQueue(qpath, clock=clock)
    assert q.next_due_in() is None
    q.add_many([item(id="a")])
    assert q.next_due_in() == 0
    q.claim_next()
    q.mark_pending("a")
    assert q.next_due_in() == pytest.approx(5.0)


def test_failed_and_uncertain_never_claimed(qpath):
    q = u.UsageQueue(qpath)
    q.add_many([item(id="a"), item(id="b")])
    q.claim_next(); q.mark_failed("a", "http_400")
    q.claim_next(); q.mark_uncertain("b", "timeout")
    assert q.claim_next(1e12) is None
    assert q.pending_count() == 0


def test_retry_and_discard(qpath):
    q = u.UsageQueue(qpath)
    q.add_many([item(id="a"), item(id="b")])
    q.claim_next(); q.mark_failed("a", "e")
    q.retry("a")
    e = q.get("a")
    assert (e["state"], e["attempts"], e["error"], e["next_try"]) == ("pending", 0, None, 0.0)
    q.discard("b")
    assert [x["id"] for x in q.entries()] == ["a"]
    with pytest.raises(u.UnknownEntry):
        q.retry("nope")
    with pytest.raises(u.UnknownEntry):
        q.discard("nope")


def test_retry_discard_refused_while_sending(qpath):
    q = u.UsageQueue(qpath)
    q.add_many([item(id="a")])
    q.claim_next()
    with pytest.raises(u.EntryBusy):
        q.retry("a")
    with pytest.raises(u.EntryBusy):
        q.discard("a")
    assert q.get("a")["state"] == "sending"


# ---- crash simulation ------------------------------------------------------------------


def test_crash_while_sending_becomes_uncertain_and_is_not_resent(qpath):
    q = u.UsageQueue(qpath)
    q.add_many([item(id="a")])
    q.claim_next()  # POST in flight ... process dies here
    q2 = u.UsageQueue(qpath)
    e = q2.entries()[0]
    assert e["state"] == "uncertain" and q2.recovered_uncertain == 1
    assert q2.claim_next(1e12) is None
    assert disk(qpath)["entries"][0]["state"] == "uncertain"  # persisted
    q3 = u.UsageQueue(qpath)
    assert q3.entries()[0]["state"] == "uncertain" and q3.recovered_uncertain == 0


def test_write_failure_leaves_file_and_memory_untouched(qpath, monkeypatch):
    q = u.UsageQueue(qpath)
    q.add_many([item(id="a")])
    before = open(qpath, "rb").read()

    def boom(*a, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(u.os, "replace", boom)
    with pytest.raises(OSError):
        q.claim_next()
    with pytest.raises(OSError):
        q.add_many([item(id="b")])
    monkeypatch.undo()
    assert open(qpath, "rb").read() == before
    assert q.get("a")["state"] == "pending"  # in memory too
    assert len(q.entries()) == 1
    assert not [f for f in os.listdir(os.path.dirname(qpath)) if ".tmp" in f]


def test_stale_tmp_file_from_killed_writer_is_ignored(qpath):
    q = u.UsageQueue(qpath)
    q.add_many([item(id="a")])
    with open(qpath + ".tmp-1-2", "w") as fh:
        fh.write('{"entries": [tru')  # half written
    q2 = u.UsageQueue(qpath)
    assert [e["id"] for e in q2.entries()] == ["a"]


def test_sender_does_not_post_if_sending_cannot_be_persisted(qpath, monkeypatch):
    q = u.UsageQueue(qpath)
    q.add_many([item(id="a")])
    posts = []

    class C(object):
        def get_spool(self, i):
            return {"id": i}

        def post_consumption(self, *a):
            posts.append(a)

    s = u.UsageSender(q, lambda: C())
    monkeypatch.setattr(u.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("ro fs")))
    assert s.run_once() == 0
    assert posts == []
    monkeypatch.undo()
    assert s.run_once() == 1
    assert len(posts) == 1


# ---- corrupt file ---------------------------------------------------------------------


@pytest.mark.parametrize("content", [b"", b"{not json", b"[]", b'{"entries": 5}', b"\xff\xfe\x00"])
def test_corrupt_file_is_renamed_not_overwritten(qpath, content):
    with open(qpath, "wb") as fh:
        fh.write(content)
    q = u.UsageQueue(qpath, clock=lambda: 1234567890)
    assert q.entries() == []
    assert q.quarantined and q.quarantined.endswith(".corrupt-1234567890")
    assert open(q.quarantined, "rb").read() == content
    assert not os.path.exists(qpath)  # nothing written over it
    q.add_many([item(id="n")])  # and the queue keeps working
    assert os.path.exists(qpath)
    assert open(q.quarantined, "rb").read() == content


def test_corrupt_names_do_not_collide(qpath):
    for _ in range(2):
        with open(qpath, "wb") as fh:
            fh.write(b"{bad")
        u.UsageQueue(qpath, clock=lambda: 5)
    assert len([f for f in os.listdir(os.path.dirname(qpath)) if "corrupt" in f]) == 2


def test_partially_malformed_entries_keep_valid_ones_and_preserve_original(qpath):
    good = {"id": "g", "spool_id": 1, "tool": 0, "length_mm": 5.0, "state": "pending"}
    bad = {"id": "b", "spool_id": "x", "tool": 0, "length_mm": 5.0, "state": "pending"}
    original = json.dumps({"entries": [good, bad]}).encode()
    with open(qpath, "wb") as fh:
        fh.write(original)
    q = u.UsageQueue(qpath)
    assert [e["id"] for e in q.entries()] == ["g"]
    assert open(q.quarantined, "rb").read() == original
    assert disk(qpath)["entries"][0]["id"] == "g"


def test_old_style_entries_get_defaults(qpath):
    with open(qpath, "w") as fh:
        json.dump({"entries": [{"id": "g", "spool_id": 1, "tool": 0, "length_mm": 5.0, "state": "pending"}]}, fh)
    e = u.UsageQueue(qpath).entries()[0]
    assert e["attempts"] == 0 and e["next_try"] == 0.0 and e["error"] is None


# ---- checkpoint --------------------------------------------------------------------------


@pytest.fixture
def stores(tmp_path):
    q = u.UsageQueue(str(tmp_path / "q.json"))
    c = u.CheckpointStore(str(tmp_path / "ckpt.json"))
    return q, c


def test_checkpoint_roundtrip_and_clear(stores):
    _q, c = stores
    assert c.read() is None
    c.write("abc", [{"tool": 0, "spool_id": 1, "length_mm": 5.0}])
    assert c.read() == ("abc", [{"tool": 0, "spool_id": 1, "length_mm": 5.0}])
    c.clear()
    assert c.read() is None
    c.clear()  # idempotent


def test_recover_converts_and_deletes(stores):
    q, c = stores
    c.write("abc", [{"tool": 0, "spool_id": 1, "length_mm": 5.0}, {"tool": 1, "spool_id": 2, "length_mm": 7.0}])
    added = u.recover_checkpoint(c, q)
    assert sorted(e["id"] for e in added) == ["abc-t0", "abc-t1"]
    assert c.read() is None
    assert q.pending_count() == 2


def test_recover_twice_does_not_double_count(stores):
    q, c = stores
    entries = [{"tool": 0, "spool_id": 1, "length_mm": 5.0}]
    c.write("abc", entries)
    u.recover_checkpoint(c, q)
    c.write("abc", entries)  # the same checkpoint reappears
    assert u.recover_checkpoint(c, q) == []
    assert len(q.entries()) == 1


def test_crash_after_queue_add_before_checkpoint_removal(stores, tmp_path):
    """Entries were queued (commit) but the checkpoint file survived the crash."""
    q, c = stores
    c.write("abc", [{"tool": 0, "spool_id": 1, "length_mm": 5.0}])
    q.add_many([item(1, 0, 6.0, id=u.entry_id_for("abc", 0))])  # commit: slightly newer value
    q2 = u.UsageQueue(q.path)
    assert u.recover_checkpoint(c, q2) == []
    assert [e["length_mm"] for e in q2.entries()] == [6.0]
    assert c.read() is None


def test_crash_after_entry_was_sent_and_removed(stores):
    """Even when the entry was already booked and removed, the leftover checkpoint is ignored."""
    q, c = stores
    c.write("abc", [{"tool": 0, "spool_id": 1, "length_mm": 5.0}])
    q.add_many([item(1, 0, 5.0, id="abc-t0")])
    q.claim_next()
    q.mark_done("abc-t0")
    q2 = u.UsageQueue(q.path)
    assert u.recover_checkpoint(c, q2) == []
    assert q2.entries() == []
    assert c.read() is None


def test_recover_partial_known_ids(stores):
    q, c = stores
    c.write("abc", [{"tool": 0, "spool_id": 1, "length_mm": 5.0}, {"tool": 1, "spool_id": 2, "length_mm": 7.0}])
    q.add_many([item(1, 0, 5.0, id="abc-t0")])
    added = u.recover_checkpoint(c, q)
    assert [e["id"] for e in added] == ["abc-t1"]


def test_recover_keeps_checkpoint_when_queue_write_fails(stores, monkeypatch):
    q, c = stores
    c.write("abc", [{"tool": 0, "spool_id": 1, "length_mm": 5.0}])
    monkeypatch.setattr(u.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("x")))
    with pytest.raises(OSError):
        u.recover_checkpoint(c, q)
    monkeypatch.undo()
    assert c.read() is not None  # still there for the next start
    assert q.entries() == []
    assert len(u.recover_checkpoint(c, q)) == 1


def test_corrupt_checkpoint_is_quarantined(stores):
    q, c = stores
    with open(c.path, "wb") as fh:
        fh.write(b"{oops")
    assert u.recover_checkpoint(c, q) == []
    assert not os.path.exists(c.path)
    assert [f for f in os.listdir(os.path.dirname(c.path)) if "ckpt.json.corrupt" in f]


def test_invalid_checkpoint_entries_ignored(stores):
    q, c = stores
    c.write("abc", [
        {"tool": 0, "spool_id": 1, "length_mm": -5.0},
        {"tool": 0, "spool_id": 1, "length_mm": float("nan")},
        {"tool": 0, "spool_id": "1", "length_mm": 5.0},
        {"tool": -1, "spool_id": 1, "length_mm": 5.0},
        "junk",
        {"tool": 2, "spool_id": 3, "length_mm": 9.0},
    ])
    added = u.recover_checkpoint(c, q)
    assert [e["id"] for e in added] == ["abc-t2"]


def test_atomic_write_json_leaves_no_tmp(tmp_path):
    p = str(tmp_path / "f.json")
    u.atomic_write_json(p, {"a": 1})
    u.atomic_write_json(p, {"a": 2})
    assert json.load(open(p)) == {"a": 2}
    assert os.listdir(str(tmp_path)) == ["f.json"]


# ---- sender ------------------------------------------------------------------------------


class FakeClient(object):
    def __init__(self, qpath=None):
        self.qpath = qpath
        self.spool = {"id": 1, "filament": {"diameter_mm": 1.75, "density_g_cm3": 1.24}}
        self.get_error = None
        self.post_error = None
        self.posts = []
        self.state_at_post = []

    def get_spool(self, spool_id):
        if self.get_error:
            raise self.get_error
        return self.spool

    def post_consumption(self, spool_id, delta, event_at, note):
        if self.qpath:
            self.state_at_post.append([e["state"] for e in disk(self.qpath)["entries"]])
        self.posts.append((spool_id, delta, event_at, note))
        if self.post_error:
            raise self.post_error


def make_sender(qpath, client, clock=None, events=None):
    clock = clock or Clock()
    q = u.UsageQueue(qpath, clock=clock)
    ev = events if events is not None else []
    s = u.UsageSender(q, lambda: client, lambda k, e, err: ev.append((k, e["id"], err)), clock=clock)
    return q, s, clock, ev


def test_success_books_negative_weight_and_removes(qpath):
    c = FakeClient(qpath)
    q, s, _clk, ev = make_sender(qpath, c)
    q.add_many([item(1, 0, 1000.0, id="a", note="job")])
    assert s.run_once() == 1
    spool_id, delta, event_at, note = c.posts[0]
    assert spool_id == 1 and note == "job" and event_at.endswith("+00:00")
    assert delta == pytest.approx(-2.9826, abs=1e-3)
    assert q.entries() == []
    assert ev == [("done", "a", None)]


def test_sending_is_persisted_before_the_post(qpath):
    c = FakeClient(qpath)
    q, s, _clk, _ev = make_sender(qpath, c)
    q.add_many([item(id="a")])
    s.run_once()
    assert c.state_at_post == [["sending"]]


def test_weight_uses_spool_density_and_diameter_with_fallbacks(qpath):
    c = FakeClient()
    c.spool = {"id": 1, "filament": {"diameter_mm": 2.85, "density_g_cm3": 1.0}}
    q, s, *_ = make_sender(qpath, c)
    q.add_many([item(length=100.0)])
    s.run_once()
    import math
    assert c.posts[0][1] == pytest.approx(-(math.pi * 1.425 ** 2 * 100 / 1000))
    for filament in (None, {}, {"diameter_mm": None, "density_g_cm3": None},
                     {"diameter_mm": 0, "density_g_cm3": -1}, {"diameter_mm": float("nan")}):
        c.posts[:] = []
        c.spool = {"id": 1, "filament": filament}
        q.add_many([item(length=100.0)])
        s.run_once()
        assert c.posts[0][1] == pytest.approx(-(math.pi * 0.875 ** 2 * 100 / 1000) * 1.24)


def test_not_sent_goes_pending_with_backoff_and_pauses_loop(qpath):
    c = FakeClient()
    c.post_error = NotSent("down")
    q, s, clk, _ev = make_sender(qpath, c)
    q.add_many([item(id="a"), item(id="b")])
    assert s.run_once() == 1  # stops after the first network failure
    a = q.get("a")
    assert a["state"] == "pending" and a["error"] == "down" and a["next_try"] == clk.t + 5
    assert q.get("b")["state"] == "pending" and q.get("b")["attempts"] == 0
    assert s.run_once() == 1  # b is tried now (a still backing off)
    assert len(c.posts) == 2


@pytest.mark.parametrize("status", [401, 403, 429])
def test_auth_and_rate_limit_stay_pending(qpath, status):
    c = FakeClient()
    c.post_error = Rejected("x", status=status)
    q, s, *_ = make_sender(qpath, c)
    q.add_many([item(id="a")])
    s.run_once()
    e = q.get("a")
    assert e["state"] == "pending" and e["error"] == "http_%d" % status


@pytest.mark.parametrize("status", [400, 404, 409, 422, 301, 302, 308])
def test_other_4xx_and_3xx_fail(qpath, status):
    c = FakeClient()
    c.post_error = Rejected("x", status=status)
    q, s, _c, ev = make_sender(qpath, c)
    q.add_many([item(id="a")])
    s.run_once()
    assert q.get("a")["state"] == "failed" and q.get("a")["error"] == "http_%d" % status
    assert ev == [("failed", "a", "http_%d" % status)]
    s.run_once(); s.run_once()
    assert len(c.posts) == 1  # not retried


@pytest.mark.parametrize("err,expected", [(Uncertain("read timeout"), "read timeout"), (Uncertain("x", status=502), "http_502")])
def test_uncertain_is_never_resent_automatically(qpath, err, expected):
    c = FakeClient()
    c.post_error = err
    q, s, clk, ev = make_sender(qpath, c)
    q.add_many([item(id="a")])
    s.run_once()
    assert q.get("a")["state"] == "uncertain" and q.get("a")["error"] == expected
    assert ev == [("uncertain", "a", expected)]
    clk.t += 10 ** 6
    for _ in range(3):
        s.run_once()
    assert len(c.posts) == 1
    q2 = u.UsageQueue(qpath)  # and not after a restart either
    assert q2.get("a")["state"] == "uncertain"


def test_unexpected_exception_during_post_is_uncertain(qpath):
    c = FakeClient()
    c.post_error = RuntimeError("bug")
    q, s, *_ = make_sender(qpath, c)
    q.add_many([item(id="a")])
    s.run_once()
    assert q.get("a")["state"] == "uncertain"


@pytest.mark.parametrize("err", [NotSent("x"), Rejected("x", status=401), Rejected("x", status=403),
                                 Uncertain("x"), Uncertain("x", status=500), fc.InvalidResponse("x")])
def test_failed_spool_fetch_is_always_not_sent(qpath, err):
    c = FakeClient()
    c.get_error = err
    q, s, *_ = make_sender(qpath, c)
    q.add_many([item(id="a")])
    s.run_once()
    assert c.posts == []
    assert q.get("a")["state"] == "pending"


def test_deleted_spool_404_fails_the_entry_without_posting(qpath):
    c = FakeClient()
    c.get_error = Rejected("gone", status=404)
    q, s, _clk, ev = make_sender(qpath, c)
    q.add_many([item(id="a")])
    s.run_once()
    assert c.posts == []
    assert q.get("a")["state"] == "failed" and q.get("a")["error"] == "http_404"
    assert ev == [("failed", "a", "http_404")]
    s.run_once()
    assert c.get_error and c.posts == []


def test_old_entry_is_sent_with_its_original_event_at(qpath):
    c = FakeClient()
    q, s, *_ = make_sender(qpath, c)
    q.add_many([item(id="a", created_at="2020-05-05T05:05:05.000+00:00")])
    s.run_once()
    assert c.posts[0][2] == "2020-05-05T05:05:05.000+00:00"


def test_retry_of_uncertain_entry_keeps_original_event_at(qpath):
    c = FakeClient()
    c.post_error = Uncertain("read timeout")
    q, s, *_ = make_sender(qpath, c)
    q.add_many([item(id="a", created_at="2020-05-05T05:05:05.000+00:00")])
    s.run_once()
    c.post_error = None
    q.retry("a")
    s.run_once()
    assert [p[2] for p in c.posts] == ["2020-05-05T05:05:05.000+00:00"] * 2 and q.entries() == []


def test_recover_all_preserves_checkpoint_when_recovery_fails(tmp_path, monkeypatch):
    q = u.UsageQueue(str(tmp_path / "q.json"))
    path = str(tmp_path / "checkpoint.json")
    c = u.CheckpointStore(path)
    c.write("abc", [{"tool": 0, "spool_id": 1, "length_mm": 5.0}])
    monkeypatch.setattr(u.os, "replace", real_replace_failing_for(q.path))
    assert u.recover_all(path, q, clock=lambda: 77) == []
    monkeypatch.undo()
    assert not os.path.exists(path)  # a later flush cannot touch it
    assert os.path.exists(path + ".recovery-77")
    # next start: retried and converted exactly once
    added = u.recover_all(path, q)
    assert [e["id"] for e in added] == ["abc-t0"]
    assert not os.path.exists(path + ".recovery-77")
    assert u.recover_all(path, q) == []


def real_replace_failing_for(queue_path):
    real = os.replace

    def fake(src, dst, *a, **kw):
        if str(dst) == queue_path:
            raise OSError("disk full")
        return real(src, dst, *a, **kw)
    return fake


def test_unconfigured_client_keeps_entry_pending(qpath):
    q = u.UsageQueue(qpath)
    s = u.UsageSender(q, lambda: None)
    q.add_many([item(id="a")])
    s.run_once()
    assert q.get("a")["state"] == "pending"


def test_tiny_but_valid_length_is_sent(qpath):
    c = FakeClient()
    q, s, *_ = make_sender(qpath, c)
    q.add_many([item(length=1e-6)])
    s.run_once()
    assert len(c.posts) == 1 and c.posts[0][1] < 0


def test_failing_persist_after_post_leaves_sending_on_disk(qpath, monkeypatch):
    c = FakeClient()
    q, s, *_ = make_sender(qpath, c)
    q.add_many([item(id="a")])

    real_post = c.post_consumption

    def post_then_break_disk(*a):
        real_post(*a)
        monkeypatch.setattr(u.os, "replace", lambda *x: (_ for _ in ()).throw(OSError("gone")))
    c.post_consumption = post_then_break_disk
    s.run_once()
    monkeypatch.undo()
    assert len(c.posts) == 1
    q2 = u.UsageQueue(qpath)  # restart: must be uncertain, never pending
    assert q2.get("a")["state"] == "uncertain"


def test_current_id_visible_while_sending(qpath):
    seen = []
    c = FakeClient()
    q, s, *_ = make_sender(qpath, c)
    c.post_consumption = lambda *a: seen.append(s.current_id)
    q.add_many([item(id="a")])
    s.run_once()
    assert seen == ["a"] and s.current_id is None


# ---- sender against a real server --------------------------------------------------------------


def real_sender(qpath, server, **kw):
    q = u.UsageQueue(qpath)
    cl = FilaManClient(server.url, "k", timeout=(1, 0.6))
    s = u.UsageSender(q, lambda: cl)
    return q, s


def spool_then(post_action):
    def responder(req):
        if req["method"] == "GET":
            return ("json", 200, {"id": 1, "filament": {"diameter_mm": 1.75, "density_g_cm3": 1.24}})
        return post_action(req)
    return responder


def test_real_server_success(qpath, server):
    server.responder = spool_then(lambda r: ("json", 201, {"id": 5}))
    q, s = real_sender(qpath, server)
    q.add_many([item(id="a", length=1000.0)])
    s.run_once()
    posts = [r for r in server.requests if r["method"] == "POST"]
    assert len(posts) == 1 and posts[0]["json"]["delta_weight_g"] < 0
    assert q.entries() == []


def test_real_server_dropped_connection_is_uncertain_and_posted_once(qpath, server):
    server.responder = spool_then(lambda r: ("drop",))
    q, s = real_sender(qpath, server)
    q.add_many([item(id="a")])
    s.run_once(); s.run_once()
    assert len([r for r in server.requests if r["method"] == "POST"]) == 1
    assert q.get("a")["state"] == "uncertain"


def test_real_server_timeout_is_uncertain(qpath, server):
    server.responder = spool_then(lambda r: ("sleep", 1.5))
    q, s = real_sender(qpath, server)
    q.add_many([item(id="a")])
    s.run_once()
    assert q.get("a")["state"] == "uncertain"


def test_real_server_refused_is_pending(qpath):
    q = u.UsageQueue(qpath)
    cl = FilaManClient("http://127.0.0.1:%d" % free_port(), "k", timeout=(1, 0.6))
    s = u.UsageSender(q, lambda: cl)
    q.add_many([item(id="a")])
    s.run_once()
    assert q.get("a")["state"] == "pending"


@pytest.mark.parametrize("status,state", [(500, "uncertain"), (400, "failed"), (302, "failed"), (401, "pending"), (429, "pending")])
def test_real_server_status_mapping(qpath, server, status, state):
    server.responder = spool_then(lambda r: ("json", status, {"detail": "x"}, {"Location": "http://127.0.0.1:1/"} if status == 302 else {}))
    q, s = real_sender(qpath, server)
    q.add_many([item(id="a")])
    s.run_once()
    assert q.get("a")["state"] == state
