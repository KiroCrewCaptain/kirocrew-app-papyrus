/**
 * A pull that lands but is reported as failed.
 *
 * When the pull succeeds and the autostash then conflicts, the backend answers 409
 * with the stash kept, after the upstream commits are already in the tree and the
 * conflicted text is already in the file. The page shows the error, and the editor
 * must show what the file now holds, not the text from before the pull: the next
 * keystroke and save would otherwise write the old text over the pulled file.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { screen, waitFor, fireEvent } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import PapyrusPage from '../src/PapyrusPage'
import { renderWithProviders } from './helpers'
import { papyrusApi, PapyrusApiError } from '../src/api'
import { LAST_PROJECT_KEY } from '../src/lib'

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
      { value: string; onChange: (v: string) => void; readOnly?: boolean }
    >(({ value, onChange, readOnly }, ref) => {
      useImperativeHandle(ref, () => ({ jumpToLine: () => {}, focus: () => {} }))
      return (
        <textarea
          aria-label="editor" value={value} readOnly={readOnly}
          onChange={e => onChange(e.target.value)}
        />
      )
    }),
  }
})

vi.mock('../src/PdfPreview', () => ({ default: () => <div data-testid="pdf" /> }))

const api = vi.mocked(papyrusApi)

const PROJECT = 'thesis'
const MAIN = 'main.tex'
const STASH_KEPT = 'pulled, but your local changes conflict with upstream: the stash was kept so nothing is lost'

let disk: Record<string, string>

function openWorkspace() {
  localStorage.setItem(LAST_PROJECT_KEY, PROJECT)
  // The dashboard's client never marks a query stale on its own.
  const rendered = renderWithProviders(<PapyrusPage />, { queryDefaults: { staleTime: Infinity } })
  return { ...rendered, user: userEvent.setup() }
}

const editor = () => screen.getByLabelText('editor')

async function showing(text: string) {
  await waitFor(() => expect(editor()).toHaveValue(text))
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  disk = { [MAIN]: 'main v1' }
  api.health.mockResolvedValue({ status: 'ok', compiler: '/usr/bin/pdflatex', git: true })
  api.listProjects.mockResolvedValue({ projects: [{ name: PROJECT, modified: 0, has_pdf: false }] })
  api.getProject.mockResolvedValue({
    name: PROJECT, main_file: MAIN, files: [MAIN], has_pdf: false,
  })
  api.listFiles.mockResolvedValue({ files: [MAIN] })
  api.readFile.mockImplementation((_name: string, path: string) =>
    Promise.resolve({ path, content: disk[path] }))
  api.saveFile.mockImplementation((_name: string, path: string, content: string) => {
    disk[path] = content
    return Promise.resolve({ ok: true, path })
  })
  api.gitStatus.mockResolvedValue({ is_git: false })
  api.compile.mockResolvedValue({ ok: true, log: '', errors: [], duration_ms: 10 })
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('Papyrus after a pull the backend reports as a conflict', () => {
  beforeEach(() => {
    api.gitStatus.mockResolvedValue({
      is_git: true, branch: 'main', has_remote: true, ahead: 0, behind: 1,
    } as never)
  })

  async function pull(user: ReturnType<typeof userEvent.setup>) {
    await user.click(await screen.findByRole('button', { name: /^Pull$/ }))
    await waitFor(() => expect(api.gitPull).toHaveBeenCalled())
  }

  it('shows the file as the pull left it when the stash would not pop', async () => {
    api.gitPull.mockImplementation(() => {
      disk[MAIN] = '<<<<<<< Updated upstream\nmain v2 upstream\n=======\nmain v1\n>>>>>>> Stashed changes'
      return Promise.reject(new PapyrusApiError(STASH_KEPT, 409, '', 'git_conflict'))
    })
    const { user } = openWorkspace()
    await showing('main v1')

    await pull(user)

    expect(await screen.findByText(STASH_KEPT)).toBeInTheDocument()
    await showing(disk[MAIN])
  })

  it('does not write the pre-pull text over the pulled file on the next save', async () => {
    api.gitPull.mockImplementation(() => {
      disk[MAIN] = 'main v2 upstream'
      return Promise.reject(new PapyrusApiError(STASH_KEPT, 409, '', 'git_conflict'))
    })
    const { user } = openWorkspace()
    await showing('main v1')
    await pull(user)
    await screen.findByText(STASH_KEPT)
    await showing('main v2 upstream')

    fireEvent.change(editor(), { target: { value: 'main v2 upstream +typed' } })
    await user.click(screen.getByRole('button', { name: /compile/i }))
    await waitFor(() => expect(api.saveFile).toHaveBeenCalled())
    expect(disk[MAIN]).toBe('main v2 upstream +typed')
  })

  it('keeps unsaved typing: it is saved before the pull and still shown after it', async () => {
    api.gitPull.mockImplementation(() => {
      expect(disk[MAIN]).toBe('main v1 typed')
      return Promise.reject(new PapyrusApiError('pull conflicts with upstream', 409, '', 'git_conflict'))
    })
    const { user } = openWorkspace()
    await showing('main v1')
    fireEvent.change(editor(), { target: { value: 'main v1 typed' } })
    await pull(user)
    expect(await screen.findByText('pull conflicts with upstream')).toBeInTheDocument()
    await showing('main v1 typed')
  })

  it('refreshes the branch counts after the failed pull', async () => {
    api.gitPull.mockRejectedValue(new PapyrusApiError(STASH_KEPT, 409, '', 'git_conflict'))
    const { user } = openWorkspace()
    await showing('main v1')
    await waitFor(() => expect(api.gitStatus).toHaveBeenCalled())
    const before = api.gitStatus.mock.calls.length
    await pull(user)
    await waitFor(() => expect(api.gitStatus.mock.calls.length).toBeGreaterThan(before))
  })

  it('keeps the editor read-only until the re-read after the failed pull lands', async () => {
    const pulled = 'main v2 upstream'
    // Reads after the pull wait on this gate, so the window between the 409 and
    // the editor showing the pulled text can be observed. `beforeEach` installs a
    // fresh `readFile`, so the gate cannot reach another test.
    let pullDone = false
    let releaseRead: () => void = () => {}
    const gate = new Promise<void>(resolve => { releaseRead = resolve })
    api.readFile.mockImplementation(async (_name: string, path: string) => {
      if (pullDone) await gate
      return { path, content: disk[path] }
    })
    api.gitPull.mockImplementation(() => {
      disk[MAIN] = pulled
      pullDone = true
      return Promise.reject(new PapyrusApiError(STASH_KEPT, 409, '', 'git_conflict'))
    })
    const { user } = openWorkspace()
    await showing('main v1')
    const readsOfMain = () => api.readFile.mock.calls.filter(c => c[1] === MAIN).length
    const readsBefore = readsOfMain()

    await pull(user)
    await screen.findByText(STASH_KEPT)
    await waitFor(() => expect(readsOfMain()).toBeGreaterThan(readsBefore))
    expect(editor()).toHaveValue('main v1')
    expect(editor()).toHaveAttribute('readonly')

    releaseRead()
    await showing(pulled)
    await waitFor(() => expect(editor()).not.toHaveAttribute('readonly'))
  })

  it('still shows a successful pull\'s new text (guarded sibling)', async () => {
    api.gitPull.mockImplementation(() => {
      disk[MAIN] = 'main v2 upstream'
      return Promise.resolve({ ok: true, output: '', stashed: false } as never)
    })
    const { user } = openWorkspace()
    await showing('main v1')
    await pull(user)
    await showing('main v2 upstream')
  })
})
