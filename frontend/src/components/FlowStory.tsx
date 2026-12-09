// Animated story of how a Verdict trust decision is reached across three agents
// and deterministic SQL/contract/evidence checks. Numbers shown are illustrative.

import { useEffect, useState } from 'react'
import { LevelBadge } from './LevelBadge'

const QUESTION = 'How many orders were delivered late in 2018?'

const STEPS = [
  { title: 'Question', body: 'Asked against a governed enterprise data source.' },
  { title: 'Analyst + Challenger', body: 'Independent agents plan SQL and check alternate readings.' },
  { title: 'Policy & Contracts', body: 'AST read-only rules, RBAC permissions, and approved metrics.' },
  { title: 'Safe Execution', body: 'Query runs read-only with strict timeouts and row caps.' },
  { title: 'Evidence Verifier', body: 'Grouds final numbers directly in returned result cells.' },
  { title: 'ALLOW / REVIEW / BLOCK', body: 'Issues decision with an immutable SHA-256 trust receipt.' },
]

const PHASES: { step: number; ms: number; caption: string; status: string }[] = [
  { step: 0, ms: 3000, caption: 'An executive asks for a number. Can the AI analytics response be trusted?', status: '' },
  { step: 0, ms: 1800, caption: 'Verdict intercepts the request.', status: 'On it.' },
  { step: 1, ms: 2800, caption: 'Analyst plans the query while an independent Challenger checks ambiguity without seeing Analyst SQL.', status: 'Analyst + Challenger...' },
  { step: 2, ms: 2600, caption: 'Deterministic policy checks validate AST safety, tenant permissions, and approved metric contracts.', status: 'Enforcing contracts...' },
  { step: 3, ms: 2600, caption: 'The verified SQL runs safely read-only against the connected warehouse or local DB.', status: 'Running safely...' },
  { step: 4, ms: 3200, caption: 'The Evidence Verifier and invariant suite confirm every number is backed by actual rows.', status: 'Verifying evidence...' },
  { step: 5, ms: 4200, caption: 'Verdict emits ALLOW and records a full cryptographic trust receipt.', status: 'Done.' },
]

const CHECKS = [
  'SQL Policy: read-only AST, bounded rows',
  'Permissions: authorized tables and columns for org role',
  'Semantic contract: approved late-order definition matched',
  'Execution: completed safely with non-empty rows',
  'Independent Challenger: reading aligned with Analyst',
  'Evidence Verifier: all cited figures grounded in rows',
]

function prefersReducedMotion() {
  return (
    typeof window !== 'undefined' &&
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches
  )
}

