const test = require('node:test');
const assert = require('node:assert/strict');

const { findMissingShortcuts } = require('./shortcutHealth');

const shortcuts = {
  hideOrShowWindow: { key: 'CommandOrControl+B' },
  toggleInterviewOverlay: { key: 'CommandOrControl+O' },
  focusPrevTab: { key: 'CommandOrControl+Left' },
};

test('reports shortcuts that should be live but are not registered', () => {
  const missing = findMissingShortcuts(shortcuts, {
    shouldManage: () => true,
    isRegistered: (key) => key !== 'CommandOrControl+O',
  });
  assert.deepEqual(missing, ['toggleInterviewOverlay']);
});

test('ignores actions that are not applicable in the current context', () => {
  const missing = findMissingShortcuts(shortcuts, {
    shouldManage: (action) => action !== 'focusPrevTab',
    isRegistered: () => false,
  });
  assert.deepEqual(missing, ['hideOrShowWindow', 'toggleInterviewOverlay']);
});

test('returns nothing when everything is registered', () => {
  const missing = findMissingShortcuts(shortcuts, {
    shouldManage: () => true,
    isRegistered: () => true,
  });
  assert.deepEqual(missing, []);
});

test('treats a throwing isRegistered as still registered', () => {
  const missing = findMissingShortcuts(shortcuts, {
    shouldManage: () => true,
    isRegistered: () => { throw new Error('unsupported'); },
  });
  assert.deepEqual(missing, []);
});

test('skips entries without a usable key and tolerates bad input', () => {
  const missing = findMissingShortcuts(
    { a: { key: '   ' }, b: {}, c: null, d: { key: 'CommandOrControl+K' } },
    { shouldManage: () => true, isRegistered: () => false },
  );
  assert.deepEqual(missing, ['d']);

  assert.deepEqual(findMissingShortcuts(null, { shouldManage: () => true, isRegistered: () => false }), []);
  assert.deepEqual(findMissingShortcuts(shortcuts, {}), []);
});
