// A select for the current database. Databases whose file is not on the server are shown but cannot be picked.
// The last option uploads a SQLite file. The upload runs in the workspace (lib/workspace.tsx), so it
// survives leaving the page; when it succeeds the new database becomes the one in use, with no reload.

import { useRef } from 'react'
import { useDatabase } from '../lib/useDatabase'
import { useNow } from '../lib/useNow'
import { elapsedSeconds, useWorkspace } from '../lib/useWorkspace'

const UPLOAD = '__upload__'
// how long the upload's result stays next to the picker
const RECENT_MS = 2 * 60 * 1000
export const SQLITE_ACCEPT = '.sqlite,.sqlite3,.db'

export function DatabasePicker({ disabled = false, allowUpload = true }: { disabled?: boolean; allowUpload?: boolean }) {
  const { databases, current, error, choose } = useDatabase()
  const w = useWorkspace()
  const input = useRef<HTMLInputElement>(null)
  const task = w.ws.upload
  const uploading = task?.status === 'running'
  // every second while uploading (the timer); every 10 s afterwards, to hide the result message
  const now = useNow(uploading || !!task?.finishedAt, uploading ? 1000 : 10000)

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
          className="max-w-[22rem] truncate rounded-md border border-line bg-surface px-2.5 py-1.5 text-sm text-ink focus:border-brand focus:outline-none disabled:opacity-60"
        >
          {!current && <option value="">{databases.length ? 'Pick a database' : 'No databases yet'}</option>}
          {databases.map((d) => (
            <option key={d.id} value={d.id} disabled={!d.available}>
              {d.name}
              {d.source === 'upload' ? ' (your upload)' : ''}
              {d.available ? '' : ' (not available)'}
            </option>
          ))}
          {allowUpload && (
            <>
              <option disabled value="__sep__">──────────</option>
              <option value={UPLOAD}>+ Upload SQLite database</option>
            </>
          )}
        </select>
      </label>
      {allowUpload && (
        <input ref={input} type="file" accept={SQLITE_ACCEPT} className="hidden" onChange={(e) => pick(e.target.files?.[0])} />
      )}
      {allowUpload && uploading && (
        <span className="flex items-center gap-2 text-xs text-muted">
          Uploading and checking {task?.fileName}... {elapsedSeconds(task?.startedAt ?? null, now)} s
          <button type="button" onClick={w.cancelUpload} className="rounded border border-line px-2 py-0.5 hover:border-lv-red hover:text-lv-red">
            Cancel
          </button>
        </span>
      )}
      {allowUpload && !uploading && task?.message && task.finishedAt !== null && now - task.finishedAt < RECENT_MS && (
        <span className={`text-xs ${task.message.ok ? 'text-lv-green' : 'text-lv-red'}`}>{task.message.text}</span>
      )}
      {!uploading && current?.description && <span className="hidden max-w-[28rem] truncate text-xs text-muted lg:inline">{current.description}</span>}
    </div>
  )
}
