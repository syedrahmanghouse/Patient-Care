import { useCallback, useEffect, useRef, useState } from 'react'
import { api, wsUrl } from './client'
import type { Alert } from './types'

type Update =
  | { event: 'ready' | 'heartbeat' | 'resync' }
  | { event: 'alert.new'; alert: Alert; gateway_received_ms?: number | null }
  | ({ event: 'alert.ack' } & Pick<Alert, 'id' | 'acknowledged_by' | 'acknowledged_by_name' | 'acknowledged_at'>)

export function useLiveRequests(limit: number) {
  const [alerts, setAlerts] = useState<Alert[]>([])
  const [loading, setLoading] = useState(true)
  const [live, setLive] = useState(false)
  const [revision, setRevision] = useState(0)
  const [latencyMs, setLatencyMs] = useState<number | null>(null)
  const pendingTiming = useRef<{ id: string; start: number } | null>(null)
  const generation = useRef({ issued: 0, applied: 0 })

  useEffect(() => {
    // Sample the first visible frame after the row commits, not network receipt.
    const timing = pendingTiming.current
    if (!timing || !alerts.some(row => row.id === timing.id)) return
    const frame = requestAnimationFrame(() => {
      if (pendingTiming.current !== timing) return
      pendingTiming.current = null
      const ms = Date.now() - timing.start
      if (!document.hidden && ms >= 0) setLatencyMs(ms)
    })
    return () => cancelAnimationFrame(frame)
  }, [alerts])

  const reload = useCallback(async () => {
    const g = generation.current
    const seq = ++g.issued
    try {
      const rows = await api.get<Alert[]>('/dashboard/requests?limit=' + limit)
      // A response that began before a push must never erase that push.
      if (seq > g.applied) {
        g.applied = seq
        setAlerts(rows)
      }
    } catch {
      // Keep the last good data during a network outage.
    } finally {
      if (seq >= g.applied) setLoading(false)
    }
  }, [limit])

  useEffect(() => {
    const g = generation.current
    let stopped = false
    let socket: WebSocket | undefined
    let ready = false
    let failures = 0
    let retry: number
    let deadline: number
    let reconcile: number
    let nextSnapshot = 0

    function sync() {
      nextSnapshot = Date.now() + (ready ? 30_000 : 2_000)
      void reload()
    }
    function reconnect() {
      if (stopped) return
      window.clearTimeout(deadline)
      ready = false
      setLive(false)
      setLatencyMs(null)
      sync()
      retry = window.setTimeout(connect, Math.min(15_000, 500 * 2 ** failures++))
    }
    function watchdog(ms: number) {
      window.clearTimeout(deadline)
      deadline = window.setTimeout(() => socket?.close(), ms)
    }
    async function connect() {
      try {
        const { token } = await api.post<{ token: string }>('/auth/ws-ticket')
        if (stopped) return
        const ws = new WebSocket(wsUrl('/ws/dashboard'))
        socket = ws
        watchdog(10_000)
        ws.onopen = () => { if (!stopped) ws.send(token) }
        ws.onclose = reconnect
        ws.onmessage = ({ data }) => {
          if (stopped) return
          let msg: Update
          try {
            msg = JSON.parse(data)
          } catch {
            ws.close()
            return
          }
          watchdog(28_000)
          if (msg.event === 'heartbeat') return
          if (msg.event === 'ready' || msg.event === 'resync') {
            ready = true
            failures = 0
            setLive(true)
            // Subscribe first, then fill the gap since the previous snapshot.
            sync()
          } else if (msg.event === 'alert.new' || msg.event === 'alert.ack') {
            g.applied = ++g.issued
            setLoading(false)
            if (msg.event === 'alert.new') {
              const row = msg.alert
              pendingTiming.current = msg.gateway_received_ms && !document.hidden
                ? { id: row.id, start: msg.gateway_received_ms } : null
              setLatencyMs(null)
              setAlerts(old => old.some(a => a.id === row.id) ? old :
                [row, ...old].sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at)).slice(0, limit))
            } else {
              setAlerts(old => old.map(a => a.id === msg.id ? { ...a,
                acknowledged_by: msg.acknowledged_by,
                acknowledged_by_name: msg.acknowledged_by_name,
                acknowledged_at: msg.acknowledged_at,
              } : a))
            }
            // Reconcile concurrent inserts/acks once per burst, off the display path.
            window.clearTimeout(reconcile)
            reconcile = window.setTimeout(sync, 600)
          }
          setRevision(n => n + 1)
        }
      } catch {
        reconnect()
      }
    }
    function onVisible() {
      if (!document.hidden) sync()
    }
    sync()
    void connect()
    const tick = window.setInterval(() => { if (Date.now() >= nextSnapshot) sync() }, 1000)
    document.addEventListener('visibilitychange', onVisible)
    window.addEventListener('online', onVisible)
    return () => {
      stopped = true
      g.applied = ++g.issued
      window.clearInterval(tick)
      window.clearTimeout(deadline)
      window.clearTimeout(retry)
      window.clearTimeout(reconcile)
      document.removeEventListener('visibilitychange', onVisible)
      window.removeEventListener('online', onVisible)
      socket?.close()
    }
  }, [limit, reload])

  return { alerts, loading, live, latencyMs, revision, reload }
}
