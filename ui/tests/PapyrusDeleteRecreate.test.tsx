/**
 * A paper deleted from the list and created again under its name must not show the
 * deleted paper's git state.
 *
 * The shipped app query client never treats a read as stale (`staleTime: Infinity`),
 * so a read the delete leaves in the cache is served as is to the next paper that
 * takes the name. The workspace's git read is refetched only after a pull or a push.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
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
    compile: vi.fn(),
    gitStatus: vi.fn(),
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
// The first paper is a clone with a remote and two local commits.
const CLONE_GIT = {
  is_git: true, branch: 'main', dirty: false, has_remote: true,
  ahead: 2, behind: 0, changes: [], recent_commits: [],
}
// The workspace toolbar's ahead count, as PapyrusPage renders it.
const AHEAD = new RegExp(`\\+${CLONE_GIT.ahead}$`)

describe('Papyrus delete then create under the same name', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    api.health.mockResolvedValue({ status: 'ok', compiler: '/usr/bin/pdflatex', git: true })
    api.listProjects.mockResolvedValue({
      projects: [{ name: PROJECT, modified: 0, has_pdf: false }],
    })
    api.getProject.mockResolvedValue({ name: PROJECT, main_file: MAIN, files: [MAIN], has_pdf: false })
    api.listFiles.mockResolvedValue({ files: [MAIN] })
    api.readFile.mockResolvedValue({ path: MAIN, content: '\\documentclass{article}' })
    api.saveFile.mockResolvedValue({ ok: true, path: MAIN })
    api.compile.mockResolvedValue({ ok: true, log: '', errors: [], duration_ms: 10 })
    api.gitStatus.mockResolvedValue(CLONE_GIT)
    api.deleteProject.mockResolvedValue({ ok: true } as never)
    api.createProject.mockResolvedValue({ name: PROJECT, main_file: MAIN } as never)
  })

  it('reads git state afresh for the new paper', async () => {
    const user = userEvent.setup()
    const { queryClient } = renderWithProviders(<PapyrusPage />, { queryDefaults: { staleTime: Infinity } })
    // Another paper's cached reads, whose names start the same way.
    const otherGit = { is_git: true, branch: 'dev', ahead: 1 }
    queryClient.setQueryData(['papyrus', 'git', `${PROJECT}-2`], otherGit)
    queryClient.setQueryData(['papyrus', 'project', `${PROJECT}-2`], { name: `${PROJECT}-2` })
    const otherFile = { path: MAIN, content: 'other' }
    queryClient.setQueryData(['papyrus', 'file', `${PROJECT}-2`, MAIN], otherFile)

    await user.click(await screen.findByText(PROJECT))
    await screen.findByTestId('papyrus-workspace')
    expect(await screen.findByRole('button', { name: /pull/i })).toBeInTheDocument()
    expect(screen.getByText(AHEAD)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /papers/i }))
    await waitFor(() => expect(screen.queryByTestId('papyrus-workspace')).not.toBeInTheDocument())

    // Delete the paper; the server no longer lists it.
    api.listProjects.mockResolvedValue({ projects: [] })
    await user.click(await screen.findByRole('button', { name: `Delete ${PROJECT}` }))
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete', exact: true }))
    await waitFor(() => expect(api.deleteProject).toHaveBeenCalledWith(PROJECT))
    await waitFor(() => expect(screen.queryByRole('button', { name: `Delete ${PROJECT}` })).toBeNull())
    expect(queryClient.getQueryData(['papyrus', 'git', `${PROJECT}-2`])).toBe(otherGit)
    expect(queryClient.getQueryData(['papyrus', 'project', `${PROJECT}-2`])).toEqual({ name: `${PROJECT}-2` })
    expect(queryClient.getQueryData(['papyrus', 'file', `${PROJECT}-2`, MAIN])).toBe(otherFile)

    // A blank paper under the same name: not a git repository. Its git read is
    // held open so the check below sees what the workspace draws before it lands.
    let answerGit: (status: { is_git: false }) => void = () => {}
    api.gitStatus.mockReturnValue(new Promise(resolve => { answerGit = resolve }))
    api.listProjects.mockResolvedValue({ projects: [{ name: PROJECT, modified: 1, has_pdf: false }] })
    const gitReadsBefore = api.gitStatus.mock.calls.length
    await user.type(await screen.findByLabelText('New paper name'), PROJECT)
    await user.click(screen.getByRole('button', { name: /Create/ }))
    await screen.findByTestId('papyrus-workspace')

    // While the new paper's own git read is still out, nothing of the old git bar shows.
    await waitFor(() => expect(api.gitStatus.mock.calls.length).toBeGreaterThan(gitReadsBefore))
    expect(api.gitStatus).toHaveBeenLastCalledWith(PROJECT)
    expect(screen.queryByRole('button', { name: /pull/i })).toBeNull()
    expect(screen.queryByText(AHEAD)).toBeNull()

    answerGit({ is_git: false })
    await waitFor(() => expect(queryClient.getQueryData(['papyrus', 'git', PROJECT])).toEqual({ is_git: false }))
    expect(screen.queryByRole('button', { name: /pull/i })).toBeNull()
    expect(screen.queryByText(AHEAD)).toBeNull()
  })
})
