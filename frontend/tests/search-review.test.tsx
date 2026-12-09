// @vitest-environment happy-dom
import { createElement } from 'react';

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

import type { SearchReview } from '../shared/types';
import { AgentComposer } from '../src/features/agent/composer';
import { SearchBatchReview } from '../src/features/agent/search-review';

afterEach(cleanup);

const review: SearchReview = {
  id: 'batch-2',
  taskId: 'search',
  status: 'pending',
  query: 'AI应用',
  createdAt: '2026-11-28T15:00:00+08:00',
  candidates: [
    {
      id: 'job-1',
      externalId: '/job_detail/one.html',
      title: 'AI应用工程师',
      company: '测试公司',
      salaryText: '25-40K',
      url: 'https://www.zhipin.com/job_detail/one.html',
      city: '上海',
      recommended: true,
    },
  ],
};

it('shows options above the composer without a modal and preserves selection when minimized', () => {
  const act = vi.fn();
  render(createElement(SearchBatchReview, { review, act, pending: false }));
  expect(screen.getByRole('region', { name: '核对这批搜索结果' })).toBeTruthy();
  expect(document.querySelector('.search-review-panel')).toBeTruthy();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(screen.getByText(/测试公司/)).toBeTruthy();
  expect(screen.getByText(/岗位 ID：\/job_detail\/one\.html/)).toBeTruthy();
  expect(
    screen.getByRole('button', { name: '确认选择' }).hasAttribute('disabled'),
  ).toBe(true);
  fireEvent.click(screen.getByRole('radio', { name: '保留勾选的 1 个，继续读 JD' }));
  fireEvent.click(screen.getByRole('button', { name: '收起，先看对话' }));
  expect(screen.queryByText(/测试公司/)).toBeNull();
  expect(act).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '展开岗位确认' }));
  expect(screen.getByText(/测试公司/)).toBeTruthy();
  expect(
    screen
      .getByRole('radio', { name: '保留勾选的 1 个，继续读 JD' })
      .getAttribute('aria-checked'),
  ).toBe('true');
});

it('anchors a single review before the input without disabling typing or submitting the chat form', () => {
  const send = vi.fn();
  render(
    createElement(AgentComposer, {
      prompt: '',
      setPrompt: vi.fn(),
      onSend: send,
      onSettings: vi.fn(),
      onPlugins: vi.fn(),
      onStop: vi.fn(),
      pending: false,
      mode: 'live',
      searchReview: review,
      act: vi.fn(),
    }),
  );
  const region = screen.getByRole('region', { name: '核对这批搜索结果' });
  const input = screen.getByRole('textbox', { name: '求职需求' });
  const frame = region.parentElement;
  expect(frame?.className).toBe('search-review-frame');
  expect(frame?.parentElement?.className).toBe('agent-composer-wrap');
  expect(frame?.nextElementSibling).toBe(input.closest('form'));
  expect(region.closest('form')).toBeNull();
  input.focus();
  expect(document.activeElement).toBe(input);
  fireEvent.click(screen.getByRole('radio', { name: '跳过本批，继续搜索' }));
  expect(send).not.toHaveBeenCalled();
  expect(screen.queryByRole('dialog')).toBeNull();
});

it.each([
  ['keep', '保留勾选的 1 个，继续读 JD'],
  ['skip', '跳过本批，继续搜索'],
  ['pause', '先暂停，稍后确认'],
])('submits %s with the persisted task and batch id', async (choice, label) => {
  const act = vi.fn().mockResolvedValue({});
  render(createElement(SearchBatchReview, { review, act, pending: false }));
  fireEvent.click(screen.getByRole('radio', { name: label }));
  fireEvent.click(screen.getByRole('button', { name: '确认选择' }));
  await waitFor(() =>
    expect(act).toHaveBeenCalledWith('/tasks/search/search-review', {
      reviewId: 'batch-2',
      choice,
      ...(choice === 'keep' ? { selectedIds: ['job-1'] } : {}),
      autoAcceptFuture: false,
    }),
  );
  if (choice === 'pause') {
    expect(screen.getByRole('button', { name: '展开岗位确认' })).toBeTruthy();
  } else {
    await waitFor(() => expect(screen.queryByLabelText('待确认岗位批次')).toBeNull());
  }
});

it('keeps the unanswered options on a failed submission', async () => {
  const act = vi.fn().mockResolvedValue(null);
  render(createElement(SearchBatchReview, { review, act, pending: false }));
  fireEvent.click(screen.getByRole('radio', { name: '跳过本批，继续搜索' }));
  fireEvent.click(screen.getByRole('button', { name: '确认选择' }));
  await waitFor(() => expect(act).toHaveBeenCalledTimes(1));
  await waitFor(() =>
    expect(
      screen.getByRole('button', { name: '确认选择' }).hasAttribute('disabled'),
    ).toBe(false),
  );
  expect(screen.getByRole('region', { name: '核对这批搜索结果' })).toBeTruthy();
});

it('shows no active confirmation for a resolved batch', () => {
  render(
    createElement(SearchBatchReview, {
      review: { ...review, status: 'answered', choice: 'keep' },
      act: vi.fn(),
      pending: false,
    }),
  );
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(screen.queryByLabelText('待确认岗位批次')).toBeNull();
});

it('does not let an empty recommendation approve automatic handling for later batches', () => {
  render(
    createElement(SearchBatchReview, {
      review: {
        ...review,
        candidates: review.candidates.map(job => ({ ...job, recommended: false })),
      },
      act: vi.fn(),
      pending: false,
    }),
  );
  fireEvent.click(screen.getByRole('radio', { name: '保留勾选的 0 个，继续读 JD' }));
  expect(screen.getByLabelText<HTMLInputElement>(/本批系统筛选结果全对/).disabled).toBe(
    true,
  );
});
