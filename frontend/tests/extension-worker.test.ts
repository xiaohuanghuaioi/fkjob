import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

import { expect, it, vi } from 'vitest';

const source = readFileSync(
  new URL('../../extension/worker.js', import.meta.url),
  'utf8',
);

it('checks the local stop before inspecting or navigating any BOSS tab', async () => {
  const guard = { code: 'BOSS_ACCESS_RESTRICTED', active: true };
  const tabs = { get: vi.fn(), update: vi.fn() };
  const scripting = { executeScript: vi.fn() };
  const storage = {
    get: vi
      .fn()
      .mockResolvedValue({ connected: true, tabId: 1, token: 'test', armed: true }),
    set: vi.fn().mockResolvedValue(undefined),
  };
  const fetch = vi.fn().mockResolvedValue({
    ok: true,
    json: () => Promise.resolve({ accessGuard: guard, message: '访问保护已暂停任务' }),
  });
  const listener = { addListener: vi.fn() };
  const context = {
    chrome: {
      storage: { local: storage },
      tabs,
      scripting,
      runtime: { onInstalled: listener, onStartup: listener, onMessage: listener },
      alarms: { onAlarm: listener, create: vi.fn() },
    },
    fetch,
  };
  const runTick = runInNewContext(
    source + '\ntick;',
    context,
  ) as () => Promise<unknown>;
  expect(await runTick()).toEqual({ message: '访问保护已暂停任务' });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][0]).toBe('http://127.0.0.1:4318/api/bridge/access');
  expect(tabs.get).not.toHaveBeenCalled();
  expect(tabs.update).not.toHaveBeenCalled();
  expect(scripting.executeScript).not.toHaveBeenCalled();
  expect(storage.set).toHaveBeenCalledWith({
    armed: false,
    lastStatus: '访问保护已暂停任务',
  });
});

it('does not claim or execute a command while the connected tab is inactive', async () => {
  const update = vi.fn();
  const executeScript = vi.fn();
  const listener = { addListener: vi.fn() };
  const fetch = vi.fn().mockResolvedValue({
    ok: true,
    json: () => Promise.resolve({ pacing: { waitSeconds: 0 } }),
  });
  const runTick = runInNewContext(source + '\ntick;', {
    chrome: {
      storage: {
        local: {
          get: vi.fn().mockResolvedValue({ connected: true, tabId: 1 }),
          set: vi.fn(),
        },
      },
      tabs: {
        get: vi.fn().mockResolvedValue({
          url: 'https://www.zhipin.com/web/geek/jobs',
          active: false,
        }),
        update,
      },
      scripting: { executeScript },
      runtime: { onInstalled: listener, onStartup: listener, onMessage: listener },
      alarms: { onAlarm: listener },
    },
    fetch,
  }) as () => Promise<unknown>;
  expect(await runTick()).toEqual({
    message: '操作标签页已切到后台，请切回 BOSS 后继续',
  });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(executeScript).not.toHaveBeenCalled();
  expect(update).not.toHaveBeenCalled();
});

it('rests locally without touching BOSS or revoking send permission, then continues', async () => {
  const tabs = {
    get: vi.fn().mockResolvedValue({ url: 'https://www.zhipin.com/web/geek/chat' }),
    update: vi.fn(),
  };
  const executeScript = vi
    .fn()
    .mockResolvedValueOnce([])
    .mockResolvedValueOnce([
      { result: { ok: true, data: { state: 'connected', accountId: 'fixture' } } },
    ])
    .mockResolvedValueOnce([])
    .mockResolvedValueOnce([{ result: { ok: true, data: 150 } }])
    .mockResolvedValueOnce([])
    .mockResolvedValueOnce([{ result: { ok: true, data: [] } }]);
  const storage = {
    get: vi
      .fn()
      .mockResolvedValue({ connected: true, tabId: 1, token: 'test', armed: true }),
    set: vi.fn().mockResolvedValue(undefined),
  };
  let resting = true;
  const bodies: unknown[] = [];
  const fetch = vi.fn((url: string, init: { body?: string }) => {
    let data: unknown = {};
    if (url.endsWith('/access'))
      data = {
        pacing: {
          waitSeconds: resting ? 180 : 0,
          scrollIntervalMs: 5000,
          message: '连续操作后休息，约 180 秒后继续',
        },
      };
    if (url.endsWith('/next'))
      data = {
        command: { id: 'fixture', type: 'messages', args: { jobs: [] } },
      };
    if (init.body) bodies.push(JSON.parse(init.body) as unknown);
    return Promise.resolve({ ok: true, json: () => Promise.resolve(data) });
  });
  const listener = { addListener: vi.fn() };
  const runTick = runInNewContext(source + '\ntick;', {
    chrome: {
      storage: { local: storage },
      tabs,
      scripting: { executeScript },
      runtime: { onInstalled: listener, onStartup: listener, onMessage: listener },
      alarms: { onAlarm: listener, create: vi.fn() },
    },
    fetch,
  }) as () => Promise<unknown>;
  expect(await runTick()).toEqual({ message: '连续操作后休息，约 180 秒后继续' });
  expect(tabs.get).not.toHaveBeenCalled();
  expect(executeScript).not.toHaveBeenCalled();
  expect(storage.set).toHaveBeenCalledWith({
    lastStatus: '连续操作后休息，约 180 秒后继续',
  });
  resting = false;
  await runTick();
  expect(tabs.get).toHaveBeenCalledTimes(1);
  expect(tabs.update).not.toHaveBeenCalled();
  const calls = executeScript.mock.calls as unknown as [{ args?: [string, unknown] }][];
  expect(calls.at(-1)?.[0].args).toMatchObject([
    'messages',
    {
      jobs: [],
      _accountId: 'fixture',
      _pacing: { scrollIntervalMs: 5000 },
    },
  ]);
  expect(bodies).toContainEqual(expect.objectContaining({ armed: true }));
  expect(storage.set).not.toHaveBeenCalledWith(
    expect.objectContaining({ armed: false }),
  );
});

