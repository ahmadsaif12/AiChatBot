import { useState } from 'react'
import {
  flexRender,
  getCoreRowModel,
  getFilteredRowModel,
  getPaginationRowModel,
  getSortedRowModel,
  useReactTable,
  type ColumnDef,
  type SortingState,
} from '@tanstack/react-table'

import { formatCount, formatMoney } from '../lib/format'
import { Input } from './ui/input'

export type AccountingColumn = {
  key: string
  header: string
  numeric?: boolean
  currency?: boolean
}

type Row = Record<string, unknown>

export function AccountingTable({
  columns,
  rows,
  totals,
  pageSize = 8,
  searchable = true,
  totalLabel,
}: {
  columns: AccountingColumn[]
  rows: Row[]
  totals?: Record<string, number>
  pageSize?: number
  searchable?: boolean
  totalLabel?: string
}) {
  const [sorting, setSorting] = useState<SortingState>([])
  const [globalFilter, setGlobalFilter] = useState('')

  const tableColumns: ColumnDef<Row>[] = columns.map((column) => ({
    id: column.key,
    accessorFn: (row) => row[column.key],
    header: column.header,
    cell: ({ getValue }) => {
      const value = getValue()
      if (value === null || value === undefined || value === '') return '—'
      if (column.currency) return formatMoney(Number(value) || 0)
      if (column.numeric) return formatCount(Number(value) || 0)
      return String(value)
    },
    sortingFn: column.numeric || column.currency ? 'basic' : 'alphanumeric',
  }))

  const table = useReactTable({
    data: rows,
    columns: tableColumns,
    state: { sorting, globalFilter },
    onSortingChange: setSorting,
    onGlobalFilterChange: setGlobalFilter,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
    getFilteredRowModel: getFilteredRowModel(),
    getPaginationRowModel: getPaginationRowModel(),
    initialState: { pagination: { pageSize } },
  })

  const totalRow = totals
    ? columns.map((column, index) => {
        if (index === 0) {
          const count = table.getFilteredRowModel().rows.length
          return totalLabel ?? `Total · ${formatCount(count)} rows`
        }
        const value = totals[column.key]
        return value === undefined ? '' : column.currency ? formatMoney(value) : formatCount(value)
      })
    : null

  const visibleRows = table.getFilteredRowModel().rows.length
  const pageRows = table.getRowModel().rows

  return (
    <div className="accounting-table">
      {searchable && (
        <div className="table-toolbar">
          <Input
            type="search"
            value={globalFilter}
            onChange={(event) => setGlobalFilter(event.target.value)}
            placeholder="Search…"
            aria-label="Search table"
          />
          <span className="muted-cell">{formatCount(visibleRows)} rows</span>
        </div>
      )}
      <div className="table-scroll">
        <table>
          <thead>
            {table.getHeaderGroups().map((headerGroup) => (
              <tr key={headerGroup.id}>
                {headerGroup.headers.map((header) => {
                  const accounting = columns.find((column) => column.key === header.column.id)
                  const sorted = header.column.getIsSorted()
                  return (
                    <th
                      key={header.id}
                      className={accounting?.numeric || accounting?.currency ? 'num sortable' : 'sortable'}
                      onClick={header.column.getToggleSortingHandler()}
                      aria-sort={sorted === 'asc' ? 'ascending' : sorted === 'desc' ? 'descending' : 'none'}
                    >
                      {flexRender(header.column.columnDef.header, header.getContext())}
                      <span className="sort-indicator" aria-hidden="true">
                        {sorted === 'asc' ? '▲' : sorted === 'desc' ? '▼' : '↕'}
                      </span>
                    </th>
                  )
                })}
              </tr>
            ))}
          </thead>
          <tbody>
            {pageRows.length === 0 ? (
              <tr>
                <td className="muted-cell" colSpan={columns.length}>
                  No matching rows.
                </td>
              </tr>
            ) : (
              pageRows.map((row) => (
                <tr key={row.id}>
                  {row.getVisibleCells().map((cell) => {
                    const accounting = columns.find((column) => column.key === cell.column.id)
                    return (
                      <td
                        key={cell.id}
                        className={accounting?.numeric || accounting?.currency ? 'num' : undefined}
                      >
                        {flexRender(cell.column.columnDef.cell, cell.getContext())}
                      </td>
                    )
                  })}
                </tr>
              ))
            )}
          </tbody>
          {totalRow && (
            <tfoot>
              <tr>
                {totalRow.map((value, index) => (
                  <td
                    key={columns[index].key}
                    className={columns[index].numeric || columns[index].currency ? 'num' : undefined}
                  >
                    {value}
                  </td>
                ))}
              </tr>
            </tfoot>
          )}
        </table>
      </div>
      {table.getPageCount() > 1 && (
        <div className="table-pagination">
          <button type="button" className="text-button" onClick={() => table.previousPage()} disabled={!table.getCanPreviousPage()}>
            ← Prev
          </button>
          <span className="muted-cell">
            Page {table.getState().pagination.pageIndex + 1} of {table.getPageCount()}
          </span>
          <button type="button" className="text-button" onClick={() => table.nextPage()} disabled={!table.getCanNextPage()}>
            Next →
          </button>
        </div>
      )}
    </div>
  )
}
