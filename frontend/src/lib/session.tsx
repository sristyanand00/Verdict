// Who is logged in, their credits, and their authoritative org role & permissions from GET /api/org.

import { useCallback, useEffect, useState, type ReactNode } from 'react'
import { api, getToken, setToken } from './api'
import { hasPermission } from './rbac'
import type { Me, OrgInfo } from './types'
import { SessionCtx, type Session } from './useSession'

export function SessionProvider({ children }: { children: ReactNode }) {
  const [me, setMe] = useState<Me | null>(null)
  const [org, setOrg] = useState<OrgInfo | null>(null)
  const [loading, setLoading] = useState(() => !!getToken())

  const loadSession = useCallback(async () => {
    if (!getToken()) {
      setMe(null)
      setOrg(null)
      return
    }
    try {
      const nextMe = await api.me()
      const nextOrg = await api.org().catch(() => null)
      setMe(nextMe)
      setOrg(nextOrg)
    } catch {
      setMe(null)
      setOrg(null)
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    if (getToken()) {
      Promise.all([api.me(), api.org().catch(() => null)])
        .then(([u, o]) => {
          if (!cancelled) {
            setMe(u)
            setOrg(o)
          }
        })
        .catch(() => {
          if (!cancelled) {
            setMe(null)
            setOrg(null)
          }
        })
        .finally(() => {
          if (!cancelled) setLoading(false)
        })
    }
    const drop = () => {
      setMe(null)
      setOrg(null)
    }
    const reload = () => void loadSession()
    window.addEventListener('verdict:logout', drop)
    window.addEventListener('verdict:changed', reload)
    return () => {
      cancelled = true
      window.removeEventListener('verdict:logout', drop)
      window.removeEventListener('verdict:changed', reload)
    }
  }, [loadSession])

  const value: Session = {
    me,
    org,
    loading,
    can: useCallback((permission: string) => hasPermission(org, me, permission), [org, me]),
    refresh: loadSession,
    async login(email, password) {
      const r = await api.login(email, password)
      setToken(r.token)
      setMe(r.me)
      setOrg(await api.org().catch(() => null))
    },
    async signup(name, email, password) {
      const r = await api.signup(name, email, password)
      setToken(r.token)
      setMe(r.me)
      setOrg(await api.org().catch(() => null))
    },
    async logout() {
      await api.logout()
      setMe(null)
      setOrg(null)
    },
  }

  return <SessionCtx.Provider value={value}>{children}</SessionCtx.Provider>
}
