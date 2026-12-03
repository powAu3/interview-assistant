import { useState } from 'react'
import { MousePointerClick } from 'lucide-react'

import { useInterviewStore } from '@/stores/configStore'
import { updateConfigAndRefresh } from '@/lib/configSync'
import { defaultShortcuts, type ShortcutAction } from '@/lib/shortcuts'
import type { MouseTriggerAction, MouseTriggerButton } from '@/stores/slices/types'
import { Section, Field, ToggleSwitch } from './shared'

/**
 * 全局鼠标触发设置。
 *
 * 为什么需要它：Electron 的 globalShortcut 只能注册键盘，笔试客户端常见的做法是
 * 装键盘底层钩子把热键吞掉（游戏/远程/防作弊客户端尤其明显），这时键盘热键会
 * 整体失效。鼠标走的是另一条事件通道，受影响小得多。
 *
 * 白名单以 /api/options 的 mouse_trigger_actions/buttons 为准，下面两份常量只在
 * 接口缺失（旧后端 / 请求失败）时兜底，避免前后端白名单漂移后用户只会收到 422。
 */
const FALLBACK_ACTIONS: MouseTriggerAction[] = [
  'askFromServerScreen',
  'addMultiServerScreenShot',
  'cancelAnswer',
  'hardClearSession',
  'toggleInterviewOverlay',
  'overlayPrevQuestion',
  'overlayNextQuestion',
  'toggleThinkMode',
]

const FALLBACK_BUTTONS: MouseTriggerButton[] = ['middle', 'x1', 'x2']

const BUTTON_LABELS: Record<string, string> = {
  middle: '鼠标中键',
  x1: '侧键 1（后退键）',
  x2: '侧键 2（前进键）',
}

const DEFAULT_ACTION: MouseTriggerAction = 'askFromServerScreen'
const DEFAULT_BUTTON: MouseTriggerButton = 'middle'

/** 后端可能下发前端还不认识的新动作，此时退回动作名本身而不是空白选项 */
function actionLabel(key: string): string {
  // 后端把未知动作归一化成 DISABLED_ACTION 哨兵，直接显示 "none" 会让人以为是 bug
  if (key === 'none') return '不触发（当前动作无效）'
  return defaultShortcuts[key as ShortcutAction]?.label ?? key
}

/** 旧配置里的值可能已经不在白名单里：补一条选项，否则 select 会显示成空白 */
function withCurrent<T extends string>(values: T[], current: T): T[] {
  return values.includes(current) ? values : [...values, current]
}

