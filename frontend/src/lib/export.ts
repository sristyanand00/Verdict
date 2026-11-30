// Export an answer as CSV, SQL or a short text receipt, built in the browser from the answer the server returned.

import { formatCell } from './format'
import type { AskResponse } from './types'

const LEVEL_WORD = { trusted: 'Trusted', review: 'Review', reject: 'Reject' } as const

// One CSV cell. Text that starts with = + - @ (or a tab or carriage return) would run as a
// formula when the file is opened in Excel or Sheets, so it gets a leading ' (OWASP's advice).
// Numbers are left alone: -5 is data, not a formula.
export function csvCell(v: unknown): string {
  if (v === null || v === undefined) return ''
  let s = String(v)
  if (typeof v !== 'number' && typeof v !== 'bigint' && /^[=+\-@\t\r]/.test(s)) s = `'${s}`
  return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
}

export function toCsv(a: AskResponse): string {
  const lines = [a.columns.map(csvCell).join(',')]
  for (const r of a.rows) lines.push(r.map(csvCell).join(','))
  return lines.join('\n') + '\n'
}

export function toSql(a: AskResponse): string {
  return `-- ${a.question}\n-- Verdict: ${LEVEL_WORD[a.level]}. Database: ${a.database_id}.\n${a.sql ?? ''}\n`
}

export function toReceipt(a: AskResponse): string {
  const out: string[] = []
  out.push(`Question: ${a.question}`)
  out.push(`Answer: ${a.answer_text ?? (a.rows[0] ? a.rows[0].map(formatCell).join(', ') : 'none')}`)
  out.push(`Verdict: ${LEVEL_WORD[a.level]} (${a.reasons.map((r) => r.text).join('; ')})`)
  out.push(`Database: ${a.database_id}`)
  if (a.lineage) {
    out.push(`Formula: ${a.lineage.formula}`)
    out.push(`Tables: ${a.lineage.tables.join(', ')}`)
    if (a.lineage.filters.length) out.push(`Filters: ${a.lineage.filters.join(' and ')}`)
    if (a.lineage.period) out.push(`Period: ${a.lineage.period}`)
  }
  if (a.knowledge_used.length) out.push(`Definitions used: ${a.knowledge_used.join('; ')}`)
  out.push(`Checks: ${a.checks.map((c) => `${c.name} ${c.status}`).join(', ')}`)
  out.push(`Model: ${a.model_label}`)
  out.push(`Checked by Verdict on ${new Date(a.created_at).toLocaleString('en-GB')}`)
  if (a.sql) out.push('', 'SQL:', a.sql)
  return out.join('\n') + '\n'
}

function mdCell(v: unknown): string {
  return String(formatCell(v)).replace(/\|/g, '\\|').replace(/\r?\n/g, ' ')
}

export function toExecutiveBrief(a: AskResponse): string {
  const out: string[] = []
  out.push(`# Executive Brief: ${a.question}`)
  out.push('')
  out.push(`- **Verdict:** ${LEVEL_WORD[a.level]} (${a.reasons.map((r) => r.text).join('; ')})`)
  out.push(`- **Database:** ${a.database_id}`)
  out.push(`- **Mode:** ${a.analysis_mode ?? 'direct'}`)
  out.push(`- **Model:** ${a.model_label}`)
  out.push(`- **Generated:** ${a.created_at}`)
  if ((a.repair_attempts ?? 0) > 0 && a.repair_notes?.length) {
    out.push(`- **Self-repair notes:** ${a.repair_notes.join('; ')}`)
  }
  out.push('')

  if (a.narrative) {
    out.push(`## Findings (${LEVEL_WORD[a.level]})`)
    out.push('')
    out.push(a.narrative.summary)
    if (a.narrative.bullets.length) {
      out.push('')
      for (const b of a.narrative.bullets) out.push(`- ${b}`)
    }
    if (a.narrative.citations.length) {
      out.push('')
      out.push('### Cell Citations')
      for (const c of a.narrative.citations) {
        out.push(`- \`[${c.id}]\` \`${c.step_id}\` row ${c.row + 1}, \`${c.col}\` = ${formatCell(c.value)}`)
      }
    }
    out.push('')
  }

  if (a.answer_text || a.columns.length) {
    out.push('## Result Summary')
    out.push('')
    if (a.answer_text) out.push(`**Headline answer:** ${a.answer_text}`, '')
    if (a.columns.length && a.rows.length) {
      out.push(`| ${a.columns.map(mdCell).join(' | ')} |`)
      out.push(`| ${a.columns.map(() => '---').join(' | ')} |`)
      for (const row of a.rows.slice(0, 50)) {
        out.push(`| ${row.map(mdCell).join(' | ')} |`)
      }
      if (a.rows.length > 50) out.push('', `_Showing first 50 of ${a.rows.length} rows._`)
      out.push('')
    }
  }

  if (a.lineage) {
    out.push('## Lineage')
    out.push(`- **Formula:** \`${a.lineage.formula}\``)
    out.push(`- **Tables:** ${a.lineage.tables.join(', ')}`)
    if (a.lineage.filters.length) out.push(`- **Filters:** ${a.lineage.filters.join(' and ')}`)
    if (a.lineage.period) out.push(`- **Period:** ${a.lineage.period}`)
    out.push('')
  }

  if (a.steps && a.steps.length > 0) {
    out.push('## Analytical Steps')
    out.push('')
    for (const st of a.steps) {
      out.push(`### ${st.step_id}: ${st.title} (${st.kind.toUpperCase()} - ${st.status})`)
      if (st.sql) out.push('```sql', st.sql, '```')
      if (st.code) out.push('```python', st.code, '```')
      out.push('')
    }
  } else if (a.sql) {
    out.push('## Primary SQL', '', '```sql', a.sql, '```', '')
  }

  return out.join('\n')
}

