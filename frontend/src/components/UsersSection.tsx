import { useCallback, useEffect, useId, useState, type FormEvent } from "react"
import { Loader2, UserPlus } from "lucide-react"
import { useTranslation } from "react-i18next"
import { createUser, editUser, listUsers, removeUser, resetUserPassword, type AdminUser, type Role } from "@/api/auth"
import { ApiError } from "@/api/client"
import { useAuth } from "@/lib/auth-context"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { AlertDialog, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from "@/components/ui/alert-dialog"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"

const ROLES: Role[] = ["viewer", "editor", "admin"]
const ERROR_CODES = ["invalid_email", "last_admin", "conflict", "not_found", "forbidden"]
const errorKey = (error: unknown) => error instanceof ApiError && error.code && ERROR_CODES.includes(error.code) ? error.code : "error"

export default function UsersSection() {
  const { t, i18n } = useTranslation(["auth", "common"])
  const { mode, user, firstUserCreated, refreshMe } = useAuth()
  const [rows, setRows] = useState<AdminUser[]>()
  const [loadError, setLoadError] = useState<string>()
  const [error, setError] = useState<string>()
  const [busy, setBusy] = useState(false)
  const [email, setEmail] = useState("")
  const [role, setRole] = useState<Role>("viewer")
  const [confirm, setConfirm] = useState<{ email: string; action: "reset" | "remove" }>()
  const id = useId()
  const bootstrap = mode === "open" || mode === "token"
  const dateFormat = new Intl.DateTimeFormat(i18n.language || undefined, { dateStyle: "medium", timeStyle: "short" })
  const date = (value: string | null) => {
    const parsed = value ? new Date(value) : null
    return parsed && !Number.isNaN(parsed.getTime()) ? dateFormat.format(parsed) : "—"
  }
  const reload = useCallback(async (signal?: AbortSignal) => {
    try {
      const result = await listUsers(signal)
      if (!signal?.aborted) {
        setRows(result.users)
        setLoadError(undefined)
      }
    } catch (e) {
      if (!signal?.aborted) setLoadError(errorKey(e))
    }
  }, [])
  useEffect(() => {
    const controller = new AbortController()
    void Promise.resolve().then(() => { if (!controller.signal.aborted) return reload(controller.signal) })
    return () => controller.abort()
  }, [reload])

  const run = async (work: () => Promise<void>) => {
    if (busy) return
    setBusy(true)
    setError(undefined)
    try { await work() } catch (e) { setError(errorKey(e)) } finally { setBusy(false) }
  }
  const add = (e: FormEvent) => {
    e.preventDefault()
    void run(async () => {
      const address = email.trim()
      const created = await createUser(address, bootstrap ? "admin" : role)
      if (bootstrap) firstUserCreated(created?.email ?? address)
      else {
        setEmail("")
        await reload()
      }
    })
  }
  const patch = (email: string, fields: { role?: Role; disabled?: boolean }) => void run(async () => {
    await editUser(email, fields)
    if (email === user?.email) await refreshMe()
    await reload()
  })
  const applyConfirmation = () => {
    if (!confirm) return
    const { action, email } = confirm
    void run(async () => {
      if (action === "reset") await resetUserPassword(email)
      else await removeUser(email)
      setConfirm(undefined)
      await reload()
    })
  }

  const errorText = (code: string) => t(code === "forbidden" ? "forbidden" : `errors.${code}`)
  const selectClass = "h-9 rounded-md border border-input bg-background px-2 text-sm focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50"
  return (
    <section className="mt-5 space-y-6 rounded-2xl border border-[hsl(var(--glass-border))] glass-2 p-5" aria-labelledby={`${id}-heading`}>
      <h2 id={`${id}-heading`} className="text-base font-semibold">{t("users.title")}</h2>
      <div className="space-y-3">
        {bootstrap && <p className="rounded-md border border-amber-500/35 bg-amber-500/10 p-3 text-sm">{t("users.bootstrap")}</p>}
        <form className="flex flex-wrap items-end gap-3" onSubmit={add} aria-busy={busy}>
          <div className="w-full space-y-2 sm:max-w-xs">
            <Label htmlFor={`${id}-email`}>{t("email")}</Label>
            <Input id={`${id}-email`} type="email" autoComplete="off" value={email} required maxLength={254} disabled={busy}
              onChange={(e) => setEmail(e.target.value)} />
          </div>
          <div className="space-y-2">
            <Label htmlFor={`${id}-role`}>{t("users.role")}</Label>
            <select id={`${id}-role`} className={selectClass} value={bootstrap ? "admin" : role} disabled={busy || bootstrap}
              onChange={(e) => setRole(e.target.value as Role)}>
              {ROLES.map((value) => <option key={value} value={value}>{t(`roles.${value}`)}</option>)}
            </select>
          </div>
          <Button type="submit" disabled={busy}><UserPlus />{t("users.add")}</Button>
        </form>
        <p className="text-sm text-muted-foreground">{t("users.inviteInstructions")}</p>
      </div>
      {error && !confirm && <p role="alert" className="text-sm text-destructive">{errorText(error)}</p>}
      {loadError && <div className="flex flex-wrap items-center gap-3">
        <p role="alert" className="text-sm text-destructive">{t("users.loadFailed")} {errorText(loadError)}</p>
        <Button type="button" size="sm" variant="outline" onClick={() => void reload()}>{t("common:actions.refresh")}</Button>
      </div>}
      {!rows && !loadError && <p role="status" className="text-sm text-muted-foreground">{t("common:loading")}</p>}
      {rows?.length === 0 && <p className="text-sm text-muted-foreground">{t("users.empty")}</p>}
      {!!rows?.length && <Table aria-labelledby={`${id}-heading`}>
        <TableHeader><TableRow>
          <TableHead scope="col">{t("email")}</TableHead>
          <TableHead scope="col">{t("users.role")}</TableHead>
          <TableHead scope="col">{t("users.status")}</TableHead>
          <TableHead scope="col">{t("users.addedBy")}</TableHead>
          <TableHead scope="col">{t("users.passwordSetAt")}</TableHead>
          <TableHead scope="col">{t("users.actions")}</TableHead>
        </TableRow></TableHeader>
        <TableBody>{rows.map((row) => (
          <TableRow key={row.email}>
            <TableCell>
              <span className="font-medium">{row.email}</span>
              {row.source === "env" && <p className="text-xs text-muted-foreground">{t("users.env")}</p>}
            </TableCell>
            <TableCell>{row.source === "env" ? t(`roles.${row.role}`) : (
              <select className={selectClass} value={row.role} disabled={busy} aria-label={t("users.roleFor", { email: row.email })}
                onChange={(e) => patch(row.email, { role: e.target.value as Role })}>
                {ROLES.map((value) => <option key={value} value={value}>{t(`roles.${value}`)}</option>)}
              </select>
            )}</TableCell>
            <TableCell><Badge variant={row.status === "active" ? "secondary" : row.status === "disabled" ? "destructive" : "outline"}>
              {t(`status.${row.status}`)}
            </Badge></TableCell>
            <TableCell title={t("users.addedAt", { date: date(row.created_at) })}>
              {(["env", "local", "api-token", "cli"].includes(row.created_by) ? t(`actors.${row.created_by}`) : row.created_by) || "—"}
            </TableCell>
            <TableCell>{date(row.password_set_at)}</TableCell>
            <TableCell>
              <div className="flex gap-1">
                <Button type="button" size="sm" variant="ghost" disabled={busy}
                  onClick={() => patch(row.email, { disabled: row.status !== "disabled" })}>{t(row.status === "disabled" ? "users.enable" : "users.disable")}</Button>
                <Button type="button" size="sm" variant="ghost" disabled={busy}
                  onClick={() => { setError(undefined); setConfirm({ email: row.email, action: "reset" }) }}>{t("users.reset")}</Button>
                {row.source !== "env" && <Button type="button" size="sm" variant="ghost" className="text-destructive" disabled={busy}
                  onClick={() => { setError(undefined); setConfirm({ email: row.email, action: "remove" }) }}>{t("users.remove")}</Button>}
              </div>
            </TableCell>
          </TableRow>
        ))}</TableBody>
      </Table>}
      <AlertDialog open={!!confirm} onOpenChange={(next) => { if (!next && !busy) { setError(undefined); setConfirm(undefined) } }}>
        {confirm && <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t(`users.${confirm.action}`)}</AlertDialogTitle>
            <AlertDialogDescription>{t(`users.${confirm.action}Confirm`, { email: confirm.email })}</AlertDialogDescription>
          </AlertDialogHeader>
          {error && <p role="alert" className="text-sm text-destructive">{errorText(error)}</p>}
          <AlertDialogFooter>
            <AlertDialogCancel disabled={busy}>{t("common:actions.cancel")}</AlertDialogCancel>
            <Button type="button" variant="destructive" disabled={busy} onClick={applyConfirmation}>
              {busy && <Loader2 className="animate-spin" />}{t(`users.${confirm.action}`)}
            </Button>
          </AlertDialogFooter>
        </AlertDialogContent>}
      </AlertDialog>
    </section>
  )
}
