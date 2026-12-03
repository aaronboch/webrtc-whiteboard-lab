// Packet strip (N1, docs/plan/02-measurement.md §8): one cell per seq for
// the last CELLS ops received from the other peer. Received cells use the
// heatmap's latency colors, missing ones are dark grey, repaired ones (V3)
// get a blue band on top (an outline would cover the whole ~5 px cell and
// hide its latency color).
//
// The receiver can't know how many ops were sent, so a seq only counts as
// missing once a higher seq has arrived. A V2 stall therefore shows no
// gaps: the strip just stops until the backlog arrives in a burst.

import { latencyColor } from './whiteboard'

const CELLS = 200
const HEIGHT_PX = 18
const MISSING = '#4a4a4a'
const REPAIRED = '#1565c0'
const REPAIRED_BAND_PX = 5

interface Cell {
  latency: number
  repaired: boolean
}

export class PacketStrip {
  readonly element: HTMLElement
  private readonly canvas: HTMLCanvasElement
  private readonly ctx: CanvasRenderingContext2D
  private readonly caption: HTMLElement
  private readonly cells = new Map<number, Cell>()
  /** Highest seq received so far; -1 before the first. */
  private maxSeq = -1

  constructor() {
    this.element = document.createElement('div')
    this.element.className = 'strip'
    this.element.title =
      'last 200 ops received: color = latency (as in the heatmap), dark grey = missing, blue band = repaired'
    this.caption = document.createElement('span')
    this.caption.className = 'strip-caption'
    this.canvas = document.createElement('canvas')
    this.element.append(this.caption, this.canvas)
    this.ctx = this.canvas.getContext('2d')!
    new ResizeObserver(() => this.resize()).observe(this.canvas)
    this.render()
  }

  /** A received op (the first copy; duplicates don't change the cell). */
  add(seq: number, latency: number, repaired = false): void {
    if (this.cells.has(seq)) return
    this.cells.set(seq, { latency, repaired })
    this.maxSeq = Math.max(this.maxSeq, seq)
    this.render()
  }

  /** Forget everything (clear, or a new partner whose seq starts at 0 again). */
  reset(): void {
    this.cells.clear()
    this.maxSeq = -1
    this.render()
  }

  get visible(): boolean {
    return !this.element.hidden
  }

  set visible(on: boolean) {
    this.element.hidden = !on
  }

  private resize(): void {
    const dpr = window.devicePixelRatio || 1
    this.canvas.width = Math.round(this.canvas.clientWidth * dpr)
    this.canvas.height = Math.round(HEIGHT_PX * dpr)
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
    this.render()
  }

  /** Cheap enough to run on every op: at most CELLS rectangles. */
  private render(): void {
    const ctx = this.ctx
    const width = this.canvas.clientWidth
    ctx.clearRect(0, 0, width, HEIGHT_PX)
    const first = Math.max(0, this.maxSeq - CELLS + 1)
    const cellWidth = width / CELLS
    const gap = cellWidth >= 3 ? 1 : 0 // separate cells when there is room
    let missing = 0
    for (let seq = first; seq <= this.maxSeq; seq++) {
      const cell = this.cells.get(seq)
      const x = (seq - first) * cellWidth
      if (!cell) missing++
      ctx.fillStyle = cell ? latencyColor(cell.latency) : MISSING
      ctx.fillRect(x, 0, cellWidth - gap, HEIGHT_PX)
      if (cell?.repaired) {
        ctx.fillStyle = REPAIRED
        ctx.fillRect(x, 0, cellWidth - gap, REPAIRED_BAND_PX)
      }
    }
    this.caption.textContent = this.maxSeq < 0
      ? 'received ops: none yet'
      : `received ops ${first}–${this.maxSeq} · ${missing} missing`
  }
}
