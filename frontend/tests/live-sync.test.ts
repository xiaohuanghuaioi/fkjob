// @vitest-environment happy-dom
import { createElement } from 'react';

import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import type { Dashboard, StateUpdate, Transcript } from '../shared/types';
import { useAgent } from '../src/features/agent/use-agent';

vi.mock('../src/components/ui/toast', () => ({ toast: { add: vi.fn() } }));

class Stream extends EventTarget {
  static instances: Stream[] = [];
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  closed = false;
  readonly url: string;
  constructor(url: string) {
    super();
    this.url = url;
    Stream.instances.push(this);
  }
  close() {
    this.closed = true;
  }
  emit(type: string, data: unknown) {
    this.dispatchEvent(new MessageEvent(type, { data: JSON.stringify(data) }));
  }
}

const snapshot = () =>
  ({
    eventCursor: 451,
    syncCursor: 451,
    conversations: [
      { id: 'chat', title: '原标题', mode: 'live', createdAt: '2026-11-01' },
    ],
    tasks: [
      {
        id: 'run',
        conversationId: 'chat',
        status: 'completed',
        createdAt: '2026-11-01',
        mode: 'live',
      },
    ],
    bridge: { connected: false },
    jobs: [],
    greetingBatches: [],
    threads: [],
    resumes: [],
    events: [],
    stats: { jobs: 0, matched: 0, contacted: 0, replies: 0 },
  }) as unknown as Dashboard;
const transcript = () =>
  ({
    ...snapshot().conversations[0],
    tasks: snapshot().tasks,
    messages: [],
  }) as Transcript;

let client: QueryClient;
let reads: string[];
let readData: Dashboard;
let blocked: boolean;
let unblock: (() => void) | undefined;

beforeEach(() => {
  vi.useFakeTimers();
  Stream.instances = [];
  reads = [];
  readData = snapshot();
  blocked = false;
  unblock = undefined;
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  vi.stubGlobal('EventSource', Stream);
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      if (!init?.method) {
        reads.push(url);
        if (blocked && url.includes('/dashboard'))
          await new Promise<void>(resolve => {
            unblock = resolve;
          });
        return {
          ok: true,
          json: () =>
            Promise.resolve(
              url.includes('/dashboard')
                ? readData
                : url.includes('/sync?')
                  ? {
                      from: readData.syncCursor,
                      cursor: readData.syncCursor,
                      changes: [],
                      events: [],
                    }
                  : transcript(),
            ),
        };
      }
      const body = init.body
        ? (JSON.parse(init.body as string) as { title: string })
        : undefined;
      return {
        ok: true,
        json: () =>
          Promise.resolve(
            init.method === 'DELETE'
              ? { ok: true, taskIds: ['run'] }
              : {
                  ...snapshot().conversations[0],
                  title: body?.title,
                  updatedAt: '2026-11-12',
                },
          ),
      };
    }),
  );
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function mount(data = snapshot(), id: string | null = 'chat') {
  readData = data;
  client.setQueryData(['dashboard', 'live'], data);
  client.setQueryData(['conversation', 'chat'], transcript());
  const hook = renderHook(() => useAgent('live', id), {
    wrapper: ({ children }) => createElement(QueryClientProvider, { client }, children),
  });
  await act(async () => {
    Stream.instances.at(-1)?.onopen?.();
    await Promise.resolve();
  });
  return hook;
}
const dashboardReads = () => reads.filter(url => url.includes('/dashboard')).length;
const update = (cursor: number, from = cursor - 1) =>
  ({
    from,
    cursor,
    changes: [
      {
        kind: 'task',
        id: 'run',
        replace: false,
        data: { message: '进度' + cursor },
        unset: [],
        scope: { mode: 'live', conversationId: 'chat' },
      },
    ],
    events: [],
  }) satisfies StateUpdate;

it('starts the stream after the snapshot cursor and stays idle without polling', async () => {
  await mount();
  expect(Stream.instances.at(-1)?.url).toBe('/api/events?after=451');
  await act(async () => {
    await vi.advanceTimersByTimeAsync(60000);
  });
  expect(reads).toEqual([]);
  await act(async () => {
    Stream.instances.at(-1)?.onerror?.();
    await Promise.resolve();
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(60000);
  });
  expect(reads).toEqual([]);
});

