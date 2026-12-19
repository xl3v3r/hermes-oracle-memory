/**
 * Oracle Memory: the memory view of the hermes-oracle-memory plugin.
 *
 * A page of the Hermes desktop app and web app that draws what the Oracle
 * store holds as a constellation that can be turned: the newest fact rows,
 * the skills of the shared corpus, and the tags that group them. The rows
 * that share their most common tag form a cluster with a colour of its own.
 * Time runs outward: the oldest row is nearest the core, the newest on the
 * outer shell, and a scrubber shows the store as it stood at five points in
 * time. A line joins two rows whose vectors are close, and a row to a skill
 * it names.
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
const PLASTIC = 0.7548776662466927
const LIMITS = [100, 300, 1000]
const WINDOWS = [0, 7, 30, 90, 365]
const PANEL_WIDTH = 340
// Below this width of the page the detail panel goes under the graph.
const NARROW_BELOW = 760
// The constellation is a ball of radius 1: the oldest row on the core shell,
// the newest on the outer one, the name of a tag outside it.
const CORE = 0.22
const TAG_SHELL = 1.14
// The eye's distance from the centre, in radii of the outer shell.
const EYE = 3.4
// Radians a second, while the constellation turns by itself.
const SPIN = 0.11
// Points in time on the scrubber; the last one is now.
const STOPS = 5
const HOME = { yaw: 0.5, pitch: 0.32, zoom: 1 }
// One colour of the theme a cluster, the largest cluster first. The clusters
// past these share one colour.
const CLUSTER_VARS = ['--ui-red', '--ui-purple', '--ui-cyan', '--ui-green', '--ui-orange', '--ui-blue', '--ui-yellow']
const BASE_VARS = ['--ui-accent', '--ui-text-primary', '--ui-text-secondary', '--ui-text-tertiary', '--ui-stroke-secondary']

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
    legendTime: 'older in the core, newer on the outer shell',
    hint: 'drag to orbit · scroll to zoom',
    canvasLabel: s => `Constellation of ${s.memories} memories, ${s.skills} skills and ${s.tags} tags`,
    counts: s => `${s.memories} memories · ${s.skills} skills · ${s.tags} tags`,
    rotationOn: 'Rotation: on',
    rotationOff: 'Rotation: off',
    showKey: 'Show cluster key',
    hideKey: 'Hide cluster key',
    otherClusters: 'Other tags',
    unclustered: 'Unclustered',
    skillCluster: 'Skills',
    timeGroup: 'Point in time',
    older: 'older',
    now: 'now',
    stopNow: 'Now',
    asOf: d => `As of ${d}`,
    tipSkill: n => `skill · ${n} recorded uses`,
    tipTag: n => `tag · ${n} shown rows`,
    fit: 'Fit'
  }
}

// ── data ────────────────────────────────────────────────────────────────────

/** The cluster of every memory: the most common of its tags that the picture
 *  shows. The largest clusters get a colour each (`tone`, -1 past the last
 *  colour). Read from the whole answer, so a filter never recolours a row. */
export function clustersOf(payload) {
  const count = new Map()
  for (const n of payload.nodes) if (n.kind === 'tag') count.set(n.id, n.count || 0)
  const primary = new Map()
  for (const e of payload.edges) {
    if (e.kind !== 'tag' || !count.has(e.target)) continue
    const held = primary.get(e.source)
    const more = held === undefined ? 1 : count.get(e.target) - count.get(held)
    if (more > 0 || (more === 0 && e.target < held)) primary.set(e.source, e.target)
  }
  const size = new Map()
  for (const tag of primary.values()) size.set(tag, (size.get(tag) || 0) + 1)
  const order = [...size.keys()].sort((a, b) => size.get(b) - size.get(a) || (a < b ? -1 : 1))
  const tone = new Map(order.map((tag, i) => [tag, i < CLUSTER_VARS.length ? i : -1]))
  return { primary, order, tone }
}

/** The nodes and edges the filter and the point in time leave. A tag stays
 *  only while a shown memory carries it. */
export function visibleGraph(payload, filter) {
  const query = filter.query.trim().toLowerCase()
  const until = filter.until === undefined ? Infinity : filter.until
  const matches = n =>
    (!n.ts || n.ts <= until) &&
    (!query || `${n.label}\n${n.id}\n${(n.tags || []).join(' ')}\n${n.snippet || ''}`.toLowerCase().includes(query))
  const kept = payload.nodes.filter(n => {
    if (n.kind === 'memory') return filter.memories && matches(n)
    if (n.kind === 'skill') return filter.skills && (!filter.usedOnly || n.uses > 0) && matches(n)
    return true
  })
  const ids = new Set(kept.map(n => n.id))
  const edges = payload.edges.filter(e => ids.has(e.source) && ids.has(e.target))
  const carried = new Set(edges.filter(e => e.kind === 'tag').map(e => e.target))
  const nodes = kept.filter(n => n.kind !== 'tag' || carried.has(n.id))
  return { nodes, edges: edges.filter(e => e.kind !== 'tag' || carried.has(e.target)) }
}

/** The points in time of the scrubber, oldest first: a node is shown at a
 *  stop when it was written by then. Each stop shows a fifth more of the
 *  memories than the one before it, whatever the gaps between their dates;
 *  the last stop is now. Without two dates to tell apart, every stop is now. */
