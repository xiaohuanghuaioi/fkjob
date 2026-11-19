// @vitest-environment happy-dom
import { createElement, type ReactNode } from 'react';
import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import {
  AgentTranscript,
  latestTaskContinuations,
} from '../src/features/agent/transcript';
import {
  criteriaSchema,
  type Dashboard,
  type Task,
  type Transcript,
} from '../shared/types';

// Exercise task rendering independently of viewport measurement and scroll anchoring.
vi.mock('@/components/ui/message-scroller', async () => {
  const { createElement } = await import('react');
  const container = ({ children }: { children?: ReactNode }) =>
    createElement('div', null, children);
  return {
    MessageScrollerProvider: container,
    MessageScroller: container,
    MessageScrollerViewport: container,
    MessageScrollerContent: container,
    MessageScrollerItem: ({
      children,
      messageId,
    }: {
      children?: ReactNode;
      messageId: string;
    }) => createElement('div', { 'data-testid': messageId }, children),
    MessageScrollerButton: () => null,
  };
});

afterEach(cleanup);
const task: Task = {
  id: 'search',
  conversationId: 'chat',
  prompt: '找150个岗位',
  mode: 'live',
  criteria: criteriaSchema.parse({}),
  status: 'in_progress',
  stage: 'search',
  message: '正在收集岗位（53/150）',
  createdAt: '2026-11-15',
  updatedAt: '2026-11-16',
  counts: { collected: 53, detailed: 53, matched: 29 },
  parser: 'model',
};
const transcript: Transcript = {
  id: 'chat',
  mode: 'live',
  createdAt: '2026-11-15',
  tasks: [task],
  messages: [
    {
      id: 'user-old',
      conversationId: 'chat',
      role: 'user',
      runId: 'search',
      text: task.prompt,
      at: '2026-11-15',
    },
    {
      id: 'user-continue',
      conversationId: 'chat',
      role: 'user',
      turnId: 'continue',
      text: '继续找150个岗位',
      at: '2026-11-16',
    },
    {
      id: 'reply-continue',
      conversationId: 'chat',
      role: 'assistant',
      turnId: 'continue',
      text: '搜索正在执行。',
      taskId: 'search',
      at: '2026-11-16T00:00:01',
    },
  ],
};
const data = {
  tasks: [task],
  jobs: [],
  events: [],
  threads: [],
  resumes: [],
  settings: { hasApiKey: true },
  bridge: { connected: true, ready: true },
} as unknown as Dashboard;
const props = {
  transcript,
  data,
  pending: false,
  act: vi.fn().mockResolvedValue({}),
  onJob: vi.fn(),
  onResume: vi.fn(),
  onConnectBoss: vi.fn(),
  onRetryMessage: vi.fn(),
};

it('shows the live task under the continuation and updates from task state, without duplicate controls', () => {
  const view = render(createElement(AgentTranscript, props));
  const continuation = screen.getByTestId('continue');
  expect(
    within(continuation).getAllByText('正在收集岗位（53/150）').length,
  ).toBeGreaterThan(0);
  expect(
    within(screen.getByTestId('search')).queryByText('正在收集岗位（53/150）'),
  ).toBeNull();
  const paused = {
    ...task,
    status: 'required_action' as const,
    message: '读取已暂停：页面异常',
  };
  view.rerender(
    createElement(AgentTranscript, {
      ...props,
      transcript: { ...transcript, tasks: [paused] },
    }),
  );
  expect(within(continuation).getByRole('button', { name: '继续任务' })).toBeTruthy();
  expect(screen.getAllByRole('button', { name: '继续任务' })).toHaveLength(1);
});

it('restores legacy continuation messages using the saved receipt and the current task rather than its old snapshot', () => {
  const legacy = {
    ...transcript,
    messages: transcript.messages.map(message =>
      message.role === 'assistant'
        ? {
            ...message,
            taskId: undefined,
            toolResults: [{ task: { id: 'search', status: 'queued' } }],
          }
        : message,
    ),
  };
  render(createElement(AgentTranscript, { ...props, transcript: legacy }));
  expect(
    within(screen.getByTestId('continue')).getAllByText('正在收集岗位（53/150）')
      .length,
  ).toBeGreaterThan(0);
});

it('attaches one task to the latest continuation only, ignoring tasks from another conversation', () => {
  const latest: Transcript = {
    ...transcript,
    messages: [
      ...transcript.messages,
      {
        ...transcript.messages[2],
        id: 'second',
        turnId: 'second',
        at: '2026-11-16T00:01:00',
      },
      {
        ...transcript.messages[2],
        id: 'other',
        turnId: 'other',
        taskId: 'foreign-task',
        at: '2026-11-16T00:02:00',
      },
    ],
  };
  expect([...latestTaskContinuations(latest)]).toEqual([['search', 'second']]);
});
