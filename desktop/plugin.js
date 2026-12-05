/**
 * Workboard: your Jira board (+ Asana) as a Hermes Desktop page.
 *
 * Three views:
 *  - Board: the Jira board's own columns, your tickets in its open sprints, recent Done.
 *    Cards a delegated agent is working on carry a small agent badge.
 *  - Focus: what's in flight (In Progress / Code Review style columns), what just moved
 *    (Jira history + notes the agent left), and a compact rest-of-board.
 *  - Agents: Hermes's delegated agents as cards in the steps of your flows. Read-only:
 *    nothing here stops or steers an agent. Idle agents turn yellow ("quiet") and then
 *    red ("stuck?") after per-step thresholds from the flow config. Runs that died with a restart
 *    are gray ("interrupted"), and each card key shows only its newest run (earlier ones in the drawer).
 *    A dead run whose card's PR is open or merged is "superseded" (gray, in Done). Jobs from file job
 *    sources (e.g. a PR-fix bot) show as cards too: PR #, kind, started-ago, last log line, PR link.
 *    Queue sources add waiting work (a JSON file, in order) to a step such as Queued: ready / waiting on #PR.
 * Asana tasks sit under Board and Focus. All data comes from the gateway via ctx.rest.
 */
import { Button, Codicon, Input, PALETTE_AREA, ROUTES_AREA, SIDEBAR_NAV_AREA, host } from '@hermes/plugin-sdk'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'workboard'
const PAGE = '/workboard'
const VERSION = '0.4.2'
const CHANGELOG = 'https://github.com/bradonf333/hermes-workboard/blob/main/CHANGELOG.md'
const POLL_MS = 2 * 60 * 1000
const FRESH_MS = 24 * 60 * 60 * 1000 // notes/moves younger than this glow
const FOCUS_MORE = 8 // cards per compact column in Focus before "+N more"

let api = null

const qs = o => Object.entries(o).filter(([, v]) => v !== undefined && v !== null).map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`).join('&')
const rest = {
  get: (path, params = {}) => api.rest(Object.keys(params).length ? `${path}?${qs(params)}` : path),
  del: path => api.rest(path, { method: 'DELETE' })
}
const errText = e => {
  const s = String(e?.message || e)
  const m = s.match(/"detail"\s*:\s*"((?:[^"\\]|\\.)*)"/)
  return m ? m[1].replace(/\\"/g, '"') : s
}
const openUrl = url => (api?.os?.openExternal ? api.os.openExternal(url) : Promise.resolve(false)).then(ok => {
  if (!ok) window.open(url, '_blank', 'noopener')
})
const ago = iso => {
  const t = Date.parse(iso)
  if (!t) return ''
  const m = Math.round((Date.now() - t) / 60000)
  if (m < 1) return 'just now'
  if (m < 60) return `${m}m ago`
  const h = Math.round(m / 60)
  return h < 24 ? `${h}h ago` : `${Math.round(h / 24)}d ago`
}
const fresh = iso => Date.now() - (Date.parse(iso) || 0) < FRESH_MS
const shortEpic = e => (e || '').split(' — ')[0].split(' (')[0]
const mins = m => (m >= 60 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${m}m`)
/** Numeric semver compare: >0 when a is newer than b. */
const semver = (a, b) => {
  const pa = String(a || '').split('.').map(n => parseInt(n, 10) || 0)
  const pb = String(b || '').split('.').map(n => parseInt(n, 10) || 0)
  for (let i = 0; i < 3; i++) if ((pa[i] || 0) !== (pb[i] || 0)) return (pa[i] || 0) - (pb[i] || 0)
  return 0
}

/** Columns whose cards count as "in flight" for Focus: everything between the first and last column. */
// 5+ columns (To Do, In Progress, Code Review, QA, Done): the middle ones minus the last-but-one (QA waits on others).
const flightColumns = cols => (cols.length >= 5 ? cols.slice(1, -2) : cols.length >= 3 ? cols.slice(1, -1) : cols)

// ------------------------------------------------------------------ styles

const S = {
  muted: { color: 'var(--ui-text-tertiary)' },
  faint: { color: 'var(--ui-text-quaternary)' },
  border: '1px solid var(--ui-stroke-secondary)',
  section: { display: 'flex', alignItems: 'center', gap: 8, fontSize: 11, fontWeight: 700, letterSpacing: '.07em', textTransform: 'uppercase', color: 'var(--ui-text-tertiary)' },
  count: { background: 'var(--ui-bg-secondary)', borderRadius: 4, padding: '0 6px', fontWeight: 600, color: 'var(--ui-text-secondary)', fontSize: 11 },
  column: { flex: 1, minWidth: 220, display: 'flex', flexDirection: 'column', background: 'color-mix(in srgb, var(--ui-bg-secondary) 45%, transparent)', borderRadius: 10, padding: 8, minHeight: 0 }
}
const JIRA = '#4c7ef3'
const ASANA = '#e8628a'
const GLOW = '#2fe39a'
const RED = 'var(--ui-red, #e5534b)'
const OK = '#3fb27f'
const WARN = '#e0a63a'
// Idle alarms: tinted fills keep text readable in dark and light themes; edges/dots use the solid colour.
const QUIET = '#d4a017'
const STUCK = '#e5534b'
// Interrupted (the run died with a restart): gray and muted, never an alarm.
const GRAY = '#8b8f98'
const TINT = { quiet: 'rgba(212, 160, 23, 0.16)', stuck: 'rgba(229, 83, 75, 0.16)', ok: 'rgba(63, 178, 127, 0.14)', off: 'rgba(139, 143, 152, 0.14)' }
const MONO = 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace'
const chipStyle = tone => {
  const c = { ok: OK, warn: WARN, bad: STUCK, quiet: QUIET, acc: JIRA, off: GRAY }[tone]
  return {
    display: 'inline-flex', alignItems: 'center', gap: 4, fontSize: 10.5, padding: '1px 7px', borderRadius: 10, whiteSpace: 'nowrap',
    background: c ? `color-mix(in srgb, ${c} 17%, transparent)` : 'var(--ui-bg-secondary)', color: c ? `color-mix(in srgb, ${c} 75%, var(--ui-text-primary))` : 'var(--ui-text-tertiary)'
  }
}
const Chip = ({ tone, children, style, ...rest }) => jsx('span', { ...rest, style: { ...chipStyle(tone), ...style }, children })

function Dot({ color }) {
  return jsx('span', { style: { width: 8, height: 8, borderRadius: '50%', background: color, display: 'inline-block' } })
}

function Tabs({ value, onChange, agents }) {
  const tab = (id, label, icon) => jsxs('button', {
    onClick: () => onChange(id),
    'data-tab': id,
    style: {
      display: 'flex', alignItems: 'center', gap: 6, padding: '5px 12px', fontSize: 12, borderRadius: 6, cursor: 'pointer',
      border: 'none', background: value === id ? 'var(--ui-bg-elevated)' : 'transparent',
      color: value === id ? 'var(--ui-text-primary)' : 'var(--ui-text-tertiary)', fontWeight: value === id ? 600 : 400,
      boxShadow: value === id ? '0 1px 3px rgba(0,0,0,.25)' : 'none'
    },
    children: [jsx(Codicon, { name: icon, size: 13 }), label]
  })
  return jsxs('div', {
    style: { display: 'flex', gap: 2, padding: 2, borderRadius: 8, background: 'var(--ui-bg-secondary)' },
    children: [tab('board', 'Board', 'layout'), tab('focus', 'Focus', 'target'), agents && tab('agents', 'Agents', 'hubot')]
  })
}

// ------------------------------------------------------------------ idle state

/** 'active' | 'waiting' | 'quiet' | 'stuck' | 'finished' | 'interrupted' | 'superseded'. A 0.2.0 gateway sends only stale/waiting. */
const agentState = a => a.state || (a.finished ? 'finished' : a.stale ? 'stuck' : a.waiting ? 'waiting' : 'active')
const dotColor = st => (st === 'stuck' ? STUCK : st === 'quiet' ? QUIET : OK)
/** "quiet after 40m · stuck after 75m" for a step (null = never). */
const thresholdText = (q, s) => {
  if (q == null && s == null) return 'no idle alarm in this step'
  return [q != null ? `quiet after ${mins(q)}` : 'never quiet', s != null ? `stuck after ${mins(s)}` : 'never stuck'].join(' · ')
}
const stepThresholds = (q, s) => (q == null && s == null ? 'no alarm' : `${q != null ? `quiet ${mins(q)}` : 'no quiet'} · ${s != null ? `stuck ${mins(s)}` : 'no stuck'}`)

// ------------------------------------------------------------------ cards

