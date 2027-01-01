"""_post_task_ack — self-healing retry when the gateway lacks /v1/tasks/<id>/ack.

The worker acks each pulled task so the broker can surface a "received" state.
When the broker lacks the endpoint it 404s; the worker must back off — but NOT
permanently, or a broker that later *deploys* the endpoint is never picked up
until the worker restarts. This pins the time-gated retry (self-heal on deploy).
"""
import os
import io
import importlib
import sys
import pathlib
import tempfile
import urllib.error


sys.path.append(str(pathlib.Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

def _load(base, cooldown="300"):
    os.environ["AGENT_CONNECT_TASK_DIR"] = str(base / "tasks")
    os.environ["AGENT_CONNECT_RESULT_DIR"] = str(base / "results")
    os.environ["AGENT_CONNECT_STATE_DIR"] = str(base / "state")
    os.environ["REMOTE_ACK_RETRY_COOLDOWN"] = cooldown
    os.environ.setdefault("REMOTE_TASK_URL", "https://gw.example/relay")
    os.environ.setdefault("REMOTE_TASK_TOKEN", "dummy-secret")
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    mod = importlib.import_module("ag2_sparrow.remote_gateway_bridge")
    return importlib.reload(mod)


def _http404():
    return urllib.error.HTTPError("https://gw/relay", 404, "no route", {}, None)


def _http404_not_leased():
    # The DEPLOYED broker's per-task 404: this lease expired / was re-served /
    # isn't ours. Body carries the documented marker.
    fp = io.BytesIO(b'{"error":"not leased to you"}')
    return urllib.error.HTTPError("https://gw/relay", 404, "not leased", {}, fp)


def _http404_stale_generation():
    # The broker's answer to an ack naming a superseded lease generation.
    fp = io.BytesIO(b'{"error":"not leased to you","reason":"stale lease generation"}')
    return urllib.error.HTTPError("https://gw/relay", 404, "not leased", {}, fp)


def _ack_bodies(m):
    """Capture every /ack body `_post_task_ack` sends, answering 200."""
    bodies = []
    m._req = lambda method, path, body=None, **k: bodies.append(body) or {"ok": True}
    return bodies


def test_ack_success_no_backoff():
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        calls = []
        m._req = lambda *a, **k: calls.append(a) or {"ok": True}
        assert m._post_task_ack("task-1") is True
        assert len(calls) == 1
        assert m._ack_disabled_until == 0.0
        print("PASS test_ack_success_no_backoff")


def test_ack_invalid_tid_never_hits_network():
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        calls = []
        m._req = lambda *a, **k: calls.append(a)
        assert m._post_task_ack("../evil") is False
        assert calls == []
        print("PASS test_ack_invalid_tid_never_hits_network")


def test_ack_404_backs_off_within_cooldown():
    """A 404 arms a cooldown; a second ack *within* it is skipped (no network)."""
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d), cooldown="300")
        calls = []

        def boom(*a, **k):
            calls.append(a)
            raise _http404()

        m._req = boom
        assert m._post_task_ack("task-1") is False
        assert len(calls) == 1
        assert m._ack_disabled_until > 0, "404 must arm a cooldown"
        # Second ack within the cooldown: skipped entirely, no network call.
        assert m._post_task_ack("task-2") is False
        assert len(calls) == 1, "within cooldown the worker must NOT hit /ack"
        print("PASS test_ack_404_backs_off_within_cooldown")


def test_ack_self_heals_after_cooldown():
    """The cooldown the 404 sets must be FINITE — after it lapses the ack retries
    and a now-deployed endpoint succeeds, with no worker restart. Uses cooldown=0
    so the retry is driven by the handler's own value, NOT a manual timer reset:
    a permanent latch (∞) fails this; a finite cooldown passes it."""
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d), cooldown="0")
        # First ack 404s → handler arms _ack_disabled_until = now + 0 (already lapsed).
        def boom(*a, **k):
            raise _http404()
        m._req = boom
        assert m._post_task_ack("task-1") is False
        # Endpoint has since deployed; next ack must retry (cooldown already lapsed),
        # driven purely by the finite value the 404 handler set — no manual reset.
        ok = []
        m._req = lambda *a, **k: ok.append(a) or {"ok": True}
        assert m._post_task_ack("task-2") is True, "finite cooldown must let the ack retry"
        assert len(ok) == 1, "self-heal: a deployed endpoint is picked up without a restart"
        assert m._ack_disabled_until == 0.0, "success clears the backoff"
        print("PASS test_ack_self_heals_after_cooldown")


