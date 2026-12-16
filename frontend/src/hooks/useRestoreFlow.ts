import { useEffect, useRef, useState } from 'react'
import { ApiError } from '@/api/client'
import {
  deleteRestoreUpload, restoreFromUpload, uploadRestoreArchive,
  type RestoreResponse, type RestoreUploadResponse,
} from '@/api/backup'
import { isValidKbName } from '@/lib/backup'

function discardUpload(id: string) {
  // If cleanup fails (e.g. the connection is gone), the upload still expires.
  void deleteRestoreUpload(id).catch(() => {})
}

export function useRestoreFlow(onRestored: (result: RestoreResponse) => void) {
  const [file, setFile] = useState<File | null>(null)
  const [progress, setProgress] = useState<number | null>(null)
  const [uploading, setUploading] = useState(false)
  const [uploadError, setUploadError] = useState<unknown>(null)
  const [upload, setUpload] = useState<RestoreUploadResponse | null>(null)
  const [name, setName] = useState('')
  const [skipSecrets, setSkipSecrets] = useState(false)
  const [skipExisting, setSkipExisting] = useState(false)
  const [overwriteGlobal, setOverwriteGlobal] = useState(false)
  const [passphrase, setPassphrase] = useState('')
  const [passphraseError, setPassphraseError] = useState<'passphrase_required' | 'passphrase_invalid' | null>(null)
  const [restoring, setRestoring] = useState(false)
  const [restoreError, setRestoreError] = useState<unknown>(null)
  const [result, setResult] = useState<RestoreResponse | null>(null)
  const transfer = useRef<AbortController | null>(null)
  const staged = useRef<string | null>(null)
  const applying = useRef(false)
  const mounted = useRef(false)

  function releaseStaged() {
    if (staged.current) discardUpload(staged.current)
    staged.current = null
  }

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      transfer.current?.abort()
      // Do not delete the archive out from under an active restore.
      if (!applying.current) releaseStaged()
    }
  }, [])

  function reset() {
    if (applying.current) return false
    transfer.current?.abort()
    transfer.current = null
    releaseStaged()
    setFile(null)
    setProgress(null)
    setUploading(false)
    setUploadError(null)
    setUpload(null)
    setName('')
    setSkipSecrets(false)
    setSkipExisting(false)
    setOverwriteGlobal(false)
    setPassphrase('')
    setPassphraseError(null)
    setRestoreError(null)
    setResult(null)
    return true
  }

  function chooseFile(next: File | null) {
    setUploadError(null)
    setFile(next)
  }

  async function submitUpload() {
    if (!file || transfer.current) return
    const controller = new AbortController()
    transfer.current = controller
    setProgress(null)
    setUploading(true)
    setUploadError(null)
    try {
      const response = await uploadRestoreArchive(file, (fraction) => {
        if (!controller.signal.aborted) setProgress(Math.round(100 * fraction))
      }, controller.signal)
      if (controller.signal.aborted) {
        discardUpload(response.upload_id)
        return
      }
      staged.current = response.upload_id
      setFile(null)
      setUpload(response)
      setName(response.kind === 'kb' ? response.kbs[0]?.name ?? '' : '')
    } catch (failure) {
      if (!controller.signal.aborted) setUploadError(failure)
    } finally {
      if (transfer.current === controller) {
        transfer.current = null
        setUploading(false)
      }
    }
  }

  const sourceKb = upload?.kind === 'kb' ? upload.kbs[0] : undefined
  const needsNewName = !!sourceKb && sourceKb.conflict !== null && name.trim() === sourceKb.name
  const invalidName = upload?.kind === 'kb' && !isValidKbName(name)
  const needsSkipExisting = upload?.kind === 'bundle' && !skipExisting && upload.kbs.some((kb) => kb.conflict !== null)
  const needsPassphrase = !!upload?.includes_secrets && !skipSecrets

  async function submitRestore() {
    if (!upload || applying.current || invalidName || needsNewName || needsSkipExisting) return
    if (needsPassphrase && passphrase === '') {
      setPassphraseError('passphrase_required')
      return
    }
    applying.current = true
    setRestoring(true)
    setRestoreError(null)
    setPassphraseError(null)
    let response: RestoreResponse
    try {
      response = await restoreFromUpload({
        upload_id: upload.upload_id,
        passphrase: needsPassphrase ? passphrase : null,
        skip_secrets: skipSecrets,
        name: upload.kind === 'kb' ? name.trim() : null,
        skip_existing: upload.kind === 'bundle' && skipExisting,
        overwrite_global: upload.kind === 'bundle' && overwriteGlobal,
      })
    } catch (failure) {
      // The upload remains staged after a failed restore; let the user retry.
      if (!mounted.current) releaseStaged()
      else if (failure instanceof ApiError && (failure.code === 'passphrase_invalid' || failure.code === 'passphrase_required')) {
        setPassphraseError(failure.code)
      } else {
        setRestoreError(failure)
      }
      return
    } finally {
      applying.current = false
      if (mounted.current) setRestoring(false)
    }
    staged.current = null // The successful restore consumes the upload.
    if (mounted.current) {
      setPassphrase('')
      setResult(response)
    }
    onRestored(response)
  }

  return {
    file, chooseFile, uploading, progress, uploadError, upload, submitUpload,
    name, setName, invalidName, needsNewName, needsSkipExisting,
    skipSecrets, toggleSkipSecrets: (checked: boolean) => {
      setSkipSecrets(checked)
      setPassphrase('')
      setPassphraseError(null)
    },
    skipExisting, setSkipExisting, overwriteGlobal, setOverwriteGlobal,
    passphrase, changePassphrase: (value: string) => { setPassphrase(value); setPassphraseError(null) },
    needsPassphrase, passphraseError, restoring, restoreError, result, submitRestore, reset,
  }
}

export type RestoreFlow = ReturnType<typeof useRestoreFlow>
