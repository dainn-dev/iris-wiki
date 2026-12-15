import { useEffect, useEffectEvent, useRef } from 'react'
import { useTranslation } from 'react-i18next'
import DocumentUploadControls from '@/components/DocumentUploadControls'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { useUploadProgress } from '@/hooks/useUploadProgress'

function refreshKbList() {
  window.dispatchEvent(new CustomEvent('openkb:reload-kbs'))
}

export default function ChatUploadDialog({ kb, open, note, onOpenChange }: {
  kb: string
  open: boolean
  note?: File
  onOpenChange: (open: boolean) => void
}) {
  const { t } = useTranslation('chat')
  const upload = useUploadProgress(kb, refreshKbList)
  const submitted = useRef<File | undefined>(undefined)
  const phase = upload.progress?.phase
  const ready = !upload.checking && phase !== 'transfer' && phase !== 'running'
  const submitNote = useEffectEvent((file: File) => {
    if (submitted.current === file) return
    submitted.current = file
    void upload.upload([file])
  })

  useEffect(() => {
    if (!note || !open || !ready) return
    submitNote(note)
  }, [note, open, ready])

  // Mid-transfer, closing would abandon the fetch holding the file bytes with
  // no way to resume it (unlike acceptance-onward, which the backend keeps
  // running independently of this dialog) — block the dialog's own close
  // paths (Escape, overlay click, the X), same as the Documents pane disabling
  // its dropzone/inputs while `blocked`. Compiling afterward is safe to leave
  // running in the background; `useUploadProgress` keeps observing it.
  const transferring = upload.progress?.phase === 'transfer'

  return (
    <Dialog open={open} onOpenChange={(next) => { if (next || !transferring) onOpenChange(next) }}>
      <DialogContent
        className="block max-h-[calc(100dvh-2rem)] overflow-y-auto"
        showCloseButton={!transferring}
      >
        <DialogHeader>
          <DialogTitle>{t('commands.add.label')}</DialogTitle>
          <DialogDescription>{t('commands.add.destination', { kb })}</DialogDescription>
        </DialogHeader>
        <DocumentUploadControls upload={upload} />
      </DialogContent>
    </Dialog>
  )
}
