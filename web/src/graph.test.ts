import { describe, expect, it } from 'vitest'
import { parseDelayMs } from './graph'

describe('parseDelayMs', () => {
  it('reads the first delay of a netem argument string', () => {
    expect(parseDelayMs('delay 30ms loss 10%')).toBe(30)
    expect(parseDelayMs('delay 80ms 30ms distribution normal loss 5%')).toBe(80)
    expect(parseDelayMs('delay 1s')).toBe(1000)
    expect(parseDelayMs('delay 500us')).toBe(0.5)
  })
  it('is null without a delay', () => {
    expect(parseDelayMs('')).toBeNull()
    expect(parseDelayMs('loss 5%')).toBeNull()
  })
})
