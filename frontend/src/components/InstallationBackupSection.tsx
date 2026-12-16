import { useTranslation } from 'react-i18next'
import { Archive } from 'lucide-react'
import BackupForm from '@/components/BackupForm'
import RestoreBackupDialog from '@/components/RestoreBackupDialog'

/** "Backup & restore" section of the Settings page: backing up the whole
 *  installation (every KB plus global settings/credentials/skills) and the
 *  entry point into the restore wizard. The restore dialog itself is shared
 *  verbatim with `KbList`'s "Restore from backup" button.
 *
 *  `onRestored` lets the caller refresh anything a bundle restore can change
 *  under it (here, Settings' own global-config view); `KbList`'s own mount of
 *  `RestoreBackupDialog` already refreshes via the `openkb:reload-kbs` signal
 *  the dialog fires on success, so it passes nothing extra. */
export default function InstallationBackupSection({ onRestored }: { onRestored?: () => void }) {
  const { t } = useTranslation('backup')
  return (
    <div className="anim-fade-up rounded-2xl border border-[hsl(var(--glass-border))] glass-2 p-5 space-y-4">
      <div className="flex items-center gap-2 text-[14px] font-semibold text-foreground">
        <Archive className="w-4 h-4 text-accent-brand" />{t('installationHeading')}
      </div>
      <p className="text-[12.5px] text-muted-foreground">{t('installationDesc')}</p>
      <BackupForm />
      <div className="border-t border-[hsl(var(--glass-border))] pt-4">
        <h4 className="text-[13px] font-semibold text-foreground">{t('restore.title')}</h4>
        <p className="mt-0.5 text-[12.5px] text-muted-foreground">{t('restore.entryDesc')}</p>
        <div className="mt-2.5">
          <RestoreBackupDialog onRestored={onRestored} />
        </div>
      </div>
    </div>
  )
}
