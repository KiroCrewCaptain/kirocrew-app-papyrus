/**
 * PapyrusPage — the Papyrus app's page.
 *
 * Two views behind one route:
 *
 * - **No paper open** → `ProjectList`, which follows the standard page layout
 *   (`PageHeader` + `px-4 md:px-6 pb-8` container + `StatCard` row + `Card` sections).
 * - **A paper open** → a split-pane workspace: file tree, source pane and
 *   diagnostics on the left; the rendered PDF on the right, and the agent panel
 *   beside the PDF: the paper's own chat, shown with the host's `ChatEmbed`
 *   (see "Agent panel"). On a host without `ChatEmbed` the agent button opens a
 *   new chat in Sessions instead (see `openCoAuthor`). A paper and its PDF
 *   need the full viewport, so the editor is deliberately full-bleed and carries
 *   its own toolbar.
 *
 * All server state is React Query (`use-react-query`); the ONLY local state is the
 * editor buffer and which pane is showing, because a buffer is genuinely local
 * until saved.
 *
 * Save-and-compile is one action, bound to Cmd/Ctrl+S: the compiler reads the file
 * off disk, so compiling an unsaved buffer would silently typeset the previous
 * revision. That is why `saveAndCompile` awaits the save before it compiles.
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { useChatLauncher } from '@kirocrew/app-sdk'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, ArrowDownToLine, ArrowLeft, ArrowUpFromLine, ExternalLink, FileDown, Loader2, MessageSquare, Play, Sparkles, TerminalSquare, ChevronDown, ChevronRight, ChevronUp, X } from 'lucide-react'
import { Btn } from '@kirocrew/app-sdk/ui'
import { ErrorNotice } from '@kirocrew/app-sdk/ui'
import { useConfirm } from './host/useConfirm'
import { useTextPrompt } from './host/useTextPrompt'
import { useIsMobile } from './host/useIsMobile'
import { safeSetItem } from './host/safeStorage'
import { ChatEmbed, type ChatEmbedRead, type ChatPanelStatus } from './hostSdk'
import SearchableSelect from './host/SearchableSelect'
import { papyrusApi, pdfUrl, type Diagnostic } from './api'
import { companionContextLines, DEFAULT_MAIN_FILE } from './companionPrompt'
import {
  countDiagnostics, countWords, gitBranchLabel, loadLastProject,
  saveLastProject, texFiles,
  TREE_WIDTH_KEY, TREE_COLLAPSED_KEY, DEFAULT_TREE_WIDTH, MIN_TREE_WIDTH, MAX_TREE_WIDTH,
  COLLAPSED_TREE_WIDTH,
  PDF_WIDTH_KEY, MIN_PDF_WIDTH, maxPdfWidth, defaultPdfWidth,
  CHAT_WIDTH_KEY, DEFAULT_CHAT_WIDTH, MIN_CHAT_WIDTH, MAX_CHAT_WIDTH, CHAT_OPEN_KEY,
  maxChatWidth, projectQueryKey, SETTINGS_QUERY_KEY,
} from './lib'
import { loadColumnWidth, loadColumnCollapsed } from './host/columnWidth'
import { useColumnResize, type CollapseConfig } from './host/useColumnResize'
import ResizeHandle from './host/ResizeHandle'
import ProjectList from './ProjectList'
import FileTree from './FileTree'
import PapyrusEditor, { type PapyrusEditorHandle } from './PapyrusEditor'
import PdfPreview from './PdfPreview'
import DiagnosticsList from './DiagnosticsList'

import { i18nT } from './i18n'
import { fmtUnit } from './host/format'

// Module-level so the hooks' memoised resolvers aren't invalidated every render.
const loadTreeWidth = () => loadColumnWidth(
  TREE_WIDTH_KEY, MIN_TREE_WIDTH, MAX_TREE_WIDTH, DEFAULT_TREE_WIDTH,
)
const loadTreeCollapsed = () => loadColumnCollapsed(TREE_COLLAPSED_KEY)
// The window's width as an external store, the idiom `useIsMobile` uses for the
// breakpoint (that module warns against exporting anything more, since ~31 suites
// partial-mock it). Only the PDF column reads it: its ceiling is a share of the
// window, so the ceiling has to follow a window the author resizes mid-session.
const subscribeViewportWidth = (onChange: () => void) => {
  window.addEventListener('resize', onChange)
  window.addEventListener('orientationchange', onChange)
  return () => {
    window.removeEventListener('resize', onChange)
    window.removeEventListener('orientationchange', onChange)
  }
}
const readViewportWidth = () => (typeof window === 'undefined' ? 0 : window.innerWidth)
// A server render has no window; `maxPdfWidth` reads 0 as "cannot measure".
const readServerViewportWidth = () => 0
// Bounded by the share too, so a width stored on a wide monitor is DISCARDED
// rather than restored when the paper reopens on a laptop — `loadColumnWidth`
// drops an out-of-range value instead of clamping it, which is what keeps a
// 900px preview saved on a 2560px screen from arriving on a 1280px one. The
// fallback it lands on is bounded by the same share (`defaultPdfWidth`), since
// `loadColumnWidth` hands a fallback back untouched.
const loadPdfWidth = () => {
  const viewport = readViewportWidth()
  return loadColumnWidth(
    PDF_WIDTH_KEY, MIN_PDF_WIDTH, maxPdfWidth(viewport), defaultPdfWidth(viewport),
  )
}
const loadChatWidth = () => loadColumnWidth(
  CHAT_WIDTH_KEY, MIN_CHAT_WIDTH, MAX_CHAT_WIDTH, DEFAULT_CHAT_WIDTH,
)
// Stored '1' means open; absent or anything else means closed, as the built-in.
const loadChatOpen = () => loadColumnCollapsed(CHAT_OPEN_KEY)
/** Automatic tries to open the agent chat before the panel waits for a click. */
const AGENT_CHAT_ATTEMPTS = 3
/** The tree collapses to a strip carrying only its expand button.
 *
 * `whenNarrow` is deliberately NOT set: on a phone the tree is not a column at
 * all — it is a top disclosure bar reserving no horizontal space — so there is
 * no squeeze for a strip to relieve, and the strip would add a second, competing
 * affordance beside the bar. */
const TREE_COLLAPSE: CollapseConfig = {
  width: COLLAPSED_TREE_WIDTH, storageKey: TREE_COLLAPSED_KEY,
}

const MS_PER_SECOND = 1000

/** Compile time, readable and localized.
 *
 * Was a catalog string `"{{ms}} ms"`, which had two defects: a bibliography build
 * rendered as `48231 ms` (arithmetic the reader should not have to do), and the
 * number skipped `Intl` entirely, so no locale got its own grouping — de expects
 * `48.231`, bn expects Bengali digits. `fmtUnit` supplies BOTH the localized
 * number and the localized unit, which is why the key is deleted rather than
 * reworded: keeping it would weld a hardcoded `ms` onto an already-localized
 * number, the exact shape `i18n/unitLiterals.test.ts` exists to catch.
 */
function compileDurationLabel(ms: number): string {
  return ms < MS_PER_SECOND
    ? fmtUnit(ms, 'millisecond', { maximumFractionDigits: 0 })
    : fmtUnit(ms / MS_PER_SECOND, 'second', { maximumFractionDigits: 1 })
}

/**
 * Rejection reason when a mutation aborts because the buffer could not be saved.
 *
 * Deliberately NOT a catalog key: `saveMutation.onError` has already put the real
 * write failure on screen, so this value only unwinds the mutation and is never
 * rendered. Adding a string to 12 catalogs for text no user reads would be worse
 * than a sentinel.
 */
const FLUSH_FAILED = 'papyrus: buffer flush failed'

/** True for the flush-abort sentinel above, so a mutation that bailed on an
 *  unsaveable buffer does not overwrite the real write error with it. */
const isFlushAbort = (err: Error): boolean => err.message === FLUSH_FAILED

/**
 * Instructions handed to the co-author AGENT, not shown to the user.
 *
 * Deliberately not catalog keys: this is prompt text the model reads, and the
 * skill name and file-path semantics it references are English identifiers.
 * Translating it would degrade the model's instruction-following without
 * changing anything the user sees. Module-level so the i18n lint reads them as
 * constants rather than inline copy.
 */

