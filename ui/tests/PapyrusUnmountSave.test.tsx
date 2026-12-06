/**
 * Leaving the Papyrus page by any in-app route other than the paper's own buttons.
 *
 * The editor buffer lives only in memory. Closing the paper, switching files and
 * the Co-author button all save it first; a click on the dashboard's sidebar
 * unmounts the page without asking, so the typed text must be written on the way
 * out, the way the Notes app writes its pending edit when its page unmounts.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render, screen, waitFor, fireEvent } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClientProvider } from '@tanstack/react-query'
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

describe('Papyrus unmounted while the buffer holds unsaved typing', () => {
  it('writes the typed text before the page goes away', async () => {
    const { unmount } = openWorkspace()
    await showing('main v1')
    fireEvent.change(editor(), { target: { value: 'main v1 typed since the last save' } })

    unmount()

    await waitFor(() => expect(disk[MAIN]).toBe('main v1 typed since the last save'))
    expect(api.saveFile).toHaveBeenCalledWith(PROJECT, MAIN, 'main v1 typed since the last save')
  })

  it('shows the written text when the author comes back to the paper', async () => {
    // The host's query client outlives the page, but a file that is not open leaves
    // its cache, so coming back reads the file from disk.
    const { unmount, client } = openWorkspace()
    await showing('main v1')
    fireEvent.change(editor(), { target: { value: 'main v1 typed before leaving' } })

    unmount()
    await waitFor(() => expect(disk[MAIN]).toBe('main v1 typed before leaving'))

    render(<QueryClientProvider client={client}><PapyrusPage /></QueryClientProvider>)
    await showing('main v1 typed before leaving')
  })

  it('keeps no copy from a write that answers after the page left', async () => {
    // A closed file is read from disk when it is opened again. A cached copy of the
    // unmount write would hide a co-author edit made since, and the next save would
    // write over it.
    let release = () => {}
    api.saveFile.mockImplementationOnce((_name: string, path: string, content: string) =>
      new Promise(resolve => {
        release = () => { disk[path] = content; resolve({ ok: true, path }) }
      }))
    const { unmount, client } = openWorkspace()
    await showing('main v1')
    fireEvent.change(editor(), { target: { value: 'main v1 typed before leaving' } })

    unmount()
    await waitFor(() => expect(api.saveFile).toHaveBeenCalledWith(PROJECT, MAIN, 'main v1 typed before leaving'))
    await act(async () => { release() })
    await waitFor(() => expect(disk[MAIN]).toBe('main v1 typed before leaving'))
    expect(client.getQueryCache().find({ queryKey: ['papyrus', 'file', PROJECT, MAIN], exact: true }))
      .toBeUndefined()
    disk[MAIN] = 'main v1 typed before leaving, then the co-author'

    render(<QueryClientProvider client={client}><PapyrusPage /></QueryClientProvider>)
    await showing('main v1 typed before leaving, then the co-author')
  })

  it('shows the written text when the author comes back before the write lands', async () => {
    let release = () => {}
    api.saveFile.mockImplementationOnce((_name: string, path: string, content: string) =>
      new Promise(resolve => {
        release = () => { disk[path] = content; resolve({ ok: true, path }) }
      }))
    const { unmount, client } = openWorkspace()
    await showing('main v1')
    fireEvent.change(editor(), { target: { value: 'main v1 typed before leaving' } })

    unmount()
    await waitFor(() => expect(api.saveFile).toHaveBeenCalledWith(PROJECT, MAIN, 'main v1 typed before leaving'))
    render(<QueryClientProvider client={client}><PapyrusPage /></QueryClientProvider>)
    await act(async () => {})
    await act(async () => { release() })

    await showing('main v1 typed before leaving')
  })

  it('writes to the file the buffer belongs to, in the paper that was open', async () => {
    disk['ch2.tex'] = 'chapter v1'
    api.getProject.mockResolvedValue({
      name: PROJECT, main_file: MAIN, files: [MAIN, 'ch2.tex'], has_pdf: false,
    })
    const { unmount, user } = openWorkspace()
    await showing('main v1')
    await user.click(await screen.findByTitle('ch2.tex'))
    await showing('chapter v1')
    fireEvent.change(editor(), { target: { value: 'chapter v1 typed' } })

    unmount()

    await waitFor(() => expect(disk['ch2.tex']).toBe('chapter v1 typed'))
    expect(disk[MAIN]).toBe('main v1')
  })

  it('writes nothing when there is nothing unsaved (guarded sibling)', async () => {
    const { unmount } = openWorkspace()
    await showing('main v1')
    unmount()
    expect(api.saveFile).not.toHaveBeenCalled()
  })

  it('writes nothing after the text was saved with Compile', async () => {
    const { unmount, user } = openWorkspace()
    await showing('main v1')
    fireEvent.change(editor(), { target: { value: 'main v2' } })
    await user.click(screen.getByRole('button', { name: /compile/i }))
    // Compile flushes before it compiles, so once it has run the text is on disk.
    await waitFor(() => expect(api.compile).toHaveBeenCalled())
    expect(disk[MAIN]).toBe('main v2')
    const savedByCompile = api.saveFile.mock.calls.length
    unmount()
    expect(api.saveFile).toHaveBeenCalledTimes(savedByCompile)
  })

  it('drops a write that fails on the way out without an unhandled rejection', async () => {
    // Vitest fails the run on an unhandled rejection, so a missing catch shows here.
    api.saveFile.mockRejectedValueOnce(new Error('gateway gone'))
    const { unmount, client } = openWorkspace()
    await showing('main v1')
    fireEvent.change(editor(), { target: { value: 'main v1 typed' } })

    unmount()

    await waitFor(() => expect(api.saveFile).toHaveBeenCalledWith(PROJECT, MAIN, 'main v1 typed'))
    // Opened again, the paper shows what is on disk: a failed write must not pose as saved.
    await act(async () => {})
    expect(disk[MAIN]).toBe('main v1')
    render(<QueryClientProvider client={client}><PapyrusPage /></QueryClientProvider>)
    await showing('main v1')
  })

  it('writes after a save still in flight, so the newer text wins', async () => {
    // The first save (Compile's flush) is held open; the editor stays writable.
    let release = () => {}
    api.saveFile.mockImplementationOnce((_name: string, path: string, content: string) =>
      new Promise(resolve => {
        release = () => { disk[path] = content; resolve({ ok: true, path }) }
      }))
    const { unmount, client, user } = openWorkspace()
    await showing('main v1')
    fireEvent.change(editor(), { target: { value: 'main v2 compiling' } })
    await user.click(screen.getByRole('button', { name: /compile/i }))
    await waitFor(() => expect(api.saveFile).toHaveBeenCalledWith(PROJECT, MAIN, 'main v2 compiling'))
    fireEvent.change(editor(), { target: { value: 'main v3 typed during the save' } })

    unmount()
    await act(async () => { release() })

    await waitFor(() => expect(disk[MAIN]).toBe('main v3 typed during the save'))
    expect(api.saveFile).toHaveBeenLastCalledWith(PROJECT, MAIN, 'main v3 typed during the save')
    render(<QueryClientProvider client={client}><PapyrusPage /></QueryClientProvider>)
    await showing('main v3 typed during the save')
  })

  it('does not write over a co-author edit it has flagged as a conflict', async () => {
    const { unmount } = openWorkspace()
    await showing('main v1')
    fireEvent.change(editor(), { target: { value: 'main v1 typed' } })
    disk[MAIN] = 'main v1 by the co-author'
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' })
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
    await screen.findByText('Co-author changed this file')

    unmount()

    expect(api.saveFile).not.toHaveBeenCalled()
    expect(disk[MAIN]).toBe('main v1 by the co-author')
  })
})
