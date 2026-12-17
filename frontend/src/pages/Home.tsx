import { useEffect, useState } from "react"
import { useLocation, useNavigate } from "react-router"
import { useTranslation, Trans } from "react-i18next"
import { ArrowRight, Clock, Trash2 } from "lucide-react"
import ChatInput, { type SlashCommand } from "@/components/ChatInput"
import { getKbConfig, listKbs, type KbSummary } from "@/api/kb"
import { deleteSession, listSessions, type ChatSessionItem } from "@/api/chat"
import { useCustomModels } from "@/lib/model-catalog"
import { cn } from "@/lib/utils"

/** Decorative accent colors, cycled by KB position — the API carries no color. */
const DOTS = ["bg-blue-500", "bg-emerald-500", "bg-amber-500", "bg-violet-500", "bg-rose-500"]
const dotFor = (i: number) => DOTS[i % DOTS.length]

/** A session enriched with the KB it belongs to (sessions are per-KB). */
interface RecentSession extends ChatSessionItem {
  kb: string
  kbIndex: number
}

function formatWhen(iso: string): string {
  if (!iso) return ""
  return iso.replace("T", " ").replace("Z", "").slice(0, 16)
}

const HOME_MODELS_KEY = "openkb:home-models"

function loadHomeModels(): Map<string, string> {
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(HOME_MODELS_KEY) ?? "[]")
    if (Array.isArray(saved)) {
      return new Map(saved.filter((row): row is [string, string] =>
        Array.isArray(row) && row.length === 2 && row.every((value) => typeof value === "string"),
      ))
    }
  } catch {
    // The picker also works when browser storage is unavailable.
  }
  return new Map()
}

