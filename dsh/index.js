// DeepSeek Harness bundle: registers this repository's skill with the harness.
// It has no dependencies and no build step, so it installs straight from Git.
import { readFile } from 'node:fs/promises'
import { dirname, sep } from 'node:path'
import { fileURLToPath } from 'node:url'

const FILE = fileURLToPath(new URL('../plugins/paper-first-read/skills/paper-first-read/SKILL.md', import.meta.url))
const PROVIDER = 'paper-first-read'
const RANK = 600 // the harness's rank for skills shipped inside a package: a copy the user installed wins

export const name = 'paper-first-read'
export const inject = ['skills']

async function readSkill(signal) {
  const raw = await readFile(FILE, { encoding: 'utf8', signal })
  const m = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?/u.exec(raw)
  // SKILL.md keeps `name` and `description` on one line each; the repository's tests check that.
  const field = key => m && new RegExp(`^${key}:[ \\t]*(.+)$`, 'mu').exec(m[1])?.[1].trim()
  if (!field('name') || !field('description')) throw new Error(`paper-first-read: invalid SKILL.md at ${FILE}`)
  return { name: field('name'), description: field('description'), content: raw.slice(m[0].length).trim() }
}

export function apply(ctx) {
  ctx.skills.registerProvider(() => ({
    name: PROVIDER,
    async list(options) {
      const skill = await readSkill(options?.signal)
      return [{
        name: skill.name,
        description: skill.description,
        invocation: { modelInvocable: true, userInvocable: true },
        provider: PROVIDER,
        source: 'bundled',
        rank: RANK,
        resourceBase: { kind: 'directory', path: dirname(FILE).split(sep).join('/') },
        locator: FILE,
      }]
    },
    async get(candidate, options) {
      const { rank, locator, ...summary } = candidate
      const skill = await readSkill(options?.signal)
      return { ...summary, content: skill.content }
    },
  }))
}
