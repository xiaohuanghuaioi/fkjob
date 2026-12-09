const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { randomBytes } = require('node:crypto');
const { once } = require('node:events');
const { mkdtemp, rm } = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const readline = require('node:readline');
const { setTimeout: delay } = require('node:timers/promises');

async function smoke() {
  const data = await mkdtemp(path.join(os.tmpdir(), 'fkjob-桌面-'));
  const token = randomBytes(32).toString('hex');
  const name = process.platform === 'win32' ? 'fkjob-backend.exe' : 'fkjob-backend';
  const child = spawn(path.join(__dirname, 'runtime', 'fkjob-backend', name), [
    '--data-dir', data, '--web-dir', path.resolve(__dirname, '../frontend/dist'),
  ], {
    cwd: data, env: { ...process.env, FKJOB_DESKTOP_TOKEN: token },
    stdio: ['pipe', 'pipe', 'inherit'], windowsHide: true,
  });
  const exited = once(child, 'close');
  void exited.catch(() => {});
  child.stdin.on('error', () => {});
  const lines = readline.createInterface({ input: child.stdout });
  const timer = setTimeout(() => child.kill(), 60_000);
  try {
    let origin;
    for await (const line of lines) {
      const match = /^FKJOB_PORT=(\d+)$/.exec(line);
      if (match) {
        origin = `http://127.0.0.1:${match[1]}`;
        break;
      }
    }
    assert.ok(origin, 'backend did not announce its port');
    const headers = { 'X-FKJOB-Desktop': token };
    let response;
    for (let attempt = 0; attempt < 80; attempt++) {
      response = await fetch(origin + '/api/health', { headers }).catch(() => null);
      if (response?.ok) break;
      if (child.exitCode !== null) break;
      await delay(250);
    }
    assert.equal(response?.status, 200);
    assert.equal((await fetch(origin + '/api/library')).status, 403);
    assert.match(await (await fetch(origin, { headers })).text(), /id="root"/);
    assert.deepEqual(await (await fetch(origin + '/api/library', { headers })).json(), { documents: [] });
    const upload = await fetch(origin + '/api/library', {
      method: 'POST', headers: { ...headers, 'Content-Type': 'application/json' },
      body: JSON.stringify({ filename: '简历.md', fileData: Buffer.from('# 简历\n工作经历').toString('base64') }),
    });
    assert.equal(upload.status, 200);
    const document = await upload.json();
    const evidence = await fetch(`${origin}/api/library/${document.id}/evidence`, {
      method: 'POST', headers: { ...headers, 'Content-Type': 'application/json' },
      body: JSON.stringify({ project: '经历', excerpt: '工作经历' }),
    });
    assert.equal(evidence.status, 200);
    child.stdin.end();
    const [code] = await exited;
    assert.equal(code, 0, 'bundled backend did not shut down cleanly');
    console.log('Packaged backend, desktop access, UTF-8 upload and clean shutdown passed.');
  } finally {
    clearTimeout(timer);
    child.stdin.end();
    if (child.exitCode === null && child.signalCode === null) child.kill();
    await exited.catch(() => {});
    await rm(data, { recursive: true, force: true });
  }
}

smoke().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
