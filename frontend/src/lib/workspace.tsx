// Holds the working state of long-running pages above the router (see useWorkspace.ts).
//
// - Every long request is started here, with its own AbortController. Leaving a page never
//   stops it; only Cancel, logging out or a 401 does.
// - Drafts and finished results are kept in sessionStorage per user, so a page refresh does
//   not lose them. A request cannot survive a refresh; it is shown as stopped, with a note.
// - On logout or a change of account, everything is stopped and forgotten.

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { api, ApiError, isAbort, notifyChanged } from './api'
import { describeError } from './errors'
import { replayOn } from './replay'
import { formatCell } from './format'
import type { AskResponse, ModelInfo, MonitorCadence, SavedItem, UploadResult } from './types'
import { useSession } from './useSession'
import {
  AREA_PATH,
  emptyWorkspace,
  WorkspaceCtx,
  type Area,
  type ReviewDraft,
  type TaskError,
  type TaskMeta,
  type Workspace,
  type WorkspaceApi,
} from './useWorkspace'

const STORE_PREFIX = 'verdict.workspace.'
const DATABASE_KEY = 'verdict.database'
const RELOADED = 'The page was reloaded while this was running, so it stopped.'
const STOPPED = 'Stopped.'

function running(): TaskMeta {
  return { status: 'running', startedAt: Date.now(), finishedAt: null, error: null, note: null }
}

function ended(meta: TaskMeta, status: 'done' | 'error' | 'cancelled', error: TaskError | null = null, note: string | null = null): TaskMeta {
  return { ...meta, status, finishedAt: Date.now(), error, note }
}

function toError(e: unknown, fallbackTitle?: string): TaskError {
  const d = describeError(e, fallbackTitle)
  return { ...d, status: e instanceof ApiError ? e.status : undefined }
}

// The user is on this page right now (the router uses the History API, so the address is current).
function onPage(area: Area): boolean {
  return window.location.pathname.startsWith(AREA_PATH[area])
}

// A page whose work finished while the user was elsewhere gets a mark in the sidebar.
function unreadIfAway(w: Workspace, area: Area): Area[] {
  return onPage(area) || w.unread.includes(area) ? w.unread : [...w.unread, area]
}

// ---- sessionStorage ---------------------------------------------------------------------

// A task that was running when the page was reloaded can no longer finish.
function settle<T extends TaskMeta>(t: T | null | undefined, note = RELOADED): T | null {
  if (!t) return null
  return t.status === 'running' ? { ...t, status: 'cancelled', finishedAt: Date.now(), note } : t
}

function settleAll<T extends TaskMeta>(m: Record<string, T> | undefined): Record<string, T> {
  const out: Record<string, T> = {}
  for (const [k, v] of Object.entries(m ?? {})) {
    const s = settle(v)
    if (s) out[k] = s
  }
  return out
}

function load(userId: string): Workspace {
  const base = emptyWorkspace()
  let raw: string | null = null
  try {
    raw = sessionStorage.getItem(STORE_PREFIX + userId)
  } catch {
    return base
  }
  if (!raw) return base
  try {
    const saved = JSON.parse(raw) as Partial<Workspace>
    if (!saved || typeof saved !== 'object') return base
    const ask = { ...base.ask, ...(saved.ask ?? {}) }
    const arena = { ...base.arena, ...(saved.arena ?? {}) }
    const knowledge = { ...base.knowledge, ...(saved.knowledge ?? {}) }
    return {
      ...base,
      ask: { ...ask, task: settle(ask.task), replay: null, thread: Array.isArray(ask.thread) ? ask.thread : [] },
      arena: { ...arena, task: settle(arena.task) },
      reviewDrafts: saved.reviewDrafts && typeof saved.reviewDrafts === 'object' ? saved.reviewDrafts : {},
      reviewRuns: settleAll(saved.reviewRuns),
      knowledge: { ...knowledge, rechecks: {} },
      upload: settle(saved.upload),
      unread: Array.isArray(saved.unread) ? saved.unread.filter((a): a is Area => a in AREA_PATH) : [],
    }
  } catch {
    return base
  }
}

