import { expect, test } from '@playwright/test'

import { COMMON_WS_BOOTSTRAP, installMocks } from './fixtures/setup.mjs'

test.describe('job tracker and review linkage', () => {
  test('job tracker detail opens the linked review timeline', async ({ context, page }) => {
    await installMocks(context, {
      messages: COMMON_WS_BOOTSTRAP,
      localStorage: {
        'ia-color-scheme': 'vscode-light-plus',
        'ia_app_mode': 'job-tracker',
      },
    })

    // 窄屏（<768px）时 App.tsx 把 appMode 固定成 assist 且不渲染模块 tab，
    // 求职看板只存在于桌面视口，因此这里用桌面尺寸验证详情 → 复盘联动。
    await page.setViewportSize({ width: 1280, height: 900 })
    await page.goto('/')

    await expect(page.getByRole('heading', { name: '求职进度', exact: true })).toBeVisible()
    await page.getByRole('button', { name: '查看 MiniMax 详情' }).click()

    await expect(page.getByText('已定位').first()).toBeVisible()
    await expect(page.getByText('复盘时间线')).toBeVisible()

    await page.getByRole('button', { name: '看复盘' }).click()
    await expect(page.getByRole('heading', { name: '关联复盘' })).toBeVisible()
    await expect(page.getByText('二面复盘')).toBeVisible()
    await expect(page.getByText('一面复盘')).toBeVisible()
  })

  test('review detail shows the linked application timeline and can jump back to job tracker', async ({ context, page }) => {
    await installMocks(context, {
      messages: COMMON_WS_BOOTSTRAP,
      localStorage: {
        'ia-color-scheme': 'vscode-light-plus',
        'ia_app_mode': 'review',
      },
    })

    await page.goto('/')

    await expect(page.getByRole('tab', { name: '面试复盘' })).toHaveAttribute('aria-selected', 'true')
    const linkedReviewRow = page.locator('article').filter({ hasText: '二面复盘' }).first()
    await expect(linkedReviewRow).toBeVisible()
    await linkedReviewRow.click()

    await expect(page.getByText('已绑定求职记录')).toBeVisible()
    await expect(page.getByText(/2\s*场复盘/)).toBeVisible()

    await page.getByRole('button', { name: '去求职看板' }).click()
    await expect(page.getByRole('heading', { name: '求职进度', exact: true })).toBeVisible()
    await expect(page.getByText('已定位到 MiniMax · AI 产品工程师')).toBeVisible()
  })
})
