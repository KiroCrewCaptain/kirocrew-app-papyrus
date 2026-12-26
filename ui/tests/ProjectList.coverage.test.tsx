/**
 * ProjectList: the paper landing view's create, clone, delete and compiler-install actions.
 *
 * Each action must do what the operator sees: Create and Clone open the new paper with its server
 * name, a refused create or clone shows the reason in the banner and keeps the typed name, a failed
 * compiler install shows its message, and a failed delete leaves the paper in the list. The Papyrus
 * API is mocked at the network boundary; the page, its mutations and its banner are real.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import ProjectList from '../src/ProjectList'
import { renderWithProviders } from './helpers'
import { papyrusApi, PapyrusApiError, type Project } from '../src/api'
import { i18nT } from '../src/i18n'

vi.mock('../src/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../src/api')>()),
  papyrusApi: {
    health: vi.fn(),
    listProjects: vi.fn(),
    createProject: vi.fn(),
    cloneProject: vi.fn(),
    deleteProject: vi.fn(),
    provisionCompiler: vi.fn(),
  },
}))

const mocked = vi.mocked(papyrusApi as unknown as Record<string, ReturnType<typeof vi.fn>>)

function project(name: string): Project {
  return { name, title: name, modified: 1_700_000_000, has_pdf: false, generation: `gen-${name}` }
}

function mount(projects: Project[], onOpenProject = vi.fn()) {
  mocked.listProjects.mockResolvedValue({ projects })
  mocked.health.mockResolvedValue({ compiler: 'tectonic' })
  renderWithProviders(<ProjectList onOpenProject={onOpenProject} />)
  return onOpenProject
}

beforeEach(() => {
  for (const fn of Object.values(mocked)) fn.mockReset()
})

describe('ProjectList create', () => {
  it('creates the paper under the typed name and opens it', async () => {
    mocked.createProject.mockResolvedValue({ name: 'thesis', main_file: 'main.tex' })
    const onOpen = mount([])
    await userEvent.type(await screen.findByLabelText('New paper name'), '  thesis  ')
    await userEvent.click(screen.getByRole('button', { name: /Create/ }))
    await waitFor(() => expect(onOpen).toHaveBeenCalledWith('thesis'))
    expect(mocked.createProject).toHaveBeenCalledWith('thesis')
  })

  it('shows the refusal in the banner and keeps the typed name', async () => {
    mocked.createProject.mockRejectedValue(new Error('disk full'))
    const onOpen = mount([])
    const field = await screen.findByLabelText('New paper name')
    await userEvent.type(field, 'thesis')
    await userEvent.click(screen.getByRole('button', { name: /Create/ }))
    expect(await screen.findByText('disk full')).toBeTruthy()
    expect(onOpen).not.toHaveBeenCalled()
    expect(field).toHaveValue('thesis')
  })

  it('opens the paper when Enter is pressed again while the create runs', async () => {
    let settle!: (v: unknown) => void
    mocked.createProject
      .mockReturnValueOnce(new Promise(resolve => { settle = resolve }) as never)
      .mockRejectedValueOnce(new Error('paper already exists'))
    const onOpen = mount([])
    await userEvent.type(await screen.findByLabelText('New paper name'), 'thesis{Enter}{Enter}')
    await act(async () => { settle({ name: 'thesis', main_file: 'main.tex' }) })
    await waitFor(() => expect(onOpen).toHaveBeenCalledWith('thesis'))
    expect(mocked.createProject).toHaveBeenCalledTimes(1)
  })
})

describe('ProjectList clone', () => {
  it('clones the repository and opens the paper the server named', async () => {
    mocked.cloneProject.mockResolvedValue({ name: 'paper-copy', main_file: 'main.tex' })
    const onOpen = mount([])
    await userEvent.type(await screen.findByLabelText('Repository URL'), 'https://git.example/paper.git')
    await userEvent.click(screen.getByRole('button', { name: 'Clone' }))
    await waitFor(() => expect(onOpen).toHaveBeenCalledWith('paper-copy'))
    expect(mocked.cloneProject).toHaveBeenCalledWith('https://git.example/paper.git')
  })

  it('reports a failed clone and does not open anything', async () => {
    mocked.cloneProject.mockRejectedValue(new Error('repository not found'))
    const onOpen = mount([])
    await userEvent.type(await screen.findByLabelText('Repository URL'), 'https://git.example/none.git')
    await userEvent.click(screen.getByRole('button', { name: 'Clone' }))
    expect(await screen.findByText('repository not found')).toBeTruthy()
    expect(onOpen).not.toHaveBeenCalled()
    expect(screen.getByLabelText('Repository URL')).toHaveValue('https://git.example/none.git')
  })
})

describe('ProjectList delete', () => {
  it('keeps the paper in the list and shows the reason when the delete is refused', async () => {
    mocked.deleteProject.mockRejectedValue(new Error('paper is locked'))
    mount([project('draft')])
    await userEvent.click(await screen.findByRole('button', { name: 'Delete draft' }))
    await userEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete', exact: true }))
    await waitFor(() => expect(mocked.deleteProject).toHaveBeenCalledWith('draft'))
    expect(await screen.findByText('paper is locked')).toBeTruthy()
    expect(screen.getByText('draft')).toBeTruthy()
  })

  it('explains a delete kept for the owner of the computer', async () => {
    mocked.deleteProject.mockRejectedValue(
      new PapyrusApiError('owner authorization required', 403, '', 'owner_only', ''),
    )
    mount([project('draft')])
    await userEvent.click(await screen.findByRole('button', { name: 'Delete draft' }))
    await userEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete', exact: true }))
    expect(await screen.findByText(i18nT('apps.papyrus.page.owner_only'))).toBeTruthy()
    expect(screen.queryByText('owner authorization required')).toBeNull()
    expect(screen.getByText('draft')).toBeTruthy()
  })
})

describe('ProjectList delete question', () => {
  it('keeps the paper when the question is cancelled', async () => {
    mount([project('draft')])
    await userEvent.click(await screen.findByRole('button', { name: 'Delete draft' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('Delete “draft” and all of its files? This cannot be undone.')).toBeInTheDocument()
    await userEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    expect(mocked.deleteProject).not.toHaveBeenCalled()
    expect(screen.getByText('draft')).toBeTruthy()
  })
})

describe('ProjectList compiler install', () => {
  it('shows the install reason when the compiler cannot be provisioned', async () => {
    mocked.listProjects.mockResolvedValue({ projects: [] })
    mocked.health.mockResolvedValue({
      compiler: '',
      managed: { supported: true, job: { state: 'idle', bytes_downloaded: 0, bytes_total: 0 } },
    })
    mocked.provisionCompiler.mockRejectedValue(new Error('network unreachable'))
    renderWithProviders(<ProjectList onOpenProject={vi.fn()} />)
    await userEvent.click(await screen.findByRole('button', { name: 'Install compiler' }))
    expect(mocked.provisionCompiler).toHaveBeenCalledTimes(1)
    expect(await screen.findByText('network unreachable')).toBeTruthy()
  })
})
