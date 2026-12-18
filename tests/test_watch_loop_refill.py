"""Regression coverage for partial fleet idleness and durable eval dispatch."""

import datetime
import importlib.util
import json
import pathlib
from types import SimpleNamespace

import pytest


_ORCH_DIR = pathlib.Path(__file__).resolve().parents[1] / "orchestrator"
_spec = importlib.util.spec_from_file_location(
    "watch_loop_refill_tests", _ORCH_DIR / "watch_loop.py")
watch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watch)


@pytest.fixture(autouse=True)
def _log_to_tmp(tmp_path, monkeypatch):
    # watch_loop.LOG is the controller's /workspace/orchestrator.log; the
    # real reap_cycles/log paths under test must not depend on that host.
    monkeypatch.setattr(watch, "LOG", tmp_path / "orchestrator.log")


def _capacity(free=5, backlog=0):
    return {"slots_total": 12, "slots_ready": 11, "slots_free": free,
            "free_pods": [f"hexapod-mjx-train-{i}" for i in range(free)],
            "backlog_count": backlog}


def _active(label):
    return {"label": label, "runs": {"cw-unrelated-finished-run"}}


@pytest.mark.parametrize("label", [
    "cw-unrelated-finished-run", "partial-refill", "operator-kick", "evalready",
])
def test_any_active_cycle_owns_refill_until_it_exits(label):
    active = [_active(label)]
    assert watch.has_refill_owner(active)
    assert watch.partial_refill_trigger(_capacity(), active) is None
    assert not watch.has_refill_owner([])
    assert watch.partial_refill_trigger(_capacity(), [])


def test_nonempty_backlog_belongs_to_mechanical_drain():
    assert watch.partial_refill_trigger(_capacity(backlog=3), []) is None


def test_full_or_unreadable_capacity_does_not_invent_idle_work():
    assert watch.partial_refill_trigger(_capacity(free=0), []) is None
    assert watch.partial_refill_trigger(None, []) is None


@pytest.fixture
def registry(tmp_path, monkeypatch):
    path = tmp_path / "pending_evals.json"
    now = datetime.datetime.now(datetime.timezone.utc)
    ready = {"pod": "train-0", "file": "/eval/ready.json", "label": "yaw",
             "added": now.isoformat()}
    waiting = {"pod": "train-1", "file": "/eval/waiting.json", "label": "walk",
               "added": now.isoformat()}
    path.write_text(json.dumps([ready, waiting]))
    monkeypatch.setattr(watch, "PENDING_EVALS", path)
    monkeypatch.setattr(watch, "log", lambda message: None)
    monkeypatch.setattr(
        watch.subprocess, "run",
        lambda args, **kwargs: SimpleNamespace(
            returncode=0 if args[-1] == ready["file"] else 1))
    return path, ready, waiting


def test_ready_evaluation_remains_durable_until_acknowledged(registry):
    path, ready, waiting = registry
    assert watch.check_pending_evals() == ([ready], 1)
    assert json.loads(path.read_text()) == [ready, waiting]
    # A dispatch blocked by concurrency/daily limits must be retried later.
    assert watch.check_pending_evals() == ([ready], 1)
    watch.acknowledge_pending_evals([ready])
    assert json.loads(path.read_text()) == [waiting]
    assert watch.check_pending_evals() == ([], 1)


def test_ack_preserves_new_registration_of_same_named_evaluation(registry):
    path, ready, waiting = registry
    watch.check_pending_evals()
    new = {**ready, "added": "2099-01-01T00:00:00+00:00"}
    path.write_text(json.dumps([ready, waiting, new]))
    watch.acknowledge_pending_evals([ready])
    assert json.loads(path.read_text()) == [waiting, new]


class _StopLoop(BaseException):
    pass


