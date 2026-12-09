// @vitest-environment happy-dom
import { createElement, type ReactNode } from 'react';

import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

import {
  criteriaSchema,
  type Dashboard,
  type Job,
  type Task,
  type Transcript,
} from '../shared/types';
import {
  AgentTranscript,
  latestTaskContinuations,
} from '../src/features/agent/transcript';

// Exercise task rendering independently of viewport measurement and scroll anchoring.
vi.mock('@/components/ui/message-scroller', async () => {
  const { createElement: createMockElement } = await import('react');
  const container = ({ children }: { children?: ReactNode }) =>
    createMockElement('div', null, children);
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

it('shows a scheduled search with cancellation instead of an immediate resume action', () => {
  const scheduled: Task = {
    ...task,
    status: 'required_action',
    stage: 'scheduled',
    scheduledAt: '2026-12-04T00:00:00+08:00',
    message: '定时搜索已保存，将于 12 月 4 日 00:00 自动启动',
    counts: { collected: 0, detailed: 0, matched: 0 },
  };
  const act = vi.fn();
  render(
    createElement(AgentTranscript, {
      ...props,
      act,
      transcript: { ...transcript, tasks: [scheduled] },
      data: { ...data, tasks: [scheduled] },
    }),
  );
  expect(screen.getByText('等待定时启动')).toBeTruthy();
  expect(screen.queryByRole('button', { name: '继续任务' })).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '取消定时搜索' }));
  expect(act).toHaveBeenCalledWith('/tasks/search/cancel', {});
});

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

it('requires the batch options instead of a generic resume while a new batch awaits review', () => {
  const waiting: Task = {
    ...task,
    status: 'required_action',
    stage: 'review_batch',
    searchReview: {
      id: 'review',
      taskId: task.id,
      status: 'pending',
      query: '前端',
      createdAt: task.updatedAt,
      candidates: [
        {
          id: 'new-job',
          externalId: '/job_detail/new.html',
          title: '前端工程师',
          company: '测试公司',
          salaryText: '25-30K',
          url: 'https://www.zhipin.com/job_detail/new.html',
        },
      ],
    },
  };
  render(
    createElement(AgentTranscript, {
      ...props,
      transcript: { ...transcript, tasks: [waiting] },
    }),
  );
  expect(screen.queryByRole('dialog', { name: '这批岗位要保留吗？' })).toBeNull();
  expect(screen.queryByRole('button', { name: '继续任务' })).toBeNull();
  expect(screen.getByText(/请先在输入框上方确认新一批候选/)).toBeTruthy();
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

it('renders growing assistant text while the answer is still in progress', () => {
  const chat: Transcript = {
    id: 'stream-chat',
    mode: 'live',
    createdAt: '2026-11-22',
    tasks: [],
    messages: [
      {
        id: 'u',
        conversationId: 'stream-chat',
        turnId: 'stream',
        role: 'user',
        text: '今天发了多少',
        at: '2026-11-22',
      },
      {
        id: 'a',
        conversationId: 'stream-chat',
        turnId: 'stream',
        role: 'assistant',
        text: '今天已确认',
        status: 'in_progress',
        at: '2026-11-22',
      },
    ],
  };
  const view = render(createElement(AgentTranscript, { ...props, transcript: chat }));
  expect(screen.getByText('今天已确认')).toBeTruthy();
  expect(screen.getByRole('status').textContent).toContain('正在回复');
  const completed: Transcript = {
    ...chat,
    messages: [
      chat.messages[0],
      { ...chat.messages[1], text: '今天已确认成功 95 条。', status: 'completed' },
    ],
  };
  view.rerender(createElement(AgentTranscript, { ...props, transcript: completed }));
  expect(screen.getByText('今天已确认成功 95 条。')).toBeTruthy();
  expect(screen.queryByText('今天已确认', { exact: true })).toBeNull();
  expect(screen.queryByRole('status')).toBeNull();
});

it('keeps the streamed answer visible beside the search created in the same turn', () => {
  const own: Transcript = {
    ...transcript,
    messages: [
      transcript.messages[0],
      {
        id: 'assistant-own',
        conversationId: 'chat',
        turnId: 'own',
        runId: 'search',
        taskId: 'search',
        role: 'assistant',
        text: '搜索正在',
        status: 'in_progress',
        at: '2026-11-22',
        toolResults: [{ tool: 'search_jobs', task: { id: 'search' } }],
      },
    ],
  };
  expect(latestTaskContinuations(own).size).toBe(0);
  render(createElement(AgentTranscript, { ...props, transcript: own }));
  expect(screen.getByText('搜索正在')).toBeTruthy();
  expect(screen.queryByText('搜索进度和岗位结果已移至后续的继续消息。')).toBeNull();
});

it.each(['boss', 'liepin'] as const)(
  'shows consistent shortage counts and continuation for %s without claiming success',
  platform => {
    const partial: Task = {
      ...task,
      source: platform === 'liepin' ? 'liepin' : undefined,
      status: 'completed',
      canContinueSearch: true,
      counts: { collected: 7, detailed: 7, matched: 6 },
      searchSummary: {
        target: 50,
        found: 6,
        remaining: 44,
        pendingDetails: 0,
        targetReached: false,
        exhausted: false,
        listOnly: false,
      },
    };
    render(
      createElement(AgentTranscript, {
        ...props,
        transcript: { ...transcript, tasks: [partial] },
        data: { ...data, tasks: [partial] },
      }),
    );
    const progress = screen.getByLabelText('搜索进度与下一步');
    expect(progress.textContent).toContain('目标尚未收齐');
    expect(progress.textContent).toContain('已收集 7 · 完整 JD 7 · 符合条件 6/50');
    expect(progress.textContent).toContain('还差 44 个');
    expect(screen.queryByText('已完成需求解析与岗位筛选')).toBeNull();
    expect(screen.queryByRole('button', { name: '补读职位介绍' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '继续搜索' }));
    expect(props.act).toHaveBeenCalledWith('/tasks/search/resume', {});
  },
);

it('shows current task state instead of a stale login instruction from the creation reply', () => {
  render(
    createElement(AgentTranscript, {
      ...props,
      transcript: {
        ...transcript,
        tasks: [{ ...task, source: 'liepin', message: '正在读取下一页岗位' }],
        messages: [
          transcript.messages[0],
          {
            id: 'creation',
            conversationId: 'chat',
            runId: task.id,
            role: 'assistant',
            text: '请先登录猎聘再开始读取',
            at: '2026-11-15',
          },
        ],
      },
    }),
  );
  expect(screen.getAllByText('正在读取下一页岗位').length).toBeGreaterThan(0);
  expect(screen.queryByText('请先登录猎聘再开始读取')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '查看创建任务时的说明' }));
  expect(screen.getByText('请先登录猎聘再开始读取')).toBeTruthy();
});

