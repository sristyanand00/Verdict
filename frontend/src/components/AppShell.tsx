// Global layout for Verdict: categorized enterprise navigation (Workspace, Trust & Governance,
// Intelligence, Organization, Account) with role/permission filtering, responsive mobile drawer,
// background job indicators, health status, and signed-in account summary.

import { useEffect, useState } from 'react'
import { NavLink, Outlet, useLocation } from 'react-router-dom'
import { api } from '../lib/api'
import { isPlatformAdmin, isServiceAccount, ORG_ROLE_LABELS, PERMS } from '../lib/rbac'
import { useDatabase } from '../lib/useDatabase'
import { useSession } from '../lib/useSession'
import { AREA_PATH, useWorkspace, type Area } from '../lib/useWorkspace'
import type { HealthStatus } from '../lib/types'
import { Logo } from './Logo'

type NavItem = {
  to: string
  label: string
  end?: boolean
  show?: boolean
}

type NavSection = {
  title: string
  items: NavItem[]
}

// The sidebar page whose background work a path belongs to.
function areaOf(path: string): Area | null {
  const hit = (Object.entries(AREA_PATH) as [Area, string][]).find(([, p]) => path === p || path.startsWith(p + '/'))
  return hit ? hit[0] : null
}

// Running: a pulsing dot. Finished while the user was on another page: a solid dot.
function Activity({ area }: { area: Area | null }) {
  const { running, ws } = useWorkspace()
  if (!area) return null
  if (running(area)) {
    return <span className="ml-auto mr-1 h-2 w-2 shrink-0 animate-pulse rounded-full bg-accent" role="status" aria-label="Running" title="Running" />
  }
  if (ws.unread.includes(area)) {
    return <span className="ml-auto mr-1 h-2 w-2 shrink-0 rounded-full bg-accent ring-2 ring-accent/30" role="status" aria-label="Finished" title="Finished while you were on another page" />
  }
  return null
}

const linkClass = ({ isActive }: { isActive: boolean }) =>
  `flex items-center justify-between gap-2 rounded-md px-3 py-1.5 text-sm transition-colors ${isActive ? 'bg-brand text-on-brand font-medium' : 'text-muted hover:bg-surface-2 hover:text-ink'}`

