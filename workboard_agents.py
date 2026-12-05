"""Workboard agents: what Hermes's delegated subagents are doing, as cards on a board.

Read-only view over the live transcripts Hermes writes for every delegate_task
child (``<hermes_home>/cache/delegation/live/<delegation_id>/manifest.json`` +
``task-<n>.log``). Each agent is placed in a step of a user-configured *flow*:

1. the step the agent reported itself with the ``agent_stage`` tool (stored in
   the plugin's data dir), else
2. the newest step whose regex ``hints`` match one of its recent tool calls, else
3. the flow's ``start`` step (default: its first) while running, its last step once finished.

A run Hermes still lists as ``running`` but that can't be alive any more (the app or gateway restarted
mid-run, see ``is_interrupted``) is shown gray as *interrupted*, never as stuck. Runs are grouped by
card key and the newest one wins (a running one always does); the others are listed as its
``earlier_runs``. An interrupted run that is its card's newest is *superseded* (gray, in Done) once the
card's PR is open or merged (``pr_lookup``). Jobs from configured file sources (``job_sources``, see
workboard_sources) join the same cards; a PR's title names its card.

A keyed run's PR is only one that belongs to its card (``choose_pr``): the PR the agent reported with
agent_stage, else a PR whose title has the card key, else a PR the agent opened (``gh pr create``). A PR
merely mentioned in the brief or a tool result (a spec PR, the base branch's merge) is never the run's PR.

Only tool-call one-liners (already credential-redacted by Hermes) leave this
module; assistant text, thinking, results and summaries never do. Stdlib only.
Nothing here can stop or steer an agent.
"""
from __future__ import annotations

import contextlib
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
    from . import workboard_sources as sources
except ImportError:  # loaded standalone (tests, the panel backend)
    import workboard_core as core
    import workboard_sources as sources

DEFAULT_KEY_REGEX = r"[A-Z][A-Z0-9]+-\d+"
DEFAULT_QUIET_MIN = 15  # idle this long: yellow "quiet"
DEFAULT_STUCK_MIN = 45  # idle this long: red "stuck?"
MAX_THRESHOLD_MIN = 7 * 24 * 60
DEFAULT_FINISHED_H = 12
DEFAULT_DEAD_H = 6  # "running" with no transcript activity this long = interrupted, whatever process ran it
DEFAULT_KEY_HINTS = [r"\bresume-(\d+)", r"\bwt-(\d+)"]  # card numbers in paths of resumed runs' goals
MAX_EARLIER_RUNS = 10
_IMPORT_TIME = time.time()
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
# 0.4.2: which PRs belong to a run. gh pr create prints the new PR's URL as its last output line.
PR_CREATE_RE = re.compile(r"\bgh pr create\b")
PR_QUERY_RE = re.compile(r"\bgh (?:pr (?:view|list|status|checks|diff)|search|api)\b")  # read others' PRs
CREATED_URL_RE = re.compile(r'(?:"output": "|\\n|^[^{"]*?: )https://github\.com/[\w.-]+/[\w.-]+/pull/' + _NUM
                            + r'(?=\\n|"|\s*$)')
NOTE_PR_RE = re.compile(r"(?:\bPR\s*#?\s*|/pull/)" + _NUM, re.I)  # "PR #42 open"; a bare "#42" may be anyone's
STAGE_PR_ARG_RE = re.compile(r"""['"]pr['"]:\s*['"]?(?:[^'"]*?/pull/|PR\s*#?|#)?""" + _NUM)
STAGE_NOTE_ARG_RE = re.compile(r"""['"]note['"]:\s*(?:'([^']*)|"([^"]*))""")
STAGE_KEY_ARG_RE = re.compile(r"""['"]key['"]:\s*['"]([^'"]*)""")
GOAL_PR_RE = re.compile(r"(?:PR\s*#|pull/|#)(\d+)")
MAX_MENTION_LOOKUPS = 3  # per run without an own PR: its highest-numbered mentioned PRs get a title check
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


def dead_hours() -> int:
    """0 = off: a silent 'running' run is then only judged by the process-start rule."""
    return _int("agent_dead_hours", DEFAULT_DEAD_H, 0, 30 * 24)


