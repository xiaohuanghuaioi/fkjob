const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const test = require('node:test');

const { setupWindowsUpdater } = require('./updater.cjs');

function createHarness({ packaged = true, platform = 'win32', answers = [0, 0] } = {}) {
  const updater = new EventEmitter();
  updater.checkForUpdates = async () => {};
  updater.downloadUpdate = async () => {};
  updater.quitAndInstall = () => {};
  const dialogs = [];
  const dialog = {
    showMessageBox: async (...args) => {
      dialogs.push(args.at(-1));
      return { response: answers.shift() ?? 1 };
    },
  };
  const progress = [];
  const window = {
    isDestroyed: () => false,
    setProgressBar: value => progress.push(value),
  };
  const warnings = [];
  const stop = setupWindowsUpdater({
    app: { isPackaged: packaged },
    autoUpdater: updater,
    dialog,
    getWindow: () => window,
    logger: { warn: (...args) => warnings.push(args) },
    platform,
  });
  return { updater, dialogs, progress, warnings, stop };
}

test('checks packaged Windows updates and downloads only after user confirmation', async () => {
  const harness = createHarness();
  let downloaded = 0;
  harness.updater.downloadUpdate = async () => {
    downloaded += 1;
  };
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(harness.updater.autoDownload, false);
  harness.updater.emit('update-available', { version: '0.1.2' });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(harness.dialogs[0].buttons[0], '下载更新');
  assert.equal(downloaded, 1);
  assert.equal(harness.updater.autoInstallOnAppQuit, false);
  harness.stop();
});

test('asks before restarting to install a downloaded update', async () => {
  const harness = createHarness({ answers: [0, 0] });
  harness.updater.quitAndInstall = () => {
    harness.updater.didInstall = true;
  };
  harness.updater.emit('update-available', { version: '0.1.2' });
  await new Promise(resolve => setImmediate(resolve));
  harness.updater.emit('update-downloaded', { version: '0.1.2' });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(harness.dialogs[1].buttons[0], '立即重启并安装');
  assert.equal(harness.updater.didInstall, true);
  harness.stop();
});

test('does not register an updater for unpackaged or macOS builds', () => {
  const unpackaged = createHarness({ packaged: false });
  const mac = createHarness({ platform: 'darwin' });
  assert.equal(unpackaged.updater.listenerCount('update-available'), 0);
  assert.equal(mac.updater.listenerCount('update-available'), 0);
  unpackaged.stop();
  mac.stop();
});
