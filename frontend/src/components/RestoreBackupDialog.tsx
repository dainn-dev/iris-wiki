import { useEffect, useId, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Loader2, Upload } from 'lucide-react'
import { toast } from 'sonner'
import { ApiError } from '@/api/client'
import type { RestoreResponse, RestoreUploadResponse } from '@/api/backup'
import BackupSkippedList from '@/components/BackupSkippedList'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Progress } from '@/components/ui/progress'
import { useRestoreFlow, type RestoreFlow } from '@/hooks/useRestoreFlow'
import { useAuth } from '@/lib/auth-context'
import { formatArchiveSize } from '@/lib/backup'

export default function RestoreBackupDialog(props: { onRestored?: (result: RestoreResponse) => void }) {
  const { can } = useAuth()
  return can('backup') ? <AllowedRestoreBackupDialog {...props} /> : null
}

function AllowedRestoreBackupDialog({ onRestored }: { onRestored?: (result: RestoreResponse) => void }) {
  const { t } = useTranslation(['backup', 'common'])
  const [open, setOpen] = useState(false)
  const flow = useRestoreFlow((result) => {
    window.dispatchEvent(new CustomEvent('openkb:reload-kbs'))
    onRestored?.(result)
    toast.success(t('restore.complete'))
  })
  const id = useId()
  const title = useRef<HTMLHeadingElement>(null)
  const stage = flow.result ? 'result' : flow.upload ? 'review' : 'file'

  useEffect(() => {
    if (open && stage !== 'file') title.current?.focus()
  }, [open, stage])

  return (
    <Dialog open={open} onOpenChange={(next) => { if (next || flow.reset()) setOpen(next) }}>
      <DialogTrigger asChild>
        <Button type="button" variant="outline"><Upload />{t('restore.title')}</Button>
      </DialogTrigger>
      <DialogContent showCloseButton={false} className="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-xl">
        <DialogHeader>
          <DialogTitle ref={title} tabIndex={-1} className="outline-none">
            {flow.result ? t('restore.complete') : t('restore.title')}
          </DialogTitle>
          <DialogDescription>
            {flow.result ? t('restore.resultDescription') : flow.upload ? t('restore.review') : t('restore.chooseDescription')}
          </DialogDescription>
        </DialogHeader>

        {flow.result ? (
          <>
            <RestoreResult result={flow.result} />
            <DialogFooter><DialogClose asChild><Button type="button">{t('common:actions.close')}</Button></DialogClose></DialogFooter>
          </>
        ) : flow.upload ? <ReviewForm flow={flow} upload={flow.upload} /> : (
          <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); void flow.submitUpload() }}>
            <div className="space-y-1.5">
              <label htmlFor={`${id}-file`} className="text-sm font-medium">{t('restore.fileLabel')}</label>
              <Input id={`${id}-file`} type="file" accept=".okb.zip,.zip" disabled={flow.uploading}
                onChange={(e) => flow.chooseFile(e.currentTarget.files?.[0] ?? null)} />
            </div>
            {flow.uploading && (
              <div className="space-y-2 text-sm text-muted-foreground">
                <p role="status">{flow.progress === 100 ? t('restore.inspecting') : t('restore.uploading')}</p>
                <Progress value={flow.progress} aria-label={t('restore.uploadProgress')} />
              </div>
            )}
            <RestoreError error={flow.uploadError} uploading />
            <DialogFooter>
              <DialogClose asChild><Button type="button" variant="outline">{t('common:actions.cancel')}</Button></DialogClose>
              <Button type="submit" disabled={!flow.file || flow.uploading}>
                {flow.uploading ? <Loader2 className="animate-spin" /> : <Upload />}{t('restore.upload')}
              </Button>
            </DialogFooter>
          </form>
        )}
      </DialogContent>
    </Dialog>
  )
}

function RestoreError({ error, uploading = false }: { error: unknown; uploading?: boolean }) {
  const { t } = useTranslation('backup')
  if (error == null) return null
  const code = error instanceof ApiError ? error.code : undefined
  const fallback = uploading ? t('restore.uploadFailed') : t('restore.failed')
  const detail = error instanceof ApiError && error.status !== 0 ? error.message : null
  return (
    <p role="alert" className="text-sm text-destructive break-words">
      {code === 'busy' ? t('busy') : code === 'not_found' && !uploading ? t('restore.uploadMissing')
        : code === 'too_large' ? t('restore.tooLarge') : code === 'invalid_archive' ? t('restore.invalidArchive') : fallback}
      {detail && code !== 'busy' && code !== 'not_found' ? <> {detail}</> : null}
    </p>
  )
}

