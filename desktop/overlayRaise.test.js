const test = require('node:test');
const assert = require('node:assert/strict');

const { DEFAULT_DELAYS, createRaiseScheduler } = require('./overlayRaise');

function makeClock() {
  let now = 0;
  const timers = [];
  return {
    setTimer(fn, delay) {
      const timer = { fn, at: now + delay, cleared: false, unref() {} };
      timers.push(timer);
      return timer;
    },
    clearTimer(timer) {
      if (timer) timer.cleared = true;
    },
    advance(ms) {
      now += ms;
      for (const timer of timers) {
        if (!timer.cleared && !timer.fired && timer.at <= now) {
          timer.fired = true;
          timer.fn();
        }
      }
    },
    pending: () => timers.filter((t) => !t.cleared && !t.fired).length,
  };
}

function setup(overrides = {}) {
  const clock = makeClock();
  const calls = [];
  const scheduler = createRaiseScheduler({
    raise: () => calls.push(Date.now()),
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    ...overrides,
  });
  return { clock, calls, scheduler };
}

test('默认补位节奏是 3 次，0ms 立刻有一次', () => {
  assert.deepEqual(DEFAULT_DELAYS, [0, 180, 420]);

  const { clock, calls, scheduler } = setup();
  scheduler.schedule();

  clock.advance(0);
  assert.equal(calls.length, 1, '0ms 必须马上补一次，否则 show 那一刻就被压住');

  clock.advance(180);
  assert.equal(calls.length, 2);

  clock.advance(240);
  assert.equal(calls.length, 3);

  // 之后不再有任何调用：没有常驻心跳
  clock.advance(10_000);
  assert.equal(calls.length, 3, '补位结束后必须彻底静默');
});

test('重复 schedule 不会叠加，只保留最新一批', () => {
  const { clock, calls, scheduler } = setup();

  scheduler.schedule();
  clock.advance(0); // 第 1 批的 0ms 生效
  assert.equal(calls.length, 1);

  scheduler.schedule(); // 作废旧的那批
  assert.equal(scheduler.isPending(), true);

  clock.advance(0); // 新一批的 0ms
  assert.equal(calls.length, 2);

  clock.advance(180);
  assert.equal(calls.length, 3, '旧批次的 180ms 应被取消，这里只有新批次的一次');

  clock.advance(240);
  assert.equal(calls.length, 4);

  clock.advance(10_000);
  assert.equal(calls.length, 4, '两批加起来的补位次数有上界，不会持续调用');
});

test('cancel 之后不再补位（隐藏窗口不该继续制造 Z 序重排）', () => {
  const { clock, calls, scheduler } = setup();

  scheduler.schedule();
  scheduler.cancel();
  clock.advance(1000);

  assert.equal(calls.length, 0);
  assert.equal(scheduler.isPending(), false);
});

test('拖拽中跳过补位，但不影响已排队的批次状态', () => {
  const { clock, calls, scheduler } = setup({ isPaused: () => true });

  scheduler.schedule();
  clock.advance(1000);

  assert.equal(calls.length, 0);
});

test('raise 抛错不会中断后续补位', () => {
  const clock = makeClock();
  let attempts = 0;
  const scheduler = createRaiseScheduler({
    raise: () => {
      attempts += 1;
      throw new Error('window destroyed');
    },
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
  });

  scheduler.schedule();
  assert.doesNotThrow(() => clock.advance(1000));
  assert.equal(attempts, 3);
});

test('缺少 raise 时 schedule 直接返回 false', () => {
  const scheduler = createRaiseScheduler({});
  assert.equal(scheduler.schedule(), false);
});
