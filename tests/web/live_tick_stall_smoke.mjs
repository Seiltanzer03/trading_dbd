import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync('seiltanzer/web/js/app.js', 'utf8');
const code = source.slice(source.indexOf('function setWsDot('), source.indexOf('function onTick('));
const dot = {}, banner = { hidden: true };
const timers = new Map();
let socket, id = 0;
const context = {
  $: key => key === '#ws-status' ? dot : banner, S: { wsOk: false },
  WebSocket: class { constructor() { socket = this; } },
  console: {log() {}, warn() {}}, location: {}, onTick() {},
  setTimeout(fn, delay) { timers.set(++id, { fn, delay }); return id; },
  clearTimeout(key) { timers.delete(key); },
};
vm.runInNewContext(code + '\nconnectWS();', context);
socket.onopen();
assert.equal(context.S.wsOk, false);
const send = ts => socket.onmessage({data: JSON.stringify({ts})});
send(101);
send(102);
assert.equal(context.S.wsOk, true);
assert.equal(timers.size, 1);
const [timer] = timers.values();
assert.equal(timer.delay, 30000);
timer.fn();
assert.equal(context.S.wsOk, false);
assert.equal(banner.hidden, false);
assert.match(banner.textContent, /30/);
send(101);
send(102);
assert.equal(context.S.wsOk, false);
assert.equal(context.S.tick.ts, 102);
send(103);
assert.equal(context.S.wsOk, true);
assert.equal(banner.hidden, true);
socket.onclose({});
assert.equal(context.S.wsOk, false);
assert.deepEqual([...timers.values()].map(t => t.delay), [2000]);
