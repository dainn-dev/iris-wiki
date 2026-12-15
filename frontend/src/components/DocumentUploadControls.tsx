import { useEffect, useRef, useState } from 'react'
import { CheckCircle2, Circle, CircleSlash2, FolderUp, Loader2, Upload, XCircle } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import type { useUploadProgress, UploadProgress } from '@/hooks/useUploadProgress'
import { readDroppedFiles } from '@/lib/droppedFiles'
import { cn } from '@/lib/utils'

/** Format a whole-seconds duration for the upload timer, e.g. `42s` or `1m 05s`. */
function formatDuration(sec: number): string {
  if (sec < 60) return `${sec}s`
  const m = Math.floor(sec / 60)
  const s = sec % 60
  return `${m}m ${String(s).padStart(2, '0')}s`
}

/** Status glyph for one per-file upload row. */
function UploadStatusIcon({ status }: { status: UploadProgress['files'][number]['status'] }) {
  switch (status) {
    case 'processing':
      return <Loader2 className="w-3.5 h-3.5 animate-spin text-muted-foreground" />
    case 'added':
      return <CheckCircle2 className="w-3.5 h-3.5 text-emerald-500 dark:text-emerald-400" />
    case 'skipped':
      return <CircleSlash2 className="w-3.5 h-3.5 text-muted-foreground" />
    case 'failed':
      return <XCircle className="w-3.5 h-3.5 text-red-500 dark:text-red-400" />
    default:
      return <Circle className="w-3.5 h-3.5 text-muted-foreground/50" />
  }
}

/** Per-file progress for the batch tracked by `useUploadProgress` — the
 *  live upload this tab started, or one restored from the server snapshot
 *  on mount/reload. `started_at`/`finished_at` are Unix seconds from the
 *  server contract; `transfer` (upload still in flight, pre-acceptance) has
 *  no server timestamp semantics but still carries a local `started_at`. */
function UploadProgressPanel({ progress, failedUploads, retryFile, blocked }: {
  progress: UploadProgress
  failedUploads: { file: File; message?: string | null }[]
  retryFile: (file: File) => void
  blocked: boolean
}) {
  const { t } = useTranslation(['kb'])
  const running = progress.phase === 'transfer' || progress.phase === 'running'
  const [clock, setClock] = useState(() => Date.now() / 1000)
  useEffect(() => {
    if (!running) return
    const timer = setInterval(() => setClock(Date.now() / 1000), 1000)
    return () => clearInterval(timer)
  }, [running])
  const elapsedSec = Math.max(0, Math.floor((progress.finished_at ?? clock) - progress.started_at))
  if (progress.files.length === 0 && !progress.error) return null
  return (
    <div className="mt-4">
      <div className="flex items-center justify-between">
        <h2 className="text-[13.5px] font-semibold text-foreground">
          {t('kb:upload.progressHeading', { count: progress.files.length })}
        </h2>
        {(running || progress.phase === 'done') && (
          <span className="text-[11.5px] text-muted-foreground tabular-nums shrink-0">
            {running
              ? t('kb:upload.elapsedRunning', { time: formatDuration(elapsedSec) })
              : t('kb:upload.elapsedDone', { time: formatDuration(elapsedSec) })}
          </span>
        )}
      </div>
      <div className="mt-2 space-y-1.5">
        {progress.files.map((f, i) => (
          <div
            key={`${i}-${f.name}`}
            className="rounded-xl border border-[hsl(var(--glass-border))] glass-2 px-3 py-2 flex items-center gap-2.5"
          >
            <span className="shrink-0" aria-hidden="true">
              <UploadStatusIcon status={!running && f.status === 'processing' ? 'pending' : f.status} />
            </span>
            <div className="min-w-0 flex-1">
              <p className="text-[13px] text-foreground truncate" title={f.name}>{f.name}</p>
              {f.message && (f.status === 'failed' ? (
                <details className="text-[11.5px] text-muted-foreground break-words">
                  <summary className="cursor-pointer">{t('kb:upload.errorDetails')}</summary>
                  <p>{f.message}</p>
                </details>
              ) : <p className="text-[11.5px] text-muted-foreground break-words">{f.message}</p>)}
            </div>
            <span className="text-[11.5px] text-muted-foreground shrink-0">
              {!running && (f.status === 'pending' || f.status === 'processing')
                ? t('kb:upload.fileStatus.unknown')
                : t(`kb:upload.fileStatus.${f.status}`)}
            </span>
          </div>
        ))}
      </div>
      {failedUploads.length > 0 && (
        <section className="mt-4" aria-label={t('kb:upload.retryHeading')}>
          <h3 className="text-[13px] font-semibold">{t('kb:upload.retryHeading')}</h3>
          <ul className="mt-2 space-y-2">
            {failedUploads.map(({ file, message }, index) => (
              <li key={`${index}-${file.name}`} className="flex items-center gap-2">
                <div className="min-w-0 flex-1">
                  <p className="truncate text-[13px]" title={file.webkitRelativePath || file.name}>
                    {file.webkitRelativePath || file.name}
                  </p>
                  {message && <p className="break-words text-[11.5px] text-muted-foreground">{message}</p>}
                </div>
                <button type="button" disabled={blocked} onClick={() => retryFile(file)}
                  aria-label={t('kb:upload.retryFile', { name: file.webkitRelativePath || file.name })}
                  className="shrink-0 rounded-lg border px-3 py-1 text-xs enabled:hover:bg-accent disabled:opacity-60">
                  {t('kb:upload.retry')}
                </button>
              </li>
            ))}
          </ul>
        </section>
      )}
      {progress.error && (
        <p role="alert" className="mt-2 text-[12px] text-red-600 dark:text-red-400">{progress.error}</p>
      )}
    </div>
  )
}

