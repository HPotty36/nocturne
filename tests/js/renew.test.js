import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

// src/renew.js is the rule the build puts inside the page's script: when an open page loads itself again for a
// new stamp. It runs here as it is.
const ctx = vm.createContext({});
vm.runInContext(readFileSync(new URL('../../src/renew.js', import.meta.url), 'utf8'), ctx);
const { renewDue, RETRY } = { renewDue: ctx.renewDue, RETRY: vm.runInContext('RETRY', ctx) };
const NOW = 1800000000000;

test('a stamp not tried yet is due at once', () => {
  for (const saved of [null, undefined, '', 'aaaaaaaaaaaa ' + NOW, 'aaaaaaaaaaaa']) {
    assert.equal(renewDue(saved, 'bbbbbbbbbbbb', NOW), true, String(saved));
  }
});

test('the same stamp is not tried again straight away: no loading in circles', () => {
  assert.equal(renewDue('bbbbbbbbbbbb ' + NOW, 'bbbbbbbbbbbb', NOW), false);
  assert.equal(renewDue('bbbbbbbbbbbb ' + (NOW - RETRY + 1), 'bbbbbbbbbbbb', NOW), false);
});

test('the same stamp is tried again later: an old page that came back is not kept for good', () => {
  assert.equal(RETRY, 120000);
  assert.equal(renewDue('bbbbbbbbbbbb ' + (NOW - RETRY), 'bbbbbbbbbbbb', NOW), true);
  assert.equal(renewDue('bbbbbbbbbbbb ' + (NOW - 10 * RETRY), 'bbbbbbbbbbbb', NOW), true);
});

test('a mark with no readable time is due (an older page wrote the stamp alone)', () => {
  assert.equal(renewDue('bbbbbbbbbbbb', 'bbbbbbbbbbbb', NOW), true);
  assert.equal(renewDue('bbbbbbbbbbbb x', 'bbbbbbbbbbbb', NOW), true);
});
