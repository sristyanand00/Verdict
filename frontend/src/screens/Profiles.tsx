// Tenant Intelligence Profiles: draft, evaluate against benchmark gate, approve (four-eyes), activate, rollback.

import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { Link } from 'react-router-dom'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { ProfileStatusBadge } from '../components/StatusBadge'
import { api, isAbort, notifyChanged } from '../lib/api'
import { describeError } from '../lib/errors'
import { formatDate } from '../lib/format'
import {
  draftFromProfileConfig,
  emptyProfileDraft,
  validateAndBuildProfile,
  type ProfileFormDraft,
} from '../lib/profiles'
import { isServiceAccount, PERMS } from '../lib/rbac'
import { useNow } from '../lib/useNow'
import { useSession } from '../lib/useSession'
import type {
  AgentRoleName,
  Evaluation,
  IndependencePolicy,
  Member,
  ModelInfo,
  TenantProfile,
} from '../lib/types'

const pct = (x: number) => `${(x * 100).toFixed(1)}%`
const VENDOR_SUGGESTIONS = ['self-hosted', 'openai', 'google', 'groq', 'anthropic']
const inputCls =
  'mt-1 w-full rounded-lg border border-line bg-bg px-3 py-2 text-sm text-ink placeholder:text-muted/50 focus:border-brand focus:outline-none'

