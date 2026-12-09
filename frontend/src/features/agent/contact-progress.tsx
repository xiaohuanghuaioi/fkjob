import { Check, CircleAlert, LoaderCircle } from 'lucide-react';

import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { time } from '@/lib/api';

import type { Bridge, ContactBatch, Dashboard, Job } from '@shared/types';

import { platformQuotaText } from './quota';
import type { Act } from './use-agent';

export function contactBatchSummary(batch: ContactBatch) {
  const c = batch.counts;
  const running = c.pending + c.active > 0;
  const allSent = c.total > 0 && c.completed === c.total;
  const prefix = batch.source === 'history' ? '此前发送记录' : '本批招呼';
  return {
    running,
    allSent,
    done: c.total - c.pending - c.active,
    title: running
      ? `${prefix}正在发送`
      : c.uncertain
        ? `${prefix}执行已结束，${c.uncertain} 条待核实`
        : allSent
          ? batch.mode === 'demo'
            ? '本批演示已完成'
            : `${prefix}已全部发送`
          : `${prefix}发送已结束`,
    description: `确认成功 ${c.completed} · 失败 ${c.failed} · 待核实 ${c.uncertain} · 已停止 ${c.canceled} · 跳过 ${c.skipped}`,
  };
}

const itemLabels = {
  queued: '排队中',
  leased: '正在发送',
  completed: '确认已发送',
  failed: '发送失败',
  uncertain: '待核实',
  canceled: '已停止',
  skipped: '已跳过',
};

export function ContactProgress({
  batch,
  bridge,
  onJob,
  onRecheck,
  jobs = [],
  quota,
  act,
  contactLimited = false,
  pending = false,
}: {
  batch: ContactBatch;
  bridge: Bridge;
  onJob: (id: string) => void;
  onRecheck?: () => void;
  jobs?: Job[];
  quota?: Dashboard['quota'];
  act?: Act;
  contactLimited?: boolean;
  pending?: boolean;
}) {
  const view = contactBatchSummary(batch);
  const c = batch.counts;
  const liepin =
    batch.platform === 'liepin' ||
    (!batch.platform &&
      batch.items.some(item =>
        jobs.some(job => job.id === item.jobId && job.platform === 'liepin'),
      ));
  const platform = liepin ? '猎聘' : 'BOSS';
  const Icon = view.running ? LoaderCircle : view.allSent ? Check : CircleAlert;
  const waiting =
    !liepin &&
    view.running &&
    (!bridge.connected || bridge.ready === false || !bridge.armed);
  const renderItem = (item: ContactBatch['items'][number], index: number) => {
    const job = jobs.find(j => j.id === item.jobId);
    const canRetry = job?.match.eligible && ['new', 'shortlisted'].includes(job.status);
    return (
      <div key={item.commandId || item.jobId + index} className="flex flex-col gap-1">
        <Button
          variant="link"
          size="sm"
          className="h-auto justify-start whitespace-normal text-left"
          disabled={!job}
          onClick={() => onJob(item.jobId)}
        >
          {item.company} · {item.title} · {itemLabels[item.status]}
        </Button>
        {item.message ? <span>{item.message}</span> : null}
        {item.status === 'uncertain' && item.commandId && act ? (
          <div className="flex flex-wrap gap-2">
            <Button
              size="sm"
              variant="outline"
              disabled={pending || view.running}
              onClick={() =>
                void act(
                  '/commands/' + item.commandId + '/resolve',
                  { outcome: 'sent' },
                  '已按你核对的结果记录为发送成功',
                )
              }
            >
              已在{platform}发出
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={pending || view.running}
              onClick={() =>
                void act(
                  '/commands/' + item.commandId + '/resolve',
                  { outcome: 'not_sent' },
                  '已记录为未发送；符合条件的岗位可重新打招呼',
                )
              }
            >
              我已核对，确认未发出
            </Button>
          </div>
        ) : null}
        {item.status === 'failed' && canRetry && act ? (
          <Button
            size="sm"
            variant="outline"
            disabled={
              pending ||
              (!liepin && (contactLimited || !bridge.connected || !bridge.armed))
            }
            onClick={() =>
              void act('/contact', { jobIds: [item.jobId], taskId: batch.taskId })
            }
          >
            重新打招呼
          </Button>
        ) : null}
        {!job ? <span>此岗位已不在当前候选列表中，不会重新发送。</span> : null}
      </div>
    );
  };
  return (
    <Alert role="status" aria-live="polite" aria-label="招呼发送进度">
      <Icon className={view.running && !waiting ? 'animate-spin' : undefined} />
      <AlertTitle>{view.title}</AlertTitle>
      <AlertDescription>
        <div className="flex flex-col gap-2">
          <span>
            {time(batch.createdAt)} · 已处理 {view.done}/{c.total}
          </span>
          <span>{view.description}</span>
          {batch.mode === 'live' && !liepin && quota ? (
            <span>
              本工具已确认当前账号今日沟通 {quota.confirmed ?? 0}/{quota.limit} 位；
              距离确认目标还差 {Math.max(0, quota.limit - (quota.confirmed ?? 0))} 位。
              找到岗位不计为沟通成功，待核实不计入成功数。
              {platformQuotaText(quota)}
            </span>
          ) : null}
          {batch.items.some(item => item.status === 'failed') ? (
            <details open>
              <summary>处理未发送记录</summary>
              <div className="flex flex-col gap-3 pt-2">
                {batch.items.filter(item => item.status === 'failed').map(renderItem)}
              </div>
            </details>
          ) : null}
          {view.running ? (
            <span>
              排队中 {c.pending} · 正在发送 {c.active}
            </span>
          ) : null}
          {waiting ? (
            <span>等待 BOSS 连接、操作页面或发送权限恢复，当前排队不代表已发送。</span>
          ) : null}
          {c.uncertain ? (
            <div className="flex flex-col items-start gap-2">
              <span>
                {liepin
                  ? '请核对猎聘中的实际聊天记录，再逐条确认已发出或未发出；核实前不会重复发送。'
                  : '先自动核实发送结果；仍待核实的记录可逐条处理。BOSS 默认招呼也可能已发出，请核对实际聊天记录后再确认未发出。'}
              </span>
              {!liepin && onRecheck ? (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={pending || !bridge.connected || view.running}
                  onClick={onRecheck}
                >
                  {pending ? '正在核实…' : '自动核实发送结果'}
                </Button>
              ) : null}
              {!liepin ? (
                <a
                  href="https://www.zhipin.com/web/geek/chat"
                  target="_blank"
                  rel="noreferrer"
                >
                  打开 BOSS 聊天记录
                </a>
              ) : null}
              <details open>
                <summary>处理待核实记录（{c.uncertain}）</summary>
                <div className="flex flex-col gap-3 pt-2">
                  {batch.items
                    .filter(item => item.status === 'uncertain')
                    .map(renderItem)}
                </div>
              </details>
            </div>
          ) : null}
          {batch.source === 'history' ? (
            <span>这是此任务此前的发送记录汇总；新发起的发送会按批次单独记录。</span>
          ) : null}
          {batch.mode === 'demo' ? <span>演示操作，未向 BOSS 发送。</span> : null}
          <details>
            <summary>查看发送明细（{c.total}）</summary>
            <div className="flex flex-col gap-2 pt-2">
              {batch.items
                .filter(item => !['uncertain', 'failed'].includes(item.status))
                .map(renderItem)}
            </div>
          </details>
        </div>
      </AlertDescription>
    </Alert>
  );
}