it.each([false, true])(
  'continues paced list loading after a new navigation (%s) and reuses the tab afterwards',
  async needsNavigation => {
    let currentUrl = needsNavigation
      ? 'https://www.zhipin.com/shanghai/'
      : 'https://www.zhipin.com/web/geek/jobs?query=React&city=101220100';
    const tabs = {
      get: vi.fn(() => Promise.resolve({ url: currentUrl, status: 'complete' })),
      update: vi.fn((_tabId: number, update: { url: string }) => {
        currentUrl = update.url;
        return Promise.resolve();
      }),
    };
    const storage = {
      get: vi
        .fn()
        .mockResolvedValue({ connected: true, tabId: 1, token: 'test', armed: true }),
      set: vi.fn().mockResolvedValue(undefined),
    };
    const executeScript = vi.fn((details: { args?: [string, unknown] }) =>
      Promise.resolve(
        details.args
          ? [
              {
                result: {
                  ok: true,
                  data: details.args[0] === 'session' ? { state: 'connected' } : [],
                },
              },
            ]
          : [],
      ),
    );
    const fetch = vi.fn((url: string) =>
      Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve(
            url.endsWith('/next')
              ? {
                  command: {
                    id: 'search-fixture',
                    type: 'search',
                    args: {
                      query: 'React',
                      city: '合肥',
                      cityCode: '101220100',
                      maxJobs: 150,
                    },
                  },
                }
              : { pacing: { waitSeconds: 0, scrollIntervalMs: 5000 } },
          ),
      }),
    );
    const listener = { addListener: vi.fn() };
    const runTick = runInNewContext(source + '\ntick;', {
      chrome: {
        storage: { local: storage },
        tabs,
        scripting: { executeScript },
        runtime: { onInstalled: listener, onStartup: listener, onMessage: listener },
        alarms: { onAlarm: listener, create: vi.fn() },
      },
      fetch,
      URL,
    }) as () => Promise<unknown>;
    await runTick();
    await runTick();
    expect(tabs.update).toHaveBeenCalledTimes(needsNavigation ? 1 : 0);
    expect(new URL(currentUrl).searchParams.get('city')).toBe('101220100');
    const reads = executeScript.mock.calls.filter(
      ([details]) => details.args?.[0] === 'search',
    );
    expect(reads).toHaveLength(2);
    expect(reads[0][0].args?.[1]).toMatchObject({ maxJobs: 150 });
    expect(reads[1][0].args?.[1]).not.toHaveProperty('maxPages');
    expect(storage.set).not.toHaveBeenCalledWith(
      expect.objectContaining({ armed: false }),
    );
  },
);

it('blocks automatic company-detail navigation without updating the site tab', async () => {
  const update = vi.fn();
  const listener = { addListener: vi.fn() };
  const navigate = runInNewContext(source + '\nnavigate;', {
    chrome: {
      tabs: { update },
      runtime: { onInstalled: listener, onStartup: listener, onMessage: listener },
      alarms: { onAlarm: listener },
    },
    URL,
  }) as (tab: number, url: string) => Promise<void>;
  await expect(
    navigate(1, 'https://www.zhipin.com/gongsi/fixture.html'),
  ).rejects.toThrow('已关闭公司详情自动访问');
  expect(update).not.toHaveBeenCalled();
});
