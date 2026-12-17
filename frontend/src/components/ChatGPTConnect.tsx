import { useCallback, useEffect, useState } from "react"
import { useTranslation } from "react-i18next"
import { Loader2, MessageCircle } from "lucide-react"
import { toast } from "sonner"
import { ApiError } from "@/api/client"
import {
  cancelChatGPTDeviceSignIn,
  getChatGPTStatus,
  pollChatGPTDeviceSignIn,
  startChatGPTDeviceSignIn,
  type ChatGPTStatus,
} from "@/api/chatgpt"

const errMsg = (e: unknown) => (e instanceof Error ? e.message : String(e))
const errCode = (e: unknown) => (e instanceof ApiError && e.code) || undefined
const POLL_MS = 3000

/**
 * Admin-only "Connect ChatGPT" card for the global Model settings. Lets an
 * admin sign in with their ChatGPT subscription so `model: chatgpt/*` works
 * without an API key (LiteLLM's native OAuth device-code provider — see
 * examples/configuration/README.md). One shared login per server; the
 * resulting token file is never sent to the browser, only status + the
 * one-time device code.
 */
export default function ChatGPTConnect() {
  const { t } = useTranslation(["settings", "common"])
  const [status, setStatus] = useState<ChatGPTStatus | null>(null)
  const [starting, setStarting] = useState(false)
  const [loadError, setLoadError] = useState<string>()
  const attemptId = status?.pending?.id

  const refresh = useCallback(async () => {
    try {
      setStatus(await getChatGPTStatus())
      setLoadError(undefined)
    } catch (e) {
      setLoadError(errMsg(e))
    }
  }, [])

  useEffect(() => {
    void refresh()
  }, [refresh])

  useEffect(() => {
    if (!attemptId) return
    let cancelled = false
    let handle: ReturnType<typeof setTimeout> | undefined
    const tick = async () => {
      try {
        const next = await pollChatGPTDeviceSignIn(attemptId)
        if (cancelled) return
        setStatus(next)
        if (next.configured) toast.success(t("settings:chatgpt.connectedToast"))
        else if (next.pending?.id === attemptId) handle = setTimeout(tick, POLL_MS)
      } catch (e) {
        if (cancelled) return
        if (errCode(e) === "chatgpt_inactive") {
          void refresh()
          return
        }
        toast.error(t("settings:chatgpt.pollError", { error: errMsg(e) }))
        handle = setTimeout(tick, POLL_MS)
      }
    }
    handle = setTimeout(tick, POLL_MS)
    return () => {
      cancelled = true
      clearTimeout(handle)
    }
    // attemptId alone identifies this attempt; refresh/t are stable enough not to restart polling.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [attemptId])

  const connect = async () => {
    setStarting(true)
    try {
      setStatus(await startChatGPTDeviceSignIn())
    } catch (e) {
      toast.error(errCode(e) === "chatgpt_busy" ? t("settings:chatgpt.busyToast") : errMsg(e))
    } finally {
      setStarting(false)
    }
  }

  const cancel = async () => {
    if (!attemptId) return
    try {
      setStatus(await cancelChatGPTDeviceSignIn(attemptId))
    } catch (e) {
      toast.error(errMsg(e))
    }
  }

  const pending = status?.pending

  return (
    <div className="anim-fade-up anim-d1 rounded-2xl border border-[hsl(var(--glass-border))] glass-2 p-5">
      <div className="flex items-center gap-2 text-[14px] font-semibold text-foreground">
        <MessageCircle className="w-4 h-4 text-accent-brand" />{t("settings:chatgpt.title")}
      </div>
      <p className="mt-0.5 text-[12.5px] text-muted-foreground">{t("settings:chatgpt.desc")}</p>

      {loadError && (
        <p className="mt-3 text-[12px] text-red-600 dark:text-red-400">
          {t("common:configLoadError", { error: loadError })}
        </p>
      )}

      {!loadError && status && (
        <div className="mt-4 flex items-start justify-between gap-4">
          <div className="flex items-center gap-2 text-[12.5px] text-muted-foreground">
            <span
              className={`inline-block w-1.5 h-1.5 rounded-full ${status.configured ? "bg-emerald-500" : "bg-muted-foreground/40"}`}
            />
            {status.configured ? t("settings:chatgpt.connected") : t("settings:chatgpt.notConnected")}
          </div>
          {!pending && (
            <button
              type="button"
              disabled={starting || status.busy}
              title={status.busy ? t("settings:chatgpt.busyHint") : undefined}
              onClick={() => void connect()}
              className="h-8 px-3 rounded-lg bg-accent-brand text-white text-[12.5px] font-medium inline-flex items-center gap-1.5 disabled:opacity-50 shrink-0"
            >
              {starting && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
              {status.configured ? t("settings:chatgpt.reconnect") : t("settings:chatgpt.connect")}
            </button>
          )}
        </div>
      )}

      {pending && (
        <div className="mt-3 rounded-xl border border-[hsl(var(--glass-border))] bg-muted/30 p-4 space-y-2.5">
          <p className="text-[12.5px] text-foreground">{t("settings:chatgpt.promptIntro")}</p>
          <div className="flex items-center gap-3 flex-wrap">
            <span className="font-mono2 text-[18px] font-semibold tracking-wider px-3 py-1.5 rounded-lg bg-background border border-[hsl(var(--glass-border))]">
              {pending.user_code}
            </span>
            <a
              href={pending.verification_url}
              target="_blank"
              rel="noopener noreferrer"
              className="h-8 px-3 rounded-lg border border-[hsl(var(--glass-border))] text-[12.5px] font-medium hover:bg-accent transition-colors"
            >
              {t("settings:chatgpt.openVerify")}
            </a>
          </div>
          <div className="flex items-center justify-between gap-3 pt-1">
            <p className="text-[11.5px] text-muted-foreground inline-flex items-center gap-1.5">
              <Loader2 className="w-3 h-3 animate-spin" />{t("settings:chatgpt.waiting")}
            </p>
            <button
              type="button"
              onClick={() => void cancel()}
              className="h-7 px-2.5 rounded-lg border border-[hsl(var(--glass-border))] text-[12px] font-medium text-muted-foreground hover:bg-accent transition-colors"
            >
              {t("common:cancel")}
            </button>
          </div>
        </div>
      )}
    </div>
  )
}
