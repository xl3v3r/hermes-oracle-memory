/**
 * Oracle Memory: the memory view of the hermes-oracle-memory plugin.
 *
 * A page of the Hermes desktop app and web app that draws what the Oracle
 * store holds: the newest fact rows, the skills of the shared corpus, and the
 * tags that group them. Time runs outward from the centre; rows that share
 * their most common tag sit in one sector; a line joins two rows whose
 * vectors are close, and a row to a skill it names.
 *
 * The page only reads. Its data comes from the plugin's own backend
 * (dashboard/plugin_api.py) through ctx.rest, which Hermes scopes to
 * /api/plugins/oracle/.
 *
 * Plain ESM, loaded uncompiled: jsx() calls, no JSX. Only these imports
 * resolve: @hermes/plugin-sdk, react, react/jsx-runtime. Every colour is a
 * theme variable, resolved for the canvas when it is drawn.
 */

import { host, PALETTE_AREA, ROUTES_AREA, SIDEBAR_NAV_AREA, usePluginI18n } from '@hermes/plugin-sdk'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'oracle'
const ROUTE = '/oracle-memory'
const GOLDEN = 0.6180339887498949
const TOP_GAP = 0.16 // radians
const LIMITS = [100, 300, 1000]
const WINDOWS = [0, 7, 30, 90, 365]
const PANEL_WIDTH = 340
// Below this width of the page the detail panel goes under the graph.
const NARROW_BELOW = 760

const STRINGS = {
  en: {
    title: 'Oracle Memory',
    nav: 'Oracle Memory',
    open: 'Open Oracle Memory',
    subtitle: s =>
      `${s.memories} of ${s.memories_matching} memories, ${s.skills} skills, ${s.tags} tags, ${s.similar_edges} related pairs`,
    memories: 'Memories',
    skills: 'Skills',
    tags: 'Tags',
    usedOnly: 'Used skills only',
    refresh: 'Refresh',
    search: 'Filter by text, id or tag',
    rows: n => `Newest ${n}`,
    allTime: 'All time',
    lastDays: n => `Last ${n} days`,
    loading: 'Reading Oracle memory…',
    unavailable: 'The memory view is not available',
    failed: 'The memory view could not be loaded',
    empty: 'Nothing is stored yet',
    emptyFilter: 'Nothing matches the filter',
    truncated: s => `Showing the newest ${s.memories} of ${s.memories_matching} memories.`,
    notEmbedded: n => `${n} shown rows have no vector yet and get no related lines.`,
    pick: 'Pick a node to read it.',
    kindMemory: 'Memory',
    kindSkill: 'Skill',
    kindTag: 'Tag',
    instruction: 'standing instruction',
    handoff: 'handoff',
    staging: 'staging row',
    userTarget: 'about the user',
    created: 'Written',
    updated: 'Last changed',
    size: n => `${n} characters`,
    noVector: 'no vector',
    hosts: 'Hosts',
    chunks: 'Chunks',
    uses: 'Recorded uses',
    rowsWithTag: n => `${n} shown rows carry this tag`,
    related: 'Related',
    cut: n => `The first part of ${n} characters is shown.`,
    gone: 'This row is no longer in the store.',
    readingRow: 'Reading the row…',
    legendMemory: 'memory',
    legendInstruction: 'instruction',
    legendHandoff: 'handoff',
    legendStaging: 'staging',
    legendSkill: 'skill',
    legendTag: 'tag',
    legendTime: 'older in the centre, newer at the rim',
    canvasLabel: s => `Graph of ${s.memories} memories, ${s.skills} skills and ${s.tags} tags`,
    fit: 'Fit'
  }
}

// ── data ────────────────────────────────────────────────────────────────────

/** The nodes and edges the filter leaves. A tag stays only while a shown
 *  memory carries it. */
export function visibleGraph(payload, filter) {
  const query = filter.query.trim().toLowerCase()
  const matches = n =>
    !query || `${n.label}\n${n.id}\n${(n.tags || []).join(' ')}\n${n.snippet || ''}`.toLowerCase().includes(query)
  const kept = payload.nodes.filter(n => {
    if (n.kind === 'memory') return filter.memories && matches(n)
    if (n.kind === 'skill') return filter.skills && (!filter.usedOnly || n.uses > 0) && matches(n)
    return filter.tags
  })
  const ids = new Set(kept.map(n => n.id))
  const edges = payload.edges.filter(e => ids.has(e.source) && ids.has(e.target))
  const carried = new Set(edges.filter(e => e.kind === 'tag').map(e => e.target))
  const nodes = kept.filter(n => n.kind !== 'tag' || carried.has(n.id))
  return { nodes, edges: edges.filter(e => e.kind !== 'tag' || carried.has(e.target)) }
}