def _one_iteration(monkeypatch, tmp_path, *, active=(), cap=99, fail_spawn=False,
                   sleep_hook=None, reaper=None, capacity=None, after_spawn=None,
                   run_states=None, processed=(), verdict_reader=None,
                   suppressed=False):
    """Exercise the dispatch wiring, with all external I/O replaced."""
    calls = []
    monkeypatch.setattr(watch, "log", lambda message: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "unit-test-placeholder")
    monkeypatch.setattr(watch, "spawned_cycles_last_24h", lambda: [])
    monkeypatch.setattr(watch, "daily_cycle_cap", lambda: cap)
    monkeypatch.setattr(watch, "load_processed", lambda: set(processed))
    monkeypatch.setattr(watch, "reap_cycles",
                        reaper or (lambda *_: (list(active), 0, 0)))
    monkeypatch.setattr(watch, "ledger_verdicted", verdict_reader or (lambda: set()))
    monkeypatch.setattr(watch, "runs_by_state",
                        lambda: run_states if run_states is not None
                        else ({"cw-scratch-running"}, set()))
    monkeypatch.setattr(watch, "maybe_autorestart_on_new_code", lambda: False)
    # Hermetic default: the mechanical parked-fleet check reads the REAL
    # controller blocker file / cycles.json / ops.sh board — never in tests.
    monkeypatch.setattr(watch, "idle_kick_suppressed", lambda: suppressed)
    monkeypatch.setattr(watch, "META_HOUR_UTC", 99)
    monkeypatch.setattr(watch, "partial_idle_capacity", lambda: capacity)
    for name in ("WORKED", "PAUSE", "KICK", "FINDINGS"):
        monkeypatch.setattr(watch, name, tmp_path / name)
    monkeypatch.setattr(watch.threading, "Thread",
                        lambda **_: SimpleNamespace(start=lambda: None))

    def stop(*args, **kwargs):
        if sleep_hook:
            return sleep_hook()
        raise _StopLoop

    def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        if fail_spawn:
            raise RuntimeError("simulated process startup failure")
        if after_spawn:
            after_spawn()
        return {"label": kwargs.get("label_override", "evalready"),
                "runs": set()}

    monkeypatch.setattr(watch, "sleep_poll", stop)
    monkeypatch.setattr(watch.time, "sleep", stop)
    monkeypatch.setattr(watch, "spawn_cycle", spawn)
    with pytest.raises(_StopLoop):
        watch.main()
    return calls


def test_ready_eval_dispatches_while_scratch_training_continues(
        registry, tmp_path, monkeypatch):
    path, ready, waiting = registry
    calls = _one_iteration(monkeypatch, tmp_path)
    assert len(calls) == 1
    assert "yaw" in calls[0][1]["trigger_text"]
    assert json.loads(path.read_text()) == [waiting]


@pytest.mark.parametrize("blocked", ["daily-cap", "cycle-cap", "spawn-failure"])
def test_ready_eval_not_lost_when_dispatch_cannot_complete(
        registry, tmp_path, monkeypatch, blocked):
    path, ready, waiting = registry
    active = ([_active(f"cw-triage-{i}") for i in range(watch.MAX_CONCURRENT_CYCLES)]
              if blocked == "cycle-cap" else [])
    calls = _one_iteration(
        monkeypatch, tmp_path, active=active,
        cap=0 if blocked == "daily-cap" else 99,
        fail_spawn=blocked == "spawn-failure")
    assert len(calls) == (1 if blocked == "spawn-failure" else 0)
    assert json.loads(path.read_text()) == [ready, waiting]


def test_partial_idle_resumes_after_owner_exits_with_grace_and_no_work_backoff(
        tmp_path, monkeypatch):
    """All active cycles defer refill; quiet completions retain the backoff."""
    start = 100_000.0
    clock = [start]
    spawned_at = []
    poll = watch.POLL_S
    grace = watch.PARTIAL_IDLE_GRACE_S
    triage_leaves_at = start + 3 * poll
    first_due_at = triage_leaves_at + grace
    refill_leaves_at = first_due_at + 3 * poll
    second_due_at = refill_leaves_at + 2 * grace
    monkeypatch.setattr(watch.time, "time", lambda: clock[0])
    monkeypatch.setattr(watch, "check_pending_evals", lambda: ([], 0))

    def reap(active, processed):
        if clock[0] < triage_leaves_at:
            return [_active("cw-unrelated-finished-run")], 0, 0
        active = [c for c in active if c["label"] != "cw-unrelated-finished-run"]
        # The first refill also owns the board until it exits. It reports
        # no work, so the next unowned interval must wait twice the grace.
        if clock[0] >= refill_leaves_at:
            active = [c for c in active if c["label"] != "partial-refill"]
        return active, 0, 0

    def sleep():
        if clock[0] >= second_due_at:
            raise _StopLoop
        clock[0] += poll

    calls = _one_iteration(
        monkeypatch, tmp_path, reaper=reap, sleep_hook=sleep,
        capacity=_capacity(), after_spawn=lambda: spawned_at.append(clock[0]))

    assert spawned_at == [first_due_at, second_due_at]
    assert [kwargs["label_override"] for _, kwargs in calls] == [
        "partial-refill", "partial-refill"]
    # Existing training is preserved; neither refill overlaps a cycle owner.
    for args, _ in calls:
        assert args[1] == {"cw-scratch-running"}
        assert args[3] == set()


