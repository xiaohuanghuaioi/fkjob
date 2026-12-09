import { QueryClient } from '@tanstack/react-query';
import { expect, it } from 'vitest';

import type { Dashboard, StatePatch, StateUpdate, Transcript } from '../shared/types';
import { applyState } from '../src/features/agent/state-cache';
import { createStateSync } from '../src/features/agent/state-sync';

function cache() {
  const client = new QueryClient();
  const data = {
    syncCursor: 10,
    conversations: [
      { id: 'chat', mode: 'live', title: '标题', createdAt: '2026-11-01' },
    ],
    tasks: [
      {
        id: 'task',
        mode: 'live',
        conversationId: 'chat',
        status: 'in_progress',
        createdAt: '2026-11-01',
      },
    ],
    jobs: [
      {
        id: 'job',
        mode: 'live',
        taskIds: ['task'],
        description: 'large JD',
        greeting: 'old',
        match: { score: 80, eligible: true },
        status: 'new',
      },
    ],
    greetingBatches: [],
    resumes: [],
    threads: [],
    events: [],
    bridge: { connected: false },
    quota: { used: 0, reserved: 0, limit: 150, remaining: 150 },
    stats: { jobs: 1, matched: 1, contacted: 0, replies: 0 },
  } as unknown as Dashboard;
  client.setQueryData(['dashboard', 'live'], data);
  client.setQueryData(['conversation', 'chat'], {
    ...data.conversations[0],
    tasks: data.tasks,
    messages: [],
  });
  return client;
}
const patch = (
  kind: StatePatch['kind'],
  id: string,
  data: Record<string, unknown>,
  replace = false,
  mode: 'live' | 'demo' = 'live',
): StatePatch => ({
  kind,
  id,
  data,
  replace,
  unset: [],
  scope: { mode, conversationId: 'chat' },
});
const frame = (changes: StatePatch[], cursor = 11): StateUpdate => ({
  from: 10,
  cursor,
  changes,
  events: [],
});
const dashboard = (client: QueryClient) =>
  client.getQueryData<Dashboard>(['dashboard', 'live']);

it('replays send batch receipts, keeps them on refresh and removes deleted task receipts', () => {
  const client = cache();
  applyState(
    client,
    'live',
    frame([
      patch(
        'contact_batch',
        'batch',
        {
          id: 'batch',
          taskId: 'task',
          mode: 'live',
          createdAt: '2026-11-12',
          status: 'in_progress',
          counts: { total: 30, pending: 30 },
        },
        true,
      ),
    ]),
  );
  applyState(client, 'live', {
    from: 11,
    cursor: 12,
    changes: [
      patch('contact_batch', 'batch', {
        status: 'required_action',
        counts: { total: 30, pending: 0, completed: 1, uncertain: 29 },
      }),
    ],
  });
  expect(dashboard(client)?.contactBatches?.[0]).toMatchObject({
    status: 'required_action',
    counts: { completed: 1, uncertain: 29 },
  });
  applyState(
    client,
    'live',
    frame([patch('contact_batch', 'batch', { status: 'in_progress' })]),
  );
  expect(dashboard(client)?.contactBatches?.[0].status).toBe('required_action');
  applyState(client, 'live', {
    from: 12,
    cursor: 13,
    changes: [patch('task', 'task', { conversationDeletedAt: 'now' })],
  });
  expect(dashboard(client)?.contactBatches).toEqual([]);
});

it('updates only changed records, preserves large unchanged fields and recalculates statistics', () => {
  const client = cache();
  const conversations = dashboard(client)?.conversations;
  expect(
    applyState(
      client,
      'live',
      frame([patch('job', 'job', { greeting: 'new', status: 'contacted' })]),
    ),
  ).toBe(true);
  expect(dashboard(client)?.jobs[0]).toMatchObject({
    greeting: 'new',
    description: 'large JD',
  });
  expect(dashboard(client)?.stats.contacted).toBe(1);
  expect(dashboard(client)?.conversations).toBe(conversations);
});

it('adds a completed answer to the cached transcript without refetching it', () => {
  const client = cache();
  applyState(
    client,
    'live',
    frame([
      patch('task', 'task', { status: 'completed', message: '已完成' }),
      patch(
        'message',
        'message',
        {
          id: 'message',
          role: 'assistant',
          conversationId: 'chat',
          text: '已收集150个岗位',
          at: '2026-11-12',
        },
        true,
      ),
    ]),
  );
  expect(
    client.getQueryData<Transcript>(['conversation', 'chat'])?.messages[0].text,
  ).toBe('已收集150个岗位');
  expect(
    client.getQueryData<Transcript>(['conversation', 'chat'])?.tasks[0].status,
  ).toBe('completed');
});