/** Where every node is drawn, for an outer radius of `rim`. Deterministic:
 *  the same rows give the same picture. */
export function layoutGraph(graph, rim) {
  const hub = rim * 0.18
  let lo = Infinity
  let hi = -Infinity
  for (const n of graph.nodes) {
    if (n.ts) {
      lo = Math.min(lo, n.ts)
      hi = Math.max(hi, n.ts)
    }
  }
  const age = ts => (!ts || !(hi > lo) ? 0.5 : (ts - lo) / (hi - lo))

  const tagIds = graph.nodes.filter(n => n.kind === 'tag').map(n => n.id)
  const rank = new Map(tagIds.map((id, i) => [id, i]))
  const members = new Map(tagIds.map(id => [id, []]))
  const groupOf = new Map()
  for (const e of graph.edges) {
    if (e.kind !== 'tag' || !rank.has(e.target)) continue
    members.get(e.target).push(e.source)
    const held = groupOf.get(e.source)
    if (held === undefined || rank.get(e.target) < rank.get(held)) groupOf.set(e.source, e.target)
  }

  const groups = new Map()
  const add = (key, node) => {
    if (!groups.has(key)) groups.set(key, [])
    groups.get(key).push(node)
  }
  for (const n of graph.nodes) {
    if (n.kind === 'memory') add(groupOf.get(n.id) || '', n)
    else if (n.kind === 'skill') add('skills', n)
  }
  const order = [
    ...tagIds.filter(id => groups.has(id)),
    ...(groups.has('') ? [''] : []),
    ...(groups.has('skills') ? ['skills'] : [])
  ]
  const weights = order.map(key => Math.sqrt(groups.get(key).length) + 0.6)
  const total = weights.reduce((a, b) => a + b, 0) || 1

  const pos = new Map()
  const sectors = []
  // The sectors leave a gap at the top, under the date of the rim.
  let start = -Math.PI / 2 + TOP_GAP / 2
  order.forEach((key, index) => {
    const width = ((2 * Math.PI - TOP_GAP) * weights[index]) / total
    const pad = Math.min(0.06, width * 0.12)
    const inside = groups
      .get(key)
      .slice()
      .sort((a, b) => (a.ts || 0) - (b.ts || 0) || (a.id < b.id ? -1 : 1))
    inside.forEach((n, i) => {
      const angle = start + pad + (((i + 1) * GOLDEN) % 1) * (width - 2 * pad)
      const r = hub + (rim - hub) * age(n.ts)
      pos.set(n.id, { x: r * Math.cos(angle), y: r * Math.sin(angle) })
    })
    const mid = start + width / 2
    sectors.push({ key, start, end: start + width, mid })
    if (rank.has(key)) pos.set(key, { x: (rim + 26) * Math.cos(mid), y: (rim + 26) * Math.sin(mid), angle: mid })
    start += width
  })
  // A tag whose rows all sit in the sector of a more common tag: at the rim,
  // in the direction of its rows.
  for (const id of tagIds) {
    if (pos.has(id)) continue
    let x = 0
    let y = 0
    for (const m of members.get(id)) {
      const p = pos.get(m)
      if (p) {
        x += p.x
        y += p.y
      }
    }
    const angle = x || y ? Math.atan2(y, x) : 0
    pos.set(id, { x: (rim + 48) * Math.cos(angle), y: (rim + 48) * Math.sin(angle), angle })
  }
  return { pos, sectors, lo, hi, hub, rim }
}

function nodeRadius(n) {
  if (n.kind === 'tag') return 4
  if (n.kind === 'skill') return 4 + Math.min(5, Math.sqrt(n.uses || 0))
  return 3.5 + Math.min(3.5, Math.log10(1 + (n.chars || 0) / 200) * 2)
}

function day(stamp) {
  return stamp ? new Date(stamp * 1000).toLocaleDateString() : ''
}

function when(iso) {
  return iso ? new Date(iso).toLocaleString() : ''
}

// ── drawing ─────────────────────────────────────────────────────────────────

const COLOR_VARS = {
  accent: '--ui-accent',
  text: '--ui-text-primary',
  secondary: '--ui-text-secondary',
  tertiary: '--ui-text-tertiary',
  stroke: '--ui-stroke-secondary'
}

/** The theme's colours as the canvas can take them: read from a hidden
 *  element that the variables are applied to, so the browser resolves them. */