export default function PapyrusPage() {
  const { confirm, cancel: cancelConfirm, confirmDialog } = useConfirm()
  const { textPrompt, cancel: cancelTextPrompt, textPromptDialog } = useTextPrompt()
  const queryClient = useQueryClient()
  const { openChat } = useChatLauncher()

  const [project, setProject] = useState<string | null>(loadLastProject)
  // The paper open right now, for results that arrive after the user has left the
  // paper they were asked for.
  const projectRef = useRef(project)
  useLayoutEffect(() => { projectRef.current = project }, [project])
  // Both dialogs render only inside a paper, so a question left open when the paper
  // goes away (its first load failed) would reappear, still pending, in the next one.
  useEffect(() => { cancelConfirm(); cancelTextPrompt() }, [project, cancelConfirm, cancelTextPrompt])
  const [currentFile, setCurrentFile] = useState('')
  const [buffer, setBuffer] = useState('')
  const [dirty, setDirty] = useState(false)
  const [diagnostics, setDiagnostics] = useState<Diagnostic[]>([])
  const [compileLog, setCompileLog] = useState('')
  const [showDiagnostics, setShowDiagnostics] = useState(false)
  const [pdfVersion, setPdfVersion] = useState(0)
  const [hasPdf, setHasPdf] = useState(false)
  const [compileMs, setCompileMs] = useState<number | null>(null)
  const [cursor, setCursor] = useState({ line: 1, column: 1 })
  const isMobile = useIsMobile()
  // Three surfaces compete for one row: a 50% source column holding a 176px
  // `w-44` file tree beside the editor, and a PDF column. On a phone the editor
  // -- the pane that carries the text being written -- would be crushed, so while
  // narrow the row becomes a column and the tree becomes a drawer reached from a
  // bar at the TOP.
  const [treeOpen, setTreeOpen] = useState(false)
  // The agent panel beside the PDF. Closed by default; its open state is a
  // desktop preference, so arriving narrow opens closed, and while narrow the
  // open panel owns the pane, as the built-in's did.
  const [chatOpen, setChatOpen] = useState(() => (isMobile ? false : loadChatOpen()))
  const narrowChat = isMobile && chatOpen
  // Two drag splitters, each owning one column's width (the editor takes what
  // is left, so it is never the pane a drag shrinks to nothing). The PDF grip
  // sits on its column's LEFT edge, hence `edge: 'left'`: there,
  // dragging left GROWS the column, and the hook flips the pointer delta so
  // every caller doesn't hand-roll the same minus sign.
  const viewportWidth = useSyncExternalStore(
    subscribeViewportWidth, readViewportWidth, readServerViewportWidth,
  )
  // One value for the resolver and for the grip's `aria-valuemax`, so the range a
  // screen reader announces is the range the drag actually enforces.
  const pdfMax = maxPdfWidth(viewportWidth)
  const tree = useColumnResize(
    TREE_WIDTH_KEY, loadTreeWidth, MIN_TREE_WIDTH, MAX_TREE_WIDTH,
    TREE_COLLAPSE, loadTreeCollapsed,
  )
  const pdf = useColumnResize(
    PDF_WIDTH_KEY, loadPdfWidth, MIN_PDF_WIDTH, pdfMax,
    undefined, undefined, 'left',
  )
  // The agent panel yields to the editor rather than squeezing it: its ceiling
  // tracks the room the tree and the PDF leave, applied to the width rendered.
  const chatMax = maxChatWidth(viewportWidth, tree.width, pdf.width)
  const chat = useColumnResize(
    CHAT_WIDTH_KEY, loadChatWidth, MIN_CHAT_WIDTH, chatMax,
    undefined, undefined, 'left',
  )
  const chatWidth = Math.min(chat.width, chatMax)
  const [slotKey, setSlotKey] = useState<string | null>(null)
  const [slotCreating, setSlotCreating] = useState(false)
  const [contextError, setContextError] = useState<string | null>(null)
  const [agentNotice, setAgentNotice] = useState<string | null>(null)
  const [error, setError] = useState('')
  // The file whose on-disk copy diverged from an unsaved buffer (a co-author edit
  // arriving while the user was typing). Blocks saves until reconciled — see
  // `reloadOpenFile`'s no-flush branch and `resolveConflict`.
  const [conflictFile, setConflictFile] = useState<string | null>(null)

  const editorRef = useRef<PapyrusEditorHandle>(null)
  // The buffer's file, mirrored in a ref: the save mutation must write the file
  // the buffer BELONGS to, not whichever file a later render has selected.
  const bufferFileRef = useRef('')
  // `dirty`, mirrored in a ref. `flushBuffer` is reached from inside async
  // callbacks that already captured a previous render's `dirty` (pull's onSuccess
  // calls reloadOpenFile, which flushes again), and a state update is invisible to
  // a closure already in flight — so the flag has to be readable and writable
  // synchronously or a flush repeats and rewrites what it just saved.
  const dirtyRef = useRef(false)
  // `conflictFile`, mirrored in a ref for the same reason `dirty` is: `flushBuffer`
  // is reached from inside async chains that already captured a previous render's
  // state, and a state read from such a closure cannot see a conflict recorded
  // during the same chain.
  const conflictFileRef = useRef<string | null>(null)
  // The buffer, mirrored in a ref. `flushBuffer` has to compare the post-await
  // buffer against the snapshot it wrote, and a `buffer` read from the callback's
  // closure is frozen at render time — it can never show typing that happened
  // DURING the save, which is exactly what has to be detected.
  const bufferRef = useRef('')
  // Re-entry guard for save-and-compile. In a ref so the Cmd+S handler passed to
  // The editor keeps a stable identity across compile cycles.
  const compilingRef = useRef(false)
  // The last save `flushBuffer` started, so the unmount write can go after it.
  const inflightSaveRef = useRef<Promise<unknown> | null>(null)

  useEffect(() => { bufferFileRef.current = currentFile }, [currentFile])
  useEffect(() => { dirtyRef.current = dirty }, [dirty])
  useEffect(() => { conflictFileRef.current = conflictFile }, [conflictFile])
  useEffect(() => { bufferRef.current = buffer }, [buffer])
  useEffect(() => { saveLastProject(project) }, [project])

  // Leaving by a route the paper does not own (the dashboard's sidebar, a link)
  // unmounts the page, and the buffer lives only in memory: every exit the page
  // owns saves it first, so this one writes it too. A buffer in conflict is left
  // alone, as `flushBuffer` leaves it. The written text is not put in the cache:
  // the file is no longer open, so coming back reads it from disk (`fileQuery`'s
  // gcTime), and a cached copy would hide what the co-author wrote since. A page
  // that came back before the write landed read the file before it, so once it
  // lands that page's copy is re-read; with no page open there is no copy, and
  // nothing is created. The editor stays writable during a save, so a save
  // `flushBuffer` still has in flight holds older text: this write waits for it, or
  // that save would land last and win. Not awaited, and a failed write has no page
  // left to show it on.
  useEffect(() => () => {
    const paper = projectRef.current
    const file = bufferFileRef.current
    const content = bufferRef.current
    if (!dirtyRef.current || !paper || !file || conflictFileRef.current === file) return
    void (inflightSaveRef.current ?? Promise.resolve())
      .catch(() => undefined)
      .then(() => papyrusApi.saveFile(paper, file, content))
      .then(() => queryClient.invalidateQueries({ queryKey: ['papyrus', 'file', paper, file], exact: true }))
      .catch(() => undefined)
  }, [queryClient])

  // ── Project metadata ──────────────────────────────────────────────────────

  const projectQuery = useQuery({
    queryKey: projectQueryKey(project as string),
    queryFn: () => papyrusApi.getProject(project as string),
    enabled: !!project,
    retry: false,
    // The deleted-in-another-tab detection below depends on this query
    // re-running on window focus. Finite staleTime lets focus-refetch fire
    // here (global default is Infinity).
    staleTime: 30_000,
  })
  const detail = projectQuery.data
  const mainFile = detail?.main_file ?? ''
  const files = useMemo(() => detail?.files ?? [], [detail])

  // A project that cannot be opened (deleted in another tab, no .tex left) must
  // not leave the workspace mounted against nothing.
  //
  // But ONLY when the open genuinely failed — that is, when there is no cached
  // detail to keep working against. `projectQuery` refetches on window focus (it
  // does not set `refetchOnWindowFocus: false`, unlike `fileQuery` below), so a
  // BACKGROUND refetch that fails — laptop resumed, gateway restarting, wifi
  // dropped — also flips `isError`. Unmounting the workspace then destroys the
  // editor buffer, and that buffer is the ONLY copy of unsaved typing: Papyrus keeps
  // the working text in memory and writes on explicit save. So a transient network
  // blip while the user was mid-paragraph silently discarded the paragraph.
  //
  // Keyed on `projectQuery.data` rather than on `isFetching`/`fetchStatus`: what
  // matters is not why the request ran but whether we still hold something to show.
  // React Query keeps the last successful data alongside the error, so a failed
  // refetch has data and an initial failure does not — which is exactly the
  // distinction. The error text is surfaced either way, so a failed background
  // refresh is still reported; it just no longer takes the document with it.
  useEffect(() => {
    if (!projectQuery.isError) return
    setError(projectQuery.error instanceof Error ? projectQuery.error.message : String(projectQuery.error))
    if (!projectQuery.data) setProject(null)
  }, [projectQuery.isError, projectQuery.error, projectQuery.data])

  useEffect(() => {
    if (detail) setHasPdf(detail.has_pdf)
  }, [detail])

  // ── File loading ──────────────────────────────────────────────────────────

  const fileQuery = useQuery({
    queryKey: ['papyrus', 'file', project, currentFile],
    queryFn: () => papyrusApi.readFile(project as string, currentFile),
    enabled: !!project && !!currentFile,
    // A document is only re-read when the app asks (open, agent edit, pull), never
    // on a window refocus — a background refetch would discard unsaved typing.
    staleTime: Infinity,
    // A file that is not open is not kept: the tab-return refresh and the one after
    // a pull (`reloadOpenFile` below) re-read only the OPEN file, so a cached copy
    // of any other file would show its old text when it is opened again, and the
    // next save would write that text over the version the co-author or the pull
    // left on disk.
    gcTime: 0,
    refetchOnWindowFocus: false,
    retry: false,
  })

  // Adopt fetched content into the buffer. Guarded on `dirty` so a refetch that
  // lands while the user is mid-sentence cannot overwrite their edit.
  useEffect(() => {
    if (fileQuery.data && fileQuery.data.path === currentFile && !dirty) {
      setBuffer(fileQuery.data.content)
    }
    // `dirty` is read as a guard, not tracked: re-running when it flips to false
    // (i.e. right after a save) would re-adopt the cached pre-save content.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fileQuery.data, currentFile])

  // True while the editor is showing text that does not belong to `currentFile`.
  //
  // `openFile` sets `currentFile` at once, but `buffer` is only replaced when
  // `fileQuery` resolves for that path — so until then the visible text is the
  // PREVIOUS file's. Keyed on the query's own resolved path rather than a
  // loading flag, because the cache can serve a different file's entry
  // synchronously and `isFetching` would already be false.
  const contentIsStale =
    Boolean(currentFile) && fileQuery.data?.path !== currentFile

  // An unresolved co-author conflict on the file currently open. Read-only for the
  // same reason `contentIsStale` is: editing on top of a buffer that cannot be saved
  // just accumulates work that will be refused.
  const hasConflict = Boolean(currentFile) && conflictFile === currentFile


  // Open the main document when the project resolves (or changes).
  useEffect(() => {
    if (mainFile && !currentFile) {
      setCurrentFile(mainFile)
      setDirty(false)
    }
  }, [mainFile, currentFile])

  // ── Mutations ─────────────────────────────────────────────────────────────

  const saveMutation = useMutation({
    mutationFn: (payload: { path: string; content: string }) =>
      papyrusApi.saveFile(project as string, payload.path, payload.content),
    // Write what we just persisted back into the cache. Without this the entry
    // keeps the PRE-save content forever (the query is `staleTime: Infinity`
    // and is never invalidated here), so reopening the file re-adopts the old
    // text via the effect above — and the next save then writes that stale
    // buffer over the real file, silently destroying the edit in between.
    //
    // Only into the entry the save was sent from, and only while it is still
    // cached. A save that answers after its file was closed (or the page left)
    // would otherwise rebuild the entry with the client's default gcTime, or write
    // into the entry a reopen has since read from disk, and the file would show
    // this text instead of what the co-author wrote since.
    onMutate: (vars) => ({
      entry: queryClient.getQueryCache().find({
        queryKey: ['papyrus', 'file', project, vars.path],
        exact: true,
      }),
    }),
    onSuccess: (_data, vars, sent) => {
      const entry = sent?.entry
      if (!entry || queryClient.getQueryCache().get(entry.queryHash) !== entry) return
      queryClient.setQueryData(entry.queryKey, {
        path: vars.path,
        content: vars.content,
      })
    },
    onError: (err: Error) => setError(err.message),
  })

  const invalidateFiles = useCallback(
    () => queryClient.invalidateQueries({ queryKey: projectQueryKey(project as string) }),
    [queryClient, project],
  )

  /** Re-read the open file from disk. Used after the agent edits the paper and
   *  after a git pull rewrites it.
   *
   *  Flushes a dirty buffer FIRST rather than clearing `dirty` and overwriting it.
   *  The passive adopt effect above already refuses to overwrite an unsaved buffer;
   *  clearing the flag here would step around that exact guard, so unsaved typing
   *  was destroyed by a background refresh the user never asked for — a pull
   *  finishing, or the co-author's turn ending. The buffer is memory-only, so that
   *  is real data loss, not a stale read.
   *
   *  The save is what makes the subsequent read safe: the user's text is on disk
   *  before the fresh copy replaces the buffer, so the worst case is a visible
   *  merge conflict in git rather than silently vanished work. A failed flush
   *  ABORTS the reload — keeping the edit on screen beats replacing it with disk
   *  content the user never saw. */
  /**
   * Persist the buffer if it is dirty. Returns false when the write FAILED.
   *
   * The single guard every "something is about to replace or leave this buffer"
   * path goes through — leaving the workspace, switching files, creating a file,
   * pulling, and the post-agent refresh. The buffer is memory-only, so anything
   * that resets or overwrites it without coming through here destroys the user's
   * text outright rather than merely showing something stale. Callers must treat
   * `false` as "do not proceed": continuing past a failed flush discards exactly
   * the work the flush exists to protect.
   */
  const flushBuffer = useCallback(async (): Promise<boolean> => {
    if (!dirtyRef.current || !bufferFileRef.current) return true
    // An UNRESOLVED CONFLICT refuses the write. This is the chokepoint every save
    // goes through (Cmd+S, compile, pull, close, switching files), so refusing here
    // covers all of them rather than each remembering to check.
    //
    // Reported as a failure, which every caller already treats as "do not proceed" —
    // the same contract as a mid-save keystroke. Without this the divergence was only
    // postponed: the buffer was left alone by the refresh, and the next Cmd+S wrote it
    // over the agent's version silently, with no refresh to blame it on.
    if (conflictFileRef.current === bufferFileRef.current) return false
    // Snapshot exactly what is being written, so the outcome can be judged against
    // it rather than against whatever the buffer holds when the request returns.
    const written = bufferRef.current
    const writtenTo = bufferFileRef.current
    try {
      const saving = saveMutation.mutateAsync({ path: writtenTo, content: written })
      inflightSaveRef.current = saving
      await saving
    } catch {
      return false
    }
    // The user can type DURING the save. Clearing `dirty` unconditionally here
    // declared those newer keystrokes saved when only the snapshot was — and the
    // caller then switched file or left, discarding them. So the flag is cleared
    // only when the buffer still matches what actually reached disk; otherwise it
    // stays dirty and the flush reports failure, which every caller already treats
    // as "do not proceed". The user sees their text still on screen and unsaved,
    // which is recoverable; silently dropping it is not.
    if (bufferFileRef.current !== writtenTo || bufferRef.current !== written) return false
    // Clearing `dirty` HERE, not in each caller, is what makes the flush
    // idempotent — and that matters most for `pullMutation`, which flushes before
    // the rebase and then calls `reloadOpenFile` (another flush) in `onSuccess`.
    // With the flag still set, that second flush wrote the now-STALE pre-pull
    // buffer straight over the merged file: a clean disjoint merge silently lost
    // upstream's side.
    //
    // Ref first: a caller that flushes again inside the same async chain must see
    // the cleared flag immediately, not after the next render.
    dirtyRef.current = false
    setDirty(false)
    return true
  }, [saveMutation])

  /**
   * Re-read the open file from disk.
   *
   * `flushWhenDirty` decides what happens to an UNSAVED buffer, and the two callers
   * genuinely want opposite things:
   *
   * - **pull** (`true`) already flushed before the rebase, so its inner flush is a
   *   no-op that only keeps the function idempotent. Flushing is also correct there:
   *   the user's text predates the merge and belongs on disk before it.
   * - **the co-author refresh** (`false`) is the opposite case. The agent just
   *   edited this file, and the browser buffer is what is stale. Flushing first
   *   SAVED that stale buffer over the agent's changes and then read the file back —
   *   so the agent's work was destroyed by the very refresh meant to display it, and
   *   the reload then showed the overwrite as if it were the result.
   *
   * With `false`, a dirty buffer is instead left exactly as it is: the disk keeps the
   * agent's version, the editor keeps the user's typing, and the post-await guard
   * below declines to overwrite. Nothing is lost on either side, and the user's next
   * save is a deliberate act on a document they can see. The conflict surfaces as
   * "refuse to clobber" rather than a modal — consistent with how `flushBuffer`
   * already reports a mid-save keystroke.
   */
  const reloadOpenFile = useCallback(async (flushWhenDirty = true): Promise<boolean> => {
    if (!project || !currentFile) return false
    if (flushWhenDirty) {
      if (!(await flushBuffer())) return false
      setDirty(false)
    } else if (dirtyRef.current) {
      // Deliberately no flush and no adopt: the agent's version stays on disk and
      // the user's unsaved text stays on screen.
      //
      // But leaving it there is not enough on its own. Nothing had CHANGED about the
      // buffer, so the user's next Cmd+S wrote it straight over the agent's version —
      // the clobber was postponed, not prevented, and the second time it happened
      // silently with no refresh to blame. So the divergence is recorded and saves are
      // refused until it is reconciled; `conflictFile` drives the editor's read-only
      // state and the toolbar notice, the same mechanism `contentIsStale` already uses.
      setConflictFile(currentFile)
      return false
    }
    const readFrom = currentFile
    const fresh = await queryClient.fetchQuery({
      queryKey: ['papyrus', 'file', project, currentFile],
      queryFn: () => papyrusApi.readFile(project, currentFile),
      // `staleTime: 0` is load-bearing, not a default restated. `fileQuery` above
      // is `staleTime: Infinity` and `saveMutation.onSuccess` seeds this exact key
      // with the text it just wrote — so `fetchQuery` finds a FRESH entry and
      // returns the cached pre-pull content without reading the disk. Every caller
      // here (pull, agent edit, co-author refresh) is reloading precisely because
      // the file changed underneath, so a cache hit is always the wrong answer:
      // the merged file would be discarded and the next save would write the
      // pre-pull text back over upstream's side.
      staleTime: 0,
      // Restated from `fileQuery`, not a default: a fetch without it gives the
      // entry the client's default gcTime, which then outlives the file being
      // closed and serves this read's text when the file is opened again.
      gcTime: 0,
    })
    // `fetchQuery` is an await, so the editor stays live across it. Adopt the
    // fetched text ONLY if nothing changed underneath: a keystroke during the
    // round trip sets `dirtyRef`, and switching files changes `bufferFileRef` —
    // in either case this response is stale and overwriting with it would
    // silently discard what the user just typed. Same guard as `flushBuffer`'s
    // post-await check, for the same reason and in the opposite direction.
    if (bufferFileRef.current !== readFrom || dirtyRef.current) {
      // The buffer went dirty (or the file switched) DURING the fetch. For a
      // `flushWhenDirty: false` reload — the co-author refresh — that is the same
      // divergence the `dirtyRef` pre-check records, just discovered one await later:
      // the agent's version is on disk, the user's newer typing is on screen, and
      // nothing adopted. Without recording it here the guard was window-dependent —
      // typing BEFORE the fetch was protected, typing DURING it was not, and the next
      // save silently overwrote the agent.
      //
      // Only for the file we actually read, so a mid-flight file switch does not
      // mark the newly-opened document as conflicted.
      if (!flushWhenDirty && dirtyRef.current && bufferFileRef.current === readFrom) {
        conflictFileRef.current = readFrom
        setConflictFile(readFrom)
      }
      return false
    }
    setBuffer(fresh.content)
    // Adopting the disk copy IS the reconciliation, so the conflict is cleared here
    // — including the `flushWhenDirty: true` path, where the buffer was saved first.
    if (conflictFileRef.current === readFrom) {
      conflictFileRef.current = null
      setConflictFile(null)
    }
    // Returns whether the disk copy was ADOPTED, not merely whether no error was
    // thrown. `resolveConflict` needs that distinction: this function has two
    // no-adopt exits (a stale response, a buffer that went dirty mid-flight) that
    // resolve successfully, and treating them as a resolved conflict would drop the
    // guard while the editor still shows the old text.
    return true
  }, [project, currentFile, flushBuffer, queryClient])

  /** Take the agent's version, discarding the unsaved buffer.

   * The one exit from a conflict. Deliberately "theirs wins" rather than a merge UI:
   * the agent's copy is on disk and complete, the buffer is an interrupted edit, and
   * the user can re-apply their change on top of a document they can now see. A merge
   * view is a real feature — this is the escape hatch that keeps the block honest.
   */
  const resolveConflict = useCallback(async () => {
    const conflicted = conflictFileRef.current
    // Confirm FIRST, before anything is cleared, and only when there is something
    // to lose. The button used to say "Reload" — which promises a refresh — while
    // this handler deletes the user's unsaved buffer with no undo. The label now
    // says what it does, and this restates the stakes for the one action in the
    // app that destroys typing the user cannot get back.
    //
    // Placed above the clear so the early return leaves every guard exactly as it
    // was; the ordering the tests pin (clear -> reload) is unchanged.
    if (dirtyRef.current && !(await confirm({
      title: i18nT('apps.papyrus.workspace.co_author_conflict_discard_title'),
      body: i18nT('apps.papyrus.workspace.co_author_conflict_discard_confirm', {
        file: conflicted ?? '',
      }),
      confirmLabel: i18nT('apps.papyrus.workspace.co_author_conflict_discard_button'),
    }))) return
    // Cleared BEFORE the reload, and the refs too: `reloadOpenFile` refuses to adopt
    // while the buffer is dirty, and its no-flush branch would otherwise re-record the
    // very conflict being resolved. So the guard has to be down for the reload to run.
    conflictFileRef.current = null
    setConflictFile(null)
    dirtyRef.current = false
    setDirty(false)
    let adopted = false
    try {
      adopted = await reloadOpenFile(false)
    } catch {
      adopted = false
    }
    if (!adopted) {
      // RESTORE the guard. Clearing it before the reload is necessary, but leaving it
      // cleared when the reload FAILS is what the guard exists to prevent: the editor
      // still shows the stale buffer, and it would now be writable — so the next save
      // overwrites the co-author's version, which is the exact overwrite this whole
      // mechanism was added to stop, reached by a failed recovery instead of a
      // successful edit.
      //
      // `dirty` is restored too. Without it the buffer is "clean" and the read-only
      // state derived from `hasConflict` would be the only thing holding it, so a
      // later render that recomputes could let typing through.
      conflictFileRef.current = conflicted
      setConflictFile(conflicted)
      dirtyRef.current = true
      setDirty(true)
    }
  }, [reloadOpenFile, confirm])

  const applyCompileResult = useCallback((result: Awaited<ReturnType<typeof papyrusApi.compile>>) => {
    setDiagnostics(Array.isArray(result.errors) ? result.errors : [])
    setCompileLog(result.log || '')
    setCompileMs(result.duration_ms || null)
    if (result.ok) {
      setHasPdf(true)
      setPdfVersion(v => v + 1)
      setShowDiagnostics(false)
    } else {
      setShowDiagnostics(true)
    }
  }, [])

  const saveAndCompile = useCallback(async () => {
    if (!project || compilingRef.current) return
    compilingRef.current = true
    setCompiling(true)
    try {
      // Through `flushBuffer`, not a direct save: the compiler reads the file off
      // disk, so a flush that raced with typing must ABORT the compile rather than
      // typeset a revision the user has already moved past — and the inline version
      // also cleared `dirty` unconditionally, discarding those keystrokes.
      if (!(await flushBuffer())) return
      const result = await papyrusApi.compile(project)
      // The reply belongs to the paper it was asked for; once the user has opened
      // another one it must not paint that paper's errors or PDF onto this one.
      if (projectRef.current === project) applyCompileResult(result)
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err)
      setError(projectRef.current === project ? message : `${project}: ${message}`)
    } finally {
      compilingRef.current = false
      setCompiling(false)
    }
  }, [project, flushBuffer, applyCompileResult])

  // `compiling` is a plain state flag rather than the mutation's isPending because
  // save-and-compile is two requests presented to the user as one action.
  const [compiling, setCompiling] = useState(false)

  const openFile = useCallback(async (path: string) => {
    // Close the drawer on pick, or the full-width tree is a one-way door:
    // the file opens behind it with nothing on screen to say so.
    if (isMobile) setTreeOpen(false)
    if (!project || path === bufferFileRef.current) return
    // Flush the outgoing buffer before switching, so an unsaved edit is not lost
    // by the act of navigating away from it.
    if (!(await flushBuffer())) return
    setDirty(false)
    setCurrentFile(path)
  }, [project, flushBuffer, isMobile])

  // The three mutations below are asked for a specific paper, answered later. A
  // failure is always shown; once the user has left that paper it names it, so the
  // message does not read as belonging to the paper now open.
  const reportFailureFor = (paper: string, err: Error) => {
    if (isFlushAbort(err)) return
    setError(projectRef.current === paper ? err.message : `${paper}: ${err.message}`)
  }
  const invalidateFilesOf = (paper: string) =>
    queryClient.invalidateQueries({ queryKey: projectQueryKey(paper) })

  const createFileMutation = useMutation({
    // Flush FIRST: on success this switches `currentFile` to the new file, which
    // abandons the outgoing buffer exactly the way `openFile` is careful not to.
    // A failed flush aborts the create rather than trading the user's text for a
    // new empty file. After leaving the paper the buffer belongs to another view.
    mutationFn: async (vars: { project: string; path: string }) => {
      if (projectRef.current === vars.project && !(await flushBuffer())) throw new Error(FLUSH_FAILED)
      return papyrusApi.createFile(vars.project, vars.path)
    },
    onSuccess: async (result, vars) => {
      await invalidateFilesOf(vars.project)
      if (projectRef.current !== vars.project) return
      setDirty(false)
      setCurrentFile(result.path)
    },
    onError: (err: Error, vars) => reportFailureFor(vars.project, err),
  })

  const deleteFileMutation = useMutation({
    mutationFn: (vars: { project: string; path: string }) =>
      papyrusApi.deleteFile(vars.project, vars.path),
    onSuccess: async (_result, vars) => {
      await invalidateFilesOf(vars.project)
      if (projectRef.current !== vars.project) return
      if (vars.path === bufferFileRef.current) {
        setDirty(false)
        setCurrentFile(mainFile)
      }
    },
    onError: (err: Error, vars) => reportFailureFor(vars.project, err),
  })

  const setMainMutation = useMutation({
    mutationFn: (path: string) => papyrusApi.setMainFile(project as string, path),
    onSuccess: () => invalidateFiles(),
    onError: (err: Error) => setError(err.message),
  })

  // ── Git ───────────────────────────────────────────────────────────────────

  const gitQuery = useQuery({
    queryKey: ['papyrus', 'git', project],
    queryFn: () => papyrusApi.gitStatus(project as string),
    enabled: !!project,
    retry: false,
  })
  const git = gitQuery.data
  const invalidateGit = useCallback(
    () => queryClient.invalidateQueries({ queryKey: ['papyrus', 'git', project] }),
    [queryClient, project],
  )

  const pullMutation = useMutation({
    // Flush BEFORE the pull, not after: a rebase rewrites the file on disk, so
    // saving afterwards would push the pre-pull buffer over upstream's version.
    // Flushing first turns the bad case into a normal git conflict the user can see.
    mutationFn: async () => {
      if (!(await flushBuffer())) throw new Error(FLUSH_FAILED)
      return papyrusApi.gitPull(project as string)
    },
    onSuccess: async () => {
      await invalidateGit()
      await invalidateFiles()
      await reloadOpenFile()
    },
    onError: async (err: Error) => {
      if (isFlushAbort(err)) return
      setError(err.message)
      // A refused pull can still have landed: when the autostash will not pop, the
      // backend answers 409 with the stash kept, after the pulled commits and the
      // conflicted text are already in the tree. Read both back, as the success
      // path does, or the editor keeps the pre-pull text and the next save writes
      // it over the pulled file. When nothing landed the re-read is a no-op.
      //
      // Awaited, like `onSuccess`: the mutation stays pending until `onError`
      // settles, and pending keeps the editor read-only. Firing these and
      // returning unlocked the editor mid-read, so a keystroke then made the
      // reload decline the pulled text and the next save wrote over it again.
      await invalidateGit()
      await invalidateFiles()
      await reloadOpenFile().catch(() => false)
    },
  })

  // Takes the commit message, because this button COMMITS before it pushes:
  // `gitCommit` runs `git add -A` server-side, so every change in the paper —
  // including files the user has not looked at — goes out under this message. A
  // canned message hid that: "Push" read as "publish what I already committed",
  // and there was no field, no preview and no way to describe the change.
  const pushMutation = useMutation({
    mutationFn: async (vars: { project: string; message: string }) => {
      // Same guard as every other transition: committing a snapshot the user has
      // already typed past would push the wrong revision AND lose the newer text.
      // After leaving the paper the buffer belongs to another view.
      if (projectRef.current === vars.project && !(await flushBuffer())) throw new Error(FLUSH_FAILED)
      // An empty message is deliberately forwarded as `""` rather than filled in
      // here: the backend owns the fallback (`gitops.DEFAULT_COMMIT_MESSAGE`), and
      // a commit message is repository content read by collaborators and CI — not
      // UI chrome — so it must not come from a translated catalog. It used to, so
      // a German dashboard wrote German subjects into a shared history.
      await papyrusApi.gitCommit(vars.project, vars.message)
      return papyrusApi.gitPush(vars.project)
    },
    onSuccess: (_result, vars) =>
      queryClient.invalidateQueries({ queryKey: ['papyrus', 'git', vars.project] }),
    onError: (err: Error, vars) => reportFailureFor(vars.project, err),
  })

  const onCommitAndPushClick = useCallback(async () => {
    if (!project) return
    // The one-field prompt is what makes the `add -A` scope visible before it happens.
    const message = await textPrompt({
      title: i18nT('apps.papyrus.workspace.commit_and_push'),
      body: i18nT('apps.papyrus.workspace.commit_message_prompt'),
      confirmLabel: i18nT('apps.papyrus.workspace.commit_and_push'),
      allowEmpty: true,
    })
    // `null` is Cancel and must abort; an empty string is "use the default".
    if (message === null) return
    pushMutation.mutate({ project, message: message.trim() })
  }, [project, pushMutation, textPrompt])

  // ── Co-author ──────────────────────────────────────────────────────────────

  /** The context the writing assistant needs: the paper's name and main document.
   *  On the built-in agent the bundled `papyrus-writing` skill supplies everything
   *  else (where projects live, how to compile, the style rules); an agent the
   *  person chose brings its own. */
  const companionContext = useCallback((ownAgent: boolean) => {
    return companionContextLines(project ?? '', mainFile, ownAgent).join('\n')
  }, [project, mainFile])

  /** The agent the paper's chat runs on, '' for the built-in one. Read fresh at
   *  the click, so an install or a change made since the page loaded counts.
   *  `effective_agent` is already '' when the chosen agent is not installed, and a
   *  failed read is the built-in agent too, so the button always opens a chat. */
  const papyrusAgent = useCallback(async (): Promise<string> => {
    try {
      const current = await queryClient.fetchQuery({
        queryKey: SETTINGS_QUERY_KEY,
        queryFn: () => papyrusApi.getSettings(),
        staleTime: 0,
      })
      return typeof current.effective_agent === 'string' ? current.effective_agent : ''
    } catch {
      return ''
    }
  }, [queryClient])

  /** Save the paper, then open a new co-author chat in Sessions.
   *
   * The built-in embedded the chat beside the PDF. An installed app can embed a
   * chat only with the `/api/chat` and `/api/chat/slots` grants, which the
   * built-in never declared and an adopted copy may not add (adoption refuses a
   * widened grant), so the co-author opens in Sessions instead: a persistent-memory
   * chat whose message box holds the paper's context, ready for the request to be
   * typed after it. Leaving the page unmounts the editor, so the buffer is flushed
   * first, and a failed flush stays here (its error is already on screen).
   *
   * With no agent chosen in the settings this is the launch the app always made,
   * on the person's default agent; a chosen, installed agent is named in it. */
  const openCoAuthor = useCallback(async () => {
    if (!(await flushBuffer())) return
    const agent = await papyrusAgent()
    openChat({
      ...(agent ? { agent } : {}),
      message: companionContext(Boolean(agent)) + '\n\n',
      memoryMode: 'persistent',
    })
  }, [flushBuffer, openChat, companionContext, papyrusAgent])

  /** Record a conflict when the open file changed on disk under an unsaved buffer.
   *
   * The base is the cached copy of the file: what the buffer was last loaded from
   * or saved as (`saveMutation.onSuccess` keeps it current). A disk copy that no
   * longer matches it was written by someone else, usually the co-author, and the
   * next save would write the buffer over it. Recording the conflict makes the
   * editor read-only with the "Co-author changed this file" notice, whose only
   * exit is `resolveConflict`. A disk copy that still matches the base is no
   * conflict, so leaving the tab with unsaved typing and coming back blocks
   * nothing. The cache is left alone: the base must stay what the buffer started
   * from. */
  const detectDiskChange = useCallback(async () => {
    const path = bufferFileRef.current
    if (!project || !path || !dirtyRef.current) return
    const base = queryClient.getQueryData<{ path: string; content: string }>(
      ['papyrus', 'file', project, path],
    )
    if (!base) return
    const disk = await papyrusApi.readFile(project, path)
    if (disk.content === base.content) return
    // The await let the user switch file or save; only a buffer still dirty on
    // the file just read is in conflict with it.
    if (bufferFileRef.current !== path || !dirtyRef.current) return
    conflictFileRef.current = path
    setConflictFile(path)
  }, [project, queryClient])

  // The co-author edits the paper on disk from another page, and may do so while
  // this one sits in a background tab or window. Coming back to it re-reads the
  // file tree and the open file, so the pane shows the agent's edits instead of
  // a stale copy. A CLEAN buffer is refreshed through the no-flush path. A dirty
  // one is the user's typing, which must neither be saved over the agent's
  // version nor replaced by it: it is kept, and if the file changed on disk the
  // conflict is recorded so the next save cannot overwrite the agent's version.
  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState !== 'visible' || !project) return
      void (async () => {
        try {
          await invalidateFiles()
          if (dirtyRef.current) await detectDiskChange()
          else await reloadOpenFile(false)
        } catch {
          // A refresh failure is not worth a banner: the next open or save recovers.
        }
      })()
    }
    document.addEventListener('visibilitychange', onVisible)
    return () => document.removeEventListener('visibilitychange', onVisible)
  }, [project, invalidateFiles, reloadOpenFile, detectDiskChange])

  // ── Agent panel ────────────────────────────────────────────────────────────
  // The paper's own agent chat beside the PDF, as the built-in showed it: a chat
  // this app owns (`papyrus-<paper>`, opened by the backend through
  // `ctx.chat_slots`), drawn with the host's `ChatEmbed`. A host without
  // `ChatEmbed` keeps the Sessions launch (`openCoAuthor`).

  // A different paper means a different chat.
  useEffect(() => {
    setSlotKey(null)
    setContextError(null)
    setAgentNotice(null)
  }, [project])

  /** Open, or reopen, the paper's chat. A chat with no message yet gets the
   *  paper's context silently, as the built-in's new chat did. The context waits
   *  in the gateway's memory until the first message, and a restart or its
   *  hour's expiry drops it, so an empty chat is handed it on every open; once
   *  the chat has a message, it already carried the context and gets none.
   *  shortcut: reopening an empty chat within the hour queues the same context
   *  again (the gateway keeps no per-source dedup and shows apps no queue);
   *  upgrade if the host ever lets an app read its pending context. */
  const startSession = useCallback(async () => {
    if (!project || slotCreating) return
    const paper = project
    setSlotCreating(true)
    try {
      const { key, empty, agent, agent_fallback: unused } = await papyrusApi.agentChat(paper)
      if (projectRef.current !== paper) return
      setAgentNotice(unused ? i18nT('apps.papyrus.workspace.agent_not_used', { name: unused }) : null)
      if (empty) {
        try {
          await papyrusApi.agentContext(key, companionContext(Boolean(agent)))
          setContextError(null)
        } catch {
          setContextError(i18nT('apps.papyrus.workspace.context_not_attached'))
        }
      }
      setSlotKey(key)
      setStartFailures(0)
    } catch (err) {
      if (projectRef.current !== paper) return
      // Only the last automatic attempt reports: an app just updated can answer
      // its first request before its routes are back.
      setStartFailures(n => {
        if (n + 1 >= AGENT_CHAT_ATTEMPTS) setError(err instanceof Error ? err.message : String(err))
        return n + 1
      })
    } finally {
      setSlotCreating(false)
    }
  }, [project, slotCreating, companionContext])

  // Open the chat whenever the panel is open on a paper with none yet: the
  // toolbar toggle, and a reload or paper switch that finds the panel open. A
  // failed open is retried a few times with a growing delay, never in a loop;
  // after that the panel offers "Start a session".
  const [startFailures, setStartFailures] = useState(0)
  useEffect(() => { setStartFailures(0) }, [project])
  useEffect(() => {
    if (!chatOpen || !ChatEmbed || !project || slotKey || slotCreating) return
    if (startFailures >= AGENT_CHAT_ATTEMPTS) return
    if (startFailures === 0) { void startSession(); return }
    const timer = setTimeout(() => { void startSession() }, 1000 * 3 ** (startFailures - 1))
    return () => clearTimeout(timer)
  }, [chatOpen, project, slotKey, slotCreating, startFailures, startSession])

  const toggleChat = useCallback(() => {
    if (!ChatEmbed) { void openCoAuthor(); return }
    setChatOpen(open => !open)
    setStartFailures(0)
  }, [openCoAuthor])

  /** Leave for the full chat page on the same chat, saving the buffer first. */
  const openFullChat = useCallback(async () => {
    if (!slotKey || !(await flushBuffer())) return
    openChat({ slotKey })
  }, [slotKey, flushBuffer, openChat])

  // Remember the open state from here, so the toggle, the panel's close button
  // and leaving a paper are all kept. Desktop only: dismissing the panel while
  // narrow, where it covers the pane, must not rewrite the desktop layout, and
  // arriving from narrow reads the preference back instead of writing it.
  const wasMobileRef = useRef(isMobile)
  useEffect(() => {
    const wasMobile = wasMobileRef.current
    wasMobileRef.current = isMobile
    if (isMobile) return
    if (wasMobile) {
      setChatOpen(loadChatOpen())
      return
    }
    safeSetItem(CHAT_OPEN_KEY, chatOpen ? '1' : '0')
  }, [chatOpen, isMobile])

  // When the agent finishes a turn, re-read the open file and recompile: the
  // agent edits the paper on disk, so the pane is stale until this runs. Keyed
  // on an idle read that follows a running one, or that shows rows the last idle
  // read did not (a short turn can start and end between two reads). `false`:
  // do NOT flush, the agent just wrote the file and the buffer is the stale copy.
  const chatRunningRef = useRef(false)
  const chatRowsRef = useRef('')
  const idleRowsRef = useRef<string | null>(null)
  useEffect(() => {
    chatRunningRef.current = false
    chatRowsRef.current = ''
    idleRowsRef.current = null
  }, [slotKey])
  const onChatStatus = useCallback((status: ChatPanelStatus) => {
    if (status.state === 'shown') chatRowsRef.current = status.mids.join(',')
  }, [])
  const onChatRead = useCallback((read: ChatEmbedRead) => {
    const wasRunning = chatRunningRef.current
    chatRunningRef.current = read.running
    if (read.running || !project) return
    const rows = chatRowsRef.current
    const firstIdle = idleRowsRef.current === null
    const newRows = !firstIdle && rows !== idleRowsRef.current
    idleRowsRef.current = rows
    if (!wasRunning && !newRows) return
    const paper = project
    void (async () => {
      let refreshed = false
      try {
        await invalidateFiles()
        if (dirtyRef.current) await detectDiskChange()
        else await reloadOpenFile(false)
        refreshed = true
      } catch {
        // Not worth a banner: the next open or save recovers.
      }
      if (!refreshed || projectRef.current !== paper) return
      try {
        const result = await papyrusApi.compile(paper)
        if (projectRef.current === paper) applyCompileResult(result)
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err))
      }
    })()
  }, [project, invalidateFiles, detectDiskChange, reloadOpenFile, applyCompileResult])

  // ── Derived ───────────────────────────────────────────────────────────────

  const counts = useMemo(() => countDiagnostics(diagnostics), [diagnostics])
  const wordCount = useMemo(() => countWords(buffer), [buffer])
  const branchLabel = gitBranchLabel(git)
  const editingLabel = currentFile && (dirty || currentFile !== mainFile)
    ? dirty
      ? i18nT('apps.papyrus.workspace.editing_unsaved', { file: currentFile })
      : i18nT('apps.papyrus.workspace.editing', { file: currentFile })
    : ''
  const pdfSrc = project && hasPdf ? pdfUrl(project, pdfVersion) : null
  const mainCandidates = useMemo(() => texFiles(files), [files])
  // Option objects, not just names: a new array identity on every render would
  // bust `SearchableSelect`'s filter memo, and `mainCandidates` is already stable.
  const mainOptions = useMemo(
    () => mainCandidates.map(file => ({ value: file, label: file })),
    [mainCandidates],
  )

  // Warn before the BROWSER discards the buffer — reload, tab close, back out of the
  // SPA entirely. The in-app exits (`closeProject`, `openFile`, `openCoAuthor`,
  // `createFileMutation`) all flush, but none of them runs when the user hits ⌘R or
  // closes the tab: React never unmounts in a way we can await, so the only hook the
  // platform offers is `beforeunload`.
  //
  // Deliberately a WARNING and not a save. `beforeunload` cannot await, so a flush
  // started here is not guaranteed to reach the disk — a half-written file would be
  // worse than the prompt. Letting the user cancel and press ⌘S is honest about what
  // the platform can do.
  //
  // Registered only while dirty, so it never interferes with an ordinary reload.
  useEffect(() => {
    if (!dirty) return
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault()
      // Legacy assignment as well as `preventDefault()`: browsers disagree about which
      // one arms the dialog, and the string itself is ignored by all of them.
      event.returnValue = ''
      return ''
    }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [dirty])

  const closeProject = useCallback(async () => {
    // Flush the outgoing buffer FIRST, for the same reason `openFile` does: leaving
    // the workspace is navigating away from an unsaved edit, and the buffer lives
    // only in memory, so resetting it without a save destroys the work outright
    // rather than leaving it recoverable on disk. The toolbar advertises
    // "Editing {file} — unsaved" right next to this button, which makes a silent
    // discard especially unexpected.
    //
    // Save-then-close rather than a confirm dialog: it matches the flush `openFile`
    // already performs, so both ways of leaving a file behave identically, and it
    // never asks the user a question whose safe answer is always "save".
    // Do NOT tear down the workspace if the flush failed — that would discard the
    // very edits this guard exists to protect. `saveMutation.onError` has already
    // surfaced the message, so staying put is enough.
    if (project && !(await flushBuffer())) return
    setProject(null)
    setCurrentFile('')
    setBuffer('')
    setDirty(false)
    setDiagnostics([])
    setCompileLog('')
    setHasPdf(false)
    setCompileMs(null)
    // Back to the SAVED panel preference, not a hard close: leaving a paper is
    // not a decision to close the agent panel. Narrow reads closed, as on mount.
    setChatOpen(isMobile ? false : loadChatOpen())
  }, [project, flushBuffer, isMobile])

  const openProject = useCallback((name: string) => {
    setError('')
    setProject(name)
    setCurrentFile('')
    setBuffer('')
    setDirty(false)
    setDiagnostics([])
    setCompileLog('')
    setCompileMs(null)
  }, [])

  const onCreateFileClick = useCallback(async () => {
    if (!project) return
    const name = await textPrompt({
      title: i18nT('apps.papyrus.fileTree.new_file'),
      body: i18nT('apps.papyrus.workspace.new_file_prompt'),
      confirmLabel: i18nT('apps.papyrus.fileTree.new_file'),
    })
    const trimmed = name?.trim()
    if (trimmed) createFileMutation.mutate({ project, path: trimmed })
  }, [project, createFileMutation, textPrompt])

  const onDeleteFileClick = useCallback(async (path: string) => {
    if (!project) return
    const ok = await confirm({
      title: i18nT('apps.papyrus.fileTree.delete_file', { file: path }),
      body: i18nT('apps.papyrus.workspace.delete_file_confirm', { file: path }),
      confirmLabel: i18nT('apps.papyrus.page.delete'),
    })
    if (ok) deleteFileMutation.mutate({ project, path })
  }, [project, confirm, deleteFileMutation])

  if (!project) {
    return (
      <>
        {/* No hand-off: the project list below holds the unsaved new-paper name and
            clone-URL inputs, which the navigation would discard. */}
        <ErrorNotice className="mx-6 mt-2 animate-rise" message={error} onDismiss={() => setError('')} />
        <ProjectList onOpenProject={openProject} />
      </>
    )
  }

  return (
    <div
      className={`flex flex-col flex-1 ${isMobile ? 'min-h-0' : ''}`}
      data-testid="papyrus-workspace"
    >
      {/* Toolbar */}
      <div className="flex flex-wrap items-center gap-2 px-3 py-2 border-b border-border bg-card shrink-0">
        <Btn onClick={closeProject}>
          <ArrowLeft className="lucide-inline" />
          {i18nT('apps.papyrus.workspace.papers')}
        </Btn>
        {/* The paper's resolved title, matching the row that opened it — NOT the
            directory name, which is the app's key and reads as an id for a
            cloned paper. `||` rather than `??`: the fallback must also catch a
            title that resolved to the empty string, and a header is not the
            place to render `undefined`. */}
        <span className="text-[13px] font-medium text-text-strong truncate max-w-[12rem]">
          {detail?.title || project}
        </span>

        {/* The picker is a `<button>` now, not a `<select>`, and HTML-AAM
            computes a button's accessible name from its own content — a
            `<label for>` is NOT in that path the way it is for a `<select>`.
            So the name comes from `aria-label` and the visible text is a
            plain span; that also retires the `jsx-a11y/label-has-for`
            suppression this site used to need, because there is no longer a
            `<label>` for the rule to be wrong about.
            `SearchableSelect` rather than `SimpleSelect`: the candidates are
            every `.tex` file in the project's RECURSIVE walk (bounded at
            `MAX_PROJECT_FILES`), so they are nested paths sharing a common
            prefix — a Radix Select's first-letter typeahead cannot separate
            `chapters/01.tex` from `chapters/02.tex`. */}
        {/* `max-w-full` + `flex-wrap`: on a narrow screen (320px leaves ~296px
            inside the toolbar) the label and the 224px select do not fit side by
            side, so the group is capped at the row and the select drops under
            its label instead of pushing the row sideways. */}
        <span className="flex flex-wrap items-center gap-1.5 shrink-0 max-w-full text-[12px] text-muted">
          {/* `whitespace-nowrap`: the label is a flex item beside a select of
              fixed width, so every bit of squeeze landed on the text — which
              broke "Main document" across two lines and grew the whole toolbar
              row. Refusing the break makes the toolbar wrap this group as a unit
              instead, which is what `flex-wrap` is for. */}
          <span className="whitespace-nowrap">
            {i18nT('apps.papyrus.workspace.main_document')}
          </span>
          {/* The select's width lives HERE, as a definite `width` on a wrapper,
              and NOT as a `flex-basis` on the trigger.

              The trigger is `w-full`, so it needs its width from somewhere. When
              that somewhere was `flex: 0 0 14rem` on the trigger itself, this
              span sized to the trigger's TEXT (measured at 202px against 315px
              of content) and the 224px trigger painted 113px past the span, over
              the file status beside it — a percentage width is circular
              while the parent is being measured, so the basis never reached the
              parent's intrinsic size. A definite width on a plain wrapper is not
              circular, so the span measures the full group. */}
          <span className="flex w-56 max-w-full shrink-0">
            <SearchableSelect
              options={mainOptions}
              value={mainFile}
              onChange={file => setMainMutation.mutate(file)}
              disabled={setMainMutation.isPending || mainCandidates.length === 0}
              aria-label={i18nT('apps.papyrus.workspace.main_document')}
            />
          </span>
        </span>

        {editingLabel && (
          // `basis-0` + a 6rem floor: the toolbar wraps on each item's flex
          // basis, and this label's basis was its whole text, so a long path
          // pushed the buttons after it onto a second row. Now it shrinks first,
          // truncating, and only a row too narrow for 6rem of it wraps.
          <span
            className="flex-1 basis-0 min-w-[6rem] text-[12px] text-muted truncate"
            title={editingLabel}
          >
            {editingLabel}
          </span>
        )}

        {hasConflict && (
          // The conflict has to be VISIBLE and have an exit. A silent read-only editor
          // whose saves fail would be worse than the overwrite it replaced.
          <span className="flex items-center gap-2 text-[12px] text-warn">
            <AlertTriangle className="lucide-inline" />
            {i18nT('apps.papyrus.workspace.co_author_conflict')}
            <Btn onClick={resolveConflict}>
              {i18nT('apps.papyrus.workspace.co_author_conflict_discard')}
            </Btn>
          </span>
        )}

        {/* The label grows into the free space itself; a spacer beside it
            would take half of that space and truncate the label early. */}
        {!editingLabel && <div className="flex-1" />}

        <Btn primary onClick={saveAndCompile} disabled={compiling}>
          {compiling
            ? <Loader2 className="lucide-inline animate-spin motion-reduce:animate-none" />
            : <Play className="lucide-inline" />}
          {compiling
            ? i18nT('apps.papyrus.workspace.compiling')
            : i18nT('apps.papyrus.workspace.compile')}
        </Btn>

        <Btn
          onClick={() => setShowDiagnostics(v => !v)}
          aria-pressed={showDiagnostics}
        >
          <TerminalSquare className="lucide-inline" />
          {i18nT('apps.papyrus.workspace.log')}
          {counts.errors > 0 && (
            <span className="ml-1 text-danger">{counts.errors}</span>
          )}
        </Btn>

        {pdfSrc && (
          <a
            href={pdfSrc}
            download={`${project}.pdf`}
            className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md border border-border text-[13px] text-muted hover:text-text hover:border-border-strong hover:bg-bg-hover no-underline transition-all focus-ring"
          >
            <FileDown className="lucide-inline" />
            {/* "Download PDF", not "PDF": this is an `<a download>` styled like the
                `Log` toggle beside it, so a bare noun gave two adjacent controls no
                way to tell a download from a pane toggle. */}
            {i18nT('apps.papyrus.workspace.download_pdf')}
          </a>
        )}

        {git?.is_git && (
          <>
            <span className="font-mono text-[12px] text-muted" title={i18nT('apps.papyrus.workspace.git_branch')}>
              {branchLabel}
              {!!git.ahead && ` +${git.ahead}`}
              {!!git.behind && ` -${git.behind}`}
            </span>
            {git.has_remote && (
              <Btn onClick={() => pullMutation.mutate()} disabled={pullMutation.isPending}>
                {pullMutation.isPending
                  ? <Loader2 className="lucide-inline animate-spin motion-reduce:animate-none" />
                  : <ArrowDownToLine className="lucide-inline" />}
                {i18nT('apps.papyrus.workspace.pull')}
              </Btn>
            )}
            <Btn onClick={onCommitAndPushClick} disabled={pushMutation.isPending}>
              {pushMutation.isPending
                ? <Loader2 className="lucide-inline animate-spin motion-reduce:animate-none" />
                : <ArrowUpFromLine className="lucide-inline" />}
              {i18nT('apps.papyrus.workspace.commit_and_push')}
            </Btn>
          </>
        )}

        <Btn
          onClick={toggleChat}
          aria-pressed={ChatEmbed ? chatOpen : undefined}
          title={ChatEmbed ? undefined : i18nT('apps.papyrus.coAuthor.open_in_chat_page')}
        >
          {ChatEmbed && chatOpen ? <MessageSquare className="lucide-inline" /> : <Sparkles className="lucide-inline" />}
          {i18nT('apps.papyrus.workspace.co_author')}
        </Btn>
      </div>

      {/* No hand-off: the open editor buffer is unsaved (a save banner is showing
          precisely because it did not persist). */}
      <ErrorNotice className="mx-3 mt-2 animate-rise" message={error} onDismiss={() => setError('')} />

      {/* Workspace */}
      <div className={`flex flex-1 ${isMobile ? 'min-h-0 flex-col' : ''}`}>
        {/* Source column: file tree + editor + status bar (+ diagnostics).
            `flex-1` on desktop rather than a fixed share: the PDF and co-author
            columns own persisted widths, so the editor takes what is left and a
            wider window grows the text being written instead of rescaling a
            preview the user just sized. */}
        <div className={`flex flex-col flex-1 min-w-0 ${isMobile ? 'min-h-0' : ''} ${narrowChat ? 'hidden' : ''}`}>
          {/* Narrow: the tree is reached from the TOP, so it reserves no
              horizontal space and the editor gets the full width. */}
          {isMobile && (
            <Btn
              onClick={() => setTreeOpen(!treeOpen)}
              aria-expanded={treeOpen}
              className="shrink-0 w-full justify-start gap-1.5 rounded-none border-x-0 border-t-0"
            >
              {treeOpen ? <ChevronUp className="lucide-inline" /> : <ChevronDown className="lucide-inline" />}
              {i18nT('apps.papyrus.fileTree.files')}
            </Btn>
          )}
          <div className={`flex flex-1 ${isMobile ? 'min-h-0 flex-col' : 'min-h-[180px] [contain:size]'}`}>
            {/* Height-bounded while stacked, or the tree pushes the editor off
                the pane. `vh` rather than a percentage: no ancestor here has a
                definite height, so a percentage max-height would not resolve. */}
            <div
              className={`min-h-0 ${isMobile
                ? `w-full shrink-0 max-h-[40vh] overflow-y-auto ${treeOpen ? '' : 'hidden'}`
                : 'shrink-0 overflow-hidden'}`}
              style={{ width: isMobile ? undefined : tree.width }}
            >
              {/* Collapsed: a strip holding ONLY the reopen button. The tree
                  itself is not rendered narrow — at 28px its rows would be
                  unreadable rather than compact, and the strip has to stay
                  reachable by pointer for users who collapsed it by dragging.
                  The button reuses the existing Files label, since the strip
                  introduces no new text. */}
              {!isMobile && tree.collapsed ? (
                <Btn
                  onClick={tree.expand}
                  aria-label={i18nT('apps.papyrus.fileTree.files')}
                  aria-expanded={false}
                  className="w-full justify-center rounded-none border-0 px-0 py-2"
                >
                  <ChevronRight className="lucide-inline" />
                </Btn>
              ) : (
                <FileTree
                  files={files}
                  currentFile={currentFile}
                  mainFile={mainFile}
                  onOpenFile={openFile}
                  onCreateFile={onCreateFileClick}
                  onDeleteFile={onDeleteFileClick}
                />
              )}
            </div>
            {/* Drag handle — resize the tree, or drag well past its minimum to
                collapse it to the strip. Absent while narrow: there the tree is
                a top drawer, not a column, so there is no vertical edge to grip. */}
            {!isMobile && (
              <ResizeHandle
                handleProps={tree.handleProps}
                label={i18nT('pages.chat.fileBrowserRail.resize')}
                onNudge={tree.nudge}
                // The collapsed rail is 28px, outside the [120, 420] range the
                // grip advertises — announcing it would put `aria-valuenow`
                // below `aria-valuemin`, which a screen reader reads out as-is.
                // ARIA has no way to say "this range, or one detached value", so
                // report the minimum: the position an outward drag resolves to.
                value={tree.collapsed ? MIN_TREE_WIDTH : tree.width}
                min={MIN_TREE_WIDTH}
                max={MAX_TREE_WIDTH}
              />
            )}
            <div className="flex-1 min-w-0 min-h-0">
              <PapyrusEditor
                ref={editorRef}
                path={currentFile || mainFile || DEFAULT_MAIN_FILE}
                value={buffer}
                onChange={value => {
                  setBuffer(value)
                  bufferRef.current = value
                  dirtyRef.current = true
                  setDirty(true)
                }}
                onSave={saveAndCompile}
                // Read-only while the shown text is not yet the SELECTED file's,
                // and while a pull is rewriting it on disk. Both are windows in
                // which a keystroke would attach the wrong content to the current
                // path: `currentFile` switches immediately but `buffer` only
                // catches up when the fetch lands, and a pull replaces the file
                // underneath an editor that is still showing the pre-pull text.
                // Removing the window beats reconciling afterwards — every
                // "preserve the edit" variant still has to choose which text wins.
                // `hasConflict` too: the co-author edited this file while the buffer
                // was dirty, so saves are refused until it is reconciled and further
                // typing would only accumulate work that cannot be written.
                // `createFileMutation.isPending` too: that mutation flushes the buffer,
                // awaits the create, then SWITCHES `currentFile` to the new file — so a
                // keystroke landing in that window is attached to a buffer the switch
                // then abandons. Same class as the pull window right beside it, and the
                // same remedy: remove the window rather than reconcile afterwards.
                readOnly={
                  contentIsStale
                  || pullMutation.isPending
                  || hasConflict
                  || createFileMutation.isPending
                  // Deleting the OPEN file is the same window as creating one, one branch
                  // over: `onSuccess` clears the dirty flag and switches `currentFile`, so
                  // a keystroke during the request is attached to a buffer that is about
                  // to be abandoned — and, because the flag is cleared, is dropped without
                  // even the unsaved-changes prompt. The condition covers every mutation
                  // that ends with a `setDirty(false)` plus a `setCurrentFile`, delete
                  // included.
                  || deleteFileMutation.isPending
                }
                diagnostics={currentFile === mainFile ? diagnostics : []}
                onCursorChange={(line, column) => setCursor({ line, column })}
              />
            </div>
          </div>

          {/* Status bar */}
          <div className="flex items-center gap-4 px-3 py-1 border-t border-border bg-bg-accent text-[12px] text-muted shrink-0">
            <span title={i18nT('apps.papyrus.workspace.save_and_compile_hint')}>
              {i18nT('apps.papyrus.workspace.cursor_position', { line: cursor.line, column: cursor.column })}
            </span>
            <span>{i18nT('apps.papyrus.workspace.word_count', { count: wordCount })}</span>
            {compileMs !== null && (
              <span>{compileDurationLabel(compileMs)}</span>
            )}
            {counts.errors > 0 && (
              <span className="text-danger">
                {i18nT('apps.papyrus.workspace.error_count', { count: counts.errors })}
              </span>
            )}
            {counts.warnings > 0 && (
              <span className="text-warn">
                {i18nT('apps.papyrus.workspace.warning_count', { count: counts.warnings })}
              </span>
            )}
          </div>

          {showDiagnostics && (
            <div className="border-t border-border bg-card overflow-hidden shrink-0">
              <div className="max-h-56 overflow-x-hidden overflow-y-auto">
                <DiagnosticsList
                  diagnostics={diagnostics}
                  log={compileLog}
                  onJumpToLine={line => editorRef.current?.jumpToLine(line)}
                />
              </div>
            </div>
          )}
        </div>

        {/* PDF column. Stacked under the source while narrow, with a `vh` height
            bound so it cannot push the editor off the pane -- a percentage would
            not resolve against these ancestors. The divider turns with the axis. */}
        {/* Drag handle — resize the PDF preview. On its LEFT edge, so dragging
            left widens the preview and the editor gives up the space. */}
        {!isMobile && (
          <ResizeHandle
            handleProps={pdf.handleProps}
            label={i18nT('apps.papyrus.page.resize_document_panel')}
            onNudge={pdf.nudge}
            value={pdf.width}
            min={MIN_PDF_WIDTH}
            max={pdfMax}
          />
        )}
        <div
          className={`flex flex-col min-w-0 min-h-0 ${isMobile
            ? `w-full shrink-0 max-h-[45vh] border-t border-border ${narrowChat ? 'hidden' : ''}`
            : 'shrink-0 border-l border-border'}`}
          style={{ width: isMobile ? undefined : pdf.width }}
        >
          <PdfPreview src={pdfSrc} downloadName={`${project}.pdf`} />
        </div>

        {/* Drag handle, then the agent panel, beside the PDF. */}
        {chatOpen && ChatEmbed && !isMobile && (
          <ResizeHandle
            handleProps={chat.handleProps}
            label={i18nT('apps.papyrus.coAuthor.agent_panel')}
            onNudge={chat.nudge}
            value={chatWidth}
            min={MIN_CHAT_WIDTH}
            max={chatMax}
          />
        )}
        {chatOpen && ChatEmbed && (
          <div
            role="region"
            aria-label={i18nT('apps.papyrus.coAuthor.agent_panel')}
            className={`flex flex-col min-h-0 ${isMobile ? 'flex-1 w-full' : 'shrink-0'}`}
            style={{ width: isMobile ? undefined : chatWidth }}
          >
            <div className="flex items-center justify-end gap-1 px-2 py-1 border-b border-border">
              {slotKey && (
                <Btn
                  onClick={() => { void openFullChat() }}
                  title={i18nT('apps.papyrus.coAuthor.open_in_chat_page')}
                  aria-label={i18nT('apps.papyrus.coAuthor.open_in_chat_page')}
                >
                  <ExternalLink className="lucide-inline" />
                </Btn>
              )}
              <Btn
                onClick={() => setChatOpen(false)}
                title={i18nT('apps.papyrus.coAuthor.close_panel')}
                aria-label={i18nT('apps.papyrus.coAuthor.close_panel')}
              >
                <X className="lucide-inline" />
              </Btn>
            </div>
            <ErrorNotice
              className="m-2 animate-rise"
              message={contextError}
              title={i18nT('apps.papyrus.workspace.context_notice_title')}
              onDismiss={() => setContextError(null)}
            />
            <ErrorNotice
              className="m-2 animate-rise"
              message={agentNotice}
              title={i18nT('apps.papyrus.workspace.agent_notice_title')}
              onDismiss={() => setAgentNotice(null)}
            />
            <div className="flex-1 min-h-0 flex flex-col">
              {slotKey ? (
                <ChatEmbed
                  key={slotKey}
                  slotKey={slotKey}
                  frameless
                  startAtBottom
                  onRead={onChatRead}
                  onStatus={onChatStatus}
                />
              ) : (
                <div className="p-3 text-sm text-muted-foreground">
                  {slotCreating
                    ? (
                      <>
                        <Loader2 className="lucide-inline animate-spin motion-reduce:animate-none" />
                        {' '}{i18nT('apps.papyrus.coAuthor.starting_session')}
                      </>
                    )
                    : (
                      <Btn onClick={() => { void startSession() }}>
                        {i18nT('apps.papyrus.coAuthor.start_a_session')}
                      </Btn>
                    )}
                </div>
              )}
            </div>
          </div>
        )}

      </div>
      {confirmDialog}
      {textPromptDialog}
    </div>
  )
}
