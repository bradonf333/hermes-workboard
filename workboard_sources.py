"""Workboard sources beyond Hermes's own transcripts. Stdlib only, read-only.

1. **PR lookups** (setting ``pr_lookup``: ``off`` | ``gh``, default off): ``gh pr view <n> --repo <owner/repo>
   --json state,title,url`` with a short timeout, cached in the plugin's data dir (atomic + locked), run in a
   background thread so the board never waits on GitHub. A failure is just "unknown".
2. **File job sources** (setting ``job_sources``, default empty = off): external jobs that leave files in a
   folder (a lock while running, a one-line status, a log per job) shown as cards on the Agents board. See
   ``clean_source`` for the fields and the README for an example.
3. **Queue sources** (setting ``queue_sources``, default empty = off): a JSON file of work waiting to start,
   shown in order as cards in one flow step. See ``clean_queue``.

Nothing here writes outside the plugin's data dir, sends anything anywhere except ``gh``, or touches a job.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

try:
    from . import workboard_core as core
except ImportError:  # loaded standalone (tests, the panel backend)
    import workboard_core as core

# ---------------------------------------------------------------- PR lookups

PR_TTL_S = 300  # open PRs (and anything else): re-check after 5 minutes
PR_FINAL_TTL_S = 3600  # merged / closed rarely change again
PR_FAIL_TTL_S = 60  # failed lookups: retry after a minute
GH_TIMEOUT_S = 6
MAX_LOOKUPS = 12  # per refresh; the rest wait for the next one
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PR_URL_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)(?!\d)(?!\s*…)")
GH_REPO_RE = re.compile(r"\bgh\b[^|;&]*?\s(?:--repo|-R)[=\s]+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?=[\s)\"']|$)")
GH_PR_NUM_RE = re.compile(r"\bgh pr \w+\s+#?(\d+)(?!\d)(?!\s*…)")
BACKGROUND = True  # tests switch this off to look up inline
_RUN = subprocess.run  # tests replace this with a fake
_inflight: set = set()
_inflight_lock = threading.Lock()


def pr_lookup_mode() -> str:
    v = core._setting("pr_lookup", "off")
    if isinstance(v, bool):
        return "gh" if v else "off"
    v = str(v).strip().lower()
    return "gh" if v in ("gh", "on", "true", "yes", "1") else "off"


def pr_repo_setting() -> str | None:
    v = str(core._setting("pr_repo", "") or "").strip()
    return v if REPO_RE.match(v) else None


def repos_in(text: str) -> dict[str, str]:
    """PR number -> owner/repo seen in one transcript line (a PR URL, or ``gh pr <cmd> N --repo o/r``)."""
    out = {}
    for m in PR_URL_RE.finditer(text or ""):
        out[m[2]] = m[1]
    rm = GH_REPO_RE.search(text or "")
    nm = GH_PR_NUM_RE.search(text or "")
    if rm and nm:
        out.setdefault(nm[1], rm[1])
    return out


def _cache_path() -> Path:
    return core.data_dir() / "prs.json"


def load_pr_cache() -> dict:
    try:
        d = json.loads(_cache_path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_pr_cache(d: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=core.data_dir(), prefix=".tmp.", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(d, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, _cache_path())


def _ref(repo: str, num) -> str:
    return f"{repo}#{int(num)}"


def _fresh(rec: dict | None, now: float) -> bool:
    if not isinstance(rec, dict):
        return False
    ttl = PR_FAIL_TTL_S if rec.get("error") else PR_FINAL_TTL_S if rec.get("state") in ("MERGED", "CLOSED") else PR_TTL_S
    return now - float(rec.get("ts") or 0) < ttl


def gh_pr_view(repo: str, num) -> dict:
    """One ``gh pr view``. Returns {state, title, url} or {error}. Never includes gh's stderr (it can echo
    environment details), never raises."""
    if not REPO_RE.match(repo or "") or not str(num).isdigit():
        return {"error": "bad PR reference"}
    try:
        r = _RUN(["gh", "pr", "view", str(int(num)), "--repo", repo, "--json", "state,title,url"],
                 capture_output=True, text=True, timeout=GH_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return {"error": "gh is not installed"}
    except subprocess.TimeoutExpired:
        return {"error": f"gh timed out after {GH_TIMEOUT_S}s"}
    except Exception as e:  # noqa: BLE001
        return {"error": f"gh failed ({type(e).__name__})"}
    if r.returncode != 0:
        return {"error": f"gh exited {r.returncode}"}
    try:
        d = json.loads(r.stdout or "")
        state = str(d.get("state") or "").upper()
        if state not in ("OPEN", "CLOSED", "MERGED"):
            raise ValueError(state)
        url = str(d.get("url") or "")
        return {"state": state, "title": str(d.get("title") or "")[:300],
                "url": url if url.startswith("https://") else ""}
    except (ValueError, AttributeError):
        return {"error": "gh returned something unexpected"}


def _fetch_and_store(refs: list[tuple[str, str]]) -> None:
    got = {}
    for repo, num in refs:
        got[_ref(repo, num)] = {**gh_pr_view(repo, num), "ts": time.time()}
    try:
        with core._file_lock():
            d = load_pr_cache()
            d.update(got)
            cutoff = time.time() - 7 * 86400
            d = {k: v for k, v in d.items() if isinstance(v, dict) and float(v.get("ts") or 0) > cutoff}
            _save_pr_cache(d)
    finally:
        with _inflight_lock:
            for repo, num in refs:
                _inflight.discard(_ref(repo, num))


def lookup_prs(refs, now: float | None = None) -> dict[str, dict]:
    """Cached PR info for ``refs`` ((owner/repo, number) pairs, most important first: only MAX_LOOKUPS are
    fetched per call): ``{"o/r#N": {state, title, url} | {error}}``.
    Missing or expired entries are fetched in a background thread (inline when BACKGROUND is off), so this
    returns at once with whatever the cache had; the next refresh sees the rest."""
    if pr_lookup_mode() != "gh":
        return {}
    now = time.time() if now is None else now
    cache = load_pr_cache()
    out, todo = {}, []
    for repo, num in dict.fromkeys((r, str(n)) for r, n in refs):
        k = _ref(repo, num)
        rec = cache.get(k)
        if isinstance(rec, dict) and (rec.get("state") or rec.get("error")):
            out[k] = rec
        if not _fresh(rec, now):
            todo.append((repo, str(num)))
    with _inflight_lock:
        todo = [r for r in todo if _ref(*r) not in _inflight][:MAX_LOOKUPS]
        _inflight.update(_ref(*r) for r in todo)
    if todo:
        if BACKGROUND:
            threading.Thread(target=_fetch_and_store, args=(todo,), daemon=True, name="workboard-pr-lookup").start()
        else:
            _fetch_and_store(todo)
            cache = load_pr_cache()
            out.update({_ref(*r): cache[_ref(*r)] for r in todo if _ref(*r) in cache})
    return out


# ---------------------------------------------------------------- file job sources

SOURCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,39}$")
DEFAULT_STEP_REGEX = r"^\[(?P<time>\d\d:\d\d:\d\d)\]\s*(?P<text>.*)$"
DEFAULT_DONE_WORDS = ["done", "stopped"]
MAX_LOGS = 400  # per source, newest first
TAIL_BYTES = 64 * 1024
RECENT_STEPS = 12


def _raw_list(key: str):
    raw = core._setting(key, None)
    if isinstance(raw, str):
        txt = raw.strip()
        if not txt:
            return None
        try:
            return json.loads(txt)
        except ValueError:
            try:
                import yaml

                return yaml.safe_load(txt)
            except Exception:
                raise ValueError(f"Setting '{key}' is neither valid JSON nor YAML")
    return raw or None


def _words(v, default) -> list[str]:
    if v is None:
        return list(default)
    v = [v] if isinstance(v, str) else v
    return [str(w).strip().lower() for w in v if str(w).strip()] if isinstance(v, list) else list(default)


def clean_source(s, i: int, errors: list) -> dict | None:
    """Validate one job source. Fields (only id, dir, log_glob, log_regex are required):
    id, label, dir (~ expanded), log_glob, log_regex (named groups: pr required; kind, head, id optional),
    lock_glob, status_glob, pr_from (status | lock | log), lock_check (held | exists), kind_labels,
    stage, done_words, fail_words, result_file (template: {base} {log} + the log_regex groups), process_pattern
    (regex, {pr} = the PR number), step_regex (groups time + text), skip_regex, long_wait_regex,
    long_wait_minutes, repo (owner/repo)."""
    where = f"job source #{i + 1}"
    if not isinstance(s, dict):
        errors.append(f"{where}: not an object")
        return None
    sid = str(s.get("id") or "").strip()
    if not SOURCE_ID_RE.match(sid):
        errors.append(f"{where}: id must be lowercase letters, digits, _ or -")
        return None
    where = f"job source '{sid}'"
    out: dict = {"id": sid, "label": str(s.get("label") or sid)[:40]}
    d = str(s.get("dir") or "").strip()
    if not d:
        errors.append(f"{where}: needs a dir")
        return None
    out["dir"] = os.path.expanduser(os.path.expandvars(d))
    for k in ("log_glob", "lock_glob", "status_glob"):
        v = s.get(k)
        if v is not None and (not isinstance(v, str) or "/" in v or not v.strip()):
            errors.append(f"{where}: {k} must be a file pattern like '*.log' (no folders)")
            return None
        out[k] = v.strip() if isinstance(v, str) else None
    if not out["log_glob"]:
        errors.append(f"{where}: needs a log_glob")
        return None
    rx: dict = {}
    for k, default, need in (("log_regex", None, ("pr",)), ("step_regex", DEFAULT_STEP_REGEX, ("text",)),
                             ("skip_regex", None, ()), ("long_wait_regex", None, ()), ("process_pattern", None, ())):
        raw = s.get(k, default)
        if raw in (None, ""):
            rx[k] = None
            continue
        try:
            probe = str(raw).replace("{pr}", "1") if k == "process_pattern" else str(raw)
            c = re.compile(probe)
        except re.error as e:
            errors.append(f"{where}: bad {k} {raw!r} ({e})")
            return None
        missing = [g for g in need if g not in c.groupindex]
        if missing:
            errors.append(f"{where}: {k} needs the named group(s) {', '.join('(?P<%s>...)' % g for g in missing)}")
            return None
        rx[k] = str(raw) if k == "process_pattern" else c
    if rx["log_regex"] is None:
        errors.append(f"{where}: needs a log_regex with a (?P<pr>...) group")
        return None
    out.update(rx)
    pf = str(s.get("pr_from") or "status").strip().lower()
    out["pr_from"] = pf if pf in ("status", "lock", "log") else "status"
    lc = str(s.get("lock_check") or "held").strip().lower()
    out["lock_check"] = lc if lc in ("held", "exists") else "held"
    kl = s.get("kind_labels") or {}
    out["kind_labels"] = {str(k): str(v)[:30] for k, v in kl.items()} if isinstance(kl, dict) else {}
    st = str(s.get("stage") or "").strip()
    out["stage"] = st if SOURCE_ID_RE.match(st) else None
    out["done_words"] = _words(s.get("done_words"), DEFAULT_DONE_WORDS)
    out["fail_words"] = _words(s.get("fail_words"), [])
    rf = s.get("result_file")
    out["result_file"] = str(rf).strip() if isinstance(rf, str) and rf.strip() and "/" not in rf else None
    try:
        lw = s.get("long_wait_minutes")
        out["long_wait_minutes"] = max(1, int(lw)) if lw not in (None, "", 0) else None
    except (TypeError, ValueError):
        errors.append(f"{where}: long_wait_minutes must be a number")
        out["long_wait_minutes"] = None
    repo = str(s.get("repo") or "").strip()
    out["repo"] = repo if REPO_RE.match(repo) else None
    return out


def job_sources(errors: list | None = None) -> list[dict]:
    errors = [] if errors is None else errors
    try:
        raw = _raw_list("job_sources")
    except ValueError as e:
        errors.append(str(e))
        return []
    if raw is None:
        return []
    if not isinstance(raw, list):
        errors.append("Setting 'job_sources' must be a list of sources")
        return []
    out, seen = [], set()
    for i, s in enumerate(raw):
        c = clean_source(s, i, errors)
        if c and c["id"] in seen:
            errors.append(f"job source '{c['id']}': duplicate id")
            continue
        if c:
            seen.add(c["id"])
            out.append(c)
    return out


def public_source(s: dict) -> dict:
    """What the Flows panel shows about a source (patterns, never file contents)."""
    return {"id": s["id"], "label": s["label"], "dir": s["dir"], "stage": s["stage"],
            "log_glob": s["log_glob"], "lock_glob": s["lock_glob"], "status_glob": s["status_glob"],
            "lock_check": s["lock_check"], "process_pattern": s["process_pattern"]}


# -- liveness signals

def held_locks() -> set | None:
    """(major, minor, inode) of every file someone holds a lock on, from /proc/locks; None when unreadable
    (not Linux). Reading it never takes or disturbs a lock."""
    try:
        txt = Path("/proc/locks").read_text()
    except OSError:
        return None
    out = set()
    for m in re.finditer(r"\s([0-9a-fA-F]+):([0-9a-fA-F]+):(\d+)\s", txt):
        out.add((int(m[1], 16), int(m[2], 16), int(m[3])))
    return out


def _cmdlines() -> list[str] | None:
    """Every process's command line (Linux /proc); None when unavailable."""
    base = Path("/proc")
    if not base.is_dir():
        return None
    out = []
    try:
        pids = [p for p in base.iterdir() if p.name.isdigit()]
    except OSError:
        return None
    for p in pids:
        try:
            out.append((p / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace").strip())
        except OSError:
            continue
    return out


def process_running(pattern: str, pr: str, cmdlines: list[str] | None) -> bool:
    """Is a process whose command line matches ``pattern`` (``{pr}`` = this PR number as a separate word, so
    577 never matches inside a hash like ``f577a`` or a timestamp) running? False when processes can't be listed."""
    if not pattern or cmdlines is None:
        return False
    try:
        rx = re.compile(pattern.replace("{pr}", rf"(?<![\w.]){re.escape(str(pr))}(?![\w.])"))
    except re.error:
        return False
    return any(rx.search(c) for c in cmdlines if c)


def _is_held(path: Path, held: set | None, mode: str) -> bool:
    if mode == "exists" or held is None:
        return path.exists()
    try:
        st = path.stat()
    except OSError:
        return False
    return (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino) in held


def _num(text: str) -> str | None:
    m = re.search(r"(?<!\d)(\d{1,9})(?!\d)", text or "")
    return str(int(m[1])) if m else None


def _status_pr(text: str) -> str | None:
    m = re.search(r"#(\d{1,9})(?!\d)", text or "")
    return str(int(m[1])) if m else None


def anchor_times(hms: list[str], mtime: datetime) -> list[datetime]:
    """Turn HH:MM:SS stamps (in log order) into datetimes: the last is anchored to the file's mtime and
    earlier ones walk back over midnight."""
    out, nxt = [], None
    day = mtime.date()
    for s in reversed(hms):
        h, m, sec = (int(x) for x in s.split(":"))
        t = datetime.combine(day, datetime.min.time()).replace(hour=h, minute=m, second=sec)
        if t > mtime + timedelta(minutes=1):
            t -= timedelta(days=1)
        while nxt is not None and t > nxt + timedelta(minutes=1):
            t -= timedelta(days=1)
        day, nxt = t.date(), t
        out.append(t)
    out.reverse()
    return out


def _read_log(path: Path) -> tuple[str, str]:
    with open(path, "rb") as fh:
        head = fh.read(4096).decode("utf-8", "replace")
        size = fh.seek(0, 2)
        fh.seek(max(0, size - TAIL_BYTES))
        tail = fh.read().decode("utf-8", "replace")
    if size > TAIL_BYTES:
        tail = tail.split("\n", 1)[1] if "\n" in tail else ""
    return head, tail


def parse_job_log(path: Path, src: dict) -> dict:
    """Start time (first step line), step lines (time + text, skip_regex dropped) and the last step."""
    head, tail = _read_log(path)
    mtime = datetime.fromtimestamp(path.stat().st_mtime)
    srx, skip = src["step_regex"], src["skip_regex"]
    first = None
    for ln in head.splitlines():
        m = srx.match(ln)
        if m and m.groupdict().get("time"):
            first = m["time"]
            break
    rows = []
    for ln in tail.splitlines():
        m = srx.match(ln)
        if not m:
            continue
        text = re.sub(r"\s+", " ", m["text"] or "").strip()
        if not text or (skip and skip.search(text)):
            continue
        rows.append((m.groupdict().get("time"), text[:240]))
    stamps = [t for t, _ in rows if t]
    times = anchor_times(stamps, mtime) if stamps else []
    it = iter(times)
    steps = [{"at": next(it) if t else mtime, "text": x} for t, x in rows]
    started = anchor_times([first] + stamps, mtime)[0] if first else None
    try:
        ctime = datetime.fromtimestamp(path.stat().st_ctime)
    except OSError:
        ctime = mtime
    if started is None:
        started = min(mtime, ctime)
    last_line = steps[-1]["text"] if steps else next((ln.strip()[:240] for ln in reversed(tail.splitlines()) if ln.strip()), "")
    return {"started": started, "mtime": mtime, "steps": steps, "last": last_line}


def _template(tpl: str, groups: dict, log_name: str, log_glob: str = "") -> str | None:
    """Fill a result_file template: {log} = the log's file name, {base} = that name without the log_glob's
    fixed ending (``*.job.log`` -> ``.job.log``), plus the log_regex's named groups ({pr}, {kind}, ...)."""
    tail = log_glob.rsplit("*", 1)[-1] if "*" in log_glob else ""
    base = log_name[: -len(tail)] if tail and log_name.endswith(tail) else log_name.rsplit(".", 1)[0]
    try:
        name = tpl.format(log=log_name, base=base, **{k: (v or "") for k, v in groups.items() if k not in ("log", "base")})
    except (KeyError, IndexError, ValueError):
        return None
    return name if name and "/" not in name and name not in (".", "..") else None


def _result(path: Path) -> str | None:
    """'completed' | 'failed' from a result file (JSON rc / exit_code / ok, else just 'completed')."""
    try:
        txt = path.read_text(encoding="utf-8", errors="replace")[:200000]
    except OSError:
        return None
    try:
        d = json.loads(txt)
    except ValueError:
        return "completed"
    if not isinstance(d, dict):
        return "completed"
    for k in ("rc", "exit_code", "returncode"):
        if k in d:
            try:
                return "completed" if int(d[k]) == 0 else "failed"
            except (TypeError, ValueError):
                return "failed"
    if "ok" in d:
        return "completed" if d["ok"] else "failed"
    return "completed"


def _has_word(text: str, words: list[str]) -> bool:
    t = (text or "").lower()
    return any(re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", t) for w in words)


def collect_jobs(src: dict, ctx: dict) -> dict:
    """Read one source folder. Returns {jobs: [...], running_prs, error}. Never raises for bad files.
    Each job: pr, kind, kind_label, head, job_id, log, started, mtime, steps, last, status_text, state
    ('running' | 'completed' | 'failed' | 'interrupted'), weak (running only on a weak signal)."""
    root = Path(src["dir"])
    if not root.is_dir():
        return {"jobs": [], "running_prs": [], "error": f"folder not found: {src['dir']}"}
    try:
        names = os.listdir(root)
    except OSError as e:
        return {"jobs": [], "running_prs": [], "error": f"can't read {src['dir']}: {type(e).__name__}"}
    now: datetime = ctx["now"]
    held = ctx.get("held_locks", None) if src["lock_check"] == "held" else None
    # PRs a job holds right now (strong = held lock or live process; weak = a lock file / status that merely exists)
    status_by_stem, status_by_pr = {}, {}
    if src["status_glob"]:
        for n in names:
            if fnmatch.fnmatchcase(n, src["status_glob"]):
                try:
                    txt = (root / n).read_text(encoding="utf-8", errors="replace").strip().splitlines()
                    txt = re.sub(r"\s+", " ", txt[0] if txt else "")[:240]
                except OSError:
                    continue
                stem = n.rsplit(".", 1)[0]
                pr = _status_pr(txt) or _num(n)
                status_by_stem[stem] = (pr, txt)
                if pr:
                    status_by_pr[pr] = txt
    running: dict[str, str] = {}  # pr -> 'strong' | 'weak'
    if src["lock_glob"]:
        for n in names:
            if not fnmatch.fnmatchcase(n, src["lock_glob"]):
                continue
            p = root / n
            strong = src["lock_check"] == "held" and held is not None
            if not _is_held(p, held, src["lock_check"]):
                continue
            stem = n.rsplit(".", 1)[0]
            pr = None
            if src["pr_from"] == "status" and stem in status_by_stem:
                pr = status_by_stem[stem][0]
            pr = pr or _num(n)
            if pr:
                running[pr] = "strong" if strong else running.get(pr, "weak")
    elif src["status_glob"]:
        for pr, txt in status_by_pr.items():  # no locks configured: a status without a done word = running
            if not _has_word(txt, src["done_words"]):
                running.setdefault(pr, "weak")
    logs = []
    for n in names:
        if not fnmatch.fnmatchcase(n, src["log_glob"]):
            continue
        m = src["log_regex"].fullmatch(n) or src["log_regex"].search(n)
        if not m or not m.groupdict().get("pr"):
            continue
        try:
            mt = (root / n).stat().st_mtime
        except OSError:
            continue
        logs.append((mt, n, m.groupdict()))
    logs.sort(reverse=True)
    logs = logs[:MAX_LOGS]
    window = max(ctx["finished_h"], 1) * 3600
    newest_for_pr: dict[str, str] = {}
    for mt, n, g in logs:  # newest first
        newest_for_pr.setdefault(str(int(g["pr"])), n)
    cmdlines = ctx.get("cmdlines")
    jobs, errors = [], []
    for mt, n, g in logs:
        pr = str(int(g["pr"]))
        newest = newest_for_pr[pr] == n
        signal = running.get(pr) if newest else None
        if newest and signal != "strong" and src["process_pattern"] and process_running(src["process_pattern"], pr, cmdlines):
            signal = "strong"
        age = now.timestamp() - mt
        if not signal and age > window:
            continue
        try:
            info = parse_job_log(root / n, src)
        except Exception as e:  # one bad log never hides the others
            errors.append(f"{n}: {type(e).__name__}")
            continue
        kind = g.get("kind") or ""
        status_text = status_by_pr.get(pr, "") if newest else ""
        state, weak = None, False
        if signal:
            state, weak = "running", signal == "weak"
            if weak:
                # a lock/status that merely exists: dead when silent past dead hours, or (with a process pattern)
                # when no process runs it and the log hasn't moved since this gateway started
                idle = now.timestamp() - mt
                if (ctx.get("dead_h") and idle > ctx["dead_h"] * 3600) or (
                        src["process_pattern"] and cmdlines is not None and ctx.get("proc_start") is not None
                        and mt < ctx["proc_start"]):
                    state = "interrupted"
        else:
            rf = _template(src["result_file"], g, n, src["log_glob"]) if src["result_file"] else None
            res = _result(root / rf) if rf and (root / rf).is_file() else None
            text = f"{status_text} {info['last']}"
            if res:
                state = res
            elif src["fail_words"] and _has_word(text, src["fail_words"]):
                state = "failed"
            elif _has_word(text, src["done_words"]):
                state = "completed"
            elif src["result_file"]:
                state = "interrupted"  # no result, nothing holds it, no done word: it died
            elif newest and status_text:
                state = "interrupted"  # a status left behind with no done word
            else:
                state = "completed"
        jobs.append({"pr": pr, "kind": kind, "kind_label": src["kind_labels"].get(kind, kind) or "job",
                     "head": g.get("head") or "", "job_id": g.get("id") or "", "log": n, "status_text": status_text,
                     "state": state, "weak": weak, **info})
    err = "; ".join(errors[:3]) + (f" (+{len(errors) - 3} more)" if len(errors) > 3 else "") if errors else None
    return {"jobs": jobs, "running_prs": sorted(running, key=int), "error": err}



# ---------------------------------------------------------------- queue sources (0.4.1)
#
# A JSON file listing work that is waiting to start, in start order:
#   {"updated": "<ISO time>", "items": [{"key", "title", "epic", "points", "waiting_on": ["#620", "ABC-12"]}]}
# Each item is a card in one flow step (e.g. Queued). Read-only, mtime-cached.

MAX_QUEUE_ITEMS = 200
MAX_QUEUE_BYTES = 2 * 1024 * 1024
_queue_cache: dict = {}  # path -> ((mtime_ns, size), parsed)


def _url_template(v, field: str) -> str | None:
    v = str(v or "").strip()
    return v if v.startswith(("https://", "http://")) and "{" + field + "}" in v else None


def default_key_url() -> str | None:
    """The configured Jira site's browse URL, when there is one."""
    base = str(core._setting("jira_base_url") or "").strip()
    if not base:
        try:
            base = (core._secret("JIRA_BASE_URL") or "").strip()
        except Exception:
            base = ""
    base = base.rstrip("/")
    return f"{base}/browse/{{key}}" if base.startswith("https://") else None


def clean_queue(q, i: int, errors: list) -> dict | None:
    """Fields: id, label, flow (flow id), stage (step id), path (~ expanded), key_url ('.../{key}', default the
    Jira site), pr_url ('.../pull/{n}'), gray_while_pr_open (bool, needs pr_lookup)."""
    where = f"queue source #{i + 1}"
    if not isinstance(q, dict):
        errors.append(f"{where}: not an object")
        return None
    qid = str(q.get("id") or "").strip()
    if not SOURCE_ID_RE.match(qid):
        errors.append(f"{where}: id must be lowercase letters, digits, _ or -")
        return None
    where = f"queue source '{qid}'"
    path = str(q.get("path") or "").strip()
    if not path:
        errors.append(f"{where}: needs a path")
        return None
    out: dict = {"id": qid, "label": str(q.get("label") or qid)[:40], "path": os.path.expanduser(os.path.expandvars(path)),
                 "flow": str(q.get("flow") or "").strip(), "stage": str(q.get("stage") or "").strip()}
    for k, field in (("key_url", "key"), ("pr_url", "n")):
        raw = q.get(k)
        out[k] = _url_template(raw, field)
        if raw not in (None, "") and not out[k]:
            errors.append(f"{where}: {k} must be an http(s) URL containing {{{field}}}")
    if not out["key_url"]:
        out["key_url"] = default_key_url()
    g = q.get("gray_while_pr_open", False)
    out["gray_while_pr_open"] = g.strip().lower() in ("1", "true", "yes", "on") if isinstance(g, str) else bool(g)
    m = PR_URL_RE.search((out["pr_url"] or "").replace("{n}", "1"))
    out["repo"] = m[1] if m else None
    return out


def queue_sources(errors: list | None = None) -> list[dict]:
    errors = [] if errors is None else errors
    try:
        raw = _raw_list("queue_sources")
    except ValueError as e:
        errors.append(str(e))
        return []
    if raw is None:
        return []
    if not isinstance(raw, list):
        errors.append("Setting 'queue_sources' must be a list of sources")
        return []
    out, seen = [], set()
    for i, q in enumerate(raw):
        c = clean_queue(q, i, errors)
        if c and c["id"] in seen:
            errors.append(f"queue source '{c['id']}': duplicate id")
            continue
        if c:
            seen.add(c["id"])
            out.append(c)
    return out


def _queue_item(it) -> dict | None:
    """One item, or None when it has no usable key. Bad optional fields are dropped, not fatal."""
    if not isinstance(it, dict):
        return None
    key = it.get("key")
    if not isinstance(key, str) or not key.strip() or len(key.strip()) > 64:
        return None
    title = it.get("title")
    epic = it.get("epic")
    pts = it.get("points")
    waits = []
    for w in it.get("waiting_on") or [] if isinstance(it.get("waiting_on"), list) else []:
        if isinstance(w, int) and not isinstance(w, bool) and w > 0:
            waits.append({"kind": "pr", "n": str(w), "label": f"#{w}"})
        elif isinstance(w, str) and re.fullmatch(r"#\d{1,9}", w.strip()):
            n = str(int(w.strip()[1:]))
            waits.append({"kind": "pr", "n": n, "label": f"#{n}"})
        elif isinstance(w, str) and w.strip() and len(w.strip()) <= 64:
            waits.append({"kind": "key", "label": w.strip()})
    return {"key": key.strip(), "title": re.sub(r"\s+", " ", title).strip()[:200] if isinstance(title, str) else "",
            "epic": re.sub(r"\s+", " ", epic).strip()[:80] if isinstance(epic, str) and epic.strip() else None,
            "points": pts if isinstance(pts, (int, float)) and not isinstance(pts, bool) and pts >= 0 else None,
            "waiting_on": waits}


def read_queue(path: str) -> dict:
    """{items (file order), updated, skipped, error}. Cached by mtime + size; never raises."""
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return {"items": [], "updated": None, "skipped": 0, "error": "queue file unreadable: not found"}
    sig = (st.st_mtime_ns, st.st_size)
    hit = _queue_cache.get(path)
    if hit and hit[0] == sig:
        return hit[1]
    try:
        if st.st_size > MAX_QUEUE_BYTES:
            raise ValueError("file too big")
        d = json.loads(p.read_text(encoding="utf-8-sig"))
        if not isinstance(d, dict) or not isinstance(d.get("items"), list):
            raise ValueError("no items list")
        items, skipped, seen = [], 0, set()
        for it in d["items"][:MAX_QUEUE_ITEMS]:
            c = _queue_item(it)
            if not c or c["key"] in seen:
                skipped += 1
                continue
            seen.add(c["key"])
            items.append(c)
        up = d.get("updated")
        res = {"items": items, "updated": up if isinstance(up, str) else None, "skipped": skipped, "error": None}
    except (OSError, ValueError, UnicodeDecodeError) as e:
        res = {"items": [], "updated": None, "skipped": 0, "error": f"queue file unreadable: {type(e).__name__}"}
    _queue_cache[path] = (sig, res)
    return res


def fill_url(tpl: str | None, field: str, value: str) -> str | None:
    if not tpl:
        return None
    from urllib.parse import quote

    return tpl.replace("{" + field + "}", quote(str(value), safe=""))