export default function Profiles() {
  const { me, can } = useSession()
  const canManage = can(PERMS.MANAGE_PROFILES)
  const canEvaluate = can(PERMS.RUN_EVALUATIONS)
  const canApprove = can(PERMS.APPROVE_PROFILE)
  const isApiKey = isServiceAccount(me)

  const [profiles, setProfiles] = useState<TenantProfile[] | null>(null)
  const [promptVersions, setPromptVersions] = useState<Record<string, string>>({})
  const [models, setModels] = useState<ModelInfo[]>([])
  const [owners, setOwners] = useState<Member[]>([])
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [selectedEval, setSelectedEval] = useState<Evaluation | null>(null)

  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [actionMsg, setActionMsg] = useState<{ ok: boolean; title: string; text: string } | null>(null)

  const [evaluatingId, setEvaluatingId] = useState<string | null>(null)
  const [evalStartedAt, setEvalStartedAt] = useState<number | null>(null)
  const evalAbortRef = useRef<AbortController | null>(null)
  const now = useNow(evaluatingId !== null)

  const [approvingId, setApprovingId] = useState<string | null>(null)
  const [activateTarget, setActivateTarget] = useState<TenantProfile | null>(null)
  const [rollbackOpen, setRollbackOpen] = useState(false)
  const [promoting, setPromoting] = useState(false)

  const [showCreate, setShowCreate] = useState(false)
  const [draft, setDraft] = useState<ProfileFormDraft>(() => emptyProfileDraft(me?.user.id ?? ''))
  const [validationErrors, setValidationErrors] = useState<string[]>([])
  const [creating, setCreating] = useState(false)

  const load = useCallback(() => {
    Promise.all([
      api.profiles(),
      api.models().catch(() => [] as ModelInfo[]),
      can(PERMS.MANAGE_MEMBERS) ? api.members().catch(() => [] as Member[]) : Promise.resolve([] as Member[]),
    ])
      .then(([profRes, mods, mems]) => {
        setProfiles(profRes.profiles)
        setPromptVersions(profRes.prompt_versions)
        setModels(mods)
        setOwners(mems.filter((m) => m.org_role === 'owner' && m.active))
        setSelectedId((cur) => {
          if (cur && profRes.profiles.some((p) => p.id === cur)) return cur
          const active = profRes.profiles.find((p) => p.status === 'active')
          return active?.id ?? profRes.profiles[0]?.id ?? null
        })
        setLoadError(null)
      })
      .catch((e) => setLoadError(describeError(e, 'Could not load intelligence profiles').text))
      .finally(() => setLoading(false))
  }, [can])

  useEffect(() => {
    load()
  }, [load])

  useEffect(() => {
    return () => evalAbortRef.current?.abort()
  }, [])

  const selected = profiles?.find((p) => p.id === selectedId) ?? null
  const activeProfile = profiles?.find((p) => p.status === 'active') ?? null
  const rollbackTarget = activeProfile
    ? (profiles ?? []).find((p) => p.status === 'approved' && p.version < activeProfile.version) ?? null
    : null

  // Load full evaluation record when inspecting an evaluated profile to show evaluation timestamp where available
  useEffect(() => {
    const evalId = selected?.evaluation_id
    if (!evalId) return
    const controller = new AbortController()
    api
      .evaluation(evalId, controller.signal)
      .then(setSelectedEval)
      .catch(() => setSelectedEval(null))
    return () => controller.abort()
  }, [selected?.evaluation_id])

  const shownEval = selected?.evaluation_id && selectedEval?.id === selected.evaluation_id ? selectedEval : null

  const usableModels = models.filter((m) => m.kind !== 'base')
  const modelLabel = (id: string | undefined) => {
    if (!id) return 'Request default'
    const found = models.find((m) => m.id === id)
    return found ? `${found.label} (${found.id})` : id
  }

  async function onCreateDraft(e: FormEvent) {
    e.preventDefault()
    if (!canManage || creating) return
    setActionMsg(null)
    const { config, notes, errors } = validateAndBuildProfile(draft, models)
    if (errors.length > 0) {
      setValidationErrors(errors)
      return
    }
    setValidationErrors([])
    setCreating(true)
    try {
      const created = await api.createProfile(config, notes)
      setShowCreate(false)
      setDraft(emptyProfileDraft(me?.user.id ?? ''))
      setSelectedId(created.id)
      setActionMsg({
        ok: true,
        title: `Draft v${created.version} created`,
        text: 'Evaluate this draft against the benchmark before requesting approval.',
      })
      load()
      notifyChanged()
    } catch (err) {
      const d = describeError(err, 'Could not create profile draft')
      setActionMsg({ ok: false, title: d.title, text: d.text })
    } finally {
      setCreating(false)
    }
  }

  async function onEvaluate(p: TenantProfile) {
    if (!canEvaluate || evaluatingId) return
    const controller = new AbortController()
    evalAbortRef.current = controller
    setEvaluatingId(p.id)
    setEvalStartedAt(Date.now())
    setActionMsg(null)
    try {
      const updated = await api.evaluateProfile(p.id, controller.signal)
      setActionMsg({
        ok: updated.gate.length === 0,
        title: `Evaluation completed for v${updated.version}`,
        text:
          updated.gate.length === 0
            ? 'All approval gate checks passed. This profile is eligible for approval.'
            : `Evaluation recorded, but ${updated.gate.length} gate check(s) prevent approval.`,
      })
      load()
      notifyChanged()
    } catch (err) {
      if (!isAbort(err)) {
        const d = describeError(err, 'Profile evaluation failed')
        setActionMsg({ ok: false, title: d.title, text: d.text })
      }
    } finally {
      evalAbortRef.current = null
      setEvaluatingId(null)
      setEvalStartedAt(null)
    }
  }

  async function onApprove(p: TenantProfile) {
    if (!canApprove || approvingId) return
    setApprovingId(p.id)
    setActionMsg(null)
    try {
      const updated = await api.approveProfile(p.id)
      setActionMsg({
        ok: true,
        title: `Profile v${updated.version} approved`,
        text: 'An organization owner can now activate it for live traffic.',
      })
      load()
      notifyChanged()
    } catch (err) {
      const d = describeError(err, 'Could not approve profile')
      setActionMsg({ ok: false, title: d.title, text: d.text })
    } finally {
      setApprovingId(null)
    }
  }

  async function onConfirmActivate() {
    if (!activateTarget || !canManage) return
    setPromoting(true)
    setActionMsg(null)
    try {
      const updated = await api.activateProfile(activateTarget.id)
      setActivateTarget(null)
      setActionMsg({
        ok: true,
        title: `Profile v${updated.version} is now active`,
        text: 'All Ask, Verify, and Agent runs in your organization now use this roster and policy.',
      })
      load()
      notifyChanged()
    } catch (err) {
      const d = describeError(err, 'Could not activate profile')
      setActionMsg({ ok: false, title: d.title, text: d.text })
      setActivateTarget(null)
    } finally {
      setPromoting(false)
    }
  }

  async function onConfirmRollback() {
    if (!canManage) return
    setPromoting(true)
    setActionMsg(null)
    try {
      const updated = await api.rollbackProfile()
      setRollbackOpen(false)
      setSelectedId(updated.id)
      setActionMsg({
        ok: true,
        title: `Rolled back to v${updated.version}`,
        text: `Profile v${updated.version} is now active.`,
      })
      load()
      notifyChanged()
    } catch (err) {
      const d = describeError(err, 'Could not roll back profile')
      setActionMsg({ ok: false, title: d.title, text: d.text })
      setRollbackOpen(false)
    } finally {
      setPromoting(false)
    }
  }

  function cloneIntoDraft(p: TenantProfile) {
    setDraft(draftFromProfileConfig(p.config, `Cloned from v${p.version}`, me?.user.id ?? ''))
    setValidationErrors([])
    setShowCreate(true)
  }

  return (
    <div className="mx-auto max-w-[80rem] space-y-8">
      {/* Header */}
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold">Intelligence Profiles</h1>
          <p className="mt-1 text-sm text-muted">
            Govern per-role agent models, independence policy, vendor restrictions, knowledge retrieval, and authorized customer adapters through an evaluated lifecycle.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {canManage && rollbackTarget && (
            <button
              type="button"
              onClick={() => setRollbackOpen(true)}
              className="rounded-lg border border-lv-yellow/50 px-3.5 py-2 text-xs font-semibold text-lv-yellow hover:bg-lv-yellow-tint"
            >
              Roll back to v{rollbackTarget.version}
            </button>
          )}
          {canManage && (
            <button
              type="button"
              onClick={() => {
                setShowCreate((v) => !v)
                setValidationErrors([])
              }}
              className="rounded-lg bg-accent px-4 py-2 text-sm font-bold text-on-accent"
            >
              {showCreate ? 'Close draft builder' : 'New draft profile'}
            </button>
          )}
        </div>
      </div>

      {/* Active profile summary banner */}
      {activeProfile ? (
        <section className="rounded-2xl border border-lv-green/40 bg-surface p-5">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-3">
              <ProfileStatusBadge status="active" />
              <span className="font-mono text-base font-bold text-ink">Profile v{activeProfile.version}</span>
              <span className="text-xs text-muted">
                Independence: <b className="text-ink">{activeProfile.config.independence}</b>
              </span>
              <span className="text-xs text-muted">
                Retrieval: <b className="text-ink">{activeProfile.config.retrieval.enabled ? `${activeProfile.config.retrieval.max_passages} passages` : 'Off'}</b>
              </span>
              {activeProfile.config.rows_to_private_models_only && (
                <span className="rounded-full border border-brand/50 bg-brand/15 px-2.5 py-0.5 text-[0.7rem] text-brand-text">
                  Private verifier only
                </span>
              )}
            </div>
            <button
              type="button"
              onClick={() => setSelectedId(activeProfile.id)}
              className="text-xs text-brand-text hover:underline"
            >
              Inspect active config
            </button>
          </div>
          <div className="mt-3 grid gap-3 text-xs sm:grid-cols-3">
            {(['analyst', 'challenger', 'verifier'] as AgentRoleName[]).map((r) => (
              <div key={r} className="rounded-xl border border-line bg-surface-2 px-3 py-2">
                <div className="uppercase tracking-wider text-muted">{r}</div>
                <div className="mt-0.5 truncate font-mono text-ink">{modelLabel(activeProfile.config.agents[r])}</div>
              </div>
            ))}
          </div>
        </section>
      ) : (
        profiles && (
          <div className="rounded-xl border border-line bg-surface p-4 text-sm text-muted">
            No active tenant profile yet. Questions currently use{' '}
            <Link to="/agents" className="text-brand-text hover:underline">
              server deployment defaults
            </Link>
            .
          </div>
        )
      )}

      {loadError && <p className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm text-lv-red">{loadError}</p>}
      {actionMsg && (
        <div
          className={`rounded-xl border p-4 text-sm ${
            actionMsg.ok ? 'border-lv-green/50 bg-lv-green-tint text-ink' : 'border-lv-red/50 bg-lv-red-tint text-ink'
          }`}
        >
          <div className={`font-semibold ${actionMsg.ok ? 'text-lv-green' : 'text-lv-red'}`}>{actionMsg.title}</div>
          <p className="mt-0.5 text-xs">{actionMsg.text}</p>
        </div>
      )}

      {/* Create Draft Form (Owner only) */}
      {showCreate && canManage && (
        <section className="rounded-2xl border border-brand/40 bg-surface p-6">
          <h2 className="text-lg font-semibold">Draft new intelligence profile</h2>
          <p className="mt-1 text-xs text-muted">
            Select models dynamically registered on the server. A draft must pass benchmark evaluation before it can be approved and activated.
          </p>

          <form onSubmit={(e) => void onCreateDraft(e)} className="mt-5 space-y-6">
            <div className="grid gap-4 md:grid-cols-3">
              {(['analyst', 'challenger', 'verifier'] as AgentRoleName[]).map((role) => (
                <label key={role} className="block text-sm">
                  <span className="capitalize text-muted">{role} model</span>
                  <select
                    value={draft[role]}
                    onChange={(e) => setDraft({ ...draft, [role]: e.target.value })}
                    className={inputCls}
                  >
                    <option value="">Use request default</option>
                    {usableModels.map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.label} ({m.private ? 'private' : 'cloud'} · {m.provider})
                      </option>
                    ))}
                  </select>
                </label>
              ))}
            </div>

            <div className="grid gap-4 md:grid-cols-3">
              <label className="block text-sm">
                <span className="text-muted">Agent independence policy</span>
                <select
                  value={draft.independence}
                  onChange={(e) => setDraft({ ...draft, independence: e.target.value as IndependencePolicy })}
                  className={inputCls}
                >
                  <option value="challenger">challenger (Analyst != Challenger)</option>
                  <option value="all">all (3 distinct models)</option>
                  <option value="off">off (not required)</option>
                </select>
              </label>

              <div className="md:col-span-2">
                <label className="block text-sm">
                  <span className="text-muted">Allowed vendors (comma-separated; leave blank for any)</span>
                  <input
                    value={draft.allowedVendorsText}
                    onChange={(e) => setDraft({ ...draft, allowedVendorsText: e.target.value })}
                    placeholder="e.g. self-hosted, google"
                    className={inputCls}
                  />
                </label>
                <div className="mt-1.5 flex flex-wrap gap-1.5">
                  {VENDOR_SUGGESTIONS.map((v) => (
                    <button
                      key={v}
                      type="button"
                      onClick={() => {
                        const existing = draft.allowedVendorsText
                          .split(',')
                          .map((s) => s.trim().toLowerCase())
                          .filter(Boolean)
                        if (!existing.includes(v)) {
                          setDraft({ ...draft, allowedVendorsText: [...existing, v].join(', ') })
                        }
                      }}
                      className="rounded-full border border-line bg-surface-2 px-2 py-0.5 text-[0.6875rem] text-muted hover:border-brand hover:text-ink"
                    >
                      + {v}
                    </button>
                  ))}
                </div>
              </div>
            </div>

            <div className="grid gap-4 md:grid-cols-3">
              <label className="flex items-start gap-2.5 rounded-xl border border-line bg-surface-2 p-3 text-sm">
                <input
                  type="checkbox"
                  checked={draft.rowsToPrivateOnly}
                  onChange={(e) => setDraft({ ...draft, rowsToPrivateOnly: e.target.checked })}
                  className="mt-0.5 h-4 w-4 accent-[var(--color-accent)]"
                />
                <span>
                  <span className="font-medium text-ink">Private verifier only</span>
                  <span className="mt-0.5 block text-xs text-muted">
                    Result rows may only be sent to a verifier model marked private.
                  </span>
                </span>
              </label>

              <label className="flex items-start gap-2.5 rounded-xl border border-line bg-surface-2 p-3 text-sm">
                <input
                  type="checkbox"
                  checked={draft.retrievalEnabled}
                  onChange={(e) => setDraft({ ...draft, retrievalEnabled: e.target.checked })}
                  className="mt-0.5 h-4 w-4 accent-[var(--color-accent)]"
                />
                <span>
                  <span className="font-medium text-ink">Knowledge retrieval</span>
                  <span className="mt-0.5 block text-xs text-muted">
                    Pass approved meanings and examples to agents as delimited data.
                  </span>
                </span>
              </label>

              <label className="block rounded-xl border border-line bg-surface-2 p-3 text-sm">
                <span className="text-muted">Max retrieval passages (1-50)</span>
                <input
                  type="number"
                  min={1}
                  max={50}
                  disabled={!draft.retrievalEnabled}
                  value={draft.maxPassages}
                  onChange={(e) => setDraft({ ...draft, maxPassages: e.target.value })}
                  className={`${inputCls} font-mono disabled:opacity-50`}
                />
              </label>
            </div>

            {/* Optional Customer Adapter */}
            <div className="rounded-xl border border-line bg-surface-2 p-4">
              <label className="flex items-center gap-2.5 text-sm font-semibold">
                <input
                  type="checkbox"
                  checked={draft.adapterEnabled}
                  onChange={(e) => setDraft({ ...draft, adapterEnabled: e.target.checked })}
                  className="h-4 w-4 accent-[var(--color-accent)]"
                />
                Attach customer fine-tuned adapter metadata (requires owner training authorization)
              </label>
              {draft.adapterEnabled && (
                <div className="mt-4 grid gap-4 md:grid-cols-2">
                  <label className="block text-sm">
                    <span className="text-muted">Registered adapter model ID</span>
                    <select
                      value={draft.adapterModelId}
                      onChange={(e) => setDraft({ ...draft, adapterModelId: e.target.value })}
                      className={inputCls}
                    >
                      <option value="">Select registered model</option>
                      {usableModels.map((m) => (
                        <option key={m.id} value={m.id}>
                          {m.label} ({m.id})
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="block text-sm">
                    <span className="text-muted">Base model</span>
                    <input
                      value={draft.adapterBaseModel}
                      onChange={(e) => setDraft({ ...draft, adapterBaseModel: e.target.value })}
                      placeholder="e.g. qwen2.5-coder-1.5b"
                      className={inputCls}
                    />
                  </label>
                  <label className="block text-sm">
                    <span className="text-muted">Training run ID</span>
                    <input
                      value={draft.adapterTrainingRun}
                      onChange={(e) => setDraft({ ...draft, adapterTrainingRun: e.target.value })}
                      placeholder="e.g. run-2026-12-01"
                      className={inputCls}
                    />
                  </label>
                  <label className="block text-sm">
                    <span className="text-muted">Dataset SHA-256 (64 hex chars)</span>
                    <input
                      value={draft.adapterDatasetSha256}
                      onChange={(e) => setDraft({ ...draft, adapterDatasetSha256: e.target.value })}
                      placeholder="64 lowercase hex characters"
                      className={`${inputCls} font-mono text-xs`}
                    />
                  </label>
                  <label className="block text-sm">
                    <span className="text-muted">Authorized by (org owner)</span>
                    {owners.length > 0 ? (
                      <select
                        value={draft.adapterAuthorizedBy}
                        onChange={(e) => setDraft({ ...draft, adapterAuthorizedBy: e.target.value })}
                        className={inputCls}
                      >
                        <option value="">Select active owner</option>
                        {owners.map((o) => (
                          <option key={o.id} value={o.id}>
                            {o.name} ({o.email})
                          </option>
                        ))}
                      </select>
                    ) : (
                      <input
                        value={draft.adapterAuthorizedBy}
                        onChange={(e) => setDraft({ ...draft, adapterAuthorizedBy: e.target.value })}
                        placeholder="Owner user ID"
                        className={`${inputCls} font-mono`}
                      />
                    )}
                  </label>
                  <label className="block text-sm">
                    <span className="text-muted">Authorized at</span>
                    <input
                      type="datetime-local"
                      value={draft.adapterAuthorizedAt}
                      onChange={(e) => setDraft({ ...draft, adapterAuthorizedAt: e.target.value })}
                      className={inputCls}
                    />
                  </label>
                  <label className="block text-sm md:col-span-2">
                    <span className="text-muted">Authorization scope</span>
                    <input
                      value={draft.adapterScope}
                      onChange={(e) => setDraft({ ...draft, adapterScope: e.target.value })}
                      placeholder="e.g. Approved financial SQL examples only"
                      className={inputCls}
                    />
                  </label>
                </div>
              )}
            </div>

            <label className="block text-sm">
              <span className="text-muted">Release notes (optional)</span>
              <input
                value={draft.notes}
                onChange={(e) => setDraft({ ...draft, notes: e.target.value })}
                placeholder="Describe why this configuration version was drafted"
                className={inputCls}
              />
            </label>

            {validationErrors.length > 0 && (
              <div className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm text-lv-red">
                <div className="font-semibold">Profile configuration errors:</div>
                <ul className="mt-1 list-disc pl-5 text-xs">
                  {validationErrors.map((err) => (
                    <li key={err}>{err}</li>
                  ))}
                </ul>
              </div>
            )}

            <div className="flex flex-wrap items-center gap-3">
              <button
                type="submit"
                disabled={creating}
                className="rounded-xl bg-accent px-5 py-2.5 text-sm font-bold text-on-accent disabled:opacity-50"
              >
                {creating ? 'Saving draft...' : 'Create draft profile'}
              </button>
              <button
                type="button"
                onClick={() => setShowCreate(false)}
                className="rounded-xl border border-line px-4 py-2.5 text-sm text-muted hover:text-ink"
              >
                Cancel
              </button>
            </div>
          </form>
        </section>
      )}

      {/* Profile Versions & Inspector */}
      {loading && !profiles ? (
        <div className="grid gap-6 lg:grid-cols-[20rem_1fr]">
          <div className="h-64 animate-pulse rounded-2xl border border-line bg-surface" />
          <div className="h-96 animate-pulse rounded-2xl border border-line bg-surface" />
        </div>
      ) : profiles && profiles.length === 0 ? (
        <div className="rounded-2xl border border-dashed border-line p-10 text-center">
          <div className="font-semibold text-ink">No intelligence profiles yet</div>
          <p className="mx-auto mt-1 max-w-md text-sm text-muted">
            {canManage
              ? 'Create a draft profile to bind specific models to the Analyst, Challenger, and Verifier roles and enforce vendor/privacy rules.'
              : 'An organization owner has not created a tenant profile yet.'}
          </p>
        </div>
      ) : (
        profiles && (
          <div className="grid gap-6 lg:grid-cols-[21rem_minmax(0,1fr)]">
            {/* Version List */}
            <div className="space-y-3 self-start">
              <h2 className="text-xs font-extrabold uppercase tracking-[0.14em] text-muted">
                Profile versions ({profiles.length})
              </h2>
              <ul className="overflow-hidden rounded-2xl border border-line">
                {profiles.map((p) => {
                  const isSelected = p.id === selected?.id
                  return (
                    <li key={p.id} className="border-b border-line last:border-b-0">
                      <button
                        type="button"
                        onClick={() => setSelectedId(p.id)}
                        className={`flex w-full flex-col gap-1.5 px-4 py-3.5 text-left transition-colors ${
                          isSelected ? 'bg-surface-2' : 'bg-surface hover:bg-surface-2/60'
                        }`}
                      >
                        <div className="flex w-full items-center justify-between gap-2">
                          <span className="font-mono text-sm font-bold text-ink">v{p.version}</span>
                          <ProfileStatusBadge status={p.status} />
                        </div>
                        <div className="truncate text-xs text-muted">
                          {p.notes || `Independence: ${p.config.independence}`}
                        </div>
                        <div className="flex w-full items-center justify-between text-[0.7rem] text-muted">
                          <span className="font-mono">{p.config_sha256.slice(0, 12)}</span>
                          <span>
                            {p.gate.length === 0 ? (
                              <span className="text-lv-green">Gate passed</span>
                            ) : (
                              <span className="text-lv-yellow">{p.gate.length} gate issue(s)</span>
                            )}
                          </span>
                        </div>
                      </button>
                    </li>
                  )
                })}
              </ul>
            </div>

            {/* Selected Profile Inspector */}
            {selected && (
              <div className="space-y-6 rounded-2xl border border-line bg-surface p-6">
                <div className="flex flex-wrap items-start justify-between gap-4 border-b border-line pb-5">
                  <div>
                    <div className="flex flex-wrap items-center gap-3">
                      <h2 className="font-mono text-xl font-bold text-ink">Profile v{selected.version}</h2>
                      <ProfileStatusBadge status={selected.status} />
                      <span className="font-mono text-xs text-muted">{selected.id}</span>
                    </div>
                    {selected.notes && <p className="mt-1 text-sm text-ink/90">{selected.notes}</p>}
                    <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted">
                      <span>Created {formatDate(selected.created_at)}</span>
                      {selected.approved_at && <span>Approved {formatDate(selected.approved_at)}</span>}
                      {selected.activated_at && <span>Activated {formatDate(selected.activated_at)}</span>}
                    </div>
                  </div>
                  {canManage && (
                    <button
                      type="button"
                      onClick={() => cloneIntoDraft(selected)}
                      className="rounded-lg border border-line px-3 py-1.5 text-xs text-ink hover:border-brand"
                    >
                      Clone into new draft
                    </button>
                  )}
                </div>

                {/* Lifecycle Actions */}
                <div className="flex flex-wrap items-center gap-3">
                  {selected.status === 'draft' && canEvaluate && (
                    <>
                      <button
                        type="button"
                        disabled={evaluatingId !== null}
                        onClick={() => void onEvaluate(selected)}
                        className="rounded-lg bg-brand px-4 py-2 text-sm font-semibold text-on-brand disabled:opacity-50"
                      >
                        {evaluatingId === selected.id
                          ? `Evaluating... ${Math.max(0, Math.floor((now - (evalStartedAt ?? now)) / 1000))} s`
                          : selected.evaluation_id
                            ? 'Re-evaluate draft'
                            : 'Evaluate draft'}
                      </button>
                      {evaluatingId === selected.id && (
                        <button
                          type="button"
                          onClick={() => evalAbortRef.current?.abort()}
                          className="rounded-lg border border-line px-3 py-2 text-xs text-muted hover:border-lv-red hover:text-lv-red"
                        >
                          Cancel
                        </button>
                      )}
                    </>
                  )}

                  {selected.status === 'draft' && canApprove && !isApiKey && (
                    <button
                      type="button"
                      disabled={selected.gate.length > 0 || approvingId !== null || evaluatingId !== null}
                      title={selected.gate.length > 0 ? 'Resolve all approval gate requirements before approving' : ''}
                      onClick={() => void onApprove(selected)}
                      className="rounded-lg bg-accent px-4 py-2 text-sm font-bold text-on-accent disabled:opacity-40"
                    >
                      {approvingId === selected.id ? 'Approving...' : 'Approve profile'}
                    </button>
                  )}

                  {selected.status === 'approved' && canManage && (
                    <button
                      type="button"
                      disabled={selected.gate.length > 0 || promoting}
                      onClick={() => setActivateTarget(selected)}
                      className="rounded-lg bg-accent px-4 py-2 text-sm font-bold text-on-accent disabled:opacity-40"
                    >
                      {activeProfile && activeProfile.version > selected.version
                        ? `Roll back & activate v${selected.version}`
                        : `Activate v${selected.version}`}
                    </button>
                  )}
                </div>

                {selected.status === 'draft' && selected.created_by === me?.user.id && canApprove && (
                  <p className="text-xs text-muted">
                    Four-eyes note: If your organization has another approver or owner, they must approve a draft you created.
                  </p>
                )}

                {/* Gate Status */}
                <div
                  className={`rounded-xl border p-4 ${
                    selected.gate.length === 0 ? 'border-lv-green/40 bg-lv-green-tint/40' : 'border-lv-yellow/40 bg-lv-yellow-tint/40'
                  }`}
                >
                  <div className="text-xs font-extrabold uppercase tracking-[0.12em] text-muted">Approval gate</div>
                  {selected.gate.length === 0 ? (
                    <p className="mt-1 text-sm font-medium text-lv-green">
                      All approval requirements passed for configuration hash{' '}
                      <span className="font-mono">{selected.config_sha256.slice(0, 12)}</span>.
                    </p>
                  ) : (
                    <ul className="mt-2 list-disc space-y-1 pl-5 text-xs text-lv-yellow">
                      {selected.gate.map((reason) => (
                        <li key={reason}>{reason}</li>
                      ))}
                    </ul>
                  )}
                </div>

                {/* Configuration Details */}
                <div>
                  <h3 className="mb-3 text-xs font-extrabold uppercase tracking-[0.12em] text-muted">Configuration</h3>
                  <div className="grid gap-3 sm:grid-cols-3">
                    {(['analyst', 'challenger', 'verifier'] as AgentRoleName[]).map((r) => (
                      <div key={r} className="rounded-xl border border-line bg-surface-2 p-3">
                        <div className="text-[0.7rem] uppercase tracking-wider text-muted">{r}</div>
                        <div className="mt-1 font-mono text-xs font-semibold text-ink">{modelLabel(selected.config.agents[r])}</div>
                      </div>
                    ))}
                  </div>
                  <dl className="mt-3 grid gap-3 text-xs sm:grid-cols-2 lg:grid-cols-4">
                    <MetaBox label="Independence" value={selected.config.independence} />
                    <MetaBox
                      label="Allowed vendors"
                      value={selected.config.allowed_vendors?.length ? selected.config.allowed_vendors.join(', ') : 'Any vendor'}
                    />
                    <MetaBox label="Private rows only" value={selected.config.rows_to_private_models_only ? 'Required' : 'No'} />
                    <MetaBox
                      label="Knowledge retrieval"
                      value={selected.config.retrieval.enabled ? `Enabled (max ${selected.config.retrieval.max_passages})` : 'Disabled'}
                    />
                  </dl>
                  <div className="mt-3 rounded-xl border border-line bg-surface-2 px-3 py-2 text-xs">
                    <span className="text-muted">Configuration SHA-256: </span>
                    <span className="font-mono break-all text-ink">{selected.config_sha256}</span>
                  </div>
                  {selected.config.adapter && (
                    <div className="mt-3 rounded-xl border border-brand/40 bg-brand/5 p-4 text-xs">
                      <div className="font-bold text-ink">Customer adapter attached</div>
                      <div className="mt-2 grid gap-2 sm:grid-cols-2">
                        <div>Model ID: <span className="font-mono text-ink">{selected.config.adapter.model_id}</span></div>
                        <div>Base model: <span className="font-mono text-ink">{selected.config.adapter.base_model}</span></div>
                        <div>Training run: <span className="font-mono text-ink">{selected.config.adapter.training_run}</span></div>
                        <div>Authorized by: <span className="font-mono text-ink">{selected.config.adapter.training_authorization.authorized_by}</span></div>
                        <div className="sm:col-span-2">
                          Dataset SHA-256: <span className="font-mono break-all text-ink">{selected.config.adapter.dataset_sha256}</span>
                        </div>
                        <div className="sm:col-span-2">
                          Authorization scope ({formatDate(selected.config.adapter.training_authorization.authorized_at)}):{' '}
                          <span className="text-ink">{selected.config.adapter.training_authorization.scope}</span>
                        </div>
                      </div>
                    </div>
                  )}
                </div>

                {/* Evaluation Evidence */}
                <div>
                  <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                    <h3 className="text-xs font-extrabold uppercase tracking-[0.12em] text-muted">Evaluation evidence</h3>
                    {shownEval?.created_at && (
                      <span className="text-xs text-muted">Evaluated {formatDate(shownEval.created_at)}</span>
                    )}
                  </div>
                  {selected.evaluation_summary ? (
                    <div className="space-y-4">
                      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                        <MetricTile label="Accuracy" value={pct(selected.evaluation_summary.accuracy)} />
                        <MetricTile
                          label="False ALLOW rate"
                          value={pct(selected.evaluation_summary.false_allow_rate)}
                          warn={selected.evaluation_summary.false_allow_rate > 0}
                        />
                        <MetricTile label="False BLOCK rate" value={pct(selected.evaluation_summary.false_block_rate)} />
                        <MetricTile
                          label="Security violations"
                          value={String(selected.evaluation_summary.security_violations)}
                          warn={selected.evaluation_summary.security_violations > 0}
                        />
                      </div>

                      {selected.evaluation_summary.roster && (
                        <div className="rounded-xl border border-line bg-surface-2 p-3 text-xs">
                          <div className="mb-2 font-semibold text-ink">
                            Evaluated Agent Roster ({selected.evaluation_summary.roster.source}, independence:{' '}
                            {selected.evaluation_summary.roster.independence})
                          </div>
                          <div className="grid gap-2 sm:grid-cols-3">
                            {(['analyst', 'challenger', 'verifier'] as AgentRoleName[]).map((role) => {
                              const rr = selected.evaluation_summary!.roster!.roles[role]
                              return (
                                <div key={role} className="rounded-lg border border-line bg-surface px-2.5 py-2">
                                  <div className="text-[0.65rem] uppercase text-muted">{role}</div>
                                  <div className="font-mono text-ink">{rr.model}</div>
                                  <div className="text-[0.7rem] text-muted">
                                    {rr.vendor} · {rr.private ? 'private' : 'cloud'}
                                  </div>
                                </div>
                              )
                            })}
                          </div>
                        </div>
                      )}

                      {selected.evaluation_summary.prompt_versions && (
                        <div className="rounded-xl border border-line bg-surface-2 p-3 text-xs">
                          <div className="mb-1.5 font-semibold text-ink">Prompt versions at evaluation</div>
                          <div className="flex flex-wrap gap-2">
                            {Object.entries(selected.evaluation_summary.prompt_versions).map(([role, ver]) => {
                              const currentVer = promptVersions[role]
                              const mismatch = currentVer && currentVer !== ver
                              return (
                                <span
                                  key={role}
                                  className={`rounded-md border px-2 py-0.5 font-mono ${
                                    mismatch ? 'border-lv-yellow/60 text-lv-yellow' : 'border-line text-muted'
                                  }`}
                                >
                                  {role}: {ver}
                                  {mismatch ? ` (server now ${currentVer})` : ''}
                                </span>
                              )
                            })}
                          </div>
                        </div>
                      )}
                    </div>
                  ) : (
                    <p className="text-sm text-muted">
                      This draft has not been evaluated yet. Run an evaluation to measure accuracy, false ALLOW rate, and security compliance.
                    </p>
                  )}
                </div>
              </div>
            )}
          </div>
        )
      )}

      <ConfirmDialog
        open={activateTarget !== null}
        title={activateTarget ? `Activate Profile v${activateTarget.version}?` : 'Activate profile?'}
        message={
          activateTarget
            ? activeProfile && activeProfile.version > activateTarget.version
              ? `Activating v${activateTarget.version} rolls back from active v${activeProfile.version}. Live Ask and Verify traffic will immediately use v${activateTarget.version}.`
              : `Make Profile v${activateTarget.version} active for your organization? All Ask and Verify requests will immediately use its model roster and policy.`
            : ''
        }
        confirmLabel="Activate profile"
        busy={promoting}
        onConfirm={() => void onConfirmActivate()}
        onCancel={() => setActivateTarget(null)}
      />

      <ConfirmDialog
        open={rollbackOpen}
        title="Roll back active profile?"
        message={
          rollbackTarget && activeProfile
            ? `Roll back from v${activeProfile.version} to previously approved v${rollbackTarget.version}? This takes effect immediately.`
            : 'Roll back to the previous approved profile?'
        }
        confirmLabel="Roll back"
        destructive
        busy={promoting}
        onConfirm={() => void onConfirmRollback()}
        onCancel={() => setRollbackOpen(false)}
      />
    </div>
  )
}

function MetaBox({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-xl border border-line bg-surface-2 px-3 py-2">
      <dt className="text-muted">{label}</dt>
      <dd className="mt-0.5 font-semibold text-ink">{value}</dd>
    </div>
  )
}

function MetricTile({ label, value, warn = false }: { label: string; value: string; warn?: boolean }) {
  return (
    <div className="rounded-xl border border-line bg-surface-2 p-3">
      <div className="text-xs text-muted">{label}</div>
      <div className={`mt-1 font-mono text-lg font-bold tabular-nums ${warn ? 'text-lv-red' : 'text-ink'}`}>{value}</div>
    </div>
  )
}
