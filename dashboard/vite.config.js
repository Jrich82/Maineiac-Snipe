import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')

// The bot API requires `Authorization: Bearer <API_TOKEN>` on every POST/DELETE.
// The dev proxy injects it so the browser never holds the token. Read from
// ../.env (API_TOKEN=...) or, if the server generated one, ../data/api_token.
// Restart `npm run dev` after the bot's first start if the token was generated.
function readApiToken() {
  try {
    const env = fs.readFileSync(path.join(REPO_ROOT, '.env'), 'utf8')
    const m = env.match(/^\s*API_TOKEN\s*=\s*(.+?)\s*$/m)
    if (m && m[1]) {
      const v = m[1].replace(/^["']|["']$/g, '').trim()
      if (v) return v
    }
  } catch {}
  try {
    const v = fs.readFileSync(path.join(REPO_ROOT, 'data', 'api_token'), 'utf8').trim()
    if (v) return v
  } catch {}
  console.warn('[vite] No API_TOKEN found in ../.env or ../data/api_token — mutating requests will be rejected (401). Start the bot once, then restart the dashboard.')
  return ''
}

const API_TOKEN = readApiToken()

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    // Proxy API calls to the bot backend so we avoid CORS issues
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
        rewrite: (p) => p.replace(/^\/api/, ''),
        headers: API_TOKEN ? { Authorization: `Bearer ${API_TOKEN}` } : {},
      }
    }
  }
})
