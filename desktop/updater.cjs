const CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000;
const INITIAL_CHECK_DELAY_MS = 15_000;

function setupWindowsUpdater({
  app,
  autoUpdater,
  dialog,
  getWindow,
  logger = console,
  platform = process.platform,
}) {
  if (platform !== 'win32' || !app.isPackaged) return () => {};

  autoUpdater.autoDownload = false;
  autoUpdater.autoInstallOnAppQuit = false;
  let promptOpen = false;
  let downloading = false;
  let checkInProgress = false;

  const showDialog = options => {
    const window = getWindow();
    return window
      ? dialog.showMessageBox(window, options)
      : dialog.showMessageBox(options);
  };

  const checkForUpdates = async () => {
    if (checkInProgress) return;
    checkInProgress = true;
    try {
      await autoUpdater.checkForUpdates();
    } catch (error) {
      logger.warn('FKJOB update check failed:', error);
    } finally {
      checkInProgress = false;
    }
  };

  autoUpdater.on('update-available', async info => {
    if (promptOpen) return;
    promptOpen = true;
    try {
      const result = await showDialog({
        type: 'info',
        title: 'FKJOB 有可用更新',
        message: `发现 FKJOB ${info.version}。`,
        detail: '下载完成后可以立即重启安装，也可以稍后在退出应用时安装。',
        buttons: ['下载更新', '稍后'],
        defaultId: 0,
        cancelId: 1,
      });
      if (result.response !== 0) return;
      promptOpen = false;
      downloading = true;
      await autoUpdater.downloadUpdate();
    } catch (error) {
      downloading = false;
      logger.warn('FKJOB update download failed:', error);
    } finally {
      promptOpen = false;
    }
  });

  autoUpdater.on('download-progress', progress => {
    const window = getWindow();
    if (window && !window.isDestroyed()) {
      window.setProgressBar(Math.min(1, Math.max(0, progress.percent / 100)));
    }
  });

  autoUpdater.on('update-downloaded', async info => {
    downloading = false;
    const window = getWindow();
    if (window && !window.isDestroyed()) window.setProgressBar(-1);
    if (promptOpen) return;
    promptOpen = true;
    try {
      const result = await showDialog({
        type: 'info',
        title: 'FKJOB 更新已下载',
        message: `FKJOB ${info.version} 已准备就绪。`,
        detail: '重启应用即可完成安装。',
        buttons: ['立即重启并安装', '稍后，退出时安装'],
        defaultId: 0,
        cancelId: 1,
      });
      if (result.response === 0) {
        autoUpdater.quitAndInstall(true, true);
      } else {
        autoUpdater.autoInstallOnAppQuit = true;
      }
    } catch (error) {
      logger.warn('FKJOB update install prompt failed:', error);
    } finally {
      promptOpen = false;
    }
  });

  autoUpdater.on('error', error => {
    const window = getWindow();
    if (window && !window.isDestroyed()) window.setProgressBar(-1);
    if (downloading) {
      downloading = false;
      void showDialog({
        type: 'error',
        title: 'FKJOB 更新失败',
        message: '更新文件未能完整下载。',
        detail: '请检查网络连接，稍后重新打开 FKJOB 再试。',
        buttons: ['确定'],
      }).catch(dialogError => logger.warn('FKJOB update error dialog failed:', dialogError));
    }
    logger.warn('FKJOB updater error:', error);
  });

  const initialCheck = setTimeout(() => void checkForUpdates(), INITIAL_CHECK_DELAY_MS);
  const interval = setInterval(() => void checkForUpdates(), CHECK_INTERVAL_MS);
  return () => {
    clearTimeout(initialCheck);
    clearInterval(interval);
  };
}

module.exports = { setupWindowsUpdater };