export function timeStops(payload) {
  const stamps = kind =>
    payload.nodes
      .filter(n => n.kind === kind && n.ts)
      .map(n => n.ts)
      .sort((a, b) => a - b)
  const memories = stamps('memory')
  const dated = memories.length ? memories : stamps('skill')
  const flat = !(dated[dated.length - 1] > dated[0])
  const stops = []
  for (let i = 1; i <= STOPS; i++) {
    stops.push(i === STOPS || flat ? Infinity : dated[Math.max(0, Math.ceil((dated.length * i) / STOPS) - 1)])
  }
  return stops
}

const unit = v => {
  const length = Math.hypot(v.x, v.y, v.z)
  return length > 1e-9 ? { x: v.x / length, y: v.y / length, z: v.z / length } : null
}
const cross = (a, b) => ({ x: a.y * b.z - a.z * b.y, y: a.z * b.x - a.x * b.z, z: a.x * b.y - a.y * b.x })

/** Where every node of the answer sits in the ball. Deterministic, and read
 *  from the whole answer: the same rows give the same picture, and a filter
 *  or a point in time hides nodes without moving the others. */
export function layoutGraph(payload, clusters) {
  // Time runs outward by rank, not by date: the oldest memory on the core
  // shell, the newest on the outer one and the others evenly between,
  // whatever the gaps between their dates. The skills likewise.
  const age = new Map()
  for (const kind of ['memory', 'skill']) {
    const dated = payload.nodes
      .filter(n => n.kind === kind && n.ts)
      .sort((a, b) => a.ts - b.ts || (a.id < b.id ? -1 : 1))
    dated.forEach((n, i) => age.set(n.id, dated.length > 1 ? i / (dated.length - 1) : 0.5))
  }

  const groups = new Map()
  const add = (key, node) => {
    if (!groups.has(key)) groups.set(key, [])
    groups.get(key).push(node)
  }
  for (const n of payload.nodes) {
    if (n.kind === 'memory') add(clusters.primary.get(n.id) || '', n)
    else if (n.kind === 'skill') add('skills', n)
  }
  const order = [
    ...clusters.order.filter(id => groups.has(id)),
    ...(groups.has('') ? [''] : []),
    ...(groups.has('skills') ? ['skills'] : [])
  ]
  const weights = order.map(key => Math.sqrt(groups.get(key).length) + 0.6)
  const total = weights.reduce((a, b) => a + b, 0) || 1

  const toward = new Map() // the direction of every memory and skill
  const axes = new Map()
  order.forEach((key, index) => {
    // the axes of the clusters are spread evenly over the sphere
    const up = 1 - (2 * (index + 0.5)) / order.length
    const ring = Math.sqrt(1 - up * up)
    const turn = 2 * Math.PI * GOLDEN * index
    const axis = { x: ring * Math.cos(turn), y: up, z: ring * Math.sin(turn) }
    axes.set(key, axis)
    // A cluster takes a cap of the sphere around its axis, as large as its
    // share of the rows and denser toward the axis: `cap` is 1 - cos of the
    // cap's half angle. The caps leave room between the clusters.
    const cap = order.length === 1 ? 1.8 : Math.min(1.6, (1.25 * weights[index]) / total)
    const side = unit(cross(axis, Math.abs(axis.y) > 0.9 ? { x: 1, y: 0, z: 0 } : { x: 0, y: 1, z: 0 }))
    const other = cross(axis, side)
    groups
      .get(key)
      .slice()
      .sort((a, b) => (a.ts || 0) - (b.ts || 0) || (a.id < b.id ? -1 : 1))
      .forEach((n, i) => {
        const along = 1 - (((i + 1) * GOLDEN) % 1) ** 1.2 * cap
        const out = Math.sqrt(Math.max(0, 1 - along * along))
        const around = 2 * Math.PI * (((i + 1) * PLASTIC) % 1)
        const u = Math.cos(around) * out
        const v = Math.sin(around) * out
        toward.set(n.id, {
          x: axis.x * along + side.x * u + other.x * v,
          y: axis.y * along + side.y * u + other.y * v,
          z: axis.z * along + side.z * u + other.z * v
        })
      })
  })

  // two rows whose vectors are close lean toward each other
  for (let pass = 0; pass < 2; pass++) {
    const pull = new Map()
    const lean = (id, d) => {
      const held = pull.get(id) || { x: 0, y: 0, z: 0, n: 0 }
      pull.set(id, { x: held.x + d.x, y: held.y + d.y, z: held.z + d.z, n: held.n + 1 })
    }
    for (const e of payload.edges) {
      if (e.kind !== 'similar') continue
      const a = toward.get(e.source)
      const b = toward.get(e.target)
      if (!a || !b) continue
      lean(e.source, b)
      lean(e.target, a)
    }
    for (const [id, sum] of pull) {
      const d = toward.get(id)
      const k = 0.4 / sum.n
      toward.set(id, unit({ x: d.x + sum.x * k, y: d.y + sum.y * k, z: d.z + sum.z * k }) || d)
    }
  }

  const pos = new Map()
  for (const n of payload.nodes) {
    const d = toward.get(n.id)
    if (!d) continue
    const r = CORE + (1 - CORE) * (age.has(n.id) ? age.get(n.id) : 0.5)
    pos.set(n.id, { x: d.x * r, y: d.y * r, z: d.z * r })
  }
  // The name of a tag floats outside the outer shell: on the axis of its
  // cluster, or in the direction of the rows that carry it.
  const sums = new Map()
  for (const e of payload.edges) {
    const d = e.kind === 'tag' && toward.get(e.source)
    if (!d) continue
    const held = sums.get(e.target) || { x: 0, y: 0, z: 0 }
    sums.set(e.target, { x: held.x + d.x, y: held.y + d.y, z: held.z + d.z })
  }
  for (const n of payload.nodes) {
    if (n.kind !== 'tag') continue
    const d = axes.get(n.id) || unit(sums.get(n.id) || { x: 0, y: 0, z: 0 }) || { x: 0, y: 1, z: 0 }
    pos.set(n.id, { x: d.x * TAG_SHELL, y: d.y * TAG_SHELL, z: d.z * TAG_SHELL })
  }
  return { pos }
}