def key_hints(errors: list | None = None) -> list[re.Pattern]:
    """``key_hints`` setting: regexes whose group 1 is a card number (or a whole key) in a goal's paths."""
    raw = core._setting("key_hints", None)
    if raw is None:
        raw = DEFAULT_KEY_HINTS
    if isinstance(raw, str):
        txt = raw.strip()
        try:
            raw = json.loads(txt) if txt.startswith("[") else [ln.strip() for ln in txt.splitlines() if ln.strip()]
        except ValueError:
            raw = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    if not isinstance(raw, list):
        raw = [raw]
    out = []
    for h in raw:
        try:
            rx = re.compile(str(h))
        except re.error as e:
            if errors is not None:
                errors.append(f"Setting 'key hints': bad regex {h!r} ({e})")
            continue
        if rx.groups < 1:
            if errors is not None:
                errors.append(f"Setting 'key hints': {h!r} needs a (group) around the card number")
            continue
        out.append(rx)
    return out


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
    events, final, pr, pr_result, repos = [], None, None, None, {}
    seen, created, reported, last_call = [], [], [], None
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
            last_call = text[3:].strip()
            events.append({"at": t, "role": "tool", "text": last_call})
            if last_call.startswith("agent_stage("):
                rp = stage_call_pr(last_call)
                if rp:
                    reported.append(rp)
        elif role in ("result", "final"):
            events.append({"at": t, "role": role, "text": ""})
            if role == "final":
                fm = FINAL_STATUS_RE.search(text)
                if fm:
                    final = fm[1]
        if role in ("tool", "result"):  # newest mention wins; a tool call beats a result line
            repos.update(sources.repos_in(text))
            for rx in PR_RES:
                pm = rx.search(text)
                if pm:
                    if role == "tool":
                        pr = pm[1]
                    else:
                        pr_result = pm[1]
                    break
            seen += [m[1] for rx in PR_RES for m in rx.finditer(text)]
        if role == "result":  # PRs this run opened: the result of a gh pr create, or a bare PR URL as output
            if last_call and PR_CREATE_RE.search(last_call):
                created += [m[1] for m in PR_RES[1].finditer(text)]
            elif not (last_call and PR_QUERY_RE.search(last_call)):
                created += [m[1] for m in CREATED_URL_RE.finditer(text)]
            last_call = None
    return {"started": started, "mtime": mtime, "events": events, "final": final, "pr": pr or pr_result,
            "last_role": stamped[-1][1] if stamped else None, "pr_repos": repos,
            "seen": _nums(seen), "created": _nums(created), "reported": reported}


def _nums(xs) -> list[str]:
    """PR numbers, normalized and deduped, in order of (last) appearance."""
    out = [str(int(x)) for x in xs]
    return list(reversed(dict.fromkeys(reversed(out))))


def pr_number(v) -> str | None:
    """A PR number from '42', '#42', 'PR #42' or a PR URL; None when it isn't one."""
    s = str(v if v is not None else "").strip()
    m = re.fullmatch(r"(?:PR\s*)?#?(\d{1,9})", s, re.I) or re.fullmatch(r"https?://\S*/pull/(\d{1,9})/?\S*", s)
    return str(int(m[1])) if m else None


def note_pr(note) -> str | None:
    """The PR an agent_stage note names ('PR #42 open', '.../pull/42'); a bare '#42' doesn't count."""
    m = NOTE_PR_RE.search(str(note or ""))
    return str(int(m[1])) if m else None


def stage_call_pr(call: str) -> tuple[str | None, str, str] | None:
    """(key or None, PR, 'pr' | 'note') from an agent_stage tool call one-liner that reports a PR."""
    m = STAGE_PR_ARG_RE.search(call)
    n, kind = (m[1], "pr") if m else (None, None)
    if not n:
        nm = STAGE_NOTE_ARG_RE.search(call)
        n, kind = note_pr((nm[1] if nm[1] is not None else nm[2]) if nm else ""), "note"
    if not n:
        return None
    km = STAGE_KEY_ARG_RE.search(call)
    return ((km[1].strip() or None) if km else None), str(int(n)), kind


def _rec_prs(rec: dict | None) -> tuple[str | None, str | None]:
    """(pr field, PR named in the note) of a stored agent_stage report (0.4.1 reports: the note only)."""
    if not rec:
        return None, None
    return pr_number(rec.get("pr")) if rec.get("pr") else None, rec.get("note_pr") or note_pr(rec.get("note"))


def choose_pr(key: str, cands: dict, titles: dict, rx: re.Pattern) -> tuple[str | None, str | None]:
    """A keyed run's PR and why: (number, 'reported' | 'title' | 'created') or (None, None).
    1. the PR the agent reported with agent_stage: its pr, else a 'PR #N' in its note unless that PR's title
       names another card;
    2. a PR whose title (``titles``: number -> title, from the cached lookups) has the card key: one the
       run opened beats one it only mentioned, then the highest number;
    3. a PR the run opened (gh pr create) whose title doesn't name another card.
    A PR only mentioned (brief, kickoff, a spec link, someone else's PR) never counts without its title."""
    if cands.get("reported"):
        return cands["reported"], "reported"
    keys_in = lambda t: {m.group(0) for m in rx.finditer(t or "")}
    noted = cands.get("noted")
    if noted and not (noted in titles and keys_in(titles[noted]) and key not in keys_in(titles[noted])):
        return noted, "reported"
    created = cands.get("created") or []
    named = [n for n in dict.fromkeys(created + (cands.get("seen") or [])) if n in titles and key in keys_in(titles[n])]
    if named:
        pool = [n for n in named if n in created] or named
        return max(pool, key=int), "title"
    ok = [n for n in created if not (n in titles and keys_in(titles[n]))]
    if ok:
        return max(ok, key=int), "created"
    return None, None


def own_prs(cands: dict) -> list[str]:
    """PRs a run reported or opened (newest first): looked up first, and they spare its mentions a lookup."""
    return [n for n in (cands.get("reported"), cands.get("noted")) if n] + list(reversed(cands.get("created") or []))


def mentioned_prs(cands: dict) -> list[str]:
    """The highest-numbered PRs a run only mentioned (title check candidates)."""
    rest = set(cands.get("seen") or []) - set(cands.get("created") or [])
    return sorted(rest, key=int, reverse=True)[:MAX_MENTION_LOOKUPS]


# ---------------------------------------------------------------- liveness

