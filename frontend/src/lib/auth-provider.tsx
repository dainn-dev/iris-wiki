import { useCallback, useEffect, useRef, useState, type ReactNode } from "react"
import { toast } from "sonner"
import { useTranslation } from "react-i18next"
import { ApiError, clearToken, getToken, onForbidden, onUnauthorized, setToken } from "@/api/client"
import { authLogout, getAuthStatus, getMe, type AuthMode, type MeResponse } from "@/api/auth"
import { clearMediaToken } from "@/lib/media-token"
import { hasPermission } from "@/lib/auth-helpers"
import { AuthContext, type AuthState, type Permission } from "@/lib/auth-context"

/**
 * Single source of truth for sign-in state, following the API contract:
 * `GET /auth/status` decides the regime on every (re)load —
 *   `open`  → straight in; `/auth/me` is loaded best-effort for role/perms.
 *   `token` → today's shared-token Connection flow is UNCHANGED; `tokenPrompt`
 *             drives `App.tsx`'s existing dialog, reopened reactively on a 401
 *             exactly like before.
 *   `users` → no valid session → `signin`; a stored token is verified via
 *             `/auth/me` and, on success, supplies `user`/`role`/`permissions`.
 * A 401 while signed in under `users` mode clears the session and shows the
 * sign-in screen with a one-shot "session expired" note — never the legacy
 * token dialog. A 403 from ANY action never signs the user out: client.ts's
 * `onForbidden` hook (wired below) shows a toast and refreshes `/auth/me` in
 * the background, since the role may have just changed server-side.
 */
export function AuthProvider({ children }: { children: ReactNode }) {
  const { t } = useTranslation("auth")
  const [phase, setPhase] = useState<AuthState["phase"]>("loading")
  const [mode, setMode] = useState<AuthMode | null>(null)
  const [user, setUser] = useState<MeResponse | null>(null)
  const [sessionExpired, setSessionExpired] = useState(false)
  const [signInEmail, setSignInEmail] = useState("")
  const [tokenPrompt, setTokenPrompt] = useState(false)
  const [revision, setRevision] = useState(0)
  // Bumped on retry/sign-in/sign-out so a stale async result (or a 401/403
  // callback) from a superseded attempt can never clobber a newer one.
  const epoch = useRef(0)
  const currentMode = useRef<AuthMode | null>(null)
  const refreshing = useRef(false)

  const clearSession = useCallback((expired: boolean) => {
    epoch.current++
    clearToken()
    clearMediaToken()
    setUser(null)
    setSessionExpired(expired)
    setPhase("signin")
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    const attempt = ++epoch.current
    const isCurrent = () => !controller.signal.aborted && epoch.current === attempt
    async function init() {
      try {
        const status = await getAuthStatus(controller.signal)
        if (!isCurrent()) return
        currentMode.current = status.mode
        setMode(status.mode)
        if (status.mode === "users" && !getToken()) {
          setPhase("signin")
          return
        }
        try {
          const me = await getMe({ signal: controller.signal, silentUnauthorized: true })
          if (!isCurrent()) return
          setUser(me)
          setPhase("connected")
        } catch (e) {
          if (!isCurrent()) return
          if (!(e instanceof ApiError) || e.status !== 401) throw e
          if (status.mode === "users") clearSession(true)
          else {
            // `token` mode with a missing/rejected shared token: keep the
            // legacy workspace behind the reactive Connection dialog.
            setPhase("connected")
            setTokenPrompt(true)
          }
        }
      } catch {
        if (isCurrent()) setPhase("error")
      }
    }
    void init()
    return () => controller.abort()
  }, [clearSession, revision])

  const refreshMe = useCallback(async () => {
    if (refreshing.current) return
    const attempt = epoch.current
    refreshing.current = true
    try {
      const me = await getMe({ silentForbidden: true, silentUnauthorized: true })
      if (epoch.current === attempt) setUser(me)
    } catch {
      // Transient failure: keep the last-known user/permissions rather than
      // dropping them from an otherwise-unrelated background refresh.
    } finally {
      refreshing.current = false
    }
  }, [])

  useEffect(() => {
    onUnauthorized(() => {
      if (currentMode.current === "users") clearSession(true)
      else setTokenPrompt(true)
    })
    onForbidden(() => {
      toast.error(t("forbidden"), { id: "openkb-forbidden" })
      void refreshMe()
    })
    return () => {
      onUnauthorized()
      onForbidden()
    }
  }, [clearSession, refreshMe, t])

  const completeSignIn = useCallback(async (token: string) => {
    const attempt = ++epoch.current
    setToken(token)
    try {
      const me = await getMe()
      if (epoch.current !== attempt) return
      setUser(me)
      setSessionExpired(false)
      setSignInEmail("")
      setPhase("connected")
    } catch (e) {
      if (epoch.current === attempt) clearToken()
      throw e
    }
  }, [])

  const signOut = useCallback(async () => {
    // Fire the server-side revoke with the CURRENT bearer, then clear local
    // state regardless of network outcome — its late response can't affect
    // whatever session comes next (epoch bump inside clearSession).
    const result = authLogout().catch(() => undefined)
    setSignInEmail("")
    clearSession(false)
    await result
  }, [clearSession])

  const retry = useCallback(() => {
    epoch.current++
    currentMode.current = null
    setUser(null)
    setMode(null)
    setPhase("loading")
    setRevision((n) => n + 1)
  }, [])

  const firstUserCreated = useCallback(
    (email: string) => {
      // Creating the FIRST user switches an open/token server to `users`
      // mode immediately and revokes the current browser's session — land
      // the admin on sign-in, prefilled with the email they just created.
      currentMode.current = "users"
      setMode("users")
      setSignInEmail(email)
      setTokenPrompt(false)
      clearSession(false)
    },
    [clearSession],
  )

  const permissions = user?.permissions
  const can = useCallback((permission: Permission) => hasPermission(permissions, permission), [permissions])

  const value: AuthState = {
    phase,
    mode,
    user,
    role: user?.role ?? null,
    permissions,
    can,
    sessionExpired,
    signInEmail,
    tokenPrompt,
    setTokenPrompt,
    retry,
    refreshMe,
    completeSignIn,
    signOut,
    firstUserCreated,
  }
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}