export function AppShell() {
  const { me, org, can } = useSession()
  const { current, databases } = useDatabase()
  const [reviewCount, setReviewCount] = useState<number | null>(null)
  const [modelLabel, setModelLabel] = useState<string | null>(null)
  const [health, setHealth] = useState<HealthStatus | null>(null)
  const [mobileOpen, setMobileOpen] = useState(false)
  const { markSeen } = useWorkspace()
  const { pathname } = useLocation()

  // Opening a page clears its "finished" mark.
  useEffect(() => {
    const area = areaOf(pathname)
    if (area) markSeen(area)
  }, [pathname, markSeen])

  useEffect(() => {
    if (!mobileOpen) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setMobileOpen(false)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [mobileOpen])

  // Refresh server settings/models/health on mount and changes.
  useEffect(() => {
    const loadModel = () =>
      Promise.all([api.settings(), api.models(), api.health().catch(() => null)])
        .then(([s, models, h]) => {
          setModelLabel(models.find((m) => m.id === s.model)?.label ?? s.model)
          setHealth(h)
        })
        .catch(() => {
          setModelLabel(null)
          setHealth(null)
        })
    void loadModel()
    window.addEventListener('verdict:changed', loadModel)
    return () => window.removeEventListener('verdict:changed', loadModel)
  }, [])

  useEffect(() => {
    const load = () =>
      api
        .reviewList('open')
        .then((d) => setReviewCount((d.open_counts.review ?? 0) + (d.open_counts.reject ?? 0) + d.items.filter((i) => i.level === 'trusted').length))
        .catch(() => setReviewCount(null))
    void load()
    window.addEventListener('verdict:changed', load)
    return () => window.removeEventListener('verdict:changed', load)
  }, [])

  const adminUser = isPlatformAdmin(me)
  const sections: NavSection[] = [
    {
      title: 'Workspace',
      items: [
        { to: '/ask', label: 'Ask' },
        { to: '/history', label: 'History' },
        { to: '/saved', label: 'Saved' },
        { to: '/data', label: 'Data' },
        { to: '/knowledge', label: 'Knowledge' },
        { to: '/metrics', label: 'Metrics' },
      ],
    },
    {
      title: 'Trust and Governance',
      items: [
        { to: '/trust', label: 'Trust Center' },
        { to: '/review', label: 'Review Queue' },
        { to: '/contracts', label: 'Contracts' },
        { to: '/audit', label: 'Audit Log', show: can(PERMS.READ_AUDIT) },
      ],
    },
    {
      title: 'Intelligence',
      items: [
        { to: '/agents', label: 'Agent Configuration' },
        { to: '/profiles', label: 'Intelligence Profiles' },
        { to: '/performance', label: 'Evaluations' },
      ],
    },
    {
      title: 'Organization',
      items: [
        { to: '/connections', label: 'Data Connections', show: can(PERMS.MANAGE_CONNECTIONS) },
        { to: '/organization/members', label: 'Members and Roles', show: can(PERMS.MANAGE_MEMBERS) },
        { to: '/organization/api-keys', label: 'API Keys', show: can(PERMS.MANAGE_KEYS) },
        { to: '/organization/policies', label: 'Data Policies', show: can(PERMS.MANAGE_POLICIES) },
        { to: '/organization', label: 'Organization Settings', end: true },
      ],
    },
    {
      title: 'Account',
      items: [
        { to: '/account', label: 'Account' },
        { to: '/usage', label: 'Usage' },
        { to: '/admin', label: 'Administration', show: adminUser },
        { to: '/arena', label: 'Model Arena', show: adminUser },
      ],
    },
  ]

  const roleBadge = isServiceAccount(me)
    ? 'Service account'
    : org
      ? ORG_ROLE_LABELS[org.role].label
      : adminUser
        ? 'Platform Admin'
        : 'Analyst'

  return (
    <div className="min-h-screen lg:flex">
      {/* Mobile / tablet header */}
      <header className="sticky top-0 z-30 flex items-center justify-between border-b border-line bg-surface px-4 py-3 lg:hidden">
        <div className="flex items-center gap-3">
          <button
            type="button"
            onClick={() => setMobileOpen(true)}
            aria-label="Open navigation menu"
            aria-expanded={mobileOpen}
            className="rounded-lg border border-line bg-surface-2 px-2.5 py-1.5 text-xs font-semibold text-ink hover:border-brand"
          >
            Menu
          </button>
          <Logo />
        </div>
        <div className="flex items-center gap-2 text-xs text-muted">
          {current && <span className="max-w-[9rem] truncate font-mono text-ink">{current.name}</span>}
          {org && <span className="rounded-full border border-line px-2 py-0.5">{roleBadge}</span>}
        </div>
      </header>

      {mobileOpen && (
        <button
          type="button"
          aria-label="Close navigation menu"
          onClick={() => setMobileOpen(false)}
          className="fixed inset-0 z-40 bg-black/60 backdrop-blur-sm lg:hidden"
        />
      )}

      <aside
        className={`fixed inset-y-0 left-0 z-50 flex w-64 shrink-0 flex-col border-r border-line bg-surface px-3 py-5 transition-transform lg:sticky lg:top-0 lg:z-auto lg:h-screen lg:translate-x-0 ${
          mobileOpen ? 'translate-x-0' : '-translate-x-full'
        }`}
      >
        <div className="flex items-center justify-between px-2">
          <Logo />
          <button
            type="button"
            onClick={() => setMobileOpen(false)}
            className="rounded-md border border-line px-2 py-0.5 text-xs text-muted hover:text-ink lg:hidden"
          >
            Close
          </button>
        </div>

        <nav aria-label="Primary navigation" className="mt-6 flex-1 space-y-5 overflow-y-auto pr-1">
          {sections.map((section) => {
            const visible = section.items.filter((i) => i.show !== false)
            if (visible.length === 0) return null
            return (
              <div key={section.title}>
                <div className="mb-1.5 px-3 text-[0.65rem] font-extrabold uppercase tracking-[0.16em] text-muted/80">
                  {section.title}
                </div>
                <div className="flex flex-col gap-0.5">
                  {visible.map((p) => (
                    <NavLink
                      key={p.to}
                      to={p.to}
                      end={p.end}
                      onClick={() => setMobileOpen(false)}
                      className={linkClass}
                    >
                      <span className="truncate">{p.label}</span>
                      <Activity area={areaOf(p.to)} />
                      {p.to === '/review' && reviewCount !== null && reviewCount > 0 && (
                        <span className="rounded-full bg-accent px-1.5 text-[0.6875rem] font-bold text-on-accent">{reviewCount}</span>
                      )}
                    </NavLink>
                  ))}
                </div>
              </div>
            )
          })}
        </nav>

        <div className="mt-4 border-t border-line px-2 pt-3 text-xs text-muted">
          <div className="truncate">
            Database <span className="text-ink">{current?.name ?? (databases ? 'none picked' : 'loading...')}</span>
          </div>
          {modelLabel && (
            <div className="mt-0.5 truncate" title={modelLabel}>
              Model <span className="text-ink">{modelLabel}</span>
            </div>
          )}
          {health && (
            <div className="mt-1.5 flex items-center gap-1.5 text-[0.7rem]" title="Server health status">
              <span
                className={`h-2 w-2 rounded-full ${
                  health.ok && Object.values(health.models).some(Boolean)
                    ? 'bg-lv-green'
                    : health.app_db
                      ? 'bg-lv-yellow'
                      : 'bg-lv-red'
                }`}
              />
              <span className="truncate">
                {Object.values(health.databases).filter(Boolean).length} DBs |{' '}
                {Object.values(health.models).some(Boolean) ? 'Model online' : 'Model offline'}
                {health.trust_rules ? ` | ${health.trust_rules}` : ''}
              </span>
            </div>
          )}
        </div>

        {me && (
          <NavLink
            to="/account"
            onClick={() => setMobileOpen(false)}
            className={({ isActive }) => `mt-3 block rounded-md border px-3 py-2.5 ${isActive ? 'border-brand' : 'border-line hover:border-muted/50'}`}
          >
            <div className="flex items-center justify-between gap-2">
              <span className="truncate text-sm text-ink">{me.user.name}</span>
              <span className="shrink-0 rounded bg-surface-2 px-1.5 py-0.5 text-[0.625rem] font-semibold uppercase tracking-wider text-muted">
                {roleBadge}
              </span>
            </div>
            {org && <div className="mt-0.5 truncate text-[0.7rem] text-muted">{org.org.name}</div>}
            {adminUser ? (
              <div className="mt-0.5 text-xs text-muted">Provider, questions are free</div>
            ) : (
              <div className={`mt-0.5 text-xs ${me.credits.balance < me.prices.ask ? 'text-lv-yellow' : 'text-muted'}`}>
                <span className="font-mono tabular-nums">{me.credits.balance.toLocaleString('en-US')}</span> credits left
              </div>
            )}
          </NavLink>
        )}
      </aside>

      <main className="min-w-0 flex-1 px-4 py-6 sm:px-6 lg:py-8 xl:px-12">
        <div className="mx-auto w-full max-w-[100rem]">
          <Outlet />
        </div>
      </main>
    </div>
  )
}
