export type Permission =
  | "kb.read" | "chat" | "doc.add" | "doc.remove_own" | "doc.remove_any"
  | "doc.recompile_all" | "page.edit" | "page.delete" | "generate" | "lint"
  | "lint.fix" | "kb.create" | "kb.delete" | "kb.config" | "settings"
  | "connectors" | "watch" | "backup" | "users.manage"

export function hasPermission(permissions: readonly string[] | undefined, permission: Permission): boolean {
  return permissions === undefined || permissions.includes(permission)
}

export type SignInStep = "email" | "password" | "set_password"
export type SignInEvent =
  | { type: "back" }
  | { type: "start"; next: Exclude<SignInStep, "email"> }
  | { type: "error"; code?: string }

export function signInStep(step: SignInStep, event: SignInEvent): SignInStep {
  if (event.type === "back") return "email"
  if (event.type === "start") return event.next
  if (step === "password" && event.code === "password_not_set") return "set_password"
  if (step === "set_password" && event.code === "password_already_set") return "password"
  return step
}

export function validatePassword(password: string, email: string, confirm: string): "weak_password" | "password_mismatch" | null {
  // Python measures code points, not the UTF-16 code units counted by JS length.
  const length = Array.from(password).length
  if (length < 10 || length > 256 || password === email.trim().toLowerCase()) return "weak_password"
  return password === confirm ? null : "password_mismatch"
}

export interface CachedMediaToken {
  token: string
  refreshAt: number
}

export function mediaRefreshAt(expiresIn: number, requestedAt: number): number {
  const ttl = expiresIn * 1000
  return requestedAt + ttl - Math.min(30_000, ttl / 10)
}

export function canReuseMediaToken(cached: CachedMediaToken | undefined, now: number, rejected?: string): cached is CachedMediaToken {
  return !!cached && cached.refreshAt > now && cached.token !== rejected
}