function themeColors(probe) {
  const out = {}
  for (const [name, variable] of Object.entries(COLOR_VARS)) {
    probe.style.color = `var(${variable}, currentColor)`
    out[name] = getComputedStyle(probe).color
  }
  out.font = getComputedStyle(probe).fontFamily
  return out
}

function shape(ctx, n, x, y, r) {
  ctx.beginPath()
  if (n.kind === 'skill') {
    ctx.moveTo(x, y - r * 1.25)
    ctx.lineTo(x + r * 1.25, y)
    ctx.lineTo(x, y + r * 1.25)
    ctx.lineTo(x - r * 1.25, y)
    ctx.closePath()
  } else if (n.kind === 'tag') {
    ctx.moveTo(x, y - r * 1.2)
    ctx.lineTo(x + r * 1.1, y + r * 0.9)
    ctx.lineTo(x - r * 1.1, y + r * 0.9)
    ctx.closePath()
  } else if (n.handoff) {
    ctx.rect(x - r, y - r, r * 2, r * 2)
  } else {
    ctx.arc(x, y, r, 0, Math.PI * 2)
  }
}

function draw(canvas, probe, scene) {
  const { graph, placed, size, view, hover, selected, compact } = scene
  const dpr = window.devicePixelRatio || 1
  const ctx = canvas.getContext('2d')
  if (!ctx) return
  const colors = themeColors(probe)
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
  ctx.clearRect(0, 0, size.w, size.h)
  ctx.translate(size.w / 2 + view.x, size.h / 2 + view.y)
  ctx.scale(view.k, view.k)
  const px = 1 / view.k
  // a narrow picture is crowded: smaller nodes there
  const grow = (compact ? 0.7 : 1) / Math.sqrt(view.k)
  const label = (text, x, y, align, color, alpha) => {
    ctx.font = `${11 * px}px ${colors.font}`
    ctx.textAlign = align
    ctx.textBaseline = 'middle'
    ctx.globalAlpha = alpha
    ctx.fillStyle = color
    ctx.fillText(text, x, y)
  }

  if (!graph.nodes.length) return
  // the time axis: three rings, the oldest day in the centre
  ctx.lineWidth = px
  ctx.strokeStyle = colors.stroke
  ;[0, 0.5, 1].forEach(step => {
    const r = placed.hub + (placed.rim - placed.hub) * step
    ctx.globalAlpha = 0.5
    ctx.beginPath()
    ctx.arc(0, 0, r, 0, Math.PI * 2)
    ctx.stroke()
  })
  if (placed.hi > placed.lo) {
    // the newest day above the rim, the oldest inside the hub: no node is
    // drawn in either place
    label(day(placed.hi), 0, -placed.rim - 9 * px, 'center', colors.tertiary, 0.95)
    label(day(placed.lo), 0, 0, 'center', colors.tertiary, 0.95)
  }

  const focus = selected || hover
  const near = new Set()
  if (focus) {
    for (const e of graph.edges) {
      if (e.source === focus) near.add(e.target)
      if (e.target === focus) near.add(e.source)
    }
  }
  for (const e of graph.edges) {
    const a = placed.pos.get(e.source)
    const b = placed.pos.get(e.target)
    if (!a || !b) continue
    const lit = focus && (e.source === focus || e.target === focus)
    // At rest only the related lines are drawn: a row's tag is its sector,
    // and one skill many rows name would cover the picture. The node in
    // focus shows all of its lines.
    if (e.kind !== 'similar' && !lit) continue
    ctx.strokeStyle = e.kind === 'similar' ? colors.secondary : colors.accent
    ctx.globalAlpha = lit ? 0.9 : focus ? 0.08 : 0.3
    ctx.lineWidth = (lit ? 1.6 : 1) * px
    ctx.beginPath()
    ctx.moveTo(a.x, a.y)
    ctx.lineTo(b.x, b.y)
    ctx.stroke()
  }

  for (const n of graph.nodes) {
    const p = placed.pos.get(n.id)
    if (!p) continue
    const r = nodeRadius(n) * grow
    const dim = focus && n.id !== focus && !near.has(n.id)
    const color = n.kind === 'memory' ? colors.accent : n.kind === 'skill' ? colors.secondary : colors.tertiary
    ctx.globalAlpha = dim ? 0.18 : n.kind === 'memory' && n.target === 'user' ? 0.6 : 0.92
    shape(ctx, n, p.x, p.y, r)
    if (n.staging) {
      ctx.lineWidth = 1.4 * px
      ctx.strokeStyle = color
      ctx.stroke()
    } else {
      ctx.fillStyle = color
      ctx.fill()
    }
    if (n.instruction) {
      ctx.lineWidth = 1.2 * px
      ctx.strokeStyle = color
      ctx.beginPath()
      ctx.arc(p.x, p.y, r + 3 * px, 0, Math.PI * 2)
      ctx.stroke()
    }
    if (n.id === selected) {
      ctx.globalAlpha = 1
      ctx.lineWidth = 2 * px
      ctx.strokeStyle = colors.text
      ctx.beginPath()
      ctx.arc(p.x, p.y, r + 6 * px, 0, Math.PI * 2)
      ctx.stroke()
    }
    // Every tag is named where its name fits beside the picture; on a narrow
    // page a name is written for the node in focus and its neighbours only.
    const named = (n.kind === 'tag' && !compact) || n.id === focus || (near.has(n.id) && focus) || view.k >= 2.2
    if (named) {
      // a tag's name points away from the centre; the name of a node far to
      // the right is written to its left, inside the picture
      const right = n.kind === 'tag' ? Math.cos(p.angle || 0) >= 0 : p.x < placed.rim * 0.35
      const text = n.label.length > 48 ? `${n.label.slice(0, 47)}…` : n.label
      label(
        text,
        p.x + (right ? r + 5 * px : -r - 5 * px),
        p.y,
        right ? 'left' : 'right',
        n.id === focus ? colors.text : colors.secondary,
        dim ? 0.3 : 1
      )
    }
  }
  ctx.globalAlpha = 1
}