def test_ack_per_task_404_not_leased_keeps_acking_others():
    """A DEPLOYED-broker per-task `404 {"error":"not leased to you"}` (this lease
    expired / re-served / foreign) must NOT arm the global cooldown — else one
    stale lease silences /ack for EVERY other task on the host, blinding the
    `received` state during churn. It's a single-task negative ack: skip this one,
    leave global acking enabled. (Blocking finding from qingyun-001, broker author.)"""
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d), cooldown="300")
        calls = []

        def not_leased(*a, **k):
            calls.append(a)
            raise _http404_not_leased()

        m._req = not_leased
        assert m._post_task_ack("task-stale") is False
        assert len(calls) == 1
        assert m._ack_disabled_until == 0.0, "per-task 404 must NOT arm the global cooldown"
        # An unrelated task's ack still hits the network — acking stays enabled.
        ok = []
        m._req = lambda *a, **k: ok.append(a) or {"ok": True}
        assert m._post_task_ack("task-other") is True
        assert len(ok) == 1, "acking must stay enabled after a per-task not-leased 404"
        print("PASS test_ack_per_task_404_not_leased_keeps_acking_others")


def test_ack_bare_404_still_arms_cooldown():
    """A bare no-route 404 (pre-/ack broker, no body) is still 'endpoint
    unsupported' → arms the cooldown (self-heal path unchanged)."""
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d), cooldown="300")
        m._req = lambda *a, **k: (_ for _ in ()).throw(_http404())
        assert m._post_task_ack("task-x") is False
        assert m._ack_disabled_until > 0, "bare no-route 404 must arm the cooldown"
        print("PASS test_ack_bare_404_still_arms_cooldown")


def test_ack_echoes_the_served_lease_generation():
    """A task served with `lease_id` acks with that generation: the broker
    accepts only the live one, so the ack must name the serve it answers."""
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        bodies = _ack_bodies(m)
        assert m._post_task_ack("task-1", True, "lease-gen-2") is True
        assert bodies == [{"id": "task-1", "lease_id": "lease-gen-2", "durable": True}]
        print("PASS test_ack_echoes_the_served_lease_generation")


def test_ack_without_a_lease_omits_the_key():
    """An older broker serves no `lease_id`; the ack body must not carry the key
    at all (a null or empty value would be a generation the broker cannot match)."""
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        bodies = _ack_bodies(m)
        assert m._post_task_ack("task-1") is True
        assert m._post_task_ack("task-2", True, None) is True
        assert bodies == [{"id": "task-1"}, {"id": "task-2", "durable": True}]
        assert all("lease_id" not in b for b in bodies)
        print("PASS test_ack_without_a_lease_omits_the_key")


def test_ack_stale_generation_404_is_terminal_and_logged():
    """`404 {"error":"not leased to you","reason":"stale lease generation"}` means
    the broker re-served the task under a newer generation: the ack is retired
    (no retry, no global cooldown) and one log line names the task."""
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d), cooldown="300")
        assert m._record_pending_acks([("task-old", True, "lease-gen-1")]) is True
        calls, logs = [], []
        m._log = lambda msg, *a, **k: logs.append(str(msg))

        def stale(*a, **k):
            calls.append(a)
            raise _http404_stale_generation()

        m._req = stale
        assert m._post_task_ack("task-old", True, "lease-gen-1") is False
        assert len(calls) == 1
        assert m._ack_disabled_until == 0.0, "a stale generation is per-task, not a cooldown"
        assert m._load_pending_acks() == {}, "a stale ack is retired, never retried"
        m._retry_pending_acks({"task-old"})
        assert len(calls) == 1, "the retry loop must not re-post a retired ack"
        stale_lines = [l for l in logs if "task-old" in l and "lease generation" in l]
        assert len(stale_lines) == 1, logs
        print("PASS test_ack_stale_generation_404_is_terminal_and_logged")


