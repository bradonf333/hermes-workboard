"""Workboard: your Jira board (+ Asana) as a Hermes Desktop page, plus agent tools.

The tools let the agent read the board, leave a short note on a ticket after
it works on it ("built, PR #212 open"), and (agent_stage) report which step of
its flow a delegated agent is on, for the Agents tab.
"""
import json

try:
    from . import workboard_core as core
    from . import workboard_agents as agents
except ImportError:  # loaded standalone (tests, tooling)
    import workboard_core as core
    import workboard_agents as agents

BOARD = {
    "name": "workboard_board",
    "description": (
        "Read the user's Jira board as shown on their Workboard page: every ticket in the board's open sprints "
        "(assigned to them by default), grouped by the board's own columns (e.g. To Do, In Progress, Code Review, "
        "QA, Done; Done covers only recent days). Use it to answer 'what am I working on', 'what's in QA', or to "
        "find a ticket's key before acting on it."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "column": {"type": "string", "description": "Only this column (case-insensitive), e.g. 'Code Review'."},
            "refresh": {"type": "boolean", "description": "Bypass the 60 s cache.", "default": False},
        },
        "required": [],
    },
}

NOTE = {
    "name": "workboard_note",
    "description": (
        "Leave a one-line note on a Jira ticket's Workboard card saying what you just did, e.g. 'built, PR #212 "
        "open' or 'tests pass, moved to Code Review'. Call this after you finish real work on a ticket (build, fix, "
        "review, deploy) so the user sees it on their board and in the Focus view's activity feed without opening "
        "Jira. Doesn't change anything in Jira. A new note replaces the ticket's previous one; notes fade after 14 days."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "key": {"type": "string", "description": "Jira key, e.g. ABC-2020."},
            "text": {"type": "string", "description": "What you did, one short line (max 280 chars)."},
            "title": {"type": "string", "description": "Optional ticket title, for the activity feed."},
        },
        "required": ["key", "text"],
    },
}

STAGE = {
    "name": "agent_stage",
    "description": (
        "Report which step of its workflow you (a delegated agent) are on, so the user's Workboard Agents tab shows it, "
        "e.g. stage='coding' when you start writing code, 'self_review' before reviewing your own diff, 'ci' while "
        "waiting on CI, 'in_review' once the PR is up, 'fixing' when addressing review comments, 'done' at the end. "
        "Call it at every step change; it's cheap and read-only for everything else (doesn't touch Jira or git). Step "
        "ids come from the user's flows (the result lists them if yours isn't one). Pass key (e.g. the ticket key) if "
        "you're not a delegated subagent. Once you open your PR, pass pr (e.g. '#42') so the card links it."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "stage": {"type": "string", "description": "Step id, lowercase, e.g. coding, self_review, ci, in_review, fixing, done."},
            "key": {"type": "string", "description": "Optional card key (e.g. ABC-123 or #42). Defaults to the key in your task."},
            "note": {"type": "string", "description": "Optional short note, e.g. 'PR #42 open' (max 200 chars)."},
            "pr": {"type": "string", "description": "Optional: the PR you opened for this card (42, #42 or its link). "
                   "Pass it once the PR exists so your card shows the right PR, not one merely mentioned in your brief."},
        },
        "required": ["stage"],
    },
}


def _board(args):
    b = core.board(refresh=bool(args.get("refresh")))
    col = (args.get("column") or "").strip().lower()
    out = {}
    for name in b["columns"]:
        if col and name.lower() != col:
            continue
        out[name] = [{k: c.get(k) for k in ("key", "title", "status", "points", "epic", "sprint", "note") if c.get(k)}
                     for c in b["cards"] if c["column"] == name]
    if col and not out:
        return {"ok": False, "error": f"No column '{args.get('column')}'. Columns: {', '.join(b['columns'])}"}
    return {"ok": True, "board": b["board"]["name"], "done_days": b["done_days"], "columns": out}


def _note(args):
    return {"ok": True, "note": core.add_note(args.get("key", ""), args.get("text", ""), args.get("title", ""), by="Hermes")}


def _stage(args, task_id=None):
    # task_id is the calling subagent's id (Hermes passes it to every tool handler); it maps the report
    # to the exact delegation task. A top-level agent has none and must pass key.
    return {"ok": True, **agents.report_stage(args.get("stage", ""), args.get("key", ""), args.get("note", ""), task_id=task_id,
                                                pr=args.get("pr"))}


def _wrap(fn, wants_task=False):
    def handler(args, task_id=None, **_kw):
        try:
            if wants_task:
                return json.dumps(fn(args or {}, task_id=task_id))
            return json.dumps(fn(args or {}))
        except core.WorkboardError as e:
            return json.dumps({"ok": False, "error": str(e)})
        except Exception as e:  # never raise into the agent loop
            return json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"})
    return handler


TOOLS = [(BOARD, _board), (NOTE, _note)]


def _available() -> bool:
    try:
        return bool(core.jira_conf())
    except Exception:
        return False


def _agents_on() -> bool:
    try:
        return agents.agents_enabled()
    except Exception:
        return False


def register(ctx):
    for schema, fn in TOOLS:
        ctx.register_tool(name=schema["name"], toolset="workboard", schema=schema, handler=_wrap(fn),
                          check_fn=_available, description=schema["description"], emoji="🗂️")
    # No Jira needed: the Agents tab works on Hermes's own transcripts.
    ctx.register_tool(name=STAGE["name"], toolset="workboard", schema=STAGE, handler=_wrap(_stage, wants_task=True),
                      check_fn=_agents_on, description=STAGE["description"], emoji="🤖")