// What is worth keeping across a refresh. Saved answers are always loaded fresh from the server.
function persistable(ws: Workspace, lite: boolean): Partial<Workspace> {
  return {
    ask: lite ? { ...ws.ask, thread: [], replay: null } : { ...ws.ask, replay: null },
    arena: lite && ws.arena.task ? { ...ws.arena, task: { ...ws.arena.task, result: null } } : ws.arena,
    reviewDrafts: ws.reviewDrafts,
    reviewRuns: lite ? {} : ws.reviewRuns,
    knowledge: { ...ws.knowledge, rechecks: {} },
    upload: ws.upload,
    unread: ws.unread,
  }
}

function save(userId: string, ws: Workspace) {
  const key = STORE_PREFIX + userId
  try {
    sessionStorage.setItem(key, JSON.stringify(persistable(ws, false)))
  } catch {
    // Too big for the browser's quota: keep only the drafts and small items.
    try {
      sessionStorage.setItem(key, JSON.stringify(persistable(ws, true)))
    } catch {
      try {
        sessionStorage.removeItem(key)
      } catch {
        // storage not available: nothing is kept across a refresh
      }
    }
  }
}

function forget(userId: string) {
  try {
    sessionStorage.removeItem(STORE_PREFIX + userId)
  } catch {
    // storage not available
  }
}

// ---- provider -------------------------------------------------------------------------

