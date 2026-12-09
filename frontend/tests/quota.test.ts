import { describe, expect, it } from 'vitest';

import type { Bridge, Dashboard } from '../shared/types';
import { platformQuotaText, reconcileQuota } from '../src/features/agent/quota';

const bridge = { connected: true, availableQuota: null } as Bridge;
const platform = {
  used: 120,
  remaining: 30,
  localUsedSinceObservation: 0,
  observedAt: '2026-11-15T20:00:00+08:00',
  day: '2026-11-15',
  message: '今天已与120位BOSS沟通，还可沟通30位',
};
const quota: Dashboard['quota'] = {
  used: 137,
  confirmed: 129,
  uncertain: 8,
  reserved: 0,
  limit: 150,
  localRemaining: 13,
  remaining: 30,
  platform,
};

describe('platform quota and local send receipts', () => {
  it('does not replace the platform balance with local message counts on a connection event', () => {
    expect(reconcileQuota(quota, bridge, false).remaining).toBe(30);
    expect(reconcileQuota({ ...quota, platform: null }, bridge, false).remaining).toBe(
      13,
    );
    expect(quota.platform?.used).toBe(120);
  });

  it('deducts only new local actions and reservations after the observation', () => {
    const value = {
      ...quota,
      reserved: 3,
      platform: { ...platform, localUsedSinceObservation: 2 },
    };
    expect(reconcileQuota(value, bridge, false).remaining).toBe(25);
    expect(reconcileQuota(value, bridge, true).remaining).toBe(0);
  });

  it('labels absent platform evidence as unknown and labels observations with a timestamp', () => {
    expect(platformQuotaText({ ...quota, platform: null })).toContain('尚未读取到');
    const message = platformQuotaText(quota);
    expect(message).toContain('已沟通 120 位');
    expect(message).toContain('剩余 30 位');
    expect(message).toContain('上次读取值');
    expect(
      platformQuotaText({
        ...quota,
        platform: { ...platform, remaining: null },
      }),
    ).toContain('剩余 未知 位');
  });
});