function AgentBadge({ a, onOpenAgent }) {
  const st = agentState(a)
  const tone = st === 'interrupted' || st === 'superseded' ? 'off' : st === 'stuck' || a.failed ? 'bad' : st === 'quiet' ? 'quiet' : a.finished ? 'ok' : null
  const label = st === 'superseded'
    ? `superseded · ${a.superseded_by}`
    : st === 'interrupted'
    ? `interrupted · ${a.stage_label}`
    : a.job && !a.finished
    ? `${a.stage_label} · ${a.job.kind_label} · ${mins(a.stage_min)}${st === 'stuck' ? ` · stuck? ${mins(a.idle_min)}` : st === 'quiet' ? ` · quiet ${mins(a.idle_min)}` : ''}`
    : a.finished
    ? (a.failed ? `agent ${a.status}` : `agent finished${a.pr ? ` · PR ${a.pr}` : ''}`)
    : `${a.stage_label} · ${mins(a.stage_min)}${st === 'stuck' ? ` · stuck? ${mins(a.idle_min)}` : st === 'quiet' ? ` · quiet ${mins(a.idle_min)}` : st === 'waiting' ? ' · waiting' : ''}`
  return jsxs('div', {
    'data-agent-badge': a.key,
    'data-tone': tone || 'run',
    title: st === 'superseded' ? 'A run that died, no longer needed: the PR is open or merged' : st === 'interrupted' ? 'The agent stopped when Hermes restarted (read-only)' : a.job ? `${a.job.source_label} job on this ticket (read-only)` : 'Agent working on this ticket (read-only)',
    onClick: e => { e.stopPropagation(); onOpenAgent(a.id) },
    style: {
      display: 'flex', alignItems: 'center', gap: 6, marginTop: 7, padding: '3px 8px', borderRadius: 6, fontSize: 11, cursor: 'pointer',
      background: tone === 'bad' ? TINT.stuck : tone === 'quiet' ? TINT.quiet : tone === 'ok' ? TINT.ok : tone === 'off' ? TINT.off : 'var(--ui-bg-secondary)',
      color: tone === 'off' ? 'var(--ui-text-tertiary)' : 'var(--ui-text-secondary)'
    },
    children: [!a.finished && jsx(Dot, { color: dotColor(st) }), `🤖 ${label}`]
  })
}

function TicketCard({ c, onOpen, compact, recent, agent, onOpenAgent }) {
  const glow = (c.note && fresh(c.note.at)) || recent
  const bug = /bug/i.test(c.type)
  const high = /highest|high|critical|major|blocker/i.test(c.priority || '')
  return jsxs('div', {
    'data-card': c.key,
    onClick: () => onOpen({ kind: 'jira', key: c.key }),
    title: c.title,
    style: {
      background: 'var(--ui-bg-elevated)', border: S.border, borderLeft: `3px solid ${bug ? 'var(--ui-red, #e5534b)' : JIRA}`,
      borderRadius: 8, padding: compact ? '6px 9px' : '9px 10px', cursor: 'pointer', fontSize: 12.5,
      boxShadow: glow ? `0 0 0 1px ${GLOW}66, 0 0 16px ${GLOW}22` : 'none'
    },
    children: [
      jsx('div', {
        style: { color: 'var(--ui-text-primary)', lineHeight: 1.35, display: '-webkit-box', WebkitLineClamp: compact ? 1 : 3, WebkitBoxOrient: 'vertical', overflow: 'hidden' },
        children: c.title
      }),
      !compact && c.epic && jsx('span', {
        style: { display: 'inline-block', marginTop: 6, fontSize: 10.5, padding: '1px 6px', borderRadius: 4, background: `color-mix(in srgb, ${JIRA} 18%, transparent)`, color: 'var(--ui-text-secondary)', maxWidth: '100%', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' },
        children: shortEpic(c.epic)
      }),
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: 6, marginTop: compact ? 3 : 7, fontSize: 11 },
        children: [
          jsx('span', { style: { color: JIRA, fontWeight: 600, textDecoration: c.done ? 'line-through' : 'none' }, children: c.key }),
          high && jsx('span', { title: c.priority, style: { color: '#f0883e' }, children: '⇈' }),
          jsx('span', { style: { flex: 1 } }),
          c.points != null && jsx('span', { style: S.count, children: String(c.points) })
        ]
      }),
      !compact && c.note && jsx('div', { 'data-note': c.key, style: { marginTop: 6, fontSize: 11, color: GLOW }, children: `● ${c.note.text} · ${ago(c.note.at)}` }),
      !compact && agent && jsx(AgentBadge, { a: agent, onOpenAgent })
    ]
  })
}

