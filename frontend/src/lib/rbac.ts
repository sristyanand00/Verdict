// Role-based permissions matching verdict/rbac.py.
// Backend permissions from GET /api/org are authoritative; UI gates follow them strictly.

import type { Me, OrgInfo, OrgRole } from './types'

export const PERMS = {
  READ: 'read',
  ASK: 'ask',
  VERIFY: 'verify',
  UPLOAD: 'upload',
  DRAFT_CONTRACT: 'draft_contract',
  APPROVE_CONTRACT: 'approve_contract',
  RESOLVE_REVIEW: 'resolve_review',
  MANAGE_MEMBERS: 'manage_members',
  MANAGE_POLICIES: 'manage_policies',
  MANAGE_KEYS: 'manage_keys',
  RUN_EVALUATIONS: 'run_evaluations',
  APPROVE_PROFILE: 'approve_profile',
  MANAGE_PROFILES: 'manage_profiles',
  MANAGE_CONNECTIONS: 'manage_connections',
  READ_AUDIT: 'read_audit',
} as const

export const ORG_ROLE_LABELS: Record<OrgRole, { label: string; summary: string }> = {
  owner: {
    label: 'Owner',
    summary: 'Full organization governance: members, API keys, data policies, connections, profiles, and approvals',
  },
  approver: {
    label: 'Approver',
    summary: 'Approve contracts, resolve Trust Center reviews, run evaluations, and inspect audit events',
  },
  analyst: {
    label: 'Analyst',
    summary: 'Ask questions, run read-only SQL, upload files, verify candidates, and draft semantic contracts',
  },
  viewer: {
    label: 'Viewer',
    summary: 'Read-only access to contracts, receipts, and own history',
  },
}

export function isServiceAccount(me: Me | null): boolean {
  return Boolean(me?.user.service)
}

export function isPlatformAdmin(me: Me | null): boolean {
  return me?.user.role === 'admin'
}

export function hasPermission(org: OrgInfo | null, me: Me | null, permission: string): boolean {
  if (!me) return false
  if (org) {
    return org.permissions.includes(permission)
  }
  return false
}
