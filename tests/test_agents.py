"""Tests for the Agents tab backend (workboard_agents), the agent_stage tool and the /agents route.
Transcripts are fixture dirs shaped like Hermes's cache/delegation/live/<id>/{manifest.json,task-<n>.log}."""
import importlib
import json
import os
import stat
import sys
import time
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

NOW = datetime.now().replace(microsecond=0)


def hms(dt):
    return dt.strftime("%H:%M:%S")


def write_deleg(root, did, tasks, started=None, completed=None, raw_manifest=None):
    """tasks: [{goal, status, events: [(minutes_ago, role, text)], idle: minutes since last write, log: bool}]"""
    d = root / did
    d.mkdir(parents=True)
    started = started or NOW - timedelta(minutes=60)
    man = {"delegation_id": did, "started": started.strftime("%Y-%m-%d %H:%M:%S"), "task_count": len(tasks),
           "tasks": [{"index": i, "goal": t["goal"], "log": f"/elsewhere/task-{i}.log", "status": t.get("status", "running")}
                     for i, t in enumerate(tasks)]}
    if completed:
        man["completed"] = completed.strftime("%Y-%m-%d %H:%M:%S")
    (d / "manifest.json").write_text(raw_manifest if raw_manifest is not None else json.dumps(man))
    for i, t in enumerate(tasks):
        if t.get("log") is False:
            continue
        lines = ["=== Hermes subagent live transcript ===", f"delegation: {did}   task: {i}", f"goal: {t['goal']}",
                 f"started: {started.strftime('%Y-%m-%d %H:%M:%S')}", "(append-only)", "=" * 40]
        for ago, role, text in t.get("events", []):
            lines.append(f"{hms(NOW - timedelta(minutes=ago))} {role:<9}| {text}")
        p = d / f"task-{i}.log"
        p.write_text("\n".join(lines) + "\n" + t.get("tail", ""))
        last = NOW - timedelta(minutes=t.get("idle", 0))
        os.utime(p, (last.timestamp(), last.timestamp()))
    return d


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKBOARD_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WORKBOARD_LIVE_DIR", str(tmp_path / "live"))
    (tmp_path / "live").mkdir()
    import workboard_core as c
    importlib.reload(c)
    settings = {}
    monkeypatch.setattr(c, "_plugin_settings", lambda: settings)
    import workboard_sources as s
    importlib.reload(s)
    s.core = c
    s.BACKGROUND = False  # PR lookups inline; one test checks the background path
    gh_calls = []

    def no_gh(*a, **k):  # pr_lookup is off by default: gh must never run unless a test turns it on
        gh_calls.append(a)
        raise AssertionError("gh called")
    monkeypatch.setattr(s, "_RUN", no_gh)
    monkeypatch.setattr(s, "held_locks", lambda: set())
    monkeypatch.setattr(s, "_cmdlines", lambda: [])
    import workboard_agents as a
    importlib.reload(a)
    a.core = c
    a.sources = s
    # Liveness: by default this "process" started long ago and its registry can't be read, so fixture
    # runs are judged like 0.3.0 did; liveness tests override these.
    orig = types.SimpleNamespace(process_start_time=a.process_start_time, live_subagents=a.live_subagents,
                                 _in_process=a._in_process)
    monkeypatch.setattr(a, "process_start_time", lambda: 0.0)
    monkeypatch.setattr(a, "live_subagents", lambda: None)
    monkeypatch.setattr(a, "_in_process", lambda: True)
    return types.SimpleNamespace(core=c, ag=a, src=s, settings=settings, live=tmp_path / "live", orig=orig, tmp=tmp_path,
                                 gh_calls=gh_calls)


@pytest.fixture
def registry(monkeypatch):
    """Fake Hermes subagent registry: task_id -> {delegation_id, goal}."""
    known = {}
    mod = types.ModuleType("agent.subagents.registry")
    mod.get_subagent_attribution = lambda tid: ({"subagent_id": tid, **known[tid]} if tid in known else None)
    for name in ("agent", "agent.subagents"):
        monkeypatch.setitem(sys.modules, name, sys.modules.get(name) or types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "agent.subagents.registry", mod)
    return known


def run(env):
    return env.ag.agents(now=NOW)


def by_key(data):
    return {a["key"]: a for a in data["agents"]}


# ---------------------------------------------------------------- transcript reader


def test_reads_running_and_completed(env):
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-12 (3 pts): the widget. PR, CI green.", "idle": 2,
                                       "events": [(30, "tool", "-> terminal(git status)"), (29, "result", "terminal ok 0.1s: clean"),
                                                  (2, "tool", "-> read_file(src/a.ts)")]}])
    write_deleg(env.live, "deleg_b", [{"goal": "Fix XY-7", "status": "completed", "idle": 30,
                                       "events": [(31, "tool", "-> patch(x)"), (30, "final", "status=completed duration=1s summary: SECRET SUMMARY")]}],
                completed=NOW - timedelta(minutes=30))
    d = run(env)
    a, b = by_key(d)["ABC-12"], by_key(d)["XY-7"]
    assert d["running"] == 1 and len(d["agents"]) == 2 and d["errors"] == []
    assert a["title"] == "the widget. PR, CI green." and a["last_action"] == "read_file(src/a.ts)"
    assert [x["text"] for x in a["actions"]] == ["read_file(src/a.ts)", "terminal(git status)"]  # newest first
    assert a["idle_min"] == 2 and not a["stale"] and a["stage"] == "coding" and a["stage_source"] == "default"
    assert b["finished"] and b["stage"] == "done" and not b["failed"]
    assert d["agents"][0]["key"] == "ABC-12"  # running first


def test_only_tool_one_liners_leave_the_module(env):
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "events": [
        (5, "user", "kickoff: PRIVATE KICKOFF"), (4, "think", "PRIVATE THOUGHT"), (4, "assistant", "PRIVATE REPLY"),
        (3, "tool", "-> terminal(ls)"), (3, "result", "terminal ok: PRIVATE RESULT"),
        (1, "final", "status=completed summary: PRIVATE SUMMARY")], "idle": 1}])
    body = json.dumps(run(env))
    assert "terminal(ls)" in body and "PRIVATE" not in body


def test_bad_files_are_isolated(env):
    write_deleg(env.live, "deleg_ok", [{"goal": "Build ABC-1", "idle": 1, "events": [(1, "tool", "-> terminal(ls)")]}])
    write_deleg(env.live, "deleg_garbage", [], raw_manifest="{not json")
    write_deleg(env.live, "deleg_notasks", [], raw_manifest=json.dumps({"delegation_id": "x"}))
    write_deleg(env.live, "deleg_partial", [{"goal": "Build ABC-2", "idle": 1, "events": [(2, "tool", "-> terminal(make)")],
                                             "tail": "12:3"}])  # half-written last line
    write_deleg(env.live, "deleg_nolog", [{"goal": "Build ABC-3", "log": False}])
    (env.live / "deleg_empty").mkdir()
    (env.live / "deleg_weird").mkdir()
    (env.live / "deleg_weird" / "manifest.json").write_text(json.dumps({"tasks": ["nope", {"goal": "no index"}]}))
    d = run(env)
    keys = set(by_key(d))
    assert {"ABC-1", "ABC-2", "ABC-3"} <= keys
    assert {e["delegation_id"] for e in d["errors"]} == {"deleg_garbage", "deleg_notasks", "deleg_weird"}
    assert by_key(d)["ABC-2"]["last_action"] == "terminal(make)"


def test_missing_root_is_empty_not_an_error(env, monkeypatch):
    monkeypatch.setenv("WORKBOARD_LIVE_DIR", str(env.live / "nope"))
    d = run(env)
    assert d["agents"] == [] and d["errors"] == [] and d["running"] == 0


def test_manifest_running_but_log_final_is_finished(env):
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "idle": 3, "events": [
        (4, "tool", "-> terminal(ls)"), (3, "final", "end status=failed exit_reason=error")]}])
    a = by_key(run(env))["ABC-1"]
    assert a["finished"] and a["status"] == "failed" and a["failed"] and not a["interrupted"]


def test_hermes_interrupted_status_is_gray_not_failed(env):
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "idle": 3, "events": [
        (4, "tool", "-> terminal(ls)"), (3, "final", "end status=interrupted exit_reason=interrupted")]}])
    write_deleg(env.live, "deleg_b", [{"goal": "Build ABC-2", "status": "interrupted", "idle": 3}])
    d = run(env)
    for k in ("ABC-1", "ABC-2"):
        a = by_key(d)[k]
        assert a["interrupted"] and a["state"] == "interrupted" and a["status"] == "interrupted" and not a["failed"]
    assert d["need_look"] == 0 and d["interrupted_count"] == 2


def test_line_times_wrap_midnight(env, tmp_path):
    p = tmp_path / "t.log"
    p.write_text("started: 2026-01-01 23:50:00\n23:58:00 tool     | -> terminal(a)\n00:02:00 tool     | -> terminal(b)\n")
    mt = datetime(2026, 1, 2, 0, 2, 30)
    os.utime(p, (mt.timestamp(), mt.timestamp()))
    ev = env.ag.parse_log(p)["events"]
    assert ev[0]["at"] == datetime(2026, 1, 1, 23, 58) and ev[1]["at"] == datetime(2026, 1, 2, 0, 2)


def test_pr_number_ignores_truncated_mentions(env):
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "idle": 0, "events": [
        (5, "tool", "-> terminal(gh pr create --title x)"), (4, "result", "terminal ok: https://github.com/o/r/pull/42\n")]}])
    assert by_key(run(env))["ABC-1"]["pr"] == "#42"
    write_deleg(env.live, "deleg_b", [{"goal": "Build ABC-2", "idle": 0, "events": [
        (5, "tool", "-> terminal(git push + 1 command)"),
        (4, "result", 'terminal ok 5.7s: {"output": "https://github.com/o/r/pull/77", "exit_code": 0}')]}])
    assert by_key(run(env))["ABC-2"]["pr"] == "#77"
    write_deleg(env.live, "deleg_c", [{"goal": "Build ABC-3", "idle": 0, "events": [
        (5, "tool", "-> terminal(gh pr create --title x)"), (4, "result", "terminal ok: https://github.com/o/r/pull/61 …(+885 chars)")]}])
    assert by_key(run(env))["ABC-3"]["pr"] is None  # '61…' may be 618: don't guess
    write_deleg(env.live, "deleg_d", [{"goal": "Tidy the flaky e2e", "idle": 0, "events": [  # unkeyed: transcript PR
        (5, "tool", "-> terminal(gh pr view 42 --json state)"), (4, "result", "terminal ok: https://github.com/o/r/pull/5 …(+885 chars)")]}])
    assert next(a for a in run(env)["agents"] if a["id"] == "deleg_d:0")["pr"] == "#42"


# ---------------------------------------------------------------- keys + titles


def test_extract_key(env):
    ag = env.ag
    assert ag.extract_key("Build ABC-2184 (3 pts): x") == "ABC-2184"
    assert ag.extract_key("Review PR #610 now that #607 merged") == "#610"
    assert ag.extract_key("Find out whether the backup works") == "Find out whether the"
    env.settings["agent_key_regex"] = r"T\d{3}"
    assert ag.extract_key("do T123 and ABC-1", ag.key_regex()) == "T123"
    env.settings["agent_key_regex"] = "(["  # broken regex falls back to the default
    assert ag.extract_key("do ABC-9", ag.key_regex()) == "ABC-9"


def test_short_title_strips_key_prefix(env):
    assert env.ag.short_title("Build ABC-12 (3 pts): the widget", "ABC-12") == "the widget"
    assert env.ag.short_title("A long preamble " * 5 + "ABC-12", "ABC-12").startswith("A long preamble")


# ---------------------------------------------------------------- flows


FLOWS = [
    {"id": "web", "label": "Web", "match": ["WEB-*"], "stages": [
        {"id": "queued", "label": "Queued"}, {"id": "coding", "label": "Coding"},
        {"id": "self_review", "label": "Self review", "hints": ["mutate|killmatrix"]},
        {"id": "ci", "label": "Waiting on CI", "hints": ["gh pr checks"]}, {"id": "done", "label": "Done"}]},
    {"id": "rev", "label": "Reviews", "match": ["RV-*", "RX-*"], "stages": [
        {"id": "reading", "label": "Reading"}, {"id": "testing", "label": "Testing", "hints": ["pytest"]}, {"id": "done", "label": "Done"}]},
]


def test_default_flow_is_generic(env):
    fl, errs = env.ag.flows()
    assert [f["id"] for f in fl] == ["code", "default"] and errs == []
    assert [s["label"] for s in fl[0]["stages"]] == ["Queued", "Coding", "Self review", "Waiting on CI", "In review",
                                                     "Fixing PR comments", "Done"]
    assert [s["id"] for s in fl[1]["stages"]] == ["running", "done"]


def test_flow_match_and_fallback(env):
    env.settings["flows"] = FLOWS
    fl, errs = env.ag.flows()
    assert errs == [] and [f["id"] for f in fl] == ["web", "rev", "default"]
    m = lambda k: env.ag.match_flow(k, fl)["id"]
    assert m("WEB-1") == "web" and m("RX-9") == "rev" and m("ZZ-1") == "default" and m("#610") == "default"
    assert m("web-1") == "default"  # case-sensitive patterns


def test_flows_from_json_or_yaml_text(env):
    env.settings["flows"] = json.dumps(FLOWS)
    assert [f["id"] for f in env.ag.flows()[0]] == ["web", "rev", "default"]
    env.settings["flows"] = "- id: ops\n  match: ['OPS-*']\n  stages: [triage, fixing, done]\n"
    fl, errs = env.ag.flows()
    assert errs == [] and fl[0]["id"] == "ops" and [s["id"] for s in fl[0]["stages"]] == ["triage", "fixing", "done"]
    assert fl[0]["start"] == "triage"  # no 'start': running agents with no signal sit in the first step


def test_bad_flows_are_reported_not_fatal(env):
    env.settings["flows"] = [{"id": "Bad Id", "stages": ["a"]}, {"id": "ok", "match": ["*"], "stages": [
        {"id": "a", "hints": ["(["]}, {"id": "a"}, {"id": "b"}]}, "junk"]
    fl, errs = env.ag.flows()
    assert [f["id"] for f in fl] == ["ok", "default"] and [s["id"] for s in fl[0]["stages"]] == ["a", "b"]
    assert len(errs) == 4
    env.settings["flows"] = [{"id": "x", "stages": []}]
    assert [f["id"] for f in env.ag.flows()[0]] == ["code", "default"]  # nothing usable: shipped default
    env.settings["flows"] = "{{{ not: [valid"
    fl, errs = env.ag.flows()
    assert [f["id"] for f in fl] == ["code", "default"] and errs


