// Deterministic lightweight SVG chart component driven directly by backend ChartSpec.
// Renders line (time series), bar (category + metric), and scatter (2 numeric metrics).

import { useRef, useState } from 'react'
import { formatCell } from '../lib/format'
import type { ChartSpec } from '../lib/types'

const SERIES_COLORS = ['#5b8def', '#d4ff24', '#3fb950']

function toNum(v: unknown): number | null {
  return typeof v === 'number' && Number.isFinite(v) ? v : null
}

function shortLabel(s: string, max = 14): string {
  return s.length > max ? s.slice(0, max - 1) + '...' : s
}

function exportChartSvg(svg: SVGSVGElement | null, title: string) {
  if (!svg) return
  const clone = svg.cloneNode(true) as SVGSVGElement
  clone.setAttribute('xmlns', 'http://www.w3.org/2000/svg')
  const raw = new XMLSerializer().serializeToString(clone)
  const slug =
    title
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/^-|-$/g, '')
      .slice(0, 48) || 'chart'
  const url = URL.createObjectURL(new Blob([raw], { type: 'image/svg+xml' }))
  const link = document.createElement('a')
  link.href = url
  link.download = `${slug}.svg`
  link.click()
  URL.revokeObjectURL(url)
}

export function AutoChart({ spec }: { spec: ChartSpec }) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null)
  const [mode, setMode] = useState<ChartSpec['type']>(spec.type)
  const [prevSpec, setPrevSpec] = useState(spec)
  const svgRef = useRef<SVGSVGElement | null>(null)
  if (prevSpec !== spec) {
    setPrevSpec(spec)
    setMode(spec.type)
    setHoverIdx(null)
  }

  const points = spec.points
  if (points.length < 2) return null

  const w = 640
  const h = 250
  const pad = { top: 20, right: 20, bottom: 44, left: 60 }
  const iw = w - pad.left - pad.right
  const ih = h - pad.top - pad.bottom

  const yVals: number[] = []
  for (const p of points) {
    for (const k of spec.y_keys) {
      const n = toNum(p[k])
      if (n !== null) yVals.push(n)
    }
  }
  if (yVals.length === 0) return null

  const xNums = points.map((p) => toNum(p[spec.x_key])).filter((v): v is number => v !== null)
  const canScatter = points.length >= 3 && xNums.length >= 2
  const modes: ChartSpec['type'][] = canScatter ? ['bar', 'line', 'scatter'] : ['bar', 'line']
  const activeType: ChartSpec['type'] = modes.includes(mode) ? mode : spec.type

  const minY = activeType === 'bar' ? Math.min(0, ...yVals) : Math.min(...yVals)
  const maxY = Math.max(...yVals)
  const spanY = maxY - minY || 1

  const yToPx = (y: number) => pad.top + ih - ((y - minY) / spanY) * ih
  const ticksY = [minY, minY + spanY / 2, maxY]

  const modeControls = (
    <div className="flex items-center gap-1.5">
      {modes.map((m) => (
        <button
          key={m}
          type="button"
          onClick={() => {
            setMode(m)
            setHoverIdx(null)
          }}
          className={`rounded-full px-2.5 py-0.5 text-[0.6875rem] capitalize ${
            activeType === m ? 'bg-brand text-on-brand' : 'border border-line text-muted hover:text-ink'
          }`}
        >
          {m}
        </button>
      ))}
      <button
        type="button"
        onClick={() => exportChartSvg(svgRef.current, spec.title)}
        className="ml-1 rounded-full border border-line px-2.5 py-0.5 text-[0.6875rem] text-muted hover:border-brand hover:text-ink"
      >
        Download SVG
      </button>
    </div>
  )

  if (activeType === 'scatter') {
    const yKey = spec.y_keys[0]
    const xVals = xNums
    if (xVals.length < 2) return null
    const minX = Math.min(...xVals)
    const maxX = Math.max(...xVals)
    const spanX = maxX - minX || 1
    const xToPx = (x: number) => pad.left + ((x - minX) / spanX) * iw

    return (
      <div className="rounded-2xl border border-line bg-surface-2/60 p-4">
        <div className="mb-2 flex flex-wrap items-center justify-between gap-3">
          <div>
            <span className="text-xs font-extrabold uppercase tracking-[0.14em] text-muted">{spec.title}</span>
            <span className="ml-2 text-xs text-muted">
              ({spec.y_label} vs {spec.x_label})
            </span>
          </div>
          {modeControls}
        </div>
        <svg ref={svgRef} viewBox={`0 0 ${w} ${h}`} role="img" aria-label={spec.title} className="w-full overflow-visible">
          {ticksY.map((t, i) => (
            <g key={i}>
              <line x1={pad.left} x2={w - pad.right} y1={yToPx(t)} y2={yToPx(t)} stroke="var(--color-line)" strokeDasharray="3 3" />
              <text x={pad.left - 8} y={yToPx(t) + 4} textAnchor="end" className="fill-muted text-[10px] font-mono">
                {formatCell(t)}
              </text>
            </g>
          ))}
          {points.map((p, i) => {
            const xv = toNum(p[spec.x_key])
            const yv = toNum(p[yKey])
            if (xv === null || yv === null) return null
            const cx = xToPx(xv)
            const cy = yToPx(yv)
            return (
              <circle
                key={i}
                cx={cx}
                cy={cy}
                r={hoverIdx === i ? 6 : 4}
                fill={SERIES_COLORS[0]}
                opacity={0.85}
                onMouseEnter={() => setHoverIdx(i)}
                onMouseLeave={() => setHoverIdx(null)}
              />
            )
          })}
          <text x={pad.left + iw / 2} y={h - 6} textAnchor="middle" className="fill-muted text-[10px]">
            {spec.x_label}
          </text>
        </svg>
        {hoverIdx !== null && points[hoverIdx] && (
          <div className="mt-1 text-xs text-muted">
            {spec.x_label}: <span className="font-mono text-ink">{formatCell(points[hoverIdx][spec.x_key])}</span> |{' '}
            {yKey}: <span className="font-mono text-ink">{formatCell(points[hoverIdx][yKey])}</span>
          </div>
        )}
      </div>
    )
  }

  const xStep = activeType === 'bar' ? iw / points.length : iw / Math.max(1, points.length - 1)
  const labelStride = Math.max(1, Math.ceil(points.length / 8))

  return (
    <div className="rounded-2xl border border-line bg-surface-2/60 p-4">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-3">
        <span className="text-xs font-extrabold uppercase tracking-[0.14em] text-muted">{spec.title}</span>
        <div className="flex flex-wrap items-center gap-3 text-xs text-muted">
          {spec.y_keys.map((k, si) => (
            <span key={k} className="inline-flex items-center gap-1.5">
              <span className="h-2.5 w-2.5 rounded-sm" style={{ background: SERIES_COLORS[si % SERIES_COLORS.length] }} />
              {k}
            </span>
          ))}
          {modeControls}
        </div>
      </div>

      <svg ref={svgRef} viewBox={`0 0 ${w} ${h}`} role="img" aria-label={spec.title} className="w-full overflow-visible">
        {ticksY.map((t, i) => (
          <g key={i}>
            <line x1={pad.left} x2={w - pad.right} y1={yToPx(t)} y2={yToPx(t)} stroke="var(--color-line)" strokeDasharray="3 3" />
            <text x={pad.left - 8} y={yToPx(t) + 4} textAnchor="end" className="fill-muted text-[10px] font-mono">
              {formatCell(t)}
            </text>
          </g>
        ))}

        {activeType === 'bar' &&
          points.map((p, i) => {
            const bandW = xStep * 0.72
            const subW = bandW / spec.y_keys.length
            const x0 = pad.left + i * xStep + xStep * 0.14
            const zeroY = yToPx(0)
            return (
              <g key={i} onMouseEnter={() => setHoverIdx(i)} onMouseLeave={() => setHoverIdx(null)}>
                {spec.y_keys.map((k, si) => {
                  const v = toNum(p[k])
                  if (v === null) return null
                  const topY = v >= 0 ? yToPx(v) : zeroY
                  const barH = Math.max(2, Math.abs(yToPx(v) - zeroY))
                  return (
                    <rect
                      key={k}
                      x={x0 + si * subW}
                      y={topY}
                      width={Math.max(3, subW - 2)}
                      height={barH}
                      rx={3}
                      fill={SERIES_COLORS[si % SERIES_COLORS.length]}
                      opacity={hoverIdx === null || hoverIdx === i ? 0.92 : 0.45}
                    />
                  )
                })}
                {i % labelStride === 0 && (
                  <text x={x0 + bandW / 2} y={h - 14} textAnchor="middle" className="fill-muted text-[10px]">
                    {shortLabel(String(p[spec.x_key] ?? ''))}
                  </text>
                )}
              </g>
            )
          })}

        {activeType === 'line' &&
          spec.y_keys.map((k, si) => {
            const coords = points
              .map((p, i) => {
                const v = toNum(p[k])
                if (v === null) return null
                return { i, x: pad.left + i * xStep, y: yToPx(v) }
              })
              .filter((pt): pt is { i: number; x: number; y: number } => pt !== null)
            if (coords.length === 0) return null
            const d = coords.map((pt, idx) => `${idx === 0 ? 'M' : 'L'} ${pt.x} ${pt.y}`).join(' ')
            const color = SERIES_COLORS[si % SERIES_COLORS.length]
            return (
              <g key={k}>
                <path d={d} fill="none" stroke={color} strokeWidth={2.4} strokeLinecap="round" strokeLinejoin="round" />
                {coords.map((pt) => (
                  <circle
                    key={pt.i}
                    cx={pt.x}
                    cy={pt.y}
                    r={hoverIdx === pt.i ? 5.5 : 3.5}
                    fill={color}
                    onMouseEnter={() => setHoverIdx(pt.i)}
                    onMouseLeave={() => setHoverIdx(null)}
                  />
                ))}
              </g>
            )
          })}

        {activeType === 'line' &&
          points.map((p, i) =>
            i % labelStride === 0 ? (
              <text key={i} x={pad.left + i * xStep} y={h - 14} textAnchor="middle" className="fill-muted text-[10px]">
                {shortLabel(String(p[spec.x_key] ?? ''))}
              </text>
            ) : null,
          )}
      </svg>

      {hoverIdx !== null && points[hoverIdx] && (
        <div className="mt-2 flex flex-wrap gap-3 text-xs text-muted">
          <span className="font-semibold text-ink">{String(points[hoverIdx][spec.x_key] ?? '')}</span>
          {spec.y_keys.map((k) => (
            <span key={k}>
              {k}: <span className="font-mono text-ink">{formatCell(points[hoverIdx][k])}</span>
            </span>
          ))}
        </div>
      )}
    </div>
  )
}
