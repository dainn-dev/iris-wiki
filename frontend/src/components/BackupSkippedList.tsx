import { useTranslation } from 'react-i18next'
import type { BackupSkippedItem } from '@/api/backup'

export default function BackupSkippedList({ items }: { items: BackupSkippedItem[] }) {
  const { t } = useTranslation('backup')
  if (!items.length) return null
  return (
    <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-[12.5px] text-foreground">
      <h4 className="font-semibold">{t('archiveOmissions')}</h4>
      <ul className="mt-1 list-disc space-y-1 pl-5 break-words">
        {items.map(({ name, path, reason }, index) => (
          <li key={index}>{name === null ? t('omittedPath', { path, reason }) : t('omittedNamedPath', { name, path, reason })}</li>
        ))}
      </ul>
    </div>
  )
}
