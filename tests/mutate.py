#!/usr/bin/env python3
"""Mutation check: break one behaviour at a time and confirm a test fails.
Usage: python3 tests/mutate.py <node_modules dir for the UI test>"""
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NM = sys.argv[1]
PY = [sys.executable, "-B", "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider"]
UI = ["node", "tests/ui_smoke.mjs", NM]

MUTANTS = [
    ("status ids ignored (all by category)", "workboard_core.py", "        if sid in c[\"statuses\"]:\n            return c[\"name\"]", "        pass", PY),
    ("empty board columns kept", "workboard_core.py", "for c in (cfg.get(\"columnConfig\") or {}).get(\"columns\", []) if c.get(\"statuses\")]", "for c in (cfg.get(\"columnConfig\") or {}).get(\"columns\", [])]", PY),
    ("other people's tickets", "workboard_core.py", "    mine = \"assignee = currentUser() AND \" if only_mine() else \"\"\n    return (", "    mine = \"\"\n    return (", PY),
    ("done never ages out", "workboard_core.py", "(statusCategory != Done OR statusCategoryChangedDate >= -{done_days()}d)", "(statusCategory != Done OR statusCategory = Done)", PY),
    ("board ignores its filter", "workboard_core.py", "f\"filter = {bc['filter']} AND {_board_jql()}\"", "_board_jql()", PY),
    ("only first page", "workboard_core.py", "        token = page[\"nextPageToken\"]\n    return out", "        return out\n    return out", PY),
    ("cache never refreshes", "workboard_core.py", "if hit and not refresh and hit[\"key\"] == key", "if hit and hit[\"key\"] == key", PY),
    ("old moves in activity", "workboard_core.py", "            if not at or at < since:", "            if not at:", PY),
    ("non-status changes in activity", "workboard_core.py", "                if it.get(\"field\") != \"status\":\n                    continue", "                pass", PY),
    ("notes never expire", "workboard_core.py", "if (_parse(v.get(\"at\")) or cutoff) > cutoff}", "}", PY),
    ("data folder world-readable", "workboard_core.py", "        os.chmod(d, 0o700)", "        pass", PY),
    ("note keeps stale board", "workboard_core.py", "    _cache.pop(\"board\", None)\n    return {\"key\": key, **notes[key]}", "    return {\"key\": key, **notes[key]}", PY),
    ("path in ticket key", "workboard_core.py", "    if not re.fullmatch(r\"[A-Z][A-Z0-9_]+-\\d+\", key or \"\"):\n        raise WorkboardError(\"Not a Jira key\", 400)", "    pass", PY),
    ("http jira url accepted", "workboard_core.py", "    if not base.startswith(\"https://\"):", "    if False:", PY),
    ("asana overdue wrong", "workboard_core.py", "t[\"overdue\"] = bool(t[\"due\"] and t[\"due\"] < today)", "t[\"overdue\"] = False", PY),
    ("tools offered without jira", "__init__.py", "        return bool(core.jira_conf())", "        return True", PY),
    ("UI: Focus 'Now' includes QA", "desktop/plugin.js", "cols.length >= 5 ? cols.slice(1, -2)", "cols.length >= 5 ? cols.slice(1, -1)", UI),
    ("UI: view not remembered", "desktop/plugin.js", "const changeView = v => { setView(v); api.storage.set('view', v) }", "const changeView = v => { setView(v) }", UI),
    ("UI: no '+N more' cap in Focus", "desktop/plugin.js", "compact: true, limit: FOCUS_MORE }", "compact: true }", UI),
    ("UI: notes hidden", "desktop/plugin.js", "!compact && c.note && jsx('div', { 'data-note'", "false && jsx('div', { 'data-note'", UI),
    ("UI: search ignores titles", "desktop/plugin.js", "`${c.key} ${c.title} ${c.epic || ''}`", "`${c.key}`", UI),
    ("UI: refresh uses cache", "desktop/plugin.js", "rest.get('/board', refresh ? { refresh: 1 } : {})", "rest.get('/board', {})", UI),
    ("UI: Now not in column order", "desktop/plugin.js", "const now = flight.flatMap(col => cards.filter(c => c.column === col))", "const now = cards.filter(c => flight.includes(c.column))", UI),
    ("version drift", "desktop/plugin.js", "const VERSION = '0.3.1'", "const VERSION = '0.3.0'", PY),
    ("changelog version drift", "CHANGELOG.md", "## 0.3.1 (", "## 0.3.0.1 (", PY),
    # ---- Agents tab (workboard_agents.py, agent_stage tool, read-only API)
    ("stuck threshold doubled", "workboard_agents.py", "    if stuck is not None and idle_s >= stuck * 60:", "    if stuck is not None and idle_s >= stuck * 120:", PY),
    ("long-wait exemption removed", "workboard_agents.py", "    if waiting:\n        if secs is None or idle_s < secs:\n            return \"waiting\"\n        idle_s -= secs", "    pass", PY),
    ("long wait never overruns", "workboard_agents.py", "        if secs is None or idle_s < secs:", "        if True:", PY),
    ("long-wait overrun counts the whole wait", "workboard_agents.py", "        idle_s -= secs", "        pass", PY),
    # ---- two-level idle alerts (0.3.0)
    ("quiet/stuck labels swapped", "workboard_agents.py", "        return \"stuck\"\n    if quiet is not None and idle_s >= quiet * 60:\n        return \"quiet\"", "        return \"quiet\"\n    if quiet is not None and idle_s >= quiet * 60:\n        return \"stuck\"", PY),
    ("quiet/stuck thresholds swapped", "workboard_agents.py", "classify(idle_s, step[\"quiet_after\"], step[\"stuck_after\"]", "classify(idle_s, step[\"stuck_after\"], step[\"quiet_after\"]", PY),
    ("quiet never fires", "workboard_agents.py", "    if quiet is not None and idle_s >= quiet * 60:", "    if False:", PY),
    ("step override ignored", "workboard_agents.py", "        if k in stage:", "        if False:", PY),
    ("null treated as 0 (alarm always)", "workboard_agents.py", "    if raw is None or raw == \"\" or raw == 0:\n        return None", "    if raw is None or raw == \"\" or raw == 0:\n        return 0", PY),
    ("header counts quiet agents", "workboard_agents.py", "\"need_look\": sum(1 for a in out if a[\"stale\"] or a[\"failed\"])", "\"need_look\": sum(1 for a in out if a[\"stale\"] or a[\"quiet\"] or a[\"failed\"])", PY),
    ("legacy stale setting ignored", "workboard_agents.py", "    elif has(\"agent_stale_minutes\"):", "    elif False:", PY),
    ("legacy beats the new stuck setting", "workboard_agents.py", "    if has(\"agent_stuck_minutes\"):", "    if not has(\"agent_stale_minutes\") and has(\"agent_stuck_minutes\"):", PY),
    ("legacy low threshold keeps a later yellow", "workboard_agents.py", "        quiet = None  # legacy single threshold", "        pass  # legacy single threshold", PY),
    ("global quiet<stuck not validated", "workboard_agents.py", "        if quiet is not None and stuck is not None and quiet >= stuck:\n            errors.append(", "        if False:\n            errors.append(", PY),
    ("step quiet<stuck not validated", "workboard_agents.py", "        if out[\"quiet_custom\"] and out[\"stuck_custom\"]:", "        if False:", PY),
    ("inherited quiet after red kept", "workboard_agents.py", "        out[\"quiet_after\"] = None  # yellow can't come after red", "        pass", PY),
    ("bad threshold value crashes flows", "workboard_agents.py", "            try:\n                out[k], out[flag] = _minutes(stage[k], f\"{where}: {k}\"), True\n            except ValueError as e:\n                errors.append(str(e))", "            out[k], out[flag] = _minutes(stage[k], f\"{where}: {k}\"), True", PY),
    ("default Code flow CI thresholds lost", "workboard_agents.py", ", \"quiet_after\": 40, \"stuck_after\": 75}", "}", PY),
    ("fallback flow ignores global settings", "workboard_agents.py", "out.append(_clean_flow(FALLBACK_FLOW, len(out), errors, g))", "out.append(_clean_flow(FALLBACK_FLOW, len(out), errors))", PY),
    ("finished wait still 'waiting'", "workboard_agents.py", "long_wait(last_tool or \"\") if in_progress else (False, None)", "long_wait(last_tool or \"\")", PY),
    ("hints beat self-report", "workboard_agents.py", "    if rep and rep.get(\"stage\") in ids:", "    if rep and rep.get(\"stage\") in ids and not hint_stage(info[\"events\"], flow)[0]:", PY),
    ("self-report ignored", "workboard_agents.py", "    if rep and rep.get(\"stage\") in ids:", "    if False:", PY),
    ("stale key report reused", "workboard_agents.py", "if k and k.get(\"ts\", 0) >= started.timestamp() - 60:", "if k:", PY),
    ("flow match ignores patterns", "workboard_agents.py", "        if any(fnmatch.fnmatchcase(key or \"\", p) for p in f[\"match\"]):", "        if True:", PY),
    ("finished window ignored", "workboard_agents.py", "        if (now - done_at).total_seconds() > ctx[\"finished_h\"] * 3600:", "        if False:", PY),
    ("lost runs shown forever", "workboard_agents.py", "        if idle_s > max(ctx[\"finished_h\"], 1) * 3600:", "        if False:", PY),
    ("finished agent stays mid-flow", "workboard_agents.py", "            stage = ids[-1]", "            stage = stage or ids[-1]", PY),
    ("hint step restarts its clock", "workboard_agents.py", "        if hit and hit != cur:", "        if hit:", PY),
    ("truncated PR numbers trusted", "workboard_agents.py", "_NUM = r\"(\\d+)(?!\\d)(?!\\s*…)\"", "_NUM = r\"(\\d+)\"", PY),
    ("multi-task goal mapping off", "workboard_agents.py", "        if len(hits) == 1:\n            idx = hits[0]", "        pass", PY),
    ("one bad delegation breaks all", "workboard_agents.py", "            errors.append({\"delegation_id\": d.name, \"error\": f\"{type(e).__name__}: {e}\"})", "            raise", PY),
    ("stage store written in place (umask perms)", "workboard_agents.py", "    fd, tmp = tempfile.mkstemp(dir=core.data_dir(), prefix=\".tmp.\", suffix=\".json\")\n    with os.fdopen(fd, \"w\", encoding=\"utf-8\") as fh:\n        json.dump(d, fh)\n    os.chmod(tmp, 0o600)\n    os.replace(tmp, _stages_path())", "    _stages_path().write_text(json.dumps(d))", PY),
    ("stage store unlocked", "workboard_agents.py", "    with core._file_lock():\n        d = load_stages()", "    if True:\n        d = load_stages()", PY),
    ("tool drops the caller's id", "__init__.py", "return json.dumps(fn(args or {}, task_id=task_id))", "return json.dumps(fn(args or {}, task_id=None))", PY),
    ("agent_stage needs Jira", "__init__.py", "check_fn=_agents_on, description=STAGE", "check_fn=_available, description=STAGE", PY),
    ("control route added", "dashboard/plugin_api.py", "@router.delete(\"/note/{key}\")", "@router.post(\"/agents/{aid}/stop\")\ndef stop(aid: str):\n    return {}\n\n\n@router.delete(\"/note/{key}\")", PY),
    ("UI: badge ignores card key", "desktop/plugin.js", "agent: agentByKey?.get(c.key)", "agent: agentByKey?.get(c.title)", UI),
    ("UI: older interrupted badge beats the live run", "desktop/plugin.js", "(cur.interrupted && !a.interrupted) ||", "false ||", UI),
    ("UI: newer interrupted badge beats the live run", "desktop/plugin.js", "(!!cur.interrupted === !!a.interrupted && a.started > cur.started)", "(a.started > cur.started)", UI),
    ("UI: badges setting ignored", "desktop/plugin.js", "(ag.data?.badges ? agentsByKey(ag.data.agents) : null)", "agentsByKey(ag.data?.agents)", UI),
    ("UI: badge click opens ticket too", "desktop/plugin.js", "onClick: e => { e.stopPropagation(); onOpenAgent(a.id) }", "onClick: e => { onOpenAgent(a.id) }", UI),
    ("UI: stuck card has no red edge", "desktop/plugin.js", "const edge = off ? GRAY : st === 'stuck' || a.failed ? STUCK", "const edge = off ? GRAY : a.failed ? STUCK", UI),
    ("UI: quiet card has no yellow edge", "desktop/plugin.js", "? STUCK : st === 'quiet' ? QUIET : a.finished ? OK : JIRA", "? STUCK : a.finished ? OK : JIRA", UI),
    ("UI: no quiet chip", "desktop/plugin.js", "st === 'quiet' && jsx(Chip, { tone: 'quiet', 'data-quiet': true", "false && jsx(Chip, { tone: 'quiet', 'data-quiet': true", UI),
    ("UI: quiet badge not yellow", "desktop/plugin.js", ": st === 'quiet' ? 'quiet' : a.finished ? 'ok' : null", ": a.finished ? 'ok' : null", UI),
    ("UI: 0.3.0 state ignored (old stale flag only)", "desktop/plugin.js", "const agentState = a => a.state || (", "const agentState = a => (", UI),
    ("UI: drawer hides thresholds", "desktop/plugin.js", "!a.finished && 'stuck_after' in a && jsx('div', { 'data-thresholds'", "false && jsx('div', { 'data-thresholds'", UI),
    ("UI: drawer thresholds swapped", "desktop/plugin.js", "thresholdText(a.quiet_after, a.stuck_after)", "thresholdText(a.stuck_after, a.quiet_after)", UI),
    ("UI: flows panel hides step thresholds", "desktop/plugin.js", "'stuck_after' in st && jsx('span', {", "false && jsx('span', {", UI),
    ("UI: header counts quiet", "desktop/plugin.js", "${ag.data.need_look ? ` · ${ag.data.need_look} need", "${ag.data.need_look + ag.data.quiet_count ? ` · ${ag.data.need_look + ag.data.quiet_count} need", UI),
    ("UI: Copy as JSON drops thresholds", "desktop/plugin.js", "...(s.stuck_custom ? { stuck_after: s.stuck_after } : {})", "", UI),
    ("UI: polls while hidden", "desktop/plugin.js", "const onVis = () => { if (visible()) { load(); start() } else stop() }", "const onVis = () => { if (visible()) { load(); start() } }", UI),
    ("UI: polls on every view", "desktop/plugin.js", "useAgents(agentsOn && (shownView === 'agents' || (shownView === 'board' && !!status?.jira && !badgesOff)))", "useAgents(agentsOn)", UI),
    ("UI: no empty state", "desktop/plugin.js", "data.agents.length === 0 && jsxs('div', {", "false && jsxs('div', {", UI),
    ("UI: flow tab not remembered", "desktop/plugin.js", "const choose = id => { setPick(id); api.storage.set('agentFlow', id) }", "const choose = id => { setPick(id) }", UI),
    ("UI: stage column filter wrong", "desktop/plugin.js", "const cards = list.filter(a => a.stage === st.id)", "const cards = list", UI),
    ("UI: actions oldest first", "desktop/plugin.js", "...a.actions.map((x, i) => jsxs('div', {", "...[...a.actions].reverse().map((x, i) => jsxs('div', {", UI),
    ("UI: What's new never shown", "desktop/plugin.js", "status.jira && seen !== VERSION && jsx(WhatsNew", "false && jsx(WhatsNew", UI),
    # ---- interrupted runs, newest run per card, keys for resumed runs (0.3.1)
    ("registry ignored", "workboard_agents.py", "    return not live_hit and last_ts < start", "    return last_ts < start", PY),
    ("process start ignored", "workboard_agents.py", "    return not live_hit and last_ts < start", "    return not live_hit", PY),
    ("dead hours off", "workboard_agents.py", "    if ctx[\"dead_h\"] and idle_s > ctx[\"dead_h\"] * 3600:\n        return True", "    pass", PY),
    ("dead hours setting ignored", "workboard_agents.py", "\"dead_h\": dead_hours()", "\"dead_h\": DEFAULT_DEAD_H", PY),
    ("dead hours default drifts", "plugin.yaml", "    default: 6\n    label: Treat silent", "    default: 3\n    label: Treat silent", PY),
    ("host isolation trusted", "workboard_agents.py", "    return str(iso) == \"in_process\"", "    return True", PY),
    ("wrong /proc field for start time", "workboard_agents.py", ".split()[19])", ".split()[18])", PY),
    ("registry errors crash the board", "workboard_agents.py", "            recs = list(active.items())\n    except Exception:\n        return None", "            recs = list(active.items())\n    except ImportError:\n        return None", PY),
    ("live match ignores task index/goal", "workboard_agents.py", "        if d == deleg and (single or i == idx or (g and lg == g)):", "        if d == deleg:", PY),
    ("one-task batch not matched by delegation", "workboard_agents.py", "(single or i == idx or (g and lg == g))", "(i == idx or (g and lg == g))", PY),
    ("record without delegation id ignored", "workboard_agents.py", "        if not d and g and lg == g:\n            return True", "        pass", PY),
    ("interrupted gets idle alarms", "workboard_agents.py", "        state = \"interrupted\"  # gray: never quiet/stuck, never \"needs a look\"", "        state = classify(idle_s, step[\"quiet_after\"], step[\"stuck_after\"], last_tool, in_progress)", PY),
    ("interrupted counted in need-a-look", "workboard_agents.py", "\"failed\": finished and not interrupted and status not in", "\"failed\": finished and status not in", PY),
    ("interrupted moved to Done", "workboard_agents.py", "    if interrupted:\n        if not stage:", "    if interrupted and False:\n        if not stage:", PY),
    ("Hermes 'interrupted' status stays red", "workboard_agents.py", "    interrupted = status == \"interrupted\"  # Hermes itself recorded the stop", "    interrupted = False", PY),
    ("oldest run wins", "workboard_agents.py", "runs_k.sort(key=lambda a: a[\"started\"], reverse=True)", "runs_k.sort(key=lambda a: a[\"started\"])", PY),
    ("interrupted run wins over live/finished", "workboard_agents.py", "main = next((a for a in runs_k if not a[\"interrupted\"]), runs_k[0])", "main = runs_k[0]", PY),
    ("runs without a key grouped", "workboard_agents.py", "        if a[\"keyed\"]:", "        if True:", PY),
    ("earlier runs uncapped", "workboard_agents.py", "for a in runs_k if a is not main][:MAX_EARLIER_RUNS]", "for a in runs_k if a is not main]", PY),
    ("hidden older running runs not counted", "workboard_agents.py", "\"running\": sum(1 for a in runs if not a[\"finished\"])", "\"running\": sum(1 for a in out if not a[\"finished\"])", PY),
    ("interrupted not counted apart", "workboard_agents.py", "\"interrupted_count\": sum(1 for a in out if a[\"interrupted\"])", "\"interrupted_count\": 0", PY),
    ("prefix inference removed", "workboard_agents.py", "                if len(cands) == 1:\n                    return next(iter(cands))", "                pass", PY),
    ("ambiguous prefix guessed", "workboard_agents.py", "                if len(cands) == 1:", "                if cands:", PY),
    ("PR-only runs never join a card", "workboard_agents.py", "        if a[\"id\"] in ctx[\"pr_link\"]:\n            runs[i] = _agent(*again[a[\"id\"]], ctx) or a", "        pass", PY),
    ("PR link guesses between two cards", "workboard_agents.py", "if a[\"key_source\"] == \"pr\" and len(by_pr.get(a[\"key\"]) or ()) == 1}", "if a[\"key_source\"] == \"pr\" and by_pr.get(a[\"key\"])}", PY),
    ("key hints ignored", "workboard_agents.py", "    k = hinted_key(goal, hints, known, rx)", "    k = None", PY),
    ("key hints setting ignored", "workboard_agents.py", "    raw = core._setting(\"key_hints\", None)", "    raw = None", PY),
    ("reported keys don't teach prefixes", "workboard_agents.py", "        found += [k] if k else []", "        pass", PY),
    ("self-reported key ignored", "workboard_agents.py", "ctx[\"known\"], _reported_key(rep_t, ctx[\"key_rx\"]))", "ctx[\"known\"], None)", PY),
    ("goal key beats self-report", "workboard_agents.py", "    if reported:\n        return reported, \"reported\"\n    k = hinted_key(goal, hints, known, rx)", "    m = rx.search(goal or \"\")\n    if m:\n        return m.group(0), \"regex\"\n    if reported:\n        return reported, \"reported\"\n    k = hinted_key(goal, hints, known, rx)", PY),
    ("goal's first key beats the work-path hint", "workboard_agents.py", "    k = hinted_key(goal, hints, known, rx)\n    if k:\n        return k, \"hint\"\n    m = rx.search(goal or \"\")\n    if m:\n        return m.group(0), \"regex\"", "    m = rx.search(goal or \"\")\n    if m:\n        return m.group(0), \"regex\"\n    k = hinted_key(goal, hints, known, rx)\n    if k:\n        return k, \"hint\"", PY),
    ("0.3.0 short-goal keys trusted", "workboard_agents.py", "    if k and ((rep or {}).get(\"explicit\") or rx.fullmatch(k) or re.fullmatch(r\"#\\d+\", k)):", "    if k:", PY),
    ("explicit key not recorded", "workboard_agents.py", "rec_t = dict(rec, explicit=explicit,", "rec_t = dict(rec, explicit=False,", PY),
    ("UI: interrupted card has no gray edge", "desktop/plugin.js", "const edge = off ? GRAY : ", "const edge = ", UI),
    ("UI: interrupted card not muted", "desktop/plugin.js", "opacity: off ? 0.62 : 1", "opacity: 1", UI),
    ("UI: no interrupted chip", "desktop/plugin.js", "off && jsx(Chip, { tone: 'off', 'data-interrupted': true", "false && jsx(Chip, { tone: 'off', 'data-interrupted': true", UI),
    ("UI: interrupted card says done", "desktop/plugin.js", "a.finished && !a.failed && !off && jsx(Chip, { tone: 'ok'", "a.finished && !a.failed && jsx(Chip, { tone: 'ok'", UI),
    ("UI: interrupted badge not gray", "desktop/plugin.js", "const tone = st === 'interrupted' ? 'off' : ", "const tone = ", UI),
    ("UI: interrupted badge says finished", "desktop/plugin.js", "const label = st === 'interrupted'\n    ? `interrupted · ${a.stage_label}`\n    : a.finished", "const label = a.finished", UI),
    ("UI: drawer has no interrupted state", "desktop/plugin.js", "    interrupted: { tone: 'off', text: `interrupted · last activity ${ago(a.last_activity)}` }", "    x: {}", UI),
    ("UI: no Earlier runs in the drawer", "desktop/plugin.js", "a.earlier_runs?.length > 0 && jsxs('div', { 'data-earlier-runs': true", "false && jsxs('div', { 'data-earlier-runs': true", UI),
    ("UI: Earlier runs oldest first", "desktop/plugin.js", "...a.earlier_runs.map(r => {", "...[...a.earlier_runs].reverse().map(r => {", UI),
    ("UI: card hides its earlier-run count", "desktop/plugin.js", "a.earlier_runs?.length > 0 && jsx('span', { 'data-earlier-count'", "false && jsx('span', { 'data-earlier-count'", UI),
    ("UI: header hides interrupted count", "desktop/plugin.js", "agentsHeader && interruptedCount > 0 && jsx", "false && jsx", UI),
]

killed = 0
for name, rel, old, new, cmd in MUTANTS:
    p = ROOT / rel
    src = p.read_text()
    if src.count(old) != 1:
        print(f"BAD MUTANT ({src.count(old)} matches): {name}")
        continue
    backup = p.with_suffix(p.suffix + ".bak")
    shutil.copy(p, backup)
    try:
        p.write_text(src.replace(old, new))
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=300)
        ok = r.returncode != 0
        killed += ok
        print(f"{'KILLED  ' if ok else 'SURVIVED'} {name}")
    finally:
        shutil.move(backup, p)
for cache in ROOT.rglob("__pycache__"):
    shutil.rmtree(cache, ignore_errors=True)
print(f"{killed}/{len(MUTANTS)} killed")
sys.exit(0 if killed == len(MUTANTS) else 1)
