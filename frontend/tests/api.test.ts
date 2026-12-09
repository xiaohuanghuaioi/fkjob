import { afterEach, describe, expect, it, vi } from 'vitest';

import { api, ApiError, contactable, greetingReady } from '../src/lib/api';
afterEach(() => vi.unstubAllGlobals());
describe('actions', () => {
  it('surfaces a backend error instead of treating failed writes as success', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: false,
        json: () => Promise.resolve({ error: '发送结果待核实' }),
      }),
    );
    await expect(api('/contact', { jobIds: ['x'] })).rejects.toThrow('发送结果待核实');
  });
  it('does not reselect contacted or uncertain jobs', () => {
    for (const status of ['contacted', 'uncertain', 'queued', 'submitted'])
      expect(contactable({ status, match: { eligible: true } })).toBe(false);
    expect(contactable({ status: 'shortlisted', match: { eligible: false } })).toBe(
      false,
    );
    expect(contactable({ status: 'shortlisted', match: { eligible: true } })).toBe(
      true,
    );
  });
  it('preserves a sending permission error code so the caller can open connection settings', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: false,
        json: () =>
          Promise.resolve({
            error: 'BOSS 已连接，但发送权限未开启',
            code: 'BOSS_SEND_PERMISSION_REQUIRED',
          }),
      }),
    );
    const error = await api('/contact', { jobIds: ['x'] }).catch(
      (problem: unknown) => problem,
    );
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      message: 'BOSS 已连接，但发送权限未开启',
      code: 'BOSS_SEND_PERMISSION_REQUIRED',
    });
  });
  it('allows saved nonempty greetings without a prompt version gate', () => {
    const greeting = '您好，我负责过与岗位相关的项目，想和您进一步交流。';
    expect(greetingReady({})).toBe(false);
    expect(greetingReady({ greeting, greetingMeta: { method: 'rules' } })).toBe(false);
    for (const method of ['model', 'manual']) {
      expect(greetingReady({ greetingMeta: { method } })).toBe(false);
      expect(greetingReady({ greeting: '  ', greetingMeta: { method } })).toBe(false);
      for (const promptVersion of [undefined, 1, 2, 3, 4, 5, 6, 7, 100]) {
        expect(
          greetingReady({ greeting, greetingMeta: { method, promptVersion } }),
        ).toBe(true);
      }
    }
  });
});
