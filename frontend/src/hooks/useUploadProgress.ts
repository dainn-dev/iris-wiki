import { useCallback, useEffect, useRef, useState } from 'react'
import { toast } from 'sonner'
import { ApiError } from '@/api/client'
import { getActiveUpload, streamUpload, type UploadCounts, type UploadSnapshot } from '@/api/maintenance'
import i18n from '@/lib/i18n'

export type UploadProgress = Omit<UploadSnapshot, 'id' | 'phase'> & {
  id: string | null
  phase: UploadSnapshot['phase'] | 'transfer' | 'unavailable'
}

const now = () => Date.now() / 1000

function waitForPoll(signal: AbortSignal) {
  return new Promise<void>((resolve) => {
    const timer = setTimeout(finish, 1500)
    function finish() {
      clearTimeout(timer)
      signal.removeEventListener('abort', finish)
      resolve()
    }
    signal.addEventListener('abort', finish, { once: true })
  })
}

function finishWithError(progress: UploadProgress, error: string): UploadProgress {
  return {
    ...progress,
    phase: 'error',
    finished_at: now(),
    error,
    files: progress.files.map((file) => file.status === 'pending' || file.status === 'processing'
      ? { ...file, status: 'failed' }
      : file),
  }
}

function uploadSummary(result: UploadCounts) {
  const parts = [i18n.t('kb:upload.added', { count: result.added_count })]
  if (result.skipped_count) parts.push(i18n.t('kb:upload.skipped', { count: result.skipped_count }))
  if (result.failed_count) parts.push(i18n.t('kb:upload.failed', { count: result.failed_count }))
  return parts.join(' · ')
}

function notifyCompletion(progress: UploadProgress) {
  const result = progress.result
  if (progress.error) {
    toast.error(progress.error)
  } else if (result) {
    const summary = uploadSummary(result)
    if (result.failed_count && !result.added_count) {
      const reason = progress.files.find((f) => f.status === 'failed')?.message
      toast.error(i18n.t('kb:upload.errorToast', { summary }) + (reason ? i18n.t('kb:upload.reasonSuffix', { reason }) : ''))
    } else if (result.failed_count) {
      toast.warning(i18n.t('kb:upload.partialToast', { summary }))
    } else if (result.added_count) {
      toast.success(i18n.t('kb:upload.successToast', { summary }))
    } else {
      toast.info(i18n.t('kb:upload.existsToast', { summary }))
    }
  }
}

/** Owns the upload for one mounted, KB-keyed detail page. SSE and polling
 * never write progress concurrently: polling takes over after the stream ends. */
