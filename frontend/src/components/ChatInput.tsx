import { useEffect, useMemo, useRef, useState } from "react"
import { useTranslation, Trans } from "react-i18next"
import { toast } from "sonner"
import {
  ArrowUp, BookOpen, ChevronDown, Cpu, X,
  Paperclip, Presentation, Sparkles, Waypoints,
  type LucideIcon,
} from "lucide-react"
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { listKbs, type KbSummary } from "@/api/kb"
import ChatUploadDialog from "@/components/ChatUploadDialog"
import { useAuth, type Permission } from "@/lib/auth-context"
import { useCustomModels } from "@/lib/model-catalog"
import { cn } from "@/lib/utils"

export interface SlashCommand {
  id: string
  cmd: string
  icon: LucideIcon
  permission: Permission
}

/**
 * Slash commands for generators and local document upload. Plain text (no
 * command) is a grounded chat turn that answers questions from the wiki.
 *
 * `id`/`cmd`/`icon` are code; user-facing `label`/`desc` are looked up at render
 * time via `t(\`commands.${id}.label|desc\`)` (i18n `chat` namespace).
 */
export const slashCommands: SlashCommand[] = [
  { id: "deck", cmd: "/deck", icon: Presentation, permission: "generate" },
  { id: "skill", cmd: "/skill", icon: Sparkles, permission: "generate" },
  { id: "visualize", cmd: "/visualize", icon: Waypoints, permission: "kb.read" },
  { id: "add", cmd: "/add", icon: Paperclip, permission: "doc.add" },
]

/** Commands this input handles itself (never sent as a chat turn). `/add`
 *  opens the upload dialog in place — unlike deck/skill/visualize, it has no
 *  backend "generator" endpoint and produces no chat message. */
const LOCAL_COMMAND_IDS = new Set(["add"])

function textToNoteFile(text: string): File {
  const stamp = new Date().toISOString().replace(/[:.]/g, "-")
  return new File([text], `chat-note-${stamp}.md`, { type: "text/markdown" })
}

/** Decorative accent colors, cycled by position — the API carries no color. */
const DOTS = ["bg-blue-500", "bg-emerald-500", "bg-amber-500", "bg-violet-500", "bg-rose-500"]
const dotFor = (i: number) => DOTS[i % DOTS.length]

interface Props {
  /** Selected KB *name* (the real KB identifier; there is no "auto" scope). */
  kbId: string
  onKbChange?: (id: string) => void
  onSend: (text: string, command: SlashCommand | null) => void
  /** Active model (session's, else the KB's effective default). */
  model?: string
  onModelChange?: (model: string) => void
  autoFocus?: boolean
  placeholder?: string
  disabled?: boolean
}