def test_agents_grouped_into_flows(env):
    env.settings["flows"] = FLOWS
    write_deleg(env.live, "deleg_a", [{"goal": "Build WEB-1", "idle": 1, "events": [(1, "tool", "-> terminal(ls)")]},
                                      {"goal": "Review RV-2", "idle": 1, "events": [(1, "tool", "-> terminal(ls)")]},
                                      {"goal": "Something else", "idle": 1, "events": [(1, "tool", "-> terminal(ls)")]}])
    d = run(env)
    k = by_key(d)
    assert (k["WEB-1"]["flow"], k["RV-2"]["flow"], k["Something else"]["flow"]) == ("web", "rev", "default")
    assert k["RV-2"]["stage"] == "reading" and k["WEB-1"]["stage"] == "queued" and k["Something else"]["stage"] == "running"
    assert [f["id"] for f in d["flows"]] == ["web", "rev", "default"] and "_hints" not in json.dumps(d)


def test_timeline_marks_steps(env):
    env.settings["flows"] = FLOWS
    write_deleg(env.live, "deleg_a", [{"goal": "Build WEB-1", "idle": 1, "events": [(3, "tool", "-> terminal(python mutate.py)")]}])
    a = by_key(run(env))["WEB-1"]
    assert [(t["id"], t["state"]) for t in a["timeline"]] == [("queued", "done"), ("coding", "done"), ("self_review", "current"),
                                                              ("ci", "todo"), ("done", "todo")]


# ---------------------------------------------------------------- hints


def test_hint_engine_newest_step_and_since(env):
    env.settings["flows"] = FLOWS
    write_deleg(env.live, "deleg_a", [{"goal": "Build WEB-1", "idle": 1, "events": [
        (40, "tool", "-> terminal(npm test)"), (30, "tool", "-> terminal(python mutate.py)"),
        (25, "tool", "-> terminal(killmatrix run)"), (20, "tool", "-> terminal(gh pr checks 12)"),
        (10, "tool", "-> terminal(ls)")]}])
    a = by_key(run(env))["WEB-1"]
    assert a["stage"] == "ci" and a["stage_source"] == "hint" and a["stage_min"] == 20
    fl = env.ag.flows()[0][0]
    ev = [{"role": "tool", "text": "python mutate.py", "at": NOW - timedelta(minutes=9)},
          {"role": "tool", "text": "killmatrix", "at": NOW - timedelta(minutes=5)}]
    assert env.ag.hint_stage(ev, fl) == ("self_review", NOW - timedelta(minutes=9))  # a run of the same step keeps its start
    assert env.ag.hint_stage([{"role": "tool", "text": "ls", "at": NOW}], fl) == (None, None)


def test_finished_agent_lands_in_last_step(env):
    env.settings["flows"] = FLOWS
    write_deleg(env.live, "deleg_a", [{"goal": "Build WEB-1", "status": "completed", "idle": 5,
                                       "events": [(6, "tool", "-> terminal(gh pr checks 1)")]}], completed=NOW - timedelta(minutes=5))
    a = by_key(run(env))["WEB-1"]
    assert a["stage"] == "done" and a["timeline"][-1]["state"] == "current"


# ---------------------------------------------------------------- stale vs long waits


@pytest.mark.parametrize("cmd,secs", [
    ("terminal(sleep 595 + 2 commands)", 595), ("terminal(timeout 2400 claude -p x)", 2400),
    ("process_manage(wait proc_2458c315a83 1800s)", 1800), ("process_manage(wait proc_abc)", None),
    ("terminal(gh run watch 123)", None), ("terminal(gh pr checks 5 --watch)", None)])
def test_long_wait_detection(env, cmd, secs):
    assert env.ag.long_wait(cmd) == (True, secs)


def test_not_long_waits(env):
    for cmd in ("terminal(ls)", "terminal(gh pr checks 5)", "process_manage(poll proc_1)"):
        assert env.ag.long_wait(cmd) == (False, None)


def test_classify_states_and_long_wait_exemption(env):
    c = env.ag.classify
    assert c(14 * 60, 15, 45, "terminal(ls)", True) == "active"
    assert c(15 * 60, 15, 45, "terminal(ls)", True) == "quiet"
    assert c(44 * 60, 15, 45, "terminal(ls)", True) == "quiet"
    assert c(45 * 60, 15, 45, "terminal(ls)", True) == "stuck"
    assert c(5 * 60, 15, 45, "terminal(sleep 595)", True) == "waiting"  # inside its own sleep
    assert c(20 * 60, 15, 45, "terminal(sleep 595)", True) == "waiting"  # overran by 10m: under quiet
    assert c(26 * 60, 15, 45, "terminal(sleep 595)", True) == "quiet"  # overran by 16m
    assert c(56 * 60, 15, 45, "terminal(sleep 595)", True) == "stuck"  # overran by 46m
    assert c(600 * 60, 15, 45, "terminal(gh run watch 1)", True) == "waiting"  # unbounded wait beats both
    assert c(600 * 60, 15, 45, "process_manage(wait proc_1)", True) == "waiting"
    assert c(20 * 60, 15, 45, "terminal(sleep 595)", False) == "quiet"  # the sleep returned: quiet since then


def test_classify_none_means_never(env):
    c = env.ag.classify
    assert c(10 * 3600, None, None, "terminal(ls)", True) == "active"
    assert c(10 * 3600, 15, None, "terminal(ls)", True) == "quiet"  # yellow only, never red
    assert c(10 * 3600, None, 30, "terminal(ls)", True) == "stuck"
    assert c(20 * 60, None, 30, "terminal(ls)", True) == "active"


def test_global_thresholds_and_legacy_setting(env):
    g = env.ag.global_thresholds
    assert g() == (15, 45)
    env.settings.update({"agent_quiet_minutes": 10, "agent_stuck_minutes": 25})
    assert g() == (10, 25)
    env.settings.update({"agent_quiet_minutes": 0, "agent_stuck_minutes": None})
    assert g() == (None, 45)  # 0 = never; unset = default
    env.settings.clear()
    env.settings["agent_stale_minutes"] = 60  # 0.2.0's single threshold = stuck
    assert g() == (15, 60)
    env.settings["agent_stale_minutes"] = 10  # below the quiet default: red only, as in 0.2.0
    assert g() == (None, 10)
    env.settings["agent_stuck_minutes"] = 50  # the new setting wins over the legacy one
    assert g() == (15, 50)
    env.settings.clear()
    env.settings["agent_stale_minutes"] = "20"
    assert g() == (15, 20)


def test_global_threshold_validation(env):
    env.settings.update({"agent_quiet_minutes": 30, "agent_stuck_minutes": 20})
    errs = []
    assert env.ag.global_thresholds(errs) == (None, 20) and "must be less than" in errs[0]
    env.settings.update({"agent_quiet_minutes": "soon", "agent_stuck_minutes": -3})
    errs = []
    assert env.ag.global_thresholds(errs) == (15, 45) and len(errs) == 2
    _, ferrs = env.ag.flows()
    assert len(ferrs) == 2  # shown in the Flows panel


def test_default_code_flow_thresholds(env):
    fl, errs = env.ag.flows()
    th = {s["id"]: (s["quiet_after"], s["stuck_after"]) for s in fl[0]["stages"]}
    assert errs == [] and th == {"queued": (None, None), "coding": (15, 30), "self_review": (20, 45), "ci": (40, 75),
                                 "in_review": (None, None), "fixing": (15, 30), "done": (None, None)}
    assert [(s["quiet_after"], s["stuck_after"]) for s in fl[1]["stages"]] == [(15, 45), (15, 45)]  # fallback: globals
    env.settings.update({"agent_quiet_minutes": 5, "agent_stuck_minutes": 9})
    fl, _ = env.ag.flows()
    assert fl[0]["stages"][1]["stuck_after"] == 30 and fl[1]["stages"][0]["stuck_after"] == 9


TH_FLOWS = [{"id": "t", "label": "T", "match": ["TT-*"], "stages": [
    {"id": "own", "quiet_after": 40, "stuck_after": 75},
    {"id": "inherit"},
    {"id": "half", "stuck_after": 90},
    {"id": "human", "quiet_after": None, "stuck_after": None},
    {"id": "zero", "quiet_after": 0, "stuck_after": 0},
    {"id": "low", "stuck_after": 10},
    {"id": "done"}]}]


def test_step_thresholds_override_globals(env):
    env.settings["flows"] = TH_FLOWS
    fl, errs = env.ag.flows()
    th = {s["id"]: (s["quiet_after"], s["stuck_after"], s["quiet_custom"], s["stuck_custom"]) for s in fl[0]["stages"]}
    assert errs == []
    assert th["own"] == (40, 75, True, True) and th["inherit"] == (15, 45, False, False)
    assert th["half"] == (15, 90, False, True)
    assert th["human"] == (None, None, True, True) and th["zero"] == (None, None, True, True)
    assert th["low"] == (None, 10, False, True)  # inherited quiet can't come after red
    env.settings["flows"] = "- id: y\n  stages:\n    - {id: a, quiet_after: 5, stuck_after: ~}\n"
    fl, errs = env.ag.flows()
    assert errs == [] and (fl[0]["stages"][0]["quiet_after"], fl[0]["stages"][0]["stuck_after"]) == (5, None)


def test_step_threshold_validation(env):
    env.settings["flows"] = [{"id": "v", "stages": [
        {"id": "a", "quiet_after": 30, "stuck_after": 30}, {"id": "b", "quiet_after": "x"},
        {"id": "c", "stuck_after": -1}, {"id": "d", "quiet_after": True}]}]
    fl, errs = env.ag.flows()
    st = {s["id"]: (s["quiet_after"], s["stuck_after"]) for s in fl[0]["stages"]}
    assert len(errs) == 4 and "quiet_after (30) must be less than stuck_after (30)" in errs[0]
    assert st == {"a": (None, 30), "b": (15, 45), "c": (15, 45), "d": (15, 45)}  # bad values fall back, flow still works


def test_board_states_use_the_steps_thresholds(env):
    env.settings["flows"] = TH_FLOWS
    write_deleg(env.live, "deleg_a", [
        {"goal": "Build TT-1", "idle": 20, "events": [(20, "tool", "-> terminal(npm test)")]},  # inherit: quiet (15/45)
        {"goal": "Build TT-2", "idle": 50, "events": [(50, "tool", "-> terminal(npm test)")]},  # inherit: stuck
        {"goal": "Build TT-3", "idle": 50, "events": [(50, "tool", "-> terminal(npm test)")]},  # own 40/75: quiet
        {"goal": "Build TT-4", "idle": 300, "events": [(300, "tool", "-> terminal(npm test)")]},  # human: never
        {"goal": "Build TT-5", "idle": 300, "events": [(300, "tool", "-> terminal(gh run watch 9)")]},  # waiting
        {"goal": "Build TT-6", "idle": 2, "events": [(2, "tool", "-> terminal(ls)")]}])  # active
    for i, st in ((1, "inherit"), (2, "inherit"), (3, "own"), (4, "human"), (5, "inherit"), (6, "inherit")):
        env.ag.report_stage(st, key=f"TT-{i}")
    d = run(env)
    k = by_key(d)
    assert {x: k[x]["state"] for x in k} == {"TT-1": "quiet", "TT-2": "stuck", "TT-3": "quiet", "TT-4": "active",
                                             "TT-5": "waiting", "TT-6": "active"}
    assert k["TT-2"]["stale"] and k["TT-1"]["quiet"] and not k["TT-1"]["stale"] and k["TT-5"]["waiting"]
    assert (k["TT-3"]["quiet_after"], k["TT-3"]["stuck_after"]) == (40, 75) and k["TT-4"]["stuck_after"] is None
    assert d["need_look"] == 1 and d["quiet_count"] == 2  # header counts only red
    assert (d["quiet_minutes"], d["stuck_minutes"], d["stale_minutes"]) == (15, 45, 45)
    st = d["flows"][0]["stages"][0]
    assert st["quiet_after"] == 40 and "_hints" not in json.dumps(d)


def test_stale_and_waiting_in_board(env):
    env.settings["flows"] = FLOWS  # no step thresholds: globals
    env.settings["agent_stale_minutes"] = 10  # legacy setting still works as the stuck minutes
    write_deleg(env.live, "deleg_a", [
        {"goal": "Build WEB-1", "idle": 12, "events": [(12, "tool", "-> terminal(npm test)")]},
        {"goal": "Build WEB-2", "idle": 12, "events": [(12, "tool", "-> terminal(sleep 595 + 1 command)")]},
        {"goal": "Build WEB-3", "idle": 12, "events": [(13, "tool", "-> terminal(gh pr checks 3 --watch)")]}])
    d = run(env)
    k = by_key(d)
    assert k["WEB-1"]["stale"] and not k["WEB-2"]["stale"] and k["WEB-2"]["waiting"]
    assert k["WEB-3"]["ci"] and not k["WEB-3"]["stale"]
    assert d["need_look"] == 1 and d["stale_minutes"] == 10 and d["quiet_minutes"] is None


def test_finished_agents_never_alarm(env):
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "status": "failed", "idle": 300,
                                       "events": [(300, "tool", "-> terminal(ls)")]}], completed=NOW - timedelta(hours=5))
    a = by_key(run(env))["ABC-1"]
    assert a["state"] == "finished" and not a["stale"] and not a["quiet"]


# ---------------------------------------------------------------- finished window


def test_finished_window(env):
    write_deleg(env.live, "deleg_old", [{"goal": "Build ABC-1", "status": "completed", "idle": 13 * 60}], completed=NOW - timedelta(hours=13))
    write_deleg(env.live, "deleg_new", [{"goal": "Build ABC-2", "status": "completed", "idle": 11 * 60}], completed=NOW - timedelta(hours=11))
    write_deleg(env.live, "deleg_lost", [{"goal": "Build ABC-3", "idle": 13 * 60, "events": [(13 * 60, "tool", "-> terminal(ls)")]}],
                started=NOW - timedelta(hours=14))
    assert set(by_key(run(env))) == {"ABC-2"}  # 12h default; a 'running' run silent past the window is lost
    env.settings["agent_dead_hours"] = 0  # not called interrupted: still dropped once silent past the window
    assert set(by_key(run(env))) == {"ABC-2"}
    del env.settings["agent_dead_hours"]
    env.settings["agent_finished_hours"] = 0
    assert set(by_key(run(env))) == set()
    env.settings["agent_finished_hours"] = 24
    assert set(by_key(run(env))) == {"ABC-1", "ABC-2", "ABC-3"}