export function useUploadProgress(kb: string, refreshInventory: () => void, enabled = true) {
  const [progress, setProgress] = useState<UploadProgress | null>(null)
  const [checking, setChecking] = useState(true)
  const [conflict, setConflict] = useState(false)
  const request = useRef<AbortController | null>(null)
  const lastJobId = useRef<string | null>(null)
  const [failedUploads, setFailedUploads] = useState<{ file: File; message?: string | null }[]>([])

  const rememberFailures = useCallback((files: File[], outcome: UploadProgress) => {
    setFailedUploads((previous) => [
      ...previous.filter(({ file }) => !files.includes(file)),
      ...files.flatMap((file, index) => outcome.files[index]?.status === 'failed'
        ? [{ file, message: outcome.files[index].message ?? outcome.error }]
        : []),
    ])
  }, [])

  const release = useCallback((controller: AbortController) => {
    if (request.current === controller) request.current = null
  }, [])

  const poll = useCallback(async (signal: AbortSignal, tracked?: UploadProgress, rejectedId?: string | null) => {
    // A competing upload can get a 409 while the winner is still staging
    // bytes. Briefly retry null or the previous terminal batch in that case.
    // Also bounds retries on a persistent GET failure while tracking a known
    // job, so a server outage doesn't poll forever with the UI stuck "busy".
    const deadline = now() + 15
    const ownJobId = tracked?.id
    let failureDeadline = now() + 30
    while (!signal.aborted) {
      let snapshot: UploadSnapshot | null
      try {
        snapshot = await getActiveUpload(kb, AbortSignal.any([signal, AbortSignal.timeout(5000)]))
      } catch (error) {
        if (signal.aborted) return
        const permanent = error instanceof ApiError && [401, 403, 404].includes(error.status)
        if (!permanent && tracked && now() < failureDeadline) {
          await waitForPoll(signal)
          continue
        }
        snapshot = null
      }
      if (signal.aborted) return
      if (rejectedId !== undefined && !tracked && (!snapshot || snapshot.id === rejectedId)) {
        if (now() < deadline) {
          await waitForPoll(signal)
          continue
        }
        setChecking(false)
        setConflict(false)
        return
      }
      setChecking(false)
      // A known batch can expire, but a different id isn't its outcome. Don't
      // invent per-file failures when the actual outcomes are unknown.
      if (!snapshot || (tracked && snapshot.id !== tracked.id)) {
        setConflict(false)
        if (tracked) {
          setProgress({ ...tracked, phase: 'unavailable', finished_at: now(), error: i18n.t('kb:upload.progressUnavailable') })
          refreshInventory()
        }
        return
      }
      setProgress(snapshot)
      lastJobId.current = snapshot.id
      if (snapshot.phase !== 'running') {
        setConflict(false)
        refreshInventory()
        // Only toast for the batch THIS tab actually submitted and lost the
        // SSE stream for (its own job id, carried in via `tracked`) — never
        // for one merely restored on mount/reload or recovered after a 409.
        if (ownJobId && snapshot.id === ownJobId) notifyCompletion(snapshot)
        return snapshot // Retain terminal progress without refetching or replaying toasts.
      }
      tracked = snapshot
      failureDeadline = now() + 30
      await waitForPoll(signal)
    }
  }, [kb, refreshInventory])

  useEffect(() => {
    if (!enabled) return
    const controller = new AbortController()
    request.current = controller
    const timer = setTimeout(() => {
      void poll(controller.signal).finally(() => release(controller))
    }, 0)
    return () => {
      clearTimeout(timer)
      request.current?.abort()
      request.current = null
    }
  }, [enabled, poll, release])

  async function upload(files: File[]) {
    if (!enabled || !files.length || request.current || progress?.phase === 'running') return
    const controller = new AbortController()
    request.current = controller
    setConflict(false)
    let local: UploadProgress = {
      id: null,
      phase: 'transfer',
      started_at: now(),
      finished_at: null,
      files: files.map((file) => ({ name: file.name, status: 'pending' })),
      result: null,
      error: null,
    }
    setProgress(local)
    let failure: unknown
    try {
      await streamUpload(kb, files, (event) => {
        if (controller.signal.aborted) return
        switch (event.type) {
          case 'start':
            if (event.jobId) lastJobId.current = event.jobId
            local = { ...local, id: event.jobId ?? null, phase: 'running', started_at: now() }
            break
          case 'file_start':
          case 'file_done':
            local = { ...local, files: local.files.map((file, index) => index !== event.index ? file :
              event.type === 'file_start' ? { ...file, status: 'processing' } :
                { name: event.file.original_name, status: event.file.status, message: event.file.message }) }
            break
          case 'final': {
            const { files: outcomes, ...result } = event.result
            local = { ...local, phase: 'done', finished_at: now(), result,
              files: outcomes.map(({ original_name: name, status, message }) => ({ name, status, message })) }
            break
          }
          case 'error':
            local = finishWithError(local, event.message || i18n.t('kb:upload.incompleteToast'))
            break
        }
        setProgress(local)
      }, controller.signal)
    } catch (error) {
      failure = error
    }

    try {
      if (controller.signal.aborted) return
      if (local.phase === 'done' || local.phase === 'error') {
        rememberFailures(files, local)
        notifyCompletion(local)
        refreshInventory()
      } else if (local.id) {
        const outcome = await poll(controller.signal, local)
        if (outcome && !controller.signal.aborted) rememberFailures(files, outcome)
      } else if (failure instanceof ApiError && failure.status === 409 &&
        (failure.detail as { code?: string } | undefined)?.code !== 'kb_deleting') {
        setConflict(true)
        setProgress(progress)
        setChecking(true)
        await poll(controller.signal, undefined, lastJobId.current)
      } else {
        // No acceptance id: never mistake the last batch for this attempt.
        const message = failure instanceof ApiError ? failure.message : i18n.t('kb:upload.incompleteToast')
        const outcome = finishWithError(local, message)
        setProgress(outcome)
        rememberFailures(files, outcome)
        if (!(failure instanceof ApiError && failure.status === 403)) toast.error(message)
      }
    } finally {
      release(controller)
    }
  }

  function retryFile(file: File) {
    void upload([file])
  }

  return { progress, checking, conflict, upload, failedUploads, retryFile }
}