export function FlowStory() {
  const [phase, setPhase] = useState(() => (prefersReducedMotion() ? PHASES.length - 1 : 0))
  const [playing, setPlaying] = useState(() => !prefersReducedMotion())

  // advance through the phases
  useEffect(() => {
    if (!playing) return
    const t = setTimeout(() => setPhase((p) => (p + 1) % PHASES.length), PHASES[phase].ms)
    return () => clearTimeout(t)
  }, [phase, playing])

  const cur = PHASES[phase]
  const done = phase === PHASES.length - 1

  return (
    <div>
      {/* step tracker */}
      <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
        {STEPS.map((s, i) => {
          const active = cur.step === i
          const past = cur.step > i
          return (
            <button
              key={s.title}
              onClick={() => {
                setPhase(PHASES.findIndex((p) => p.step === i))
                setPlaying(false)
              }}
              className={`relative min-w-0 overflow-hidden rounded-2xl border p-4 text-left transition-all duration-500 ${
                active
                  ? 'border-brand bg-brand/15 shadow-[0_0_40px_-8px_rgba(21,88,201,.8)]'
                  : past
                    ? 'border-accent/40 bg-surface'
                    : 'border-line bg-surface opacity-60'
              }`}
            >
              <div className="mb-2.5 flex items-center justify-between">
                <span
                  className={`grid h-7 w-7 place-items-center rounded-lg text-xs font-black transition-colors duration-500 ${
                    past ? 'bg-accent text-on-accent' : 'bg-brand text-on-brand'
                  }`}
                >
                  {past ? (
                    <svg viewBox="0 0 16 16" className="h-3.5 w-3.5"><path d="M3 8.5l3.2 3.2L13 4.8" fill="none" stroke="currentColor" strokeWidth={2.6} strokeLinecap="round" strokeLinejoin="round" /></svg>
                  ) : (
                    i + 1
                  )}
                </span>
              </div>
              <div className="mb-1 font-bold">{s.title}</div>
              <div className="text-xs leading-snug text-muted">{s.body}</div>
              {active && playing && (
                <span key={phase} className="anim-fill absolute bottom-0 left-0 h-[3px] bg-accent" style={{ animationDuration: `${cur.ms}ms` }} />
              )}
            </button>
          )
        })}
      </div>

      {/* stage */}
      <div className="relative mt-4 overflow-hidden rounded-3xl border border-brand/40 bg-[linear-gradient(180deg,rgba(21,88,201,.12),rgba(18,19,22,.9))] p-6">
        <div className="pointer-events-none absolute inset-0 bg-[linear-gradient(rgba(91,141,239,.07)_1px,transparent_1px),linear-gradient(90deg,rgba(91,141,239,.07)_1px,transparent_1px)] bg-[size:2rem_2rem]" />

        <div className="relative grid min-h-[22rem] grid-cols-[9rem_1fr_9rem] items-center gap-6">
          {/* analyst */}
          <div className="flex flex-col items-center gap-2 self-end">
            <div key={`a-${done}`} className={`anim-pop max-w-[9rem] rounded-2xl rounded-bl-sm border px-3 py-2 text-xs ${done ? 'border-lv-green/50 bg-lv-green-tint text-ink' : 'border-line bg-surface text-ink'}`}>
              {done ? '6,535, Trusted. I can use this.' : phase === 0 ? 'I need this for the 3 pm meeting.' : 'Can I trust the answer?'}
            </div>
            <AnalystBust happy={done} />
            <span className="text-[0.65rem] font-bold tracking-[0.16em] text-muted">ANALYST</span>
          </div>

          {/* work area */}
          <div className="flex min-w-0 flex-col items-center justify-center">
            <Work phase={phase} />
          </div>

          {/* Verdict */}
          <div
            className={`flex flex-col items-center gap-2 self-end transition-all duration-700 ${
              phase === 0 ? 'translate-x-24 opacity-0' : 'translate-x-0 opacity-100'
            }`}
          >
            <div key={`s-${phase}`} className="anim-pop max-w-[9rem] rounded-2xl rounded-br-sm border border-brand/60 bg-brand/20 px-3 py-2 text-xs text-ink">
              {cur.status || '...'}
            </div>
            <VerdictBust happy={done} />
            <span className="text-[0.65rem] font-bold tracking-[0.16em] text-muted">VERDICT</span>
          </div>
        </div>

        {/* caption and controls */}
        <div className="relative mt-5 flex flex-wrap items-center justify-between gap-3 border-t border-line pt-4">
          <p key={`c-${phase}`} className="anim-pop text-sm text-ink">{cur.caption}</p>
          <div className="flex items-center gap-2">
            <span className="text-[0.7rem] text-muted">Example, not a real result</span>
            <button onClick={() => setPlaying((p) => !p)} className="rounded-full border border-line px-3 py-1 text-xs text-ink hover:border-brand">
              {playing ? 'Pause' : 'Play'}
            </button>
            <button
              onClick={() => {
                setPhase(0)
                setPlaying(true)
              }}
              className="rounded-full border border-line px-3 py-1 text-xs text-ink hover:border-brand"
            >
              Replay
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}

// Types the question out while `animate` is on. The parent remounts it (a new key)
// each time the first phase starts, so it begins again from the first letter.
function TypedQuestion({ animate }: { animate: boolean }) {
  const [typed, setTyped] = useState(animate ? 0 : QUESTION.length)
  useEffect(() => {
    if (!animate) return
    const t = setInterval(() => setTyped((n) => (n >= QUESTION.length ? n : n + 1)), 38)
    return () => clearInterval(t)
  }, [animate])
  return (
    <>
      {QUESTION.slice(0, typed)}
      {typed < QUESTION.length && <span className="ml-0.5 inline-block h-5 w-2 translate-y-1 animate-pulse bg-accent" />}
    </>
  )
}

function Work({ phase }: { phase: number }) {
  if (phase <= 1) {
    return (
      <div className="w-full max-w-[34rem] rounded-2xl border border-line bg-surface p-5">
        <div className="mb-2 text-[0.7rem] font-extrabold uppercase tracking-[0.14em] text-muted">Question</div>
        <div className="font-mono text-lg">
          <TypedQuestion key={phase === 0 ? 'typing' : 'shown'} animate={phase === 0} />
        </div>
      </div>
    )
  }

  if (phase <= 3) {
    const policy = phase === 3
    return (
      <div className="grid w-full max-w-[44rem] gap-3 sm:grid-cols-2">
        <div className="anim-pop rounded-xl border border-brand/40 bg-bg/80 p-4">
          <div className="mb-1 flex items-center justify-between text-[0.65rem] font-bold uppercase tracking-wider text-brand-text">
            <span>Agent 1 · Analyst</span>
            <span className="rounded bg-brand/15 px-1.5 py-0.5">SQL PLAN</span>
          </div>
          <p className="text-xs text-ink">Counts orders with delivered timestamp after estimated timestamp in 2018.</p>
          <div className="mt-2 font-mono text-[0.7rem] text-muted">orders · approved contract late_orders</div>
        </div>
        <div className="anim-pop rounded-xl border border-line bg-bg/80 p-4" style={{ animationDelay: '160ms' }}>
          <div className="mb-1 flex items-center justify-between text-[0.65rem] font-bold uppercase tracking-wider text-accent">
            <span>Agent 2 · Independent Challenger</span>
            <span className="rounded bg-lv-green-tint px-1.5 py-0.5 text-lv-green">ISOLATED</span>
          </div>
          <p className="text-xs text-ink">Evaluates alternate readings (carrier handoff vs customer delivery) without Analyst SQL.</p>
          <div className="mt-2 font-mono text-[0.7rem] text-muted">same_question: true · aligned</div>
        </div>
        {policy && (
          <div className="anim-pop col-span-full flex flex-wrap items-center justify-center gap-2 rounded-xl border border-line bg-surface-2 px-4 py-2.5 text-xs text-muted">
            <span className="font-semibold text-ink">Deterministic Policy Gate:</span> AST read-only OK · RBAC tables allowed · Semantic contract filters matched
          </div>
        )}
      </div>
    )
  }

  if (phase === 4) {
    return (
      <div className="w-full max-w-[40rem] space-y-3">
        <div className="anim-pop rounded-2xl border border-lv-green/50 bg-lv-green-tint/60 p-5">
          <div className="mb-2 flex items-center justify-between text-xs font-bold text-muted">
            <span>Read-only Warehouse Execution</span>
            <span className="rounded bg-lv-green-tint px-2 py-0.5 text-lv-green">EXECUTED · 42 ms</span>
          </div>
          <div className="font-mono text-3xl font-bold text-ink">6,535</div>
          <p className="mt-1 text-xs text-muted">Returned 1 aggregated row inside transaction timeout.</p>
        </div>
      </div>
    )
  }

  if (phase === 5) {
    return (
      <ul className="w-full max-w-[34rem] space-y-2">
        {CHECKS.map((c, i) => (
          <li key={c} className="anim-pop flex items-center gap-3 rounded-xl border border-line bg-surface px-4 py-2.5 text-sm" style={{ animationDelay: `${i * 380}ms` }}>
            <span className="rounded bg-lv-green-tint px-2 py-0.5 text-[0.65rem] font-black tracking-wider text-lv-green">PASS</span>
            {c}
          </li>
        ))}
      </ul>
    )
  }

  return (
    <div className="flex flex-col items-center gap-5">
      <div className="anim-stamp">
        <LevelBadge level="trusted" big />
      </div>
      <div className="anim-pop rounded-2xl border border-line bg-surface px-8 py-5 text-center" style={{ animationDelay: '350ms' }}>
        <div className="mb-1 text-xs text-muted">{QUESTION}</div>
        <div className="font-mono text-4xl font-bold">6,535</div>
        <div className="mt-2 text-xs text-muted">3 independent agents aligned · deterministic policy &amp; contract checks passed · Receipt rcpt_01...</div>
      </div>
    </div>
  )
}

function AnalystBust({ happy }: { happy: boolean }) {
  return (
    <svg viewBox="0 0 120 120" className="h-28 w-28">
      <path d="M14 120 Q14 82 60 80 Q106 82 106 120 Z" fill="#232a3a" stroke="#3a4458" strokeWidth={1.5} />
      <path d="M50 81 L60 100 L70 81 Z" fill="#e8ecf2" />
      <path d="M53 82 L60 112 L67 82" fill="none" stroke="var(--color-accent)" strokeWidth={1.6} />
      <rect x={52} y={62} width={16} height={22} rx={5} fill="#d9a27e" />
      <circle cx={34} cy={46} r={5} fill="#d9a27e" />
      <circle cx={60} cy={44} r={27} fill="#d9a27e" stroke="#a8714f" strokeWidth={1} />
      <path d="M32 42 Q31 13 61 14 Q91 15 87 46 Q81 29 61 29 Q41 30 32 42 Z" fill="#1e1a1a" />
      <circle cx={51} cy={45} r={7} fill="none" stroke="#1e1a1a" strokeWidth={1.8} />
      <circle cx={71} cy={45} r={7} fill="none" stroke="#1e1a1a" strokeWidth={1.8} />
      <line x1={58} y1={45} x2={64} y2={45} stroke="#1e1a1a" strokeWidth={1.8} />
      <circle cx={51} cy={46} r={2} fill="#1e1a1a" />
      <circle cx={71} cy={46} r={2} fill="#1e1a1a" />
      <path d={happy ? 'M50 58 Q60 66 70 58' : 'M52 60 Q60 57 68 60'} fill="none" stroke="#1e1a1a" strokeWidth={2} strokeLinecap="round" />
    </svg>
  )
}

function VerdictBust({ happy }: { happy: boolean }) {
  return (
    <svg viewBox="0 0 120 120" className="h-28 w-28 overflow-visible">
      <rect className="r-body" x={22} y={86} width={76} height={40} rx={20} />
      <rect className="r-panel" x={48} y={94} width={24} height={18} rx={6} />
      <path className="r-check" style={{ strokeWidth: 3 }} d="M53 103 L58 108 L67 98" />
      <rect className="r-joint" x={52} y={74} width={16} height={14} rx={4} />
      <line x1={42} y1={14} x2={38} y2={2} stroke="var(--color-robot-line)" strokeWidth={2.5} strokeLinecap="round" />
      <line x1={78} y1={14} x2={82} y2={2} stroke="var(--color-robot-line)" strokeWidth={2.5} strokeLinecap="round" />
      <circle className="r-ball on" cx={38} cy={2} r={4} />
      <circle className="r-ball on" cx={82} cy={2} r={4} />
      <circle className="r-joint" cx={18} cy={44} r={9} />
      <circle className="r-joint" cx={102} cy={44} r={9} />
      <rect className="r-body" x={18} y={10} width={84} height={68} rx={32} />
      <rect className="r-visor" x={28} y={26} width={64} height={38} rx={19} />
      {happy ? (
        <>
          <path className="r-line" strokeWidth={3.5} d="M38 48 Q45 39 52 48" />
          <path className="r-line" strokeWidth={3.5} d="M68 48 Q75 39 82 48" />
        </>
      ) : (
        <g className="anim-blink">
          <circle className="r-eye" cx={46} cy={45} r={7} />
          <circle className="r-eye" cx={74} cy={45} r={7} />
        </g>
      )}
    </svg>
  )
}
