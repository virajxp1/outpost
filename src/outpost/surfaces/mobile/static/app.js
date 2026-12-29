// Views and polling. The core is the only source of state. This page keeps
// unsent forms and a list of files sent from this view, and stores nothing.

import { $, bytes, clock, el, icon, limitMoney, money, span, text, utc } from './dom.js'
import { Denied, SignedOut, get, getText } from './api.js'
import { discard, hasUnfinished, show, signIn } from './dialogs.js'
import { REPORTS, report, review } from './reports.js'
import * as actions from './actions.js'

const POLL = 3000
const PAGE = 25
const ACTIVE = new Set(['STARTING', 'RUNNING'])
const LABELS = {
  QUEUED: 'Queued', STARTING: 'Starting', RUNNING: 'Working', SHIPPING: 'Shipping', SUCCEEDED: 'Succeeded',
  FAILED: 'Failed', EXPIRED: 'Expired', LOST: 'Lost', CANCELLED: 'Cancelled',
}
const label = state => LABELS[state] ?? state
const app = $('app')
const wide = matchMedia('(min-width: 960px)')

let rows = []
let next = null
let wanted = PAGE
let repositories = []
let current = null // The task on screen, kept in the address as #48.
let fallback = null // What a wide screen shows before the owner picks a task.
let cursor = 0
let follow = true // Whether the activity feed stays at its newest entry.
let files = null
let shown = null // The latest row behind the action buttons.
let opened = false // Whether Back can return to the list in this tab.
let listScroll = 0
let turn = 0
let failures = 0
let timer = 0
const lines = new Map()
const reports = new Map() // The report on screen of each kind.
const sent = new Map()

// ---- Activity ----

// Each kind of event, first match wins. The worker's reports are in reports.js.
const KINDS = [
  { kind: 'limit', matches: event => event.added_seconds != null, body: event => ['+' + span(event.added_seconds)] },
  { kind: 'log', matches: event => event.log != null && event.state !== 'FAILED', body: event => [event.log] },
  {
    kind: 'state', matches: () => true,
    body: event => [label(event.state), event.log && el('p', { class: 'muted' }, event.log)],
  },
]

function entry(event) {
  const { kind, body } = KINDS.find(({ matches }) => matches(event))
  const at = utc(event.at)
  return el('li', { class: 'event', 'data-kind': kind, 'data-log': event.log },
    el('time', { datetime: at, title: at.slice(0, 10) }, at.slice(11, 19)),
    el('i'), el('small', {}, kind.toUpperCase()), el('div', {}, ...body(event).filter(Boolean)))
}

function toNewest() {
  if (follow) $('activity').scrollTop = $('activity').scrollHeight
}

function addEvents(events) {
  for (const event of events) {
    if (event.sequence <= cursor) continue
    cursor = event.sequence
    $('feed').insertBefore(entry(event), $('feed').querySelector('.unplaced'))
  }
  toNewest()
}

// Keep an unchanged report in place, so polling never closes one being read.
function drawReports({ entries, dropped, expired }, task) {
  const known = entries.filter(({ kind }) => Object.hasOwn(REPORTS, kind))
  for (const [kind, { node }] of reports) {
    if (known.some(entry => entry.kind === kind)) continue
    node.remove()
    reports.delete(kind)
  }
  for (const entry of known) {
    const signature = JSON.stringify(entry)
    const old = reports.get(entry.kind)
    if (old?.signature !== signature) {
      const node = report(entry, old ? old.node.querySelector('details').open : wide.matches)
      old?.node.remove()
      reports.set(entry.kind, { signature, node })
    }
    const { node } = reports.get(entry.kind)
    const step = [...$('feed').children].findLast(item => item.dataset.log === REPORTS[entry.kind].after)
    node.classList.toggle('unplaced', !step) // Stays after later events.
    if (step ? step.nextSibling !== node : !node.isConnected) step ? step.after(node) : $('feed').append(node)
  }
  const note = $('report-note')
  note.hidden = !expired && !dropped
  if (expired) text(note, 'Any worker reports for this task have expired.')
  else if (dropped && !note.querySelector('.review')) {
    note.replaceChildren('Some worker reports were not kept. ', el('span', { class: 'review' }))
  }
  // The draft can arrive while a report is being read, so change only this line.
  const target = JSON.stringify([draft(task), task.ended_at != null])
  for (const line of document.querySelectorAll('#activity .review')) {
    if (line.dataset.shown === target) continue
    line.dataset.shown = target
    line.replaceChildren(...review(draft(task), task.ended_at != null))
  }
  toNewest()
}

// ---- Task list ----

