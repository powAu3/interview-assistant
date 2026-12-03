import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { CSSProperties } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import { useInterviewWS } from '@/hooks/useInterviewWS'
import { applyStoredColorSchemeToDocument, COLOR_SCHEME_STORAGE_KEY } from '@/lib/colorScheme'
import { api, getErrorMessage } from '@/lib/api'
import {
  isInterviewOverlayStorageKey,
  warnInterviewOverlaySyncIssue,
} from '@/lib/interviewOverlay'
import { getShortcutDisplay } from '@/lib/shortcuts'
import { useInterviewStore } from '@/stores/configStore'
import { useShortcutsStore } from '@/stores/shortcutsStore'
import { useUiPrefsStore } from '@/stores/uiPrefsStore'

type FocusTabPane = {
  key: string
  label: string
  content: string
  isGenerating?: boolean
}

type VisionVerifyState = {
  verdict: 'PASS' | 'FAIL' | 'UNKNOWN'
  reason: string
}

const FOCUS_TAB_CACHE_LIMIT = 20
const FOCUS_TEXT_COLOR = '#263241'

const OVERLAY_MARKDOWN_COMPONENTS: Components = {
  a({ children }) {
    return <span>{children}</span>
  },
  pre({ children }) {
    return <pre className="ov-code-block">{children}</pre>
  },
  code({ className, children }) {
    return <code className={className ? `ov-code ${className}` : 'ov-code'}>{children}</code>
  },
}

