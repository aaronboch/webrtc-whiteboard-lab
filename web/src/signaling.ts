// WebSocket client for server/signaling.py (see its docstring for the protocol).
// Only carries pairing, WebRTC signaling and control messages; whiteboard
// ops never go through here.

/** Payload of a `signal` message: an SDP offer/answer or an ICE candidate. */
export type SignalData =
  | { sdp: RTCSessionDescriptionInit }
  | { candidate: RTCIceCandidateInit }

/** Messages the server sends to a client. */
export type ServerMessage =
  | { type: 'wait' }
  | { type: 'paired'; offer: boolean }
  | { type: 'peer_left' }
  | { type: 'full' }
  | { type: 'signal'; data: SignalData }
  | { type: 'clear' }
  | { type: 'profiles'; profiles: Record<string, string>; current: string }
  | { type: 'profile_changed'; name: string }
  | { type: 'set_variant'; name: string }

/** Messages a client sends to the server. */
type ClientMessage =
  | { type: 'signal'; data: SignalData }
  | { type: 'clear' }
  | { type: 'set_profile'; name: string }
  | { type: 'set_variant'; name: string }

export interface SignalingHandlers {
  /** Waiting for a partner (first peer, or after `peer_left`). */
  onWait(): void
  /** Partner present; `offer` = this side creates the DataChannel and offers. */
  onPaired(offer: boolean): void
  onSignal(data: SignalData): void
  onPeerLeft(): void
  /** Server already has 2 peers; the connection is closed, a retry follows. */
  onFull(): void
  /** Connection to the server lost (not after `full`); a retry follows. */
  onDisconnected(): void
  onClear(): void
  /** Manual mode only: the netem profiles (name -> netem args) and the active one. */
  onProfiles(profiles: Record<string, string>, current: string): void
  /** The server switched netem (after either peer's request). */
  onProfileChanged(name: string): void
  /** Either peer asked to switch the variant (both peers get it). */
  onSetVariant(name: string): void
}

/** Delay before reconnecting after `full` or a lost connection. */
const RETRY_MS = 1000

/** ws://<host the page came from>/ws (Vite proxies it during development). */
export function signalingUrl(): string {
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws'
  return `${scheme}://${location.host}/ws`
}

export class Signaling {
  private readonly url: string
  private readonly handlers: SignalingHandlers
  private ws!: WebSocket

  constructor(url: string, handlers: SignalingHandlers) {
    this.url = url
    this.handlers = handlers
    this.connect()
  }

  /**
   * Open the WebSocket and reconnect whenever it closes. This covers the
   * reload race: the new page can connect before the server has seen the
   * old page's close (slow under netem loss) and gets `full`; the retry a
   * second later succeeds. It also survives a server restart.
   */
  private connect(): void {
    const ws = new WebSocket(this.url)
    this.ws = ws
    let full = false
    ws.onmessage = (event) => {
      const msg = JSON.parse(event.data) as ServerMessage
      if (msg.type === 'full') full = true
      this.dispatch(msg)
    }
    ws.onclose = () => {
      if (!full) this.handlers.onDisconnected()
      setTimeout(() => this.connect(), RETRY_MS)
    }
  }

  /** Send an offer/answer/ICE candidate to the partner. */
  sendSignal(data: SignalData): void {
    this.send({ type: 'signal', data })
  }

  /** Ask the server to clear both peers' canvases. */
  sendClear(): void {
    this.send({ type: 'clear' })
  }

  /** Switch both peers to another variant (forwarded by the server). */
  sendSetVariant(name: string): void {
    this.send({ type: 'set_variant', name })
  }

  /** Ask the server to switch the netem profile (manual mode). */
  sendSetProfile(name: string): void {
    this.send({ type: 'set_profile', name })
  }

  private dispatch(msg: ServerMessage): void {
    const h = this.handlers
    switch (msg.type) {
      case 'wait':
        return h.onWait()
      case 'paired':
        return h.onPaired(msg.offer)
      case 'signal':
        return h.onSignal(msg.data)
      case 'peer_left':
        return h.onPeerLeft()
      case 'full':
        return h.onFull()
      case 'clear':
        return h.onClear()
      case 'profiles':
        return h.onProfiles(msg.profiles, msg.current)
      case 'profile_changed':
        return h.onProfileChanged(msg.name)
      case 'set_variant':
        return h.onSetVariant(msg.name)
    }
  }

  /**
   * Messages sent while the socket is not open are dropped. That only
   * affects a "clear" clicked before connecting: signals are only sent
   * after `paired`, which itself arrives over the open socket.
   */
  private send(msg: ClientMessage): void {
    if (this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(msg))
    }
  }
}
