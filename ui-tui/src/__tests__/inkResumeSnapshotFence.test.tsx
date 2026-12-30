import { PassThrough } from 'node:stream'

import { renderSync, Text } from '@hermes/ink'
import { RECONNECT_BASE_MS } from '@hermes/shared/gateway-client'
import React from 'react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const { FakeWebSocket } = vi.hoisted(() => {
  class FakeWebSocket {
    static OPEN = 1
    static CLOSED = 3
    static instances: FakeWebSocket[] = []
    readyState = 0
    sent: string[] = []
    private listeners = new Map<string, Array<(event: any) => void>>()

    constructor(readonly url: string) { FakeWebSocket.instances.push(this) }

    addEventListener(type: string, callback: (event: any) => void) { this.listeners.set(type, [...(this.listeners.get(type) ?? []), callback]) }

    removeEventListener() {}

    send(payload: string) { this.sent.push(payload) }

    close(code = 1000) { this.readyState = FakeWebSocket.CLOSED; this.emit('close', { code }) }

    open() { this.readyState = FakeWebSocket.OPEN; this.emit('open', {}) }

    message(data: string) { this.emit('message', { data }) }

    private emit(type: string, event: any) { for (const callback of this.listeners.get(type) ?? []) { callback(event) } }
  }

  return { FakeWebSocket }
})

vi.mock('undici', () => ({ WebSocket: FakeWebSocket }))

import { createGatewayEventHandler } from '../app/createGatewayEventHandler.js'
import { createSlashHandler } from '../app/createSlashHandler.js'
import { getUiState, patchUiState, resetUiState } from '../app/uiStore.js'
import { useSessionLifecycle } from '../app/useSessionLifecycle.js'
import { GatewayClient } from '../gatewayClient.js'

const originalWebSocket = globalThis.WebSocket
beforeEach(() => { (globalThis as { WebSocket?: unknown }).WebSocket = FakeWebSocket as unknown as typeof WebSocket })
afterEach(() => { FakeWebSocket.instances = []; vi.useRealTimers(); resetUiState(); (globalThis as { WebSocket?: unknown }).WebSocket = originalWebSocket })

function mountSession(gw: GatewayClient) {
  let lifecycle!: ReturnType<typeof useSessionLifecycle>
  const history: unknown[][] = []

  function Harness() {
    lifecycle = useSessionLifecycle({ colsRef: { current: 80 }, composerActions: { setComposerTokens: vi.fn() }, gw, rpc: vi.fn(),
      scrollRef: { current: null }, panel: vi.fn(), sys: vi.fn(), setHistoryItems: (items: unknown[]) => history.push(items),
      setLastUserMsg: vi.fn(), setSessionStartedAt: vi.fn(), setStickyPrompt: vi.fn(), setVoiceProcessing: vi.fn(), setVoiceRecording: vi.fn() } as any)

    return <Text>session</Text>
  }

  const instance = renderSync(<Harness />, { stdin: new PassThrough() as any,
    stdout: Object.assign(new PassThrough(), { columns: 80, rows: 20, isTTY: false }) as any, stderr: new PassThrough() as any, patchConsole: false })

  return { instance, lifecycle, history }
}

function wireRecovery(gw: GatewayClient, lifecycle: ReturnType<typeof useSessionLifecycle>, recoverSidRef: { current: string | null }) {
  const submit = vi.fn()
  const newSession = vi.fn()
  const resumeById = vi.fn(lifecycle.resumeById)
  const onEvent = createGatewayEventHandler({
    composer: { setInput: vi.fn() },
    gateway: { gw, rpc: async () => null },
    session: { STARTUP_RESUME_ID: '', colsRef: { current: 80 }, newSession, recoverSidRef,
      resetSession: lifecycle.resetSession, resumeById, setCatalog: vi.fn() },
    submission: { submitLiteralRef: { current: submit }, submitRef: { current: submit } },
    system: { bellOnComplete: false, sys: vi.fn() },
    transcript: { appendMessage: vi.fn(), panel: vi.fn(), setHistoryItems: vi.fn() },
    voice: { setProcessing: vi.fn(), setRecording: vi.fn(), setVoiceEnabled: vi.fn(), setVoiceTts: vi.fn() }
  })
  gw.on('event', onEvent)
  return { submit, newSession, resumeById }
}

