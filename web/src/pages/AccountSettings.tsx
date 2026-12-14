import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { CheckCircle2, Eye, EyeOff, KeyRound, LogOut, Mail, MonitorSmartphone, X } from 'lucide-react'
import { api, ApiError, setTokens } from '../api/client'
import type { User } from '../api/types'
import { useAuth } from '../auth/AuthContext'
import { Avatar, Button, Card, Field, IconButton, Input } from '../components/ui'

type Edit = 'email' | 'password' | 'logout-all'
type AccountSession = { user: User; tokens: { access_token: string; refresh_token: string } }

const MIN_PASSWORD_LENGTH = 8
const passwordHint = `Use at least ${MIN_PASSWORD_LENGTH} characters.`

const actions = {
  email: 'Change email',
  password: 'Change password',
  'logout-all': 'Sign out from all devices',
}

function errorMessage(err: unknown) {
  if (err instanceof ApiError) {
    if (err.status === 422) return 'Check the format of the information you entered.'
    if ([400, 403, 409].includes(err.status)) return err.message
  }
  return 'Could not save this change. Check your connection and try again.'
}

function PasswordField({ label, name }: { label: string; name: string }) {
  const [visible, setVisible] = useState(false)
  return (
    <div>
      <label className="mb-1.5 block text-[13px] font-medium text-fg2" htmlFor={name}>{label}</label>
      <div className="relative">
        <Input id={name} name={name} type={visible ? 'text' : 'password'} required
          autoComplete={name === 'current_password' ? 'current-password' : 'new-password'}
          className="pr-11" />
        <IconButton className="absolute right-1 top-0.5" type="button"
          aria-label={(visible ? 'Hide ' : 'Show ') + label.toLowerCase()}
          onClick={() => setVisible(!visible)}>
          {visible ? <EyeOff size={17} /> : <Eye size={17} />}
        </IconButton>
      </div>
    </div>
  )
}

function EditDialog({ edit, close, saved }: {
  edit: Edit
  close: () => void
  saved: (message: string) => void
}) {
  const { user, updateUser, logout } = useAuth()
  const dialog = useRef<HTMLDialogElement>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const signingOut = edit === 'logout-all'

  useEffect(() => {
    const node = dialog.current!
    node.showModal()
    node.querySelector<HTMLInputElement>('input:not([type=hidden])')?.focus()
    return () => node.close()
  }, [])

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    const data = new FormData(event.currentTarget)
    const email = String(data.get('email')).trim().toLowerCase()
    const password = String(data.get('new_password'))
    const current_password = data.get('current_password')
    if (edit === 'email') {
      if (email === user?.email.toLowerCase()) return setError('Enter a different email address.')
      if (email !== String(data.get('confirm_email')).trim().toLowerCase())
        return setError('The email addresses do not match.')
    }
    if (edit === 'password') {
      if (!password.trim() || [...password].length < MIN_PASSWORD_LENGTH) return setError(passwordHint)
      if (new TextEncoder().encode(password).length > 72) return setError('Use a shorter password. The limit is 72 UTF-8 bytes.')
      if (password !== data.get('confirm_password')) return setError('The new passwords do not match.')
      if (password === current_password) return setError('Choose a different password.')
    }
    setError('')
    setBusy(true)
    try {
      if (signingOut) {
        await api.post('/auth/logout-all')
        logout()
        return
      }
      const body = edit === 'email' ? { email, current_password } : { new_password: password, current_password }
      const session = await api.post<AccountSession>('/auth/' + edit, body)
      setTokens(session.tokens.access_token, session.tokens.refresh_token)
      updateUser(session.user)
      saved(edit === 'email' ? 'Email updated. Use your new email next time you sign in.' : 'Password updated. Other devices have been signed out.')
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <dialog ref={dialog} aria-labelledby="edit-title" aria-describedby="edit-info"
      onCancel={(e) => { e.preventDefault(); if (!busy) close() }}
      className="m-auto w-[calc(100%-2rem)] max-w-md rounded-[20px] border border-line bg-elevated p-6 text-fg shadow-2xl backdrop:bg-black/70 backdrop:backdrop-blur-sm">
      <div className="flex items-center justify-between gap-3">
        <h2 id="edit-title" className="text-lg font-semibold tracking-tight">{actions[edit]}</h2>
        <IconButton disabled={busy} aria-label="Close" onClick={close}><X size={18} /></IconButton>
      </div>
      <p id="edit-info" className="mt-2 text-sm leading-relaxed text-muted">
        {signingOut
          ? 'This ends every session for your account, including this browser and the mobile app. Sign in again to resume alerts. Paired bedside devices stay connected.'
          : 'Confirm with your current password. You’ll stay signed in here and be signed out on your other devices.'}
      </p>
      <form onSubmit={submit} className="mt-5 space-y-4">
        {edit === 'email' && <>
          <Field label="New email"><Input name="email" type="email" autoComplete="email" required maxLength={255} /></Field>
          <Field label="Confirm new email"><Input name="confirm_email" type="email" autoComplete="off" required maxLength={255} /></Field>
        </>}
        {!signingOut && <>
          <input type="hidden" name="username" autoComplete="username" value={user?.email} />
          <PasswordField name="current_password" label="Current password" />
        </>}
        {edit === 'password' && <>
          <PasswordField name="new_password" label="New password" />
          <p className="-mt-2 text-xs text-muted">{passwordHint}</p>
          <PasswordField name="confirm_password" label="Confirm new password" />
        </>}
        {error && <p className="text-sm text-[#fca5a5]" role="alert">{error}</p>}
        <div className="flex flex-wrap justify-end gap-2 pt-2">
          <Button type="button" disabled={busy} onClick={close} variant="ghost">Cancel</Button>
          <Button type="submit" variant={signingOut ? 'danger' : 'primary'} disabled={busy}
            className={signingOut ? 'border border-danger/30 bg-danger/10' : ''}>
            {busy ? 'Please wait…' : signingOut ? 'Sign out everywhere' : actions[edit]}
          </Button>
        </div>
      </form>
    </dialog>
  )
}