function nodeRadius(n) {
  if (n.kind === 'tag') return 4
  if (n.kind === 'skill') return 4 + Math.min(5, Math.sqrt(n.uses || 0))
  return 3.5 + Math.min(3.5, Math.log10(1 + (n.chars || 0) / 200) * 2)
}

function day(stamp) {
  return stamp ? new Date(stamp * 1000).toLocaleDateString() : ''
}

function hour(stamp) {
  return stamp ? new Date(stamp * 1000).toLocaleString([], { dateStyle: 'short', timeStyle: 'short' }) : ''
}

function when(iso) {
  return iso ? new Date(iso).toLocaleString() : ''
}

// ── drawing ─────────────────────────────────────────────────────────────────

/** A colour of the theme as a style takes it. A theme without the cluster
 *  colours draws every cluster in its accent. */
const paint = variable => (CLUSTER_VARS.includes(variable) ? `var(${variable}, var(--ui-accent))` : `var(${variable})`)

/** The theme's colours as the canvas can take them: read from a hidden
 *  element that the variables are applied to, so the browser resolves them. */
function themeColors(probe) {
  const out = { of: {} }
  for (const variable of [...BASE_VARS, ...CLUSTER_VARS]) {
    const fallback = CLUSTER_VARS.includes(variable) ? 'var(--ui-accent, currentColor)' : 'currentColor'
    probe.style.color = `var(${variable}, ${fallback})`
    out.of[variable] = getComputedStyle(probe).color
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

/** One frame. The ball is drawn in `room`, the part of the stage the
 *  scrubber and the row under it leave; no name is written under a control
 *  listed in `room.covered`. Returns the nodes it drew, the
 *  farthest first, each with the place and the radius it was drawn at: what
 *  a pointer can hit. */
function draw(canvas, colors, scene, camera, room) {
  const { graph, placed, tones, size, hover, selected, compact, showTags } = scene
  const dpr = window.devicePixelRatio || 1
  const ctx = canvas.getContext('2d')
  if (!ctx) return []
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
  ctx.clearRect(0, 0, size.w, size.h)
  if (!graph.nodes.length) return []

  const cx = size.w / 2
  const cy = room.top + room.height / 2
  // the outer shell and the names outside it fit the room at zoom 1
  const half = Math.min(size.w, room.height) / 2
  const scale = (Math.max(40, half - Math.min(24, Math.max(12, half * 0.08))) / 1.28) * camera.zoom
  const cosYaw = Math.cos(camera.yaw)
  const sinYaw = Math.sin(camera.yaw)
  const cosPitch = Math.cos(camera.pitch)
  const sinPitch = Math.sin(camera.pitch)
  const seen = []
  const at = new Map()
  for (const n of graph.nodes) {
    if (n.kind === 'tag' && !showTags) continue
    const p = placed.pos.get(n.id)
    if (!p) continue
    const x = p.x * cosYaw + p.z * sinYaw
    const back = p.z * cosYaw - p.x * sinYaw
    const y = p.y * cosPitch - back * sinPitch
    const z = p.y * sinPitch + back * cosPitch // toward the eye
    const near = EYE / (EYE - z)
    const item = { n, x: cx + x * scale * near, y: cy - y * scale * near, z, near, r: 0 }
    seen.push(item)
    at.set(n.id, item)
  }
  seen.sort((a, b) => a.z - b.z)
  // what is far is fainter
  const fade = z => 0.4 + 0.6 * Math.max(0, Math.min(1, (z + TAG_SHELL) / (2 * TAG_SHELL)))

  // the time axis: the core shell and the outer shell, as the eye sees a sphere
  ctx.lineWidth = 1
  ctx.strokeStyle = colors.of['--ui-stroke-secondary']
  ctx.globalAlpha = 0.45
  for (const shell of [CORE, 1]) {
    ctx.beginPath()
    ctx.arc(cx, cy, ((shell * EYE) / Math.sqrt(EYE * EYE - shell * shell)) * scale, 0, Math.PI * 2)
    ctx.stroke()
  }

  // The picked node dims what it is not joined to. The node under the
  // pointer only shows its lines: a pointer crossing the picture does not
  // make it flicker.
  const joined = id => {
    const out = new Set()
    if (id) {
      for (const e of graph.edges) {
        if (e.source === id) out.add(e.target)
        if (e.target === id) out.add(e.source)
      }
    }
    return out
  }
  const ofPicked = joined(selected)
  const ofPointed = joined(hover)
  // a few lines are drawn strongly; the many lines of a tag are drawn thin
  const few = ofPicked.size + ofPointed.size <= 14
  for (const e of graph.edges) {
    const a = at.get(e.source)
    const b = at.get(e.target)
    if (!a || !b) continue
    const lit =
      (selected && (e.source === selected || e.target === selected)) || (hover && (e.source === hover || e.target === hover))
    // At rest only the related lines are drawn: a row's tag is its cluster,
    // and one skill many rows name would cover the picture. The picked node
    // and the node under the pointer show all of their lines, strongly.
    if (e.kind !== 'similar' && !lit) continue
    ctx.strokeStyle = lit ? colors.of['--ui-text-primary'] : colors.of['--ui-text-secondary']
    ctx.globalAlpha = lit ? (few ? 0.9 : 0.55) : (selected ? 0.07 : 0.34) * fade((a.z + b.z) / 2)
    ctx.lineWidth = lit && few ? 2.2 : 1
    ctx.beginPath()
    ctx.moveTo(a.x, a.y)
    ctx.lineTo(b.x, b.y)
    ctx.stroke()
  }

  const grow = (compact ? 0.75 : 1) * Math.sqrt(camera.zoom)
  const names = []
  for (const item of seen) {
    const { n, x, y } = item
    const r = nodeRadius(n) * item.near * grow
    item.r = r
    const near = ofPicked.has(n.id) || ofPointed.has(n.id)
    const dim = selected && n.id !== selected && n.id !== hover && !near
    const tone = tones.get(n.id) || '--ui-text-primary'
    const color = colors.of[tone]
    const alpha = (dim ? 0.16 : n.kind === 'memory' && n.target === 'user' ? 0.7 : 1) * fade(item.z)
    if (n.kind === 'memory' && !n.staging && !dim) {
      // a memory glows
      ctx.globalAlpha = alpha * 0.16
      ctx.fillStyle = color
      ctx.beginPath()
      ctx.arc(x, y, r * 2.1, 0, Math.PI * 2)
      ctx.fill()
    }
    ctx.globalAlpha = alpha
    shape(ctx, n, x, y, r)
    if (n.staging) {
      ctx.lineWidth = 1.4
      ctx.strokeStyle = color
      ctx.stroke()
    } else {
      ctx.fillStyle = color
      ctx.fill()
    }
    if (n.instruction) {
      ctx.lineWidth = 1.2
      ctx.strokeStyle = color
      ctx.beginPath()
      ctx.arc(x, y, r + 3, 0, Math.PI * 2)
      ctx.stroke()
    }
    if (n.id === selected) {
      ctx.globalAlpha = 1
      ctx.lineWidth = 2
      ctx.strokeStyle = colors.of['--ui-accent']
      ctx.beginPath()
      ctx.arc(x, y, r + 6, 0, Math.PI * 2)
      ctx.stroke()
    }
    // Which nodes are named, the first to be written first: the picked
    // node; the neighbours of the picked node and of the node under the
    // pointer, while they are few; the tag of a coloured cluster while it
    // stands beside the ball, not in front of it or behind it; and, once
    // the ball is zoomed in, its near half. The node under the pointer has
    // its text beside it and needs no name.
    let rank = -1
    if (n.id === selected) rank = 0
    else if (n.id === hover) rank = -1
    else if (near && few) rank = 1
    else if (n.kind === 'tag') {
      if (!compact && CLUSTER_VARS.includes(tone) && Math.hypot(x - cx, y - cy) > scale * 0.8) rank = 2
    } else if (camera.zoom >= 2.4 && item.z > 0.2) rank = 4 - item.z
    if (rank < 0) continue
    // a tag's name points away from the centre; the name of a node far to
    // the right is written to its left, inside the picture
    const right = n.kind === 'tag' ? x >= cx : x < cx + scale * 0.5
    names.push({
      rank,
      text: n.label.length > 48 ? `${n.label.slice(0, 47)}…` : n.label,
      x: x + (right ? r + 5 : -r - 5),
      other: x + (right ? -r - 5 : r + 5),
      y,
      align: right ? 'left' : 'right',
      color: n.id === selected ? colors.of['--ui-text-primary'] : colors.of['--ui-text-secondary'],
      alpha: dim ? 0.3 : Math.max(0.6, fade(item.z))
    })
  }
  // a name is written only where no earlier name stands
  names.sort((a, b) => a.rank - b.rank)
  ctx.font = `11px ${colors.font}`
  ctx.textBaseline = 'middle'
  const taken = room.covered.slice()
  const meets = (box, others) => others.some(o => box[0] < o[2] && box[2] > o[0] && box[1] < o[3] && box[3] > o[1])
  for (const name of names) {
    const w = ctx.measureText(name.text).width
    // a name that would leave the stage is moved back into it
    const boxAt = (x, align) => {
      const from = Math.max(4, Math.min(align === 'left' ? x : x - w, size.w - w - 4))
      return [from - 3, name.y - 8, from + w + 3, name.y + 8]
    }
    let box = boxAt(name.x, name.align)
    // The name of the picked node is always written: on its other side where
    // a control covers the first. Any other name gives way.
    if (name.rank === 0 && meets(box, room.covered)) {
      const turned = boxAt(name.other, name.align === 'left' ? 'right' : 'left')
      if (!meets(turned, room.covered)) box = turned
    }
    if (name.rank > 0 && meets(box, taken)) continue
    const left = box[0] + 3
    taken.push(box)
    ctx.textAlign = 'left'
    ctx.globalAlpha = name.alpha
    ctx.fillStyle = name.color
    ctx.fillText(name.text, left, name.y)
  }
  ctx.globalAlpha = 1
  return seen
}

/** The text beside the node under the pointer: where it fits in the stage. */
function placeTip(tip, seen, scene) {
  if (!tip) return
  const item = scene.hover ? seen.find(entry => entry.n.id === scene.hover) : null
  if (!item) {
    tip.style.visibility = 'hidden'
    return
  }
  const w = tip.offsetWidth
  const h = tip.offsetHeight
  let left = item.x + item.r + 12
  if (left + w > scene.size.w - 8) left = item.x - item.r - 12 - w
  left = Math.max(8, Math.min(left, scene.size.w - w - 8))
  const top = Math.max(8, Math.min(item.y - h / 2, scene.size.h - h - 8))
  tip.style.transform = `translate(${Math.round(left)}px, ${Math.round(top)}px)`
  tip.style.visibility = 'visible'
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
  // What lies over the picture. The pointer passes through it to the canvas,
  // except on a control. The top row takes the height the rows under it
  // leave, so the cluster key can never reach the scrubber.
  chrome: {
    position: 'absolute',
    inset: 0,
    padding: '10px 12px',
    display: 'flex',
    flexDirection: 'column',
    gap: 6,
    pointerEvents: 'none'
  },
  top: {
    flex: '1 1 0',
    minHeight: 0,
    display: 'flex',
    justifyContent: 'space-between',
    alignItems: 'flex-start',
    gap: 8
  },
  surface: {
    border: '1px solid var(--ui-stroke-secondary)',
    background: 'var(--ui-bg-elevated, transparent)',
    pointerEvents: 'auto'
  },
  pill: { display: 'inline-flex', alignItems: 'center', gap: 6, borderRadius: 999, whiteSpace: 'nowrap' },
  dot: { flex: '0 0 8px', width: 8, height: 8, borderRadius: 999 },
  key: {
    display: 'flex',
    flexDirection: 'column',
    alignItems: 'flex-end',
    gap: 6,
    minWidth: 0,
    maxWidth: 'min(280px, 70%)',
    maxHeight: '100%'
  },
  keyList: {
    display: 'flex',
    flexDirection: 'column',
    minHeight: 0,
    maxWidth: '100%',
    overflowX: 'hidden',
    overflowY: 'auto',
    padding: '4px 6px',
    borderRadius: 8
  },
  keyRow: {
    display: 'flex',
    alignItems: 'center',
    gap: 8,
    width: '100%',
    boxSizing: 'border-box',
    font: 'inherit',
    textAlign: 'left',
    padding: '3px 4px',
    border: 0,
    borderRadius: 4,
    background: 'transparent',
    ...text('--ui-text-secondary', '0.75rem')
  },
  keyName: { flex: '1 1 auto', minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' },
  scrub: {
    alignSelf: 'center',
    display: 'inline-flex',
    alignItems: 'center',
    gap: 2,
    padding: '2px 12px',
    borderRadius: 999,
    ...text('--ui-text-tertiary', '0.75rem')
  },
  stop: {
    display: 'inline-flex',
    alignItems: 'center',
    justifyContent: 'center',
    width: 24,
    height: 24,
    padding: 0,
    border: 0,
    borderRadius: 999,
    background: 'transparent',
    cursor: 'pointer'
  },
  // a surface of its own: the ball passes under it once it is zoomed in
  footRow: {
    display: 'flex',
    alignItems: 'flex-end',
    justifyContent: 'space-between',
    gap: '2px 16px',
    padding: '4px 8px',
    borderRadius: 8,
    border: '1px solid var(--ui-stroke-secondary)',
    background: 'var(--ui-bg-elevated, transparent)',
    ...text('--ui-text-tertiary', '0.75rem')
  },
  legend: { flex: '1 1 0', minWidth: 0, display: 'flex', flexWrap: 'wrap', gap: '2px 12px' },
  tip: {
    position: 'absolute',
    left: 0,
    top: 0,
    maxWidth: 'min(320px, 72%)',
    display: 'flex',
    alignItems: 'flex-start',
    gap: 8,
    padding: '8px 10px',
    borderRadius: 8,
    lineHeight: 1.4,
    overflowWrap: 'anywhere',
    visibility: 'hidden',
    pointerEvents: 'none',
    border: '1px solid var(--ui-stroke-secondary)',
    background: 'var(--ui-bg-elevated, transparent)',
    ...text('--ui-text-primary', '0.78rem')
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
    tag: jsx('path', { d: 'M6 2 L10.5 10 L1.5 10 Z', fill: 'currentColor' }),
    open: jsx('path', { d: 'M2 4 L10 4 L6 9.5 Z', fill: 'currentColor' }),
    closed: jsx('path', { d: 'M4 2 L9.5 6 L4 10 Z', fill: 'currentColor' })
  }
  return jsx('svg', {
    width: 12,
    height: 12,
    viewBox: '0 0 12 12',
    'aria-hidden': true,
    style: { color: paint(variable), flex: '0 0 12px' },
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

const NOTHING = { nodes: [], edges: [] }
const NOWHERE = { pos: new Map() }

function MemoryPage({ rest }) {
  const t = usePluginI18n(ID)
  const [limit, setLimit] = useState(300)
  const [days, setDays] = useState(0)
  const [state, setState] = useState({ phase: 'loading' })
  const [filter, setFilter] = useState({ memories: true, skills: true, tags: true, usedOnly: false, query: '' })
  const [size, setSize] = useState({ w: 0, h: 0 })
  const [hover, setHover] = useState('')
  const [selected, setSelected] = useState('')
  const [pageWidth, setPageWidth] = useState(0)
  const [step, setStep] = useState(STOPS - 1)
  // the constellation turns by itself, unless the system asks for less motion
  const [spin, setSpin] = useState(
    () => !(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches)
  )
  const [keyChoice, setKeyChoice] = useState(null)
  const body = useRef(null)
  const stage = useRef(null)
  const canvas = useRef(null)
  const probe = useRef(null)
  const tip = useRef(null)
  const topRow = useRef(null)
  const spinButton = useRef(null)
  const keyColumn = useRef(null)
  const request = useRef(0)
  const drag = useRef(null)
  // The picture is drawn outside React: a turn of the constellation is a
  // frame, not a render. `live` is what the next frame draws, `hits` what the
  // last one drew.
  const camera = useRef({ ...HOME })
  const live = useRef(null)
  const hits = useRef([])
  const loop = useRef({ frame: 0, last: 0, colors: null, themed: 0 })
  const kick = useRef(() => {})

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
    ? { ...STYLE.stage, flex: '0 0 auto', height: Math.max(420, Math.min(pageWidth + 110, 640)) }
    : STYLE.stage

  const payload = state.payload
  const clusters = useMemo(() => (payload ? clustersOf(payload) : null), [payload])
  const placed = useMemo(() => (payload ? layoutGraph(payload, clusters) : NOWHERE), [payload, clusters])
  const stops = useMemo(() => (payload ? timeStops(payload) : []), [payload])
  const until = stops.length ? stops[step] : Infinity
  const graph = useMemo(() => (payload ? visibleGraph(payload, { ...filter, until }) : NOTHING), [payload, filter, until])
  const picked = useMemo(() => graph.nodes.find(n => n.id === selected) || null, [graph, selected])
  const pointed = useMemo(() => graph.nodes.find(n => n.id === hover) || null, [graph, hover])
  // what is drawn, after the filter and the point in time
  const shown = useMemo(() => {
    const count = kind => graph.nodes.filter(n => n.kind === kind).length
    return { memories: count('memory'), skills: count('skill'), tags: count('tag') }
  }, [graph])
  // the theme variable every node is drawn in: a memory in the colour of its cluster
  const tones = useMemo(() => {
    const out = new Map()
    if (!payload) return out
    for (const n of payload.nodes) {
      const tag = n.kind === 'tag' ? n.id : n.kind === 'memory' ? clusters.primary.get(n.id) : undefined
      const tone = tag === undefined ? undefined : clusters.tone.get(tag)
      if (tone !== undefined && tone >= 0) out.set(n.id, CLUSTER_VARS[tone])
      else if (n.kind === 'tag') out.set(n.id, '--ui-text-tertiary')
      else out.set(n.id, n.kind === 'memory' && tag === undefined ? '--ui-text-primary' : '--ui-text-secondary')
    }
    return out
  }, [payload, clusters])
  // the cluster key: the clusters with a shown member
  const key = useMemo(() => {
    if (!payload) return []
    const members = new Map()
    for (const n of graph.nodes) {
      if (n.kind === 'tag') continue
      const cluster = n.kind === 'skill' ? 'skills' : clusters.primary.get(n.id) || ''
      members.set(cluster, (members.get(cluster) || 0) + 1)
    }
    const names = new Map(payload.nodes.filter(n => n.kind === 'tag').map(n => [n.id, n.label]))
    const rows = []
    let others = 0
    for (const tag of clusters.order) {
      const count = members.get(tag)
      if (!count) continue
      const tone = clusters.tone.get(tag)
      if (tone < 0) others += count
      else rows.push({ id: tag, label: names.get(tag) || tag, count, variable: CLUSTER_VARS[tone], pick: true })
    }
    if (others) rows.push({ id: 'rest', label: t('otherClusters'), count: others, variable: '--ui-text-secondary' })
    if (members.get('')) rows.push({ id: 'none', label: t('unclustered'), count: members.get(''), variable: '--ui-text-primary' })
    if (members.get('skills')) {
      rows.push({ id: 'skills', label: t('skillCluster'), count: members.get('skills'), variable: '--ui-text-secondary', mark: 'skill' })
    }
    return rows
  }, [payload, graph, clusters, t])

  // the frames
  useEffect(() => {
    const held = loop.current
    const frame = now => {
      held.frame = 0
      const scene = live.current
      const el = canvas.current
      if (!scene || !el || !probe.current || !scene.size.w || !scene.size.h) return
      // it rests while a node is pointed at or the picture is held
      const turning = scene.spin && !scene.hover && !drag.current && scene.graph.nodes.length > 0
      if (turning && held.last) camera.current.yaw += Math.min(0.1, (now - held.last) / 1000) * SPIN
      held.last = turning ? now : 0
      if (!held.colors || now - held.themed > 1000) {
        held.colors = themeColors(probe.current)
        held.themed = now
      }
      const dpr = window.devicePixelRatio || 1
      if (el.width !== Math.round(scene.size.w * dpr) || el.height !== Math.round(scene.size.h * dpr)) {
        el.width = Math.round(scene.size.w * dpr)
        el.height = Math.round(scene.size.h * dpr)
      }
      const row = topRow.current
      const room = row
        ? { top: row.offsetTop, height: row.offsetHeight, covered: [] }
        : { top: 0, height: scene.size.h, covered: [] }
      for (const cover of [spinButton.current, keyColumn.current]) {
        if (!cover) continue
        const left = cover.offsetLeft
        const top = cover.offsetTop
        room.covered.push([left, top, left + cover.offsetWidth, top + cover.offsetHeight])
      }
      hits.current = draw(el, held.colors, scene, camera.current, room)
      placeTip(tip.current, hits.current, scene)
      if (turning) held.frame = requestAnimationFrame(frame)
    }
    kick.current = () => {
      if (!held.frame) held.frame = requestAnimationFrame(frame)
    }
    return () => {
      cancelAnimationFrame(held.frame)
      held.frame = 0
      kick.current = () => {}
    }
  }, [])

  useEffect(() => {
    live.current = {
      graph,
      placed,
      tones,
      size,
      hover: pointed ? pointed.id : '',
      selected: picked ? picked.id : '',
      compact: narrow,
      showTags: filter.tags,
      spin
    }
    loop.current.themed = 0
    kick.current()
  }, [graph, placed, tones, size, pointed, picked, narrow, filter.tags, spin])

  // the nearest drawn node under the pointer
  const nodeAt = (clientX, clientY) => {
    const el = canvas.current
    if (!el) return ''
    const box = el.getBoundingClientRect()
    const x = clientX - box.left
    const y = clientY - box.top
    for (let i = hits.current.length - 1; i >= 0; i--) {
      const hit = hits.current[i]
      const reach = Math.max(hit.r + 4, 9)
      if ((hit.x - x) ** 2 + (hit.y - y) ** 2 <= reach * reach) return hit.n.id
    }
    return ''
  }

  // wheel zoom needs a listener that may cancel the scroll
  useEffect(() => {
    const el = canvas.current
    if (!el) return undefined
    const onWheel = event => {
      event.preventDefault()
      const held = camera.current
      held.zoom = Math.max(0.5, Math.min(6, held.zoom * Math.exp(-event.deltaY * 0.0015)))
      kick.current()
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [])

  const onPointerDown = event => {
    drag.current = { x: event.clientX, y: event.clientY, yaw: camera.current.yaw, pitch: camera.current.pitch, moved: false }
    event.currentTarget.setPointerCapture(event.pointerId)
  }
  const onPointerMove = event => {
    const held = drag.current
    if (held) {
      const dx = event.clientX - held.x
      const dy = event.clientY - held.y
      if (Math.abs(dx) + Math.abs(dy) > 3) held.moved = true
      if (held.moved) {
        camera.current.yaw = held.yaw + dx * 0.008
        camera.current.pitch = Math.max(-1.45, Math.min(1.45, held.pitch + dy * 0.008))
        kick.current()
      }
      return
    }
    const id = nodeAt(event.clientX, event.clientY)
    if (id !== hover) setHover(id)
  }
  const onPointerUp = event => {
    const held = drag.current
    drag.current = null
    if (held && !held.moved) setSelected(nodeAt(event.clientX, event.clientY))
    kick.current()
  }
  const onPointerCancel = () => {
    drag.current = null
    kick.current()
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

  // shape says what a node is; its colour says which cluster it is in
  const legend = [
    ['memory', 'legendMemory'],
    ['instruction', 'legendInstruction'],
    ['handoff', 'legendHandoff'],
    ['staging', 'legendStaging'],
    ['skill', 'legendSkill'],
    ['tag', 'legendTag']
  ]
  const legendRow = jsxs('div', {
    style: narrow ? STYLE.legendBelow : STYLE.legend,
    children: [
      ...legend.map(([kind, name]) =>
        jsxs(
          'span',
          {
            style: { display: 'inline-flex', alignItems: 'center', gap: 4 },
            children: [jsx(Mark, { kind, variable: '--ui-text-secondary' }), t(name)]
          },
          name
        )
      ),
      jsx('span', { children: t('legendTime') }, 'time'),
      jsx('span', { children: t('hint') }, 'hint')
    ]
  })

  // open where there is room for it beside the ball, until the reader chooses
  const keyOpen = keyChoice === null ? !narrow && size.h >= 420 : keyChoice
  const pillStyle = { ...control, ...STYLE.surface, ...STYLE.pill }
  const keyRows = key.map(row => {
    const on = selected === row.id
    const parts = [
      jsx(Mark, { kind: row.mark || 'memory', variable: row.variable }, 'mark'),
      jsx('span', { style: STYLE.keyName, children: row.label }, 'name'),
      jsx('span', { style: { color: 'var(--ui-text-tertiary)', fontVariantNumeric: 'tabular-nums' }, children: row.count }, 'n')
    ]
    const rowStyle = { ...STYLE.keyRow, minHeight: narrow ? 44 : 24 }
    // the row of a tag picks it: its rows stay lit, the others fade
    return row.pick
      ? jsx(
          'button',
          {
            type: 'button',
            'aria-pressed': on,
            title: row.label,
            style: on ? { ...rowStyle, cursor: 'pointer', color: 'var(--ui-text-primary)' } : { ...rowStyle, cursor: 'pointer' },
            onClick: () => setSelected(on ? '' : row.id),
            children: parts
          },
          row.id
        )
      : jsx('div', { style: rowStyle, children: parts }, row.id)
  })

  // a stop is named by its day, or by its hour where two stops share a day
  const sameDay = stops.some((cut, i) => i > 0 && Number.isFinite(cut) && day(cut) === day(stops[i - 1]))
  const moment = cut => (sameDay ? hour(cut) : day(cut))
  const stopName = index => (Number.isFinite(stops[index]) ? t('asOf', moment(stops[index])) : t('stopNow'))
  const scrubber =
    stops.length && Number.isFinite(stops[0])
      ? jsxs('div', {
          role: 'group',
          'aria-label': t('timeGroup'),
          style: { ...STYLE.surface, ...STYLE.scrub },
          children: [
            jsx('span', { style: { marginRight: 6 }, children: t('older') }, 'older'),
            ...stops.map((cut, index) =>
              jsx(
                'button',
                {
                  type: 'button',
                  'aria-pressed': index === step,
                  'aria-label': stopName(index),
                  title: stopName(index),
                  style: narrow ? { ...STYLE.stop, width: 44, height: 44 } : STYLE.stop,
                  onClick: () => setStep(index),
                  children: jsx('span', {
                    style: {
                      width: index === step ? 12 : 8,
                      height: index === step ? 12 : 8,
                      borderRadius: 999,
                      background: index === step ? 'var(--ui-accent)' : 'var(--ui-text-tertiary)'
                    }
                  })
                },
                index
              )
            ),
            jsx('span', { style: { marginLeft: 6 }, children: t('now') }, 'now')
          ]
        })
      : null

  const chrome = payload
    ? jsxs('div', {
        style: STYLE.chrome,
        children: [
          jsxs('div', {
            ref: topRow,
            style: STYLE.top,
            children: [
              jsxs('button', {
                ref: spinButton,
                type: 'button',
                'aria-pressed': spin,
                style: pillStyle,
                onClick: () => setSpin(!spin),
                children: [
                  jsx('span', {
                    'aria-hidden': true,
                    style: { ...STYLE.dot, background: spin ? 'var(--ui-green, var(--ui-accent))' : 'var(--ui-text-tertiary)' }
                  }),
                  t(spin ? 'rotationOn' : 'rotationOff')
                ]
              }),
              jsxs('div', {
                ref: keyColumn,
                style: STYLE.key,
                children: [
                  jsxs('button', {
                    type: 'button',
                    'aria-expanded': keyOpen,
                    style: pillStyle,
                    onClick: () => setKeyChoice(!keyOpen),
                    children: [
                      jsx(Mark, { kind: keyOpen ? 'open' : 'closed', variable: '--ui-text-tertiary' }, 'mark'),
                      t(keyOpen ? 'hideKey' : 'showKey')
                    ]
                  }),
                  keyOpen && keyRows.length ? jsx('div', { style: { ...STYLE.surface, ...STYLE.keyList }, children: keyRows }) : null
                ]
              })
            ]
          }),
          scrubber,
          // a stage too narrow for both gives the counts a row of their own
          jsxs('div', {
            style: size.w < 640 ? { ...STYLE.footRow, flexDirection: 'column', alignItems: 'stretch' } : STYLE.footRow,
            children: [
              // the marks are explained where the stage has the height for it
              narrow || size.h < 420 ? null : legendRow,
              jsx('span', {
                style: { marginLeft: 'auto', textAlign: 'right' },
                children: `${Number.isFinite(until) ? `${t('asOf', moment(until))} · ` : ''}${t('counts', shown)}`
              })
            ]
          })
        ]
      })
    : null

  // the text beside the node under the pointer; a frame puts it in its place
  let tipParts = null
  if (pointed) {
    const words =
      pointed.kind === 'memory' ? (pointed.snippet || pointed.label).replace(/\s+/g, ' ').trim() : pointed.label
    const more =
      pointed.kind === 'skill' ? t('tipSkill', pointed.uses || 0) : pointed.kind === 'tag' ? t('tipTag', pointed.count || 0) : ''
    tipParts = [
      jsx(
        'span',
        { style: { ...STYLE.dot, marginTop: 5, background: paint(tones.get(pointed.id) || '--ui-text-primary') } },
        'dot'
      ),
      jsxs(
        'span',
        {
          children: [
            words.length > 200 ? `${words.slice(0, 199)}…` : words,
            more ? jsx('span', { style: { display: 'block', ...text('--ui-text-tertiary', '0.75rem') }, children: more }) : null
          ]
        },
        'words'
      )
    ]
  }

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
                onClick: () => {
                  camera.current = { ...HOME }
                  kick.current()
                },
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
                style: { ...STYLE.canvas, cursor: pointed ? 'pointer' : 'grab' },
                onPointerDown,
                onPointerMove,
                onPointerUp,
                onPointerCancel,
                onPointerLeave: () => setHover('')
              }),
              overlay,
              chrome,
              jsx('div', { ref: tip, 'aria-hidden': true, style: STYLE.tip, children: tipParts })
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
