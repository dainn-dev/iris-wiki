import { useEffect, useId, useReducer, useRef, useState, type FormEvent } from "react"
import { useTranslation } from "react-i18next"
import { ArrowLeft, KeyRound, Loader2 } from "lucide-react"
import { authLogin, authSetPassword, authStart } from "@/api/auth"
import { ApiError } from "@/api/client"
import { useAuth } from "@/lib/auth-context"
import { signInStep, validatePassword } from "@/lib/auth-helpers"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"

export default function SignIn() {
  const { t } = useTranslation("auth")
  const { completeSignIn, sessionExpired, signInEmail } = useAuth()
  const [step, dispatch] = useReducer(signInStep, "email")
  const [email, setEmail] = useState(signInEmail)
  const [password, setPassword] = useState("")
  const [confirm, setConfirm] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string>()
  const [wait, setWait] = useState<number>()
  const field = useRef<HTMLInputElement>(null)
  const id = useId()
  const choosing = step === "set_password"
  const emailStep = step === "email"
  useEffect(() => { field.current?.focus() }, [step])

  function clearPassword() {
    setPassword("")
    setConfirm("")
  }

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (busy) return
    setError(undefined)
    setWait(undefined)
    if (choosing) {
      const invalid = validatePassword(password, email, confirm)
      if (invalid) { setError(invalid); return }
    }
    setBusy(true)
    try {
      const address = email.trim()
      if (emailStep) {
        const { next } = await authStart(address)
        setEmail(address)
        dispatch({ type: "start", next })
      } else {
        const result = await (choosing ? authSetPassword : authLogin)(address, password)
        await completeSignIn(result.token)
      }
    } catch (e) {
      const code = e instanceof ApiError ? e.code : undefined
      if (signInStep(step, { type: "error", code }) !== step) {
        clearPassword()
        dispatch({ type: "error", code })
      } else {
        if (e instanceof ApiError && e.status === 429) setWait(e.retryAfter)
        setError(e instanceof ApiError && e.status === 429 ? "rate_limited" : code)
        if (!code && !(e instanceof ApiError && e.status === 429)) setError("error")
      }
    } finally {
      setBusy(false)
    }
  }

  const errorKey = error === "rate_limited" && wait !== undefined ? "wait" : error &&
    (["invalid_credentials", "invalid_email", "weak_password", "password_mismatch", "rate_limited", "forbidden"].includes(error) ? error : "error")

  return (
    <>
      <KeyRound className="mb-3 size-6 text-accent-brand" aria-hidden="true" />
      <h1 className="text-xl font-bold">{t(choosing ? "choosePassword" : "signIn")}</h1>
      <p className="mt-1 text-sm text-muted-foreground">{t(emailStep ? "emailPrompt" : choosing ? "choosePrompt" : "passwordPrompt")}</p>
      {sessionExpired && <p role="status" className="mt-3 rounded border p-2 text-sm">{t("sessionExpired")}</p>}
      <form className="mt-5 space-y-4" onSubmit={(e) => void submit(e)} aria-busy={busy}>
        <div className="space-y-2">
          <Label htmlFor={`${id}-email`}>{t("email")}</Label>
          <Input id={`${id}-email`} name="username" type="email" autoComplete="username" autoCapitalize="none"
            value={email} readOnly={!emailStep} disabled={busy} required maxLength={254}
            ref={emailStep ? field : undefined} onChange={(e) => setEmail(e.target.value)} />
        </div>
        {!emailStep && (
          <div className="space-y-2">
            <Label htmlFor={`${id}-password`}>{t(choosing ? "newPassword" : "password")}</Label>
            <Input key={step} ref={field} id={`${id}-password`} name="password" type="password" required
              autoComplete={choosing ? "new-password" : "current-password"} disabled={busy} value={password}
              aria-describedby={choosing ? `${id}-policy` : undefined} onChange={(e) => setPassword(e.target.value)} />
            {choosing && <p id={`${id}-policy`} className="text-xs text-muted-foreground">{t("weak_password")}</p>}
          </div>
        )}
        {choosing && (
          <div className="space-y-2">
            <Label htmlFor={`${id}-confirm`}>{t("confirmPassword")}</Label>
            <Input id={`${id}-confirm`} type="password" autoComplete="new-password" required disabled={busy}
              value={confirm} onChange={(e) => setConfirm(e.target.value)} />
          </div>
        )}
        {errorKey && <p role="alert" className="text-sm text-destructive">{t(errorKey === "forbidden" ? "forbidden" : `errors.${errorKey}`, { count: wait })}</p>}
        <Button type="submit" disabled={busy} className="w-full">
          {busy && <Loader2 className="animate-spin" aria-hidden="true" />}
          {t(emailStep ? "continue" : choosing ? "setAndSignIn" : "signIn")}
        </Button>
        {!emailStep && <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => {
          clearPassword()
          setError(undefined)
          dispatch({ type: "back" })
        }}><ArrowLeft />{t("changeEmail")}</Button>}
      </form>
    </>
  )
}
