# Changelog

All notable changes to Workboard for Hermes. Newest on top.

## 0.3.0 (2026-12-04)

- **Two-level idle alerts.** A quiet agent now turns **yellow** first
  (`quiet 18m` chip, yellow card edge, yellow badge on the Board) and only
  later **red** (`stuck? 47m`, red edge, red badge). Known long waits still
  show as waiting, and only time past a wait's own duration counts.
- **Per-step thresholds.** Each flow step can set `quiet_after` and
  `stuck_after` (minutes; `null` or `0` = never, for steps that wait on people
  such as In review). Steps without them use two new settings: **Yellow
  "quiet" after** (default 15) and **Red "stuck?" after** (default 45).
  `quiet_after` must be less than `stuck_after`; mistakes show in **⚙ Flows**.
- The built-in Code flow ships per-step values: Coding 15/30, Self review
  20/45, Waiting on CI 40/75, Fixing PR comments 15/30; Queued, In review and
  Done never alarm.
- The header's "M need a look" counts only red (stuck or failed) agents, with
  "· K quiet" in muted text.
- The agent drawer shows the step's thresholds ("quiet after 40m · stuck after
  1h 15m") and the current state; **⚙ Flows** shows quiet/stuck per step, and
  **Copy as JSON** keeps them.
- Upgrading: the 0.2.0 setting "Flag an agent after (minutes idle)" still
  works as the red threshold if you set it and not the new one.

## 0.2.0 (2026-12-04)

- **Agents tab** (read-only): what Hermes's delegated agents are doing, as cards
  in the steps of your flow. Each card shows the ticket key, time in the step,
  the last tool call, a PR chip, "CI running", and "stuck? 20m idle" when an
  agent goes quiet (known long waits like `sleep`, process waits and
  `gh run watch` show as waiting instead). Click a card for its step timeline
  and recent actions. Nothing on the page can stop or steer an agent.
- **Agent badges on the Board**: a Jira card an agent is working on shows
  "🤖 <step> · <time>" (red when stuck, "agent finished" for a while after).
- **Flows you define**: a JSON setting with your own flows (steps, key
  patterns, optional regex hints). The built-in default is one generic Code
  flow; anything unmatched lands in a Running / Done flow. **⚙ Flows** shows
  what's active.
- **`agent_stage` tool**: delegated agents report their current step; the
  report is matched to the exact agent that called it.
- Header shows "N agents running · M need a look"; a one-time What's new
  banner; a "Panel update needed" note when the gateway runs a newer version.
- New settings (all with safe defaults): Agents tab, Agent badges, Flows, idle
  minutes, finished-agent hours, refresh seconds, card key pattern.

## 0.1.0 (2026-11-24)

- First release: your Jira board inside Hermes Desktop.
- **Board view**: the board's own columns and status mapping, your tickets in
  its open sprints, Done limited to the last N days (default 7).
- **Focus view**: what's in flight, an activity feed (column moves from Jira's
  history plus notes the agent left), and a compact rest-of-board.
- Asana tasks under both views (optional).
- Ticket drawer with description, subtasks and comments.
- Agent tools: `workboard_board` (read the board) and `workboard_note` (leave
  "built, PR #212 open" on a card).
