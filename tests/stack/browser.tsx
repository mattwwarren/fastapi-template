import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useEffect, useMemo } from 'react'
import { createRoot } from 'react-dom/client'
import { io } from 'socket.io-client'
import { ApiError, fetchApi } from '@/api/client'
import type { components } from '@/api/generated/types'
import { clearSelectedOrganization, setSelectedOrganization } from '@/lib/organization'
import { SocketContext } from '@/realtime/SocketContext'
import { useTaskEvents } from '@/realtime/useTaskEvents'

type TaskStatusEvent = components['schemas']['TaskStatusEvent']
type TaskProgressEvent = components['schemas']['TaskProgressEvent']
type TaskCompletedEvent = components['schemas']['TaskCompletedEvent']
type TaskFailedEvent = components['schemas']['TaskFailedEvent']
type EventName =
  | 'task_status_changed'
  | 'task_progress'
  | 'task_completed'
  | 'task_failed'

interface ApiResult {
  status: number
  body?: unknown
}

interface EventRecord {
  eventName: EventName
  type: EventName
  task_id: string
}

interface StackContractState {
  api: {
    users: ApiResult | null
    principal: ApiResult | null
  }
  socket: {
    status: 'connecting' | 'connected' | 'rejected'
    error: string | null
  }
  listenersReady: boolean
  events: EventRecord[]
}

declare global {
  interface Window {
    __stackContract: StackContractState
  }
}

const query = new URLSearchParams(window.location.search)
const organizationId = query.get('org')
const gatewayUrl = query.get('gateway')

if (organizationId) setSelectedOrganization(organizationId)
else clearSelectedOrganization()

window.__stackContract = {
  api: { users: null, principal: null },
  socket: { status: 'connecting', error: null },
  listenersReady: false,
  events: [],
}

async function request(endpoint: string): Promise<ApiResult> {
  try {
    const body = await fetchApi<unknown>(endpoint)
    return { status: 200, body }
  } catch (error) {
    if (error instanceof ApiError) return { status: error.status }
    throw error
  }
}

function recordEvent(eventName: EventName, type: EventName, task_id: string): void {
  window.__stackContract.events.push({ eventName, type, task_id })
}

function TaskEventListener(): null {
  const onStatusChange = (event: TaskStatusEvent) => {
    const type: 'task_status_changed' = event.type
    recordEvent('task_status_changed', type, event.task_id)
  }
  const onProgress = (event: TaskProgressEvent) => {
    const type: 'task_progress' = event.type
    recordEvent('task_progress', type, event.task_id)
  }
  const onCompleted = (event: TaskCompletedEvent) => {
    const type: 'task_completed' = event.type
    recordEvent('task_completed', type, event.task_id)
  }
  const onFailed = (event: TaskFailedEvent) => {
    const type: 'task_failed' = event.type
    recordEvent('task_failed', type, event.task_id)
  }

  useTaskEvents({ onStatusChange, onProgress, onCompleted, onFailed })
  useEffect(() => {
    window.__stackContract.listenersReady = true
  }, [])
  return null
}

function App() {
  const queryClient = useMemo(() => new QueryClient(), [])
  const socket = useMemo(() => {
    if (!gatewayUrl) throw new Error('gateway query parameter is required')
    const auth = organizationId ? { org_id: organizationId } : {}
    return io(gatewayUrl, {
      path: '/ws/socket.io/',
      withCredentials: true,
      transports: ['websocket'],
      reconnection: false,
      autoConnect: false,
      auth,
    })
  }, [])

  useEffect(() => {
    const onConnect = () => {
      window.__stackContract.socket.status = 'connected'
      window.__stackContract.socket.error = null
    }
    const onConnectError = (error: Error) => {
      window.__stackContract.socket.status = 'rejected'
      window.__stackContract.socket.error = error.message
    }
    socket.on('connect', onConnect)
    socket.on('connect_error', onConnectError)

    void Promise.all([request('/users'), request('/__stack/principal')]).then(
      ([users, principal]) => {
        window.__stackContract.api = { users, principal }
      },
    )
    const connectTimer = window.setTimeout(() => socket.connect(), 0)

    return () => {
      window.clearTimeout(connectTimer)
      socket.off('connect', onConnect)
      socket.off('connect_error', onConnectError)
      socket.disconnect()
    }
  }, [socket])

  return (
    <QueryClientProvider client={queryClient}>
      <SocketContext.Provider value={socket}>
        <TaskEventListener />
      </SocketContext.Provider>
    </QueryClientProvider>
  )
}

const root = document.getElementById('root')
if (!root) throw new Error('root element is missing')
createRoot(root).render(<App />)
