export const DEFAULT_QUICK_PROMPTS = [
  '写代码实现',
  '给SQL',
  '时间复杂度',
  '举个例子',
  '更详细',
  '对比区别',
  '优缺点',
  '应用场景',
  '简短回答',
]

export const STORAGE_KEY = 'quick_prompts'
export const RECENT_KEY = 'quick_prompts_recent_v1'

const RECENT_MAX = 16

function normalizePrompt(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const prompt = value.trim()
  return prompt ? prompt : null
}

export function sanitizeQuickPrompts(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  const seen = new Set<string>()
  const prompts: string[] = []
  for (const item of value) {
    const prompt = normalizePrompt(item)
    if (!prompt || seen.has(prompt)) continue
    seen.add(prompt)
    prompts.push(prompt)
  }
  return prompts
}

export function getQuickPrompts(): string[] {
  try {
    const saved = localStorage.getItem(STORAGE_KEY)
    // 必须区分「从未设置 / 脏数据」和「用户主动清空」：旧写法在清理后为空时
    // 无条件回落默认值，用户把自定义快捷词全删完、重开设置又冒出 9 条默认，
    // 看起来像删除没生效。
    if (saved !== null) {
      const parsed = JSON.parse(saved)
      const sanitized = sanitizeQuickPrompts(parsed)
      if (sanitized.length > 0) return sanitized
      // 存的就是空数组 = 用户主动清空；存了内容但清理后为空 = 脏数据，回落默认
      if (Array.isArray(parsed) && parsed.length === 0) return []
    }
  } catch {}
  return DEFAULT_QUICK_PROMPTS
}

export function saveQuickPrompts(prompts: string[]) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(sanitizeQuickPrompts(prompts)))
  } catch (error) {
    // 隐私模式/配额满时 setItem 会抛：不能静默吞掉，否则调用方以为写成功、
    // 界面停在旧状态还说"已保存"
    console.warn('保存快捷词失败', error)
    throw error
  }
}

export function readQuickPromptRecent(): Record<string, number> {
  try {
    const raw = localStorage.getItem(RECENT_KEY)
    if (!raw) return {}
    const parsed = JSON.parse(raw) as Record<string, number>
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      const sanitized: Record<string, number> = {}
      for (const [rawPrompt, timestamp] of Object.entries(parsed)) {
        const prompt = normalizePrompt(rawPrompt)
        if (!prompt || !Number.isFinite(timestamp)) continue
        sanitized[prompt] = Math.max(sanitized[prompt] ?? 0, timestamp)
      }
      return Object.fromEntries(
        Object.entries(sanitized)
          .sort((a, b) => b[1] - a[1])
          .slice(0, RECENT_MAX),
      )
    }
  } catch {}
  return {}
}

export function bumpQuickPromptRecent(prompt: string): Record<string, number> {
  const normalized = normalizePrompt(prompt)
  if (!normalized) return readQuickPromptRecent()
  const now = Date.now()
  const current = readQuickPromptRecent()
  current[normalized] = now
  const entries = Object.entries(current)
  if (entries.length > RECENT_MAX) {
    entries.sort((a, b) => b[1] - a[1])
    const kept = Object.fromEntries(entries.slice(0, RECENT_MAX))
    try {
      localStorage.setItem(RECENT_KEY, JSON.stringify(kept))
    } catch {}
    return kept
  }
  try {
    localStorage.setItem(RECENT_KEY, JSON.stringify(current))
  } catch {}
  return current
}

export function orderByRecent(
  prompts: string[],
  recent: Record<string, number>,
): string[] {
  const cleanPrompts = sanitizeQuickPrompts(prompts)
  const seen = new Set<string>()
  const withTs = cleanPrompts
    .filter((p) => recent[p] != null)
    .sort((a, b) => (recent[b] ?? 0) - (recent[a] ?? 0))
  const result: string[] = []
  for (const p of withTs) {
    if (seen.has(p)) continue
    seen.add(p)
    result.push(p)
  }
  for (const p of cleanPrompts) {
    if (seen.has(p)) continue
    seen.add(p)
    result.push(p)
  }
  return result
}
