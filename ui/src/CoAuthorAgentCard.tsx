/**
 * CoAuthorAgentCard — the paper list's setting for which agent the Co-author
 * button opens.
 *
 * "Built-in" (the default) is the person's default agent with the `papyrus-*`
 * skills this app ships. "Another agent" names a kiro agent the person installed,
 * which brings its own prompt and skills. The choice is app-wide and lives in the
 * backend (`GET`/`PUT /settings`), which also says whether that agent is
 * installed: the gateway would otherwise answer with the default agent for a
 * name it cannot find, without a word, so the card says so instead.
 */
import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, Loader2, Save } from 'lucide-react'
import { Btn, Card, CardTitle, InfoTip, Input } from '@kirocrew/app-sdk/ui'
import { useImeGuard } from '@kirocrew/app-sdk'
import { papyrusApi, type CoAuthorMode, type PapyrusSettings } from './api'
import { SETTINGS_QUERY_KEY } from './lib'
import { Select } from './hostSdk'
import { i18nT } from './i18n'

const MODES: CoAuthorMode[] = ['builtin', 'custom']

export interface CoAuthorAgentCardProps {
  /** Shows a failed save in the page's own error notice. */
  onError: (message: string) => void
}

export default function CoAuthorAgentCard({ onError }: CoAuthorAgentCardProps) {
  const queryClient = useQueryClient()
  const ime = useImeGuard()
  const settingsQuery = useQuery({
    queryKey: SETTINGS_QUERY_KEY,
    queryFn: () => papyrusApi.getSettings(),
  })
  const saved = settingsQuery.data
  // What the dropdown shows. "Another agent" with no saved name is only shown
  // until a name is saved: the backend refuses `custom` without one.
  const [mode, setMode] = useState<CoAuthorMode>('builtin')
  const [nameDraft, setNameDraft] = useState('')
  useEffect(() => {
    if (!saved) return
    setMode(saved.coauthor_agent === 'custom' ? 'custom' : 'builtin')
    setNameDraft(saved.custom_agent ?? '')
  }, [saved])

  const saveMutation = useMutation({
    mutationFn: (vars: { mode: CoAuthorMode; name?: string }) =>
      papyrusApi.setCoAuthorAgent(vars.mode, vars.name),
    onSuccess: (next: PapyrusSettings) => queryClient.setQueryData(SETTINGS_QUERY_KEY, next),
    onError: (err: Error) => {
      // Back to what is saved, so the card never shows a choice that did not stick.
      if (saved) {
        setMode(saved.coauthor_agent === 'custom' ? 'custom' : 'builtin')
        setNameDraft(saved.custom_agent ?? '')
      }
      onError(err.message)
    },
  })

  const onModeChange = (value: string) => {
    const next: CoAuthorMode = value === 'custom' ? 'custom' : 'builtin'
    setMode(next)
    // Built-in saves at once and keeps the saved name; so does going back to a
    // name already saved. A new name waits for Save.
    if (next === 'builtin' || saved?.custom_agent) saveMutation.mutate({ mode: next })
  }

  const draft = nameDraft.trim()
  const nameUnchanged = saved?.coauthor_agent === 'custom' && draft === saved.custom_agent
  const saveName = () => {
    if (draft && !nameUnchanged && !saveMutation.isPending) saveMutation.mutate({ mode: 'custom', name: draft })
  }

  const usingCustom = saved?.coauthor_agent === 'custom' && mode === 'custom'
  return (
    <Card>
      <CardTitle>
        {i18nT('apps.papyrus.settings.coauthor_agent')}
        <InfoTip text={i18nT('apps.papyrus.settings.coauthor_agent_tip')} />
      </CardTitle>
      <div className="flex flex-wrap items-center gap-2">
        <Select
          aria-label={i18nT('apps.papyrus.settings.coauthor_agent')}
          options={MODES}
          optionLabels={[i18nT('apps.papyrus.settings.builtin'), i18nT('apps.papyrus.settings.custom')]}
          value={mode}
          onChange={onModeChange}
          disabled={!saved || saveMutation.isPending}
        />
        {mode === 'custom' && (
          <>
            <Input
              className="flex-1 min-w-[12rem]"
              aria-label={i18nT('apps.papyrus.settings.agent_name')}
              placeholder={i18nT('apps.papyrus.settings.agent_name_placeholder')}
              value={nameDraft}
              onChange={e => setNameDraft(e.target.value)}
              {...ime.bindEnter({ onEnter: saveName })}
            />
            <Btn onClick={saveName} disabled={!draft || nameUnchanged || saveMutation.isPending}>
              {saveMutation.isPending
                ? <Loader2 className="lucide-inline animate-spin motion-reduce:animate-none" />
                : <Save className="lucide-inline" />}
              {i18nT('apps.papyrus.settings.save')}
            </Btn>
          </>
        )}
      </div>
      {usingCustom && saved && (
        saved.custom_agent_installed ? (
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
    </Card>
  )
}
