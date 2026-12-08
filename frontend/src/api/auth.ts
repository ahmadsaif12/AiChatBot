const apiUrl = import.meta.env.VITE_API_URL ?? ''

export type LoginResult = {
  success: boolean
  mode: string
  warning: string | null
}

export async function login(username: string, password: string): Promise<LoginResult> {
  const response = await fetch(`${apiUrl}/api/v1/auth/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  })
  if (!response.ok) {
    let detail = `Login failed (${response.status})`
    try {
      const body = (await response.json()) as { detail?: string }
      if (body.detail) detail = body.detail
    } catch {
      // keep the generic message
    }
    throw new Error(detail)
  }
  return response.json() as Promise<LoginResult>
}
