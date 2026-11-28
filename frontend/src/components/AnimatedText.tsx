// Entrance animations for the hero. They play once on load and then stay still.
// Words are kept on one line each (whitespace-nowrap) so letters never wrap mid-word.

import { Fragment, type ReactNode } from 'react'

type Segment = { text: string; highlight?: boolean; bold?: boolean }

// Headline: every letter rises into place, one after another.
export function AnimatedHeadline({ segments, startMs = 0, stepMs = 28 }: { segments: Segment[]; startMs?: number; stepMs?: number }) {
  const items = segments.reduce<{ seg: Segment; segStart: number; words: { chars: string[]; offset: number }[]; next: number }[]>(
    (acc, seg) => {
      const prevNext = acc.length ? acc[acc.length - 1].next : 0
      const words = seg.text.split(' ').reduce<{ chars: string[]; offset: number }[]>((wAcc, word) => {
        const prevWord = wAcc[wAcc.length - 1]
        const wOffset = prevWord ? prevWord.offset + prevWord.chars.length : prevNext
        return [...wAcc, { chars: [...word], offset: wOffset }]
      }, [])
      const last = words[words.length - 1]
      const next = last ? last.offset + last.chars.length : prevNext
      return [...acc, { seg, segStart: startMs + prevNext * stepMs, words, next }]
    },
    [],
  )

  const out: ReactNode[] = items.map(({ seg, segStart, words }, si) => {
    const wordNodes = words.map(({ chars, offset }, wi) => (
      <Fragment key={wi}>
        <span className="inline-block whitespace-nowrap">
          {chars.map((ch, li) => (
            <span key={li} className="anim-letter" style={{ animationDelay: `${startMs + (offset + li) * stepMs}ms` }}>
              {ch}
            </span>
          ))}
        </span>
        {wi < words.length - 1 ? ' ' : null}
      </Fragment>
    ))

    if (seg.highlight) {
      return (
        <span key={si} className="relative inline-block -rotate-1 px-[.14em] text-on-accent">
          <span
            aria-hidden
            className="anim-sweep absolute inset-0 rounded-[.12em] bg-accent"
            style={{ animationDelay: `${Math.max(0, segStart - 120)}ms` }}
          />
          <span className="relative">{wordNodes}</span>
        </span>
      )
    }
    return <span key={si}>{wordNodes}</span>
  })

  // spaces between segments
  const joined: ReactNode[] = []
  out.forEach((node, i) => {
    joined.push(node)
    if (i < out.length - 1) joined.push(' ')
  })

  return <>{joined}</>
}

// Paragraph: words fade up one after another.
export function AnimatedWords({ segments, startMs = 0, stepMs = 22 }: { segments: Segment[]; startMs?: number; stepMs?: number }) {
  const items = segments.reduce<{ seg: Segment; words: string[]; offset: number; next: number }[]>(
    (acc, seg) => {
      const offset = acc.length ? acc[acc.length - 1].next : 0
      const words = seg.text.split(' ').filter(Boolean)
      return [...acc, { seg, words, offset, next: offset + words.length }]
    },
    [],
  )

  return (
    <>
      {items.map(({ seg, words, offset }, si) => {
        const nodes = words.map((w, wi) => (
          <span key={wi} className="anim-word inline-block" style={{ animationDelay: `${startMs + (offset + wi) * stepMs}ms` }}>
            {w}
            {'\u00a0'}
          </span>
        ))
        return seg.bold ? (
          <b key={si} className="font-semibold text-ink">{nodes}</b>
        ) : (
          <span key={si}>{nodes}</span>
        )
      })}
    </>
  )
}
