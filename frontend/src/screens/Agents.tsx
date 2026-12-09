// Agent Configuration: shows effective org roster (active Intelligence Profile vs server defaults),
// registered models (GET /api/models), server defaults (admin PUT /api/settings),
// admin Three-Agent Pipeline Inspector (POST /api/agents/run), and External Verification Console (POST /v1/verify).

import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { Link } from 'react-router-dom'
import { DatabasePicker } from '../components/DatabasePicker'
import { ResultTable, SqlBlock } from '../components/ResultTable'
import { ApprovalBadge, DecisionBadge } from '../components/StatusBadge'
import { TrustCheckList } from '../components/TrustCheckList'
import { normalizeTrustChecks } from '../lib/trustChecks'
import { api, notifyChanged } from '../lib/api'
import { describeError } from '../lib/errors'
import { isPlatformAdmin, PERMS } from '../lib/rbac'
import { useDatabase } from '../lib/useDatabase'
import { useSession } from '../lib/useSession'
import type {
  AgentRunResult,
  ModelInfo,
  Settings,
  TenantProfile,
  VerifyResponse,
} from '../lib/types'

const inputCls =
  'mt-1 w-full rounded-lg border border-line bg-bg px-3 py-2 text-sm text-ink placeholder:text-muted/50 focus:border-brand focus:outline-none'

