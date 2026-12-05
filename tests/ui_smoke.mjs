// UI smoke test: renders desktop/plugin.js in jsdom with React, a stub SDK and a fake backend.
//   node tests/ui_smoke.mjs <path-to-node_modules-with-react-react-dom-jsdom>
import { readFileSync, writeFileSync, mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, dirname, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { createRequire } from 'node:module'

const here = dirname(fileURLToPath(import.meta.url))
const nm = resolve(process.argv[2])
const req = createRequire(join(nm, '..', 'x.js'))
const { JSDOM } = req('jsdom')
const dom = new JSDOM('<!doctype html><div id="root" style="height:800px"></div>', { pretendToBeVisual: true })
Object.assign(globalThis, { window: dom.window, document: dom.window.document,
  HTMLElement: dom.window.HTMLElement, Node: dom.window.Node, getComputedStyle: dom.window.getComputedStyle,
  IS_REACT_ACT_ENVIRONMENT: true })
// Capture intervals so polling can be driven (and checked) without waiting.
const timers = new Map()
let timerId = 0
globalThis.setInterval = (fn, ms) => { timers.set(++timerId, { fn, ms }); return timerId }
globalThis.clearInterval = id => { timers.delete(id) }
dom.window.setInterval = globalThis.setInterval
dom.window.clearInterval = globalThis.clearInterval
let hidden = false
Object.defineProperty(dom.window.document, 'visibilityState', { configurable: true, get: () => (hidden ? 'hidden' : 'visible') })
const copied = []
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { userAgent: 'node', clipboard: { writeText: async t => { copied.push(t) } } } })
const agentTimers = () => [...timers.values()].filter(t => t.ms === 15000)
const React = req('react')
const { createRoot } = req('react-dom/client')
const { act } = React

const notes = []
globalThis.__sdk = {
  Button: ({ children, onClick, title }) => React.createElement('button', { onClick, title }, children),
  Input: props => React.createElement('input', props),
  Codicon: ({ name }) => React.createElement('i', { 'data-icon': name }),
  PALETTE_AREA: 'palette', ROUTES_AREA: 'routes', SIDEBAR_NAV_AREA: 'sidebar.nav',
  host: { navigate: p => notes.push(['nav', p]), notify: n => notes.push(['notify', n.kind, n.message]), onEvent: () => () => {} }
}
const tmp = mkdtempSync(join(tmpdir(), 'wb-ui-'))
const src = readFileSync(join(here, '..', 'desktop', 'plugin.js'), 'utf8')
  .replace(/import \{([^}]+)\} from '@hermes\/plugin-sdk'/, 'const {$1} = globalThis.__sdk')
  .replace(/from 'react\/jsx-runtime'/, `from '${pathToFileURL(req.resolve('react/jsx-runtime')).href}'`)
  .replace(/from 'react'/, `from '${pathToFileURL(req.resolve('react')).href}'`)
writeFileSync(join(tmp, 'plugin.mjs'), src)
const plugin = (await import(pathToFileURL(join(tmp, 'plugin.mjs')).href)).default

// ---- fake backend
const iso = (minsAgo) => new Date(Date.now() - minsAgo * 60000).toISOString()
const state = { jira: false, asana: true, agents: true, badges: true, agentsFail: false, noAgents: false, dupes: false, version: '0.4.2' }
const steps = ids => ids.map(([id, label]) => ({ id, label }))
const CODE_TH = { queued: [null, null], coding: [15, 30], self_review: [20, 45], ci: [40, 75], in_review: [null, null], fixing: [15, 30], done: [null, null] }
const CODE = steps([['queued', 'Queued'], ['coding', 'Coding'], ['self_review', 'Self review'], ['ci', 'Waiting on CI'], ['in_review', 'In review'], ['fixing', 'Fixing PR comments'], ['done', 'Done']])
  .map(s => ({ ...s, quiet_after: CODE_TH[s.id][0], stuck_after: CODE_TH[s.id][1], quiet_custom: true, stuck_custom: true }))
