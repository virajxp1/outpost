// One native dialog. A form keeps its input until its write is known to be done.

import { $, el } from './dom.js'
import { Denied, Refused, SignedOut, Unknown, Unreachable, outcome, write } from './api.js'

export class Invalid extends Error {}

const dialog = $('dialog')
const kept = new Map() // Each unfinished form, with a test for whether it holds anything.
const waiting = [] // Forms with news for the owner, shown when the dialog is free.
let returnTo = null

// Leaving the page would lose typed input or a write with an unknown result.
export const hasUnfinished = () => (dialog.open && dialog.querySelector('form') !== null)
  || [...kept.values()].some(({ matters }) => matters())

export const signIn = () =>
  el('a', { href: '/panel/sign-in', target: '_blank', rel: 'noopener' }, 'Sign in again')

// The owner gives up every unfinished form.
export function discard() {
  kept.clear()
  waiting.length = 0
  dialog.close()
}

function open(content, wide = false) {
  drop(content)
  returnTo = document.activeElement?.id
  dialog.classList.toggle('wide', wide)
  dialog.replaceChildren(content)
  if (!dialog.open) dialog.showModal()
}

function drop(form) {
  if (waiting.includes(form)) waiting.splice(waiting.indexOf(form), 1)
}

dialog.addEventListener('close', () => {
  if (dialog.open) return // Something else opened before this event arrived.
  dialog.replaceChildren()
  if (returnTo) $(returnTo)?.focus()
  if (waiting.length) open(waiting[0])
})

function heading(title) {
  const close = el('button', { type: 'button', class: 'bare push', onclick: () => dialog.close() }, 'Close')
  return el('div', { class: 'bar' }, el('h2', { id: 'dialog-title' }, title), close)
}

export function show(title, ...nodes) {
  open(el('div', {}, heading(title), ...nodes), true)
}

/**
 * Ask for input and send one write.
 *
 * key       one unfinished form per key, reopened as the owner left it
 * keep      also keep input that was never sent
 * prepare   returns the write, or throws Invalid with a message
 * refused   explains a refusal by status
 * evidence  looks for the effect of a write whose record is lost. Returns
 *           null, or { text, result } if something looks like it
 * done      runs once with the reply
 */
export function ask({ key, keep = false, title, body, label, danger = false, prepare, refused, evidence, done }) {
  if (kept.has(key)) return open(kept.get(key).form)
  let id = crypto.randomUUID()
  let sent = null
  let pending = false
  const message = el('p', { class: 'danger', role: 'alert' })
  const buttons = el('div', { class: 'bar end' })
  const form = el('form', { novalidate: true }, heading(title), ...body, message, buttons)
  const fields = () => form.querySelectorAll('input,textarea,select')
  const held = new Set([...fields()].filter(field => field.disabled))

  const button = (name, action, style) =>
    el('button', { type: 'button', class: style, onclick: action }, name)
  const say = (...parts) => message.replaceChildren(...parts)
  const lock = locked => fields().forEach(field => { field.disabled = locked || held.has(field) })

  const typed = field => field.type === 'file' ? field.files.length > 0
    : field.tagName !== 'SELECT' && field.value !== field.defaultValue
  const hold = () => kept.set(key, { form, matters: () => pending || [...fields()].some(typed) })

  // The owner may have closed the form while its write was on the way.
  function surface() {
    if (form.isConnected) return
    if (!dialog.open) open(form)
    else if (!waiting.includes(form)) waiting.push(form)
  }

  function ready(...parts) {
    pending = false
    lock(false)
    if (parts.length) surface()
    if (!keep) kept.delete(key)
    say(...parts)
    buttons.replaceChildren(el('button', { class: danger ? 'danger' : 'primary' }, label))
  }

  function unsure(text) {
    lock(true)
    surface()
    say(text)
    buttons.replaceChildren(button('Check result', check, 'primary'))
  }

  function busy(text) {
    pending = true
    hold()
    lock(true)
    say()
    buttons.replaceChildren(el('button', { type: 'button', disabled: true }, text))
  }

  function finish(result) {
    const visible = form.isConnected
    kept.delete(key)
    drop(form)
    if (visible) dialog.close()
    done(result, visible)
  }

  // A write that ended frees its ID. Until then a repeat is the same write.
  function refusal(error) {
    id = crypto.randomUUID()
    ready(error.status === 'earlier'
      ? 'An earlier version of this request already ran. Check the task list before you send this one.' : refused(error))
  }

  async function send() {
    try {
      sent = prepare()
    } catch (error) {
      if (!(error instanceof Invalid)) throw error
      return say(error.message)
    }
    busy('Sending')
    try {
      await sent.before?.()
      finish(await write(id, sent))
    } catch (error) {
      if (error instanceof Unknown) await check()
      else if (error instanceof SignedOut) ready('Signed out. Nothing was sent. ', signIn(), ', then come back here.')
      else if (error instanceof Unreachable) ready('Core unreachable. Nothing was sent.')
      else if (error instanceof Denied) {
        ready((error.status === 403 ? 'Tailscale does not identify this device as the owner’s.'
          : `The core refused a check before sending (${error.status}).`) + ' Nothing was sent.')
      }
      else if (error instanceof Refused) refusal(error)
      else throw error
    }
  }

  async function check() {
    busy('Checking')
    try {
      const state = await outcome(id)
      if (state.running) return unsure('The core is still working on this. Check again in a moment.')
      if (!state.lost) return finish(state.result)
      const found = await evidence?.(sent)
      // Only now. If that look fails, the next check needs the same record.
      if (state.finished) id = crypto.randomUUID()
      if (!found) {
        return ready((state.finished ? state.detail || 'The core failed while handling this' + (evidence ? ', and no effect was found.' : '.')
          : 'The core has no record of this.') + ' You can send it again.')
      }
      surface()
      say(found.text)
      buttons.replaceChildren(
        button('Send again', () => ready('Sending again repeats the request.')),
        button('That is it', () => finish(found.result), 'primary'),
      )
    } catch (error) {
      if (error instanceof Refused) refusal(error)
      else if (error instanceof SignedOut) {
        unsure('Signed out before the result was known. ')
        message.append(signIn(), ', then check the result.')
      } else unsure('Could not check the result. The core may have received this. Check the result before you send it again.')
    }
  }

  form.addEventListener('submit', event => {
    event.preventDefault()
    if (buttons.querySelector('button:not([type]):not(:disabled)')) send()
  })
  ready()
  if (keep) hold()
  open(form)
}
