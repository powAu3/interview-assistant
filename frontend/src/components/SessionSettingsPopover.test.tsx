import { fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import SessionSettingsPopover from './SessionSettingsPopover'
import { updateConfigAndRefresh } from '@/lib/configSync'
import { useInterviewStore } from '@/stores/configStore'

vi.mock('@/lib/configSync', () => ({
  updateConfigAndRefresh: vi.fn().mockResolvedValue({ ok: true }),
}))

function setup() {
  const anchor = document.createElement('button')
  document.body.appendChild(anchor)
  const onClose = vi.fn()
  const anchorRef = { current: anchor }
  const view = render(
    <SessionSettingsPopover open onClose={onClose} anchorRef={anchorRef} />,
  )
  return { ...view, onClose, anchorRef }
}

describe('SessionSettingsPopover 岗位/语言编辑', () => {
  beforeEach(() => {
    vi.mocked(updateConfigAndRefresh).mockReset()
    vi.mocked(updateConfigAndRefresh).mockResolvedValue({ ok: true } as never)
    useInterviewStore.setState({
      config: { position: '后端开发', language: 'Python', think_mode: false },
      options: { positions: ['后端开发', '前端开发'], languages: ['Python', 'Java'] },
      tokenUsage: { total: 0, prompt: 0, completion: 0, byModel: {} },
    } as never)
  })

  it('输入后失焦即保存，不需要非得点到 ✓', () => {
    setup()
    fireEvent.click(screen.getByTitle('自定义岗位'))
    const input = screen.getByPlaceholderText('输入自定义岗位')
    fireEvent.change(input, { target: { value: 'Java 后端' } })
    // 点面板空白处让输入框失焦，这是最自然的中断方式
    fireEvent.blur(input)

    expect(updateConfigAndRefresh).toHaveBeenCalledWith({ position: 'Java 后端' })
    expect(screen.queryByPlaceholderText('输入自定义岗位')).toBeNull()
  })

  it('点取消不保存', () => {
    setup()
    fireEvent.click(screen.getByTitle('自定义岗位'))
    const input = screen.getByPlaceholderText('输入自定义岗位')
    fireEvent.change(input, { target: { value: '不该被保存' } })
    fireEvent.click(screen.getByLabelText('取消'))

    expect(updateConfigAndRefresh).not.toHaveBeenCalled()
    expect(screen.queryByPlaceholderText('输入自定义岗位')).toBeNull()
  })

  it('关闭后重新打开不残留编辑态', () => {
    const { rerender, onClose, anchorRef } = setup()
    fireEvent.click(screen.getByTitle('自定义岗位'))
    expect(screen.getByPlaceholderText('输入自定义岗位')).toBeTruthy()

    fireEvent.keyDown(document, { key: 'Escape' })
    rerender(
      <SessionSettingsPopover open={false} onClose={onClose} anchorRef={anchorRef} />,
    )
    rerender(
      <SessionSettingsPopover open onClose={onClose} anchorRef={anchorRef} />,
    )

    // 旧实现在关闭时不 reset：重开还停在输入框 + 上次没提交的文本
    expect(screen.queryByPlaceholderText('输入自定义岗位')).toBeNull()
    expect(screen.getByText('目标岗位')).toBeTruthy()
  })
})

describe('SessionSettingsPopover 关闭路径', () => {
  beforeEach(() => {
    vi.mocked(updateConfigAndRefresh).mockReset()
    vi.mocked(updateConfigAndRefresh).mockResolvedValue({ ok: true } as never)
    useInterviewStore.setState({
      config: { position: '后端开发', language: 'Python', think_mode: false },
      options: { positions: ['后端开发'], languages: ['Python'] },
      tokenUsage: { total: 0, prompt: 0, completion: 0, byModel: {} },
    } as never)
  })

  it('点弹层外部会先提交再关闭，不能把输入丢掉', () => {
    const { onClose } = setup()
    fireEvent.click(screen.getByTitle('自定义岗位'))
    const input = screen.getByPlaceholderText('输入自定义岗位')
    fireEvent.change(input, { target: { value: 'Golang 后端' } })

    // 弹层关闭由 document 上的 mousedown 触发，React 会同步卸载 → 若不等 blur
    // 提交，输入就静默消失了
    fireEvent.mouseDown(document.body)

    expect(updateConfigAndRefresh).toHaveBeenCalledWith({ position: 'Golang 后端' })
    expect(onClose).toHaveBeenCalled()
  })

  it('输入法回车上屏候选词时不能提交', () => {
    setup()
    fireEvent.click(screen.getByTitle('自定义岗位'))
    const input = screen.getByPlaceholderText('输入自定义岗位')
    fireEvent.change(input, { target: { value: 'hou' } })

    // 中文输入法上屏候选词时 keyCode=229，此时回车只是选词
    fireEvent.keyDown(input, { key: 'Enter', keyCode: 229 })

    expect(updateConfigAndRefresh).not.toHaveBeenCalled()
    expect(screen.getByPlaceholderText('输入自定义岗位')).toBeTruthy()
  })
})

// 岗位 JD 是会话级数据，走 /api/jd，不进 config
const jdApi = vi.hoisted(() => ({ setJobDescription: vi.fn(), jdHistory: vi.fn() }))

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      setJobDescription: jdApi.setJobDescription,
      jdHistory: jdApi.jdHistory,
    },
  }
})