def test_pending_ack_ledger_keeps_the_lease_across_a_restart():
    """The ack ledger survives a restart; a retried ack must carry the generation
    the task was served under, while a lease-less entry keeps today's bool shape."""
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        assert m._record_pending_acks([("task-leased", True, "lease-gen-3"),
                                       ("task-plain", False)]) is True
        assert m._load_pending_acks() == {"task-leased": True, "task-plain": False}
        fresh = _load(pathlib.Path(d))          # a restart re-reads the ledger
        assert fresh._load_pending_leases() == {"task-leased": "lease-gen-3"}
        bodies = _ack_bodies(fresh)
        fresh._retry_pending_acks({"task-leased", "task-plain"})
        assert bodies == [{"id": "task-leased", "lease_id": "lease-gen-3", "durable": True},
                          {"id": "task-plain"}]
        assert fresh._load_pending_acks() == {}, "confirmed acks are retired"
        print("PASS test_pending_ack_ledger_keeps_the_lease_across_a_restart")


def test_a_served_task_dict_yields_its_lease_or_none():
    """`_lease_id_of` reads the served task: a usable string is echoed, anything
    else (missing, non-string, empty, over-long) means no generation to echo."""
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        assert m._lease_id_of({"id": "t", "lease_id": "gen-1"}) == "gen-1"
        assert m._lease_id_of({"id": "t"}) is None
        assert m._lease_id_of({"id": "t", "lease_id": 7}) is None
        assert m._lease_id_of({"id": "t", "lease_id": ""}) is None
        assert m._lease_id_of({"id": "t", "lease_id": "x" * (m.LEASE_ID_MAX + 1)}) is None
        print("PASS test_a_served_task_dict_yields_its_lease_or_none")


def _dropped_then(m, outcomes):
    """Answer each /ack with the next outcome (an exception is raised); record every body."""
    bodies = []

    def req(method, path, body=None, **k):
        bodies.append(body)
        out = outcomes.pop(0)
        if isinstance(out, BaseException):
            raise out
        return out
    m._req = req
    m.time.sleep = lambda s: bodies.append(("slept", s))
    return bodies


def test_an_ack_on_a_dropped_connection_is_retried_once_with_the_same_lease():
    import http.client
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        real_sleep = m.time.sleep
        try:
            for n, err in enumerate((http.client.RemoteDisconnected("Remote end closed connection without response"),
                                     http.client.IncompleteRead(b"", 29),
                                     ConnectionResetError(54, "Connection reset by peer"),
                                     urllib.error.URLError(ConnectionResetError(54, "reset")))):
                bodies = _dropped_then(m, [err, {"ok": True}])
                assert m._post_task_ack("task-1", True, f"lease-{n}") is True, err
                sent = [b for b in bodies if isinstance(b, dict)]
                assert sent == [{"id": "task-1", "lease_id": f"lease-{n}", "durable": True}] * 2, sent
                assert [b for b in bodies if isinstance(b, tuple)] == [("slept", m.ACK_DROP_RETRY_S)]
                assert 0 < m.ACK_DROP_RETRY_S <= 2
        finally:
            m.time.sleep = real_sleep
        print("PASS test_an_ack_on_a_dropped_connection_is_retried_once_with_the_same_lease")


def test_a_second_drop_gives_up_and_keeps_the_pending_ack_for_the_ledger_retry():
    import http.client
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        real_sleep = m.time.sleep
        try:
            assert m._record_pending_acks([("task-1", True, "lease-a")])
            drop = http.client.RemoteDisconnected("gone")
            bodies = _dropped_then(m, [drop, http.client.RemoteDisconnected("gone again")])
            assert m._post_task_ack("task-1", True, "lease-a") is False
            assert len([b for b in bodies if isinstance(b, dict)]) == 2, "one retry, not a loop"
            assert m._load_pending_acks() == {"task-1": True}
            assert m._load_pending_leases() == {"task-1": "lease-a"}
        finally:
            m.time.sleep = real_sleep
        print("PASS test_a_second_drop_gives_up_and_keeps_the_pending_ack_for_the_ledger_retry")


