// Log in and sign up. One page, two modes (/login and /signup), plus /login/sso where
// single sign-on comes back. After logging in the user goes back to the page they tried
// to open, or to Ask.

import { useEffect, useRef, useState, type FormEvent, type InputHTMLAttributes } from 'react'
import { Link, Navigate, useLocation, useNavigate } from 'react-router-dom'
import { Logo } from '../components/Logo'
import { api, setToken } from '../lib/api'
import { ssoErrorMessage } from '../lib/sso'
import type { SsoProvider } from '../lib/types'
import { useSession } from '../lib/useSession'

export default function Login({ mode }: { mode: 'login' | 'signup' }) {
  const { me, login, signup } = useSession()
  const navigate = useNavigate()
  const location = useLocation()
  const from = (location.state as { from?: string } | null)?.from ?? '/ask'

  const [name, setName] = useState('')
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [providers, setProviders] = useState<SsoProvider[]>([])
  const ssoError = ssoErrorMessage(new URLSearchParams(location.search).get('sso_error'))

  useEffect(() => {
    if (mode !== 'login') return
    const ctrl = new AbortController()
    api
      .ssoProviders(ctrl.signal)
      .then((r) => setProviders(r.providers))
      .catch(() => setProviders([]))
    return () => ctrl.abort()
  }, [mode])

  if (me) return <Navigate to={from} replace />

  const signingUp = mode === 'signup'

  async function onSubmit(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError(null)
    try {
      if (signingUp) await signup(name, email, password)
      else await login(email, password)
      navigate(from, { replace: true })
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not reach the server.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center px-6">
      <div className="w-full max-w-sm">
        <Logo />
        <h1 className="mt-10 text-2xl font-semibold">{signingUp ? 'Create your account' : 'Log in'}</h1>
        <p className="mt-1 text-sm text-muted">
          {signingUp ? 'Each question you ask uses credits from your account.' : 'Use the account your provider gave you, or create one.'}
        </p>

        {ssoError && <p className="mt-6 rounded-md border border-lv-red/50 bg-lv-red-tint p-3 text-sm text-lv-red">{ssoError}</p>}

        {!signingUp && <SsoButtons providers={providers} />}

        <form onSubmit={onSubmit} className="mt-8 flex flex-col gap-4">
          {signingUp && <Field label="Name" value={name} onChange={setName} autoComplete="name" required />}
          <Field label="Email" type="email" value={email} onChange={setEmail} autoComplete="email" required />
          <Field
            label="Password"
            type={showPassword ? 'text' : 'password'}
            value={password}
            onChange={setPassword}
            autoComplete={signingUp ? 'new-password' : 'current-password'}
            minLength={signingUp ? 8 : undefined}
            required
          />
          <label className="-mt-2 flex items-center gap-2 text-sm text-muted">
            <input type="checkbox" checked={showPassword} onChange={(e) => setShowPassword(e.target.checked)} />
            Show password
          </label>
          {error && <p className="text-sm text-lv-red">{error}</p>}
          <button type="submit" disabled={busy} className="mt-2 rounded-md bg-brand px-4 py-2.5 text-sm font-semibold text-on-brand disabled:opacity-50">
            {busy ? 'Please wait...' : signingUp ? 'Create account' : 'Log in'}
          </button>
        </form>

        <p className="mt-6 text-sm text-muted">
          {signingUp ? (
            <>Already have an account? <Link to="/login" state={location.state} className="text-brand-text hover:underline">Log in</Link></>
          ) : (
            <>New here? <Link to="/signup" state={location.state} className="text-brand-text hover:underline">Create an account</Link></>
          )}
        </p>

      </div>
    </div>
  )
}

// "Continue with <provider>": a full page load to the server, which redirects to the provider.
export function SsoButtons({ providers }: { providers: SsoProvider[] }) {
  if (providers.length === 0) return null
  return (
    <div className="mt-8 flex flex-col gap-3">
      {providers.map((p) => (
        <a
          key={p.id}
          href={api.ssoStartUrl(p.id)}
          className="rounded-md border border-line bg-surface px-4 py-2.5 text-center text-sm font-semibold text-ink hover:border-brand"
        >
          Continue with {p.label}
        </a>
      ))}
      <div className="flex items-center gap-3 text-xs text-muted">
        <span className="h-px flex-1 bg-line" />
        or with your password
        <span className="h-px flex-1 bg-line" />
      </div>
    </div>
  )
}

// /login/sso#code=...: trade the one-time code for a session. The code is in the
// fragment, so it never reached a server log; it is removed from the address bar first.
export function SsoComplete() {
  const { refresh } = useSession()
  const navigate = useNavigate()
  const [error, setError] = useState<string | null>(null)
  const started = useRef(false)

  useEffect(() => {
    if (started.current) return
    started.current = true
    const code = new URLSearchParams(window.location.hash.replace(/^#/, '')).get('code')
    window.history.replaceState(null, '', window.location.pathname)
    if (!code) {
      navigate('/login?sso_error=invalid_state', { replace: true })
      return
    }
    api
      .ssoExchange(code)
      .then(async (r) => {
        setToken(r.token)
        await refresh()
        navigate('/ask', { replace: true })
      })
      .catch((e) => setError(e instanceof Error ? e.message : 'Could not reach the server.'))
  }, [navigate, refresh])

  return (
    <div className="flex min-h-screen items-center justify-center px-6">
      <div className="w-full max-w-sm">
        <Logo />
        <h1 className="mt-10 text-2xl font-semibold">Signing you in...</h1>
        {error && (
          <p className="mt-4 text-sm text-lv-red">
            {error} <Link to="/login" className="text-brand-text hover:underline">Back to log in</Link>
          </p>
        )}
      </div>
    </div>
  )
}

function Field({
  label,
  value,
  onChange,
  ...rest
}: { label: string; value: string; onChange: (v: string) => void } & Omit<InputHTMLAttributes<HTMLInputElement>, 'value' | 'onChange'>) {
  return (
    <label className="flex flex-col gap-1.5 text-sm">
      <span className="text-muted">{label}</span>
      <input
        {...rest}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className="rounded-md border border-line bg-surface px-3 py-2 text-ink focus:border-brand focus:outline-none"
      />
    </label>
  )
}
