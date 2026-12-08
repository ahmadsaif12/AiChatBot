const apiUrl = import.meta.env.VITE_API_URL ?? ''

export type MonthlySalesTotal = {
  month: string
  value: number
  qty: number
  rows: number
}

export type BreakdownEntry = {
  code: string
  description: string
  value: number
  qty: number
}

export type SalesSummary = {
  source: string
  calculation_version: string
  generated_at: string
  fetched_at: string
  cached: boolean
  date_from: string | null
  date_to: string | null
  period_start: string | null
  period_end: string | null
  source_row_count: number
  row_count: number
  skipped_rows: number
  total_value: number
  total_qty: number
  monthly: MonthlySalesTotal[]
  top_products: BreakdownEntry[]
  top_groups: BreakdownEntry[]
}

export type LedgerBalance = {
  code: string
  ledger: string
  debit: number
  credit: number
  balance: number
}

export type AccountSummary = {
  source: string
  calculation_version: string
  generated_at: string
  fetched_at: string
  cached: boolean
  date_from: string | null
  date_to: string | null
  source_row_count: number
  row_count: number
  skipped_rows: number
  total_debit: number
  total_credit: number
  total_receivables: number
  total_payables: number
  top_debtors: LedgerBalance[]
  top_creditors: LedgerBalance[]
}

async function getJson<T>(path: string): Promise<T> {
  const response = await fetch(`${apiUrl}${path}`)
  if (!response.ok) {
    throw new Error(`Report request failed (${response.status})`)
  }
  return response.json() as Promise<T>
}

function summaryParams(dateTo?: string): string {
  const params = new URLSearchParams()
  if (dateTo) params.set('date_to', dateTo)
  params.set('top_n', '5')
  return `?${params.toString()}`
}

export function getSalesSummary(dateTo?: string): Promise<SalesSummary> {
  return getJson<SalesSummary>(`/api/v1/reports/sales-summary${summaryParams(dateTo)}`)
}

export function getAccountSummary(dateTo?: string): Promise<AccountSummary> {
  return getJson<AccountSummary>(`/api/v1/reports/account-summary${summaryParams(dateTo)}`)
}
