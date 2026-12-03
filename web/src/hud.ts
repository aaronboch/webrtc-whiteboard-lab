// Top bar: HUD on the left (variant, connection state, op counters) and the
// control bar on the right (docs/plan/01-architecture.md §2 "Live controls").
// The network profile dropdown only appears in manual mode, when the server
// sends the profile list (step 3.6).

export interface HudOptions {
  variant: string
  /** All variants; clicking the badge offers them (only with showControls). */
  variants: string[]
  /** False in automated runs (?auto=1): no buttons, HUD only. */
  showControls: boolean
  /** Clear only this peer's canvas and counters. */
  onClearLocal(): void
  /** Clear both peers (sent via the signaling server, not the DataChannel). */
  onClearAll(): void
  /** Toggle true color / latency heatmap (also on the H key). */
  onToggleView(): void
  /** Show/hide the packet strip (also on the P key). */
  onToggleStrip(): void
  /** Show/hide the dashed gap lines (also on the G key). */
  onToggleGaps(): void
  /** Show/hide the live latency graph (also on the L key). */
  onToggleGraph(): void
  /** Ask for another netem profile; the HUD changes on the server's answer. */
  onSelectProfile(name: string): void
  /** Switch both peers to another variant (clears both boards). */
  onSelectVariant(name: string): void
}

export class Hud {
  private requested: string
  private active: string | null = null
  private readonly variantEl: HTMLButtonElement
  private readonly variantMenu: HTMLElement
  private readonly mismatchEl: HTMLElement
  private readonly stateEl: HTMLElement
  private readonly countsEl: HTMLElement
  private readonly viewButton: HTMLButtonElement
  private readonly stripButton: HTMLButtonElement
  private readonly gapsButton: HTMLButtonElement
  private readonly graphButton: HTMLButtonElement
  private readonly profileLabel: HTMLElement
  private readonly profileSelect: HTMLSelectElement

  constructor(container: HTMLElement, options: HudOptions) {
    container.innerHTML = `
      <div class="hud">
        <span class="variant-picker">
          <button type="button" class="variant badge"></button>
          <div class="variant-menu" hidden></div>
        </span>
        <span class="mismatch"></span>
        <span class="state"></span>
        <span class="counts"></span>
      </div>
      <div class="controls">
        <label class="profile" hidden title="netem profile on both peers (switched live by the server)">
          Network <select></select>
        </label>
        <button data-action="clear-local">Clear local</button>
        <button data-action="clear-all">Clear all</button>
        <button data-action="view" title="Toggle the latency heatmap (key H)">Heatmap (H)</button>
        <button data-action="strip" title="Packet strip of the last 200 received ops (key P)">Strip (P)</button>
        <button data-action="gaps" title="Dashed lines where received strokes miss ops (key G)">Gaps (G)</button>
        <button data-action="graph" title="Live latency graph of the last 10 s (key L)">Graph (L)</button>
      </div>`
    this.requested = options.variant
    this.variantEl = container.querySelector<HTMLButtonElement>('.variant')!
    this.variantMenu = container.querySelector<HTMLElement>('.variant-menu')!
    this.setupVariantMenu(options)
    this.mismatchEl = container.querySelector('.mismatch')!
    this.stateEl = container.querySelector('.state')!
    this.countsEl = container.querySelector('.counts')!

    const controls = container.querySelector<HTMLElement>('.controls')!
    controls.hidden = !options.showControls
    controls.querySelector('[data-action="clear-local"]')!
      .addEventListener('click', () => options.onClearLocal())
    controls.querySelector('[data-action="clear-all"]')!
      .addEventListener('click', () => options.onClearAll())
    this.viewButton = controls.querySelector<HTMLButtonElement>('[data-action="view"]')!
    this.viewButton.addEventListener('click', () => options.onToggleView())
    this.stripButton = controls.querySelector<HTMLButtonElement>('[data-action="strip"]')!
    this.stripButton.addEventListener('click', () => options.onToggleStrip())
    this.gapsButton = controls.querySelector<HTMLButtonElement>('[data-action="gaps"]')!
    this.gapsButton.addEventListener('click', () => options.onToggleGaps())
    this.graphButton = controls.querySelector<HTMLButtonElement>('[data-action="graph"]')!
    this.graphButton.addEventListener('click', () => options.onToggleGraph())
    this.profileLabel = controls.querySelector<HTMLElement>('.profile')!
    this.profileSelect = this.profileLabel.querySelector('select')!
    this.profileSelect.addEventListener('change', () => {
      options.onSelectProfile(this.profileSelect.value)
      // Disabled until the server confirms with profile_changed.
      this.profileSelect.disabled = true
    })

    this.setVariant(null)
    this.setCounts(0, 0)
  }

