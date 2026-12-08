import { render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, test, vi } from 'vitest'
import App from './App'

vi.mock('./api/health', () => ({
  getBackendHealth: vi.fn().mockResolvedValue({ status: 'ok', service: 'backend', timestamp: '2026-01-01T00:00:00Z' }),
}))

vi.mock('./api/settings', () => ({
  getAccountingSettings: vi.fn().mockResolvedValue({
    configured: true,
    domain: 'globaltechsolution.com.np',
    database: 'AI00008301',
    sales_register_configured: true,
    transaction_configured: true,
    providers: {
      openrouter_key_set: true,
      openrouter_model: 'openai/gpt-4o-mini',
      openrouter_base_url: 'https://openrouter.ai/api/v1',
      openai_key_set: true,
      openai_model: 'qwen2.5:7b',
      openai_base_url: 'http://localhost:11434/v1',
    },
  }),
  getCacheStats: vi.fn(),
  clearReportCache: vi.fn(),
  setCacheTtl: vi.fn(),
  saveAccountingSettings: vi.fn(),
  testAccountingConnection: vi.fn(),
}))

test('shows the reporting chat workspace', async () => {
  sessionStorage.setItem('data-studio-logged-in', '1')
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={queryClient}>
      <App />
    </QueryClientProvider>,
  )

  expect(screen.getByRole('heading', { name: 'What would you like to know?' })).toBeInTheDocument()
  expect(await screen.findByText('Backend: Connected')).toBeInTheDocument()

  // Provider switching tabs for the configured providers.
  expect(await screen.findByRole('tab', { name: 'Auto' })).toHaveAttribute('aria-selected', 'true')
  expect(screen.getByRole('tab', { name: 'OpenRouter' })).toBeInTheDocument()
  expect(screen.getByRole('tab', { name: 'Ollama (Local)' })).toBeInTheDocument()
})
