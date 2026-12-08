import type { ReactNode } from 'react'

import { formatMoney } from '../lib/format'
import { AccountingTable, type AccountingColumn } from './AccountingTable'
import {
  GroupBarChart,
  GroupPieChart,
  SalesLineChart,
  SalesTrendChart,
  type GroupPoint,
  type MonthlyPoint,
} from './ReportCharts'

type AnyRecord = Record<string, unknown>

function asRecord(value: unknown): AnyRecord | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as AnyRecord)
    : null
}

function asRecords(value: unknown): AnyRecord[] {
  return Array.isArray(value)
    ? value.filter((item): item is AnyRecord => asRecord(item) !== null)
    : []
}

function monthlyPoints(value: unknown): MonthlyPoint[] {
  return asRecords(value).map((point) => ({
    month: String(point.month ?? ''),
    value: Number(point.value) || 0,
    qty: Number(point.qty) || 0,
    rows: Number(point.rows) || 0,
  }))
}

function groupPoints(value: unknown): GroupPoint[] {
  return asRecords(value).map((entry) => ({
    label: String(entry.description ?? entry.ledger ?? entry.code ?? ''),
    value: Number(entry.value ?? entry.balance) || 0,
  }))
}

const SAMPLE_LABELS: Record<string, string> = {
  date: 'Date',
  voucher_number: 'Voucher',
  ledger: 'Ledger',
  product_description: 'Product',
  debit: 'Debit',
  credit: 'Credit',
  value: 'Value',
  qty: 'Qty',
}

function sampleTable(root: AnyRecord): ReactNode {
  const samples = asRecords(root.sample_rows)
  if (samples.length === 0) return null

  const allColumns: AccountingColumn[] = [
    'date',
    'voucher_number',
    'ledger',
    'product_description',
    'debit',
    'credit',
    'value',
    'qty',
  ]
    .filter((key) => samples.some((row) => row[key] !== undefined && row[key] !== null))
    .map((key) => ({
      key,
      header: SAMPLE_LABELS[key] ?? key,
      currency: ['debit', 'credit', 'value'].includes(key),
      numeric: key === 'qty',
    }))

  // A value identical in every row (e.g. the ledger being queried) is shown
  // once above the table instead of repeated in every row.
  let constantColumns = allColumns.filter((column) => {
    const first = samples[0][column.key]
    return (
      first !== null &&
      first !== undefined &&
      String(first).trim() !== '' &&
      samples.every((row) => String(row[column.key] ?? '') === String(first))
    )
  })
  let visibleColumns = allColumns.filter((column) => !constantColumns.includes(column))
  if (visibleColumns.length === 0) {
    constantColumns = []
    visibleColumns = allColumns
  }

  const totals: Record<string, number> = {}
  for (const [key, source] of [
    ['debit', 'total_debit'],
    ['credit', 'total_credit'],
    ['value', 'total_value'],
    ['qty', 'total_qty'],
  ] as const) {
    if (root[source] !== undefined) totals[key] = Number(root[source])
  }

  return (
    <div key="samples">
      {constantColumns.length > 0 && (
        <p className="message-data-title">
          {constantColumns
            .map((column) => `${column.header}: ${String(samples[0][column.key])}`)
            .join(' · ')}
        </p>
      )}
      <AccountingTable
        columns={visibleColumns}
        rows={samples}
        totals={Object.keys(totals).length > 0 ? totals : undefined}
        pageSize={8}
      />
    </div>
  )
}