def test_settings_clamped_and_defaults(env):
    ag = env.ag
    assert (ag.global_thresholds(), ag.finished_hours(), ag.poll_seconds(), ag.agents_enabled(), ag.badges_enabled()) == ((15, 45), 12, 15, True, True)
    env.settings.update({"agent_poll_seconds": 1, "agent_stale_minutes": "x", "agents_tab": "off", "agent_badges": False})
    assert (ag.poll_seconds(), ag.global_thresholds(), ag.agents_enabled(), ag.badges_enabled()) == (5, (15, 45), False, False)


# ---------------------------------------------------------------- self-reported stages


def test_report_maps_to_calling_subagent(env, registry):
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1 the thing", "idle": 1, "events": [(1, "tool", "-> terminal(ls)")]}])
    registry["sa-0-abcd"] = {"delegation_id": "deleg_a", "goal": "Build ABC-1 the thing"}
    out = env.ag.report_stage("self_review", note="diff looks fine", task_id="sa-0-abcd")
    assert out["mapped_to"] == "deleg_a:0" and out["key"] == "ABC-1" and "warning" not in out
    a = by_key(run(env))["ABC-1"]
    assert (a["stage"], a["stage_source"], a["note"]) == ("self_review", "reported", "diff looks fine")


def test_report_picks_task_by_goal_in_multi_task_batch(env, registry):
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "idle": 1}, {"goal": "Build ABC-2", "idle": 1}])
    registry["custom-id"] = {"delegation_id": "deleg_a", "goal": "Build  ABC-2"}
    assert env.ag.report_stage("ci", task_id="custom-id")["mapped_to"] == "deleg_a:1"
    registry["sa-1-ffff"] = {"delegation_id": "deleg_a", "goal": "something the manifest doesn't have"}
    assert env.ag.resolve_task("sa-1-ffff")["index"] == 1  # falls back to the subagent id's index
    assert env.ag.resolve_task("unknown") is None and env.ag.resolve_task(None) is None


def test_report_priority_over_hints(env, registry):
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "idle": 1, "events": [(2, "tool", "-> terminal(gh pr checks 9)")]}])
    assert by_key(run(env))["ABC-1"]["stage"] == "ci"  # hint
    registry["sa-0-x"] = {"delegation_id": "deleg_a", "goal": "Build ABC-1"}
    env.ag.report_stage("in_review", task_id="sa-0-x")
    assert by_key(run(env))["ABC-1"]["stage"] == "in_review"


def test_report_by_key_without_subagent(env):
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "idle": 1}], started=NOW - timedelta(minutes=30))
    out = env.ag.report_stage("fixing", key="ABC-1")
    assert out["mapped_to"] == "key ABC-1"
    assert by_key(run(env))["ABC-1"]["stage"] == "fixing"
    d = json.loads((env.core.data_dir() / "stages.json").read_text())
    d["by_key"]["ABC-1"]["ts"] = (NOW - timedelta(hours=2)).timestamp()  # report older than this run: ignored
    (env.core.data_dir() / "stages.json").write_text(json.dumps(d))
    assert by_key(run(env))["ABC-1"]["stage_source"] == "default"


def test_report_validation(env):
    with pytest.raises(env.core.WorkboardError):
        env.ag.report_stage("Not A Step", key="ABC-1")
    with pytest.raises(env.core.WorkboardError):
        env.ag.report_stage("coding")  # no subagent, no key
    assert "warning" in env.ag.report_stage("bogus", key="ABC-1")


def test_unknown_reported_stage_falls_back(env):
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "idle": 1}], started=NOW - timedelta(minutes=5))
    env.ag.report_stage("bogus", key="ABC-1")
    assert by_key(run(env))["ABC-1"]["stage"] == "coding"


def test_stage_store_owner_only_and_locked(env, monkeypatch):
    seen = []
    real = env.core._file_lock

    def spy():
        seen.append(1)
        return real()
    monkeypatch.setattr(env.core, "_file_lock", spy)
    env.ag.report_stage("coding", key="ABC-1")
    p = env.core.data_dir() / "stages.json"
    assert seen and stat.S_IMODE(p.stat().st_mode) == 0o600 and stat.S_IMODE(p.parent.stat().st_mode) == 0o700


def test_stage_since_kept_while_step_unchanged(env):
    env.ag.report_stage("coding", key="ABC-1")
    first = env.ag.load_stages()["by_key"]["ABC-1"]["since"]
    env.ag.report_stage("coding", key="ABC-1", note="still")
    assert env.ag.load_stages()["by_key"]["ABC-1"]["since"] == first


def test_old_stage_reports_expire(env):
    env.ag.report_stage("coding", key="ABC-1")
    p = env.core.data_dir() / "stages.json"
    d = json.loads(p.read_text())
    d["by_key"]["ABC-1"]["ts"] = 0
    p.write_text(json.dumps(d))
    assert env.ag.load_stages()["by_key"] == {}


# ---------------------------------------------------------------- tool + routes


@pytest.fixture
def tools(env):
    pkg = types.ModuleType("wb_pkg2")
    pkg.__path__ = [str(ROOT)]
    sys.modules["wb_pkg2"] = pkg
    sys.modules["wb_pkg2.workboard_core"] = env.core
    sys.modules["wb_pkg2.workboard_agents"] = env.ag
    spec = importlib.util.spec_from_file_location("wb_pkg2.tools", ROOT / "__init__.py")
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "wb_pkg2"
    spec.loader.exec_module(mod)
    return mod


def test_agent_stage_tool_registered_without_jira(tools, env, monkeypatch):
    for k in ("JIRA_API_TOKEN", "JIRA_BASE_URL", "JIRA_EMAIL"):
        monkeypatch.delenv(k, raising=False)
    seen = {}

    class Ctx:
        def register_tool(self, **kw):
            seen[kw["name"]] = kw
    tools.register(Ctx())
    assert set(seen) == {"workboard_board", "workboard_note", "agent_stage"}
    assert seen["agent_stage"]["check_fn"]() is True and seen["workboard_board"]["check_fn"]() is False
    env.settings["agents_tab"] = False
    assert seen["agent_stage"]["check_fn"]() is False
    assert seen["agent_stage"]["schema"]["parameters"]["required"] == ["stage"]


def test_agent_stage_tool_passes_task_id(tools, env, registry):
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "idle": 1}])
    registry["sa-0-q"] = {"delegation_id": "deleg_a", "goal": "Build ABC-1"}
    h = tools._wrap(tools._stage, wants_task=True)
    out = json.loads(h({"stage": "ci"}, task_id="sa-0-q", session_id="s", user_task="u"))
    assert out["ok"] and out["mapped_to"] == "deleg_a:0"
    assert json.loads(h({"stage": "ci"}))["ok"] is False  # top-level call without key: readable error
    assert json.loads(h({"stage": "not a step"}, task_id="sa-0-q"))["ok"] is False


def test_agents_route_is_read_only(env):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    sys.modules["workboard_core"] = env.core
    sys.modules["workboard_agents"] = env.ag
    spec = importlib.util.spec_from_file_location("wb_api2", ROOT / "dashboard" / "plugin_api.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "idle": 1, "events": [(1, "tool", "-> terminal(ls)")]}])
    app = fastapi.FastAPI()
    app.include_router(m.router)
    c = TestClient(app)
    d = c.get("/agents").json()
    assert d["running"] == 1 and d["agents"][0]["key"] == "ABC-1" and d["poll_seconds"] == 15
    writes = sorted((r.path, sorted(r.methods)) for r in m.router.routes if set(r.methods) - {"GET", "HEAD"})
    assert writes == [("/note/{key}", ["DELETE"])]  # nothing can stop, steer or edit an agent


def test_status_reports_agents_flag(env):
    assert env.core.status()["agents"] is True
    env.settings["agents_tab"] = "false"
    assert env.core.status()["agents"] is False


def test_new_settings_defaults_match_the_code(env):
    import yaml
    schema = yaml.safe_load((ROOT / "plugin.yaml").read_text())["config_schema"]
    assert schema["agent_dead_hours"]["default"] == env.ag.DEFAULT_DEAD_H == 6
    assert schema["key_hints"]["default"] == env.ag.DEFAULT_KEY_HINTS
    assert all(k in (ROOT / "README.md").read_text() for k in ("key_hints", "agent_dead_hours", "interrupted"))


def test_versions_agree_everywhere():
    import re
    import yaml
    v = yaml.safe_load((ROOT / "plugin.yaml").read_text())["version"]
    assert re.search(r"^## (\S+) \(", (ROOT / "CHANGELOG.md").read_text(), re.M).group(1) == v
    assert json.loads((ROOT / "dashboard" / "manifest.json").read_text())["version"] == v
    assert "agent_stage" in yaml.safe_load((ROOT / "plugin.yaml").read_text())["provides_tools"]
    assert re.search(r"const VERSION = '([^']+)'", (ROOT / "desktop" / "plugin.js").read_text()).group(1) == v


# ---------------------------------------------------------------- interrupted (dead) runs, 0.3.1


def started_at(env, monkeypatch, minutes_ago):
    """This process (the gateway) started ``minutes_ago``."""
    monkeypatch.setattr(env.ag, "process_start_time", lambda: (NOW - timedelta(minutes=minutes_ago)).timestamp())


def test_interrupted_when_silent_since_before_process_start_registry_absent(env, monkeypatch):
    started_at(env, monkeypatch, 20)
    write_deleg(env.live, "deleg_dead", [{"goal": "Build ABC-1", "idle": 45, "events": [(45, "tool", "-> terminal(sleep 540)")]}])
    write_deleg(env.live, "deleg_new", [{"goal": "Build ABC-2", "idle": 5, "events": [(5, "tool", "-> terminal(ls)")]}])
    d = run(env)
    dead, alive = by_key(d)["ABC-1"], by_key(d)["ABC-2"]
    assert dead["interrupted"] and dead["state"] == "interrupted" and dead["status"] == "interrupted" and dead["finished"]
    assert not alive["interrupted"] and alive["state"] == "active"
    assert dead["finished_at"] == dead["last_activity"] and d["liveness"] == "start-time"


def test_registry_keeps_live_children_alive(env, monkeypatch):
    started_at(env, monkeypatch, 20)
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "idle": 30, "events": [(30, "tool", "-> terminal(sleep 3000)")]},
                                      {"goal": "Build ABC-2", "idle": 30, "events": [(30, "tool", "-> terminal(sleep 3000)")]},
                                      {"goal": "Build ABC-3", "idle": 30, "events": [(30, "tool", "-> terminal(sleep 3000)")]}])
    write_deleg(env.live, "deleg_b", [{"goal": "Build ABC-4", "idle": 30, "events": [(30, "tool", "-> terminal(sleep 3000)")]}])
    write_deleg(env.live, "deleg_c", [{"goal": "Build ABC-5", "idle": 30, "events": [(30, "tool", "-> terminal(sleep 3000)")]}])
    live = [("deleg_a", 0, "Build ABC-1"),  # sa-0-...: by task index
            ("deleg_a", None, "Build ABC-2"),  # custom id: by goal
            ("deleg_b", None, "something else"),  # one-task batch: the delegation alone
            ("", None, "Build ABC-5")]  # record without a delegation id: by goal
    monkeypatch.setattr(env.ag, "live_subagents", lambda: live)
    d = run(env)
    k = by_key(d)
    assert {x: k[x]["interrupted"] for x in k} == {"ABC-1": False, "ABC-2": False, "ABC-3": True, "ABC-4": False, "ABC-5": False}
    assert d["liveness"] == "registry"
    started_at(env, monkeypatch, 40)  # wrote after this process started: another process may run it
    assert not by_key(run(env))["ABC-3"]["interrupted"]


def test_dead_hours_catch_other_process_orphans(env, monkeypatch):
    env.settings["flows"] = [{"id": "f", "match": ["*"], "stages": [{"id": "work"}, {"id": "done"}]}]
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "idle": 7 * 60, "events": [(7 * 60, "tool", "-> terminal(ls)")]}],
                started=NOW - timedelta(hours=8))
    d = run(env)  # this process started "long ago" (0): only the dead-hours rule applies
    assert by_key(d)["ABC-1"]["interrupted"] and d["dead_hours"] == 6
    env.settings["agent_dead_hours"] = 10
    assert by_key(run(env))["ABC-1"]["state"] == "stuck"
    env.settings["agent_dead_hours"] = 0  # off
    assert by_key(run(env))["ABC-1"]["state"] == "stuck"


def test_out_of_process_only_dead_hours(env, monkeypatch):
    started_at(env, monkeypatch, 5)
    monkeypatch.setattr(env.ag, "_in_process", lambda: False)
    monkeypatch.setattr(env.ag, "live_subagents", lambda: [])
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "idle": 30, "events": [(30, "tool", "-> terminal(sleep 3000)")]}])
    d = run(env)
    assert not by_key(d)["ABC-1"]["interrupted"] and d["liveness"] == "dead-hours"


def test_live_subagents_reads_registry_and_never_raises(env, monkeypatch):
    import threading
    real = env.orig.live_subagents
    for name in ("agent", "agent.subagents"):
        monkeypatch.setitem(sys.modules, name, sys.modules.get(name) or types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "agent.subagents.registry", None)  # import fails
    assert real() is None
    broken = types.ModuleType("agent.subagents.registry")  # renamed internals
    monkeypatch.setitem(sys.modules, "agent.subagents.registry", broken)
    monkeypatch.setattr(sys.modules["agent.subagents"], "registry", broken, raising=False)
    assert real() is None
    reg = types.ModuleType("agent.subagents.registry")
    reg._active_subagents_lock = threading.Lock()
    reg._active_subagents = {"sa-2-abcd": {"delegation_id": "deleg_x", "goal": "Build  ABC-1\n now"},
                             "custom": {"delegation_id": None, "goal": "Other"}, "bad": None}
    monkeypatch.setitem(sys.modules, "agent.subagents.registry", reg)
    monkeypatch.setattr(sys.modules["agent.subagents"], "registry", reg, raising=False)
    assert real() == [("deleg_x", 2, "Build ABC-1 now"), ("", None, "Other")]


