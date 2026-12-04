# Workboard for Hermes

Your Jira board inside [Hermes](https://github.com/NousResearch/hermes-agent)
Desktop, plus your Asana tasks, so you can see what you're working on and where
it stands without opening Jira.

- **Board view.** Your Jira board's own columns (To Do, In Progress, Code
  Review, QA, Done, or whatever your board uses) with the same status mapping,
  showing your tickets in the board's open sprints. Done only keeps the last 7
  days (configurable), so it doesn't grow forever when sprints aren't closed.
- **Focus view.** A second tab: what's in flight right now (the middle columns),
  an **activity feed** of what moved in the last 3 days (from Jira's history)
  and what the agent says it did, and a compact rest-of-board.
- **Agent notes.** When Hermes finishes work on a ticket it can leave a note
  ("built, PR #212 open"). The card glows and shows the note, and it lands in
  the activity feed. Nothing is written to Jira.
- **Agents tab.** What Hermes's delegated agents are doing right now, as cards
  in the steps of a flow you define (Queued → Coding → Self review → Waiting
  on CI → ...). Read-only. [More below](#agents-tab).
- **Agent badges on the Board.** A Jira card an agent is working on shows
  `🤖 Self review · 45m` (red when it looks stuck, "agent finished" after).
- **Asana** tasks assigned to you, sorted by due date, under both views
  (optional, collapsible).
- **Ticket drawer.** Click a card for the description, subtasks and comments,
  with a link to open it in Jira or Asana.
- **Agent tools:** `workboard_board` ("what's in QA?", "what am I working on?"),
  `workboard_note`, and `agent_stage` (a delegated agent reports its step).

Read-only against Jira and Asana, and read-only toward your agents.

## Install

In Hermes Desktop: **Capabilities → Plugins → Install from Git** →
`bradonf333/hermes-workboard`, then switch it on. A **Workboard** link appears
in the sidebar (or ⌘K → *Open Workboard*).

From a terminal on the gateway machine: `hermes plugins install
bradonf333/hermes-workboard` and `hermes plugins enable workboard`; the Desktop
panel is installed by the Desktop app.

If Desktop runs on a different computer than the gateway, install it from
Desktop (that installs both halves). Hermes's Update refreshes only the
gateway's copy in that setup; use Install from Git with **Force reinstall** to
update the page.

## Setup

**Settings → Plugins → Workboard:**

| Setting | Default | |
|---|---|---|
| Jira site | `JIRA_BASE_URL` from `.env` | `https://yourcompany.atlassian.net` |
| Jira email | `JIRA_EMAIL` from `.env` | The account the token belongs to |
| Jira API token | `JIRA_API_TOKEN` | [id.atlassian.com → Security → API tokens](https://id.atlassian.com/manage-profile/security/api-tokens); read access is enough |
| Jira board | your first scrum board | Board name (e.g. `Team Board`) or id |
| Only my tickets | on | Off = everyone's tickets on the board |
| Show Done for (days) | 7 | 0–60 |
| Asana personal access token | `ASANA_ACCESS_TOKEN` | Optional. Asana → Settings → Apps → Developer apps |
| Agents tab | on | The read-only Agents view (works without Jira) |
| Agent badges on the board | on | Agent step on matching Jira cards |
| Flows | empty = built-in Code flow | Your flows, as JSON ([format](#your-own-flows)) |
| Flag an agent after (minutes idle) | 15 | "stuck?" after this long without transcript activity |
| Keep finished agents for (hours) | 12 | Finished agents stay in Done this long |
| Agents refresh (seconds) | 15 | Only while the Agents tab or the Board is on screen |
| Card key pattern | `[A-Z][A-Z0-9]+-\d+` | Regex that finds the ticket key in an agent's task |

Tokens are stored by Hermes as secrets (in `.env`), never shown to the page or
the model.

## How it decides what to show

- **Tickets:** the board's saved filter, AND assigned to you (unless turned
  off), AND in an open sprint, AND either not done or moved to Done within the
  last N days.
- **Columns:** read from the board's configuration, so a status lands in the
  same column as in Jira. Empty columns are skipped; a status not mapped on the
  board goes by its category (to-do, in progress, done).
- **Focus "Now":** the columns between the first and the last two (for To Do /
  In Progress / Code Review / QA / Done: In Progress and Code Review). With
  fewer columns, everything between the first and last.
- **Activity:** status changes on your board tickets from Jira's history in
  the last 3 days, plus agent notes (kept 14 days).
- The page refreshes every 2 minutes, when the window regains focus, and on
  **Refresh**. The backend reuses results for 60 seconds.

## Agents tab

When Hermes delegates work (`delegate_task`), it writes a live transcript per
agent under `<hermes home>/cache/delegation/live/`. The Agents tab reads those
(on the gateway machine) and shows every running agent plus the ones that
finished in the last 12 hours:

- **Tabs per flow, columns = that flow's steps.** Each card: the ticket key
  (found in the agent's task with the key pattern; otherwise `#<PR>` or a
  short title), the title, time in the current step, the last tool call, a PR
  chip, **CI running**, and **stuck? 20m idle** with a red edge when nothing
  happened for 15 minutes. A green dot = active.
- **Long waits aren't "stuck".** If the agent's current tool call is a known
  long wait (`sleep N`, `timeout N ...`, `process_manage(wait ...)`,
  `gh run watch`, `gh pr checks --watch`), it shows as waiting until it
  overruns its own duration by the idle threshold.
- **Click a card** for its step timeline (current step + time), its recent
  tool calls (newest first), PR / flow / running-time chips. Read-only: to
  steer or stop an agent, go back to the chat that started it. The page has
  no stop or steer controls on purpose.
- The header says `N agents running · M need a look` (stuck or failed).
- Only tool-call one-liners reach the page (Hermes already redacts
  credentials in them); assistant text, results and summaries don't.

**How an agent's step is decided**, in this order:

1. **The agent says so** with the `agent_stage` tool (`stage`, optional `key`,
   optional `note`). Hermes passes the calling subagent's id to the tool, so
   the report lands on exactly that agent (several agents on one ticket stay
   apart). A top-level agent passes `key` instead.
2. **Hints**: each step can list regexes; the newest step whose hint matches
   one of the agent's recent tool calls wins.
3. Otherwise the flow's `start` step while running (default: its first step)
   and the last step once finished.

To get reliable steps, tell your agents to report them, e.g. in a skill or the
`delegate_task` goal: *"Call `agent_stage` with `coding`, `self_review`, `ci`,
`in_review`, `fixing`, `done` as you reach each step."* If you pass explicit
`toolsets` to `delegate_task`, include `workboard` so the child has the tool.

### Your own flows

**Settings → Plugins → Workboard → Flows** takes a JSON list (YAML text works
too). Leave it empty for the built-in flow. **⚙ Flows** on the page shows
what's active and has **Copy as JSON** to start from it.

```json
[
  {
    "id": "app",
    "label": "App work",
    "match": ["APP-*", "WEB-*"],
    "start": "coding",
    "stages": [
      {"id": "queued", "label": "Queued"},
      {"id": "coding", "label": "Coding"},
      {"id": "self_review", "label": "Self review", "hints": ["pytest|npm test"]},
      {"id": "ci", "label": "Waiting on CI", "hints": ["gh pr checks", "gh run watch"]},
      {"id": "in_review", "label": "In review"},
      {"id": "fixing", "label": "Fixing PR comments"},
      {"id": "done", "label": "Done"}
    ]
  },
  {
    "id": "reviews",
    "label": "Code reviews",
    "match": ["REV-*"],
    "stages": [
      {"id": "reading", "label": "Reading"},
      {"id": "testing", "label": "Testing", "hints": ["dotnet test|jest"]},
      {"id": "posted", "label": "Posted"},
      {"id": "done", "label": "Done"}
    ]
  }
]
```

- `id`: lowercase letters, digits, `_`, `-`. Step ids are what agents pass to
  `agent_stage`.
- `match`: glob patterns on the card key (`*` = everything, case-sensitive).
  The first matching flow wins; an agent no flow matches lands in a built-in
  **Other agents** flow (Running / Done).
- `hints` (optional): regexes matched against tool-call one-liners like
  `terminal(gh pr checks 42 --watch)`.
- `start` (optional): the step for a running agent that hasn't reported yet.
- A broken flow or regex is skipped and listed in **⚙ Flows**; the rest keep
  working.

From a terminal: `hermes config set plugins.entries.workboard.settings.flows
'<json>'`, or edit it in Settings.

**Split setup** (Desktop on one computer, gateway on another): the
transcripts and the `agent_stage` store live on the gateway machine, which is
where the panel's backend reads them, so the Agents tab shows the gateway's
agents wherever the app runs.

## Updating

Hermes checks installed plugins for updates daily; the Plugins tab then offers
**Update** (or **Update all**). Your settings carry over, and new settings
come with safe defaults. Auto-update never applies a release that adds tools
(0.2.0 adds `agent_stage`), so that one needs your click. If Desktop runs on a
different computer than the gateway, Update refreshes only the gateway's copy:
run **Install from Git** with **Force reinstall** to update the page too (the
page tells you with a "Panel update needed" note).

## Privacy

- Talks only to your Jira site and `app.asana.com`, with your own tokens.
- Stores only the agent's notes and step reports, in
  `<hermes home>/plugin-data/workboard/` (`notes.json`, `stages.json`,
  owner-only; step reports fade after 7 days).
- The Agents tab reads Hermes's own local agent transcripts; nothing leaves
  your machine.

## Development

```bash
python -m pytest -q                          # backend + tools + routes, no network
node tests/ui_smoke.mjs <node_modules>       # page in jsdom (needs react, react-dom, jsdom)
python tests/mutate.py <node_modules>        # every key behaviour has a failing test when broken
hermes plugins validate .
```

## License

MIT
