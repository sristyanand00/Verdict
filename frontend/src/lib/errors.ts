// Turns API errors into user-facing titles, sanitized explanations, and validation problem lists.
// Handles 401, 402, 403, 404, 409, 422, 429, 500, 503, 504 cleanly.

import { ApiError } from './api'

const SECRET_PATTERN =
  /(postgresql:\/\/[^\s]+|Bearer\s+[A-Za-z0-9._-]+|vk_[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{12,}|(password|secret|access_token|private_key_pem|api_key)\s*[=:]\s*[^\s,;]+)/gi

export function sanitizeErrorText(text: string): string {
  return text.replace(SECRET_PATTERN, '[redacted]')
}

export function describeError(
  e: unknown,
  fallbackTitle = 'Could not complete request',
): { title: string; text: string; problems: string[] } {
  const rawText = e instanceof Error ? e.message : 'Something went wrong.'
  const text = sanitizeErrorText(rawText)
  if (e instanceof ApiError) {
    const problems = e.problems.map(sanitizeErrorText)
    if (e.status === 401) return { title: 'Please log in again', text, problems }
    if (e.status === 402) return { title: 'No credits left', text, problems }
    if (e.status === 403) return { title: 'Permission denied', text, problems }
    if (e.status === 404) return { title: 'Not found', text, problems }
    if (e.status === 409) return { title: 'Action refused or conflict', text, problems }
    if (e.status === 422) return { title: 'Invalid input', text, problems }
    if (e.status === 429) return { title: 'Too many requests', text, problems }
    if (e.status === 503) return { title: 'Service unavailable', text, problems }
    if (e.status === 504) return { title: 'Request timed out', text, problems }
    if (e.status >= 500) return { title: 'Server error', text, problems }
    return { title: fallbackTitle, text, problems }
  }
  if (e instanceof TypeError) {
    return {
      title: 'Could not reach the server',
      text: 'Check that the Verdict API server is running, then try again.',
      problems: [],
    }
  }
  return { title: fallbackTitle, text, problems: [] }
}
