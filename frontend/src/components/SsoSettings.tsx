// Organization > Members: the "Single sign-on" card (owners only).
// Verified email domains (DNS TXT proof), who joins automatically and with which role,
// "require SSO", and invites for people outside the verified domains.

import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { api } from '../lib/api'
import { describeError } from '../lib/errors'
import { formatDate } from '../lib/format'
import type { OrgInvite, OrgRole, OrgSsoInfo, OrgSsoSettings } from '../lib/types'

const inputCls =
  'rounded-lg border border-line bg-bg px-3 py-2 text-sm text-ink placeholder:text-muted/50 focus:border-brand focus:outline-none'
const INVITE_ROLES: OrgRole[] = ['viewer', 'analyst', 'approver', 'owner']

export function SsoSettings() {
  const [info, setInfo] = useState<OrgSsoInfo | null>(null)
  const [invites, setInvites] = useState<OrgInvite[]>([])
  const [domain, setDomain] = useState('')
  const [invite, setInvite] = useState({ email: '', role: 'analyst' as OrgRole })
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(() => {
    Promise.all([api.orgSso(), api.invites()])
      .then(([i, inv]) => {
        setInfo(i)
        setInvites(inv)
      })
      .catch((e) => setErr(describeError(e, 'Could not load single sign-on settings').text))
  }, [])
  useEffect(load, [load])

  async function run(p: Promise<unknown>, fallback: string) {
    setErr(null)
    setBusy(true)
    try {
      await p
      load()
    } catch (e) {
      setErr(describeError(e, fallback).text)
    } finally {
      setBusy(false)
    }
  }

  function save(change: Partial<OrgSsoSettings>) {
    if (!info) return
    void run(api.putOrgSso({ ...info.settings, ...change }), 'Could not save the settings')
  }

  function onAddDomain(e: FormEvent) {
    e.preventDefault()
    void run(api.addSsoDomain(domain).then(() => setDomain('')), 'Could not add the domain')
  }

  function onInvite(e: FormEvent) {
    e.preventDefault()
    void run(api.createInvite(invite.email, invite.role).then(() => setInvite({ email: '', role: 'analyst' })), 'Could not create the invite')
  }

  const s = info?.settings
  const noProviders = info !== null && info.providers.length === 0
  const openInvites = invites.filter((i) => !i.accepted_at && !i.revoked_at)

  return (
    <section className="rounded-2xl border border-line bg-surface p-6">
      <h2 className="text-lg font-semibold">Single sign-on</h2>
      <p className="mt-1 text-xs text-muted">
        {noProviders
          ? 'No sign-in provider is set up on this server yet (see DEPLOYMENT.md, "Single sign-on").'
          : `People sign in with ${info?.providers.map((p) => p.label).join(' or ') ?? '...'}. Someone whose email matches an existing account is linked to it; anyone else needs an invite or a verified domain.`}
      </p>
      {err && <p className="mt-3 text-sm text-lv-red">{err}</p>}

      <h3 className="mt-5 text-sm font-semibold">Verified email domains</h3>
      <p className="mt-1 text-xs text-muted">
        Prove your organization owns a domain by adding the TXT record shown, then press Verify. A domain is verified for one organization only.
      </p>
      <ul className="mt-3 space-y-2 text-sm">
        {info?.domains.map((d) => (
          <li key={d.id} className="rounded-lg border border-line p-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-mono">{d.domain}</span>
              <span className="flex items-center gap-2 text-xs">
                {d.verified ? (
                  <span className="text-lv-green">Verified {d.verified_at ? formatDate(d.verified_at) : ''}</span>
                ) : (
                  <button type="button" disabled={busy} onClick={() => void run(api.verifySsoDomain(d.id), 'Not verified yet')}
                    className="rounded-md border border-line px-2.5 py-1 hover:text-ink disabled:opacity-50">
                    Verify
                  </button>
                )}
                <button type="button" disabled={busy} onClick={() => void run(api.deleteSsoDomain(d.id), 'Could not remove the domain')}
                  className="rounded-md border border-line px-2.5 py-1 text-lv-red disabled:opacity-50">
                  Remove
                </button>
              </span>
            </div>
            {!d.verified && (
              <p className="mt-2 break-all text-xs text-muted">
                TXT record <span className="font-mono text-ink">{d.txt_name}</span> with value{' '}
                <span className="font-mono text-ink">{d.txt_value}</span>
              </p>
            )}
          </li>
        ))}
      </ul>
      <form onSubmit={onAddDomain} className="mt-3 flex flex-wrap gap-2">
        <input className={inputCls} placeholder="example.com" value={domain} onChange={(e) => setDomain(e.target.value)} required />
        <button type="submit" disabled={busy} className="rounded-lg border border-line px-3 py-2 text-sm font-medium disabled:opacity-50">
          Add domain
        </button>
      </form>

      {s && (
        <div className="mt-5 space-y-3 text-sm">
          <label className="flex flex-wrap items-center gap-2">
            <span>People from verified domains</span>
            <select
              className={inputCls}
              value={s.auto_join_role ?? ''}
              disabled={busy}
              onChange={(e) => save({ auto_join_role: (e.target.value || null) as OrgSsoSettings['auto_join_role'] })}
            >
              <option value="">need an invite</option>
              <option value="viewer">join automatically as viewer</option>
              <option value="analyst">join automatically as analyst</option>
            </select>
          </label>
          <label className="flex items-center gap-2">
            <input type="checkbox" checked={s.require_sso} disabled={busy || (noProviders && !s.require_sso)}
              onChange={(e) => save({ require_sso: e.target.checked })} />
            Require single sign-on for members (password login is turned off for them)
          </label>
          {s.require_sso && (
            <label className="ml-6 flex items-center gap-2">
              <input type="checkbox" checked={s.owner_password_fallback} disabled={busy}
                onChange={(e) => save({ owner_password_fallback: e.target.checked })} />
              Owners keep their password as a break-glass login
            </label>
          )}
        </div>
      )}

      <h3 className="mt-6 text-sm font-semibold">Invites</h3>
      <p className="mt-1 text-xs text-muted">An invited person joins with the role you choose the first time they sign in with single sign-on. Invites last 7 days.</p>
      <ul className="mt-3 space-y-1 text-sm">
        {openInvites.map((i) => (
          <li key={i.id} className="flex flex-wrap items-center justify-between gap-2">
            <span>
              {i.email} · {i.org_role} · until {formatDate(i.expires_at)}
            </span>
            <button type="button" disabled={busy} onClick={() => void run(api.revokeInvite(i.id), 'Could not revoke the invite')}
              className="rounded-md border border-line px-2.5 py-1 text-xs text-lv-red disabled:opacity-50">
              Revoke
            </button>
          </li>
        ))}
      </ul>
      <form onSubmit={onInvite} className="mt-3 flex flex-wrap gap-2">
        <input className={inputCls} type="email" placeholder="person@example.com" value={invite.email}
          onChange={(e) => setInvite({ ...invite, email: e.target.value })} required />
        <select className={inputCls} value={invite.role} onChange={(e) => setInvite({ ...invite, role: e.target.value as OrgRole })}>
          {INVITE_ROLES.map((r) => (
            <option key={r} value={r}>
              {r}
            </option>
          ))}
        </select>
        <button type="submit" disabled={busy} className="rounded-lg border border-line px-3 py-2 text-sm font-medium disabled:opacity-50">
          Invite
        </button>
      </form>
    </section>
  )
}
