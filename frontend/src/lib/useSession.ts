import { createContext, useContext } from 'react'
import type { Me, OrgInfo } from './types'

export type Session = {
  me: Me | null
  org: OrgInfo | null
  loading: boolean
  can: (permission: string) => boolean
  login: (email: string, password: string) => Promise<void>
  signup: (name: string, email: string, password: string) => Promise<void>
  logout: () => Promise<void>
  refresh: () => Promise<void>
}

export const SessionCtx = createContext<Session | null>(null)

export function useSession(): Session {
  const s = useContext(SessionCtx)
  if (!s) throw new Error('useSession must be used inside SessionProvider')
  return s
}