it.each(['rejected', 'superseded', 'successful'])('recovery with a retained runtime sid: %s resume', async outcome => {
  vi.useFakeTimers()
  const gw = new GatewayClient()
  gw.isCanonical = true
  let resolveFirst!: (snapshot: unknown) => void
  let rejectFirst!: (error: Error) => void
  let resolveNext!: (snapshot: unknown) => void
  const first = new Promise((resolve, reject) => { resolveFirst = resolve; rejectFirst = reject })
  const next = new Promise(resolve => { resolveNext = resolve })
  const resumes = [first, next]
  const request = vi.spyOn(gw, 'request').mockImplementation(method =>
    method === 'session.resume' ? resumes.shift()! : Promise.resolve({})
  )
  const resumeCalls = () => request.mock.calls.filter(([method]) => method === 'session.resume')
  const { lifecycle, instance } = mountSession(gw)
  patchUiState({ sid: 'runtime-old', storedSid: 'stored', gatewayConnected: false })
  const recoverSidRef = { current: getUiState().storedSid }
  const { submit, newSession, resumeById } = wireRecovery(gw, lifecycle, recoverSidRef)
  const ready = async () => {
    gw.emit('event', { type: 'gateway.ready', payload: {} })
    await vi.advanceTimersByTimeAsync(0)
  }
  const snapshot = { session_id: 'runtime-new', stored_session_id: 'stored', messages: [] }

  try {
    await ready()
    expect(request).toHaveBeenCalledWith('session.resume', { cols: 80, session_id: 'stored' })
    if (outcome === 'superseded') { await ready() }
    if (outcome === 'rejected') {
      rejectFirst(new Error('resume refused'))
    } else {
      resolveFirst(snapshot)
    }
    await resumeById.mock.results[0]!.value
    await vi.advanceTimersByTimeAsync(0)

    if (outcome !== 'successful') {
      expect(getUiState().sid).toBe('runtime-old')
      const pending = recoverSidRef.current
      if (outcome === 'rejected') { await ready() }
      expect({ pending, retry: resumeCalls()[1] }).toEqual({
        pending: 'stored', retry: ['session.resume', { cols: 80, session_id: 'stored' }]
      })
      resolveNext(snapshot)
      await resumeById.mock.results[1]!.value
      await vi.advanceTimersByTimeAsync(0)
    }

    expect(getUiState().sid).toBe('runtime-new')
    expect(recoverSidRef.current).toBeNull()
    expect(resumeCalls()).toHaveLength(outcome === 'successful' ? 1 : 2)
    expect(request.mock.calls.filter(([method]) => method !== 'shared_metrics.startup_latency')).toEqual(resumeCalls())
    expect(newSession).not.toHaveBeenCalled()
    expect(submit).not.toHaveBeenCalled()
  } finally { instance.unmount(); gw.kill() }
})