def test_parked_fleet_suppresses_refill_and_idle_kick(tmp_path, monkeypatch):
    """Meta 09-19: open blocker + board IDLE-VALID => no LLM cycle spawns
    for partial-refill or idle kicks; grace/poll clocks re-arm so the
    mechanical check reruns and a watched-file change un-suppresses."""
    start = 100_000.0
    clock = [start]
    poll = watch.POLL_S
    grace = watch.PARTIAL_IDLE_GRACE_S
    stop_at = start + 4 * grace + watch.idle_kick_threshold(0) * 4 * poll
    monkeypatch.setattr(watch.time, "time", lambda: clock[0])
    monkeypatch.setattr(watch, "check_pending_evals", lambda: ([], 0))
    monkeypatch.setattr(watch, "live_unregistered_evals", lambda: [])

    def sleep():
        if clock[0] >= stop_at:
            raise _StopLoop
        clock[0] += poll

    calls = _one_iteration(
        monkeypatch, tmp_path, sleep_hook=sleep, capacity=_capacity(),
        run_states=(set(), set()), suppressed=True)
    assert calls == []


def test_ledger_verdicted_counts_full_verdict_vocabulary(tmp_path, monkeypatch, state_ledger):
    """Meta 09-07: 1225 verdicted runs carried statuses outside
    FINISHED/FAILED (PASS, CANARY FAIL - MECHANISM, ...); a watcher
    restart could re-spawn triage for all of them."""
    ledger = [
        {"run": "cw-a", "status": "CANARY FAIL - MECHANISM",
         "verdict": "refuted"},
        {"run": "cw-b", "status": "PASS", "verdict": "clean gait"},
        {"run": "cw-c", "status": "FINISHED"},           # legacy terminal
        {"run": "cw-d", "status": "RUNNING"},            # live, no verdict
        {"run": "cw-e", "status": "RUNNING", "verdict": "None"},  # stringified None
        # relaunch after a verdicted attempt: latest entry wins
        {"run": "cw-a", "status": "RUNNING"},
    ]
    state_ledger(ledger)
    monkeypatch.setattr(watch, "HERE", tmp_path)
    got = watch.ledger_verdicted()
    assert got == {"cw-b", "cw-c"}


def test_prestage_finished_is_idempotent(monkeypatch):
    """Early handoff-watch fire + later W&B-finish fire must not
    double-run pod evals."""
    started = []
    monkeypatch.setattr(
        watch.threading, "Thread",
        lambda *a, **k: SimpleNamespace(
            start=lambda: started.append(k["target"].__name__)))
    monkeypatch.setattr(watch, "log", lambda message: None)
    monkeypatch.setattr(watch, "_prestage_fired", set())
    watch.prestage_finished("cw-idem-test")
    watch.prestage_finished("cw-idem-test")
    # 1st call runs the full prestage worker; 2nd only refreshes the
    # W&B cache (never re-runs pod evals / checkpoint pull).
    assert started == ["worker", "_refresh"]


@pytest.fixture
def fast_finish_ledger(tmp_path, monkeypatch, state_ledger):
    """The real short deferred-run shape written by cmd_checkup."""
    entry = {
        "run": "cw-fast-deferred", "pod": "train-1", "status": "FINISHED",
        "created": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "extra_args": ["--defer-final-artifacts"],
        "checkups": [{"verdict": "FINISHED_BEFORE_CHECKUP"}],
    }
    state_ledger([entry])
    monkeypatch.setattr(watch, "HERE", tmp_path)
    monkeypatch.setattr(watch, "PAUSE", tmp_path / "PAUSE")
    monkeypatch.setattr(watch, "log", lambda message: None)
    monkeypatch.setattr(watch, "load_processed", lambda: set())
    monkeypatch.setattr(watch, "_prestage_fired", set())
    return entry, state_ledger


