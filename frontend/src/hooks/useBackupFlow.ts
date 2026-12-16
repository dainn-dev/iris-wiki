import { useEffect, useRef, useState } from 'react'
import { ApiError } from '@/api/client'
import { createBackup, getBackupPlan, startDownload, type BackupPlan, type CreateBackupResponse } from '@/api/backup'
import { validateBackupPassphrase } from '@/lib/backup'

/**
 * Drives one "create backup" form -- plan fetch, credentials/passphrase
 * fields, and the `POST /api/v1/backup` submit (download kicked off via
 * `startDownload` on success). `kb: null` targets the whole installation.
 * Shared by `KbBackupSection` (per-KB) and `InstallationBackupSection`
 * (everything) through `BackupForm`.
 */
export function useBackupFlow(kb: string | null) {
  const [plan, setPlan] = useState<BackupPlan | null>(null)
  const [planError, setPlanError] = useState<unknown>(null)
  const [revision, setRevision] = useState(0)
  const [includeSecrets, setIncludeSecrets] = useState(true)
  const [passphrase, setPassphrase] = useState('')
  const [confirmation, setConfirmation] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [partialMessage, setPartialMessage] = useState<string | null>(null)
  const [result, setResult] = useState<CreateBackupResponse | null>(null)
  const operation = useRef<AbortController | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    void getBackupPlan(kb ?? undefined, controller.signal).then(
      (value) => { if (!controller.signal.aborted) setPlan(value) },
      (failure: unknown) => { if (!controller.signal.aborted) setPlanError(failure) },
    )
    return () => controller.abort()
  }, [kb, revision])

  useEffect(() => () => operation.current?.abort(), [])

  const hasSecrets = !!plan && (plan.kbs.some((entry) => entry.has_secrets)
    || (plan.scope === 'all' && plan.global_has_secrets))
  const code = error instanceof ApiError ? error.code : undefined
  const needsPassphrase = includeSecrets && !!plan?.needs_passphrase
  const validation = needsPassphrase ? validateBackupPassphrase(passphrase, confirmation) : null
  const planIssues = plan?.kbs.filter((entry) => entry.issue !== null) ?? []
  const needsPartial = planIssues.length > 0 || partialMessage !== null

  function toggleSecrets(checked: boolean) {
    setIncludeSecrets(checked)
    if (!checked) {
      setPassphrase('')
      setConfirmation('')
      if (code === 'passphrase_required' || code === 'passphrase_invalid') setError(null)
    }
  }

  async function submit() {
    if (!plan || operation.current || validation) return
    const controller = new AbortController()
    operation.current = controller
    setBusy(true)
    setResult(null)
    setError(null)
    try {
      const response = await createBackup({
        kb,
        include_secrets: includeSecrets,
        passphrase: needsPassphrase ? passphrase : null,
        allow_partial: needsPartial,
      }, controller.signal)
      if (controller.signal.aborted) return
      setPassphrase('')
      setConfirmation('')
      setPartialMessage(null)
      startDownload(response.ticket)
      setResult(response)
    } catch (failure) {
      if (controller.signal.aborted) return
      if (failure instanceof ApiError && failure.code === 'partial_required') {
        setPartialMessage(failure.message)
      } else {
        setError(failure)
      }
    } finally {
      operation.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  return {
    plan, planError, includeSecrets, toggleSecrets, hasSecrets, needsPassphrase,
    passphrase, setPassphrase, confirmation, setConfirmation, validation, busy,
    error, code, planIssues, needsPartial, partialMessage, result, submit,
    retryPlan: () => { setPlanError(null); setRevision((value) => value + 1) },
  }
}