export default function InterviewOverlay() {
  const qaPairs = useInterviewStore((s) => s.qaPairs)
  const streamingIds = useInterviewStore((s) => s.streamingIds)
  const isRecording = useInterviewStore((s) => s.isRecording)
  const clearSession = useInterviewStore((s) => s.clearSession)
  const setToastMessage = useInterviewStore((s) => s.setToastMessage)
  const config = useInterviewStore((s) => s.config)
  const setConfig = useInterviewStore((s) => s.setConfig)
  const shortcuts = useShortcutsStore((s) => s.shortcuts)
  const setShortcuts = useShortcutsStore((s) => s.setShortcuts)
  const isExamMode = config?.written_exam_mode === true
  const enabled = useUiPrefsStore((s) => s.interviewOverlayEnabled)
  const opacity = useUiPrefsStore((s) => s.interviewOverlayOpacity)
  const fontSize = useUiPrefsStore((s) => s.interviewOverlayFontSize)
  const fontColor = useUiPrefsStore((s) => s.interviewOverlayFontColor)
  const overlayMode = useUiPrefsStore((s) => s.interviewOverlayMode)
  const maxLines = useUiPrefsStore((s) => s.interviewOverlayMaxLines)
  const overlayPromptMaxWidth = useUiPrefsStore((s) => s.interviewOverlayPromptMaxWidth)
  const overlayPromptAutoFollow = useUiPrefsStore((s) => s.interviewOverlayPromptAutoFollow)
  const overlayVisible = useUiPrefsStore((s) => s.interviewOverlayVisible)
  const syncPrefs = useUiPrefsStore((s) => s.syncInterviewOverlayPrefs)
  const applyState = useUiPrefsStore((s) => s.applyInterviewOverlayState)
  const hasOverlayVisibilityIpc = Boolean(window.electronAPI?.getOverlayState || window.electronAPI?.onOverlayState)
  useInterviewWS(enabled && (overlayVisible || !hasOverlayVisibilityIpc))
  const [activeFocusTabsByQaId, setActiveFocusTabsByQaId] = useState<Record<string, string>>({})
  const [busyAction, setBusyAction] = useState<string | null>(null)
  const [reviewQaId, setReviewQaId] = useState<string | null>(null)
  const [liveFocusQaId, setLiveFocusQaId] = useState<string | null>(null)
  const busyActionRef = useRef<string | null>(null)
  const pinnedFocusTabsByQaIdRef = useRef<Record<string, boolean>>({})

  // The overlay is a standalone entry point (it does not mount App's
  // useAppBootstrap hook), so it must hydrate config itself. Without this,
  // a second Electron window stays in interview mode even while the main
  // window has switched to written-exam mode.
  useEffect(() => {
    let active = true
    api.getConfig()
      .then((nextConfig) => {
        if (active) setConfig(nextConfig)
      })
      .catch(() => {})
    return () => {
      active = false
    }
  }, [setConfig])

  const latestQa = useMemo(() => {
    if (streamingIds.length > 0) {
      const currentId = streamingIds[streamingIds.length - 1]
      const active = qaPairs.find((item) => item.id === currentId)
      if (active) return active
    }
    return qaPairs[qaPairs.length - 1] ?? null
  }, [qaPairs, streamingIds])
  const liveFocusQa = useMemo(
    () => (liveFocusQaId ? qaPairs.find((item) => item.id === liveFocusQaId) : null),
    [liveFocusQaId, qaPairs],
  )
  const displayedQa = useMemo(
    () => (reviewQaId ? qaPairs.find((item) => item.id === reviewQaId) : null) ?? liveFocusQa ?? latestQa,
    [latestQa, liveFocusQa, qaPairs, reviewQaId],
  )
  const displayedQaIndex = displayedQa ? qaPairs.findIndex((item) => item.id === displayedQa.id) : -1
  const isReviewingHistory = Boolean(reviewQaId && displayedQa)

  const answerText =
    displayedQa?.status === 'cancelled'
      ? '上一条回答已取消'
      : displayedQa?.status === 'error'
        ? `保存失败: ${displayedQa.errorMessage || '未知原因'}`
        : displayedQa?.answer?.trim() || (displayedQa ? (displayedQa.isThinking ? '思考中…' : '正在组织回答…') : '')
  const activeVisionVerify =
    displayedQa?.status !== 'cancelled' && displayedQa?.status !== 'error'
      ? displayedQa?.visionVerify
      : undefined
  const activeVisionVerifyKey = activeVisionVerify
    ? `${activeVisionVerify.verdict}:${activeVisionVerify.reason}`
    : ''
  const isStreaming = displayedQa ? streamingIds.includes(displayedQa.id) : false
  const hasContent = Boolean(displayedQa)
  const liveGeneratingQa = useMemo(
    () => qaPairs.find((item) => item.id !== displayedQa?.id && streamingIds.includes(item.id)) ?? null,
    [displayedQa?.id, qaPairs, streamingIds],
  )
  const focusTabs = useMemo(
    () => buildFocusTabs(answerText, displayedQa?.question ?? '', isStreaming),
    [answerText, displayedQa?.question, isStreaming],
  )
  const displayedQaKey = displayedQa?.id ?? '__empty__'
  const retainedFocusQaIds = useMemo(
    () => getRetainedFocusQaIds(qaPairs.map((item) => item.id), displayedQa?.id ?? null, streamingIds),
    [displayedQa?.id, qaPairs, streamingIds],
  )
  const activeFocusTab = activeFocusTabsByQaId[displayedQaKey] ?? focusTabs[0]?.key ?? 'answer'
  const activeSection = focusTabs.find((tab) => tab.key === activeFocusTab) ?? focusTabs[0]

  const overlayAnswerSlice = useMemo(() => sliceMaxLines(answerText, maxLines), [answerText, maxLines])

  const answerScrollRef = useRef<HTMLDivElement | null>(null)
  const answerAutoFollowRef = useRef(true)
  // 流式期间的宽度棘轮：见 measureAndResize 中的注释
  const streamingWidthRef = useRef(0)
  // resize IPC 去重与失败重试：见 measureAndResize 中的注释
  const lastResizePayloadRef = useRef<{ width: number; height: number; promptMaxWidth: number } | null>(null)
  const resizeRetryTimerRef = useRef(0)
  // 量测代际令牌：每次量测 effect 重跑就换代，字体就绪/沉降回调等异步尾巴
  // 只能写回自己那一代的结果（切题晚到的回调用旧尺寸覆盖新窗口，审查 P2-5）
  const measureGenerationRef = useRef(0)
  // resize 终态：ok:false 代表窗口已销毁，再发 IPC 没有意义（审查 P2-6）
  const overlayResizeTerminalRef = useRef(false)
  // QA/模式代际：宽度棘轮只在真正换题（或换模式）时释放，且必须在量测之前释放
  // （审查 P2-2）。原来挂在 passive effect 上的复位会在量测之后才跑，慢一帧。
  const measuredSliceRef = useRef(`${displayedQaKey}:${overlayMode}`)
  // QA 代际：切题时滚动归零，并压掉紧随其后那一次「跟随到底」（审查 P2-3）
  const scrollQaKeyRef = useRef(displayedQaKey)
  const autoFollowPauseQaRef = useRef<string | null>(null)
  // 窗口可见性跳变用于解除 resize 终态（窗口重建后允许重新自适应）
  const overlayVisibleRef = useRef(overlayVisible)
  // 量测合并：同一帧内多次 flush 只量一次，且永远执行最新那次量测（审查 P1-1）
  const measureRafRef = useRef(0)
  const measureTaskRef = useRef<(() => void) | null>(null)
  // 是否已经同步量过首次尺寸（首次同步、之后合并到 rAF）
  const hasMeasuredRef = useRef(false)
  const updateAnswerAutoFollow = useCallback(() => {
    if (overlayMode === 'prompt' && !overlayPromptAutoFollow) {
      answerAutoFollowRef.current = false
      return
    }
    const el = answerScrollRef.current
    if (!el) return
    answerAutoFollowRef.current = el.scrollHeight - el.scrollTop - el.clientHeight <= 28
  }, [overlayMode, overlayPromptAutoFollow])

  // 提词窗是 focusable:false 的置顶浮窗：鼠标悬停在窗口的透明 padding 区、
  // 或窗口尚未被点击激活时，Chromium 不会把滚轮交给 .ov-answer，表现为
  // "悬浮着滚不动，必须先点一下"。这里在下一帧检查原生滚动是否生效，
  // 没生效就自己补一次 scrollTop（已滚过则跳过，避免双倍滚动）。
  const wheelFallbackRafRef = useRef(0)
  // 同一帧内的多个 wheel 必须累加：旧实现 cancelAnimationFrame 后只保留最后一个
  // delta，快速滚动会整段丢位移（审查 P2-4）
  const wheelPendingDeltaRef = useRef(0)
  const wheelAnchorRef = useRef<{ el: HTMLDivElement; top: number } | null>(null)
  const handleOverlayWheel = useCallback(
    (event: React.WheelEvent<HTMLDivElement>) => {
      const el = answerScrollRef.current
      if (!el || el.scrollHeight - el.clientHeight < 2) return
      const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? el.clientHeight : 1
      const delta = event.deltaY * unit
      if (!delta) return
      // 锚点只在一次 rAF 的第一个 wheel 上记录，后续 wheel 只累加位移
      const anchor = wheelAnchorRef.current
      if (!anchor || anchor.el !== el) {
        wheelAnchorRef.current = { el, top: el.scrollTop }
      }
      wheelPendingDeltaRef.current += delta
      if (wheelFallbackRafRef.current) return
      wheelFallbackRafRef.current = window.requestAnimationFrame(() => {
        wheelFallbackRafRef.current = 0
        const pending = wheelPendingDeltaRef.current
        const currentAnchor = wheelAnchorRef.current
        wheelPendingDeltaRef.current = 0
        wheelAnchorRef.current = null
        if (!currentAnchor || !pending) return
        const target = currentAnchor.el
        if (!target.isConnected) return
        // 原生滚动已经吃掉的位移要从待补里扣掉，否则双倍滚动。
        // 只扣「与滚轮同方向」的部分，且不超过本次待补量：同一帧里别的来源
        // （自动跟随滚到底、键盘滚动）也会改 scrollTop，把它算成「原生已滚」
        // 会出现反向补偿——向上滚反而被拉回去，甚至跳到顶部。
        const nativeDelta = target.scrollTop - currentAnchor.top
        const handled = pending > 0
          ? Math.min(Math.max(nativeDelta, 0), pending)
          : Math.max(Math.min(nativeDelta, 0), pending)
        const unhandled = pending - handled
        if (Math.abs(unhandled) < 1) {
          if (Math.abs(nativeDelta) > 0.5) updateAnswerAutoFollow()
          return
        }
        const maxTop = Math.max(0, target.scrollHeight - target.clientHeight)
        target.scrollTop = Math.max(0, Math.min(maxTop, target.scrollTop + unhandled))
        updateAnswerAutoFollow()
      })
    },
    [updateAnswerAutoFollow],
  )

  useEffect(() => () => {
    if (wheelFallbackRafRef.current) {
      window.cancelAnimationFrame(wheelFallbackRafRef.current)
      wheelFallbackRafRef.current = 0
    }
    wheelPendingDeltaRef.current = 0
    wheelAnchorRef.current = null
  }, [])

  useEffect(() => {
    answerAutoFollowRef.current = overlayMode !== 'prompt' || overlayPromptAutoFollow
    // 宽度棘轮不在这里重置：它在 useLayoutEffect 里量测，本 effect 是 passive 的，
    // 先量后重置会让上一题的宽度沿用过来。棘轮改在量测 effect 内部按 QA/模式代际释放。
  }, [displayedQaKey, overlayMode, activeFocusTab, overlayPromptAutoFollow])

  useLayoutEffect(() => {
    // 切题：滚动位置归零。并发双流时 isStreaming 恒为 true，若不清零，
    // 换到较长的新答案会直接落在中段/底部（审查 P2-3）。
    if (scrollQaKeyRef.current === displayedQaKey) return
    scrollQaKeyRef.current = displayedQaKey
    const el = answerScrollRef.current
    if (el) el.scrollTop = 0
    // 同一次提交里「跟随到底」的 effect 也会跑：压掉这一次，
    // 后续新 chunk 到达时再按 autoFollow 的设置恢复跟随。
    autoFollowPauseQaRef.current = displayedQaKey
  }, [displayedQaKey])

  useLayoutEffect(() => {
    // 切题当帧不抢滚到底，把位置留在顶部
    if (autoFollowPauseQaRef.current === displayedQaKey) {
      autoFollowPauseQaRef.current = null
      return
    }
    autoFollowPauseQaRef.current = null
    if (!isStreaming) return
    if (overlayMode === 'prompt' && !overlayPromptAutoFollow) return
    const el = answerScrollRef.current
    if (!el) return
    if (!answerAutoFollowRef.current) return
    el.scrollTop = el.scrollHeight
  }, [answerText, activeFocusTab, displayedQaKey, isStreaming, overlayMode, overlayPromptAutoFollow])

  useLayoutEffect(() => {
    // 窗口从隐藏切回可见视为重建：解除 resize 终态并丢弃旧缓存，允许重新自适应。
    // 必须是 layout effect 且排在下面的量测 effect 之前：同一次提交里量测会写入
    // 新 payload，passive 地清缓存会把刚写入的那份丢掉、多发一轮 IPC。
    // 用初值比较而非无条件重置，避免挂载后把首次量测刚写入的 payload 清掉。
    if (overlayVisibleRef.current === overlayVisible) return
    overlayVisibleRef.current = overlayVisible
    if (!overlayVisible) return
    overlayResizeTerminalRef.current = false
    lastResizePayloadRef.current = null
  }, [overlayVisible])

  useLayoutEffect(() => {
    // 切题/换模式：先释放宽度棘轮，再进入量测。量测本身延后到下一帧，重置必须在这里
    // 同步完成，否则上一题流式期间撑出的宽度会先套到新题上再回缩（审查 P2-2）。
    const sliceKey = `${displayedQaKey}:${overlayMode}`
    if (measuredSliceRef.current !== sliceKey) {
      measuredSliceRef.current = sliceKey
      streamingWidthRef.current = 0
    }
    if (!enabled || !overlayVisible || overlayMode !== 'prompt') return
    const el = answerScrollRef.current
    if (!el) return
    const generation = measureGenerationRef.current + 1
    measureGenerationRef.current = generation
    const isStale = () => measureGenerationRef.current !== generation
    // 宽度量外壳（width: max-content，已含 .ov-answer 的 padding），再补 .ov-root--prompt
    // 的 padding（水平 12px）+ 字形亚像素/DPI 取整安全边。
    // 高度必须量内容（.ov-answer-stack）：外壳/滚动容器受 max-height:100vh 钳制，
    // 量它们会让窗口一次只能长 ~6px。
    const measureAndResize = () => {
      // 过期代际（切题/卸载后晚到的字体就绪、沉降帧）直接丢弃
      if (isStale()) return
      // 窗口已销毁（ok:false 终态）：重建前不再量测发 IPC（审查 P2-6）
      if (overlayResizeTerminalRef.current) return
      if (!el.isConnected) return
      const shellEl = el.parentElement
      const measureWidthEl = shellEl ?? el
      const contentEl = el.querySelector<HTMLElement>('.ov-answer-stack') ?? el
      const contentWidth = Math.ceil(Math.max(
        measureWidthEl.scrollWidth,
        measureWidthEl.getBoundingClientRect().width,
      ))
      const contentHeight = Math.ceil(Math.max(
        contentEl.scrollHeight,
        contentEl.getBoundingClientRect().height,
      ))
      const widthMargin = (shellEl ? 12 : 8) + 8
      const heightMargin = 8 + 6
      const targetWidth = hasContent ? Math.min(overlayPromptMaxWidth, contentWidth + widthMargin) : overlayPromptMaxWidth
      // 流式输出期间宽度只增不减：文本换行会让 max-content 宽度在跨过换行边界时
      // 回落，逐块重测会让窗口宽度跟着高度一起来回跳（很诡异）；棘轮化后宽度单调
      // 增长至上限，生成结束后（isStreaming=false）恢复自由收缩。
      let nextWidth = Math.max(180, targetWidth)
      if (isStreaming) {
        nextWidth = Math.max(streamingWidthRef.current, nextWidth)
        streamingWidthRef.current = nextWidth
      } else {
        streamingWidthRef.current = 0
      }
      // 窗口高度 = 内容实高 + 边距（contentHeight 已 ceil）。
      // 不要按行高 floor 取整：markdown 含段间距/标题，内容高度不是行高整数倍，
      // floor 会让窗口矮于内容 → 底边切半个字。
      // 流式期间再多给一行缓冲：内容增长 → 量测 → IPC → setBounds 有延迟，
      // 新 chunk 赶在窗口 resize 生效前到达就会横切底边一行（偶发半字裁切的
      // 残留来源）；透明悬浮窗多出一行高度不可见，生成结束按精确高度沉降。
      const lineHeight = Number.parseFloat(window.getComputedStyle(el).lineHeight)
      const lineHeightPx = Number.isFinite(lineHeight) && lineHeight > 0 ? lineHeight : 0
      const streamingSlack = isStreaming ? lineHeightPx : 0
      const nextHeight = Math.max(72, Math.min(420, contentHeight + heightMargin + streamingSlack))
      // 行高整行对齐只用于"内容溢出后的滚动可视上限"：408px 不是行高整数倍时，
      // 滚动到底/自动跟随的底边会横切一行（只见下半个字）。
      // 贴合模式必须清空内联值交还 CSS——无条件写入会让 maxHeight 小于内容实高，
      // 短答案底边被裁（审查 P0-1：贴合模式 75% 高度被裁，最大 20px）。
      if (lineHeightPx > 0) {
        const viewportCap = Math.min(408, Math.max(72, window.innerHeight - 8))
        if (contentHeight + 4 > viewportCap) {
          const snappedCap = Math.max(lineHeightPx, Math.floor(viewportCap / lineHeightPx) * lineHeightPx)
          el.style.maxHeight = `${snappedCap}px`
        } else if (el.style.maxHeight) {
          el.style.maxHeight = ''
        }
      }
      const resizePayload = {
        width: nextWidth,
        height: nextHeight,
        promptMaxWidth: overlayPromptMaxWidth,
      }
      const prevPayload = lastResizePayloadRef.current
      // 用户手动拖拽只改窗口实际尺寸、不经过本量测：与上次 payload 比对实际
      // innerWidth/Height，漂移即视为缓存失效，强制重发内容尺寸自愈（否则
      // 拖小窗口后内容裁切到下一次内容变化才恢复）
      const liveSizeDrifted =
        prevPayload != null &&
        (Math.abs(window.innerWidth - prevPayload.width) > 2 ||
          Math.abs(window.innerHeight - prevPayload.height) > 2)
      // 只有尺寸签名（高度为主，宽度因棘轮单调，promptMaxWidth 随设置）真的变了
      // 才发 IPC：50ms 一个 chunk 里大量增量并不改变高度，不发就不必 setBounds
      if (
        prevPayload &&
        !liveSizeDrifted &&
        prevPayload.width === resizePayload.width &&
        prevPayload.height === resizePayload.height &&
        prevPayload.promptMaxWidth === resizePayload.promptMaxWidth
      ) {
        return // 尺寸未变：不打 IPC / 不强制落盘（对齐 fonts.ready 的节流原则）
      }
      lastResizePayloadRef.current = resizePayload
      window.electronAPI
        ?.resizeOverlayWindow?.(resizePayload)
        ?.then((res) => {
          // ok:false 是窗口级终态（窗口已销毁等），与量测代际无关：过期回调也要记，
          // 否则每个 flush 都会再打一次注定失败的 IPC（审查 P2-6）
          if (res && res.ok === false) {
            overlayResizeTerminalRef.current = true
            lastResizePayloadRef.current = null
          }
        })
        .catch(() => {
          if (isStale() || overlayResizeTerminalRef.current) return
          // 仅当这份 payload 仍是当前意图时才值得救：新一轮量测已替换缓存时，
          // 旧 IPC 的 late reject 不得用旧尺寸排重试（stale 缩回新窗口）
          if (lastResizePayloadRef.current !== resizePayload) return
          lastResizePayloadRef.current = null
          if (resizeRetryTimerRef.current) return
          resizeRetryTimerRef.current = window.setTimeout(() => {
            resizeRetryTimerRef.current = 0
            if (isStale() || overlayResizeTerminalRef.current) return
            window.electronAPI?.resizeOverlayWindow?.(resizePayload)?.catch(() => {})
          }, 120)
        })
    }
    // 量测会强制同步布局（getComputedStyle / scrollWidth / getBoundingClientRect），
    // 50ms 一个 flush 里可能多次触发本 effect：合并到单次 rAF，每帧最多量一次
    // （审查 P1-1）。只保留一个待执行帧，回调里跑「最新版本」的量测，
    // 旧闭包自然被丢弃，同时不会因为反复重排帧把量测饿死。
    // 首帧同步量一次：延后到 rAF 会让窗口先按旧尺寸显示一帧（空内容时尤其明显），
    // 而且 mount 阶段的首次量测本来就不存在「同帧多次触发」的合并问题。
    if (!hasMeasuredRef.current) {
      hasMeasuredRef.current = true
      measureAndResize()
    } else {
      measureTaskRef.current = measureAndResize
      if (!measureRafRef.current) {
        measureRafRef.current = window.requestAnimationFrame(() => {
          measureRafRef.current = 0
          const task = measureTaskRef.current
          measureTaskRef.current = null
          task?.()
        })
      }
    }
    // 生成结束后布局还会动：宽度棘轮释放引起重排、review line / verify banner
    // 的出现与消失、markdown 段落收尾——安排两次沉降量测兜住尾部变化，
    // 否则最后一次 resize 可能停在旧尺寸 → 偶发裁切。
    let settleRaf = 0
    let settleTimer = 0
    if (!isStreaming) {
      settleRaf = requestAnimationFrame(() => {
        settleRaf = requestAnimationFrame(measureAndResize)
      })
      settleTimer = window.setTimeout(measureAndResize, 250)
    }
    // 字体异步加载完成后文本会重排，旧窗口尺寸会裁切边缘——字体就绪后重测一次。
    // 字体已就绪时跳过：fonts.ready 是已 resolved 的 promise，每个 chunk 都会同步
    // 触发一次多余的 IPC + 强制落盘（审查 P2-1）。
    // 这个回调不受 effect 清理约束，用代际令牌丢弃过期调用（审查 P2-5）。
    if (document.fonts && document.fonts.status !== 'loaded') {
      document.fonts.ready
        .then(() => { if (!isStale()) measureAndResize() })
        .catch(() => {})
    }
    return () => {
      // 待执行帧属于本 effect 的那次量测：作废，避免切到非 prompt 模式后还量一次
      measureTaskRef.current = null
      if (settleRaf) cancelAnimationFrame(settleRaf)
      if (settleTimer) window.clearTimeout(settleTimer)
      // 本轮量测被下一轮取代/组件卸载：pending 的 IPC 重试必须作废，
      // 否则 stale payload 会把新窗口缩回去（重试复活裁切）
      if (resizeRetryTimerRef.current) {
        window.clearTimeout(resizeRetryTimerRef.current)
        resizeRetryTimerRef.current = 0
      }
    }
  }, [activeVisionVerifyKey, answerText, displayedQaKey, enabled, fontSize, hasContent, isStreaming, maxLines, overlayMode, overlayAnswerSlice.text, overlayPromptMaxWidth, overlayVisible, qaPairs.length])

  const refreshShortcuts = useCallback(() => {
    window.electronAPI?.getShortcuts?.()
      .then((nextShortcuts) => { setShortcuts(nextShortcuts) })
      .catch(() => {})
  }, [setShortcuts])

  useEffect(() => {
    document.documentElement.classList.add('overlay-window')
    document.body.classList.add('overlay-window')
    applyStoredColorSchemeToDocument()

    const fontHref = 'https://fonts.googleapis.com/css2?family=DM+Sans:ital,opsz,wght@0,9..40,400;0,9..40,500;0,9..40,600&family=JetBrains+Mono:wght@400;500&display=swap'
    let link = document.querySelector<HTMLLinkElement>(`link[href="${fontHref}"]`)
    if (!link) {
      link = document.createElement('link')
      link.rel = 'stylesheet'
      link.href = fontHref
      document.head.appendChild(link)
    }

    return () => {
      document.documentElement.classList.remove('overlay-window')
      document.body.classList.remove('overlay-window')
    }
  }, [])

  useEffect(() => {
    syncPrefs()
    window.electronAPI?.getOverlayState?.()
      .then((payload) => { if (payload) applyState(payload) })
      .catch((error) => { warnInterviewOverlaySyncIssue('bootstrap overlay state', error) })
    refreshShortcuts()

    const onStorage = (event: StorageEvent) => {
      if (!event.key || event.key === COLOR_SCHEME_STORAGE_KEY) applyStoredColorSchemeToDocument()
      if (!event.key || isInterviewOverlayStorageKey(event.key)) syncPrefs()
    }
    window.addEventListener('storage', onStorage)
    const removeOverlayListener = window.electronAPI?.onOverlayState?.((payload) => { applyState(payload) })
    const removeShortcutsListener = window.electronAPI?.onShortcuts?.((nextShortcuts) => { setShortcuts(nextShortcuts) })
    return () => {
      window.removeEventListener('storage', onStorage)
      removeOverlayListener?.()
      removeShortcutsListener?.()
    }
  }, [applyState, refreshShortcuts, setShortcuts, syncPrefs])

  const suppressMouseSelection = useCallback((event: React.MouseEvent<HTMLDivElement>) => {
    event.preventDefault()
    const selection = window.getSelection?.()
    if (selection && selection.rangeCount > 0) {
      selection.removeAllRanges()
    }
  }, [])

  const suppressToolbarMouseDown = useCallback((event: React.MouseEvent<HTMLElement>) => {
    event.preventDefault()
  }, [])

  const runOverlayAction = useCallback(async (action: 'screen' | 'cancel' | 'clear' | 'hide') => {
    if (busyActionRef.current) return
    busyActionRef.current = action
    setBusyAction(action)
    try {
      if (action === 'screen') {
        await api.askFromServerScreen()
        setReviewQaId(null)
        setToastMessage('已提交截图审题')
      } else if (action === 'cancel') {
        await api.cancelAsk()
        setToastMessage('已取消生成')
      } else if (action === 'clear') {
        await api.clear()
        clearSession()
        setToastMessage('已清空')
      } else {
        await window.electronAPI?.syncOverlayWindow?.({ visible: false })
      }
    } catch (error) {
      setToastMessage(getErrorMessage(error, '操作失败'))
    } finally {
      busyActionRef.current = null
      setBusyAction(null)
    }
  }, [clearSession, setToastMessage])

  useEffect(() => {
    if (reviewQaId && !qaPairs.some((item) => item.id === reviewQaId)) {
      setReviewQaId(null)
    }
  }, [qaPairs, reviewQaId])

  useEffect(() => {
    if (reviewQaId) return
    setLiveFocusQaId((current) => {
      const currentStillLive = Boolean(
        current
        && streamingIds.includes(current)
        && qaPairs.some((item) => item.id === current),
      )
      if (currentStillLive) return current
      return latestQa?.id ?? null
    })
  }, [latestQa?.id, qaPairs, reviewQaId, streamingIds])

  useEffect(() => {
    setActiveFocusTabsByQaId((current) => {
      const next = pruneFocusTabCache(current, retainedFocusQaIds)
      return next === current ? current : next
    })

    const pinnedTabs = pinnedFocusTabsByQaIdRef.current
    for (const qaId of Object.keys(pinnedTabs)) {
      if (!retainedFocusQaIds.has(qaId)) delete pinnedTabs[qaId]
    }
  }, [retainedFocusQaIds])

  useEffect(() => {
    if (!focusTabs.length) return
    if (!focusTabs.some((tab) => tab.key === activeFocusTab)) {
      pinnedFocusTabsByQaIdRef.current[displayedQaKey] = false
      setActiveFocusTabsByQaId((current) => {
        if (current[displayedQaKey] === focusTabs[0].key) return current
        return pruneFocusTabCache({ ...current, [displayedQaKey]: focusTabs[0].key }, retainedFocusQaIds)
      })
      return
    }
    if (isStreaming && !pinnedFocusTabsByQaIdRef.current[displayedQaKey]) {
      const latestGeneratingTab = [...focusTabs].reverse().find((tab) => tab.isGenerating)
      if (latestGeneratingTab && latestGeneratingTab.key !== activeFocusTab) {
        setActiveFocusTabsByQaId((current) => ({
          ...pruneFocusTabCache(current, retainedFocusQaIds),
          ...(retainedFocusQaIds.has(displayedQaKey) ? { [displayedQaKey]: latestGeneratingTab.key } : {}),
        }))
      }
    }
  }, [activeFocusTab, displayedQaKey, focusTabs, isStreaming, retainedFocusQaIds])

  const moveFocusTab = useCallback((direction: 'prev' | 'next') => {
    pinnedFocusTabsByQaIdRef.current[displayedQaKey] = true
    setActiveFocusTabsByQaId((currentTabs) => {
      if (!focusTabs.length) return currentTabs
      const current = currentTabs[displayedQaKey] ?? focusTabs[0]?.key ?? 'answer'
      const currentIndex = Math.max(0, focusTabs.findIndex((tab) => tab.key === current))
      const delta = direction === 'next' ? 1 : -1
      const nextIndex = (currentIndex + delta + focusTabs.length) % focusTabs.length
      const nextKey = focusTabs[nextIndex]?.key ?? current
      return pruneFocusTabCache({ ...currentTabs, [displayedQaKey]: nextKey }, retainedFocusQaIds)
    })
  }, [displayedQaKey, focusTabs, retainedFocusQaIds])

  const moveOverlayQuestion = useCallback((direction: 'prev' | 'next') => {
    if (qaPairs.length < 2) return
    // Functional update so rapid successive next/prev (one act / one key-repeat
    // burst) advances from the latest pin, not a stale closure.
    setReviewQaId((currentReviewId) => {
      const baseId = currentReviewId ?? displayedQa?.id ?? latestQa?.id ?? qaPairs[qaPairs.length - 1]?.id
      const currentIndex = Math.max(0, qaPairs.findIndex((item) => item.id === baseId))
      const delta = direction === 'next' ? 1 : -1
      const nextIndex = Math.max(0, Math.min(qaPairs.length - 1, currentIndex + delta))
      const nextId = qaPairs[nextIndex]?.id ?? baseId
      // Clear pin when landing on the true latest so live auto-follow resumes.
      // Also retarget liveFocus: an older still-streaming liveFocus would otherwise
      // keep currentStillLive and snap the view away from the latest item.
      const latestId = latestQa?.id ?? qaPairs[qaPairs.length - 1]?.id
      if (nextId === latestId) {
        queueMicrotask(() => {
          setLiveFocusQaId(latestId ?? null)
        })
        return null
      }
      return nextId
    })
  }, [displayedQa?.id, latestQa?.id, qaPairs])

  useEffect(() => {
    return window.electronAPI?.onFocusTabCommand?.((direction) => { moveFocusTab(direction) })
  }, [moveFocusTab])

  useEffect(() => {
    return window.electronAPI?.onOverlayQuestionCommand?.((direction) => { moveOverlayQuestion(direction) })
  }, [moveOverlayQuestion])

  if (!enabled) {
    return <div className="h-screen w-screen bg-transparent" />
  }

  const answerFontSize = Math.max(12, fontSize)
  const shellClass = `ov-shell ${overlayMode === 'focus' ? 'ov-shell--focus' : overlayMode === 'prompt' ? 'ov-shell--nobg' : 'ov-shell--bg'}`
  const focusSurfaceAlpha = Math.max(0.1, Math.min(0.95, opacity))
  const focusShellStyle = {
    '--ov-focus-bg-alpha': String(focusSurfaceAlpha),
    '--ov-focus-toolbar-alpha': String(Math.max(0.08, Math.min(0.42, focusSurfaceAlpha * 0.48))),
    '--ov-focus-tabs-alpha': String(Math.max(0.12, Math.min(0.58, focusSurfaceAlpha * 0.7))),
    '--ov-focus-key-alpha': String(Math.max(0.2, Math.min(0.76, focusSurfaceAlpha * 0.86))),
  } as CSSProperties
  const promptShellStyle = {
    opacity,
    color: fontColor,
    // 与自适应量宽的 margin（root padding 12 + 安全边 8）对齐，避免触顶时右侧被窗口裁剪
    '--ov-prompt-max-width': `${Math.max(164, overlayPromptMaxWidth - 20)}px`,
  } as CSSProperties
  // JD 只在「会场设置」里维护：浮窗是只读的答题区，没有打字的场景，
  // 放在这里只会挡住答案/被误触，反而干扰。
  const focusTools = [
    { key: 'screen' as const, label: '截图审题', shortcut: shortcuts.askFromServerScreen?.key },
    { key: 'cancel' as const, label: '取消生成', shortcut: shortcuts.cancelAnswer?.key },
    { key: 'clear' as const, label: '清空重来', shortcut: shortcuts.hardClearSession?.key },
    { key: 'hide' as const, label: '隐藏面板', shortcut: shortcuts.toggleInterviewOverlay?.key },
  ]

  const renderedAnswer = hasContent ? (
    <div className="ov-answer-stack">
      {displayedQa && qaPairs.length > 1 && (
        <div className="ov-review-line">
          {isReviewingHistory ? '回看' : '当前'} {displayedQaIndex + 1}/{qaPairs.length} · {displayedQa.question}
        </div>
      )}
      {activeVisionVerify && <OverlayVisionVerify verify={activeVisionVerify} />}
      <OverlayMarkdown content={overlayAnswerSlice.text} />
      {isStreaming && <span className="ov-caret" />}
    </div>
  ) : (
    <span className="ov-standby-hint" style={{ fontSize: `${answerFontSize}px` }}>
      {isRecording ? (isExamMode ? '笔试中…' : '正在聆听…') : (isExamMode ? '点击开始笔试' : '等待面试开始')}
    </span>
  )

  if (overlayMode === 'focus') {
    return (
      <div className="ov-root ov-root--focus" onWheel={handleOverlayWheel}>
        <div className={shellClass} style={focusShellStyle} onMouseDown={suppressMouseSelection}>
          <div className="ov-grip" aria-hidden />
          <div className="ov-focus-toolbar" aria-label="专注面板工具">
            {focusTools.map((tool) => (
              <button
                key={tool.key}
                type="button"
                disabled={Boolean(busyAction)}
                className={`ov-focus-tool ${busyAction === tool.key ? 'ov-focus-tool--busy' : ''}`}
                onMouseDown={suppressToolbarMouseDown}
                onClick={() => runOverlayAction(tool.key)}
              >
                <span>{busyAction === tool.key ? '处理中…' : tool.label}</span>
                {tool.shortcut && <kbd>{getShortcutDisplay(tool.shortcut)}</kbd>}
              </button>
            ))}
          </div>

          <div className="ov-focus-tabs" aria-label="答案分区">
            {focusTabs.map((tab) => (
              <button
                key={tab.key}
                type="button"
                className={`ov-focus-tab ${tab.key === activeFocusTab ? 'ov-focus-tab--active' : ''} ${tab.isGenerating ? 'ov-focus-tab--forming' : ''}`}
                aria-pressed={tab.key === activeFocusTab}
                onMouseDown={suppressToolbarMouseDown}
                onClick={() => {
                  pinnedFocusTabsByQaIdRef.current[displayedQaKey] = true
                  setActiveFocusTabsByQaId((current) => (
                    pruneFocusTabCache({ ...current, [displayedQaKey]: tab.key }, retainedFocusQaIds)
                  ))
                }}
              >
                {tab.label}
              </button>
            ))}
            <span className="ov-focus-tab-keys" aria-hidden>
              <span>切换分区</span>
              <kbd>{getShortcutDisplay(shortcuts.focusPrevTab?.key ?? 'CommandOrControl+Left')}</kbd>
              <kbd>{getShortcutDisplay(shortcuts.focusNextTab?.key ?? 'CommandOrControl+Right')}</kbd>
            </span>
          </div>
          {displayedQa && (
            <div className="ov-focus-question-strip" aria-label="题目导航">
              <span>{isReviewingHistory ? '回看' : '当前'} {displayedQaIndex + 1}/{qaPairs.length || 1}</span>
              <strong>{displayedQa.question}</strong>
              {liveGeneratingQa && (
                <span className="ov-focus-live-hint" title={liveGeneratingQa.question}>
                  新答案生成中
                </span>
              )}
              <span aria-hidden>
                <span className="ov-focus-key-label">切换题目</span>
                <kbd>{getShortcutDisplay(shortcuts.overlayPrevQuestion?.key ?? 'CommandOrControl+Up')}</kbd>
                <kbd>{getShortcutDisplay(shortcuts.overlayNextQuestion?.key ?? 'CommandOrControl+Down')}</kbd>
              </span>
            </div>
          )}

          <div
            ref={answerScrollRef}
            className="ov-focus-content"
            style={{ fontSize: `${answerFontSize}px`, color: FOCUS_TEXT_COLOR }}
            onScroll={updateAnswerAutoFollow}
          >
            {hasContent ? (
              <div className="ov-focus-active-pane" key={`${displayedQaKey}:${activeSection.key}`}>
                {activeVisionVerify && <OverlayVisionVerify verify={activeVisionVerify} />}
                <FocusSection
                  title={activeSection.label}
                  section={sliceMaxLines(activeSection.content, maxLines)}
                  muted={!activeSection.content.trim()}
                  emptyHint={activeSection.isGenerating ? '正在生成这个分区…' : '当前回答还没有拆出这个分区。'}
                />
                {isStreaming && <span className="ov-caret" />}
              </div>
            ) : (
              <span className="ov-standby-hint" style={{ fontSize: `${answerFontSize}px` }}>
                {isRecording ? (isExamMode ? '笔试中…' : '正在聆听…') : (isExamMode ? '点击开始笔试' : '等待面试开始')}
              </span>
            )}
          </div>
        </div>
      </div>
    )
  }

  return (
    <div
      className={`ov-root ${overlayMode === 'prompt' ? 'ov-root--prompt' : ''}`}
      onWheel={overlayMode === 'prompt' ? handleOverlayWheel : undefined}
    >
      <div className={shellClass} style={overlayMode === 'prompt' ? promptShellStyle : { opacity, color: fontColor }}>
        <div className="ov-grip" aria-hidden />

        <div
          ref={answerScrollRef}
          className="ov-content ov-answer"
          style={{ fontSize: `${answerFontSize}px` }}
          onMouseDown={suppressMouseSelection}
          onScroll={updateAnswerAutoFollow}
        >
          {renderedAnswer}
        </div>
      </div>
    </div>
  )
}

