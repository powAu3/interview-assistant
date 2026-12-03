/**
 * 提词模式裁切与窗口抖动回归（真实 Chromium 渲染量测）。
 *
 * 背景：透明悬浮窗曾出现 ①行尾被裁半个字（stack 越过 answer 内容盒被
 * overflow-x:hidden 裁切）②窗口高度 floor 取整矮于内容 → 底边切半个字
 * ③流式期间宽高一起抖动。本 spec 用真实布局量测锁定这三点。
 */
import { test, expect } from '@playwright/test'
import { installMocks, COMMON_WS_BOOTSTRAP } from './fixtures/setup.mjs'

const LONG_ANSWER = [
  '我的做法是先止血再定位：线上我先看监控里的 QPS、RT、连接数，如果是紧急故障我会先 kill 长事务或对入口限流。定位阶段我会用 EXPLAIN 看执行计划：type 是不是全表扫描、rows 扫描量有多大、key 有没有命中索引、Extra 里有没有 Using filesort 或 temporary。',
  '我遇到比较多的是这几类：索引缺失或区分度低、隐式类型转换比如字符串列传数字、联合索引不满足最左前缀、深分页 offset 过大、大事务长时间持锁。这些根因在虾皮 Data Infra 的 SQL AI 平台里我都踩过，Agent 的评测链路里也复用过同一套排查框架。',
  '改完 SQL 或补了索引，我会在预发用真实数据量回归对比 RT，确认收益后再上。上线后我会把慢日志阈值 long_query_time 和慢查询周报固化成告警，这样同类问题能第一时间暴露，不会反复出现。如果面试官关心的是更细的 EXPLAIN 字段或者 TiDB 场景的差异，我也可以接着展开。',
  '另外我想补一下监控和兜底：慢查询数、P95 RT、连接池等待队列这三个指标我会看板常驻，超过阈值先自动降级读库再人工介入。缓存侧我会把穿透用布隆过滤器挡住，雪崩用过期时间打散加多级缓存兜底，击穿用互斥锁重建，这套组合我在线上反复验证过。',
  '最后是复盘习惯：每次故障我都会沉淀时间线、根因、修复动作和预防措施四段，归档到知识库并同步给团队，这样同样的坑不会踩第二次。',
  '关于灰度发布我的原则是先内部 dogfood 再 1% 白名单放量，观察两天核心指标后逐步放大到全量；回滚预案永远先写好再上线，我会把回滚脚本和开关放进发布清单里，确保任何时刻可以一分钟内回到上一个版本。',
  '团队协作上我倾向于先把方案写成简短的一页纸文档对齐目标和边界，再拉对齐会收敛分歧；落地后我会主动同步进度和风险，不让下游同事猜状态。另外我会把常见问题的 SOP 沉淀到 wiki，新人接手时能直接照着排查，减少重复踩坑的成本。',
  '最后补充性能容量规划：我会按峰值 QPS 的三倍做压测基线，容量水位超过六成就开始扩容评估；数据库层我会提前规划分片键和归档策略，避免半年后被迫做痛苦的数据迁移。这些习惯让我负责的系统在过去两年没有发生过容量类的线上事故。',
  '再补充一个线上案例：有一次大促前压测发现订单接口 P99 飙到两秒，我通过链路追踪定位到是下游库存服务的连接池打满，临时扩容连接池并加了队列削峰后恢复；事后我把连接池水位加进了巡检脚本，同类问题再也没有复发过。',
  '监控层面我坚持指标、日志、链路三位一体：指标用于告警，日志用于定位，链路用于还原调用路径。三者缺一不可，只看指标会漏根因，只看日志会慢半拍。',
].join('\n\n')

const STREAM_CHUNKS = LONG_ANSWER.match(/[\s\S]{1,120}/g) ?? []

async function stubResizeCalls(context) {
  await context.addInitScript(() => {
    window.__resizeCalls = []
    // 模拟 Electron 主进程的 overlay 状态：提词模式 + 可见 + 已初始化
    const overlayState = {
      initialized: true,
      enabled: true,
      visible: true,
      mode: 'prompt',
      showBg: false,
      opacity: 1,
      fontSize: 14,
      fontColor: '#f5f5f5',
      promptMaxWidth: 820,
      promptAutoFollow: false,
      focusWidthPct: 60,
      focusHeightPct: 40,
      maxLines: 0,
    }
    window.electronAPI = {
      resizeOverlayWindow: (payload) => {
        window.__resizeCalls.push({ ...payload, t: Date.now() })
        return Promise.resolve({ ok: true })
      },
      getOverlayState: () => Promise.resolve({ ...overlayState }),
      onOverlayState: (cb) => {
        window.__overlayStateCb = cb
        return () => {}
      },
      getShortcuts: () => Promise.resolve({}),
    }
  })
}

async function measure(page) {
  return page.evaluate(() => {
    const answer = document.querySelector('.ov-root--prompt .ov-answer')
    const stack = document.querySelector('.ov-answer-stack')
    if (!answer || !stack) return null
    const ar = answer.getBoundingClientRect()
    const sr = stack.getBoundingClientRect()
    const cs = getComputedStyle(answer)
    return {
      answerRect: { left: ar.left, right: ar.right, width: ar.width, height: ar.height },
      stackRect: { left: sr.left, right: sr.right, width: sr.width, height: sr.height },
      scrollH: answer.scrollHeight,
      clientH: answer.clientHeight,
      inlineMaxH: answer.style.maxHeight,
      lineHeight: cs.lineHeight,
      resizeCalls: window.__resizeCalls ?? [],
    }
  })
}