// The one place a link comes from: a draft in the task's own repository.
function draft(task) {
  const base = `https://github.com/${task.repository}/pull/`
  const url = task.draft_url ?? ''
  const number = url.slice(base.length)
  const valid = url.slice(0, base.length).toLowerCase() === base.toLowerCase() && /^[1-9]\d*$/.test(number)
  return valid ? { number, url: base + number } : null
}

function detail(task) {
  const link = draft(task)
  if (link) return ` · Draft #${link.number}`
  if (task.activity !== task.state) return [' · ', el('em', {}, task.activity)]
  return task.parent_number ? ` · from #${task.parent_number}` : ''
}

function line(task) {
  let row = lines.get(task.number)
  if (!row) {
    const part = (name, tag = 'span') => el(tag, { class: name })
    row = { id: part('id'), name: part('name'), time: part('num'), cost: part('num'), state: part('state'), more: el('span') }
    row.node = el('button', { class: 'row', id: `row-${task.number}`, onclick: () => pick(task.number) },
      part('dot', 'i'), row.id, row.name, row.time, row.cost, el('span', { class: 'sub' }, row.state, row.more))
    lines.set(task.number, row)
  }
  text(row.id, task.name ? `#${task.number}` : `Task #${task.number}`)
  text(row.name, task.name ?? '')
  text(row.time, clock(task.elapsed_seconds))
  text(row.cost, money(task.spent_cents))
  text(row.state, label(task.state))
  const more = el('span', {}, ` · ${task.root_branch}`, ...[detail(task)].flat())
  if (!row.more.isEqualNode(more)) {
    row.more.replaceWith(more)
    row.more = more
  }
  row.node.dataset.state = task.state
  row.node.setAttribute('aria-current', task.number === selected())
  return row.node
}

function drawStanding({ stopped, paused, checked_until: until }) {
  const news = stopped ? 'GitHub access is stopped. Follow the setup steps to start it again.'
    : paused ? `Paused: ${paused}`
      : until ? `Repository check counts until ${until}` : ''
  $('standing').hidden = !news
  text($('standing'), news)
}

function drawList() {
  const names = [...new Set([...repositories, ...rows.map(task => task.repository)])]
  const active = task => Number(ACTIVE.has(task.state))
  const groups = names.map(name => ({
    name, tasks: rows.filter(task => task.repository === name).sort((a, b) => active(b) - active(a) || b.number - a.number),
  })).filter(group => group.tasks.length)
  fallback ??= groups[0]?.tasks[0].number ?? null
  const shape = JSON.stringify(groups.map(group => [group.name, ...group.tasks.map(task => task.number)]))
  const nodes = groups.map(group => group.tasks.map(line))
  // Move rows only when the order changes, so a tap never misses its target.
  if ($('groups').dataset.shape !== shape) {
    const focused = document.activeElement?.id
    $('groups').dataset.shape = shape
    $('groups').replaceChildren(...groups.map((group, i) =>
      el('div', { class: 'group' }, el('h2', {}, icon('repo'), group.name), ...nodes[i])))
    if (focused?.startsWith('row-')) $(focused)?.focus({ preventScroll: true })
  }
  text($('count'), `${rows.length}${next ? '+' : ''} ${rows.length === 1 ? 'task' : 'tasks'}`)
  $('older').hidden = !next
  $('empty').hidden = rows.length > 0
  text($('empty-hint'), repositories.length ? `Start a task in ${repositories.join(' or ')}.` : '')
}

// ---- One task ----

function meter(name, value, limit) {
  const bar = $(name)
  bar.max = Math.max(1, limit)
  bar.value = value
  bar.classList.toggle('high', value >= limit * 0.8)
}

function drawActions(task) {
  const allowed = new Set(task.actions)
  const link = allowed.has('open_draft') && draft(task)
  const signature = JSON.stringify([task.number, task.actions, task.state === 'CANCELLED', link])
  shown = task
  if ($('actions').dataset.signature === signature) return
  $('actions').dataset.signature = signature
  const button = (id, action, style, ...content) =>
    el('button', { id, class: style, onclick: () => action(shown) }, ...content)
  const buttons = [
    allowed.has('extend') && button('extend', task => actions.extend(task, refresh), '', icon('clock'), 'Extend time'),
    allowed.has('cancel') && task.state !== 'CANCELLED' &&
      button('cancel', task => actions.cancel(task, refresh), 'danger', 'Cancel'),
    allowed.has('continue') && button('continue', task => actions.continueTask(task, created), '', 'Continue'),
    link && el('a', { id: 'draft', class: 'button primary', href: link.url, target: '_blank', rel: 'noopener noreferrer' },
      'Open draft', icon('out')),
  ].filter(Boolean)
  $('actions').replaceChildren(...buttons)
  $('actions').hidden = !buttons.length
}

