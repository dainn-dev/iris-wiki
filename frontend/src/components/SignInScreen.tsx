import { useId, useState } from "react"
import { useTranslation } from "react-i18next"
import { Loader2, Server } from "lucide-react"
import { getApiBase, setConnection } from "@/api/client"
import { useAuth } from "@/lib/auth-context"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { ThemeToggle } from "@/lib/theme"
import { LanguageToggle } from "@/lib/language"
import SignIn from "@/components/SignIn"

export default function SignInScreen() {
  const { t } = useTranslation(["auth", "common"])
  const { phase, retry } = useAuth()
  const [base, setBase] = useState(getApiBase)
  const [invalid, setInvalid] = useState(false)
  const id = useId()

  return (
    <main className="ambient-ground flex h-dvh w-full flex-col overflow-y-auto px-4">
      <div className="flex justify-end gap-1 pt-3"><ThemeToggle /><LanguageToggle /></div>
      <div className="mx-auto my-auto w-full max-w-md py-5">
        <div className="rounded-apple-lg border border-[hsl(var(--glass-border))] glass-2 p-6">
          {phase === "signin" ? <SignIn /> : phase === "error" ? (
            <>
              <h1 className="text-xl font-bold">{t("connectionFailed")}</h1>
              <p className="mt-2 text-sm text-muted-foreground">{t("connectionHint")}</p>
              <Button type="button" className="mt-4" onClick={retry}>{t("common:actions.refresh")}</Button>
            </>
          ) : (
            <div role="status" className="flex items-center gap-2 text-sm text-muted-foreground"><Loader2 className="size-4 animate-spin" />{t("common:loading")}</div>
          )}
          {phase !== "loading" && (
            <details className="mt-6 border-t border-[hsl(var(--glass-border))] pt-4">
              <summary className="cursor-pointer text-sm font-medium text-muted-foreground"><Server className="mr-2 inline size-4" />{t("server")}</summary>
              <form className="mt-3 space-y-2" onSubmit={(e) => {
                e.preventDefault()
                const next = base.trim().replace(/\/$/, "")
                try {
                  const url = new URL(next || window.location.origin, window.location.origin)
                  if (!/^https?:$/.test(url.protocol) || url.username || url.password || url.search || url.hash) throw new Error()
                } catch {
                  setInvalid(true)
                  return
                }
                // Never send the current server's bearer to another server.
                if (next !== getApiBase().replace(/\/$/, "")) {
                  setConnection(next, "")
                  window.location.reload()
                } else retry()
              }}>
                <Label htmlFor={id}>{t("common:auth.baseLabel")}</Label>
                <Input id={id} value={base} onChange={(e) => { setBase(e.target.value); setInvalid(false) }} aria-invalid={invalid} />
                {invalid && <p role="alert" className="text-sm text-destructive">{t("invalidBase")}</p>}
                <Button type="submit" size="sm" variant="outline">{t("common:auth.connect")}</Button>
              </form>
            </details>
          )}
        </div>
      </div>
    </main>
  )
}
