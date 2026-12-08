const apiUrl = import.meta.env.VITE_API_URL ?? ''

export type ProviderStatus = {
  openrouter_key_set: boolean
  openrouter_model: string | null
  openrouter_base_url: string | null
  openai_key_set: boolean
  openai_model: string | null
  openai_base_url: string | null
}

export type AccountingSettings = {
  configured: boolean
  domain: string | null
  database: string | null
  sales_register_configured: boolean
  transaction_configured: boolean
  providers: ProviderStatus
}

export type TestConnectionResult = {
  success: boolean
  error: string | null
  status_code: number
  record_count: number
  columns: string[]
  date_min: string | null
  date_max: string | null
  sample_rows: Record<string, unknown>[]
}

async function readDetail(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: string }
    return body.detail ?? `Request failed (${response.status})`
  } catch {
    return `Request failed (${response.status})`
  }
}

export async function getAccountingSettings(): Promise<AccountingSettings> {
  const response = await fetch(`${apiUrl}/api/v1/settings/accounting`)
  if (!response.ok) {
    throw new Error(await readDetail(response))
  }
  return response.json() as Promise<AccountingSettings>
}

export async function testAccountingConnection(payload: {
  domain: string
  database: string
  api: 'account-transaction' | 'sales-register'
}): Promise<TestConnectionResult> {
  const response = await fetch(`${apiUrl}/api/v1/settings/accounting/test`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  if (!response.ok) {
    throw new Error(await readDetail(response))
  }
  return response.json() as Promise<TestConnectionResult>
}

export async function saveAccountingSettings(payload: {
  domain: string
  database: string
}): Promise<AccountingSettings> {
  const response = await fetch(`${apiUrl}/api/v1/settings/accounting`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  if (!response.ok) {
    throw new Error(await readDetail(response))
  }
  return response.json() as Promise<AccountingSettings>
}

export type CacheStats = {
  hits: number
  misses: number
  hit_rate: number | null
  entries: number
  ttl_seconds: number
}

export async function getCacheStats(): Promise<CacheStats> {
  const response = await fetch(`${apiUrl}/api/v1/settings/cache`)
  if (!response.ok) {
    throw new Error(await readDetail(response))
  }
  return response.json() as Promise<CacheStats>
}

export async function clearReportCache(): Promise<{ deleted: number }> {
  const response = await fetch(`${apiUrl}/api/v1/settings/cache/clear`, { method: 'POST' })
  if (!response.ok) {
    throw new Error(await readDetail(response))
  }
  return response.json() as Promise<{ deleted: number }>
}

export async function setCacheTtl(ttlSeconds: number): Promise<{ ttl_seconds: number }> {
  const response = await fetch(`${apiUrl}/api/v1/settings/cache/ttl`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ttl_seconds: ttlSeconds }),
  })
  if (!response.ok) {
    throw new Error(await readDetail(response))
  }
  return response.json() as Promise<{ ttl_seconds: number }>
}