function ReviewForm({ flow, upload }: { flow: RestoreFlow; upload: RestoreUploadResponse }) {
  const { t, i18n } = useTranslation(['backup', 'common', 'kbList'])
  const id = useId()
  const created = new Date(upload.created_at)
  const date = Number.isNaN(created.getTime()) ? upload.created_at : new Intl.DateTimeFormat(i18n.language, {
    dateStyle: 'medium', timeStyle: 'short',
  }).format(created)
  const nameError = flow.invalidName || flow.needsNewName

  return (
    <form className="space-y-4 text-sm" onSubmit={(e) => { e.preventDefault(); void flow.submitRestore() }}>
      <div className="space-y-2 rounded-lg border p-3 break-words">
        <p className="font-semibold">{t(upload.kind === 'kb' ? 'restore.single' : 'restore.bundle')}</p>
        <p>{t('archiveFile', { filename: upload.filename, size: formatArchiveSize(upload.size, i18n.language) })}</p>
        <p className="text-muted-foreground">{t('restore.metadata', { date, platform: upload.source_platform, version: upload.openkb_version })}</p>
        <p>{t(upload.includes_secrets ? 'restore.credentialsIncluded' : 'restore.credentialsNotIncluded')}</p>
        <h3 className="font-semibold">{t('common:nav.kbs')}</h3>
        {upload.kbs.length ? (
          <ul className="list-disc space-y-1 pl-5">
            {upload.kbs.map(({ name, source_path, conflict }) => (
              <li key={name}>
                {name} <span className="text-muted-foreground">({source_path})</span>
                {conflict !== null && <p className="text-amber-700 dark:text-amber-400">{t('restore.conflict', { conflict })}</p>}
              </li>
            ))}
          </ul>
        ) : <p className="text-muted-foreground">{t('noKbs')}</p>}
        {upload.global && (
          <div className="space-y-1 border-t pt-2">
            <h3 className="font-semibold">{t('restore.global')}</h3>
            <p>{t('restore.settings')}: <Names items={upload.global.settings_keys} /></p>
            <p>{t(upload.global.has_env ? 'restore.globalCredentialsIncluded' : 'restore.globalCredentialsNotIncluded')}</p>
            {upload.global.has_users && <p>{t('restore.accountsIncluded')}</p>}
            <p>{t('restore.skills')}: <Names items={upload.global.skills} /></p>
          </div>
        )}
      </div>
      <BackupSkippedList items={upload.skipped} />

      {upload.kind === 'kb' ? (
        <div className="space-y-1">
          <label htmlFor={`${id}-name`} className="font-medium">{t('kbList:create.nameLabel')}</label>
          <Input id={`${id}-name`} value={flow.name} disabled={flow.restoring} onChange={(e) => flow.setName(e.target.value)}
            aria-invalid={nameError} aria-describedby={`${id}-name-help`} />
          <p id={`${id}-name-help`} className={nameError ? 'text-xs text-destructive' : 'text-xs text-muted-foreground'}>
            {t(flow.needsNewName ? 'restore.renameRequired' : 'restore.nameRule')}
          </p>
        </div>
      ) : (
        <div className="space-y-2">
          <div className="flex items-start gap-2">
            <Checkbox id={`${id}-skip-existing`} className="mt-0.5" checked={flow.skipExisting} disabled={flow.restoring}
              aria-describedby={flow.needsSkipExisting ? `${id}-skip-note` : undefined}
              onCheckedChange={(value) => flow.setSkipExisting(value === true)} />
            <label htmlFor={`${id}-skip-existing`}>{t('restore.skipExisting')}</label>
          </div>
          {flow.needsSkipExisting && <p id={`${id}-skip-note`} className="text-xs text-amber-700 dark:text-amber-400">{t('restore.skipExistingRequired')}</p>}
          <div className="flex items-start gap-2">
            <Checkbox id={`${id}-overwrite`} className="mt-0.5" checked={flow.overwriteGlobal} disabled={flow.restoring}
              aria-describedby={`${id}-overwrite-note`} onCheckedChange={(value) => flow.setOverwriteGlobal(value === true)} />
            <label htmlFor={`${id}-overwrite`}>{t('restore.overwriteGlobal')}</label>
          </div>
          <p id={`${id}-overwrite-note`} className="text-xs text-muted-foreground">{t('restore.keepExisting')}</p>
          {upload.global?.has_users && flow.overwriteGlobal && !flow.skipSecrets && (
            <p className="text-xs text-amber-700 dark:text-amber-400">{t('restore.overwriteAccountsNote')}</p>
          )}
        </div>
      )}

      {upload.includes_secrets && (
        <div className="space-y-2 rounded-lg border p-3">
          {flow.needsPassphrase && (
            <div className="space-y-1">
              <label htmlFor={`${id}-phrase`} className="font-medium">{t('passphraseLabel')}</label>
              <Input id={`${id}-phrase`} type="password" autoComplete="off" value={flow.passphrase} disabled={flow.restoring}
                onChange={(e) => flow.changePassphrase(e.target.value)} aria-invalid={!!flow.passphraseError}
                aria-describedby={flow.passphraseError ? `${id}-phrase-error` : undefined} />
              {flow.passphraseError && <p id={`${id}-phrase-error`} role="alert" className="text-xs text-destructive">{t(`errors.${flow.passphraseError}`)}</p>}
            </div>
          )}
          <div className="flex items-start gap-2">
            <Checkbox id={`${id}-skip-secrets`} className="mt-0.5" checked={flow.skipSecrets} disabled={flow.restoring}
              onCheckedChange={(value) => flow.toggleSkipSecrets(value === true)} />
            <label htmlFor={`${id}-skip-secrets`}>{t('restore.skipCredentials')}</label>
          </div>
          {flow.skipSecrets && <p className="text-xs text-muted-foreground">{t('restore.skipCredentialsNote')}</p>}
        </div>
      )}

      <RestoreError error={flow.restoreError} />
      <DialogFooter className="flex-wrap">
        <DialogClose asChild><Button type="button" variant="outline" disabled={flow.restoring}>{t('common:actions.cancel')}</Button></DialogClose>
        <Button type="button" variant="outline" disabled={flow.restoring} onClick={flow.reset}>{t('restore.chooseAnother')}</Button>
        <Button type="submit" disabled={flow.restoring || !!nameError || flow.needsSkipExisting}>
          {flow.restoring && <Loader2 className="animate-spin" />}
          {t(flow.restoring ? 'restore.restoring' : 'restore.submit')}
        </Button>
      </DialogFooter>
    </form>
  )
}

