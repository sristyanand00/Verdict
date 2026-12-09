import assert from 'node:assert/strict'
import React from 'react'
import { after, before, describe, it } from 'node:test'
import {
  buildMe,
  buildOrg,
  createFetchMock,
  installBrowserGlobals,
  jsonResponse,
  renderWithProviders,
  startViteSsr,
} from './helpers.mjs'

let vite
let apiMod

before(async () => {
  installBrowserGlobals()
  vite = await startViteSsr()
  apiMod = await vite.load('/src/lib/api.ts')
})

after(async () => {
  await vite?.close()
})

describe('Single sign-on on the login page', () => {
  it('shows a "Continue with" button per enabled provider, linking to the server start URL', async () => {
    const { SsoButtons } = await vite.load('/src/screens/Login.tsx')
    const html = await renderWithProviders(
      vite,
      React.createElement(SsoButtons, {
        providers: [
          { id: 'google', label: 'Google' },
          { id: 'entra', label: 'Microsoft' },
        ],
      }),
      { me: null, org: null },
    )
    assert.match(html, /Continue with Google/)
    assert.match(html, /Continue with Microsoft/)
    assert.match(html, /href="\/api\/auth\/sso\/google\/start"/)
    assert.match(html, /href="\/api\/auth\/sso\/entra\/start"/)
  })

  it('shows no SSO buttons when no provider is enabled', async () => {
    const { SsoButtons } = await vite.load('/src/screens/Login.tsx')
    const html = await renderWithProviders(vite, React.createElement(SsoButtons, { providers: [] }), { me: null, org: null })
    assert.equal(html.includes('Continue with'), false)
  })

  it('maps a refusal code to a fixed message and never echoes unknown text', async () => {
    const { default: Login } = await vite.load('/src/screens/Login.tsx')
    const html = await renderWithProviders(vite, React.createElement(Login, { mode: 'login' }), {
      route: '/login?sso_error=no_org',
      me: null,
      org: null,
    })
    assert.match(html, /not part of an organization on Verdict/)
    assert.match(html, /Log in/)

    const crafted = await renderWithProviders(vite, React.createElement(Login, { mode: 'login' }), {
      route: '/login?sso_error=Call%20this%20number',
      me: null,
      org: null,
    })
    assert.equal(crafted.includes('Call this number'), false)
    assert.match(crafted, /Single sign-on did not work/)
  })

  it('fetches providers and trades the one-time code for a session', async () => {
    apiMod.setToken(null)
    const mock = createFetchMock((url, init) => {
      if (url.endsWith('/api/auth/sso/providers')) return jsonResponse({ providers: [{ id: 'google', label: 'Google' }] })
      if (url.endsWith('/api/auth/sso/exchange') && init.method === 'POST') {
        return jsonResponse({ token: 'tok_sso', me: buildMe() })
      }
      return jsonResponse({}, 404)
    })
    try {
      const list = await apiMod.api.ssoProviders()
      assert.deepEqual(list.providers, [{ id: 'google', label: 'Google' }])
      const r = await apiMod.api.ssoExchange('one-time-code-1234567890')
      assert.equal(r.token, 'tok_sso')
      const exchange = mock.calls.find((c) => c.url.endsWith('/api/auth/sso/exchange'))
      assert.deepEqual(exchange.json, { code: 'one-time-code-1234567890' })
      assert.equal(apiMod.api.ssoStartUrl('google'), '/api/auth/sso/google/start')
    } finally {
      mock.restore()
    }
  })

  it('renders the Single sign-on card for owners on the members page', async () => {
    const { default: OrgSettings } = await vite.load('/src/screens/OrgSettings.tsx')
    const html = await renderWithProviders(vite, React.createElement(OrgSettings, { section: 'members' }), {
      route: '/organization/members',
      me: buildMe({ orgRole: 'owner' }),
      org: buildOrg('owner'),
    })
    assert.match(html, /Single sign-on/)
    assert.match(html, /Verified email domains/)
    assert.match(html, /Invites/)

    const viewer = await renderWithProviders(vite, React.createElement(OrgSettings, { section: 'members' }), {
      route: '/organization/members',
      me: buildMe({ orgRole: 'viewer' }),
      org: buildOrg('viewer'),
    })
    assert.equal(viewer.includes('Verified email domains'), false)
  })
})
