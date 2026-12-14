import { useState, type FormEvent } from 'react'
import { Link, useParams } from 'react-router-dom'
import {
  ArrowLeft,
  Check,
  Copy,
  Cpu,
  Plus,
  RefreshCw,
  Trash2,
  Unplug,
  UserPlus,
} from 'lucide-react'
import { api } from '../api/client'
import { usePolling } from '../api/usePolling'
import AssignNurses from '../components/AssignNurses'
import { PairOptions } from '../components/Devices'
import type { Bed, Gateway, RoomDetail as RoomDetailT } from '../api/types'
import {
  Avatar,
  Button,
  Field,
  IconButton,
  Input,
  Loading,
  Modal,
  Overline,
  StatusPill,
} from '../components/ui'

function BedCard({
  bed,
  available,
  onAssign,
  onRegenerate,
  onPair,
  onUnpair,
  onDelete,
}: {
  bed: Bed
  available: Gateway[]
  onAssign: (b: Bed) => void
  onRegenerate: (b: Bed) => void
  onPair: (b: Bed) => void
  onUnpair: (b: Bed) => void
  onDelete: (b: Bed) => void
}) {
  const [copied, setCopied] = useState(false)
  const active = bed.status === 'active'

  function copy() {
    void navigator.clipboard.writeText(bed.join_code)
    setCopied(true)
    setTimeout(() => setCopied(false), 1500)
  }

  return (
    <div className="card flex min-w-0 flex-col gap-4 p-5">
      <div className="flex items-center justify-between">
        <div className="text-[17px] font-semibold">{bed.label}</div>
        {active ? (
          <StatusPill tone={bed.connected ? 'active' : 'inactive'} dot pulse={bed.connected}>
            Paired
          </StatusPill>
        ) : (
          <StatusPill tone="inactive" dot>
            Inactive
          </StatusPill>
        )}
      </div>

      {/* Join code */}
      <div>
        <Overline>Nurse join code</Overline>
        <div className="mt-1.5 flex items-center gap-2">
          <code className="rounded-lg border border-line bg-black/30 px-3 py-1.5 font-mono text-[15px] tracking-[0.06em] text-fg">
            {bed.join_code}
          </code>
          <IconButton onClick={copy} title="Copy code">
            {copied ? <Check size={16} className="text-active" /> : <Copy size={16} />}
          </IconButton>
          <IconButton onClick={() => onRegenerate(bed)} title="Regenerate code">
            <RefreshCw size={16} />
          </IconButton>
        </div>
      </div>

      {/* Device */}
      <div>
        <Overline>Device</Overline>
        {bed.device ? (
          <div className="mt-1.5 flex items-center gap-2 rounded-[10px] border border-line bg-card px-2 py-2">
            <Cpu size={16} className="text-fg2" />
            <div className="min-w-0 flex-1">
              <div className="truncate text-[13px] font-medium">{bed.device.name}</div>
              <div className="truncate font-mono text-[11px] text-muted">{bed.device.serial_id}</div>
            </div>
            <span
              className={`inline-flex items-center gap-1.5 text-[12px] font-medium ${bed.connected ? 'text-activefg' : 'text-muted'}`}
            >
              <span
                className={`h-1.5 w-1.5 rounded-full ${bed.connected ? 'animate-pulse-dot bg-active' : 'bg-inactive'}`}
              />
              {bed.connected ? 'Connected' : 'Offline'}
            </span>
            <IconButton onClick={() => onUnpair(bed)} title="Unpair device">
              <Unplug size={15} />
            </IconButton>
          </div>
        ) : (
          <div className="mt-1.5 flex flex-wrap items-center justify-between gap-2 rounded-[10px] border border-dashed border-line px-3 py-2">
            {available.length ? (
              <div className="min-w-0 flex-1">
                <div className="truncate text-[13px] font-medium">
                  {available.length === 1 ? available[0].name : `${available.length} devices`}
                </div>
                <div className="truncate text-[12px] text-activefg">
                  {available.length === 1 && `${available[0].serial_id} · `}Available
                </div>
              </div>
            ) : <span className="text-[13px] text-muted">No device paired</span>}
            <Button size="sm" onClick={() => onPair(bed)}>
              <Plus size={14} /> Pair device
            </Button>
          </div>
        )}
      </div>

      {/* Nurses */}
      <div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Overline>Nurses on this bed</Overline>
          <Button size="sm" onClick={() => onAssign(bed)}>
            <UserPlus size={14} /> Assign nurses
          </Button>
        </div>
        {bed.nurses.length === 0 ? (
          <div className="mt-1.5 text-[13px] text-muted">No nurses assigned</div>
        ) : (
          <div className="mt-2 flex flex-wrap gap-2">
            {bed.nurses.map((n) => (
              <div
                key={n.id}
                className="flex items-center max-w-full gap-2 rounded-full border border-line bg-card py-1 pl-1 pr-3"
                title={n.email}
              >
                <Avatar name={n.display_name || n.email} size={22} />
                <span className="truncate text-[12px] font-medium">{n.display_name || n.email}</span>
                {n.online && <span className="h-1.5 w-1.5 rounded-full bg-active" />}
              </div>
            ))}
          </div>
        )}
      </div>

      <div className="mt-1 flex justify-end border-t border-line pt-3">
        <Button variant="danger" size="sm" onClick={() => onDelete(bed)}>
          <Trash2 size={14} /> Delete bed
        </Button>
      </div>
    </div>
  )
}

