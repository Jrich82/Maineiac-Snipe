// api.js — All calls to the bot backend (localhost:8000)
// Uses /api prefix which Vite proxies to http://localhost:8000

const BASE = '/api'

async function get(path) {
  try {
    const res = await fetch(BASE + path)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return await res.json()
  } catch (e) {
    console.warn(`API GET ${path} failed:`, e.message)
    return null
  }
}

async function post(path, body = {}) {
  try {
    const res = await fetch(BASE + path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    })
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return await res.json()
  } catch (e) {
    console.warn(`API POST ${path} failed:`, e.message)
    return null
  }
}

async function del(path) {
  try {
    const res = await fetch(BASE + path, { method: 'DELETE' })
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return await res.json()
  } catch (e) {
    console.warn(`API DELETE ${path} failed:`, e.message)
    return null
  }
}

// /health answers 503 when a loop has stalled. That is a real answer, not a
// failure: get() would swallow it and return null, so the dashboard would show
// "unknown" at exactly the moment the bot is broken. Read the body either way.
async function getHealth() {
  try {
    const res = await fetch(BASE + '/health')
    return await res.json()
  } catch (e) {
    console.warn('API GET /health failed:', e.message)
    return null
  }
}

export const api = {
  // ── Core data (polled every 3s) ─────────────────────────
  getStatus:       () => get('/status'),
  getHealth,
  getJournalSummary: (hours = 24) => get(`/journal/summary?hours=${hours}`),
  getTokens:       () => get('/tokens'),
  getPositions:    () => get('/positions'),
  getLogs:         () => get('/logs'),
  getWallets:      () => get('/wallets'),

  // ── Analytics ───────────────────────────────────────────
  getAnalytics:    () => get('/analytics'),
  getTrades:       (limit = 50) => get(`/trades?limit=${limit}`),
  getLearning:     () => get('/learning'),
  getRisk:         () => get('/risk'),
  refreshLearning: () => post('/learning/refresh'),

  // ── Actions ─────────────────────────────────────────────
  toggleBot:       (active) => post('/bot/toggle', { active }),
  manualSnipe:     (address, symbol, amount_sol) => post('/snipe', { address, symbol, amount_sol }),
  closePosition:   (address) => post(`/positions/${address}/close`),
  watchWallet:     (address) => post('/wallets/watch', { address }),
  unwatchWallet:   (address) => del(`/wallets/${address}`),
}