function Names({ items }: { items: string[] }) {
  const { t, i18n } = useTranslation('backup')
  return items.length ? new Intl.ListFormat(i18n.language).format(items) : t('none')
}

function RestoreResult({ result }: { result: RestoreResponse }) {
  const { t } = useTranslation('backup')
  const global = result.global
  const changes = global ? [
    { label: t('restore.settings'), applied: global.settings_applied, kept: global.settings_kept },
    { label: t('restore.credentials'), applied: global.env_keys_applied, kept: global.env_keys_kept },
    { label: t('restore.skills'), applied: global.skills_applied, kept: global.skills_kept },
  ] : []

  return (
    <div className="space-y-4 break-words text-sm">
      <div>
        <h3 className="font-semibold">{t('restore.restoredKbs')}</h3>
        {result.restored.length ? (
          <ul className="list-disc space-y-2 pl-5">
            {result.restored.map((kb) => (
              <li key={kb.name}>
                {kb.name} <span className="text-muted-foreground">({kb.path})</span>
                <p className="text-xs text-muted-foreground">{t(kb.includes_secrets ? 'restore.credentialsRestored' : 'restore.credentialsNotRestored')}</p>
                <Warnings warnings={kb.warnings} />
              </li>
            ))}
          </ul>
        ) : <p className="text-muted-foreground">{t('none')}</p>}
      </div>
      {result.skipped.length > 0 && (
        <div>
          <h3 className="font-semibold">{t('restore.skippedKbs')}</h3>
          <ul className="list-disc space-y-1 pl-5">
            {result.skipped.map(({ name, reason }, index) => <li key={index}>{t('restore.skippedKb', { name, reason })}</li>)}
          </ul>
        </div>
      )}
      {changes.length > 0 && (
        <div className="space-y-2 rounded-lg border p-3">
          <h3 className="font-semibold">{t('restore.global')}</h3>
          {changes.map(({ label, applied, kept }) => (
            <div key={label}>
              <h4 className="font-medium">{label}</h4>
              <p>{t('restore.applied')}: <Names items={applied} /></p>
              <p>{t('restore.kept')}: <Names items={kept} /></p>
            </div>
          ))}
        </div>
      )}
      {global?.users_applied && <p>{t('restore.accountsRestored')}</p>}
      <Warnings warnings={result.warnings} />
    </div>
  )
}

function Warnings({ warnings }: { warnings: string[] }) {
  const { t } = useTranslation('backup')
  if (!warnings.length) return null
  return (
    <div className="mt-1 rounded-lg border border-amber-500/30 bg-amber-500/10 p-3">
      <p className="font-medium">{t('restore.warnings')}</p>
      <ul className="list-disc space-y-1 pl-5">
        {warnings.map((warning, index) => <li key={index}>{warning}</li>)}
      </ul>
    </div>
  )
}
