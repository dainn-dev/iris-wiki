import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Loader2, PlugZap, Plus, Trash2 } from 'lucide-react'
import { toast } from 'sonner'
import { testModelConnection, type CustomModel } from '@/api/config'
import { Button } from '@/components/ui/button'

const errMsg = (e: unknown) => (e instanceof Error ? e.message : String(e))

export default function CustomModelsEditor({ value, onChange, disabled }: {
  value: CustomModel[]
  onChange: (models: CustomModel[]) => void
  disabled: boolean
}) {
  const { t } = useTranslation(['settings', 'common'])
  const [adding, setAdding] = useState(false)
  const [name, setName] = useState('')
  const [requested, setRequested] = useState('')
  // Which requested_model is mid-test, so only that row's button spins.
  const [testing, setTesting] = useState<string | null>(null)
  const duplicate = value.some((m) => m.requested_model === requested.trim())
  const reset = () => {
    setName('')
    setRequested('')
    setAdding(false)
  }
  const inputClass = 'mt-1 block w-full rounded-md border border-input bg-transparent px-3 py-2 text-sm'

  // Tests the SAVED global credentials, never this row's unsaved edits — the
  // id itself is whatever is already in `value`, so no draft state to pass in.
  const testConnection = async (m: CustomModel) => {
    setTesting(m.requested_model)
    try {
      await testModelConnection(m.requested_model)
      toast.success(t('settings:customModels.testSuccess', { name: m.display_name }))
    } catch (e) {
      toast.error(t('settings:customModels.testFailed', { name: m.display_name, error: errMsg(e) }))
    } finally {
      setTesting(null)
    }
  }

  return (
    <section className="space-y-3 rounded-2xl border border-[hsl(var(--glass-border))] glass-2 p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-sm font-semibold">{t('settings:customModels.title')}</h2>
          <p className="text-[12.5px] text-muted-foreground">{t('settings:customModels.desc')}</p>
        </div>
        {!adding && <Button type="button" size="sm" variant="outline" disabled={disabled} onClick={() => setAdding(true)}>
          <Plus className="size-4" />{t('settings:customModels.add')}
        </Button>}
      </div>
      {value.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border">
          {value.map((m) => (
            <li key={m.requested_model} className="flex items-center justify-between gap-2 px-3 py-2">
              <div className="min-w-0 break-words">
                <p className="text-sm font-medium">{m.display_name}</p>
                <p className="font-mono2 text-xs text-muted-foreground">{m.requested_model}</p>
              </div>
              <div className="flex shrink-0 items-center gap-1">
                <Button type="button" variant="ghost" size="icon" disabled={disabled || testing !== null}
                  title={t('settings:customModels.testHelp')}
                  aria-label={t('settings:customModels.testConnection', { name: m.display_name })}
                  aria-busy={testing === m.requested_model}
                  onClick={() => void testConnection(m)}>
                  {testing === m.requested_model
                    ? <Loader2 className="size-4 animate-spin" aria-hidden="true" />
                    : <PlugZap className="size-4" aria-hidden="true" />}
                </Button>
                <Button type="button" variant="ghost" size="icon" disabled={disabled}
                  aria-label={t('settings:customModels.remove', { name: m.display_name })}
                  onClick={() => onChange(value.filter((entry) => entry.requested_model !== m.requested_model))}>
                  <Trash2 className="size-4" />
                </Button>
              </div>
            </li>
          ))}
        </ul>
      )}
      {adding && (
        <form className="space-y-3" onSubmit={(e) => {
          e.preventDefault()
          if (disabled || !name.trim() || !requested.trim() || duplicate) return
          onChange([...value, { display_name: name.trim(), requested_model: requested.trim() }])
          reset()
        }}>
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="text-xs font-medium">
              {t('settings:customModels.displayName')}
              <input className={inputClass} autoFocus required disabled={disabled} value={name} onChange={(e) => setName(e.target.value)} />
            </label>
            <label className="text-xs font-medium">
              {t('settings:customModels.requestedModel')}
              <input className={`${inputClass} font-mono2`} required disabled={disabled} value={requested}
                aria-invalid={duplicate} placeholder="openai/my-model" onChange={(e) => setRequested(e.target.value)} />
            </label>
          </div>
          {duplicate && <p role="alert" className="text-xs text-red-600 dark:text-red-400">{t('settings:customModels.duplicate')}</p>}
          <div className="flex gap-2">
            <Button type="submit" size="sm" disabled={disabled || !name.trim() || !requested.trim() || duplicate}>{t('settings:customModels.add')}</Button>
            <Button type="button" size="sm" variant="ghost" onClick={reset}>{t('common:actions.cancel')}</Button>
          </div>
        </form>
      )}
    </section>
  )
}