def test_checkup_completion_is_not_a_scientific_verdict(fast_finish_ledger):
    entry, write = fast_finish_ledger
    rows = []
    for i, verdict in enumerate((None, "", "None", "  ", "clean gait", "CANARY FAIL")):
        rows.append({**entry, "run": f"cw-{i}", "verdict": verdict})
    rows += [
        {"run": "cw-legacy", "status": "FINISHED"},
        {"run": "cw-infra-failed", "status": "FAILED"},
        {**entry, "run": "cw-old-checkup", "checkups": [
            {"verdict": "FINISHED_BEFORE_CHECKUP"}, {"verdict": "HEALTHY"}]},
        # Latest-row selection must retain its original relaunch behavior.
        {"run": "cw-relaunched", "status": "FAILED", "verdict": "old failure"},
        {**entry, "run": "cw-relaunched"},
    ]
    write(rows)
    assert watch.ledger_verdicted() == {
        "cw-4", "cw-5", "cw-legacy", "cw-infra-failed", "cw-old-checkup"}


def _handoff_polls(monkeypatch, write, polls, dispatch):
    """Run actual worker iterations, replacing only time and remote I/O."""
    index, probes = [0], []
    write([polls[0][0]])
    monkeypatch.setattr(watch, "prestage_finished", dispatch)

    def remote_read(args, **kwargs):
        probes.append(args)
        response = polls[index[0]][1]
        if isinstance(response, BaseException):
            raise response
        return SimpleNamespace(
            returncode=1 if response is None else 0,
            stdout=json.dumps(response) if not isinstance(response, str) else response)

    def next_poll(seconds):
        assert seconds == 120
        index[0] += 1
        if index[0] == len(polls):
            raise _StopLoop
        write([polls[index[0]][0]])

    monkeypatch.setattr(watch.subprocess, "run", remote_read)
    monkeypatch.setattr(watch.time, "sleep", next_poll)
    with pytest.raises(_StopLoop):
        watch.handoff_watch_worker()
    return probes


@pytest.mark.parametrize("finalizer_phase", ["artifacts_pending", "evaluated", "failed"])
def test_running_to_finished_between_handoff_polls_fires_once(
        fast_finish_ledger, monkeypatch, finalizer_phase):
    entry, write = fast_finish_ledger
    threads = []
    monkeypatch.setattr(
        watch.threading, "Thread",
        lambda *a, **k: SimpleNamespace(
            start=lambda: threads.append(k["target"].__name__)))
    prestage = watch.prestage_finished
    polls = [
        ({**entry, "status": "RUNNING", "checkups": []},
         {"phase": "training", "jobs": {"periodic_eval": {"status": "done"}}}),
        # The checkup completes before the next 120s handoff poll.
        (entry, {"phase": finalizer_phase, "jobs": {"final_video": {"status": "pending"}}}),
        (entry, {"phase": finalizer_phase}),
    ]
    probes = _handoff_polls(monkeypatch, write, polls, prestage)
    assert len(probes) == 2  # periodic completion is not training completion
    assert probes[-1][-1].endswith(
        "/artifact_handoff/cw-fast-deferred/state.json")
    assert threads == ["worker"]
    # The later W&B-finished main-loop event must reuse the existing prestage.
    prestage(entry["run"])
    assert threads == ["worker", "_refresh"]
    assert entry["run"] not in watch.ledger_verdicted()


@pytest.mark.parametrize("blocked", ["processed", "verdict", "missing-pod", "old", "legacy"])
def test_handoff_preserves_handled_and_verdict_exclusions(
        fast_finish_ledger, monkeypatch, blocked):
    entry, write = fast_finish_ledger
    if blocked == "processed":
        monkeypatch.setattr(watch, "load_processed", lambda: {entry["run"]})
    elif blocked == "verdict":
        entry["verdict"] = "CANARY PASS"
        entry["status"] = "RUNNING"  # explicit verdict wins over either status
    elif blocked == "missing-pod":
        entry.pop("pod")
    elif blocked == "old":
        entry["created"] = "2020-01-01T00:00:00+00:00"
    elif blocked == "legacy":
        entry["checkups"] = []

    calls = []
    probes = _handoff_polls(
        monkeypatch, write, [(entry, {"phase": "evaluated"})], calls.append)
    assert calls == []
    assert probes == []


