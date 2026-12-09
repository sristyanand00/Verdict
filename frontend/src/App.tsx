import type { ReactNode } from 'react'
import { BrowserRouter, Link, Navigate, Route, Routes, useLocation } from 'react-router-dom'
import { AppShell } from './components/AppShell'
import { DatabaseProvider } from './lib/database'
import { isPlatformAdmin, PERMS } from './lib/rbac'
import { SessionProvider } from './lib/session'
import { useSession } from './lib/useSession'
import { WorkspaceProvider } from './lib/workspace'
import Account from './screens/Account'
import Admin from './screens/Admin'
import Agents from './screens/Agents'
import Arena from './screens/Arena'
import Ask from './screens/Ask'
import AuditLog from './screens/AuditLog'
import Connections from './screens/Connections'
import Contracts from './screens/Contracts'
import Data from './screens/Data'
import History from './screens/History'
import Knowledge from './screens/Knowledge'
import Landing from './screens/Landing'
import Login, { SsoComplete } from './screens/Login'
import OrgSettings from './screens/OrgSettings'
import Performance from './screens/Performance'
import Profiles from './screens/Profiles'
import Review from './screens/Review'
import ReviewDetail from './screens/ReviewDetail'
import Saved from './screens/Saved'
import TrustCenter from './screens/TrustCenter'

// The working pages need a logged-in user; send everyone else to the login page.
function RequireLogin({ children }: { children: ReactNode }) {
  const { me, loading } = useSession()
  const location = useLocation()
  if (loading) return <p className="p-8 text-sm text-muted">Loading...</p>
  if (!me) return <Navigate to="/login" replace state={{ from: location.pathname + location.search }} />
  return <>{children}</>
}

// The provider panel needs platform role "admin".
function RequireAdmin({ children }: { children: ReactNode }) {
  const { me } = useSession()
  if (!isPlatformAdmin(me)) return <Navigate to="/ask" replace />
  return <>{children}</>
}

// Organization permission gate for bookmarked privileged routes.
function RequirePermission({ permission, children }: { permission: string; children: ReactNode }) {
  const { can, org } = useSession()
  if (org && !can(permission)) {
    return (
      <div className="mx-auto max-w-xl rounded-2xl border border-lv-red/40 bg-surface p-8">
        <div className="text-xs font-extrabold uppercase tracking-[0.14em] text-lv-red">403 · Access restricted</div>
        <h1 className="mt-2 text-2xl font-bold text-ink">Permission required</h1>
        <p className="mt-2 text-sm text-muted">
          Your current role (<span className="font-mono text-ink">{org.role}</span>) does not include <span className="font-mono text-ink">{permission}</span>.
        </p>
        <Link to="/ask" className="mt-5 inline-block rounded-lg bg-brand px-4 py-2 text-sm font-semibold text-on-brand">
          Back to Ask
        </Link>
      </div>
    )
  }
  return <>{children}</>
}

export default function App() {
  return (
    <SessionProvider>
      {/* above the router, so running work and drafts survive every page change */}
      <WorkspaceProvider>
      <BrowserRouter>
        <Routes>
          <Route path="/" element={<Landing />} />
          <Route path="/login" element={<Login mode="login" />} />
          <Route path="/login/sso" element={<SsoComplete />} />
          <Route path="/signup" element={<Login mode="signup" />} />
          <Route
            element={
              <RequireLogin>
                <DatabaseProvider>
                  <AppShell />
                </DatabaseProvider>
              </RequireLogin>
            }
          >
            <Route path="/ask" element={<Ask />} />
            <Route path="/history" element={<History />} />
            <Route path="/saved" element={<Saved />} />
            <Route path="/data" element={<Data />} />
            <Route path="/metrics" element={<Knowledge key="meanings" mode="meanings" />} />
            <Route path="/review" element={<Review />} />
            <Route path="/review/:id" element={<ReviewDetail />} />
            <Route path="/knowledge" element={<Knowledge key="learned" mode="learned" />} />
            <Route path="/contracts" element={<Contracts />} />
            <Route path="/trust" element={<TrustCenter />} />
            <Route
              path="/audit"
              element={
                <RequirePermission permission={PERMS.READ_AUDIT}>
                  <AuditLog />
                </RequirePermission>
              }
            />
            <Route path="/agents" element={<Agents />} />
            <Route path="/profiles" element={<Profiles />} />
            <Route path="/performance" element={<Performance />} />
            <Route
              path="/connections"
              element={
                <RequirePermission permission={PERMS.MANAGE_CONNECTIONS}>
                  <Connections />
                </RequirePermission>
              }
            />
            <Route path="/organization" element={<OrgSettings key="overview" section="overview" />} />
            <Route
              path="/organization/members"
              element={
                <RequirePermission permission={PERMS.MANAGE_MEMBERS}>
                  <OrgSettings key="members" section="members" />
                </RequirePermission>
              }
            />
            <Route
              path="/organization/api-keys"
              element={
                <RequirePermission permission={PERMS.MANAGE_KEYS}>
                  <OrgSettings key="keys" section="keys" />
                </RequirePermission>
              }
            />
            <Route
              path="/organization/policies"
              element={
                <RequirePermission permission={PERMS.MANAGE_POLICIES}>
                  <OrgSettings key="policies" section="policies" />
                </RequirePermission>
              }
            />
            <Route
              path="/arena"
              element={
                <RequireAdmin>
                  <Arena />
                </RequireAdmin>
              }
            />
            <Route path="/account" element={<Account key="account" />} />
            <Route path="/usage" element={<Account key="usage" />} />
            <Route
              path="/admin"
              element={
                <RequireAdmin>
                  <Admin />
                </RequireAdmin>
              }
            />
          </Route>
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </BrowserRouter>
      </WorkspaceProvider>
    </SessionProvider>
  )
}
