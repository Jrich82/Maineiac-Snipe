import { useState, useEffect, useRef, useCallback } from 'react'
import { api } from './api.js'

// ─── THEME CONSTANTS ──────────────────────────────────────
const C = {
  green: '#00ff9d', red: '#ff3d5a', amber: '#ffaa00',
  blue: '#2d7fff', purple: '#8855ff', cyan: '#00ccff',
  muted: '#3d5566', text: '#b8ccd8',
}

// ─── SHARED STYLES ────────────────────────────────────────
const S = {
  app: {
    display: 'flex', flexDirection: 'column', height: '100vh',
    background: '#060a0f', overflow: 'hidden', position: 'relative',
  },
  header: {
    display: 'flex', alignItems: 'center', justifyContent: 'space-between',
    padding: '10px 20px', borderBottom: '1px solid #1a2a3a',
    background: '#0a1018', flexShrink: 0, zIndex: 10,
  },
  logo: {
    fontFamily: "'Bebas Neue', sans-serif", fontSize: 26, letterSpacing: 2,
    color: '#fff', display: 'flex', alignItems: 'center', gap: 10,
  },
  panel: {
    background: '#0a1018', display: 'flex', flexDirection: 'column',
    overflow: 'hidden', borderRight: '1px solid #1a2a3a',
  },
  panelHeader: {
    display: 'flex', alignItems: 'center', justifyContent: 'space-between',
    padding: '9px 14px', borderBottom: '1px solid #1a2a3a',
    background: '#0f1825', flexShrink: 0,
  },
  panelTitle: {
    fontSize: 9, fontWeight: 700, textTransform: 'uppercase',
    letterSpacing: 2, color: C.muted, display: 'flex', alignItems: 'center', gap: 6,
  },
  btn: (variant = 'default') => ({
    padding: '5px 12px', borderRadius: 3, fontSize: 10, fontWeight: 700,
    textTransform: 'uppercase', letterSpacing: 0.5, border: '1px solid',
    cursor: 'pointer', transition: 'all 0.15s',
    ...(variant === 'green' ? {
      background: 'rgba(0,255,157,0.1)', borderColor: C.green, color: C.green,
    } : variant === 'red' ? {
      background: 'rgba(255,61,90,0.1)', borderColor: C.red, color: C.red,
    } : variant === 'amber' ? {
      background: 'rgba(255,170,0,0.1)', borderColor: C.amber, color: C.amber,
    } : {
      background: 'transparent', borderColor: '#223344', color: C.muted,
    }),
  }),
  tag: (color) => ({
    fontSize: 8, fontWeight: 700, textTransform: 'uppercase', letterSpacing: 0.5,
    padding: '1px 5px', borderRadius: 2,
    background: `${color}22`, color: color,
  }),
}

// ─── HELPER: Score color ──────────────────────────────────
function scoreColor(s) {
  if (s >= 70) return C.green
  if (s >= 50) return C.amber
  return C.red
}

// ─── HELPER: Format time ago ─────────────────────────────
function timeAgo(iso) {
  if (!iso) return ''
  // The bot's timestamps are naive UTC by convention (datetime.utcnow().isoformat(),
  // no trailing Z) and the rest of the backend parses them that way. JavaScript
  // reads a naive ISO string as LOCAL time, so every token looked hours into the
  // future and rendered as "-14595s ago". Mark it as UTC before parsing.
  const hasTz = /(Z|[+-]\d{2}:?\d{2})$/.test(iso)
  const t = new Date(hasTz ? iso : iso + 'Z').getTime()
  if (!Number.isFinite(t)) return ''
  const secs = Math.floor((Date.now() - t) / 1000)
  if (secs < 0) return 'just now'
  if (secs > 86400 * 3) return ''
  if (secs < 60) return `${secs}s ago`
  if (secs < 3600) return `${Math.floor(secs/60)}m ago`
  return `${Math.floor(secs/3600)}h ago`
}

// ─── HELPER: Read the /health snapshot into something renderable ───
// The header used to show "BOT ACTIVE" from status.active, which is the pause
// toggle, not liveness — it stayed green through a 32-hour stall that recorded
// nothing. This reads the real verdict instead.
function healthView(health, connected) {
  if (!connected) return { color: C.muted, label: 'NO API', detail: 'the bot is not running' }
  if (!health)    return { color: C.muted, label: 'NO HEALTH', detail: 'older bot build — restart to get /health' }
  if (health.status === 'stale') {
    const names = (health.stale || []).join(', ') || 'a loop'
    const worst = (health.stale || []).map(n => health.loops?.[n]).filter(Boolean)[0]
    const age = worst?.age_seconds
    return {
      color: C.red,
      label: `STALLED: ${names.toUpperCase()}`,
      detail: age ? `no heartbeat for ${Math.floor(age/60)}m ${Math.floor(age%60)}s — this run is not collecting`
                  : 'this run is not collecting',
    }
  }
  if (health.status === 'starting') return { color: C.amber, label: 'STARTING', detail: 'loops have not completed a first pass' }
  return { color: C.green, label: 'COLLECTING', detail: 'scanner, trader and journal all beating' }
}

// ─── LIVE DOT ─────────────────────────────────────────────
function LiveDot({ color = C.green, size = 7 }) {
  return (
    <div style={{
      width: size, height: size, borderRadius: '50%', background: color,
      boxShadow: `0 0 6px ${color}`, animation: 'pulse 1.5s infinite', flexShrink: 0,
    }} />
  )
}

// ─── STAT CARD ────────────────────────────────────────────
function StatCard({ label, value, sub, color }) {
  return (
    <div style={{ background: '#0a1018', padding: '12px 16px', borderRight: '1px solid #1a2a3a' }}>
      <div style={{ fontSize: 8, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5, marginBottom: 4 }}>
        {label}
      </div>
      <div style={{ fontFamily: "'Bebas Neue', sans-serif", fontSize: 24, color: color || C.text, letterSpacing: 1 }}>
        {value}
      </div>
      {sub && <div style={{ fontSize: 10, color: color || C.muted, marginTop: 2 }}>{sub}</div>}
    </div>
  )
}