function AsanaCard({ t, onOpen }) {
  return jsxs('div', {
    'data-asana': t.gid,
    onClick: () => onOpen({ kind: 'asana', gid: t.gid }),
    style: { background: 'var(--ui-bg-elevated)', border: S.border, borderLeft: `3px solid ${ASANA}`, borderRadius: 8, padding: '8px 10px', cursor: 'pointer', fontSize: 12.5 },
    children: [
      jsx('div', { style: { color: 'var(--ui-text-primary)', lineHeight: 1.35, display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical', overflow: 'hidden' }, children: t.title }),
      jsxs('div', {
        style: { display: 'flex', gap: 6, marginTop: 6, fontSize: 11, alignItems: 'center' },
        children: [
          jsx('span', { style: { color: ASANA, fontWeight: 600 }, children: 'ASANA' }),
          jsx('span', { style: { ...S.faint, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }, children: t.project }),
          jsx('span', { style: { flex: 1 } }),
          t.due && jsx('span', { style: { color: t.overdue ? 'var(--ui-red, #e5534b)' : 'var(--ui-text-tertiary)' }, children: t.due })
        ]
      })
    ]
  })
}

// ------------------------------------------------------------------ views

function Column({ name, cards, onOpen, recentKeys, compact, limit, sub, agentByKey, onOpenAgent }) {
  const shown = limit ? cards.slice(0, limit) : cards
  return jsxs('div', {
    'data-column': name,
    style: S.column,
    children: [
      jsxs('div', { style: { ...S.section, padding: '2px 2px 8px' }, children: [name, jsx('span', { style: S.count, children: cards.length }), sub && jsx('span', { style: { ...S.faint, fontWeight: 400, textTransform: 'none', letterSpacing: 0 }, children: sub })] }),
      jsxs('div', {
        style: { display: 'flex', flexDirection: 'column', gap: compact ? 5 : 8, overflowY: 'auto', minHeight: 0 },
        children: [
          ...shown.map(c => jsx(TicketCard, { c, onOpen, compact, recent: recentKeys.has(c.key), agent: agentByKey?.get(c.key), onOpenAgent }, c.key)),
          cards.length === 0 && jsx('div', { style: { ...S.faint, fontSize: 12, padding: 6 }, children: 'Nothing here' }),
          limit && cards.length > limit && jsx('div', { style: { ...S.faint, fontSize: 11, padding: 4 }, children: `+${cards.length - limit} more` })
        ]
      })
    ]
  })
}

function BoardView({ data, cards, onOpen, recentKeys, agentByKey, onOpenAgent }) {
  const last = data.columns[data.columns.length - 1]
  return jsx('div', {
    style: { display: 'flex', gap: 10, minHeight: 0, height: '100%', overflowX: 'auto' },
    children: data.columns.map(col => jsx(Column, {
      name: col, cards: cards.filter(c => c.column === col), onOpen, recentKeys, agentByKey, onOpenAgent,
      sub: col === last && data.done_days ? `last ${data.done_days} days` : null
    }, col))
  })
}

function ActivityFeed({ events, onOpen }) {
  return jsxs('div', {
    'data-activity': true,
    style: { background: 'color-mix(in srgb, var(--ui-bg-secondary) 45%, transparent)', borderRadius: 10, padding: '8px 12px', overflowY: 'auto', minHeight: 0 },
    children: [
      jsxs('div', { style: { ...S.section, paddingBottom: 6 }, children: [jsx(Dot, { color: GLOW }), 'Activity', jsx('span', { style: { ...S.faint, fontWeight: 400, textTransform: 'none', letterSpacing: 0 }, children: 'last 3 days' })] }),
      events.length === 0 && jsx('div', { style: { ...S.faint, fontSize: 12 }, children: 'Nothing moved lately.' }),
      ...events.map((e, i) => jsxs('div', {
        onClick: () => onOpen({ kind: 'jira', key: e.key }),
        style: { padding: '7px 0', borderBottom: S.border, cursor: 'pointer', fontSize: 12, lineHeight: 1.4 },
        children: [
          jsxs('div', { children: [
            jsx('span', { style: { color: JIRA, fontWeight: 600 }, children: e.key }), ' ',
            e.kind === 'note'
              ? jsx('span', { style: { color: GLOW }, children: `${e.by}: ${e.text}` })
              : jsx('span', { style: S.muted, children: `→ ${e.column || e.to}${e.by ? ` · ${e.by}` : ''}` })
          ] }),
          jsx('div', { style: { ...S.faint, fontSize: 11, whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }, children: `${ago(e.at)} · ${e.title}` })
        ]
      }, `${e.key}-${e.at}-${i}`))
    ]
  })
}

function FocusView({ data, cards, events, onOpen, recentKeys }) {
  const flight = flightColumns(data.columns)
  const rest = data.columns.filter(c => !flight.includes(c))
  const now = flight.flatMap(col => cards.filter(c => c.column === col))
  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', gap: 14, minHeight: 0 },
    children: [
      jsxs('div', {
        style: { display: 'flex', gap: 14, minHeight: 0 },
        children: [
          jsxs('div', {
            'data-now': true,
            style: { flex: 2, minWidth: 0 },
            children: [
              jsxs('div', { style: { ...S.section, paddingBottom: 8 }, children: ['▶ Now', jsx('span', { style: S.count, children: now.length }), jsx('span', { style: { ...S.faint, fontWeight: 400, textTransform: 'none', letterSpacing: 0 }, children: flight.join(' + ') })] }),
              jsxs('div', {
                style: { display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(260px, 1fr))', gap: 8 },
                children: [
                  ...now.map(c => jsxs('div', { children: [jsx(TicketCard, { c, onOpen, recent: recentKeys.has(c.key) }), jsx('div', { style: { ...S.faint, fontSize: 10.5, padding: '3px 2px 0' }, children: c.column })] }, c.key)),
                  now.length === 0 && jsx('div', { style: { ...S.faint, fontSize: 12 }, children: 'Nothing in flight.' })
                ]
              })
            ]
          }),
          jsx('div', { style: { flex: 1, minWidth: 260, maxHeight: 420, display: 'flex' }, children: jsx(ActivityFeed, { events, onOpen }) })
        ]
      }),
      jsx('div', {
        style: { display: 'flex', gap: 10 },
        children: rest.map(col => jsx(Column, { name: col, cards: cards.filter(c => c.column === col), onOpen, recentKeys, compact: true, limit: FOCUS_MORE }, col))
      })
    ]
  })
}

function AsanaSection({ asana, filter, onOpen }) {
  const [open, setOpen] = useState(() => api.storage.get('asanaOpen', true))
  if (!asana?.configured) return null
  const tasks = asana.tasks.filter(t => !filter || `${t.title} ${t.project}`.toLowerCase().includes(filter))
  const toggle = () => { api.storage.set('asanaOpen', !open); setOpen(!open) }
  return jsxs('div', {
    'data-asana-section': true,
    style: { marginTop: 16 },
    children: [
      jsxs('div', {
        onClick: toggle,
        style: { ...S.section, cursor: 'pointer', paddingBottom: 8 },
        children: [jsx(Codicon, { name: open ? 'chevron-down' : 'chevron-right', size: 12 }), jsx(Dot, { color: ASANA }), 'Asana', jsx('span', { style: S.count, children: tasks.length })]
      }),
      open && jsx('div', {
        style: { display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(260px, 1fr))', gap: 8 },
        children: tasks.map(t => jsx(AsanaCard, { t, onOpen }, t.gid))
      })
    ]
  })
}

// ------------------------------------------------------------------ agents (read-only)

/** Polls /agents every poll_seconds while `active` and the window is visible. */
function useAgents(active) {
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const load = useCallback(() => rest.get('/agents').then(d => { setData(d); setError(null) }, e => setError(errText(e))), [])
  const pollMs = Math.max(5, data?.poll_seconds || 15) * 1000
  useEffect(() => {
    if (!active) return
    let t = null
    const visible = () => document.visibilityState !== 'hidden'
    const start = () => { if (!t) t = setInterval(() => visible() && load(), pollMs) }
    const stop = () => { clearInterval(t); t = null }
    const onVis = () => { if (visible()) { load(); start() } else stop() }
    if (visible()) { load(); start() }
    document.addEventListener('visibilitychange', onVis)
    return () => { stop(); document.removeEventListener('visibilitychange', onVis) }
  }, [active, load, pollMs])
  return { data, error, reload: load }
}

/** Board badge source: per card key, the newest run that wasn't interrupted, else the newest one.
 * (A 0.3.1 gateway already sends one run per key; this also keeps older gateways sane.) */
const agentsByKey = agents => {
  const m = new Map()
  for (const a of agents || []) {
    const cur = m.get(a.key)
    if (!cur || (cur.interrupted && !a.interrupted) || (!!cur.interrupted === !!a.interrupted && a.started > cur.started)) m.set(a.key, a)
  }
  return m
}

/** PR chip: opens the PR when the gateway knows its URL. */
function PrChip({ a }) {
  if (!a.pr) return null
  if (!a.pr_url) return jsx(Chip, { tone: 'acc', children: `PR ${a.pr}` })
  return jsx(Chip, { tone: 'acc', 'data-pr-link': a.pr_url, title: `Open ${a.pr_url}`, style: { ...chipStyle('acc'), cursor: 'pointer', textDecoration: 'underline' }, onClick: e => { e.stopPropagation(); openUrl(a.pr_url) }, children: `PR ${a.pr} ↗` })
}

function AgentCard({ a, onOpen }) {
  const st = agentState(a)
  const off = st === 'interrupted' || st === 'superseded'
  const edge = off ? GRAY : st === 'stuck' || a.failed ? STUCK : st === 'quiet' ? QUIET : a.finished ? OK : JIRA
  return jsxs('div', {
    'data-agent': a.id,
    'data-state': st,
    onClick: () => onOpen(a.id),
    title: a.goal,
    style: { background: 'var(--ui-bg-elevated)', border: S.border, borderLeft: `3px solid ${edge}`, borderRadius: 8, padding: '8px 10px', cursor: 'pointer', fontSize: 12.5, opacity: off ? 0.62 : 1 },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: 6, fontSize: 11 },
        children: [
          !a.finished && jsx('span', { 'data-dot': st, children: jsx(Dot, { color: dotColor(st) }) }),
          jsx('span', { style: { color: off ? GRAY : JIRA, fontWeight: 600 }, children: a.key }),
          a.earlier_runs?.length > 0 && jsx('span', { 'data-earlier-count': a.earlier_runs.length, style: { ...S.faint, fontSize: 10.5 }, title: 'Earlier runs on this card (in the details)', children: `+${a.earlier_runs.length} earlier` }),
          jsx('span', { style: { flex: 1 } }),
          jsx('span', { style: S.faint, title: a.finished ? 'total running time' : 'time in this step', children: mins(a.finished ? a.running_min : a.stage_min) })
        ]
      }),
      jsx('div', { style: { color: 'var(--ui-text-primary)', lineHeight: 1.35, marginTop: 5, display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical', overflow: 'hidden' }, children: a.title }),
      a.job && jsx('div', { 'data-job-source': a.job.source, style: { ...S.faint, fontSize: 10.5, marginTop: 4 }, children: a.job.source_label }),
      a.last_action && jsx('div', { 'data-last': true, style: { fontFamily: MONO, fontSize: 11, marginTop: 6, color: 'var(--ui-text-tertiary)', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }, children: `› ${a.last_action}` }),
      jsxs('div', {
        style: { display: 'flex', flexWrap: 'wrap', gap: 4, marginTop: 6 },
        children: [
          jsx(PrChip, { a }),
          a.job && jsx(Chip, { 'data-job-kind': a.job.kind, title: `${a.job.source_label} job`, children: a.job.kind_label }),
          a.job && jsx(Chip, { 'data-job-started': true, title: a.started, children: `started ${ago(a.started)}` }),
          a.ci && jsx(Chip, { tone: 'warn', children: 'CI running' }),
          st === 'waiting' && !a.ci && jsx(Chip, { children: 'waiting' }),
          st === 'quiet' && jsx(Chip, { tone: 'quiet', 'data-quiet': true, children: `quiet ${mins(a.idle_min)}` }),
          st === 'stuck' && jsx(Chip, { tone: 'bad', 'data-stale': true, children: `stuck? ${mins(a.idle_min)}` }),
          st === 'interrupted' && jsx(Chip, { tone: 'off', 'data-interrupted': true, title: a.job ? 'The job stopped without finishing: nothing holds it and it left no result' : 'Hermes restarted (or its process ended) while this agent ran; it is not running any more', children: `interrupted · ${ago(a.last_activity)}` }),
          st === 'superseded' && jsx(Chip, { tone: 'off', 'data-superseded': true, title: 'This run died, but the work went on: the card\'s PR exists', children: `superseded · ${a.superseded_by}` }),
          a.finished && !a.failed && !off && jsx(Chip, { tone: 'ok', children: '✓ done' }),
          a.failed && jsx(Chip, { tone: 'bad', children: a.status })
        ]
      })
    ]
  })
}

