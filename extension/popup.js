const token = document.getElementById('token');
const armed = document.getElementById('armed');
const status = document.getElementById('status');
const workspace = document.getElementById('workspace');
const importButton = document.getElementById('import-liepin');
const liepinPage = /^https:\/\/(?:www\.)?liepin\.com\//;
const bossPage = /^https:\/\/(?:www\.)?zhipin\.com\//;

async function activeTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab;
}

async function init() {
  const [data, tab] = await Promise.all([
    chrome.storage.local.get(['token', 'armed', 'lastStatus']),
    activeTab(),
  ]);
  token.value = data.token || '';
  armed.checked = !!data.armed;
  const isLiepin = liepinPage.test(tab?.url || '');
  document.getElementById('boss-actions').hidden = isLiepin;
  document.getElementById('liepin-actions').hidden = !isLiepin;
  status.textContent = isLiepin ? '' : data.lastStatus || '尚未连接';
}
void init().catch(error => { status.textContent = error.message; });

async function tick() {
  const result = await chrome.runtime.sendMessage({ type: 'TICK' });
  status.textContent = result.message;
}

document.getElementById('connect').onclick = async () => {
  try {
    const tab = await activeTab();
    if (!tab?.id || !bossPage.test(tab.url || '')) throw new Error('请先切换到已登录的 BOSS 页面');
    const pairingCode = token.value.trim();
    if (!pairingCode) throw new Error('请填写工作台配对码');
    await chrome.storage.local.set({ token: pairingCode, armed: armed.checked, tabId: tab.id, connected: true });
    await tick();
  } catch (error) {
    status.textContent = error.message;
  }
};

document.getElementById('tick').onclick = () => {
  void tick().catch(error => { status.textContent = error.message; });
};
armed.onchange = () => void chrome.storage.local.set({ armed: armed.checked });

importButton.onclick = async () => {
  importButton.disabled = true;
  try {
    const pairingCode = token.value.trim();
    if (!pairingCode) throw new Error('请从 FKJOB 的猎聘插件页复制配对码');
    const tab = await activeTab();
    if (!tab?.id || !liepinPage.test(tab.url || '')) throw new Error('请切换到猎聘标签页后再导入');
    status.textContent = '正在读取当前页面…';
    const [read] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ['liepin.js'] });
    const { jobs, message } = read?.result || {};
    if (!jobs?.length) throw new Error(message || '当前页面未返回可导入的职位');
    const response = await fetch('http://127.0.0.1:4318/api/bridge/liepin/import', {
      method: 'POST',
      headers: { Authorization: 'Bearer ' + pairingCode, 'Content-Type': 'application/json' },
      body: JSON.stringify({ jobs }),
    });
    const result = await response.json();
    if (!response.ok) {
      throw new Error(result.error || (typeof result.detail === 'string' ? result.detail : '导入失败，请检查工作台服务和职位信息'));
    }
    await chrome.storage.local.set({ token: pairingCode });
    status.textContent = result.task.message;
    workspace.href = 'http://127.0.0.1:5178/?chat=' + encodeURIComponent(result.task.conversationId);
    workspace.textContent = '查看本批猎聘岗位 ↗';
  } catch (error) {
    status.textContent = error instanceof TypeError ? '连接失败，请确认 FKJOB 工作台已启动' : error.message;
  } finally {
    importButton.disabled = false;
  }
};
