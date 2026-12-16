import { useTranslation } from 'react-i18next'
import { useIsPresent } from 'motion/react'
import BackupForm from '@/components/BackupForm'

export default function KbBackupSection({ kb }: { kb: string }) {
  const { t } = useTranslation('backup')
  const present = useIsPresent()
  // The rest of the sheet stays mounted during exit. Drop the passphrase
  // state immediately and fetch a fresh plan on reopen.
  if (!present) return null
  return (
    <section className="space-y-3 pt-2">
      <h3 className="text-[12px] font-semibold text-muted-foreground tracking-wide">{t('heading')}</h3>
      <BackupForm key={kb} kb={kb} />
    </section>
  )
}
