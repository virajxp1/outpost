// The owner's writes. Each explains its own refusals and knows how to look for
// its effect if both the reply and the core's record of it are lost.

import { clock, el, span } from './dom.js'
import { get } from './api.js'
import { Invalid, ask } from './dialogs.js'

const MAX = 2147483647
const MAX_FILE = 1048576
const REPOSITORY = 'The core refused this repository or cannot check its safeguards now.'

function field(label, tag, attributes, ...children) {
  const input = el(tag, attributes, ...children)
  return { input, label: el('label', {}, label, input) }
}

function whole(input, name, factor = 1) {
  const value = /^\s*\d{1,10}\s*$/.test(input.value) ? Number(input.value) * factor : 0
  if (value < 1 || value > MAX) throw new Invalid(`${name} must be a whole number from 1 to ${Math.floor(MAX / factor)}.`)
  return value
}

// Build cents from digits, because 1.15 * 100 is not 115 in binary.
function cents(input) {
  const match = /^\s*\$?(\d{1,8})(?:[.,](\d{1,2}))?\s*$/.exec(input.value)
  const value = match ? Number(match[1] + (match[2] ?? '').padEnd(2, '0')) : 0
  if (value < 1 || value > MAX) throw new Invalid('Spend must be a dollar amount such as 2 or 2.50.')
  return value
}

function written(input, name) {
  const value = input.value.trim()
  if (!value) throw new Invalid(`${name} cannot be empty.`)
  return value
}

function limits() {
  const time = field('Time (min)', 'input', { inputmode: 'numeric', value: '30' })
  const spend = field('Spend (USD)', 'input', { inputmode: 'decimal', value: '2' })
  return {
    row: el('div', { class: 'pair' }, time.label, spend.label),
    read: () => ({ time_limit_seconds: whole(time.input, 'Time', 60), budget_cents: cents(spend.input) }),
  }
}

// Remember the newest task before a submission, to recognize what it added.
function submission(path, request, parent) {
  const write = { path, body: JSON.stringify(request), request, parent }
  write.before = async () => {
    write.newest = (await get('tasks?limit=1')).tasks[0]?.number ?? 0
  }
  return write
}

async function submitted({ newest, request, parent }) {
  const { tasks } = await get('tasks?limit=100')
  const match = tasks.find(task =>
    task.number > newest && task.repository === request.repository &&
    task.budget_cents === request.budget_cents && task.parent_number === parent)
  return match && {
    text: `Task #${match.number}${match.name ? ` “${match.name}”` : ''} looks like this request.`,
    result: match,
  }
}

const refusedTask = ({ status, detail }) => ({
  403: REPOSITORY,
  409: detail || 'The task changed.',
  413: 'This text is too long. The limit is 64 KiB.',
  422: 'The core rejected these values.',
}[status] || `The core refused this request (${status}).`) + ' No task was created.'

export function start(repositories, done) {
  const repository = field('Repository', 'select', { disabled: repositories.length < 2 },
    ...repositories.map(name => el('option', {}, name)))
  const prompt = field('Prompt', 'textarea', { rows: 5, placeholder: 'What should change?' })
  const limit = limits()
  ask({
    key: 'new', keep: true, title: 'New task', label: 'Start task',
    body: [
      repository.label, prompt.label, limit.row,
      el('small', {}, 'The first line becomes the task name in this panel.'),
    ],
    prepare: () => submission('tasks', {
      repository: repository.input.value, prompt: written(prompt.input, 'Prompt'), ...limit.read(),
    }, null),
    refused: refusedTask, evidence: submitted, done,
  })
}

export function continueTask(task, done) {
  const context = field('Context for the next run', 'textarea', { rows: 3, placeholder: 'Summarize the previous work' })
  const prompt = field('Prompt', 'textarea', { rows: 4, placeholder: 'What should change?' })
  const limit = limits()
  ask({
    key: `continue-${task.number}`, keep: true, title: `Continue on ${task.root_branch}`, label: 'Continue',
    body: [
      el('p', { class: 'muted' }, `${task.repository}. The core checks the branch and draft on GitHub first.`),
      context.label, prompt.label, limit.row,
    ],
    prepare: () => submission(`tasks/${task.number}/continue`, {
      repository: task.repository, context: written(context.input, 'Context'),
      prompt: written(prompt.input, 'Prompt'), ...limit.read(),
    }, task.number),
    refused: refusedTask, evidence: submitted, done,
  })
}

