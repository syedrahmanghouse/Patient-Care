import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from './client'

/** Ignore old responses that arrive after a pairing or assignment change. */
export function usePolling<T>(path: string, interval = 5000) {
  const [result, setResult] = useState<{ path: string; data?: T; error?: string }>()
  const generation = useRef({ issued: 0, applied: 0 })
  const refresh = useCallback(async () => {
    const g = generation.current
    const current = ++g.issued
    try {
      const data = await api.get<T>(path)
      if (g.applied < current) {
        g.applied = current
        setResult({ path, data })
      }
    } catch (e) {
      if (g.applied < current) {
        g.applied = current
        const error = e instanceof Error ? e.message : 'Could not refresh.'
        setResult(old => ({ path, data: old?.path === path ? old.data : undefined, error }))
      }
    }
  }, [path])

  useEffect(() => {
    const sync = () => { if (!document.hidden) void refresh() }
    const g = generation.current
    const initial = window.setTimeout(refresh, 0)
    const timer = window.setInterval(sync, interval)
    window.addEventListener('online', sync)
    document.addEventListener('visibilitychange', sync)
    return () => {
      g.applied = ++g.issued
      clearTimeout(initial)
      clearInterval(timer)
      window.removeEventListener('online', sync)
      document.removeEventListener('visibilitychange', sync)
    }
  }, [interval, refresh])

  return { ...(result?.path === path ? result : undefined), refresh }
}
