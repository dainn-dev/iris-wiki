import { useCallback, useEffect, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Cpu, FolderCog, Cloud, Info, Loader2, Save, KeyRound, MessageCircle, Trash2, Archive, UsersRound } from 'lucide-react'
import { toast } from 'sonner'
import { getGlobalConfig, patchGlobalConfig, type CustomModel, type GlobalConfig, type GlobalConfigPatch } from '@/api/config'
import { listKbs, type KbSummary } from '@/api/kb'
import ConnectorCards from '@/components/ConnectorCards'
import GdriveConnectorPanel from '@/components/GdriveConnectorPanel'
import ChatGPTConnect from '@/components/ChatGPTConnect'
import AboutTab from '@/components/AboutTab'
import EntityTypesEditor from '@/components/EntityTypesEditor'
import InstallationBackupSection from '@/components/InstallationBackupSection'
import UsersSection from '@/components/UsersSection'
import { useAuth, type Permission } from '@/lib/auth-context'
import { Switch } from '@/components/ui/switch'
import { RadioGroup, RadioGroupItem } from '@/components/ui/radio-group'
import { cn } from '@/lib/utils'
import { UnLanguageDatalist, UN_LANG_LIST_ID } from '@/components/UnLanguageDatalist'
import { ModelListDatalist, MODEL_LIST_ID } from '@/components/ModelListDatalist'
import CustomModelsEditor from '@/components/CustomModelsEditor'
import { invalidateModelCatalog } from '@/lib/model-catalog'

const errMsg = (e: unknown) => (e instanceof Error ? e.message : String(e))

// Labels resolve at render time via `t(\`settings:tabs.${id}\`)`; `id` is code.
const subtabs = [
  { id: 'model', icon: Cpu, permission: 'settings' },
  { id: 'general', icon: FolderCog, permission: 'settings' },
  { id: 'conn', icon: Cloud, permission: 'connectors' },
  { id: 'backup', icon: Archive, permission: 'backup' },
  { id: 'users', icon: UsersRound, permission: 'users.manage' },
  { id: 'about', icon: Info },
] satisfies ReadonlyArray<{ id: string; icon: typeof Cpu; permission?: Permission }>

const inputCls =
  'mt-1.5 w-full h-9 rounded-md border border-input bg-transparent px-3 text-[13px] font-mono2 outline-none focus-visible:ring-2 focus-visible:ring-ring focus:border-accent-brand'

