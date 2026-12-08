'use strict';

const assert = require('node:assert/strict');
const net = require('node:net');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const { setTimeout: delay } = require('node:timers/promises');

const fixture = spawn(process.argv[2], [], { stdio: ['pipe', 'pipe', 'inherit'], windowsHide: true });
const exit = once(fixture, 'exit');
const signal = AbortSignal.timeout(12000);
const key = 'a'.repeat(64);
const control = (route, options = {}) => fetch('http://127.0.0.1:19800/v1/' + route, {
  method: options.method || 'GET', headers: options.noAuth ? {} : { 'X-ElevSafe-Exhibit': key }, signal,
});
async function state() {
  const result = await control('state');
  assert.equal(result.status, 200);
  return (await result.text()).split('\n');
}
async function waitFor(predicate) {
  while (!signal.aborted) {
    const current = await state();
    if (predicate(current)) return current;
    await delay(30);
  }
  throw Error('Timed out waiting for gate state');
}
async function client() {
  const socket = net.createConnection(29172, '127.0.0.1');
  await once(socket, 'connect', { signal });
  return socket;
}
async function noFrame(socket) {
  let bytes = 0;
  const count = data => { bytes += data.length; };
  socket.on('data', count);
  fixture.stdin.write('frame\n');
  await delay(120);
  socket.off('data', count);
  assert.equal(bytes, 0);
}
async function firstFrame(socket) {
  const packet = once(socket, 'data', { signal });
  fixture.stdin.write('frame\n');
  const [data] = await packet;
  assert.ok(data.length >= 52);
  assert.equal(data.readUInt32LE(44), 1);
}

(async () => {
  let socket;
  try {
    await once(fixture.stdout, 'data', { signal });
    const unauth = await control('state', { noAuth: true });
    assert.equal(unauth.status, 403);
    const health = net.createConnection(8000, '127.0.0.1');
    const [healthReply] = await once(health, 'data', { signal });
    assert.match(healthReply.toString(), /HTTP\/1\.1 200 OK[\s\S]*\r\n\r\nOK$/);
    health.destroy();
    fixture.stdin.write('r03/A.pcr\n');
    const first = await waitFor(s => s[1] === 'r03/A.pcr' && s[2] === 'waiting');
    socket = await client();
    await waitFor(s => s[3] === '1');
    await noFrame(socket);
    assert.equal((await control('approve/' + first[0], { method: 'POST' })).status, 200);
    await firstFrame(socket);
    assert.equal((await state())[2], 'streaming');

    const closed = once(socket, 'close', { signal });
    fixture.stdin.write('r03/B.pcr\nr04/A.pcr\n');
    await closed;
    const selected = await waitFor(s => s[1] === 'r04/A.pcr' && s[2] === 'waiting');
    socket = await client();
    await waitFor(s => s[3] === '1');
    assert.equal((await control('approve/' + first[0], { method: 'POST' })).status, 403);
    await noFrame(socket);
    assert.equal((await control('approve/' + selected[0], { method: 'POST' })).status, 200);
    await firstFrame(socket);
    await once(socket, 'close', { signal });
    const expired = await waitFor(s => s[2] === 'waiting' && s[0] !== selected[0]);
    assert.equal(expired[1], selected[1]);
    assert.equal(selected[4], selected[0]);
    assert.equal(expired[4], selected[0]);
    socket = await client();
    await waitFor(s => s[3] === '1');
    assert.equal((await control('approve/' + expired[0], { method: 'POST' })).status, 200);
    await firstFrame(socket);
    const last = once(socket, 'data', { signal });
    fixture.stdin.write('last\n');
    const [lastPacket] = await last;
    assert.equal(lastPacket.readUInt32LE(44), 2);
    const finished = await waitFor(s => s[2] === 'completed');
    assert.equal((await control('renew/' + finished[0], { method: 'POST' })).status, 200);
    await noFrame(socket);
    socket.destroy();
    await waitFor(s => s[3] === '0');
    socket = await client();
    const finishedReconnected = await waitFor(s => s[3] === '1');
    assert.equal(finishedReconnected[2], 'completed');
    assert.equal((await control('approve/' + finishedReconnected[0], { method: 'POST' })).status, 403);
    await noFrame(socket);
    const endOfReplay = once(socket, 'close', { signal });
    fixture.stdin.write('replay\n');
    await endOfReplay;
    const replay = await waitFor(s => s[2] === 'waiting' && s[0] !== finishedReconnected[0]);
    assert.equal(replay[1], finished[1]);
    assert.equal(replay[4], replay[0]);
    socket = await client();
    await waitFor(s => s[3] === '1');
    assert.equal((await control('approve/' + replay[0], { method: 'POST' })).status, 200);
    await firstFrame(socket);
    console.log('PASS: authorization, frame zero, lease expiry, one-shot completion, reconnect and explicit replay');
  } finally {
    socket?.destroy();
    fixture.stdin.end('quit\n');
    const [code] = await exit;
    assert.equal(code, 0);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