@pytest.mark.parametrize("unready", [
    None, "{unreadable JSON",
    watch.subprocess.TimeoutExpired("handoff-state", 60),
    {"phase": "training", "jobs": {"periodic_video": {"status": "done"}}},
])
def test_handoff_retries_missing_or_pending_training_state(
        fast_finish_ledger, monkeypatch, unready):
    entry, write = fast_finish_ledger
    calls = []
    probes = _handoff_polls(monkeypatch, write, [
        (entry, unready),
        (entry, {"phase": "artifacts_pending"}),
        (entry, {"phase": "evaluated"}),
    ], calls.append)
    assert calls == [entry["run"]]
    assert len(probes) == 2


@pytest.mark.parametrize(
    "wandb_finished,synced,blocked,expected_prestage,expected_cycles",
    [(False, False, None, 0, 0),  # CPU finalizer still owns W&B
     (True, False, None, 1, 0),   # finalizer done, independent gate not ready
     (True, True, None, 1, 1),
     (True, True, "processed", 0, 0),
     (True, True, "in-flight", 0, 0),
     (True, True, "verdict", 0, 0)],
)
def test_fast_finish_triage_waits_for_core_gate_and_preserves_owners(
        fast_finish_ledger, tmp_path, monkeypatch,
        wandb_finished, synced, blocked, expected_prestage, expected_cycles):
    entry, write = fast_finish_ledger
    run = entry["run"]
    if blocked == "verdict":
        entry["verdict"] = "PASS - scientifically reviewed"
        write([entry])
    sentinel = tmp_path / "core.synced"
    if synced:
        sentinel.touch()
    prestaged = []
    monkeypatch.setattr(watch, "prestage_sentinel", lambda _: sentinel)
    monkeypatch.setattr(watch, "prestage_finished", prestaged.append)
    monkeypatch.setattr(watch, "mark_triage", lambda *a, **k: None)
    monkeypatch.setattr(watch, "try_auto_continue", lambda _: None)
    monkeypatch.setattr(watch, "_prestage_spawn_wait", lambda _: 3600)
    monkeypatch.setattr(watch, "check_pending_evals", lambda: ([], 0))
    active = [{"label": run, "runs": {run}}] if blocked == "in-flight" else []
    calls = _one_iteration(
        monkeypatch, tmp_path, active=active,
        run_states=(set(), {run}) if wandb_finished else ({run}, set()),
        processed={run} if blocked == "processed" else set(),
        verdict_reader=watch.ledger_verdicted)
    assert len(prestaged) == expected_prestage
    assert len(calls) == expected_cycles
    if calls:
        assert calls[0][0][0] == {run}


def test_board_fingerprint_ignores_verdicts_and_tracks_actionable_changes(
        tmp_path, monkeypatch, state_ledger):
    """Verdict-only writes cannot re-arm idle refill; plans, backlog and code can."""
    entries = [{"run": "a", "status": "FINISHED"}]
    state = state_ledger(entries)
    backlog = tmp_path / "backlog.json"
    backlog.write_text("[]")
    monkeypatch.setattr(watch, "BACKLOG", backlog)
    track_plan = state / "rl_docs" / "tracks" / "walk" / "STATUS.md"
    track_plan.parent.mkdir(parents=True)
    track_plan.write_text("No next run")
    truths = state / "CURRENT_TRUTHS.md"
    truths.write_text("Initial evidence")
    orch, sim = tmp_path / "orchestrator", tmp_path / "hexapod"
    monkeypatch.setattr(watch, "ORCH_ROOT", orch)
    monkeypatch.setattr(watch, "HEXAPOD_REPO", sim)
    heads = {orch: "orch-before", sim: "sim-before"}
    monkeypatch.setattr(watch.subprocess, "run", lambda args, **kwargs:
                        SimpleNamespace(stdout=heads[pathlib.Path(args[2])]))

    initial = watch.board_fingerprint()
    assert watch.board_fingerprint() == initial
    entries[0]["verdict"] = "reviewed by the existing triage owner"
    state_ledger(entries)
    assert watch.board_fingerprint() == initial

    changes = [
        ("backlog", lambda: backlog.write_text('[{"run": "queued"}]')),
        ("track plan", lambda: track_plan.write_text("Next: investigate yaw drift")),
        ("accepted evidence", lambda: truths.write_text("New hardware evidence changes the next run")),
        ("orchestrator code", lambda: heads.update({orch: "orch-after"})),
        ("trainer code", lambda: heads.update({sim: "sim-after"})),
    ]
    for source, change in changes:
        before = watch.board_fingerprint()
        change()
        assert watch.board_fingerprint() != before, source


