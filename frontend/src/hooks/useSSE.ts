/** 房间级事件流 SSE Hook。 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { Dispatch, RefObject, SetStateAction } from 'react'
import { getApiBaseUrl } from '@/lib/apiConfig'
import {
  resolveAuthNoticeByCode,
  resolveAuthNoticeByReason,
  shouldSuppressAuthNoticeByReason,
  triggerSessionInvalidation,
} from '@/lib/authSession'
import { registerSSEDisconnect, unregisterSSEDisconnect } from '@/lib/sseRuntime'
import { probeSSESession } from '@/lib/sseSessionProbe'
import { useSSEStore } from '@/store/sseStore'
import { getAuthFlowEpoch } from '@/store/useStore'

const SSE_RECONNECT_BASE_DELAY_MS = 1000
const SSE_RECONNECT_MAX_DELAY_MS = 30000

export interface SSEEventEnvelope {
  room: string
  seq: number
  event: string
  data: Record<string, unknown>
  timestamp?: string
  origin?: string
  seq_source?: string
  actor_client_id?: string
  change_id?: string
}

export type SSEEventHandler = (event: SSEEventEnvelope) => void

export interface SSEOptions {
  rooms: string[]
  handlers: Record<string, SSEEventHandler>
  autoConnect?: boolean
  summaryOnly?: boolean
  withCredentials?: boolean
  onReconnect?: () => void
  onStreamStale?: () => void
}

type SeqProcessResult = {
  hasGap: boolean
  isDuplicateOrOld: boolean
}

let sseConnectionCounter = 0

function createSSEConnectionKey(): string {
  sseConnectionCounter += 1
  return `sse-${sseConnectionCounter}`
}

function useLatestRef<T>(value: T): RefObject<T> {
  const ref = useRef(value)

  useEffect(() => {
    ref.current = value
  }, [value])

  return ref
}

function useStableSSEConfig(args: {
  handlers: Record<string, SSEEventHandler>
  rooms: string[]
}) {
  const { handlers, rooms } = args
  const roomsKey = useMemo(() => {
    const normalized = Array.from(
      new Set(
        rooms
          .map((room) => room.trim())
          .filter(Boolean),
      ),
    ).sort()
    return normalized.join(',')
  }, [rooms])

  const stableRooms = useMemo(() => (roomsKey ? roomsKey.split(',') : []), [roomsKey])
  const eventTypesKey = useMemo(() => {
    const normalized = Array.from(
      new Set(
        Object.keys(handlers)
          .map((eventType) => eventType.trim())
          .filter(Boolean),
      ),
    ).sort()
    return normalized.join(',')
  }, [handlers])
  const stableEventTypes = useMemo(
    () => (eventTypesKey ? eventTypesKey.split(',') : []),
    [eventTypesKey],
  )

  return {
    roomsKey,
    stableEventTypes,
    stableRooms,
  }
}

function useResetRoomTracking(args: {
  lastSequenceSourceByRoomRef: RefObject<Record<string, string>>
  lastSeqByRoomRef: RefObject<Record<string, number>>
  roomsKey: string
}) {
  const { lastSequenceSourceByRoomRef, lastSeqByRoomRef, roomsKey } = args

  useEffect(() => {
    lastSequenceSourceByRoomRef.current = {}
    lastSeqByRoomRef.current = {}
  }, [lastSequenceSourceByRoomRef, lastSeqByRoomRef, roomsKey])
}

function buildEventsUrl(args: {
  lastSeqByRoom: Record<string, number>
  roomsKey: string
  summaryOnly: boolean
}): string {
  const { lastSeqByRoom, roomsKey, summaryOnly } = args
  const base = getApiBaseUrl().replace(/\/$/, '')
  const qs = new URLSearchParams({ rooms: roomsKey })
  if (summaryOnly) qs.set('view', 'summary')

  if (Object.keys(lastSeqByRoom).length > 0) {
    qs.set('last_seq_by_room', JSON.stringify(lastSeqByRoom))
  }

  return `${base}/events?${qs.toString()}`
}

function buildLastSeqSnapshot(args: {
  lastSeqByRoomRef: RefObject<Record<string, number>>
  stableRooms: string[]
}): Record<string, number> {
  const { lastSeqByRoomRef, stableRooms } = args

  return stableRooms.reduce<Record<string, number>>((snapshot, room) => {
    const seq = lastSeqByRoomRef.current[room] ?? 0
    if (seq > 0) {
      snapshot[room] = seq
    }
    return snapshot
  }, {})
}

function processSeqByConnection(args: {
  lastSequenceSourceByRoomRef: RefObject<Record<string, string>>
  lastSeqByRoomRef: RefObject<Record<string, number>>
  sequenceSource?: string
  room: string
  seq: number
}): SeqProcessResult {
  const { lastSequenceSourceByRoomRef, lastSeqByRoomRef, sequenceSource, room, seq } = args
  const previousSource = lastSequenceSourceByRoomRef.current[room]
  const previousSeq = lastSeqByRoomRef.current[room] ?? 0
  const sourceChanged = Boolean(sequenceSource && previousSource && sequenceSource !== previousSource)
  if (!sourceChanged && seq <= previousSeq) {
    return { hasGap: false, isDuplicateOrOld: true }
  }
  if (sequenceSource) lastSequenceSourceByRoomRef.current[room] = sequenceSource
  lastSeqByRoomRef.current[room] = seq
  // Redis/local counters are independent. Reset the watermark and refresh the
  // snapshot once; subsequent events from the new source can be accepted.
  return {
    hasGap: sourceChanged || (previousSeq > 0 && seq > previousSeq + 1),
    isDuplicateOrOld: false,
  }
}

function markCurrentStreamStale(args: {
  markRoomStale: (room: string) => void
  onStreamStale?: () => void
  room?: string
  stableRooms: string[]
}) {
  const { markRoomStale, onStreamStale, room, stableRooms } = args
  if (onStreamStale) {
    onStreamStale()
    return
  }
  if (room) {
    markRoomStale(room)
    return
  }
  stableRooms.forEach((stableRoom) => markRoomStale(stableRoom))
}

function attachConnectedListener(args: {
  connectionKey: string
  es: EventSource
  markRoomStale: (room: string) => void
  onConnected: () => void
  onConnectionSuccess: () => void
  onReconnect?: () => void
  onStreamStale?: () => void
  openedOnceRef: RefObject<boolean>
  registerConnection: (connectionKey: string, clientId: string) => void
  setReconnectCount: Dispatch<SetStateAction<number>>
  stableRooms: string[]
}) {
  const {
    connectionKey,
    es,
    markRoomStale,
    onConnected,
    onConnectionSuccess,
    onReconnect,
    onStreamStale,
    openedOnceRef,
    registerConnection,
    setReconnectCount,
    stableRooms,
  } = args

  es.addEventListener('connected', (evt) => {
    try {
      const payload = JSON.parse(String(evt.data)) as { client_id?: string }
      registerConnection(connectionKey, payload.client_id ?? 'unknown')
      onConnected()
      onConnectionSuccess()

      if (openedOnceRef.current) {
        setReconnectCount((previousCount) => previousCount + 1)
        if (onReconnect) {
          onReconnect()
        } else {
          markCurrentStreamStale({ markRoomStale, onStreamStale, stableRooms })
        }
      }
      openedOnceRef.current = true
    } catch {
      registerConnection(connectionKey, 'unknown')
      onConnected()
      onConnectionSuccess()
    }
  })
}

function attachAuthInvalidListener(args: {
  disconnect: () => void
  es: EventSource
}) {
  const { disconnect, es } = args

  es.addEventListener('auth.invalid', (evt) => {
    let reason = 'session_revoke'
    let code = ''
    try {
      const payload = JSON.parse(String(evt.data)) as { code?: string; reason?: string }
      reason = payload.reason || reason
      code = payload.code || ''
    } catch {
      // 解析失败时沿用默认失效原因。
    }

    const notice = shouldSuppressAuthNoticeByReason(reason)
      ? ''
      : resolveAuthNoticeByCode(
        code || undefined,
        resolveAuthNoticeByReason(reason, '登录状态已失效，请重新登录'),
      )

    disconnect()
    void triggerSessionInvalidation({ notice, skipApi: true })
  })
}

function attachBusinessEventListeners(args: {
  es: EventSource
  handlersRef: RefObject<Record<string, SSEEventHandler>>
  lastSequenceSourceByRoomRef: RefObject<Record<string, string>>
  lastSeqByRoomRef: RefObject<Record<string, number>>
  markRoomStale: (room: string) => void
  onStreamStale?: () => void
  stableEventTypes: string[]
  stableRooms: string[]
}) {
  const {
    es,
    handlersRef,
    lastSequenceSourceByRoomRef,
    lastSeqByRoomRef,
    markRoomStale,
    onStreamStale,
    stableEventTypes,
    stableRooms,
  } = args

  es.addEventListener('stale', () => {
    lastSeqByRoomRef.current = {}
    lastSequenceSourceByRoomRef.current = {}
    markCurrentStreamStale({ markRoomStale, onStreamStale, stableRooms })
  })

  stableEventTypes.forEach((eventType) => {
    es.addEventListener(eventType, (evt) => {
      try {
        const payload = JSON.parse(String(evt.data)) as SSEEventEnvelope
        const room = payload.room || stableRooms[0]
        const seq = Number(payload.seq ?? 0)

        if (room && seq > 0) {
          const seqResult = processSeqByConnection({
            lastSequenceSourceByRoomRef,
            lastSeqByRoomRef,
            sequenceSource: payload.seq_source ?? payload.origin,
            room,
            seq,
          })

          if (seqResult.isDuplicateOrOld) {
            return
          }
          if (seqResult.hasGap) {
            markCurrentStreamStale({ markRoomStale, onStreamStale, room, stableRooms })
            return
          }
        }

        const handler = handlersRef.current[eventType]
        if (!handler) {
          return
        }
        handler(payload)
      } catch (error) {
        console.error('[SSE] event parse/handle failed:', error)
      }
    })
  })
}

function attachReconnectOnErrorListener(args: {
  autoConnectRef: RefObject<boolean>
  connectRef: RefObject<() => void>
  connectionKeyRef: RefObject<string>
  disconnect: () => void
  disposedRef: RefObject<boolean>
  es: EventSource
  eventSourceRef: RefObject<EventSource | null>
  reconnectAttemptRef: RefObject<number>
  reconnectTimerRef: RefObject<ReturnType<typeof globalThis.setTimeout> | null>
  setIsConnected: Dispatch<SetStateAction<boolean>>
  unregisterConnection: (connectionKey: string) => void
}) {
  const {
    autoConnectRef,
    connectRef,
    connectionKeyRef,
    disconnect,
    disposedRef,
    es,
    eventSourceRef,
    reconnectAttemptRef,
    reconnectTimerRef,
    setIsConnected,
    unregisterConnection,
  } = args

  es.onerror = async () => {
    if (eventSourceRef.current !== es) {
      return
    }

    es.close()
    eventSourceRef.current = null
    unregisterConnection(connectionKeyRef.current)
    setIsConnected(false)

    if (!autoConnectRef.current || disposedRef.current) {
      return
    }

    const epoch = getAuthFlowEpoch()
    const apiBaseUrl = getApiBaseUrl().replace(/\/$/, '')
    const status = await probeSSESession(`${apiBaseUrl}/users/me`, epoch)
    if (eventSourceRef.current !== null) return
    if (epoch === getAuthFlowEpoch() && (status === 401 || status === 403)) {
      disconnect()
      void triggerSessionInvalidation({
        notice: '登录状态已失效，请重新登录',
        skipApi: true,
      })
      return
    }

    if (!autoConnectRef.current || disposedRef.current) {
      return
    }

    if (reconnectTimerRef.current !== null) {
      return
    }

    const delay = Math.min(
      SSE_RECONNECT_BASE_DELAY_MS * 2 ** reconnectAttemptRef.current,
      SSE_RECONNECT_MAX_DELAY_MS,
    )

    reconnectAttemptRef.current += 1

    reconnectTimerRef.current = globalThis.setTimeout(() => {
      reconnectTimerRef.current = null

      if (!disposedRef.current && autoConnectRef.current) {
        connectRef.current()
      }
    }, delay)
  }
}

function useStreamLifetime(
  autoConnect: boolean, connect: () => void, disconnect: () => void, disposedRef: RefObject<boolean>,
) {
  useEffect(() => {
    disposedRef.current = false
    // 切换标签页或 BFCache 暂存不等于退出，不改变这些场景下的错误探测和重连。
    const onPageHide = (event: PageTransitionEvent) => {
      if (event.persisted) return
      disposedRef.current = true
      disconnect()
    }
    window.addEventListener('pagehide', onPageHide)
    registerSSEDisconnect(disconnect)
    if (autoConnect) connect()
    return () => {
      disposedRef.current = true
      window.removeEventListener('pagehide', onPageHide)
      unregisterSSEDisconnect(disconnect)
      disconnect()
    }
  }, [autoConnect, connect, disconnect, disposedRef])
}

export function useSSE({
  rooms,
  handlers,
  autoConnect = true,
  summaryOnly = false,
  withCredentials = true,
  onReconnect,
  onStreamStale,
}: SSEOptions) {
  const eventSourceRef = useRef<EventSource | null>(null)
  const connectionKeyRef = useRef(createSSEConnectionKey())
  const openedOnceRef = useRef(false)
  const reconnectTimerRef = useRef<ReturnType<typeof globalThis.setTimeout> | null>(null)
  const reconnectAttemptRef = useRef(0)
  const connectRef = useRef<() => void>(() => undefined)
  const handlersRef = useLatestRef(handlers)
  const lastSequenceSourceByRoomRef = useRef<Record<string, string>>({})
  const lastSeqByRoomRef = useRef<Record<string, number>>({})
  const onReconnectRef = useLatestRef(onReconnect)
  const onStreamStaleRef = useLatestRef(onStreamStale)
  const autoConnectRef = useLatestRef(autoConnect)
  const disposedRef = useRef(false)
  const [isConnected, setIsConnected] = useState(false)
  const [reconnectCount, setReconnectCount] = useState(0)
  const markRoomStale = useSSEStore((state) => state.markRoomStale)
  const registerConnection = useSSEStore((state) => state.registerConnection)
  const unregisterConnection = useSSEStore((state) => state.unregisterConnection)
  const { roomsKey, stableEventTypes, stableRooms } = useStableSSEConfig({
    handlers,
    rooms,
  })
  useResetRoomTracking({
    lastSequenceSourceByRoomRef,
    lastSeqByRoomRef,
    roomsKey,
  })
  const clearReconnectTimer = useCallback(() => {
    if (reconnectTimerRef.current !== null) {
      globalThis.clearTimeout(reconnectTimerRef.current)
      reconnectTimerRef.current = null
    }
  }, [])

  const closeActiveSource = useCallback(() => {
    if (eventSourceRef.current) {
      eventSourceRef.current.close()
      eventSourceRef.current = null
    }
    unregisterConnection(connectionKeyRef.current)
  }, [unregisterConnection])
  const disconnect = useCallback(() => {
    clearReconnectTimer()
    closeActiveSource()
    setIsConnected(false)
  }, [clearReconnectTimer, closeActiveSource])

  const connect = useCallback(() => {
    clearReconnectTimer()
    closeActiveSource()
    if (!roomsKey) {
      return
    }
    const eventsUrl = buildEventsUrl({
      lastSeqByRoom: buildLastSeqSnapshot({
        lastSeqByRoomRef,
        stableRooms,
      }),
      roomsKey,
      summaryOnly,
    })
    const es = new EventSource(eventsUrl, { withCredentials })
    eventSourceRef.current = es

    attachConnectedListener({
      connectionKey: connectionKeyRef.current,
      es,
      markRoomStale,
      onConnected: () => {
        setIsConnected(true)
        lastSeqByRoomRef.current = {}
        lastSequenceSourceByRoomRef.current = {}
      },
      onConnectionSuccess: () => {
        reconnectAttemptRef.current = 0
      },
      onReconnect: onReconnectRef.current,
      onStreamStale: onStreamStaleRef.current,
      openedOnceRef,
      registerConnection,
      setReconnectCount,
      stableRooms,
    })
    attachAuthInvalidListener({
      disconnect,
      es,
    })
    attachBusinessEventListeners({
      es,
      handlersRef,
      lastSequenceSourceByRoomRef,
      lastSeqByRoomRef,
      markRoomStale,
      onStreamStale: onStreamStaleRef.current,
      stableEventTypes,
      stableRooms,
    })
    attachReconnectOnErrorListener({
      autoConnectRef,
      connectRef, // stable ref from useRef; won't trigger re-creation
      connectionKeyRef,
      disconnect,
      disposedRef,
      es,
      eventSourceRef,
      reconnectAttemptRef,
      reconnectTimerRef,
      setIsConnected,
      unregisterConnection,
    })
  }, [
    autoConnectRef,
    clearReconnectTimer,
    closeActiveSource,
    connectRef,
    disconnect,
    handlersRef,
    markRoomStale,
    onReconnectRef,
    onStreamStaleRef,
    registerConnection,
    roomsKey,
    stableEventTypes,
    stableRooms,
    summaryOnly,
    unregisterConnection,
    withCredentials,
  ])

  useEffect(() => {
    connectRef.current = connect
  }, [connect])

  useStreamLifetime(autoConnect, connect, disconnect, disposedRef)

  return { connect, disconnect, isConnected, reconnectCount }
}
