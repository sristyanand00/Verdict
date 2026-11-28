// Who is logged in, and their credits. Loaded once from GET /api/me, refreshed after every
// change (an ask uses credits) and cleared when the server says the login is no longer valid.

import { useCallback, useEffect, useState, type ReactNode } from 'react'
import { api, getToken, setToken } from './api'
import type { Me } from './types'
import { SessionCtx, type Session } from './useSession'

export function SessionProvider({ children }: { children: ReactNode }) {
  const [me, setMe] = useState<Me | null>(null)
  const [loading, setLoading] = useState(() => !!getToken())

  const refresh = useCallback(async () => {
    if (!getToken()) {
      setMe(null)
      return
    }
    try {
      setMe(await api.me())
    } catch {
      setMe(null)
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    if (getToken()) {
      api
        .me()
        .then((u) => {
          if (!cancelled) setMe(u)
        })
        .catch(() => {
          if (!cancelled) setMe(null)
        })
        .finally(() => {
          if (!cancelled) setLoading(false)
        })
    }
    const drop = () => setMe(null)
    const reload = () => void refresh()
    window.addEventListener('verdict:logout', drop)
    window.addEventListener('verdict:changed', reload)
    return () => {
      cancelled = true
      window.removeEventListener('verdict:logout', drop)
      window.removeEventListener('verdict:changed', reload)
    }
  }, [refresh])

  const value: Session = {
    me,
    loading,
    refresh,
    async login(email, password) {
      const r = await api.login(email, password)
      setToken(r.token)
      setMe(r.me)
    },
    async signup(name, email, password) {
      const r = await api.signup(name, email, password)
      setToken(r.token)
      setMe(r.me)
    },
    async logout() {
      await api.logout()
      setMe(null)
    },
  }

  return <SessionCtx.Provider value={value}>{children}</SessionCtx.Provider>
}