def _in_process() -> bool:
    """The registry and process-start checks only mean something when this code runs inside the
    process that runs the agents (``plugins.isolation: in_process``, Hermes's default)."""
    try:
        from hermes_cli.config import load_config_readonly

        iso = ((load_config_readonly() or {}).get("plugins") or {}).get("isolation") or "in_process"
    except Exception:
        iso = "in_process"
    return str(iso) == "in_process"


def process_start_time() -> float:
    """When this process started (epoch seconds): /proc/self/stat on Linux, else when this module
    was imported (Desktop loads plugin backends at startup)."""
    try:
        stat = Path("/proc/self/stat").read_text()
        ticks = int(stat.rsplit(")", 1)[1].split()[19])  # field 22: starttime, clock ticks after boot
        btime = next(int(ln.split()[1]) for ln in Path("/proc/stat").read_text().splitlines() if ln.startswith("btime "))
        t = btime + ticks / os.sysconf("SC_CLK_TCK")
        return t if 0 < t <= time.time() + 60 else _IMPORT_TIME
    except Exception:
        return _IMPORT_TIME


def _norm_goal(g) -> str:
    return re.sub(r"\s+", " ", str(g or "")).strip()[:120]


def live_subagents() -> list[tuple[str, int | None, str]] | None:
    """``(delegation_id, task index or None, goal prefix)`` of every child running in THIS process,
    read from Hermes's live subagent registry; None when the registry can't be read (never raises)."""
    try:
        from agent.subagents import registry as reg

        active = reg._active_subagents
        lock = getattr(reg, "_active_subagents_lock", None)
        with lock if lock is not None else contextlib.nullcontext():
            recs = list(active.items())
    except Exception:
        return None
    out = []
    for sid, r in recs:
        try:
            m = re.match(r"sa-(\d+)-", str(sid))  # Hermes's default id: sa-<task index>-<hex>
            out.append((str(r.get("delegation_id") or ""), int(m[1]) if m else None, _norm_goal(r.get("goal"))))
        except Exception:
            continue
    return out


def is_live(deleg: str, idx: int, goal: str, live: list, single: bool) -> bool:
    """Is manifest task ``deleg:idx`` one of the live children? Matched by delegation id plus task
    index or goal (only one task in the batch: the delegation alone), or by goal when the registry
    record has no delegation id. Errs toward 'live'."""
    g = _norm_goal(goal)
    for d, i, lg in live:
        if d == deleg and (single or i == idx or (g and lg == g)):
            return True
        if not d and g and lg == g:
            return True
    return False


def is_interrupted(idle_s: float, last_ts: float, live_hit: bool | None, ctx: dict) -> bool:
    """A 'running' run that can't be alive:
    - silent longer than ``agent_dead_hours`` (any process; covers orphans from reboots), or
    - its last transcript write is older than this process's start AND it isn't a live child here
      (``live_hit`` None = registry unreadable: the start time alone decides).
    Out of process (plugin host isolation) only the first rule applies."""
    if ctx["dead_h"] and idle_s > ctx["dead_h"] * 3600:
        return True
    start = ctx.get("proc_start")
    if start is None:
        return False
    return not live_hit and last_ts < start


# ---------------------------------------------------------------- keys + titles

KEYISH = re.compile(r"^([A-Za-z][A-Za-z0-9_]*)-(\d+)$")


def hinted_key(goal: str, hints: list[re.Pattern], known: dict, rx: re.Pattern) -> str | None:
    """Card key from a ``key_hints`` match (e.g. ``resume-2185``). A bare number takes the key prefix
    of other runs with that number (2185 + an ABC-2185 run = ABC-2185); ambiguous or unknown = None."""
    for h in hints:
        for m in h.finditer(goal or ""):
            val = (m.group(1) or "").strip()
            if not val:
                continue
            if val.isdigit():
                cands = known.get(str(int(val))) or set()
                if len(cands) == 1:
                    return next(iter(cands))
                continue
            for v in (val, val.upper()):
                if rx.fullmatch(v):
                    return v
    return None


def resolve_key(goal: str, rx: re.Pattern, hints: list[re.Pattern], known: dict, reported: str | None = None) -> tuple[str, str]:
    """(key, source): the agent's own agent_stage key > a key_hints match that resolves to a key (with
    prefix inference) > key regex in the goal > '#<PR>' > a short goal (source 'none' = not a card key,
    never grouped). Hints go before the goal's first key because resume goals name their work path
    (``wt-2206``) but often mention another ticket first ("your base, ABC-2205")."""
    if reported:
        return reported, "reported"
    k = hinted_key(goal, hints, known, rx)
    if k:
        return k, "hint"
    m = rx.search(goal or "")
    if m:
        return m.group(0), "regex"
    k = extract_key(goal, rx)
    return k, ("pr" if re.fullmatch(r"#\d+", k) else "none")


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


def classify(idle_s: float, quiet: int | None, stuck: int | None, last_tool: str | None, in_progress: bool,
             wait: tuple | None = None) -> str:
    """'active' | 'waiting' | 'quiet' | 'stuck' for a running agent idle ``idle_s`` seconds.
    A tool call still running that is a known long wait is 'waiting' for its declared duration
    (forever when unbounded); past that, only the overrun counts toward quiet/stuck.
    quiet/stuck None = that alarm never fires in this step. ``wait`` = (waiting, seconds) decided by the
    caller (file job sources) instead of the tool-call patterns."""
    waiting, secs = wait if wait is not None else long_wait(last_tool or "") if in_progress else (False, None)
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