/** A queued item from a queue source: key (link), title, epic, points, ready / waiting on #PR (links). */
function QueueCard({ q }) {
  const link = (url, label, attrs = {}) => url
    ? jsx('span', { ...attrs, title: url, onClick: e => { e.stopPropagation(); openUrl(url) }, style: { cursor: 'pointer', textDecoration: 'underline', textUnderlineOffset: 2 }, children: label })
    : jsx('span', { ...attrs, children: label })
  return jsxs('div', {
    'data-queue-item': q.key, 'data-gray': q.gray ? 'yes' : 'no', 'data-ready': q.ready ? 'yes' : 'no',
    title: q.gray ? 'Waiting on a PR that is still open' : undefined,
    style: { background: 'var(--ui-bg-elevated)', border: S.border, borderLeft: `3px solid ${q.gray ? GRAY : q.ready ? OK : 'var(--ui-stroke-secondary)'}`, borderRadius: 8, padding: '8px 10px', fontSize: 12.5, opacity: q.gray ? 0.55 : 1 },
    children: [
      jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: 6, fontSize: 11 }, children: [
        jsx('span', { style: { color: q.gray ? GRAY : JIRA, fontWeight: 600 }, children: link(q.key_url, q.key, { 'data-key-link': q.key_url || '' }) }),
        jsx('span', { style: { flex: 1 } }),
        q.points != null && jsx('span', { 'data-points': true, style: S.count, children: String(q.points) })
      ] }),
      jsx('div', { style: { color: 'var(--ui-text-primary)', lineHeight: 1.35, marginTop: 5, display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical', overflow: 'hidden' }, children: q.title }),
      jsxs('div', { style: { display: 'flex', flexWrap: 'wrap', gap: 4, marginTop: 6, alignItems: 'center' }, children: [
        q.epic && jsx('span', { 'data-epic': true, style: { fontSize: 10.5, padding: '1px 6px', borderRadius: 4, background: `color-mix(in srgb, ${JIRA} 18%, transparent)`, color: 'var(--ui-text-secondary)', maxWidth: '100%', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }, children: q.epic }),
        q.ready
          ? jsx(Chip, { tone: 'ok', 'data-ready-chip': true, children: 'ready' })
          : jsxs('span', { 'data-waiting': true, style: { fontSize: 11, color: 'var(--ui-text-tertiary)' }, children: ['waiting on ', ...q.waiting_on.flatMap((w, i) => [i > 0 && ', ', link(w.url, w.label, { 'data-wait-link': w.label, 'data-pr-state': w.state || '' })]).filter(Boolean)] })
      ] })
    ]
  })
}

function AgentsView({ data, error, onOpen }) {
  const flows = data?.flows || []
  const queue = data?.queue || []
  const counts = useMemo(() => {
    const m = {}
    for (const a of data?.agents || []) m[a.flow] = (m[a.flow] || 0) + 1
    for (const q of data?.queue || []) m[q.flow] = (m[q.flow] || 0) + 1
    return m
  }, [data])
  // Flows with agents first; the catch-all "Other agents" only when something landed there.
  const shown = flows.filter(f => f.id !== 'default' || counts[f.id])
  const [pick, setPick] = useState(() => api.storage.get('agentFlow', null))
  const busiest = [...shown].sort((a, b) => (counts[b.id] || 0) - (counts[a.id] || 0))[0]
  const flow = shown.find(f => f.id === pick) || busiest || shown[0]
  const choose = id => { setPick(id); api.storage.set('agentFlow', id) }
  if (error && !data) return jsx('div', { 'data-agents-error': true, style: { color: RED, fontSize: 12.5, padding: 8 }, children: `Couldn't load agents: ${error}` })
  if (!data) return jsx('div', { style: { ...S.faint, padding: 8 }, children: 'Loading agents…' })
  const list = (data.agents || []).filter(a => flow && a.flow === flow.id)
  return jsxs('div', {
    'data-agents-view': true,
    style: { display: 'flex', flexDirection: 'column', gap: 10, height: '100%', minHeight: 0 },
    children: [
      error && jsx('div', { 'data-agents-error': true, style: { color: RED, fontSize: 12 }, children: error }),
      data.errors?.length > 0 && jsx('div', { style: { ...S.faint, fontSize: 11 }, title: data.errors.map(e => `${e.delegation_id}: ${e.error}`).join('\n'), children: `${data.errors.length} transcript(s) couldn't be read` }),
      jsx('div', {
        style: { display: 'flex', gap: 6, flexWrap: 'wrap' },
        children: shown.map(f => jsxs('button', {
          'data-flow-tab': f.id,
          onClick: () => choose(f.id),
          style: {
            display: 'flex', gap: 6, alignItems: 'center', padding: '4px 12px', borderRadius: 999, fontSize: 12, cursor: 'pointer', color: 'inherit',
            background: flow?.id === f.id ? `color-mix(in srgb, ${JIRA} 16%, transparent)` : 'transparent',
            border: `1px solid ${flow?.id === f.id ? JIRA : 'var(--ui-stroke-secondary)'}`
          },
          children: [f.label, jsx('span', { style: S.faint, children: counts[f.id] || 0 })]
        }, f.id))
      }),
      data.agents.length === 0 && queue.length === 0 && jsxs('div', {
        'data-agents-empty': true,
        style: { ...S.muted, fontSize: 13, padding: '30px 8px', textAlign: 'center' },
        children: [jsx('div', { style: { fontSize: 15, color: 'var(--ui-text-secondary)', marginBottom: 6 }, children: 'No agents running' }),
          `When Hermes delegates work to agents, they show up here in your flow's steps. Finished agents stay for ${data.finished_hours}h.`]
      }),
      (data.agents.length > 0 || queue.length > 0) && flow && jsx('div', {
        style: { display: 'flex', gap: 10, minHeight: 360, flex: 1, overflowX: 'auto' },
        children: flow.stages.map(st => {
          const cards = list.filter(a => a.stage === st.id)
          const queued = queue.filter(q => q.flow === flow.id && q.stage === st.id).sort((a, b) => a.order - b.order)
          const notes = (data.queue_sources || []).filter(s => s.flow === flow.id && s.stage === st.id && s.error)
          return jsxs('div', {
            'data-stage': st.id,
            style: { ...S.column, minWidth: 160, boxSizing: 'border-box' },
            children: [
              jsxs('div', { style: { ...S.section, padding: '2px 2px 8px' }, children: [st.label, jsx('span', { style: { flex: 1 } }), jsx('span', { style: S.count, children: cards.length + queued.length })] }),
              ...notes.map(s => jsx('div', { 'data-queue-note': s.id, title: `${s.label}: ${s.error}`, style: { ...S.faint, fontSize: 11, padding: '0 2px 6px' }, children: `${s.label}: queue file unreadable` }, s.id)),
              jsx('div', { style: { display: 'flex', flexDirection: 'column', gap: 8, overflowY: 'auto', minHeight: 0 }, children: [...cards.map(a => jsx(AgentCard, { a, onOpen }, a.id)), ...queued.map(q => jsx(QueueCard, { q }, `${q.source}:${q.key}`))] })
            ]
          }, st.id)
        })
      })
    ]
  })
}

const Backdrop = ({ onClose }) => jsx('div', { onClick: onClose, style: { position: 'absolute', inset: 0, background: 'rgba(0,0,0,.55)', zIndex: 19 } })
const drawerStyle = { position: 'absolute', top: 0, right: 0, bottom: 0, width: 'min(460px, 92%)', background: 'var(--ui-bg-elevated)', borderLeft: S.border, boxShadow: '-12px 0 30px rgba(0,0,0,.35)', padding: 16, overflowY: 'auto', zIndex: 20, fontSize: 12.5 }
const useEsc = onClose => useEffect(() => {
  const onKey = e => e.key === 'Escape' && onClose()
  window.addEventListener('keydown', onKey)
  return () => window.removeEventListener('keydown', onKey)
}, [onClose])

