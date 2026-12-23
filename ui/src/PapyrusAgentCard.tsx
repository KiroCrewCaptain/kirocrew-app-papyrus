/**
 * PapyrusAgentCard — the paper list's setting for which agent opens beside a
 * paper.
 *
 * "Built-in" (the default) is the person's default agent with the `papyrus-*`
 * skills this app ships. The other choices are the kiro agents installed on this
 * computer, as Kiro Crew lists them (`installed_agents`); there is no free-text
 * name, and the backend refuses to save any other. The choice is app-wide and
 * lives in the backend (`GET`/`PUT /settings`), which also says whether the saved
 * agent is still installed: the gateway would otherwise answer with the default
 * agent for a name it cannot find, without a word, so the card says so instead.
 *
 * In the panel beside the PDF a paper keeps one chat, and a chat keeps the agent it
 * was created on, so there the card says the choice is for new chats. On a Kiro Crew
 * that cannot open a chosen agent (`agent_choice` false) it offers only the built-in
 * one and says why.
 */
import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle } from 'lucide-react'
import { Card, CardTitle, InfoTip } from '@kirocrew/app-sdk/ui'
import { papyrusApi, type PapyrusSettings } from './api'
import { SETTINGS_QUERY_KEY } from './lib'
import { ChatEmbed, Select } from './hostSdk'
import { i18nT } from './i18n'

/** The dropdown value of the built-in agent. A `:` is never in an agent name, so
 *  no installed agent can take this value. */
export const BUILTIN_OPTION = ':builtin'

/** The dropdown value for what is saved: the agent's name, or the built-in one. */
function savedOption(saved: PapyrusSettings): string {
  return saved.agent_choice !== false && saved.agent === 'custom' && saved.custom_agent
    ? saved.custom_agent
    : BUILTIN_OPTION
}

export interface PapyrusAgentCardProps {
  /** Shows a failed save in the page's own error notice. */
  onError: (message: string) => void
}

export default function PapyrusAgentCard({ onError }: PapyrusAgentCardProps) {
  const queryClient = useQueryClient()
  const settingsQuery = useQuery({
    queryKey: SETTINGS_QUERY_KEY,
    queryFn: () => papyrusApi.getSettings(),
  })
  const saved = settingsQuery.data
  const [selected, setSelected] = useState(BUILTIN_OPTION)
  useEffect(() => {
    if (saved) setSelected(savedOption(saved))
  }, [saved])

  const saveMutation = useMutation({
    mutationFn: (option: string) =>
      option === BUILTIN_OPTION
        ? papyrusApi.setPapyrusAgent('builtin')
        : papyrusApi.setPapyrusAgent('custom', option),
    onSuccess: (next: PapyrusSettings) => queryClient.setQueryData(SETTINGS_QUERY_KEY, next),
    onError: (err: Error) => {
      // Back to what is saved, so the card never shows a choice that did not stick.
      if (saved) setSelected(savedOption(saved))
      // The list may be out of date (an agent removed since the page loaded).
      void queryClient.invalidateQueries({ queryKey: SETTINGS_QUERY_KEY })
      onError(err.message)
    },
  })

  const onChange = (value: string) => {
    setSelected(value)
    if (!saved || value !== savedOption(saved)) saveMutation.mutate(value)
  }

  const installed = Array.isArray(saved?.installed_agents) ? saved.installed_agents : []
  const noChoice = saved?.agent_choice === false
  const usingCustom = !noChoice && saved?.agent === 'custom' && Boolean(saved.custom_agent)
  // A saved agent that is no longer installed stays in the list, marked, so the
  // dropdown shows what is saved; choosing anything else drops it.
  const missing = usingCustom && saved && !saved.custom_agent_installed ? saved.custom_agent : ''
  const options = [BUILTIN_OPTION, ...installed, ...(missing && !installed.includes(missing) ? [missing] : [])]
  const optionLabels = options.map(option =>
    option === BUILTIN_OPTION
      ? i18nT('apps.papyrus.settings.builtin')
      : option === missing
        ? i18nT('apps.papyrus.settings.agent_missing_option', { name: option })
        : option,
  )
  return (
    <Card>
      <CardTitle>
        {i18nT('apps.papyrus.settings.papyrus_agent')}
        <InfoTip text={i18nT('apps.papyrus.settings.papyrus_agent_tip')} />
      </CardTitle>
      <Select
        aria-label={i18nT('apps.papyrus.settings.papyrus_agent')}
        options={options}
        optionLabels={optionLabels}
        value={selected}
        onChange={onChange}
        disabled={!saved || noChoice || saveMutation.isPending}
      />
      {noChoice && (
        <div className="mt-2 text-[13px] text-muted" data-testid="papyrus-agent-hint">
          {i18nT('apps.papyrus.settings.choice_needs_update')}
        </div>
      )}
      {saved && !noChoice && installed.length === 0 && !missing && (
        <div className="mt-2 text-[13px] text-muted" data-testid="papyrus-agent-hint">
          {i18nT('apps.papyrus.settings.no_agents')}
        </div>
      )}
      {usingCustom && saved && (
        saved.custom_agent_installed ? !ChatEmbed && (
          <div className="mt-2 text-[13px] text-muted" data-testid="papyrus-agent-status">
            {i18nT('apps.papyrus.settings.uses_agent', { name: saved.custom_agent })}
          </div>
        ) : (
          <div className="mt-2 text-[13px] text-text flex items-start gap-2" role="status" data-testid="papyrus-agent-status">
            <AlertTriangle className="lucide-inline text-warn shrink-0 mt-0.5" />
            {i18nT('apps.papyrus.settings.agent_not_installed', { name: saved.custom_agent })}
          </div>
        )
      )}
      {ChatEmbed && !noChoice && (installed.length > 0 || usingCustom) && (
        <div className="mt-2 text-[13px] text-muted" data-testid="papyrus-agent-new-chats">
          {i18nT('apps.papyrus.settings.new_chats_only')}
        </div>
      )}
    </Card>
  )
}