const timeline = (flowSteps, cur) => flowSteps.map((s, i) => ({ ...s, state: i < flowSteps.findIndex(x => x.id === cur) ? 'done' : s.id === cur ? 'current' : 'todo' }))
const agent = (id, key, stage, extra = {}) => {
  const fl = extra.flow === 'rev' ? REV : CODE
  return { id, key, title: `${key} work`, goal: `Build ${key}: the full goal text`, status: 'running', finished: false, failed: false, flow: extra.flow || 'code', flow_label: extra.flow === 'rev' ? 'Reviews' : 'Code',
    stage, stage_label: fl.find(s => s.id === stage).label, stage_source: 'reported', note: '', started: iso(90), last_activity: iso(1), running_min: 90, stage_min: 28, idle_min: 1,
    state: 'active', stale: false, quiet: false, waiting: false, quiet_after: (CODE_TH[stage] || [15, 45])[0], stuck_after: (CODE_TH[stage] || [15, 45])[1],
    ci: false, pr: null, last_action: 'terminal(npm test)',
    actions: [{ at: '2026-12-04T12:58:00', text: 'terminal(npm test)' }, { at: '2026-12-04T12:50:00', text: 'read_file(src/a.ts)' }], timeline: timeline(fl, stage), ...extra }
}
const REV = steps([['reading', 'Reading'], ['testing', 'Testing'], ['done', 'Done']])
const agentsData = () => ({
  enabled: true, badges: state.badges, poll_seconds: 15, quiet_minutes: 15, stuck_minutes: 45, stale_minutes: 45, finished_hours: 12, errors: [],
  flow_errors: ["flow 'x' step 'a': quiet_after (30) must be less than stuck_after (30); quiet ignored"],
  pr_lookup: 'gh', jobs_running: 1,
  queue: state.noAgents ? [] : [
    { source: 'next', flow: 'code', stage: 'queued', order: 1, key: 'ABC-15', key_url: 'https://j/browse/ABC-15', title: 'Calls list', epic: 'Calls UI', points: 3, waiting_on: [], ready: true, gray: false },
    { source: 'next', flow: 'code', stage: 'queued', order: 0, key: 'ABC-12', key_url: 'https://j/browse/ABC-12', title: 'Bid logic', epic: 'Bidding', points: 3, ready: false, gray: true,
      waiting_on: [{ kind: 'pr', label: '#620', url: 'https://github.com/o/r/pull/620', state: 'OPEN' }, { kind: 'pr', label: '#613', url: 'https://github.com/o/r/pull/613', state: 'MERGED' }] },
    { source: 'next', flow: 'code', stage: 'queued', order: 2, key: 'ABC-16', key_url: 'https://j/browse/ABC-16', title: 'Live calls', epic: null, points: null, ready: false, gray: false,
      waiting_on: [{ kind: 'key', label: 'ABC-15', url: 'https://j/browse/ABC-15' }] }],
  queued: state.noAgents ? 0 : 3,
  queue_sources: [{ id: 'next', label: 'Next up', flow: 'code', stage: 'queued', path: '/home/u/queue.json', items: 4, shown: 3, skipped: 1, updated: iso(30), error: null },
    { id: 'old', label: 'Old queue', flow: 'code', stage: 'queued', path: '/nowhere.json', items: 0, shown: 0, skipped: 0, updated: null, error: 'queue file unreadable: not found' }],
  job_sources: [{ id: 'fixer', label: 'PR fixer', dir: '/home/u/fixer/results', stage: 'fixing', log_glob: '*.job.log', lock_glob: 'app-stack-*.lock', status_glob: 'app-stack-*.status', lock_check: 'held', process_pattern: 'fixer\\.py.*{pr}', running: 1, jobs: 3, error: null },
    { id: 'gone', label: 'Old jobs', dir: '/nowhere', stage: null, log_glob: '*.log', lock_glob: null, status_glob: null, lock_check: 'held', process_pattern: null, running: 0, jobs: 0, error: 'folder not found: /nowhere' }],
  source_errors: ["job source 'gone': folder not found: /nowhere", "job source 'x': bad log_regex '(['"],
  flows: [{ id: 'code', label: 'Code', match: ['*'], stages: CODE.map(s => (s.id === 'ci' ? { ...s, hints: ['gh pr checks'] } : s)) }, { id: 'rev', label: 'Reviews', match: ['RV-*'], stages: REV.map(s => ({ ...s, quiet_after: 15, stuck_after: 45, quiet_custom: false, stuck_custom: false })) }, { id: 'default', label: 'Other agents', match: ['*'], stages: steps([['running', 'Running'], ['done', 'Done']]).map(s => ({ ...s, quiet_after: 15, stuck_after: 45 })) }],
  agents: state.noAgents ? [] : [
    ...(state.dupes ? [agent('d12:0', 'ABC-2', 'fixing', { finished: true, interrupted: true, status: 'interrupted', state: 'interrupted', started: iso(5) })] : []),
    // newest run on ABC-2; the gateway folds the older ones into earlier_runs (newest first)
    agent('d1:0', 'ABC-2', 'coding', { ci: false, earlier_runs: [
      { id: 'd8:0', started: '2026-12-04T13:02:56', state: 'superseded', status: 'interrupted', stage: 'self_review', stage_label: 'Self review', finished_at: '2026-12-04T13:48:24', running_min: 45 },
      { id: 'd6:0', started: '2026-12-04T09:10:00', state: 'finished', status: 'completed', stage: 'done', stage_label: 'Done', finished_at: '2026-12-04T10:00:00', running_min: 50 }] }),
    // an older gateway (or a race) may still send a newer interrupted duplicate: the badge must ignore it
    ...(state.dupes ? [agent('d11:0', 'ABC-2', 'fixing', { finished: true, interrupted: true, status: 'interrupted', state: 'interrupted', started: iso(10) })] : []),
    agent('d2:0', 'ABC-3', 'self_review', { state: 'stuck', stale: true, idle_min: 69, stage_min: 45, pr: '#620', stage_source: 'hint' }),
    agent('d7:0', 'ABC-4', 'fixing', { state: 'quiet', quiet: true, idle_min: 18, stage_min: 25 }),
    agent('d3:0', 'ABC-5', 'done', { finished: true, status: 'completed', pr: '#616', pr_source: 'created' }),
    agent('d4:0', 'RV-1', 'reading', { flow: 'rev' }),
    agent('d5:0', 'ABC-9', 'ci', { ci: true, pr: '#619', state: 'waiting', waiting: true }),
    // a run that died with a restart and was never resumed
    agent('d10:0', 'ABC-6', 'self_review', { finished: true, interrupted: true, status: 'interrupted', state: 'interrupted', idle_min: 52, last_activity: iso(52), finished_at: iso(52) }),
    // a file-source job (an external PR-fix bot) on its card, found via the PR's title
    agent('job:fixer:app-620-abc-conflict-1.job.log', 'ABC-7', 'fixing', { title: 'PR #620 · conflict', goal: 'PR fixer: conflict job on PR #620 (app-620-abc-conflict-1.job.log)', key_source: 'pr-title',
      pr: '#620', pr_url: 'https://github.com/o/r/pull/620', stage_source: 'source', started: iso(12), stage_min: 12, running_min: 12, last_action: 'agent running', state: 'waiting', waiting: true,
      actions: [{ at: '2026-12-04T13:10:00', text: 'agent running' }, { at: '2026-12-04T13:00:00', text: 'preparing clone + deps' }],
      job: { source: 'fixer', source_label: 'PR fixer', kind: 'conflict', kind_label: 'conflict', log: 'app-620-abc-conflict-1.job.log', status_text: '#620: agent running' } }),
    // a dead run whose card's PR got merged: gray, in Done
    agent('d13:0', 'ABC-8', 'done', { finished: true, interrupted: true, status: 'interrupted', state: 'superseded', superseded: true, superseded_by: 'PR #621 merged', pr: '#621', pr_url: 'https://github.com/o/r/pull/621', last_activity: iso(200) })
  ],
  running: state.noAgents ? 0 : 6, need_look: state.noAgents ? 0 : 1, quiet_count: state.noAgents ? 0 : 1, interrupted_count: state.noAgents ? 0 : 1
})
const card = (key, title, column, extra = {}) => ({ key, title, column, status: column, type: 'Story', priority: 'Major', points: 3, epic: 'Platform — core', sprint: 'S24', done: column === 'Done', url: `https://j/browse/${key}`, ...extra })
const board = {
  board: { id: 38, name: 'Team Board' }, columns: ['To Do', 'In Progress', 'Code Review', 'QA', 'Done'], done_days: 7, only_mine: true, fetched_at: iso(0),
  cards: [card('ABC-1', 'Plan the thing', 'To Do'), card('ABC-6', 'Thing whose agent died', 'To Do'), card('ABC-3', 'Review the thing', 'Code Review'), card('ABC-2', 'Build the thing', 'In Progress', { note: { text: 'built, PR #212 open', by: 'Hermes', at: iso(5) } }), card('ABC-7', 'Inbound ping endpoint', 'In Progress'), card('ABC-4', 'Bug in QA', 'QA', { type: 'Bug' }), card('ABC-5', 'Shipped thing', 'Done'), card('ABC-8', 'Merged thing', 'Done'),
    ...Array.from({ length: 12 }, (_, i) => card(`ABC-${100 + i}`, `QA item ${i}`, 'QA'))]
}
const calls = []
const storage = new Map()
const ctx = {
  storage: { get: (k, d) => (storage.has(k) ? storage.get(k) : d), set: (k, v) => storage.set(k, v) },
  os: { openExternal: async url => (calls.push(['open', url]), true) },
  registerMany: cs => (ctx.contribs = cs),
  rest: async (path, opts = {}) => {
    const method = opts.method || 'GET'
    calls.push([method, path])
    const p = path.split('?')[0]
    if (p === '/status') return { jira: state.jira, asana: state.asana, agents: state.agents, version: state.version }
    if (p === '/agents') { if (state.agentsFail) throw new Error('{"detail":"transcripts unreadable"}'); return agentsData() }
    if (p === '/board') return board
    if (p === '/activity') return { events: [{ key: 'ABC-3', title: 'Review the thing', kind: 'move', by: 'Bradon', column: 'Code Review', to: 'Code Review', at: iso(30) },
      { key: 'ABC-2', title: 'Build the thing', kind: 'note', by: 'Hermes', text: 'built, PR #212 open', at: iso(5) }] }
    if (p === '/asana') return { configured: state.asana, tasks: [{ gid: '11', title: 'Asana task', project: 'Proj', due: '2000-01-01', overdue: true, url: 'https://a/11' }] }
    if (p.startsWith('/ticket/')) return { key: 'ABC-2', title: 'Build the thing', status: 'In Progress', description: 'Desc here', comments: [{ author: 'Sam', at: iso(60), body: 'lgtm' }], subtasks: [], note: { text: 'built, PR #212 open', by: 'Hermes', at: iso(5) }, url: 'https://j/browse/ABC-2' }
    if (p.startsWith('/asana/')) return { gid: '11', title: 'Asana task', description: 'asana desc', comments: [], url: 'https://a/11' }
    if (p.startsWith('/note/') && method === 'DELETE') return { cleared: true }
    throw new Error(`unexpected ${method} ${path}`)
  }
}
plugin.register(ctx)