it('deletes a conversation and all visible results without resurrecting it on duplicate replay', () => {
  const client = cache();
  const deleted = frame([
    patch('conversation', 'chat', { deletedAt: 'now' }),
    patch('task', 'task', { conversationDeletedAt: 'now' }),
    patch('job', 'job', { archived: true }),
  ]);
  applyState(client, 'live', deleted);
  expect(dashboard(client)?.conversations).toEqual([]);
  expect(dashboard(client)?.tasks).toEqual([]);
  expect(dashboard(client)?.jobs).toEqual([]);
  expect(client.getQueryData(['conversation', 'chat'])).toBe(null);
  applyState(client, 'live', deleted);
  expect(dashboard(client)?.jobs).toEqual([]);
});

it('keeps live/demo state separate while advancing the shared cursor', () => {
  const client = cache();
  applyState(
    client,
    'live',
    frame([
      patch(
        'conversation',
        'demo',
        { id: 'demo', createdAt: '2026-11-12' },
        true,
        'demo',
      ),
    ]),
  );
  expect(dashboard(client)?.conversations).toHaveLength(1);
  expect(dashboard(client)?.syncCursor).toBe(11);
});

it('refuses a gap, ignores old frames, and applies quota and uncertain command changes', () => {
  const client = cache();
  expect(applyState(client, 'live', { ...frame([]), from: 20, cursor: 21 })).toBe(
    false,
  );
  client.setQueryData(['commands'], {
    commands: [{ id: 'cmd', status: 'leased', type: 'greet', taskId: 'task' }],
  });
  applyState(client, 'live', {
    ...frame([patch('command', 'cmd', { status: 'uncertain' })]),
    quota: { used: 1, reserved: 0, limit: 150, remaining: 149 },
  });
  expect(client.getQueryData(['commands'])).toMatchObject({
    commands: [{ status: 'uncertain' }],
  });
  expect(dashboard(client)?.quota.remaining).toBe(149);
  applyState(
    client,
    'live',
    frame([patch('job', 'job', { greeting: 'must not overwrite' })], 10),
  );
  expect(dashboard(client)?.jobs[0].greeting).toBe('old');
});

it('reconciles an initial transcript that completes after newer state has already arrived', async () => {
  const client = cache();
  const earlier = {
    ...client.getQueryData<Transcript>(['conversation', 'chat']),
    syncCursor: 10,
  } as Transcript;
  client.removeQueries({ queryKey: ['conversation', 'chat'] });
  const sync = createStateSync(client, 'live');
  await sync.receive(
    frame([
      patch('task', 'task', { status: 'completed', message: '推送先到' }),
      patch(
        'message',
        'new-answer',
        {
          id: 'new-answer',
          role: 'assistant',
          text: '已完成',
          at: '2026-11-12',
          conversationId: 'chat',
        },
        true,
      ),
    ]),
  );
  const result = await sync.projectTranscript(earlier);
  expect(result?.tasks[0].status).toBe('completed');
  expect(result?.messages[0].text).toBe('已完成');
  expect(result?.syncCursor).toBe(11);
  sync.dispose();
});

it('pushes the platform contact limit and zero remaining quota, then clears it on the next day', () => {
  const client = cache();
  const limit = {
    id: 'boss_contact_limit',
    active: true,
    day: '2026-11-12',
    code: 'BOSS_CONTACT_LIMIT',
    message: '您今天已与150位BOSS沟通，休息一下，明天再来吧～',
    detectedAt: '2026-11-12T18:00:00+08:00',
    resetAt: '2026-11-13T00:00:00+08:00',
  };
  const first = frame([patch('meta', 'boss_contact_limit', limit, true)]);
  first.quota = { used: 1, reserved: 0, remaining: 0, limit: 150 };
  expect(applyState(client, 'live', first)).toBe(true);
  expect(dashboard(client)?.contactLimit).toMatchObject(limit);
  expect(dashboard(client)?.quota.remaining).toBe(0);
  const next = {
    from: 11,
    cursor: 12,
    changes: [patch('meta', 'boss_contact_limit', { active: false })],
    quota: { used: 0, reserved: 0, remaining: 150, limit: 150 },
  };
  expect(applyState(client, 'live', next)).toBe(true);
  expect(dashboard(client)?.contactLimit).toBeNull();
  expect(dashboard(client)?.quota.remaining).toBe(150);
});
