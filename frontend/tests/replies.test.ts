// @vitest-environment happy-dom
import { createElement } from 'react';

import { fireEvent, render, screen, cleanup } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

import type { Dashboard, Thread } from '../shared/types';
import { RecruiterReplies } from '../src/features/agent/replies';

afterEach(cleanup);
const thread = (id: string, intent: Thread['intent'], text: string): Thread => ({
  id,
  jobId: id,
  mode: 'live',
  company: '公司' + id,
  recruiter: 'HR' + id,
  title: '前端工程师',
  intent,
  updatedAt: '2026-11-13T20:00:00+08:00',
  unread: true,
  suggestedReply: '',
  messages: [
    { id: id + 'hr', role: 'recruiter', text, at: '2026-11-13T20:00:00+08:00' },
    {
      id: id + 'me',
      role: 'candidate',
      text: '这是我后面发的内容',
      at: '2026-11-13T20:01:00+08:00',
    },
  ],
});
const data = {
  threads: [
    thread('1', 'resume_request', '方便发份简历吗'),
    thread('2', 'rejection', '暂时不太合适'),
  ],
  jobs: [],
  resumes: [],
  bridge: { connected: true },
  settings: { hasApiKey: true },
} as unknown as Dashboard;
it('shows HR text instead of the last outgoing message and filters requests and rejections', () => {
  const act = vi.fn().mockResolvedValue({});
  const open = vi.fn();
  render(
    createElement(RecruiterReplies, {
      data,
      act,
      pending: false,
      onJob: open,
      onResume: vi.fn(),
      onConnect: vi.fn(),
    }),
  );
  expect(screen.getByText('方便发份简历吗')).toBeTruthy();
  expect(screen.getByText('暂时不太合适')).toBeTruthy();
  expect(screen.queryByText('这是我后面发的内容')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '不合适 1' }));
  expect(screen.queryByText('方便发份简历吗')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '查看 公司2 HR2 的回复' }));
  expect(open).toHaveBeenCalledWith('2');
  expect(act).toHaveBeenCalledWith('/threads/2/read');
});
it('shows failed scan information instead of claiming no HR replied', () => {
  render(
    createElement(RecruiterReplies, {
      data: {
        ...data,
        threads: [],
        replyMonitor: {
          id: 'reply_monitor',
          commandId: 'cmd',
          status: 'failed',
          total: 5,
          checked: 0,
          skipped: [],
          createdAt: '',
          updatedAt: '',
          message: '聊天页读取失败',
        },
      },
      act: vi.fn(),
      pending: false,
      onJob: vi.fn(),
      onResume: vi.fn(),
      onConnect: vi.fn(),
    }),
  );
  expect(screen.getByText('上次检查未完成')).toBeTruthy();
  expect(screen.getByText('聊天页读取失败')).toBeTruthy();
  expect(screen.getByText('还没有读取到 HR 回复')).toBeTruthy();
});

it('allows rebuilding an old resume from the approved base instead of only opening it', () => {
  render(
    createElement(RecruiterReplies, {
      data: {
        ...data,
        resumes: [{ id: 'old', jobId: '1', state: 'ready' }] as Dashboard['resumes'],
      },
      act: vi.fn().mockResolvedValue(undefined),
      pending: false,
      onJob: vi.fn(),
      onResume: vi.fn(),
      onConnect: vi.fn(),
    }),
  );
  expect(screen.getByRole('button', { name: '按底稿重新生成' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: '查看岗位简历' })).toBeNull();
});
