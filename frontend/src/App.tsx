import { useEffect, useState, type FormEvent, type KeyboardEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { login } from './api/auth'
import { sendChatMessage, type ChatProvider, type ChatUsage } from './api/chat'
import { getBackendHealth } from './api/health'
import { getAccountSummary, getSalesSummary } from './api/reports'
import {
  getAccountingSettings,
  getCacheStats,
  clearReportCache,
  setCacheTtl,
  saveAccountingSettings,
  testAccountingConnection,
  type ProviderStatus,
  type TestConnectionResult,
} from './api/settings'
import { ChatResponseRenderer } from './components/ChatResponseRenderer'
import { FormattedText } from './components/FormattedText'
import { SalesTrendChart } from './components/ReportCharts'
import { formatCompact, formatCount, formatMoney } from './lib/format'

type View = 'chat' | 'reports' | 'settings'
type FlowStep = 'settings' | 'login' | 'company'
type Message = {
  id: number
  role: 'user' | 'assistant'
  text: string
  data?: unknown
  presentation?: string
  provider?: string
  usage?: ChatUsage
  usageByProvider?: Record<string, ChatUsage>
}
type StoredChat = { id: number; title: string; messages: Message[]; updatedAt: number }

const LOGIN_KEY = 'data-studio-logged-in'
const CHATS_KEY = 'data-studio-chats'
const REPORT_SOURCE_KEY = 'data-studio-report-source'

type ReportSource = 'finance' | 'sales' | 'purchase' | 'inventory' | 'tax'

const REPORT_SOURCES: { id: ReportSource; label: string; api: 'account-transaction' | 'sales-register' | null }[] = [
  { id: 'finance', label: 'Finance', api: 'account-transaction' },
  { id: 'sales', label: 'Sales', api: 'sales-register' },
  { id: 'purchase', label: 'Purchase', api: null },
  { id: 'inventory', label: 'Inventory', api: null },
  { id: 'tax', label: 'Tax', api: null },
]

function loadReportSource(): ReportSource {
  const stored = localStorage.getItem(REPORT_SOURCE_KEY)
  if (stored === 'account') return 'finance' // legacy value
  return REPORT_SOURCES.some((entry) => entry.id === stored) ? (stored as ReportSource) : 'sales'
}

const PROVIDER_KEY = 'data-studio-chat-provider'

type ProviderTab = { id: ChatProvider; label: string }

const PROVIDER_LABELS: Record<string, string> = {
  openrouter: 'OpenRouter',
  ollama: 'Ollama',
  openai: 'OpenAI',
}

function providerLabel(id: string): string {
  return PROVIDER_LABELS[id] ?? id
}

function loadAiProvider(): ChatProvider {
  const stored = localStorage.getItem(PROVIDER_KEY)
  return stored === 'openrouter' || stored === 'ollama' || stored === 'openai' ? stored : 'auto'
}

/** Tabs for configured providers only; defaults shown until settings load. */
function buildProviderTabs(providers: ProviderStatus | undefined): ProviderTab[] {
  const tabs: ProviderTab[] = [{ id: 'auto', label: 'Auto' }]
  if (!providers || providers.openrouter_key_set) {
    tabs.push({ id: 'openrouter', label: 'OpenRouter' })
  }
  const secondConfigured =
    !providers || providers.openai_key_set || providers.openai_model || providers.openai_base_url
  if (secondConfigured) {
    const base = providers?.openai_base_url ?? ''
    const isLocal =
      base.includes('11434') || base.includes('localhost') || base.includes('127.0.0.1')
    tabs.push(
      isLocal
        ? { id: 'ollama', label: 'Ollama (Local)' }
        : { id: 'openai', label: 'OpenAI' },
    )
  }
  return tabs
}

function formatCost(value: number | null | undefined): string {
  return value != null && value > 0 ? ` · $${value.toFixed(6)}` : ''
}

/** Per-provider entries when a reply was split across providers (Auto fallback). */
function usageBreakdownEntries(
  byProvider: Record<string, ChatUsage> | undefined,
): [string, ChatUsage][] {
  if (!byProvider) return []
  const entries = Object.entries(byProvider).filter(([, usage]) => usage.total_tokens > 0)
  return entries.length >= 2 ? entries : []
}

function providerTabTitle(id: ChatProvider): string {
  if (id === 'auto') return 'Switch automatically when a provider\u2019s credits or key fail'
  return `Use ${providerLabel(id)} only for every message`
}

function loadStoredChats(): StoredChat[] {
  try {
    const parsed = JSON.parse(localStorage.getItem(CHATS_KEY) ?? '[]') as StoredChat[]
    return Array.isArray(parsed) ? parsed : []
  } catch {
    return []
  }
}

const suggestedQuestionsBySource: Record<ReportSource, string[]> = {
  sales: [
    'Show the monthly sales register',
    'Compare sales between the last two months',
    'Which product groups sold the most?',
    'Daily sales for this month',
  ],
  finance: [
    'What is the account transaction summary?',
    'Create a receivables report',
    'Show top outstanding debtors',
    'Trial balance for this year',
  ],
  purchase: ['What can you do in this module?', 'How do I connect a purchase API?'],
  inventory: ['What can you do in this module?', 'How do I connect an inventory API?'],
  tax: ['What can you do in this module?', 'How do I connect a tax API?'],
}

function App() {
  const queryClient = useQueryClient()
  const health = useQuery({ queryKey: ['backend-health'], queryFn: getBackendHealth })
  const [activeView, setActiveView] = useState<View>('chat')
  const [isDark, setIsDark] = useState(true)
  const [isSidebarOpen, setIsSidebarOpen] = useState(true)
  const [prompt, setPrompt] = useState('')
  const [messages, setMessages] = useState<Message[]>([])
  const [activeChat, setActiveChat] = useState('New conversation')
  const [asOfDate, setAsOfDate] = useState('')
  const [chats, setChats] = useState<StoredChat[]>(loadStoredChats)
  const [activeChatId, setActiveChatId] = useState<number | null>(null)
  const [isSending, setIsSending] = useState(false)
  const [loggedIn, setLoggedIn] = useState(() => sessionStorage.getItem(LOGIN_KEY) === '1')
  const [flowStep, setFlowStep] = useState<FlowStep>('settings')
  const [reportSource, setReportSource] = useState<ReportSource>(loadReportSource)
  const [aiProvider, setAiProvider] = useState<ChatProvider>(loadAiProvider)
  const providerSettings = useQuery({
    queryKey: ['accounting-settings'],
    queryFn: getAccountingSettings,
  })
  const providerTabs = buildProviderTabs(providerSettings.data?.providers)
  const sessionTokens = messages.reduce((sum, message) => sum + (message.usage?.total_tokens ?? 0), 0)
  const sessionCostUsd = messages.reduce<number | null>((sum, message) => {
    const cost = message.usage?.cost_usd
    return cost == null ? sum : (sum ?? 0) + cost
  }, null)
  const apiStatus = health.isSuccess ? 'Connected' : health.isError ? 'Unavailable' : 'Checking'

  // If the selected provider is no longer configured, fall back to Auto.
  useEffect(() => {
    if (!providerSettings.data) return
    const tabs = buildProviderTabs(providerSettings.data.providers)
    if (aiProvider !== 'auto' && !tabs.some((tab) => tab.id === aiProvider)) {
      setAiProvider('auto')
    }
  }, [providerSettings.data, aiProvider])

  function changeAiProvider(next: ChatProvider) {
    setAiProvider(next)
    try {
      localStorage.setItem(PROVIDER_KEY, next)
    } catch {
      // storage unavailable; keep the choice in memory only
    }
  }
  const suggestedQuestions = suggestedQuestionsBySource[reportSource]

  useEffect(() => {
    try {
      localStorage.setItem(CHATS_KEY, JSON.stringify(chats))
    } catch {
      // storage unavailable; history simply stays in memory
    }
  }, [chats])

  useEffect(() => {
    if (messages.length === 0) return
    const firstUser = messages.find((message) => message.role === 'user')
    if (!firstUser) return
    const id = activeChatId ?? firstUser.id
    const title = firstUser.text.length > 42 ? `${firstUser.text.slice(0, 42)}…` : firstUser.text
    setChats((current) => [
      { id, title, messages, updatedAt: Date.now() },
      ...current.filter((chat) => chat.id !== id),
    ])
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [messages])

  function startNewChat() {
    setMessages([])
    setPrompt('')
    setActiveChatId(null)
    setActiveChat('New conversation')
    setActiveView('chat')
  }

  function openStoredChat(chat: StoredChat) {
    setMessages(chat.messages)
    setActiveChatId(chat.id)
    setActiveChat(chat.title)
    setPrompt('')
    setActiveView('chat')
  }

  function deleteStoredChat(id: number) {
    setChats((current) => current.filter((chat) => chat.id !== id))
    if (activeChatId === id) startNewChat()
  }

  function logout() {
    sessionStorage.removeItem(LOGIN_KEY)
    setLoggedIn(false)
    setFlowStep('login')
  }

  async function sendMessage(rawPrompt = prompt) {
    const text = rawPrompt.trim()
    if (!text || isSending) return

    const userId = Date.now()
    const assistantId = userId + 1
    setMessages((current) => [
      ...current,
      { id: userId, role: 'user', text },
      { id: assistantId, role: 'assistant', text: 'Thinking…' },
    ])
    if (!activeChatId) setActiveChatId(userId)
    setActiveChat(text.length > 30 ? text.slice(0, 30) + '…' : text)
    setPrompt('')
    setIsSending(true)
    try {
      // Recent turns let the backend resolve follow-ups ("only cash sales",
      // "show it as a pie chart", ...). Bounded by the backend as well.
      const history = messages
        .filter((message) => message.text !== 'Thinking…')
        .slice(-6)
        .map((message) => ({ role: message.role, content: message.text }))
      const result = await sendChatMessage(text, asOfDate || undefined, history, reportSource, aiProvider)
      setMessages((current) =>
        current.map((message) =>
          message.id === assistantId
            ? {
                ...message,
                text: result.answer,
                data: result.data ?? undefined,
                presentation: result.presentation,
                provider: result.provider_used ?? undefined,
                usage: result.usage,
                usageByProvider: result.usage_by_provider,
              }
            : message,
        ),
      )
    } catch (error) {
      const detail = error instanceof Error && error.message ? ` (${error.message})` : ''
      setMessages((current) =>
        current.map((message) =>
          message.id === assistantId
            ? {
                ...message,
                text: `Sorry, I could not answer right now${detail}. Please check that the backend, MCP server and AI provider are running, then try again.`,
              }
            : message,
        ),
      )
    } finally {
      setIsSending(false)
    }
  }

  function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    sendMessage()
  }

  function onPromptKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault()
      sendMessage()
    }
  }

  if (!loggedIn) {
    return (
      <main className={['workspace', isDark ? 'theme-dark' : 'theme-light'].join(' ')}>
        {flowStep === 'settings' && (
          <section className="app-panel auth-screen">
            <SettingsView stepLabel="API Settings" onSaved={() => setFlowStep('login')} onSourceChange={setReportSource} />
          </section>
        )}
        {flowStep === 'login' && (
          <LoginView onBack={() => setFlowStep('settings')} onSuccess={() => setFlowStep('company')} />
        )}
        {flowStep === 'company' && (
          <CompanySelectView
            onSelect={() => {
              sessionStorage.setItem(LOGIN_KEY, '1')
              setLoggedIn(true)
            }}
          />
        )}
      </main>
    )
  }

  return (
    <main className={['workspace', isDark ? 'theme-dark' : 'theme-light'].join(' ')}>
      <aside className={['sidebar', isSidebarOpen ? '' : 'sidebar-hidden'].join(' ')} aria-label="Workspace navigation">
        <div className="sidebar-top">
          <div className="brand"><span className="brand-mark" aria-hidden="true">◫</span><span>Data Studio</span></div>
          <button className="icon-button" type="button" onClick={() => setIsSidebarOpen(false)} aria-label="Hide sidebar">‹</button>
        </div>

        <button className="new-chat-button" type="button" onClick={startNewChat}><span aria-hidden="true">+</span> New chat</button>

        <nav className="primary-nav" aria-label="Primary navigation">
          <NavItem icon="⌁" label="Chat" active={activeView === 'chat'} onClick={() => setActiveView('chat')} />
          <NavItem icon="▦" label="Reports" active={activeView === 'reports'} onClick={() => setActiveView('reports')} />
          <NavItem icon="⚙" label="Settings" active={activeView === 'settings'} onClick={() => setActiveView('settings')} />
        </nav>

        <div className="sidebar-section">
          <p>Recent chats</p>
          {chats.length === 0 && (
            <button className="history-item active-history" type="button" onClick={() => setActiveView('chat')}><span className="history-icon">◌</span><span>{activeChat}</span></button>
          )}
          {chats.map((chat) => (
            <span key={chat.id} className="history-row">
              <button
                className={['history-item', chat.id === activeChatId ? 'active-history' : ''].join(' ')}
                type="button"
                onClick={() => openStoredChat(chat)}
              >
                <span className="history-icon">◌</span><span>{chat.title}</span>
              </button>
              <button
                className="history-delete"
                type="button"
                aria-label={`Delete chat ${chat.title}`}
                onClick={() => deleteStoredChat(chat.id)}
              >×</button>
            </span>
          ))}
        </div>

        <div className="sidebar-footer">
          <span className={['status-dot', health.isSuccess ? 'online' : ''].join(' ')} aria-hidden="true" />
          <span>Backend: {apiStatus}</span>
          <button className="text-button" type="button" onClick={logout}>Logout</button>
        </div>
      </aside>

      <section className="app-panel">
        <header className="topbar">
          <div className="topbar-left">
            {!isSidebarOpen && <button className="icon-button" type="button" onClick={() => setIsSidebarOpen(true)} aria-label="Show sidebar">☰</button>}
            <button className="company-selector" type="button"><span className="company-dot" aria-hidden="true" />Global Tech Solution<span className="chevron" aria-hidden="true">⌄</span></button>
          </div>
          <div className="topbar-actions">
            <label className="date-control"><span>As of</span><input type="date" value={asOfDate} onChange={(event) => setAsOfDate(event.target.value)} /></label>
            <button className="icon-button" type="button" aria-label="Refresh reports" onClick={() => { void queryClient.invalidateQueries() }}>↻</button>
            <button className="theme-toggle" type="button" onClick={() => setIsDark((value) => !value)}>{isDark ? '☀ Light' : '◐ Dark'}</button>
          </div>
        </header>

        {activeView === 'chat' ? (
          <ChatView messages={messages} onSuggestion={sendMessage} prompt={prompt} onPromptChange={setPrompt} onSubmit={onSubmit} onKeyDown={onPromptKeyDown} isSending={isSending} suggestions={suggestedQuestions} aiProvider={aiProvider} providerTabs={providerTabs} onAiProviderChange={changeAiProvider} sessionTokens={sessionTokens} sessionCostUsd={sessionCostUsd} />
        ) : activeView === 'settings' ? (
          <SettingsView
            onSourceChange={setReportSource}
            onSaved={() => {
              void queryClient.invalidateQueries({ queryKey: ['sales-summary'] })
              void queryClient.invalidateQueries({ queryKey: ['account-summary'] })
              void queryClient.invalidateQueries({ queryKey: ['accounting-settings'] })
              setActiveView('reports')
            }}
          />
        ) : (
          <ReportsView
            asOfDate={asOfDate}
            source={reportSource}
            onAskQuestion={(question) => { setActiveView('chat'); sendMessage(question) }}
          />
        )}
      </section>
    </main>
  )
}