def test_process_start_and_isolation_probe(env, monkeypatch):
    import subprocess
    import time as _t
    st = env.orig.process_start_time()
    assert isinstance(st, float) and 0 < st <= _t.time() + 1
    try:
        etimes = int(subprocess.run(["ps", "-o", "etimes=", "-p", str(os.getpid())], capture_output=True, text=True).stdout)
    except (OSError, ValueError):
        etimes = None
    if etimes is not None and Path("/proc/self/stat").exists():
        assert abs(st - (_t.time() - etimes)) < 2.5  # really this process's start, not the import time
    probe = env.orig._in_process
    mod = types.ModuleType("hermes_cli.config")
    cfg = {"plugins": {"isolation": "host"}}
    mod.load_config_readonly = lambda: cfg
    monkeypatch.setitem(sys.modules, "hermes_cli", sys.modules.get("hermes_cli") or types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.config", mod)
    monkeypatch.setattr(sys.modules["hermes_cli"], "config", mod, raising=False)
    assert probe() is False
    cfg["plugins"] = {}
    assert probe() is True  # Hermes's default
    mod.load_config_readonly = lambda: 1 / 0
    assert probe() is True


def test_interrupted_never_alarms_and_is_never_counted(env, monkeypatch):
    started_at(env, monkeypatch, 10)
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "idle": 90, "events": [(90, "tool", "-> terminal(npm test)")]},
                                      {"goal": "Build ABC-2", "idle": 20, "events": [(20, "tool", "-> terminal(npm test)")]}],
                started=NOW - timedelta(minutes=100))
    env.ag.report_stage("self_review", key="ABC-1")
    p = env.core.data_dir() / "stages.json"
    s = json.loads(p.read_text())
    s["by_key"]["ABC-1"]["ts"] = s["by_key"]["ABC-1"]["since"] = (NOW - timedelta(minutes=95)).timestamp()
    p.write_text(json.dumps(s))
    d = run(env)
    a, b = by_key(d)["ABC-1"], by_key(d)["ABC-2"]
    assert a["state"] == b["state"] == "interrupted"
    assert not (a["stale"] or a["quiet"] or a["failed"] or a["waiting"] or a["ci"])
    assert a["stage"] == "self_review" and a["timeline"][2]["state"] == "current"  # keeps the step it died in
    assert b["stage"] == "coding"  # never reported: the flow's start step, not Done
    assert d["need_look"] == 0 and d["quiet_count"] == 0 and d["running"] == 0 and d["interrupted_count"] == 2


def test_interrupted_kept_only_within_finished_window(env):
    write_deleg(env.live, "deleg_a", [{"goal": "Build ABC-1", "idle": 54 * 60}], started=NOW - timedelta(hours=55))
    write_deleg(env.live, "deleg_b", [{"goal": "Build ABC-2", "idle": 7 * 60}], started=NOW - timedelta(hours=8))
    assert set(by_key(run(env))) == {"ABC-2"}  # 2 days silent: past the 12h window
    env.settings["agent_finished_hours"] = 72
    assert by_key(run(env))["ABC-1"]["interrupted"]


# ---------------------------------------------------------------- newest run wins per card


def test_newest_run_wins_and_lists_earlier_runs(env, monkeypatch):
    started_at(env, monkeypatch, 15)
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-1 (3 pts): first try", "status": "completed", "idle": 200}],
                started=NOW - timedelta(minutes=300), completed=NOW - timedelta(minutes=200))
    write_deleg(env.live, "deleg_2", [{"goal": "Build ABC-1 again", "idle": 50, "events": [(50, "tool", "-> terminal(ls)")]}],
                started=NOW - timedelta(minutes=120))
    write_deleg(env.live, "deleg_3", [{"goal": "Finish ABC-1 after the restart", "idle": 2, "events": [(2, "tool", "-> terminal(ls)")]}],
                started=NOW - timedelta(minutes=10))
    d = run(env)
    mine = [a for a in d["agents"] if a["key"] == "ABC-1"]
    assert len(mine) == 1 and mine[0]["id"] == "deleg_3:0" and mine[0]["state"] == "active"
    er = mine[0]["earlier_runs"]
    assert [(r["id"], r["state"]) for r in er] == [("deleg_2:0", "superseded"), ("deleg_1:0", "finished")]  # a newer run exists
    assert er[0]["stage_label"] == "Coding" and er[0]["started"] < mine[0]["started"] and er[1]["finished_at"]
    assert d["interrupted_count"] == 0 and d["running"] == 1


def test_older_running_run_still_counted_as_running(env):
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-1", "idle": 1}], started=NOW - timedelta(minutes=60))
    write_deleg(env.live, "deleg_2", [{"goal": "Review ABC-1", "idle": 1}], started=NOW - timedelta(minutes=30))
    d = run(env)
    assert len(d["agents"]) == 1 and d["agents"][0]["id"] == "deleg_2:0" and d["running"] == 2


def test_newest_interrupted_beats_an_older_finished_run(env, monkeypatch):
    """0.4.0: the card's latest run died and nothing newer exists: it stays visible (real stopped work)."""
    started_at(env, monkeypatch, 15)
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-1", "status": "completed", "idle": 100}],
                started=NOW - timedelta(minutes=200), completed=NOW - timedelta(minutes=100))
    write_deleg(env.live, "deleg_2", [{"goal": "Fix ABC-1 review", "idle": 30}], started=NOW - timedelta(minutes=60))
    d = run(env)
    a = by_key(d)["ABC-1"]
    assert a["id"] == "deleg_2:0" and a["state"] == "interrupted" and [r["id"] for r in a["earlier_runs"]] == ["deleg_1:0"]
    assert d["interrupted_count"] == 1


def test_an_older_running_run_beats_a_newer_interrupted_one(env, monkeypatch):
    started_at(env, monkeypatch, 15)
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-1", "idle": 1}], started=NOW - timedelta(minutes=90))
    write_deleg(env.live, "deleg_2", [{"goal": "Fix ABC-1 review", "idle": 30}], started=NOW - timedelta(minutes=60))
    a = by_key(run(env))["ABC-1"]
    assert a["id"] == "deleg_1:0" and a["state"] == "active"
    assert [(r["id"], r["state"]) for r in a["earlier_runs"]] == [("deleg_2:0", "superseded")]


def test_interrupted_alone_is_shown(env, monkeypatch):
    started_at(env, monkeypatch, 15)
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-1", "idle": 40}], started=NOW - timedelta(minutes=90))
    write_deleg(env.live, "deleg_2", [{"goal": "Build ABC-1 part 2", "idle": 30}], started=NOW - timedelta(minutes=60))
    a = by_key(run(env))["ABC-1"]
    assert a["interrupted"] and a["id"] == "deleg_2:0" and [r["id"] for r in a["earlier_runs"]] == ["deleg_1:0"]


def test_runs_without_a_card_key_stay_apart(env):
    write_deleg(env.live, "deleg_1", [{"goal": "Find out whether the backup works", "idle": 1},
                                      {"goal": "Find out whether the backup works", "idle": 1}])
    d = run(env)
    assert len(d["agents"]) == 2 and all(not a["keyed"] and a["earlier_runs"] == [] for a in d["agents"])


def test_earlier_runs_capped(env):
    for i in range(14):
        write_deleg(env.live, f"deleg_{i:02d}", [{"goal": f"Build ABC-1 try {i}", "status": "completed", "idle": 10}],
                    started=NOW - timedelta(minutes=200 - i), completed=NOW - timedelta(minutes=10))
    d = run(env)
    assert len(d["agents"]) == 1 and len(d["agents"][0]["earlier_runs"]) == 10 and d["agents"][0]["id"] == "deleg_13:0"


# ---------------------------------------------------------------- keys for resumed runs


RESUME = "The desktop app is back. Resume from ~/.hermes/cache/scratch/resume-2185.md and push."
WT = "The desktop app restarted and stopped you mid-task. ~/code/wt-2186 has 4 uncommitted files."


def test_resumed_run_key_from_path_takes_the_prefix_of_other_runs(env, monkeypatch):
    started_at(env, monkeypatch, 15)
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-2185 (5 pts): the side panel", "idle": 50},
                                      {"goal": "Build ABC-2186 (2 pts): the hours grid", "idle": 50}], started=NOW - timedelta(minutes=120))
    write_deleg(env.live, "deleg_2", [{"goal": RESUME, "idle": 1, "events": [(1, "tool", "-> terminal(ls)")]},
                                      {"goal": WT, "idle": 1, "events": [(1, "tool", "-> terminal(ls)")]}], started=NOW - timedelta(minutes=10))
    d = run(env)
    k = by_key(d)
    assert set(k) == {"ABC-2185", "ABC-2186"} and len(d["agents"]) == 2
    assert k["ABC-2185"]["id"] == "deleg_2:0" and k["ABC-2185"]["key_source"] == "hint" and k["ABC-2185"]["keyed"]
    assert k["ABC-2186"]["id"] == "deleg_2:1" and k["ABC-2186"]["earlier_runs"][0]["state"] == "superseded"
    assert k["ABC-2185"]["flow"] == "code"


def test_work_path_hint_beats_a_base_ticket_mentioned_first(env, monkeypatch):
    started_at(env, monkeypatch, 15)
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-2205 (5 pts): the endpoint", "idle": 1},
                                      {"goal": "Build ABC-2206 (3 pts): stacked on ABC-2205", "idle": 50}],
                started=NOW - timedelta(minutes=120))
    resume = ("The desktop app restarted and stopped you mid-task. ~/code/wt-2206 has 4 uncommitted files. "
              "IMPORTANT: #620 (your base, ABC-2205) is out of draft.")
    write_deleg(env.live, "deleg_2", [{"goal": resume, "idle": 1}], started=NOW - timedelta(minutes=10))
    k = by_key(run(env))
    assert k["ABC-2206"]["id"] == "deleg_2:0" and k["ABC-2206"]["key_source"] == "hint"
    assert k["ABC-2206"]["earlier_runs"][0]["id"] == "deleg_1:1" and k["ABC-2205"]["id"] == "deleg_1:0"
    assert k["ABC-2205"]["earlier_runs"] == []  # the base ticket's card keeps its own run


def test_pr_only_run_joins_the_card_that_worked_on_that_pr(env, monkeypatch):
    started_at(env, monkeypatch, 15)
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-5 (5 pts): endpoint", "idle": 50,
                                       "events": [(60, "tool", "-> terminal(gh pr create --draft)"), (55, "result", "ok: https://github.com/o/r/pull/620\n"),
                                                  (50, "tool", "-> terminal(gh pr checks 620)")]},
                                      {"goal": "Build ABC-6", "idle": 50, "events": [(50, "tool", "-> terminal(gh pr view 700)")]},
                                      {"goal": "Build ABC-7", "idle": 50, "events": [(50, "tool", "-> terminal(gh pr view 700)")]}],
                started=NOW - timedelta(minutes=120))
    write_deleg(env.live, "deleg_2", [{"goal": "The app restarted while you waited on CI. PR #620 is pushed; finish up.", "idle": 1},
                                      {"goal": "Rebase PR #700 now", "idle": 1}, {"goal": "Look at PR #999", "idle": 1}],
                started=NOW - timedelta(minutes=10))
    d = run(env)
    k = by_key(d)
    assert k["ABC-5"]["id"] == "deleg_2:0" and k["ABC-5"]["key_source"] == "pr-link" and k["ABC-5"]["flow"] == "code"
    assert k["ABC-5"]["earlier_runs"][0]["id"] == "deleg_1:0"
    assert k["#700"]["key_source"] == "pr" and k["#999"]["key_source"] == "pr"  # two cards on #700 / nobody on #999


def test_hint_number_without_a_known_prefix_is_not_a_key(env):
    write_deleg(env.live, "deleg_1", [{"goal": RESUME, "idle": 1}])
    write_deleg(env.live, "deleg_2", [{"goal": "Build ABC-7", "idle": 1}, {"goal": "Build XY-7", "idle": 1},
                                      {"goal": "Resume from resume-7.md", "idle": 1}])
    d = run(env)
    res = [a for a in d["agents"] if a["goal"] in (RESUME, "Resume from resume-7.md")]
    assert len(res) == 2 and all(not a["keyed"] and a["key_source"] == "none" for a in res)  # unknown / ambiguous


def test_key_hints_setting(env):
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-42", "idle": 1}])
    write_deleg(env.live, "deleg_2", [{"goal": "Pick up ticket42 again", "idle": 1},
                                      {"goal": "Continue on branch feat/xy-9", "idle": 1},
                                      {"goal": RESUME + " (PR #77)", "idle": 1}])
    env.settings["key_hints"] = json.dumps([r"ticket(\d+)", r"feat/([a-z]+-\d+)", "([", "no-group"])
    d = run(env)
    keys = {a["goal"][:12]: a["key"] for a in d["agents"]}
    assert keys["Pick up tick"] == "ABC-42" and keys["Continue on "] == "XY-9" and keys["The desktop "] == "#77"
    assert sum("key hints" in e for e in d["flow_errors"]) == 2
    env.settings["key_hints"] = "ticket(\\d+)\nwt-(\\d+)"  # one per line works too
    assert [h.pattern for h in env.ag.key_hints()] == [r"ticket(\d+)", r"wt-(\d+)"]
    env.settings["key_hints"] = []
    assert env.ag.key_hints() == []
    del env.settings["key_hints"]
    assert [h.pattern for h in env.ag.key_hints()] == env.ag.DEFAULT_KEY_HINTS


def test_self_reported_key_wins(env, registry):
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-2185", "idle": 30}], started=NOW - timedelta(minutes=90))
    write_deleg(env.live, "deleg_2", [{"goal": RESUME, "idle": 1}], started=NOW - timedelta(minutes=10))
    registry["sa-0-r"] = {"delegation_id": "deleg_2", "goal": RESUME}
    out = env.ag.report_stage("fixing", key="ABC-9", task_id="sa-0-r")
    assert out["mapped_to"] == "deleg_2:0"
    k = by_key(run(env))
    assert k["ABC-9"]["id"] == "deleg_2:0" and k["ABC-9"]["key_source"] == "reported" and k["ABC-9"]["stage"] == "fixing"
    assert k["ABC-2185"]["id"] == "deleg_1:0"
    # beats a key in the goal too, and any key the agent passes counts (even one the key pattern wouldn't find)
    registry["sa-0-g"] = {"delegation_id": "deleg_1", "goal": "Build ABC-2185"}
    env.ag.report_stage("coding", key="T123", task_id="sa-0-g")
    k = by_key(run(env))
    assert k["T123"]["id"] == "deleg_1:0" and k["T123"]["key_source"] == "reported" and "ABC-2185" not in k
    # a 0.3.0 report (no 'explicit' flag) whose key was just a short goal is not a card key
    p = env.core.data_dir() / "stages.json"
    s = json.loads(p.read_text())
    s["by_task"]["deleg_2:0"] = {**s["by_task"]["deleg_2:0"], "key": "The desktop app is", "explicit": None}
    p.write_text(json.dumps(s))
    a = [x for x in run(env)["agents"] if x["id"] == "deleg_2:0"][0]
    assert a["key"] == "ABC-2185" and a["key_source"] == "hint"
    # a reported key also teaches the prefix for other resumed runs
    s["by_task"]["deleg_2:0"]["key"] = "ABC-2185"
    p.write_text(json.dumps(s))
    assert env.ag.known_keys([("deleg_2", {}, {"index": 0, "goal": RESUME})], env.ag.load_stages(),
                             env.ag.key_regex()) == {"2185": {"ABC-2185"}}