describe('SessionSettingsPopover 岗位 JD', () => {
  beforeEach(() => {
    jdApi.setJobDescription.mockReset()
    jdApi.setJobDescription.mockResolvedValue({ ok: true, length: 0, truncated: false })
    jdApi.jdHistory.mockReset()
    jdApi.jdHistory.mockResolvedValue({ items: [] })
    useInterviewStore.setState({
      config: { position: '后端开发', language: 'Python', think_mode: false },
      options: { positions: ['后端开发'], languages: ['Python'] },
      tokenUsage: { total: 0, prompt: 0, completion: 0, byModel: {} },
      jobDescription: '',
      qaPairs: [],
      isRecording: false,
    } as never)
  })

  it('粘贴 JD 后自动保存，且写入的是会话状态而不是全局配置', async () => {
    setup()
    const box = screen.getByPlaceholderText(/粘贴本场 JD/)
    fireEvent.change(box, { target: { value: '负责服务器兼容性测试与 SPEC 性能测试' } })

    await screen.findByText('已生效（答题参考 + 语音识别热词）', undefined, { timeout: 3000 })
    expect(jdApi.setJobDescription).toHaveBeenCalledWith('负责服务器兼容性测试与 SPEC 性能测试')
    expect(updateConfigAndRefresh).not.toHaveBeenCalled()
  })

  it('面试结束后入口仍在，内容已由后端清空（不带到下一场）', () => {
    useInterviewStore.setState({
      qaPairs: [{ id: 'qa-1' }] as never,
      isRecording: false,
      jobDescription: '',
    } as never)
    setup()
    const box = screen.getByPlaceholderText(/粘贴本场 JD/) as HTMLTextAreaElement
    expect(box.value).toBe('')
  })

  it('录制中即使有问答也仍然可编辑', () => {
    useInterviewStore.setState({
      qaPairs: [{ id: 'qa-1' }] as never,
      isRecording: true,
    } as never)
    setup()
    expect(screen.getByPlaceholderText(/粘贴本场 JD/)).toBeTruthy()
  })
})

describe('SessionSettingsPopover 历史 JD', () => {
  beforeEach(() => {
    jdApi.setJobDescription.mockReset()
    jdApi.setJobDescription.mockResolvedValue({ ok: true, length: 0, truncated: false })
    jdApi.jdHistory.mockReset()
    jdApi.jdHistory.mockResolvedValue({
      items: [
        {
          id: 1,
          title: '负责服务器兼容性测试与性能测试',
          content: '负责服务器兼容性测试与性能测试，覆盖 CPU、内存、RAID 卡。',
          chars: 30,
          truncated: false,
          created_at: 1795000000,
          last_used_at: 1795080000,
          use_count: 3,
        },
      ],
    })
    useInterviewStore.setState({
      config: { position: '后端开发', language: 'Python', think_mode: false },
      options: { positions: ['后端开发'], languages: ['Python'] },
      tokenUsage: { total: 0, prompt: 0, completion: 0, byModel: {} },
      jobDescription: '',
      qaPairs: [],
      isRecording: false,
    } as never)
  })

  it('点历史条目填回并保存', async () => {
    setup()
    fireEvent.click(screen.getByText('历史 JD'))
    const item = await screen.findByText('负责服务器兼容性测试与性能测试')
    fireEvent.click(item)

    await screen.findByText('已生效（答题参考 + 语音识别热词）', undefined, { timeout: 3000 })
    expect(jdApi.setJobDescription).toHaveBeenCalledWith(
      '负责服务器兼容性测试与性能测试，覆盖 CPU、内存、RAID 卡。',
    )
  })
})
