const test = require('node:test');
const assert = require('node:assert/strict');
const { PassThrough } = require('node:stream');

const { TRIGGER_SENTINEL, createTriggerSniffer } = require('./childStdoutTriggers');

function createHarness() {
  const source = new PassThrough();
  let forwarded = '';
  const triggered = [];
  const sniffer = createTriggerSniffer({
    stream: source,
    sink: { write: (text) => { forwarded += text; } },
    prefix: '[py] ',
    onTrigger: (action) => triggered.push(action),
  });
  return { source, sniffer, triggered, output: () => forwarded };
}

test('forwards ordinary log lines with the prefix', () => {
  const h = createHarness();
  h.source.write('hello\nworld\n');
  assert.equal(h.output(), '[py] hello\n[py] world\n');
  assert.deepEqual(h.triggered, []);
  h.sniffer.stop();
});

test('extracts the trigger line and keeps it out of the log stream', () => {
  const h = createHarness();
  h.source.write('before\n');
  h.source.write(`${TRIGGER_SENTINEL}askFromServerScreen\n`);
  h.source.write('after\n');

  assert.deepEqual(h.triggered, ['askFromServerScreen']);
  assert.equal(h.output(), '[py] before\n[py] after\n');
  h.sniffer.stop();
});

test('handles a trigger line split across chunks', () => {
  const h = createHarness();
  h.source.write(`\u001eIA_MOUSE_TR`);
  h.source.write(`IGGER\u001fcancelAnswer\n`);

  assert.deepEqual(h.triggered, ['cancelAnswer']);
  assert.equal(h.output(), '');
  h.sniffer.stop();
});

test('keeps CRLF-ish payloads clean', () => {
  const h = createHarness();
  h.source.write(`${TRIGGER_SENTINEL}hardClearSession\r\n`);
  assert.deepEqual(h.triggered, ['hardClearSession']);
  h.sniffer.stop();
});

test('ignores empty or unknown sentinel payloads', () => {
  const h = createHarness();
  h.source.write(`${TRIGGER_SENTINEL}\n`);
  h.source.write(`${TRIGGER_SENTINEL}   \n`);
  assert.deepEqual(h.triggered, []);
  h.sniffer.stop();
});

test('flushes a dangling partial line on stop', () => {
  const h = createHarness();
  h.source.write('no newline at end');
  assert.equal(h.output(), '');
  h.sniffer.stop();
  assert.equal(h.output(), '[py] no newline at end');
});

test('survives a sink that throws', () => {
  let triggered = 0;
  const source = new PassThrough();
  const sniffer = createTriggerSniffer({
    stream: source,
    sink: { write: () => { throw new Error('closed'); } },
    onTrigger: () => { triggered += 1; },
  });
  assert.doesNotThrow(() => source.write(`x\n${TRIGGER_SENTINEL}cancelAnswer\n`));
  assert.equal(triggered, 1);
  sniffer.stop();
});
