const LS_BASE = "openkb_api_base"
const LS_TOKEN = "openkb_token"
const LS_SESSION = "openkb_token_is_session"

export function getApiBase(): string {
  return localStorage.getItem(LS_BASE) || ""
}
export function getToken(): string {
  return localStorage.getItem(LS_TOKEN) || ""
}
export function setConnection(apiBase: string, token: string): void {
  localStorage.setItem(LS_BASE, apiBase)
  localStorage.setItem(LS_TOKEN, token)
  localStorage.removeItem(LS_SESSION)
}
/** Store/clear the session token in the SAME slot the shared token uses
 *  today (`setConnection`'s plumbing) — set on sign-in, cleared on sign-out. */
export function setToken(token: string): void {
  localStorage.setItem(LS_SESSION, "1")
  localStorage.setItem(LS_TOKEN, token)
}
export function getSharedToken(): string {
  return localStorage.getItem(LS_SESSION) ? "" : getToken()
}
export function clearToken(): void {
  localStorage.removeItem(LS_TOKEN)
  localStorage.removeItem(LS_SESSION)
}

/**
 * Warn ONCE if the configured API base is cross-origin AND served over plain
 * `http:` — the bearer token is attached to every request, so such a base would
 * send it in the clear. Advisory only (console; no UI) and never blocking:
 * same-origin or a relative base (the production mount at `/`) is always safe
 * and never warns; a LAN/dev `http://` endpoint still works, just with a
 * heads-up. The flag flips only once we actually warn, so a base later switched
 * from safe to unsafe can still surface the warning.
 */
let baseSafetyWarned = false
function checkBaseSafety(): void {
  if (baseSafetyWarned) return
  const base = getApiBase()
  if (!base) return // same-origin
  try {
    const url = new URL(base, window.location.origin)
    if (url.origin !== window.location.origin && url.protocol === "http:") {
      baseSafetyWarned = true
      console.warn(
        "[IRIS] The API base is cross-origin and served over http:. " +
          "Your API token is sent to this host in the clear on every request. " +
          "Use https for a remote API, or verify this URL is trusted.",
      )
    }
  } catch {
    // Not a parseable URL — it fails at fetch time; nothing to warn about here.
  }
}

export function baseUrl(): string {
  // Called by every request helper below (JSON, blob, SSE), so this is the one
  // place the base/token is first used — the right spot for the advisory.
  checkBaseSafety()
  return getApiBase().replace(/\/$/, "")
}

let unauthorizedHandler: (() => void) | null = null
export function onUnauthorized(cb?: () => void): void {
  unauthorizedHandler = cb ?? null
}

/**
 * Global 403 handler, set once by the auth provider: shows the "you don't
 * have permission" toast and refreshes `/auth/me` in the background (the
 * role may have just changed server-side). A request opted OUT via
 * `silentForbidden` (an optional background read that must degrade quietly —
 * e.g. the global/KB config reads behind the chat model picker, or
 * `GET /config/models`) still throws its `ApiError` normally; only the global
 * side effect is skipped for that one call.
 */
let forbiddenHandler: (() => void) | null = null
export function onForbidden(cb?: () => void): void {
  forbiddenHandler = cb ?? null
}

