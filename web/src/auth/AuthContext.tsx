import { createContext, useContext, useEffect, useState, type ReactNode } from 'react'
import { api, clearTokens, getToken, SESSION_ENDED, setTokens } from '../api/client'
import type { User } from '../api/types'

interface AuthCtx {
  user: User | null
  loading: boolean
  login: (email: string, password: string) => Promise<void>
  logout: () => void
  updateUser: (user: User) => void
}

const Ctx = createContext<AuthCtx>(null!)
// eslint-disable-next-line react-refresh/only-export-components
export const useAuth = () => useContext(Ctx)

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null)
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    let active = true
    function expired() {
      setUser(null)
    }
    async function sync() {
      const token = getToken()
      if (!token) {
        expired()
        setLoading(false)
        return
      }
      try {
        const me = await api.get<User>('/auth/me')
        if (active && getToken()) setUser(me)
      } catch {
        // An expired login is handled by the API client. Keep sessions on network errors.
      } finally {
        if (active) setLoading(false)
      }
    }
    function changed(e: StorageEvent) {
      if (e.key === 'pc.access' || e.key === null) void sync()
    }
    void sync()
    window.addEventListener(SESSION_ENDED, expired)
    window.addEventListener('storage', changed)
    window.addEventListener('focus', sync)
    const timer = window.setInterval(() => {
      if (getToken() && !document.hidden) void sync()
    }, 60000)
    return () => {
      active = false
      window.clearInterval(timer)
      window.removeEventListener(SESSION_ENDED, expired)
      window.removeEventListener('storage', changed)
      window.removeEventListener('focus', sync)
    }
  }, [])

  async function login(email: string, password: string) {
    const t = await api.post<{ access_token: string; refresh_token: string }>('/auth/login', {
      email,
      password,
    })
    setTokens(t.access_token, t.refresh_token)
    setUser(await api.get<User>('/auth/me'))
  }

  function logout() {
    clearTokens()
  }

  return <Ctx.Provider value={{ user, loading, login, logout, updateUser: setUser }}>{children}</Ctx.Provider>
}
