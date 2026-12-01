import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { mkdirSync, readFileSync, readdirSync, writeFileSync } from 'node:fs'
import { resolve } from 'node:path'

// ── Third-party notices ─────────────────────────────────────────────────────
// The built GUI (dist/) ships inside the kpipeliner package, so the licences of everything bundled
// into it must ship too. Written at build time from the modules ACTUALLY bundled (main bundle and the
// lazy chunks) -> dist/licenses/THIRD-PARTY-NOTICES.txt. The build FAILS when a bundled package has no
// licence file or a licence outside ALLOWED (commercial use without copyleft) — a new dependency gets
// checked here first.
export const ALLOWED = ['MIT', 'ISC', 'BSD-2-Clause', 'BSD-3-Clause', 'Apache-2.0', '0BSD', '(MPL-2.0 OR Apache-2.0)']

export function thirdPartyNotices({ allowed = ALLOWED } = {}) {
  const ids = new Set()
  return {
    name: 'third-party-notices',
    apply: 'build',
    generateBundle(_, bundle) {
      for (const out of Object.values(bundle)) {
        if (out.type === 'chunk') Object.keys(out.modules).forEach(id => ids.add(id.replace(/\\/g, '/')))
      }
    },
    writeBundle(options) {
      const root = resolve('node_modules')
      const pkgs = new Set()      // npm packages whose code is in the built files
      for (const id of ids) {
        const m = id.match(/node_modules\/((?:@[^/]+\/)?[^/]+)\//g)
        if (m) pkgs.add(m[m.length - 1].slice('node_modules/'.length, -1))
      }
      const dual = []
      const problems = []
      const blocks = []
      for (const name of [...pkgs].sort()) {
        const dir = resolve(root, name)
        let meta = {}
        try { meta = JSON.parse(readFileSync(resolve(dir, 'package.json'), 'utf8')) } catch { problems.push(`${name}: package.json not found`); continue }
        const lic = typeof meta.license === 'string' ? meta.license : meta.license?.type
        if (/ OR /.test(lic || '')) dual.push(`${name}: ${lic}, used under Apache-2.0`)
        if (!allowed.includes(lic)) problems.push(`${name}@${meta.version}: licence "${lic}" is not in the allowed list`)
        const files = readdirSync(dir).filter(f => /^(licen[cs]e|copying)/i.test(f)).sort()
        if (!files.length) problems.push(`${name}@${meta.version}: no licence file`)
        blocks.push(`== ${name} ${meta.version} — ${lic}\n` +
          files.map(f => readFileSync(resolve(dir, f), 'utf8').trim()).join('\n\n') + '\n')
      }
      if (problems.length) {
        throw new Error('Third-party licence check failed (see vite.config.js):\n  ' + problems.join('\n  '))
      }
      const out = resolve(options.dir || 'dist', 'licenses')
      mkdirSync(out, { recursive: true })
      const head = 'Third-party software in the kpipeliner GUI (kpipeline_gui/frontend/dist).\n' +
        'kpipeliner itself is licensed under Apache-2.0 (see LICENSE). Generated at build time from the\n' +
        'modules actually bundled (vite.config.js) — do not edit by hand.\n' +
        (dual.length ? dual.join('\n') + '\n' : '') + '\n' +
        `Contents: ${[...pkgs].sort().join(', ')}\n\n`
      writeFileSync(resolve(out, 'THIRD-PARTY-NOTICES.txt'), head + blocks.join('\n'))
    },
  }
}

export default defineConfig({
  plugins: [react(), thirdPartyNotices()],
  server: {
    proxy: {
      '/api': 'http://127.0.0.1:8601',
      '/ws': { target: 'ws://127.0.0.1:8601', ws: true },
    },
  },
})