def test_other_network_errors_are_not_retried_inline():
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        real_sleep = m.time.sleep
        try:
            for err in (urllib.error.URLError("no route"), TimeoutError("timed out")):
                bodies = _dropped_then(m, [err, {"ok": True}])
                assert m._post_task_ack("task-1", True, "lease-a") is False
                assert len(bodies) == 1, err
        finally:
            m.time.sleep = real_sleep
        print("PASS test_other_network_errors_are_not_retried_inline")


def _round_events(m):
    """Record each /ack and each media fetch, in order, answering every ack 200."""
    events = []
    m._req = lambda method, path, body=None, **k: events.append(("ack", body["id"])) or {"ok": True}
    m._fetch_media_marker = lambda ref: events.append(("fetch", ref)) or None
    return events


def _served(tid, text="hello"):
    return {"id": tid, "task": text, "access_tier": "owner", "source": "ag2space"}


def test_tasks_with_no_media_are_acked_before_a_siblings_media_is_fetched():
    """Tasks of other conversations with no media are written and acked first; a task with media
    is then written and acked on its own, so its download holds no other conversation."""
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        events = _round_events(m)
        media = f"[{m.MEDIA_MARKER_TAG}:mxc://example.org/slow]"
        batch = [dict(_served("task-a1"), channel_id="!n:x"),
                 dict(_served("task-a2", f"{media} look"), channel_id="!m:x"),
                 dict(_served("task-a3"), channel_id="!n:x")]
        fates = {m._served_key(t): None for t in batch}
        m._take_served_round(batch, set(), [], fates, [])
        assert events == [("ack", "task-a1"), ("ack", "task-a3"),
                          ("fetch", "mxc://example.org/slow"), ("ack", "task-a2")], events
        assert set(fates.values()) == {"acked"}, fates
        print("PASS test_tasks_with_no_media_are_acked_before_a_siblings_media_is_fetched")


def test_a_task_whose_write_fails_is_not_acked_and_its_siblings_are():
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        events = _round_events(m)
        real_write = m._write_task

        def write(task, *a, **k):
            if task["id"] == "task-b2":
                raise OSError("disk full")
            return real_write(task, *a, **k)

        m._write_task = write
        batch = [_served("task-b1"), _served("task-b2"), _served("task-b3")]
        fates = {m._served_key(t): None for t in batch}
        m._take_served_round(batch, set(), [], fates, [])
        assert [tid for kind, tid in events if kind == "ack"] == ["task-b1", "task-b3"], events
        assert fates["task-b2"] == "dropped", fates
        print("PASS test_a_task_whose_write_fails_is_not_acked_and_its_siblings_are")


def test_a_task_whose_inflight_set_does_not_commit_is_not_acked():
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        events = _round_events(m)
        real_save = m._save_inflight
        m._save_inflight = lambda inflight: "task-c2" not in inflight and real_save(inflight)
        batch = [_served("task-c1"), _served("task-c2")]
        fates = {m._served_key(t): None for t in batch}
        m._take_served_round(batch, set(), [], fates, [])
        assert [tid for kind, tid in events if kind == "ack"] == ["task-c1"], events
        print("PASS test_a_task_whose_inflight_set_does_not_commit_is_not_acked")


def _written_order(m, batch):
    """The order the batch's task files reach the local queue."""
    order, real_write = [], m._write_task

    def write(task, *a, **k):
        out = real_write(task, *a, **k)
        order.append(task["id"])
        return out

    m._write_task = write
    m._take_served_round(batch, set(), [], {m._served_key(t): None for t in batch}, [])
    return order


def test_a_follow_up_never_overtakes_a_photo_in_its_own_conversation():
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        _round_events(m)
        photo = f"[{m.MEDIA_MARKER_TAG}:mxc://example.org/p] photo"
        batch = [dict(_served("task-o1", photo), channel_id="!r:x"),
                 dict(_served("task-o2", "what is in it?"), channel_id="!r:x"),
                 dict(_served("task-o3", "hi"), channel_id="!q:x")]
        assert _written_order(m, batch) == ["task-o3", "task-o1", "task-o2"]
        print("PASS test_a_follow_up_never_overtakes_a_photo_in_its_own_conversation")