it.each(['lost reply', 'missing runtime', 'other 4001', 'foreign', 'stale', 'switched history', 'no stored id', 'other code', 'ownership', 'missing without data', 'already recovering'])(
  'slash recovery: %s', async scenario => {
    vi.useFakeTimers()
    const gw = new GatewayClient(async () => ({ url: 'ws://gateway.test/api/ws', protocols: [], instance_id: 'owner', profile_id: 'fixture' }))
    const { lifecycle, instance, history } = mountSession(gw)
    const request = vi.spyOn(gw, 'request')
    const ticks = () => vi.advanceTimersByTimeAsync(0)
    const frames = (socket: InstanceType<typeof FakeWebSocket>) => socket.sent.map(text => JSON.parse(text) as {
      id: string; method: string; params: { session_id?: string; command?: string }
    })
    const open = async () => {
      const socket = FakeWebSocket.instances.at(-1)!
      socket.open()
      await ticks()
      const describe = frames(socket).find(frame => frame.method === 'runtime.describe')!
      socket.message(JSON.stringify({ jsonrpc: '2.0', id: describe.id, result: { session_create: { sources: ['tui'], parameters: [] } } }))
      await ticks()
      return socket
    }

    try {
      gw.start(); gw.drain()
      await ticks()
      let socket = await open()
      patchUiState({ sid: 'runtime-old', storedSid: scenario === 'no stored id' ? null : 'stored', gatewayConnected: true })
      const recoverSidRef = { current: null as string | null }
      const { resumeById, submit, newSession } = wireRecovery(gw, lifecycle, recoverSidRef)
      gw.on('exit', () => {
        recoverSidRef.current = getUiState().storedSid
        patchUiState({ gatewayConnected: false })
      })
      const sys = vi.fn()
      const slash = createSlashHandler({
        slashFlightRef: { current: 0 }, gateway: { gw, rpc: async () => null },
        composer: {
          appendPaste: vi.fn(), appendText: vi.fn(), attachClipboardImage: vi.fn(), attachImagePath: vi.fn(), attachImagePaths: vi.fn(),
          enqueue: submit, hasSelection: false, openEditor: vi.fn(), queueRef: { current: [] }, setInput: vi.fn(),
          submitAfterPaste: submit,
          selection: { captureScrolledRows: vi.fn(), clearSelection: vi.fn(), copySelection: vi.fn(), copySelectionNoClear: vi.fn(),
            getState: vi.fn(), shiftAnchor: vi.fn(), shiftSelection: vi.fn(), version: vi.fn() }
        },
        local: { catalog: null, getHistoryItems: vi.fn(), getLastUserMsg: vi.fn(), maybeWarn: vi.fn(), setCatalog: vi.fn() },
        session: { closeSession: vi.fn(), die: vi.fn(), dieWithCode: vi.fn(), guardBusySessionSwitch: vi.fn(), newLiveSession: vi.fn(),
          newSession, resetVisibleHistory: vi.fn(), resumeById, setSessionStartedAt: vi.fn() },
        transcript: { page: vi.fn(), panel: vi.fn(), send: submit, setHistoryItems: vi.fn(), sys, trimLastExchange: vi.fn() },
        voice: { setVoiceEnabled: vi.fn(), setVoiceRecordKey: vi.fn(), setVoiceTts: vi.fn() }
      })
      slash('/fixture-action')
      await ticks()
      const action = frames(socket).find(frame => frame.method === 'slash.exec')!
      expect(action.params).toMatchObject({ command: 'fixture-action', session_id: 'runtime-old' })
      const messages: { role: string; content: string }[] = []
      if (scenario === 'lost reply') {
        // Commit the synthetic owner's effect before dropping the reply. Only the snapshot can show it.
        messages.push({ role: 'assistant', content: `Applied ${action.params.command}` })
        socket.close(1006)
        await vi.advanceTimersByTimeAsync(RECONNECT_BASE_MS + 100)
        socket = await open()
      } else {
        if (scenario === 'stale') { patchUiState({ sid: 'elsewhere', storedSid: 'another' }) }
        if (scenario === 'switched history') { patchUiState({ storedSid: 'another' }) }
        const error = {
          code: scenario === 'other code' ? 4007 : 4001,
          message: scenario === 'other 4001' ? 'slug is required' : scenario === 'ownership'
            ? 'session not found or not owned by this transport' : 'session not found',
          data: scenario === 'missing without data' ? undefined : { session_id: scenario === 'foreign' ? 'another' : 'runtime-old' }
        }
        const refusal = JSON.stringify({ jsonrpc: '2.0', id: action.id, error })
        socket.message(refusal)
        socket.message(refusal)
        await ticks()
        if (scenario === 'already recovering') {
          slash('/fixture-second')
          await ticks()
          const second = frames(socket).find(frame => frame.params?.command === 'fixture-second' && frame.method === 'slash.exec')!
          socket.message(JSON.stringify({ jsonrpc: '2.0', id: second.id, error }))
          await ticks()
          expect(resumeById).toHaveBeenCalledTimes(1)
        }
        expect(FakeWebSocket.instances).toHaveLength(1)
        expect(socket.readyState).toBe(FakeWebSocket.OPEN)
      }
      if (scenario === 'lost reply' || scenario === 'missing runtime' || scenario === 'missing without data' || scenario === 'already recovering') {
        const resume = frames(socket).find(frame => frame.method === 'session.resume')
        expect(resume?.params.session_id).toBe('stored')
        socket.message(JSON.stringify({ jsonrpc: '2.0', id: resume!.id, result: {
          session_id: 'runtime-new', stored_session_id: 'stored', messages, prompts: [], running: false,
          authority_epoch: 1, execution_generation: 2, replay_epoch: 'epoch', last_sequence: 4
        } }))
        await ticks()
        expect(getUiState().sid).toBe('runtime-new')
        if (scenario === 'lost reply') {
          expect(history.at(-1)).toContainEqual(expect.objectContaining({ text: 'Applied fixture-action' }))
        }
        expect(resumeById).toHaveBeenCalledTimes(1)
        expect(sys.mock.calls.flat().join(' ')).not.toMatch(/try again|type \/resume/i)
      } else {
        expect(resumeById).not.toHaveBeenCalled()
      }
      const commands = scenario === 'already recovering' ? ['fixture-action', 'fixture-second'] : ['fixture-action']
      expect(request.mock.calls.filter(([method]) => ['slash.exec', 'command.dispatch', 'prompt.submit'].includes(method)))
        .toEqual(commands.map(command => ['slash.exec', { command, session_id: 'runtime-old' }]))
      expect(FakeWebSocket.instances.flatMap(frames).filter(frame => frame.method === 'slash.exec')).toHaveLength(commands.length)
      expect(newSession).not.toHaveBeenCalled()
      expect(submit).not.toHaveBeenCalled()
    } finally { instance.unmount(); gw.kill() }
  }
)

