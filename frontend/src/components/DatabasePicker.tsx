// Database selector across preloaded databases, user/org uploads, and enterprise data connections.
// Supports uploading CSV, Excel (.xlsx/.xlsm), Parquet, and SQLite files when permitted.

import { useRef } from 'react'
import { PERMS } from '../lib/rbac'
import { useDatabase } from '../lib/useDatabase'
import { useNow } from '../lib/useNow'
import { useSession } from '../lib/useSession'
import { elapsedSeconds, useWorkspace } from '../lib/useWorkspace'
import type { DatabaseInfo } from '../lib/types'

const UPLOAD = '__upload__'
const RECENT_MS = 2 * 60 * 1000
export const UPLOAD_ACCEPT = '.csv,.xlsx,.xlsm,.parquet,.sqlite,.sqlite3,.db'

function engineTag(d: DatabaseInfo): string {
  if (d.source === 'connection') {
    const eng = d.engine === 'postgres' ? 'PostgreSQL' : d.engine ? d.engine[0].toUpperCase() + d.engine.slice(1) : 'Connection'
    return ` (${eng} connection)`
  }
  if (d.source === 'upload') return ' (upload)'
  return ''
}

export function DatabasePicker({ disabled = false, allowUpload = true }: { disabled?: boolean; allowUpload?: boolean }) {
  const { databases, current, error, choose } = useDatabase()
  const { can } = useSession()
  const w = useWorkspace()
  const input = useRef<HTMLInputElement>(null)
  const task = w.ws.upload
  const uploading = task?.status === 'running'
  const now = useNow(uploading || !!task?.finishedAt, uploading ? 1000 : 10000)
  const canUpload = allowUpload && can(PERMS.UPLOAD)

  function pick(file: File | undefined) {
    if (file) w.uploadFile(file)
    if (input.current) input.current.value = ''
  }

  if (error) return <span className="text-xs text-lv-red">Databases: {error}</span>
  if (!databases) return <span className="text-xs text-muted">Loading databases...</span>

  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
      <label className="flex min-w-0 items-center gap-2 text-xs text-muted">
        Database
        <select
          value={current?.id ?? ''}
          disabled={disabled || uploading}
          onChange={(e) => {
            if (e.target.value === UPLOAD) input.current?.click()
            else choose(e.target.value)
          }}
          className="max-w-[24rem] truncate rounded-md border border-line bg-surface px-2.5 py-1.5 text-sm text-ink focus:border-brand focus:outline-none disabled:opacity-60"
        >
          {!current && <option value="">{databases.length ? 'Pick a database' : 'No databases yet'}</option>}
          {databases.map((d) => (
            <option key={d.id} value={d.id} disabled={!d.available}>
              {d.name}
              {engineTag(d)}
              {d.available ? '' : ' (unavailable)'}
            </option>
          ))}
          {canUpload && (
            <>
              <option disabled value="__sep__">
                ──────────
              </option>
              <option value={UPLOAD}>+ Upload CSV, Excel, Parquet, or SQLite</option>
            </>
          )}
        </select>
      </label>
      {canUpload && (
        <input ref={input} type="file" accept={UPLOAD_ACCEPT} className="hidden" onChange={(e) => pick(e.target.files?.[0])} />
      )}
      {canUpload && uploading && (
        <span className="flex items-center gap-2 text-xs text-muted">
          Uploading and indexing {task?.fileName}... {elapsedSeconds(task?.startedAt ?? null, now)} s
          <button type="button" onClick={w.cancelUpload} className="rounded border border-line px-2 py-0.5 hover:border-lv-red hover:text-lv-red">
            Cancel
          </button>
        </span>
      )}
      {canUpload && !uploading && task?.message && task.finishedAt !== null && now - task.finishedAt < RECENT_MS && (
        <span className={`text-xs ${task.message.ok ? 'text-lv-green' : 'text-lv-red'}`}>{task.message.text}</span>
      )}
      {!uploading && current?.description && (
        <span className="hidden max-w-[28rem] truncate text-xs text-muted lg:inline">{current.description}</span>
      )}
    </div>
  )
}
