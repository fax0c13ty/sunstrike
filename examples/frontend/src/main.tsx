import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import './style.css'

type Products = { category: string; items: string[]; origin_pid: number }
type Result =
  | { error: string }
  | { products: Products; cache: string; latency: string; status: number }

function Inspector() {
  const [result, setResult] = useState<Result | null>(null)

  async function request() {
    setResult(null)
    const start = performance.now()
    try {
      const response = await fetch('/api/products')
      if (!response.ok) throw new Error(`HTTP ${response.status} ${response.statusText}`)
      const products: Products = await response.json()
      if (
        typeof products?.category !== 'string' ||
        typeof products.origin_pid !== 'number' ||
        !Array.isArray(products.items) ||
        !products.items.every(item => typeof item === 'string')
      ) throw new Error('Unexpected products response.')

      setResult({
        products,
        cache: response.headers.get('X-Sunstrike-Cache') ?? 'Not set',
        latency: (performance.now() - start).toFixed(1),
        status: response.status,
      })
    } catch (error) {
      setResult({ error: error instanceof Error ? error.message : 'Could not load products.' })
    }
  }

  useEffect(() => { void request() }, [])

  return (
    <>
      <header className="bg-white border-b border-stone-200">
        <div className="wrap flex items-center gap-2 py-4 text-2xl tracking-tight">
          <svg width="36" height="36" viewBox="0 0 36 36" aria-hidden="true">
            <path fill="var(--color-primary)" stroke="var(--color-primary)" strokeWidth="2.6"
              d="M2 20a16 16 0 0 1 32 0H22l-6 13 1-11H2zm0 5h11M1 30h10m14-5h9m-12 5h10" />
            <path fill="currentColor" d="M23 5 11 19h7l-2 11 11-15h-7z" />
          </svg>
          <span><strong>Sunstrike</strong> Studio</span>
        </div>
      </header>
      <main className="wrap py-8">
        <h1 className="text-3xl font-bold tracking-tight mb-5">Cache inspector</h1>
        <div className="panel flex flex-wrap items-center gap-3 p-5">
          <span className="badge bg-[#fff1cc] text-[#754500] font-mono font-bold">GET</span>
          <code className="mr-auto">/api/products</code>
          <button className="btn btn-primary h-11 w-full sm:w-auto" disabled={!result} onClick={request}>
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
              strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M21 4v6h-6M3 20v-6h6m12-4a9 9 0 0 0-17-2m-1 6a9 9 0 0 0 17 2" />
            </svg>
            Replay request
          </button>
        </div>
        <section className="panel mt-5" aria-live="polite" aria-label="Response">
          {!result ? (
            <p className="flex items-center gap-3 p-6"><span className="loading loading-spinner loading-sm" />Loading products…</p>
          ) : 'error' in result ? (
            <p role="alert" className="p-6 text-red-800">Request failed: {result.error}</p>
          ) : (
            <>
              <dl className="grid grid-cols-2 sm:grid-cols-3">
                <div className="col-span-2 sm:col-span-1">
                  <dt>X-Sunstrike-Cache</dt>
                  <dd className={result.cache.toUpperCase() === 'HIT' ? 'text-emerald-700' : ''}>{result.cache}</dd>
                </div>
                <div><dt>Latency</dt><dd>{result.latency} <small>ms</small></dd></div>
                <div><dt>Origin PID</dt><dd>{result.products.origin_pid}</dd></div>
              </dl>
              <div className="flex flex-wrap items-center gap-3 bg-[#f7f8f5] border-y border-stone-200 px-5 py-3">
                <h2 className="font-semibold mr-auto">Products ({result.products.items.length})</h2>
                <span className="text-sm">Category: <code>{result.products.category}</code></span>
                <span className="badge bg-emerald-50 text-emerald-800 font-mono">HTTP {result.status}</span>
              </div>
              {result.products.items.length ? (
                <ol className="divide-y divide-stone-200">
                  {result.products.items.map((item, index) => (
                    <li key={index} className="flex gap-5 px-5 py-4 font-mono text-sm">
                      <span aria-hidden="true" className="text-stone-500">{String(index + 1).padStart(2, '0')}</span>
                      {item}
                    </li>
                  ))}
                </ol>
              ) : <p className="p-5">No products returned.</p>}
            </>
          )}
        </section>
      </main>
    </>
  )
}

createRoot(document.getElementById('root')!).render(<Inspector />)
