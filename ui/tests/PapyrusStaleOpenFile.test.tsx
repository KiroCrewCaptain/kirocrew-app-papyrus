/**
 * Opening a file the co-author (or a pull) rewrote while it was not open.
 *
 * A file's text is cached per path and never goes stale on its own. The refresh on
 * returning to the tab, and the one after a pull, re-read only the OPEN file, so a
 * sibling file visited a minute earlier still shows its old text when it is opened
 * again, and the next save writes that old text over the new version on disk.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render, screen, waitFor, fireEvent } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import PapyrusPage from '../src/PapyrusPage'
import { renderWithProviders } from './helpers'
import { papyrusApi } from '../src/api'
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
      { value: string; onChange: (v: string) => void }
    >(({ value, onChange }, ref) => {
      useImperativeHandle(ref, () => ({ jumpToLine: () => {}, focus: () => {} }))
      return <textarea aria-label="editor" value={value} onChange={e => onChange(e.target.value)} />
    }),
  }
})

vi.mock('../src/PdfPreview', () => ({ default: () => <div data-testid="pdf" /> }))

const api = vi.mocked(papyrusApi)

const PROJECT = 'thesis'
const MAIN = 'main.tex'
const CHAPTER = 'ch2.tex'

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

async function openFromTree(user: ReturnType<typeof userEvent.setup>, path: string) {
  await user.click(await screen.findByTitle(path))
}

/** The page mounts again on the same client, as when the author comes back from Sessions. */
function comeBackFromSessions(client: QueryClient) {
  localStorage.setItem(LAST_PROJECT_KEY, PROJECT)
  render(<QueryClientProvider client={client}><PapyrusPage /></QueryClientProvider>)
  return userEvent.setup()
}