let failures = 0
const check = (cond, msg) => { console.log(`${cond ? 'PASS' : 'FAIL'} ${msg}`); if (!cond) failures++ }
const text = () => document.body.textContent
const flush = async () => { for (let i = 0; i < 6; i++) await act(async () => { await new Promise(r => setTimeout(r, 5)) }) }
const byText = (sel, t) => [...document.querySelectorAll(sel)].find(el => el.textContent.trim() === t)
const click = async el => { await act(async () => el.dispatchEvent(new window.MouseEvent('click', { bubbles: true }))); await flush() }
const type = async (el, v) => {
  Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set.call(el, v)
  await act(async () => el.dispatchEvent(new window.Event('input', { bubbles: true })))
  await flush()
}
const errors = []
console.error = (...a) => { errors.push(a.join(' ')) }
const cardsIn = col => [...document.querySelectorAll(`[data-column="${col}"] [data-card]`)].map(e => e.getAttribute('data-card'))

const page = ctx.contribs.find(c => c.area === 'routes')
const nav = ctx.contribs.find(c => c.area === 'sidebar.nav')
check(page?.data.path === '/workboard' && nav?.data.label === 'Workboard', 'registers a page + sidebar link')

const root = createRoot(document.getElementById('root'))
await act(async () => root.render(page.render()))
await flush()
check(text().includes('Connect Jira'), 'no Jira -> setup screen')
check(storage.get('seenVersion') === '0.4.2', 'fresh install: What\'s new marked as seen')
await click(byText('button', 'Show agents'))
check(document.querySelector('[data-agents-view]') && document.querySelectorAll('[data-stage]').length === 7, 'Agents tab works without Jira')
await click(document.querySelector('[data-tab="board"]'))
check(text().includes('Connect Jira'), 'back to setup from the Board tab')
await click(byText('button', 'Open plugin settings'))
check(notes.some(n => n[0] === 'nav' && n[1].includes('plugin=workboard')), 'setup opens plugin settings')