// ── page ────────────────────────────────────────────────────────────────────

const text = (variable, size) => ({ color: `var(${variable})`, fontSize: size })
const STYLE = {
  page: { display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0, fontSize: '0.8125rem' },
  head: { padding: '12px 16px 8px', display: 'flex', flexDirection: 'column', gap: 8 },
  title: { fontSize: '1rem', fontWeight: 600 },
  bar: { display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 6 },
  control: {
    font: 'inherit',
    fontSize: '0.75rem',
    padding: '3px 9px',
    borderRadius: 6,
    border: '1px solid var(--ui-stroke-secondary)',
    background: 'transparent',
    color: 'var(--ui-text-secondary)',
    cursor: 'pointer'
  },
  pressed: { borderColor: 'var(--ui-accent)', color: 'var(--ui-accent)' },
  input: { cursor: 'text', minWidth: 200, flex: '1 1 200px', maxWidth: 320 },
  body: { display: 'flex', flex: '1 1 0', minHeight: 0, borderTop: '1px solid var(--ui-stroke-secondary)' },
  stage: { position: 'relative', flex: '1 1 0', minWidth: 0, minHeight: 0, overflow: 'hidden' },
  canvas: { display: 'block', width: '100%', height: '100%', touchAction: 'none' },
  legend: {
    position: 'absolute',
    left: 12,
    bottom: 10,
    display: 'flex',
    flexWrap: 'wrap',
    gap: '2px 12px',
    right: 12,
    pointerEvents: 'none',
    ...text('--ui-text-tertiary', '0.75rem')
  },
  legendBelow: {
    display: 'flex',
    flexWrap: 'wrap',
    gap: '4px 12px',
    padding: '8px 14px',
    ...text('--ui-text-tertiary', '0.75rem')
  },
  center: {
    position: 'absolute',
    inset: 0,
    display: 'flex',
    flexDirection: 'column',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 6,
    padding: 24,
    textAlign: 'center',
    ...text('--ui-text-secondary', '0.8125rem')
  },
  panel: {
    width: PANEL_WIDTH,
    flex: `0 0 ${PANEL_WIDTH}px`,
    borderLeft: '1px solid var(--ui-stroke-secondary)',
    padding: 14,
    overflow: 'auto',
    display: 'flex',
    flexDirection: 'column',
    gap: 8
  },
  panelBelow: {
    flex: '0 0 auto',
    minHeight: 120,
    borderTop: '1px solid var(--ui-stroke-secondary)',
    padding: 14
  },
  rowText: {
    whiteSpace: 'pre-wrap',
    overflowWrap: 'anywhere',
    lineHeight: 1.45,
    userSelect: 'text',
    ...text('--ui-text-secondary', '0.78rem')
  },
  chip: {
    display: 'inline-block',
    padding: '1px 7px',
    marginRight: 4,
    marginBottom: 4,
    borderRadius: 999,
    border: '1px solid var(--ui-stroke-secondary)',
    ...text('--ui-text-tertiary', '0.75rem')
  },
  link: {
    display: 'block',
    width: '100%',
    textAlign: 'left',
    font: 'inherit',
    padding: '2px 0',
    border: 0,
    background: 'transparent',
    cursor: 'pointer',
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap',
    ...text('--ui-text-secondary', '0.75rem')
  }
}

