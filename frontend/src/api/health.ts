export type ServiceHealth = {
  status: 'ok'
  service: string
  timestamp: string
}

const apiUrl = import.meta.env.VITE_API_URL ?? ''

export async function getBackendHealth(): Promise<ServiceHealth> {
  const response = await fetch(`${apiUrl}/health`)
  if (!response.ok) {
    throw new Error(`Backend health check failed (${response.status})`)
  }
  return response.json() as Promise<ServiceHealth>
}
