/**
 * The agent panel beside the PDF: the paper's own app-owned chat, opened by the
 * backend's `/agent-chat` and shown with the host's `ChatEmbed`, as the built-in
 * showed its session. Closed by default, remembered across reloads, seeded once,
 * and the paper is re-read and recompiled when an agent turn ends.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, cleanup, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import PapyrusPage from '../src/PapyrusPage'
import { renderWithProviders } from './helpers'
import { papyrusApi } from '../src/api'
import { LAST_PROJECT_KEY, CHAT_OPEN_KEY } from '../src/lib'
import { stubOpenChat } from './stubs/app-sdk'

interface EmbedProps {
  slotKey: string
  onRead?: (read: { at: number; running: boolean }) => void
  onStatus?: (status: { state: 'shown'; mids: string[] }) => void
}

const hoisted = vi.hoisted(() => ({
  embeds: [] as EmbedProps[],
  hasEmbed: true,
}))

vi.mock('../src/hostSdk', async (importOriginal) => {
  const real = await importOriginal<typeof import('../src/hostSdk')>()
  const Embed = (props: EmbedProps) => {
    hoisted.embeds.push(props)
    return <div data-testid="chat-embed">{props.slotKey}</div>
  }
  return {
    ...real,
    get ChatEmbed() { return hoisted.hasEmbed ? Embed : undefined },
  }
})

vi.mock('../src/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../src/api')>()),
  papyrusApi: {
    health: vi.fn(),
    listProjects: vi.fn(),
    getProject: vi.fn(),
    listFiles: vi.fn(),
    readFile: vi.fn(),
    saveFile: vi.fn(),
    compile: vi.fn(),
    gitStatus: vi.fn(),
    agentChat: vi.fn(),
    agentContext: vi.fn(),
  },
}))

vi.mock('../src/PapyrusEditor', async () => {
  const { forwardRef, useImperativeHandle } = await import('react')
  return {
    default: forwardRef<{ jumpToLine: () => void; focus: () => void }, { value: string }>(
      ({ value }, ref) => {
        useImperativeHandle(ref, () => ({ jumpToLine: () => {}, focus: () => {} }))
        return <textarea aria-label="editor" value={value} readOnly />
      },
    ),
  }
})

vi.mock('../src/PdfPreview', () => ({ default: () => <div data-testid="pdf" /> }))

const api = vi.mocked(papyrusApi)
const PROJECT = 'thesis'
const MAIN = 'main.tex'
const agentButton = () => screen.getByRole('button', { name: /Co-author/ })

function openWorkspace() {
  localStorage.setItem(LAST_PROJECT_KEY, PROJECT)
  renderWithProviders(<PapyrusPage />, { queryDefaults: { staleTime: 30_000 } })
  return userEvent.setup()
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  hoisted.embeds.length = 0
  hoisted.hasEmbed = true
  api.health.mockResolvedValue({ status: 'ok', compiler: '/usr/bin/pdflatex', git: true })
  api.listProjects.mockResolvedValue({ projects: [{ name: PROJECT, modified: 0, has_pdf: false }] })
  api.getProject.mockResolvedValue({ name: PROJECT, main_file: MAIN, files: [MAIN], has_pdf: false })
  api.listFiles.mockResolvedValue({ files: [MAIN] })
  api.readFile.mockImplementation((_n: string, path: string) => Promise.resolve({ path, content: 'x' }))
  api.gitStatus.mockResolvedValue({ is_git: false })
  api.compile.mockResolvedValue({ ok: true, log: '', errors: [], duration_ms: 10 })
  api.agentChat.mockResolvedValue({ key: 'papyrus-thesis', created: true, empty: true })
  api.agentContext.mockResolvedValue(undefined)
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('Papyrus agent panel', () => {
  it('opens closed, then shows the paper\'s own chat beside the PDF and seeds a new one', async () => {
    const user = openWorkspace()
    await screen.findByLabelText('editor')
    expect(screen.queryByRole('region', { name: 'Papyrus agent' })).not.toBeInTheDocument()

    await user.click(agentButton())

    expect(await screen.findByTestId('chat-embed')).toHaveTextContent('papyrus-thesis')
    expect(screen.getByRole('region', { name: 'Papyrus agent' })).toContainElement(screen.getByTestId('chat-embed'))
    expect(api.agentChat).toHaveBeenCalledWith(PROJECT)
    expect(api.agentContext).toHaveBeenCalledTimes(1)
    expect(api.agentContext.mock.calls[0][0]).toBe('papyrus-thesis')
    expect(api.agentContext.mock.calls[0][1]).toContain(`Papyrus paper "${PROJECT}"`)
    expect(agentButton()).toHaveAttribute('aria-pressed', 'true')
    expect(localStorage.getItem(CHAT_OPEN_KEY)).toBe('1')
    expect(stubOpenChat).not.toHaveBeenCalled()
  })

  it('comes back open on the same chat after a reload, without seeding it again', async () => {
    localStorage.setItem(CHAT_OPEN_KEY, '1')
    api.agentChat.mockResolvedValue({ key: 'papyrus-thesis', created: false, empty: false })
    openWorkspace()
    expect(await screen.findByTestId('chat-embed')).toHaveTextContent('papyrus-thesis')
    expect(api.agentContext).not.toHaveBeenCalled()
  })

  it('seeds a reopened chat that has no message yet', async () => {
    // The context waits in the gateway's memory, so a restart or its expiry
    // before the first message drops it: the next open hands it again.
    localStorage.setItem(CHAT_OPEN_KEY, '1')
    api.agentChat.mockResolvedValue({ key: 'papyrus-thesis', created: false, empty: true })
    openWorkspace()
    expect(await screen.findByTestId('chat-embed')).toHaveTextContent('papyrus-thesis')
    expect(api.agentContext).toHaveBeenCalledTimes(1)
    expect(api.agentContext.mock.calls[0][0]).toBe('papyrus-thesis')
    expect(api.agentContext.mock.calls[0][1]).toContain(`Papyrus paper "${PROJECT}"`)
  })

  it('hands a chat on the chosen agent the paper, without the built-in skills', async () => {
    localStorage.setItem(CHAT_OPEN_KEY, '1')
    api.agentChat.mockResolvedValue({ key: 'papyrus-thesis', created: true, empty: true, agent: 'my-writer' })
    openWorkspace()
    await screen.findByTestId('chat-embed')
    expect(api.agentContext.mock.calls[0][1]).toContain(`Papyrus paper "${PROJECT}"`)
    expect(api.agentContext.mock.calls[0][1]).not.toContain('`papyrus-writing`')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('says when the chosen agent could not be used, and still opens the chat', async () => {
    localStorage.setItem(CHAT_OPEN_KEY, '1')
    api.agentChat.mockResolvedValue({
      key: 'papyrus-thesis', created: true, empty: true, agent_fallback: 'my-writer',
    })
    const user = openWorkspace()
    expect(await screen.findByTestId('chat-embed')).toHaveTextContent('papyrus-thesis')
    expect(screen.getByRole('alert')).toHaveTextContent(
      'The agent “my-writer” could not be used for this chat.',
    )
    expect(api.agentContext.mock.calls[0][1]).toContain('`papyrus-writing`')
    await user.click(screen.getByRole('button', { name: 'Dismiss' }))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('closes from the panel and stays closed', async () => {
    localStorage.setItem(CHAT_OPEN_KEY, '1')
    const user = openWorkspace()
    await screen.findByTestId('chat-embed')
    await user.click(screen.getByRole('button', { name: /Close the panel/ }))
    await waitFor(() => expect(screen.queryByTestId('chat-embed')).not.toBeInTheDocument())
    expect(localStorage.getItem(CHAT_OPEN_KEY)).toBe('0')
    cleanup()
    openWorkspace()
    await screen.findByLabelText('editor')
    expect(screen.queryByTestId('chat-embed')).not.toBeInTheDocument()
  })

  it('re-reads the paper and recompiles when an agent turn ends', async () => {
    localStorage.setItem(CHAT_OPEN_KEY, '1')
    openWorkspace()
    await screen.findByTestId('chat-embed')
    const onRead = hoisted.embeds.at(-1)?.onRead
    expect(onRead).toBeDefined()
    api.compile.mockClear()
    act(() => onRead?.({ at: 1, running: true }))
    expect(api.compile).not.toHaveBeenCalled()
    act(() => onRead?.({ at: 2, running: false }))
    await waitFor(() => expect(api.compile).toHaveBeenCalledWith(PROJECT))
  })

  it('recompiles after a turn too short for a read to see it running', async () => {
    localStorage.setItem(CHAT_OPEN_KEY, '1')
    openWorkspace()
    await screen.findByTestId('chat-embed')
    const embed = hoisted.embeds.at(-1)
    api.compile.mockClear()
    act(() => { embed?.onStatus?.({ state: 'shown', mids: ['m1'] }); embed?.onRead?.({ at: 1, running: false }) })
    expect(api.compile).not.toHaveBeenCalled()
    act(() => { embed?.onStatus?.({ state: 'shown', mids: ['m1', 'm2', 'm3'] }); embed?.onRead?.({ at: 2, running: false }) })
    await waitFor(() => expect(api.compile).toHaveBeenCalledWith(PROJECT))
  })

  it('retries a failed open with a delay instead of in a loop', async () => {
    localStorage.setItem(CHAT_OPEN_KEY, '1')
    api.agentChat.mockRejectedValue(new Error('not found'))
    openWorkspace()
    await waitFor(() => expect(api.agentChat).toHaveBeenCalledTimes(1))
    await new Promise(resolve => setTimeout(resolve, 300))
    expect(api.agentChat).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(api.agentChat).toHaveBeenCalledTimes(2), { timeout: 2000 })
    expect(screen.queryByTestId('chat-embed')).not.toBeInTheDocument()
  })

  it('opens the agent in Sessions on a host without ChatEmbed', async () => {
    hoisted.hasEmbed = false
    const user = openWorkspace()
    await screen.findByLabelText('editor')
    await user.click(agentButton())
    await waitFor(() => expect(stubOpenChat).toHaveBeenCalledTimes(1))
    expect(api.agentChat).not.toHaveBeenCalled()
  })
})
