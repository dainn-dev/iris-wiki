import { z } from "zod"
import { ApiError, apiFetch, apiStream, getToken, baseUrl, requestErrorScope, responseError } from "./client"
import i18n from "@/lib/i18n"

const outcome = z.enum(["added", "skipped", "failed"])
const counts = z.object({
  added_count: z.int().nonnegative(),
  skipped_count: z.int().nonnegative(),
  failed_count: z.int().nonnegative(),
})
const message = z.string().nullish()
const fileIndex = z.int().nonnegative()
const indexedFileStart = z.object({ index: fileIndex.optional() })
const addFile = z.object({ original_name: z.string(), status: outcome, message })
const indexedFileDone = addFile.extend({ index: fileIndex.optional() })
const addResult = counts.extend({ files: z.array(addFile) })
const start = z.object({ job_id: z.string().min(1).optional() })
const streamError = z.object({ message: z.string() })
const uploadFile = z.object({
  name: z.string(),
  status: z.union([z.enum(["pending", "processing"]), outcome]),
  message,
})
const activeUpload = z.object({
  id: z.string().min(1),
  phase: z.enum(["running", "done", "error"]),
  started_at: z.number(),
  finished_at: z.number().nullable(),
  files: z.array(uploadFile),
  result: counts.nullable(),
  error: z.string().nullable(),
})

export type UploadFile = z.infer<typeof uploadFile>
export type UploadSnapshot = z.infer<typeof activeUpload>
export type UploadCounts = z.infer<typeof counts>

export async function getActiveUpload(kb: string, signal?: AbortSignal): Promise<UploadSnapshot | null> {
  const data = await apiFetch<unknown>(`/api/v1/add/active?kb=${encodeURIComponent(kb)}`, {
    signal,
    cache: "no-store",
  })
  return activeUpload.nullable().parse(data)
}

/** One entry in a watcher's `recent_events` ring buffer (`WatchEventItem`). */
export interface WatchEventItem {
  ts: number
  event: string
  data: Record<string, unknown>
}

/**
 * `/api/v1/watch/{start,stop,status}` response (`WatchStatusResponse`).
 * When no watcher exists the backend returns just `{ kb, active: false }`;
 * the optional fields are only present while a watcher is (or was) live.
 */
export interface WatchStatus {
  kb: string
  active: boolean
  started_at?: number | null
  raw_dir?: string | null
  debounce?: number | null
  counters: Record<string, number>
  recent_events: WatchEventItem[]
}

/** Events used by the upload panel; `uploaded`/`done` need no UI update. */
export type UploadEvent =
  | { type: "start"; jobId?: string }
  | { type: "file_start"; index: number }
  | { type: "file_done"; index: number; file: z.infer<typeof addFile> }
  | { type: "final"; result: z.infer<typeof addResult> }
  | { type: "error"; message: string }

/**
 * Upload documents via multipart `POST /api/v1/add` with `stream=true`, calling
 * `onEvent` as the backend reports per-file progress over SSE.
 *
 * This does NOT go through `apiStream` because the body is `FormData`, not JSON
 * — but the bearer token must still be attached by hand so the request carries
 * `Authorization` when a token is set. The SSE frame parsing mirrors
 * `apiStream` in `client.ts`. Events map to `_stream_add_uploads`:
 *   `file_start` → compile starting for one file,
 *   `file_done`  → that file's `AddFileItem` (status added/skipped/failed),
 *   `final`      → the summary `AddResponse`,
 *   `error`      → a stream-level failure message.
 *
 * Per-file events can interleave; index identifies the upload-order row,
 * including when multiple files share the same original name.
 *
 * Aborting stops the transfer/stream, not a batch the server has accepted.
 */
