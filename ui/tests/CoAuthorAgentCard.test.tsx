/**
 * CoAuthorAgentCard: the paper list's choice of the agent the Co-author button opens.
 *
 * The card shows what is saved, saves a change through `PUT /settings`, and says
 * when the chosen agent is not installed (the button then uses the built-in one).
 * The Papyrus API is mocked at the network boundary; the card and its query are real.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import CoAuthorAgentCard from '../src/CoAuthorAgentCard'
import ProjectList from '../src/ProjectList'
import { renderWithProviders } from './helpers'
import { papyrusApi, type PapyrusSettings } from '../src/api'

vi.mock('../src/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../src/api')>()),
  papyrusApi: {
    health: vi.fn(),
    listProjects: vi.fn(),
    getSettings: vi.fn(),
    setCoAuthorAgent: vi.fn(),
  },
}))

const mocked = vi.mocked(papyrusApi as unknown as Record<string, ReturnType<typeof vi.fn>>)

function settings(over: Partial<PapyrusSettings> = {}): PapyrusSettings {
  return { coauthor_agent: 'builtin', custom_agent: '', custom_agent_installed: false, effective_agent: '', ...over }
}

function mount(saved: PapyrusSettings) {
  mocked.getSettings.mockResolvedValue(saved)
  const onError = vi.fn()
  renderWithProviders(<CoAuthorAgentCard onError={onError} />)
  return onError
}

const dropdown = () => screen.findByRole('combobox', { name: 'Co-author agent' })

beforeEach(() => {
  for (const fn of Object.values(mocked)) fn.mockReset()
})

describe('CoAuthorAgentCard', () => {
  it('shows the built-in agent by default, with no name field', async () => {
    mount(settings())
    await waitFor(async () => expect(await dropdown()).toHaveValue('builtin'))
    expect(screen.queryByLabelText('Agent name')).toBeNull()
    expect(screen.queryByTestId('papyrus-agent-status')).toBeNull()
  })

  it('saves a new agent name only when Save is pressed', async () => {
    mount(settings())
    const user = userEvent.setup()
    await waitFor(async () => expect(await dropdown()).not.toBeDisabled())
    await user.selectOptions(await dropdown(), 'custom')
    expect(mocked.setCoAuthorAgent).not.toHaveBeenCalled()

    mocked.setCoAuthorAgent.mockResolvedValue(
      settings({ coauthor_agent: 'custom', custom_agent: 'my-writer', custom_agent_installed: true, effective_agent: 'my-writer' }),
    )
    await user.type(screen.getByLabelText('Agent name'), '  my-writer ')
    await user.click(screen.getByRole('button', { name: /Save/ }))
    await waitFor(() => expect(mocked.setCoAuthorAgent).toHaveBeenCalledWith('custom', 'my-writer'))
    expect(await screen.findByText('The Co-author button opens the agent “my-writer”.')).toBeTruthy()
  })

  it('says when the chosen agent is not installed', async () => {
    mount(settings({ coauthor_agent: 'custom', custom_agent: 'my-writer' }))
    expect(
      await screen.findByText(
        'No agent named “my-writer” is installed on this computer, so the Co-author button uses the built-in agent.',
      ),
    ).toBeTruthy()
    expect(await dropdown()).toHaveValue('custom')
    expect(screen.getByLabelText('Agent name')).toHaveValue('my-writer')
  })

  it('switches back to built-in at once and keeps the saved name', async () => {
    mount(settings({ coauthor_agent: 'custom', custom_agent: 'my-writer', custom_agent_installed: true, effective_agent: 'my-writer' }))
    mocked.setCoAuthorAgent.mockResolvedValue(settings({ custom_agent: 'my-writer', custom_agent_installed: true }))
    const user = userEvent.setup()
    await waitFor(async () => expect(await dropdown()).toHaveValue('custom'))
    await user.selectOptions(await dropdown(), 'builtin')
    await waitFor(() => expect(mocked.setCoAuthorAgent).toHaveBeenCalledWith('builtin', undefined))
    expect(screen.queryByTestId('papyrus-agent-status')).toBeNull()
  })

  it('reports a refused save and goes back to what is saved', async () => {
    const onError = mount(settings())
    mocked.setCoAuthorAgent.mockRejectedValue(new Error('custom_agent must be an agent name'))
    const user = userEvent.setup()
    await waitFor(async () => expect(await dropdown()).not.toBeDisabled())
    await user.selectOptions(await dropdown(), 'custom')
    await user.type(screen.getByLabelText('Agent name'), 'bad name')
    await user.click(screen.getByRole('button', { name: /Save/ }))
    await waitFor(() => expect(onError).toHaveBeenCalledWith('custom_agent must be an agent name'))
    await waitFor(async () => expect(await dropdown()).toHaveValue('builtin'))
  })

  it('is on the paper list', async () => {
    mocked.listProjects.mockResolvedValue({ projects: [] })
    mocked.health.mockResolvedValue({ compiler: 'tectonic' })
    mocked.getSettings.mockResolvedValue(settings())
    renderWithProviders(<ProjectList onOpenProject={vi.fn()} />)
    expect(await dropdown()).toBeTruthy()
  })
})