function drawFiles(task) {
  const list = JSON.stringify([task.number, files])
  if ($('received').dataset.list !== list) {
    $('received').dataset.list = list
    $('received').replaceChildren(...(files?.length ? files.map(file =>
      el('button', { onclick: () => preview(task.number, file) },
        icon('file'), el('span', {}, file.name), el('small', { class: 'push' }, bytes(file.size))))
      : [el('small', {}, files ? 'No files received' : 'Loading')]))
  }
  text($('show-files'), files?.length ? `Files · ${files.length}` : 'Files')
  $('sent').replaceChildren(...(sent.get(task.number) ?? []).map(name => el('p', {}, `Sent ${name}`)))
  const open = task.actions.includes('upload')
  $('upload').hidden = !open
  text($('upload-note'), open
    ? '1 MiB max. The agent gets new files when it starts and after each model reply but the last. '
      + 'The repository’s code can read them, and they may reach the model.' : 'Uploads closed')
}

function drawTask(task) {
  const link = draft(task)
  text($('name'), task.name ?? `Task #${task.number}`)
  text($('where'), (task.name ? `#${task.number} · ` : '') + task.repository)
  $('state').dataset.state = task.state
  if ($('state').lastChild?.textContent !== label(task.state)) {
    $('state').replaceChildren(el('i', { class: 'dot' }), label(task.state))
  }
  text($('elapsed'), clock(task.elapsed_seconds))
  text($('time-limit'), `/ ${span(task.time_limit_seconds)}`)
  meter('elapsed-bar', task.elapsed_seconds, task.time_limit_seconds)
  text($('spent'), money(task.spent_cents))
  text($('budget'), `/ ${money(task.budget_cents)}`)
  meter('spent-bar', task.spent_cents, task.budget_cents)
  text($('branch'), [
    task.root_branch, task.parent_number && `from #${task.parent_number}`, link && `Draft #${link.number}`,
    utc(task.created_at).slice(0, 10),
  ].filter(Boolean).join(' · '))
  $('reason').hidden = !task.reason
  text($('reason'), task.reason ?? '')
  drawActions(task)
  drawFiles(task)
}

async function preview(number, file) {
  const path = `tasks/${number}/files/${encodeURIComponent(file.name)}`
  const content = el('pre', { tabindex: 0 }, 'Loading')
  // `download` keeps this page, and any unfinished form on it, in place.
  const save = el('a', { class: 'button', href: `/panel/api/${path}`, download: true, hidden: true }, 'Download')
  show(file.name, content, el('div', { class: 'bar end' }, el('small', {}, `${bytes(file.size)}. Saved as download.bin`), save))
  try {
    const value = await getText(path + '/text')
    text(content, value.includes('\0') ? 'This is not a text file. Download it to inspect it.' : value)
    save.hidden = false
  } catch (error) {
    text(content, error instanceof Denied && error.status === 404 ? 'This file has expired.' : 'Could not load this file. Close it and try again.')
  }
}

// ---- Navigation ----

const selected = () => current ?? (wide.matches ? fallback : null)

// Moving between tasks replaces the address, so Back always returns to the list.
function pick(number) {
  if (current !== null) return location.replace(`#${number}`)
  opened = true
  location.hash = number
}

function created(task, visible) {
  if (visible) pick(task.number)
  refresh()
}

function clearTask(number) {
  $('task').dataset.number = number
  $('task').hidden = true
  $('feed').replaceChildren()
  reports.clear()
  $('report-note').hidden = true
  $('activity').scrollTop = $('files').scrollTop = 0
  cursor = 0
  follow = true
  files = null
}

function route() {
  const [, number, tab] = /^#([1-9]\d{0,15})(\/files)?$/.exec(location.hash) ?? []
  const previous = current
  if (previous === null) listScroll = $('list').scrollTop
  current = number ? Number(number) : null
  app.dataset.view = current ? 'task' : 'list'
  app.dataset.tab = tab ? 'files' : 'activity'
  $('show-activity').setAttribute('aria-pressed', !tab)
  toNewest()
  $('show-files').setAttribute('aria-pressed', Boolean(tab))
  for (const [row, { node }] of lines) node.setAttribute('aria-current', row === selected())
  if (previous !== current) {
    const known = rows.find(task => task.number === selected())
    if (selected() !== Number($('task').dataset.number)) {
      clearTask(selected())
      if (known) reveal(known)
    }
    if (current) $('back').focus({ preventScroll: true })
    else {
      $('list').scrollTop = listScroll
      $(`row-${previous}`)?.focus({ preventScroll: true })
    }
    refresh()
  }
}

function reveal(task) {
  drawTask(task)
  $('task').hidden = false
}

function showTab(files) {
  history.replaceState(null, '', `#${selected()}${files ? '/files' : ''}`)
  route()
}

// ---- Polling ----

