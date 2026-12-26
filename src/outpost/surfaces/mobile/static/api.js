// Calls to the panel's own origin. A write has one ID, so the core runs it once
// and can report what became of it after a lost reply.

const ROOT = '/panel/api/'

export class SignedOut extends Error {}
export class Unreachable extends Error {}

// The core answered the write itself and did nothing. No read throws this, so
// a failed lookup can never pass for a refused write.
export class Refused extends Error {
  constructor(status, detail) {
    super('Refused')
    this.status = status
    this.detail = typeof detail === 'string' ? detail : ''
  }
}

// The core refused a read. That says nothing about any write.
export class Denied extends Error {
  constructor(status) {
    super('Denied')
    this.status = status
  }
}

// The write may have taken effect. Never send it again before checking.
export class Unknown extends Error {}

async function request(path, seconds, options = {}) {
  try {
    return await fetch(ROOT + path, {
      cache: 'no-store', credentials: 'same-origin', redirect: 'error',
      signal: AbortSignal.timeout(seconds * 1000), ...options,
    })
  } catch {
    throw new Unreachable()
  }
}

async function json(reply) {
  try {
    return await reply.json()
  } catch {
    return null
  }
}

async function read(path) {
  const reply = await request(path, 10)
  if (reply.status === 401) throw new SignedOut()
  if (reply.status >= 500) throw new Unreachable()
  if (!reply.ok) throw new Denied(reply.status)
  return reply
}

export async function get(path) {
  const body = await json(await read(path))
  if (body === null) throw new Unreachable()
  return body
}

export async function getText(path) {
  try {
    return new TextDecoder().decode(await (await read(path)).arrayBuffer())
  } catch (error) {
    if (error instanceof Denied || error instanceof SignedOut) throw error
    throw new Unreachable()
  }
}

function settle(status, body) {
  if (status === 409 && body?.earlier) throw new Refused('earlier')
  if (status >= 200 && status < 300) return body
  if (status < 500 || status === 507) throw new Refused(status, body?.detail)
  throw new Unknown()
}

export async function write(id, { method = 'POST', path, body }) {
  // Nothing is sent unless this read succeeds.
  const { csrf } = await get('session')
  let reply
  try {
    reply = await request(path, 90, {
      method, body, headers: { 'X-Outpost-CSRF': csrf, 'X-Outpost-Write': id },
    })
  } catch {
    throw new Unknown()
  }
  if (reply.status === 401) throw new SignedOut()
  if (reply.status === 202) throw new Unknown()
  return settle(reply.status, reply.ok ? await whole(reply) : await json(reply))
}

// A success that breaks off is still a lost reply. Only an upload has no body.
async function whole(reply) {
  try {
    const body = await reply.text()
    return body ? JSON.parse(body) : null
  } catch {
    throw new Unknown()
  }
}

// Returns the write's result, throws its refusal, or says that it is running.
// `lost` means this core process has no conclusive record of it, and
// `finished` that it ran and failed, so the same ID would not run again.
export async function outcome(id) {
  let record
  try {
    record = await get('writes/' + id)
  } catch (error) {
    if (error instanceof Denied && error.status === 404) return { lost: true }
    throw error
  }
  if (record.running) return { running: true }
  try {
    return { result: settle(record.status, record.body) }
  } catch (error) {
    if (error instanceof Unknown) return { lost: true, finished: true, detail: record.body?.detail }
    throw error
  }
}
