import assert from 'node:assert/strict'
import { test } from 'node:test'
import { formatArchiveSize, isValidKbName, validateBackupPassphrase } from '../src/lib/backup.ts'

test('isValidKbName accepts the same charset as the CLI (letters, numbers, _ and -)', () => {
  assert.equal(isValidKbName('my-kb_1'), true)
  assert.equal(isValidKbName('笔记'), true) // Unicode letters allowed, mirrors config.KB_NAME_RE
  assert.equal(isValidKbName('  padded  '), true) // trimmed before checking
  assert.equal(isValidKbName(''), false)
  assert.equal(isValidKbName('   '), false)
  assert.equal(isValidKbName('has space'), false)
  assert.equal(isValidKbName('has.dot'), false)
  assert.equal(isValidKbName('has/slash'), false)
})

test('validateBackupPassphrase requires 8+ characters and a matching confirmation', () => {
  assert.equal(validateBackupPassphrase('short1', 'short1'), 'passphraseTooShort')
  assert.equal(validateBackupPassphrase('longenough', 'different'), 'passphraseMismatch')
  assert.equal(validateBackupPassphrase('longenough', 'longenough'), null)
})

test('validateBackupPassphrase counts Unicode characters, not UTF-16 code units', () => {
  // Each of these emoji is a surrogate pair (2 UTF-16 units) but 1 Unicode
  // character; 4 of them is below the 8-character minimum by code point.
  const four = '😀😀😀😀'
  assert.equal(four.length, 8) // UTF-16 code units
  assert.equal(validateBackupPassphrase(four, four), 'passphraseTooShort')
  const eight = '😀😀😀😀😀😀😀😀'
  assert.equal(validateBackupPassphrase(eight, eight), null)
})

test('validateBackupPassphrase does not trim — leading/trailing spaces count and must match exactly', () => {
  assert.equal(validateBackupPassphrase(' longenough', 'longenough'), 'passphraseMismatch')
})

test('formatArchiveSize scales through byte/kB/MB/GB units', () => {
  assert.equal(formatArchiveSize(0, 'en'), '0 byte')
  assert.equal(formatArchiveSize(1, 'en'), '1 byte')
  assert.equal(formatArchiveSize(512, 'en'), '512 byte')
  assert.equal(formatArchiveSize(1_500, 'en'), '1.5 kB')
  assert.equal(formatArchiveSize(12_345_000, 'en'), '12.3 MB')
  assert.equal(formatArchiveSize(1_500_000_000, 'en'), '1.5 GB')
})

test('formatArchiveSize localizes the decimal separator', () => {
  assert.equal(formatArchiveSize(1_500_000, 'vi'), '1,5 MB')
})