function AgentDrawer({ a, onClose }) {
  useEsc(onClose)
  const st = agentState(a)
  const stateChip = {
    stuck: { tone: 'bad', text: `stuck? no activity ${mins(a.idle_min)}` },
    quiet: { tone: 'quiet', text: `quiet · no activity ${mins(a.idle_min)}` },
    waiting: { text: 'in a long wait' },
    active: { tone: 'ok', text: 'active' },
    interrupted: { tone: 'off', text: `interrupted · last activity ${ago(a.last_activity)}` },
    superseded: { tone: 'off', text: `superseded · ${a.superseded_by}` }
  }[st]
  return jsxs('div', {
    'data-agent-drawer': a.id,
    style: drawerStyle,
    children: [
      jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: 8 }, children: [
        jsx('span', { style: { color: JIRA, fontWeight: 700 }, children: a.key }),
        jsx(Chip, { children: a.stage_label }),
        jsx('span', { style: { flex: 1 } }),
        jsx('button', { title: 'Close', onClick: onClose, style: { background: 'none', border: 'none', color: 'inherit', cursor: 'pointer' }, children: jsx(Codicon, { name: 'close', size: 14 }) })
      ] }),
      jsx('div', { style: { fontSize: 14.5, fontWeight: 600, color: 'var(--ui-text-primary)', margin: '10px 0', lineHeight: 1.4 }, children: a.goal }),
      jsxs('div', { style: { display: 'flex', flexWrap: 'wrap', gap: 5 }, children: [
        jsx(PrChip, { a }),
        jsx(Chip, { children: `${a.flow_label} flow` }),
        jsx(Chip, { children: a.finished ? `ran ${mins(a.running_min)}` : `running ${mins(a.running_min)}` }),
        stateChip && jsx(Chip, { tone: stateChip.tone, 'data-state-chip': st, children: stateChip.text }),
        a.ci && jsx(Chip, { tone: 'warn', children: 'CI running' }),
        a.failed && jsx(Chip, { tone: 'bad', children: a.status }),
        jsx(Chip, { title: 'How the step was decided', children: a.stage_source === 'source' ? `step set by the ${a.job?.source_label || 'job'} source` : a.stage_source === 'reported' ? 'step reported by the agent' : a.stage_source === 'hint' ? 'step guessed from tool calls' : 'no step reported' })
      ] }),
      !a.finished && 'stuck_after' in a && jsx('div', { 'data-thresholds': true, style: { ...S.muted, fontSize: 11.5, marginTop: 8 }, children: `${a.stage_label}: ${thresholdText(a.quiet_after, a.stuck_after)}` }),
      st === 'interrupted' && jsx('div', { 'data-interrupted-note': true, style: { ...S.muted, fontSize: 11.5, marginTop: 8 }, children: a.job ? `Not running any more: the job stopped in ${a.stage_label} without finishing (nothing holds its lock, no process runs it, no result).` : `Not running any more: Hermes restarted (or the process running it ended) while it was in ${a.stage_label}. Hermes still lists it as running; the parent chat may have started a new run.` }),
      st === 'superseded' && jsx('div', { 'data-superseded-note': true, style: { ...S.muted, fontSize: 11.5, marginTop: 8 }, children: `This run died (Hermes restarted while it ran), but nothing needs doing: ${a.superseded_by}.` }),
      a.job && jsxs('div', { 'data-job-info': true, style: { ...S.muted, fontSize: 11.5, marginTop: 8, lineHeight: 1.6 }, children: [
        jsx('div', { children: `${a.job.source_label} · ${a.job.kind_label} job · started ${ago(a.started)}` }),
        a.job.status_text && jsx('div', { children: `Status: ${a.job.status_text}` }),
        jsx('div', { style: { fontFamily: MONO, fontSize: 11, wordBreak: 'break-all' }, children: a.job.log })
      ] }),
      a.pr_url && jsx('div', { style: { marginTop: 8 }, children: jsx(Button, { size: 'sm', variant: 'ghost', onClick: () => openUrl(a.pr_url), children: jsx('span', { 'data-open-pr': true, children: `Open PR ${a.pr} ↗` }) }) }),
      a.note && jsx('div', { style: { color: GLOW, marginTop: 10 }, children: `● ${a.note}` }),
      jsx('div', {
        'data-timeline': true,
        style: { borderLeft: '2px solid var(--ui-stroke-secondary)', margin: '14px 0 16px 6px', paddingLeft: 14 },
        children: a.timeline.map(t => jsxs('div', {
          'data-step': t.id, 'data-state': t.state,
          style: { position: 'relative', margin: '7px 0', color: t.state === 'todo' ? 'var(--ui-text-tertiary)' : 'var(--ui-text-primary)', fontWeight: t.state === 'current' ? 600 : 400 },
          children: [
            jsx('span', { style: { position: 'absolute', left: -20, top: 4, width: 10, height: 10, borderRadius: '50%', background: t.state === 'done' ? OK : t.state === 'current' ? JIRA : 'var(--ui-stroke-secondary)', boxShadow: t.state === 'current' ? `0 0 0 3px color-mix(in srgb, ${JIRA} 30%, transparent)` : 'none' } }),
            t.label,
            t.state === 'current' && jsx('span', { style: { ...S.muted, fontWeight: 400 }, children: ` · ${mins(a.stage_min)}` })
          ]
        }, t.id))
      }),
      jsx('div', { style: { ...S.section, marginBottom: 6 }, children: a.job ? 'Recent log lines' : 'Recent actions' }),
      a.actions.length === 0 && jsx('div', { style: S.faint, children: a.job ? 'No log lines yet.' : 'No tool calls yet.' }),
      ...a.actions.map((x, i) => jsxs('div', {
        'data-action': i,
        style: { display: 'flex', gap: 8, fontFamily: MONO, fontSize: 11, padding: '3px 0', borderBottom: S.border, color: 'var(--ui-text-secondary)' },
        children: [jsx('span', { style: { ...S.faint, flexShrink: 0 }, children: (x.at || '').slice(11, 16) }), jsx('span', { style: { whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }, title: x.text, children: x.text })]
      }, i)),
      a.earlier_runs?.length > 0 && jsxs('div', { 'data-earlier-runs': true, children: [
        jsx('div', { style: { ...S.section, margin: '16px 0 6px' }, children: 'Earlier runs' }),
        ...a.earlier_runs.map(r => {
          const rs = r.state === 'superseded' ? { tone: 'off', text: 'superseded' } : r.state === 'interrupted' ? { tone: 'off', text: 'interrupted' } : r.state === 'finished' ? (r.status === 'completed' ? { tone: 'ok', text: 'done' } : { tone: 'bad', text: r.status }) : r.state === 'stuck' ? { tone: 'bad', text: 'stuck?' } : r.state === 'quiet' ? { tone: 'quiet', text: 'quiet' } : { text: 'running' }
          return jsxs('div', {
            'data-earlier-run': r.id, 'data-state': r.state,
            style: { display: 'flex', gap: 8, alignItems: 'center', fontSize: 11.5, padding: '4px 0', borderBottom: S.border, color: 'var(--ui-text-secondary)' },
            children: [
              jsx('span', { style: { ...S.faint, flexShrink: 0, fontFamily: MONO, fontSize: 11 }, title: r.started, children: `${(r.started || '').slice(5, 10)} ${(r.started || '').slice(11, 16)}` }),
              jsx(Chip, { tone: rs.tone, children: rs.text }),
              jsx('span', { style: { flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }, children: `${r.job ? `${r.job} job · ` : ''}last step: ${r.stage_label}` }),
              jsx('span', { style: S.faint, children: mins(r.running_min || 0) })
            ]
          }, r.id)
        })
      ] }),
      jsx('div', { 'data-readonly-note': true, style: { ...S.muted, fontSize: 11, marginTop: 12 }, children: 'Read-only. To steer or stop this agent, go back to the chat that started it.' })
    ]
  })
}

