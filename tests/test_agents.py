"""Tests for the Agents tab backend (workboard_agents), the agent_stage tool and the /agents route.
Transcripts are fixture dirs shaped like Hermes's cache/delegation/live/<id>/{manifest.json,task-<n>.log}."""
import importlib
import json
import os
import stat
import sys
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
    import workboard_agents as a
    importlib.reload(a)
    a.core = c
    # Liveness: by default this "process" started long ago and its registry can't be read, so fixture
    # runs are judged like 0.3.0 did; liveness tests override these.
    orig = types.SimpleNamespace(process_start_time=a.process_start_time, live_subagents=a.live_subagents,
                                 _in_process=a._in_process)
    monkeypatch.setattr(a, "process_start_time", lambda: 0.0)
    monkeypatch.setattr(a, "live_subagents", lambda: None)
    monkeypatch.setattr(a, "_in_process", lambda: True)
    return types.SimpleNamespace(core=c, ag=a, settings=settings, live=tmp_path / "live", orig=orig)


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
        (5, "tool", "-> terminal(gh pr view 42 --json state)"),
        (4, "result", "terminal ok: https://github.com/o/r/pull/5 …(+885 chars)")]}])
    assert by_key(run(env))["ABC-1"]["pr"] == "#42"
    write_deleg(env.live, "deleg_b", [{"goal": "Build ABC-2", "idle": 0, "events": [
        (4, "result", "terminal ok: https://github.com/o/r/pull/77\n")]}])
    assert by_key(run(env))["ABC-2"]["pr"] == "#77"
    write_deleg(env.live, "deleg_c", [{"goal": "Build ABC-3", "idle": 0, "events": [
        (4, "result", "terminal ok: https://github.com/o/r/pull/61 …(+885 chars)")]}])
    assert by_key(run(env))["ABC-3"]["pr"] is None  # '61…' may be 618: don't guess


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
    assert [(r["id"], r["state"]) for r in er] == [("deleg_2:0", "interrupted"), ("deleg_1:0", "finished")]
    assert er[0]["stage_label"] == "Coding" and er[0]["started"] < mine[0]["started"] and er[1]["finished_at"]
    assert d["interrupted_count"] == 0 and d["running"] == 1


def test_older_running_run_still_counted_as_running(env):
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-1", "idle": 1}], started=NOW - timedelta(minutes=60))
    write_deleg(env.live, "deleg_2", [{"goal": "Review ABC-1", "idle": 1}], started=NOW - timedelta(minutes=30))
    d = run(env)
    assert len(d["agents"]) == 1 and d["agents"][0]["id"] == "deleg_2:0" and d["running"] == 2


def test_newest_interrupted_loses_to_older_finished_run(env, monkeypatch):
    started_at(env, monkeypatch, 15)
    write_deleg(env.live, "deleg_1", [{"goal": "Build ABC-1", "status": "completed", "idle": 100}],
                started=NOW - timedelta(minutes=200), completed=NOW - timedelta(minutes=100))
    write_deleg(env.live, "deleg_2", [{"goal": "Fix ABC-1 review", "idle": 30}], started=NOW - timedelta(minutes=60))
    a = by_key(run(env))["ABC-1"]
    assert a["id"] == "deleg_1:0" and [r["id"] for r in a["earlier_runs"]] == ["deleg_2:0"]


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
    assert k["ABC-2186"]["id"] == "deleg_2:1" and k["ABC-2186"]["earlier_runs"][0]["state"] == "interrupted"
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