export default function ChatInput({
  kbId, onKbChange, onSend, model, onModelChange, autoFocus, placeholder, disabled,
}: Props) {
  const { t } = useTranslation("chat")
  const { can } = useAuth()
  const canReadKb = can("kb.read")
  const canAdd = can("doc.add")
  const [kbs, setKbs] = useState<KbSummary[]>([])
  const customModels = useCustomModels()
  const [value, setValue] = useState("")
  const [selected, setCmd] = useState<SlashCommand | null>(null)
  const cmd = selected && can(selected.permission) ? selected : null
  const [menuOpen, setMenuOpen] = useState(false)
  const [idx, setIdx] = useState(0)
  const [uploadDialog, setUploadDialog] = useState<{ kb: string; open: boolean; note?: File } | null>(null)
  const taRef = useRef<HTMLTextAreaElement>(null)

  useEffect(() => {
    if (!canReadKb) return
    listKbs().then((r) => setKbs(r.knowledge_bases)).catch(() => setKbs([]))
  }, [canReadKb])

  const modelLabel = model
    ? (customModels.find((m) => m.requested_model === model)?.display_name ?? model)
    : t("input.selectModel")

  const query = !cmd && value.startsWith("/") ? value.slice(1) : null
  const filtered = useMemo(() => {
    if (query === null) return []
    const q = query.toLowerCase()
    return slashCommands.filter(
      (c) => can(c.permission) && (c.cmd.slice(1).startsWith(q) || t(`commands.${c.id}.label`).includes(query)),
    )
  }, [can, query, t])

  useEffect(() => {
    setMenuOpen(query !== null && filtered.length > 0)
    setIdx(0)
  }, [query, filtered.length])

  useEffect(() => {
    if (autoFocus) taRef.current?.focus()
  }, [autoFocus])

  const paletteOpen = menuOpen && filtered.length > 0
  const activeIndex = Math.min(idx, filtered.length - 1)

  /** Open the upload dialog. `noteText`, when given (from `/add <text>`), is
   *  wrapped as a single Markdown file and auto-submitted through the same
   *  upload pipeline as a picked file — see {@link ChatUploadDialog}. */
  const openUpload = (noteText?: string) => {
    if (disabled || !canAdd) return false
    if (!kbId) {
      toast.info(t("input.selectKb"))
      return false
    }
    const note = noteText ? textToNoteFile(noteText) : undefined
    setUploadDialog({ kb: kbId, open: true, note })
    return true
  }

  const pick = (c: SlashCommand) => {
    if (!can(c.permission)) return
    if (LOCAL_COMMAND_IDS.has(c.id)) {
      openUpload()
    } else {
      setCmd(c)
    }
    setValue("")
    setMenuOpen(false)
    taRef.current?.focus()
  }

  const send = () => {
    if (disabled) return
    const text = value.trim()
    if (!text && !cmd) return
    // The send button and Enter after dismissing the palette also accept
    // `/add` (open the dialog) and `/add <text>` (save text as a note).
    if (!cmd && /^\/add(?:\s|$)/i.test(text)) {
      const note = value.trimStart().slice(4).replace(/^(?:\r?\n|[ \t])/, "")
      if (!openUpload(note.trim() ? note : undefined)) return
      setValue("")
      taRef.current?.focus()
      return
    }
    onSend(text, cmd)
    setValue("")
    setCmd(null)
    taRef.current?.focus()
  }

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (paletteOpen) {
      if (e.key === "ArrowDown") { e.preventDefault(); setIdx((i) => (i + 1) % filtered.length); return }
      if (e.key === "ArrowUp") { e.preventDefault(); setIdx((i) => (i - 1 + filtered.length) % filtered.length); return }
      if (e.key === "Enter" || e.key === "Tab") { e.preventDefault(); pick(filtered[activeIndex]); return }
      if (e.key === "Escape") { setMenuOpen(false); return }
    }
    if (e.key === "Backspace" && value === "" && cmd) { setCmd(null); return }
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); send() }
  }

  const currentIndex = kbs.findIndex((k) => k.name === kbId)
  const currentKb = currentIndex >= 0 ? kbs[currentIndex] : null

  return (
    <div className="relative">
      {/* 斜杠命令面板 */}
      {paletteOpen && (
        <div className="absolute bottom-full left-0 right-0 mb-2 rounded-apple-lg glass overflow-hidden z-20 anim-fade-up">
          <div className="px-3 pt-2.5 pb-1 text-[11px] font-semibold text-muted-foreground tracking-wide">{t("commands.paletteHeading")}</div>
          {filtered.map((c, i) => (
            <button
              key={c.id}
              onMouseDown={(e) => { e.preventDefault(); pick(c) }}
              onMouseEnter={() => setIdx(i)}
              className={cn(
                "w-full flex items-center gap-3 px-3 py-2.5 text-left transition-colors",
                i === activeIndex ? "bg-accent-brand/10" : "",
              )}
            >
              <span className={cn("w-8 h-8 rounded-lg grid place-items-center shrink-0", i === activeIndex ? "bg-accent-brand text-white" : "bg-muted text-muted-foreground")}>
                <c.icon className="w-4 h-4" />
              </span>
              <span className="min-w-0">
                <span className="flex items-baseline gap-2">
                  <span className="font-mono2 text-[13px] font-medium text-accent-brand">{c.cmd}</span>
                  <span className="text-[13px] font-medium text-foreground">{t(`commands.${c.id}.label`)}</span>
                </span>
                <span className="block text-[12px] text-muted-foreground truncate">{t(`commands.${c.id}.desc`)}</span>
              </span>
              {i === activeIndex && <kbd className="ml-auto text-[10px] text-muted-foreground border border-[hsl(var(--glass-border))] rounded px-1 py-0.5">Tab</kbd>}
            </button>
          ))}
        </div>
      )}

      {/* 输入框 */}
      <div className="rounded-apple-lg border border-[hsl(var(--glass-border))] glass-2 shadow-sm transition-shadow focus-within:shadow-md focus-within:border-accent-brand/40">
        {/* 命令 chip */}
        {cmd && (
          <div className="px-3 pt-3">
            <span className="inline-flex items-center gap-1.5 rounded-lg bg-accent-brand/10 border border-accent-brand/20 pl-2 pr-1 py-1">
              <cmd.icon className="w-3.5 h-3.5 text-accent-brand" />
              <span className="font-mono2 text-[12px] font-medium text-accent-brand">{cmd.cmd}</span>
              <span className="text-[12px] text-accent-brand">{t(`commands.${cmd.id}.label`)}</span>
              <button onClick={() => setCmd(null)} className="ml-0.5 rounded p-0.5 hover:bg-accent-brand/15 text-accent-brand/70">
                <X className="w-3 h-3" />
              </button>
            </span>
          </div>
        )}
        <textarea
          ref={taRef}
          value={value}
          onChange={(e) => setValue(e.target.value)}
          onKeyDown={onKeyDown}
          disabled={disabled}
          rows={2}
          placeholder={placeholder ?? (cmd ? t("input.cmdPlaceholder", { label: t(`commands.${cmd.id}.label`) }) : t("input.defaultPlaceholder"))}
          className="w-full resize-none bg-transparent px-4 pt-3 pb-1 text-[15px] leading-relaxed outline-none placeholder:text-muted-foreground disabled:cursor-not-allowed"
        />
        <div className="flex items-center gap-2 px-3 pb-3">
          {/* 作用域选择：必须选择一个真实知识库（无「自动选择」） */}
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <button className="flex items-center gap-1.5 h-7 px-2 rounded-apple-sm text-[12px] font-medium text-muted-foreground hover:bg-accent hover:text-foreground transition-colors">
                <BookOpen className="w-3.5 h-3.5" />
                {currentKb?.name || kbId || t("input.selectKb")}
                <ChevronDown className="w-3 h-3 opacity-60" />
              </button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start" className="w-52">
              {kbs.length === 0 && (
                <DropdownMenuItem disabled className="text-[13px] text-muted-foreground">
                  {t("input.noKbs")}
                </DropdownMenuItem>
              )}
              {kbs.map((k, i) => (
                <DropdownMenuItem key={k.name} onClick={() => onKbChange?.(k.name)} className="text-[13px]">
                  <span className={cn("w-2 h-2 rounded-full mr-1", dotFor(i))} />
                  {k.name}
                  {k.name === kbId && <span className="ml-auto text-accent-brand text-[11px]">{t("input.current")}</span>}
                </DropdownMenuItem>
              ))}
            </DropdownMenuContent>
          </DropdownMenu>

          {/* Only models manually added in Settings are selectable. */}
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <button
                title={model || t("input.selectModel")}
                className="flex items-center gap-1.5 h-7 px-2 rounded-apple-sm text-[12px] font-medium text-muted-foreground hover:bg-accent hover:text-foreground transition-colors max-w-44"
              >
                <Cpu className="w-3.5 h-3.5 shrink-0" />
                <span className="truncate">{modelLabel}</span>
                <ChevronDown className="w-3 h-3 opacity-60 shrink-0" />
              </button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start" className="w-80 max-h-72 overflow-y-auto">
              {customModels.length === 0 && (
                <DropdownMenuItem disabled className="text-[13px] text-muted-foreground">
                  {t("input.noModels")}
                </DropdownMenuItem>
              )}
              {customModels.map(({ requested_model, display_name }) => (
                <DropdownMenuItem
                  key={requested_model}
                  onSelect={() => onModelChange?.(requested_model)}
                  className="text-[12px]"
                >
                  <span className="min-w-0">
                    <span className="block truncate">{display_name}</span>
                    {display_name !== requested_model && (
                      <span className="block truncate font-mono2 text-muted-foreground">{requested_model}</span>
                    )}
                  </span>
                  {requested_model === model && <span className="ml-auto text-accent-brand text-[11px]">{t("input.current")}</span>}
                </DropdownMenuItem>
              ))}
            </DropdownMenuContent>
          </DropdownMenu>

          <div className="flex-1" />
          <span className="text-[11px] text-muted-foreground/70 hidden md:block">
            <Trans t={t} i18nKey="input.hint" components={[<span className="font-mono2 text-accent-brand" />]} />
          </span>
          <button
            onClick={send}
            disabled={disabled || (!value.trim() && !cmd)}
            className={cn(
              "w-8 h-8 rounded-full grid place-items-center transition-all",
              !disabled && (value.trim() || cmd) ? "bg-accent-brand text-white hover:opacity-90 shadow-sm" : "bg-muted text-muted-foreground",
            )}
          >
            <ArrowUp className="w-4 h-4" />
          </button>
        </div>
      </div>
      {canAdd && uploadDialog && (
        // Keyed on the KB captured at open time: switching the composer's KB
        // while the dialog is open must not retarget an in-flight upload.
        <ChatUploadDialog
          key={uploadDialog.kb}
          kb={uploadDialog.kb}
          open={uploadDialog.open}
          note={uploadDialog.note}
          onOpenChange={(open) => {
            setUploadDialog((prev) => (prev ? { ...prev, open } : prev))
            if (!open) requestAnimationFrame(() => taRef.current?.focus())
          }}
        />
      )}
    </div>
  )
}
