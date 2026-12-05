/**
 * A compile answers for the paper it was started on, not for whichever paper is
 * open when the reply lands. The page's other paper-scoped requests (create file,
 * delete file, commit and push) compare `projectRef.current` with the paper they
 * were asked for before they touch the screen or report a failure; compile did not.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { screen, waitFor, act } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import PapyrusPage from '../src/PapyrusPage'
import { renderWithProviders } from './helpers'
import { papyrusApi } from '../src/api'

vi.mock('../src/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../src/api')>()),
  papyrusApi: {
    health: vi.fn(),
    listProjects: vi.fn(),
    getProject: vi.fn(),
    listFiles: vi.fn(),
    readFile: vi.fn(),
    saveFile: vi.fn(),
    createFile: vi.fn(),
    deleteFile: vi.fn(),
    setMainFile: vi.fn(),
    compile: vi.fn(),
    gitStatus: vi.fn(),
    gitCommit: vi.fn(),
    gitPush: vi.fn(),
    gitPull: vi.fn(),
    deleteProject: vi.fn(),
    createProject: vi.fn(),
    cloneProject: vi.fn(),
  },
}))

vi.mock('../src/PapyrusEditor', async () => {
  const { forwardRef, useImperativeHandle } = await import('react')
  return {
    default: forwardRef<
      { jumpToLine: (line: number) => void; focus: () => void },
      { value: string; onChange: (v: string) => void }
    >(({ value, onChange }, ref) => {
      useImperativeHandle(ref, () => ({ jumpToLine: () => {}, focus: () => {} }))
      return <textarea aria-label="editor" value={value} onChange={e => onChange(e.target.value)} />
    }),
  }
})

vi.mock('../src/PdfPreview', () => ({
  default: ({ src }: { src: string | null }) => <div data-testid="pdf" data-src={src ?? ''} />,
}))

const api = vi.mocked(papyrusApi)
const MAIN = 'main.tex'

describe('Papyrus compile reply after leaving the paper', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    api.health.mockResolvedValue({ status: 'ok', compiler: '/usr/bin/pdflatex', git: true })
    api.listProjects.mockResolvedValue({
      projects: [
        { name: 'thesis', modified: 0, has_pdf: false },
        { name: 'notes', modified: 0, has_pdf: false },
      ],
    })
    api.getProject.mockImplementation(async (name: string) => ({
      name, main_file: MAIN, files: [MAIN], has_pdf: false,
    }))
    api.listFiles.mockResolvedValue({ files: [MAIN] })
    api.readFile.mockResolvedValue({ path: MAIN, content: '\\documentclass{article}' })
    api.saveFile.mockResolvedValue({ ok: true, path: MAIN })
    api.gitStatus.mockResolvedValue({ is_git: false })
  })

  async function compileThesisThenOpenNotes() {
    const user = userEvent.setup()
    renderWithProviders(<PapyrusPage />, { queryDefaults: { staleTime: 30_000 } })
    await user.click(await screen.findByText('thesis'))
    await screen.findByTestId('papyrus-workspace')
    let settle!: (v: unknown) => void
    api.compile.mockReturnValue(new Promise(resolve => { settle = resolve }) as never)
    await user.click(screen.getByRole('button', { name: 'Compile' }))
    await waitFor(() => expect(api.compile).toHaveBeenCalledWith('thesis'))
    await user.click(screen.getByRole('button', { name: /papers/i }))
    await user.click(await screen.findByText('notes'))
    await screen.findByTestId('papyrus-workspace')
    return { settle }
  }

  it('does not show the other paper\'s compiler errors', async () => {
    const { settle } = await compileThesisThenOpenNotes()
    await act(async () => {
      settle({
        ok: false,
        log: '! Undefined control sequence.',
        errors: [{ level: 'error', message: 'Undefined control sequence in thesis', line: 9, file: null }],
        duration_ms: 50,
      })
    })
    expect(screen.queryByText('Undefined control sequence in thesis')).not.toBeInTheDocument()
  })

  it('names the paper when a compile that fails to run answers after leaving it', async () => {
    const user = userEvent.setup()
    renderWithProviders(<PapyrusPage />, { queryDefaults: { staleTime: 30_000 } })
    await user.click(await screen.findByText('thesis'))
    await screen.findByTestId('papyrus-workspace')
    let fail!: (e: Error) => void
    api.compile.mockReturnValue(new Promise((_, reject) => { fail = reject }) as never)
    await user.click(screen.getByRole('button', { name: 'Compile' }))
    await waitFor(() => expect(api.compile).toHaveBeenCalledWith('thesis'))
    await user.click(screen.getByRole('button', { name: /papers/i }))
    await user.click(await screen.findByText('notes'))
    await screen.findByTestId('papyrus-workspace')
    await act(async () => { fail(new Error('gateway restarted')) })
    expect(await screen.findByText('thesis: gateway restarted')).toBeInTheDocument()
  })

  it('still shows the errors when the paper is still open', async () => {
    const user = userEvent.setup()
    renderWithProviders(<PapyrusPage />, { queryDefaults: { staleTime: 30_000 } })
    await user.click(await screen.findByText('thesis'))
    await screen.findByTestId('papyrus-workspace')
    api.compile.mockResolvedValue({
      ok: false,
      log: '',
      errors: [{ level: 'error', message: 'Undefined control sequence in thesis', line: 9, file: null }],
      duration_ms: 50,
    })
    await user.click(screen.getByRole('button', { name: 'Compile' }))
    expect(await screen.findByText('Undefined control sequence in thesis')).toBeInTheDocument()
  })

  it('does not mark the other paper as having a PDF', async () => {
    const { settle } = await compileThesisThenOpenNotes()
    await act(async () => {
      settle({ ok: true, log: '', errors: [], duration_ms: 50 })
    })
    expect(screen.getByTestId('pdf').getAttribute('data-src')).toBe('')
  })
})