// Keep in sync with SUPPORTED_EXTENSIONS in openkb/cli.py.
const FOLDER_UPLOAD_FORMAT = /\.(pdf|md|markdown|docx|pptx|xlsx|xls|html|htm|txt|csv)$/i

export default function DocumentUploadControls({ upload }: { upload: ReturnType<typeof useUploadProgress> }) {
  const { t } = useTranslation('kb')
  const [dragActive, setDragActive] = useState(false)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const folderInputRef = useRef<HTMLInputElement>(null)
  const { progress, checking, conflict, upload: onUpload, failedUploads, retryFile } = upload
  const busy = progress?.phase === 'transfer' || progress?.phase === 'running'
  const [scanning, setScanning] = useState(false)
  const scan = useRef<AbortController | null>(null)
  useEffect(() => () => scan.current?.abort(), [])
  const blocked = checking || busy || scanning

  function uploadFolderFiles(selected: File[]) {
    const files = selected.filter((file) => FOLDER_UPLOAD_FORMAT.test(file.name)
      && !(file.webkitRelativePath || file.name).split('/').some((part) => part.startsWith('.')))
    if (!files.length) {
      toast.warning(t('kb:upload.folderEmpty'))
      return
    }
    const skipped = selected.length - files.length
    if (skipped) toast.info(t('kb:upload.folderSkipped', { count: skipped }))
    void onUpload(files)
  }

  async function uploadDrop(dataTransfer: DataTransfer) {
    if (blocked || scan.current) return
    const controller = new AbortController()
    scan.current = controller
    setScanning(true)
    try {
      const { files, hasFolder } = await readDroppedFiles(dataTransfer, controller.signal)
      if (controller.signal.aborted) return
      if (hasFolder) uploadFolderFiles(files)
      else void onUpload(files)
    } catch {
      if (!controller.signal.aborted) toast.error(t('kb:upload.folderReadError'))
    } finally {
      scan.current = null
      if (!controller.signal.aborted) setScanning(false)
    }
  }

  return (
    <>
    {/* Cancel the browser's default file drop even when this KB is busy. */}
    <div onDragOver={(e) => {
      e.preventDefault()
      if (!blocked) setDragActive(true)
    }} onDragLeave={() => setDragActive(false)} onDrop={(e) => {
      e.preventDefault()
      setDragActive(false)
      void uploadDrop(e.dataTransfer)
    }}>
      <button
        type="button"
        disabled={blocked}
        onClick={() => fileInputRef.current?.click()}
        className={cn(
          'mt-4 w-full rounded-2xl border-2 border-dashed px-6 py-9 grid place-items-center text-center transition-colors',
          dragActive
            ? 'border-accent-brand bg-accent-brand/5'
            : 'border-[hsl(var(--glass-border))] enabled:hover:border-foreground/20 glass-2',
          blocked ? 'opacity-70' : 'cursor-pointer',
        )}
      >
        {blocked ? (
          <span className="flex items-center gap-2 text-[13px] text-muted-foreground" role="status">
            <Loader2 className="w-4 h-4 animate-spin" />
            {scanning ? t('kb:upload.scanningDrop') : checking ? t('kb:upload.checking') : progress?.phase === 'transfer'
              ? t('kb:upload.transferring') : t('kb:upload.processing')}
          </span>
        ) : (
          <>
            <Upload className="w-6 h-6 text-muted-foreground" />
            <span className="mt-2 text-[13.5px] font-medium text-foreground">{t('kb:upload.dropzone')}</span>
            <span className="mt-1 text-[12px] text-muted-foreground">{t('kb:upload.dropzoneHint')}</span>
          </>
        )}
      </button>
      <input
        ref={fileInputRef}
        type="file"
        multiple
        disabled={blocked}
        className="hidden"
        onChange={(e) => {
          if (!blocked) void onUpload(Array.from(e.target.files ?? []))
          e.target.value = ''
        }}
      />
    </div>
    <div className="mt-2 flex items-center gap-2">
      <button
        type="button"
        disabled={blocked}
        onClick={() => folderInputRef.current?.click()}
        className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-[hsl(var(--glass-border))] px-3 text-[12px] font-medium hover:bg-accent disabled:opacity-60"
      >
        <FolderUp className="h-3.5 w-3.5" />
        {t('kb:upload.chooseFolder')}
      </button>
      <span className="text-[12px] text-muted-foreground">{t('kb:upload.folderHint')}</span>
      <input
        ref={(input) => {
          folderInputRef.current = input
          input?.setAttribute('webkitdirectory', '')
        }}
        type="file"
        multiple
        disabled={blocked}
        className="hidden"
        onChange={(e) => {
          const selected = Array.from(e.currentTarget.files ?? [])
          e.currentTarget.value = ''
          if (!blocked && selected.length) uploadFolderFiles(selected)
        }}
      />
    </div>
    {conflict && <p role="status" className="mt-2 text-[12px] text-muted-foreground">{t('kb:upload.conflict')}</p>}
    {progress && <UploadProgressPanel progress={progress} failedUploads={failedUploads} retryFile={retryFile} blocked={blocked} />}
    </>
  )
}