export function toThreadBrief(turns: AskResponse[]): string {
  if (turns.length === 0) return ''
  const first = turns[0]
  const out: string[] = [
    `# Investigation Brief: ${first.question}`,
    '',
    `- **Database:** \`${first.database_id}\``,
    `- **Thread ID:** \`${first.thread_id || first.ask_id}\``,
    `- **Turns:** ${turns.length}`,
    `- **Model:** ${first.model_label} (\`${first.model}\`)`,
    '',
    '## Executive Summary',
    '',
  ]
  const latest = turns[turns.length - 1]
  if (latest.narrative?.summary) {
    out.push(latest.narrative.summary)
    out.push('')
  }
  if (latest.answer_text) {
    out.push(`**Latest answer:** ${latest.answer_text}`)
    out.push('')
  }
  out.push('## Turn-by-Turn Analysis')
  out.push('')
  turns.forEach((turn, idx) => {
    out.push(`### Turn ${idx + 1}: ${turn.question}`)
    out.push('')
    out.push(`- **Trust Level:** ${LEVEL_WORD[turn.level]} | **Created:** ${turn.created_at}`)
    if (turn.answer_text) out.push(`- **Answer:** ${turn.answer_text}`)
    if (turn.narrative?.summary) out.push(`- **Summary:** ${turn.narrative.summary}`)
    for (const b of turn.narrative?.bullets ?? []) {
      out.push(`- **Finding:** ${b}`)
    }
    for (const w of turn.sanity?.warnings ?? []) {
      out.push(`- **Sanity warning:** ${w}`)
    }
    if (turn.sql) {
      out.push('')
      out.push('```sql')
      out.push(turn.sql)
      out.push('```')
    }
    out.push('')
  })
  return out.join('\n')
}

export function downloadThreadBrief(turns: AskResponse[]) {
  if (turns.length === 0) return
  const text = toThreadBrief(turns)
  const url = URL.createObjectURL(new Blob([text], { type: 'text/markdown' }))
  const link = document.createElement('a')
  link.href = url
  link.download = `${slug(turns[0].question)}-thread-brief.md`
  link.click()
  URL.revokeObjectURL(url)
}

function slug(s: string) {
  return s.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 50) || 'answer'
}

export function download(a: AskResponse, kind: 'csv' | 'sql' | 'receipt' | 'brief') {
  const text =
    kind === 'csv'
      ? toCsv(a)
      : kind === 'sql'
        ? toSql(a)
        : kind === 'brief'
          ? toExecutiveBrief(a)
          : toReceipt(a)
  const ext = kind === 'csv' ? 'csv' : kind === 'sql' ? 'sql' : kind === 'brief' ? 'md' : 'txt'
  const type = kind === 'csv' ? 'text/csv' : kind === 'brief' ? 'text/markdown' : 'text/plain'
  const url = URL.createObjectURL(new Blob([text], { type }))
  const link = document.createElement('a')
  link.href = url
  const suffix = kind === 'receipt' ? '-receipt' : kind === 'brief' ? '-brief' : ''
  link.download = `${slug(a.question)}${suffix}.${ext}`
  link.click()
  URL.revokeObjectURL(url)
}

export async function copyReceipt(a: AskResponse): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(toReceipt(a))
    return true
  } catch {
    return false
  }
}