state.jira = true
await click(byText('button', 'Check again'))
check(text().includes('Team Board') && text().includes('20 tickets'), 'header shows board + count')
check(document.querySelectorAll('[data-column]').length === 5, 'Board view: one column per board column')
check(cardsIn('To Do').join() === 'ABC-1,ABC-6' && cardsIn('Code Review').join() === 'ABC-3' && cardsIn('QA').length === 13, 'cards land in their columns')
check(text().includes('last 7 days'), 'Done column says how far back it goes')
check(document.querySelector('[data-note="ABC-2"]')?.textContent.includes('built, PR #212 open'), 'agent note shows on the card')
check(document.querySelector('[data-asana="11"]') && text().includes('ASANA'), 'Asana tasks shown under the board')
check(storage.get('view') === 'board', 'Board view remembered')

// agent badges (mockup E) + header
const badge = k => document.querySelector(`[data-card="${k}"] [data-agent-badge]`)
check(badge('ABC-2')?.textContent === '🤖 Coding · 28m', `running agent badge on its card (${badge('ABC-2')?.textContent})`)
check(badge('ABC-3')?.textContent === '🤖 Self review · 45m · stuck? 1h 9m' && badge('ABC-3').getAttribute('data-tone') === 'bad', `stuck agent badge is red with idle time (${badge('ABC-3')?.textContent})`)
check(badge('ABC-4')?.textContent === '🤖 Fixing PR comments · 25m · quiet 18m' && badge('ABC-4').getAttribute('data-tone') === 'quiet', `quiet agent badge is yellow (${badge('ABC-4')?.textContent})`)
check(badge('ABC-2')?.getAttribute('data-tone') === 'run' && badge('ABC-5')?.getAttribute('data-tone') === 'ok', 'badge tones: running / finished')
check(badge('ABC-5')?.textContent === '🤖 agent finished · PR #616', 'finished agent badge')
check(!badge('ABC-1'), 'no badge without a matching agent')
check(badge('ABC-6')?.textContent === '🤖 interrupted · Self review' && badge('ABC-6').getAttribute('data-tone') === 'off', `interrupted-only card: gray "interrupted · <step>" badge (${badge('ABC-6')?.textContent})`)
check(badge('ABC-7')?.textContent === '🤖 Fixing PR comments · conflict · 12m' && badge('ABC-7').getAttribute('data-tone') === 'run', `job badge: step + kind + time (${badge('ABC-7')?.textContent})`)
check(badge('ABC-8')?.textContent === '🤖 superseded · PR #621 merged' && badge('ABC-8').getAttribute('data-tone') === 'off', `superseded badge is gray with the PR (${badge('ABC-8')?.textContent})`)
check(document.querySelector('[data-agents-summary]')?.textContent === '6 agents running · 1 needs a look', `header counts only stuck agents (${document.querySelector('[data-agents-summary]')?.textContent})`)
check(document.querySelector('[data-queued-count]')?.textContent === '· 3 queued', `header: queued count next to running (${document.querySelector('[data-queued-count]')?.textContent})`)
check(document.querySelector('[data-quiet-count]')?.textContent === '· 1 quiet', 'header: quiet agents as a muted extra')
check(document.querySelector('[data-interrupted-count]')?.textContent === '· 1 interrupted', 'header: interrupted runs as a muted extra, not in "need a look"')
check(!document.querySelector('[data-whats-new]'), "no What's new banner after a fresh install")
check(agentTimers().length === 1, 'Board view polls agents (badges)')
calls.length = 0
await act(async () => agentTimers()[0].fn())
await flush()
check(calls.some(c => c[1] === '/agents'), 'agent poll tick re-reads /agents')
hidden = true
await act(async () => document.dispatchEvent(new window.Event('visibilitychange')))
check(agentTimers().length === 0, 'hidden window: polling stops')
hidden = false
await act(async () => document.dispatchEvent(new window.Event('visibilitychange')))
await flush()
check(agentTimers().length === 1, 'visible again: polling resumes')
await click(badge('ABC-3'))
check(document.querySelector('[data-agent-drawer="d2:0"]') && !document.querySelector('[data-drawer]'), 'badge click opens the agent drawer (not the ticket)')
check(document.querySelector('[data-state-chip="stuck"]')?.textContent === 'stuck? no activity 1h 9m' && text().includes('step guessed from tool calls'), 'agent drawer: stuck state + source chips')
check(document.querySelector('[data-thresholds]')?.textContent === 'Self review: quiet after 20m · stuck after 45m', `agent drawer: the step's thresholds (${document.querySelector('[data-thresholds]')?.textContent})`)
await act(async () => window.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape' })))
await flush()
check(!document.querySelector('[data-agent-drawer]'), 'Esc closes the agent drawer')

// Focus tab
await click(document.querySelector('[data-tab="focus"]'))
check(storage.get('view') === 'focus', 'Focus choice remembered')
check(agentTimers().length === 0, 'Focus view: no agent polling')
const now = [...document.querySelectorAll('[data-now] [data-card]')].map(e => e.getAttribute('data-card'))
check(now.join() === 'ABC-2,ABC-7,ABC-3', 'Focus "Now" = In Progress + Code Review')
check(document.querySelector('[data-activity]')?.textContent.includes('Hermes: built, PR #212 open') && text().includes('→ Code Review · Bradon'), 'activity feed shows notes + moves')
check(document.querySelectorAll('[data-column]').length === 3 && cardsIn('QA').length === 8 && text().includes('+5 more'), 'Focus: compact To Do / QA / Done with "+N more"')
const glow = document.querySelector('[data-now] [data-card="ABC-3"]').style.boxShadow
check(glow && glow !== 'none', 'recently moved card glows')

// back to Board
await click(document.querySelector('[data-tab="board"]'))
check(document.querySelectorAll('[data-column]').length === 5 && storage.get('view') === 'board', 'back to Board view')

// search
await type(document.querySelector('input'), 'review')
check(cardsIn('Code Review').join() === 'ABC-3' && cardsIn('To Do').length === 0, 'search filters cards')
await type(document.querySelector('input'), '')

// drawer
await click(document.querySelector('[data-card="ABC-2"]'))
check(document.querySelector('[data-drawer]') && text().includes('Desc here') && text().includes('lgtm'), 'drawer loads ticket detail + comments')
await click(byText('button', 'clear'))
check(calls.some(c => c[0] === 'DELETE' && c[1] === '/note/ABC-2') && !document.querySelector('[data-drawer-note]'), 'clearing the note calls the API')
await click(byText('button', 'Open in Jira ↗'))
check(calls.some(c => c[0] === 'open' && c[1] === 'https://j/browse/ABC-2'), 'Open in Jira opens the ticket')
await act(async () => window.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape' })))
await flush()
check(!document.querySelector('[data-drawer]'), 'Esc closes the drawer')

await click(document.querySelector('[data-asana="11"]'))
check(calls.some(c => c[1] === '/asana/11') && text().includes('asana desc'), 'Asana card opens its detail')

// refresh
calls.length = 0
await click(byText('button', 'Refresh'))
check(calls.some(c => c[1] === '/board?refresh=1'), 'Refresh bypasses the cache')

// asana collapse remembered
await click([...document.querySelectorAll('[data-asana-section] div')].find(d => d.textContent.startsWith('Asana')))
check(!document.querySelector('[data-asana="11"]') && storage.get('asanaOpen') === false, 'Asana section collapses (remembered)')

// ---- Agents tab (mockup D)
await click(document.querySelector('[data-tab="agents"]'))
check(storage.get('view') === 'agents' && agentTimers().length === 1, 'Agents tab remembered + polling')
check([...document.querySelectorAll('[data-flow-tab]')].map(e => e.textContent).join('|') === 'Code11|Reviews1', 'flow tabs with counts (empty fallback hidden)')
check([...document.querySelectorAll('[data-stage]')].map(e => e.getAttribute('data-stage')).join() === 'queued,coding,self_review,ci,in_review,fixing,done', 'columns = the flow\'s steps')
const inStage = st => [...document.querySelectorAll(`[data-stage="${st}"] [data-agent]`)].map(e => e.getAttribute('data-agent'))
check(inStage('coding').join() === 'd1:0' && inStage('self_review').join() === 'd2:0,d10:0' && inStage('done').join() === 'd3:0,d13:0' && inStage('ci').join() === 'd5:0' && inStage('fixing').join() === 'd7:0,job:fixer:app-620-abc-conflict-1.job.log', `agents land in their step; interrupted keeps its step (${inStage('self_review')})`)
const card2 = document.querySelector('[data-agent="d2:0"]')
const card7 = document.querySelector('[data-agent="d7:0"]')
const card1 = document.querySelector('[data-agent="d1:0"]')
check(card2.style.borderLeft.includes('229, 83, 75') || card2.style.borderLeft.includes('e5534b'), 'stuck agent: red left edge')
check(card7.style.borderLeft.includes('212, 160, 23') || card7.style.borderLeft.includes('d4a017'), `quiet agent: yellow left edge (${card7.style.borderLeft})`)
check(!card1.style.borderLeft.includes('212, 160, 23') && !card1.style.borderLeft.includes('229, 83, 75'), 'active agent: no alarm edge')
check(card2.getAttribute('data-state') === 'stuck' && card7.getAttribute('data-state') === 'quiet' && card1.getAttribute('data-state') === 'active' && document.querySelector('[data-agent="d5:0"]').getAttribute('data-state') === 'waiting', 'card states: stuck / quiet / active / waiting')
check(card2.querySelector('[data-dot="stuck"]') && card7.querySelector('[data-dot="quiet"]') && card1.querySelector('[data-dot="active"]'), 'dots: red stuck, yellow quiet, green active')
check(card2.querySelector('[data-stale]')?.textContent === 'stuck? 1h 9m' && card2.textContent.includes('PR #620') && !card2.querySelector('[data-quiet]'), 'stuck chip + PR chip')
check(card7.querySelector('[data-quiet]')?.textContent === 'quiet 18m' && !card7.querySelector('[data-stale]'), 'quiet chip (yellow), no stuck chip')
check(!card1.querySelector('[data-quiet]') && !card1.querySelector('[data-stale]'), 'active agent: no idle chips')
check(document.querySelector('[data-agent="d5:0"]').textContent.includes('CI running') && !document.querySelector('[data-agent="d5:0"] [data-stale]'), 'waiting agent: no stuck chip')
check(document.querySelector('[data-agent="d5:0"]').textContent.includes('CI running'), 'CI running chip')
check(document.querySelector('[data-agent="d1:0"] [data-last]')?.textContent === '› terminal(npm test)', 'last action in monospace line')
check(document.querySelector('[data-agent="d3:0"]').textContent.includes('✓ done'), 'finished agent marked done')
const card10 = document.querySelector('[data-agent="d10:0"]')
check(card10.getAttribute('data-state') === 'interrupted' && (card10.style.borderLeft.includes('139, 143, 152') || card10.style.borderLeft.includes('8b8f98')), `interrupted agent: gray left edge (${card10.style.borderLeft})`)
check(card10.style.opacity === '0.62' && card10.querySelector('[data-interrupted]')?.textContent === 'interrupted · 52m ago', `interrupted agent: muted + gray chip (${card10.querySelector('[data-interrupted]')?.textContent})`)
check(!card10.querySelector('[data-stale]') && !card10.querySelector('[data-quiet]') && !card10.querySelector('[data-dot]') && !card10.textContent.includes('✓ done'), 'interrupted agent: no alarm chips, no dot, not "done"')
const qcards = [...document.querySelectorAll('[data-stage="queued"] [data-queue-item]')]
check(qcards.map(e => e.getAttribute('data-queue-item')).join() === 'ABC-12,ABC-15,ABC-16', `queue cards in the queued column, in file order (${qcards.map(e => e.getAttribute('data-queue-item'))})`)
check(document.querySelector('[data-stage="queued"]').textContent.includes('Queued3'), 'queued column count includes queue items')
const q12 = qcards[0], q15 = qcards[1], q16 = qcards[2]
check(q12.getAttribute('data-gray') === 'yes' && q12.style.opacity === '0.55' && q15.getAttribute('data-gray') === 'no' && q15.style.opacity === '1', 'queue item gray while its PR is open')
check(q15.querySelector('[data-ready-chip]')?.textContent === 'ready' && !q12.querySelector('[data-ready-chip]') && !q15.querySelector('[data-waiting]'), 'ready chip only on items waiting on nothing')
check(q12.querySelector('[data-waiting]')?.textContent === 'waiting on #620, #613' && q16.querySelector('[data-waiting]')?.textContent === 'waiting on ABC-15', `waiting on PRs / keys (${q12.querySelector('[data-waiting]')?.textContent})`)
check(q12.querySelector('[data-epic]')?.textContent === 'Bidding' && q12.querySelector('[data-points]')?.textContent === '3' && !q16.querySelector('[data-epic]') && !q16.querySelector('[data-points]'), 'queue card: epic chip + points')
check(document.querySelector('[data-queue-note="old"]')?.textContent === 'Old queue: queue file unreadable', 'unreadable queue file: small note in its column')
calls.length = 0
await click(q12.querySelector('[data-wait-link="#620"]'))
await click(q12.querySelector('[data-key-link]'))
check(calls.some(c => c[0] === 'open' && c[1] === 'https://github.com/o/r/pull/620') && calls.some(c => c[0] === 'open' && c[1] === 'https://j/browse/ABC-12'), 'queue links: PR + key')
const job = document.querySelector('[data-agent="job:fixer:app-620-abc-conflict-1.job.log"]')
check(job.querySelector('[data-job-kind="conflict"]')?.textContent === 'conflict' && job.querySelector('[data-job-started]')?.textContent === 'started 12m ago', `job card: kind + started ago (${job.querySelector('[data-job-started]')?.textContent})`)
check(job.textContent.includes('PR #620 · conflict') && job.querySelector('[data-last]')?.textContent === '› agent running' && job.querySelector('[data-job-source]')?.textContent === 'PR fixer', 'job card: PR # + kind title, last log line, source label')
check(job.getAttribute('data-state') === 'waiting' && !job.querySelector('[data-stale]'), 'job card: long wait, no alarm')
calls.length = 0
await click(job.querySelector('[data-pr-link]'))
check(calls.some(c => c[0] === 'open' && c[1] === 'https://github.com/o/r/pull/620') && !document.querySelector('[data-agent-drawer]'), 'PR chip opens the PR (not the drawer)')
const card13 = document.querySelector('[data-agent="d13:0"]')
check(card13.getAttribute('data-state') === 'superseded' && card13.style.opacity === '0.62' && (card13.style.borderLeft.includes('139, 143, 152') || card13.style.borderLeft.includes('8b8f98')), 'superseded card: gray edge, muted, in Done')
check(card13.querySelector('[data-superseded]')?.textContent === 'superseded · PR #621 merged' && !card13.querySelector('[data-interrupted]') && !card13.textContent.includes('✓ done'), `superseded chip names the PR (${card13.querySelector('[data-superseded]')?.textContent})`)
check(card1.querySelector('[data-earlier-count]')?.textContent === '+2 earlier' && !card2.querySelector('[data-earlier-count]'), 'card says how many earlier runs it has')
await click(document.querySelector('[data-agent="d1:0"]'))
const dr = document.querySelector('[data-agent-drawer="d1:0"]')
check(dr.querySelector('[data-state-chip="active"]') && dr.querySelector('[data-thresholds]')?.textContent === 'Coding: quiet after 15m · stuck after 30m', 'drawer: active state + thresholds')
check(dr && dr.textContent.includes('Build ABC-2: the full goal text') && dr.textContent.includes('Code flow') && dr.textContent.includes('running 1h 30m'), 'drawer: goal + flow + running time')
check([...dr.querySelectorAll('[data-step]')].map(e => e.getAttribute('data-state')).join() === 'done,current,todo,todo,todo,todo,todo' && dr.querySelector('[data-state="current"]').textContent.includes('Coding · 28m'), 'drawer timeline: current step + time')
check([...dr.querySelectorAll('[data-action]')].map(e => e.textContent).join('|') === '12:58terminal(npm test)|12:50read_file(src/a.ts)', 'drawer: recent actions newest first')
check(dr.querySelector('[data-readonly-note]')?.textContent === 'Read-only. To steer or stop this agent, go back to the chat that started it.', 'drawer says it is read-only')
check(![...dr.querySelectorAll('button')].some(b => /stop|cancel|steer|kill/i.test(b.textContent)), 'drawer has no stop/steer controls')
const er = [...dr.querySelectorAll('[data-earlier-runs] [data-earlier-run]')]
check(er.map(e => `${e.getAttribute('data-earlier-run')}=${e.getAttribute('data-state')}`).join() === 'd8:0=superseded,d6:0=finished', `drawer: Earlier runs, newest first (${er.map(e => e.getAttribute('data-earlier-run'))})`)
check(er[0]?.textContent.includes('12-04 13:02') && er[0].textContent.includes('superseded') && er[0].textContent.includes('last step: Self review') && er[1]?.textContent.includes('done'), `drawer: earlier run = start time, state, last step (${er[0]?.textContent})`)
await act(async () => window.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape' })))
await flush()
await click(card7)
check(document.querySelector('[data-state-chip="quiet"]')?.textContent === 'quiet · no activity 18m', 'drawer: quiet state chip')
check(!document.querySelector('[data-earlier-runs]'), 'drawer: no Earlier runs section without earlier runs')
await act(async () => window.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape' })))
await flush()
await click(card10)
const dr10 = document.querySelector('[data-agent-drawer="d10:0"]')
check(dr10.querySelector('[data-state-chip="interrupted"]')?.textContent === 'interrupted · last activity 52m ago' && dr10.querySelector('[data-interrupted-note]') && !dr10.querySelector('[data-thresholds]'), 'drawer: interrupted state chip + explanation, no idle thresholds')
await act(async () => window.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape' })))
await flush()
await click(job)
const djob = document.querySelector('[data-agent-drawer="job:fixer:app-620-abc-conflict-1.job.log"]')
check(djob?.querySelector('[data-job-info]')?.textContent.includes('PR fixer · conflict job · started 12m ago') && djob.querySelector('[data-job-info]').textContent.includes('Status: #620: agent running') && djob.textContent.includes('app-620-abc-conflict-1.job.log'), 'job drawer: source, kind, status, log file')
check(djob.textContent.includes('step set by the PR fixer source') && djob.textContent.includes('Recent log lines') && [...djob.querySelectorAll('[data-action]')].map(e => e.textContent).join('|') === '13:10agent running|13:00preparing clone + deps', 'job drawer: step source + recent log lines newest first')
calls.length = 0
await click(djob.querySelector('[data-open-pr]'))
check(calls.some(c => c[0] === 'open' && c[1] === 'https://github.com/o/r/pull/620'), 'job drawer: Open PR')
await act(async () => window.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape' })))
await flush()
await click(card13)
const d13 = document.querySelector('[data-agent-drawer="d13:0"]')
check(d13?.querySelector('[data-state-chip="superseded"]')?.textContent === 'superseded · PR #621 merged' && d13.querySelector('[data-superseded-note]') && !d13.querySelector('[data-interrupted-note]'), 'superseded drawer: state chip + note')
await act(async () => window.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape' })))
await flush()
await click(document.querySelector('[data-flow-tab="rev"]'))
check(storage.get('agentFlow') === 'rev' && [...document.querySelectorAll('[data-stage]')].map(e => e.getAttribute('data-stage')).join() === 'reading,testing,done' && inStage('reading').join() === 'd4:0', 'switching flow tab (remembered)')

// flows panel
await click(byText('button', 'Flows'))
const fp = document.querySelector('[data-flows-panel]')
check(fp && [...fp.querySelectorAll('[data-flow]')].map(e => e.getAttribute('data-flow')).join() === 'code,rev,default', 'flows panel lists every flow')
check(fp.textContent.includes('Matches cards: RV-*') && fp.textContent.includes('gh pr checks') && fp.textContent.includes('self_review'), 'flows panel: patterns, hints, step ids')
const thr = id => fp.querySelector(`[data-flow="code"] [data-step-thresholds="${id}"]`)?.textContent
check(thr('ci') === 'quiet 40m · stuck 1h 15m' && thr('coding') === 'quiet 15m · stuck 30m' && thr('in_review') === 'no alarm', `flows panel: quiet/stuck per step (${thr('ci')} | ${thr('in_review')})`)
check(fp.querySelector('[data-flow="rev"] [data-step-thresholds="reading"]')?.textContent === 'quiet 15m · stuck 45m', 'flows panel: steps without their own use the globals')
check(fp.querySelector('[data-global-thresholds]')?.textContent.includes('quiet after 15m · stuck after 45m'), 'flows panel: global thresholds')
check(fp.querySelector('[data-flow-errors]')?.textContent.includes('quiet_after (30) must be less than stuck_after (30)'), 'flows panel: threshold config errors')
check([...fp.querySelectorAll('[data-job-source-row]')].map(e => e.getAttribute('data-job-source-row')).join() === 'fixer,gone' && fp.querySelector('[data-source-counts="fixer"]')?.textContent === '1 running · 3 recent', 'flows panel lists job sources with counts')
check(fp.querySelector('[data-job-source-row="fixer"]').textContent.includes('/home/u/fixer/results/*.job.log') && fp.querySelector('[data-job-source-row="fixer"]').textContent.includes('running → fixing'), 'flows panel: source folder, pattern, step')
check(fp.querySelector('[data-source-error="gone"]')?.textContent === 'folder not found: /nowhere' && fp.querySelector('[data-source-errors]')?.textContent.includes("bad log_regex"), 'flows panel: per-source errors + config errors')
check(fp.querySelector('[data-pr-lookup="gh"]')?.textContent.startsWith('PR lookups: gh'), 'flows panel: PR lookup mode')
check([...fp.querySelectorAll('[data-queue-source-row]')].map(e => e.getAttribute('data-queue-source-row')).join() === 'next,old' && fp.querySelector('[data-queue-counts="next"]')?.textContent === '3 shown · 4 in file', 'flows panel lists queue sources')
check(fp.querySelector('[data-queue-source-row="next"]').textContent.includes('1 bad item(s) skipped') && fp.querySelector('[data-queue-error="old"]')?.textContent === 'queue file unreadable: not found', 'flows panel: queue skipped count + unreadable note')
await click(byText('button', 'Copy as JSON'))
const cj = JSON.parse(copied.at(-1) || '[]')
const cjStep = (f, id) => cj.find(x => x.id === f)?.stages.find(x => x.id === id)
check(cjStep('code', 'ci')?.quiet_after === 40 && cjStep('code', 'ci')?.stuck_after === 75 && cjStep('code', 'in_review')?.stuck_after === null && !('quiet_after' in (cjStep('rev', 'reading') || { quiet_after: 1 })), 'Copy as JSON keeps step thresholds (only the ones set on the step)')
await click(byText('button', 'Edit in plugin settings'))
check(notes.some(n => n[0] === 'nav' && n[1].includes('plugin=workboard')), 'flows panel points to plugin settings')
await act(async () => window.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape' })))
await flush()
check(!document.querySelector('[data-flows-panel]'), 'Esc closes the flows panel')

// empty + error states
state.noAgents = true
await click(byText('button', 'Refresh'))
check(document.querySelector('[data-agents-empty]')?.textContent.includes('No agents running'), 'empty state: No agents running')
check(text().includes('0 agents running'), 'header with zero agents')
state.agentsFail = true
state.version = '0.5.0'
storage.delete('seenVersion') // an upgrader from 0.1.0 never stored one
await act(async () => root.unmount())
const root2 = createRoot(document.getElementById('root'))
await act(async () => root2.render(page.render()))
await flush()
check(document.querySelector('[data-agents-error]')?.textContent.includes("Couldn't load agents: transcripts unreadable"), 'error state when /agents fails')
check(document.querySelector('[data-panel-update]')?.textContent.includes('0.5.0'), 'panel update note when the gateway is newer')
check(document.querySelector('[data-whats-new]')?.textContent.includes('0.4.2') && document.querySelector('[data-whats-new]').textContent.includes('belongs to their card'), "What's new banner for upgraders")
await click(byText('button', 'Dismiss'))
check(!document.querySelector('[data-whats-new]') && storage.get('seenVersion') === '0.4.2', "What's new dismissed (remembered)")

// badges switched off in settings
state.agentsFail = false
state.noAgents = false
await click(document.querySelector('[data-tab="board"]'))
await act(async () => agentTimers()[0].fn())
await flush()
check(document.querySelectorAll('[data-agent-badge]').length === 7, 'badges render on the Board after the Agents tab')
state.dupes = true
await act(async () => agentTimers()[0].fn())
await flush()
check(badge('ABC-2')?.textContent === '🤖 Coding · 28m' && badge('ABC-2').getAttribute('data-tone') === 'run', `a newer interrupted run never hides the live one (${badge('ABC-2')?.textContent})`)
state.dupes = false
state.badges = false
await act(async () => agentTimers()[0].fn())
await flush()
check(document.querySelectorAll('[data-agent-badge]').length === 0 && agentTimers().length === 0, 'badges off: no badges, no agent polling on the Board')

check(errors.filter(e => !/act\(/.test(e)).length === 0, `no React errors (${errors.slice(0, 2).join(' | ')})`)
console.log(failures ? `${failures} FAILED` : 'ALL PASS')
process.exit(failures ? 1 : 0)