def report_stage(stage: str, key: str = "", note: str = "", task_id: str | None = None, pr=None) -> dict:
    """Store an agent's own 'I'm at step X' report. Mapped to the calling delegation task when
    Hermes can tell us which subagent called; else (or also) by card key. ``pr`` (or a PR in the note) is the
    run's PR on its card; it carries over to later reports that don't name one."""
    stage = (stage or "").strip().lower()
    if not STAGE_RE.match(stage):
        raise core.WorkboardError("stage must be a step id like 'coding' or 'self_review'", 400)
    key = (key or "").strip()[:64]
    explicit = bool(key)
    note = re.sub(r"\s+", " ", note or "").strip()[:200]
    pr_n = None
    if pr not in (None, ""):
        pr_n = pr_number(pr)
        if not pr_n:
            raise core.WorkboardError("pr must be a PR number like 42 or #42, or a PR link", 400)
    noted = note_pr(note)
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
            rec_t = dict(rec, explicit=explicit, since=prev.get("since") if prev.get("stage") == stage else rec["ts"])
            rec_t["pr"], rec_t["note_pr"] = pr_n or prev.get("pr"), noted or prev.get("note_pr")
            d["by_task"][tid] = rec_t
        if key:
            prev = d["by_key"].get(key) or {}
            d["by_key"][key] = dict(rec, since=prev.get("since") if prev.get("stage") == stage else rec["ts"],
                                    pr=pr_n or prev.get("pr"), note_pr=noted or prev.get("note_pr"))
        _save_stages(d)
    fl, _ = flows()
    flow = match_flow(key, fl)
    known = [s["id"] for s in flow["stages"]]
    out = {"stage": stage, "key": key, "mapped_to": f"{tid}" if tid else f"key {key}", "flow": flow["id"]}
    if pr_n:
        out["pr"] = f"#{pr_n}"
    if stage not in known:
        out["warning"] = f"'{stage}' isn't a step of the '{flow['label']}' flow. Steps: {', '.join(known)}"
    return out


# ---------------------------------------------------------------- the board

