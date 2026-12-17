import { apiFetch } from "./client"
import type { Permission } from "@/lib/auth-helpers"

export type AuthMode = "open" | "token" | "users"
export type Role = "viewer" | "editor" | "admin"

export interface AuthStatus {
  mode: AuthMode
  login_required: boolean
}

export function getAuthStatus(signal?: AbortSignal): Promise<AuthStatus> {
  return apiFetch<AuthStatus>("/api/v1/auth/status", { signal, cache: "no-store", publicAuth: true })
}

export interface StartResponse {
  next: "set_password" | "password"
}

export function authStart(email: string): Promise<StartResponse> {
  return apiFetch<StartResponse>("/api/v1/auth/start", { body: { email }, publicAuth: true })
}

export interface LoginResult {
  token: string
  expires_at: string
  user: { email: string; role: Role }
}

export function authLogin(email: string, password: string): Promise<LoginResult> {
  return apiFetch<LoginResult>("/api/v1/auth/login", { body: { email, password }, publicAuth: true })
}

export function authSetPassword(email: string, password: string): Promise<LoginResult> {
  return apiFetch<LoginResult>("/api/v1/auth/set-password", { body: { email, password }, publicAuth: true })
}

export function authLogout(): Promise<{ ok: true }> {
  return apiFetch<{ ok: true }>("/api/v1/auth/logout", { method: "POST" })
}

export interface MeResponse {
  id: string
  email: string | null
  role: Role
  kind: "user" | "token" | "local"
  mode: AuthMode
  /** Absent on an older server (or `open` mode) — caller treats everything
   *  as allowed when this is undefined (see `hasPermission`). */
  permissions?: Permission[]
}

export function getMe(
  { silentForbidden = false, silentUnauthorized = false, signal }: {
    silentForbidden?: boolean
    silentUnauthorized?: boolean
    signal?: AbortSignal
  } = {},
): Promise<MeResponse> {
  return apiFetch<MeResponse>("/api/v1/auth/me", { cache: "no-store", silentForbidden, silentUnauthorized, signal })
}

export function changePassword(currentPassword: string, newPassword: string): Promise<{ ok: true }> {
  return apiFetch<{ ok: true }>("/api/v1/auth/change-password", {
    body: { current_password: currentPassword, new_password: newPassword },
  })
}

export interface MediaTokenResponse {
  token: string
  expires_in: number
}

export function getMediaToken(): Promise<MediaTokenResponse> {
  return apiFetch<MediaTokenResponse>("/api/v1/auth/media-token", { method: "POST" })
}

export type UserStatus = "pending" | "active" | "disabled"

export interface AdminUser {
  email: string
  role: Role
  status: UserStatus
  created_at: string | null
  created_by: string
  password_set_at: string | null
  source: "file" | "env"
}

export function listUsers(signal?: AbortSignal): Promise<{ users: AdminUser[] }> {
  return apiFetch<{ users: AdminUser[] }>("/api/v1/admin/users", { cache: "no-store", signal })
}

export function createUser(email: string, role: Role): Promise<AdminUser> {
  return apiFetch<AdminUser>("/api/v1/admin/users", { body: { email, role } })
}

/** PATCH /admin/users/{email}: at least one of `role`/`disabled` must be set;
 *  neither may be sent as `null` — omit the key you are not changing. */
export function editUser(email: string, patch: { role?: Role; disabled?: boolean }): Promise<AdminUser> {
  return apiFetch<AdminUser>(`/api/v1/admin/users/${encodeURIComponent(email)}`, { method: "PATCH", body: patch })
}

export function resetUserPassword(email: string): Promise<AdminUser> {
  return apiFetch<AdminUser>(`/api/v1/admin/users/${encodeURIComponent(email)}/reset-password`, { method: "POST" })
}

export function removeUser(email: string): Promise<{ deleted: true }> {
  return apiFetch<{ deleted: true }>(`/api/v1/admin/users/${encodeURIComponent(email)}`, { method: "DELETE" })
}
