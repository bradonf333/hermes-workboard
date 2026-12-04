"""Workboard agents: what Hermes's delegated subagents are doing, as cards on a board.

Read-only view over the live transcripts Hermes writes for every delegate_task
child (``<hermes_home>/cache/delegation/live/<delegation_id>/manifest.json`` +
``task-<n>.log``). Each agent is placed in a step of a user-configured *flow*:

1. the step the agent reported itself with the ``agent_stage`` tool (stored in
   the plugin's data dir), else
2. the newest step whose regex ``hints`` match one of its recent tool calls, else
3. the flow's ``start`` step (default: its first) while running, its last step once finished.

Only tool-call one-liners (already credential-redacted by Hermes) leave this
module; assistant text, thinking, results and summaries never do. Stdlib only.
Nothing here can stop or steer an agent.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

try:
    from . import workboard_core as core
except ImportError:  # loaded standalone (tests, the panel backend)
    import workboard_core as core

DEFAULT_KEY_REGEX = r"[A-Z][A-Z0-9]+-\d+"
DEFAULT_QUIET_MIN = 15  # idle this long: yellow "quiet"
DEFAULT_STUCK_MIN = 45  # idle this long: red "stuck?"
MAX_THRESHOLD_MIN = 7 * 24 * 60
DEFAULT_FINISHED_H = 12
DEFAULT_POLL_S = 15
STAGE_TTL_DAYS = 7  # same retention as Hermes's live transcripts
TAIL_BYTES = 96 * 1024
RECENT_ACTIONS = 12
STAGE_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,39}$")

# Shipped default: generic, one software flow for every agent. Users replace it in Settings.
DEFAULT_FLOWS = [
    {"id": "code", "label": "Code", "match": ["*"], "start": "coding", "stages": [
        {"id": "queued", "label": "Queued", "quiet_after": None, "stuck_after": None},
        {"id": "coding", "label": "Coding", "quiet_after": 15, "stuck_after": 30},
        {"id": "self_review", "label": "Self review", "quiet_after": 20, "stuck_after": 45},
        {"id": "ci", "label": "Waiting on CI", "hints": [r"gh pr checks", r"gh run watch"], "quiet_after": 40, "stuck_after": 75},
        {"id": "in_review", "label": "In review", "quiet_after": None, "stuck_after": None},
        {"id": "fixing", "label": "Fixing PR comments", "quiet_after": 15, "stuck_after": 30},
        {"id": "done", "label": "Done", "quiet_after": None, "stuck_after": None},
    ]},
]
# Always appended: catches agents no user flow matches. Uses the global quiet/stuck minutes.
FALLBACK_FLOW = {"id": "default", "label": "Other agents", "match": ["*"], "stages": [
    {"id": "running", "label": "Running"}, {"id": "done", "label": "Done"}]}

# Tool calls that legitimately sit quiet for a long time. Group 1 (optional) = declared seconds.
LONG_WAITS = [
    re.compile(r"\bsleep\s+(\d+)"),
    re.compile(r"\btimeout\s+(?:-\w+\s+)*(\d+)"),
    re.compile(r"^process(?:_manage)?\(.*\bwait\b.*?\b(\d+)\s*s?\)"),
    re.compile(r"^process(?:_manage)?\(.*\bwait\b()"),
    re.compile(r"\bgh run watch\b()"),
    re.compile(r"\bgh pr checks\b[^|;&]*--watch()"),
]
CI_RE = re.compile(r"\bgh (?:pr checks|run watch|run view)\b")
_NUM = r"(\d+)(?!\d)(?!\s*…)"  # a number the log didn't truncate mid-way
PR_RES = [re.compile(r"\bgh pr (?:create|view|checks|ready|edit|merge|comment|diff)\s+#?" + _NUM),
          re.compile(r"/pull/" + _NUM), re.compile(r"\bPR #" + _NUM)]
LINE_RE = re.compile(r"^(\d\d):(\d\d):(\d\d) ([a-z_]+)\s*\| ?(.*)$")
FINAL_STATUS_RE = re.compile(r"\bstatus=([a-z_]+)")


# ---------------------------------------------------------------- settings

def _bool(key: str, default: bool) -> bool:
    v = core._setting(key, default)
    return v.strip().lower() in ("1", "true", "yes", "on") if isinstance(v, str) else bool(v)


def _int(key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(core._setting(key, default))))
    except (TypeError, ValueError):
        return default


def agents_enabled() -> bool:
    return _bool("agents_tab", True)


def badges_enabled() -> bool:
    return _bool("agent_badges", True)


def _minutes(raw, where: str):
    """A threshold in minutes: positive int, or None = never (null / 0). Raises ValueError when invalid."""
    if raw is None or raw == "" or raw == 0:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{where}: must be a number of minutes or null")
    try:
        v = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{where}: must be a number of minutes or null, not {raw!r}")
    if v < 0 or v != v:
        raise ValueError(f"{where}: can't be negative")
    if v == 0:
        return None
    return min(MAX_THRESHOLD_MIN, max(1, int(round(v))))


def global_thresholds(errors: list | None = None) -> tuple[int | None, int | None]:
    """(quiet, stuck) minutes from settings; None = never. A legacy ``agent_stale_minutes`` (0.2.0's
    single threshold) counts as the stuck minutes when ``agent_stuck_minutes`` isn't set."""
    errors = [] if errors is None else errors
    s = core._plugin_settings()
    has = lambda k: s.get(k) not in (None, "")
    quiet, stuck = DEFAULT_QUIET_MIN, DEFAULT_STUCK_MIN
    if has("agent_stuck_minutes"):
        try:
            stuck = _minutes(s["agent_stuck_minutes"], "Setting 'stuck minutes'")
        except ValueError as e:
            errors.append(str(e))
    elif has("agent_stale_minutes"):
        try:
            stuck = _minutes(s["agent_stale_minutes"], "Setting 'stale minutes'")
        except ValueError as e:
            errors.append(str(e))
    if has("agent_quiet_minutes"):
        try:
            quiet = _minutes(s["agent_quiet_minutes"], "Setting 'quiet minutes'")
        except ValueError as e:
            errors.append(str(e))
        if quiet is not None and stuck is not None and quiet >= stuck:
            errors.append(f"Settings: quiet minutes ({quiet}) must be less than stuck minutes ({stuck}); quiet ignored")
            quiet = None
    elif quiet is not None and stuck is not None and quiet >= stuck:
        quiet = None  # legacy single threshold (or a low stuck setting): red only, like 0.2.0
    return quiet, stuck