async function list() {
  let found = []
  let before = null
  do {
    const limit = Math.min(100, wanted - found.length)
    const page = await get(`tasks?limit=${limit}` + (before ? `&before=${before}` : ''))
    found = found.concat(page.tasks)
    before = page.next_before
  } while (before && found.length < wanted)
  return { found, before }
}

async function one(number, found) {
  const known = found.find(task => task.number === number)
  if (known) return known
  const [task] = (await get(`tasks?limit=1&before=${number + 1}`)).tasks
  return task?.number === number ? task : null
}

async function refresh() {
  const mine = ++turn
  clearTimeout(timer)
  try {
    const [{ found, before }, today, standing, known] = await Promise.all([
      list(), get('spend/today'), get('repositories/status'),
      repositories.length ? { repositories } : get('repositories'),
    ])
    if (mine !== turn) return
    rows = found
    next = before
    repositories = known.repositories
    drawList()
    drawToday(today)
    drawStanding(standing)
    const number = selected()
    const task = number && await one(number, found)
    const [log, received, reported] = task ? await Promise.all([
      get(`tasks/${number}/events?after=${cursor}`), get(`tasks/${number}/files`),
      get(`tasks/${number}/activity`),
    ]) : []
    if (mine !== turn) return
    if (task) {
      if (Number($('task').dataset.number) !== number) clearTask(number)
      files = received
      reveal(task)
      addEvents(log.events)
      drawReports(reported, task)
    } else if (current) return missing()
    lines.forEach(({ node }, row) => node.setAttribute('aria-current', row === number))
    failures = 0
    connected()
    if (!document.hidden) timer = setTimeout(refresh, POLL)
  } catch (error) {
    if (mine !== turn) return
    if (error instanceof SignedOut) return signedOut()
    failures += 1
    // One lost poll is common when a phone wakes. Two mean the core is gone.
    if (error instanceof Denied && error.status === 403) notOwner() // Only the identity check refuses a read.
    else if (failures > 1 || app.hidden) unreachable()
    else text($('link-text'), 'Reconnecting')
    if (!document.hidden) timer = setTimeout(refresh, failures > 1 ? POLL : 500)
  }
}

function missing() {
  history.replaceState(null, '', '/panel/')
  route()
}

function drawToday({ limit_cents: limit, used_cents: used }) {
  text($('today'), `Today UTC · ${money(used)}` + (limit ? ` / ${limitMoney(limit)}` : ''))
  $('today-bar').hidden = !limit
  if (limit) meter('today-bar', used, limit)
}

function connected() {
  text($('link-text'), 'Core connected')
  $('gate').hidden = true
  if (app.hidden) {
    app.hidden = false
    if (!current) $('list').scrollTop = listScroll
    toNewest() // A hidden page cannot scroll.
  }
}

function gate(title, ...body) {
  if (!app.hidden && !current) listScroll = $('list').scrollTop
  app.hidden = true
  $('gate').hidden = false
  text($('gate-title'), title)
  $('gate-text').replaceChildren(...body)
}

function unreachable() {
  gate('Core unreachable', 'Task status and spend unavailable.')
  $('retry').hidden = false
}

function notOwner() {
  gate('Not the owner’s device', 'Tailscale does not identify this device as the owner’s. Check its Tailscale account.')
  $('retry').hidden = false
}

function signedOut() {
  if (!hasUnfinished()) return location.replace('/panel/sign-in')
  gate('Signed out', 'This page still holds a form you did not finish. ',
    signIn(), ', then come back here. ',
    el('button', { onclick: () => { discard(); location.replace('/panel/sign-in') } }, 'Discard it'))
  $('retry').hidden = false
}

$('new').prepend(icon('plus'))
$('back').append(icon('back'))
$('upload').prepend(icon('up'))
$('new').onclick = () => actions.start(repositories, created)
$('older').onclick = () => { wanted = rows.length + PAGE; refresh() }
$('retry').onclick = refresh
$('show-activity').onclick = () => showTab(false)
$('show-files').onclick = () => showTab(true)
$('upload').onclick = () => {
  const task = shown
  actions.upload(task, name => {
    sent.set(task.number, [...(sent.get(task.number) ?? []), name])
    refresh()
  })
}
function noteScroll() {
  const box = $('activity')
  if (box.clientHeight) follow = box.scrollTop + box.clientHeight >= box.scrollHeight - 8
}
$('activity').onscroll = noteScroll
// Opening a report grows the feed without a scroll. This event does not bubble.
$('activity').addEventListener('toggle', noteScroll, true)
$('back').onclick = () => {
  if (opened) history.back()
  else missing()
}
addEventListener('hashchange', route)
addEventListener('beforeunload', event => { if (hasUnfinished()) event.preventDefault() })
wide.addEventListener('change', refresh)
document.addEventListener('visibilitychange', () => {
  if (document.hidden) clearTimeout(timer)
  else refresh()
})
route()
refresh()
