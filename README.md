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
  `🤖 Self review · 45m` (yellow when it's gone quiet, red when it looks
  stuck, gray `interrupted` when it died with a restart, "agent finished"
  after). Only the card's newest run counts.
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
| Yellow "quiet" after (minutes idle) | 15 | Yellow after this long without transcript activity; 0 = never. Steps can override ([thresholds](#idle-alerts-quiet-and-stuck)) |
| Red "stuck?" after (minutes idle) | 45 | Red, and counted in "need a look"; 0 = never. Must be more than the quiet minutes |
| Keep finished agents for (hours) | 12 | Finished agents stay in Done this long |
| Agents refresh (seconds) | 15 | Only while the Agents tab or the Board is on screen |
| Card key pattern | `[A-Z][A-Z0-9]+-\d+` | Regex that finds the ticket key in an agent's task |
| Key hints (resumed agents) | `\bresume-(\d+)`, `\bwt-(\d+)` | `key_hints`: regexes that find a card number in a task without a key ([below](#resumed-agents-and-earlier-runs)) |
| Treat silent "running" agents as interrupted after (hours) | 6 | `agent_dead_hours`; 0 = off ([below](#interrupted-runs)) |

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
  chip, **CI running**, and an idle state: a green dot = active, **quiet
  18m** with a yellow edge, **stuck? 47m** with a red edge
  ([thresholds](#idle-alerts-quiet-and-stuck)).
- **Long waits aren't "stuck".** If the agent's current tool call is a known
  long wait (`sleep N`, `timeout N ...`, `process_manage(wait ...)`,
  `gh run watch`, `gh pr checks --watch`), it shows as waiting for the wait's
  own duration (forever when it has none); only the overrun counts.
- **Click a card** for its step timeline (current step + time), the step's
  thresholds and current state, its recent tool calls (newest first), PR /
  flow / running-time chips. Read-only: to
  steer or stop an agent, go back to the chat that started it. The page has
  no stop or steer controls on purpose.
- The header says `N agents running · M need a look · K quiet · J
  interrupted`: only red (stuck or failed) agents need a look; quiet and
  interrupted ones are listed apart.
- **One card per ticket.** Agents are grouped by card key and only the newest
  run shows ([below](#resumed-agents-and-earlier-runs)).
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
      {"id": "queued", "label": "Queued", "quiet_after": null, "stuck_after": null},
      {"id": "coding", "label": "Coding", "quiet_after": 15, "stuck_after": 30},
      {"id": "self_review", "label": "Self review", "hints": ["pytest|npm test"], "quiet_after": 20, "stuck_after": 45},
      {"id": "ci", "label": "Waiting on CI", "hints": ["gh pr checks", "gh run watch"], "quiet_after": 40, "stuck_after": 75},
      {"id": "in_review", "label": "In review", "quiet_after": null, "stuck_after": null},
      {"id": "fixing", "label": "Fixing PR comments", "quiet_after": 15, "stuck_after": 30},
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
- `quiet_after` / `stuck_after` (optional): idle minutes before this step
  turns yellow / red ([below](#idle-alerts-quiet-and-stuck)).
- A broken flow or regex is skipped and listed in **⚙ Flows**; the rest keep
  working.

From a terminal: `hermes config set plugins.entries.workboard.settings.flows
'<json>'`, or edit it in Settings.

### Idle alerts: quiet and stuck

"Idle" = no new line in the agent's transcript. A running agent is:

| State | Looks like | When |
|---|---|---|
| active | green dot | idle less than the step's `quiet_after` |
| waiting | `waiting` chip | its current tool call is a known long wait (see above) |
| quiet | yellow edge, `quiet 18m`, yellow badge | idle at least `quiet_after` |
| stuck | red edge, `stuck? 47m`, red badge, counted in "need a look" | idle at least `stuck_after` |

- Each step's `quiet_after` / `stuck_after` win; a step without them uses the
  settings **Yellow "quiet" after** (15) and **Red "stuck?" after** (45). The
  Other agents flow always uses the settings.
- `null` or `0` = that alarm never fires in this step. Set both to `null` on
  steps that wait on people (In review, Waiting on author) so they never
  alarm. A step can set just one; the other comes from the settings.
- `quiet_after` must be less than `stuck_after`. If both are set on a step and
  they aren't, the step keeps only the red alarm and **⚙ Flows** lists the
  error. An inherited quiet that isn't below the step's stuck is dropped
  quietly.
- The built-in Code flow uses Coding 15/30, Self review 20/45, Waiting on CI
  40/75, Fixing PR comments 15/30, and no alarms for Queued, In review and
  Done.
- **Upgrading from 0.2.0:** if you set the old "Flag an agent after (minutes
  idle)" (`agent_stale_minutes`) and not the new red setting, its value is
  used as the red threshold (and yellow is skipped when the quiet minutes
  aren't below it). Set the new settings to stop using it.

### Interrupted runs

Hermes marks an agent's transcript "running" when it starts and only updates
it when the batch finishes normally. If the app or gateway restarts mid-run,
the agent dies but its transcript stays "running" forever. Workboard shows
such runs **gray**: an `interrupted` chip, a gray edge, a muted card in the
step where it stopped, and a gray `🤖 interrupted · <step>` badge (hidden as
soon as the card has a newer run). They never count as "need a look", never
turn quiet or stuck, and leave after **Keep finished agents for**.

A "running" run is interrupted when:

1. its transcript went quiet **before the gateway process started** and it
   isn't one of that process's live agents (read from Hermes's subagent
   registry, matched by delegation id + task index or goal), or
2. it has been silent longer than `agent_dead_hours` (default 6, 0 = off),
   whichever process ran it, or
3. Hermes itself recorded it as `interrupted`.

Limits: rule 1 needs the panel backend to run inside the gateway
(`plugins.isolation: in_process`, Hermes's default); with `isolation: host`
only rules 2 and 3 apply. If the registry can't be read (a future Hermes
renames it), rule 1 uses the start time alone. Agents run by *another*
process (a CLI chat, a separate gateway) aren't in this gateway's registry:
one that has been silent since before this gateway started (e.g. sleeping
through a long wait) is shown as interrupted until it writes again.

### Resumed agents and earlier runs

When the parent chat re-dispatches an agent after a restart, the new task
often has no ticket key: *"The desktop app is back. Resume from
~/scratch/resume-2185.md"* or *"... ~/code/wt-2185 has 4 uncommitted
files"*. The card key is found, in this order:

1. the key the agent passed to `agent_stage` itself,
2. **key hints** (`key_hints`): regexes whose group 1 is a card number (or a
   whole key). A bare number takes the key prefix of other agents with that
   number: `2185` + an `ABC-2185` agent = `ABC-2185` (no other agent, or two
   different prefixes, = no key, and the next rule applies). Hints go before
   the key pattern because resume tasks name their work path (`wt-2206`) but
   often mention another ticket first (*"your base, ABC-2205"*),
3. the card key pattern in its task (the first match),
4. `#<PR>` in the task. If exactly one agent with a card key worked on that
   PR (it shows in its tool calls or task), the run joins that card
   (*"PR #620 is pushed, finish up"* joins the `ABC-2205` agent that opened
   #620),
5. else a short title (not a card key; such agents are never grouped).

Agents with the same card key are grouped: the card, its badge and the
Agents tab show the newest run that wasn't interrupted (else the newest), and
its details list **Earlier runs** with start time, state and last step.
"N agents running" still counts every run that is really running.

Example `key_hints` (Settings or `hermes config set
plugins.entries.workboard.settings.key_hints '<json>'`):

```json
["\\bresume-(\\d+)", "\\bwt-(\\d+)", "tickets/([a-z]+-\\d+)"]
```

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
