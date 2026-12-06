export type SseFrame = { event: string; id: string; data: string }

export class SseParser {
  private pending = ''
  private event = 'message'
  private id = ''
  private data: string[] = []

  finish(): SseFrame[] {
    // EOF 决定末尾的 CR 不会再组成 CRLF。未结束的事件继续丢弃。
    return this.pending.endsWith('\r') ? this.feed('\n') : []
  }

  feed(chunk: string): SseFrame[] {
    this.pending += chunk
    if (this.pending.length > 1_048_576) throw new Error('SSE buffer limit')
    const frames: SseFrame[] = []
    let start = 0
    for (let i = 0; i < this.pending.length; i++) {
      if (this.pending[i] !== '\n' && this.pending[i] !== '\r') continue
      if (this.pending[i] === '\r' && i + 1 === this.pending.length) break
      const line = this.pending.slice(start, i)
      if (this.pending[i] === '\r' && this.pending[i + 1] === '\n') i++
      start = i + 1
      if (!line) {
        if (this.data.length) frames.push({ event: this.event, id: this.id, data: this.data.join('\n') })
        this.event = 'message'
        this.data = []
        continue
      }
      const colon = line.indexOf(':')
      const field = colon < 0 ? line : line.slice(0, colon)
      const value = colon < 0 ? '' : line.slice(colon + 1).replace(/^ /, '')
      if (field === 'data') this.data.push(value)
      if (field === 'event') this.event = value || 'message'
      if (field === 'id' && !value.includes('\0')) this.id = value
    }
    this.pending = this.pending.slice(start)
    return frames
  }
}
