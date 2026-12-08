import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Legend,
  Line,
  LineChart,
  Pie,
  PieChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'

import { formatCompact, formatMoney } from '../lib/format'

export type MonthlyPoint = { month: string; value: number; qty?: number; rows?: number }
export type GroupPoint = { label: string; value: number }

const PALETTE = ['#6366f1', '#22c55e', '#f59e0b', '#06b6d4', '#ef4444', '#8b5cf6', '#ec4899', '#84cc16']

const tooltipStyle = {
  backgroundColor: 'var(--surface)',
  border: '1px solid var(--border)',
  borderRadius: 8,
  color: 'var(--text)',
  fontSize: 12,
}

const axisTick = { fill: 'var(--muted)', fontSize: 10 }

function shortMonth(value: string): string {
  return value.length >= 7 ? value.slice(2) : value
}

export function SalesTrendChart({
  monthly,
  formatLabel = shortMonth,
}: {
  monthly: MonthlyPoint[]
  formatLabel?: (value: string) => string
}) {
  return (
    <div className="chart-box" role="img" aria-label="Monthly sales bar chart">
      <ResponsiveContainer width="100%" height={260}>
        <BarChart data={monthly} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
          <XAxis
            dataKey="month"
            tickFormatter={formatLabel}
            tick={axisTick}
            axisLine={{ stroke: 'var(--border)' }}
            tickLine={false}
          />
          <YAxis
            tickFormatter={(value: number) => formatCompact(value)}
            tick={axisTick}
            axisLine={false}
            tickLine={false}
            width={48}
          />
          <Tooltip
            contentStyle={tooltipStyle}
            cursor={{ fill: 'var(--surface-raised)' }}
            formatter={(value) => [formatMoney(Number(value)), 'Sales']}
          />
          <Bar dataKey="value" name="Sales" radius={[4, 4, 0, 0]} fill="var(--accent)" maxBarSize={38} />
        </BarChart>
      </ResponsiveContainer>
    </div>
  )
}

export function SalesAreaChart({
  monthly,
  formatLabel = shortMonth,
}: {
  monthly: MonthlyPoint[]
  formatLabel?: (value: string) => string
}) {
  return (
    <div className="chart-box" role="img" aria-label="Monthly sales area chart">
      <ResponsiveContainer width="100%" height={260}>
        <AreaChart data={monthly} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
          <defs>
            <linearGradient id="salesAreaFill" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="var(--accent)" stopOpacity={0.5} />
              <stop offset="100%" stopColor="var(--accent)" stopOpacity={0.05} />
            </linearGradient>
          </defs>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
          <XAxis
            dataKey="month"
            tickFormatter={formatLabel}
            tick={axisTick}
            axisLine={{ stroke: 'var(--border)' }}
            tickLine={false}
          />
          <YAxis
            tickFormatter={(value: number) => formatCompact(value)}
            tick={axisTick}
            axisLine={false}
            tickLine={false}
            width={48}
          />
          <Tooltip
            contentStyle={tooltipStyle}
            formatter={(value) => [formatMoney(Number(value)), 'Sales']}
          />
          <Area
            type="monotone"
            dataKey="value"
            name="Sales"
            stroke="var(--accent)"
            strokeWidth={2}
            fill="url(#salesAreaFill)"
          />
        </AreaChart>
      </ResponsiveContainer>
    </div>
  )
}

export function DailySalesChart({ daily }: { daily: MonthlyPoint[] }) {
  return (
    <div className="chart-box" role="img" aria-label="Daily sales bar chart">
      <ResponsiveContainer width="100%" height={260}>
        <BarChart data={daily} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
          <XAxis
            dataKey="month"
            tickFormatter={(value: string) => value.slice(5)}
            tick={axisTick}
            axisLine={{ stroke: 'var(--border)' }}
            tickLine={false}
            interval="preserveStartEnd"
            minTickGap={18}
          />
          <YAxis
            tickFormatter={(value: number) => formatCompact(value)}
            tick={axisTick}
            axisLine={false}
            tickLine={false}
            width={48}
          />
          <Tooltip
            contentStyle={tooltipStyle}
            cursor={{ fill: 'var(--surface-raised)' }}
            formatter={(value) => [formatMoney(Number(value)), 'Sales']}
            labelFormatter={(label) => `Date: ${label}`}
          />
          <Bar dataKey="value" name="Sales" radius={[3, 3, 0, 0]} fill="var(--accent)" maxBarSize={18} />
        </BarChart>
      </ResponsiveContainer>
    </div>
  )
}

export function SalesLineChart({
  monthly,
  formatLabel = shortMonth,
}: {
  monthly: MonthlyPoint[]
  formatLabel?: (value: string) => string
}) {
  return (
    <div className="chart-box" role="img" aria-label="Monthly sales line chart">
      <ResponsiveContainer width="100%" height={260}>
        <LineChart data={monthly} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
          <XAxis
            dataKey="month"
            tickFormatter={formatLabel}
            tick={axisTick}
            axisLine={{ stroke: 'var(--border)' }}
            tickLine={false}
          />
          <YAxis
            tickFormatter={(value: number) => formatCompact(value)}
            tick={axisTick}
            axisLine={false}
            tickLine={false}
            width={48}
          />
          <Tooltip
            contentStyle={tooltipStyle}
            formatter={(value) => [formatMoney(Number(value)), 'Sales']}
          />
          <Line
            type="monotone"
            dataKey="value"
            name="Sales"
            stroke="var(--accent)"
            strokeWidth={2.5}
            dot={{ r: 3, fill: 'var(--accent)' }}
            activeDot={{ r: 5 }}
          />
        </LineChart>
      </ResponsiveContainer>
    </div>
  )
}

export function GroupPieChart({ groups }: { groups: GroupPoint[] }) {
  return (
    <div className="chart-box" role="img" aria-label="Sales by group pie chart">
      <ResponsiveContainer width="100%" height={260}>
        <PieChart>
          <Pie
            data={groups}
            dataKey="value"
            nameKey="label"
            cx="50%"
            cy="50%"
            outerRadius={92}
            innerRadius={46}
            paddingAngle={2}
          >
            {groups.map((group, index) => (
              <Cell key={group.label} fill={PALETTE[index % PALETTE.length]} />
            ))}
          </Pie>
          <Tooltip contentStyle={tooltipStyle} formatter={(value) => formatMoney(Number(value))} />
          <Legend wrapperStyle={{ fontSize: 11, color: 'var(--text-secondary)' }} />
        </PieChart>
      </ResponsiveContainer>
    </div>
  )
}

export function GroupBarChart({ groups }: { groups: GroupPoint[] }) {
  return (
    <div className="chart-box" role="img" aria-label="Sales by group bar chart">
      <ResponsiveContainer width="100%" height={260}>
        <BarChart data={groups} layout="vertical" margin={{ top: 8, right: 16, left: 8, bottom: 0 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" horizontal={false} />
          <XAxis
            type="number"
            tickFormatter={(value: number) => formatCompact(value)}
            tick={axisTick}
            axisLine={false}
            tickLine={false}
          />
          <YAxis
            type="category"
            dataKey="label"
            width={130}
            tick={axisTick}
            axisLine={false}
            tickLine={false}
          />
          <Tooltip
            contentStyle={tooltipStyle}
            cursor={{ fill: 'var(--surface-raised)' }}
            formatter={(value) => [formatMoney(Number(value)), 'Sales']}
          />
          <Bar dataKey="value" name="Sales" radius={[0, 4, 4, 0]} fill="var(--accent)" maxBarSize={22} />
        </BarChart>
      </ResponsiveContainer>
    </div>
  )
}
