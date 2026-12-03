/**
 * 子进程 stdout 的「哨兵行」嗅探器。
 *
 * 后端（services/mouse_trigger.py）在鼠标中键按下时往 stdout 写一行：
 *   \x1eIA_MOUSE_TRIGGER\x1f<action>\n
 * 这里把这行从日志流里摘出来交给主进程派发，其余内容照常转发到控制台。
 * 复用既有 pipe，不额外监听端口、不轮询。
 */

const { StringDecoder } = require('node:string_decoder');

const TRIGGER_SENTINEL = '\u001eIA_MOUSE_TRIGGER\u001f';

// 没有换行的半行（进度条之类）先攒着，超过这个长度就照常吐出，别把日志憋住
const PARTIAL_FLUSH_BYTES = 8 * 1024;

// 哨兵后面的动作名：读到空白或控制字符（含下一个哨兵的起始符 \x1e）就结束。
// 同一行被别的线程拼上普通日志时，动作名照常能取到，拼上去的尾巴仍然按日志转发
// —— 原实现把尾巴一起算进 payload，查表必然落空，白白丢一次触发。
const ACTION_TOKEN = /^[^\s\u0000-\u001f]*/;

function createTriggerSniffer({
  stream,
  sink,
  onTrigger,
  prefix = '',
  sentinel = TRIGGER_SENTINEL,
} = {}) {
  if (!stream || typeof stream.on !== 'function') {
    return { stop: () => {}, flush: () => {} };
  }

  let buffer = '';
  // 每个 chunk 各自 toString('utf8') 会把跨 chunk 的汉字切成两个 U+FFFD，日志永久
  // 乱码；StringDecoder 把半个 UTF-8 序列留到下一个 chunk 再拼。哨兵是 ASCII，
  // 不会因此误触发，这里只影响日志可读性。
  const decoder = new StringDecoder('utf8');

  const forward = (text) => {
    if (!text || !sink || typeof sink.write !== 'function') return;
    try {
      sink.write(`${prefix}${text}`);
    } catch {
      /* 目标流已关闭：忽略即可，不要因为日志把主进程带崩 */
    }
  };

  const emit = (action) => {
    if (!action || typeof onTrigger !== 'function') return;
    try {
      onTrigger(action);
    } catch {
      /* 派发失败不影响日志链路 */
    }
  };

  // 结尾正好是哨兵的前缀时返回该前缀长度。8KB 截断点、进程退出点都可能落在
  // 哨兵中间，这段半截哨兵绝不能当普通日志转发出去。
  const trailingSentinelLength = (text) => {
    const max = Math.min(sentinel.length - 1, text.length);
    for (let len = max; len > 0; len -= 1) {
      if (text.endsWith(sentinel.slice(0, len))) return len;
    }
    return 0;
  };

  // 8KB 截断时算出「从这里往后必须留住」的位置。截断点落在哨兵中间的话，前半截
  // 转发进日志会泄漏 IA_MOUSE_TRIGGER 字样，后半截又没有哨兵、只能当普通日志，
  // 这次触发就彻底丢了；所以含半截哨兵（或完整哨兵但还没等到换行）的尾巴都留在
  // buffer 里，等下一个 chunk 补齐。
  const holdFrom = (text) => {
    const lastSentinel = text.lastIndexOf(sentinel);
    if (lastSentinel !== -1) return lastSentinel;
    const prefixLen = trailingSentinelLength(text);
    return prefixLen ? text.length - prefixLen : text.length;
  };

  // 一行里可能既有真实日志又有哨兵行（多线程写同一个 stdout）。哨兵前面的日志先
  // 转发，别再整行吞掉；哨兵后只取动作名，后面的尾巴继续当日志转发。
  const handleLine = (line, final) => {
    let rest = line;
    let index = rest.indexOf(sentinel);
    if (index === -1) {
      if (final) {
        // 流结束时残留的半截哨兵永远补不齐了，丢掉而不是打进日志
        const prefixLen = trailingSentinelLength(rest);
        if (prefixLen) rest = rest.slice(0, rest.length - prefixLen);
      }
      forward(rest);
      return;
    }
    while (index !== -1) {
      forward(rest.slice(0, index));
      const after = rest.slice(index + sentinel.length);
      const match = ACTION_TOKEN.exec(after);
      const action = match ? match[0] : '';
      emit(action);
      rest = after.slice(action.length);
      index = rest.indexOf(sentinel);
    }
    if (final) {
      const prefixLen = trailingSentinelLength(rest);
      if (prefixLen) rest = rest.slice(0, rest.length - prefixLen);
    }
    // 只剩行尾的换行/空白是哨兵行自带的，别在控制台多打一行；有内容就连换行一起
    // 原样转发（去掉换行会把后面的日志粘到同一行）
    if (rest.trim()) forward(rest);
  };

  // 超长单行（进度条、别的线程拼进来的输出）没有换行，截断只能靠这里。留住的尾巴
  // 有可能本身就是「哨兵 + 一条永不换行的巨型日志」：真实触发行只有几十字节，尾巴
  // 比阈值还长就一定不是触发，继续留着会让 buffer 只增不减、期间的日志全憋住
  // （holdAt 恰好落在 0 时原实现甚至原地不动）。这里放弃这次触发，把哨兵字样抹掉
  // 后整段当日志吐出，只留末尾可能是半截哨兵的前缀等下一个 chunk。
  const flushOverflow = () => {
    if (buffer.length <= PARTIAL_FLUSH_BYTES) return;
    const holdAt = holdFrom(buffer);
    // 截断点之前可能是「日志 + 若干完整哨兵」，照常走行内解析：
    // 多个哨兵连在一起时不会白丢前面的触发
    if (holdAt > 0) handleLine(buffer.slice(0, holdAt), false);
    buffer = buffer.slice(holdAt);
    if (buffer.length <= PARTIAL_FLUSH_BYTES) return;
    const prefixLen = trailingSentinelLength(buffer);
    const head = prefixLen ? buffer.slice(0, buffer.length - prefixLen) : buffer;
    forward(head.split(sentinel).join(''));
    buffer = buffer.slice(head.length);
  };

  const drain = (chunk, flushAll) => {
    buffer += chunk;
    let newlineIndex = buffer.indexOf('\n');
    while (newlineIndex !== -1) {
      const line = buffer.slice(0, newlineIndex + 1);
      buffer = buffer.slice(newlineIndex + 1);
      handleLine(line, false);
      newlineIndex = buffer.indexOf('\n');
    }
    if (flushAll) {
      const tail = buffer;
      buffer = '';
      if (tail) handleLine(tail, true);
      return;
    }
    if (buffer.length > PARTIAL_FLUSH_BYTES) flushOverflow();
  };

  const onData = (chunk) => {
    // 字符串 chunk（外部 setEncoding 过）混进来时先把解码器里剩的字节吐完，保证顺序
    const text = Buffer.isBuffer(chunk)
      ? decoder.write(chunk)
      : `${decoder.end()}${String(chunk)}`;
    drain(text, false);
  };

  const onEnd = () => {
    drain(decoder.end(), true);
  };

  stream.on('data', onData);
  if (typeof stream.on === 'function') stream.on('end', onEnd);

  const stop = () => {
    drain(decoder.end(), true);
    if (typeof stream.off === 'function') {
      stream.off('data', onData);
      stream.off('end', onEnd);
    } else if (typeof stream.removeListener === 'function') {
      stream.removeListener('data', onData);
      stream.removeListener('end', onEnd);
    }
  };

  return { stop, flush: () => drain(decoder.end(), true) };
}

module.exports = {
  PARTIAL_FLUSH_BYTES,
  TRIGGER_SENTINEL,
  createTriggerSniffer,
};
