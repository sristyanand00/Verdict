import { createContext, useContext } from 'react'
import type { DatabaseInfo } from './types'

export type DatabaseState = {
  databases: DatabaseInfo[] | null
  current: DatabaseInfo | null
  error: string | null
  choose: (id: string) => void
  reload: () => Promise<void>
}

export const DatabaseCtx = createContext<DatabaseState | null>(null)

export function useDatabase(): DatabaseState {
  const s = useContext(DatabaseCtx)
  if (!s) throw new Error('useDatabase must be used inside DatabaseProvider')
  return s
}
