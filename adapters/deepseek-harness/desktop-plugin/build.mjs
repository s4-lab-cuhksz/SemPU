// Build the exact Desktop package from the shared, read-only c-ms snapshot.
import { readFileSync, readdirSync, mkdirSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { adaptWidth } from './native-width.mjs'

const core = join(import.meta.dirname, '../runtime/c-ms/m3-plugin')
const src = join(import.meta.dirname, 'src')
const out = join(import.meta.dirname, 'dist/SemPU-Desktop')
const pkg = JSON.parse(readFileSync(join(src, 'package.json'), 'utf8'))
const packageFiles = new Map()

// Match the Windows checkout used in the v0.2.9 runs before applying the
// desktop overlay. Two mixed-ending upstream files were checked out verbatim.
function windowsLines(text) {
  return text.replace(/\r?\n/g, '\r\n')
}

function dependencies(source) {
  return Array.from(source.matchAll(/(?:from\s*|import\s*\()\s*['"]\.\/([^'"]+)['"]/g), m => m[1])
}

function addCore(name) {
  if (!/^[\w-]+\.m?js$/.test(name)) throw Error('Invalid core module: ' + name)
  if (packageFiles.has('core/' + name)) return
  const original = readFileSync(join(core, name), 'utf8')
  const text = original.includes('\r\n') ? original : windowsLines(original)
  packageFiles.set('core/' + name, adaptWidth(name, text))
  for (const dep of dependencies(original)) addCore(dep)
}

for (const name of ['package.json', ...pkg.files]) {
  if (name === 'core') continue
  if (!/^[\w.-]+\.\w+$/.test(name)) throw Error('Invalid package entry: ' + name)
  const text = readFileSync(join(src, name), 'utf8')
  packageFiles.set(name, ['wire.js', 'speculation.js'].includes(name) ? windowsLines(text) : text)
  if (name.endsWith('.js')) {
    for (const dep of dependencies(text)) {
      if (dep.startsWith('core/')) addCore(dep.slice(5))
    }
  }
}
mkdirSync(join(out, 'core'), {recursive: true})
for (const entry of readdirSync(out, {recursive: true})) {
  if (entry !== 'core' && !packageFiles.has(entry.replaceAll('\\', '/'))) {
    throw Error('Unexpected file in dist/SemPU-Desktop: ' + entry)
  }
}
for (const [name, text] of packageFiles) writeFileSync(join(out, name), text)
console.log('Built', pkg.name, pkg.version, 'in', out, '(' + packageFiles.size + ' files)')
