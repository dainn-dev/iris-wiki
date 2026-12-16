// Mirror Python's Unicode [\w-]+ in config.validate_kb_name (used by create-KB).
export function isValidKbName(name: string): boolean {
  return /^[\p{L}\p{N}_-]+$/u.test(name.trim())
}

export function validateBackupPassphrase(passphrase: string, confirmation: string) {
  // Count Unicode characters rather than UTF-16 code units. Do not trim.
  if ([...passphrase].length < 8) return 'passphraseTooShort'
  if (passphrase !== confirmation) return 'passphraseMismatch'
  return null
}

export function formatArchiveSize(bytes: number, locale: string): string {
  const units = ['byte', 'kilobyte', 'megabyte', 'gigabyte', 'terabyte']
  let value = bytes
  let index = 0
  while (value >= 1000 && index < units.length - 1) {
    value /= 1000
    index += 1
  }
  return new Intl.NumberFormat(locale, {
    style: 'unit', unit: units[index], maximumFractionDigits: 1,
  }).format(value)
}
