import { clipEndUnits, clipUnits } from '@hermes/shared/text-clip'

// A directory can contain literal terminal controls or line breaks.
const oneLine = (value: string) => value.replace(/[\p{Cc}\p{Bidi_Control}\u2028\u2029]/gu, '�')

export const shortCwd = (cwd: string, max = 28) => {
  const h = process.env.HOME?.replace(/[\\/]+$/, '')
  // Match on a path-segment boundary: HOME=/home/al must not turn /home/alice into ~ice.
  const inHome = h && (cwd === h || cwd.startsWith(`${h}/`) || cwd.startsWith(`${h}\\`))
  const p = oneLine(inHome ? `~${cwd.slice(h.length)}` : cwd)

  return p.length <= max ? p : `…${clipEndUnits(p, max - 1)}`
}

export const fmtCwdBranch = (cwd: string, branch: null | string, max = 40) => {
  if (!branch) {
    return shortCwd(cwd, max)
  }

  const label = oneLine(branch)
  const tag = ` (${label.length > 16 ? `…${clipEndUnits(label, 15)}` : label})`

  return `${shortCwd(cwd, Math.max(8, max - tag.length))}${tag}`
}

export const shortProject = (projectName: string, max = 18) => {
  const name = oneLine(projectName).trim()

  return name.length <= max ? name : `${clipUnits(name, Math.max(1, max - 1))}…`
}

// Status-bar workspace label: the terminal has no hover tooltip, so the project
// name is shown INLINE alongside the cwd/branch (`<project> · ~/cwd (branch)`).
// Falls back to the plain cwd/branch label when the session sits in no named
// project, and when space is tight the project name wins (it's the identity the
// user recognizes) with the cwd/branch dropped.
export const fmtProjectCwdBranch = (cwd: string, branch: null | string, projectName?: null | string, max = 40) => {
  const project = shortProject(projectName || '')

  if (!project) {
    return fmtCwdBranch(cwd, branch, max)
  }

  const separator = ' · '
  const remaining = max - project.length - separator.length

  if (remaining < 8) {
    return shortProject(project, max)
  }

  return `${project}${separator}${fmtCwdBranch(cwd, branch, remaining)}`
}

interface GitStatusLabel {
  branch: null | string
  files: number
  isRepo: boolean
  lines: number
}

export const fmtAgentStatus = (
  cwd: string,
  git: GitStatusLabel,
  projectName?: null | string,
  max = 64
) => {
  const dirtyLabel = git.isRepo ? `Δ ${git.files}f/${git.lines}l` : ''
  const reserved = dirtyLabel.length + (dirtyLabel ? 3 : 0)
  const workspaceLabel = fmtProjectCwdBranch(cwd, git.branch, projectName, Math.max(12, max - reserved))

  return [workspaceLabel, dirtyLabel].filter(Boolean).join(' · ')
}

/**
 * Compose the terminal titlebar string:
 *   `<marker> <session name> · <model> · <cwd>`
 *
 * The session name and cwd are each omitted when empty, and a long session
 * name is truncated. The marker is always glued to the first present segment
 * with a plain space (not a ` · ` separator). When no model is known yet the
 * caller should fall back to a plain brand string instead of calling this.
 */
export const composeTabTitle = (
  marker: string,
  sessionName: string,
  model: string,
  cwd: string,
  maxName = 28
): string => {
  const name = sessionName.trim()
  const shortName = name.length > maxName ? `${clipUnits(name, maxName - 1)}…` : name

  const segments = [shortName, model, cwd].filter(Boolean)

  return segments.length ? `${marker} ${segments.join(' · ')}` : marker
}
