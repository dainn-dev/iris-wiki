import { useId } from 'react'
import { useTranslation } from 'react-i18next'
import { Download, Loader2 } from 'lucide-react'
import { ApiError } from '@/api/client'
import { useBackupFlow } from '@/hooks/useBackupFlow'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { Button } from '@/components/ui/button'
import { formatArchiveSize } from '@/lib/backup'
import BackupSkippedList from '@/components/BackupSkippedList'

/** The credentials/passphrase + "create backup" form, driven by
 *  `useBackupFlow`. `kb` is omitted for the whole-installation form
 *  (`InstallationBackupSection`); set for the per-KB form (`KbBackupSection`). */
export default function BackupForm({ kb = null }: { kb?: string | null }) {
  const { t, i18n } = useTranslation(['backup', 'common'])
  const id = useId()
  const flow = useBackupFlow(kb)

  if (flow.planError) {
    return (
      <div className="space-y-2">
        <p role="alert" className="text-sm text-destructive">
          {flow.planError instanceof ApiError && flow.planError.code === 'busy'
            ? t('busy') : t('planFailed')}
        </p>
        <Button type="button" variant="outline" onClick={flow.retryPlan}>{t('common:actions.refresh')}</Button>
      </div>
    )
  }
  if (!flow.plan) return <p role="status" className="text-sm text-muted-foreground">{t('common:loading')}</p>

  const showList = flow.plan.scope === 'all' || flow.planIssues.length > 0
  const fieldError = flow.code === 'passphrase_invalid' || flow.code === 'passphrase_required'
  const validationMessage = flow.validation && (flow.passphrase || flow.confirmation)
    ? t(`validation.${flow.validation}`) : null
  const error = flow.error instanceof ApiError ? flow.error : null

  return (
    <form className="space-y-4" onSubmit={(e) => {
      e.preventDefault()
      void flow.submit()
    }}>
      {showList && (
        <div className="text-[13px]">
          <h4 className="font-semibold">{t('common:nav.kbs')}</h4>
          {flow.plan.kbs.length ? (
            <ul className="mt-1 list-disc space-y-1 break-words pl-5">
              {flow.plan.kbs.map(({ name, path, issue }) => (
                <li key={`${name}:${path}`}>
                  {name}
                  {issue !== null && <p className="text-amber-700 dark:text-amber-400">{t('unavailableKb', { path, issue })}</p>}
                </li>
              ))}
            </ul>
          ) : <p className="text-muted-foreground">{t('noKbs')}</p>}
        </div>
      )}

      {flow.hasSecrets && (
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            <Checkbox id={`${id}-credentials`} checked={flow.includeSecrets} disabled={flow.busy}
              aria-describedby={`${id}-credentials-note`} onCheckedChange={(checked) => flow.toggleSecrets(checked === true)} />
            <label htmlFor={`${id}-credentials`} className="text-[13px] font-medium">{t('includeCredentials')}</label>
          </div>
          <p id={`${id}-credentials-note`} className="text-[12px] text-muted-foreground">
            {flow.includeSecrets ? t('includeCredentialsOnDesc') : t('includeCredentialsOffDesc')}
          </p>
        </div>
      )}

      {flow.needsPassphrase && (
        <div className="max-w-lg space-y-3 rounded-lg border p-3">
          <p id={`${id}-phrase-note`} className="text-[12px] text-muted-foreground">{t('passphraseNote')}</p>
          <div className="space-y-1">
            <label htmlFor={`${id}-phrase`} className="text-[13px] font-medium">{t('passphraseLabel')}</label>
            <Input id={`${id}-phrase`} type="password" autoComplete="off" value={flow.passphrase}
              disabled={flow.busy} onChange={(e) => flow.setPassphrase(e.target.value)}
              aria-invalid={fieldError || (validationMessage !== null && flow.validation === 'passphraseTooShort')}
              aria-describedby={`${id}-phrase-note ${id}-phrase-error`} />
          </div>
          <div className="space-y-1">
            <label htmlFor={`${id}-confirm`} className="text-[13px] font-medium">{t('passphraseConfirmLabel')}</label>
            <Input id={`${id}-confirm`} type="password" autoComplete="off" value={flow.confirmation}
              disabled={flow.busy} onChange={(e) => flow.setConfirmation(e.target.value)}
              aria-invalid={validationMessage !== null && flow.validation === 'passphraseMismatch'}
              aria-describedby={`${id}-phrase-error`} />
          </div>
          <p id={`${id}-phrase-error`} aria-live="polite" className="text-[12px] text-destructive">
            {validationMessage ?? (fieldError ? t(`errors.${flow.code}`) : null)}
          </p>
        </div>
      )}

      {flow.needsPartial && (
        <div className="space-y-2 rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-[12.5px] break-words">
          <p className="font-medium">{t('partialRequired')}</p>
          {flow.planIssues.length > 0 && (
            <ul className="list-disc space-y-1 pl-5">
              {flow.planIssues.map(({ name, path, issue }) => (
                <li key={`${name}:${path}`}>{t('unavailableKb', { path: `${name} (${path})`, issue })}</li>
              ))}
            </ul>
          )}
          {flow.partialMessage && <p>{flow.partialMessage}</p>}
        </div>
      )}
      {flow.error != null && !fieldError && (
        <p role="alert" className="text-sm text-destructive break-words">
          {flow.code === 'busy' ? t('busy') : flow.code === 'not_found' ? t('sourceMissing')
            : error?.message ? t('backupFailedDetail', { detail: error.message }) : t('backupFailed')}
        </p>
      )}

      <Button type="submit" disabled={flow.busy || flow.validation !== null}>
        {flow.busy ? <Loader2 className="animate-spin" /> : <Download />}
        {flow.busy ? t('creating') : flow.needsPartial ? t('backupAnyway') : t('createBackup')}
      </Button>

      {flow.result && (
        <div role="status" className="space-y-2 rounded-lg border border-emerald-500/30 bg-emerald-500/10 p-3 text-[13px] break-words">
          <p className="font-medium">{t('downloadStarted', {
            filename: flow.result.filename, size: formatArchiveSize(flow.result.size, i18n.language),
          })}</p>
          <BackupSkippedList items={flow.result.skipped} />
        </div>
      )}
    </form>
  )
}