def resolve_thresholds(stage: dict, g_quiet, g_stuck, where: str, errors: list) -> dict:
    """A step's effective thresholds: its own ``quiet_after`` / ``stuck_after`` when present (null/0 =
    never), else the global settings. Both set on the step with quiet >= stuck is a config error."""
    out = {"quiet_after": g_quiet, "stuck_after": g_stuck, "quiet_custom": False, "stuck_custom": False}
    for k, flag in (("quiet_after", "quiet_custom"), ("stuck_after", "stuck_custom")):
        if k in stage:
            try:
                out[k], out[flag] = _minutes(stage[k], f"{where}: {k}"), True
            except ValueError as e:
                errors.append(str(e))
    q, st = out["quiet_after"], out["stuck_after"]
    if q is not None and st is not None and q >= st:
        if out["quiet_custom"] and out["stuck_custom"]:
            errors.append(f"{where}: quiet_after ({q}) must be less than stuck_after ({st}); quiet ignored")
        out["quiet_after"] = None  # yellow can't come after red
    return out


def finished_hours() -> int:
    return _int("agent_finished_hours", DEFAULT_FINISHED_H, 0, 7 * 24)


def poll_seconds() -> int:
    return _int("agent_poll_seconds", DEFAULT_POLL_S, 5, 600)


def key_regex() -> re.Pattern:
    raw = core._setting("agent_key_regex", DEFAULT_KEY_REGEX)
    try:
        return re.compile(str(raw))
    except re.error:
        return re.compile(DEFAULT_KEY_REGEX)


# ---------------------------------------------------------------- flows

