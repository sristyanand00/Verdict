// The working state of the pages that run long requests (Ask, Model Arena, review SQL,
// saved re-runs, uploads, known-number checks). It lives above the router, so a running
// request, its progress and its result survive moving between pages. See workspace.tsx.

import { createContext, useContext } from 'react'
import type {
  ArenaRunResponse,
  AskResponse,
  AskStageEvent,
  ModelInfo,
  SavedItem,
  SqlRunResult,
} from './types'

export type TaskStatus = 'idle' | 'running' | 'done' | 'error' | 'cancelled'

export type TaskError = { title: string; text: string; status?: number }

// What every task records. Elapsed time is always Date.now() - startedAt, so a timer
// never resets when a page is left and opened again.
export type TaskMeta = {
  status: TaskStatus
  startedAt: number | null
  finishedAt: number | null
  error: TaskError | null
  // a calm explanation, e.g. why a task stopped
  note: string | null
}

// The pages that can have work running in the background.
export type Area = 'ask' | 'arena' | 'review' | 'saved' | 'data' | 'knowledge'

export const AREA_PATH: Record<Area, string> = {
  ask: '/ask',
  arena: '/arena',
  review: '/review',
  saved: '/saved',
  data: '/data',
  knowledge: '/knowledge',
}

export type AskMode = 'auto' | 'investigation'

export type AskTask = TaskMeta & {
  question: string
  databaseId: string
  mode: AskMode
  isFollowUp: boolean
  threadId: string | null
  stages: AskStageEvent[]
  // set when the server answered 402
  noCredits: string | null
}

export type AskWorkspace = {
  draft: string
  followUp: string
  mode: AskMode
  // the questions of the open thread, oldest first
  thread: AskResponse[]
  task: AskTask | null
  // a cached answer waiting to be shown step by step (recordings, see Replay.tsx)
  replay: { ask: AskResponse; followUp: boolean } | null
}

export type ArenaTask = TaskMeta & {
  question: string
  databaseId: string
  models: ModelInfo[]
  result: ArenaRunResponse | null
}

export type ArenaWorkspace = {
  question: string
  // null until the page has picked its default models
  picked: string[] | null
  task: ArenaTask | null
}

// Unsaved edits on one review item. A field that is missing has not been edited.
export type ReviewDraft = {
  sql?: string
  note?: string
  meaningOn?: boolean
  term?: string
  definition?: string
  knownOn?: boolean
  knownName?: string
}

export type SqlRunTask = TaskMeta & { sql: string; databaseId: string; result: SqlRunResult | null }

export type SavedWorkspace = {
  items: SavedItem[] | null
  loadError: string | null
  // per saved answer: a running re-run or schedule change
  busy: Record<string, TaskMeta>
  checkDue: (TaskMeta & { message: string | null }) | null
  error: string | null
}

export type Message = { ok: boolean; text: string }

export type KnowledgeWorkspace = {
  // per known number: a running "Check again"
  rechecks: Record<string, TaskMeta & { databaseId: string }>
  message: Message | null
  // goes up when a check finished, so the page loads the knowledge again
  version: number
}

export type UploadTask = TaskMeta & { fileName: string; message: Message | null }

export type Workspace = {
  ask: AskWorkspace
  arena: ArenaWorkspace
  reviewDrafts: Record<string, ReviewDraft>
  reviewRuns: Record<string, SqlRunTask>
  saved: SavedWorkspace
  knowledge: KnowledgeWorkspace
  upload: UploadTask | null
  // pages whose work finished while the user was on another page
  unread: Area[]
}

export function emptyWorkspace(): Workspace {
  return {
    ask: { draft: '', followUp: '', mode: 'auto', thread: [], task: null, replay: null },
    arena: { question: '', picked: null, task: null },
    reviewDrafts: {},
    reviewRuns: {},
    saved: { items: null, loadError: null, busy: {}, checkDue: null, error: null },
    knowledge: { rechecks: {}, message: null, version: 0 },
    upload: null,
    unread: [],
  }
}

export type WorkspaceApi = {
  ws: Workspace
  // which pages have something running now
  running: (area: Area) => boolean
  markSeen: (area: Area) => void

  // Ask
  setAskDraft: (text: string) => void
  setAskFollowUp: (text: string) => void
  setAskMode: (mode: AskMode) => void
  openThread: (turns: AskResponse[]) => void
  updateTurn: (turn: AskResponse) => void
  newThread: () => void
  ask: (question: string, databaseId: string, isFollowUp: boolean) => void
  finishReplay: () => void
  cancelAsk: () => void

  // Model Arena
  setArenaQuestion: (text: string) => void
  setArenaPicked: (ids: string[]) => void
  runArena: (question: string, models: ModelInfo[], databaseId: string) => void
  clearArenaResult: () => void
  cancelArena: () => void

  // review items
  setReviewDraft: (reviewId: string, patch: ReviewDraft) => void
  clearReview: (reviewId: string) => void
  runReviewSql: (reviewId: string, sql: string, databaseId: string) => void
  clearReviewRun: (reviewId: string) => void
  cancelReviewSql: (reviewId: string) => void

  // saved answers and monitors
  loadSaved: () => void
  rerunSaved: (id: string) => void
  scheduleSaved: (id: string, cadence: SavedItem['cadence']) => void
  deleteSaved: (id: string) => void
  checkDue: () => void
  cancelSaved: (id: string) => void
  cancelCheckDue: () => void

  // known numbers
  recheckKnown: (id: string, databaseId: string) => void
  cancelRecheck: (id: string) => void

  // uploads
  uploadFile: (file: File) => void
  cancelUpload: () => void
}

export const WorkspaceCtx = createContext<WorkspaceApi | null>(null)

export function useWorkspace(): WorkspaceApi {
  const w = useContext(WorkspaceCtx)
  if (!w) throw new Error('useWorkspace must be used inside WorkspaceProvider')
  return w
}

// Seconds since a task started, for a timer that keeps running across pages.
export function elapsedSeconds(startedAt: number | null, now: number): number {
  if (startedAt === null) return 0
  return Math.max(0, Math.floor((now - startedAt) / 1000))
}