def test_a_task_in_another_conversation_still_queues_before_the_photo():
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        _round_events(m)
        photo = f"[{m.MEDIA_MARKER_TAG}:mxc://example.org/p] photo"
        batch = [dict(_served("task-x1", photo), channel_id="!r:x"),
                 dict(_served("task-x2", "hello"), channel_id="!q:x")]
        assert _written_order(m, batch) == ["task-x2", "task-x1"]
        print("PASS test_a_task_in_another_conversation_still_queues_before_the_photo")


def test_a_refused_ack_never_stops_an_intake_gated_task_being_written():
    """A task whose intake gate deferred it is still written after a sibling's ack is refused,
    and its ack is deferred to the ledger too; the refusal is raised only after it."""
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        m = _load(base)
        real_take = m._take_served_task

        def take(task, inflight, pending_ack, fates=None, deferred=None):
            if task["id"] == "task-g2":
                deferred.append(task)
                return False
            return real_take(task, inflight, pending_ack, fates, deferred)

        m._take_served_task = take
        m._req = lambda *a, **k: (_ for _ in ()).throw(
            urllib.error.HTTPError("https://gw/relay", 403, "forbidden", {}, None))
        batch = [_served("task-g1"), _served("task-g2")]
        fates = {m._served_key(t): None for t in batch}
        raised = None
        try:
            m._take_served_round(batch, set(), [], fates, [])
        except urllib.error.HTTPError as e:
            raised = e
        assert raised is not None and raised.code == 403, raised
        assert (base / "tasks" / "task-g2.txt").exists()
        assert set(m._load_pending_acks()) == {"task-g1", "task-g2"}
        assert fates == {"task-g1": "deferred", "task-g2": "deferred"}, fates
        print("PASS test_a_refused_ack_never_stops_an_intake_gated_task_being_written")


def test_intake_gated_tasks_are_all_written_before_their_acks():
    """Gated tasks are written one after another and acked together afterwards, so a slow ack
    never holds a later gated task out of the queue (judged by order, not wall clock)."""
    import time
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        written, posts, started = {}, [], []

        def take(task, inflight, pending_ack, fates=None, deferred=None):
            deferred.append(task)
            return False

        def slow_ack(method, path, body=None, **k):
            posts.append(body["id"])
            started.append(time.monotonic())
            time.sleep(0.3)
            return {"ok": True}

        real_write = m._write_task

        def write(task, *a, **k):
            out = real_write(task, *a, **k)
            written[task["id"]] = time.monotonic()
            return out

        m._take_served_task, m._req, m._write_task = take, slow_ack, write
        batch = [_served(f"task-k{n}") for n in (1, 2, 3, 4)]
        fates = {m._served_key(t): None for t in batch}
        m._take_served_round(batch, set(), [], fates, [])
        assert max(written.values()) <= started[0], (written, started)
        assert posts == ["task-k1", "task-k2", "task-k3", "task-k4"], posts
        assert set(fates.values()) == {"acked"}, fates
        print("PASS test_intake_gated_tasks_are_all_written_before_their_acks")


def test_gated_acks_past_the_round_deadline_go_to_the_ledger():
    """The gated pass keeps the round's deadline: once the gate wait has spent it, every gated
    task is still written, and its ack is deferred to the ledger, never posted."""
    import time
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        m = _load(base)
        events = _round_events(m)
        logs = []
        m._log = logs.append

        def take(task, inflight, pending_ack, fates=None, deferred=None):
            deferred.append(task)
            return False

        m._take_served_task = take
        batch = [_served("task-e1"), _served("task-e2")]
        fates = {m._served_key(t): None for t in batch}
        m._take_served_round(batch, set(), [], fates, [], time.monotonic() - m.ACK_RETRY_BUDGET_S - 1)
        assert (base / "tasks" / "task-e1.txt").exists() and (base / "tasks" / "task-e2.txt").exists()
        assert not [e for e in events if e[0] == "ack"], events
        assert set(m._load_pending_acks()) == {"task-e1", "task-e2"}
        assert fates == {"task-e1": "deferred", "task-e2": "deferred"}, fates
        assert len([line for line in logs if "ack budget is spent" in line]) == 2, logs
        print("PASS test_gated_acks_past_the_round_deadline_go_to_the_ledger")


