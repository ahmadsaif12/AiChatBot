import type { ReactNode } from 'react'

import { formatCount, formatMoney } from '../lib/format'
import { AccountingTable, type AccountingColumn } from './AccountingTable'
import {
  DailySalesChart,
  GroupBarChart,
  GroupPieChart,
  SalesAreaChart,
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

function Kpi({ label, value }: { label: string; value: string }) {
  return (
    <div className="kpi-chip">
      <span>{label}</span>
      <strong>{value}</strong>
    </div>
  )
}

function CollapsibleSection({
  title,
  count,
  children,
  defaultOpen = false,
}: {
  title: string
  count?: number
  children: ReactNode
  defaultOpen?: boolean
}) {
  return (
    <details className="collapsible" open={defaultOpen || undefined}>
      <summary>
        <span>{title}</span>
        {count !== undefined && <span className="muted-cell">{formatCount(count)}</span>}
      </summary>
      <div className="collapsible-body">{children}</div>
    </details>
  )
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
    <div>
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

function ledgerSection(root: AnyRecord, prefix: string): ReactNode {
  const ledgers = asRecords(root.ledgers)
  if (ledgers.length === 0) return null
  return (
    <CollapsibleSection
      key={`${prefix}ledgers`}
      title="Matched ledgers"
      count={ledgers.length}
      defaultOpen={ledgers.length <= 10}
    >
      <AccountingTable
        columns={[
          { key: 'ledger', header: 'Ledger' },
          { key: 'debit', header: 'Debit', currency: true },
          { key: 'credit', header: 'Credit', currency: true },
          { key: 'net_debit_minus_credit', header: 'Net', currency: true },
          { key: 'rows', header: 'Rows', numeric: true },
        ]}
        rows={ledgers}
        pageSize={10}
        totals={{ debit: Number(root.total_debit), credit: Number(root.total_credit) }}
      />
    </CollapsibleSection>
  )
}

function generalLedgerSections(root: AnyRecord, prefix: string): ReactNode[] {
  const accounts = asRecords(root.accounts)
  if (accounts.length === 0) {
    const [statement] = [null]
    void statement
    return []
  }
  if (accounts[0].entries_omitted === true) {
    return [
      <CollapsibleSection
        key={`${prefix}gl-all`}
        title="General ledger · all accounts"
        count={accounts.length}
        defaultOpen
      >
        <AccountingTable
          columns={[
            { key: 'ledger', header: 'Ledger' },
            { key: 'opening_balance', header: 'Opening', currency: true },
            { key: 'period_debit', header: 'Debit', currency: true },
            { key: 'period_credit', header: 'Credit', currency: true },
            { key: 'closing_balance', header: 'Closing', currency: true },
            { key: 'row_count', header: 'Rows', numeric: true },
          ]}
          rows={accounts}
          pageSize={10}
        />
      </CollapsibleSection>,
    ]
  }

  return accounts.map((account) => {
    const entries = asRecords(account.entries)
    const hasNarration = entries.some(
      (entry) => entry.narration !== null && entry.narration !== undefined,
    )
    const columns: AccountingColumn[] = [
      { key: 'date', header: 'Date' },
      { key: 'voucher_number', header: 'Voucher' },
      { key: 'source', header: 'Source' },
      ...(hasNarration ? [{ key: 'narration', header: 'Narration' }] : []),
      { key: 'debit', header: 'Debit', currency: true },
      { key: 'credit', header: 'Credit', currency: true },
      { key: 'running_balance', header: 'Running balance', currency: true },
    ]
    return (
      <div key={`${prefix}gl-${String(account.code)}-${String(account.ledger)}`}>
        <p className="message-data-title">General ledger · {String(account.ledger)}</p>
        <div className="kpi-strip">
          <Kpi label="Opening" value={formatMoney(Number(account.opening_balance))} />
          <Kpi label="Period debit" value={formatMoney(Number(account.period_debit))} />
          <Kpi label="Period credit" value={formatMoney(Number(account.period_credit))} />
          <Kpi
            label={`Closing (${String(account.closing_side ?? 'nil')})`}
            value={formatMoney(Number(account.closing_balance))}
          />
        </div>
        {entries.length > 0 && (
          <AccountingTable
            columns={columns}
            rows={entries}
            totals={{
              debit: Number(account.period_debit),
              credit: Number(account.period_credit),
              running_balance: Number(account.closing_balance),
            }}
            totalLabel={`Total · ${formatCount(Number(account.entry_count))} entries`}
            pageSize={10}
          />
        )}
        {account.entries_truncated === true && (
          <p className="muted-cell">Showing the first {entries.length} entries.</p>
        )}
      </div>
    )
  })
}

function sectionsFor(root: AnyRecord, presentation: string, prefix = ''): ReactNode[] {
  const sections: ReactNode[] = []
  const tableOnly = presentation === 'table'
  const focused = root.response_mode !== 'dashboard'

  // Trial balance: one summarized row per account.
  const entries = asRecords(root.entries)
  if (entries.length > 0) {
    const hasOpening = entries[0].opening_debit !== undefined
    const columns: AccountingColumn[] = hasOpening
      ? [
          { key: 'ledger', header: 'Ledger' },
          { key: 'opening_debit', header: 'Opening Dr', currency: true },
          { key: 'opening_credit', header: 'Opening Cr', currency: true },
          { key: 'period_debit', header: 'Period Dr', currency: true },
          { key: 'period_credit', header: 'Period Cr', currency: true },
          { key: 'closing_debit', header: 'Closing Dr', currency: true },
          { key: 'closing_credit', header: 'Closing Cr', currency: true },
        ]
      : [
          { key: 'ledger', header: 'Ledger' },
          { key: 'debit', header: 'Debit', currency: true },
          { key: 'credit', header: 'Credit', currency: true },
          { key: 'net_debit_minus_credit', header: 'Balance', currency: true },
        ]
    sections.push(
      <div key={`${prefix}entries`}>
        <p className="message-data-title">Trial balance</p>
        <AccountingTable columns={columns} rows={entries} pageSize={10} />
        <p className="muted-cell">
          Closing balances: Dr {formatMoney(Number(root.total_debit_balances) || 0)} · Cr{' '}
          {formatMoney(Number(root.total_credit_balances) || 0)}
        </p>
      </div>,
    )
  }

  // General Ledger statements.
  sections.push(...generalLedgerSections(root, prefix))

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

  const comparisonMonths = asRecords(root.comparison_months)
  if (comparisonMonths.length > 0) {
    sections.push(
      <AccountingTable
        key={`${prefix}comparison-months`}
        columns={[
          { key: 'month', header: 'Nepali month' },
          { key: 'nepali_year', header: 'Year', numeric: true },
          { key: 'total_value', header: 'Revenue', currency: true },
          { key: 'total_qty', header: 'Qty', numeric: true },
          { key: 'row_count', header: 'Records', numeric: true },
          { key: 'percent_change', header: '% change' },
        ]}
        rows={comparisonMonths}
        pageSize={12}
      />,
    )
  }

  // A simple comparison question returns only its comparison output.
  if (focused && (comparison || asRecords(root.comparison_months).length > 0)) {
    return sections
  }

  // KPI strip for summary payloads that have no detail table to repeat.
  const hasDetailTable = entries.length > 0 || asRecords(root.sample_rows).length > 0
  if (!comparison && !hasDetailTable && asRecords(root.accounts).length === 0) {
    const candidates: [string, unknown][] = [
      ['Sales', root.total_value],
      ['Receivables', root.total_receivables],
      ['Payables', root.total_payables],
      ['Quantity', root.total_qty],
      ['Days', root.distinct_days],
      ['Avg/day', root.average_daily_value],
      ['Rows', root.row_count],
    ]
    const kpis = candidates.filter(([, value]) => value !== undefined && value !== null).slice(0, 4)
    if (kpis.length > 0) {
      sections.push(
        <div className="kpi-strip" key={`${prefix}kpi`}>
          {kpis.map(([label, value]) => (
            <Kpi
              key={label}
              label={label}
              value={
                label === 'Quantity' || label === 'Days' || label === 'Rows'
                  ? formatCount(Number(value))
                  : formatMoney(Number(value))
              }
            />
          ))}
        </div>,
      )
    }
  }

  // Daily series for short periods (e.g. one Nepali month); monthly otherwise.
  const daily = asRecords(root.daily).map((point) => ({
    month: String(point.date ?? ''),
    value: Number(point.value) || 0,
  }))
  const showDaily = !tableOnly && daily.length > 0 && daily.length <= 62
  const nepaliMonthly = asRecords(root.nepali_monthly).map((entry) => ({
    month: `${String(entry.month_name ?? '')} ${String(entry.nepali_year ?? '')}`.trim(),
    value: Number(entry.value) || 0,
  }))
  // Nepali months are the accounting months: chart them, never Gregorian YYYY-MM.
  const isNepaliMonthView = nepaliMonthly.length > 0
  const identity = (value: string) => value
  const monthly = monthlyPoints(root.monthly)
  if (monthly.length > 0 && !showDaily && !isNepaliMonthView) {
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
    } else if (presentation === 'area') {
      sections.push(<SalesAreaChart key={`${prefix}monthly-area`} monthly={monthly} />)
    } else {
      sections.push(<SalesTrendChart key={`${prefix}monthly-bar`} monthly={monthly} />)
    }
  }
  if (isNepaliMonthView && !showDaily) {
    if (tableOnly) {
      const ranking =
        asRecords(root.nepali_monthly_ranking).length > 0
          ? asRecords(root.nepali_monthly_ranking)
          : [...asRecords(root.nepali_monthly)]
              .sort((left, right) => Number(right.value) - Number(left.value))
              .map((entry, index) => ({ ...entry, rank: index + 1 }))
      if (daily.length === 0 || daily.length > 62) {
        sections.push(
          <AccountingTable
            key={`${prefix}nepali-monthly-table`}
            columns={[
              { key: 'rank', header: 'Rank', numeric: true },
              { key: 'month_name', header: 'Nepali month' },
              { key: 'nepali_year', header: 'Year', numeric: true },
              { key: 'value', header: 'Sales', currency: true },
              { key: 'qty', header: 'Qty', numeric: true },
              { key: 'rows', header: 'Entries', numeric: true },
            ]}
            rows={ranking}
            pageSize={12}
          />,
        )
      }
    } else if (presentation === 'line') {
      sections.push(
        <SalesLineChart key={`${prefix}nepali-monthly-line`} monthly={nepaliMonthly} formatLabel={identity} />,
      )
    } else if (presentation === 'area') {
      sections.push(
        <SalesAreaChart key={`${prefix}nepali-monthly-area`} monthly={nepaliMonthly} formatLabel={identity} />,
      )
    } else {
      sections.push(
        <SalesTrendChart key={`${prefix}nepali-monthly-bar`} monthly={nepaliMonthly} formatLabel={identity} />,
      )
    }
  }
  if (showDaily) {
    sections.push(<DailySalesChart key={`${prefix}daily-bar`} daily={daily} />)
  }
  if (tableOnly && asRecords(root.daily).length > 0 && (!focused || daily.length <= 62)) {
    // The complete daily trend, every recorded date in ascending order.
    sections.push(
      <AccountingTable
        key={`${prefix}daily-table`}
        columns={[
          { key: 'date', header: 'Date' },
          { key: 'nepali_date', header: 'Nepali date' },
          { key: 'value', header: 'Revenue', currency: true },
          { key: 'qty', header: 'Qty', numeric: true },
          { key: 'rows', header: 'Records', numeric: true },
        ]}
        rows={asRecords(root.daily)}
        pageSize={15}
      />,
    )
  }

  // Group breakdowns: pie/bar only when not asking for a table.
  const groups = groupPoints(root.top_groups)
  if (tableOnly) {
    if (groups.length > 0 && (!focused || monthly.length === 0)) {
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
    }
  } else if (presentation === 'pie') {
    sections.push(<GroupPieChart key={`${prefix}groups-pie`} groups={groups} />)
  } else if (monthly.length === 0) {
    sections.push(<GroupBarChart key={`${prefix}groups-bar`} groups={groups} />)
  }

  const samples = sampleTable(root)
  if (samples) {
    sections.push(<div key={`${prefix}samples`}>{samples}</div>)
  }

  const ledgerList = ledgerSection(root, prefix)
  if (ledgerList) sections.push(ledgerList)

  // Ledger rankings (skip when the complete ledger list is already shown).
  const rankings: [string, string][] = [
    ['top_debtors', 'Top debtors'],
    ['top_creditors', 'Top creditors'],
    ['top_ledgers', 'Top ledgers'],
  ]
  for (const [key, title] of rankings) {
    if (key === 'top_ledgers' && asRecords(root.ledgers).length > 0) continue
    const rows = asRecords(root[key])
    if (rows.length === 0) continue
    const balanceKey = rows[0].balance !== undefined ? 'balance' : 'net_debit_minus_credit'
    sections.push(
      <CollapsibleSection key={`${prefix}${key}`} title={title} count={rows.length}>
        <AccountingTable
          columns={[
            { key: 'ledger', header: 'Ledger' },
            { key: 'debit', header: 'Debit', currency: true },
            { key: 'credit', header: 'Credit', currency: true },
            { key: balanceKey, header: 'Balance', currency: true },
          ]}
          rows={rows}
          searchable={false}
          pageSize={10}
        />
      </CollapsibleSection>,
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
