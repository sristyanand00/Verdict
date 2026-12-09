// Organization settings (owners): members and their roles, API keys for /v1/verify, and the data
// policy of each database (which roles may read which tables and columns).

import { useCallback, useEffect, useState } from 'react'
import { api } from '../lib/api'
import { describeError } from '../lib/errors'
import { useDatabase } from '../lib/useDatabase'
import type { ApiKeyRow, Member, OrgInfo, OrgRole } from '../lib/types'

const ROLES: OrgRole[] = ['owner', 'approver', 'analyst', 'viewer']
const input = 'rounded-xl border border-line bg-surface px-3 py-2 text-sm text-ink focus:border-brand focus:outline-none'

export default function OrgSettings() {
  const [org, setOrg] = useState<OrgInfo | null>(null)
  const [error, setError] = useState<string | null>(null)
  useEffect(() => { api.org().then(setOrg).catch((e) => setError(describeError(e, 'Could not load the organization').text)) }, [])
  const owner = org?.permissions.includes('manage_members') ?? false

  return (
    <div className="mx-auto max-w-[72rem] space-y-8">
      <div>
        <h1 className="mb-1 text-3xl font-bold">Organization</h1>
        <p className="text-muted">{org ? `${org.org.name}. Your role: ${org.role}.` : 'Loading...'}</p>
      </div>
      {error && <p className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm">{error}</p>}
      {org && !owner && <p className="text-sm text-muted">Only an owner manages members, API keys and data policies.</p>}
      {owner && <Members />}
      {owner && <ApiKeys />}
      {owner && <Policy />}
    </div>
  )
}

function Members() {
  const [rows, setRows] = useState<Member[]>([])
  const [form, setForm] = useState({ name: '', email: '', password: '', role: 'analyst' as OrgRole })
  const [err, setErr] = useState<string | null>(null)
  const load = useCallback(() => { api.members().then(setRows).catch((e) => setErr(describeError(e, 'Could not load members').text)) }, [])
  useEffect(load, [load])

  async function act(p: Promise<unknown>) {
    setErr(null)
    try { await p; load() } catch (e) { setErr(describeError(e, 'Could not save').text) }
  }

  return (
    <section className="rounded-2xl border border-line bg-surface p-5">
      <h2 className="mb-3 text-lg font-semibold">Members and roles</h2>
      <table className="mb-4 w-full text-sm">
        <tbody>
          {rows.map((m) => (
            <tr key={m.id} className="border-b border-line last:border-b-0">
              <td className="py-2">{m.name}<div className="text-xs text-muted">{m.email}</div></td>
              <td>
                <select value={m.org_role} onChange={(e) => void act(api.changeMember(m.id, { role: e.target.value as OrgRole }))} className={input}>
                  {ROLES.map((r) => <option key={r}>{r}</option>)}
                </select>
              </td>
              <td className="text-right">
                <button onClick={() => void act(api.changeMember(m.id, { active: !m.active }))} className="rounded-full border border-line px-3 py-1 text-xs">
                  {m.active ? 'Turn off' : 'Turn on'}
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="flex flex-wrap gap-2">
        <input placeholder="Name" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} className={input} />
        <input placeholder="Email" value={form.email} onChange={(e) => setForm({ ...form, email: e.target.value })} className={input} />
        <input placeholder="First password" type="password" value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })} className={input} />
        <select value={form.role} onChange={(e) => setForm({ ...form, role: e.target.value as OrgRole })} className={input}>
          {ROLES.map((r) => <option key={r}>{r}</option>)}
        </select>
        <button onClick={() => void act(api.addMember(form).then(() => setForm({ name: '', email: '', password: '', role: 'analyst' })))}
          className="rounded-xl bg-accent px-4 py-2 text-sm font-bold text-on-accent">Add member</button>
      </div>
      {err && <p className="mt-2 text-sm text-lv-red">{err}</p>}
    </section>
  )
}