def _round_with_raising_ack(m, error):
    """A batch of 4 whose first ack raises `error`: (exception the round raised, posts, fates)."""
    posts = []

    def ack(method, path, body=None, **k):
        posts.append(body["id"])
        if len(posts) == 1:
            raise error
        return {"ok": True}

    m._req = ack
    batch = [_served(f"task-r{n}") for n in (1, 2, 3, 4)]
    fates = {m._served_key(t): None for t in batch}
    raised = None
    try:
        m._take_served_round(batch, set(), [], fates, [])
    except Exception as e:  # noqa: BLE001
        raised = e
    return raised, posts, fates


def test_a_refused_ack_never_stops_the_rest_of_the_batch_being_written():
    """A 403 on the first ack: every sibling is still written and on the pending-ack ledger, no
    further ack is posted under the refused bearer, and the round then raises it for auth recovery."""
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        m = _load(base)
        raised, posts, fates = _round_with_raising_ack(
            m, urllib.error.HTTPError("https://gw/relay", 403, "forbidden", {}, None))
        assert isinstance(raised, urllib.error.HTTPError) and raised.code == 403, raised
        assert sorted(p.name for p in (base / "tasks").glob("task-r*.txt")) == [
            "task-r1.txt", "task-r2.txt", "task-r3.txt", "task-r4.txt"]
        assert set(m._load_pending_acks()) == {"task-r1", "task-r2", "task-r3", "task-r4"}
        assert posts == ["task-r1"], posts
        assert set(fates.values()) == {"deferred"}, fates
        print("PASS test_a_refused_ack_never_stops_the_rest_of_the_batch_being_written")


def test_an_ack_answered_with_a_non_json_200_never_stops_the_batch():
    import json
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        m = _load(base)
        raised, posts, fates = _round_with_raising_ack(m, json.JSONDecodeError("not json", "<html>", 0))
        assert raised is None, raised
        assert len(list((base / "tasks").glob("task-r*.txt"))) == 4
        assert posts == ["task-r1", "task-r2", "task-r3", "task-r4"], posts
        assert fates["task-r1"] == "deferred" and "task-r1" in m._load_pending_acks(), fates
        assert {fates[f"task-r{n}"] for n in (2, 3, 4)} == {"acked"}, fates
        print("PASS test_an_ack_answered_with_a_non_json_200_never_stops_the_batch")


def test_slow_acks_do_not_hold_later_tasks_out_of_the_queue():
    """Twelve tasks with no media, each ack taking 0.4 s: every task reaches the local queue
    before the first ack is posted, all on the calling thread, and nothing posts after the round.
    Judged by order, not wall-clock bounds a loaded runner can overrun."""
    import threading
    import time
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        t0 = time.monotonic()
        written, posts = {}, []
        caller = threading.get_ident()

        def slow_ack(method, path, body=None, **k):
            posts.append((body["id"], threading.get_ident(), time.monotonic() - t0))
            time.sleep(0.4)
            return {"ok": True}

        real_write = m._write_task

        def write(task, *a, **k):
            out = real_write(task, *a, **k)
            written[task["id"]] = time.monotonic() - t0
            return out

        m._req, m._write_task = slow_ack, write
        batch = [_served(f"task-s{n}") for n in range(1, 13)]
        fates = {m._served_key(t): None for t in batch}
        m._take_served_round(batch, set(), [], fates, [])
        after = len(posts)
        time.sleep(0.5)
        assert max(written.values()) <= posts[0][2], (written, posts[0])
        assert {ident for _tid, ident, _at in posts} == {caller}, "acks and fates stay on the poll thread"
        assert len(posts) == after == 12, posts
        assert set(fates.values()) == {"acked"}, fates
        print("PASS test_slow_acks_do_not_hold_later_tasks_out_of_the_queue")


def test_acks_past_the_round_budget_are_logged_as_deferred_not_sent():
    import time
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        events = _round_events(m)
        logs = []
        m._log = logs.append
        batch = [_served("task-p1"), _served("task-p2")]
        fates = {m._served_key(t): None for t in batch}
        late = time.monotonic() - m.ACK_RETRY_BUDGET_S - 1
        m._take_served_round(batch, set(), [], fates, [], late)
        assert not [e for e in events if e[0] == "ack"], events
        assert set(fates.values()) == {"deferred"}, fates
        assert set(m._load_pending_acks()) == {"task-p1", "task-p2"}
        deferred = [line for line in logs if "deferred to the pending-ack retry" in line]
        assert len(deferred) == 2 and "ack budget is spent" in deferred[0], logs
        assert not [line for line in logs if "network error" in line or "re-serves it" in line], logs
        print("PASS test_acks_past_the_round_budget_are_logged_as_deferred_not_sent")


