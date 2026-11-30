// 503 = the task list of this city is still loading for the first time
export const BUSY_MSG = 'Loading tasks, please try again in a moment.'

export class BusyError extends Error {
  constructor() {
    super(BUSY_MSG)
    this.busy = true
  }
}

// error for a non-ok response; 503 becomes a BusyError
export function httpError(res, body) {
  if (res.status === 503) return new BusyError()
  return new Error(body?.detail ?? `HTTP ${res.status}`)
}

// the busy message stands alone, other errors get their prefix
export function withPrefix(prefix, e) {
  return e.busy ? e.message : `${prefix}: ${e.message}`
}