it.each(['boss', 'liepin'] as const)(
  'sends a %s selection through one shared batch request',
  platform => {
    const own: Task = { ...task, source: platform === 'liepin' ? 'liepin' : undefined };
    const jobs: Job[] = [1, 2].map(index => ({
      id: `job${index}`,
      externalId: String(index),
      url: '',
      recruiter: '',
      recruiterId: '',
      activeText: '',
      experience: '',
      education: '',
      fetchedAt: '2026-11-25',
      taskIds: [own.id],
      mode: 'live',
      platform,
      title: '前端工程师',
      company: `公司${index}`,
      city: '上海',
      salaryText: '25–40K',
      status: 'shortlisted',
      description: '负责 React 应用开发和性能优化。'.repeat(10),
      match: {
        eligible: true,
        score: 80,
        gaps: [],
        reasons: [],
        factIds: [],
        method: 'rules',
      },
      greeting: '您好，我有相关项目经验，希望进一步沟通。',
      greetingMeta: { method: 'manual' },
    }));
    const act = vi.fn().mockResolvedValue({});
    render(
      createElement(AgentTranscript, {
        ...props,
        act,
        transcript: { ...transcript, tasks: [own] },
        data: { ...data, tasks: [own], jobs },
      }),
    );
    fireEvent.click(screen.getByRole('button', { name: '发送招呼（2）' }));
    expect(act).toHaveBeenCalledTimes(1);
    expect(act).toHaveBeenCalledWith('/contact', {
      jobIds: ['job1', 'job2'],
      taskId: own.id,
    });
    expect(screen.getByText(/尚未联系的匹配岗位 2 个 · 招呼已就绪 2 个/)).toBeTruthy();
  },
);