def _raw_flows():
    raw = core._setting("flows", None)
    if isinstance(raw, str):
        txt = raw.strip()
        if not txt:
            return None
        try:
            return json.loads(txt)
        except ValueError:
            try:
                import yaml  # optional: YAML text works when PyYAML is around (it is in Hermes)

                return yaml.safe_load(txt)
            except Exception:
                raise ValueError("Flows setting is neither valid JSON nor YAML")
    return raw or None


def _clean_flow(f, i: int, errors: list, g: tuple = (DEFAULT_QUIET_MIN, DEFAULT_STUCK_MIN)) -> dict | None:
    if not isinstance(f, dict):
        errors.append(f"flow #{i + 1}: not an object")
        return None
    fid = str(f.get("id") or "").strip()
    if not STAGE_RE.match(fid):
        errors.append(f"flow #{i + 1}: id must be lowercase letters, digits, _ or -")
        return None
    match = f.get("match", ["*"])
    match = [match] if isinstance(match, str) else match
    if not isinstance(match, list) or not all(isinstance(m, str) and m for m in match):
        errors.append(f"flow '{fid}': match must be a list of patterns like 'ABC-*'")
        return None
    stages, seen = [], set()
    for s in f.get("stages") or []:
        if isinstance(s, str):
            s = {"id": s, "label": s}
        if not isinstance(s, dict) or not STAGE_RE.match(str(s.get("id") or "")) or s["id"] in seen:
            errors.append(f"flow '{fid}': bad or duplicate step {s!r}")
            continue
        hints = []
        for h in s.get("hints") or []:
            try:
                hints.append(re.compile(str(h)))
            except re.error as e:
                errors.append(f"flow '{fid}' step '{s['id']}': bad hint {h!r} ({e})")
        seen.add(s["id"])
        th = resolve_thresholds(s, g[0], g[1], f"flow '{fid}' step '{s['id']}'", errors)
        stages.append({"id": s["id"], "label": str(s.get("label") or s["id"])[:40], "hints": [h.pattern for h in hints],
                       **th, "_hints": hints})
    if not stages:
        errors.append(f"flow '{fid}': needs at least one step")
        return None
    start = str(f.get("start") or "")
    if start not in seen:  # where a running agent that never reported (and matched no hint) sits
        start = stages[0]["id"]
    return {"id": fid, "label": str(f.get("label") or fid)[:40], "match": match, "stages": stages, "start": start}


def flows() -> tuple[list[dict], list[str]]:
    """Effective flows (user's or the shipped default) + the fallback, and any config errors."""
    errors: list[str] = []
    g = global_thresholds(errors)
    try:
        raw = _raw_flows()
    except ValueError as e:
        raw = None
        errors.append(str(e))
    if raw is not None and not isinstance(raw, list):
        errors.append("Flows setting must be a list of flows")
        raw = None
    src = raw if raw else DEFAULT_FLOWS
    out = [f for f in (_clean_flow(f, i, errors, g) for i, f in enumerate(src)) if f]
    if raw and not out:
        out = [_clean_flow(f, i, [], g) for i, f in enumerate(DEFAULT_FLOWS)]
    if not any(f["id"] == FALLBACK_FLOW["id"] for f in out):
        out.append(_clean_flow(FALLBACK_FLOW, len(out), errors, g))
    return out, errors


def match_flow(key: str, flow_list: list[dict]) -> dict:
    """First flow with a pattern matching the card key; the fallback flow catches the rest."""
    for f in flow_list:
        if f["id"] == FALLBACK_FLOW["id"]:
            continue
        if any(fnmatch.fnmatchcase(key or "", p) for p in f["match"]):
            return f
    return next(f for f in flow_list if f["id"] == FALLBACK_FLOW["id"])


def public_flow(f: dict) -> dict:
    return {k: v for k, v in f.items() if k != "stages"} | {
        "stages": [{k: v for k, v in s.items() if not k.startswith("_")} for s in f["stages"]]}


# ---------------------------------------------------------------- transcripts

