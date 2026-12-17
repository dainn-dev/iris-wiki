import { ApiError, apiFetch, baseUrl, getToken, parseApiError, requestErrorScope } from "./client"

/** One KB entry in a backup plan (`GET /api/v1/backup/plan`). `issue` is set
 *  when the KB cannot be backed up at all (e.g. its directory is missing) —
 *  the caller must offer `allow_partial` to continue without it. */
export interface BackupPlanKb {
  name: string
  path: string
  has_secrets: boolean
  issue: string | null
}

/** `GET /api/v1/backup/plan?kb=<name>` (omit `kb` for the whole installation).
 *  `scope` mirrors what was asked for: `"kb"` for a single KB, `"all"` for
 *  every KB plus global settings/credentials/skills. */
export interface BackupPlan {
  scope: "kb" | "all"
  kbs: BackupPlanKb[]
  global_has_secrets: boolean
  needs_passphrase: boolean
}

export function getBackupPlan(kb?: string, signal?: AbortSignal): Promise<BackupPlan> {
  const query = kb === undefined ? "" : `?kb=${encodeURIComponent(kb)}`
  return apiFetch<BackupPlan>(`/api/v1/backup/plan${query}`, { signal, cache: "no-store" })
}

/** Body for `POST /api/v1/backup`. `kb: null` backs up the whole installation. */
export interface CreateBackupRequest {
  kb: string | null
  include_secrets: boolean
  passphrase: string | null
  allow_partial: boolean
}

export interface BackupSkippedItem {
  name: string | null
  path: string
  reason: string
}

/** `POST /api/v1/backup` response. `ticket` single-use, redeemed by
 *  {@link downloadUrl}; `expires_in` is seconds. */
export interface CreateBackupResponse {
  ticket: string
  filename: string
  size: number
  kind: "kb" | "bundle"
  includes_secrets: boolean
  kbs: string[]
  skipped: BackupSkippedItem[]
  expires_in: number
}

export function createBackup(body: CreateBackupRequest, signal?: AbortSignal): Promise<CreateBackupResponse> {
  return apiFetch<CreateBackupResponse>("/api/v1/backup", { body, signal })
}

/**
 * Absolute download URL for a backup ticket. Per the API contract, this is
 * the ONE endpoint that does not take the bearer token — the single-use
 * ticket itself is the credential — so a plain, unauthenticated browser
 * navigation works. Navigate to this directly (anchor / `window.location.assign`);
 * NEVER `fetch` it as a blob, which would load a potentially-large archive
 * into page memory instead of letting the browser stream it to disk.
 */
export function downloadUrl(ticket: string): string {
  return baseUrl() + `/api/v1/backup/download/${encodeURIComponent(ticket)}`
}

/** Trigger the browser's native download for a backup ticket. A real
 *  navigation (not `fetch`), so the response streams to disk without ever
 *  materializing the archive in page memory. */
export function startDownload(ticket: string): void {
  window.location.assign(downloadUrl(ticket))
}

export interface RestoreUploadKb {
  name: string
  source_path: string
  includes_secrets: boolean
  conflict: string | null
}

export interface RestoreUploadGlobal {
  settings_keys: string[]
  has_env: boolean
  has_users: boolean
  skills: string[]
}

/** `POST /api/v1/restore/upload` response. `upload_id` identifies the staged
 *  archive for the following `POST /api/v1/restore` (and the cancel-time
 *  `DELETE /api/v1/restore/upload/{upload_id}`); `expires_in` is seconds.
 *  `global` is `null` for a single-KB archive. */
export interface RestoreUploadResponse {
  upload_id: string
  filename: string
  size: number
  kind: "kb" | "bundle"
  created_at: string
  openkb_version: string
  source_platform: string
  includes_secrets: boolean
  kbs: RestoreUploadKb[]
  global: RestoreUploadGlobal | null
  skipped: BackupSkippedItem[]
  expires_in: number
}

/**
 * Upload a backup archive via multipart `POST /api/v1/restore/upload`,
 * reporting transfer progress (0–100) as the bytes go up. Uses `XMLHttpRequest`
 * (not `fetch`) because `fetch` has no upload-progress event — the same reason
 * large-file upload code elsewhere in the app would need it, though today's
 * document uploads report only start/done per file via SSE, not byte-level
 * progress. Honors an optional `AbortSignal` to cancel the transfer.
 */
export function uploadRestoreArchive(
  file: File,
  onProgress?: (fraction: number) => void,
  signal?: AbortSignal,
): Promise<RestoreUploadResponse> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException("Upload aborted", "AbortError"))
      return
    }
    const xhr = new XMLHttpRequest()
    const abort = () => xhr.abort()
    // Register before open() for browsers that require it for upload events.
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && e.total > 0) onProgress?.(e.loaded / e.total)
    }
    xhr.upload.onload = () => onProgress?.(1)
    xhr.open("POST", baseUrl() + "/api/v1/restore/upload")
    xhr.responseType = "json"
    const token = getToken()
    const isCurrent = requestErrorScope(token)
    if (token) xhr.setRequestHeader("Authorization", `Bearer ${token}`)

    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300 && xhr.response?.upload_id) {
        resolve(xhr.response as RestoreUploadResponse)
      } else {
        reject(parseApiError(xhr.status, xhr.statusText, xhr.response, { isCurrent }))
      }
    }
    xhr.onerror = () => reject(new ApiError(0, "Restore upload connection failed"))
    xhr.onabort = () => reject(new DOMException("Upload aborted", "AbortError"))
    xhr.onloadend = () => signal?.removeEventListener("abort", abort)

    const form = new FormData()
    form.append("file", file)
    signal?.addEventListener("abort", abort, { once: true })
    try {
      xhr.send(form)
    } catch (e) {
      signal?.removeEventListener("abort", abort)
      reject(e)
    }
  })
}

/** Body for `POST /api/v1/restore`. `name` only applies to a single-KB
 *  archive; `skip_existing`/`overwrite_global` only apply to a bundle. */
export interface RestoreRequest {
  upload_id: string
  passphrase: string | null
  skip_secrets: boolean
  name: string | null
  skip_existing: boolean
  overwrite_global: boolean
}

export interface RestoredKb {
  name: string
  path: string
  includes_secrets: boolean
  warnings: string[]
}

export interface RestoreSkippedKb {
  name: string
  reason: string
}

export interface RestoreGlobalResult {
  users_applied: boolean
  settings_applied: string[]
  settings_kept: string[]
  env_keys_applied: string[]
  env_keys_kept: string[]
  skills_applied: string[]
  skills_kept: string[]
}

/** `POST /api/v1/restore` response. A failed restore (e.g. wrong passphrase)
 *  leaves the upload valid server-side — callers can retry without
 *  re-uploading by posting again with the same `upload_id`. */
export interface RestoreResponse {
  kind: "kb" | "bundle"
  restored: RestoredKb[]
  skipped: RestoreSkippedKb[]
  global: RestoreGlobalResult | null
  warnings: string[]
}

export function restoreFromUpload(body: RestoreRequest): Promise<RestoreResponse> {
  return apiFetch<RestoreResponse>("/api/v1/restore", { body })
}

/** Delete a staged upload (e.g. the user cancels/closes the restore wizard
 *  after uploading). Best-effort from the caller's point of view: the backend
 *  ticket expires on its own after `expires_in` seconds regardless. */
export function deleteRestoreUpload(uploadId: string): Promise<{ deleted: true }> {
  return apiFetch<{ deleted: true }>(`/api/v1/restore/upload/${encodeURIComponent(uploadId)}`, {
    method: "DELETE",
  })
}