def test_an_ack_being_posted_is_never_posted_again_by_another_thread():
    """The ledger retry (outbound worker) and the round both post acks: while one posts a task's
    ack, the other skips it and leaves it on the ledger."""
    import threading
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        entered, release, posts = threading.Event(), threading.Event(), []

        def held_ack(method, path, body=None, **k):
            posts.append(body["id"])
            entered.set()
            release.wait(5)
            return {"ok": True}

        m._req = held_ack
        first = threading.Thread(target=m._post_task_ack, args=("task-d1",))
        first.start()
        assert entered.wait(5)
        assert m._post_task_ack("task-d1") is False
        release.set()
        first.join(5)
        assert posts == ["task-d1"], posts
        assert m._post_task_ack("task-d1") is True
        print("PASS test_an_ack_being_posted_is_never_posted_again_by_another_thread")


def test_a_batch_and_the_ledger_retry_ack_each_serve_once():
    """The outbound worker walks the ledger it read during the round's first ack, in another order
    than the round. Whoever comes second to a serve finds it acked and posts nothing."""
    import threading
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        batch = [{**_served(f"task-{n}"), "lease_id": f"L-{n}"} for n in "hbfdgace"]
        posts, inflight, holding, go = [], set(), threading.Event(), threading.Event()
        worker = threading.Thread(target=lambda: m._retry_pending_acks(inflight))

        def req(method, path, body=None, **k):
            posts.append((body["id"], body["lease_id"]))
            if threading.current_thread() is worker:
                holding.set()
                assert go.wait(5)       # its list is read; the round acks the others meanwhile
            elif not holding.is_set():
                worker.start()
                assert holding.wait(5)
            return {"ok": True}

        m._req = req
        fates = {m._served_key(t): None for t in batch}
        m._take_served_round(batch, inflight, [], fates, [])
        go.set()
        worker.join(5)
        assert sorted(posts) == sorted((t["id"], t["lease_id"]) for t in batch), posts
        assert m._load_pending_acks() == {} and m._load_pending_leases() == {}
        # The next serve of the same task is another one, and is acked.
        assert m._post_task_ack("task-a", True, "L-a2") is True and posts[-1] == ("task-a", "L-a2")
        assert m._post_task_ack("task-a", True, "L-a2") is True and len(posts) == len(batch) + 1
        print("PASS test_a_batch_and_the_ledger_retry_ack_each_serve_once")


def test_a_failed_ack_and_one_without_a_lease_are_posted_again():
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        away = urllib.error.HTTPError("https://gw/relay", 503, "unavailable", {}, io.BytesIO(b""))
        answers, posts = [_http404_not_leased(), away, {"ok": True}, {"ok": True}, {"ok": True}], []

        def req(method, path, body=None, **k):
            posts.append(body.get("lease_id"))
            got = answers.pop(0)
            if isinstance(got, Exception):
                raise got
            return got

        m._req = req
        assert m._record_pending_acks([("task-a", True, "L1")])
        assert m._post_task_ack("task-a", True, "L1") is False
        assert m._record_pending_acks([("task-a", True, "L1")])
        assert m._post_task_ack("task-a", True, "L1") is False and m._load_pending_acks() == {"task-a": True}
        m._retry_pending_acks({"task-a"})       # the 503 left it to the ledger retry, under the same lease
        assert m._load_pending_acks() == {}
        assert m._post_task_ack("task-a", True) is True and m._post_task_ack("task-a", True) is True
        assert posts == ["L1", "L1", "L1", None, None], posts
        print("PASS test_a_failed_ack_and_one_without_a_lease_are_posted_again")


