// Single sign-on helpers for the login page.

// What a refused single sign-on means, by the code the server puts in ?sso_error=.
// Only known codes are shown, so a crafted link cannot put its own text on this page.
const SSO_ERRORS: Record<string, string> = {
  no_org: "Your email is not part of an organization on Verdict. Ask your organization's owner to invite you.",
  email_unverified: 'Your sign-in provider has not confirmed your email address, so Verdict cannot use it.',
  invalid_state: 'That sign-in attempt is no longer valid. Start again.',
  invalid_token: "The sign-in provider's answer could not be verified. Try again, or ask your administrator.",
  token_exchange_failed: 'Sign-in with the provider could not be completed. Try again later.',
  idp_unavailable: 'The sign-in provider cannot be reached. Try again later.',
  cancelled: 'Sign-in was cancelled.',
  inactive: "This account is turned off. Ask your organization's owner.",
  identity_conflict: "This email is already linked to another account at the sign-in provider. Ask your organization's owner.",
  password_only: 'This account signs in with its password.',
}

export function ssoErrorMessage(code: string | null): string | null {
  if (!code) return null
  return SSO_ERRORS[code] ?? 'Single sign-on did not work. Try again.'
}