# ---------------------------------------------------------------- 0.4.0: PR lookups (gh), PR titles name cards


class FakeGh:
    """Stands in for subprocess.run at the gh boundary: PR number -> (state, title) | an exception | (rc, stderr)."""

    def __init__(self, prs):
        self.prs, self.calls = prs, []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        assert cmd[:3] == ["gh", "pr", "view"] and "--json" in cmd and kw.get("timeout")
        v = self.prs.get(cmd[3])
        if isinstance(v, BaseException):
            raise v
        if isinstance(v, tuple) and isinstance(v[0], int):
            return types.SimpleNamespace(returncode=v[0], stdout="", stderr=v[1])
        if v is None:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="no pull requests found")
        if isinstance(v, str):
            return types.SimpleNamespace(returncode=0, stdout=v, stderr="")
        repo = cmd[cmd.index("--repo") + 1]
        return types.SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
            {"state": v[0], "title": v[1], "url": f"https://github.com/{repo}/pull/{cmd[3]}"}))


def gh_on(env, monkeypatch, prs, repo="o/r"):
    fake = FakeGh(prs)
    monkeypatch.setattr(env.src, "_RUN", fake)
    env.settings["pr_lookup"] = "gh"
    if repo:
        env.settings["pr_repo"] = repo
    return fake


def test_pr_lookup_off_by_default_never_runs_gh(env):
    write_deleg(env.live, "deleg_1", [{"goal": "Finish PR #620", "idle": 1}])
    d = run(env)
    assert d["pr_lookup"] == "off" and env.gh_calls == [] and by_key(d)["#620"]["key_source"] == "pr"
    assert env.src.lookup_prs([("o/r", "620")]) == {}


def test_repos_found_in_transcript_lines(env):
    r = env.src.repos_in
    assert r("terminal ok: https://github.com/acme/app/pull/620\n") == {"620": "acme/app"}
    assert r("terminal(gh pr checks 77 -R acme/app --watch)") == {"77": "acme/app"}
    assert r("terminal(gh pr view 78 --repo acme/app.js --json state)") == {"78": "acme/app.js"}
    assert r("terminal(grep -R apps/web/app/ src | gh pr view 5)") == {}  # grep's -R isn't a repo
    assert r("terminal(gh pr diff 5 -R apps/web/app/)") == {}  # a path, not owner/repo
    assert r("ok: https://github.com/acme/app/pull/61 …(+885 chars)") == {}  # truncated number


def test_gh_lookup_is_cached_with_ttls(env, monkeypatch):
    fake = gh_on(env, monkeypatch, {"1": ("OPEN", "ABC-1: x"), "2": ("MERGED", "ABC-2: y")})
    t0 = time_now = 1_000_000.0
    got = env.src.lookup_prs([("o/r", "1"), ("o/r", "2")], now=t0)
    assert got["o/r#1"]["state"] == "OPEN" and got["o/r#2"]["title"] == "ABC-2: y" and len(fake.calls) == 2
    env.src.lookup_prs([("o/r", "1"), ("o/r", "2")], now=time.time() + 60)
    assert len(fake.calls) == 2  # fresh: no gh
    env.src.lookup_prs([("o/r", "1"), ("o/r", "2")], now=time.time() + env.src.PR_TTL_S + 5)
    assert [c[3] for c in fake.calls[2:]] == ["1"]  # open PRs re-checked after 5 min, merged ones kept for an hour
    p = env.core.data_dir() / "prs.json"
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and json.loads(p.read_text())["o/r#2"]["state"] == "MERGED"
    del time_now


def test_gh_cache_writes_are_locked(env, monkeypatch):
    gh_on(env, monkeypatch, {"1": ("OPEN", "ABC-1: x")})
    seen = []
    real = env.core._file_lock

    def spy():
        seen.append(1)
        return real()
    monkeypatch.setattr(env.core, "_file_lock", spy)
    env.src.lookup_prs([("o/r", "1")])
    assert seen


def test_gh_failures_are_unknown_and_never_leak(env, monkeypatch):
    import subprocess
    fake = gh_on(env, monkeypatch, {"1": subprocess.TimeoutExpired("gh", 6), "2": FileNotFoundError("gh"),
                                    "3": (4, "HTTP 401: Bad credentials ghp_SECRETTOKEN"), "4": "not json",
                                    "5": json.dumps({"state": "WEIRD"})})
    got = env.src.lookup_prs([("o/r", n) for n in "12345"])
    assert {k: v.get("state") for k, v in got.items()} == {f"o/r#{n}": None for n in "12345"}
    assert "timed out" in got["o/r#1"]["error"] and "not installed" in got["o/r#2"]["error"]
    assert got["o/r#3"]["error"] == "gh exited 4" and "SECRET" not in json.dumps(got)
    assert "SECRET" not in (env.core.data_dir() / "prs.json").read_text()
    env.src.lookup_prs([("o/r", n) for n in "12345"], now=time.time() + 30)
    assert len(fake.calls) == 5  # failures are cached for a minute too
    env.src.lookup_prs([("o/r", "1")], now=time.time() + env.src.PR_FAIL_TTL_S + 5)
    assert len(fake.calls) == 6
    assert env.src.gh_pr_view("bad repo", 1)["error"] and env.src.gh_pr_view("o/r", "1; rm -rf /")["error"]
    # a broken gh never breaks the board
    write_deleg(env.live, "deleg_1", [{"goal": "Finish PR #3", "idle": 1}])
    assert by_key(run(env))["#3"]["key_source"] == "pr"


def test_gh_lookup_runs_in_the_background(env, monkeypatch):
    import threading
    gate, done = threading.Event(), threading.Event()
    calls = []

    def slow(cmd, **kw):
        calls.append(cmd)
        gate.wait(5)
        done.set()
        return types.SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({"state": "OPEN", "title": "ABC-1: t", "url": ""}))
    monkeypatch.setattr(env.src, "_RUN", slow)
    env.settings["pr_lookup"] = "gh"
    env.src.BACKGROUND = True
    t = time.time()
    assert env.src.lookup_prs([("o/r", "1")]) == {} and time.time() - t < 1  # returns at once
    assert env.src.lookup_prs([("o/r", "1")]) == {} and len([c for c in calls]) <= 1  # in flight: not started twice
    gate.set()
    assert done.wait(5)
    for _ in range(50):
        if env.src.lookup_prs([("o/r", "1")]).get("o/r#1", {}).get("state") == "OPEN":
            break
        time.sleep(0.05)
    assert env.src.lookup_prs([("o/r", "1")])["o/r#1"]["title"] == "ABC-1: t" and len(calls) == 1


def test_lookups_capped_per_refresh_most_important_first(env, monkeypatch):
    fake = gh_on(env, monkeypatch, {str(n): ("OPEN", f"ABC-{n}: t") for n in range(1, 40)})
    env.src.lookup_prs([("o/r", str(n)) for n in range(30, 0, -1)])
    assert [c[3] for c in fake.calls] == [str(n) for n in range(30, 30 - env.src.MAX_LOOKUPS, -1)]


def test_pr_title_names_the_card_beating_ambiguous_inference(env, monkeypatch):
    started_at(env, monkeypatch, 15)
    write_deleg(env.live, "deleg_1", [
        {"goal": "Build ABC-5 (5 pts): endpoint", "idle": 50, "events": [
            (51, "tool", "-> terminal(gh pr create -R acme/app)"), (50, "result", "ok: https://github.com/acme/app/pull/620")]},
        {"goal": "Build ABC-6 (3 pts): stacked", "idle": 50, "events": [  # both say they opened it: ambiguous
            (51, "tool", "-> terminal(gh pr create -R acme/app)"), (50, "result", "ok: https://github.com/acme/app/pull/620")]}],
        started=NOW - timedelta(minutes=120))
    write_deleg(env.live, "deleg_2", [{"goal": "The app restarted. PR #620 is pushed; finish up.", "status": "completed", "idle": 5}],
                started=NOW - timedelta(minutes=10), completed=NOW - timedelta(minutes=5))
    k = by_key(run(env))
    assert k["#620"]["key_source"] == "pr"  # two cards touched #620 and no lookup: ambiguous
    fake = gh_on(env, monkeypatch, {"620": ("OPEN", "ABC-5: endpoint")}, repo=None)
    d = run(env)
    k = by_key(d)
    assert "#620" not in k and k["ABC-5"]["id"] == "deleg_2:0" and k["ABC-5"]["key_source"] == "pr-title"
    assert fake.calls[0][fake.calls[0].index("--repo") + 1] == "acme/app"  # repo learned from the transcripts
    assert k["ABC-5"]["pr_url"] == "https://github.com/acme/app/pull/620"
    # the dead ABC-5 run: a newer run exists -> superseded; ABC-6 (latest run, PR title names ABC-5) stays interrupted
    assert [(r["id"], r["state"]) for r in k["ABC-5"]["earlier_runs"]] == [("deleg_1:0", "superseded")]
    assert k["ABC-6"]["state"] == "interrupted" and d["interrupted_count"] == 1


def test_title_link_wins_over_a_single_keyed_run(env, monkeypatch):
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-6", "idle": 50, "events": [
        (51, "tool", "-> terminal(gh pr create --title x)"), (50, "result", "ok: https://github.com/o/r/pull/620")]}],
                started=NOW - timedelta(minutes=120))
    write_deleg(env.live, "deleg_2", [{"goal": "Finish PR #620", "idle": 1}], started=NOW - timedelta(minutes=10))
    assert by_key(run(env))["ABC-6"]["id"] == "deleg_2:0"  # 0.3.1 inference
    gh_on(env, monkeypatch, {"620": ("OPEN", "ABC-5: the real owner")})
    k = by_key(run(env))
    assert k["ABC-5"]["id"] == "deleg_2:0" and k["ABC-6"]["id"] == "deleg_1:0"


# ---------------------------------------------------------------- 0.4.0: superseding dead runs


def dead_run_on_pr(env, monkeypatch, key="ABC-1", pr="620"):
    started_at(env, monkeypatch, 15)
    write_deleg(env.live, "deleg_1", [{"goal": f"Build {key}", "idle": 60,
                                       "events": [(70, "tool", f"-> terminal(gh pr create)"), (69, "result", f"ok: https://github.com/o/r/pull/{pr}\n"),
                                                  (60, "tool", "-> terminal(python mutate.py)")]}], started=NOW - timedelta(minutes=120))
    env.ag.report_stage("self_review", key=key)
    p = env.core.data_dir() / "stages.json"
    s = json.loads(p.read_text())
    s["by_key"][key]["ts"] = s["by_key"][key]["since"] = (NOW - timedelta(minutes=110)).timestamp()
    p.write_text(json.dumps(s))


@pytest.mark.parametrize("state,superseded", [("OPEN", True), ("MERGED", True), ("CLOSED", False)])
def test_dead_latest_run_superseded_when_its_pr_is_open_or_merged(env, monkeypatch, state, superseded):
    dead_run_on_pr(env, monkeypatch)
    a = by_key(run(env))["ABC-1"]
    assert a["state"] == "interrupted" and a["stage"] == "self_review"  # no lookup: real stopped work stands out
    gh_on(env, monkeypatch, {"620": (state, "ABC-1: the thing")})
    d = run(env)
    a = by_key(d)["ABC-1"]
    if superseded:
        assert a["state"] == "superseded" and a["superseded"] and a["superseded_by"] == f"PR #620 {state.lower()}"
        assert a["stage"] == "done" and a["timeline"][-1]["state"] == "current" and a["interrupted"]
        assert d["interrupted_count"] == 0 and d["need_look"] == 0
    else:  # closed without merging: the work may still be needed
        assert a["state"] == "interrupted" and a["stage"] == "self_review" and d["interrupted_count"] == 1


def test_pr_named_for_another_card_doesnt_supersede(env, monkeypatch):
    dead_run_on_pr(env, monkeypatch)
    gh_on(env, monkeypatch, {"620": ("OPEN", "XYZ-9: somebody else's")})
    a = by_key(run(env))["ABC-1"]
    assert a["state"] == "interrupted" and a["pr"] is None  # opened it, but the title says it's XYZ-9's
    env.ag.report_stage("self_review", key="ABC-1", pr="#620")  # the agent insists: its chip, but no supersede
    a = by_key(run(env))["ABC-1"]
    assert a["pr"] == "#620" and a["pr_source"] == "reported" and a["state"] == "interrupted"
    p = env.core.data_dir() / "stages.json"  # back to no reported PR for the next check
    s = json.loads(p.read_text())
    s["by_key"]["ABC-1"]["ts"] = s["by_key"]["ABC-1"]["since"] = (NOW - timedelta(minutes=110)).timestamp()
    s["by_key"]["ABC-1"]["pr"] = None
    p.write_text(json.dumps(s))
    (env.core.data_dir() / "prs.json").unlink()
    gh_on(env, monkeypatch, {"620": ("OPEN", "Docs: no key in the title")})
    assert by_key(run(env))["ABC-1"]["state"] == "superseded"  # only ABC-1 worked on it


def test_dead_run_without_any_pr_stays(env, monkeypatch):
    started_at(env, monkeypatch, 15)
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-1", "idle": 60}], started=NOW - timedelta(minutes=120))
    fake = gh_on(env, monkeypatch, {})
    a = by_key(run(env))["ABC-1"]
    assert a["state"] == "interrupted" and fake.calls == []