def test_a_round_that_meets_the_ledger_retry_on_a_task_says_so():
    """The other thread posts that task's ack at the moment: it is not lost, and not served again."""
    import threading
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        logs, posts, holding, go = [], [], threading.Event(), threading.Event()
        batch = [{**_served(f"task-{n}"), "lease_id": f"L-{n}"} for n in "ab"]

        def req(method, path, body=None, **k):
            posts.append(body["id"])
            if threading.current_thread() is worker:
                holding.set()
                assert go.wait(5)
            return {"ok": True}

        m._req, m._log = req, logs.append
        worker = threading.Thread(target=m._post_task_ack, args=("task-a", True, "L-a"))
        worker.start()
        assert holding.wait(5)
        fates = {m._served_key(t): None for t in batch}
        m._take_served_round(batch, set(), [], fates, [])
        m._settle_round(fates)
        go.set()
        worker.join(5)
        assert posts == ["task-a", "task-b"] and fates == {"task-a": "posting", "task-b": "acked"}, (posts, fates)
        assert "served task-a: its ack is being posted by the pending-ack retry" in logs, logs
        assert not [line for line in logs if "was not acked" in line], logs
        assert m._load_pending_acks() == {}
        print("PASS test_a_round_that_meets_the_ledger_retry_on_a_task_says_so")


def test_the_ledger_retry_never_posts_a_leased_ack_without_its_lease():
    """An ack retired between the reads of the ledger and of its leases looked like one that has none.
    Without a lease the server counts an ack for whatever serve is live."""
    import threading
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        bodies, real = _ack_bodies(m), m._load_pending_leases
        assert m._record_pending_acks([("task-a", True, "L1")])

        def leases():
            other = threading.Thread(target=m._forget_pending_ack, args=("task-a", "L1"))
            other.start()
            other.join(0.3)
            return real()

        m._load_pending_leases = leases
        m._retry_pending_acks({"task-a"})
        assert [b.get("lease_id") for b in bodies] == ["L1"], bodies
        print("PASS test_the_ledger_retry_never_posts_a_leased_ack_without_its_lease")


if __name__ == "__main__":
    test_ack_success_no_backoff()
    test_ack_invalid_tid_never_hits_network()
    test_ack_404_backs_off_within_cooldown()
    test_ack_self_heals_after_cooldown()
    test_ack_per_task_404_not_leased_keeps_acking_others()
    test_ack_bare_404_still_arms_cooldown()
    test_ack_echoes_the_served_lease_generation()
    test_ack_without_a_lease_omits_the_key()
    test_ack_stale_generation_404_is_terminal_and_logged()
    test_pending_ack_ledger_keeps_the_lease_across_a_restart()
    test_a_served_task_dict_yields_its_lease_or_none()
    test_an_ack_on_a_dropped_connection_is_retried_once_with_the_same_lease()
    test_a_second_drop_gives_up_and_keeps_the_pending_ack_for_the_ledger_retry()
    test_other_network_errors_are_not_retried_inline()
    test_a_task_whose_write_fails_is_not_acked_and_its_siblings_are()
    test_a_task_whose_inflight_set_does_not_commit_is_not_acked()
    test_tasks_with_no_media_are_acked_before_a_siblings_media_is_fetched()
    test_a_refused_ack_never_stops_the_rest_of_the_batch_being_written()
    test_an_ack_answered_with_a_non_json_200_never_stops_the_batch()
    test_slow_acks_do_not_hold_later_tasks_out_of_the_queue()
    test_acks_past_the_round_budget_are_logged_as_deferred_not_sent()
    test_an_ack_being_posted_is_never_posted_again_by_another_thread()
    test_a_follow_up_never_overtakes_a_photo_in_its_own_conversation()
    test_a_task_in_another_conversation_still_queues_before_the_photo()
    test_a_refused_ack_never_stops_an_intake_gated_task_being_written()
    test_intake_gated_tasks_are_all_written_before_their_acks()
    test_gated_acks_past_the_round_deadline_go_to_the_ledger()
    test_a_batch_and_the_ledger_retry_ack_each_serve_once()
    test_a_failed_ack_and_one_without_a_lease_are_posted_again()
    test_the_ledger_retry_never_posts_a_leased_ack_without_its_lease()
    test_a_round_that_meets_the_ledger_retry_on_a_task_says_so()
    print("ALL PASS test_ack_retry")