/** The tab becomes visible again, as when the author comes back from another tab. */
async function comeBack() {
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' })
  await act(async () => {
    document.dispatchEvent(new Event('visibilitychange'))
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  disk = { [MAIN]: 'main v1', [CHAPTER]: 'chapter v1' }
  api.health.mockResolvedValue({ status: 'ok', compiler: '/usr/bin/pdflatex', git: true })
  api.listProjects.mockResolvedValue({ projects: [{ name: PROJECT, modified: 0, has_pdf: false }] })
  api.getProject.mockResolvedValue({
    name: PROJECT, main_file: MAIN, files: [MAIN, CHAPTER], has_pdf: false,
  })
  api.listFiles.mockResolvedValue({ files: [MAIN, CHAPTER] })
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

describe('Papyrus opening a file that changed on disk while it was closed', () => {
  it('shows the co-author\'s new text, not the copy read before it', async () => {
    const { user } = openWorkspace()
    await showing('main v1')
    await openFromTree(user, CHAPTER)
    await showing('chapter v1')
    await openFromTree(user, MAIN)
    await showing('main v1')

    disk[CHAPTER] = 'chapter v2 by the co-author'
    await comeBack()

    await openFromTree(user, CHAPTER)
    await showing('chapter v2 by the co-author')
  })

  it('does not write the old copy over the new text on the next save', async () => {
    const { user } = openWorkspace()
    await showing('main v1')
    await openFromTree(user, CHAPTER)
    await showing('chapter v1')
    await openFromTree(user, MAIN)
    await showing('main v1')

    disk[CHAPTER] = 'chapter v2 by the co-author'
    await comeBack()

    await openFromTree(user, CHAPTER)
    await waitFor(() => expect(editor()).not.toHaveValue('main v1'))
    fireEvent.change(editor(), { target: { value: `${(editor() as HTMLTextAreaElement).value} +typed` } })
    await user.click(screen.getByRole('button', { name: /compile/i }))
    await waitFor(() => expect(api.saveFile).toHaveBeenCalled())
    expect(disk[CHAPTER]).toBe('chapter v2 by the co-author +typed')
  })

  it('shows the new text of the file the author had open when they left for Sessions', async () => {
    const first = openWorkspace()
    await showing('main v1')
    await openFromTree(first.user, CHAPTER)
    await showing('chapter v1')
    const client = first.queryClient
    first.unmount()

    disk[CHAPTER] = 'chapter v2 by the co-author'
    const user = comeBackFromSessions(client)
    await showing('main v1')
    await openFromTree(user, CHAPTER)
    await showing('chapter v2 by the co-author')
  })

  it('shows the new text when a save answered after the author left for Sessions', async () => {
    let answerSave: () => void = () => {}
    api.saveFile.mockImplementation((_name: string, path: string, content: string) =>
      new Promise(resolve => {
        answerSave = () => {
          disk[path] = content
          resolve({ ok: true, path })
        }
      }))
    const first = openWorkspace()
    await showing('main v1')
    await openFromTree(first.user, CHAPTER)
    await showing('chapter v1')
    const typed = 'chapter v1 +typed'
    fireEvent.change(editor(), { target: { value: typed } })
    await first.user.click(screen.getByRole('button', { name: /compile/i }))
    await waitFor(() => expect(api.saveFile).toHaveBeenCalled())
    const client = first.queryClient
    first.unmount()
    // A real save takes longer than the page takes to drop the closed file's entry.
    await waitFor(() =>
      expect(client.getQueryState(['papyrus', 'file', PROJECT, CHAPTER])).toBeUndefined())
    await act(async () => answerSave())
    expect(disk[CHAPTER]).toBe(typed)

    const rewritten = `${typed} + the co-author`
    disk[CHAPTER] = rewritten
    const user = comeBackFromSessions(client)
    await showing('main v1')
    await openFromTree(user, CHAPTER)
    await showing(rewritten)
  })

  it('keeps the reopened text when a save sent before leaving answers after the reopen', async () => {
    let answerSave: () => void = () => {}
    api.saveFile.mockImplementation((_name: string, path: string, content: string) => {
      // The server writes at once; only its answer is slow.
      disk[path] = content
      return new Promise(resolve => { answerSave = () => resolve({ ok: true, path }) })
    })
    const first = openWorkspace()
    await showing('main v1')
    await openFromTree(first.user, CHAPTER)
    await showing('chapter v1')
    const typed = 'chapter v1 +typed'
    fireEvent.change(editor(), { target: { value: typed } })
    await first.user.click(screen.getByRole('button', { name: /compile/i }))
    await waitFor(() => expect(disk[CHAPTER]).toBe(typed))
    const client = first.queryClient
    first.unmount()
    await waitFor(() =>
      expect(client.getQueryState(['papyrus', 'file', PROJECT, CHAPTER])).toBeUndefined())

    const rewritten = `${typed} + the co-author`
    disk[CHAPTER] = rewritten
    const user = comeBackFromSessions(client)
    await showing('main v1')
    await openFromTree(user, CHAPTER)
    await showing(rewritten)
    expect(api.compile).not.toHaveBeenCalled()
    await act(async () => answerSave())
    // The compile follows the save's answer, so the save's own handlers have run.
    await waitFor(() => expect(api.compile).toHaveBeenCalled())
    expect(client.getQueryData(['papyrus', 'file', PROJECT, CHAPTER]))
      .toEqual({ path: CHAPTER, content: rewritten })
    await act(async () => {})
    expect(editor()).toHaveValue(rewritten)
  })

  it('shows the pulled text of a file that was not open during the pull', async () => {
    api.gitStatus.mockResolvedValue({
      is_git: true, has_remote: true, branch: 'main', ahead: 0, behind: 1, dirty: false,
    } as never)
    api.gitPull.mockImplementation(() => {
      disk[CHAPTER] = 'chapter v2 from the remote'
      return Promise.resolve({ ok: true } as never)
    })
    const { user } = openWorkspace()
    await showing('main v1')
    await openFromTree(user, CHAPTER)
    await showing('chapter v1')
    await openFromTree(user, MAIN)
    await showing('main v1')

    await user.click(await screen.findByRole('button', { name: /pull/i }))
    await waitFor(() => expect(api.gitPull).toHaveBeenCalled())

    await openFromTree(user, CHAPTER)
    await showing('chapter v2 from the remote')
  })

  it('shows the new text of a file the tab-return refresh re-read before it was closed', async () => {
    const { user } = openWorkspace()
    await showing('main v1')
    await openFromTree(user, CHAPTER)
    await showing('chapter v1')
    // The refresh on return re-reads the open file through the client, not the page's query.
    const readsBefore = api.readFile.mock.calls.filter(([, path]) => path === CHAPTER).length
    await comeBack()
    await waitFor(() => expect(
      api.readFile.mock.calls.filter(([, path]) => path === CHAPTER).length).toBeGreaterThan(readsBefore))
    await openFromTree(user, MAIN)
    await showing('main v1')

    disk[CHAPTER] = 'chapter v2 by the co-author'
    await openFromTree(user, CHAPTER)
    await showing('chapter v2 by the co-author')
  })

  it('still shows the open file\'s refreshed text (guarded sibling)', async () => {
    const { user } = openWorkspace()
    await showing('main v1')
    await openFromTree(user, CHAPTER)
    await showing('chapter v1')
    disk[CHAPTER] = 'chapter v2 by the co-author'
    await comeBack()
    await showing('chapter v2 by the co-author')
  })
})