export default function Settings() {
  // 'kbSettings' is pulled in to REUSE the per-KB gear's credential copy
  // (keyPlaceholder*/keyHint*/clear/basePlaceholder) for consistent copy.
  const { t } = useTranslation(['settings', 'common', 'kbSettings'])
  const [selectedTab, setTab] = useState<string>('model')

  // Last-fetched baseline. The editable form fields below are diffed against
  // this to build a minimal merge-patch on save.
  const [config, setConfig] = useState<GlobalConfig | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  // Keep separate drafts; only the selected source can update the server's
  // single effective model.
  const [apiKeyModel, setApiKeyModel] = useState('')
  const [chatgptModel, setChatgptModel] = useState('')
  const [language, setLanguage] = useState('')
  const [threshold, setThreshold] = useState('')
  // Whether agents may return images (text-only for gateways that reject them).
  const [imagesEnabled, setImagesEnabled] = useState(true)
  // Entity-extraction vocabulary, edited as chips. Seeded from the CLEANED
  // effective list (always includes "other"); diffed order-sensitively in
  // buildPatch. Server re-cleans on save, so client edits stay lightweight.
  const [entityTypes, setEntityTypes] = useState<string[]>([])
  // KB root directory. Emptying a previously-set root clears it (null → default),
  // mirroring the credential-base's empty→null discipline in buildPatch.
  const [kbRoot, setKbRoot] = useState('')
  // Global-default credentials (written to ~/.config/openkb/.env). The API key
  // is write-only: its value is never fetched, so the input starts empty and a
  // non-empty value means "rotate". `clearKey` defers an explicit-null removal
  // of an existing key into the same save (never echoing the value).
  const [apiKey, setApiKey] = useState('')
  const [apiBase, setApiBase] = useState('')
  const [clearKey, setClearKey] = useState(false)
  // Hand-added models (Settings → Model → "Add model"), written to
  // global.yaml's custom_models. Shared by every KB and the chat picker.
  const [customModels, setCustomModels] = useState<CustomModel[]>([])
  // Seed the source from the saved model; changing it never overwrites a draft.
  const [modelSource, setModelSource] = useState<'apikey' | 'chatgpt'>('apikey')

  const [saving, setSaving] = useState(false)
  const [kbs, setKbs] = useState<KbSummary[]>([])
  const [connKb, setConnKb] = useState("")

  const { can, role, mode } = useAuth()
  const canChatGPT = role === 'admin' && mode !== 'open'

  /** A reload resets both drafts; a save only updates the model it sent. */
  const applyConfig = useCallback((c: GlobalConfig, modelUpdate?: 'load' | 'apikey' | 'chatgpt') => {
    setConfig(c)
    if (modelUpdate === 'load') {
      const isChatGPT = canChatGPT && c.model.startsWith('chatgpt/')
      setApiKeyModel(isChatGPT ? '' : c.model)
      setChatgptModel(isChatGPT ? c.model : '')
      setModelSource(isChatGPT ? 'chatgpt' : 'apikey')
    } else if (modelUpdate === 'chatgpt') {
      setChatgptModel(c.model)
    } else if (modelUpdate === 'apikey') {
      setApiKeyModel(c.model)
    }
    setLanguage(c.language)
    setThreshold(String(c.pageindex_threshold))
    setEntityTypes(c.entity_types)
    setImagesEnabled(c.images_enabled ?? true)
    setKbRoot(c.kb_root ?? '')
    setApiBase(c.openai_api_base ?? '')
    setApiKey('')
    setClearKey(false)
    setCustomModels(c.custom_models ?? [])
  }, [canChatGPT])

  const tabs = subtabs.filter(({ permission }) => !permission || can(permission))
  const tab = tabs.some(({ id }) => id === selectedTab) ? selectedTab : tabs[0]?.id
  const canSettings = can('settings')
  const canConnectors = can('connectors')
  const useChatGPTModel = canChatGPT && modelSource === 'chatgpt'
  const model = useChatGPTModel ? chatgptModel : apiKeyModel
  const setModel = useChatGPTModel ? setChatgptModel : setApiKeyModel

  const [restoreRevision, setRestoreRevision] = useState(0)

  // Fetch the global defaults on mount and after an installation restore.
  useEffect(() => {
    if (!canSettings) return
    let cancelled = false
    setLoading(true)
    setLoadError(null)
    getGlobalConfig()
      .then((c) => !cancelled && applyConfig(c, 'load'))
      .catch((e) => !cancelled && setLoadError(errMsg(e)))
      .finally(() => !cancelled && setLoading(false))
    return () => {
      cancelled = true
    }
  }, [applyConfig, restoreRevision, canSettings])

  useEffect(() => {
    if (!canConnectors) return
    let cancelled = false
    listKbs()
      .then((r) => {
        if (cancelled) return
        setKbs(r.knowledge_bases)
        const last = sessionStorage.getItem("openkb_last_kb") || ""
        const names = r.knowledge_bases.map((k) => k.name)
        setConnKb((current) => {
          if (current && names.includes(current)) return current
          if (last && names.includes(last)) return last
          return names[0] || ""
        })
      })
      .catch(() => {
        if (!cancelled) setKbs([])
      })
    return () => {
      cancelled = true
    }
  }, [restoreRevision, canConnectors])

  /**
   * Diff the form against the baseline into a minimal merge-patch. The three
   * scalars are required, so an empty input is "no change", never a clear (they
   * never emit `null`). Credentials follow the per-KB gear's discipline: an
   * unchanged base is omitted, emptying a previously-set base clears it (null),
   * the api_key is sent only when the user typed one (rotate) or as an explicit
   * `null` when the user asked to clear an existing key. `api_key: ""` is never
   * sent (that would set an empty key). An omitted field is dropped by
   * JSON.stringify and left unchanged server-side (RFC 7386).
   */
  const buildPatch = useCallback(() => {
    const patch: GlobalConfigPatch = {}
    if (!config) return { patch, dirty: false }
    const cfg: NonNullable<GlobalConfigPatch['config']> = {}
    const m = model.trim()
    if (m && m !== config.model) cfg.model = m
    const l = language.trim()
    if (l && l !== config.language) cfg.language = l
    // Threshold is a positive doc-count cutoff; enforce the input's own min={1}
    // (a whole number >= 1). Anything else is invalid and simply not emitted —
    // the inline hint below the field surfaces why (see `thresholdInvalid`).
    const n = Number(threshold)
    if (threshold.trim() !== '' && Number.isInteger(n) && n >= 1 && n !== config.pageindex_threshold) {
      cfg.pageindex_threshold = n
    }
    // Order-INSENSITIVE compare: the vocabulary is a set (the compiler treats
    // it as an allowlist), and removing-then-re-adding a type appends it at the
    // end — so a same-set reorder must NOT dirty the form or persist a no-op.
    const a = [...entityTypes].sort()
    const b = [...config.entity_types].sort()
    if (a.length !== b.length || a.some((v, i) => v !== b[i])) {
      cfg.entity_types = entityTypes
    }
    if (imagesEnabled !== config.images_enabled) cfg.images_enabled = imagesEnabled
    if (Object.keys(cfg).length > 0) patch.config = cfg
    // When kb_root is env-pinned the field is read-only and the effective value
    // is the OPENKB_KB_ROOT env root, so never diff/emit it — a Save would
    // toast success then `applyConfig` would revert the field to the env root.
    if (!config.kb_root_env_pinned) {
      const rootTrim = kbRoot.trim()
      const currentRoot = config.kb_root ?? ''
      if (rootTrim !== currentRoot) patch.kb_root = rootTrim === '' ? null : rootTrim
    }
    const baseTrim = apiBase.trim()
    const currentBase = config.openai_api_base ?? ''
    if (baseTrim !== currentBase) patch.openai_api_base = baseTrim === '' ? null : baseTrim
    if (clearKey) patch.api_key = null
    else if (apiKey !== '') patch.api_key = apiKey
    const savedModels = config.custom_models ?? []
    if (customModels.length !== savedModels.length || customModels.some((m, i) =>
      m.requested_model !== savedModels[i]?.requested_model || m.display_name !== savedModels[i]?.display_name
    )) {
      patch.custom_models = customModels
    }
    return { patch, dirty: Object.keys(patch).length > 0 }
  }, [config, model, language, threshold, entityTypes, imagesEnabled, kbRoot, apiBase, apiKey, clearKey, customModels])

  const dirty = useMemo(() => buildPatch().dirty, [buildPatch])

  const save = useCallback(async () => {
    const { patch, dirty } = buildPatch()
    if (!dirty) {
      toast.info(t('common:noChanges'))
      return
    }
    // Capture the source at click time so the response can't overwrite the
    // other draft, even if the user switches sources while saving.
    const modelUpdate = patch.config?.model !== undefined ? (useChatGPTModel ? 'chatgpt' : 'apikey') : undefined
    setSaving(true)
    try {
      applyConfig(await patchGlobalConfig(patch), modelUpdate)
      if (patch.openai_api_base !== undefined || patch.api_key !== undefined || patch.custom_models !== undefined) {
        invalidateModelCatalog()
      }
      toast.success(t('settings:savedToast'))
    } catch (e) {
      toast.error(t('common:saveError', { error: errMsg(e) }))
    } finally {
      setSaving(false)
    }
  }, [buildPatch, applyConfig, t, useChatGPTModel])

  const hasKey = !!config?.has_api_key
  // Env-pinned root is display-only: it shows the effective OPENKB_KB_ROOT and
  // cannot be edited here (buildPatch also refuses to diff/emit it).
  const kbRootPinned = !!config?.kb_root_env_pinned
  // Non-empty threshold that isn't a whole number >= 1 (the input's own min).
  // Empty means "no change", so it is never flagged as invalid here.
  const thresholdInvalid = useMemo(() => {
    const s = threshold.trim()
    if (s === '') return false
    const n = Number(s)
    return !Number.isInteger(n) || n < 1
  }, [threshold])

  return (
    <div className="h-full overflow-y-auto">
      <div className="max-w-[1040px] mx-auto px-6 lg:px-8 py-8">
        <h1 className="text-[22px] font-extrabold tracking-tight text-foreground anim-fade-up">{t('common:nav.settings')}</h1>

        {/* 子页签 */}
        <div className="mt-5 flex flex-wrap gap-1.5 anim-fade-up anim-d1">
          {tabs.map((st) => (
            <button
              key={st.id}
              onClick={() => setTab(st.id)}
              className={cn(
                'inline-flex items-center gap-1.5 h-9 px-3.5 rounded-xl text-[13px] font-medium transition-colors',
                tab === st.id ? 'bg-primary text-primary-foreground shadow-sm' : 'text-muted-foreground hover:bg-accent hover:text-foreground',
              )}
            >
              <st.icon className="w-3.5 h-3.5" />
              {t(`settings:tabs.${st.id}`)}
            </button>
          ))}
        </div>

        {canSettings && loadError && (
          <div className="mt-4 rounded-lg bg-red-50 dark:bg-red-500/10 border border-red-200/70 dark:border-red-500/25 px-3 py-2 text-[12.5px] text-red-600 dark:text-red-400">
            {t('common:configLoadError', { error: loadError })}
          </div>
        )}

        {/* ---------- 模型 ---------- */}
        {tab === 'model' && (
          <div className="mt-5 space-y-4">
            {/* Credential source: a plain API key, or a signed-in ChatGPT
                subscription (only offered where ChatGPT connect applies —
                admin, non-"open" mode). Purely a view toggle; it decides which
                cards render below, never clears the other source's fields. */}
            {canChatGPT && (
              <div className="anim-fade-up rounded-2xl border border-[hsl(var(--glass-border))] glass-2 p-5">
                <div className="flex items-center gap-2 text-[14px] font-semibold text-foreground">
                  <Cpu className="w-4 h-4 text-accent-brand" />{t('settings:modelSection.sourceTitle')}
                </div>
                <p className="mt-0.5 text-[12.5px] text-muted-foreground">{t('settings:modelSection.sourceDesc')}</p>
                <RadioGroup
                  value={modelSource}
                  onValueChange={(v) => setModelSource(v as 'apikey' | 'chatgpt')}
                  className="mt-4 grid grid-cols-1 sm:grid-cols-2 gap-3"
                >
                  <label
                    htmlFor="model-source-apikey"
                    className={cn(
                      'flex items-start gap-3 rounded-xl border p-3.5 cursor-pointer transition-colors',
                      modelSource === 'apikey' ? 'border-accent-brand bg-accent-brand/5' : 'border-[hsl(var(--glass-border))] hover:bg-accent',
                    )}
                  >
                    <RadioGroupItem id="model-source-apikey" value="apikey" className="mt-0.5" />
                    <span className="min-w-0">
                      <span className="flex items-center gap-1.5 text-[13px] font-medium text-foreground">
                        <KeyRound className="w-3.5 h-3.5" />{t('settings:modelSection.sourceApiKey')}
                      </span>
                      <span className="block mt-0.5 text-[12px] text-muted-foreground">{t('settings:modelSection.sourceApiKeyDesc')}</span>
                    </span>
                  </label>
                  <label
                    htmlFor="model-source-chatgpt"
                    className={cn(
                      'flex items-start gap-3 rounded-xl border p-3.5 cursor-pointer transition-colors',
                      modelSource === 'chatgpt' ? 'border-accent-brand bg-accent-brand/5' : 'border-[hsl(var(--glass-border))] hover:bg-accent',
                    )}
                  >
                    <RadioGroupItem id="model-source-chatgpt" value="chatgpt" className="mt-0.5" />
                    <span className="min-w-0">
                      <span className="flex items-center gap-1.5 text-[13px] font-medium text-foreground">
                        <MessageCircle className="w-3.5 h-3.5" />{t('settings:modelSection.sourceChatGPT')}
                      </span>
                      <span className="block mt-0.5 text-[12px] text-muted-foreground">{t('settings:modelSection.sourceChatGPTDesc')}</span>
                    </span>
                  </label>
                </RadioGroup>
              </div>
            )}

            {(!canChatGPT || modelSource === 'apikey') ? (
              <>
                <div className="anim-fade-up anim-d1 rounded-2xl border border-[hsl(var(--glass-border))] glass-2 p-5">
                  <div className="flex items-center gap-2 text-[14px] font-semibold text-foreground">
                    <Cpu className="w-4 h-4 text-accent-brand" />{t('settings:modelSection.title')}
                  </div>
                  <p className="mt-0.5 text-[12.5px] text-muted-foreground">
                    {t('settings:modelSection.desc')}
                  </p>

                  <div className="mt-4 grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <div>
                      <label htmlFor="global-model" className="text-[12px] font-medium text-muted-foreground">{t('common:fields.model')}</label>
                      <ModelListDatalist draftModels={customModels} />
                      <input
                        id="global-model"
                        value={model}
                        list={MODEL_LIST_ID}
                        disabled={loading || !config}
                        onChange={(e) => setModel(e.target.value)}
                        placeholder="gpt-5.4"
                        className={inputCls}
                      />
                    </div>
                    <ThresholdField value={threshold} onChange={setThreshold} disabled={loading || !config} invalid={thresholdInvalid} />
                  </div>

                  <ImagesEnabledRow checked={imagesEnabled} onCheckedChange={setImagesEnabled} disabled={loading || !config} />
                </div>

                <CustomModelsEditor
                  value={customModels}
                  disabled={loading || !config}
                  onChange={setCustomModels}
                />

                {/* 全局默认凭证（写入 ~/.config/openkb/.env） */}
                <div className="anim-fade-up anim-d1 rounded-2xl border border-[hsl(var(--glass-border))] glass-2 p-5">
                  <div className="flex items-center gap-2 text-[14px] font-semibold text-foreground">
                    <KeyRound className="w-4 h-4 text-accent-brand" />{t('settings:credSection.title')}
                  </div>
                  <p className="mt-0.5 text-[12.5px] text-muted-foreground">
                    {t('settings:credSection.desc')}
                  </p>

                  <div className="mt-4 space-y-4">
                    <div>
                      <label htmlFor="llm-api-key" className="text-[12px] font-medium text-muted-foreground flex items-center gap-1">
                        <KeyRound className="w-3 h-3" />LLM_API_KEY
                      </label>
                      <input
                        id="llm-api-key"
                        type="password"
                        value={apiKey}
                        autoComplete="new-password"
                        disabled={loading || !config}
                        onChange={(e) => {
                          setApiKey(e.target.value)
                          if (e.target.value !== '') setClearKey(false)
                        }}
                        placeholder={hasKey ? t('kbSettings:keyPlaceholderSet') : t('kbSettings:keyPlaceholderUnset')}
                        className={inputCls}
                      />
                      <div className="mt-1.5 flex items-center gap-2 text-[11.5px] text-muted-foreground">
                        <span className={cn('inline-block w-1.5 h-1.5 rounded-full', hasKey && !clearKey ? 'bg-emerald-500' : 'bg-muted-foreground/40')} />
                        {clearKey
                          ? t('settings:credSection.clearPending')
                          : hasKey
                            ? t('kbSettings:keyHintSet')
                            : t('kbSettings:keyHintUnset')}
                        {hasKey && !clearKey && apiKey === '' && (
                          <button
                            type="button"
                            onClick={() => setClearKey(true)}
                            disabled={loading || !config}
                            className="ml-auto inline-flex items-center gap-1 h-7 px-2.5 rounded-lg border border-[hsl(var(--glass-border))] text-[12px] font-medium text-red-600 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-500/10 transition-colors disabled:opacity-60"
                          >
                            <Trash2 className="w-3 h-3" />{t('kbSettings:clear')}
                          </button>
                        )}
                        {clearKey && (
                          <button
                            type="button"
                            onClick={() => setClearKey(false)}
                            className="ml-auto inline-flex items-center h-7 px-2.5 rounded-lg border border-[hsl(var(--glass-border))] text-[12px] font-medium text-muted-foreground hover:bg-accent transition-colors"
                          >
                            {t('settings:credSection.undoClear')}
                          </button>
                        )}
                      </div>
                    </div>
                    <div>
                      <label htmlFor="llm-base-url" className="text-[12px] font-medium text-muted-foreground">LLM_BASE_URL</label>
                      <input
                        id="llm-base-url"
                        value={apiBase}
                        disabled={loading || !config}
                        onChange={(e) => setApiBase(e.target.value)}
                        placeholder={t('kbSettings:basePlaceholder')}
                        className={inputCls}
                      />
                    </div>
                  </div>
                </div>
              </>
            ) : (
              <>
                {/* Threshold & images apply regardless of model source, but the
                    Model text field moves into ChatGPTConnect's own picker below
                    so there is exactly one place to set it in this mode. */}
                <div className="anim-fade-up anim-d1 rounded-2xl border border-[hsl(var(--glass-border))] glass-2 p-5">
                  <div className="flex items-center gap-2 text-[14px] font-semibold text-foreground">
                    <Cpu className="w-4 h-4 text-accent-brand" />{t('settings:modelSection.indexingTitle')}
                  </div>
                  <p className="mt-0.5 text-[12.5px] text-muted-foreground">
                    {t('settings:modelSection.indexingDesc')}
                  </p>
                  <div className="mt-4 max-w-[260px]">
                    <ThresholdField value={threshold} onChange={setThreshold} disabled={loading || !config} invalid={thresholdInvalid} />
                  </div>
                  <ImagesEnabledRow checked={imagesEnabled} onCheckedChange={setImagesEnabled} disabled={loading || !config} />
                </div>

                <ChatGPTConnect
                  model={model}
                  onPickModel={setModel}
                  modelPickerDisabled={loading || !config || saving}
                />

                <p className="text-[12px] text-muted-foreground anim-fade-up">
                  {t('settings:chatgpt.composerHint')}
                </p>

                <CustomModelsEditor
                  value={customModels}
                  disabled={loading || !config}
                  onChange={setCustomModels}
                />
              </>
            )}

            <SaveBar dirty={dirty} saving={saving} onSave={save} disabled={loading || !config} />
          </div>
        )}

        {/* ---------- 通用 ---------- */}
        {tab === 'general' && (
          <div className="mt-5 space-y-4">
            <div className="anim-fade-up rounded-2xl border border-[hsl(var(--glass-border))] glass-2 p-5 space-y-5">
              <div>
                <label className="text-[13px] font-semibold text-foreground">{t('common:fields.wikiLanguage')}</label>
                <p className="mt-0.5 text-[12px] text-muted-foreground">{t('settings:general.langDesc')}</p>
                <input
                  list={UN_LANG_LIST_ID}
                  value={language}
                  disabled={loading || !config}
                  onChange={(e) => setLanguage(e.target.value)}
                  placeholder="en"
                  className={cn(inputCls, 'max-w-[240px]')}
                />
                <UnLanguageDatalist />
              </div>

              <div>
                <label className="text-[13px] font-semibold text-foreground">{t('common:fields.entityTypes')}</label>
                <p className="mt-0.5 text-[12px] text-muted-foreground">{t('settings:general.entityTypesDesc')}</p>
                <div className="mt-1.5 max-w-[560px]">
                  <EntityTypesEditor
                    value={entityTypes}
                    disabled={loading || !config}
                    onChange={setEntityTypes}
                  />
                </div>
                <p className="mt-1.5 text-[11.5px] text-muted-foreground">{t('settings:general.entityTypesNote')}</p>
              </div>

              <div>
                <label className="text-[13px] font-semibold text-foreground">{t('settings:general.kbRootLabel')}</label>
                <p className="mt-0.5 text-[12px] text-muted-foreground">{t('settings:general.kbRootDesc')}</p>
                <input
                  value={kbRoot}
                  disabled={loading || !config}
                  readOnly={kbRootPinned}
                  aria-readonly={kbRootPinned}
                  onChange={(e) => setKbRoot(e.target.value)}
                  placeholder={t('settings:general.kbRootPlaceholder')}
                  className={cn(
                    inputCls,
                    'max-w-[420px]',
                    kbRootPinned && 'cursor-not-allowed bg-muted/40 text-muted-foreground',
                  )}
                />
                {kbRootPinned && (
                  <p className="mt-1.5 text-[11.5px] text-muted-foreground">{t('settings:general.kbRootEnvPinned')}</p>
                )}
              </div>
            </div>

            <SaveBar dirty={dirty} saving={saving} onSave={save} disabled={loading || !config} />
          </div>
        )}

        {/* ---------- Data sources: Google Drive is live; remaining cards vote. ---------- */}
        {tab === 'conn' && (
          <div className="mt-5 space-y-3">
            <p className="text-[13px] text-muted-foreground anim-fade-up">
              {t('settings:conn.note')}
            </p>
            {kbs.length > 0 && (
              <label className="block text-[12.5px] text-muted-foreground">
                {t('settings:conn.kbLabel')}
                <select
                  className={`${inputCls} font-sans`}
                  value={connKb}
                  onChange={(e) => setConnKb(e.target.value)}
                >
                  {kbs.map((k) => (
                    <option key={k.name} value={k.name}>{k.name}</option>
                  ))}
                </select>
              </label>
            )}
            <GdriveConnectorPanel kb={connKb} />
            <ConnectorCards />
          </div>
        )}

        {/* ---------- Backup & restore ---------- */}
        {tab === 'backup' && (
          <div className="mt-5">
            <InstallationBackupSection onRestored={() => setRestoreRevision((r) => r + 1)} />
          </div>
        )}

        {/* ---------- 关于 ---------- */}
        {tab === 'users' && <UsersSection />}
        {tab === 'about' && <AboutTab />}
      </div>
    </div>
  )
}

