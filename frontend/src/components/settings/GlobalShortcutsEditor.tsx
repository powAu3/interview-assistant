import { useState, useEffect, useRef } from 'react'
import { Section } from './shared'
import { useInterviewStore } from '@/stores/configStore'
import { useShortcutsStore } from '@/stores/shortcutsStore'
import {
  defaultShortcuts,
  getShortcutAccelerator,
  getShortcutDisplay,
  type ShortcutAction,
} from '@/lib/shortcuts'

export default function GlobalShortcutsEditor() {
  const shortcuts = useShortcutsStore((s) => s.shortcuts)
  const setShortcuts = useShortcutsStore((s) => s.setShortcuts)
  const [recordingAction, setRecordingAction] = useState<ShortcutAction | null>(null)
  const [savingAction, setSavingAction] = useState<ShortcutAction | null>(null)
  const [resetting, setResetting] = useState(false)
  const savingShortcutRef = useRef(false)
  const resettingRef = useRef(false)

  useEffect(() => {
    if (!window.electronAPI?.getShortcuts) return
    window.electronAPI.getShortcuts()
      .then((next) => setShortcuts(next))
      .catch(() => {})
  }, [setShortcuts])

  // 录制新键时暂停 OS 级全局热键：否则按下旧组合会触发真实动作
  // （Ctrl+B 藏主窗口 / Ctrl+. 清空会话），录制界面直接被带走。
  useEffect(() => {
    if (!recordingAction || !window.electronAPI?.setShortcutsSuspended) return
    void window.electronAPI.setShortcutsSuspended(true)
    return () => { void window.electronAPI?.setShortcutsSuspended?.(false) }
  }, [recordingAction])

  useEffect(() => {
    if (!recordingAction) return
    const handleKeyDown = async (e: KeyboardEvent) => {
      e.preventDefault()
      e.stopPropagation()
      if (savingShortcutRef.current) return
      if (e.key === 'Escape') {
        setRecordingAction(null)
        return
      }
      const accelerator = getShortcutAccelerator(e)
      if (!accelerator || !window.electronAPI?.updateShortcuts) return
      savingShortcutRef.current = true
      setSavingAction(recordingAction)
      try {
        const res = await window.electronAPI.updateShortcuts([
          { action: recordingAction, key: accelerator },
        ])
        if (!res.ok) {
          useInterviewStore.getState().setToastMessage(res.error || '快捷键保存失败')
        } else {
          setShortcuts(res.shortcuts as Record<string, any>)
          useInterviewStore.getState().setToastMessage('快捷键已更新')
        }
      } catch (err) {
        useInterviewStore.getState().setToastMessage(err instanceof Error ? err.message : '快捷键保存失败')
      } finally {
        savingShortcutRef.current = false
        setSavingAction(null)
        setRecordingAction(null)
      }
    }
    window.addEventListener('keydown', handleKeyDown, true)
    return () => window.removeEventListener('keydown', handleKeyDown, true)
  }, [recordingAction, setShortcuts])

  // 没有桌面桥（浏览器预览 / preload 未加载）时不要整块 return null：
  // 那会让用户看到「全局快捷键消失了」，且完全不知道是环境问题。
  // 改为常驻显示 + 明确提示，键位列表仍用默认值兜底。
  const hasDesktopBridge = Boolean(window.electronAPI?.getShortcuts)

  const items = Object.keys(defaultShortcuts) as ShortcutAction[]

  const resetDefaults = async () => {
    if (!window.electronAPI?.resetShortcuts) return
    if (resettingRef.current) return
    resettingRef.current = true
    setResetting(true)
    try {
      const res = await window.electronAPI.resetShortcuts()
      if (!res.ok) {
        useInterviewStore.getState().setToastMessage(res.error || '重置失败')
      } else {
        setShortcuts(res.shortcuts as Record<string, any>)
        useInterviewStore.getState().setToastMessage('已恢复默认快捷键')
      }
    } catch (err) {
      useInterviewStore.getState().setToastMessage(err instanceof Error ? err.message : '重置失败')
    } finally {
      resettingRef.current = false
      setResetting(false)
    }
  }

  const statusTone = (status?: string) => {
    if (status === 'registered') return 'text-accent-green'
    if (status === 'failed') return 'text-accent-red'
    return 'text-text-muted'
  }

  const statusLabel = (status?: string) => {
    if (status === 'registered') return '已注册'
    if (status === 'failed') return '注册失败'
    return '待注册'
  }

  return (
    <Section title="全局快捷键" keywords="hotkey shortcut 快捷键 alt ctrl cmd shift 截图">
      {!hasDesktopBridge && (
        <div className="rounded-lg border border-accent-amber/30 bg-accent-amber/10 px-3 py-2 text-[11px] text-text-secondary leading-relaxed">
          当前页面没有连上桌面端（Electron），这里只显示默认键位、无法注册或修改。
          请用桌面客户端打开；浏览器预览下快捷键不生效。
        </div>
      )}
      <div className="bg-bg-tertiary/30 rounded-lg p-3 text-xs text-text-muted leading-relaxed">
        必须以 <code className="px-1 py-0.5 rounded bg-bg-tertiary border border-bg-hover font-mono text-[11px]">⌘/Ctrl</code> 开头，可叠加 <code className="px-1 py-0.5 rounded bg-bg-tertiary border border-bg-hover font-mono text-[11px]">⇧Shift</code>、<code className="px-1 py-0.5 rounded bg-bg-tertiary border border-bg-hover font-mono text-[11px]">⌥Alt</code>。
        支持字母、数字、Enter、方向键和常用符号。点击某项后直接按新快捷键，<code className="px-1 py-0.5 rounded bg-bg-tertiary border border-bg-hover font-mono text-[11px]">Esc</code> 取消。
      </div>
      <div className="space-y-2">
        {items.map((action) => {
          // 桌面桥拿不到列表时回退默认值，至少让用户看到键位而不是空白
          const shortcut = shortcuts[action] ?? defaultShortcuts[action]
          if (!shortcut) return null
          const isRecording = recordingAction === action
          const isSaving = savingAction === action
          return (
            <div
              key={action}
              className="flex items-center justify-between gap-3 rounded-xl border border-bg-hover bg-bg-primary/40 px-3 py-2.5"
            >
              <div className="min-w-0">
                <div className="text-sm font-medium text-text-primary">{shortcut.label}</div>
                <div className={`text-[10px] mt-0.5 ${statusTone(shortcut.status)}`}>
                  {statusLabel(shortcut.status)}
                </div>
              </div>
              <button
                type="button"
                disabled={isSaving || !hasDesktopBridge}
                onClick={() => setRecordingAction(isRecording ? null : action)}
                className={`min-w-[120px] rounded-lg border px-3 py-2 text-xs font-medium transition-colors ${
                  isRecording
                    ? 'border-accent-blue bg-accent-blue/10 text-accent-blue animate-pulse'
                    : 'border-bg-hover bg-bg-tertiary text-text-primary hover:border-accent-blue/40'
                }`}
              >
                {isSaving
                  ? '保存中…'
                  : isRecording
                    ? '按下新快捷键…'
                    : getShortcutDisplay(shortcut.key)}
              </button>
            </div>
          )
        })}
      </div>
      <button
        type="button"
        disabled={resetting || !hasDesktopBridge}
        onClick={resetDefaults}
        className="w-full py-2.5 text-xs font-medium rounded-xl border border-bg-hover text-text-secondary hover:text-text-primary hover:bg-bg-tertiary transition-colors disabled:opacity-50"
      >
        {resetting ? '重置中…' : '恢复默认快捷键'}
      </button>
    </Section>
  )
}