export class ApiError extends Error {
  status: number
  /** Structured `detail` payload when the backend returns an object rather than
   *  a plain string — e.g. the 409 multiple-match `{ message, candidates }` from
   *  `POST /api/v1/remove`. `message` is lifted onto `.message`; the whole object
   *  is kept here so callers can read the structured fields (candidates, etc.).
   *  `undefined` for string-detail errors (404) and network failures. */
  detail?: unknown
  /** Top-level machine-readable code, when supplied separately from `detail`. */
  code?: string
  retryAfter?: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

interface ErrorOptions {
  silentForbidden?: boolean
  silentUnauthorized?: boolean
  isCurrent?: () => boolean
  retryAfter?: string | null
}

/** Ignore auth side effects from a request sent by a previous session/server. */
export function requestErrorScope(token = getToken()): () => boolean {
  const base = getApiBase()
  return () => getApiBase() === base && getToken() === token
}

/** Shared by JSON, blob, SSE and multipart requests. */
export function parseApiError(
  status: number,
  statusText: string,
  body?: unknown,
  opts: ErrorOptions = {},
): ApiError {
  let message = `${status} ${statusText}`
  let structured: unknown
  let code: string | undefined
  if (body && typeof body === "object") {
    const { detail, code: rawCode } = body as { detail?: unknown; code?: unknown }
    if (typeof rawCode === "string") code = rawCode
    if (typeof detail === "string") {
      message = detail
    } else if (detail && typeof detail === "object" && typeof (detail as { message?: unknown }).message === "string") {
      message = (detail as { message: string }).message
      structured = detail
    } else {
      message = JSON.stringify(detail ?? body)
    }
  }
  const error = new ApiError(status, message)
  error.detail = structured
  error.code = code
  if (opts.retryAfter && /^\d+$/.test(opts.retryAfter)) error.retryAfter = Number(opts.retryAfter)
  if (opts.isCurrent?.() !== false) {
    // A wrong current password in Change Password is not a stale session.
    if (status === 401 && code !== "invalid_credentials" && !opts.silentUnauthorized) unauthorizedHandler?.()
    if (status === 403 && !opts.silentForbidden) forbiddenHandler?.()
  }
  return error
}

interface FetchOpts extends Pick<RequestInit, "method" | "signal" | "cache"> {
  body?: unknown
  /** Skip the global 403 toast + background `/auth/me` refresh for THIS
   *  request — the `ApiError` (status 403, code `forbidden`) is still thrown
   *  so the caller can fall back. Default false (every action keeps the
   *  toast); intended only for optional background reads that must degrade
   *  quietly, e.g. the global/KB config reads behind the chat model picker
   *  and Home, and `GET /config/models`. Has no effect on 401 handling. */
  silentForbidden?: boolean
  /** Public auth calls neither send a bearer nor trigger session expiry. */
  publicAuth?: boolean
  silentUnauthorized?: boolean
}

export async function responseError(res: Response, opts: ErrorOptions = {}): Promise<ApiError> {
  const body: unknown = await res.json().catch(() => undefined)
  return parseApiError(res.status, res.statusText, body, { ...opts, retryAfter: res.headers.get("Retry-After") })
}

/** JSON request/response helper. Attaches the bearer token when present. */
export async function apiFetch<T>(path: string, opts: FetchOpts = {}): Promise<T> {
  const token = getToken()
  const isCurrent = requestErrorScope(token)
  const headers: Record<string, string> = {}
  if (opts.body !== undefined) headers["Content-Type"] = "application/json"
  if (token && !opts.publicAuth) headers["Authorization"] = `Bearer ${token}`

  const res = await fetch(baseUrl() + path, {
    method: opts.method ?? (opts.body !== undefined ? "POST" : "GET"),
    headers,
    body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    signal: opts.signal,
    cache: opts.cache,
  })

  if (!res.ok) {
    throw await responseError(res, { ...opts, isCurrent, silentUnauthorized: opts.publicAuth || opts.silentUnauthorized })
  }

  const ct = res.headers.get("content-type") || ""
  if (ct.includes("application/json")) return res.json() as Promise<T>
  return res.text() as unknown as Promise<T>
}

/**
 * Fetch raw bytes with the bearer header attached, returning a blob: URL.
 * Use this for anything an <iframe>/<a download> needs to point at — those
 * elements cannot carry an Authorization header, and the token must never
 * appear in a query string.
 */
export async function fetchAsBlobUrl(path: string, opts: Pick<ErrorOptions, "silentForbidden"> = {}): Promise<string> {
  const token = getToken()
  const isCurrent = requestErrorScope(token)
  const headers: Record<string, string> = {}
  if (token) headers["Authorization"] = `Bearer ${token}`
  const res = await fetch(baseUrl() + path, { headers })
  if (!res.ok) throw await responseError(res, { ...opts, isCurrent })
  const blob = await res.blob()
  return URL.createObjectURL(blob)
}

export interface SseEvent {
  event: string
  data: any
}

/**
 * SSE stream over fetch (EventSource can't set Authorization headers).
 *
 * Pass an optional `signal` to make the stream cancellable: aborting it rejects
 * the in-flight `fetch`/`reader.read()` with an `AbortError`, which propagates
 * out of this generator so the consumer's `for await` throws. The consumer can
 * then distinguish a user-abort (`e.name === "AbortError"` / `signal.aborted`)
 * from a real error and settle silently — see `ChatSession.runTurn`.
 */
export async function* apiStream(
  path: string,
  body: unknown,
  signal?: AbortSignal,
  opts: Pick<ErrorOptions, "silentForbidden"> = {},
): AsyncGenerator<SseEvent> {
  const token = getToken()
  const isCurrent = requestErrorScope(token)
  const headers: Record<string, string> = { "Content-Type": "application/json" }
  if (token) headers["Authorization"] = `Bearer ${token}`

  const res = await fetch(baseUrl() + path, {
    method: "POST",
    headers,
    body: JSON.stringify(body),
    signal,
  })
  if (!res.ok) throw await responseError(res, { ...opts, isCurrent })
  if (!res.body) {
    throw new ApiError(res.status, `${res.status} ${res.statusText}`)
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buf = ""
  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buf += decoder.decode(value, { stream: true })
    const blocks = buf.split("\n\n")
    buf = blocks.pop() ?? ""
    for (const block of blocks) {
      const lines = block.split("\n")
      const eventLine = lines.find((l) => l.startsWith("event: "))
      const dataLine = lines.find((l) => l.startsWith("data: "))
      if (!eventLine || !dataLine) continue
      yield {
        event: eventLine.slice("event: ".length),
        data: JSON.parse(dataLine.slice("data: ".length)),
      }
    }
  }
}