export function cancel(task, changed) {
  ask({
    key: `cancel-${task.number}`, title: `Cancel task #${task.number}?`, label: 'Cancel task', danger: true,
    body: [el('p', {}, 'This stops the task permanently.')],
    prepare: () => ({ path: `tasks/${task.number}/cancel` }),
    refused: ({ status }) => {
      changed()
      return status === 409 ? 'Not cancelled. The task has already moved on.' : `Not cancelled (${status}).`
    },
    evidence: async () => {
      const [now] = (await get(`tasks?limit=1&before=${task.number + 1}`)).tasks
      return now?.state === 'CANCELLED' ? { text: 'The task is cancelled.', result: now } : null
    },
    done: changed,
  })
}

export function extend(task, changed) {
  const room = task.extension_seconds
  const first = Math.min(300, room)
  const minutes = field('Minutes', 'input', { inputmode: 'numeric', value: Math.floor(first / 60) })
  const seconds = field('Seconds', 'input', { inputmode: 'numeric', value: first % 60 })
  const part = input => {
    if (!/^\s*\d{0,9}\s*$/.test(input.value)) throw new Invalid('Use whole minutes and seconds.')
    return Number(input.value)
  }
  ask({
    key: `extend-${task.number}`, title: 'Extend time', label: 'Extend',
    body: [
      el('div', { class: 'pair' }, minutes.label, seconds.label),
      el('small', {}, `Up to ${span(room)}. Spend stays the same.`),
    ],
    prepare: () => {
      const added = part(minutes.input) * 60 + part(seconds.input)
      if (added < 1 || added > room) throw new Invalid(`Choose from 1 second up to ${span(room)}.`)
      const write = { path: `tasks/${task.number}/extend`, body: JSON.stringify({ seconds: added }), added }
      write.before = async () => {
        const { events } = await get(`tasks/${task.number}/events?after=0`)
        write.last = events.at(-1)?.sequence ?? 0
      }
      return write
    },
    refused: ({ status }) => {
      changed()
      return status === 409 ? 'Not extended. The task ended or has less time left to add.' : `Not extended (${status}).`
    },
    evidence: async ({ last, added }) => {
      const { events } = await get(`tasks/${task.number}/events?after=${last}`)
      return events.some(event => event.added_seconds === added)
        ? { text: `The task already gained ${clock(added)} since you asked.` } : null
    },
    done: changed,
  })
}

const safeName = name =>
  name.replace(/[^A-Za-z0-9._-]/g, '_').replace(/^[^A-Za-z0-9]+/, '').slice(0, 96) || 'file'

export function upload(task, sent) {
  const name = field('Name for the agent', 'input', { maxlength: 96, autocapitalize: 'off', spellcheck: 'false' })
  const file = field('File', 'input', { type: 'file' })
  file.input.addEventListener('change', () => {
    if (file.input.files[0]) name.input.value = safeName(file.input.files[0].name)
  })
  ask({
    key: `upload-${task.number}`, keep: true, title: 'Upload file', label: 'Upload',
    body: [file.label, name.label, el('small', {}, '1 MiB max. A sent file cannot be replaced.')],
    prepare: () => {
      const [body] = file.input.files
      if (!body) throw new Invalid('Choose a file.')
      if (body.size > MAX_FILE) throw new Invalid('This file is over 1 MiB.')
      if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$/.test(name.input.value)) {
        throw new Invalid('Use letters, digits, dots, hyphens and underscores. Start with a letter or digit.')
      }
      return { method: 'PUT', path: `tasks/${task.number}/files/${name.input.value}`, body }
    },
    refused: ({ status }) => 'Not stored. ' + ({
      408: 'The connection was too slow. Try again.',
      409: 'A file with this name was already sent, or the task no longer takes files.',
      413: 'The file is over 1 MiB.',
      507: 'The file store or this task’s share of it is full.',
    }[status] || `The core refused it (${status}).`),
    done: () => sent(name.input.value),
  })
}