def test_unkeyed_pr_card_superseded_by_its_own_pr(env, monkeypatch):
    started_at(env, monkeypatch, 15)
    write_deleg(env.live, "deleg_1", [{"goal": "Rebase PR #700 now", "idle": 60}], started=NOW - timedelta(minutes=120))
    gh_on(env, monkeypatch, {"700": ("MERGED", "Docs: tidy")})
    a = by_key(run(env))["#700"]
    assert a["state"] == "superseded" and a["superseded_by"] == "PR #700 merged"


# ---------------------------------------------------------------- 0.4.0: file job sources


def job_source(tmp, **over):
    d = tmp / "jobs"
    d.mkdir(exist_ok=True)
    src = {"id": "fixer", "label": "PR fixer", "dir": str(d), "log_glob": "*.job.log",
           "log_regex": r"^app-(?P<pr>\d+)-(?P<head>[0-9a-f]{6})-(?P<kind>[a-z]+(?:-[a-z])?)-(?P<id>[0-9a-z.]+)\.job\.log$",
           "lock_glob": "app-stack-*.lock", "status_glob": "app-stack-*.status", "result_file": "{base}.result",
           "kind_labels": {"develop-c": "develop", "develop-d": "develop"}, "stage": "fixing",
           "skip_regex": "^cmd:", "repo": "o/r"}
    src.update(over)
    return d, src


def write_job(d, pr, kind, lines, idle=1, head="abc123", jid="x1", result=None):
    """lines: [(minutes_ago, text)] written as '[HH:MM:SS] text'."""
    name = f"app-{pr}-{head}-{kind}-{jid}.job.log"
    p = d / name
    p.write_text("".join(f"[{hms(NOW - timedelta(minutes=m))}] {t}\n" for m, t in lines) + "session_id: local-abc\n")
    t = (NOW - timedelta(minutes=idle)).timestamp()
    os.utime(p, (t, t))
    if result is not None:
        (d / name.replace(".job.log", ".result")).write_text(json.dumps(result) if isinstance(result, dict) else result)
    return p


def hold(env, monkeypatch, *paths):
    keys = set()
    for p in paths:
        st = p.stat()
        keys.add((os.major(st.st_dev), os.minor(st.st_dev), st.st_ino))
    monkeypatch.setattr(env.src, "held_locks", lambda: keys)


def test_running_job_card_in_the_sources_step_and_counted(env, monkeypatch):
    d, src = job_source(env.tmp)
    env.settings["job_sources"] = [src]
    lock = d / "app-stack-620.lock"
    lock.write_text("")
    (d / "app-stack-620.status").write_text("#620: agent running\n")
    for n in (563, 565):  # lock files left behind by finished jobs: nobody holds them
        (d / f"app-stack-{n}.lock").write_text("")
    write_job(d, 620, "conflict", [(12, "preparing clone + deps"), (11, "clone ready in 14s"), (2, "agent running"),
                                   (2, "cmd: hermes chat --query-file /x/prompt.md")], idle=2)
    write_job(d, 620, "review", [(60, "preparing"), (40, "pushed")], idle=40, head="def456", result={"rc": 0})  # an older job
    hold(env, monkeypatch, lock)
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-9", "idle": 1}])
    d_ = run(env)
    a = by_key(d_)["#620"]
    assert a["job"]["source"] == "fixer" and a["job"]["kind_label"] == "conflict" and a["title"] == "PR #620 · conflict"
    assert a["status"] == "running" and not a["finished"] and a["stage_source"] == "source"
    assert a["last_action"] == "agent running" and a["actions"][0]["text"] == "agent running"  # 'cmd:' skipped
    assert a["started"] == (NOW - timedelta(minutes=12)).isoformat(timespec="seconds") and a["running_min"] == 12
    assert a["pr"] == "#620" and a["pr_url"] == "https://github.com/o/r/pull/620" and a["job"]["status_text"] == "#620: agent running"
    assert a["flow"] == "code" and a["stage"] == "fixing"  # the built-in flow matches every key, '#620' too
    assert d_["running"] == 2 and d_["jobs_running"] == 1 and d_["source_errors"] == []
    assert [(r["job"], r["state"]) for r in a["earlier_runs"]] == [("review", "finished")]  # only the newest log runs
    js = d_["job_sources"][0]
    assert (js["id"], js["running"], js["jobs"], js["error"]) == ("fixer", 1, 2, None)
    # with the PR's title the job joins its card's flow, in the source's step
    gh_on(env, monkeypatch, {"620": ("OPEN", "ABC-9: inbound ping")})
    d_ = run(env)
    a = by_key(d_)["ABC-9"]
    assert a["id"].startswith("job:fixer:") and a["key_source"] == "pr-title" and a["flow"] == "code" and a["stage"] == "fixing"
    assert "deleg_1:0" in [r["id"] for r in a["earlier_runs"]] and d_["running"] == 2  # the agent still counts


def test_job_states_from_results_done_words_and_kinds(env, monkeypatch):
    d, src = job_source(env.tmp)
    env.settings["job_sources"] = [src]
    write_job(d, 601, "review", [(30, "preparing"), (20, "pushed")], idle=20, result={"rc": 0})
    write_job(d, 602, "develop-d", [(30, "preparing"), (20, "agent stopped early (exit 130)")], idle=20, result={"rc": 1})
    write_job(d, 603, "conflict", [(30, "preparing"), (20, "agent running")], idle=20)  # no result, nothing holds it
    write_job(d, 604, "review", [(30, "preparing")], idle=20, result="not json")
    k = by_key(run(env))
    assert (k["#601"]["status"], k["#601"]["stage"], k["#601"]["failed"]) == ("completed", "done", False)
    assert (k["#602"]["status"], k["#602"]["failed"], k["#602"]["job"]["kind_label"]) == ("failed", True, "develop")
    assert k["#603"]["state"] == "interrupted" and k["#603"]["stage"] == "fixing"  # died where it was
    assert k["#604"]["status"] == "completed"
    src2 = {**src, "result_file": None, "done_words": ["done", "stopped"], "fail_words": ["error:"]}
    env.settings["job_sources"] = [src2]
    (d / "app-stack-605.status").write_text("#605: agent running")
    write_job(d, 605, "review", [(30, "agent running")], idle=20)
    write_job(d, 606, "review", [(30, "all done")], idle=20)
    write_job(d, 607, "review", [(30, "error: clone failed")], idle=20)
    write_job(d, 608, "review", [(30, "#608: stopped")], idle=20)
    (d / "app-stack-609.status").write_text("#609: done")  # left behind, but it says done
    write_job(d, 609, "review", [(30, "pushing")], idle=20)
    k = by_key(run(env))
    assert k["#609"]["status"] == "completed"
    assert k["#603"]["status"] == "completed"  # no result file configured, nothing left behind: done
    assert k["#605"]["state"] == "interrupted"  # a status left behind without a done word
    assert k["#606"]["status"] == k["#608"]["status"] == "completed" and k["#607"]["status"] == "failed"


def test_lock_file_alone_is_not_running_when_locks_are_checked(env, monkeypatch):
    d, src = job_source(env.tmp)
    env.settings["job_sources"] = [src]
    (d / "app-stack-620.lock").write_text("")
    write_job(d, 620, "conflict", [(10, "agent running")], idle=5, result={"rc": 0})
    a = by_key(run(env))["#620"]
    assert a["finished"] and a["status"] == "completed"


def test_lock_exists_mode_and_stale_lock_is_interrupted(env, monkeypatch):
    d, src = job_source(env.tmp, lock_check="exists", process_pattern=r"fixer\.py .*{pr}")
    env.settings["job_sources"] = [src]
    (d / "app-stack-620.lock").write_text("")
    write_job(d, 620, "conflict", [(40, "agent running")], idle=30)
    started_at(env, monkeypatch, 20)  # the gateway started after the log's last write and no process runs the job
    a = by_key(run(env))["#620"]
    assert a["state"] == "interrupted"
    monkeypatch.setattr(env.src, "_cmdlines", lambda: ["python3 fixer.py app 620 --job x"])
    a = by_key(run(env))["#620"]
    assert a["status"] == "running"
    monkeypatch.setattr(env.src, "_cmdlines", lambda: ["python3 fixer.py app 6201 --job x"])  # another PR
    assert by_key(run(env))["#620"]["state"] == "interrupted"
    started_at(env, monkeypatch, 60)  # wrote after the gateway started: trusted until dead hours
    assert by_key(run(env))["#620"]["status"] == "running"


def test_weak_lock_silent_past_dead_hours_is_interrupted(env, monkeypatch):
    d, src = job_source(env.tmp, lock_check="exists")
    env.settings["job_sources"] = [src]
    env.settings["agent_finished_hours"] = 24
    (d / "app-stack-620.lock").write_text("")
    write_job(d, 620, "conflict", [(7 * 60, "agent running")], idle=7 * 60)
    assert by_key(run(env))["#620"]["state"] == "interrupted"
    env.settings["agent_dead_hours"] = 0
    assert by_key(run(env))["#620"]["status"] == "running"


def test_process_pattern_alone_marks_running(env, monkeypatch):
    d, src = job_source(env.tmp, lock_glob=None, status_glob=None, process_pattern=r"fixer\.py .*{pr}")
    env.settings["job_sources"] = [src]
    write_job(d, 620, "review", [(10, "agent running")], idle=3)
    write_job(d, 620, "conflict", [(50, "agent running")], idle=40, head="def456")
    monkeypatch.setattr(env.src, "_cmdlines", lambda: ["python3 fixer.py app 620"])
    a = by_key(run(env))["#620"]
    assert a["status"] == "running" and a["job"]["kind"] == "review"  # the newest log on the PR is the running one
    assert [(r["job"], r["state"]) for r in a["earlier_runs"]] == [("conflict", "superseded")]  # no result: died


def test_job_status_pr_beats_the_lock_number(env, monkeypatch):
    d, src = job_source(env.tmp)
    env.settings["job_sources"] = [src]
    lock = d / "app-stack-600.lock"  # a stack lock named after its bottom PR, running a job for #602
    lock.write_text("")
    (d / "app-stack-600.status").write_text("#602: agent running")
    write_job(d, 602, "review", [(5, "agent running")], idle=1)
    hold(env, monkeypatch, lock)
    assert by_key(run(env))["#602"]["status"] == "running"
    env.settings["job_sources"] = [{**src, "pr_from": "lock"}]
    assert by_key(run(env))["#602"]["status"] != "running"


def test_job_long_wait_and_stuck(env, monkeypatch):
    d, src = job_source(env.tmp, long_wait_regex="^agent running", long_wait_minutes=60)
    env.settings["job_sources"] = [src]
    gh_on(env, monkeypatch, {"620": ("OPEN", "ABC-9: x"), "621": ("OPEN", "ABC-8: y")})
    locks = []
    for pr, last, idle in ((620, "agent running", 50), (621, "pushing", 50)):
        lk = d / f"app-stack-{pr}.lock"
        lk.write_text("")
        (d / f"app-stack-{pr}.status").write_text(f"#{pr}: {last}")
        write_job(d, pr, "review", [(idle + 5, "preparing"), (idle, last)], idle=idle)
        locks.append(lk)
    hold(env, monkeypatch, *locks)
    k = by_key(run(env))
    assert k["ABC-9"]["state"] == "waiting" and k["ABC-8"]["state"] == "stuck"  # fixing: 15/30
    os.utime(next(d.glob("app-620-*.job.log")), ((NOW - timedelta(minutes=100)).timestamp(),) * 2)
    assert by_key(run(env))["ABC-9"]["state"] == "stuck"  # 100m in a 60m wait: 40m over


def test_job_stage_not_in_flow_is_reported(env, monkeypatch):
    d, src = job_source(env.tmp, stage="nope")
    env.settings["job_sources"] = [src]
    lock = d / "app-stack-620.lock"
    lock.write_text("")
    write_job(d, 620, "review", [(5, "agent running")], idle=1)
    hold(env, monkeypatch, lock)
    gh_on(env, monkeypatch, {"620": ("OPEN", "ABC-9: x")})
    d_ = run(env)
    assert by_key(d_)["ABC-9"]["stage"] == "coding" and "step 'nope'" in d_["source_errors"][0]
    env.settings["flows"] = [{"id": "web", "match": ["WEB-*"], "stages": ["coding", "done"]}]
    (env.core.data_dir() / "prs.json").unlink()
    gh_on(env, monkeypatch, {"620": ("OPEN", "Docs: no key")})
    d_ = run(env)  # no card key: Other agents (Running / Done), no error for that
    assert by_key(d_)["#620"]["flow"] == "default" and by_key(d_)["#620"]["stage"] == "running" and d_["source_errors"] == []


def test_job_sources_bad_config_and_files_are_isolated(env, monkeypatch):
    d, src = job_source(env.tmp)
    write_job(d, 620, "review", [(5, "pushed")], idle=1, result={"rc": 0})
    (d / "app-x-abc123-review-1.job.log").write_text("no pr number")
    (d / "random.job.log").write_bytes(b"\x00\xff garbage")
    (d / "app-621-abc123-review-z.job.log").write_bytes(b"\xff\xfe\x00[12:00:00] \xffbinary\n")
    (d / "app-stack-1.status").mkdir()  # unreadable status
    env.settings["job_sources"] = [src, {"id": "gone", "dir": str(env.tmp / "missing"), "log_glob": "*.log", "log_regex": r"(?P<pr>\d+)"},
                                   {"id": "nopr", "dir": str(d), "log_glob": "*.log", "log_regex": r"(\d+)"},
                                   {"id": "badrx", "dir": str(d), "log_glob": "*.log", "log_regex": "(["},
                                   {"id": "Bad Id", "dir": "x"}, "junk", {"id": "fixer", "dir": str(d), "log_glob": "*", "log_regex": "(?P<pr>1)"},
                                   {"id": "nodir", "log_glob": "*", "log_regex": "(?P<pr>1)"},
                                   {"id": "slash", "dir": str(d), "log_glob": "../*", "log_regex": "(?P<pr>1)"}]
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-1", "idle": 1}])
    d_ = run(env)
    k = by_key(d_)
    assert k["#620"]["status"] == "completed" and "#621" in k and "ABC-1" in k
    errs = " | ".join(d_["source_errors"])
    for frag in ("folder not found", "'nopr': log_regex needs", "'badrx': bad log_regex", "job source #5", "job source #6",
                 "'fixer': duplicate id", "'nodir': needs a dir", "'slash': log_glob"):
        assert frag in errs, frag
    assert [s["id"] for s in d_["job_sources"]] == ["fixer", "gone"] and d_["job_sources"][1]["error"].startswith("folder not found")
    env.settings["job_sources"] = "{{ not valid"
    assert "neither valid JSON nor YAML" in run(env)["source_errors"][0]
    env.settings["job_sources"] = {"id": "x"}
    assert "must be a list" in run(env)["source_errors"][0]
    env.settings["job_sources"] = json.dumps([src])  # JSON text works (and YAML)
    assert run(env)["job_sources"][0]["id"] == "fixer"


