import { useEffect, useRef, useState } from 'react'
import {
  ChevronDown,
  Sparkles,
  Briefcase,
  Languages,
  Coins,
  X,
  Pencil,
  Check,
  FileText,
} from 'lucide-react'
import { useShallow } from 'zustand/react/shallow'
import { useInterviewStore } from '@/stores/configStore'
import { updateConfigAndRefresh } from '@/lib/configSync'
import { api, type JdHistoryItem } from '@/lib/api'

interface SessionSettingsPopoverProps {
  open: boolean
  onClose: () => void
  anchorRef: React.RefObject<HTMLElement | null>
}

const formatTokens = (n: number) => {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`
  return String(n)
}

/**
 * 自定义值的行内编辑：Enter / ✓ / 失焦 都提交，Esc / ✕ 放弃。
 *
 * 之前只有 Enter 和 ✓ 会提交，点面板空白处即关闭弹层，输入直接消失且没有
 * 任何提示；再加上 editing 态在弹层关闭后不复位，下次打开还停在「编辑中」，
 * 看起来就是「改了没地方保存」。提交入口做成三个、放弃入口做成两个，
 * 且 ✓ / ✕ 用 mousedown 阻止默认，避免点按钮先触发 blur 重复提交。
 */
function InlineValueEditor({
  initial,
  placeholder,
  onCommit,
  onCancel,
}: {
  initial: string
  placeholder: string
  onCommit: (value: string) => void
  onCancel: () => void
}) {
  const [text, setText] = useState(initial)
  const cancelled = useRef(false)

  const commit = () => {
    const value = text.trim()
    if (value) onCommit(value)
    onCancel()
  }

  return (
    <div className="flex items-center gap-1.5">
      <input
        value={text}
        onChange={(e) => setText(e.target.value)}
        autoFocus
        placeholder={placeholder}
        onKeyDown={(e) => {
          if (e.key === 'Enter') {
            // 中文输入法用 Enter 上屏候选词：此时不能当成"提交"，否则写进去的
            // 是还没选完的半截拼音/候选词
            if (e.nativeEvent.isComposing || e.keyCode === 229) return
            e.preventDefault()
            commit()
          }
          if (e.key === 'Escape') {
            cancelled.current = true
            onCancel()
          }
        }}
        onBlur={() => {
          if (cancelled.current) return
          commit()
        }}
        className="flex-1 bg-bg-tertiary/60 text-text-primary text-xs rounded-lg px-2.5 py-2 border border-accent-blue/60 focus:outline-none focus:border-accent-blue"
      />
      <button
        type="button"
        onMouseDown={(e) => e.preventDefault()}
        onClick={commit}
        className="p-2 rounded-lg bg-accent-blue/15 text-accent-blue hover:bg-accent-blue/25 transition-colors"
        aria-label="保存"
        title="保存"
      >
        <Check className="w-3.5 h-3.5" />
      </button>
      <button
        type="button"
        onMouseDown={(e) => e.preventDefault()}
        onClick={() => {
          cancelled.current = true
          onCancel()
        }}
        className="p-2 rounded-lg text-text-muted hover:text-text-primary hover:bg-bg-tertiary/50 transition-colors"
        aria-label="取消"
        title="取消"
      >
        <X className="w-3.5 h-3.5" />
      </button>
    </div>
  )
}

export default function SessionSettingsPopover({
  open,
  onClose,
  anchorRef,
}: SessionSettingsPopoverProps) {
  const { config, options, tokenUsage, jobDescription, setJobDescription } = useInterviewStore(
    useShallow((s) => ({
      config: s.config,
      options: s.options,
      tokenUsage: s.tokenUsage,
      jobDescription: s.jobDescription,
      setJobDescription: s.setJobDescription,
    })),
  )

  const popoverRef = useRef<HTMLDivElement>(null)
  const [editingPos, setEditingPos] = useState(false)
  const [editingLang, setEditingLang] = useState(false)
  const [jdText, setJdText] = useState(jobDescription)
  const [jdSaveState, setJdSaveState] = useState<'idle' | 'saving' | 'saved'>('idle')
  const [jdHistoryOpen, setJdHistoryOpen] = useState(false)
  const [jdHistory, setJdHistory] = useState<JdHistoryItem[]>([])
  const [jdHistoryLoaded, setJdHistoryLoaded] = useState(false)
  const jdTimerRef = useRef<number | null>(null)
  const jdLatestRef = useRef(jobDescription)

  // 外部变化（另一窗口写入 / 结束面试被清空）同步到输入框；自己输入时两者值相同，不会打断光标
  useEffect(() => {
    setJdText(jobDescription)
    jdLatestRef.current = jobDescription
  }, [jobDescription])

  // 面板关闭/卸载时把待发的防抖立刻提交：用户经常「粘完就点空白处」，
  // 直接 clearTimeout 会让这次输入静默丢失。
  useEffect(
    () => () => {
      if (jdTimerRef.current === null) return
      window.clearTimeout(jdTimerRef.current)
      jdTimerRef.current = null
      void api.setJobDescription(jdLatestRef.current).catch(() => {})
    },
    [],
  )

  const handleJdChange = (value: string) => {
    setJdText(value)
    setJobDescription(value)
    jdLatestRef.current = value
    setJdSaveState('idle')
    if (jdTimerRef.current !== null) window.clearTimeout(jdTimerRef.current)
    jdTimerRef.current = window.setTimeout(() => {
      jdTimerRef.current = null
      setJdSaveState('saving')
      api
        .setJobDescription(jdLatestRef.current)
        .then(() => setJdSaveState('saved'))
        .catch(() => setJdSaveState('idle'))
    }, 800)
  }

  // 历史 JD 按需加载：面板打开不等于要看历史，整场不点就不请求
  useEffect(() => {
    if (!open || !jdHistoryOpen || jdHistoryLoaded) return
    let alive = true
    api
      .jdHistory(6)
      .then((res) => {
        if (!alive) return
        setJdHistory(res.items ?? [])
        setJdHistoryLoaded(true)
      })
      .catch(() => {
        if (alive) setJdHistoryLoaded(true)
      })
    return () => {
      alive = false
    }
  }, [open, jdHistoryOpen, jdHistoryLoaded])

  // 关一次就重置历史加载标记：结束面试会把本场 JD 写进历史库，
  // 若不在重新打开时重拉，用户永远看不到刚结束那场的 JD（要刷新页面才行）。
  useEffect(() => {
    if (!open) setJdHistoryLoaded(false)
  }, [open])

  // 关闭即退出编辑态：否则下次打开还停在「编辑中 + 上次没提交的旧文本」，
  // 用户会以为上次改的内容已经保存了
  useEffect(() => {
    if (open) return
    setEditingPos(false)
    setEditingLang(false)
  }, [open])

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    const onClick = (e: MouseEvent) => {
      const target = e.target as Node
      const inside = !!popoverRef.current?.contains(target)
      if (!inside) {
        // 先手工 blur 一次再关：编辑框的提交挂在 blur 上，而 React 会在这个
        // mousedown 里同步卸载弹层，卸载后浏览器不再派发 blur → 输入静默丢失
        // （正是「改了没保存」的那条路径）。blur 是同步的，提交先于卸载发生。
        const active = document.activeElement as HTMLElement | null
        if (active && popoverRef.current?.contains(active)) active.blur()
      }
      if (inside) return
      if (anchorRef.current?.contains(target)) return
      onClose()
    }
    document.addEventListener('keydown', onKey)
    document.addEventListener('mousedown', onClick)
    return () => {
      document.removeEventListener('keydown', onKey)
      document.removeEventListener('mousedown', onClick)
    }
  }, [open, onClose, anchorRef])

  if (!open) return null

  const thinkOn = !!config?.think_mode
  // 保存失败（例如局域网/手机端访问时后端只允许本机写配置 → 403）必须落地成提示，
  // 否则这里是 unhandled rejection，用户点了没反应也不知道为什么。
  const saveConfig = async (patch: Record<string, unknown>) => {
    try {
      await updateConfigAndRefresh(patch)
    } catch (error) {
      useInterviewStore.getState().pushToast(error instanceof Error ? error.message : '保存失败', 'warn')
    }
  }

  const handleThinkToggle = async () => {
    const next = !thinkOn
    await saveConfig({ think_mode: next, think_effort: next ? 'xhigh' : 'off' })
  }
  const handlePos = async (val: string) => {
    const v = val.trim()
    if (v && v !== config?.position) await saveConfig({ position: v })
  }
  const handleLang = async (val: string) => {
    const v = val.trim()
    if (v && v !== config?.language) await saveConfig({ language: v })
  }

  const tokenByModel = Object.entries(tokenUsage.byModel || {}).map(([name, v]) => [
    name,
    v as { prompt: number; completion: number },
  ] as const)

  const jdStatusHint =
    jdSaveState === 'saving'
      ? '保存中…'
      : jdSaveState === 'saved'
        ? '已生效（答题参考 + 语音识别热词）'
        : jdText.trim()
          ? '改动自动保存，仅本场有效'
          : '结束面试后自动清除，下次可从历史填回'

  return (
    <div
      ref={popoverRef}
      role="dialog"
      aria-label="会场设置"
      className="absolute inset-x-3 top-full mt-2 md:left-auto md:right-0 md:w-[340px] glass border border-bg-hover/50 rounded-2xl shadow-2xl shadow-black/30 z-50 overflow-hidden animate-fade-up"
    >
      {/* 顶部 hairline 渐变,与玻璃面分隔 */}
      <div className="h-px bg-gradient-to-r from-transparent via-accent-blue/30 to-transparent" />

      <div className="px-3.5 pt-3 pb-2 flex items-center justify-between border-b border-bg-tertiary/40">
        <div className="flex items-center gap-1.5 text-[11px] font-semibold tracking-wide text-text-primary uppercase">
          <span className="inline-block w-1 h-1 rounded-full bg-accent-blue" aria-hidden />
          会场设置
        </div>
        <button
          type="button"
          onClick={onClose}
          className="text-text-muted hover:text-text-primary p-1 -mr-1 rounded-md hover:bg-bg-tertiary/50 transition-colors"
          aria-label="关闭"
        >
          <X className="w-3.5 h-3.5" />
        </button>
      </div>

      <div className="px-3.5 py-3 space-y-3.5 max-h-[min(70vh,560px)] overflow-y-auto">
        {/* ── Think ── */}
        <section className="rounded-xl border border-bg-hover/40 bg-bg-tertiary/25 overflow-hidden">
          <button
            type="button"
            onClick={handleThinkToggle}
            className="w-full flex items-start gap-3 p-3 text-left hover:bg-bg-tertiary/40 transition-colors"
            aria-pressed={thinkOn}
          >
            <div className="mt-0.5 flex-shrink-0">
              <span
                className={`relative inline-flex w-9 h-5 rounded-full transition-colors duration-200 ${
                  thinkOn ? 'bg-accent-green shadow-[0_0_10px_-2px] shadow-accent-green/50' : 'bg-bg-hover'
                }`}
              >
                <span
                  className={`absolute top-[2px] left-[2px] h-4 w-4 rounded-full bg-white shadow-sm transition-transform duration-200 ${
                    thinkOn ? 'translate-x-4' : ''
                  }`}
                />
              </span>
            </div>
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-1.5">
                <Sparkles className={`w-3.5 h-3.5 ${thinkOn ? 'text-accent-green' : 'text-text-muted'}`} />
                <span className="text-xs font-semibold text-text-primary">Think · 思考模式</span>
                <span
                  className={`ml-auto text-[10px] font-mono px-1.5 py-[1px] rounded-md tracking-wider ${
                    thinkOn
                      ? 'text-accent-green border border-accent-green/30 bg-accent-green/10'
                      : 'text-text-muted border border-bg-hover/60 bg-bg-tertiary/40'
                  }`}
                >
                  {thinkOn ? 'ON' : 'OFF'}
                </span>
              </div>
              <p className="mt-1 text-[11px] leading-relaxed text-text-muted">
                让模型先「想一下」再答。开启后会看到独立的思考链流,准确度更高,但首字延迟与 token 消耗都会上升。
              </p>
            </div>
          </button>
          <div className="px-3 pb-3 -mt-1 grid grid-cols-2 gap-x-3 gap-y-1.5 text-[10.5px] text-text-muted">
            <div className="flex items-start gap-1.5">
              <span className="mt-1 inline-block w-1 h-1 rounded-full bg-accent-blue/70 flex-shrink-0" />
              <span><b className="text-text-secondary font-medium">建议开</b>:系统设计 · 算法 · 行为面深挖</span>
            </div>
            <div className="flex items-start gap-1.5">
              <span className="mt-1 inline-block w-1 h-1 rounded-full bg-text-muted/40 flex-shrink-0" />
              <span><b className="text-text-secondary font-medium">建议关</b>:八股 · 项目讲述 · 抢答场景</span>
            </div>
            <div className="col-span-2 flex items-start gap-1.5">
              <span className="mt-1 inline-block w-1 h-1 rounded-full bg-accent-amber/70 flex-shrink-0" />
              <span>
                只对支持思考能力的模型生效(DeepSeek-R1 / Claude 3.7+ / o1 等);其它模型会自动忽略。
              </span>
            </div>
          </div>
        </section>

        {/* ── 岗位 ── */}
        <section>
          <label className="flex items-center gap-1.5 text-[10px] font-semibold tracking-wider text-text-muted uppercase mb-1.5">
            <Briefcase className="w-3 h-3" />
            目标岗位
          </label>
          {editingPos ? (
            <InlineValueEditor
              initial={config?.position ?? ''}
              placeholder="输入自定义岗位"
              onCommit={(v) => void handlePos(v)}
              onCancel={() => setEditingPos(false)}
            />
          ) : (
            <div className="flex items-center gap-1.5">
              <select
                value={config?.position ?? ''}
                onChange={(e) => {
                  if (e.target.value === '__custom__') {
                    setEditingPos(true)
                  } else void handlePos(e.target.value)
                }}
                className="flex-1 bg-bg-tertiary/60 text-text-primary text-xs rounded-lg px-2.5 py-2 border border-bg-hover/50 focus:outline-none focus:border-accent-blue/60 transition-colors"
              >
                {(options?.positions ?? []).map((p) => (
                  <option key={p} value={p}>
                    {p}
                  </option>
                ))}
                {config?.position && !(options?.positions ?? []).includes(config.position) && (
                  <option value={config.position}>{config.position}</option>
                )}
                <option value="__custom__">自定义...</option>
              </select>
              <button
                type="button"
                onClick={() => setEditingPos(true)}
                title="自定义岗位"
                className="p-2 rounded-lg text-text-muted hover:text-accent-blue hover:bg-bg-tertiary/50 transition-colors"
              >
                <Pencil className="w-3.5 h-3.5" />
              </button>
            </div>
          )}
        </section>

        {/* ── 岗位 JD（会话级，非配置） ──
            入口常驻：面试结束后要清空的是内容（后端 stop 时清 + 广播），
            不是整块藏起来，否则下一场想补粘 JD 会找不到输入框。 */}
        <section>
          <label className="flex items-center gap-1.5 text-[10px] font-semibold tracking-wider text-text-muted uppercase mb-1.5">
            <FileText className="w-3 h-3" />
            岗位 JD
            <span className="ml-0.5 normal-case tracking-normal font-normal text-text-muted/70">
              仅本场 · 只作参考
            </span>
          </label>
          <textarea
            value={jdText}
            onChange={(e) => handleJdChange(e.target.value)}
            placeholder="粘贴本场 JD（岗位职责、技术栈）。题干和简历优先，不会因此编造经历…"
            rows={3}
            spellCheck={false}
            className="w-full resize-y bg-bg-tertiary/60 text-text-primary text-xs rounded-lg px-2.5 py-2 border border-bg-hover/50 focus:outline-none focus:border-accent-blue/60 transition-colors placeholder:text-text-muted/60 leading-relaxed"
          />
          <div className="flex items-center justify-between mt-1 text-[10px] text-text-muted/80">
            <span className="truncate min-w-0 flex-1 mr-2" title={jdStatusHint}>
              {jdStatusHint}
            </span>
            <span className="flex items-center gap-2 flex-shrink-0 ml-2">
              <button
                type="button"
                onClick={() => setJdHistoryOpen((v) => !v)}
                className="text-accent-blue hover:text-accent-blue/80 transition-colors"
              >
                {jdHistoryOpen ? '收起历史' : '历史 JD'}
              </button>
              <span className="tabular-nums">{jdText.length} 字</span>
            </span>
          </div>

          {jdHistoryOpen && (
            <div className="mt-1.5 space-y-1 max-h-32 overflow-y-auto">
              {jdHistory.length === 0 ? (
                <div className="text-[10px] text-text-muted py-1">
                  {jdHistoryLoaded ? '还没有记录：结束一场面试后自动留档' : '读取中…'}
                </div>
              ) : (
                jdHistory.map((item) => (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => {
                      handleJdChange(item.content)
                      setJdHistoryOpen(false)
                    }}
                    title={item.content.slice(0, 300)}
                    className="w-full text-left rounded-md px-2 py-1.5 bg-bg-tertiary/40 hover:bg-bg-tertiary/70 border border-transparent hover:border-accent-blue/30 transition-colors"
                  >
                    <div className="text-[10.5px] font-medium text-text-secondary truncate">
                      {item.title}
                    </div>
                    <div className="text-[9.5px] text-text-muted tabular-nums">
                      {item.chars} 字{item.use_count > 1 ? ` · 用过 ${item.use_count} 次` : ''}
                    </div>
                  </button>
                ))
              )}
            </div>
          )}
        </section>

        {/* ── 语言 ── */}
        <section>
          <label className="flex items-center gap-1.5 text-[10px] font-semibold tracking-wider text-text-muted uppercase mb-1.5">
            <Languages className="w-3 h-3" />
            目标语言
          </label>
          {editingLang ? (
            <InlineValueEditor
              initial={config?.language ?? ''}
              placeholder="输入自定义语言"
              onCommit={(v) => void handleLang(v)}
              onCancel={() => setEditingLang(false)}
            />
          ) : (
            <div className="flex items-center gap-1.5">
              <select
                value={config?.language ?? ''}
                onChange={(e) => {
                  if (e.target.value === '__custom__') {
                    setEditingLang(true)
                  } else void handleLang(e.target.value)
                }}
                className="flex-1 bg-bg-tertiary/60 text-text-primary text-xs rounded-lg px-2.5 py-2 border border-bg-hover/50 focus:outline-none focus:border-accent-blue/60 transition-colors"
              >
                {(options?.languages ?? []).map((l) => (
                  <option key={l} value={l}>
                    {l}
                  </option>
                ))}
                {config?.language && !(options?.languages ?? []).includes(config.language) && (
                  <option value={config.language}>{config.language}</option>
                )}
                <option value="__custom__">自定义...</option>
              </select>
              <button
                type="button"
                onClick={() => setEditingLang(true)}
                title="自定义语言"
                className="p-2 rounded-lg text-text-muted hover:text-accent-blue hover:bg-bg-tertiary/50 transition-colors"
              >
                <Pencil className="w-3.5 h-3.5" />
              </button>
            </div>
          )}
        </section>


        {/* ── Token 用量 ── */}
        <section className="rounded-xl border border-bg-hover/40 bg-bg-tertiary/25 p-3">
          <div className="flex items-center justify-between mb-2">
            <div className="flex items-center gap-1.5 text-[10px] font-semibold tracking-wider text-text-muted uppercase">
              <Coins className="w-3 h-3" />
              Token 用量
            </div>
            <span className="text-[11px] font-mono font-medium text-accent-blue tabular-nums">
              {formatTokens(tokenUsage.total)}
            </span>
          </div>
          {tokenUsage.total > 0 ? (
            <>
              <div className="grid grid-cols-2 gap-2 text-[10.5px]">
                <div className="flex items-center justify-between rounded-md bg-bg-secondary/40 px-2 py-1">
                  <span className="text-text-muted">Prompt</span>
                  <span className="font-mono tabular-nums text-text-secondary">
                    {formatTokens(tokenUsage.prompt)}
                  </span>
                </div>
                <div className="flex items-center justify-between rounded-md bg-bg-secondary/40 px-2 py-1">
                  <span className="text-text-muted">Completion</span>
                  <span className="font-mono tabular-nums text-text-secondary">
                    {formatTokens(tokenUsage.completion)}
                  </span>
                </div>
              </div>
              {tokenByModel.length > 0 && (
                <div className="mt-2 space-y-1">
                  {tokenByModel.map(([name, v]) => (
                    <div
                      key={name}
                      className="flex items-center justify-between text-[10.5px] px-1"
                    >
                      <span className="truncate text-text-muted" title={name}>
                        {name}
                      </span>
                      <span className="font-mono tabular-nums text-text-secondary flex-shrink-0 ml-2">
                        P {formatTokens(v.prompt)} · C {formatTokens(v.completion)}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </>
          ) : (
            <div className="text-[10.5px] text-text-muted py-1">本次会话尚未消耗 Token</div>
          )}
        </section>
      </div>

      {/* 底部跳转入口 */}
      <div className="px-3.5 py-2 border-t border-bg-tertiary/40 flex items-center justify-between bg-bg-tertiary/20">
        <span className="text-[10px] text-text-muted">需要 VAD / 并发 / 模型参数?</span>
        <button
          type="button"
          onClick={() => {
            useInterviewStore.getState().openConfigDrawer()
            onClose()
          }}
          className="inline-flex items-center gap-1 text-[10.5px] font-medium text-accent-blue hover:text-accent-blue/80 transition-colors"
        >
          高级参数
          <ChevronDown className="w-3 h-3 -rotate-90" />
        </button>
      </div>
    </div>
  )
}
