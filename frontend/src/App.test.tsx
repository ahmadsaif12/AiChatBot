import { render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, test, vi } from 'vitest'
import App from './App'

vi.mock('./api/health', () => ({
  getBackendHealth: vi.fn().mockResolvedValue({ status: 'ok', service: 'backend', timestamp: '2026-01-01T00:00:00Z' }),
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
})