def test_job_source_paths_expand_home(env, monkeypatch):
    monkeypatch.setenv("HOME", str(env.tmp))
    d, src = job_source(env.tmp)
    env.settings["job_sources"] = [{**src, "dir": "~/jobs"}]
    write_job(d, 620, "review", [(5, "pushed")], idle=1, result={"rc": 0})
    d_ = run(env)
    assert d_["job_sources"][0]["dir"] == str(d) and "#620" in by_key(d_)


def test_finished_jobs_leave_after_the_window(env, monkeypatch):
    d, src = job_source(env.tmp)
    env.settings["job_sources"] = [src]
    write_job(d, 620, "review", [(13 * 60, "pushed")], idle=13 * 60, result={"rc": 0})
    write_job(d, 621, "review", [(60, "pushed")], idle=60, result={"rc": 0})
    d_ = run(env)
    assert set(by_key(d_)) == {"#621"} and d_["job_sources"][0]["jobs"] == 1  # old logs aren't even parsed


def test_job_times_wrap_midnight(env, tmp_path):
    p = tmp_path / "j.log"
    p.write_text("[23:58:00] preparing\n[00:02:00] agent running\n")
    mt = datetime(2026, 1, 2, 0, 2, 30)
    os.utime(p, (mt.timestamp(), mt.timestamp()))
    src = env.src.clean_source({"id": "x", "dir": str(tmp_path), "log_glob": "*.log", "log_regex": r"(?P<pr>\d+)"}, 0, [])
    info = env.src.parse_job_log(p, src)
    assert info["started"] == datetime(2026, 1, 1, 23, 58) and info["steps"][-1]["at"] == datetime(2026, 1, 2, 0, 2)


def test_held_locks_reads_proc_locks_and_process_match(env):
    real = importlib.reload(importlib.import_module("workboard_sources"))
    got = real.held_locks()
    if Path("/proc/locks").exists():
        import fcntl
        p = env.tmp / "held.lock"
        with open(p, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            st = p.stat()
            assert (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino) in real.held_locks()
        st = p.stat()
        assert (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino) not in real.held_locks()
        assert isinstance(real._cmdlines(), list)
    else:
        assert got is None
    pr = real.process_running
    assert pr(r"fix\.py.*{pr}", "620", ["python fix.py app 620 --x"]) and not pr(r"fix\.py.*{pr}", "62", ["python fix.py app 620"])
    assert not pr(r"fix\.py.*{pr}", "577", ["python fix.py app 596 --_job af53f577ab --thread 1796.577"])  # inside a hash / a timestamp
    assert not pr(r"fix\.py.*{pr}", "620", None) and not pr("([{pr}", "620", ["x"])


def test_new_040_settings_defaults_and_docs(env):
    import yaml
    schema = yaml.safe_load((ROOT / "plugin.yaml").read_text())["config_schema"]
    assert schema["pr_lookup"]["default"] == "off" and schema["job_sources"]["default"] == [] and schema["pr_repo"]["default"] == ""
    assert env.src.pr_lookup_mode() == "off" and env.src.job_sources() == []
    for v, want in (("gh", "gh"), (True, "gh"), ("on", "gh"), ("nope", "off"), (False, "off")):
        env.settings["pr_lookup"] = v
        assert env.src.pr_lookup_mode() == want
    env.settings["pr_repo"] = "not a repo"
    assert env.src.pr_repo_setting() is None
    readme = (ROOT / "README.md").read_text()
    assert all(k in readme for k in ("job_sources", "pr_lookup", "pr_repo", "superseded", "log_regex", "process_pattern"))


def test_a_crashing_source_never_hides_the_others(env, monkeypatch):
    d, src = job_source(env.tmp)
    env.settings["job_sources"] = [{**src, "id": "boom"}, src]
    write_job(d, 620, "review", [(5, "pushed")], idle=1, result={"rc": 0})
    real = env.src.collect_jobs
    monkeypatch.setattr(env.src, "collect_jobs", lambda s, ctx: (1 / 0) if s["id"] == "boom" else real(s, ctx))
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-1", "idle": 1}])
    d_ = run(env)
    assert "#620" in by_key(d_) and "ABC-1" in by_key(d_) and "ZeroDivisionError" in d_["source_errors"][0]



# ---------------------------------------------------------------- 0.4.1: queue sources


def queue_file(env, items, name="queue.json", updated="2026-12-04T18:15:00-07:00", raw=None, mtime=None):
    p = env.tmp / name
    p.write_text(raw if raw is not None else json.dumps({"updated": updated, "items": items}))
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


QITEMS = [{"key": "ABC-12", "title": "Bid logic", "epic": "Bidding", "points": 3, "waiting_on": ["#620", "#613"]},
          {"key": "ABC-15", "title": "Calls list", "epic": "Calls UI", "points": 3, "waiting_on": []},
          {"key": "ABC-16", "title": "Live calls", "epic": "Calls UI", "points": 2, "waiting_on": ["ABC-15"]},
          {"key": "ABC-11", "title": "Last", "points": 1.5}]


def queue_on(env, path, **over):
    q = {"id": "next", "label": "Next up", "flow": "code", "stage": "queued", "path": str(path),
         "key_url": "https://jira.example.com/browse/{key}", "pr_url": "https://github.com/acme/app/pull/{n}"}
    q.update(over)
    env.settings["queue_sources"] = [q]
    return q


def test_queue_items_in_file_order_with_links_and_chips(env):
    queue_on(env, queue_file(env, QITEMS))
    d = run(env)
    q = d["queue"]
    assert [x["key"] for x in q] == ["ABC-12", "ABC-15", "ABC-16", "ABC-11"] and [x["order"] for x in q] == [0, 1, 2, 3]
    a = q[0]
    assert (a["flow"], a["stage"], a["title"], a["epic"], a["points"]) == ("code", "queued", "Bid logic", "Bidding", 3)
    assert a["key_url"] == "https://jira.example.com/browse/ABC-12" and not a["ready"] and not a["gray"]
    assert [(w["kind"], w["label"], w["url"]) for w in a["waiting_on"]] == [
        ("pr", "#620", "https://github.com/acme/app/pull/620"), ("pr", "#613", "https://github.com/acme/app/pull/613")]
    assert q[1]["ready"] and q[1]["waiting_on"] == []
    assert q[2]["waiting_on"] == [{"kind": "key", "label": "ABC-15", "url": "https://jira.example.com/browse/ABC-15"}]
    assert q[3]["epic"] is None and q[3]["points"] == 1.5
    assert d["queued"] == 4 and d["queue_sources"][0]["shown"] == 4 and d["queue_sources"][0]["error"] is None
    assert d["queue_sources"][0]["updated"] == "2026-12-04T18:15:00-07:00" and env.gh_calls == []


def test_queue_key_url_defaults_to_the_jira_site(env, monkeypatch):
    monkeypatch.setattr(env.core, "_secret", lambda name: "")
    env.settings["jira_base_url"] = "https://acme.atlassian.net/"
    q = queue_on(env, queue_file(env, QITEMS[:1]))
    del q["key_url"]
    assert run(env)["queue"][0]["key_url"] == "https://acme.atlassian.net/browse/ABC-12"
    env.settings["jira_base_url"] = ""
    assert run(env)["queue"][0]["key_url"] is None
    monkeypatch.setattr(env.core, "_secret", lambda name: "https://env.atlassian.net" if name == "JIRA_BASE_URL" else "")
    assert run(env)["queue"][0]["key_url"] == "https://env.atlassian.net/browse/ABC-12"


def test_queue_missing_or_invalid_file_is_an_empty_column_with_a_note(env):
    queue_on(env, env.tmp / "nope.json")
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-1", "idle": 1}])
    d = run(env)
    assert d["queue"] == [] and d["queued"] == 0 and "queue file unreadable" in d["queue_sources"][0]["error"]
    assert "ABC-1" in by_key(d)
    for raw in ("{not json", "[1, 2]", json.dumps({"items": "x"}), "\udcff" if False else "\x00\x01"):
        queue_on(env, queue_file(env, [], name="bad.json", raw=raw, mtime=time.time() - len(raw)))
        d = run(env)
        assert d["queue"] == [] and d["queue_sources"][0]["error"].startswith("queue file unreadable"), raw


def test_queue_bad_items_and_fields_are_skipped(env):
    items = [{"key": "ABC-1", "title": 5, "epic": ["x"], "points": "three", "waiting_on": ["#7", 8, True, None, "", "#x1", {"a": 1}, "ABC-2"]},
             {"title": "no key"}, "junk", {"key": ""}, {"key": "x" * 80}, {"key": "ABC-1", "title": "dupe"},
             {"key": "ABC-3", "waiting_on": "not a list", "points": True}]
    queue_on(env, queue_file(env, items))
    d = run(env)
    q = {x["key"]: x for x in d["queue"]}
    assert list(q) == ["ABC-1", "ABC-3"] and d["queue_sources"][0]["skipped"] == 5
    assert (q["ABC-1"]["title"], q["ABC-1"]["epic"], q["ABC-1"]["points"]) == ("", None, None)
    assert [w["label"] for w in q["ABC-1"]["waiting_on"]] == ["#7", "#8", "#x1", "ABC-2"]
    assert [w["kind"] for w in q["ABC-1"]["waiting_on"]] == ["pr", "pr", "key", "key"]
    assert q["ABC-3"]["ready"] and q["ABC-3"]["points"] is None


def test_queue_bad_config_reported(env):
    p = queue_file(env, QITEMS)
    env.settings["queue_sources"] = [{"id": "a", "flow": "nope", "stage": "queued", "path": str(p)},
                                     {"id": "b", "flow": "code", "stage": "nope", "path": str(p)},
                                     {"id": "c", "flow": "code", "stage": "queued"}, {"id": "Bad"}, "junk",
                                     {"id": "d", "flow": "code", "stage": "queued", "path": str(p), "key_url": "ftp://x/{key}", "pr_url": "https://x/pull"}]
    d = run(env)
    st = {s["id"]: s for s in d["queue_sources"]}
    assert "flow 'nope' not found" in st["a"]["error"] and "step 'nope'" in st["b"]["error"]
    errs = " | ".join(d["source_errors"])
    assert "'c': needs a path" in errs and "queue source #4" in errs and "queue source #5" in errs
    assert "'d': key_url must be" in errs and "'d': pr_url must be" in errs
    assert [x["source"] for x in d["queue"]] == ["d"] * 4 and d["queue"][0]["waiting_on"][0]["url"] is None
    env.settings["queue_sources"] = "{{ bad"
    assert "neither valid JSON nor YAML" in run(env)["source_errors"][0]


def test_queue_hides_items_already_being_worked_on(env, monkeypatch):
    started_at(env, monkeypatch, 15)
    queue_on(env, queue_file(env, QITEMS))
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-12", "idle": 1}], started=NOW - timedelta(minutes=5))  # running
    write_deleg(env.live, "deleg_2", [{"goal": "Build ABC-15", "status": "completed", "idle": 30}],
                started=NOW - timedelta(minutes=60), completed=NOW - timedelta(minutes=30))  # finished in the window
    write_deleg(env.live, "deleg_3", [{"goal": "Build ABC-16", "idle": 40}], started=NOW - timedelta(minutes=60))  # interrupted
    d = run(env)
    assert by_key(d)["ABC-16"]["interrupted"]
    assert [x["key"] for x in d["queue"]] == ["ABC-16", "ABC-11"] and d["queued"] == 2
    assert d["queue_sources"][0]["shown"] == 2 and d["queue_sources"][0]["items"] == 4


def test_queue_hidden_by_a_job_too(env, monkeypatch):
    d, src = job_source(env.tmp)
    env.settings["job_sources"] = [src]
    write_job(d, 620, "review", [(5, "pushed")], idle=1, result={"rc": 0})
    gh_on(env, monkeypatch, {"620": ("OPEN", "ABC-12: bid logic")})
    queue_on(env, queue_file(env, QITEMS))
    assert "ABC-12" not in [x["key"] for x in run(env)["queue"]]


def test_queue_gray_while_a_pr_is_open(env, monkeypatch):
    queue_on(env, queue_file(env, QITEMS), gray_while_pr_open=True)
    assert not run(env)["queue"][0]["gray"]  # lookups off: unknown, never gray
    fake = gh_on(env, monkeypatch, {"620": ("OPEN", "ABC-9: x"), "613": ("MERGED", "ABC-8: y")}, repo=None)
    q = run(env)["queue"]
    assert q[0]["gray"] and [w["state"] for w in q[0]["waiting_on"]] == ["OPEN", "MERGED"]
    assert fake.calls[0][fake.calls[0].index("--repo") + 1] == "acme/app"  # repo from the pr_url template
    assert not q[1]["gray"] and not q[2]["gray"]  # ready / waiting on a key only
    (env.core.data_dir() / "prs.json").unlink()
    gh_on(env, monkeypatch, {"620": ("MERGED", "ABC-9: x"), "613": ("CLOSED", "ABC-8: y")}, repo=None)
    assert not run(env)["queue"][0]["gray"]
    (env.core.data_dir() / "prs.json").unlink()
    gh_on(env, monkeypatch, {"620": (4, "boom"), "613": ("MERGED", "x")}, repo=None)
    assert not run(env)["queue"][0]["gray"]  # a failed lookup never grays
    (env.core.data_dir() / "prs.json").unlink()
    queue_on(env, queue_file(env, QITEMS), gray_while_pr_open=False)
    fake = gh_on(env, monkeypatch, {"620": ("OPEN", "x"), "613": ("OPEN", "y")}, repo=None)
    assert not run(env)["queue"][0]["gray"] and fake.calls == []  # not asked: no lookups for the queue
    jd, src = job_source(env.tmp, repo="acme/app")  # a job on #620 gets it looked up anyway
    env.settings["job_sources"] = [src]
    write_job(jd, 620, "review", [(5, "pushed")], idle=1, result={"rc": 0})
    q = run(env)["queue"][0]
    assert [c[3] for c in fake.calls] == ["620"] and q["waiting_on"][0]["state"] == "OPEN" and not q["gray"]  # still never gray


def test_queue_file_cached_by_mtime(env, monkeypatch):
    p = queue_file(env, QITEMS, mtime=time.time() - 100)
    queue_on(env, p)
    assert run(env)["queued"] == 4
    reads = []
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (reads.append(self.name), real(self, *a, **k))[1])
    run(env)
    assert "queue.json" not in reads  # unchanged: not re-read
    queue_file(env, QITEMS[:2], mtime=time.time())
    assert run(env)["queued"] == 2 and "queue.json" in reads