def _fmt_min(m: float) -> int:
    return max(0, int(m // 60))


def _reported_key(rep: dict | None, rx: re.Pattern) -> str | None:
    """The card key an agent passed to agent_stage itself (0.3.0 reports: only when it looks like a key)."""
    k = str((rep or {}).get("key") or "")
    if k and ((rep or {}).get("explicit") or rx.fullmatch(k) or re.fullmatch(r"#\d+", k)):
        return k
    return None


def _agent(deleg: str, manifest: dict, task: dict, ctx: dict) -> dict | None:
    idx = task.get("index")
    if not isinstance(idx, int):
        raise ValueError("task without index")
    goal = re.sub(r"\s+", " ", str(task.get("goal") or "")).strip()
    log = ctx["root"] / deleg / f"task-{idx}.log"  # never trust the manifest's absolute path
    now: datetime = ctx["now"]
    info = parse_log(log) if log.is_file() else {"started": None, "mtime": None, "events": [], "final": None,
                                                  "pr": None, "last_role": None, "pr_repos": {},
                                                  "seen": [], "created": [], "reported": []}
    started = info["started"] or _local(manifest.get("started")) or info["mtime"] or now
    last = info["mtime"] or started
    status = str(task.get("status") or "running")
    if status == "running" and info["final"]:
        status = info["final"]
    idle_s = max(0.0, (now - last).total_seconds())
    interrupted = status == "interrupted"  # Hermes itself recorded the stop
    if status == "running":
        live = ctx.get("live")
        hit = None if live is None else is_live(deleg, idx, goal, live, len(manifest.get("tasks") or []) == 1)
        if is_interrupted(idle_s, last.timestamp(), hit, ctx):
            interrupted, status = True, "interrupted"
    finished = status != "running"
    if finished:
        done_at = last if interrupted else (_local(manifest.get("completed")) or last)
        if (now - done_at).total_seconds() > ctx["finished_h"] * 3600:
            return None
    else:
        done_at = None
        if idle_s > max(ctx["finished_h"], 1) * 3600:
            return None  # "running" with no sign of life for longer than the window: a lost run (e.g. restart)
    tid = f"{deleg}:{idx}"
    rep_t = ctx["stages"]["by_task"].get(tid)
    key, key_source = resolve_key(goal, ctx["key_rx"], ctx["hints"], ctx["known"], _reported_key(rep_t, ctx["key_rx"]))
    own = key_source in ("reported", "hint", "regex")  # a card key of its own: its PR must belong to that card
    if key_source == "pr" and tid in ctx.get("pr_link", {}):
        key, key_source = ctx["pr_link"][tid]  # (card key, 'pr-title' | 'pr-link')
    flow = match_flow(key, ctx["flows"])
    ids = [s["id"] for s in flow["stages"]]
    tools = [e for e in info["events"] if e["role"] == "tool"]
    last_tool = tools[-1]["text"] if tools else None
    in_progress = info["last_role"] == "tool"
    rep = rep_t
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
    if interrupted:
        if not stage:  # keep the step it died in, so you can see where it stopped
            stage, since = flow["start"], started
    elif finished:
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
    if interrupted:
        state = "interrupted"  # gray: never quiet/stuck, never "needs a look"
    else:
        state = "finished" if finished else classify(idle_s, step["quiet_after"], step["stuck_after"], last_tool, in_progress)
    if own:
        k_rep = ctx["stages"]["by_key"].get(key)
        if k_rep and k_rep.get("ts", 0) < started.timestamp() - 60:
            k_rep = None
        mine = [(p, kind) for k, p, kind in reversed(info["reported"]) if not k or k == key]  # newest first
        t_pr, t_note = _rec_prs(rep_t)
        k_pr, k_note = _rec_prs(k_rep)
        cands = {"reported": t_pr or k_pr or next((p for p, kind in mine if kind == "pr"), None),
                 "noted": t_note or k_note or next((p for p, kind in mine if kind == "note"), None),
                 "created": info["created"],
                 "seen": _nums(GOAL_PR_RE.findall(goal) + info["seen"])}
        pr, pr_source = choose_pr(key, cands, {}, ctx["key_rx"])  # titles join once the lookups are in
    else:  # '#<PR>' helper runs and unkeyed runs: the PR in their goal or transcript, as before
        cands = None
        pr = info["pr"] or (re.search(r"PR\s*#(\d+)", goal) or [None, None])[1]
        pr_source = "transcript" if pr else None
    return {
        "id": tid, "delegation_id": deleg, "index": idx, "key": key, "key_source": key_source,
        "keyed": key_source != "none", "title": short_title(goal, key), "goal": goal[:500],
        "status": status, "finished": finished, "interrupted": interrupted, "flow": flow["id"], "flow_label": flow["label"],
        "stage": stage, "stage_label": flow["stages"][cur]["label"], "stage_source": source,
        "note": ((rep or {}).get("note") or "") if source == "reported" else "",
        "started": started.isoformat(timespec="seconds"), "last_activity": last.isoformat(timespec="seconds"),
        "finished_at": done_at.isoformat(timespec="seconds") if done_at else None,
        "running_min": _fmt_min((end - started).total_seconds()), "stage_min": _fmt_min((end - since).total_seconds()),
        "idle_min": _fmt_min(idle_s), "state": state, "stale": state == "stuck", "quiet": state == "quiet",
        "waiting": state == "waiting", "quiet_after": step["quiet_after"], "stuck_after": step["stuck_after"],
        "ci": bool(not finished and last_tool and CI_RE.search(last_tool)),
        "pr": f"#{pr}" if pr else None, "pr_source": pr_source, "last_action": last_tool,
        "actions": [{"at": e["at"].isoformat(timespec="seconds"), "text": e["text"][:240]} for e in reversed(tools[-RECENT_ACTIONS:])],
        "timeline": [{"id": s["id"], "label": s["label"], "state": "done" if i < cur else "current" if i == cur else "todo"}
                     for i, s in enumerate(flow["stages"])],
        "failed": finished and not interrupted and status not in ("completed",),
        "earlier_runs": [], "pr_url": None, "job": None, "superseded": False, "superseded_by": None,
        "_repos": info["pr_repos"], "_pr_cands": cands,
    }


def known_keys(entries: list, stages: dict, rx: re.Pattern) -> dict[str, set]:
    """Card number -> the keys seen with it (key regex in goals + keys agents reported), for prefix inference."""
    out: dict[str, set] = {}
    for deleg, _manifest, task in entries:
        found = [m.group(0) for m in rx.finditer(str(task.get("goal") or ""))]
        k = _reported_key(stages["by_task"].get(f"{deleg}:{task.get('index')}"), rx)
        found += [k] if k else []
        for key in found:
            m = KEYISH.match(key)
            if m:
                out.setdefault(str(int(m[2])), set()).add(key)
    return out


def _supersede(a: dict, why: str) -> None:
    """Gray an interrupted run that no longer matters (its card's PR is open or merged): flow's last step."""
    a["state"], a["superseded"], a["superseded_by"] = "superseded", True, why
    tl = a["timeline"]
    a["stage"], a["stage_label"] = tl[-1]["id"], tl[-1]["label"]
    a["timeline"] = [dict(t, state="done" if i < len(tl) - 1 else "current") for i, t in enumerate(tl)]


def group_runs(runs: list[dict], card_pr=None) -> list[dict]:
    """One entry per card key: the newest (by start) run that is still running, else the newest run. The
    rest become its ``earlier_runs`` (newest first; an interrupted one there is 'superseded': a newer run
    exists). A newest run that is interrupted stays on its card so real stopped work stands out, unless
    ``card_pr(key, runs)`` names an open or merged PR for the card: then it is superseded (gray, last step).
    Runs without a card key stay apart."""
    groups: dict[str, list[dict]] = {}
    out = []
    for a in runs:
        if a["keyed"]:
            groups.setdefault(a["key"], []).append(a)
        else:
            out.append(a)
    for key, runs_k in groups.items():
        runs_k.sort(key=lambda a: a["started"], reverse=True)
        main = next((a for a in runs_k if not a["finished"]), runs_k[0])
        if main["interrupted"] and card_pr is not None:
            why = card_pr(key, runs_k)
            if why:
                _supersede(main, why)
        main["earlier_runs"] = [{"id": a["id"], "started": a["started"], "status": a["status"],
                                 "state": "superseded" if a["interrupted"] else a["state"],
                                 "stage": a["stage"], "stage_label": a["stage_label"], "finished_at": a["finished_at"],
                                 "last_activity": a["last_activity"], "running_min": a["running_min"],
                                 "job": (a.get("job") or {}).get("kind_label")}
                                for a in runs_k if a is not main][:MAX_EARLIER_RUNS]
        out.append(main)
    return out


def _job_run(src: dict, j: dict, key: str, key_source: str, pr_url: str | None, ctx: dict) -> dict | None:
    """A file-source job as a card, same shape as a transcript run. Running jobs sit in the source's
    ``stage``; finished ones in the flow's last step; interrupted ones stay in the source's step, gray."""
    now: datetime = ctx["now"]
    flow = match_flow(key, ctx["flows"])
    ids = [s["id"] for s in flow["stages"]]
    status = j["state"]
    finished = status != "running"
    interrupted = status == "interrupted"
    started, last = j["started"], j["mtime"]
    idle_s = max(0.0, (now - last).total_seconds())
    done_at = last if finished else None
    if finished and (now - last).total_seconds() > ctx["finished_h"] * 3600:
        return None
    want = src["stage"] or flow["start"]
    if want not in ids and flow["id"] != FALLBACK_FLOW["id"]:  # unkeyed jobs land in Other agents: no error
        ctx["source_errors"].append(f"job source '{src['id']}': step '{want}' isn't in the '{flow['label']}' flow; "
                                    f"jobs there use '{flow['start']}'")
    if want not in ids:
        want = flow["start"]
    stage = ids[-1] if finished and not interrupted else want
    cur = ids.index(stage)
    stp = flow["stages"][cur]
    text = j["last"] or ""
    wait = (False, None)
    if src["long_wait_regex"] is not None and src["long_wait_regex"].search(text):
        wait = (True, src["long_wait_minutes"] * 60 if src["long_wait_minutes"] else None)
    if interrupted:
        state = "interrupted"
    elif finished:
        state = "finished"
    else:
        state = classify(idle_s, stp["quiet_after"], stp["stuck_after"], text, True, wait=wait)
    end = done_at or now
    pr = j["pr"]
    return {
        "id": f"job:{src['id']}:{j['log']}"[:200], "delegation_id": "", "index": -1, "key": key, "key_source": key_source,
        "keyed": key_source != "none", "title": f"PR #{pr} · {j['kind_label']}",
        "goal": f"{src['label']}: {j['kind_label']} job on PR #{pr} ({j['log']})"[:500],
        "status": status, "finished": finished, "interrupted": interrupted, "flow": flow["id"], "flow_label": flow["label"],
        "stage": stage, "stage_label": stp["label"], "stage_source": "source", "note": "",
        "started": started.isoformat(timespec="seconds"), "last_activity": last.isoformat(timespec="seconds"),
        "finished_at": done_at.isoformat(timespec="seconds") if done_at else None,
        "running_min": _fmt_min((end - started).total_seconds()), "stage_min": _fmt_min((end - started).total_seconds()),
        "idle_min": _fmt_min(idle_s), "state": state, "stale": state == "stuck", "quiet": state == "quiet",
        "waiting": state == "waiting", "quiet_after": stp["quiet_after"], "stuck_after": stp["stuck_after"],
        "ci": False, "pr": f"#{pr}", "pr_url": pr_url, "last_action": text or None,
        "actions": [{"at": s["at"].isoformat(timespec="seconds"), "text": s["text"]} for s in reversed(j["steps"][-RECENT_ACTIONS:])],
        "timeline": [{"id": s["id"], "label": s["label"], "state": "done" if i < cur else "current" if i == cur else "todo"}
                     for i, s in enumerate(flow["stages"])],
        "failed": status == "failed", "earlier_runs": [], "superseded": False, "superseded_by": None,
        "job": {"source": src["id"], "source_label": src["label"], "kind": j["kind"], "kind_label": j["kind_label"],
                "log": j["log"], "status_text": j["status_text"]},
        "_repos": {}, "_repo": src["repo"], "_pr_cands": None, "pr_source": "job",
    }


def agents(now: datetime | None = None) -> dict:
    """Every running agent + agents finished within the window, one per card key, grouped by flow.
    Never raises for bad files."""
    fl, flow_errors = flows()
    root = live_root()
    g_quiet, g_stuck = global_thresholds()
    in_proc = _in_process()
    ctx = {"root": root, "now": now or datetime.now(), "flows": fl, "key_rx": key_regex(), "stages": load_stages(),
           "finished_h": finished_hours(), "dead_h": dead_hours(), "hints": key_hints(flow_errors),
           "live": live_subagents() if in_proc else None, "proc_start": process_start_time() if in_proc else None,
           "source_errors": []}
    srcs = sources.job_sources(ctx["source_errors"])
    qsrcs = sources.queue_sources(ctx["source_errors"])
    queues = [(q, sources.read_queue(q["path"])) for q in qsrcs]
    entries, errors = [], []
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
            entries += [(d.name, manifest, t) for t in manifest["tasks"] if isinstance(t, dict)]
        except Exception as e:
            errors.append({"delegation_id": d.name, "error": f"{type(e).__name__}: {e}"})
    ctx["known"] = known_keys(entries, ctx["stages"], ctx["key_rx"])
    runs, again = [], {}
    for deleg, manifest, task in entries:
        try:
            a = _agent(deleg, manifest, task, ctx)
        except Exception as e:  # one bad task never hides the others
            errors.append({"delegation_id": deleg, "error": f"task {task.get('index')}: {type(e).__name__}: {e}"})
            continue
        if a:
            runs.append(a)
            again[a["id"]] = (deleg, manifest, task)
    # File job sources: read every folder now (cheap, local); cards are built once their keys are known.
    if srcs:
        ctx["held_locks"] = sources.held_locks()
        ctx["cmdlines"] = sources._cmdlines() if any(s["process_pattern"] for s in srcs) else None
    collected = []
    for s in srcs:
        try:
            got = sources.collect_jobs(s, ctx)
        except Exception as e:  # one broken source never hides the others
            got = {"jobs": [], "running_prs": [], "error": f"{type(e).__name__}: {e}"}
        if got["error"]:
            ctx["source_errors"].append(f"job source '{s['id']}': {got['error']}")
        collected.append((s, got))
    # Which repo each PR number lives in.
    seen_repos: dict[str, set] = {}
    for a in runs:
        for n, r in a["_repos"].items():
            seen_repos.setdefault(n, set()).add(r)
    fallback_repo = sources.pr_repo_setting()

    def repo_of(num: str, a: dict | None = None, src_repo: str | None = None) -> str | None:
        own = (a or {}).get("_repos", {}).get(num)
        known = seen_repos.get(num) or set()
        return own or src_repo or (next(iter(known)) if len(known) == 1 else None) or fallback_repo

    # PR lookups (cached, background), most important first: running jobs, '#<PR>' runs, runs on cards whose
    # newest run may be dead, then finished jobs.
    dead_keys = {a["key"] for a in runs if a["interrupted"]}
    refs: list[tuple[str, str]] = []
    for s, got in collected:
        refs += [(repo_of(j["pr"], None, s["repo"]), j["pr"]) for j in got["jobs"] if j["state"] == "running"]
    refs += [(repo_of(a["pr"][1:], a), a["pr"][1:]) for a in runs if a["pr"] and a["key_source"] == "pr"]
    # Keyed runs' own PRs (reported, opened), then the PRs mentioned by runs with neither (a title naming the
    # card makes one theirs); running runs and cards whose newest run may be dead first.
    keyed = sorted((a for a in runs if a["_pr_cands"]), key=lambda a: a["finished"] and a["key"] not in dead_keys)
    refs += [(repo_of(n, a), n) for a in keyed for n in own_prs(a["_pr_cands"])]
    refs += [(repo_of(n, a), n) for a in keyed if not own_prs(a["_pr_cands"]) for n in mentioned_prs(a["_pr_cands"])]
    for s, got in collected:
        refs += [(repo_of(j["pr"], None, s["repo"]), j["pr"]) for j in got["jobs"]]
    for q, qd in queues:  # queue items waiting on PRs (only when the source grays them)
        if q["gray_while_pr_open"]:
            refs += [(repo_of(w["n"], None, q["repo"]), w["n"]) for it in qd["items"] for w in it["waiting_on"] if w["kind"] == "pr"]
    refs = [r for r in refs if r[0]]
    pr_info = sources.lookup_prs(refs) if refs else {}

    def info_for(num: str, repo: str | None) -> dict | None:
        rec = pr_info.get(f"{repo}#{num}") if repo else None
        return rec if rec and rec.get("state") else None

    def title_key(rec: dict | None) -> str | None:
        m = ctx["key_rx"].search((rec or {}).get("title") or "")
        return m.group(0) if m else None

    # A keyed run's PR, now with the titles the lookups know (choose_pr); then the keyed runs per PR, for
    # '#<PR>' runs and jobs. A PR only mentioned in a run's brief neither links nor supersedes anything.
    by_pr: dict[str, set] = {}
    for a in runs:
        c = a["_pr_cands"]
        if c:
            titles = {}
            for n in dict.fromkeys(own_prs(c) + (c["seen"] or [])):
                rec = info_for(n, repo_of(n, a))
                if rec:
                    titles[n] = rec.get("title") or ""
            num, a["pr_source"] = choose_pr(a["key"], c, titles, ctx["key_rx"])
            a["pr"] = f"#{num}" if num else None
        if a["pr"] and a["key_source"] in ("reported", "hint", "regex"):
            by_pr.setdefault(a["pr"], set()).add(a["key"])

    def link(pr: str, rec: dict | None) -> tuple[str, str] | None:
        """The card a '#<PR>' run or job belongs to: the key in the PR's title, else the one keyed run on that PR."""
        tk = title_key(rec)
        if tk:
            return tk, "pr-title"
        if len(by_pr.get(pr) or ()) == 1:
            return next(iter(by_pr[pr])), "pr-link"
        return None

    ctx["pr_link"] = {}
    for a in runs:
        if a["key_source"] == "pr":
            hit = link(a["key"], info_for(a["key"][1:], repo_of(a["key"][1:], a)))
            if hit:
                ctx["pr_link"][a["id"]] = hit
    for i, a in enumerate(runs):
        if a["id"] in ctx["pr_link"]:
            runs[i] = _agent(*again[a["id"]], ctx) or a
    for a in runs:
        if a["pr"]:
            r = repo_of(a["pr"][1:], a)
            rec = info_for(a["pr"][1:], r)
            a["pr_url"] = (rec or {}).get("url") or (f"https://github.com/{r}/pull/{a['pr'][1:]}" if r else None)
    jobs, src_status = [], []
    for s, got in collected:
        n_run = 0
        for j in got["jobs"]:
            r = repo_of(j["pr"], None, s["repo"])
            rec = info_for(j["pr"], r)
            key, ks = link(f"#{j['pr']}", rec) or (f"#{j['pr']}", "pr")
            url = (rec or {}).get("url") or (f"https://github.com/{r}/pull/{j['pr']}" if r else None)
            try:
                jr = _job_run(s, j, key, ks, url, ctx)
            except Exception as e:  # noqa: BLE001
                ctx["source_errors"].append(f"job source '{s['id']}': {j.get('log')}: {type(e).__name__}")
                continue
            if jr:
                jobs.append(jr)
                n_run += not jr["finished"]
        src_status.append({**sources.public_source(s), "running": n_run, "jobs": len(got["jobs"]), "error": got["error"]})
    all_runs = runs + jobs

    def card_pr(key: str, runs_k: list[dict]) -> str | None:
        """'PR #N open|merged' when the card has an open or merged PR (closed-unmerged doesn't count)."""
        for a in runs_k:
            if not a["pr"]:
                continue
            num = a["pr"][1:]
            rec = info_for(num, repo_of(num, a, a.get("_repo")))
            if not rec or rec["state"] not in ("OPEN", "MERGED"):
                continue
            tk = title_key(rec)
            if tk == key or key == a["pr"] or (tk is None and (by_pr.get(a["pr"]) or {key}) <= {key}):
                return f"PR {a['pr']} {rec['state'].lower()}"
        return None

    out = group_runs(all_runs, card_pr)
    # Queue items: hidden once any agent/job that isn't interrupted (running or finished in the window) has the key.
    busy = {a["key"] for a in all_runs if a["keyed"] and not a["interrupted"]}
    flow_by_id = {f["id"]: f for f in fl}
    queue, q_status = [], []
    for q, qd in queues:
        err = qd["error"]
        f = flow_by_id.get(q["flow"])
        if not err and not f:
            err = f"flow '{q['flow']}' not found"
        elif not err and q["stage"] not in [s["id"] for s in f["stages"]]:
            err = f"step '{q['stage']}' isn't in the '{f['label']}' flow"
        shown = 0
        if not err:
            for i, it in enumerate(qd["items"]):
                if it["key"] in busy:
                    continue
                waits = []
                for w in it["waiting_on"]:
                    if w["kind"] == "pr":
                        r = repo_of(w["n"], None, q["repo"])
                        rec = info_for(w["n"], r)  # cached state, if any lookup fetched it
                        waits.append({"kind": "pr", "label": w["label"], "url": sources.fill_url(q["pr_url"], "n", w["n"]),
                                      "state": (rec or {}).get("state")})
                    else:
                        waits.append({"kind": "key", "label": w["label"], "url": sources.fill_url(q["key_url"], "key", w["label"])})
                gray = q["gray_while_pr_open"] and any(w["kind"] == "pr" and w.get("state") == "OPEN" for w in waits)
                queue.append({"source": q["id"], "flow": q["flow"], "stage": q["stage"], "order": i, "key": it["key"],
                              "key_url": sources.fill_url(q["key_url"], "key", it["key"]), "title": it["title"],
                              "epic": it["epic"], "points": it["points"], "waiting_on": waits, "ready": not waits,
                              "gray": gray})
                shown += 1
        q_status.append({"id": q["id"], "label": q["label"], "flow": q["flow"], "stage": q["stage"], "path": q["path"],
                         "items": len(qd["items"]), "shown": shown, "skipped": qd["skipped"], "updated": qd["updated"],
                         "error": err})
    out = [{k: v for k, v in a.items() if not k.startswith("_")} for a in out]
    out.sort(key=lambda a: (a["finished"], a["started"]))
    return {
        "enabled": agents_enabled(), "badges": badges_enabled(), "poll_seconds": poll_seconds(),
        "quiet_minutes": g_quiet, "stuck_minutes": g_stuck,
        "stale_minutes": g_stuck or 0,  # 0.2.0 panels read this
        "finished_hours": ctx["finished_h"], "dead_hours": ctx["dead_h"],
        "liveness": "registry" if ctx["live"] is not None else "start-time" if in_proc else "dead-hours",
        "flows": [public_flow(f) for f in fl], "flow_errors": flow_errors,
        "job_sources": src_status, "source_errors": list(dict.fromkeys(ctx["source_errors"]))[:20],
        "pr_lookup": sources.pr_lookup_mode(),
        "queue": queue, "queued": len(queue), "queue_sources": q_status,
        "agents": out,
        # Every run that is really running (an older run hidden behind a newer one still counts, and so do
        # file-source jobs); interrupted never.
        "running": sum(1 for a in all_runs if not a["finished"]),
        "jobs_running": sum(1 for a in jobs if not a["finished"]),
        # Only red (stuck) and failed agents need a look; quiet (yellow) ones are counted apart, interrupted never.
        "need_look": sum(1 for a in out if a["stale"] or a["failed"]),
        "quiet_count": sum(1 for a in out if a["quiet"]),
        "interrupted_count": sum(1 for a in out if a["interrupted"] and not a["superseded"]),
        "errors": errors[:20], "fetched_at": core._iso_now(),
    }