function sectionsFor(root: AnyRecord, presentation: string, prefix = ''): ReactNode[] {
  const sections: ReactNode[] = []
  const tableOnly = presentation === 'table'

  // Trial balance entries.
  const entries = asRecords(root.entries)
  if (entries.length > 0) {
    sections.push(
      <div key={`${prefix}entries`}>
        <p className="message-data-title">Trial balance</p>
        <AccountingTable
          columns={[
            { key: 'ledger', header: 'Ledger' },
            { key: 'debit', header: 'Debit', currency: true },
            { key: 'credit', header: 'Credit', currency: true },
            { key: 'net_debit_minus_credit', header: 'Balance', currency: true },
          ]}
          rows={entries}
          pageSize={10}
        />
        <p className="muted-cell">
          Debit balances {formatMoney(Number(root.total_debit_balances) || 0)} · Credit
          balances {formatMoney(Number(root.total_credit_balances) || 0)}
        </p>
      </div>,
    )
  }

  // Backend-computed period comparison (never model arithmetic).
  const comparison = asRecord(root.comparison)
  if (comparison) {
    const current = asRecord(root.current_period)
    const previous = asRecord(root.previous_period)
    const difference = Number(comparison.difference) || 0
    const percent = comparison.percent_change
    sections.push(
      <div key={`${prefix}comparison`} className="compare-grid">
        <div className="compare-card">
          <span>Current period</span>
          <strong>{formatMoney(Number(comparison.current_total))}</strong>
          <small>{current ? `${current.date_from} → ${current.date_to}` : ''}</small>
        </div>
        <div className="compare-card">
          <span>Previous period</span>
          <strong>{formatMoney(Number(comparison.previous_total))}</strong>
          <small>{previous ? `${previous.date_from} → ${previous.date_to}` : ''}</small>
        </div>
        <div className="compare-card">
          <span>Difference</span>
          <strong className={difference >= 0 ? 'positive' : 'negative'}>
            {formatMoney(difference)}
          </strong>
          <small>{percent === null || percent === undefined ? '' : `${percent}% change`}</small>
        </div>
      </div>,
    )
  }

  // Monthly series: chart by default, table only when explicitly requested.
  const monthly = monthlyPoints(root.monthly)
  if (monthly.length > 0) {
    const rawMonthly = asRecords(root.monthly)
    if (tableOnly) {
      sections.push(
        <AccountingTable
          key={`${prefix}monthly-table`}
          columns={[
            { key: 'month', header: 'Month' },
            { key: 'value', header: 'Sales', currency: true },
            { key: 'qty', header: 'Qty', numeric: true },
            { key: 'rows', header: 'Entries', numeric: true },
          ]}
          rows={rawMonthly}
          pageSize={12}
        />,
      )
    } else if (presentation === 'line') {
      sections.push(<SalesLineChart key={`${prefix}monthly-line`} monthly={monthly} />)
    } else {
      sections.push(<SalesTrendChart key={`${prefix}monthly-bar`} monthly={monthly} />)
    }
  }

  // Group breakdowns: pie/bar only when not asking for a table.
  const groups = groupPoints(root.top_groups)
  if (groups.length > 0) {
    if (tableOnly) {
      sections.push(
        <AccountingTable
          key={`${prefix}groups-table`}
          columns={[
            { key: 'description', header: 'Group' },
            { key: 'value', header: 'Sales', currency: true },
            { key: 'qty', header: 'Qty', numeric: true },
          ]}
          rows={asRecords(root.top_groups)}
          pageSize={8}
        />,
      )
    } else if (presentation === 'pie') {
      sections.push(<GroupPieChart key={`${prefix}groups-pie`} groups={groups} />)
    } else if (monthly.length === 0) {
      sections.push(<GroupBarChart key={`${prefix}groups-bar`} groups={groups} />)
    }
  }

  sections.push(<div key={`${prefix}samples`}>{sampleTable(root)}</div>)

  // Ledger rankings.
  const rankings: [string, string][] = [
    ['top_debtors', 'Top debtors'],
    ['top_creditors', 'Top creditors'],
    ['top_ledgers', 'Top ledgers'],
  ]
  for (const [key, title] of rankings) {
    const rows = asRecords(root[key])
    if (rows.length === 0) continue
    const balanceKey = rows[0].balance !== undefined ? 'balance' : 'net_debit_minus_credit'
    sections.push(
      <div key={`${prefix}${key}`}>
        <p className="message-data-title">{title}</p>
        <AccountingTable
          columns={[
            { key: 'ledger', header: 'Ledger' },
            { key: 'debit', header: 'Debit', currency: true },
            { key: 'credit', header: 'Credit', currency: true },
            { key: balanceKey, header: 'Balance', currency: true },
          ]}
          rows={rows}
          searchable={false}
          pageSize={5}
        />
      </div>,
    )
  }

  // Full breakdowns only in explicit table mode, to avoid clutter.
  if (tableOnly) {
    const byType = asRecords(root.totals_by_type)
    if (byType.length > 0) {
      sections.push(
        <AccountingTable
          key={`${prefix}by-type`}
          columns={[
            { key: 'type', header: 'Type' },
            { key: 'debit', header: 'Debit', currency: true },
            { key: 'credit', header: 'Credit', currency: true },
            { key: 'net_debit_minus_credit', header: 'Net', currency: true },
            { key: 'rows', header: 'Rows', numeric: true },
          ]}
          rows={byType}
          pageSize={8}
        />,
      )
    }
    const byGroup = asRecords(root.totals_by_account_group)
    if (byGroup.length > 0) {
      sections.push(
        <AccountingTable
          key={`${prefix}by-group`}
          columns={[
            { key: 'account_group', header: 'Account group' },
            { key: 'debit', header: 'Debit', currency: true },
            { key: 'credit', header: 'Credit', currency: true },
            { key: 'net_debit_minus_credit', header: 'Net', currency: true },
            { key: 'rows', header: 'Rows', numeric: true },
          ]}
          rows={byGroup}
          pageSize={8}
        />,
      )
    }
  }

  // Combined summary responses render every section in one dashboard.
  for (const key of ['sales_summary', 'account_summary']) {
    const nested = asRecord(root[key])
    if (nested) sections.push(...sectionsFor(nested, presentation, `${prefix}${key}-`))
  }

  return sections
}

/** Render a structured backend chat payload: charts, tables, KPIs or all. */
export function ChatResponseRenderer({
  data,
  presentation = 'text',
}: {
  data: unknown
  presentation?: string
}) {
  const root = asRecord(data)
  if (!root) return null
  const sections = sectionsFor(root, presentation)
  if (sections.length === 0) return null
  return <div className="message-data-card">{sections}</div>
}
