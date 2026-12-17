import { getMediaToken } from "@/api/auth"
import { requestErrorScope } from "@/api/client"
import { canReuseMediaToken, mediaRefreshAt, type CachedMediaToken } from "@/lib/auth-helpers"

/**
 * In-memory cache for the ~10-minute `/auth/media-token` (valid only as
 * `?token=` on a GET — `users` mode's only consumer today is `wikiImageUrl`).
 * Module-level, shared by every `<WikiImage>` on a page, so a page with many
 * images fetches one token instead of one per `<img>`. Never persisted: a
 * reload re-fetches, like the rest of the session. `isCurrent` (from
 * `requestErrorScope`) ties the cache to the base/token pair it was fetched
 * under, so a sign-out/sign-in or server switch can't leak a stale token.
 */
interface MediaCache {
  isCurrent: () => boolean
  token?: CachedMediaToken
  inflight?: Promise<string>
}
let cache: MediaCache | undefined
export function clearMediaToken(): void { cache = undefined }

/** Resolve to a usable media token, reusing the cache unless it has gone
 *  stale or `rejected` names the token a caller just got a 401 for.
 *  Concurrent callers share one in-flight request. */
export function mediaToken(rejected?: string): Promise<string> {
  if (!cache?.isCurrent()) cache = { isCurrent: requestErrorScope() }
  const session = cache
  if (canReuseMediaToken(session.token, Date.now(), rejected)) return Promise.resolve(session.token.token)
  if (!session.inflight) {
    const requestedAt = Date.now()
    session.inflight = getMediaToken()
      .then(({ token, expires_in }) => {
        if (cache !== session || !session.isCurrent()) throw new DOMException("stale session", "AbortError")
        session.token = { token, refreshAt: mediaRefreshAt(expires_in, requestedAt) }
        return token
      })
      .finally(() => {
        session.inflight = undefined
      })
  }
  return session.inflight
}