function getRetainedFocusQaIds(qaIds: string[], displayedQaId: string | null, streamingQaIds: string[]) {
  const liveQaIds = new Set(qaIds)
  const retained: string[] = []
  const seen = new Set<string>()
  const add = (qaId: string | null | undefined) => {
    if (!qaId || seen.has(qaId) || !liveQaIds.has(qaId) || retained.length >= FOCUS_TAB_CACHE_LIMIT) return
    seen.add(qaId)
    retained.push(qaId)
  }

  add(displayedQaId)
  for (let i = streamingQaIds.length - 1; i >= 0 && retained.length < FOCUS_TAB_CACHE_LIMIT; i -= 1) {
    add(streamingQaIds[i])
  }
  for (let i = qaIds.length - 1; i >= 0 && retained.length < FOCUS_TAB_CACHE_LIMIT; i -= 1) {
    add(qaIds[i])
  }
  return seen
}

function pruneFocusTabCache<T>(cache: Record<string, T>, retainedQaIds: Set<string>) {
  let changed = false
  const next: Record<string, T> = {}
  for (const [qaId, value] of Object.entries(cache)) {
    if (retainedQaIds.has(qaId)) {
      next[qaId] = value
    } else {
      changed = true
    }
  }
  return changed ? next : cache
}

function sliceMaxLines(text: string, maxLines: number): { text: string; omitted: boolean } {
  if (maxLines <= 0) return { text, omitted: false }
  const lines = text.split('\n')
  if (lines.length <= maxLines) return { text, omitted: false }
  const start = Math.max(0, lines.length - maxLines)
  const tail = lines.slice(start)
  const openFence = getOpenMarkdownFenceAt(lines.slice(0, start))
  if (openFence) tail.unshift(openFence)
  return { text: tail.join('\n'), omitted: true }
}

