// Wiring: signaling -> peer connection -> transport -> whiteboard + HUD.

import './style.css'
import { Hud } from './hud'
import { Metrics, now, type MetricsDump } from './metrics'
import { Peer } from './peer'
import { Signaling, signalingUrl } from './signaling'
import { LatencyGraph, parseDelayMs } from './graph'
import { PacketStrip } from './strip'
import { createTransport, parseVariant, VARIANTS, type Transport } from './transport'
import { Whiteboard } from './whiteboard'
import { generateScript, runWorkload, type WorkloadTiming } from './workload'

const params = new URLSearchParams(location.search)
let variant = parseVariant(params.get('variant'))
const auto = params.get('auto') === '1'
// Packet strip (N1) and gap lines (N3): on unless turned off, e.g. ?strip=0
// for automated runs (screenshots); keys P and G toggle them live.
const showStrip = params.get('strip') !== '0'
const showGaps = params.get('gaps') !== '0'
// Latency graph (N2): last 10 s only, so empty in end-of-run screenshots;
// off in automated runs unless ?graph=1. Key L toggles it.
const showGraph = auto ? params.get('graph') === '1' : params.get('graph') !== '0'

const metrics = new Metrics(variant)

// Automation API (extended in step 2.5); also handy from the DevTools console.
declare global {
  interface Window {
    app: {
      waitOpen(): Promise<string>
      dumpMetrics(): MetricsDump
      startWorkload(seed: number, durationS: number): Promise<WorkloadTiming>
      snapshotStats(label: string): Promise<void>
    }
  }
}
// Callers of waitOpen() that are still waiting for the channel.
const openWaiters: ((variant: string) => void)[] = []

window.app = {
  /** Resolves with the active variant once the DataChannel is open (at once if it already is). */
  waitOpen() {
    if (transport) return Promise.resolve(metrics.dump().meta.variant)
    return new Promise((resolve) => openWaiters.push(resolve))
  },
  dumpMetrics: () => metrics.dump(),
  /** Draws the seeded script through the normal local path; resolves when done. */
  async startWorkload(seed, durationS) {
    if (!transport) throw new Error('startWorkload: DataChannel not open')
    const timing = await runWorkload(generateScript(seed, durationS), (s) => board.draw(s))
    metrics.setWorkload({ seed, durationS, ...timing })
    return timing
  },
  /** Store a filtered getStats() report under `label` (e.g. 'start', 'end'). */
  async snapshotStats(label) {
    const t = now()
    const report = await peer.getStats()
    if (!report) throw new Error('snapshotStats: no connection')
    metrics.addSnapshot(label, t, await report)
  },
}

const app = document.querySelector<HTMLDivElement>('#app')!
app.innerHTML = '<header id="bar"></header><div id="board"></div>'
const strip = new PacketStrip()
strip.visible = showStrip
app.querySelector('#bar')!.after(strip.element)
const graph = new LatencyGraph()
graph.visible = showGraph
app.querySelector('#board')!.append(graph.element)
/** Manual mode: netem args per profile, for the graph's base-delay line. */
let profileArgs: Record<string, string> = {}

const hud = new Hud(app.querySelector<HTMLElement>('#bar')!, {
  variant,
  variants: VARIANTS,
  showControls: !auto,
  onClearLocal: clearBoard,
  // The server echoes `clear` to both peers, this one included.
  onClearAll: () => signaling.sendClear(),
  onToggleView: toggleView,
  onToggleStrip: toggleStrip,
  onToggleGaps: toggleGaps,
  onToggleGraph: toggleGraph,
  onSelectProfile: (name) => signaling.sendSetProfile(name),
  onSelectVariant: (name) => signaling.sendSetVariant(name),
})

function toggleView(): void {
  board.setView(board.view === 'color' ? 'heatmap' : 'color')
  hud.setHeatmap(board.view === 'heatmap')
}

function toggleStrip(): void {
  strip.visible = !strip.visible
  hud.setStrip(strip.visible)
}

function toggleGraph(): void {
  graph.visible = !graph.visible
  hud.setGraph(graph.visible)
}

function toggleGaps(): void {
  board.showGaps = !board.showGaps
  hud.setGaps(board.showGaps)
}

