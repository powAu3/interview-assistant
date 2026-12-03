import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import MouseTriggerSetting from './MouseTriggerSetting'
import { updateConfigAndRefresh } from '@/lib/configSync'
import { useInterviewStore } from '@/stores/configStore'

vi.mock('@/lib/configSync', () => ({
  updateConfigAndRefresh: vi.fn().mockResolvedValue({}),
}))

function setConfig(patch: Record<string, unknown> = {}) {
  useInterviewStore.setState({
    config: {
      mouse_trigger_enabled: false,
      mouse_trigger_action: 'askFromServerScreen',
      mouse_trigger_button: 'middle',
      mouse_trigger_status: { running: false, available: true, reason: '' },
      ...patch,
    },
    toastMessage: null,
  } as any)
}

describe('MouseTriggerSetting', () => {
  beforeEach(() => {
    vi.mocked(updateConfigAndRefresh).mockReset()
    vi.mocked(updateConfigAndRefresh).mockResolvedValue({} as any)
    setConfig()
  })

  it('saves the enabled flag when toggled', async () => {
    render(<MouseTriggerSetting />)

    expect(screen.getByText('已关闭')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('switch'))

    await waitFor(() => {
      expect(updateConfigAndRefresh).toHaveBeenCalledWith({ mouse_trigger_enabled: true })
    })
  })

  it('surfaces the hook failure reason when enabled but not available', () => {
    setConfig({
      mouse_trigger_enabled: true,
      mouse_trigger_status: { running: false, available: false, reason: 'pynput 未安装' },
    })
    render(<MouseTriggerSetting />)

    expect(screen.getByText('pynput 未安装')).toBeInTheDocument()
  })

  it('saves the selected action and button', async () => {
    render(<MouseTriggerSetting />)

    fireEvent.change(screen.getByDisplayValue('鼠标中键'), { target: { value: 'x2' } })
    await waitFor(() => {
      expect(updateConfigAndRefresh).toHaveBeenCalledWith({ mouse_trigger_button: 'x2' })
    })

    fireEvent.change(screen.getByDisplayValue('服务端截图审题'), { target: { value: 'cancelAnswer' } })
    await waitFor(() => {
      expect(updateConfigAndRefresh).toHaveBeenCalledWith({ mouse_trigger_action: 'cancelAnswer' })
    })
  })

  it('renders nothing without a config', () => {
    useInterviewStore.setState({ config: null } as any)
    const { container } = render(<MouseTriggerSetting />)
    expect(container).toBeEmptyDOMElement()
  })
})