export default function RoomDetail() {
  const { roomId } = useParams()
  const { data: room, error: roomError, refresh: load } = usePolling<RoomDetailT>(`/rooms/${roomId}`)
  const devices = usePolling<Gateway[]>('/dashboard/devices')
  const available = devices.error ? [] : devices.data?.filter(d => !d.bed_id && d.connected) ?? []

  const [addingBed, setAddingBed] = useState(false)
  const [bedLabel, setBedLabel] = useState('')
  const [busy, setBusy] = useState(false)

  const [pairBed, setPairBed] = useState<Bed | null>(null)
  const [assignBed, setAssignBed] = useState<Bed | null>(null)
  const [unpairBed, setUnpairBed] = useState<Bed | null>(null)
  const [unpairError, setUnpairError] = useState('')
  const [deleteBed, setDeleteBed] = useState<Bed | null>(null)

  function refreshPairings() {
    setPairBed(null)
    setUnpairBed(null)
    void load()
    void devices.refresh()
  }

  async function addBed(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    try {
      await api.post<Bed>(`/rooms/${roomId}/beds`, { label: bedLabel.trim() })
      setBedLabel('')
      setAddingBed(false)
      await load()
    } finally {
      setBusy(false)
    }
  }

  async function regenerate(b: Bed) {
    await api.post<Bed>(`/beds/${b.id}/regenerate-code`)
    await load()
  }

  async function unpair() {
    if (!unpairBed?.device) return
    setBusy(true)
    try {
      await api.del(`/beds/${unpairBed.id}/device?device_id=${unpairBed.device.id}`)
      refreshPairings()
    } catch (e) {
      setUnpairError(e instanceof Error ? e.message : 'Could not unpair this device.')
    } finally {
      setBusy(false)
    }
  }

  async function confirmDelete() {
    if (!deleteBed) return
    await api.del(`/beds/${deleteBed.id}`)
    setDeleteBed(null)
    refreshPairings()
  }

  return (
    <div className="space-y-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex items-center gap-1.5 text-sm">
          <Link to="/app/rooms" className="inline-flex items-center gap-1 text-muted hover:text-fg">
            <ArrowLeft size={15} /> Rooms &amp; Beds
          </Link>
          <span className="text-faint">/</span>
          <span className="font-medium">{room?.name ?? '…'}</span>
        </div>
        <Button variant="primary" onClick={() => setAddingBed(true)}>
          <Plus size={16} /> Add Bed
        </Button>
      </div>

      {(roomError || devices.error) && (
        <p role="alert" className="text-sm text-warn">
          {roomError ? 'Room details' : 'Device status'} could not be refreshed. Retrying…
        </p>
      )}
      {!room && !roomError ? (
        <Loading />
      ) : !room ? (
        <Button onClick={() => void load()}>Retry</Button>
      ) : room.beds.length === 0 ? (
        <div className="card p-10 text-center">
          <p className="font-semibold">No beds in {room.name}</p>
          <p className="mt-1 text-sm text-muted">Add a bed — each gets its own join code for nurses.</p>
          <div className="mt-4 flex justify-center">
            <Button variant="primary" onClick={() => setAddingBed(true)}>
              <Plus size={16} /> Add Bed
            </Button>
          </div>
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 min-[1360px]:grid-cols-3">
          {room.beds.map((b) => (
            <BedCard
              key={b.id}
              bed={b}
              available={available}
              onAssign={setAssignBed}
              onRegenerate={regenerate}
              onPair={setPairBed}
              onUnpair={b => { setUnpairError(''); setUnpairBed(b) }}
              onDelete={setDeleteBed}
            />
          ))}
        </div>
      )}

      {/* Add bed */}
      <Modal
        open={addingBed}
        onClose={() => setAddingBed(false)}
        title="Add Bed"
        footer={
          <>
            <Button variant="ghost" onClick={() => setAddingBed(false)}>
              Cancel
            </Button>
            <Button variant="primary" onClick={addBed} disabled={busy}>
              Create Bed
            </Button>
          </>
        }
      >
        <form onSubmit={addBed}>
          <Field label="Bed label (optional)">
            <Input
              value={bedLabel}
              onChange={(e) => setBedLabel(e.target.value)}
              placeholder="Leave blank for the next “Bed N”"
              autoFocus
            />
          </Field>
          <p className="mt-2 text-[12px] text-muted">A unique join code is generated automatically.</p>
        </form>
      </Modal>

      {pairBed && (
        <Modal open onClose={() => setPairBed(null)} title={`Pair device · ${pairBed.label}`}>
          {available.length ? (
            <PairOptions
              choose="device"
              pairs={available.map(device => ({ bed: pairBed, device }))}
              onPaired={refreshPairings}
            />
          ) : (
            <div className="space-y-4">
              <p className="text-sm text-fg2">
                {devices.error ? 'Unable to check devices.' :
                  'Waiting for an available Pi. Check its power, network and USB connection. Paired devices are listed on the dashboard.'}
              </p>
              <Button size="sm" onClick={() => void devices.refresh()}>
                <RefreshCw size={14} /> Refresh
              </Button>
            </div>
          )}
        </Modal>
      )}

      <Modal open={!!unpairBed} onClose={() => setUnpairBed(null)} title="Unpair device?"
        footer={
          <>
            <Button variant="ghost" disabled={busy} onClick={() => setUnpairBed(null)}>Cancel</Button>
            <Button variant="danger" disabled={busy} onClick={unpair}>Unpair</Button>
          </>
        }>
        <p className="text-sm text-fg2">
          {unpairBed?.device?.serial_id} will stop sending requests to {unpairBed?.label}.
          Pending device reminders will be cancelled. Request history will stay with this bed.
        </p>
        {unpairError && <p role="alert" className="mt-2 text-sm text-danger">{unpairError}</p>}
      </Modal>

      {assignBed && (
        <AssignNurses bed={assignBed} onClose={() => setAssignBed(null)}
          onSaved={() => { setAssignBed(null); void load() }} />
      )}

      {/* Delete bed */}
      <Modal
        open={!!deleteBed}
        onClose={() => setDeleteBed(null)}
        title="Delete bed?"
        footer={
          <>
            <Button variant="ghost" onClick={() => setDeleteBed(null)}>
              Cancel
            </Button>
            <Button variant="danger" onClick={confirmDelete}>
              <Trash2 size={15} /> Delete
            </Button>
          </>
        }
      >
        <p className="text-sm text-muted">
          This removes <span className="font-medium text-fg">{deleteBed?.label}</span>, its join code,
          paired device and nurse assignments. This cannot be undone.
        </p>
      </Modal>
    </div>
  )
}