export default function MouseTriggerSetting() {
  const config = useInterviewStore((s) => s.config)
  const options = useInterviewStore((s) => s.options)
  const setToastMessage = useInterviewStore((s) => s.setToastMessage)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  if (!config) return null

  const enabled = config.mouse_trigger_enabled === true
  const action = config.mouse_trigger_action || DEFAULT_ACTION
  const button = config.mouse_trigger_button || DEFAULT_BUTTON
  const status = config.mouse_trigger_status

  // 白名单优先取 /api/options，其次取 status 里随配置下发的那份，都缺失（旧后端）
  // 才回落常量。注意不能用 `length ?` 判断：后端显式回空数组表示「没有可用项」，
  // 回落常量会让用户选到后端必然 422 的动作。
  const actions: MouseTriggerAction[] =
    options?.mouse_trigger_actions ?? status?.actions ?? FALLBACK_ACTIONS
  const buttons: MouseTriggerButton[] =
    options?.mouse_trigger_buttons ?? status?.buttons ?? FALLBACK_BUTTONS
  const actionChoices = withCurrent(actions, action)
  const buttonChoices = withCurrent(buttons, button)

  // 开了但钩子没起来（缺 pynput / 无权限 / 线程还没初始化完）必须显式提示，
  // 否则 UI 显示绿色的「已启用」而用户按下去毫无反应。
  const unavailable = status?.available === false
  // 旧后端不返回 running：只有明确为 false 才判定未运行，undefined 视为「未知」不报警
  const notRunning = status?.running === false
  const broken = enabled && (unavailable || notRunning)
  const brokenReason = unavailable
    ? (status?.reason || '钩子未启动：可能缺少 pynput 或系统权限不足')
    : '钩子未运行：配置已保存，但后台钩子线程没有启动（应用刚启动时可能还在初始化）'

  const save = async (patch: Record<string, unknown>) => {
    if (saving) return
    setSaving(true)
    setError(null)
    try {
      await updateConfigAndRefresh(patch)
    } catch (err) {
      const message = err instanceof Error ? err.message : '保存失败'
      setError(message)
      setToastMessage(message)
    } finally {
      setSaving(false)
    }
  }

  return (
    <Section title="鼠标中键" keywords="mouse 鼠标 中键 侧键 全局 热键 快捷键 被吞 笔试">
      <div className="bg-bg-tertiary/30 rounded-lg p-3 text-xs text-text-muted leading-relaxed">
        有些笔试客户端会装键盘钩子把全局快捷键整体吞掉。鼠标走另一条事件通道，因此这里可以把
        <span className="text-text-secondary"> 鼠标按键</span> 绑到同一个动作上，和快捷键并存互不影响。
        <span className="text-text-secondary">按一次只触发一次</span>，中键原有的功能（例如浏览器中键开新标签）不受影响。
      </div>

      <div className="flex items-center justify-between gap-3 rounded-xl border border-bg-hover bg-bg-primary/40 px-3 py-2.5">
        <div className="min-w-0">
          <div className="text-sm font-medium text-text-primary inline-flex items-center gap-1.5">
            <MousePointerClick className="w-3.5 h-3.5 text-text-muted" />
            启用鼠标触发
          </div>
          <div className={`text-[10px] mt-0.5 ${
            broken ? 'text-accent-red' : enabled ? 'text-accent-green' : 'text-text-muted'
          }`}>
            {broken
              ? brokenReason
              : enabled
                ? '已启用'
                : '已关闭'}
          </div>
        </div>
        <ToggleSwitch
          checked={enabled}
          disabled={saving}
          onChange={(next) => { void save({ mouse_trigger_enabled: next }) }}
          title={enabled ? '关闭鼠标触发' : '开启鼠标触发'}
          labelOn="启用鼠标触发"
          labelOff="关闭鼠标触发"
        />
      </div>

      <Field label="触发按键" hint="中键最顺手；部分鼠标没有中键或中键被浏览器占用时，可以改用侧键">
        <select
          value={button}
          disabled={saving || buttons.length === 0}
          aria-label="鼠标触发按键"
          aria-invalid={error ? true : undefined}
          onChange={(e) => { void save({ mouse_trigger_button: e.target.value }) }}
          className="input-field w-full"
        >
          {buttons.length === 0
            ? <option value={button}>暂无可用按键</option>
            : buttonChoices.map((value) => (
              <option key={value} value={value}>{BUTTON_LABELS[value] ?? value}</option>
            ))}
        </select>
      </Field>

      <Field label="触发动作" hint="与快捷键执行的是同一个动作，二者可以同时存在">
        <select
          value={action}
          disabled={saving || actions.length === 0}
          aria-label="鼠标触发动作"
          aria-invalid={error ? true : undefined}
          onChange={(e) => { void save({ mouse_trigger_action: e.target.value }) }}
          className="input-field w-full"
        >
          {actions.length === 0
            ? <option value={action}>暂无可用动作</option>
            : actionChoices.map((key) => (
              <option key={key} value={key}>{actionLabel(key)}</option>
            ))}
        </select>
      </Field>

      {(actions.length === 0 || buttons.length === 0) && (
        <p role="status" className="text-[10px] text-text-muted leading-relaxed">
          后端没有下发可用的{actions.length === 0 ? '触发动作' : '触发按键'}，
          请检查后端版本或 services/mouse_trigger.py 的白名单。
        </p>
      )}

      {error && (
        <p role="alert" className="text-[10px] text-accent-red leading-relaxed">
          保存失败：{error}
        </p>
      )}

      <p className="text-[10px] text-text-muted leading-relaxed">
        鼠标钩子由后端进程持有，切换开关会即时生效，不需要重启应用。
        若状态显示红色，请先在终端执行 <code className="px-1 rounded bg-bg-tertiary border border-bg-hover font-mono">pip install pynput</code> 后重启应用。
      </p>
    </Section>
  )
}
