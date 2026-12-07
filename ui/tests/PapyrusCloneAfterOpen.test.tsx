/**
 * A clone that finishes after the person opened another paper must not switch the
 * page to the cloned paper. The clone runs for seconds (up to two minutes), the paper
 * list stays usable meanwhile, and the success handler used to open the clone
 * whatever paper was open by then, dropping its editor state.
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

describe('Papyrus clone that finishes after another paper was opened', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    api.health.mockResolvedValue({ status: 'ok', compiler: '/usr/bin/pdflatex', git: true })
    api.listProjects.mockResolvedValue({
      projects: [{ name: 'notes', modified: 0, has_pdf: false }],
    })
    api.getProject.mockImplementation(async (name: string) => ({
      name, main_file: MAIN, files: [MAIN], has_pdf: false,
    }))
    api.listFiles.mockResolvedValue({ files: [MAIN] })
    api.readFile.mockImplementation(async (name: string) => ({
      path: MAIN, content: `source of ${name}`,
    }))
    api.saveFile.mockResolvedValue({ ok: true, path: MAIN })
    api.gitStatus.mockResolvedValue({ is_git: false })
  })

  async function startCloneThenOpenNotes() {
    const user = userEvent.setup()
    renderWithProviders(<PapyrusPage />, { queryDefaults: { staleTime: 30_000 } })
    await user.type(await screen.findByLabelText('Repository URL'), 'https://git.example/paper.git')
    let settle!: (v: unknown) => void
    api.cloneProject.mockReturnValue(new Promise(resolve => { settle = resolve }) as never)
    await user.click(screen.getByRole('button', { name: 'Clone' }))
    await waitFor(() => expect(api.cloneProject).toHaveBeenCalledTimes(1))
    await user.click(await screen.findByText('notes'))
    await screen.findByTestId('papyrus-workspace')
    return { user, settle }
  }

  it('keeps the paper that is open and its typed text', async () => {
    const { user, settle } = await startCloneThenOpenNotes()
    const editor = await screen.findByLabelText('editor')
    await user.type(editor, ' typed after the clone started')
    expect(editor).toHaveValue('source of notes typed after the clone started')
    await act(async () => { settle({ name: 'paper-copy', main_file: MAIN }) })
    expect(screen.getByLabelText('editor')).toHaveValue('source of notes typed after the clone started')
    expect(api.getProject).not.toHaveBeenCalledWith('paper-copy')
  })

  it('does not drop edits that were not saved yet', async () => {
    const { user, settle } = await startCloneThenOpenNotes()
    await user.type(await screen.findByLabelText('editor'), ' unsaved words')
    await act(async () => { settle({ name: 'paper-copy', main_file: MAIN }) })
    const saved = api.saveFile.mock.calls.map(c => String(c[2] ?? c[1]))
    const stillThere = (screen.queryByLabelText('editor') as HTMLTextAreaElement | null)?.value ?? ''
    expect(saved.some(t => t.includes('unsaved words')) || stillThere.includes('unsaved words')).toBe(true)
  })

  it('keeps the open paper when a new paper is created meanwhile', async () => {
    const user = userEvent.setup()
    renderWithProviders(<PapyrusPage />, { queryDefaults: { staleTime: 30_000 } })
    let settle!: (v: unknown) => void
    api.createProject.mockReturnValue(new Promise(resolve => { settle = resolve }) as never)
    await user.type(await screen.findByLabelText('New paper name'), 'fresh{Enter}')
    await waitFor(() => expect(api.createProject).toHaveBeenCalledWith('fresh'))
    await user.click(await screen.findByText('notes'))
    await user.type(await screen.findByLabelText('editor'), '!')
    await act(async () => { settle({ name: 'fresh', main_file: MAIN }) })
    expect(screen.getByLabelText('editor')).toHaveValue('source of notes!')
    expect(api.getProject).not.toHaveBeenCalledWith('fresh')
  })

  it('opens a created paper when the person stayed on the list (Enter)', async () => {
    const user = userEvent.setup()
    renderWithProviders(<PapyrusPage />, { queryDefaults: { staleTime: 30_000 } })
    api.createProject.mockResolvedValue({ name: 'fresh', main_file: MAIN })
    await user.type(await screen.findByLabelText('New paper name'), 'fresh{Enter}')
    await screen.findByTestId('papyrus-workspace')
    expect(api.getProject).toHaveBeenCalledWith('fresh')
  })

  it('still opens the clone when the person stayed on the list', async () => {
    const user = userEvent.setup()
    renderWithProviders(<PapyrusPage />, { queryDefaults: { staleTime: 30_000 } })
    api.cloneProject.mockResolvedValue({ name: 'paper-copy', main_file: MAIN })
    await user.type(await screen.findByLabelText('Repository URL'), 'https://git.example/paper.git')
    await user.click(screen.getByRole('button', { name: 'Clone' }))
    await screen.findByTestId('papyrus-workspace')
    expect(api.getProject).toHaveBeenCalledWith('paper-copy')
  })
})
