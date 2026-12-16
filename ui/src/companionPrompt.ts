/**
 * Prompt text for the Papyrus writing-assistant agent.
 *
 * Kept in its own module because it is model-facing, not user-facing: the skill
 * name, the file paths and the role framing are English identifiers the agent
 * matches on, so this text is deliberately NOT routed through the i18n catalog.
 * Translating it would degrade the agent's instruction-following without changing
 * anything the user ever sees. The user-visible co-author copy lives in the
 * catalog like every other string.
 */

/** Fallback document name when a project has no main file selected yet. */
export const DEFAULT_MAIN_FILE = 'main.tex'

const LOAD_SKILL_INSTRUCTION =
  'Load the `papyrus-writing` skill first — it carries the conduct, the'
  + ' paper-quality principles, the LaTeX house style, and the project path. Then'
  + ' load the task skill that fits the request: `papyrus-make-fluent` (polish as'
  + ' tracked suggestions), `papyrus-latex-comments` / `papyrus-latex-suggestions`'
  + ' (the annotation mechanics), or `papyrus-diagnose-compilation` (a build'
  + ' failure).'

const READ_BEFORE_WRITE_INSTRUCTION =
  'Read a file before you change it — the author may be editing it in Papyrus'
  + ' at the same time.'

/**
 * The context lines handed to the writing assistant on session start.
 *
 * The agent needs the project name and the main document. On the built-in agent
 * the bundled `papyrus-writing` skill supplies everything else (where projects
 * live, how to compile, the style rules). An agent the person chose
 * (`ownAgent`) brings its own prompt and skills, so it is not told which skills
 * to load.
 */
export function companionContextLines(project: string, mainFile: string, ownAgent = false): string[] {
  return [
    `You are the writing assistant for the Papyrus paper "${project}".`,
    `The main document is ${mainFile || DEFAULT_MAIN_FILE}.`,
    ...(ownAgent ? [] : [LOAD_SKILL_INSTRUCTION]),
    READ_BEFORE_WRITE_INSTRUCTION,
  ]
}