function FlowsPanel({ data, onClose }) {
  useEsc(onClose)
  const flows = data?.flows || []
  const stepJson = s => ({
    id: s.id, label: s.label, ...(s.hints?.length ? { hints: s.hints } : {}),
    ...(s.quiet_custom ? { quiet_after: s.quiet_after } : {}), ...(s.stuck_custom ? { stuck_after: s.stuck_after } : {})
  })
  const userJson = JSON.stringify(flows.filter(f => f.id !== 'default').map(f => ({ id: f.id, label: f.label, match: f.match, ...(f.start ? { start: f.start } : {}), stages: f.stages.map(stepJson) })), null, 2)
  const gq = data?.quiet_minutes, gs = data?.stuck_minutes ?? data?.stale_minutes
  const copy = async () => {
    try { await navigator.clipboard.writeText(userJson); host.notify({ kind: 'success', message: 'Flows JSON copied' }) } catch (e) { host.notify({ kind: 'error', message: errText(e) }) }
  }
  return jsxs('div', {
    'data-flows-panel': true,
    style: drawerStyle,
    children: [
      jsxs('div', { style: { display: 'flex', alignItems: 'center' }, children: [
        jsx('div', { style: { fontSize: 15, fontWeight: 600, color: 'var(--ui-text-primary)' }, children: 'Flows' }),
        jsx('span', { style: { flex: 1 } }),
        jsx('button', { title: 'Close', onClick: onClose, style: { background: 'none', border: 'none', color: 'inherit', cursor: 'pointer' }, children: jsx(Codicon, { name: 'close', size: 14 }) })
      ] }),
      jsxs('div', { style: { ...S.muted, fontSize: 12, margin: '8px 0 12px', lineHeight: 1.5 }, children: [
        'Each flow is a list of steps. Agents report a step id with the ', jsx('code', { children: 'agent_stage' }), ' tool; if one never reports, a step\'s hints (regexes) are matched against its recent tool calls. Cards match a flow by key pattern; anything unmatched uses the Other agents flow. ',
        jsx('span', { 'data-global-thresholds': true, children: `Idle agents turn yellow ("quiet") and then red ("stuck?"). Steps without their own quiet_after / stuck_after use the settings: ${thresholdText(gq, gs)}. Long waits (sleep, process wait, gh run watch) don't count.` })
      ] }),
      data?.flow_errors?.length > 0 && jsx('div', { 'data-flow-errors': true, style: { color: RED, fontSize: 12, marginBottom: 10 }, children: data.flow_errors.map((e, i) => jsx('div', { children: e }, i)) }),
      ...flows.map(f => jsxs('div', {
        'data-flow': f.id,
        style: { border: S.border, borderRadius: 8, padding: 10, marginBottom: 10, background: 'color-mix(in srgb, var(--ui-bg-secondary) 45%, transparent)' },
        children: [
          jsx('div', { style: { fontWeight: 600, color: 'var(--ui-text-primary)' }, children: f.label }),
          jsx('div', { style: { ...S.faint, fontSize: 11, margin: '2px 0 6px' }, children: f.id === 'default' ? 'Agents no other flow matches' : `Matches cards: ${f.match.join(', ')}` }),
          ...f.stages.map(st => jsxs('div', {
            style: { display: 'flex', gap: 8, alignItems: 'baseline', padding: '4px 6px', borderRadius: 6, background: 'var(--ui-bg-elevated)', margin: '3px 0' },
            children: [jsx('span', { style: { flex: 1, color: 'var(--ui-text-primary)' }, children: st.label }),
              'stuck_after' in st && jsx('span', {
                'data-step-thresholds': st.id,
                title: st.quiet_custom || st.stuck_custom ? 'Set on this step' : 'From the global quiet/stuck settings',
                style: { fontSize: 10.5, whiteSpace: 'nowrap', color: st.quiet_custom || st.stuck_custom ? 'var(--ui-text-secondary)' : 'var(--ui-text-quaternary)' },
                children: stepThresholds(st.quiet_after, st.stuck_after)
              }),
              st.hints?.length > 0 && jsx('span', { style: { fontFamily: MONO, fontSize: 10.5, ...S.faint, maxWidth: 200, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }, title: st.hints.join('  |  '), children: st.hints.join(' | ') }),
              jsx('code', { style: { fontSize: 11, ...S.muted }, children: st.id })]
          }, st.id))
        ]
      }, f.id)),
      jsxs('div', { 'data-queue-sources': true, style: { margin: '14px 0 10px' }, children: [
        jsx('div', { style: { fontWeight: 600, color: 'var(--ui-text-primary)', marginBottom: 4 }, children: 'Queue sources' }),
        jsx('div', { style: { ...S.muted, fontSize: 11.5, marginBottom: 6, lineHeight: 1.5 }, children: 'Work waiting to start, read from a JSON file in order and shown in one step. Items an agent or job already works on are hidden. Setting: queue_sources.' }),
        !(data?.queue_sources?.length) && jsx('div', { style: { ...S.faint, fontSize: 11.5 }, children: 'None configured.' }),
        ...(data?.queue_sources || []).map(s => jsxs('div', {
          'data-queue-source-row': s.id,
          style: { border: S.border, borderRadius: 8, padding: 8, margin: '4px 0', background: 'color-mix(in srgb, var(--ui-bg-secondary) 45%, transparent)' },
          children: [
            jsxs('div', { style: { display: 'flex', gap: 8, alignItems: 'baseline' }, children: [
              jsx('span', { style: { color: 'var(--ui-text-primary)', flex: 1 }, children: s.label }),
              jsx('span', { 'data-queue-counts': s.id, style: { ...S.faint, fontSize: 11 }, children: `${s.shown} shown · ${s.items} in file` }),
              jsx('code', { style: { fontSize: 11, ...S.muted }, children: s.id })
            ] }),
            jsx('div', { style: { fontFamily: MONO, fontSize: 10.5, ...S.faint, marginTop: 3, wordBreak: 'break-all' }, children: s.path }),
            jsx('div', { style: { ...S.faint, fontSize: 11, marginTop: 2 }, children: `→ ${s.flow} / ${s.stage}${s.updated ? ` · updated ${ago(s.updated)}` : ''}${s.skipped ? ` · ${s.skipped} bad item(s) skipped` : ''}` }),
            s.error && jsx('div', { 'data-queue-error': s.id, style: { color: RED, fontSize: 11.5, marginTop: 3 }, children: s.error })
          ]
        }, s.id))
      ] }),
      jsxs('div', { 'data-job-sources': true, style: { margin: '14px 0 10px' }, children: [
        jsx('div', { style: { fontWeight: 600, color: 'var(--ui-text-primary)', marginBottom: 4 }, children: 'Job sources' }),
        jsx('div', { style: { ...S.muted, fontSize: 11.5, marginBottom: 6, lineHeight: 1.5 }, children: 'External jobs read from files (a lock while running, a status line, a log per job), shown as cards in the step each source names. Setting: job_sources.' }),
        !(data?.job_sources?.length) && jsx('div', { style: { ...S.faint, fontSize: 11.5 }, children: 'None configured.' }),
        ...(data?.job_sources || []).map(s => jsxs('div', {
          'data-job-source-row': s.id,
          style: { border: S.border, borderRadius: 8, padding: 8, margin: '4px 0', background: 'color-mix(in srgb, var(--ui-bg-secondary) 45%, transparent)' },
          children: [
            jsxs('div', { style: { display: 'flex', gap: 8, alignItems: 'baseline' }, children: [
              jsx('span', { style: { color: 'var(--ui-text-primary)', flex: 1 }, children: s.label }),
              jsx('span', { 'data-source-counts': s.id, style: { ...S.faint, fontSize: 11 }, children: `${s.running} running · ${s.jobs} recent` }),
              jsx('code', { style: { fontSize: 11, ...S.muted }, children: s.id })
            ] }),
            jsx('div', { style: { fontFamily: MONO, fontSize: 10.5, ...S.faint, marginTop: 3, wordBreak: 'break-all' }, children: `${s.dir}/${s.log_glob}` }),
            jsx('div', { style: { ...S.faint, fontSize: 11, marginTop: 2 }, children: `running → ${s.stage || 'the flow\'s start step'}${s.lock_glob ? ` · lock ${s.lock_glob} (${s.lock_check})` : ''}${s.process_pattern ? ' · process check' : ''}` }),
            s.error && jsx('div', { 'data-source-error': s.id, style: { color: RED, fontSize: 11.5, marginTop: 3 }, children: s.error })
          ]
        }, s.id)),
        data?.source_errors?.length > 0 && jsx('div', { 'data-source-errors': true, style: { color: RED, fontSize: 12, marginTop: 6 }, children: data.source_errors.map((e, i) => jsx('div', { children: e }, i)) }),
        jsx('div', { 'data-pr-lookup': data?.pr_lookup || 'off', style: { ...S.muted, fontSize: 11.5, marginTop: 8, lineHeight: 1.5 }, children: data?.pr_lookup === 'gh'
          ? 'PR lookups: gh (cached 5 min). A PR\'s title names its card, and an open or merged PR retires the card\'s dead run.'
          : 'PR lookups: off. Set pr_lookup to gh so PR titles name cards and open/merged PRs retire dead runs.' })
      ] }),
      jsxs('div', { style: { display: 'flex', gap: 8, marginTop: 6 }, children: [
        jsx(Button, { size: 'sm', onClick: () => host.navigate(`/settings?tab=plugins&plugin=${ID}`), children: 'Edit in plugin settings' }),
        jsx(Button, { size: 'sm', variant: 'ghost', onClick: copy, children: 'Copy as JSON' })
      ] }),
      jsx('div', { style: { ...S.faint, fontSize: 11, marginTop: 8 }, children: 'Settings → Plugins → Workboard → Flows. Paste the copied JSON there to start from these.' })
    ]
  })
}