// B2-19: fanout frames published after the owner's resume snapshot can reach the socket before the
// resume reply. Ink holds the session's frames during the attach and, after applying the snapshot,
// replays only those after it (same replay_epoch, seq > last_sequence): the turn's completion is not
// lost to the snapshot's running:true, and frames the snapshot already contains are not applied twice.
it('a completion that beats the resume reply is replayed after the snapshot, covered frames are dropped', async () => {
  vi.useFakeTimers()
  delete process.env.HERMES_TUI_GATEWAY_URL
  delete process.env.HERMES_TUI_SIDECAR_URL
  const gw = new GatewayClient(async () => ({ url: 'ws://gateway.test/api/ws', protocols: [], instance_id: 'owner', profile_id: 'fixture' }))
  const events: any[] = []
  gw.on('event', event => events.push(event))
  const { lifecycle, instance } = mountSession(gw)

  try {
    gw.start(); gw.drain()
    await vi.advanceTimersByTimeAsync(0)
    const socket = FakeWebSocket.instances[0]!
    socket.open()
    await vi.advanceTimersByTimeAsync(0)
    const frames = () => socket.sent.map(text => JSON.parse(text) as { id: number; method: string })
    const reply = (method: string, result: unknown) => socket.message(JSON.stringify({ jsonrpc: '2.0', id: frames().find(f => f.method === method)!.id, result }))
    reply('runtime.describe', { session_create: { sources: ['tui'], parameters: [] } })
    await vi.advanceTimersByTimeAsync(0)

    lifecycle.resumeById('s')
    await vi.advanceTimersByTimeAsync(0)

    const fanout = (type: string, seq: number, payload: Record<string, unknown>) => socket.message(JSON.stringify({ jsonrpc: '2.0', method: 'event',
      params: { type, session_id: 's', replay_epoch: 'r1', seq, authority_epoch: 1, execution_generation: 2, payload } }))

    fanout('message.delta', 5, { text: 'already in the snapshot' })
    fanout('message.complete', 6, { text: 'final answer' })
    await vi.advanceTimersByTimeAsync(0)
    expect(events.filter(event => event.session_id === 's')).toEqual([])

    reply('session.resume', { session_id: 's', stored_session_id: 's', running: true, authority_epoch: 1, execution_generation: 2,
      replay_epoch: 'r1', last_sequence: 5, messages: [], prompts: [], info: {} })
    await vi.advanceTimersByTimeAsync(0)
    expect(getUiState().sid).toBe('s')
    expect(events.filter(event => event.session_id === 's').map(event => [event.type, event.seq])).toEqual([['message.complete', 6]])
  } finally { instance.unmount(); gw.kill() }
})
