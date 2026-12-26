import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { test } from 'node:test'

test('desktop package matches the recorded C031 and C049 plugin manifest', () => {
  const dist = join(import.meta.dirname, '../dist/SemPU-Desktop')
  const expected = JSON.parse(readFileSync(join(import.meta.dirname, '../package-manifest.json')))
  const actual = {}
  for (const entry of readdirSync(dist, {recursive: true, withFileTypes: true})) {
    if (entry.isDirectory()) continue
    const file = join(entry.parentPath, entry.name)
    actual[file.slice(dist.length + 1).replaceAll('\\', '/')] =
      createHash('sha256').update(readFileSync(file)).digest('hex')
  }
  assert.equal(JSON.parse(readFileSync(join(dist, 'package.json'))).version, expected.version)
  assert.deepEqual(actual, expected.files)
})
