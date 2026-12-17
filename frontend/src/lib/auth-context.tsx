import { createContext, useContext } from "react"
import type { AuthMode, MeResponse, Role } from "@/api/auth"
import type { Permission } from "@/lib/auth-helpers"

export type { Permission } from "@/lib/auth-helpers"

export interface AuthState {
  phase: "loading" | "error" | "signin" | "connected"
  mode: AuthMode | null
  user: MeResponse | null
  role: Role | null
  permissions?: readonly string[]
  can: (permission: Permission) => boolean
  sessionExpired: boolean
  signInEmail: string
  tokenPrompt: boolean
  setTokenPrompt: (open: boolean) => void
  retry: () => void
  refreshMe: () => Promise<void>
  completeSignIn: (token: string) => Promise<void>
  signOut: () => Promise<void>
  firstUserCreated: (email: string) => void
}

export const AuthContext = createContext<AuthState | null>(null)

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error("useAuth must be used within AuthProvider")
  return ctx
}
