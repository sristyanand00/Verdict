// The current time, refreshed every second while `active`. Used for timers that are
// computed from a task's startedAt, so they stay right after leaving and opening a page.

import { useEffect, useState } from 'react'

export function useNow(active: boolean, everyMs = 1000): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!active) return
    const t = window.setInterval(() => setNow(Date.now()), everyMs)
    return () => window.clearInterval(t)
  }, [active, everyMs])
  return now
}
