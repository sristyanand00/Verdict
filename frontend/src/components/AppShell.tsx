// Global layout for the working pages: a left sidebar with one flat list of pages,
// the open review count, the current database and model, and the logged-in account with
// its credits. The provider (role "admin") also sees the Model Arena and Accounts pages.

import { useEffect, useState } from 'react'
import { NavLink, Outlet, useLocation } from 'react-router-dom'
import { api } from '../lib/api'
import { useDatabase } from '../lib/useDatabase'
import { useSession } from '../lib/useSession'
import { AREA_PATH, useWorkspace, type Area } from '../lib/useWorkspace'
import type { HealthStatus } from '../lib/types'
import { Logo } from './Logo'

const PAGES: { to: string; label: string }[] = [
  { to: '/ask', label: 'Ask' },
  { to: '/history', label: 'History' },
  { to: '/saved', label: 'Saved' },
  { to: '/data', label: 'Data' },
  { to: '/metrics', label: 'Metrics' },
  { to: '/review', label: 'Review queue' },
  { to: '/knowledge', label: 'Knowledge' },
  { to: '/contracts', label: 'Contracts' },
  { to: '/trust', label: 'Trust Center' },
  { to: '/performance', label: 'Model performance' },
  { to: '/organization', label: 'Organization' },
]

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
  `flex items-center justify-between rounded-md px-3 py-2 text-sm ${isActive ? 'bg-brand text-on-brand' : 'text-muted hover:bg-surface-2 hover:text-ink'}`

export function AppShell() {
  const { me } = useSession()
  const { current, databases } = useDatabase()
  const [reviewCount, setReviewCount] = useState<number | null>(null)
  const [modelLabel, setModelLabel] = useState<string | null>(null)
  const [health, setHealth] = useState<HealthStatus | null>(null)
  const { markSeen } = useWorkspace()
  const { pathname } = useLocation()

  // Opening a page clears its "finished" mark.
  useEffect(() => {
    const area = areaOf(pathname)
    if (area) markSeen(area)
  }, [pathname, markSeen])

  // the model the server uses for Ask (GET /api/settings), refreshed when settings change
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

  return (
    <div className="flex min-h-screen">
      <aside className="sticky top-0 flex h-screen w-56 shrink-0 flex-col border-r border-line bg-surface px-3 py-5">
        <div className="px-2">
          <Logo />
        </div>
        <nav className="mt-8 flex flex-col gap-0.5">
          {PAGES.map((p) => (
            <NavLink key={p.to} to={p.to} className={linkClass}>
              {p.label}
              <Activity area={areaOf(p.to)} />
              {p.to === '/review' && reviewCount !== null && reviewCount > 0 && (
                <span className="rounded-full bg-accent px-1.5 text-[0.6875rem] font-bold text-on-accent">{reviewCount}</span>
              )}
            </NavLink>
          ))}
          {me?.user.role === 'admin' && (
            <>
              <div className="mx-3 my-3 h-px bg-line" />
              <NavLink to="/arena" className={linkClass}>
                Model Arena
                <Activity area="arena" />
              </NavLink>
              <NavLink to="/admin" className={linkClass}>
                Accounts
              </NavLink>
            </>
          )}
        </nav>
        <div className="flex-1" />
        <div className="px-3 text-xs text-muted">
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
              <span>
                {Object.values(health.databases).filter(Boolean).length} DBs |{' '}
                {Object.values(health.models).some(Boolean) ? 'Model online' : 'Model offline'}
                {health.trust_rules ? ` | ${health.trust_rules}` : ''}
              </span>
            </div>
          )}
        </div>
        {me && (
          <NavLink to="/account" className={({ isActive }) => `mt-4 block rounded-md border px-3 py-2.5 ${isActive ? 'border-brand' : 'border-line hover:border-muted/50'}`}>
            <div className="truncate text-sm text-ink">{me.user.name}</div>
            {me.user.role === 'admin' ? (
              <div className="mt-0.5 text-xs text-muted">Provider, questions are free</div>
            ) : (
              <div className={`mt-0.5 text-xs ${me.credits.balance < me.prices.ask ? 'text-lv-yellow' : 'text-muted'}`}>
                <span className="font-mono tabular-nums">{me.credits.balance.toLocaleString('en-US')}</span> credits left
              </div>
            )}
          </NavLink>
        )}
      </aside>
      <main className="min-w-0 flex-1 px-6 py-8 xl:px-12">
        <div className="mx-auto w-full max-w-[100rem]">
          <Outlet />
        </div>
      </main>
    </div>
  )
}