function WhatsNew({ onDismiss }) {
  return jsxs('div', {
    'data-whats-new': true,
    style: { display: 'flex', alignItems: 'center', gap: 10, margin: '10px 16px 0', padding: '8px 12px', borderRadius: 8, fontSize: 12.5, background: `color-mix(in srgb, ${JIRA} 14%, transparent)`, color: 'var(--ui-text-secondary)' },
    children: [
      jsx(Codicon, { name: 'sparkle', size: 14 }),
      jsxs('span', { style: { flex: 1 }, children: [jsx('b', { children: `Workboard ${VERSION}: ` }), 'agent cards only show a PR that belongs to their card: one the agent reported (agent_stage pr), one whose title has the card key, or one it opened. A PR merely mentioned in the brief (a spec PR) no longer shows, links or supersedes. 0.4.1 added queue sources.'] }),
      jsx(Button, { size: 'sm', variant: 'ghost', onClick: () => openUrl(CHANGELOG), children: 'Changelog' }),
      jsx(Button, { size: 'sm', variant: 'ghost', onClick: onDismiss, children: 'Dismiss' })
    ]
  })
}

// ------------------------------------------------------------------ drawer

function Drawer({ item, onClose, onNoteCleared }) {
  const [d, setD] = useState(null)
  const [err, setErr] = useState(null)
  useEffect(() => {
    setD(null)
    setErr(null)
    const path = item.kind === 'jira' ? `/ticket/${encodeURIComponent(item.key)}` : `/asana/${encodeURIComponent(item.gid)}`
    rest.get(path).then(setD, e => setErr(errText(e)))
  }, [item])
  useEffect(() => {
    const onKey = e => e.key === 'Escape' && onClose()
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])
  const row = (k, v) => v ? jsxs('div', { style: { display: 'flex', gap: 10, padding: '5px 0', borderBottom: S.border, fontSize: 12 }, children: [jsx('span', { style: { ...S.muted, width: 80, flexShrink: 0 }, children: k }), jsx('span', { children: v })] }) : null
  const clearNote = async () => {
    try {
      await rest.del(`/note/${encodeURIComponent(d.key)}`)
      setD({ ...d, note: null })
      onNoteCleared()
    } catch (e) {
      host.notify({ kind: 'error', message: errText(e) })
    }
  }
  return jsxs('div', {
    'data-drawer': true,
    style: { position: 'absolute', top: 0, right: 0, bottom: 0, width: 'min(460px, 92%)', background: 'var(--ui-bg-elevated)', borderLeft: S.border, boxShadow: '-12px 0 30px rgba(0,0,0,.35)', padding: 16, overflowY: 'auto', zIndex: 20, fontSize: 12.5 },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: 8 },
        children: [
          jsx('span', { style: { color: item.kind === 'jira' ? JIRA : ASANA, fontWeight: 700 }, children: item.kind === 'jira' ? item.key : 'ASANA' }),
          d?.status && jsx('span', { style: S.count, children: d.status }),
          jsx('span', { style: { flex: 1 } }),
          jsx('button', { title: 'Close', onClick: onClose, style: { background: 'none', border: 'none', color: 'inherit', cursor: 'pointer' }, children: jsx(Codicon, { name: 'close', size: 14 }) })
        ]
      }),
      err && jsx('div', { style: { color: 'var(--ui-red, #e5534b)', marginTop: 12 }, children: err }),
      !d && !err && jsx('div', { style: { ...S.faint, marginTop: 12 }, children: 'Loading…' }),
      d && jsxs('div', {
        children: [
          jsx('div', { style: { fontSize: 15, fontWeight: 600, color: 'var(--ui-text-primary)', margin: '10px 0 12px', lineHeight: 1.35 }, children: d.title }),
          d.note && jsxs('div', {
            'data-drawer-note': true,
            style: { color: GLOW, marginBottom: 10, display: 'flex', gap: 8, alignItems: 'center' },
            children: [`● ${d.note.by}: ${d.note.text} · ${ago(d.note.at)}`, jsx('button', { onClick: clearNote, style: { background: 'none', border: 'none', color: 'var(--ui-text-quaternary)', cursor: 'pointer', fontSize: 11 }, children: 'clear' })]
          }),
          row('Type', d.type), row('Priority', d.priority), row('Epic', d.epic), row('Assignee', d.assignee), row('Project', d.project), row('Due', d.due),
          d.description && jsxs('div', { children: [jsx('div', { style: { ...S.section, margin: '14px 0 6px' }, children: 'Description' }), jsx('div', { style: { whiteSpace: 'pre-wrap', lineHeight: 1.5, color: 'var(--ui-text-secondary)' }, children: d.description })] }),
          d.subtasks?.length > 0 && jsxs('div', { children: [jsx('div', { style: { ...S.section, margin: '14px 0 6px' }, children: 'Subtasks' }), ...d.subtasks.map(s => jsx('div', { style: { padding: '3px 0' }, children: `${s.done ? '☑' : '☐'} ${s.key} ${s.title}` }, s.key))] }),
          d.comments?.length > 0 && jsxs('div', { children: [jsx('div', { style: { ...S.section, margin: '14px 0 6px' }, children: 'Comments' }), ...d.comments.map((c, i) => jsxs('div', { style: { padding: '6px 0', borderBottom: S.border }, children: [jsx('div', { style: { ...S.muted, fontSize: 11 }, children: `${c.author} · ${ago(c.at)}` }), jsx('div', { style: { whiteSpace: 'pre-wrap', lineHeight: 1.45, marginTop: 2 }, children: c.body })] }, i))] }),
          d.url && jsx('div', { style: { marginTop: 14 }, children: jsx(Button, { size: 'sm', variant: 'ghost', onClick: () => openUrl(d.url), children: item.kind === 'jira' ? 'Open in Jira ↗' : 'Open in Asana ↗' }) })
        ]
      })
    ]
  })
}

// ------------------------------------------------------------------ page

function Setup({ status, onRecheck, onAgents }) {
  return jsxs('div', {
    style: { maxWidth: 520, margin: '60px auto', display: 'flex', flexDirection: 'column', gap: 10, fontSize: 13 },
    children: [
      jsx('div', { style: { fontSize: 16, fontWeight: 600 }, children: 'Connect Jira' }),
      jsx('div', { style: S.muted, children: 'Add your Jira site, email and an API token (id.atlassian.com → Security → API tokens) in the plugin settings. Optionally pick a board and add an Asana token.' }),
      status?.jira_error && jsx('div', { style: { color: 'var(--ui-red, #e5534b)' }, children: status.jira_error }),
      jsxs('div', { style: { display: 'flex', gap: 8 }, children: [
        jsx(Button, { size: 'sm', onClick: () => host.navigate(`/settings?tab=plugins&plugin=${ID}`), children: 'Open plugin settings' }),
        jsx(Button, { size: 'sm', variant: 'ghost', onClick: onRecheck, children: 'Check again' }),
        onAgents && jsx(Button, { size: 'sm', variant: 'ghost', onClick: onAgents, children: 'Show agents' })
      ] }),
      onAgents && jsx('div', { style: { ...S.faint, fontSize: 12 }, children: 'The Agents tab works without Jira: it shows what your delegated Hermes agents are doing.' })
    ]
  })
}