/** A legend mark, drawn the way the canvas draws that kind of node. */
function Mark({ kind, variable }) {
  const shapes = {
    memory: jsx('circle', { cx: 6, cy: 6, r: 4, fill: 'currentColor' }),
    instruction: [
      jsx('circle', { cx: 6, cy: 6, r: 2.6, fill: 'currentColor' }, 'dot'),
      jsx('circle', { cx: 6, cy: 6, r: 4.8, fill: 'none', stroke: 'currentColor', strokeWidth: 1 }, 'ring')
    ],
    handoff: jsx('rect', { x: 2.5, y: 2.5, width: 7, height: 7, fill: 'currentColor' }),
    staging: jsx('circle', { cx: 6, cy: 6, r: 3.8, fill: 'none', stroke: 'currentColor', strokeWidth: 1.3 }),
    skill: jsx('path', { d: 'M6 1 L11 6 L6 11 L1 6 Z', fill: 'currentColor' }),
    tag: jsx('path', { d: 'M6 2 L10.5 10 L1.5 10 Z', fill: 'currentColor' })
  }
  return jsx('svg', {
    width: 12,
    height: 12,
    viewBox: '0 0 12 12',
    'aria-hidden': true,
    style: { color: `var(${variable})`, flex: '0 0 12px' },
    children: shapes[kind]
  })
}

function Toggle({ label, on, onChange, base }) {
  return jsx('button', {
    type: 'button',
    'aria-pressed': on,
    style: on ? { ...base, ...STYLE.pressed } : base,
    onClick: () => onChange(!on),
    children: label
  })
}

function Fact({ name, value }) {
  return jsxs('div', {
    style: { display: 'flex', gap: 8, ...text('--ui-text-tertiary', '0.75rem') },
    children: [
      jsx('span', { style: { flex: '0 0 92px' }, children: name }),
      jsx('span', { style: { color: 'var(--ui-text-secondary)', overflowWrap: 'anywhere' }, children: value })
    ]
  })
}

function Detail({ node, graph, rest, onPick }) {
  const t = usePluginI18n(ID)
  const [row, setRow] = useState(null)
  const memoryId = node && node.kind === 'memory' ? node.id : ''

  useEffect(() => {
    setRow(null)
    if (!memoryId) return undefined
    let live = true
    rest(`/row?id=${encodeURIComponent(memoryId)}`)
      .then(answer => live && setRow(answer))
      .catch(error => live && setRow({ available: false, reason: String((error && error.message) || error) }))
    return () => {
      live = false
    }
  }, [memoryId, rest])

  if (!node) return jsx('div', { style: text('--ui-text-tertiary', '0.78rem'), children: t('pick') })

  const byId = new Map(graph.nodes.map(n => [n.id, n]))
  const linked = graph.edges
    .filter(e => e.source === node.id || e.target === node.id)
    .map(e => byId.get(e.source === node.id ? e.target : e.source))
    .filter(Boolean)
  const kind = node.kind === 'memory' ? t('kindMemory') : node.kind === 'skill' ? t('kindSkill') : t('kindTag')
  const flags = [
    node.instruction && t('instruction'),
    node.handoff && t('handoff'),
    node.staging && t('staging'),
    node.target === 'user' && t('userTarget'),
    node.kind === 'memory' && !node.embedded && t('noVector')
  ].filter(Boolean)

  const parts = [
    jsx('div', { style: text('--ui-text-tertiary', '0.75rem'), children: [kind, ...flags].join(' · ') }, 'kind'),
    jsx('div', { style: { fontWeight: 600, overflowWrap: 'anywhere' }, children: node.label }, 'label')
  ]
  if (node.kind === 'memory') {
    parts.push(
      jsx('div', { children: node.tags.map(tag => jsx('span', { style: STYLE.chip, children: tag }, tag)) }, 'tags'),
      jsx(Fact, { name: t('created'), value: when(node.created_at) }, 'created'),
      jsx(Fact, { name: t('updated'), value: when(node.updated_at) }, 'updated'),
      jsx(Fact, { name: 'memory_id', value: node.id }, 'id'),
      jsx(Fact, { name: '', value: t('size', node.chars) }, 'size')
    )
    const body = !row
      ? jsx('div', { style: text('--ui-text-tertiary', '0.75rem'), children: t('readingRow') }, 'body')
      : !row.available
        ? jsx('div', { style: STYLE.rowText, children: row.reason }, 'body')
        : !row.found
          ? jsx('div', { style: STYLE.rowText, children: t('gone') }, 'body')
          : jsxs(
              'div',
              {
                children: [
                  jsx('div', { style: STYLE.rowText, children: row.row.content }),
                  row.row.cut &&
                    jsx('div', { style: text('--ui-text-tertiary', '0.75rem'), children: t('cut', row.row.chars) })
                ]
              },
              'body'
            )
    parts.push(body)
  } else if (node.kind === 'skill') {
    parts.push(
      jsx(Fact, { name: t('hosts'), value: node.hosts.join(', ') }, 'hosts'),
      jsx(Fact, { name: t('chunks'), value: String(node.chunks) }, 'chunks'),
      jsx(Fact, { name: t('uses'), value: String(node.uses) }, 'uses'),
      jsx(Fact, { name: t('created'), value: when(node.created_at) }, 'created'),
      jsx(Fact, { name: t('updated'), value: when(node.updated_at) }, 'updated')
    )
  } else {
    parts.push(
      jsx('div', { style: text('--ui-text-tertiary', '0.75rem'), children: t('rowsWithTag', node.count) }, 'count')
    )
  }
  if (linked.length) {
    parts.push(
      jsx('div', { style: { ...text('--ui-text-tertiary', '0.75rem'), marginTop: 6 }, children: t('related') }, 'rel'),
      jsx(
        'div',
        {
          children: linked.slice(0, 60).map(other =>
            jsx(
              'button',
              { type: 'button', style: STYLE.link, title: other.label, onClick: () => onPick(other.id), children: other.label },
              other.id
            )
          )
        },
        'links'
      )
    )
  }
  return jsx('div', { style: { display: 'flex', flexDirection: 'column', gap: 6 }, children: parts })
}

