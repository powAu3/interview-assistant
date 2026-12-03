/**
 * 全局快捷键健康检查。
 *
 * Electron 的 globalShortcut 在 Windows 上走 RegisterHotKey。以下情况会让「已经
 * 注册成功」的热键悄悄失效，而 UI 里还显示着「已注册」：
 *   - 别的进程（同组合键先注册的、或抢注的笔试/会议客户端）后注册同名热键；
 *   - 系统睡眠/休眠唤醒、切换用户会话、RDP 断连重连后热键表被清掉；
 *   - Chromium 内部在某些焦点切换路径上注销了 accelerator。
 * 提词模式下用户报「快捷键不好使」，很大一部分是这类静默失效：热键压根没送到
 * 我们的回调，看起来就像按了没反应。
 *
 * 这里只做纯计算：给定「当前配置 + 该不该管 + 现在是否真的注册着」，返回需要
 * 重新注册的 action 列表，真正的 register 与状态同步留在 main.js。
 */

function findMissingShortcuts(shortcuts, { shouldManage, isRegistered } = {}) {
  if (!shortcuts || typeof shortcuts !== 'object') return [];
  if (typeof shouldManage !== 'function' || typeof isRegistered !== 'function') return [];

  const missing = [];
  for (const [action, shortcut] of Object.entries(shortcuts)) {
    const key = shortcut && typeof shortcut.key === 'string' ? shortcut.key : '';
    // 只拿 trim 判断「有没有配 key」，查询必须用原始 key：注册侧是
    // globalShortcut.register(shortcut.key)，配置里带空白时 trim 后的值永远查不到，
    // 于是每 3s 被当成失效重注册一次。
    if (!key.trim()) continue;
    let manage = false;
    try {
      manage = Boolean(shouldManage(action));
    } catch {
      // 上下文判断抛错时只跳过这一条：interval 里冒出未捕获异常会让整个健康检查停摆
      continue;
    }
    if (!manage) continue;
    let registered = false;
    try {
      registered = Boolean(isRegistered(key));
    } catch {
      // 平台不支持查询时按「已注册」处理，避免无脑重复注册
      registered = true;
    }
    if (!registered) missing.push(action);
  }
  return missing;
}

module.exports = {
  findMissingShortcuts,
};