export function WorkspaceProvider({ children }: { children: ReactNode }) {
  const { me } = useSession()
  const userId = me?.user.id ?? null

  // The state belongs to one user. When the user changes, it is replaced during render.
  const [owner, setOwner] = useState<string | null>(null)
  const [ws, setWs] = useState<Workspace>(emptyWorkspace)
  if (userId !== owner) {
    setOwner(userId)
    setWs(userId ? load(userId) : emptyWorkspace())
  }

  // Requests in flight, by key. Never aborted on unmount, only on Cancel or logout.
  const controllers = useRef(new Map<string, AbortController>())
  // The user a request was started for; a late answer for another user is dropped.
  const ownerRef = useRef<string | null>(null)
  const previousUser = useRef<string | null>(null)

  // Logout, a 401 or another account: stop everything and forget the old user's state.
  // Safe under StrictMode: running this effect twice for the same user does nothing.
  useEffect(() => {
    const prev = previousUser.current
    if (prev && prev !== userId) {
      for (const c of controllers.current.values()) c.abort()
      controllers.current.clear()
      forget(prev)
    }
    previousUser.current = userId
    ownerRef.current = userId
  }, [userId])

  // The last committed state, for actions that need to read it (e.g. the thread a follow-up joins).
  const wsRef = useRef(ws)
  useEffect(() => {
    wsRef.current = ws
    if (owner) save(owner, ws)
  }, [owner, ws])

  // Starts a request under `key`. Returns null when one with the same key is already running.
  const begin = useCallback((key: string): { signal: AbortSignal; live: () => boolean; done: () => void } | null => {
    if (controllers.current.has(key)) return null
    const c = new AbortController()
    controllers.current.set(key, c)
    const forUser = ownerRef.current
    return {
      signal: c.signal,
      // false once the request was stopped or the user changed: its answer is then ignored
      live: () => !c.signal.aborted && ownerRef.current === forUser,
      done: () => {
        if (controllers.current.get(key) === c) controllers.current.delete(key)
      },
    }
  }, [])

  const stop = useCallback((key: string) => {
    controllers.current.get(key)?.abort()
  }, [])

  const markSeen = useCallback((area: Area) => {
    setWs((w) => (w.unread.includes(area) ? { ...w, unread: w.unread.filter((a) => a !== area) } : w))
  }, [])

  // ---- Ask ----

  const ask = useCallback(
    (question: string, databaseId: string, isFollowUp: boolean) => {
      const text = question.trim()
      if (!text) return
      const run = begin('ask')
      if (!run) return
      const now = wsRef.current.ask
      const last = now.thread[now.thread.length - 1]
      const launch = {
        // Always the 8-attempt check. Investigation mode is hidden, and a mode
        // kept in sessionStorage from an older session must not bring it back.
        mode: 'auto' as const,
        threadId: isFollowUp ? (last?.thread_id ?? last?.ask_id) : undefined,
        parentAskId: isFollowUp ? last?.ask_id : undefined,
      }
      setWs((w) => {
        return {
          ...w,
          ask: {
            ...w.ask,
            draft: isFollowUp ? w.ask.draft : text,
            followUp: isFollowUp ? '' : w.ask.followUp,
            thread: isFollowUp ? w.ask.thread : [],
            replay: null,
            task: {
              ...running(),
              question: text,
              databaseId,
              mode: launch.mode,
              isFollowUp,
              threadId: launch.threadId ?? null,
              stages: [],
              noCredits: null,
            },
          },
        }
      })
      void api
        .askStream(text, databaseId, {
          ...launch,
          signal: run.signal,
          onStage: (ev) => {
            if (!run.live()) return
            setWs((w) => (w.ask.task ? { ...w, ask: { ...w.ask, task: { ...w.ask.task, stages: [...w.ask.task.stages, ev] } } } : w))
          },
        })
        .then((res) => {
          if (!run.live()) return
          setWs((w) => {
            const task = w.ask.task ? { ...w.ask.task, ...ended(w.ask.task, 'done') } : null
            const replay = res.cache_hit && replayOn() ? { ask: res, followUp: isFollowUp } : null
            const thread = replay ? w.ask.thread : isFollowUp ? [...w.ask.thread, res] : [res]
            return { ...w, ask: { ...w.ask, task, thread, replay }, unread: unreadIfAway(w, 'ask') }
          })
        })
        .catch((e) => {
          const cancelled = isAbort(e) || run.signal.aborted
          if (!cancelled && !run.live()) return
          setWs((w) => {
            if (!w.ask.task) return w
            const noCredits = e instanceof ApiError && e.status === 402 ? e.message : null
            const task = cancelled
              ? { ...w.ask.task, ...ended(w.ask.task, 'cancelled', null, STOPPED) }
              : { ...w.ask.task, ...ended(w.ask.task, 'error', noCredits ? null : toError(e)), noCredits }
            return { ...w, ask: { ...w.ask, task }, unread: cancelled ? w.unread : unreadIfAway(w, 'ask') }
          })
        })
        .finally(() => {
          run.done()
          // the balance and the review count may have changed
          notifyChanged()
        })
    },
    [begin],
  )

  // ---- Model Arena ----

  const runArena = useCallback(
    (question: string, models: ModelInfo[], databaseId: string) => {
      const text = question.trim()
      if (!text || models.length === 0) return
      const run = begin('arena')
      if (!run) return
      setWs((w) => ({
        ...w,
        arena: { ...w.arena, question: text, task: { ...running(), question: text, databaseId, models, result: null } },
      }))
      void api
        .arenaRun(text, models.map((m) => m.id), databaseId, run.signal)
        .then((result) => {
          if (!run.live()) return
          setWs((w) =>
            w.arena.task
              ? { ...w, arena: { ...w.arena, task: { ...w.arena.task, ...ended(w.arena.task, 'done'), result } }, unread: unreadIfAway(w, 'arena') }
              : w,
          )
        })
        .catch((e) => {
          const cancelled = isAbort(e) || run.signal.aborted
          if (!cancelled && !run.live()) return
          setWs((w) => {
            if (!w.arena.task) return w
            const meta = cancelled
              ? ended(w.arena.task, 'cancelled', null, 'Stopped in this browser. The server may still finish the run, but its result is not shown.')
              : ended(w.arena.task, 'error', toError(e, 'Could not run the Arena'))
            return { ...w, arena: { ...w.arena, task: { ...w.arena.task, ...meta } }, unread: cancelled ? w.unread : unreadIfAway(w, 'arena') }
          })
        })
        .finally(() => {
          run.done()
          notifyChanged()
        })
    },
    [begin],
  )

  // ---- review SQL ----

  const runReviewSql = useCallback(
    (reviewId: string, sql: string, databaseId: string) => {
      const run = begin(`review:${reviewId}`)
      if (!run) return
      setWs((w) => ({ ...w, reviewRuns: { ...w.reviewRuns, [reviewId]: { ...running(), sql, databaseId, result: null } } }))
      const finish = (patch: (t: Workspace['reviewRuns'][string]) => Workspace['reviewRuns'][string], away: boolean) =>
        setWs((w) => {
          const t = w.reviewRuns[reviewId]
          if (!t) return w
          return { ...w, reviewRuns: { ...w.reviewRuns, [reviewId]: patch(t) }, unread: away ? unreadIfAway(w, 'review') : w.unread }
        })
      void api
        .runSql(sql, databaseId, run.signal)
        .then((result) => {
          if (run.live()) finish((t) => ({ ...t, ...ended(t, 'done'), result }), true)
        })
        .catch((e) => {
          const cancelled = isAbort(e) || run.signal.aborted
          if (!cancelled && !run.live()) return
          finish(
            (t) =>
              cancelled
                ? { ...t, ...ended(t, 'cancelled', null, STOPPED) }
                : {
                    ...t,
                    ...ended(t, 'error', toError(e, 'Could not run the SQL')),
                    result: { status: 'error', columns: [], rows: [], row_count: 0, truncated: false, error: e instanceof Error ? e.message : 'Failed', elapsed_ms: 0 },
                  },
            !cancelled,
          )
        })
        .finally(run.done)
    },
    [begin],
  )

  // ---- saved answers ----

  const loadSaved = useCallback(() => {
    api
      .saved()
      .then((items) => setWs((w) => ({ ...w, saved: { ...w.saved, items, loadError: null } })))
      .catch((e) => setWs((w) => ({ ...w, saved: { ...w.saved, loadError: e instanceof Error ? e.message : 'Could not load saved answers' } })))
  }, [])

  const savedCall = useCallback(
    (id: string, call: (signal: AbortSignal) => Promise<SavedItem>, fallback: string, charged: boolean) => {
      const run = begin(`saved:${id}`)
      if (!run) return
      setWs((w) => ({ ...w, saved: { ...w.saved, error: null, busy: { ...w.saved.busy, [id]: running() } } }))
      const drop = (w: Workspace) => {
        const busy = { ...w.saved.busy }
        delete busy[id]
        return busy
      }
      void call(run.signal)
        .then((item) => {
          if (!run.live()) return
          setWs((w) => ({
            ...w,
            saved: { ...w.saved, busy: drop(w), items: (w.saved.items ?? []).map((x) => (x.id === id ? item : x)) },
            unread: charged ? unreadIfAway(w, 'saved') : w.unread,
          }))
        })
        .catch((e) => {
          const cancelled = isAbort(e) || run.signal.aborted
          if (!cancelled && !run.live()) return
          setWs((w) => ({
            ...w,
            saved: { ...w.saved, busy: drop(w), error: cancelled ? null : e instanceof Error ? e.message : fallback },
          }))
        })
        .finally(() => {
          run.done()
          if (charged) notifyChanged()
        })
    },
    [begin],
  )

  const rerunSaved = useCallback(
    (id: string) => savedCall(id, (signal) => api.rerunSaved(id, signal), 'Could not run it again', true),
    [savedCall],
  )
  const scheduleSaved = useCallback(
    (id: string, cadence: MonitorCadence) =>
      savedCall(id, (signal) => api.scheduleSaved(id, cadence, signal), 'Could not update the monitor schedule', false),
    [savedCall],
  )

  const deleteSaved = useCallback((id: string) => {
    api
      .deleteSaved(id)
      .then(() => setWs((w) => ({ ...w, saved: { ...w.saved, items: (w.saved.items ?? []).filter((x) => x.id !== id) } })))
      .catch((e) => setWs((w) => ({ ...w, saved: { ...w.saved, error: e instanceof Error ? e.message : 'Could not delete it' } })))
  }, [])

  const checkDue = useCallback(() => {
    const run = begin('checkDue')
    if (!run) return
    setWs((w) => ({ ...w, saved: { ...w.saved, error: null, checkDue: { ...running(), message: null } } }))
    void api
      .checkDueMonitors(run.signal)
      .then((res) => {
        if (!run.live()) return
        const byId = new Map(res.items.map((x) => [x.id, x]))
        const message = `Checked ${res.checked} due monitor${res.checked === 1 ? '' : 's'}; ${res.anomalies} anomal${res.anomalies === 1 ? 'y' : 'ies'} flagged.`
        setWs((w) => ({
          ...w,
          saved: {
            ...w.saved,
            items: (w.saved.items ?? []).map((x) => byId.get(x.id) ?? x),
            checkDue: w.saved.checkDue ? { ...w.saved.checkDue, ...ended(w.saved.checkDue, 'done'), message } : null,
          },
          unread: unreadIfAway(w, 'saved'),
        }))
      })
      .catch((e) => {
        const cancelled = isAbort(e) || run.signal.aborted
        if (!cancelled && !run.live()) return
        setWs((w) => ({
          ...w,
          saved: {
            ...w.saved,
            checkDue: w.saved.checkDue
              ? { ...w.saved.checkDue, ...(cancelled ? ended(w.saved.checkDue, 'cancelled', null, STOPPED) : ended(w.saved.checkDue, 'error', toError(e))) }
              : null,
            error: cancelled ? null : e instanceof Error ? e.message : 'Could not check the scheduled monitors',
          },
        }))
      })
      .finally(() => {
        run.done()
        notifyChanged()
      })
  }, [begin])

  // ---- known numbers ----

  const recheckKnown = useCallback(
    (id: string, databaseId: string) => {
      const run = begin(`recheck:${id}`)
      if (!run) return
      setWs((w) => ({ ...w, knowledge: { ...w.knowledge, message: null, rechecks: { ...w.knowledge.rechecks, [id]: { ...running(), databaseId } } } }))
      const drop = (w: Workspace) => {
        const rechecks = { ...w.knowledge.rechecks }
        delete rechecks[id]
        return rechecks
      }
      void api
        .recheckKnown(id, run.signal)
        .then((r) => {
          if (!run.live()) return
          const message = r.changed
            ? { ok: false, text: `The number changed: saved ${formatCell(r.saved_value)}, now ${formatCell(r.value_now)}.` }
            : { ok: true, text: `Still the same: ${formatCell(r.value_now)}.` }
          setWs((w) => ({
            ...w,
            knowledge: { rechecks: drop(w), message, version: w.knowledge.version + 1 },
            unread: unreadIfAway(w, 'knowledge'),
          }))
        })
        .catch((e) => {
          const cancelled = isAbort(e) || run.signal.aborted
          if (!cancelled && !run.live()) return
          const d = describeError(e, 'Could not check it again')
          setWs((w) => ({
            ...w,
            knowledge: { ...w.knowledge, rechecks: drop(w), message: cancelled ? null : { ok: false, text: `${d.title}. ${d.text}` } },
          }))
        })
        .finally(run.done)
    },
    [begin],
  )

  // ---- uploads ----

  const uploadFile = useCallback(
    (file: File) => {
      const run = begin('upload')
      if (!run) return
      setWs((w) => ({ ...w, upload: { ...running(), fileName: file.name, message: null } }))
      void api
        .upload(file, run.signal)
        .then((r) => {
          if (!run.live()) return
          // The upload becomes the database in use, also when the Data page is not open.
          try {
            localStorage.setItem(DATABASE_KEY, r.id)
          } catch {
            // storage not available: the picker keeps its current choice
          }
          // carries the new database, so the picker can list and select it at once (lib/database.tsx)
          window.dispatchEvent(new CustomEvent<UploadResult>('verdict:databases', { detail: r }))
          const text = `Uploaded ${r.name}: ${r.tables_count} ${r.tables_count === 1 ? 'table' : 'tables'}. It is now the database in use.`
          setWs((w) => (w.upload ? { ...w, upload: { ...w.upload, ...ended(w.upload, 'done'), message: { ok: true, text } }, unread: unreadIfAway(w, 'data') } : w))
        })
        .catch((e) => {
          const cancelled = isAbort(e) || run.signal.aborted
          if (!cancelled && !run.live()) return
          const d = describeError(e, 'Could not upload the file')
          setWs((w) =>
            w.upload
              ? {
                  ...w,
                  upload: cancelled
                    ? { ...w.upload, ...ended(w.upload, 'cancelled', null, STOPPED), message: { ok: false, text: 'Upload stopped.' } }
                    : { ...w.upload, ...ended(w.upload, 'error', toError(e)), message: { ok: false, text: `${d.title}. ${d.text}` } },
                  unread: cancelled ? w.unread : unreadIfAway(w, 'data'),
                }
              : w,
          )
        })
        .finally(run.done)
    },
    [begin],
  )

  // ---- the value ----

  const value = useMemo<WorkspaceApi>(() => {
    const isRunning = (area: Area): boolean => {
      switch (area) {
        case 'ask':
          return ws.ask.task?.status === 'running'
        case 'arena':
          return ws.arena.task?.status === 'running'
        case 'review':
          return Object.values(ws.reviewRuns).some((t) => t.status === 'running')
        case 'saved':
          return Object.keys(ws.saved.busy).length > 0 || ws.saved.checkDue?.status === 'running'
        case 'data':
          return ws.upload?.status === 'running'
        case 'knowledge':
          return Object.keys(ws.knowledge.rechecks).length > 0
      }
    }
    const patchAsk = (patch: Partial<Workspace['ask']>) => setWs((w) => ({ ...w, ask: { ...w.ask, ...patch } }))
    return {
      ws,
      running: isRunning,
      markSeen,

      setAskDraft: (draft) => patchAsk({ draft }),
      setAskFollowUp: (followUp) => patchAsk({ followUp }),
      setAskMode: (mode) => patchAsk({ mode }),
      openThread: (thread: AskResponse[]) =>
        setWs((w) => (w.ask.task?.status === 'running' ? w : { ...w, ask: { ...w.ask, thread, task: null, replay: null } })),
      updateTurn: (turn) => setWs((w) => ({ ...w, ask: { ...w.ask, thread: w.ask.thread.map((t) => (t.ask_id === turn.ask_id ? turn : t)) } })),
      newThread: () =>
        setWs((w) => (w.ask.task?.status === 'running' ? w : { ...w, ask: { ...w.ask, thread: [], draft: '', followUp: '', task: null, replay: null } })),
      ask,
      finishReplay: () =>
        setWs((w) => {
          const r = w.ask.replay
          if (!r) return w
          return { ...w, ask: { ...w.ask, replay: null, thread: r.followUp ? [...w.ask.thread, r.ask] : [r.ask] } }
        }),
      cancelAsk: () => stop('ask'),

      setArenaQuestion: (question) => setWs((w) => ({ ...w, arena: { ...w.arena, question } })),
      setArenaPicked: (picked) => setWs((w) => ({ ...w, arena: { ...w.arena, picked } })),
      runArena,
      clearArenaResult: () => setWs((w) => (w.arena.task?.status === 'running' ? w : { ...w, arena: { ...w.arena, task: null } })),
      cancelArena: () => stop('arena'),

      setReviewDraft: (reviewId: string, patch: ReviewDraft) =>
        setWs((w) => ({ ...w, reviewDrafts: { ...w.reviewDrafts, [reviewId]: { ...w.reviewDrafts[reviewId], ...patch } } })),
      clearReview: (reviewId) =>
        setWs((w) => {
          const reviewDrafts = { ...w.reviewDrafts }
          const reviewRuns = { ...w.reviewRuns }
          delete reviewDrafts[reviewId]
          if (reviewRuns[reviewId]?.status !== 'running') delete reviewRuns[reviewId]
          return { ...w, reviewDrafts, reviewRuns }
        }),
      runReviewSql,
      clearReviewRun: (reviewId) =>
        setWs((w) => {
          if (!w.reviewRuns[reviewId] || w.reviewRuns[reviewId].status === 'running') return w
          const reviewRuns = { ...w.reviewRuns }
          delete reviewRuns[reviewId]
          return { ...w, reviewRuns }
        }),
      cancelReviewSql: (reviewId) => stop(`review:${reviewId}`),

      loadSaved,
      rerunSaved,
      scheduleSaved,
      deleteSaved,
      checkDue,
      cancelSaved: (id) => stop(`saved:${id}`),
      cancelCheckDue: () => stop('checkDue'),

      recheckKnown,
      cancelRecheck: (id) => stop(`recheck:${id}`),

      uploadFile,
      cancelUpload: () => stop('upload'),
    }
  }, [ws, markSeen, ask, runArena, runReviewSql, loadSaved, rerunSaved, scheduleSaved, deleteSaved, checkDue, recheckKnown, uploadFile, stop])

  return <WorkspaceCtx.Provider value={value}>{children}</WorkspaceCtx.Provider>
}