function MemoryPage({ rest }) {
  const t = usePluginI18n(ID)
  const [limit, setLimit] = useState(300)
  const [days, setDays] = useState(0)
  const [state, setState] = useState({ phase: 'loading' })
  const [filter, setFilter] = useState({ memories: true, skills: true, tags: true, usedOnly: false, query: '' })
  const [size, setSize] = useState({ w: 0, h: 0 })
  const [view, setView] = useState({ x: 0, y: 0, k: 1 })
  const [hover, setHover] = useState('')
  const [selected, setSelected] = useState('')
  const [pageWidth, setPageWidth] = useState(0)
  const body = useRef(null)
  const stage = useRef(null)
  const canvas = useRef(null)
  const probe = useRef(null)
  const request = useRef(0)
  const drag = useRef(null)

  const load = useCallback(() => {
    const mine = ++request.current
    setState(held => ({ ...held, phase: 'loading' }))
    rest(`/graph?limit=${limit}&days=${days}`)
      .then(answer => {
        if (mine !== request.current) return
        setState(answer && answer.available ? { phase: 'ready', payload: answer } : { phase: 'off', reason: answer && answer.reason })
      })
      .catch(error => {
        if (mine === request.current) setState({ phase: 'failed', reason: String((error && error.message) || error) })
      })
  }, [rest, limit, days])

  useEffect(() => {
    load()
  }, [load])

  // the canvas follows its container, and a narrow page stacks the panel
  useEffect(() => {
    const el = stage.current
    const outer = body.current
    if (!el || !outer) return undefined
    const observer = new ResizeObserver(entries => {
      for (const entry of entries) {
        const box = entry.contentRect
        if (entry.target === el) setSize({ w: Math.floor(box.width), h: Math.floor(box.height) })
        else setPageWidth(Math.floor(box.width))
      }
    })
    observer.observe(el)
    observer.observe(outer)
    return () => observer.disconnect()
  }, [])

  // A narrow page stacks: the graph keeps a height it can be read at, the
  // detail panel follows it, and the page scrolls.
  const narrow = pageWidth > 0 && pageWidth < NARROW_BELOW
  const stageStyle = narrow
    ? { ...STYLE.stage, flex: '0 0 auto', height: Math.max(320, Math.min(pageWidth, 560)) }
    : STYLE.stage

  const payload = state.payload
  const graph = useMemo(() => (payload ? visibleGraph(payload, filter) : { nodes: [], edges: [] }), [payload, filter])
  const rim = Math.max(90, Math.min(size.w, size.h) / 2 - (narrow ? 64 : 86))
  const placed = useMemo(() => layoutGraph(graph, rim), [graph, rim])
  const picked = useMemo(() => graph.nodes.find(n => n.id === selected) || null, [graph, selected])
  // what is drawn, after the filter: the label of the canvas says this
  const shown = useMemo(() => {
    const count = kind => graph.nodes.filter(n => n.kind === kind).length
    return { memories: count('memory'), skills: count('skill'), tags: count('tag') }
  }, [graph])

  useEffect(() => {
    const el = canvas.current
    if (!el || !probe.current || !size.w || !size.h) return
    const dpr = window.devicePixelRatio || 1
    if (el.width !== Math.round(size.w * dpr) || el.height !== Math.round(size.h * dpr)) {
      el.width = Math.round(size.w * dpr)
      el.height = Math.round(size.h * dpr)
    }
    draw(el, probe.current, { graph, placed, size, view, hover, selected: picked ? picked.id : '', compact: narrow })
  }, [graph, placed, size, view, hover, picked, narrow])

  const nodeAt = useCallback(
    (clientX, clientY) => {
      const el = canvas.current
      if (!el) return ''
      const box = el.getBoundingClientRect()
      const x = (clientX - box.left - size.w / 2 - view.x) / view.k
      const y = (clientY - box.top - size.h / 2 - view.y) / view.k
      let best = ''
      let bestDistance = (10 / view.k) ** 2
      for (const n of graph.nodes) {
        const p = placed.pos.get(n.id)
        if (!p) continue
        const d = (p.x - x) ** 2 + (p.y - y) ** 2
        if (d < bestDistance) {
          bestDistance = d
          best = n.id
        }
      }
      return best
    },
    [graph, placed, size, view]
  )

  // wheel zoom needs a listener that may cancel the scroll
  useEffect(() => {
    const el = canvas.current
    if (!el) return undefined
    const onWheel = event => {
      event.preventDefault()
      const box = el.getBoundingClientRect()
      const cx = event.clientX - box.left - box.width / 2
      const cy = event.clientY - box.top - box.height / 2
      setView(held => {
        const k = Math.max(0.4, Math.min(8, held.k * Math.exp(-event.deltaY * 0.0015)))
        const ratio = k / held.k
        return { k, x: cx - (cx - held.x) * ratio, y: cy - (cy - held.y) * ratio }
      })
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [])

  const onPointerDown = event => {
    drag.current = { x: event.clientX, y: event.clientY, view, moved: false }
    event.currentTarget.setPointerCapture(event.pointerId)
  }
  const onPointerMove = event => {
    const held = drag.current
    if (held) {
      const dx = event.clientX - held.x
      const dy = event.clientY - held.y
      if (Math.abs(dx) + Math.abs(dy) > 3) held.moved = true
      if (held.moved) setView({ ...held.view, x: held.view.x + dx, y: held.view.y + dy })
      return
    }
    const id = nodeAt(event.clientX, event.clientY)
    if (id !== hover) setHover(id)
  }
  const onPointerUp = event => {
    const held = drag.current
    drag.current = null
    if (held && !held.moved) setSelected(nodeAt(event.clientX, event.clientY))
  }

  // A narrow page is likely a touch screen: controls a finger can hit.
  const control = narrow ? { ...STYLE.control, minHeight: 44, minWidth: 44, padding: '8px 12px' } : STYLE.control
  const select = (value, options, onChange, name) =>
    jsx('select', {
      'aria-label': name,
      style: control,
      value: String(value),
      onChange: event => onChange(Number(event.target.value)),
      children: options.map(([key, label]) => jsx('option', { value: String(key), children: label }, key))
    })
  const flip = key => on => setFilter(held => ({ ...held, [key]: on }))
  const stats = payload ? payload.stats : null

  const notes = []
  if (stats && stats.truncated) notes.push(t('truncated', stats))
  if (stats && stats.not_embedded) notes.push(t('notEmbedded', stats.not_embedded))
  if (payload) notes.push(...payload.notes)

  let overlay = null
  if (state.phase === 'off' || state.phase === 'failed') {
    overlay = jsxs('div', {
      style: STYLE.center,
      role: 'alert',
      children: [
        jsx('div', { style: { fontWeight: 600 }, children: t(state.phase === 'off' ? 'unavailable' : 'failed') }),
        jsx('div', { style: { maxWidth: 520 }, children: state.reason || '' })
      ]
    })
  } else if (!payload) {
    overlay = jsx('div', { style: STYLE.center, role: 'status', children: t('loading') })
  } else if (!graph.nodes.length) {
    overlay = jsx('div', { style: STYLE.center, children: t(payload.nodes.length ? 'emptyFilter' : 'empty') })
  }

  const legend = [
    ['memory', 'legendMemory', '--ui-accent'],
    ['instruction', 'legendInstruction', '--ui-accent'],
    ['handoff', 'legendHandoff', '--ui-accent'],
    ['staging', 'legendStaging', '--ui-accent'],
    ['skill', 'legendSkill', '--ui-text-secondary'],
    ['tag', 'legendTag', '--ui-text-tertiary']
  ]

  const legendRow = jsxs('div', {
    style: narrow ? STYLE.legendBelow : STYLE.legend,
    children: [
      ...legend.map(([kind, key, variable]) =>
        jsxs(
          'span',
          {
            style: { display: 'inline-flex', alignItems: 'center', gap: 4 },
            children: [jsx(Mark, { kind, variable }), t(key)]
          },
          key
        )
      ),
      jsx('span', { children: t('legendTime') }, 'time')
    ]
  })

  return jsxs('div', {
    style: narrow ? { ...STYLE.page, overflowY: 'auto' } : STYLE.page,
    children: [
      jsxs('div', {
        style: STYLE.head,
        children: [
          jsxs('div', {
            style: { display: 'flex', alignItems: 'baseline', gap: 12, flexWrap: 'wrap' },
            children: [
              jsx('div', { style: STYLE.title, children: t('title') }),
              jsx('div', {
                style: text('--ui-text-tertiary', '0.75rem'),
                children: stats ? t('subtitle', stats) : ''
              })
            ]
          }),
          jsxs('div', {
            style: STYLE.bar,
            children: [
              jsx(Toggle, { label: t('memories'), on: filter.memories, onChange: flip('memories'), base: control }),
              jsx(Toggle, { label: t('skills'), on: filter.skills, onChange: flip('skills'), base: control }),
              jsx(Toggle, { label: t('tags'), on: filter.tags, onChange: flip('tags'), base: control }),
              jsx(Toggle, { label: t('usedOnly'), on: filter.usedOnly, onChange: flip('usedOnly'), base: control }),
              select(limit, LIMITS.map(n => [n, t('rows', n)]), setLimit, t('memories')),
              select(days, WINDOWS.map(n => [n, n ? t('lastDays', n) : t('allTime')]), setDays, t('allTime')),
              jsx('input', {
                type: 'search',
                'aria-label': t('search'),
                placeholder: t('search'),
                style: { ...control, ...STYLE.input },
                value: filter.query,
                onChange: event => {
                  const query = event.target.value
                  setFilter(held => ({ ...held, query }))
                }
              }),
              jsx('button', {
                type: 'button',
                style: control,
                onClick: () => setView({ x: 0, y: 0, k: 1 }),
                children: t('fit')
              }),
              jsx('button', {
                type: 'button',
                style: control,
                disabled: state.phase === 'loading',
                onClick: load,
                children: t('refresh')
              })
            ]
          }),
          notes.length
            ? jsx('div', {
                style: text('--ui-text-tertiary', '0.75rem'),
                children: notes.map((note, i) => jsx('div', { children: note }, i))
              })
            : null
        ]
      }),
      jsxs('div', {
        ref: body,
        style: narrow ? { ...STYLE.body, flexDirection: 'column', flex: '0 0 auto' } : STYLE.body,
        children: [
          jsxs('div', {
            ref: stage,
            style: stageStyle,
            children: [
              jsx('span', { ref: probe, 'aria-hidden': true, style: { display: 'none' } }),
              jsx('canvas', {
                ref: canvas,
                role: 'img',
                'aria-label': stats ? t('canvasLabel', shown) : t('title'),
                style: { ...STYLE.canvas, cursor: hover ? 'pointer' : 'grab' },
                onPointerDown,
                onPointerMove,
                onPointerUp,
                onPointerLeave: () => setHover('')
              }),
              overlay,
              narrow ? null : legendRow
            ]
          }),
          narrow ? legendRow : null,
          jsx('div', {
            style: narrow ? STYLE.panelBelow : STYLE.panel,
            children: jsx(Detail, { node: picked, graph, rest, onPick: setSelected })
          })
        ]
      })
    ]
  })
}

export default {
  id: ID, // the plugin's id in Hermes; the backend is /api/plugins/oracle/
  name: 'Oracle Memory',
  register(ctx) {
    ctx.i18n.register(STRINGS)
    // GET /status, /graph and /row of dashboard/plugin_api.py
    const rest = path => ctx.rest(path, { timeoutMs: 45000 })
    ctx.registerMany([
      { id: 'page', area: ROUTES_AREA, data: { path: ROUTE }, render: () => jsx(MemoryPage, { rest }) },
      { id: 'nav', area: SIDEBAR_NAV_AREA, data: { path: ROUTE, label: STRINGS.en.nav, codicon: 'database' } },
      {
        id: 'open',
        area: PALETTE_AREA,
        data: {
          id: 'oracle-memory.open',
          label: STRINGS.en.open,
          keywords: ['oracle', 'memory', 'graph', 'skills'],
          run: () => host.navigate(ROUTE)
        }
      }
    ])
  }
}