export async function streamUpload(
  kb: string,
  files: File[],
  onEvent: (ev: UploadEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const form = new FormData()
  form.append("kb", kb)
  form.append("stream", "true")
  files.forEach((f) => form.append("files", f))
  const token = getToken()
  const isCurrent = requestErrorScope(token)
  const res = await fetch(baseUrl() + "/api/v1/add", {
    method: "POST",
    headers: token ? { Authorization: `Bearer ${token}` } : {},
    body: form,
    signal,
  })
  if (!res.ok || !res.body) {
    if (res.status === 401 || res.status === 403) throw await responseError(res, { isCurrent })
    let detail = `${res.status} ${res.statusText}`
    let structured: { code: string; message: string } | undefined
    try {
      const j = await res.json()
      if (typeof j.detail === "string") detail = j.detail
      else if (typeof j.detail?.code === "string" && typeof j.detail?.message === "string") {
        structured = { code: j.detail.code, message: j.detail.message }
        detail = structured.message
      }
    } catch {
      // keep default message
    }
    const error = new ApiError(res.status, i18n.t("common:errors.uploadFailed", { detail }))
    error.detail = structured
    throw error
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buf = ""
  // Only older servers omit the index and emit strictly sequential events.
  let legacyIndex = -1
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
      const event = eventLine.slice("event: ".length)
      let data: unknown
      try {
        data = JSON.parse(dataLine.slice("data: ".length))
      } catch {
        // Malformed / non-JSON data frame — skip it like a robust SSE reader
        // instead of throwing out of the whole read loop.
        continue
      }
      switch (event) {
        case "start":
          // `job_id` is additive on the existing `start` frame — absent means
          // an older server that predates server-side batch tracking; the
          // caller then has no id to poll/restore with, which is fine since
          // this stream is still live.
          onEvent({ type: "start", jobId: start.parse(data).job_id })
          break
        case "file_start":
          onEvent({ type: "file_start", index: indexedFileStart.parse(data).index ?? ++legacyIndex })
          break
        case "file_done": {
          const { index, ...file } = indexedFileDone.parse(data)
          onEvent({ type: "file_done", index: index ?? legacyIndex, file })
          break
        }
        case "final":
          onEvent({ type: "final", result: addResult.parse(data) })
          break
        case "error":
          onEvent({ type: "error", message: streamError.parse(data).message })
          break
        // `uploaded` / `done` carry no per-file UI signal.
      }
    }
  }
}

/** `/api/v1/remove` response (`RemoveResponse`) — the subset the UI reads.
 *  `status` is `removed` on full success or `partial` when the local wiki files
 *  were removed but PageIndex cleanup failed (both are HTTP 200); on `partial`,
 *  `pageindex_error` carries why the remote cleanup failed. */
export interface RemoveResult {
  status: string
  name?: string | null
  doc_name?: string | null
  pageindex_error?: string | null
  message?: string | null
}

/**
 * Remove one document from a KB via `POST /api/v1/remove`.
 *
 * `identifier` is resolved by the backend (`_resolve_doc_identifier`) against
 * the original filename first (`metadata['name']`), then the slug
 * (`doc_name`), then a case-insensitive substring — so passing a document's
 * exact original `name` gives a deterministic single hit. A 404 means no
 * match; a 409 means the identifier matched multiple documents. Both surface
 * as an `ApiError` from `apiFetch`.
 */
export function removeDocument(kb: string, identifier: string): Promise<RemoveResult> {
  return apiFetch<RemoveResult>("/api/v1/remove", { body: { kb, identifier } })
}

export function watchStart(kb: string, debounce?: number): Promise<WatchStatus> {
  return apiFetch<WatchStatus>("/api/v1/watch/start", { body: { kb, debounce } })
}
export function watchStop(kb: string): Promise<WatchStatus> {
  return apiFetch<WatchStatus>("/api/v1/watch/stop", { body: { kb } })
}
export function watchStatus(kb: string): Promise<WatchStatus> {
  return apiFetch<WatchStatus>("/api/v1/watch/status", { body: { kb } })
}

/**
 * Stream a recompile (`POST /api/v1/recompile`). Emits SSE events
 * `start` / `doc` / `final` / `error` / `done` (see `_stream_recompile`).
 * With no `docName` it recompiles every indexed doc (`all_docs: true`).
 *
 * Pass an optional `signal` to make the stream cancellable — the caller aborts
 * it to stop the SSE (e.g. when the settings sheet closes) without leaving the
 * recompile running headless. Backward-compatible: omit it and nothing changes.
 */
export function runRecompile(kb: string, docName?: string, signal?: AbortSignal) {
  return apiStream(
    "/api/v1/recompile",
    {
      kb,
      doc_name: docName,
      all_docs: !docName,
      stream: true,
    },
    signal,
  )
}

export function runLint(kb: string, fix: boolean): Promise<unknown> {
  return apiFetch<unknown>("/api/v1/lint", { body: { kb, fix } })
}