test.describe('prompt overlay clipping & jitter', () => {
  test('短内容：整窗贴合内容，行尾不裁切', async ({ context, page }) => {
    await stubResizeCalls(context)
    await installMocks(context, {
      messages: [
        ...COMMON_WS_BOOTSTRAP,
        { type: 'answer_start', id: 'qa-fit', question: 'MySQL 慢查询怎么排查', delay: 100 },
        { type: 'answer_done', id: 'qa-fit', question: 'MySQL 慢查询怎么排查', answer: LONG_ANSWER.slice(0, 300), think: '', model_name: 'ds', delay: 300 },
      ],
      localStorage: { ia_overlay_mode: 'prompt', ia_overlay_show_bg: '0' },
    })
    await page.goto('/?overlay=1')
    await page.waitForSelector('.ov-root--prompt .ov-answer', { timeout: 8000 })
    await page.waitForFunction(() => !document.querySelector('.ov-caret'), null, { timeout: 15000 })
    await page.waitForTimeout(300)

    const m = await measure(page)
    expect(m).not.toBeNull()
    // 横向：stack 不越过 answer 内容盒（padding 4px），行尾无裁切
    expect(m.stackRect.right).toBeLessThanOrEqual(m.answerRect.right - 4 + 0.6)
    expect(m.stackRect.left).toBeGreaterThanOrEqual(m.answerRect.left + 4 - 0.6)
    // 纵向：内容没有溢出（fit 模式整窗可见，无底边切行）
    expect(m.scrollH).toBeLessThanOrEqual(m.clientH + 1)
    // 窗口高度 payload ≥ 内容高度（不会被 floor 取整砍矮）
    const lastResize = m.resizeCalls[m.resizeCalls.length - 1]
    expect(lastResize).toBeTruthy()
    expect(lastResize.height).toBeGreaterThanOrEqual(m.stackRect.height)
  })

  test('流式长内容：宽度棘轮不抖、溢出可视上限整行对齐', async ({ context, page }) => {
    await stubResizeCalls(context)
    const messages = [
      ...COMMON_WS_BOOTSTRAP,
      { type: 'answer_start', id: 'qa-long', question: 'MySQL 慢查询怎么排查', delay: 100 },
      ...STREAM_CHUNKS.map((chunk, i) => ({
        type: 'answer_chunk', id: 'qa-long', chunk, delay: 150 + i * 120,
      })),
      {
        type: 'answer_done', id: 'qa-long', question: 'MySQL 慢查询怎么排查',
        answer: LONG_ANSWER, think: '', model_name: 'ds', delay: 200,
      },
    ]
    await installMocks(context, {
      messages,
      localStorage: { ia_overlay_mode: 'prompt', ia_overlay_show_bg: '0' },
    })
    await page.goto('/?overlay=1')
    await page.waitForSelector('.ov-root--prompt .ov-answer', { timeout: 8000 })
    // 等流式全部完成
    await page.waitForFunction(
      () => (window.__resizeCalls ?? []).length >= 3 && document.querySelector('.ov-answer-stack'),
      null,
      { timeout: 15000 },
    )
    // 等流式真正结束（光标消失）再量测，避免测到最后一个 chunk 的中间态
    await page.waitForFunction(() => !document.querySelector('.ov-caret'), null, { timeout: 15000 })
    await page.waitForTimeout(300)

    const m = await measure(page)
    expect(m).not.toBeNull()
    // 横向：不裁切
    expect(m.stackRect.right).toBeLessThanOrEqual(m.answerRect.right - 4 + 0.6)
    // 长内容进入滚动模式
    expect(m.scrollH).toBeGreaterThan(m.clientH)
    // 可视上限已整行对齐（内联 maxHeight = k × lineHeight）
    expect(m.inlineMaxH).not.toBe('')
    const cap = Number.parseFloat(m.inlineMaxH)
    const lh = Number.parseFloat(m.lineHeight)
    expect(Number.isFinite(cap)).toBe(true)
    expect(Math.round(cap / lh) * lh).toBeCloseTo(cap, 3)
    // 宽度棘轮：流式期间窗口宽度单调不减；生成结束后最多允许一次自由收缩
    const widths = m.resizeCalls.map((c) => c.width)
    expect(widths.length).toBeGreaterThan(2)
    let decreases = 0
    for (let i = 1; i < widths.length; i += 1) {
      if (widths[i] < widths[i - 1]) decreases += 1
    }
    expect(decreases).toBeLessThanOrEqual(1)
    // 窗口高度不超过 420 上限且不低于内容首屏需要
    for (const c of m.resizeCalls) {
      expect(c.height).toBeLessThanOrEqual(420)
      expect(c.height).toBeGreaterThanOrEqual(72)
    }
    await page.screenshot({ path: 'test-results/overlay-prompt-overflow.png' })
  })
})
