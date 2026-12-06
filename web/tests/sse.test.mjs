import assert from 'node:assert/strict'
import test from 'node:test'
import { SseParser } from '../src/sse.ts'

test('reassembles split CRLF, multiline data and multiple events', () => {
  const parser = new SseParser()
  assert.deepEqual(parser.feed('id: 7\r'), [])
  assert.deepEqual(parser.feed('\nevent: output.delta\r\ndata: {"text":\r\ndata: "hello"}\r\n'), [])
  assert.deepEqual(parser.feed('\r\n: heartbeat\n\nid: 8\nevent: run.completed\ndata: {}\n\n'), [
    { id: '7', event: 'output.delta', data: '{"text":\n"hello"}' },
    { id: '8', event: 'run.completed', data: '{}' },
  ])
})

test('an EOF fragment is never dispatched by a new connection parser', () => {
  assert.deepEqual(new SseParser().feed('id: 9\nevent: run.completed\ndata: {}\n'), [])
  assert.deepEqual(new SseParser().feed('id: 9\revent: run.completed\rdata: {}\r\r\n'), [
    { id: '9', event: 'run.completed', data: '{}' },
  ])
})

test('normal EOF finishes a bare CR terminator and discards incomplete events', () => {
  const complete = new SseParser()
  assert.deepEqual(complete.feed('id: 10\rdata: {}\r\r'), [])
  assert.deepEqual(complete.finish(), [{ id: '10', event: 'message', data: '{}' }])
  const incomplete = new SseParser()
  incomplete.feed('data: {}\r')
  assert.deepEqual(incomplete.finish(), [])
})