/** Shared by both model-source branches so the threshold input and its
 *  validation message aren't duplicated. */
function ThresholdField({
  value, onChange, disabled, invalid,
}: {
  value: string
  onChange: (v: string) => void
  disabled: boolean
  invalid: boolean
}) {
  const { t } = useTranslation('settings')
  return (
    <div>
      <label className="text-[12px] font-medium text-muted-foreground">{t('common:fields.threshold')}</label>
      <input
        type="number"
        min={1}
        step={1}
        value={value}
        disabled={disabled}
        aria-invalid={invalid}
        onChange={(e) => onChange(e.target.value)}
        placeholder="20"
        className={cn(inputCls, invalid && 'border-red-500 focus:border-red-500 focus-visible:ring-red-500/40')}
      />
      {invalid && (
        <p className="mt-1.5 text-[11.5px] text-red-600 dark:text-red-400">
          {t('settings:modelSection.thresholdInvalid')}
        </p>
      )}
    </div>
  )
}

/** Shared by both model-source branches (image output is an indexing/chat
 *  behavior independent of which credential drives the model). */
function ImagesEnabledRow({
  checked, onCheckedChange, disabled,
}: {
  checked: boolean
  onCheckedChange: (v: boolean) => void
  disabled: boolean
}) {
  const { t } = useTranslation('settings')
  return (
    <div className="mt-4 flex items-center justify-between gap-4">
      <div>
        <label className="text-[12px] font-medium text-muted-foreground">
          {t('common:fields.imagesEnabled')}
        </label>
        <p className="mt-0.5 text-[12px] text-muted-foreground">
          {t('settings:modelSection.imagesEnabledDesc')}
        </p>
      </div>
      <Switch
        checked={checked}
        disabled={disabled}
        onCheckedChange={onCheckedChange}
        aria-label={t('common:fields.imagesEnabled')}
      />
    </div>
  )
}

function SaveBar({
  dirty, saving, disabled, onSave,
}: {
  dirty: boolean
  saving: boolean
  disabled: boolean
  onSave: () => void
}) {
  const { t } = useTranslation('settings')
  return (
    <div className="flex items-center gap-3">
      <button
        onClick={onSave}
        disabled={disabled || saving || !dirty}
        className="inline-flex items-center gap-1.5 h-9 px-4 rounded-xl bg-accent-brand text-white text-[13px] font-medium hover:bg-accent-brand/90 shadow-sm transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
      >
        {saving ? <Loader2 className="w-4 h-4 animate-spin" /> : <Save className="w-4 h-4" />}
        {t('saveChanges')}
      </button>
      {dirty && !saving && <span className="text-[12px] text-muted-foreground">{t('unsaved')}</span>}
    </div>
  )
}