export default function Home() {
  const { t } = useTranslation("home")
  const navigate = useNavigate()
  const location = useLocation() as { state?: { kbId?: string } }
  const [kbs, setKbs] = useState<KbSummary[]>([])
  const [kbId, setKbId] = useState<string>(location.state?.kbId ?? "")
  const [recent, setRecent] = useState<RecentSession[]>([])
  const customModels = useCustomModels()
  const [homeModels, setHomeModels] = useState(loadHomeModels)
  const preferredModel = homeModels.get(kbId)
  // Keep a saved choice only while it remains in the catalog. On first use,
  // select the first custom model, not the KB's ingestion configuration.
  const modelOverride = (customModels.find(({ requested_model }) => requested_model === preferredModel)
    ?? customModels[0])?.requested_model ?? ""
  const [defaultModel, setDefaultModel] = useState<{ kb: string; model: string } | null>(null)

  const setModelOverride = (next: string) => {
    if (!kbId) return
    const updated = new Map(homeModels)
    if (next) updated.set(kbId, next)
    else updated.delete(kbId)
    setHomeModels(updated)
    try {
      localStorage.setItem(HOME_MODELS_KEY, JSON.stringify([...updated]))
    } catch {
      // Best-effort; the picker still works for this tab without persistence.
    }
  }

  useEffect(() => {
    if (!kbId) return
    let cancelled = false
    void getKbConfig(kbId, { silentForbidden: true })
      .then((config) => {
        if (!cancelled) setDefaultModel({ kb: kbId, model: config.model })
      })
      .catch(() => {})
    return () => { cancelled = true }
  }, [kbId])

  const changeKb = (nextKb: string) => {
    if (nextKb === kbId) return
    setDefaultModel(null)
    setKbId(nextKb)
  }

  useEffect(() => {
    let cancelled = false
    listKbs()
      .then(async (r) => {
        if (cancelled) return
        const list = r.knowledge_bases
        setKbs(list)
        setKbId((prev) => prev || list[0]?.name || "")
        // No cross-KB aggregate endpoint — fetch each KB's sessions and merge.
        const perKb = await Promise.all(
          list.map((kb, i) =>
            listSessions(kb.name)
              .then((res) => res.sessions.map((s): RecentSession => ({ ...s, kb: kb.name, kbIndex: i })))
              .catch(() => [] as RecentSession[]),
          ),
        )
        if (cancelled) return
        const merged = perKb
          .flat()
          .sort((a, b) => (a.updated_at < b.updated_at ? 1 : a.updated_at > b.updated_at ? -1 : 0))
          .slice(0, 6)
        setRecent(merged)
      })
      .catch(() => {
        if (!cancelled) setKbs([])
      })
    return () => { cancelled = true }
  }, [])

  const totalDocs = kbs.reduce((a, k) => a + k.document_count, 0)

  const send = (text: string, command: SlashCommand | null) => {
    // A selected command may carry no text (e.g. `/visualize` takes no args).
    if (!kbId || (!text.trim() && !command)) return
    navigate("/chat/new", {
      state: { text, commandId: command?.id ?? null, cmd: command?.cmd ?? null, kbId, model: modelOverride || undefined },
    })
  }

  const onDeleteSession = async (s: RecentSession) => {
    try {
      await deleteSession(s.kb, s.id)
      setRecent((prev) => prev.filter((x) => x.kb !== s.kb || x.id !== s.id))
    } catch (e) {
      console.error("delete session failed", e)
    }
  }

  return (
    <div className="h-full flex flex-col">
      {/* 上方：问候 + 最近会话（可滚动） */}
      <div className="flex-1 min-h-0 overflow-y-auto">
        <div className="max-w-[1100px] mx-auto px-6 lg:px-8 pt-[7vh] pb-6">
          <div className="anim-fade-up">
            <h1 className="text-[30px] font-bold tracking-[-0.02em]">{t("greeting")}</h1>
            <p className="mt-1.5 text-[14px] text-muted-foreground">
              <Trans
                t={t}
                i18nKey="ready"
                values={{ docs: totalDocs, kbs: kbs.length }}
                components={[
                  <span className="tabular-nums" />,
                  <span className="tabular-nums" />,
                ]}
              />
            </p>
          </div>

          {recent.length > 0 && (
            <div className="mt-8 anim-fade-up anim-d2">
              <div className="flex items-center gap-2 text-[12px] font-semibold text-muted-foreground tracking-wide">
                <Clock className="w-3.5 h-3.5" />
                {t("recentSessions")}
              </div>
              <div className="mt-3 grid grid-cols-1 sm:grid-cols-3 xl:grid-cols-4 gap-3">
                {recent.map((s, i) => (
                  <button
                    key={`${s.kb}/${s.id}`}
                    onClick={() =>
                      navigate(`/chat/${encodeURIComponent(s.id)}`, { state: { kbId: s.kb } })
                    }
                    className={cn(
                      "group text-left rounded-apple-md glass-2 border border-[hsl(var(--glass-border))] p-4 hover:shadow-glass hover:-translate-y-0.5 transition-all duration-fast ease-out-apple anim-fade-up",
                      `anim-d${(i % 4) + 1}`,
                    )}
                  >
                    <div className="flex items-start gap-2">
                      <div className="text-[14px] font-semibold leading-snug line-clamp-2 min-h-[40px] flex-1">
                        {s.title || t("untitledSession")}
                      </div>
                      <span
                        role="button"
                        tabIndex={0}
                        title={t("deleteSession")}
                        aria-label={t("deleteSession")}
                        onClick={(e) => {
                          e.stopPropagation()
                          onDeleteSession(s)
                        }}
                        onKeyDown={(e) => {
                          if (e.key === "Enter" || e.key === " ") {
                            e.stopPropagation()
                            onDeleteSession(s)
                          }
                        }}
                        className="w-7 h-7 rounded-lg grid place-items-center text-muted-foreground/50 hover:text-red-500 hover:bg-red-500/10 opacity-0 group-hover:opacity-100 transition-opacity"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </span>
                    </div>
                    <div className="mt-3 flex items-center gap-1.5 text-[11.5px] text-muted-foreground">
                      <span className={cn("w-1.5 h-1.5 rounded-full", dotFor(s.kbIndex))} />
                      {s.kb}
                      {s.updated_at && (
                        <>
                          <span className="opacity-50">·</span>
                          {formatWhen(s.updated_at)}
                        </>
                      )}
                      <ArrowRight className="w-3.5 h-3.5 ml-auto opacity-0 -translate-x-1 group-hover:opacity-100 group-hover:translate-x-0 transition-all text-accent-brand" />
                    </div>
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>

      {/* 底部：输入框（钉底，斜杠菜单向上弹有干净空间）+ tagline footer */}
      <div className="shrink-0 border-t border-[hsl(var(--glass-border))] glass-2">
        <div className="max-w-[1100px] mx-auto px-6 lg:px-8 pt-2.5 pb-2">
          <ChatInput
            kbId={kbId}
            onKbChange={changeKb}
            onSend={send}
            model={modelOverride || (defaultModel?.kb === kbId ? defaultModel.model : "")}
            onModelChange={setModelOverride}
            autoFocus
          />
          <p className="mt-2 text-center text-[11px] text-muted-foreground/70">
            {t("tagline")}
          </p>
        </div>
      </div>
    </div>
  )
}