  /**
   * The variant the open channel actually runs (from `dc.label`), or null
   * while not connected. Not connected: the requested variant, greyed out.
   * Connected: the active variant in its color, plus a warning if it
   * differs from what this page asked for (the offerer's variant wins).
   */
  setVariant(active: string | null): void {
    this.active = active
    const shown = active ?? this.requested
    this.variantEl.textContent = shown
    this.variantEl.dataset.variant = shown
    this.variantEl.classList.toggle('pending', active === null)
    this.variantEl.title = (active === null
      ? 'requested variant; not connected yet'
      : 'variant of the open DataChannel')
      + (this.variantEl.disabled ? '' : ' (click to switch)')
    const mismatch = active !== null && active !== this.requested
    this.mismatchEl.textContent = mismatch ? `page asked for ${this.requested}` : ''
    this.mismatchEl.hidden = !mismatch
  }

  /** After a live switch request: the variant this page now asks for. */
  setRequestedVariant(variant: string): void {
    this.requested = variant
    this.setVariant(this.active)
  }

  /**
   * The badge opens a menu of all variants, each in its badge color.
   * Automated runs (no controls) get a plain, disabled badge.
   */
  private setupVariantMenu(options: HudOptions): void {
    const badge = this.variantEl
    const menu = this.variantMenu
    badge.disabled = !options.showControls
    for (const name of options.variants) {
      const item = document.createElement('button')
      item.type = 'button'
      item.className = 'badge'
      item.textContent = name
      item.dataset.variant = name
      item.addEventListener('click', () => {
        menu.hidden = true
        if (name !== this.active) options.onSelectVariant(name)
      })
      menu.append(item)
    }
    badge.addEventListener('click', () => {
      menu.hidden = !menu.hidden
      for (const item of menu.querySelectorAll<HTMLElement>('.badge')) {
        item.classList.toggle('current', item.dataset.variant === this.active)
      }
    })
    // Close on a click elsewhere or Escape.
    document.addEventListener('click', (event) => {
      if (!badge.parentElement!.contains(event.target as Node)) menu.hidden = true
    })
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') menu.hidden = true
    })
  }

  /** Manual mode: fill and show the profile dropdown. */
  setProfiles(names: string[], current: string): void {
    this.profileSelect.replaceChildren(...names.map((name) => new Option(name, name)))
    this.setProfile(current)
    this.profileLabel.hidden = false
  }

  /** The profile netem currently runs (both peers show the same). */
  setProfile(name: string): void {
    this.profileSelect.value = name
    this.profileSelect.disabled = false
  }

  /** Show which view is active (pressed look on the heatmap button). */
  setHeatmap(on: boolean): void {
    this.viewButton.classList.toggle('active', on)
  }

  /** Pressed look while the strip / the gap lines are shown. */
  setStrip(on: boolean): void {
    this.stripButton.classList.toggle('active', on)
  }

  setGaps(on: boolean): void {
    this.gapsButton.classList.toggle('active', on)
  }

  setGraph(on: boolean): void {
    this.graphButton.classList.toggle('active', on)
  }

  /** Connection state, e.g. "waiting for partner" or "channel open". */
  setState(text: string): void {
    this.stateEl.textContent = text
  }

  /** Ops sent and distinct ops received (from the metrics). */
  setCounts(sent: number, received: number): void {
    this.countsEl.textContent = `sent ${sent} · received ${received}`
  }
}
