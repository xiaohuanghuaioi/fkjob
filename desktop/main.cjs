const { app, BrowserWindow, dialog, session, shell } = require('electron');
const { spawn } = require('node:child_process');
const { randomBytes } = require('node:crypto');
const { createWriteStream, mkdirSync } = require('node:fs');
const path = require('node:path');
const readline = require('node:readline');
const { setTimeout: delay } = require('node:timers/promises');

let backend;
let window;
let origin;
let quitting = false;
const token = randomBytes(32).toString('hex');

async function startBackend() {
  const dataDir = path.join(app.getPath('userData'), 'workspace');
  mkdirSync(dataDir, { recursive: true });
  const log = createWriteStream(path.join(dataDir, 'backend.log'), { flags: 'w' });
  log.on('error', error => console.error(error));
  const resources = process.resourcesPath;
  const executable = process.platform === 'win32' ? 'fkjob-backend.exe' : 'fkjob-backend';
  const env = { ...process.env, FKJOB_DESKTOP_TOKEN: token, PYTHONUTF8: '1' };
  backend = spawn(path.join(resources, 'backend', executable), [
    '--data-dir', dataDir, '--web-dir', path.join(resources, 'web'),
  ], { cwd: dataDir, env, stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true });
  backend.stdin.on('error', () => {});
  backend.stderr.pipe(log, { end: false });
  const lines = readline.createInterface({ input: backend.stdout });
  const child = backend;
  const port = new Promise((resolve, reject) => {
    const timeout = setTimeout(() => reject(new Error('后端启动超时')), 45_000);
    child.once('error', reject);
    child.once('close', code => {
      clearTimeout(timeout);
      log.end();
      backend = undefined;
      reject(new Error(`后端进程退出（${code ?? 'signal'}）`));
      if (origin && !quitting) {
        dialog.showErrorBox('FKJOB 后端已退出', `请重新打开应用。日志位于\n${dataDir}`);
        app.quit();
      }
    });
    lines.on('line', line => {
      log.write(line + '\n');
      const match = /^FKJOB_PORT=(\d{1,5})$/.exec(line);
      if (match) {
        clearTimeout(timeout);
        resolve(Number(match[1]));
      }
    });
  });
  const localOrigin = `http://127.0.0.1:${await port}`;
  const deadline = Date.now() + 45_000;
  while (backend && !quitting && Date.now() < deadline) {
    try {
      const response = await fetch(`${localOrigin}/api/health`, {
        headers: { 'X-FKJOB-Desktop': token }, signal: AbortSignal.timeout(1_000),
        redirect: 'error',
      });
      if (response.ok && (await response.json()).ok === true) return localOrigin;
    } catch {
      // The process announces its reserved port before storage initialization finishes.
    }
    await delay(200);
  }
  throw new Error('本地服务未就绪');
}

async function openWindow() {
  const profile = session.fromPartition('persist:fkjob');
  profile.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  profile.setPermissionCheckHandler(() => false);
  profile.webRequest.onBeforeSendHeaders({ urls: ['http://127.0.0.1/*'] }, (details, callback) => {
    const requestHeaders = details.requestHeaders;
    if (new URL(details.url).origin === origin) requestHeaders['X-FKJOB-Desktop'] = token;
    callback({ requestHeaders });
  });
  window = new BrowserWindow({
    title: 'FKJOB', width: 1280, height: 850, minWidth: 475, minHeight: 500, show: false,
    webPreferences: { session: profile, sandbox: true, contextIsolation: true, nodeIntegration: false },
  });
  window.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\//i.test(url) && new URL(url).origin !== origin) {
      void shell.openExternal(url).catch(error => console.error(error));
    }
    return { action: 'deny' };
  });
  for (const event of ['will-navigate', 'will-redirect']) {
    window.webContents.on(event, navigation => {
      if (new URL(navigation.url).origin !== origin) navigation.preventDefault();
    });
  }
  window.on('closed', () => { window = undefined; });
  window.once('ready-to-show', () => window?.show());
  await window.loadURL(origin);
}

function startUpdater() {
  if (process.platform !== 'win32' || !app.isPackaged) return;
  const { autoUpdater } = require('electron-updater');
  const { setupWindowsUpdater } = require('./updater.cjs');
  setupWindowsUpdater({ app, autoUpdater, dialog, getWindow: () => window });
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (window?.isMinimized()) window.restore();
    window?.focus();
  });
  app.on('window-all-closed', () => app.quit());
  app.on('before-quit', event => {
    if (quitting && backend) {
      event.preventDefault();
      return;
    }
    quitting = true;
    const child = backend;
    if (!child) return;
    event.preventDefault();
    child.stdin.end();
    const timeout = setTimeout(() => child.kill(), 10_000);
    child.once('close', () => {
      clearTimeout(timeout);
      app.quit();
    });
  });
  app.whenReady().then(async () => {
    origin = await startBackend();
    if (!quitting) {
      await openWindow();
      startUpdater();
    }
  }).catch(error => {
    if (!quitting) {
      dialog.showErrorBox('FKJOB 无法启动', `${error.message}\n日志位于\n${app.getPath('userData')}/workspace/backend.log`);
      app.quit();
    }
  });
}
