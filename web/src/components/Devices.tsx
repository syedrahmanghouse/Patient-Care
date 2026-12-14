import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { ChevronRight, Cpu } from 'lucide-react'
import { api } from '../api/client'
import type { Bed, Gateway, Room, RoomDetail } from '../api/types'
import { usePolling } from '../api/usePolling'
import { Button, Card, Field, Modal, Spinner, StatusPill } from './ui'

function DeviceName({ device }: { device: Gateway }) {
  return (
    <div className="flex min-w-0 flex-1 items-center gap-3">
      <Cpu size={17} className="shrink-0 text-fg2" />
      <div className="min-w-0">
        <div className="truncate text-sm font-medium">{device.name}</div>
        <div className="truncate font-mono text-xs text-fg2">{device.serial_id}</div>
      </div>
    </div>
  )
}

function ChooseBed({ device, rooms, onClose }: {
  device: Gateway
  rooms: Room[]
  onClose: () => void
}) {
  const [selected, setSelected] = useState(rooms[0]?.id)
  return (
    <Modal open onClose={onClose} title="Pair device">
      <DeviceName device={device} />
      <div className="mt-5 space-y-4">
        {!rooms.length ? (
          <Link className="text-sm underline" to="/app/rooms">Create a room and bed first</Link>
        ) : (
          <>
            <Field label="Room">
              <select className="h-10 w-full rounded-[10px] border bg-card px-3 text-sm"
                value={selected} onChange={e => setSelected(e.target.value)}>
                {rooms.map(room => <option key={room.id} value={room.id}>{room.name}</option>)}
              </select>
            </Field>
            <FreeBeds roomId={selected} device={device} />
          </>
        )}
      </div>
    </Modal>
  )
}

function FreeBeds({ roomId, device }: { roomId: string; device: Gateway }) {
  const navigate = useNavigate()
  const { data, error } = usePolling<RoomDetail>(`/rooms/${roomId}`)
  const beds = data?.beds.filter(b => !b.device)
  if (error) return <p role="alert" className="text-sm text-danger">{error}</p>
  if (!beds) return <Spinner />
  if (!beds.length) return (
    <Link to={`/app/rooms/${roomId}`} className="text-sm underline">No free beds. Manage beds</Link>
  )
  return (
    <PairOptions
      key={roomId}
      pairs={beds.map(bed => ({ bed, device }))}
      onPaired={() => navigate(`/app/rooms/${roomId}`)}
      choose="bed"
    />
  )
}

export function PairOptions({ pairs, choose, onPaired }: {
  pairs: { bed: Bed; device: Gateway }[]
  choose: 'bed' | 'device'
  onPaired: () => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function pair(bed: Bed, device: Gateway) {
    setBusy(true)
    setError('')
    try {
      await api.post(`/beds/${bed.id}/gateways/${device.id}`)
      onPaired()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not pair this device.')
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="space-y-3">
      <p className="text-sm text-fg2">
        {choose === 'bed' ? 'Choose a bed for this Pi.' : 'Choose an available Pi for this bed.'}
      </p>
      <div className="max-h-[42vh] space-y-2 overflow-y-auto">
        {pairs.map(({ bed, device }) => (
          <div key={bed.id + device.id} className="flex items-center gap-2 rounded-xl border bg-card p-3">
            {choose === 'bed'
              ? <span className="min-w-0 flex-1 break-words text-sm">{bed.label}</span>
              : <DeviceName device={device} />}
            <Button size="sm" variant="primary" disabled={busy} onClick={() => pair(bed, device)}>
              Connect
            </Button>
          </div>
        ))}
      </div>
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    </div>
  )
}

export function DevicePanel({ rooms }: { rooms: Room[] }) {
  const { data, error } = usePolling<Gateway[]>('/dashboard/devices')
  const [selected, setSelected] = useState<Gateway | null>(null)
  return (
    <Card>
      <h2 className="mb-3 text-base font-semibold">Devices</h2>
      {error ? <p role="alert" className="text-sm text-danger">Device status unavailable. Retrying…</p>
        : !data ? <Spinner /> : !data.length ?
          <p className="text-sm text-muted">Waiting for a Pi to come online.</p>
          : data.map(d => (
            <div key={d.id} className="space-y-2 border-t py-3 last:pb-0">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <DeviceName device={d} />
                <StatusPill tone={d.connected ? 'active' : 'inactive'} dot>
                  {d.bed_id ? d.connected ? 'Connected' : 'Offline' : 'Available'}
                </StatusPill>
              </div>
              {d.bed_id ? (
                <Link to={`/app/rooms/${d.room_id}`} className="inline-flex items-center gap-1 text-[13px] text-fg2 hover:text-fg">
                  {d.room_name} · {d.bed_label} <ChevronRight size={14} />
                </Link>
              ) : (
                <Button size="sm" onClick={() => setSelected(d)}>Pair device</Button>
              )}
            </div>
          ))}
      {selected && <ChooseBed device={selected} rooms={rooms} onClose={() => setSelected(null)} />}
    </Card>
  )
}