function NavItem({ icon, label, active, onClick }: { icon: string; label: string; active: boolean; onClick: () => void }) {
  return <button className={['nav-item', active ? 'active' : ''].join(' ')} type="button" onClick={onClick}><span aria-hidden="true">{icon}</span>{label}</button>
}

function ChatView({
  messages, onSuggestion, prompt, onPromptChange, onSubmit, onKeyDown, isSending, suggestions,
  aiProvider, providerTabs, onAiProviderChange, sessionTokens, sessionCostUsd,
}: {
  messages: Message[]
  onSuggestion: (question: string) => void
  prompt: string
  onPromptChange: (value: string) => void
  onSubmit: (event: FormEvent<HTMLFormElement>) => void
  onKeyDown: (event: KeyboardEvent<HTMLTextAreaElement>) => void
  isSending: boolean
  suggestions: string[]
  aiProvider: ChatProvider
  providerTabs: ProviderTab[]
  onAiProviderChange: (provider: ChatProvider) => void
  sessionTokens: number
  sessionCostUsd: number | null
}) {
  return (
    <div className="chat-layout">
      <div className="conversation" aria-live="polite">
        {messages.length === 0 ? (
          <div className="chat-welcome">
            <span className="welcome-icon" aria-hidden="true">⌁</span>
            <p className="eyebrow">REPORTING ASSISTANT</p>
            <h1>What would you like to know?</h1>
            <p>Ask about transactions, sales, balances, trends, and reports from your company data — in English, Nepali or Hinglish, in your own words.</p>
            <div className="suggestion-grid">
              {suggestions.map((question) => <button key={question} type="button" onClick={() => onSuggestion(question)}><span>{question}</span><span aria-hidden="true">↗</span></button>)}
            </div>
          </div>
        ) : (
          <div className="message-list">
            {messages.map((message) => (
              <article className={['message', message.role].join(' ')} key={message.id}>
                <span className="message-avatar" aria-hidden="true">{message.role === 'user' ? 'Y' : 'AI'}</span>
                <div>
                  <p className="message-author">
                    {message.role === 'user' ? 'You' : 'Reporting assistant'}
                    {message.role === 'assistant' && message.provider && (
                      <span className={['message-provider', `message-provider-${message.provider}`].join(' ')}>
                        {providerLabel(message.provider)}
                      </span>
                    )}
                    <span className="message-time">{new Date(message.id).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</span>
                  </p>
                  {message.text === 'Thinking…' ? (
                    <p className="message-text typing-indicator" aria-label="Thinking">
                      <span /><span /><span />
                    </p>
                  ) : (
                    <>
                      <FormattedText text={message.text} />
                      <ChatResponseRenderer data={message.data} presentation={message.presentation} />
                      {message.usage && message.usage.total_tokens > 0 && (
                        <div className="message-usage" aria-label="Token usage">
                          <span className="usage-chip usage-total">
                            <strong>{formatCount(message.usage.total_tokens)}</strong> tokens
                          </span>
                          <span className="usage-chip">↑ prompt {formatCount(message.usage.prompt_tokens)}</span>
                          <span className="usage-chip">↓ completion {formatCount(message.usage.completion_tokens)}</span>
                          {message.usage.cost_usd != null && message.usage.cost_usd > 0 && (
                            <span className="usage-chip usage-cost">${message.usage.cost_usd.toFixed(6)}</span>
                          )}
                          {usageBreakdownEntries(message.usageByProvider).map(([name, usage]) => (
                            <span key={name} className={`usage-chip usage-by-provider usage-provider-${name}`}>
                              {providerLabel(name)} {formatCount(usage.total_tokens)}
                            </span>
                          ))}
                        </div>
                      )}
                    </>
                  )}
                </div>
              </article>
            ))}
          </div>
        )}
      </div>

      {messages.length > 0 && (
        <div className="chat-suggestions" aria-label="Suggested questions">
          <span className="chip-label">Suggested:</span>
          {suggestions.map((question) => (
            <button key={question} type="button" className="chip" disabled={isSending} onClick={() => onSuggestion(question)}>{question}</button>
          ))}
        </div>
      )}

      <form className="composer-wrap" onSubmit={onSubmit}>
        <div className="provider-bar">
          <span className="provider-switch-label">AI Provider</span>
          <div className="provider-tabs" role="tablist" aria-label="AI provider">
            {providerTabs.map((tab) => (
              <button
                key={tab.id}
                type="button"
                role="tab"
                aria-selected={aiProvider === tab.id}
                title={providerTabTitle(tab.id)}
                className={['provider-tab', `provider-tab-${tab.id}`, aiProvider === tab.id ? 'active' : ''].join(' ')}
                disabled={isSending}
                onClick={() => onAiProviderChange(tab.id)}
              >
                <span className="provider-dot" aria-hidden="true" />
                {tab.label}
              </button>
            ))}
          </div>
          {sessionTokens > 0 && (
            <span
              className="token-total"
              title={`Session tokens used: ${formatCount(sessionTokens)}${formatCost(sessionCostUsd)}`}
            >
              <span className="token-total-label">Session tokens</span>
              <strong>{formatCompact(sessionTokens)}</strong>
              {sessionCostUsd != null && sessionCostUsd > 0 && (
                <span className="token-total-cost">${sessionCostUsd.toFixed(6)}</span>
              )}
            </span>
          )}
        </div>
        <div className="composer">
          <textarea value={prompt} onChange={(event) => onPromptChange(event.target.value)} onKeyDown={onKeyDown} placeholder="Ask about balances, statements, trends, or comparisons…" aria-label="Ask a reporting question" rows={1} />
          <button className="send-button" type="submit" aria-label="Send message" disabled={isSending}>{isSending ? '…' : '↑'}</button>
        </div>
        <p>Enter to send <span>•</span> Shift + Enter for a new line <span>•</span> Auto switches provider automatically if credits finish <span>•</span> Ask in English, Nepali or Hinglish — kuch bhi puche</p>
      </form>
    </div>
  )
}

function ReportsView({ asOfDate, onAskQuestion, source }: { asOfDate: string; onAskQuestion: (question: string) => void; source: ReportSource }) {
  const dateTo = asOfDate || undefined
  // Only the selected domain is fetched and displayed.
  const sales = useQuery({ queryKey: ['sales-summary', dateTo], queryFn: () => getSalesSummary(dateTo), enabled: source === 'sales' })
  const account = useQuery({ queryKey: ['account-summary', dateTo], queryFn: () => getAccountSummary(dateTo), enabled: source === 'finance' })

  const sourceLabel = REPORT_SOURCES.find((entry) => entry.id === source)?.label ?? source
  const apiAvailable = source === 'sales' || source === 'finance'
  const active = source === 'sales' ? sales : account
  const activeRows = source === 'sales' ? sales.data?.source_row_count : account.data?.source_row_count
  const status = !apiAvailable
    ? 'No API configured yet'
    : active.isLoading ? 'Loading…' : active.isError ? 'Unavailable — check Settings' : `Connected · ${formatCount(activeRows)} rows`

  const recentMonths = sales.data ? [...sales.data.monthly].slice(-12).reverse() : []
  const maxGroupValue = sales.data ? Math.max(...sales.data.top_groups.map((group) => group.value), 1) : 1

  return (
    <div className="reports-layout">
      <div className="report-heading">
        <div><p className="eyebrow">REPORTING WORKSPACE</p><h1>Company reports</h1><p>Live figures from the company accounting API, calculated by the MCP reporting service.</p></div>
        <button className="outline-button" type="button" onClick={() => onAskQuestion(source === 'sales' ? 'Show the monthly sales register' : 'What is the account transaction summary?')}><span>⌁</span> Ask a question</button>
      </div>

      <div className="report-filters" aria-label="Report filters">
        <div><span>Period</span><strong>{asOfDate ? `Up to ${asOfDate}` : 'All available data'}</strong></div>
        <div><span>Data source</span><strong>{sourceLabel}{apiAvailable ? (source === 'sales' ? ' · sales register API' : ' · account transaction API') : ' · no API connected'}</strong></div>
        <div><span>Status</span><strong>{status}</strong></div>
      </div>

      {source === 'sales' ? (
        <section className="metric-grid" aria-label="Sales metrics">
          <Metric label="Sales" value={formatMoney(sales.data?.total_value)} sub={sales.isError ? 'Unavailable' : sales.data ? `${formatCount(sales.data.row_count)} entries` : 'Loading…'} />
          <Metric label="Quantity" value={formatCount(sales.data?.total_qty)} sub="Units sold" />
          <Metric label="Entries" value={formatCount(sales.data?.row_count)} sub="Sales-register rows" />
          <Metric label="Months covered" value={formatCount(sales.data?.monthly.length)} sub="Monthly buckets" />
        </section>
      ) : source === 'finance' ? (
        <section className="metric-grid" aria-label="Account metrics">
          <Metric label="Receivables" value={formatMoney(account.data?.total_receivables)} sub={account.isError ? 'Unavailable' : 'Sundry debtors, net debit'} />
          <Metric label="Payables" value={formatMoney(account.data?.total_payables)} sub={account.isError ? 'Unavailable' : 'Sundry creditors, net credit'} />
          <Metric label="Transactions" value={formatCount(account.data?.row_count)} sub={account.isError ? 'Unavailable' : 'Account entries'} />
          <Metric label="Net debit − credit" value={account.data ? formatMoney(account.data.total_debit - account.data.total_credit) : '—'} sub="All account entries" />
        </section>
      ) : (
        <section className="report-card">
          <div className="report-card-header">
            <div><h2>{sourceLabel} module</h2><p>No accounting API is connected for this module yet. Connect one in Settings to see its reports here.</p></div>
          </div>
        </section>
      )}

      {source === 'sales' && sales.data && sales.data.monthly.length > 0 && (
        <section className="report-card">
          <div className="report-card-header">
            <div><h2>Sales trend</h2><p>Monthly sales value from the datewise sales register.</p></div>
          </div>
          <div className="chart-card-body">
            <SalesTrendChart monthly={sales.data.monthly} />
          </div>
        </section>
      )}

      {source === 'sales' && (
        <section className="report-card">
          <div className="report-card-header">
            <div><h2>Monthly sales</h2><p>Recent months from the datewise sales register.</p></div>
          </div>
          <div className="table-scroll">
            <table>
              <thead><tr><th>Month</th><th className="num">Sales</th><th className="num">Qty</th><th className="num">Entries</th></tr></thead>
              <tbody>
                {recentMonths.map((month) => (
                  <tr key={month.month}><td>{month.month}</td><td className="num">{formatMoney(month.value)}</td><td className="num">{formatCount(Math.round(month.qty))}</td><td className="num">{formatCount(month.rows)}</td></tr>
                ))}
                {recentMonths.length === 0 && (
                  <tr><td className="muted-cell" colSpan={4}>{sales.isLoading ? 'Loading sales data…' : 'No sales data available.'}</td></tr>
                )}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {source === 'sales' && sales.data && sales.data.top_groups.length > 0 && (
        <section className="report-card">
          <div className="report-card-header">
            <div><h2>Top product groups</h2><p>By sales value, from the sales register.</p></div>
          </div>
          <div className="group-bars">
            {sales.data.top_groups.map((group) => (
              <div className="group-bar-row" key={group.code}>
                <span className="group-bar-label">{group.description || group.code}</span>
                <span className="group-bar-track">
                  <span className="group-bar-fill" style={{ width: `${Math.max((group.value / maxGroupValue) * 100, 2)}%` }} />
                </span>
                <span className="group-bar-value">{formatMoney(group.value)}</span>
              </div>
            ))}
          </div>
        </section>
      )}

      {source === 'finance' && account.data && account.data.top_creditors.length > 0 && (
        <section className="report-card">
          <div className="report-card-header">
            <div><h2>Top outstanding creditors</h2><p>Largest net credit balances among sundry creditors.</p></div>
          </div>
          <div className="table-scroll">
            <table>
              <thead><tr><th>Ledger</th><th className="num">Debit</th><th className="num">Credit</th><th className="num">Balance</th></tr></thead>
              <tbody>
                {account.data.top_creditors.map((creditor) => (
                  <tr key={creditor.code}><td>{creditor.ledger}</td><td className="num">{formatMoney(creditor.debit)}</td><td className="num">{formatMoney(creditor.credit)}</td><td className="num">{formatMoney(creditor.balance)}</td></tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {source === 'finance' && account.data && account.data.top_debtors.length > 0 && (
        <section className="report-card">
          <div className="report-card-header">
            <div><h2>Top outstanding debtors</h2><p>Largest net debit balances among sundry debtors.</p></div>
          </div>
          <div className="table-scroll">
            <table>
              <thead><tr><th>Ledger</th><th className="num">Debit</th><th className="num">Credit</th><th className="num">Balance</th></tr></thead>
              <tbody>
                {account.data.top_debtors.map((debtor) => (
                  <tr key={debtor.code}><td>{debtor.ledger}</td><td className="num">{formatMoney(debtor.debit)}</td><td className="num">{formatMoney(debtor.credit)}</td><td className="num">{formatMoney(debtor.balance)}</td></tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}
    </div>
  )
}

function SettingsView({ onSaved, stepLabel, onSourceChange }: { onSaved: () => void; stepLabel?: string; onSourceChange?: (source: ReportSource) => void }) {
  const [domain, setDomain] = useState('globaltechsolution.com.np')
  const [database, setDatabase] = useState('')
  const [showDatabase, setShowDatabase] = useState(false)
  const [source, setSource] = useState<ReportSource>(loadReportSource)
  const api = REPORT_SOURCES.find((entry) => entry.id === source)?.api ?? null
  const [testResult, setTestResult] = useState<TestConnectionResult | null>(null)

  const current = useQuery({ queryKey: ['accounting-settings'], queryFn: getAccountingSettings })

  useEffect(() => {
    if (current.data) {
      if (current.data.domain) setDomain(current.data.domain)
      if (current.data.database) setDatabase(current.data.database)
    }
  }, [current.data])

  const testMutation = useMutation({
    mutationFn: () => {
      if (!api) throw new Error(`No API is available for the ${source} module yet.`)
      return testAccountingConnection({ domain, database, api })
    },
    onSuccess: (result) => setTestResult(result),
  })
  const saveMutation = useMutation({
    mutationFn: () => saveAccountingSettings({ domain, database }),
    onSuccess: onSaved,
  })

  const result = testMutation.data ?? testResult
  const providers = current.data?.providers

  return (
    <div className="reports-layout">
      <div className="report-heading">
        <div><p className="eyebrow">{stepLabel ?? 'CONNECTION'}</p><h1>API Settings</h1><p>Connect the company accounting API. API keys stay on the server — they are never sent to or stored in the browser.</p></div>
      </div>

      <section className="report-card settings-card">
        <form
          onSubmit={(event) => {
            event.preventDefault()
            saveMutation.mutate()
          }}
        >
          <div className="field-group">
            <label htmlFor="settings-domain">Domain Name</label>
            <input id="settings-domain" type="text" value={domain} onChange={(event) => setDomain(event.target.value)} placeholder="globaltechsolution.com.np" required />
            <p className="field-hint">Root domain or full subdomain (e.g. powerbiapi.globaltechsolution.com.np). The backend builds the fixed powerbiapi endpoints from it.</p>
          </div>

          <div className="field-group">
            <label htmlFor="settings-api">Module / Report source</label>
            <select
              id="settings-api"
              value={source}
              onChange={(event) => {
                const next = event.target.value as ReportSource
                setSource(next)
                localStorage.setItem(REPORT_SOURCE_KEY, next)
                onSourceChange?.(next)
              }}
            >
              {REPORT_SOURCES.map((entry) => (
                <option key={entry.id} value={entry.id}>
                  {entry.label}
                  {entry.api === 'sales-register'
                    ? ' — /api/MasterList/DatewiseMonthlySalesRegister'
                    : entry.api === 'account-transaction'
                      ? ' — /api/MasterList/AccountTransaction'
                      : ' — no API connected yet'}
                </option>
              ))}
            </select>
            <p className="field-hint">Reports, chat and Test Connection use only this module. Finance = Account Transaction API, Sales = Sales Register API.</p>
          </div>

          <button type="button" className="text-button advanced-toggle" onClick={() => setShowDatabase((value) => !value)}>
            Advanced: Database {showDatabase ? '▲' : '▼'}
          </button>

          {showDatabase && (
            <div className="field-group">
              <label htmlFor="settings-database">Database Name</label>
              <input id="settings-database" type="text" value={database} onChange={(event) => setDatabase(event.target.value)} placeholder="Company database identifier" required />
              <p className="field-hint">Saved values apply to the MCP middleware process. To persist across restarts, set the same APP_ACCOUNTING_*_URL env vars on the server.</p>
            </div>
          )}

          {(testMutation.isError || saveMutation.isError) && (
            <p className="settings-error" role="alert">{(testMutation.error ?? saveMutation.error)?.message}</p>
          )}

          {result && result.success && (
            <div className="test-result" role="status">
              <p><strong>Connected.</strong> {formatCount(result.record_count)} records · {result.columns.length} columns</p>
              <p className="muted-cell">Date range: {result.date_min ?? '—'} to {result.date_max ?? '—'}</p>
              <div className="column-tags">{result.columns.map((column) => <span key={column} className="tag">{column}</span>)}</div>
            </div>
          )}
          {result && !result.success && (
            <p className="settings-error" role="alert">{result.error ?? 'Connection test failed.'}</p>
          )}

          <div className="settings-actions">
            <button type="button" className="outline-button" onClick={() => testMutation.mutate()} disabled={testMutation.isPending || !domain || !database || !api}>
              {testMutation.isPending ? 'Testing…' : api ? 'Test Connection' : 'No API for this module'}
            </button>
            <button type="submit" className="primary-button" disabled={saveMutation.isPending || !domain || !database}>
              {saveMutation.isPending ? 'Saving…' : 'Save & Continue to Reports'}
            </button>
          </div>
        </form>
      </section>

      <section className="report-card">
        <div className="report-card-header">
          <div><h2>AI providers (server-side)</h2><p>Keys are configured in the server .env only; the browser never sees them.</p></div>
        </div>
        <div className="table-scroll">
          <table>
            <thead><tr><th>Provider</th><th>Model</th><th>Status</th></tr></thead>
            <tbody>
              <tr><td>OpenRouter</td><td className="muted-cell">{providers?.openrouter_model ?? '—'}</td><td>{providers ? (providers.openrouter_key_set ? <span className="tag">Key set</span> : 'Not set') : '…'}</td></tr>
              <tr><td>OpenAI-compatible (Ollama)</td><td className="muted-cell">{providers?.openai_model ?? '—'}</td><td>{providers ? (providers.openai_key_set ? <span className="tag">Key set</span> : 'Not set') : '…'}</td></tr>
            </tbody>
          </table>
        </div>
      </section>

      <CacheSettingsCard />
    </div>
  )
}

function CacheSettingsCard() {
  const queryClient = useQueryClient()
  const [ttl, setTtl] = useState('')
  const stats = useQuery({ queryKey: ['cache-stats'], queryFn: getCacheStats })
  const clearMutation = useMutation({
    mutationFn: clearReportCache,
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ['cache-stats'] }),
  })
  const ttlMutation = useMutation({
    mutationFn: () => setCacheTtl(Number(ttl)),
    onSuccess: () => {
      setTtl('')
      void queryClient.invalidateQueries({ queryKey: ['cache-stats'] })
    },
  })
  const hitRate = stats.data?.hit_rate

  return (
    <section className="report-card">
      <div className="report-card-header">
        <div><h2>Report cache (Redis)</h2><p>TTL-bounded, domain-isolated caching of accounting results. Cleared automatically when the company connection changes.</p></div>
      </div>
      <div className="cache-body">
        <div className="metric-grid cache-metrics">
          <Metric label="Hits" value={formatCount(stats.data?.hits)} sub="Served from cache" />
          <Metric label="Misses" value={formatCount(stats.data?.misses)} sub="Loaded from MCP" />
          <Metric label="Hit rate" value={hitRate === null || hitRate === undefined ? '—' : `${Math.round(hitRate * 100)}%`} sub="All requests" />
          <Metric label="Entries" value={formatCount(stats.data?.entries)} sub="Unexpired keys" />
        </div>
        {stats.isError && <p className="settings-error" role="alert">Cache stats unavailable: {stats.error.message}</p>}
        <div className="cache-controls">
          <div className="field-group">
            <label htmlFor="cache-ttl">TTL in seconds (current: {stats.data?.ttl_seconds ?? '…'})</label>
            <input id="cache-ttl" type="number" min={1} max={86400} value={ttl} onChange={(event) => setTtl(event.target.value)} placeholder={String(stats.data?.ttl_seconds ?? 300)} />
          </div>
          <div className="settings-actions">
            <button type="button" className="outline-button" disabled={!ttl || ttlMutation.isPending} onClick={() => ttlMutation.mutate()}>
              {ttlMutation.isPending ? 'Saving…' : 'Save TTL'}
            </button>
            <button type="button" className="outline-button" disabled={clearMutation.isPending} onClick={() => clearMutation.mutate()}>
              {clearMutation.isPending ? 'Clearing…' : 'Clear cache'}
            </button>
          </div>
        </div>
        {(clearMutation.isError || ttlMutation.isError) && (
          <p className="settings-error" role="alert">{(clearMutation.error ?? ttlMutation.error)?.message}</p>
        )}
      </div>
    </section>
  )
}

function LoginView({ onBack, onSuccess }: { onBack: () => void; onSuccess: () => void }) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [warning, setWarning] = useState<string | null>(null)

  const loginMutation = useMutation({
    mutationFn: () => login(username, password),
    onSuccess: (result) => {
      if (result.warning) {
        setWarning(result.warning)
        window.setTimeout(onSuccess, 1800)
      } else {
        onSuccess()
      }
    },
  })

  return (
    <section className="auth-screen">
      <div className="auth-card">
        <div className="auth-card-head">
          <div><p className="eyebrow">LOGIN</p><h1>Login</h1><p>Credentials are verified on the server. Your password is never stored in the browser.</p></div>
          <span className="tag">Step 2 of 3</span>
        </div>
        <div className="auth-card-body">
        <form
          onSubmit={(event) => {
            event.preventDefault()
            loginMutation.mutate()
          }}
        >
          <div className="field-group">
            <label htmlFor="login-username">UserName</label>
            <input id="login-username" type="text" autoComplete="username" value={username} onChange={(event) => setUsername(event.target.value)} required />
          </div>
          <div className="field-group">
            <label htmlFor="login-password">Password</label>
            <input id="login-password" type="password" autoComplete="current-password" value={password} onChange={(event) => setPassword(event.target.value)} required />
          </div>
          {warning && <p className="field-hint" role="status">{warning}</p>}
          {loginMutation.isError && <p className="settings-error" role="alert">{loginMutation.error.message}</p>}
          <div className="settings-actions">
            <button type="button" className="outline-button" onClick={onBack}>Back</button>
            <button type="submit" className="primary-button" disabled={loginMutation.isPending || !username || !password}>
              {loginMutation.isPending ? 'Logging in…' : 'Login'}
            </button>
          </div>
        </form>
        </div>
      </div>
    </section>
  )
}

function CompanySelectView({ onSelect }: { onSelect: () => void }) {
  const settings = useQuery({ queryKey: ['accounting-settings'], queryFn: getAccountingSettings })
  const companyName = settings.data?.domain
    ? settings.data.domain.replace(/^powerbiapi\./, '').split('.')[0]
    : 'Configured company'

  return (
    <section className="auth-screen">
      <div className="auth-card">
        <div className="auth-card-head">
          <div><p className="eyebrow">Step 3 of 3</p><h1>Select Company</h1><p>Choose the configured company database to open its chat panel.</p></div>
        </div>
        <div className="auth-card-body">
        <div className="table-scroll">
          <table>
            <thead><tr><th>Database</th><th>Company</th><th>Status</th><th /></tr></thead>
            <tbody>
              <tr>
                <td>{settings.data?.database ?? '—'}</td>
                <td>{companyName}</td>
                <td className="muted-cell">{settings.isLoading ? 'Loading…' : settings.isError ? 'Unavailable' : 'Connected'}</td>
                <td>
                  <button type="button" className="row-action" onClick={onSelect}>
                    Open Chat →
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        </div>
      </div>
    </section>
  )
}

function Metric({ label, value, sub }: { label: string; value: string; sub: string }) {
  return <article className="metric-card"><p>{label}</p><strong>{value}</strong><span>{sub}</span></article>
}

export default App
