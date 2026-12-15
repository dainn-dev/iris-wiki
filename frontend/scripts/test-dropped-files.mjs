import assert from 'node:assert/strict'
import { test } from 'node:test'
import { readDroppedFiles } from '../src/lib/droppedFiles.ts'

const signal = () => new AbortController().signal
const fileEntry = (file) => ({
  name: file.name, isFile: true,
  file(resolve) { queueMicrotask(() => resolve(file)) },
})
const directory = (name, ...batches) => ({
  name, isDirectory: true,
  createReader() {
    let index = 0
    return { readEntries(resolve) { queueMicrotask(() => resolve(batches[index++] ?? [])) } }
  },
})
const item = (entry, file = null) => ({ kind: 'file', webkitGetAsEntry: () => entry, getAsFile: () => file })

test('collects nested files across multiple directory batches and preserves loose files', async () => {
  const first = new File(['first'], 'first.md')
  const nested = new File(['nested'], 'nested.txt')
  const loose = new File(['loose'], 'loose.pdf')
  const hidden = directory('.hidden')
  hidden.createReader = () => assert.fail('hidden directories must not be read')
  const root = directory('root', [fileEntry(first), hidden], [directory('subdir', [fileEntry(nested)])])
  const dataTransfer = { items: [item(root), item(null, loose)], files: [] }
  const reading = readDroppedFiles(dataTransfer, signal())
  dataTransfer.items = [] // The browser protects the data store after the drop handler.
  assert.deepEqual(await reading, { files: [first, nested, loose], hasFolder: true })
})

test('preserves plain file drops without directory entry support', async () => {
  const file = new File(['hello'], 'hello.md')
  assert.deepEqual(await readDroppedFiles({ items: [], files: [file] }, signal()), {
    files: [file], hasFolder: false,
  })
})

test('reports unreadable directories instead of returning a partial batch', async () => {
  const error = new Error('unreadable')
  const root = directory('root')
  root.createReader = () => ({ readEntries(_resolve, reject) { reject(error) } })
  await assert.rejects(readDroppedFiles({ items: [item(root)], files: [] }, signal()), error)
})
