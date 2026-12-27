// What the worker says it changed and tested. The core stores these reports but
// does not verify them, so each one names its source and points to the draft.

import { el } from './dom.js'

const signed = (sign, count) => el('span', { class: sign === '+' ? 'added' : 'removed' }, sign + count)

// Lines before the first hunk name the files. Inside a hunk only the first
// character counts, because removed text can itself start with dashes.
function diffLines(diff) {
  let inHunk = false
  return diff.split(/(?<=\n)/).map(line => {
    if (line.startsWith('@@')) inHunk = true
    else if (inHunk && line[0] === '+') return el('span', { class: 'added' }, line)
    else if (inHunk && line[0] === '-') return el('span', { class: 'removed' }, line)
    else if (inHunk && line[0] !== '\\') return el('span', {}, line)
    return el('span', { class: 'muted' }, line)
  })
}

// `after` is the worker's log entry that the report belongs to. Reports carry
// no time, so their place in the timeline comes from that step.
export const REPORTS = {
  edit: {
    after: 'editing',
    head: ({ path, added, removed }) => [path, ' ', signed('+', added), ' ', signed('−', removed)],
    body: ({ diff }) => diffLines(diff),
  },
  test: {
    after: 'testing',
    head: ({ command, passed }) => [
      command, ' ', passed === true ? el('span', { class: 'added' }, 'Passed') : el('span', { class: 'removed' }, 'Failed'),
    ],
    body: ({ output }) => [output || 'No output'],
  },
}

// Where to review the real change. `draft` is a checked link or null.
export function review(draft, ended) {
  if (!draft) return [ended ? 'This task has no GitHub draft to review.' : 'No GitHub draft yet.']
  return ['Review the real change in the ',
    el('a', { href: draft.url, target: '_blank', rel: 'noopener noreferrer' }, 'GitHub draft'), '.']
}

export function report(entry, open) {
  const { head, body } = REPORTS[entry.kind]
  return el('li', { class: 'event report', 'data-kind': entry.kind },
    el('span'), el('i'), el('small', {}, entry.kind.toUpperCase()),
    el('details', { open },
      el('summary', {},
        el('span', { class: 'what' }, ...head(entry)),
        el('small', {}, 'Reported by worker', entry.truncated ? el('span', { class: 'removed' }, ' · Cut off') : null)),
      el('pre', { tabindex: 0 }, ...body(entry)),
      entry.truncated ? el('p', { class: 'removed' }, 'Part of this report was cut off.') : null,
      el('p', { class: 'muted' }, 'The core has not checked this report. ', el('span', { class: 'review' }))))
}