export default function Agents() {
  const { me, can } = useSession()
  const { current: db, databases } = useDatabase()
  const isAdmin = isPlatformAdmin(me)
  const canVerify = can(PERMS.VERIFY)

  const [models, setModels] = useState<ModelInfo[] | null>(null)
  const [settings, setSettings] = useState<Settings | null>(null)
  const [activeProfile, setActiveProfile] = useState<TenantProfile | null>(null)
  const [promptVersions, setPromptVersions] = useState<Record<string, string>>({})
  const [loadError, setLoadError] = useState<string | null>(null)
  const [settingsMsg, setSettingsMsg] = useState<{ ok: boolean; text: string } | null>(null)

  const load = useCallback(() => {
    Promise.all([
      api.models(),
      api.settings(),
      api.profiles().catch(() => ({ profiles: [], prompt_versions: {} })),
    ])
      .then(([mods, setts, profs]) => {
        setModels(mods)
        setSettings(setts)
        setActiveProfile(profs.profiles.find((p) => p.status === 'active') ?? null)
        setPromptVersions(profs.prompt_versions)
        setLoadError(null)
      })
      .catch((e) => setLoadError(describeError(e, 'Could not load agent configuration').text))
  }, [])

  useEffect(() => {
    load()
  }, [load])

  async function updateSettings(patch: Partial<Settings>) {
    setSettingsMsg(null)
    try {
      const next = await api.saveSettings(patch)
      setSettings(next)
      notifyChanged()
      setSettingsMsg({ ok: true, text: 'Server defaults updated.' })
    } catch (e) {
      setSettingsMsg({ ok: false, text: describeError(e, 'Could not save settings').text })
    }
  }

  return (
    <div className="mx-auto max-w-[78rem] space-y-8">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold">Agent Configuration</h1>
          <p className="mt-1 text-sm text-muted">
            Inspect active three-agent rosters, model availability, server defaults, and run direct agent or external verification checks.
          </p>
        </div>
        <Link to="/profiles" className="rounded-lg bg-brand px-4 py-2 text-sm font-semibold text-on-brand">
          Manage intelligence profiles
        </Link>
      </div>

      {loadError && <p className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm text-lv-red">{loadError}</p>}

      {/* Active Roster & Prompt Versions */}
      <section className="rounded-2xl border border-line bg-surface p-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-lg font-semibold">Effective agent roster</h2>
            <p className="mt-0.5 text-xs text-muted">
              {activeProfile
                ? `Governed by active Tenant Profile v${activeProfile.version} (${activeProfile.config.independence} independence).`
                : 'No active organization profile; Ask and Verify use deployment or server default settings.'}
            </p>
          </div>
          <Link to="/profiles" className="text-xs text-brand-text hover:underline">
            {activeProfile ? 'Inspect active profile' : 'Create profile'} &rarr;
          </Link>
        </div>

        <div className="mt-4 grid gap-3 sm:grid-cols-3">
          {(['analyst', 'challenger', 'verifier'] as const).map((role) => {
            const configuredId = activeProfile?.config.agents[role] || settings?.model || '—'
            const modelInfo = models?.find((m) => m.id === configuredId)
            return (
              <div key={role} className="rounded-xl border border-line bg-surface-2 p-4">
                <div className="text-[0.7rem] font-bold uppercase tracking-wider text-muted">{role}</div>
                <div className="mt-1 font-mono text-sm font-semibold text-ink">{modelInfo?.label ?? configuredId}</div>
                <div className="mt-1 flex flex-wrap gap-1.5 text-[0.7rem] text-muted">
                  <span className="font-mono">{configuredId}</span>
                  {modelInfo && (
                    <>
                      <span>· {modelInfo.provider}</span>
                      <span>· {modelInfo.private ? 'private' : 'cloud'}</span>
                    </>
                  )}
                </div>
              </div>
            )
          })}
        </div>

        {Object.keys(promptVersions).length > 0 && (
          <div className="mt-4 flex flex-wrap items-center gap-2 text-xs text-muted">
            <span>Server prompt versions:</span>
            {Object.entries(promptVersions).map(([k, v]) => (
              <span key={k} className="rounded-md border border-line bg-surface-2 px-2 py-0.5 font-mono text-ink">
                {k}={v}
              </span>
            ))}
          </div>
        )}
      </section>

      {/* Registered Server Models */}
      <section className="rounded-2xl border border-line bg-surface p-6">
        <h2 className="text-lg font-semibold">Registered models</h2>
        <p className="mt-0.5 text-xs text-muted">Models configured on this server (GET /api/models). Arena-only base models cannot be used for Ask or profiles.</p>
        {!models ? (
          <p className="mt-4 text-sm text-muted">Loading models...</p>
        ) : models.length === 0 ? (
          <p className="mt-4 text-sm text-muted">No models configured.</p>
        ) : (
          <div className="mt-4 overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-line text-left text-xs text-muted">
                  <th className="py-2 pr-4 font-medium">Model</th>
                  <th className="py-2 pr-4 font-medium">ID</th>
                  <th className="py-2 pr-4 font-medium">Role / Kind</th>
                  <th className="py-2 pr-4 font-medium">Provider</th>
                  <th className="py-2 pr-4 font-medium">Data boundary</th>
                  <th className="py-2 font-medium">Reachable</th>
                </tr>
              </thead>
              <tbody>
                {models.map((m) => (
                  <tr key={m.id} className="border-b border-line/60 last:border-b-0">
                    <td className="py-2.5 pr-4 font-medium text-ink">{m.label}</td>
                    <td className="py-2.5 pr-4 font-mono text-xs text-muted">{m.id}</td>
                    <td className="py-2.5 pr-4 text-xs text-muted">{m.kind === 'base' ? 'base (Arena only)' : m.kind}</td>
                    <td className="py-2.5 pr-4 font-mono text-xs text-muted">{m.provider}</td>
                    <td className="py-2.5 pr-4 text-xs">
                      <span className={m.private ? 'text-lv-green' : 'text-lv-yellow'}>{m.private ? 'Private' : 'Cloud'}</span>
                    </td>
                    <td className="py-2.5 text-xs">
                      <span className={`inline-flex items-center gap-1.5 ${m.reachable ? 'text-lv-green' : 'text-lv-red'}`}>
                        <span className={`h-1.5 w-1.5 rounded-full ${m.reachable ? 'bg-lv-green' : 'bg-lv-red'}`} />
                        {m.reachable ? 'Online' : 'Unreachable'}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* Server Fallback Settings (Admin only editable) */}
      {isAdmin && settings && models && (
        <section className="rounded-2xl border border-line bg-surface p-6">
          <h2 className="text-lg font-semibold">Server fallback defaults (admin)</h2>
          <p className="mt-0.5 text-xs text-muted">Used when an organization has no active intelligence profile.</p>
          <div className="mt-4 grid gap-4 md:grid-cols-2 lg:grid-cols-4">
            <label className="block text-sm">
              <span className="text-muted">Default database</span>
              <select
                value={settings.database_id}
                onChange={(e) => void updateSettings({ database_id: e.target.value })}
                className={inputCls}
              >
                {(databases ?? [])
                  .filter((d) => d.source === 'preloaded')
                  .map((d) => (
                    <option key={d.id} value={d.id} disabled={!d.available}>
                      {d.name}
                    </option>
                  ))}
              </select>
            </label>
            <label className="block text-sm">
              <span className="text-muted">Primary model</span>
              <select value={settings.model} onChange={(e) => void updateSettings({ model: e.target.value })} className={inputCls}>
                {models
                  .filter((m) => m.kind !== 'base')
                  .map((m) => (
                    <option key={m.id} value={m.id}>
                      {m.label}
                    </option>
                  ))}
              </select>
            </label>
            <label className="flex items-center gap-2 pt-6 text-sm">
              <input
                type="checkbox"
                checked={Boolean(settings.second_model)}
                onChange={(e) => void updateSettings({ second_model: e.target.checked })}
                className="h-4 w-4 accent-[var(--color-accent)]"
              />
              <span>Enable private second challenger</span>
            </label>
            <label className="block text-sm">
              <span className="text-muted">Second model</span>
              <select
                value={settings.second_model_id ?? ''}
                disabled={!settings.second_model}
                onChange={(e) => void updateSettings({ second_model_id: e.target.value || null })}
                className={`${inputCls} disabled:opacity-50`}
              >
                <option value="">None</option>
                {models
                  .filter((m) => m.kind !== 'base')
                  .map((m) => (
                    <option key={m.id} value={m.id}>
                      {m.label} ({m.private ? 'private' : 'cloud'})
                    </option>
                  ))}
              </select>
            </label>
          </div>
          {settingsMsg && <p className={`mt-3 text-xs ${settingsMsg.ok ? 'text-lv-green' : 'text-lv-red'}`}>{settingsMsg.text}</p>}
        </section>
      )}

      {/* Admin Three-Agent Pipeline Inspector */}
      {isAdmin && <AgentRunInspector models={models ?? []} defaultDb={db?.id ?? settings?.database_id ?? ''} />}

      {/* External Verification Console */}
      {canVerify && <VerifyConsole defaultDb={db?.id ?? settings?.database_id ?? ''} />}
    </div>
  )
}

function AgentRunInspector({ models, defaultDb }: { models: ModelInfo[]; defaultDb: string }) {
  const { current } = useDatabase()
  const [question, setQuestion] = useState('')
  const [modelId, setModelId] = useState('')
  const [running, setRunning] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [result, setResult] = useState<AgentRunResult | null>(null)

  async function onSubmit(e: FormEvent) {
    e.preventDefault()
    if (!question.trim() || running) return
    setRunning(true)
    setErr(null)
    try {
      const res = await api.runAgents({
        question: question.trim(),
        database_id: current?.id || defaultDb || undefined,
        model: modelId || undefined,
      })
      setResult(res)
      notifyChanged()
    } catch (error) {
      setErr(describeError(error, 'Agent pipeline run failed').text)
    } finally {
      setRunning(false)
    }
  }

  return (
    <section className="rounded-2xl border border-brand/40 bg-surface p-6">
      <div className="mb-4">
        <div className="text-[0.7rem] font-bold uppercase tracking-wider text-brand-text">Provider inspection tool</div>
        <h2 className="text-lg font-semibold">Three-Agent Pipeline Inspector (POST /api/agents/run)</h2>
        <p className="mt-0.5 text-xs text-muted">
          Run the Analyst, Challenger, deterministic Trust Engine, and Evidence Verifier without charging credits or creating an Ask history entry. Stores an immutable receipt.
        </p>
      </div>

      <form onSubmit={(e) => void onSubmit(e)} className="space-y-3">
        <DatabasePicker allowUpload={false} disabled={running} />
        <div className="flex flex-wrap gap-3">
          <input
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            placeholder="Ask a diagnostic question..."
            className="min-w-[16rem] flex-1 rounded-lg border border-line bg-bg px-3 py-2 text-sm text-ink focus:border-brand focus:outline-none"
          />
          <select
            value={modelId}
            onChange={(e) => setModelId(e.target.value)}
            className="rounded-lg border border-line bg-bg px-3 py-2 text-sm text-ink focus:border-brand focus:outline-none"
          >
            <option value="">Default / active profile</option>
            {models
              .filter((m) => m.kind !== 'base')
              .map((m) => (
                <option key={m.id} value={m.id}>
                  {m.label}
                </option>
              ))}
          </select>
          <button
            type="submit"
            disabled={running || !question.trim()}
            className="rounded-lg bg-accent px-5 py-2 text-sm font-bold text-on-accent disabled:opacity-50"
          >
            {running ? 'Running pipeline...' : 'Run 3-agent check'}
          </button>
        </div>
      </form>

      {err && <p className="mt-4 rounded-xl border border-lv-red/50 bg-lv-red-tint p-3 text-sm text-lv-red">{err}</p>}

      {result && (
        <div className="mt-6 space-y-5 border-t border-line pt-5">
          <div className="flex flex-wrap items-center gap-3">
            <DecisionBadge decision={result.decision} big />
            <ApprovalBadge status={result.approval_status} />
            <Link to={`/trust?receipt=${encodeURIComponent(result.receipt_id)}`} className="font-mono text-xs text-brand-text hover:underline">
              Receipt {result.receipt_id}
            </Link>
          </div>

          {result.dropped_contracts.length > 0 && (
            <div className="rounded-xl border border-lv-yellow/40 bg-lv-yellow-tint/40 p-3 text-xs text-lv-yellow">
              Dropped contracts: {result.dropped_contracts.join('; ')}
            </div>
          )}

          <div className="grid gap-4 md:grid-cols-3">
            <div className="rounded-xl border border-line bg-surface-2 p-4 text-xs">
              <div className="mb-1.5 font-bold uppercase tracking-wider text-muted">1. Analyst Plan</div>
              <p className="text-sm text-ink">{result.plan?.interpretation ?? 'No plan produced'}</p>
              {result.plan?.sql && result.decision !== 'BLOCK' && (
                <div className="mt-2">
                  <SqlBlock sql={result.plan.sql} />
                </div>
              )}
            </div>
            <div className="rounded-xl border border-line bg-surface-2 p-4 text-xs">
              <div className="mb-1.5 font-bold uppercase tracking-wider text-muted">2. Challenger View &amp; Review</div>
              <p className="text-sm text-ink">{result.challenger_view?.interpretation ?? 'No reading'}</p>
              {result.challenger_review && (
                <p className="mt-2 text-muted">
                  Same question: <b className="text-ink">{result.challenger_review.same_question ? 'Yes' : 'No'}</b> ·{' '}
                  {result.challenger_review.summary}
                </p>
              )}
              {(result.challenger_review?.findings.length ?? 0) > 0 && (
                <ul className="mt-2 space-y-1 text-lv-yellow">
                  {result.challenger_review!.findings.map((f, i) => (
                    <li key={i}>
                      [{f.severity}] {f.kind}: {f.detail}
                    </li>
                  ))}
                </ul>
              )}
            </div>
            <div className="rounded-xl border border-line bg-surface-2 p-4 text-xs">
              <div className="mb-1.5 font-bold uppercase tracking-wider text-muted">3. Evidence Verifier</div>
              {result.verifier ? (
                <>
                  <p className={`text-sm font-semibold ${result.verifier.supported ? 'text-lv-green' : 'text-lv-red'}`}>
                    {result.verifier.supported ? 'Supported' : 'Unsupported'}
                  </p>
                  <p className="mt-1 text-ink">{result.verifier.answer_summary}</p>
                  {result.verifier.issues.map((iss, i) => (
                    <p key={i} className="mt-1 text-lv-yellow">
                      {iss.kind}: {iss.detail}
                    </p>
                  ))}
                </>
              ) : (
                <p className="text-muted">Verifier did not run.</p>
              )}
            </div>
          </div>

          {result.execution && result.decision !== 'BLOCK' && (
            <div>
              <h3 className="mb-2 text-xs font-bold uppercase tracking-wider text-muted">Execution result</h3>
              <ResultTable columns={result.execution.columns} rows={result.execution.rows} max={10} />
            </div>
          )}

          <div>
            <h3 className="mb-2 text-xs font-bold uppercase tracking-wider text-muted">Agent calls</h3>
            <div className="grid gap-2 sm:grid-cols-2">
              {result.calls.map((c, idx) => (
                <div key={`${c.agent}-${idx}`} className="rounded-lg border border-line bg-surface-2 px-3 py-2 text-xs">
                  <div className="flex items-center justify-between">
                    <span className="font-mono font-semibold text-ink">{c.agent}</span>
                    <span className={c.ok ? 'text-lv-green' : 'text-lv-red'}>{c.ok ? 'OK' : 'FAILED'}</span>
                  </div>
                  <div className="mt-0.5 text-muted">
                    {c.provider} · {c.prompt_version || 'n/a'} · {c.attempts} attempt(s)
                    {c.transient_retries > 0 ? ` (${c.transient_retries} retries)` : ''}
                  </div>
                  {c.error && <div className="mt-1 text-lv-red">{c.error}</div>}
                </div>
              ))}
            </div>
          </div>

          <div>
            <h3 className="mb-2 text-xs font-bold uppercase tracking-wider text-muted">Trust checks</h3>
            <TrustCheckList checks={normalizeTrustChecks(result.checks)} compact />
          </div>
        </div>
      )}
    </section>
  )
}

function VerifyConsole({ defaultDb }: { defaultDb: string }) {
  const { current } = useDatabase()
  const [question, setQuestion] = useState('')
  const [sql, setSql] = useState('')
  const [metricIds, setMetricIds] = useState('')
  const [mode, setMode] = useState<'full' | 'deterministic'>('deterministic')
  const [running, setRunning] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [res, setRes] = useState<VerifyResponse | null>(null)

  async function submit(e: FormEvent) {
    e.preventDefault()
    const targetDb = current?.id || defaultDb
    if (!targetDb || !question.trim() || !sql.trim() || running) return
    setRunning(true)
    setErr(null)
    try {
      const ids = metricIds
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean)
      const out = await api.verifyCandidate({
        question: question.trim(),
        database_id: targetDb,
        candidate: { type: 'sql', content: sql, metric_ids: ids },
        mode,
        context: { source: 'verdict-console' },
      })
      setRes(out)
      notifyChanged()
    } catch (error) {
      setErr(describeError(error, 'Verification failed').text)
    } finally {
      setRunning(false)
    }
  }

  return (
    <section className="rounded-2xl border border-line bg-surface p-6">
      <div className="mb-4">
        <h2 className="text-lg font-semibold">Candidate SQL Verification Console (POST /v1/verify)</h2>
        <p className="mt-0.5 text-xs text-muted">
          Test an external agent&apos;s candidate SQL through deterministic policy/contract checks or full three-agent verification. Never returns raw query rows.
        </p>
      </div>

      <form onSubmit={(e) => void submit(e)} className="space-y-3">
        <div className="grid gap-3 md:grid-cols-2">
          <label className="block text-sm">
            <span className="text-muted">Business question</span>
            <input
              value={question}
              onChange={(e) => setQuestion(e.target.value)}
              placeholder="What was net revenue by state?"
              className={inputCls}
            />
          </label>
          <div className="grid grid-cols-2 gap-3">
            <label className="block text-sm">
              <span className="text-muted">Claimed metric IDs (comma-separated)</span>
              <input
                value={metricIds}
                onChange={(e) => setMetricIds(e.target.value)}
                placeholder="net_revenue"
                className={`${inputCls} font-mono`}
              />
            </label>
            <label className="block text-sm">
              <span className="text-muted">Verification mode</span>
              <select value={mode} onChange={(e) => setMode(e.target.value as 'full' | 'deterministic')} className={inputCls}>
                <option value="deterministic">deterministic (no LLM)</option>
                <option value="full">full (Challenger + Verifier)</option>
              </select>
            </label>
          </div>
        </div>
        <label className="block text-sm">
          <span className="text-muted">Candidate SQL</span>
          <textarea
            rows={3}
            value={sql}
            onChange={(e) => setSql(e.target.value)}
            placeholder="SELECT ..."
            spellCheck={false}
            className={`${inputCls} font-mono text-xs`}
          />
        </label>
        <button
          type="submit"
          disabled={running || !question.trim() || !sql.trim()}
          className="rounded-lg bg-brand px-4 py-2 text-sm font-semibold text-on-brand disabled:opacity-50"
        >
          {running ? 'Verifying...' : 'Verify candidate SQL'}
        </button>
      </form>

      {err && <p className="mt-4 rounded-xl border border-lv-red/50 bg-lv-red-tint p-3 text-sm text-lv-red">{err}</p>}

      {res && (
        <div className="mt-5 space-y-4 border-t border-line pt-4">
          <div className="flex flex-wrap items-center gap-3">
            <DecisionBadge decision={res.decision} />
            <span className="text-sm text-ink">{res.summary}</span>
            <Link to={`/trust?receipt=${encodeURIComponent(res.receipt_id)}`} className="ml-auto font-mono text-xs text-brand-text hover:underline">
              {res.receipt_id} · {res.latency_ms} ms
            </Link>
          </div>
          <TrustCheckList checks={normalizeTrustChecks(res.checks)} compact />
        </div>
      )}
    </section>
  )
}