function Workboard() {
  const [status, setStatus] = useState(null)
  const [data, setData] = useState(null)
  const [events, setEvents] = useState([])
  const [asana, setAsana] = useState(null)
  const [error, setError] = useState(null)
  const [loading, setLoading] = useState(false)
  const [view, setView] = useState(() => api.storage.get('view', 'board'))
  const [filter, setFilter] = useState('')
  const [open, setOpen] = useState(null)
  const [agentOpen, setAgentOpen] = useState(null)
  const [flowsOpen, setFlowsOpen] = useState(false)
  const [seen, setSeen] = useState(() => api.storage.get('seenVersion', null))

  const loadStatus = useCallback(() => rest.get('/status').then(setStatus, e => setStatus({ jira: false, jira_error: errText(e) })), [])
  const load = useCallback(async (refresh = false) => {
    setLoading(true)
    try {
      const [b, a, s] = await Promise.all([
        rest.get('/board', refresh ? { refresh: 1 } : {}),
        rest.get('/activity').catch(() => ({ events: [] })),
        rest.get('/asana').catch(() => null)
      ])
      setData(b)
      setEvents(a.events || [])
      setAsana(s)
      setError(null)
    } catch (e) {
      setError(errText(e))
    } finally {
      setLoading(false)
    }
  }, [])

  const agentsOn = !!status?.agents
  const shownView = view === 'agents' && !agentsOn ? 'board' : view
  const [badgesOff, setBadgesOff] = useState(false)
  const ag = useAgents(agentsOn && (shownView === 'agents' || (shownView === 'board' && !!status?.jira && !badgesOff)))
  useEffect(() => { if (ag.data) setBadgesOff(ag.data.badges === false) }, [ag.data])

  useEffect(() => {
    loadStatus()
    const off = host.onEvent?.(`plugin.${ID}.settings.changed`, () => { loadStatus(); load(true); ag.reload() })
    return () => off?.()
  }, [loadStatus, load])
  useEffect(() => {
    if (!status?.jira) return
    load()
    const t = setInterval(() => load(), POLL_MS)
    const onFocus = () => load()
    window.addEventListener('focus', onFocus)
    return () => { clearInterval(t); window.removeEventListener('focus', onFocus) }
  }, [status?.jira, load])
  // Brand-new installs (nothing connected yet) never need the What's new banner.
  useEffect(() => {
    if (status && !status.jira && !seen) { api.storage.set('seenVersion', VERSION); setSeen(VERSION) }
  }, [status, seen])

  const changeView = v => { setView(v); api.storage.set('view', v) }
  const q = filter.trim().toLowerCase()
  const cards = useMemo(() => (data?.cards || []).filter(c => !q || `${c.key} ${c.title} ${c.epic || ''}`.toLowerCase().includes(q)), [data, q])
  const recentKeys = useMemo(() => new Set(events.filter(e => e.kind === 'move' && Date.now() - Date.parse(e.at) < 2 * 3600 * 1000).map(e => e.key)), [events])
  const agentByKey = useMemo(() => (ag.data?.badges ? agentsByKey(ag.data.agents) : null), [ag.data])
  const openAgent = ag.data?.agents?.find(a => a.id === agentOpen)

  if (!status) return jsx('div', { style: { padding: 20, ...S.faint }, children: 'Loading…' })
  const needsPanelUpdate = status.version && semver(status.version, VERSION) > 0
  // Only red (stuck) or failed agents "need a look"; yellow ones are a muted extra.
  const agentsHeader = ag.data && agentsOn && `${ag.data.running} agent${ag.data.running === 1 ? '' : 's'} running${ag.data.need_look ? ` · ${ag.data.need_look} need${ag.data.need_look === 1 ? 's' : ''} a look` : ''}`
  const quietCount = (agentsOn && ag.data?.quiet_count) || 0
  const interruptedCount = (agentsOn && ag.data?.interrupted_count) || 0
  const setup = !status.jira && shownView !== 'agents'

  return jsxs('div', {
    style: { position: 'relative', display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0, color: 'var(--ui-text-secondary)' },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: 12, padding: '10px 16px', borderBottom: S.border, flexWrap: 'wrap' },
        children: [
          jsx('div', { style: { fontSize: 15, fontWeight: 600, color: 'var(--ui-text-primary)' }, children: 'Workboard' }),
          data && shownView !== 'agents' && jsx('span', { style: { ...S.muted, fontSize: 12 }, children: `${data.board.name} · ${data.cards.length} tickets · updated ${ago(data.fetched_at)}` }),
          agentsHeader && jsx('span', { 'data-agents-summary': true, style: { ...S.muted, fontSize: 12 }, children: agentsHeader }),
          agentsHeader && ag.data?.queued > 0 && jsx('span', { 'data-queued-count': ag.data.queued, style: { ...S.muted, fontSize: 12, marginLeft: -8 }, title: 'Items waiting in your queue sources', children: `· ${ag.data.queued} queued` }),
          agentsHeader && quietCount > 0 && jsx('span', { 'data-quiet-count': quietCount, style: { ...S.faint, fontSize: 12, marginLeft: -8 }, children: `· ${quietCount} quiet` }),
          agentsHeader && interruptedCount > 0 && jsx('span', { 'data-interrupted-count': interruptedCount, style: { ...S.faint, fontSize: 12, marginLeft: -8 }, title: 'Runs that stopped when Hermes restarted', children: `· ${interruptedCount} interrupted` }),
          jsx('span', { style: { flex: 1 } }),
          (status.jira || agentsOn) && jsx(Tabs, { value: shownView, onChange: changeView, agents: agentsOn }),
          shownView !== 'agents' && status.jira && jsx('div', { style: { width: 220 }, children: jsx(Input, { placeholder: 'Search tickets…', value: filter, onChange: e => setFilter(e.target.value) }) }),
          agentsOn && (shownView === 'agents' || shownView === 'board') && jsx(Button, { size: 'sm', variant: 'ghost', onClick: () => setFlowsOpen(true), children: jsxs('span', { style: { display: 'flex', alignItems: 'center', gap: 5 }, children: [jsx(Codicon, { name: 'settings-gear', size: 13 }), 'Flows'] }) }),
          !setup && jsx(Button, { size: 'sm', variant: 'ghost', onClick: () => (shownView === 'agents' ? ag.reload() : (load(true), agentsOn && ag.reload())), children: jsxs('span', { style: { display: 'flex', alignItems: 'center', gap: 5 }, children: [jsx(Codicon, { name: loading ? 'loading' : 'refresh', size: 13 }), 'Refresh'] }) })
        ]
      }),
      needsPanelUpdate && jsx('div', { 'data-panel-update': true, style: { padding: '8px 16px', fontSize: 12, color: WARN }, children: `Panel update needed: the gateway runs Workboard ${status.version}, this page is ${VERSION}. In Capabilities → Plugins, run Install from Git → bradonf333/hermes-workboard with Force reinstall.` }),
      status.jira && seen !== VERSION && jsx(WhatsNew, { onDismiss: () => { api.storage.set('seenVersion', VERSION); setSeen(VERSION) } }),
      setup && jsx(Setup, { status, onRecheck: loadStatus, onAgents: agentsOn ? () => changeView('agents') : null }),
      error && !setup && shownView !== 'agents' && jsx('div', { style: { padding: '8px 16px', color: RED, fontSize: 12 }, children: error }),
      !setup && jsx('div', {
        style: { flex: 1, minHeight: 0, overflowY: 'auto', padding: '12px 16px 18px' },
        children: shownView === 'agents'
          ? jsx(AgentsView, { data: ag.data, error: ag.error, onOpen: setAgentOpen })
          : data && jsxs('div', {
            children: [
              jsxs('div', { style: { ...S.section, paddingBottom: 10 }, children: [jsx(Dot, { color: JIRA }), `Jira · ${data.board.name}`, jsx('span', { style: { ...S.faint, fontWeight: 400, textTransform: 'none', letterSpacing: 0 }, children: data.only_mine ? 'my tickets in open sprints' : 'open sprints' })] }),
              shownView === 'focus'
                ? jsx(FocusView, { data, cards, events, onOpen: setOpen, recentKeys })
                : jsx('div', { style: { height: '62vh', minHeight: 360 }, children: jsx(BoardView, { data, cards, onOpen: setOpen, recentKeys, agentByKey, onOpenAgent: setAgentOpen }) }),
              jsx(AsanaSection, { asana, filter: q, onOpen: setOpen })
            ]
          })
      }),
      open && jsx(Drawer, { item: open, onClose: () => setOpen(null), onNoteCleared: () => load(true) }),
      openAgent && jsx(Backdrop, { onClose: () => setAgentOpen(null) }),
      openAgent && jsx(AgentDrawer, { a: openAgent, onClose: () => setAgentOpen(null) }),
      flowsOpen && jsx(Backdrop, { onClose: () => setFlowsOpen(false) }),
      flowsOpen && jsx(FlowsPanel, { data: ag.data, onClose: () => setFlowsOpen(false) })
    ]
  })
}

export default {
  id: ID,
  name: 'Workboard',
  register(ctx) {
    api = ctx
    ctx.registerMany([
      { id: 'page', area: ROUTES_AREA, title: 'Workboard', data: { path: PAGE }, render: () => jsx(Workboard, {}) },
      { id: 'nav', area: SIDEBAR_NAV_AREA, data: { path: PAGE, label: 'Workboard', codicon: 'project' } },
      { id: 'open', area: PALETTE_AREA, data: { id: `${ID}.open`, label: 'Open Workboard', keywords: ['jira', 'board', 'sprint', 'tickets', 'asana', 'agents'], run: () => host.navigate(PAGE) } }
    ])
  }
}

