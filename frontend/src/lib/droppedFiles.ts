async function collect(entry: FileSystemEntry, files: File[], signal: AbortSignal): Promise<void> {
  signal.throwIfAborted()
  if (entry.name.startsWith('.')) return
  if (entry.isFile) {
    files.push(await new Promise<File>((resolve, reject) =>
      (entry as FileSystemFileEntry).file(resolve, reject)))
  } else if (entry.isDirectory) {
    const reader = (entry as FileSystemDirectoryEntry).createReader()
    // Browsers can return directory entries in batches; keep reading until
    // an empty batch signals the directory is exhausted.
    for (;;) {
      signal.throwIfAborted()
      const entries = await new Promise<FileSystemEntry[]>((resolve, reject) =>
        reader.readEntries(resolve, reject))
      if (!entries.length) break
      for (const child of entries) await collect(child, files, signal)
    }
  }
}

export async function readDroppedFiles(dataTransfer: DataTransfer, signal: AbortSignal) {
  // Capture entries and fallback files synchronously, before the browser
  // puts the drag data store back in protected mode.
  const items = Array.from(dataTransfer.items ?? [])
    .filter((item) => item.kind === 'file')
    .map((item) => ({ entry: item.webkitGetAsEntry?.(), file: item.getAsFile() }))
  if (!items.some(({ entry }) => entry?.isDirectory)) {
    return { files: Array.from(dataTransfer.files), hasFolder: false }
  }
  const files: File[] = []
  for (const { entry, file } of items) {
    if (entry) await collect(entry, files, signal)
    else if (file) files.push(file)
  }
  return { files, hasFolder: true }
}