// ─── TOKEN ROW ────────────────────────────────────────────
function TokenRow({ token, onSnipe, sniped }) {
  const [hovered, setHovered] = useState(false)
  const sc = token.score || 0

  return (
    <div
      className="fade-in"
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
      style={{
        display: 'grid', gridTemplateColumns: '1fr 70px 70px 55px 60px 80px',
        alignItems: 'center', gap: 8, padding: '8px 14px',
        borderBottom: '1px solid #111d28',
        background: hovered ? '#0f1825' : sniped ? 'rgba(0,255,157,0.03)' : 'transparent',
        transition: 'background 0.1s',
        borderLeft: sniped ? `2px solid ${C.green}` : '2px solid transparent',
      }}
    >
      {/* Name + tags */}
      <div style={{ overflow: 'hidden' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 5, marginBottom: 2 }}>
          <span style={{ color: '#fff', fontWeight: 700, fontSize: 12, whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
            {token.symbol || token.name}
          </span>
          {token.source === 'maineiac-alpha' && <span style={S.tag(C.purple)}>ALPHA</span>}
        </div>
        <div style={{ fontSize: 9, color: C.muted, fontFamily: "'IBM Plex Mono'" }}>
          {token.address ? `${token.address.slice(0,8)}...${token.address.slice(-4)}` : ''}
        </div>
      </div>

      {/* MC */}
      <div style={{ textAlign: 'right' }}>
        <div style={{ fontSize: 11, fontWeight: 700, color: C.amber }}>
          {token.market_cap_sol
            ? `${Number(token.market_cap_sol).toFixed(1)} SOL`
            : token.market_cap ? `$${token.market_cap >= 1000 ? `${(token.market_cap/1000).toFixed(1)}K` : token.market_cap.toFixed(0)}` : '—'}
        </div>
        <div style={{ fontSize: 8, color: C.muted }}>MC</div>
      </div>

      {/* Holders */}
      <div style={{ textAlign: 'right' }}>
        <div style={{ fontSize: 11, fontWeight: 700 }}>{token.holders ?? '—'}</div>
        <div style={{ fontSize: 8, color: C.muted }}>HOLDERS</div>
      </div>

      {/* Score */}
      <div style={{ textAlign: 'right' }}>
        <div style={{ fontSize: 13, fontWeight: 700, color: scoreColor(sc) }}>{sc}</div>
        <div style={{ fontSize: 8, color: C.muted }}>SCORE</div>
      </div>

      {/* Age */}
      <div style={{ fontSize: 9, color: C.muted, textAlign: 'right' }}>
        {timeAgo(token.timestamp)}
      </div>

      {/* Snipe button */}
      <button
        onClick={() => !sniped && onSnipe(token)}
        style={{
          ...S.btn(sniped ? 'default' : 'green'),
          fontSize: 9, padding: '4px 8px',
          opacity: sniped ? 0.5 : 1,
          cursor: sniped ? 'default' : 'pointer',
        }}
      >
        {sniped ? '✓ SNIPED' : '⚡ SNIPE'}
      </button>
    </div>
  )
}

// ─── POSITION CARD ────────────────────────────────────────
function PositionCard({ pos, onClose }) {
  const entry   = pos.entry_price || 0
  const current = pos.current_price || entry
  const pnlPct  = entry > 0 ? ((current - entry) / entry * 100) : 0
  const isPos   = pnlPct >= 0
  const barPct  = Math.min(100, Math.abs(pnlPct))

  return (
    <div style={{
      margin: '8px 14px', padding: 12, border: `1px solid ${isPos ? '#1a3a2a' : '#3a1a1a'}`,
      borderRadius: 4, background: isPos ? 'rgba(0,255,157,0.03)' : 'rgba(255,61,90,0.03)',
      animation: 'slideIn 0.3s ease',
    }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 8 }}>
        <div>
          <div style={{ fontSize: 14, fontWeight: 700, color: '#fff' }}>{pos.symbol}</div>
          <div style={{ fontSize: 9, color: C.muted, marginTop: 2 }}>{pos.amount_sol} SOL entry · score {pos.score}</div>
        </div>
        <div style={{ textAlign: 'right' }}>
          <div style={{ fontSize: 15, fontWeight: 700, color: isPos ? C.green : C.red }}>
            {isPos ? '+' : ''}{pnlPct.toFixed(1)}%
          </div>
          <div style={{ fontSize: 10, color: isPos ? C.green2 : C.red, marginTop: 1 }}>
            {isPos ? '+' : ''}{(pos.amount_sol * pnlPct / 100).toFixed(3)} SOL
          </div>
        </div>
      </div>

      {/* Progress bar */}
      <div style={{ height: 2, background: '#1a2a3a', borderRadius: 2, marginBottom: 10, overflow: 'hidden' }}>
        <div style={{
          height: '100%', width: `${barPct}%`, borderRadius: 2,
          background: isPos ? C.green : C.red,
          boxShadow: isPos ? `0 0 6px ${C.green}` : 'none',
          transition: 'width 0.5s ease',
        }} />
      </div>

      {/* Details row */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3,1fr)', gap: 8, marginBottom: 10 }}>
        {[
          { label: 'Entry', val: `$${entry.toFixed(6)}` },
          { label: 'Current', val: `$${current.toFixed(6)}`, color: isPos ? C.green : C.red },
          { label: 'Tokens', val: pos.tokens_out ? (pos.tokens_out / 1e6).toFixed(2) + 'M' : '—' },
        ].map((d, i) => (
          <div key={i}>
            <div style={{ fontSize: 8, color: C.muted, textTransform: 'uppercase' }}>{d.label}</div>
            <div style={{ fontSize: 11, fontWeight: 700, color: d.color || C.text, marginTop: 2 }}>{d.val}</div>
          </div>
        ))}
      </div>

      {/* Actions */}
      <div style={{ display: 'flex', gap: 6 }}>
        <button style={{ ...S.btn('red'), flex: 1, textAlign: 'center' }} onClick={() => onClose(pos.address)}>
          Close Position
        </button>
      </div>
    </div>
  )
}

// ─── LOG PANEL ────────────────────────────────────────────
function LogPanel({ logs }) {
  const ref = useRef(null)

  useEffect(() => {
    if (ref.current) ref.current.scrollTop = 0
  }, [logs.length])

  const typeColor = { BUY: C.green, SELL: C.red, SNIPE: C.purple, WARN: C.amber, INFO: C.blue }

  return (
    <div ref={ref} style={{ flex: 1, overflow: 'auto', padding: '4px 0' }}>
      {logs.length === 0 && (
        <div style={{ padding: '20px 14px', color: C.muted, fontSize: 11, textAlign: 'center' }}>
          Waiting for activity...
        </div>
      )}
      {logs.map((log, i) => (
        <div key={i} style={{
          display: 'flex', gap: 10, padding: '3px 14px',
          borderBottom: '1px solid rgba(26,42,58,0.5)',
          fontSize: 10,
        }}>
          <span style={{ color: C.muted, flexShrink: 0, fontFamily: "'IBM Plex Mono'" }}>{log.time}</span>
          <span style={{ width: 46, fontWeight: 700, color: typeColor[log.type] || C.text, flexShrink: 0 }}>
            {log.type}
          </span>
          <span style={{ color: C.text }}>{log.msg}</span>
        </div>
      ))}
    </div>
  )
}

// ─── COPY TRADING PANEL ───────────────────────────────────
function CopyPanel({ wallets, onAdd, onRemove }) {
  const [input, setInput] = useState('')

  return (
    <div style={{ flex: 1, overflow: 'auto', padding: 14 }}>
      {/* Add wallet */}
      <div style={{ display: 'flex', gap: 6, marginBottom: 14 }}>
        <input
          value={input}
          onChange={e => setInput(e.target.value)}
          placeholder="Paste wallet address..."
          style={{
            flex: 1, background: '#162030', border: '1px solid #223344', borderRadius: 3,
            padding: '7px 10px', color: C.text, fontSize: 11, outline: 'none',
          }}
        />
        <button
          style={S.btn('green')}
          onClick={() => { if(input.trim()) { onAdd(input.trim()); setInput('') } }}
        >
          Watch
        </button>
      </div>

      {/* Watched wallets */}
      {wallets.length === 0 ? (
        <div style={{ color: C.muted, fontSize: 11, textAlign: 'center', marginTop: 20 }}>
          No wallets being watched yet.<br />
          <span style={{ fontSize: 10 }}>Paste a Solana wallet address above to start copying their trades.</span>
        </div>
      ) : wallets.map((w, i) => (
        <div key={i} style={{
          display: 'flex', alignItems: 'center', justifyContent: 'space-between',
          padding: '10px 12px', border: '1px solid #1a3a5a', borderRadius: 4,
          background: 'rgba(45,127,255,0.04)', marginBottom: 6,
        }}>
          <div>
            <div style={{ fontSize: 11, fontWeight: 700, color: C.blue }}>
              {w.slice(0, 8)}...{w.slice(-6)}
            </div>
            <div style={{ fontSize: 9, color: C.muted, marginTop: 2 }}>● Live copying</div>
          </div>
          <button style={S.btn('red')} onClick={() => onRemove(w)}>Remove</button>
        </div>
      ))}
    </div>
  )
}

// ─── CONNECTION STATUS ────────────────────────────────────
function ConnectionBanner({ connected }) {
  if (connected) return null
  return (
    <div style={{
      background: '#2a0a0a', borderBottom: '1px solid #3a1010',
      padding: '6px 20px', fontSize: 10, color: C.red, textAlign: 'center',
    }}>
      ⚠️ Cannot connect to bot at localhost:8000 — make sure the bot is running:
      <code style={{ marginLeft: 8, color: C.amber }}>python -m uvicorn api.server:app --reload --port 8000</code>
    </div>
  )
}


// ─── LEARNING PANEL ───────────────────────────────────────
function LearningPanel({ learning, onRefresh }) {
  if (!learning) {
    return (
      <div style={{ padding: 40, textAlign: 'center', color: C.muted }}>
        <div style={{ fontSize: 32, marginBottom: 10 }}>🧠</div>
        <div style={{ fontSize: 13 }}>Loading learning stats...</div>
      </div>
    )
  }
  if (learning.ok === false && learning.error) {
    return (
      <div style={{ padding: 40, textAlign: 'center', color: C.red }}>
        Learning error: {learning.error}
      </div>
    )
  }

  const overall = learning.overall || {}
  const perSource = learning.per_source || {}
  const adjs = learning.source_adjustments || {}
  const rec = learning.recommendations || {}
  const eff = learning.effective_thresholds || {}
  const curve = learning.equity_curve || []
  const perWallet = learning.per_wallet || {}
  const walletAdjs = learning.wallet_adjustments || {}
  const cooldowns = learning.source_cooldowns || {}
  const activeCooldowns = Object.entries(cooldowns).filter(([, v]) => v && v.active)
  const riskGov = learning.risk_governor || null
  const maxEq = Math.max(...curve.map(p => Math.abs(p.equity_sol)), 0.001)
  const startEq = curve.length ? (curve[0].equity_sol - (learning.overall?.total_pnl_sol || 0)) : null

  return (
    <div style={{ flex: 1, overflow: 'auto', padding: 20 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 16 }}>
        <div>
          <div style={{ fontSize: 11, color: C.muted, textTransform: 'uppercase', letterSpacing: 2 }}>Learning Loop v2</div>
          <div style={{ fontSize: 13, color: C.text, marginTop: 4 }}>
            {learning.enabled === false ? 'Disabled' : (learning.cold_start ? 'Cold start' : 'Active')}
            {' · '}sample {learning.sample_size ?? 0}/{learning.min_trades ?? '—'}
            {learning.updated_at ? ` · updated ${learning.updated_at.slice(0, 19)}` : ''}
          </div>
        </div>
        <button style={S.btn('green')} onClick={onRefresh}>↻ Refresh</button>
      </div>

      {/* Risk governor */}
      {riskGov && (
        <div style={{
          background: '#0f1825', padding: '12px 14px', borderRadius: 6,
          border: `1px solid ${riskGov.paused_auto || riskGov.stressed ? C.red : '#1a2a3a'}`,
          marginBottom: 16, display: 'flex', flexWrap: 'wrap', gap: 16, alignItems: 'center',
        }}>
          <div style={{ fontSize: 9, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5 }}>
            Risk Governor {riskGov.enabled === false ? '(off)' : ''}
          </div>
          <div style={{ fontSize: 12, color: riskGov.paused_auto ? C.red : C.green, fontWeight: 700 }}>
            {riskGov.paused_auto ? 'PAUSED' : (riskGov.stressed ? 'STRESSED' : 'OK')}
          </div>
          <div style={{ fontSize: 11, color: C.text }}>
            DD {Number(riskGov.drawdown_sol ?? 0).toFixed(3)} SOL
            {' · '}streak {riskGov.loss_streak ?? 0}
            {' · '}size ×{riskGov.size_multiplier ?? 1}
            {' · '}max open {riskGov.max_open_positions ?? '—'}
            {riskGov.cooldown_until ? ` · cool ${String(riskGov.cooldown_until).slice(0, 19)}` : ''}
          </div>
          {riskGov.reason && riskGov.reason !== 'ok' && (
            <div style={{ fontSize: 10, color: C.amber }}>{riskGov.reason}</div>
          )}
        </div>
      )}

      {/* Overall + effective */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4, 1fr)', gap: 12, marginBottom: 16 }}>
        {[
          { label: 'Win Rate', value: `${overall.win_rate ?? 0}%`, color: (overall.win_rate ?? 0) >= 50 ? C.green : C.red },
          { label: 'Expectancy', value: `${(overall.expectancy_sol ?? 0) >= 0 ? '+' : ''}${overall.expectancy_sol ?? 0} SOL`, color: (overall.expectancy_sol ?? 0) >= 0 ? C.green : C.red },
          { label: 'Eff. MIN_SCORE', value: eff.min_score ?? '—', sub: `cfg ${eff.config_min_score ?? '—'} · auto ${eff.auto_apply ? 'ON' : 'OFF'}`, color: C.amber },
          { label: 'Eff. ALPHA_MIN', value: eff.alpha_min_score ?? '—', sub: `cfg ${eff.config_alpha_min_score ?? '—'} · cap ±${eff.auto_apply_cap ?? 5}`, color: C.purple },
        ].map((s, i) => (
          <div key={i} style={{ background: '#0f1825', padding: 14, borderRadius: 6, border: '1px solid #1a2a3a' }}>
            <div style={{ fontSize: 9, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5, marginBottom: 6 }}>{s.label}</div>
            <div style={{ fontSize: 20, fontWeight: 700, color: s.color, fontFamily: "'Bebas Neue', sans-serif" }}>{s.value}</div>
            {s.sub && <div style={{ fontSize: 10, color: C.muted, marginTop: 4 }}>{s.sub}</div>}
          </div>
        ))}
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 12, marginBottom: 16 }}>
        {/* Source stats + soft weights */}
        <div style={{ background: '#0f1825', padding: 14, borderRadius: 6, border: '1px solid #1a2a3a' }}>
          <div style={{ fontSize: 9, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5, marginBottom: 10 }}>Source Stats · Soft Weights</div>
          {Object.keys(perSource).length === 0 ? (
            <div style={{ color: C.muted, fontSize: 11 }}>No closed trades in window yet.</div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {Object.entries(perSource).map(([src, st]) => {
                const adj = adjs[src] ?? 0
                return (
                  <div key={src} style={{ display: 'grid', gridTemplateColumns: '70px 1fr 60px 50px', gap: 8, alignItems: 'center', fontSize: 11 }}>
                    <span style={{ ...S.tag(src === 'alpha' ? C.purple : src === 'pump' ? C.green : C.blue), textAlign: 'center' }}>{src}</span>
                    <span style={{ color: C.text }}>{st.trades}t · WR {st.win_rate}% · exp {st.expectancy_sol >= 0 ? '+' : ''}{st.expectancy_sol}</span>
                    <span style={{ color: adj > 0 ? C.green : adj < 0 ? C.red : C.muted, fontWeight: 700, textAlign: 'right' }}>{adj > 0 ? '+' : ''}{adj}</span>
                    <span style={{ color: C.muted, fontSize: 9 }}>pts</span>
                  </div>
                )
              })}
            </div>
          )}
        </div>

        {/* Recommendations */}
        <div style={{ background: '#0f1825', padding: 14, borderRadius: 6, border: '1px solid #1a2a3a' }}>
          <div style={{ fontSize: 9, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5, marginBottom: 10 }}>Recommendations (never rewrite .env)</div>
          <div style={{ fontSize: 13, color: C.amber, marginBottom: 8 }}>
            MIN_SCORE → <b>{rec.min_score ?? '—'}</b>
            <span style={{ color: C.muted }}> · </span>
            ALPHA_MIN → <b style={{ color: C.purple }}>{rec.alpha_min_score ?? '—'}</b>
          </div>
          <ul style={{ margin: 0, paddingLeft: 16, color: C.text, fontSize: 11, lineHeight: 1.5 }}>
            {(rec.notes || ['No notes yet.']).map((n, i) => (
              <li key={i} style={{ marginBottom: 4 }}>{n}</li>
            ))}
          </ul>
          <div style={{ marginTop: 10, fontSize: 9, color: C.muted }}>{learning.disclaimer || 'Not financial advice.'}</div>
        </div>
      </div>

      {/* Equity curve */}
      <div style={{ background: '#0f1825', padding: 14, borderRadius: 6, border: '1px solid #1a2a3a', marginBottom: 16 }}>
        <div style={{ fontSize: 9, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5, marginBottom: 10 }}>
          Equity Curve (closed trades){startEq != null ? ` · start ~${Number(startEq).toFixed(2)} SOL` : ''}
        </div>
        {curve.length === 0 ? (
          <div style={{ color: C.muted, fontSize: 11 }}>No equity points yet — close some paper trades.</div>
        ) : (
          <div style={{ display: 'flex', alignItems: 'flex-end', gap: 2, height: 140 }}>
            {curve.map((pt, i) => {
              const h = Math.abs(pt.equity_sol) / maxEq * 100
              const up = pt.equity_sol >= 0
              return (
                <div
                  key={i}
                  title={`${pt.t}: ${pt.equity_sol} SOL`}
                  style={{ flex: 1, display: 'flex', flexDirection: 'column', justifyContent: 'flex-end', height: '100%', alignItems: 'center' }}
                >
                  <div style={{
                    width: '100%', maxWidth: 18, height: `${Math.max(h, 3)}%`,
                    background: up ? C.cyan : C.red, borderRadius: 2,
                    boxShadow: up ? `0 0 6px ${C.cyan}44` : 'none',
                  }} />
                </div>
              )
            })}
          </div>
        )}
        {curve.length > 0 && (
          <div style={{ display: 'flex', justifyContent: 'space-between', marginTop: 8, fontSize: 10, color: C.muted }}>
            <span>{curve[0].t?.slice(0, 16)}</span>
            <span style={{ color: curve[curve.length - 1].equity_sol >= 0 ? C.green : C.red, fontWeight: 700 }}>
              {curve[curve.length - 1].equity_sol} SOL
            </span>
            <span>{curve[curve.length - 1].t?.slice(0, 16)}</span>
          </div>
        )}
      </div>

      {/* Hour / DOW slices */}
      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 12 }}>
        <div style={{ background: '#0f1825', padding: 14, borderRadius: 6, border: '1px solid #1a2a3a' }}>
          <div style={{ fontSize: 9, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5, marginBottom: 8 }}>By Hour UTC</div>
          {Object.entries(learning.per_hour || {}).map(([k, st]) => (
            <div key={k} style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, padding: '3px 0', borderBottom: '1px solid #111d28' }}>
              <span style={{ color: C.cyan }}>{k}</span>
              <span style={{ color: C.text }}>{st.trades}t · {st.win_rate}% · {st.expectancy_sol >= 0 ? '+' : ''}{st.expectancy_sol}</span>
            </div>
          ))}
          {Object.keys(learning.per_hour || {}).length === 0 && <div style={{ color: C.muted, fontSize: 11 }}>—</div>}
        </div>
        <div style={{ background: '#0f1825', padding: 14, borderRadius: 6, border: '1px solid #1a2a3a' }}>
          <div style={{ fontSize: 9, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5, marginBottom: 8 }}>By Day of Week</div>
          {Object.entries(learning.per_day_of_week || {}).map(([k, st]) => (
            <div key={k} style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, padding: '3px 0', borderBottom: '1px solid #111d28' }}>
              <span style={{ color: C.amber }}>{k}</span>
              <span style={{ color: C.text }}>{st.trades}t · {st.win_rate}% · {st.expectancy_sol >= 0 ? '+' : ''}{st.expectancy_sol}</span>
            </div>
          ))}
          {Object.keys(learning.per_day_of_week || {}).length === 0 && <div style={{ color: C.muted, fontSize: 11 }}>—</div>}
        </div>
      </div>
      {/* Wallets + cooldowns */}
      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 12, marginTop: 12 }}>
        <div style={{ background: '#0f1825', padding: 14, borderRadius: 6, border: '1px solid #1a2a3a' }}>
          <div style={{ fontSize: 9, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5, marginBottom: 8 }}>Copy Wallets</div>
          {Object.keys(perWallet).length === 0 ? (
            <div style={{ color: C.muted, fontSize: 11 }}>No copy-wallet stats yet.</div>
          ) : (
            Object.entries(perWallet).map(([w, st]) => {
              const adj = walletAdjs[w] ?? 0
              const short = w.length > 12 ? `${w.slice(0, 4)}…${w.slice(-4)}` : w
              return (
                <div key={w} style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, padding: '3px 0', borderBottom: '1px solid #111d28' }}>
                  <span style={{ color: C.blue }} title={w}>{short}</span>
                  <span style={{ color: C.text }}>{st.trades}t · {st.win_rate}% · {st.expectancy_sol >= 0 ? '+' : ''}{st.expectancy_sol}</span>
                  <span style={{ color: adj > 0 ? C.green : adj < 0 ? C.red : C.muted, fontWeight: 700 }}>{adj > 0 ? '+' : ''}{adj}</span>
                </div>
              )
            })
          )}
        </div>
        <div style={{ background: '#0f1825', padding: 14, borderRadius: 6, border: '1px solid #1a2a3a' }}>
          <div style={{ fontSize: 9, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5, marginBottom: 8 }}>Active Source Cooldowns</div>
          {activeCooldowns.length === 0 ? (
            <div style={{ color: C.muted, fontSize: 11 }}>None — all sources eligible for auto-entry.</div>
          ) : (
            activeCooldowns.map(([src, cd]) => (
              <div key={src} style={{ fontSize: 11, padding: '4px 0', borderBottom: '1px solid #111d28' }}>
                <span style={{ ...S.tag(C.red), marginRight: 8 }}>{src}</span>
                <span style={{ color: C.amber }}>{cd.remaining_minutes}m left</span>
                <div style={{ color: C.muted, fontSize: 10, marginTop: 2 }}>{cd.reason || ''}</div>
              </div>
            ))
          )}
        </div>
      </div>

    </div>
  )
}

