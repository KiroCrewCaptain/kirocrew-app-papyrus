/**
 * PapyrusAgentCard: the paper list's choice of the agent that opens beside a paper.
 *
 * The card offers the built-in agent and the agents installed on this computer,
 * with no free-text name; it saves a change through `PUT /settings`, and says
 * when the saved agent is no longer installed (the button then uses the built-in
 * one). The Papyrus API is mocked at the network boundary; the card and its
 * query are real.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import PapyrusAgentCard, { BUILTIN_OPTION } from '../src/PapyrusAgentCard'
import ProjectList from '../src/ProjectList'
import { renderWithProviders } from './helpers'
import { papyrusApi, type PapyrusSettings } from '../src/api'

vi.mock('../src/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../src/api')>()),
  papyrusApi: {
    health: vi.fn(),
    listProjects: vi.fn(),
    getSettings: vi.fn(),
    setPapyrusAgent: vi.fn(),
  },
}))

const hoisted = vi.hoisted(() => ({ hasEmbed: false }))
vi.mock('../src/hostSdk', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../src/hostSdk')>()),
  get ChatEmbed() { return hoisted.hasEmbed ? () => null : undefined },
}))

const mocked = vi.mocked(papyrusApi as unknown as Record<string, ReturnType<typeof vi.fn>>)

function settings(over: Partial<PapyrusSettings> = {}): PapyrusSettings {
  return {
    agent: 'builtin',
    custom_agent: '',
    custom_agent_installed: false,
    effective_agent: '',
    installed_agents: [],
    agent_choice: true,
    ...over,
  }
}

function mount(saved: PapyrusSettings) {
  mocked.getSettings.mockResolvedValue(saved)
  const onError = vi.fn()
  renderWithProviders(<PapyrusAgentCard onError={onError} />)
  return onError
}

const dropdown = () => screen.findByRole('combobox', { name: 'Papyrus agent' })
const optionTexts = async () =>
  within(await dropdown()).getAllByRole('option').map(o => o.textContent)

beforeEach(() => {
  for (const fn of Object.values(mocked)) fn.mockReset()
  hoisted.hasEmbed = false
})

describe('PapyrusAgentCard', () => {
  it('offers the built-in agent first and by default, then the installed agents', async () => {
    mount(settings({ installed_agents: ['alpha', 'my-writer'] }))
    await waitFor(async () => expect(await dropdown()).toHaveValue(BUILTIN_OPTION))
    expect(await optionTexts()).toEqual(['Built-in (Papyrus skills)', 'alpha', 'my-writer'])
    expect(screen.queryByTestId('papyrus-agent-status')).toBeNull()
    expect(screen.queryByTestId('papyrus-agent-hint')).toBeNull()
  })

  it('has no free-text name field', async () => {
    mount(settings({ installed_agents: ['my-writer'] }))
    await dropdown()
    expect(screen.queryByRole('textbox')).toBeNull()
    expect(screen.queryByRole('button', { name: /Save/ })).toBeNull()
  })

  it('with no agent installed offers only the built-in one, with a hint', async () => {
    mount(settings())
    await waitFor(async () => expect(await optionTexts()).toEqual(['Built-in (Papyrus skills)']))
    expect(screen.getByTestId('papyrus-agent-hint')).toHaveTextContent(
      'No other agent is installed on this computer. Agents added to ~/.kiro/agents/ appear in this list.',
    )
  })

  it('saves an installed agent as soon as it is chosen', async () => {
    mount(settings({ installed_agents: ['my-writer'] }))
    mocked.setPapyrusAgent.mockResolvedValue(
      settings({
        agent: 'custom', custom_agent: 'my-writer', custom_agent_installed: true,
        effective_agent: 'my-writer', installed_agents: ['my-writer'],
      }),
    )
    const user = userEvent.setup()
    await waitFor(async () => expect(await dropdown()).not.toBeDisabled())
    await user.selectOptions(await dropdown(), 'my-writer')
    await waitFor(() => expect(mocked.setPapyrusAgent).toHaveBeenCalledWith('custom', 'my-writer'))
    expect(await screen.findByText('The agent “my-writer” opens beside your paper.')).toBeTruthy()
    expect(await dropdown()).toHaveValue('my-writer')
  })

  it('says when the saved agent is no longer installed, and keeps it visible as such', async () => {
    mount(settings({ agent: 'custom', custom_agent: 'gone-writer', installed_agents: ['alpha'] }))
    expect(
      await screen.findByText(
        'No agent named “gone-writer” is installed on this computer, so the built-in agent opens beside your paper.',
      ),
    ).toBeTruthy()
    expect(await dropdown()).toHaveValue('gone-writer')
    expect(await optionTexts()).toEqual(['Built-in (Papyrus skills)', 'alpha', 'gone-writer (not installed)'])
    expect(screen.queryByTestId('papyrus-agent-hint')).toBeNull()
  })

  it('switches back to built-in at once', async () => {
    mount(settings({
      agent: 'custom', custom_agent: 'my-writer', custom_agent_installed: true,
      effective_agent: 'my-writer', installed_agents: ['my-writer'],
    }))
    mocked.setPapyrusAgent.mockResolvedValue(
      settings({ custom_agent: 'my-writer', custom_agent_installed: true, installed_agents: ['my-writer'] }),
    )
    const user = userEvent.setup()
    await waitFor(async () => expect(await dropdown()).toHaveValue('my-writer'))
    await user.selectOptions(await dropdown(), BUILTIN_OPTION)
    await waitFor(() => expect(mocked.setPapyrusAgent).toHaveBeenCalledWith('builtin'))
    expect(screen.queryByTestId('papyrus-agent-status')).toBeNull()
  })

  it('reports a refused save, goes back to what is saved and reloads the list', async () => {
    const onError = mount(settings({ installed_agents: ['my-writer'] }))
    mocked.setPapyrusAgent.mockRejectedValue(new Error('that agent is not installed on this computer'))
    const user = userEvent.setup()
    await waitFor(async () => expect(await dropdown()).not.toBeDisabled())
    const loadsBefore = mocked.getSettings.mock.calls.length
    await user.selectOptions(await dropdown(), 'my-writer')
    await waitFor(() => expect(onError).toHaveBeenCalledWith('that agent is not installed on this computer'))
    await waitFor(async () => expect(await dropdown()).toHaveValue(BUILTIN_OPTION))
    await waitFor(() => expect(mocked.getSettings.mock.calls.length).toBeGreaterThan(loadsBefore))
  })

  it('says a paper with a chat keeps its agent, where the chat is a panel', async () => {
    hoisted.hasEmbed = true
    mount(settings({
      agent: 'custom', custom_agent: 'my-writer', custom_agent_installed: true,
      effective_agent: 'my-writer', installed_agents: ['my-writer'],
    }))
    expect(await screen.findByTestId('papyrus-agent-new-chats')).toHaveTextContent(
      'New paper chats use this choice; a paper that already has a chat keeps that chat’s agent.',
    )
    expect(screen.queryByTestId('papyrus-agent-status')).toBeNull()
  })

  it('offers only the built-in agent on a Kiro Crew that cannot open another', async () => {
    hoisted.hasEmbed = true
    mount(settings({ agent: 'custom', custom_agent: 'my-writer', agent_choice: false }))
    expect(await screen.findByTestId('papyrus-agent-hint')).toHaveTextContent(
      'Update Kiro Crew to choose another agent; this version always opens the built-in one.',
    )
    expect(await dropdown()).toBeDisabled()
    expect(await dropdown()).toHaveValue(BUILTIN_OPTION)
    expect(await optionTexts()).toEqual(['Built-in (Papyrus skills)'])
    expect(screen.queryByTestId('papyrus-agent-status')).toBeNull()
    expect(screen.queryByTestId('papyrus-agent-new-chats')).toBeNull()
  })

  it('is on the paper list', async () => {
    mocked.listProjects.mockResolvedValue({ projects: [] })
    mocked.health.mockResolvedValue({ compiler: 'tectonic' })
    mocked.getSettings.mockResolvedValue(settings())
    renderWithProviders(<ProjectList onOpenProject={vi.fn()} />)
    expect(await dropdown()).toBeTruthy()
  })
})
