import { useId, useRef, useState, type FormEvent } from "react"
import { KeyRound, Loader2, LogOut, UserRound } from "lucide-react"
import { useTranslation } from "react-i18next"
import { toast } from "sonner"
import { changePassword } from "@/api/auth"
import { ApiError } from "@/api/client"
import { useAuth } from "@/lib/auth-context"
import { validatePassword } from "@/lib/auth-helpers"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuLabel, DropdownMenuSeparator, DropdownMenuTrigger } from "@/components/ui/dropdown-menu"

export default function AccountMenu() {
  const { user, signOut } = useAuth()
  const { t } = useTranslation("auth")
  const [open, setOpen] = useState(false)
  const trigger = useRef<HTMLButtonElement>(null)
  if (user?.kind !== "user") return null

  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button ref={trigger} variant="ghost" size="icon-sm" aria-label={t("account")} title={t("account")}>
            <UserRound />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="max-w-[min(85vw,22rem)]">
          <DropdownMenuLabel>
            <div className="break-all">{user.email}</div>
            <div className="text-xs text-muted-foreground">{t(`roles.${user.role}`)}</div>
          </DropdownMenuLabel>
          <DropdownMenuSeparator />
          <DropdownMenuItem onSelect={() => setOpen(true)}><KeyRound />{t("changePassword")}</DropdownMenuItem>
          <DropdownMenuItem onSelect={() => void signOut()}><LogOut />{t("signOut")}</DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
      {open && <ChangePasswordDialog email={user.email ?? ""} close={() => setOpen(false)} restoreFocus={() => trigger.current?.focus()} />}
    </>
  )
}

function ChangePasswordDialog({ email, close, restoreFocus }: { email: string; close: () => void; restoreFocus: () => void }) {
  const { t } = useTranslation(["auth", "common"])
  const id = useId()
  const [current, setCurrent] = useState("")
  const [password, setPassword] = useState("")
  const [confirm, setConfirm] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string>()

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (busy) return
    const invalid = validatePassword(password, email, confirm)
    setError(invalid ?? undefined)
    if (invalid) return
    setBusy(true)
    try {
      await changePassword(current, password)
      toast.success(t("passwordChanged"))
      close()
    } catch (e) {
      const code = e instanceof ApiError ? e.code : undefined
      setError(code === "invalid_credentials" ? "incorrectPassword" : code === "weak_password" ? code : "error")
    } finally {
      setBusy(false)
    }
  }

  return (
    <Dialog open onOpenChange={(next) => { if (!next && !busy) close() }}>
      <DialogContent showCloseButton={false} onCloseAutoFocus={(e) => { e.preventDefault(); restoreFocus() }}>
        <DialogHeader>
          <DialogTitle>{t("changePassword")}</DialogTitle>
          <DialogDescription>{t("weak_password")}</DialogDescription>
        </DialogHeader>
        <form className="space-y-4" onSubmit={(e) => void submit(e)} aria-busy={busy}>
          <input type="text" hidden autoComplete="username" name="username" value={email} readOnly />
          <div className="space-y-2">
            <Label htmlFor={`${id}-current`}>{t("currentPassword")}</Label>
            <Input id={`${id}-current`} type="password" autoComplete="current-password" required disabled={busy}
              value={current} onChange={(e) => setCurrent(e.target.value)} />
          </div>
          <div className="space-y-2">
            <Label htmlFor={`${id}-new`}>{t("newPassword")}</Label>
            <Input id={`${id}-new`} type="password" autoComplete="new-password" required disabled={busy}
              value={password} onChange={(e) => setPassword(e.target.value)} />
          </div>
          <div className="space-y-2">
            <Label htmlFor={`${id}-confirm`}>{t("confirmPassword")}</Label>
            <Input id={`${id}-confirm`} type="password" autoComplete="new-password" required disabled={busy}
              value={confirm} onChange={(e) => setConfirm(e.target.value)} />
          </div>
          {error && <p role="alert" className="text-sm text-destructive">{t(`errors.${error}`)}</p>}
          <DialogFooter>
            <Button type="button" variant="outline" disabled={busy} onClick={close}>{t("common:actions.cancel")}</Button>
            <Button type="submit" disabled={busy}>{busy && <Loader2 className="animate-spin" />}{t("changePassword")}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
