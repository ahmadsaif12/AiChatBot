const apiUrl = import.meta.env.VITE_API_URL ?? ''

export type ChatHistoryMessage = { role: 'user' | 'assistant'; content: string }

export type ChatSource = 'finance' | 'sales' | 'purchase' | 'inventory' | 'tax'

export type ChatResult = {
  answer: string
  tool_used: string | null
  data: Record<string, unknown> | null
  presentation: string
}

export async function sendChatMessage(
  message: string,
  asOfDate?: string,
  history: ChatHistoryMessage[] = [],
  source?: ChatSource,
): Promise<ChatResult> {
  const response = await fetch(`${apiUrl}/api/v1/chat`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ message, as_of_date: asOfDate || null, history, source: source ?? null }),
  })
  if (!response.ok) {
    let detail = `Chat request failed (${response.status})`
    try {
      const body = (await response.json()) as { detail?: string }
      if (body.detail) detail = body.detail
    } catch {
      // keep the generic message
    }
    throw new Error(detail)
  }
  return response.json() as Promise<ChatResult>
}
