import { expect, it } from 'vitest';

import type { ContactBatch } from '../shared/types';
import { contactBatchSummary } from '../src/features/agent/contact-progress';

function batch(counts: Partial<ContactBatch['counts']>): ContactBatch {
  return {
    id: 'batch',
    taskId: 'task',
    mode: 'live',
    source: 'request',
    status: 'completed',
    createdAt: '2026-11-12',
    updatedAt: '2026-11-12',
    items: [],
    counts: {
      total: 30,
      completed: 0,
      failed: 0,
      pending: 0,
      active: 0,
      uncertain: 0,
      canceled: 0,
      skipped: 0,
      ...counts,
    },
  };
}

it('does not label exhausted queues with uncertain receipts as all sent', () => {
  const view = contactBatchSummary(batch({ completed: 1, uncertain: 29 }));
  expect(view).toMatchObject({ running: false, allSent: false, done: 30 });
  expect(view.title).toContain('29 条待核实');
  expect(view.description).toContain('确认成功 1');
});

it('shows all sent only when every selected greeting is confirmed', () => {
  expect(contactBatchSummary(batch({ completed: 30 })).title).toBe(
    '本批招呼已全部发送',
  );
  for (const status of ['failed', 'canceled', 'skipped'] as const) {
    const view = contactBatchSummary(batch({ completed: 29, [status]: 1 }));
    expect(view.allSent).toBe(false);
    expect(view.title).toBe('本批招呼发送已结束');
  }
});

it('keeps queued and active greetings out of finished count', () => {
  const view = contactBatchSummary(batch({ completed: 10, pending: 19, active: 1 }));
  expect(view).toMatchObject({ running: true, allSent: false, done: 10 });
  expect(view.title).toContain('正在发送');
});

it('distinguishes historical records and demo results from real batch completion', () => {
  expect(
    contactBatchSummary({
      ...batch({ completed: 1, uncertain: 29 }),
      source: 'history',
    }).title,
  ).toContain('此前发送记录');
  expect(contactBatchSummary({ ...batch({ completed: 30 }), mode: 'demo' }).title).toBe(
    '本批演示已完成',
  );
});
