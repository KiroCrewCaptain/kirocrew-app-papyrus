/**
 * Host names added at App Kit level 1, feature-detected.
 *
 * A named import of an export the host's module does not have fails the whole
 * bundle at link time, so a host older than these seams would show a broken page
 * instead of a slightly plainer one. These names are therefore read off namespace
 * imports, each through an `in` check, and each has a local fallback. Names every
 * supported host has are named-imported where they are used.
 */

import * as sdk from '@kirocrew/app-sdk'
import * as ui from '@kirocrew/app-sdk/ui'
import NativeSelect from './host/NativeSelect'

/** Spread onto a control that removes something; the guide shows its caution line there. */
export const caution: Readonly<Record<string, string>> =
  ('guideCaution' in ui ? ui.guideCaution : undefined) ?? {}


export const guideCaution = caution

/** The host's inline dropdown, or a native `<select>` on a host without one. */
export const Select = ('Select' in ui ? ui.Select : undefined) ?? NativeSelect

export type { ChatEmbedRead, ChatPanelStatus } from '@kirocrew/app-sdk'

/** The host's embedded chat, or `undefined` on a host without it (the agent
 *  then opens in Sessions instead). */
export const ChatEmbed = 'ChatEmbed' in sdk ? sdk.ChatEmbed : undefined
