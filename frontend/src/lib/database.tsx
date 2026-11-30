// Which database the analyst is working on. The list comes from GET /api/databases (never hard-coded).
// The choice is kept in localStorage. Without a saved choice, the server's default
// (GET /api/settings) is used, or else the first database that is available.

import { useCallback, useEffect, useState, type ReactNode } from 'react'
import { api } from './api'
import type { DatabaseInfo } from './types'
import { DatabaseCtx } from './useDatabase'

const KEY = 'verdict.database'

async function fetchDatabasesAndSelection(): Promise<{
  list: DatabaseInfo[]
  nextId: string | null
}> {
  const list = await api.databases()
  const usable = (id: string | null) => !!id && list.some((d) => d.id === id && d.available)
  const saved = localStorage.getItem(KEY)
  if (usable(saved)) {
    return { list, nextId: saved }
  }
  const fallback = await api
    .settings()
    .then((s) => s.database_id)
    .catch(() => null)
  const nextId = usable(fallback) ? fallback : (list.find((d) => d.available)?.id ?? null)
  return { list, nextId }
}

export function DatabaseProvider({ children }: { children: ReactNode }) {
  const [databases, setDatabases] = useState<DatabaseInfo[] | null>(null)
  const [currentId, setCurrentId] = useState<string | null>(() => localStorage.getItem(KEY))
  const [error, setError] = useState<string | null>(null)

  const reload = useCallback(async () => {
    try {
      const { list, nextId } = await fetchDatabasesAndSelection()
      setDatabases(list)
      setError(null)
      setCurrentId(nextId)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not load the databases')
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    fetchDatabasesAndSelection()
      .then(({ list, nextId }) => {
        if (cancelled) return
        setDatabases(list)
        setError(null)
        setCurrentId(nextId)
      })
      .catch((e) => {
        if (!cancelled) setError(e instanceof Error ? e.message : 'Could not load the databases')
      })
    // An upload finished (possibly while another page was open). List and select the new database
    // at once, so the next question goes to it, then load the full list again in the background.
    const onUploaded = (e: Event) => {
      const up = (e as CustomEvent<DatabaseInfo | undefined>).detail
      if (up && up.id) {
        const entry: DatabaseInfo = {
          id: up.id,
          name: up.name,
          description: up.description ?? '',
          source: 'upload',
          available: true,
          tables_count: up.tables_count,
          knowledge_editable: up.knowledge_editable ?? true,
        }
        setDatabases((list) => (list && !list.some((d) => d.id === up.id) ? [...list, entry] : list))
        localStorage.setItem(KEY, up.id)
        setCurrentId(up.id)
      }
      void reload()
    }
    window.addEventListener('verdict:databases', onUploaded)
    return () => {
      cancelled = true
      window.removeEventListener('verdict:databases', onUploaded)
    }
  }, [reload])

  const choose = useCallback((id: string) => {
    localStorage.setItem(KEY, id)
    setCurrentId(id)
  }, [])

  const current = databases?.find((d) => d.id === currentId) ?? null

  return <DatabaseCtx.Provider value={{ databases, current, error, choose, reload }}>{children}</DatabaseCtx.Provider>
}
