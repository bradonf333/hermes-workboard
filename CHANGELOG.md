# Changelog

All notable changes to Workboard for Hermes. Newest on top.

## 0.4.2 (2026-12-05)

- **Fix: agent cards showed a PR that wasn't theirs.** The PR chip took any
  PR link or `PR #N` in a run's transcript, so builders whose brief cited a
  spec PR (`Spec: ... (PR #592, merged)`) showed `PR #592`. A run with a card
  key now only shows a PR that belongs to its card: (1) the PR the agent
  reported with `agent_stage` (new optional `pr` argument, or `PR #N` in the
  note), (2) with PR lookups on, a PR whose title has the card key (one the
  run opened beats one it only mentioned, then the highest number), (3) a PR
  the run opened (`gh pr create` output), unless its title names another
  card. Otherwise no PR.
- The same rule feeds superseding and `#<PR>` linking: a PR merely mentioned
  in a run's brief no longer supersedes that card's dead run or pulls a
  `#<PR>` helper run onto it.
- `agent_stage` takes an optional `pr` (`42`, `#42` or the PR link); it
  carries over to later reports. A bare `#42` in a note doesn't count.
- Unchanged: runs known only by `#<PR>` and unkeyed runs keep the PR from
  their goal or transcript; file jobs take theirs from the file name. PR
  lookups for a run are bounded (its own PRs, else its 3 highest mentions).

## 0.4.1 (2026-12-04)

- **Queue sources** (new setting `queue_sources`, default empty = off): a
  JSON file listing work waiting to start (`{"updated", "items": [{"key",
  "title", "epic", "points", "waiting_on": ["#620", "ABC-12"]}]}`, in start
  order) shows as cards in the flow step you pick (e.g. Queued), in file
  order: the key (linked to your tracker), title, epic, points, and either a
  green `ready` chip or `waiting on #620, #613` with links. With
  `gray_while_pr_open` (and `pr_lookup: gh`), an item is gray while a PR it
  waits on is still open; a failed lookup never grays it.
- An item disappears from the queue once an agent or job that isn't
  interrupted (running, or finished within the window) has its key.
- Fix (job sources): a `process_pattern`'s `{pr}` could match the PR number
  inside another job's hash or timestamp (`577` in `…f577a…`), so a finished
  PR looked running. `{pr}` now only matches as a separate word.
- The header adds `· N queued`. The file is re-read whenever the agents
  refresh (cached by modification time). A missing or broken file shows a
  small "queue file unreadable" note in its column and in **⚙ Flows**; bad
  items are skipped and counted.

## 0.4.0 (2026-12-04)

- **Dead runs step aside.** An interrupted run no longer lingers on its card
  once the work went on: when a newer run exists for the same card (running
  or finished) it's just an earlier run, labelled `superseded`; when it's the
  card's latest run but the card's PR is **open or merged**, it moves to Done,
  gray, as `superseded · PR #620 open`. It stays a gray `interrupted` card
  only when it's the latest run and no open/merged PR exists (a PR closed
  without merging doesn't count), so real stopped work still stands out. A
  running run always wins its card, even over a newer dead one.
- **PR titles name cards.** With PR lookups on, a run or job known only by
  `#<PR>` joins the card whose key is in the PR's title (`ABC-2205: ...`),
  which settles PRs that several agents touched. The PR chip links to the PR.
- **PR lookups** (new setting `pr_lookup`: `off` | `gh`, default off): `gh pr
  view <n> --repo <owner/repo> --json state,title,url` with a 6-second
  timeout, in a background thread, cached in the plugin's data folder (5
  minutes for open PRs, an hour for merged/closed, a minute after a failure).
  A failed lookup just means "unknown"; the page never waits on GitHub. The
  repository comes from PR links and `gh --repo` in the agents' transcripts,
  else the new `pr_repo` setting.
- **File job sources** (new setting `job_sources`, default empty = off):
  external jobs that leave files in a folder (a lock while running, a
  one-line status, a log per job), e.g. a bot that fixes PR review comments,
  show as cards: `PR #N`, the job kind, `started 12m ago`, the last log line,
  a link to the PR. Running jobs sit in the flow step the source names and
  count in "N agents running"; finished ones go to Done (failed when their
  result says so); a job that died (no lock held, no process, no result) is
  gray `interrupted`. Locks are checked read-only (`/proc/locks` on Linux, or
  just "the file exists"), plus an optional process pattern. Jobs get the
  same quiet/stuck alarms, newest-run-per-card grouping and PR-title cards as
  agents. **⚙ Flows** lists every source with its counts and errors; a broken
  source never hides the others.
- Header: superseded runs never count as interrupted.

## 0.3.1 (2026-12-04)

- **Interrupted runs.** When the Hermes app or gateway restarts mid-run, Hermes
  leaves the agent's transcript marked "running" forever, so it used to show
  red "stuck?" on its card. Workboard now spots those runs and shows them
  **gray** as `interrupted` (gray edge, muted card, gray `🤖 interrupted ·
  <step>` badge), in the step where they stopped. They never count as "need a
  look", never get quiet/stuck alarms, and leave after the finished window.
  How it decides: a "running" run is interrupted when its transcript went
  quiet before the current gateway process started and it isn't one of that
  process's live agents (Hermes's subagent registry), or when it has been
  silent longer than the new **Treat silent "running" agents as interrupted
  after (hours)** setting (`agent_dead_hours`, default 6; catches runs from
  other processes, e.g. a reboot). Runs Hermes itself marks `interrupted` are
  gray too instead of red.
- **Newest run wins per card.** Agents are grouped by card key: the card, its
  badge and the Agents tab show only the newest run that wasn't interrupted
  (else the newest one). The agent's details list **Earlier runs** (start
  time, state, last step), and the card says `+N earlier`.
- **Resumed agents find their card.** An agent re-dispatched after a restart
  often has no ticket key in its task ("Resume from resume-2185.md", "work in
  wt-2185"). The new **Key hints** setting (`key_hints`, default
  `\bresume-(\d+)` and `\bwt-(\d+)`) finds the number, and a bare number
  takes the key prefix of other agents with that number (2185 + an ABC-2185
  agent = ABC-2185). A resolved hint beats the first key in the task (resume
  tasks often mention their base ticket first); a key the agent passes to
  `agent_stage` always wins. A run known only by `#<PR>` joins the card of the
  one agent that worked on that PR.
- The header adds a muted "· K interrupted"; "N agents running" and "M need a
  look" never include interrupted runs.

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
