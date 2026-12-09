// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

import type { Bridge, ContactBatch, Dashboard, Job } from '../shared/types';
import { ContactProgress } from '../src/features/agent/contact-progress';

afterEach(cleanup);

function receipt(status: 'uncertain' | 'failed'): ContactBatch {
  return {
    id: 'batch',
    taskId: 'task',
    mode: 'live',
    source: 'request',
    status: 'required_action',
    createdAt: '2026-11-16',
    updatedAt: '2026-11-16',
    counts: {
      total: 1,
      completed: 0,
      failed: Number(status === 'failed'),
      uncertain: Number(status === 'uncertain'),
      canceled: 0,
      skipped: 0,
      pending: 0,
      active: 0,
    },
    items: [
      {
        jobId: 'job',
        commandId: 'cmd',
        title: '全栈工程师',
        company: '公司',
        status,
        message: '',
      },
    ],
  };
}

const bridge = { connected: true, armed: true } as Bridge;
const quota = { confirmed: 73, uncertain: 45, limit: 150 } as Dashboard['quota'];

it('shows pending recovery directly and never resends an unknown outcome', () => {
  const act = vi.fn().mockResolvedValue(null);
  render(
    <ContactProgress
      batch={receipt('uncertain')}
      bridge={bridge}
      quota={quota}
      onJob={vi.fn()}
      act={act}
    />,
  );
  expect(screen.getByText('处理待核实记录（1）').closest('details')?.open).toBe(true);
  expect(screen.getByText(/今日沟通 73\/150 位/).textContent).toContain('还差 77 位');
  expect(screen.queryByRole('button', { name: '重新打招呼' })).toBeNull();
  expect(act).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '我已核对，确认未发出' }));
  expect(act).toHaveBeenCalledExactlyOnceWith(
    '/commands/cmd/resolve',
    { outcome: 'not_sent' },
    expect.any(String),
  );
});

it('offers an explicit retry after a suitable job was confirmed unsent', () => {
  const act = vi.fn().mockResolvedValue(null);
  const job = { id: 'job', status: 'shortlisted', match: { eligible: true } } as Job;
  render(
    <ContactProgress
      batch={receipt('failed')}
      bridge={bridge}
      jobs={[job]}
      onJob={vi.fn()}
      act={act}
    />,
  );
  expect(screen.getByText('处理未发送记录').closest('details')?.open).toBe(true);
  expect(act).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '重新打招呼' }));
  expect(act).toHaveBeenCalledExactlyOnceWith('/contact', {
    jobIds: ['job'],
    taskId: 'task',
  });
});

it('keeps excluded jobs out of retry even when their old receipt remains visible', () => {
  render(
    <ContactProgress
      batch={receipt('failed')}
      bridge={bridge}
      onJob={vi.fn()}
      act={vi.fn()}
    />,
  );
  expect(screen.queryByRole('button', { name: '重新打招呼' })).toBeNull();
  expect(screen.getByText(/不在当前候选列表/)).toBeTruthy();
});

it('keeps Liepin recovery independent of BOSS quota, permission and automatic verification', () => {
  const act = vi.fn().mockResolvedValue(null);
  render(
    <ContactProgress
      batch={{ ...receipt('uncertain'), platform: 'liepin' }}
      bridge={{ connected: false, armed: false } as Bridge}
      quota={quota}
      contactLimited
      onJob={vi.fn()}
      onRecheck={vi.fn()}
      act={act}
    />,
  );
  expect(screen.queryByText(/今日沟通/)).toBeNull();
  expect(screen.queryByRole('button', { name: '自动核实发送结果' })).toBeNull();
  expect(screen.queryByRole('link', { name: '打开 BOSS 聊天记录' })).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '已在猎聘发出' }));
  expect(act).toHaveBeenCalledExactlyOnceWith(
    '/commands/cmd/resolve',
    { outcome: 'sent' },
    expect.any(String),
  );
});

it('allows Liepin retry without a BOSS connection or BOSS quota', () => {
  const act = vi.fn().mockResolvedValue(null);
  render(
    <ContactProgress
      batch={{ ...receipt('failed'), platform: 'liepin' }}
      bridge={{ connected: false, armed: false } as Bridge}
      jobs={[
        {
          id: 'job',
          platform: 'liepin',
          status: 'shortlisted',
          match: { eligible: true },
        } as Job,
      ]}
      contactLimited
      onJob={vi.fn()}
      act={act}
    />,
  );
  fireEvent.click(screen.getByRole('button', { name: '重新打招呼' }));
  expect(act).toHaveBeenCalledExactlyOnceWith('/contact', {
    jobIds: ['job'],
    taskId: 'task',
  });
});
