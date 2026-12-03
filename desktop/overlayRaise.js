/**
 * 置顶补位调度器（事件驱动，无常驻心跳）。
 *
 * 背景：浮窗只在自己 show 的那一刻置顶一次，之后任何自己会调
 * SetWindowPos(HWND_TOPMOST) 的客户端（播放器、会议共享工具条、F11 全屏浏览器、
 * 部分笔试客户端外壳）都会把自己排到 topmost 分组最前面，把提词浮窗压下去。
 *
 * 早先的修法是每 500ms 循环调 setAlwaysOnTop + moveTop，其中 moveTop 会绕过
 * WS_EX_NOACTIVATE 抢走前台焦点（提交 5d2d25c 的闪烁根因）。删掉循环后又被压住。
 *
 * 这里取第三条路：**不挂循环**，只在「刚 show 出来」和「用户切换了前台窗口」
 * 这两个有理由怀疑被压的时机，补一两次置顶就收手。理由是可检测性：每一次
 * SetWindowPos 都会产生 EVENT_OBJECT_REORDER，固定周期的心跳是任何普通窗口都
 * 没有的规律性行为；而按下述时机补位，行为和一个普通置顶窗口没有区别。
 *
 * 补位不调用 moveTop：只做 setAlwaysOnTop（Windows 上等价于
 * SetWindowPos(HWND_TOPMOST, SWP_NOACTIVATE|NOMOVE|NOSIZE)），只改 Z 序、
 * 不激活、不移动、不改尺寸，不会重演抢焦点。
 *
 * 拖拽期间（isPaused）补位会让窗口跟着手抖，所以要暂停；但 show 排的整批如果全撞
 * 在拖拽区间里，原实现是直接丢弃、drag-end 也不重排，用户看到的浮窗一路被压着。
 * 现在把被打断的批次记成一个「欠一次补位」的标记，暂停期间只读 isPaused 这个布尔
 * 位（不碰任何窗口，不产生 Z 序扰动），解除暂停后补一次就收手。
 */

// show 之后的三次补位：0ms 抢位，180/420ms 兜住「客户端在我之后才声明 topmost」。
const DEFAULT_DELAYS = [0, 180, 420];

// 暂停期间的重试间隔。这里只判定状态、不调 setAlwaysOnTop，暂停一解除就停。
// 先 120ms 快查（普通拖拽一两秒就结束，松手立刻补上），连续几次还在拖就退避到
// 1s：拖住不放几十秒时不该 8Hz 空转。
const PAUSE_RETRY_MS = 120;
const PAUSE_RETRY_MAX_MS = 1000;

// 退避后的总等待约 100s。停掉轮询时不清「欠一次」的标记——下一次 schedule
//（切前台窗口 / 重新 show）会重排一整批，那次补位照样补得回来。
const PAUSE_RETRY_LIMIT = 100;

function createRaiseScheduler({
  raise,
  delays = DEFAULT_DELAYS,
  setTimer = setTimeout,
  clearTimer = clearTimeout,
  isPaused = () => false,
} = {}) {
  let timers = [];
  // 批次号：cancel / 新 schedule 都会自增。已排进事件队列的旧回调靠它认出自己过期
  // （clearTimeout 拦不住正在派发的那一个）。
  let generation = 0;
  // 有一批补位被拖拽吃掉了，等解除暂停后补一次
  let deferred = false;
  let retryTimer = null;
  let retries = 0;

  const paused = () => {
    try {
      return Boolean(isPaused());
    } catch {
      // 暂停判断本身出错时按「没暂停」处理：多补一次只是闪一下，不补就彻底没有
      return false;
    }
  };

  const raiseNow = () => {
    try {
      raise();
    } catch {
      /* 窗口已销毁等情况忽略：下次 show 会重新调度 */
    }
  };

  const dropRetry = () => {
    if (retryTimer) clearTimer(retryTimer);
    retryTimer = null;
    retries = 0;
  };

  // 暂停期间唯一还在跑的东西：确认解除后补一次，然后彻底安静
  const armRetry = () => {
    if (retryTimer) return;
    if (retries >= PAUSE_RETRY_LIMIT) {
      // 拖拽标记多半是丢了（renderer 没发 drag-end）。停掉轮询、不留永久定时器，
      // 但 deferred 保持为 true：下次 schedule 会重排一整批，等于把欠的补上。
      return;
    }
    retries += 1;
    const delay = Math.min(PAUSE_RETRY_MS * 2 ** (retries - 1), PAUSE_RETRY_MAX_MS);
    retryTimer = setTimer(() => {
      retryTimer = null;
      if (!deferred) return;
      if (paused()) {
        armRetry();
        return;
      }
      deferred = false;
      retries = 0;
      raiseNow();
    }, delay);
    if (retryTimer && typeof retryTimer.unref === 'function') retryTimer.unref();
  };

  const cancel = () => {
    // 只有真的排着东西才算取消成功：原来定时器跑完不出队，cancel() 永远返回 true，
    // 调用方（隐藏窗口、销毁窗口）会误以为拦住了一次补位。
    const hadWork = timers.length > 0 || deferred || Boolean(retryTimer);
    for (const timer of timers) clearTimer(timer);
    timers = [];
    deferred = false;
    dropRetry();
    generation += 1;
    return hadWork;
  };

  const schedule = () => {
    if (typeof raise !== 'function') return false;
    // 新的补位请求作废旧的那批：连按 Ctrl+O / 连续切窗口时不要叠成一片
    cancel();
    const batch = generation;
    for (const delay of delays) {
      let timer = null;
      timer = setTimer(() => {
        // 触发过的 timer 立刻出队：否则补位跑完 isPending 仍是 true，cancel() 也会
        // 一直谎报「取消掉了东西」。
        timers = timers.filter((item) => item !== timer);
        if (batch !== generation) return;
        if (paused()) {
          // 拖拽中补位会让窗口跟着手抖，跳过，但记下欠了一次
          deferred = true;
          armRetry();
          return;
        }
        // 这一批真补上了，之前欠的那次就不用再补，免得和重试各补一遍
        deferred = false;
        dropRetry();
        raiseNow();
      }, delay);
      if (timer && typeof timer.unref === 'function') timer.unref();
      timers.push(timer);
    }
    return true;
  };

  return {
    schedule,
    cancel,
    isPending: () => timers.length > 0 || deferred || Boolean(retryTimer),
  };
}

module.exports = {
  DEFAULT_DELAYS,
  createRaiseScheduler,
};