it('applies repeated push updates without refetching dashboard or transcript', async () => {
  const hook = await mount();
  await act(async () => {
    for (let i = 0; i < 100; i++)
      Stream.instances.at(-1)?.emit('state', update(452 + i));
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(reads).toEqual([]);
  expect(hook.result.current.dashboard.data?.syncCursor).toBe(551);
  expect(hook.result.current.transcript.data?.tasks[0].message).toBe('进度551');
  await act(async () => {
    Stream.instances.at(-1)?.emit('state', update(452));
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(hook.result.current.transcript.data?.tasks[0].message).toBe('进度551');
});

it('a pushed update cancels an older background read without losing the new state', async () => {
  const hook = await mount();
  blocked = true;
  void client.invalidateQueries({ queryKey: ['dashboard'] });
  await act(async () => {
    Stream.instances.at(-1)?.emit('state', update(452));
    await vi.advanceTimersByTimeAsync(10);
  });
  blocked = false;
  await act(async () => {
    unblock?.();
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(hook.result.current.dashboard.data?.syncCursor).toBe(452);
  expect(hook.result.current.dashboard.data?.tasks[0].message).toBe('进度452');
  expect(dashboardReads()).toBe(1);
});

it('uses fallback polling only while disconnected with active work, and stops on reconnect', async () => {
  const data = snapshot();
  data.tasks[0].status = 'in_progress';
  await mount(data);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(16000);
  });
  expect(dashboardReads()).toBe(0);
  await act(async () => {
    Stream.instances.at(-1)?.onerror?.();
    await Promise.resolve();
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(16000);
  });
  expect(dashboardReads()).toBe(0);
  expect(reads.filter(url => url.includes('/sync?'))).toHaveLength(1);
  reads.length = 0;
  await act(async () => {
    Stream.instances.at(-1)?.onopen?.();
    await Promise.resolve();
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(31000);
  });
  expect(dashboardReads()).toBe(0);
});

it('applies connection events to the caches without another dashboard request', async () => {
  const hook = await mount();
  await act(async () => {
    Stream.instances.at(-1)?.emit('connection', {
      connection: { status: 'connected', connected: true },
      bridge: { connected: true, ready: true },
    });
    await Promise.resolve();
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1);
  });
  expect(hook.result.current.dashboard.data?.bridge.connected).toBe(true);
  expect(client.getQueryData(['boss-connection'])).toMatchObject({
    connected: true,
  });
  expect(reads).toEqual([]);
});

it('finishes rename as soon as PATCH succeeds while a dashboard read is blocked', async () => {
  const hook = await mount();
  blocked = true;
  void client.invalidateQueries({ queryKey: ['dashboard'] });
  await act(async () => {
    const result = await hook.result.current.act(
      '/conversations/chat',
      { title: '新标题' },
      '',
      'PATCH',
    );
    expect(result).toMatchObject({ title: '新标题' });
  });
  expect(hook.result.current.pending).toBe(false);
  expect(hook.result.current.dashboard.data?.conversations[0].title).toBe('新标题');
  expect(hook.result.current.transcript.data?.title).toBe('新标题');
  await act(async () => {
    unblock?.();
    await vi.advanceTimersByTimeAsync(100);
  });
  expect(hook.result.current.dashboard.data?.conversations[0].title).toBe('新标题');
});

it('removes a deleted conversation immediately without waiting for the background refresh', async () => {
  const hook = await mount();
  const deleted = vi.fn();
  blocked = true;
  await act(async () => {
    await hook.result.current.deleteConversation('chat', deleted);
  });
  expect(deleted).toHaveBeenCalledOnce();
  expect(hook.result.current.pending).toBe(false);
  expect(hook.result.current.dashboard.data?.conversations).toEqual([]);
  expect(hook.result.current.dashboard.data?.tasks).toEqual([]);
  expect(dashboardReads()).toBe(0);
});

it('rebuilds the snapshot and reconnects from its new cursor after the replay window expires', async () => {
  await mount();
  readData = { ...snapshot(), syncCursor: 2000 };
  await act(async () => {
    Stream.instances.at(-1)?.emit('reset', { reset: true });
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(dashboardReads()).toBe(1);
  expect(Stream.instances).toHaveLength(2);
  expect(Stream.instances[0].closed).toBe(true);
  expect(Stream.instances[1].url).toBe('/api/events?after=2000');
});