// ─── MAIN APP ─────────────────────────────────────────────
export default function App() {
  const [tab, setTab]           = useState('scanner')
  const [tokens, setTokens]     = useState([])
  const [positions, setPositions] = useState([])
  const [logs, setLogs]         = useState([])
  const [status, setStatus]     = useState(null)
  const [wallets, setWallets]   = useState([])
  const [sniped, setSniped]     = useState({})
  const [connected, setConnected] = useState(true)
  const [filter, setFilter]     = useState({ minScore: 0 })

  const [analytics, setAnalytics] = useState(null)
  const [health, setHealth]     = useState(null)
  const [journal, setJournal]   = useState(null)
  const [learning, setLearning] = useState(null)

  // ── Poll the API every 3 seconds (auto-refresh) ──────────
  const fetchAll = useCallback(async () => {
    const [s, t, p, l, w, a, learn, h, j] = await Promise.all([
      api.getStatus(), api.getTokens(), api.getPositions(),
      api.getLogs(),   api.getWallets(), api.getAnalytics(),
      api.getLearning(), api.getHealth(), api.getJournalSummary(24),
    ])
    setConnected(s !== null)
    setHealth(h)
    if (j) setJournal(j)
    if (s) setStatus(s)
    if (t) setTokens(t)
    if (p) setPositions(p)
    if (l) setLogs(l)
    if (w) setWallets(w.wallets || [])
    if (a) setAnalytics(a)
    if (learn) setLearning(learn)
  }, [])

  useEffect(() => {
    fetchAll()
    const id = setInterval(fetchAll, 3000)  // 3 second auto-refresh
    return () => clearInterval(id)
  }, [fetchAll])

  // ── Actions ───────────────────────────────────────────────
  const handleSnipe = async (token) => {
    const live = status && status.paper_mode === false
    const msg = live
      ? `LIVE MODE — spend real SOL on ${token.symbol || token.address}?\n\nThis buys immediately with your configured BUY_AMOUNT_SOL.`
      : `Paper snipe ${token.symbol || token.address}?`
    if (!window.confirm(msg)) return
    setSniped(p => ({ ...p, [token.address]: true }))
    const r = await api.manualSnipe(token.address, token.symbol)
    if (!r) setSniped(p => { const n = { ...p }; delete n[token.address]; return n })
    setTimeout(fetchAll, 500)
  }

  const handleClose = async (address) => {
    const pos = positions.find(p => p.address === address)
    const label = pos ? pos.symbol : address.slice(0, 8)
    const live = status && status.paper_mode === false
    if (!window.confirm(`${live ? 'LIVE MODE — sell' : 'Close paper position'} ${label} now at market?`)) return
    await api.closePosition(address)
    setTimeout(fetchAll, 500)
  }

  const handleToggleBot = async () => {
    if (!status) return
    await api.toggleBot(!status.active)
    setTimeout(fetchAll, 300)
  }

  const handleWatchWallet = async (address) => {
    await api.watchWallet(address)
    setTimeout(fetchAll, 300)
  }

  const handleUnwatchWallet = async (address) => {
    await api.unwatchWallet(address)
    setTimeout(fetchAll, 300)
  }

  const handleRefreshLearning = async () => {
    const r = await api.refreshLearning()
    if (r) setLearning(r)
    else setTimeout(fetchAll, 300)
  }

  // ── Derived stats ─────────────────────────────────────────
  const winRate = status
    ? (status.trades_today > 0 ? Math.round(status.wins / status.trades_today * 100) : 0)
    : 0

  const filteredTokens = tokens.filter(t => {
    if (filter.minScore && (t.score || 0) < filter.minScore) return false
    return true
  })

  const isActive = status?.active ?? false
  const hv = healthView(health, connected)
  const journalCount = journal?.decisions
    ? Object.values(journal.decisions).reduce((a, b) => a + b, 0)
    : null
  const isPaper = status?.paper_mode ?? true
  const paperBal = status?.paper_sol_balance
  const paperPnl = status?.paper_pnl_sol

  // ── Scanline effect ───────────────────────────────────────
  const TABS = ['scanner', 'positions', 'analytics', 'learning', 'copy', 'log']
  const TAB_LABELS = { scanner: '⚡ Scanner', positions: `📊 Positions (${positions.length})`, analytics: '📈 Analytics', learning: '🧠 Learning', copy: '👁 Copy Trade', log: '📋 Log' }

  return (
    <div style={S.app}>
      {/* Scanline overlay */}
      <div style={{
        position: 'fixed', top: 0, left: 0, right: 0, height: 2,
        background: 'linear-gradient(transparent, rgba(0,255,157,0.03), transparent)',
        animation: 'scanline 8s linear infinite', pointerEvents: 'none', zIndex: 999,
      }} />

      {/* Connection banner */}
      <ConnectionBanner connected={connected} />

      {/* Header */}
      <header style={S.header}>
        <div style={S.logo}>
          <LiveDot size={8} color={hv.color} />
          MAINEIAC
          <span style={{ color: C.green }}>SNIPE</span>
        </div>

        {/* Stats */}
        <div style={{ display: 'flex', gap: 28 }}>
          {[
            { label: 'P&L TODAY', val: status ? `${status.total_pnl_sol >= 0 ? '+' : ''}${status.total_pnl_sol.toFixed(3)} SOL` : '—', color: status?.total_pnl_sol >= 0 ? C.green : C.red },
            { label: 'TRADES', val: status?.trades_today ?? '—' },
            // 0% with no trades read as "you are losing"; it means "no data yet".
            { label: 'WIN RATE', val: (status && status.trades_today > 0) ? `${winRate}%` : '—',
              color: (status && status.trades_today > 0) ? (winRate >= 50 ? C.green : C.red) : C.muted },
            // Was tokens.length — a deque(maxlen=50) that pins at 50 forever and
            // looked like a quota. This is the journal count, which is the number
            // the paper run is actually judged on.
            { label: 'JOURNAL 24H', val: journalCount == null ? '—' : journalCount },
          ].map((s, i) => (
            <div key={i} style={{ textAlign: 'right' }}>
              <div style={{ fontSize: 8, color: C.muted, textTransform: 'uppercase', letterSpacing: 1 }}>{s.label}</div>
              <div style={{ fontSize: 14, fontWeight: 700, color: s.color || C.text, marginTop: 1 }}>{s.val}</div>
            </div>
          ))}
        </div>

        {/* Controls */}
        <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
          {/* Loop liveness from GET /health. Not status.active — that is the
              pause toggle and it reads green through a total stall. */}
          <span
            title={hv.detail}
            style={{
              ...S.tag(hv.color), fontSize: 10, padding: '4px 10px', letterSpacing: 1,
              display: 'flex', alignItems: 'center', gap: 6,
            }}
          >
            <LiveDot size={6} color={hv.color} />
            {hv.label}
          </span>
          <span style={{
            ...S.tag(isPaper ? C.cyan : C.red),
            fontSize: 10, padding: '4px 10px', letterSpacing: 1,
          }}>
            {isPaper ? 'PAPER' : 'LIVE'}
          </span>
          {isPaper && paperBal != null && (
            <div style={{ textAlign: 'right', marginRight: 4 }}>
              <div style={{ fontSize: 8, color: C.muted, textTransform: 'uppercase', letterSpacing: 1 }}>PAPER BAL</div>
              <div style={{ fontSize: 13, fontWeight: 700, color: C.cyan }}>{Number(paperBal).toFixed(3)} SOL</div>
            </div>
          )}
          {isPaper && paperPnl != null && (
            <div style={{ textAlign: 'right', marginRight: 4 }}>
              <div style={{ fontSize: 8, color: C.muted, textTransform: 'uppercase', letterSpacing: 1 }}>PAPER P&L</div>
              <div style={{ fontSize: 13, fontWeight: 700, color: paperPnl >= 0 ? C.green : C.red }}>
                {paperPnl >= 0 ? '+' : ''}{Number(paperPnl).toFixed(3)}
              </div>
            </div>
          )}
          <button
            style={S.btn(isActive ? 'green' : 'amber')}
            onClick={handleToggleBot}
          >
            {isActive ? '● AUTO-ENTRY ON' : '⏸ AUTO-ENTRY PAUSED'}
          </button>
        </div>
      </header>

      {/* A stall is silent by construction: the loops cannot crash, so nothing
          else on this screen changes when the run stops collecting. */}
      {health?.status === 'stale' && (
        <div style={{
          padding: '8px 20px', background: 'rgba(255,61,90,0.12)',
          borderBottom: `1px solid ${C.red}`, color: C.red,
          fontSize: 11, fontWeight: 700, letterSpacing: 0.5, flexShrink: 0,
          display: 'flex', alignItems: 'center', gap: 10,
        }}>
          <LiveDot size={7} color={C.red} />
          <span>{hv.label} — {hv.detail}.</span>
          <span style={{ color: C.muted, fontWeight: 400, textTransform: 'none' }}>
            Restart the bot. If it recurs, check `maineiac doctor`.
          </span>
        </div>
      )}

      {/* Stat bar */}
      <div style={{
        display: 'grid', gridTemplateColumns: 'repeat(6,1fr)',
        borderBottom: '1px solid #1a2a3a', flexShrink: 0,
      }}>
        <StatCard label="Open Positions" value={positions.length} sub={positions.length > 0 ? `${positions.length} active` : 'none'} color={positions.length > 0 ? C.amber : C.muted} />
        <StatCard label="Wins Today" value={status?.wins ?? 0} color={C.green} />
        <StatCard label="Losses Today" value={status?.losses ?? 0} color={C.red} />
        <StatCard
          label="Watching Wallets"
          value={status?.copy_trading_enabled === true ? wallets.length
               : status?.copy_trading_enabled === false ? 'OFF' : '—'}
          sub={status?.copy_trading_enabled === true ? 'copy trading on (non-functional)'
             : status?.copy_trading_enabled === false ? 'copy trading is non-functional'
             : 'unknown — restart the bot'}
          color={status?.copy_trading_enabled === true ? C.amber : C.muted}
        />
        <StatCard
          label="Alpha"
          value={status?.alpha?.enabled ? (status.alpha.last_candidates ?? 0) : 'OFF'}
          sub={status?.alpha?.enabled ? (status.alpha.last_ok === false ? 'poll err' : 'last candidates') : 'enable in .env'}
          color={status?.alpha?.enabled ? (status.alpha.last_ok === false ? C.red : C.purple) : C.muted}
        />
        <StatCard label="Mode" value={isPaper ? (isActive ? 'PAPER' : 'PAUSED') : (isActive ? 'LIVE' : 'PAUSED')} color={isPaper ? C.cyan : (isActive ? C.red : C.amber)} />
      </div>

      {/* Tabs */}
      <div style={{
        display: 'flex', gap: 0, borderBottom: '1px solid #1a2a3a',
        background: '#0a1018', flexShrink: 0,
      }}>
        {TABS.map(t => (
          <button
            key={t}
            onClick={() => setTab(t)}
            style={{
              padding: '9px 18px', fontSize: 10, fontWeight: 700,
              textTransform: 'uppercase', letterSpacing: 1, border: 'none',
              borderBottom: tab === t ? `2px solid ${C.green}` : '2px solid transparent',
              background: 'transparent', color: tab === t ? C.green : C.muted,
              cursor: 'pointer', transition: 'all 0.15s',
            }}
          >
            {TAB_LABELS[t]}
          </button>
        ))}
      </div>

      {/* Main content */}
      <div style={{ flex: 1, overflow: 'hidden', display: 'flex', minHeight: 0 }}>

        {/* ── SCANNER TAB ──────────────────────────────── */}
        {tab === 'scanner' && (
          <div style={{ display: 'flex', flex: 1, minWidth: 0 }}>
            {/* Token feed */}
            <div style={{ flex: 1, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
              {/* Filter bar */}
              <div style={{
                display: 'flex', gap: 8, alignItems: 'center',
                padding: '8px 14px', borderBottom: '1px solid #1a2a3a',
                background: '#0f1825', flexShrink: 0,
              }}>
                {/* The "LP flag" filter was removed: pump.fun bonding-curve tokens
                    have no LP to lock, the feed never sends lp_locked, and the
                    filter therefore always emptied the list. */}
                {/* Three states, not two. An absent field means an older bot
                    build, and guessing "on" would assert something untrue —
                    the exact habit this pass exists to remove. */}
                <span style={{ fontSize: 9, color: C.muted }}>
                  {status?.auto_snipe === false
                    ? 'Auto-entry off — recording only, nothing is bought'
                    : status?.auto_snipe === true
                      ? `Auto-entry on at MIN_SCORE ${status.min_score} — pump.fun tokens score at most 10, so the scanner will not fire`
                      : 'Entry status unavailable — restart the bot to pick up this build'}
                </span>
                <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginLeft: 'auto' }}>
                  <span style={{ fontSize: 9, color: C.muted }} title="Filters this list only. The bot's own threshold is MIN_SCORE in .env.">HIDE BELOW</span>
                  <input
                    type="range" min={0} max={100} value={filter.minScore}
                    onChange={e => setFilter(p => ({ ...p, minScore: +e.target.value }))}
                    style={{ width: 80, accentColor: C.green }}
                  />
                  <span style={{ fontSize: 10, color: C.amber, fontWeight: 700, width: 24 }}>{filter.minScore}</span>
                </div>
                <div style={{ fontSize: 9, color: C.muted }}>
                  {filteredTokens.length} tokens
                </div>
              </div>

              {/* Column headers */}
              <div style={{
                display: 'grid', gridTemplateColumns: '1fr 70px 70px 55px 60px 80px',
                gap: 8, padding: '5px 14px',
                borderBottom: '1px solid #1a2a3a', background: '#0a1018', flexShrink: 0,
              }}>
                {['TOKEN', 'MARKET CAP', 'HOLDERS', 'SCORE', 'AGE', ''].map((h, i) => (
                  <div key={i} style={{ fontSize: 8, color: C.muted, textTransform: 'uppercase', letterSpacing: 1, textAlign: i > 0 ? 'right' : 'left' }}>{h}</div>
                ))}
              </div>

              {/* Rows */}
              <div style={{ flex: 1, overflow: 'auto' }}>
                {filteredTokens.length === 0 ? (
                  <div style={{ padding: 30, textAlign: 'center', color: C.muted, fontSize: 11 }}>
                    {connected ? 'Waiting for tokens...' : 'Bot is not running. Start it in PowerShell.'}
                  </div>
                ) : filteredTokens.map(t => (
                  <TokenRow
                    key={t.address || t.name}
                    token={t}
                    onSnipe={handleSnipe}
                    sniped={!!sniped[t.address]}
                  />
                ))}
              </div>
            </div>

            {/* Right sidebar - log */}
            <div style={{ width: 320, ...S.panel, borderLeft: '1px solid #1a2a3a', borderRight: 'none' }}>
              <div style={S.panelHeader}>
                <div style={S.panelTitle}>
                  <LiveDot size={5} /> Live Log
                </div>
              </div>
              <LogPanel logs={logs} />
            </div>
          </div>
        )}

        {/* ── POSITIONS TAB ────────────────────────────── */}
        {tab === 'positions' && (
          <div style={{ flex: 1, overflow: 'auto' }}>
            {positions.length === 0 ? (
              <div style={{ padding: 40, textAlign: 'center', color: C.muted }}>
                <div style={{ fontSize: 32, marginBottom: 10 }}>📭</div>
                <div style={{ fontSize: 13 }}>No open positions</div>
                <div style={{ fontSize: 11, marginTop: 6 }}>Snipe a token from the Scanner tab to open a position</div>
              </div>
            ) : positions.map(p => (
              <PositionCard key={p.address} pos={p} onClose={handleClose} />
            ))}
          </div>
        )}

        {/* ── ANALYTICS TAB ──────────────────────────── */}
        {tab === 'analytics' && (
          <div style={{ flex: 1, overflow: 'auto', padding: 20 }}>
            {!analytics ? (
              <div style={{ padding: 40, textAlign: 'center', color: C.muted }}>
                <div style={{ fontSize: 32, marginBottom: 10 }}>📊</div>
                <div style={{ fontSize: 13 }}>Loading analytics...</div>
              </div>
            ) : (
              <>
                {/* Stats grid */}
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4, 1fr)', gap: 12, marginBottom: 20 }}>
                  {[
                    { label: 'Total Trades', value: analytics.total_trades, color: C.text },
                    { label: 'Win Rate', value: `${analytics.win_rate}%`, color: analytics.win_rate >= 50 ? C.green : C.red },
                    { label: 'Total PnL', value: `${analytics.total_pnl_sol >= 0 ? '+' : ''}${analytics.total_pnl_sol} SOL`, color: analytics.total_pnl_sol >= 0 ? C.green : C.red },
                    { label: 'Avg Profit', value: `${analytics.avg_profit_sol >= 0 ? '+' : ''}${analytics.avg_profit_sol} SOL`, color: analytics.avg_profit_sol >= 0 ? C.green : C.red },
                  ].map((s, i) => (
                    <div key={i} style={{ background: '#0f1825', padding: 16, borderRadius: 6, border: '1px solid #1a2a3a' }}>
                      <div style={{ fontSize: 9, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5, marginBottom: 6 }}>{s.label}</div>
                      <div style={{ fontSize: 22, fontWeight: 700, color: s.color, fontFamily: "'Bebas Neue', sans-serif", letterSpacing: 1 }}>{s.value}</div>
                    </div>
                  ))}
                </div>

                {/* Win/Loss bar */}
                <div style={{ display: 'flex', gap: 12, marginBottom: 20 }}>
                  <div style={{ flex: 1, background: '#0f1825', padding: 16, borderRadius: 6, border: '1px solid #1a2a3a' }}>
                    <div style={{ fontSize: 9, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5, marginBottom: 8 }}>Wins vs Losses</div>
                    <div style={{ display: 'flex', gap: 4, height: 24, borderRadius: 3, overflow: 'hidden' }}>
                      {analytics.total_trades > 0 ? (
                        <>
                          <div style={{ width: `${analytics.wins / analytics.total_trades * 100}%`, background: C.green, borderRadius: 2, display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 10, fontWeight: 700 }}>
                            {analytics.wins}W
                          </div>
                          <div style={{ width: `${analytics.losses / analytics.total_trades * 100}%`, background: C.red, borderRadius: 2, display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 10, fontWeight: 700 }}>
                            {analytics.losses}L
                          </div>
                        </>
                      ) : (
                        <div style={{ flex: 1, background: '#1a2a3a', borderRadius: 2, display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 10, color: C.muted }}>No trades yet</div>
                      )}
                    </div>
                  </div>
                </div>

                {/* Best/Worst trade */}
                <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 12, marginBottom: 20 }}>
                  <div style={{ background: '#0f1825', padding: 16, borderRadius: 6, border: '1px solid #1a3a2a' }}>
                    <div style={{ fontSize: 9, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5, marginBottom: 6 }}>🏆 Best Trade</div>
                    {analytics.best_trade ? (
                      <>
                        <div style={{ fontSize: 16, fontWeight: 700, color: C.green }}>{analytics.best_trade.symbol}</div>
                        <div style={{ fontSize: 12, color: C.green, marginTop: 4 }}>+{analytics.best_trade.pnl_pct}% (+{analytics.best_trade.pnl_sol} SOL)</div>
                      </>
                    ) : <div style={{ color: C.muted, fontSize: 11 }}>No trades yet</div>}
                  </div>
                  <div style={{ background: '#0f1825', padding: 16, borderRadius: 6, border: '1px solid #3a1a1a' }}>
                    <div style={{ fontSize: 9, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5, marginBottom: 6 }}>💀 Worst Trade</div>
                    {analytics.worst_trade ? (
                      <>
                        <div style={{ fontSize: 16, fontWeight: 700, color: C.red }}>{analytics.worst_trade.symbol}</div>
                        <div style={{ fontSize: 12, color: C.red, marginTop: 4 }}>{analytics.worst_trade.pnl_pct}% ({analytics.worst_trade.pnl_sol} SOL)</div>
                      </>
                    ) : <div style={{ color: C.muted, fontSize: 11 }}>No trades yet</div>}
                  </div>
                </div>

                {/* PnL over time */}
                {analytics.pnl_over_time && analytics.pnl_over_time.length > 0 && (
                  <div style={{ background: '#0f1825', padding: 16, borderRadius: 6, border: '1px solid #1a2a3a' }}>
                    <div style={{ fontSize: 9, color: C.muted, textTransform: 'uppercase', letterSpacing: 1.5, marginBottom: 12 }}>PnL Over Time (Cumulative)</div>
                    <div style={{ display: 'flex', alignItems: 'flex-end', gap: 2, height: 120 }}>
                      {analytics.pnl_over_time.map((d, i) => {
                        const maxAbs = Math.max(...analytics.pnl_over_time.map(x => Math.abs(x.cumulative_pnl)), 0.001)
                        const height = Math.abs(d.cumulative_pnl) / maxAbs * 100
                        const isPos = d.cumulative_pnl >= 0
                        return (
                          <div key={i} style={{ flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'flex-end', height: '100%' }} title={`${d.date}: ${d.cumulative_pnl} SOL`}>
                            <div style={{
                              width: '100%', maxWidth: 24, height: `${Math.max(height, 4)}%`,
                              background: isPos ? C.green : C.red, borderRadius: 2, opacity: 0.8,
                            }} />
                            <div style={{ fontSize: 7, color: C.muted, marginTop: 4, transform: 'rotate(-45deg)', whiteSpace: 'nowrap' }}>
                              {d.date.slice(5)}
                            </div>
                          </div>
                        )
                      })}
                    </div>
                  </div>
                )}
              </>
            )}
          </div>
        )}


        {/* ── LEARNING TAB ─────────────────────────────── */}
        {tab === 'learning' && (
          <LearningPanel learning={learning} onRefresh={handleRefreshLearning} />
        )}

        {/* ── COPY TRADE TAB ───────────────────────────── */}
        {tab === 'copy' && (
          <div style={{ flex: 1, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
            <div style={{ ...S.panelHeader, borderBottom: '1px solid #1a2a3a' }}>
              <div style={S.panelTitle}>Copy Trading — bookkeeping only</div>
            </div>
            {/* The copier reads accountKeys from a logsNotification that does not
                carry it, so it cannot fire. Saying "mirror their buys" invited
                someone to rely on a feature that does nothing. */}
            <div style={{
              padding: '10px 14px', background: 'rgba(255,170,0,0.08)',
              borderBottom: `1px solid ${C.amber}`, color: C.amber, fontSize: 11, lineHeight: 1.5,
            }}>
              <strong>Non-functional and disabled.</strong>{' '}
              <span style={{ color: C.text, fontWeight: 400 }}>
                The copier parses a field the RPC does not send, so it never fires. Wallets added here
                are stored for reference only — no trade will ever be copied. See README “Status”.
              </span>
            </div>
            <CopyPanel
              wallets={wallets}
              onAdd={handleWatchWallet}
              onRemove={handleUnwatchWallet}
            />
          </div>
        )}

        {/* ── LOG TAB ──────────────────────────────────── */}
        {tab === 'log' && (
          <div style={{ flex: 1, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
            <div style={S.panelHeader}>
              <div style={S.panelTitle}><LiveDot size={5} /> Full Activity Log</div>
              <button style={S.btn()} onClick={() => setLogs([])}>Clear</button>
            </div>
            <LogPanel logs={logs} />
          </div>
        )}
      </div>
    </div>
  )
}
