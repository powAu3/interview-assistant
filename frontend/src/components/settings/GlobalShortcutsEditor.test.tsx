import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import GlobalShortcutsEditor from './GlobalShortcutsEditor'
import { defaultShortcuts } from '@/lib/shortcuts'
import { useInterviewStore } from '@/stores/configStore'
import { useShortcutsStore } from '@/stores/shortcutsStore'

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

describe('GlobalShortcutsEditor', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    useShortcutsStore.getState().resetShortcuts()
    useInterviewStore.setState({ toastMessage: null } as any)
    ;(window as any).electronAPI = {
      getShortcuts: vi.fn().mockResolvedValue(defaultShortcuts),
      updateShortcuts: vi.fn().mockResolvedValue({ ok: true, shortcuts: defaultShortcuts }),
      resetShortcuts: vi.fn().mockResolvedValue({ ok: true, shortcuts: defaultShortcuts }),
    }
  })

  it('ignores rapid duplicate shortcut recordings while save is pending', async () => {
    const save = deferred<{ ok: boolean; shortcuts: Record<string, any> }>()
    window.electronAPI!.updateShortcuts = vi.fn().mockReturnValueOnce(save.promise)

    render(<GlobalShortcutsEditor />)

    fireEvent.click(screen.getByRole('button', { name: 'Ctrl+B' }))
    expect(screen.getByRole('button', { name: '按下新快捷键…' })).toBeInTheDocument()

    const eventInit = {
      key: 'H',
      code: 'KeyH',
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    }
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent('keydown', eventInit))
      window.dispatchEvent(new KeyboardEvent('keydown', eventInit))
      await Promise.resolve()
    })

    expect(window.electronAPI!.updateShortcuts).toHaveBeenCalledTimes(1)
    expect(window.electronAPI!.updateShortcuts).toHaveBeenCalledWith([
      { action: 'hideOrShowWindow', key: 'CommandOrControl+H' },
    ])
    expect(screen.getByRole('button', { name: '保存中…' })).toBeDisabled()

    await act(async () => {
      save.resolve({
        ok: true,
        shortcuts: {
          ...defaultShortcuts,
          hideOrShowWindow: {
            ...defaultShortcuts.hideOrShowWindow,
            key: 'CommandOrControl+H',
          },
        },
      })
      await save.promise
    })

    await waitFor(() => expect(screen.getByRole('button', { name: 'Ctrl+H' })).toBeInTheDocument())
  })

  it('ignores rapid duplicate shortcut resets while reset is pending', async () => {
    const reset = deferred<{ ok: boolean; shortcuts: Record<string, any> }>()
    window.electronAPI!.resetShortcuts = vi.fn().mockReturnValueOnce(reset.promise)

    render(<GlobalShortcutsEditor />)

    const resetButton = screen.getByRole('button', { name: '恢复默认快捷键' })
    act(() => {
      resetButton.click()
      resetButton.click()
    })

    expect(window.electronAPI!.resetShortcuts).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('button', { name: '重置中…' })).toBeDisabled()

    await act(async () => {
      reset.resolve({ ok: true, shortcuts: defaultShortcuts })
      await reset.promise
    })

    expect(await screen.findByRole('button', { name: '恢复默认快捷键' })).toBeEnabled()
  })

  it('stays visible with an explanation when the desktop bridge is missing', async () => {
    // 旧实现是 return null —— 用户在浏览器预览里会以为「快捷键区域被删了」。
    delete (window as any).electronAPI

    render(<GlobalShortcutsEditor />)

    expect(await screen.findByText('全局快捷键')).toBeInTheDocument()
    expect(screen.getByText(/没有连上桌面端/)).toBeInTheDocument()
    // 默认键位仍要可见，但不可点击录制
    expect(screen.getByRole('button', { name: 'Ctrl+B' })).toBeDisabled()
  })

  it('lists the content protection toggle so users can find it in settings', async () => {
    render(<GlobalShortcutsEditor />)

    expect(await screen.findByText('屏幕共享隐身开关')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Ctrl+Shift+S' })).toBeInTheDocument()
  })
})
