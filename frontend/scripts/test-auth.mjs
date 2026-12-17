import assert from 'node:assert/strict'
import { test } from 'node:test'
import { canReuseMediaToken, hasPermission, mediaRefreshAt, signInStep, validatePassword } from '../src/lib/auth-helpers.ts'
import { onForbidden, onUnauthorized, parseApiError } from '../src/api/client.ts'

test('can grants only explicit permissions, except for a server that omits the list', () => {
  assert.equal(hasPermission(undefined, 'users.manage'), true)
  assert.equal(hasPermission([], 'kb.read'), false)
  assert.equal(hasPermission(['kb.read', 'doc.remove_own'], 'doc.remove_own'), true)
  assert.equal(hasPermission(['kb.read', 'doc.remove_own'], 'doc.remove_any'), false)
})

test('sign-in follows the server step and handles a password setup race in either direction', () => {
  assert.equal(signInStep('email', { type: 'start', next: 'password' }), 'password')
  assert.equal(signInStep('email', { type: 'start', next: 'set_password' }), 'set_password')
  assert.equal(signInStep('password', { type: 'error', code: 'password_not_set' }), 'set_password')
  assert.equal(signInStep('set_password', { type: 'error', code: 'password_already_set' }), 'password')
  assert.equal(signInStep('password', { type: 'error', code: 'invalid_credentials' }), 'password')
  assert.equal(signInStep('set_password', { type: 'back' }), 'email')
})

test('password policy counts code points and does not trim the password', () => {
  const email = 'reader@example.com'
  const check = (value, confirm = value) => validatePassword(value, email, confirm)
  assert.equal(check('😀'.repeat(9)), 'weak_password')
  assert.equal(check('😀'.repeat(10)), null)
  assert.equal(check('x'.repeat(256)), null)
  assert.equal(check('x'.repeat(257)), 'weak_password')
  assert.equal(validatePassword(email, ` ${email.toUpperCase()} `, email), 'weak_password')
  assert.equal(check(' password123', 'password123'), 'password_mismatch')
})

test('media token expires slightly early and is renewed on rejection', () => {
  const refreshAt = mediaRefreshAt(600, 1_000)
  assert.equal(refreshAt, 571_000)
  assert.equal(mediaRefreshAt(10, 1_000), 10_000)
  const cached = { token: 'media-a', refreshAt }
  assert.equal(canReuseMediaToken(undefined, 1_001), false)
  assert.equal(canReuseMediaToken(cached, refreshAt - 1), true)
  assert.equal(canReuseMediaToken(cached, refreshAt), false)
  assert.equal(canReuseMediaToken(cached, 1_001, 'media-a'), false)
  assert.equal(canReuseMediaToken(cached, 1_001, 'media-older'), true)
})

test('silent forbidden preserves the ApiError and does not suppress a 401', () => {
  let forbidden = 0
  let unauthorized = 0
  onForbidden(() => forbidden++)
  onUnauthorized(() => unauthorized++)
  try {
    const denied = { code: 'forbidden', detail: 'Permission denied.' }
    const error = parseApiError(403, '', denied, { silentForbidden: true })
    assert.equal(error.code, 'forbidden')
    assert.equal(error.status, 403)
    assert.equal(forbidden, 0)
    parseApiError(403, '', denied)
    assert.equal(forbidden, 1)
    parseApiError(401, '', { detail: 'Bearer token required.' }, { silentForbidden: true })
    assert.equal(unauthorized, 1)
    parseApiError(401, '', { code: 'invalid_credentials' })
    parseApiError(401, '', { code: 'unauthenticated' }, { isCurrent: () => false })
    assert.equal(unauthorized, 1)
    assert.equal(parseApiError(429, '', { code: 'rate_limited' }, { retryAfter: '30' }).retryAfter, 30)
    assert.equal(parseApiError(429, '', undefined, { retryAfter: null }).retryAfter, undefined)
  } finally {
    onForbidden()
    onUnauthorized()
  }
})