function getOpenMarkdownFenceAt(lines: string[]) {
  let openFence = ''
  let openFenceMarker = ''
  for (const line of lines) {
    const fence = parseMarkdownFenceLine(line)
    if (!fence) continue
    const marker = fence.marker
    if (!openFence) {
      openFence = fence.opener
      openFenceMarker = marker
    } else if (isClosingMarkdownFence(marker, openFenceMarker)) {
      openFence = ''
      openFenceMarker = ''
    }
  }
  return openFence
}

function parseMarkdownFenceLine(line: string): { marker: string; opener: string } | null {
  const match = line.match(/^\s{0,3}(```+|~~~+)(.*)$/)
  if (!match) return null
  return {
    marker: match[1],
    opener: `${match[1]}${match[2] ?? ''}`.trimEnd(),
  }
}

function isClosingMarkdownFence(marker: string, openMarker: string) {
  return marker[0] === openMarker[0] && marker.length >= openMarker.length
}

function buildFocusTabs(answerText: string, question: string, isStreaming: boolean): FocusTabPane[] {
  const sections = parseMarkdownFocusSections(answerText)
  if (sections.length) {
    return sections.map((section, index) => ({
      key: `section-${index}`,
      label: section.label,
      content: section.content,
      isGenerating: isStreaming && index === sections.length - 1,
    }))
  }

  const body = answerText.trim()
  if (body) {
    return [{
      key: 'answer',
      label: isStreaming ? '生成中' : '回答',
      content: body,
      isGenerating: isStreaming,
    }]
  }

  const questionText = question.trim()
  if (questionText) {
    return [{
      key: 'question',
      label: '问题',
      content: questionText,
      isGenerating: isStreaming,
    }]
  }

  return [{
    key: 'waiting',
    label: isStreaming ? '生成中' : '等待',
    content: isStreaming ? '正在生成答案结构…' : '等待新的回答…',
    isGenerating: isStreaming,
  }]
}

function parseMarkdownFocusSections(answerText: string): Array<{ label: string; content: string }> {
  const sections: Array<{ label: string; content: string }> = []
  let current: { label: string; content: string } | null = null
  let codeFenceMarker = ''
  let preamble = ''

  for (const rawLine of answerText.split('\n')) {
    const line = rawLine.trimEnd()
    const fence = parseMarkdownFenceLine(line)
    if (fence) {
      if (!codeFenceMarker) {
        codeFenceMarker = fence.marker
      } else if (isClosingMarkdownFence(fence.marker, codeFenceMarker)) {
        codeFenceMarker = ''
      }
      if (current) {
        current.content = appendFocusLine(current.content, rawLine)
      } else {
        preamble = appendFocusLine(preamble, rawLine)
      }
      continue
    }

    const label = codeFenceMarker ? null : getFocusHeadingLabel(line)
    if (label) {
      current = { label, content: '' }
      sections.push(current)
      continue
    }

    if (current) {
      current.content = appendFocusLine(current.content, rawLine)
    } else {
      preamble = appendFocusLine(preamble, rawLine)
    }
  }

  const cleanPreamble = preamble.trim()
  const withPreamble = cleanPreamble ? [{ label: getOpeningTabLabel(cleanPreamble), content: cleanPreamble }, ...sections] : sections

  return withPreamble
    .map((tab) => ({ ...tab, content: tab.content.trim() }))
    .filter((tab) => tab.label)
}

function getOpeningTabLabel(text: string) {
  if (/```|class\s+\w+|def\s+\w+|function\s+\w+|SELECT\s+/i.test(text)) return '代码'
  if (/[。！？.!?]\s*$/.test(text) && text.length <= 90) return '结论'
  return '概览'
}

function getFocusHeadingLabel(line: string) {
  const markdown = line.match(/^\s{0,3}#{2,4}\s+(.+?)\s*#*\s*$/)
  const bracket = line.match(/^\s*【([^】]{1,28})】\s*$/)
  const bold = line.match(/^\s*(?:[-*+]\s+)?(?:[\d一二三四五六七八九十]+[.)、\s-]+)?(?:\*\*|__)([^*_]{1,32}?)(?:\*\*|__)\s*[：:]?\s*$/)
  const raw = markdown?.[1] ?? bracket?.[1] ?? bold?.[1]
  if (!raw) return null
  const label = raw
    .replace(/^[\d一二三四五六七八九十]+[.)、\s-]+/, '')
    .replace(/^(\*\*|__)(.+)\1$/, '$2')
    .replace(/[`*_]/g, '')
    .replace(/[：:]\s*$/, '')
    .trim()
  if (!label || label.length > 24) return null
  return label
}

function appendFocusLine(content: string, line: string) {
  return `${content}${content ? '\n' : ''}${line}`
}

const MarkdownChunk = memo(function MarkdownChunk({ text }: { text: string }) {
  return <ReactMarkdown components={OVERLAY_MARKDOWN_COMPONENTS}>{text}</ReactMarkdown>
})

const OverlayMarkdown = memo(function OverlayMarkdown({ content }: { content: string }) {
  // 流式 50ms 一次的 flush 不该整篇重新解析 markdown：按安全块边界切开后，
  // 前缀块（已稳定的段落/代码块）由 memo 命中，只有正在生成的尾块重新解析，
  // 长答案的解析开销从 O(n²) 降到接近 O(n)（审查 P1-1）。
  const chunks = useMemo(() => splitMarkdownBlocks(content), [content])
  return (
    <div className="ov-markdown markdown-body">
      {chunks.map((chunk, index) => (
        <MarkdownChunk key={`${index}:${chunk}`} text={chunk} />
      ))}
    </div>
  )
})

// 把答案切成「稳定前缀块 + 正在生成的尾块」。只在围栏代码块之外的空行处切分，
// 且下一行必须是能独立开头成块的行；块尾部连同空行留在前一块里，拼接后的
// markdown 语义与整篇渲染一致（段落之间本来就被空行分隔）。
// 两类「语义只对整篇成立」的结构直接放弃分块：
// 1. 引用式链接/脚注定义（`[id]: url`）：切开后前面的 `[文字][id]` 会退化成纯文本；
// 2. 允许内含空行的原生 HTML 块（<pre>/<script>/<style>/<textarea>/注释）：
//    空行落在这里不是块边界，切开会凭空多出一个段落。
function splitMarkdownBlocks(content: string): string[] {
  if (!content) return [content]
  const lines = content.split('\n')
  const chunks: string[] = []
  let start = 0
  let fenceMarker = ''
  let rawHtmlTag = ''
  let inHtmlComment = false
  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index]
    const fence = parseMarkdownFenceLine(line)
    if (fence) {
      if (!fenceMarker) {
        fenceMarker = fence.marker
      } else if (isClosingMarkdownFence(fence.marker, fenceMarker)) {
        fenceMarker = ''
      }
      continue
    }
    if (fenceMarker) continue
    // HTML 块内（含空行）整段跳过，等闭合标签再恢复切分
    if (rawHtmlTag || inHtmlComment) {
      if (rawHtmlTag && line.toLowerCase().includes(`</${rawHtmlTag}`)) rawHtmlTag = ''
      else if (inHtmlComment && line.includes('-->')) inHtmlComment = false
      continue
    }
    const rawHtmlOpen = line.match(/^ {0,3}<(pre|script|style|textarea)(?:\s|>|$)/i)
    if (rawHtmlOpen) {
      const tag = rawHtmlOpen[1].toLowerCase()
      // 单行闭合（<pre>…</pre>）不进入块状态
      if (!line.toLowerCase().includes(`</${tag}`)) rawHtmlTag = tag
      continue
    }
    if (/^ {0,3}<!--/.test(line)) {
      if (!line.includes('-->')) inHtmlComment = true
      continue
    }
    if (line.trim() !== '') {
      if (/^ {0,3}\[[^\]\n]+\]:/.test(line)) return [content]
      continue
    }
    const nextLine = findNextContentLine(lines, index + 1)
    if (nextLine == null || !canStartMarkdownBlock(nextLine)) continue
    const chunk = lines.slice(start, index + 1).join('\n')
    if (!chunk.trim()) continue
    chunks.push(chunk)
    start = index + 1
  }
  if (start === 0) return [content]
  const tail = lines.slice(start).join('\n')
  if (tail.trim()) chunks.push(tail)
  return chunks.length ? chunks : [content]
}

function findNextContentLine(lines: string[], from: number): string | null {
  for (let index = from; index < lines.length; index += 1) {
    if (lines[index].trim() !== '') return lines[index]
  }
  return null
}

// 缩进续行、列表项、引用块、表格行、setext 下划线都可能与前一块属于同一个块，
// 在这些位置切开会让同一列表/引用被拆成两个，渲染出现额外的间距。
function canStartMarkdownBlock(line: string): boolean {
  if (/^\s/.test(line)) return false
  if (/^([-*+]|\d+[.)]|>|\|)(\s|$)/.test(line)) return false
  if (/^[=-]{2,}\s*$/.test(line)) return false
  return true
}

function OverlayVisionVerify({ verify }: { verify: VisionVerifyState }) {
  const label =
    verify.verdict === 'PASS'
      ? '自检通过'
      : verify.verdict === 'FAIL'
        ? '自检不一致 · 人工复核'
        : '自检无定论'
  const reason = verify.reason.trim()
  const tone = verify.verdict.toLowerCase()
  return (
    <div
      className={`ov-verify ov-verify--${tone}`}
      role={verify.verdict === 'FAIL' ? 'alert' : 'status'}
      aria-live={verify.verdict === 'FAIL' ? 'assertive' : 'polite'}
    >
      <span className="ov-verify-dot" aria-hidden />
      <span className="ov-verify-label">{label}</span>
      {reason && <span className="ov-verify-reason">{reason}</span>}
    </div>
  )
}

function FocusSection({
  title,
  section,
  muted = false,
  emptyHint = '等待内容…',
}: {
  title: string
  section: { text: string; omitted: boolean }
  muted?: boolean
  emptyHint?: string
}) {
  const body = section.text.trim()
  return (
    <section className="ov-focus-section">
      <h2>{title}</h2>
      <div className={muted ? 'ov-focus-muted' : ''}>
        {section.omitted && <div className="ov-focus-omitted">…以上内容已省略</div>}
        {body ? <OverlayMarkdown content={body} /> : emptyHint}
      </div>
    </section>
  )
}
