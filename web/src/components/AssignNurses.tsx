import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { api } from '../api/client'
import type { Bed, Nurse } from '../api/types'
import { Avatar, Button, Input, Modal, Spinner } from './ui'

export default function AssignNurses({ bed, onClose, onSaved }: {
  bed: Bed
  onClose: () => void
  onSaved: () => void
}) {
  const [nurses, setNurses] = useState<Nurse[]>()
  const [selected, setSelected] = useState(() => new Set(bed.nurses.map(n => n.id)))
  const [query, setQuery] = useState('')
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  useEffect(() => {
    let active = true
    api.get<Nurse[]>('/nurses').then(list => {
      if (active) setNurses(list)
    }).catch(() => { if (active) setError('Unable to load nurses. Reopen to retry.') })
    return () => { active = false }
  }, [])
  const previous = new Set(bed.nurses.map(n => n.id))
  const add = [...selected].filter(id => !previous.has(id))
  const remove = [...previous].filter(id => !selected.has(id))
  const matches = nurses?.filter(n =>
    `${n.display_name} ${n.email}`.toLowerCase().includes(query.trim().toLowerCase()))
  async function save() {
    setSaving(true)
    setError('')
    try {
      await api.post(`/beds/${bed.id}/nurses`, { add, remove })
      onSaved()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not save assignments.')
    } finally {
      setSaving(false)
    }
  }
  return (
    <Modal open onClose={() => { if (!saving) onClose() }} title={`Assign nurses · ${bed.label}`}
      footer={
        <>
          <Button variant="ghost" disabled={saving} onClick={onClose}>Cancel</Button>
          <Button variant="primary" onClick={save} disabled={saving || !(add.length || remove.length)}>
            {saving ? 'Saving…' : 'Save assignments'}
          </Button>
        </>
      }>
      <p className="mb-4 text-sm text-fg2">
        Selected nurses can view this bed and receive its requests. Uncheck a nurse to remove access.
      </p>
      {nurses?.length ? (
        <>
          <Input placeholder="Search by name or email" aria-label="Search nurses" value={query}
            onChange={e => setQuery(e.target.value)} autoFocus />
          <div className="mt-3 max-h-[38vh] divide-y overflow-y-auto">
            {matches?.map(n => (
              <label key={n.id} className="flex cursor-pointer items-center gap-3 py-3">
                <Avatar name={n.display_name || n.email} />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium">{n.display_name || n.email}</span>
                  <span className="block truncate text-xs text-fg2">{n.email}</span>
                </span>
                <input type="checkbox" checked={selected.has(n.id)} disabled={saving}
                  className="h-4 w-4 accent-active" onChange={e => {
                    const next = new Set(selected)
                    if (e.target.checked) next.add(n.id)
                    else next.delete(n.id)
                    setSelected(next)
                  }} />
              </label>
            ))}
            {!matches?.length && <p className="py-3 text-sm text-muted">No matching nurses.</p>}
          </div>
          <p className="text-xs text-fg2">{selected.size} selected</p>
        </>
      ) : nurses ? <Link className="text-sm underline" to="/app/nurses">Add a nurse first</Link>
        : !error && <Spinner />}
      {error && <p role="alert" className="mt-2 text-sm text-danger">{error}</p>}
    </Modal>
  )
}
