import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

// src/renew.js is the rule the build puts inside the page's script: when an open page loads itself again for a
// new stamp, and where it finds the mark of its last try. It runs here as it is.
const ctx = vm.createContext({});
vm.runInContext(readFileSync(new URL('../../src/renew.js', import.meta.url), 'utf8'), ctx);
const { renewDue, renewMark } = ctx;
const [GAP, RETRY] = [vm.runInContext('GAP', ctx), vm.runInContext('RETRY', ctx)];
const NOW = 1800000000000;
const A = 'aaaaaaaaaaaa';
const B = 'bbbbbbbbbbbb';

test('with no try remembered a new stamp is due at once', () => {
  for (const mark of [null, undefined, '']) assert.equal(renewDue(mark, B, NOW), true, String(mark));
});

test('nothing is tried within the gap of the last try, whatever the stamp: no loading in circles', () => {
  assert.deepEqual([GAP, RETRY], [30000, 120000]);
  assert.equal(renewDue(`${B} ${NOW}`, B, NOW), false);
  assert.equal(renewDue(`${A} ${NOW}`, B, NOW), false);            // page and version.txt swapping back and forth
  assert.equal(renewDue(`${A} ${NOW - GAP + 1}`, B, NOW), false);
});

test('another stamp is due once the gap has passed', () => {
  assert.equal(renewDue(`${A} ${NOW - GAP}`, B, NOW), true);
});

test('the same stamp waits longer, then is tried again: an old page that came back is not kept for good', () => {
  assert.equal(renewDue(`${B} ${NOW - GAP}`, B, NOW), false);
  assert.equal(renewDue(`${B} ${NOW - RETRY + 1}`, B, NOW), false);
  assert.equal(renewDue(`${B} ${NOW - RETRY}`, B, NOW), true);
  assert.equal(renewDue(`${B} ${NOW - 10 * RETRY}`, B, NOW), true);
});

test('a mark whose time cannot be used holds nothing back', () => {
  for (const time of ['', 'x', 'NaN', String(NOW + 1), String(NOW + 86400000), 'Infinity', '1e999']) {
    assert.equal(renewDue(`${B} ${time}`.trim(), B, NOW), true, time);  // none, not a number, or in the future
  }
});

test('the mark is read from storage, else from the history step', () => {
  const throws = () => { throw new Error('blocked'); };
  assert.equal(renewMark(() => 'in storage', { stamp: 'in history' }), 'in storage');
  assert.equal(renewMark(() => null, { stamp: 'in history' }), 'in history');   // reading works, writing did not
  assert.equal(renewMark(throws, { stamp: 'in history' }), 'in history');       // storage blocked
  assert.equal(renewMark(throws, { viewer: 'a1' }), null);
  assert.equal(renewMark(() => null, null), null);
});

test('with a mark in both places the later try counts', () => {
  // storage took writes once and then stopped: its old mark must not hide the try just noted on the history step
  const old = `${A} ${NOW - 3600000}`;
  const fresh = `${B} ${NOW}`;
  assert.equal(renewMark(() => old, { stamp: fresh }), fresh);
  assert.equal(renewDue(renewMark(() => old, { stamp: fresh }), B, NOW), false);  // so the page does not load in circles
  assert.equal(renewMark(() => fresh, { stamp: old }), fresh);
  assert.equal(renewMark(() => `${A} ${NOW}`, { stamp: `${B} ${NOW}` }), `${A} ${NOW}`);  // a tie: storage
  assert.equal(renewMark(() => fresh, { stamp: 'no time' }), fresh);
});