def test_reap_cycles_arms_idle_gate_only_for_idle_refills(tmp_path, monkeypatch):
    """Exercise the real reap_cycles branch: a partial-refill cycle whose
    log tail prints the mandated IDLE line arms IDLE_REFILL_REAPED; a
    worked refill or a triage cycle does not."""
    monkeypatch.setattr(watch, "registry_update", lambda *a, **k: None)

    def _cycle(label, tail):
        out = tmp_path / f"{label}.log"
        out.write_text(tail)
        return {"label": label, "runs": set(), "t0": 0.0, "stamp": "s",
                "model": watch.AGENT_MODEL_DEEP,  # no dig-in re-spawn path
                "proc": SimpleNamespace(poll=lambda: 0),
                "out": out, "render": None}

    for label, tail, expect in [
        ("partial-refill", "IDLE: nothing runnable — board closed", True),
        ("kick", "...IDLE: nothing runnable — no lever", True),
        ("partial-refill", "launched 2 arms, CYCLE_WORKED", False),
        ("cw-some-run", "IDLE: nothing runnable", False),
    ]:
        watch.IDLE_REFILL_REAPED.clear()
        still, n_ok, n_failed = watch.reap_cycles([_cycle(label, tail)], set())
        assert (still, n_ok, n_failed) == ([], 1, 0)
        assert bool(watch.IDLE_REFILL_REAPED) is expect, (label, tail)


def test_digin_escalation_not_limited_to_cycles_own_runs(tmp_path, monkeypatch, state_ledger):
    """09-11 bug: an idle-kick/(partial-)refill cycle is spawned with
    `runs=set()` (nothing "finished" triggered it) but routinely finds
    and flags a DIFFERENT, incidentally-discovered run. The old
    `r in c["runs"]` intersection silently dropped every such flag —
    `cw-walk...-rampacq15m-r2` sat DIG-IN-flagged and un-escalated for
    hours on 09-11 because the flagging cycle was a speed-run triage
    (`c["runs"] == {"cw-speed..."}`), not an amp one. The escalation
    must trigger off ANY flagged run that exists in the ledger,
    independent of which run(s) spawned the flagging cycle."""
    monkeypatch.setattr(watch, "registry_update", lambda *a, **k: None)
    spawned = []
    monkeypatch.setattr(watch, "spawn_cycle",
                         lambda *a, **k: spawned.append((a, k)) or
                         {"label": "digin", "runs": a[0], "t0": 0.0,
                          "stamp": "s2", "model": k.get("model"),
                          "proc": SimpleNamespace(poll=lambda: None),
                          "out": tmp_path / "digin.log", "render": None})
    state_ledger([{"run": "cw-unrelated-flagged-run", "status": "FINISHED"}])
    watch._digin_spawned.clear()

    out = tmp_path / "triage.log"
    out.write_text(
        "some narration\n"
        "DIG-IN: cw-unrelated-flagged-run — new pathology, root-cause first\n")
    cycle = {"label": "cw-speed-something", "runs": {"cw-speed-something"},
             "t0": 0.0, "stamp": "s1", "model": watch.AGENT_MODEL_TRIAGE,
             "proc": SimpleNamespace(poll=lambda: 0),
             "out": out, "render": None}

    still, n_ok, n_failed = watch.reap_cycles([cycle], set())

    assert (n_ok, n_failed) == (1, 0)
    assert len(spawned) == 1, "flagged run outside c['runs'] must still escalate"
    (dig_runs_arg, *_rest), kwargs = spawned[0]
    assert dig_runs_arg == {"cw-unrelated-flagged-run"}
    assert kwargs["model"] == watch.AGENT_MODEL_DEEP
    assert "cw-unrelated-flagged-run" in watch._digin_spawned