def test_queue_header_count_and_defaults(env):
    import yaml
    schema = yaml.safe_load((ROOT / "plugin.yaml").read_text())["config_schema"]
    assert schema["queue_sources"]["default"] == [] and env.src.queue_sources() == []
    d = run(env)
    assert d["queue"] == [] and d["queued"] == 0 and d["queue_sources"] == []
    readme = (ROOT / "README.md").read_text()
    assert all(k in readme for k in ("queue_sources", "gray_while_pr_open", "key_url", "waiting_on"))


# ---------------------------------------------------------------- 0.4.2: a run's PR belongs to its card

SPEC_RESULT = ('execute_code ok 0.4s: {"output": "Calls UI: Calls tab In Progress\\nSpec card H8. Spec: docs/specs/calls-ui.md '
               '(PR #592, merged)\\n"}')


def test_pr_only_mentioned_in_the_brief_is_not_the_runs(env, monkeypatch):
    write_deleg(env.live, "deleg_a", [{"goal": "ABC-2190 (3 pts): calls tab, per spec PR #592", "idle": 1, "events": [
        (9, "result", SPEC_RESULT), (8, "tool", "-> terminal(gh pr view 592 -R o/r --json body)"),
        (7, "result", 'terminal ok: {"output": "https://github.com/o/r/pull/592"}'),  # gh pr view printed its URL
        (6, "result", "terminal ok: 616bba10 Merge pull request #625 from o/abc-2207"), (1, "tool", "-> read_file(src/a.ts)")]}])
    a = by_key(run(env))["ABC-2190"]
    assert a["pr"] is None and a["pr_source"] is None and a["pr_url"] is None and env.gh_calls == []
    fake = gh_on(env, monkeypatch, {"592": ("MERGED", "Spec: calls UI redesign")})
    a = by_key(run(env))["ABC-2190"]
    assert a["pr"] is None and [c[3] for c in fake.calls] == ["592"]  # looked up: the title isn't this card's


def test_pr_whose_title_names_the_card_is_chosen(env, monkeypatch):
    write_deleg(env.live, "deleg_a", [{"goal": "ABC-1: widget (resume; your PR may be #660)", "idle": 1, "events": [
        (9, "result", SPEC_RESULT), (8, "tool", "-> terminal(gh pr checks 629 -R o/r)"),
        (7, "tool", "-> terminal(gh pr view 640 -R o/r)"), (6, "tool", "-> terminal(gh pr view 650 -R o/r)")]}])
    gh_on(env, monkeypatch, {"592": ("MERGED", "Spec: calls UI"), "629": ("MERGED", "ABC-1: widget"),
                             "640": ("OPEN", "ABC-1: widget follow-up"), "650": ("OPEN", "XYZ-2: other"),
                             "660": ("OPEN", "ABC-12: the neighbour card")})
    a = by_key(run(env))["ABC-1"]
    assert a["pr"] == "#640" and a["pr_source"] == "title" and a["pr_url"] == "https://github.com/o/r/pull/640"
    write_deleg(env.live, "deleg_b", [{"goal": "ABC-2: thing, see #700", "idle": 1, "events": [
        (8, "tool", "-> terminal(gh pr create --title x)"), (7, "result", "ok: https://github.com/o/r/pull/600"),
        (6, "tool", "-> terminal(gh pr view 610 -R o/r)")]}])
    gh_on(env, monkeypatch, {"600": ("OPEN", "ABC-2: thing"), "610": ("OPEN", "ABC-2: docs"), "700": ("OPEN", "ABC-2: more")})
    b = by_key(run(env))["ABC-2"]
    assert b["pr"] == "#600" and b["pr_source"] == "title"  # the one it opened beats higher mentioned ones
    write_deleg(env.live, "deleg_c", [{"goal": "ABC-3: thing (PR #710 is yours)", "idle": 1}])
    gh_on(env, monkeypatch, {"710": ("OPEN", "ABC-3: thing")})
    assert by_key(run(env))["ABC-3"]["pr"] == "#710"  # a goal mention counts once its title names the card


def test_opened_pr_chosen_without_lookups(env):
    write_deleg(env.live, "deleg_a", [{"goal": "ABC-1: widget", "idle": 1, "events": [
        (9, "result", SPEC_RESULT), (8, "tool", "-> terminal(gh pr view 592)"),
        (7, "tool", "-> terminal(git push -q origin abc-1 + 1 command)"),
        (6, "result", 'terminal ok 5.7s: {"output": "https://github.com/o/r/pull/629", "exit_code": 0, "error": null}'),
        (5, "tool", "-> terminal(gh pr view 640 --json url -q .url)"),
        (4, "result", 'terminal ok: {"output": "https://github.com/o/r/pull/640", "exit_code": 0}')]}])
    a = by_key(run(env))["ABC-1"]
    assert a["pr"] == "#629" and a["pr_source"] == "created" and a["pr_url"] == "https://github.com/o/r/pull/629"
    assert env.gh_calls == []
    write_deleg(env.live, "deleg_b", [{"goal": "ABC-2: widget", "idle": 1, "events": [
        (8, "tool", '-> terminal(gh pr create --base develop --title "ABC-2: widget (follow-up to #523)")'),
        (7, "result", 'terminal ok: {"output": "Creating pull request\\nhttps://github.com/o/r/pull/631\\n"}')]}])
    b = by_key(run(env))["ABC-2"]
    assert b["pr"] == "#631" and b["pr_source"] == "created"


def test_pr_reported_with_agent_stage_wins(env, monkeypatch, tools):
    write_deleg(env.live, "deleg_a", [{"goal": "ABC-1: widget", "idle": 1, "events": [
        (8, "tool", "-> terminal(gh pr create)"), (7, "result", "ok: https://github.com/o/r/pull/629")]}])
    h = tools._wrap(tools._stage, wants_task=True)
    out = json.loads(h({"stage": "ci", "key": "ABC-1", "pr": "https://github.com/o/r/pull/650"}))
    assert out["ok"] and out["pr"] == "#650"
    gh_on(env, monkeypatch, {"629": ("OPEN", "ABC-1: widget"), "650": ("OPEN", "Docs")})
    a = by_key(run(env))["ABC-1"]
    assert a["pr"] == "#650" and a["pr_source"] == "reported"
    env.ag.report_stage("in_review", key="ABC-1", note="waiting on review")  # no PR: the reported one carries over
    assert by_key(run(env))["ABC-1"]["pr"] == "#650"
    write_deleg(env.live, "deleg_b", [{"goal": "ABC-2: gadget", "idle": 1}])
    env.ag.report_stage("fixing", key="ABC-2", note="paused for #620 fix job")  # a bare '#620' may be anyone's
    assert by_key(run(env))["ABC-2"]["pr"] is None
    env.ag.report_stage("fixing", key="ABC-2", note="pr-fix on PR #651")  # 'PR #651' in the note counts
    env.ag.report_stage("fixing", key="ABC-2")  # and carries over
    gh_on(env, monkeypatch, {"651": ("OPEN", "ABC-2: gadget"), "652": ("OPEN", "XYZ-9: theirs")})
    assert by_key(run(env))["ABC-2"]["pr"] == "#651" and by_key(run(env))["ABC-2"]["pr_source"] == "reported"
    env.ag.report_stage("fixing", key="ABC-2", note="rebased on PR #652")  # a noted PR named for another card: no
    assert by_key(run(env))["ABC-2"]["pr"] is None
    assert json.loads(h({"stage": "ci", "key": "ABC-1", "pr": "soon"}))["ok"] is False  # not a PR: readable error
    assert tools.STAGE["parameters"]["properties"]["pr"]["type"] == "string"


def test_agent_stage_pr_by_task_and_from_transcript(env, registry):
    write_deleg(env.live, "deleg_a", [
        {"goal": "ABC-1: widget", "idle": 1},
        {"goal": "ABC-2: gadget", "idle": 1, "events": [
            (6, "tool", "-> agent_stage({'key': 'ABC-2', 'note': 'PR #629 open, CI running', 'stage': 'ci'})"),
            (5, "tool", "-> agent_stage({'key': 'XYZ-9', 'note': 'PR #700 open', 'stage': 'ci'})"),  # another card's
            (4, "tool", "-> agent_stage({'stage': 'fixing'})")]}])
    registry["sa-0-q"] = {"delegation_id": "deleg_a", "goal": "ABC-1: widget"}
    env.ag.report_stage("ci", task_id="sa-0-q", pr="#41")
    env.ag.report_stage("in_review", task_id="sa-0-q")
    k = by_key(run(env))
    assert k["ABC-1"]["pr"] == "#41" and k["ABC-2"]["pr"] == "#629" and k["ABC-2"]["pr_source"] == "reported"
    p = env.core.data_dir() / "stages.json"
    s = json.loads(p.read_text())
    by_key_rec = s["by_key"].pop("ABC-1")
    p.write_text(json.dumps(s))
    assert by_key(run(env))["ABC-1"]["pr"] == "#41"  # the task's own record carried it over too
    s["by_key"]["ABC-1"] = by_key_rec  # a 0.4.1 report: no pr field, the note names it
    for rec in (s["by_task"]["deleg_a:0"], s["by_key"]["ABC-1"]):
        rec.pop("pr"), rec.pop("note_pr")
    s["by_task"]["deleg_a:0"]["note"] = "PR #42 open"
    p.write_text(json.dumps(s))
    assert by_key(run(env))["ABC-1"]["pr"] == "#42"


def test_old_key_report_pr_not_reused(env):
    env.ag.report_stage("done", key="ABC-1", pr="#11")
    p = env.core.data_dir() / "stages.json"
    s = json.loads(p.read_text())
    s["by_key"]["ABC-1"]["ts"] = (NOW - timedelta(minutes=300)).timestamp()  # before this run started
    p.write_text(json.dumps(s))
    write_deleg(env.live, "deleg_a", [{"goal": "ABC-1: next round", "idle": 1}])
    assert by_key(run(env))["ABC-1"]["pr"] is None


def test_keyless_runs_keep_their_transcript_pr(env):
    write_deleg(env.live, "deleg_a", [{"goal": "Rebase PR #700 now", "idle": 1},
                                      {"goal": "Tidy the flaky e2e", "idle": 1, "events": [(3, "result", SPEC_RESULT)]}])
    k = {a["id"]: a for a in run(env)["agents"]}
    assert k["deleg_a:0"]["key"] == "#700" and k["deleg_a:0"]["pr"] == "#700" and k["deleg_a:0"]["pr_source"] == "transcript"
    assert k["deleg_a:1"]["pr"] == "#592"  # no card key: the old rule


def test_mentioned_pr_neither_supersedes_nor_links(env, monkeypatch):
    started_at(env, monkeypatch, 15)
    write_deleg(env.live, "deleg_1", [{"goal": "ABC-1: calls tab", "idle": 60, "events": [
        (70, "result", SPEC_RESULT), (65, "tool", "-> terminal(gh pr view 592 -R o/r)")]}], started=NOW - timedelta(minutes=120))
    write_deleg(env.live, "deleg_2", [{"goal": "Address the review comments on PR #592", "idle": 1}])
    k = by_key(run(env))
    assert k["ABC-1"]["state"] == "interrupted" and k["#592"]["key_source"] == "pr"  # no lookup: not linked to ABC-1
    gh_on(env, monkeypatch, {"592": ("MERGED", "Spec: calls UI")})
    d = run(env)
    k = by_key(d)
    assert k["ABC-1"]["state"] == "interrupted" and k["ABC-1"]["pr"] is None and d["interrupted_count"] == 1
    assert k["#592"]["key_source"] == "pr" and k["ABC-1"]["earlier_runs"] == []


def test_pr_lookups_for_runs_stay_bounded(env, monkeypatch):
    mentions = [(9 - i * 0.1, "tool", f"-> terminal(gh pr view {n} -R o/r)") for i, n in enumerate(range(500, 510))]
    write_deleg(env.live, "deleg_a", [
        {"goal": "ABC-1: many mentions", "idle": 1, "events": mentions},
        {"goal": "ABC-2: opened one", "idle": 1, "events": mentions[:3] + [
            (2, "tool", "-> terminal(gh pr create)"), (1, "result", "ok: https://github.com/o/r/pull/520")]}])
    fake = gh_on(env, monkeypatch, {})
    run(env)
    asked = sorted(c[3] for c in fake.calls)
    assert asked == sorted(["520"] + [str(n) for n in range(510 - env.ag.MAX_MENTION_LOOKUPS, 510)])


def test_choose_pr_rules(env):
    import re
    rx, ch = re.compile(env.ag.DEFAULT_KEY_REGEX), env.ag.choose_pr
    c = {"reported": None, "created": ["600"], "seen": ["592", "600", "610", "700"]}
    t = {"600": "ABC-2: thing", "610": "ABC-2: docs", "700": "ABC-2 more", "592": "Spec"}
    assert ch("ABC-2", c, t, rx) == ("600", "title")  # opened beats mentioned, even higher ones
    assert ch("ABC-2", dict(c, created=[]), t, rx) == ("700", "title")  # else the highest
    assert ch("ABC-2", dict(c, reported="5"), t, rx) == ("5", "reported")
    assert ch("ABC-2", dict(c, reported="5", noted="6"), t, rx) == ("5", "reported")  # the pr field beats the note
    assert ch("ABC-2", dict(c, noted="6"), {**t, "6": "Docs"}, rx) == ("6", "reported")
    assert ch("ABC-2", dict(c, noted="650"), {**t, "650": "XYZ-1: theirs"}, rx) == ("600", "title")  # another card's
    assert ch("ABC-2", c, {}, rx) == ("600", "created")
    assert ch("ABC-2", dict(c, created=["600", "601"]), {}, rx) == ("601", "created")
    assert ch("ABC-2", c, {"600": "XYZ-1: theirs"}, rx) == (None, None)  # opened, but named for another card
    assert ch("ABC-2", c, {"600": "Docs: no key"}, rx) == ("600", "created")
    assert ch("ABC-2", dict(c, created=[]), {}, rx) == (None, None)  # mentions alone never
    assert ch("ABC-2", dict(c, created=[]), {"610": "ABC-21: close but no"}, rx) == (None, None)
