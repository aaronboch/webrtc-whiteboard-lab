// Live latency graph (N2, docs/plan/02-measurement.md §8): the latency of
// every op received in the last WINDOW_MS, over its send time, as dots in
// the heatmap colors. Over send time, V2's head-of-line blocking shows as a
// sawtooth: blocked ops arrive together, so their latencies fall linearly.
// Log y-axis, so 1 ms (no netem) and seconds (stalls) both fit. A dashed
// line marks the profile's base delay when it is known (manual mode).

import { now } from './metrics'
import { latencyColor } from './whiteboard'

const WINDOW_MS = 10_000
const WIDTH_PX = 320
const HEIGHT_PX = 120
const Y_MIN_MS = 1
const Y_MAX_MS = 2000
const TICKS_MS = [1, 10, 100, 1000]
/** Room for the tick labels on the left and the axis label at the bottom. */
const PAD = { left: 44, right: 6, top: 6, bottom: 16 }
/** Scrolls even when no ops arrive. */
const REFRESH_MS = 250

interface Point {
  tSend: number
  latency: number
}

export class LatencyGraph {
  readonly element: HTMLElement
  private readonly canvas: HTMLCanvasElement
  private readonly ctx: CanvasRenderingContext2D
  private points: Point[] = []
  private baseDelayMs: number | null = null
  private timer: ReturnType<typeof setInterval> | null = null

  constructor() {
    this.element = document.createElement('div')
    this.element.className = 'graph'
    this.element.title = 'latency of the received ops over their send time (last 10 s, log scale)'
    this.canvas = document.createElement('canvas')
    this.element.append(this.canvas)
    this.ctx = this.canvas.getContext('2d')!
    const dpr = window.devicePixelRatio || 1
    this.canvas.width = WIDTH_PX * dpr
    this.canvas.height = HEIGHT_PX * dpr
    this.canvas.style.width = `${WIDTH_PX}px`
    this.canvas.style.height = `${HEIGHT_PX}px`
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
    this.visible = true
  }

  add(tSend: number, latency: number): void {
    this.points.push({ tSend, latency })
  }

  reset(): void {
    this.points = []
    this.render()
  }

  /** The profile's one-way base delay; null = unknown (no line). */
  setBaseDelay(ms: number | null): void {
    this.baseDelayMs = ms
    this.render()
  }

  get visible(): boolean {
    return !this.element.hidden
  }

  /** Hidden: no timer, no drawing. */
  set visible(on: boolean) {
    this.element.hidden = !on
    if (this.timer !== null) clearInterval(this.timer)
    this.timer = on ? setInterval(() => this.render(), REFRESH_MS) : null
    if (on) this.render()
  }

  private render(): void {
    const t = now()
    // Arrival order is not send order (late ops), so filter instead of shift.
    this.points = this.points.filter((p) => p.tSend >= t - WINDOW_MS)

    const ctx = this.ctx
    const w = WIDTH_PX - PAD.left - PAD.right
    const h = HEIGHT_PX - PAD.top - PAD.bottom
    const x = (tSend: number) => PAD.left + w * (1 - (t - tSend) / WINDOW_MS)
    const y = (ms: number) => {
      const f = Math.log(Math.min(Y_MAX_MS, Math.max(Y_MIN_MS, ms)) / Y_MIN_MS) / Math.log(Y_MAX_MS / Y_MIN_MS)
      return PAD.top + h * (1 - f)
    }

    ctx.clearRect(0, 0, WIDTH_PX, HEIGHT_PX)
    ctx.font = '10px system-ui, sans-serif'
    ctx.fillStyle = '#555'
    ctx.strokeStyle = '#e2e2e2'
    ctx.lineWidth = 1
    ctx.textAlign = 'right'
    ctx.textBaseline = 'middle'
    for (const tick of TICKS_MS) {
      const ty = Math.round(y(tick)) + 0.5
      ctx.beginPath()
      ctx.moveTo(PAD.left, ty)
      ctx.lineTo(PAD.left + w, ty)
      ctx.stroke()
      ctx.fillText(tick >= 1000 ? `${tick / 1000} s` : `${tick} ms`, PAD.left - 4, ty)
    }
    ctx.textAlign = 'center'
    ctx.textBaseline = 'alphabetic'
    ctx.fillText('send time, last 10 s', PAD.left + w / 2, HEIGHT_PX - 4)

    if (this.baseDelayMs) {
      const by = Math.round(y(this.baseDelayMs)) + 0.5
      ctx.save()
      ctx.strokeStyle = '#777'
      ctx.setLineDash([4, 3])
      ctx.beginPath()
      ctx.moveTo(PAD.left, by)
      ctx.lineTo(PAD.left + w, by)
      ctx.stroke()
      ctx.restore()
    }

    for (const p of this.points) {
      ctx.fillStyle = latencyColor(p.latency)
      ctx.fillRect(x(p.tSend) - 1.5, y(p.latency) - 1.5, 3, 3)
    }
  }
}

/** One-way base delay of a netem argument string: the first `delay`, in ms. */
export function parseDelayMs(netemArgs: string): number | null {
  const match = /\bdelay\s+(\d+(?:\.\d+)?)(us|ms|s)\b/.exec(netemArgs)
  if (!match) return null
  const scale = { us: 0.001, ms: 1, s: 1000 }[match[2] as 'us' | 'ms' | 's']
  return Number(match[1]) * scale
}
