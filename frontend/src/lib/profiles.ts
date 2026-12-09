// Pure validation and payload builder for Tenant Intelligence Profiles.
// Matches verdict/intelligence/profiles.py ProfileConfig and validate_against_server rules.

import type {
  AdapterConfig,
  AgentRoleName,
  IndependencePolicy,
  ModelInfo,
  ProfileConfig,
} from './types'

export const SHA256_HEX_RE = /^[0-9a-f]{64}$/

export type ProfileFormDraft = {
  analyst: string
  challenger: string
  verifier: string
  independence: IndependencePolicy
  allowedVendorsText: string
  rowsToPrivateOnly: boolean
  retrievalEnabled: boolean
  maxPassages: string
  adapterEnabled: boolean
  adapterModelId: string
  adapterBaseModel: string
  adapterTrainingRun: string
  adapterDatasetSha256: string
  adapterAuthorizedBy: string
  adapterAuthorizedAt: string
  adapterScope: string
  notes: string
}

export function emptyProfileDraft(defaultAuthorizedBy = ''): ProfileFormDraft {
  return {
    analyst: '',
    challenger: '',
    verifier: '',
    independence: 'challenger',
    allowedVendorsText: '',
    rowsToPrivateOnly: false,
    retrievalEnabled: true,
    maxPassages: '12',
    adapterEnabled: false,
    adapterModelId: '',
    adapterBaseModel: '',
    adapterTrainingRun: '',
    adapterDatasetSha256: '',
    adapterAuthorizedBy: defaultAuthorizedBy,
    adapterAuthorizedAt: new Date().toISOString().slice(0, 16),
    adapterScope: '',
    notes: '',
  }
}

export function draftFromProfileConfig(
  cfg: ProfileConfig,
  notes = '',
  fallbackAuthorizedBy = '',
): ProfileFormDraft {
  const auth = cfg.adapter?.training_authorization
  return {
    analyst: cfg.agents.analyst ?? '',
    challenger: cfg.agents.challenger ?? '',
    verifier: cfg.agents.verifier ?? '',
    independence: cfg.independence,
    allowedVendorsText: (cfg.allowed_vendors ?? []).join(', '),
    rowsToPrivateOnly: cfg.rows_to_private_models_only,
    retrievalEnabled: cfg.retrieval.enabled,
    maxPassages: String(cfg.retrieval.max_passages),
    adapterEnabled: cfg.adapter !== null,
    adapterModelId: cfg.adapter?.model_id ?? '',
    adapterBaseModel: cfg.adapter?.base_model ?? '',
    adapterTrainingRun: cfg.adapter?.training_run ?? '',
    adapterDatasetSha256: cfg.adapter?.dataset_sha256 ?? '',
    adapterAuthorizedBy: auth?.authorized_by ?? fallbackAuthorizedBy,
    adapterAuthorizedAt: auth?.authorized_at ? auth.authorized_at.slice(0, 16) : new Date().toISOString().slice(0, 16),
    adapterScope: auth?.scope ?? '',
    notes,
  }
}

export function parseVendorsInput(raw: string): string[] | null {
  const items = raw
    .split(',')
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean)
  const unique = Array.from(new Set(items))
  return unique.length > 0 ? unique : null
}

export function validateAndBuildProfile(
  draft: ProfileFormDraft,
  models: ModelInfo[],
): { config: ProfileConfig; notes: string; errors: string[] } {
  const errors: string[] = []
  const byId = new Map(models.map((m) => [m.id, m]))
  const agents: Partial<Record<AgentRoleName, string>> = {}
  if (draft.analyst.trim()) agents.analyst = draft.analyst.trim()
  if (draft.challenger.trim()) agents.challenger = draft.challenger.trim()
  if (draft.verifier.trim()) agents.verifier = draft.verifier.trim()

  for (const [role, mid] of Object.entries(agents) as [AgentRoleName, string][]) {
    const m = byId.get(mid)
    if (!m) {
      errors.push(`The ${role} model "${mid}" is not listed on this server.`)
    } else if (m.kind === 'base') {
      errors.push(`The ${role} model "${mid}" is for Model Arena only.`)
    }
  }

  if (draft.independence === 'challenger') {
    if (!agents.analyst || !agents.challenger || agents.analyst === agents.challenger) {
      errors.push('Independence "challenger" requires analyst and challenger on two different models.')
    }
  } else if (draft.independence === 'all') {
    const distinct = new Set([agents.analyst, agents.challenger, agents.verifier].filter(Boolean))
    if (!agents.analyst || !agents.challenger || !agents.verifier || distinct.size < 3) {
      errors.push('Independence "all" requires analyst, challenger, and verifier on three different models.')
    }
  }

  if (draft.rowsToPrivateOnly) {
    const verModel = agents.verifier ? byId.get(agents.verifier) : undefined
    if (!agents.verifier || !verModel?.private) {
      errors.push('Sending rows only to private models requires a private verifier model.')
    }
  }

  const maxP = Number(draft.maxPassages)
  if (!Number.isInteger(maxP) || maxP < 1 || maxP > 50) {
    errors.push('Maximum retrieval passages must be a whole number between 1 and 50.')
  }

  const allowedVendors = parseVendorsInput(draft.allowedVendorsText)

  let adapter: AdapterConfig | null = null
  if (draft.adapterEnabled) {
    const modelId = draft.adapterModelId.trim()
    const baseModel = draft.adapterBaseModel.trim()
    const trainingRun = draft.adapterTrainingRun.trim()
    const sha = draft.adapterDatasetSha256.trim().toLowerCase()
    const authBy = draft.adapterAuthorizedBy.trim()
    const authAtRaw = draft.adapterAuthorizedAt.trim()
    const scope = draft.adapterScope.trim()

    if (!modelId) errors.push('Adapter model ID is required.')
    else if (!Object.values(agents).includes(modelId)) {
      errors.push('The adapter model must be assigned to at least one agent role (analyst, challenger, or verifier).')
    }
    if (!baseModel) errors.push('Adapter base model is required.')
    if (!trainingRun) errors.push('Adapter training run ID is required.')
    if (!SHA256_HEX_RE.test(sha)) {
      errors.push('Adapter dataset SHA-256 must be a 64-character lowercase hexadecimal digest.')
    }
    if (!authBy) errors.push('Training authorization must name an active owner of this organization.')
    const authDate = authAtRaw ? new Date(authAtRaw) : null
    if (!authDate || Number.isNaN(authDate.getTime())) {
      errors.push('Training authorization timestamp must be a valid date/time.')
    }
    if (scope.length < 3 || scope.length > 500) {
      errors.push('Training authorization scope must be 3 to 500 characters.')
    }

    adapter = {
      model_id: modelId,
      base_model: baseModel,
      training_run: trainingRun,
      dataset_sha256: sha,
      training_authorization: {
        authorized_by: authBy,
        authorized_at: authDate && !Number.isNaN(authDate.getTime()) ? authDate.toISOString() : authAtRaw,
        scope,
      },
    }
  }

  const config: ProfileConfig = {
    agents,
    independence: draft.independence,
    allowed_vendors: allowedVendors,
    rows_to_private_models_only: draft.rowsToPrivateOnly,
    retrieval: {
      enabled: draft.retrievalEnabled,
      max_passages: Number.isInteger(maxP) ? Math.min(50, Math.max(1, maxP)) : 12,
    },
    adapter,
  }

  return { config, notes: draft.notes.trim().slice(0, 500), errors }
}