window.addEventListener('keydown', (event) => {
  const key = event.key.toLowerCase()
  if (key === 'h') toggleView()
  else if (key === 'p') toggleStrip()
  else if (key === 'g') toggleGaps()
  else if (key === 'l') toggleGraph()
})
const setStatus = (text: string) => hud.setState(text)

const updateCounts = () => hud.setCounts(metrics.sentCount, metrics.receivedCount)

function clearBoard(): void {
  board.clear()
  strip.reset()
  graph.reset()
  metrics.reset()
  updateCounts()
}

let transport: Transport | null = null
let seq = 0

// Each peer draws in its own color, so the demo shows who drew what.
const PALETTE = ['#1f77b4', '#d62728', '#2ca02c', '#9467bd', '#ff7f0e']
const board = new Whiteboard(app.querySelector<HTMLDivElement>('#board')!, {
  color: PALETTE[Math.floor(Math.random() * PALETTE.length)],
  width: 3,
  mouseInput: !auto,
  showGaps,
  onDraw(segment) {
    if (!transport) return // not connected: drawn locally only
    transport.send({ ...segment, seq: seq++, tSend: now() })
    updateCounts()
  },
})

/** Set by a live variant switch; the board is cleared when the new channel opens. */
let switching = false

/**
 * Live variant switch (N8), on both peers via the signaling server. The
 * URL is updated so a reload or the next pairing keeps the variant. The
 * board and counters are cleared once the new channel is open, so they
 * only ever describe one variant (and nothing from the changeover).
 */
function switchVariant(name: string): void {
  let next
  try {
    next = parseVariant(name)
  } catch (err) {
    console.error('set_variant ignored:', err)
    return
  }
  if (next === variant) return
  variant = next
  params.set('variant', next)
  history.replaceState(null, '', `?${params}`)
  metrics.setRequestedVariant(next)
  hud.setRequestedVariant(next)
  switching = transport !== null // without a channel, the next pairing uses it
  if (switching) setStatus(`switching to ${next}`)
  peer.setVariant(next)
}

hud.setStrip(showStrip)
hud.setGaps(showGaps)
hud.setGraph(showGraph)

const peer = new Peer(variant, (data) => signaling.sendSignal(data), {
  onOpen(dc) {
    if (switching) {
      switching = false
      clearBoard()
    } else {
      // A new connection may be a new partner, whose seq starts at 0 again.
      board.forgetRemote()
      strip.reset()
      graph.reset()
      metrics.forgetReceived()
      updateCounts()
    }
    // The offerer named the channel after its variant; that one is running.
    hud.setVariant(dc.label)
    metrics.setChannel(dc)
    metrics.startSampling(dc)
    transport = createTransport(dc, metrics)
    transport.onOp((op, tRecv) => {
      board.addRemote(op, tRecv - op.tSend)
      strip.add(op.seq, tRecv - op.tSend)
      graph.add(op.tSend, tRecv - op.tSend)
      updateCounts()
    })
    setStatus('channel open')
    for (const resolve of openWaiters.splice(0)) resolve(dc.label)
  },
  onClose() {
    transport = null
    switching = false
    metrics.stopSampling()
    hud.setVariant(null)
    setStatus('connection closed')
  },
})

const signaling = new Signaling(signalingUrl(), {
  onWait: () => setStatus('waiting for partner'),
  onPaired(offer) {
    setStatus(offer ? 'connecting (offering)' : 'connecting (answering)')
    peer.start(offer)
  },
  onSignal: (data) => peer.handleSignal(data),
  onPeerLeft() {
    peer.close()
    setStatus('partner left, waiting')
  },
  onFull: () => setStatus('server full (2 peers already connected), retrying'),
  onDisconnected: () => setStatus('signaling server unreachable, retrying'),
  onClear: clearBoard,
  onProfiles(profiles, current) {
    profileArgs = profiles
    hud.setProfiles(Object.keys(profiles), current)
    graph.setBaseDelay(parseDelayMs(profiles[current] ?? ''))
  },
  onProfileChanged(name) {
    hud.setProfile(name)
    graph.setBaseDelay(parseDelayMs(profileArgs[name] ?? ''))
  },
  onSetVariant: switchVariant,
})
