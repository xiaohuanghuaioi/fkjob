import { QueryClient } from '@tanstack/react-query';
import { expect, it } from 'vitest';

import type { Dashboard, Resume } from '../shared/types';
import { cacheResumeResult, resumeChanges, usesBaseResume } from '../src/lib/resume';

it('distinguishes old rewritten resumes from the fixed base and explains project changes', () => {
  const old = { factIds: ['old'] } as Resume;
  expect(usesBaseResume(old)).toBe(false);
  expect(resumeChanges(old)).toContain('重新生成');
  const base = { generation: { templateVersion: 1 } } as Resume;
  expect(usesBaseResume(base)).toBe(true);
  expect(resumeChanges(base)).toContain('Phoenix');
  const resume = {
    ...base,
    generation: {
      ...base.generation,
      selection: { port: true, knowledge: true, reason: '匹配JD' },
    },
  } as Resume;
  expect(resumeChanges(resume)).toContain('研发知识库');
  expect(resumeChanges(resume)).toContain('港口机械智能照明系统');
  expect(resumeChanges(resume)).toContain('Wiki 移至其他项目');
});

it('makes a completed resume available immediately when the event stream is delayed', () => {
  const client = new QueryClient();
  const dashboard = {
    syncCursor: 5,
    jobs: [{ id: 'job' }],
    resumes: [
      { id: 'resume', jobId: 'job', state: 'rendering', createdAt: '2026-11-13' },
    ],
  } as Dashboard;
  client.setQueryData(['dashboard', 'live'], dashboard);
  const ready = {
    id: 'resume',
    jobId: 'job',
    mode: 'live',
    state: 'ready',
    createdAt: '2026-11-13',
    html: 'large html',
    content: 'large markdown',
  } as Resume;
  cacheResumeResult(client, 'live', ready);
  const cached = client.getQueryData<Dashboard>(['dashboard', 'live']);
  if (!cached) throw new Error('Resume result must update the existing dashboard');
  expect(cached.resumes).toHaveLength(1);
  expect(cached.resumes[0].state).toBe('ready');
  expect(cached.resumes[0].html).toBeUndefined();
  expect(cached.resumes[0].content).toBeUndefined();
  expect(cached.syncCursor).toBe(5);
  cacheResumeResult(client, 'live', { ...ready, id: 'removed', jobId: 'deleted' });
  expect(client.getQueryData<Dashboard>(['dashboard', 'live'])?.resumes).toHaveLength(
    1,
  );
  client.clear();
});
