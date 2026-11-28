// Whether a cached answer is shown with the step-by-step Replay (for recordings).
// Turned on with /ask?replay=1, off with /ask?replay=0. See components/Replay.tsx.

const KEY = 'verdict.replay'

export function replayOn(): boolean {
  try {
    return localStorage.getItem(KEY) === '1'
  } catch {
    return false
  }
}

export function setReplay(on: boolean) {
  try {
    if (on) localStorage.setItem(KEY, '1')
    else localStorage.removeItem(KEY)
  } catch {
    // storage not available: replay stays off
  }
}
