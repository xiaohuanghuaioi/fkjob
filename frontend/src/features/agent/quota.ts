import type { Bridge, Dashboard } from '@shared/types';

export function reconcileQuota(
  quota: Dashboard['quota'],
  bridge: Bridge,
  limited: boolean,
): Dashboard['quota'] {
  let remaining = Math.max(0, quota.limit - quota.used - quota.reserved);
  const { platform } = quota;
  if (platform) {
    const since = platform.localUsedSinceObservation;
    if (platform.used !== null && platform.used !== undefined)
      remaining = Math.max(0, quota.limit - platform.used - since - quota.reserved);
    if (platform.remaining !== null && platform.remaining !== undefined)
      remaining = Math.min(
        remaining,
        Math.max(0, platform.remaining - since - quota.reserved),
      );
  }
  if (
    bridge.connected &&
    bridge.availableQuota !== null &&
    bridge.availableQuota !== undefined
  )
    remaining = Math.min(
      remaining,
      Math.max(0, bridge.availableQuota - quota.reserved),
    );
  return { ...quota, remaining: limited ? 0 : remaining };
}

export function platformQuotaText(quota: Dashboard['quota']): string {
  const { platform } = quota;
  if (!platform) return 'BOSS 今日沟通人数与剩余额度：尚未读取到，不能用本地记录代替。';
  const time = new Date(platform.observedAt).toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai',
    hour12: false,
  });
  return `BOSS 最近读取（${time}）：已沟通 ${platform.used ?? '未知'} 位，剩余 ${platform.remaining ?? '未知'} 位。页面未更新前，以上是上次读取值。`;
}
