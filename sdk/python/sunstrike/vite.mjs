// Run from the frontend project, not from the Python package directory.
import { createRequire } from 'node:module'
import { resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

async function projectVite() {
  const project = createRequire(resolve('package.json'))
  let entry
  try {
    // Older Vite releases expose a CJS compatibility shim to require.resolve.
    const manifest = project.resolve('vite/package.json')
    const root = project(manifest).exports?.['.']
    const esm = root?.import?.default ?? root?.import
    entry = typeof esm === 'string'
      ? new URL(esm, pathToFileURL(manifest))
      : pathToFileURL(project.resolve('vite'))
  } catch (error) {
    if (error.code !== 'ERR_PACKAGE_PATH_NOT_EXPORTED') {
      throw new Error(`Cannot resolve Vite in ${process.cwd()}. Check the frontend directory and install its Vite dependency.`, { cause: error })
    }
    entry = pathToFileURL(project.resolve('vite'))
  }
  return import(entry.href)
}

function apiProxy(proxy = {}, prefix, target) {
  const escaped = prefix.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  const boundary = prefix === '/' ? '^/' : `^${escaped}(?:/|\\?|$)`
  const routes = {}
  let matched = false
  for (const [key, value] of Object.entries(proxy)) {
    // Vite treats literal keys as startsWith(), and keys beginning with ^ as regexes.
    const normalized = key.replaceAll('\\/', '/')
    const pattern = normalized.startsWith(`^${escaped}`) && new RegExp(key)
    // A slash-only prefix covers descendants but not the bare path.
    if (key === prefix || key === `${prefix}/` || normalized === `^${escaped}/` ||
        (pattern && pattern.test(prefix) && pattern.test(`${prefix}/test`))) {
      const options = typeof value === 'string' ? { changeOrigin: true } : value
      routes[boundary] = { ws: true, ...options, target }
      matched = true
    } else {
      routes[key] = value
    }
  }
  // Leave more specific project routes (e.g. /api/search) ahead of our fallback.
  if (!matched) routes[boundary] = { target, changeOrigin: true, ws: true }
  return routes
}

let server
let stopping = false
async function stop() {
  if (stopping) return
  stopping = true
  try {
    await server?.close()
  } catch (error) {
    console.error('Sunstrike: failed to close Vite:', error)
    process.exitCode = 1
  }
}

try {
  const [frontendPort, apiPort, prefix] = process.argv.slice(2)
  const validPort = value => /^\d+$/.test(value) && Number(value) > 0 && Number(value) <= 65535
  if (!validPort(frontendPort) || !validPort(apiPort) || !prefix?.startsWith('/')) {
    throw new Error('Usage: node vite.mjs <frontend-port> <api-port> </api-prefix>')
  }
  const host = '127.0.0.1'
  const port = Number(frontendPort)
  const target = `http://${host}:${apiPort}`
  const { createServer } = await projectVite()
  server = await createServer({
    clearScreen: false,
    server: { host, port, strictPort: true, open: false, https: false, middlewareMode: false },
    plugins: [{
      name: 'sunstrike:api',
      enforce: 'post',
      configResolved(config) {
        config.server.proxy = apiProxy(config.server.proxy, prefix.replace(/\/+$/, '') || '/', target)
      },
    }],
  })
  process.on('SIGINT', stop)
  process.on('SIGTERM', stop)
  await server.listen()
  const address = server.httpServer?.address()
  if (!stopping && (address?.address !== host || address.port !== port)) {
    throw new Error(`Vite did not listen on http://${host}:${port}. Check the project's server configuration.`)
  }
} catch (error) {
  console.error('Sunstrike: could not start Vite:', error)
  process.exitCode = 1
  await stop()
}