def live_root() -> Path:
    """Hermes's live-transcript root for the active profile (never a hardcoded ~/.hermes)."""
    override = os.environ.get("WORKBOARD_LIVE_DIR")
    if override:
        return Path(override)
    try:
        from agent.subagents.live_log import live_transcript_root

        return Path(live_transcript_root())
    except Exception:
        pass
    try:
        from hermes_constants import get_hermes_dir

        return Path(get_hermes_dir("cache/delegation", "delegation_cache")) / "live"
    except Exception:
        return Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")) / "cache" / "delegation" / "live"


def _local(s) -> datetime | None:
    try:
        return datetime.strptime(str(s), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _read_tail(path: Path) -> tuple[str, str]:
    """(header, tail) of a log: first 2 KB for the header, last TAIL_BYTES for recent events."""
    with open(path, "rb") as fh:
        head = fh.read(2048).decode("utf-8", "replace")
        size = fh.seek(0, 2)
        fh.seek(max(0, size - TAIL_BYTES))
        tail = fh.read().decode("utf-8", "replace")
    if size > TAIL_BYTES:
        tail = tail.split("\n", 1)[1] if "\n" in tail else ""
    return head, tail


def parse_log(path: Path) -> dict:
    """Events of one task log: tool calls (time + one-liner), last event, final status, PR number."""
    head, tail = _read_tail(path)
    mtime = datetime.fromtimestamp(path.stat().st_mtime)
    started = None
    for line in head.splitlines()[:8]:
        if line.startswith("started: "):
            started = _local(line[9:].strip())
    events, final, pr, pr_result = [], None, None, None
    day = mtime.date()
    raw = []
    for line in tail.splitlines():
        m = LINE_RE.match(line)
        if m:
            raw.append(m)
    # Lines carry only HH:MM:SS: anchor them to the log's mtime and walk back over midnight.
    stamp_next = None
    stamped = []
    for m in reversed(raw):
        t = datetime.combine(day, datetime.min.time()).replace(hour=int(m[1]), minute=int(m[2]), second=int(m[3]))
        if t > mtime + timedelta(minutes=1):
            t -= timedelta(days=1)
        while stamp_next is not None and t > stamp_next + timedelta(minutes=1):
            t -= timedelta(days=1)
        day = t.date()
        stamp_next = t
        stamped.append((t, m[4], m[5]))
    stamped.reverse()
    for t, role, text in stamped:
        if role == "tool" and text.startswith("-> "):
            events.append({"at": t, "role": "tool", "text": text[3:].strip()})
        elif role in ("result", "final"):
            events.append({"at": t, "role": role, "text": ""})
            if role == "final":
                fm = FINAL_STATUS_RE.search(text)
                if fm:
                    final = fm[1]
        if role in ("tool", "result"):  # newest mention wins; a tool call beats a result line
            for rx in PR_RES:
                pm = rx.search(text)
                if pm:
                    if role == "tool":
                        pr = pm[1]
                    else:
                        pr_result = pm[1]
                    break
    return {"started": started, "mtime": mtime, "events": events, "final": final, "pr": pr or pr_result,
            "last_role": stamped[-1][1] if stamped else None}


def extract_key(goal: str, rx: re.Pattern | None = None) -> str:
    """Card key: first key-regex match in the goal, else '#<PR>', else a short goal."""
    rx = rx or re.compile(DEFAULT_KEY_REGEX)
    m = rx.search(goal or "")
    if m:
        return m.group(0)
    pm = re.search(r"(?:PR\s*#|pull/|#)(\d+)", goal or "")
    if pm:
        return f"#{pm[1]}"
    words = re.sub(r"\s+", " ", goal or "").strip().split(" ")
    short = " ".join(words[:4])
    return (short[:32] + "…") if len(short) > 32 else (short or "agent")


def short_title(goal: str, key: str) -> str:
    g = re.sub(r"\s+", " ", goal or "").strip()
    i = g.find(key) if key else -1
    if 0 <= i <= 40:
        g = re.sub(r"^\s*(?:\([^)]*\))?\s*[:\-–—]?\s*", "", g[i + len(key):]) or g
    return g[:160]


def long_wait(cmd: str) -> tuple[bool, int | None]:
    """Is this tool call a known long wait? (yes/no, declared seconds or None when unbounded)."""
    for rx in LONG_WAITS:
        m = rx.search(cmd or "")
        if m:
            return True, (int(m[1]) if m.lastindex and m[1] else None)
    return False, None


def classify(idle_s: float, quiet: int | None, stuck: int | None, last_tool: str | None, in_progress: bool) -> str:
    """'active' | 'waiting' | 'quiet' | 'stuck' for a running agent idle ``idle_s`` seconds.
    A tool call still running that is a known long wait is 'waiting' for its declared duration
    (forever when unbounded); past that, only the overrun counts toward quiet/stuck.
    quiet/stuck None = that alarm never fires in this step."""
    waiting, secs = long_wait(last_tool or "") if in_progress else (False, None)
    if waiting:
        if secs is None or idle_s < secs:
            return "waiting"
        idle_s -= secs
    if stuck is not None and idle_s >= stuck * 60:
        return "stuck"
    if quiet is not None and idle_s >= quiet * 60:
        return "quiet"
    return "waiting" if waiting else "active"


def hint_stage(events: list[dict], flow: dict) -> tuple[str | None, datetime | None]:
    """Newest step whose hints match a tool call, and when that step started (first match in its run)."""
    cur, since = None, None
    for e in events:
        if e["role"] != "tool":
            continue
        hit = next((s["id"] for s in flow["stages"] if any(h.search(e["text"]) for h in s["_hints"])), None)
        if hit and hit != cur:
            cur, since = hit, e["at"]
    return cur, since


# ---------------------------------------------------------------- self-reported stages

def _stages_path() -> Path:
    return core.data_dir() / "stages.json"


def load_stages() -> dict:
    try:
        d = json.loads(_stages_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"by_task": {}, "by_key": {}}
    cutoff = time.time() - STAGE_TTL_DAYS * 86400
    keep = lambda m: {k: v for k, v in (m or {}).items() if isinstance(v, dict) and v.get("ts", 0) > cutoff}
    return {"by_task": keep(d.get("by_task")), "by_key": keep(d.get("by_key"))}


def _save_stages(d: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=core.data_dir(), prefix=".tmp.", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(d, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, _stages_path())


def resolve_task(task_id: str | None) -> dict | None:
    """Map the calling subagent (its tool-call ``task_id`` = Hermes subagent id) to
    ``{delegation_id, index, goal}`` via Hermes's subagent registry + the delegation manifest."""
    if not task_id:
        return None
    try:
        from agent.subagents.registry import get_subagent_attribution

        attr = get_subagent_attribution(task_id)
    except Exception:
        attr = None
    if not attr or not attr.get("delegation_id"):
        return None
    deleg = str(attr["delegation_id"])
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,80}", deleg):
        return None
    goal = re.sub(r"\s+", " ", str(attr.get("goal") or "")).strip()
    idx = None
    try:
        tasks = json.loads((live_root() / deleg / "manifest.json").read_text(encoding="utf-8-sig")).get("tasks") or []
    except (OSError, ValueError, AttributeError):
        tasks = []
    if len(tasks) == 1:
        idx = tasks[0].get("index", 0)
    elif tasks and goal:
        probe = goal[:120]
        hits = [t.get("index") for t in tasks if re.sub(r"\s+", " ", str(t.get("goal") or ""))[:120] == probe]
        if len(hits) == 1:
            idx = hits[0]
    if idx is None:
        m = re.match(r"sa-(\d+)-", task_id)
        idx = int(m[1]) if m else None
    if idx is None:
        return None
    return {"delegation_id": deleg, "index": int(idx), "goal": goal}


def report_stage(stage: str, key: str = "", note: str = "", task_id: str | None = None) -> dict:
    """Store an agent's own 'I'm at step X' report. Mapped to the calling delegation task when
    Hermes can tell us which subagent called; else (or also) by card key."""
    stage = (stage or "").strip().lower()
    if not STAGE_RE.match(stage):
        raise core.WorkboardError("stage must be a step id like 'coding' or 'self_review'", 400)
    key = (key or "").strip()[:64]
    note = re.sub(r"\s+", " ", note or "").strip()[:200]
    task = resolve_task(task_id)
    if task and not key:
        key = extract_key(task["goal"], key_regex())
    if not task and not key:
        raise core.WorkboardError("Pass key (e.g. the ticket key): this call can't be matched to a delegated agent", 400)
    rec = {"stage": stage, "note": note, "key": key, "ts": time.time(), "at": core._iso_now()}
    with core._file_lock():
        d = load_stages()
        tid = f"{task['delegation_id']}:{task['index']}" if task else None
        if tid:
            prev = d["by_task"].get(tid) or {}
            rec_t = dict(rec, since=prev.get("since") if prev.get("stage") == stage else rec["ts"])
            d["by_task"][tid] = rec_t
        if key:
            prev = d["by_key"].get(key) or {}
            d["by_key"][key] = dict(rec, since=prev.get("since") if prev.get("stage") == stage else rec["ts"])
        _save_stages(d)
    fl, _ = flows()
    flow = match_flow(key, fl)
    known = [s["id"] for s in flow["stages"]]
    out = {"stage": stage, "key": key, "mapped_to": f"{tid}" if tid else f"key {key}", "flow": flow["id"]}
    if stage not in known:
        out["warning"] = f"'{stage}' isn't a step of the '{flow['label']}' flow. Steps: {', '.join(known)}"
    return out


# ---------------------------------------------------------------- the board

def _fmt_min(m: float) -> int:
    return max(0, int(m // 60))


def _agent(deleg: str, manifest: dict, task: dict, ctx: dict) -> dict | None:
    idx = task.get("index")
    if not isinstance(idx, int):
        raise ValueError("task without index")
    goal = re.sub(r"\s+", " ", str(task.get("goal") or "")).strip()
    log = ctx["root"] / deleg / f"task-{idx}.log"  # never trust the manifest's absolute path
    now: datetime = ctx["now"]
    info = parse_log(log) if log.is_file() else {"started": None, "mtime": None, "events": [], "final": None,
                                                  "pr": None, "last_role": None}
    started = info["started"] or _local(manifest.get("started")) or info["mtime"] or now
    last = info["mtime"] or started
    status = str(task.get("status") or "running")
    if status == "running" and info["final"]:
        status = info["final"]
    finished = status != "running"
    idle_s = max(0.0, (now - last).total_seconds())
    if finished:
        done_at = _local(manifest.get("completed")) or last
        if (now - done_at).total_seconds() > ctx["finished_h"] * 3600:
            return None
    else:
        done_at = None
        if idle_s > max(ctx["finished_h"], 1) * 3600:
            return None  # "running" with no sign of life for longer than the window: a lost run (e.g. restart)
    key = extract_key(goal, ctx["key_rx"])
    flow = match_flow(key, ctx["flows"])
    ids = [s["id"] for s in flow["stages"]]
    tools = [e for e in info["events"] if e["role"] == "tool"]
    last_tool = tools[-1]["text"] if tools else None
    in_progress = info["last_role"] == "tool"
    tid = f"{deleg}:{idx}"
    rep = ctx["stages"]["by_task"].get(tid)
    if not rep and key:
        k = ctx["stages"]["by_key"].get(key)
        if k and k.get("ts", 0) >= started.timestamp() - 60:
            rep = k
    stage, since, source = None, None, "default"
    if rep and rep.get("stage") in ids:
        stage, source = rep["stage"], "reported"
        since = datetime.fromtimestamp(rep.get("since") or rep.get("ts") or time.time())
    else:
        h, hs = hint_stage(info["events"], flow)
        if h:
            stage, since, source = h, hs, "hint"
    if finished:
        if status == "completed" or not stage:
            if stage != ids[-1]:
                since = done_at
            stage = ids[-1]
    elif not stage:
        stage, since = flow["start"], started
    since = since or started
    end = done_at or now
    cur = ids.index(stage)
    step = flow["stages"][cur]
    state = "finished" if finished else classify(idle_s, step["quiet_after"], step["stuck_after"], last_tool, in_progress)
    pr = info["pr"] or (re.search(r"PR\s*#(\d+)", goal) or [None, None])[1]
    return {
        "id": tid, "delegation_id": deleg, "index": idx, "key": key, "title": short_title(goal, key), "goal": goal[:500],
        "status": status, "finished": finished, "flow": flow["id"], "flow_label": flow["label"],
        "stage": stage, "stage_label": flow["stages"][cur]["label"], "stage_source": source,
        "note": ((rep or {}).get("note") or "") if source == "reported" else "",
        "started": started.isoformat(timespec="seconds"), "last_activity": last.isoformat(timespec="seconds"),
        "finished_at": done_at.isoformat(timespec="seconds") if done_at else None,
        "running_min": _fmt_min((end - started).total_seconds()), "stage_min": _fmt_min((end - since).total_seconds()),
        "idle_min": _fmt_min(idle_s), "state": state, "stale": state == "stuck", "quiet": state == "quiet",
        "waiting": state == "waiting", "quiet_after": step["quiet_after"], "stuck_after": step["stuck_after"],
        "ci": bool(not finished and last_tool and CI_RE.search(last_tool)),
        "pr": f"#{pr}" if pr else None, "last_action": last_tool,
        "actions": [{"at": e["at"].isoformat(timespec="seconds"), "text": e["text"][:240]} for e in reversed(tools[-RECENT_ACTIONS:])],
        "timeline": [{"id": s["id"], "label": s["label"], "state": "done" if i < cur else "current" if i == cur else "todo"}
                     for i, s in enumerate(flow["stages"])],
        "failed": finished and status not in ("completed",),
    }


def agents(now: datetime | None = None) -> dict:
    """Every running agent + agents finished within the window, grouped by flow. Never raises for bad files."""
    fl, flow_errors = flows()
    root = live_root()
    g_quiet, g_stuck = global_thresholds()
    ctx = {"root": root, "now": now or datetime.now(), "flows": fl, "key_rx": key_regex(), "stages": load_stages(),
           "finished_h": finished_hours()}
    out, errors = [], []
    try:
        dirs = [d for d in root.iterdir() if d.is_dir()] if root.is_dir() else []
    except OSError as e:
        dirs, errors = [], [{"delegation_id": "", "error": f"can't read transcripts: {e}"}]
    horizon = time.time() - 8 * 86400
    for d in dirs:
        try:
            if d.stat().st_mtime < horizon:
                continue
            mp = d / "manifest.json"
            if not mp.is_file():
                continue
            manifest = json.loads(mp.read_text(encoding="utf-8-sig"))
            if not isinstance(manifest, dict) or not isinstance(manifest.get("tasks"), list):
                raise ValueError("manifest has no task list")
            for task in manifest["tasks"]:
                if not isinstance(task, dict):
                    continue
                try:
                    a = _agent(d.name, manifest, task, ctx)
                except Exception as e:  # one bad task never hides the others
                    errors.append({"delegation_id": d.name, "error": f"task {task.get('index')}: {type(e).__name__}: {e}"})
                    continue
                if a:
                    out.append(a)
        except Exception as e:
            errors.append({"delegation_id": d.name, "error": f"{type(e).__name__}: {e}"})
    out.sort(key=lambda a: (a["finished"], a["started"]))
    running = [a for a in out if not a["finished"]]
    return {
        "enabled": agents_enabled(), "badges": badges_enabled(), "poll_seconds": poll_seconds(),
        "quiet_minutes": g_quiet, "stuck_minutes": g_stuck,
        "stale_minutes": g_stuck or 0,  # 0.2.0 panels read this
        "finished_hours": ctx["finished_h"],
        "flows": [public_flow(f) for f in fl], "flow_errors": flow_errors,
        "agents": out, "running": len(running),
        # Only red (stuck) and failed agents need a look; quiet (yellow) ones are counted apart.
        "need_look": sum(1 for a in out if a["stale"] or a["failed"]),
        "quiet_count": sum(1 for a in out if a["quiet"]),
        "errors": errors[:20], "fetched_at": core._iso_now(),
    }
