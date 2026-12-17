import { apiFetch } from "./client"

const BASE = "/api/v1/config/chatgpt"

/** One pending device-code sign-in, scoped to the admin who started it. */
export interface ChatGPTDevicePrompt {
  id: string
  user_code: string
  verification_url: string
}

export interface ChatGPTStatus {
  /** Whether the server's shared ChatGPT subscription login is saved. */
  configured: boolean
  /** Suggestions from LiteLLM, not a list of account entitlements. */
  models?: string[]
  /** Present only for the admin who started this attempt; others poll `busy`. */
  pending: ChatGPTDevicePrompt | null
  /** True when a DIFFERENT admin has an attempt in flight. */
  busy: boolean
}

export function getChatGPTStatus(): Promise<ChatGPTStatus> {
  return apiFetch<ChatGPTStatus>(`${BASE}/status`, { silentForbidden: true })
}

export function startChatGPTDeviceSignIn(): Promise<ChatGPTStatus> {
  return apiFetch<ChatGPTStatus>(`${BASE}/device`, { method: "POST" })
}

export function pollChatGPTDeviceSignIn(attemptId: string): Promise<ChatGPTStatus> {
  return apiFetch<ChatGPTStatus>(`${BASE}/device/${encodeURIComponent(attemptId)}/poll`, { method: "POST" })
}

export function cancelChatGPTDeviceSignIn(attemptId: string): Promise<ChatGPTStatus> {
  return apiFetch<ChatGPTStatus>(`${BASE}/device/${encodeURIComponent(attemptId)}`, { method: "DELETE" })
}