function Setting({ icon, label, detail, children }: {
  icon: ReactNode; label: string; detail: string; children: ReactNode
}) {
  return (
    <div className="flex flex-col gap-4 py-5 last:pb-0 sm:flex-row sm:items-center">
      <div className="flex min-w-0 flex-1 items-center gap-4">
        <div className="grid h-10 w-10 shrink-0 place-items-center rounded-xl border border-line bg-white/4 text-fg2">{icon}</div>
        <div className="min-w-0">
          <h3 className="text-sm font-medium">{label}</h3>
          <p className="mt-1 text-[13px] break-words text-muted">{detail}</p>
        </div>
      </div>
      {children}
    </div>
  )
}

export default function AccountSettings() {
  const { user, updateUser } = useAuth()
  const [draft, setDraft] = useState<string | null>(null)
  const [edit, setEdit] = useState<Edit | null>(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  if (!user) return null
  const name = draft ?? user.display_name

  async function saveName(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError('')
    setNotice('')
    try {
      updateUser(await api.post<User>('/auth/profile', { display_name: name.trim() }))
      setDraft(null)
      setNotice('Profile name updated.')
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setBusy(false)
    }
  }

  function open(action: Edit) {
    setNotice('')
    setError('')
    setEdit(action)
  }

  return (
    <div className="mx-auto max-w-3xl space-y-5">
      <Card>
        <div className="flex items-center gap-4">
          <Avatar name={user.display_name || user.email} size={54} />
          <div className="min-w-0">
            <h2 className="break-words text-lg font-semibold tracking-tight">{user.display_name || user.email}</h2>
            <p className="mt-0.5 text-sm text-muted">{user.role === 'admin' ? 'Administrator' : 'Nurse'}</p>
          </div>
        </div>
        <form onSubmit={saveName} className="mt-6 flex flex-col gap-3 sm:flex-row sm:items-end">
          <div className="min-w-0 flex-1">
            <Field label="Profile name">
              <Input name="display_name" autoComplete="name" value={name} maxLength={120} required disabled={busy}
                onChange={e => { setDraft(e.target.value); setNotice(''); setError('') }} />
            </Field>
          </div>
          <Button type="submit" variant="primary" disabled={busy || !name.trim() || name.trim() === user.display_name}>
            {busy ? 'Saving…' : 'Save name'}
          </Button>
        </form>
        {error && <p className="mt-3 text-sm text-[#fca5a5]" role="alert">{error}</p>}
      </Card>
      {notice && <p role="status" className="flex items-center gap-2 rounded-xl border border-active/25 bg-active/10 px-4 py-3 text-sm text-activefg">
        <CheckCircle2 size={17} />{notice}
      </p>}
      <Card>
        <h2 className="text-base font-semibold tracking-tight">Sign-in &amp; security</h2>
        <div className="divide-y divide-line">
          <Setting icon={<Mail size={19} />} label="Email address" detail={user.email}>
            <Button disabled={busy} onClick={() => open('email')}>{actions.email}</Button>
          </Setting>
          <Setting icon={<KeyRound size={19} />} label="Password" detail="Use a unique password for Patient Care.">
            <Button disabled={busy} onClick={() => open('password')}>{actions.password}</Button>
          </Setting>
          <Setting icon={<MonitorSmartphone size={19} />} label="Active sessions" detail="Includes this browser and the mobile app.">
            <Button disabled={busy} variant="danger" className="border border-danger/25" onClick={() => open('logout-all')}>
              <LogOut size={16} />{actions['logout-all']}
            </Button>
          </Setting>
        </div>
      </Card>
      {edit && <EditDialog edit={edit} close={() => setEdit(null)} saved={msg => { setEdit(null); setNotice(msg) }} />}
    </div>
  )
}