def test_digin_escalation_ignores_names_not_in_ledger(state_ledger):
    """A forged/hallucinated run name (not present in the ledger) must
    not spawn a deep cycle — the ledger-membership check is the only
    guard now that the intersection-with-`c["runs"]` restriction is
    gone."""
    import unittest.mock as mock
    state_ledger([{"run": "cw-real-run", "status": "FINISHED"}])
    with mock.patch.object(watch, "registry_update", lambda *a, **k: None), \
         mock.patch.object(watch, "spawn_cycle") as spy:
        watch._digin_spawned.clear()
        cycle = {"label": "kick", "runs": set(), "t0": 0.0, "stamp": "s3",
                 "model": watch.AGENT_MODEL_TRIAGE,
                 "proc": SimpleNamespace(poll=lambda: 0),
                 "out": None, "render": None}
        # patch tail reading via a temp file substitute
        cycle["out"] = mock.Mock()
        cycle["out"].read_text.return_value = (
            "DIG-IN: cw-totally-made-up-run — bogus\n")
        watch.reap_cycles([cycle], set())
        spy.assert_not_called()


@pytest.mark.parametrize("blocked", [None, "pause", "daily-cap", "overflow-cap"])
def test_operator_kick_preserves_dispatch_holds_and_budget(tmp_path, monkeypatch, blocked):
    kick = tmp_path / "KICK"
    kick.write_text("review yaw")
    if blocked == "pause":
        (tmp_path / "PAUSE").touch()
    monkeypatch.setattr(watch, "check_pending_evals", lambda: ([], 0))
    monkeypatch.setattr(watch, "kick_overflow_slots", lambda: 2)
    active = ([_active(f"triage-{i}") for i in range(watch.MAX_CONCURRENT_CYCLES + 2)]
              if blocked == "overflow-cap" else [])
    calls = _one_iteration(monkeypatch, tmp_path, active=active,
                           cap=0 if blocked == "daily-cap" else 99)
    if blocked:
        assert calls == []
        assert kick.read_text() == "review yaw"
    else:
        assert len(calls) == 1
        assert calls[0][1]["label_override"] == "operator-kick"
        assert calls[0][1]["model"] == watch.AGENT_MODEL_DEEP
        assert "review yaw" in calls[0][1]["extra_prompt"]
        assert not kick.exists()


def test_legacy_kick_files_are_neither_dispatched_nor_consumed(tmp_path, monkeypatch):
    queue = tmp_path / "llm_kicks"
    queue.mkdir()
    files = [queue / "kick_old.json", tmp_path / "llm_kick.json"]
    for path in files:
        path.write_text('{"focus":"retired request"}')
    monkeypatch.setenv("MCP_KICK_DIR", str(queue))
    monkeypatch.setenv("MCP_KICK_FILE", str(files[1]))
    # Legacy paths were resolved at import time. Import after setting them
    # so this regression would actually dispatch/consume files before retirement.
    configured_watch = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(configured_watch)
    monkeypatch.setitem(globals(), "watch", configured_watch)
    monkeypatch.setattr(watch, "check_pending_evals", lambda: ([], 0))
    assert _one_iteration(monkeypatch, tmp_path) == []
    for path in files:
        assert path.read_text() == '{"focus":"retired request"}'


@pytest.mark.parametrize("already_pending", [False, True])
def test_kick_sleep_wakes_for_new_request_without_busy_loop(tmp_path, monkeypatch, already_pending):
    kick = tmp_path / "KICK"
    monkeypatch.setattr(watch, "KICK", kick)
    if already_pending:
        kick.touch()
    elapsed = [0.0]
    monkeypatch.setattr(watch.time, "time", lambda: elapsed[0])

    def sleep(seconds):
        elapsed[0] += seconds
        kick.touch()

    monkeypatch.setattr(watch.time, "sleep", sleep)
    watch.sleep_poll(10)
    assert elapsed[0] == (10 if already_pending else watch.KICK_WAKE_S)