function ApiKeys() {
  const [rows, setRows] = useState<ApiKeyRow[]>([])
  const [name, setName] = useState('')
  const [role, setRole] = useState<OrgRole>('analyst')
  const [fresh, setFresh] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const load = useCallback(() => { api.apiKeys().then(setRows).catch((e) => setErr(describeError(e, 'Could not load keys').text)) }, [])
  useEffect(load, [load])

  async function create() {
    setErr(null)
    try {
      const made = await api.createApiKey(name || 'API key', role)
      setFresh(made.key ?? null)
      setName('')
      load()
    } catch (e) { setErr(describeError(e, 'Could not create the key').text) }
  }

  return (
    <section className="rounded-2xl border border-line bg-surface p-5">
      <h2 className="mb-1 text-lg font-semibold">API keys</h2>
      <p className="mb-3 text-sm text-muted">For other agents and apps calling POST /v1/verify. A key is at most an analyst: approvals need a person.</p>
      {fresh && <p className="mb-3 rounded-xl border border-lv-yellow/50 bg-lv-yellow-tint p-3 font-mono text-xs">Copy it now, it is shown once: {fresh}</p>}
      <ul className="mb-3 text-sm">
        {rows.map((k) => (
          <li key={k.id} className="flex items-center gap-3 border-b border-line py-2 last:border-b-0">
            <span>{k.name}</span><span className="font-mono text-xs text-muted">{k.prefix}...</span>
            <span className="text-xs text-muted">{k.revoked_at ? 'revoked' : k.last_used_at ? `last used ${k.last_used_at}` : 'never used'}</span>
            {!k.revoked_at && <button onClick={() => void api.revokeApiKey(k.id).then(load)} className="ml-auto rounded-full border border-lv-red/60 px-3 py-1 text-xs text-lv-red">Revoke</button>}
          </li>
        ))}
      </ul>
      <div className="flex flex-wrap gap-2">
        <input placeholder="Key name" value={name} onChange={(e) => setName(e.target.value)} className={input} />
        <select value={role} onChange={(e) => setRole(e.target.value as OrgRole)} className={input}>
          <option>analyst</option><option>viewer</option>
        </select>
        <button onClick={() => void create()} className="rounded-xl bg-accent px-4 py-2 text-sm font-bold text-on-accent">Create key</button>
      </div>
      {err && <p className="mt-2 text-sm text-lv-red">{err}</p>}
    </section>
  )
}

function Policy() {
  const { current } = useDatabase()
  const [text, setText] = useState('')
  const [custom, setCustom] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)

  useEffect(() => {
    if (!current) return
    api.policy(current.id).then((p) => { setText(JSON.stringify(p.policy, null, 2)); setCustom(p.custom) })
      .catch((e) => setMsg(describeError(e, 'Could not load the policy').text))
  }, [current])

  async function save() {
    if (!current) return
    setMsg(null)
    try {
      const p = await api.putPolicy(current.id, JSON.parse(text))
      setText(JSON.stringify(p.policy, null, 2))
      setCustom(true)
      setMsg('Saved. Answers cached under the old policy are no longer served.')
    } catch (e) {
      setMsg(e instanceof SyntaxError ? 'Not valid JSON.' : describeError(e, 'Could not save the policy').text)
    }
  }

  return (
    <section className="rounded-2xl border border-line bg-surface p-5">
      <h2 className="mb-1 text-lg font-semibold">Data policy: {current?.name ?? 'no database picked'}</h2>
      <p className="mb-3 text-sm text-muted">
        {custom ? 'A custom policy.' : 'The default: every table and column, for every role.'} Example:{' '}
        <span className="font-mono text-xs">{'{"tables": {"customers": {"restricted_columns": {"email": ["owner"]}}}, "max_rows": 1000}'}</span>
      </p>
      <textarea value={text} onChange={(e) => setText(e.target.value)} rows={12} className={`w-full font-mono text-xs ${input}`} />
      <button onClick={() => void save()} className="mt-3 rounded-xl bg-accent px-4 py-2 text-sm font-bold text-on-accent">Save policy</button>
      {msg && <p className="mt-2 text-sm">{msg}</p>}
    </section>
  )
}
