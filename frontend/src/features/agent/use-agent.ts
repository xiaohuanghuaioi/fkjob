import { useEffect, useMemo, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api, ApiError } from '@/lib/api';
import { cacheResumeResult } from '@/lib/resume';
import { toast } from '@/components/ui/toast';
import type {
  BossConnection,
  Bridge,
  Conversation,
  Dashboard,
  ContactBatch,
  Mode,
  MessageInput,
  StateUpdate,
  Transcript,
  Resume,
} from '../../../shared/types';
import { createStateSync } from './state-sync';
import { contactBatchSummary } from './contact-progress';
import { submitMessage } from './message-submit';
import { reconcileQuota } from './quota';

export type Act = <T = unknown>(
  path: string,
  body?: unknown,
  success?: string,
  method?: string,
) => Promise<T | null>;

export function useAgent(mode: Mode, conversationId: string | null) {
  const client = useQueryClient();
  const [pending, setPending] = useState(0);
  const [bossActionRequired, setBossActionRequired] = useState(false);
  const [streamConnected, setStreamConnected] = useState(false);
  const [streamEpoch, setStreamEpoch] = useState(0);
  const sync = useMemo(() => createStateSync(client, mode), [client, mode]);
  useEffect(() => {
    sync.start();
    return () => sync.dispose();
  }, [sync]);
  const mutation = useMutation({
    mutationFn: ({
      path,
      body,
      method,
    }: {
      path: string;
      body: unknown;
      method: string;
    }) => api<unknown>(path, body, method),
    retry: false,
  });
  const dashboard = useQuery({
    queryKey: ['dashboard', mode],
    queryFn: ({ signal }) =>
      api<Dashboard>('/dashboard?mode=' + mode, undefined, 'GET', signal),
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const active =
    dashboard.data?.tasks.some(task =>
      ['queued', 'in_progress'].includes(task.status),
    ) ||
    dashboard.data?.greetingBatches?.some(batch =>
      ['queued', 'in_progress'].includes(batch.status),
    ) ||
    dashboard.data?.contactBatches?.some(batch => batch.status === 'in_progress');
  const previousBatches = useRef<{
    mode: Mode;
    rows: Map<string, ContactBatch>;
  } | null>(null);
  useEffect(() => {
    const batches = dashboard.data?.contactBatches;
    if (!batches) return;
    const previous =
      previousBatches.current?.mode === mode ? previousBatches.current.rows : null;
    if (previous) {
      for (const batch of batches) {
        if (
          previous.get(batch.id)?.status === 'in_progress' &&
          batch.status !== 'in_progress'
        ) {
          const summary = contactBatchSummary(batch);
          toast.add({
            type: summary.allSent ? 'success' : 'info',
            title: summary.title,
            description: summary.description,
          });
        }
      }
    }
    previousBatches.current = {
      mode,
      rows: new Map(batches.map(batch => [batch.id, batch])),
    };
  }, [dashboard.data?.contactBatches, mode]);
  const limit = dashboard.data?.contactLimit;
  useEffect(() => {
    if (limit)
      toast.add({
        type: 'error',
        title: 'BOSS 今日沟通已达上限',
        description: limit.message,
      });
  }, [limit]);
  const transcript = useQuery({
    queryKey: ['conversation', conversationId],
    queryFn: async ({ signal }) =>
      sync.projectTranscript(
        await api<Transcript>(
          '/conversations/' + conversationId,
          undefined,
          'GET',
          signal,
        ),
      ),
    enabled: !!conversationId,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const replying = transcript.data?.messages.some(message =>
    ['sending', 'queued', 'in_progress'].includes(message.status || ''),
  );
  const loaded = !!dashboard.data;
  useEffect(() => {
    if (!loaded) return;
    const cursor = client.getQueryData<Dashboard>(['dashboard', mode])?.syncCursor ?? 0;
    const stream = new EventSource('/api/events?after=' + cursor);
    stream.onopen = () => setStreamConnected(true);
    stream.onerror = () => setStreamConnected(false);
    const update = (message: MessageEvent<string>) => {
      try {
        void sync.receive(JSON.parse(message.data) as StateUpdate);
      } catch {
        void sync.catchUp();
      }
    };
    const connection = (message: MessageEvent<string>) => {
      const data = JSON.parse(message.data) as {
        connection: BossConnection;
        bridge: Bridge;
      };
      client.setQueryData(['boss-connection'], data.connection);
      client.setQueryData<Dashboard>(['dashboard', mode], previous =>
        previous
          ? {
              ...previous,
              bridge: data.bridge,
              quota: previous.quota
                ? reconcileQuota(previous.quota, data.bridge, !!previous.contactLimit)
                : previous.quota,
            }
          : previous,
      );
    };
    stream.addEventListener('state', update);
    stream.addEventListener('reset', () => {
      stream.close();
      setStreamConnected(false);
      void sync
        .receive({ from: 0, cursor: 0, reset: true })
        .then(() => setStreamEpoch(n => n + 1));
    });
    stream.addEventListener('connection', connection);
    return () => stream.close();
  }, [client, mode, loaded, sync, streamEpoch]);
  useEffect(() => {
    if (!loaded || streamConnected || !(active || replying)) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState !== 'hidden') void sync.catchUp();
    }, 15000);
    return () => window.clearInterval(timer);
  }, [loaded, streamConnected, active, replying, sync]);
  const act: Act = async <T>(
    path: string,
    body: unknown = {},
    success = '',
    method = 'POST',
  ) => {
    setPending(n => n + 1);
    try {
      const result = (await mutation.mutateAsync({ path, body, method })) as T;
      if (method === 'POST' && /^\/jobs\/[^/]+\/resume$/.test(path)) {
        // The response is ready before the event stream necessarily catches up.
        // Cache it immediately so onResume can open the result that just finished.
        cacheResumeResult(client, mode, result as Resume);
      }
      if (method === 'PATCH' && /^\/conversations\/[^/]+$/.test(path)) {
        const conversation = result as Conversation;
        await Promise.all([
          client.cancelQueries({ queryKey: ['dashboard'] }),
          client.cancelQueries({ queryKey: ['conversation', conversation.id] }),
        ]);
        client.setQueriesData<Dashboard>({ queryKey: ['dashboard'] }, previous =>
          previous
            ? {
                ...previous,
                conversations: previous.conversations
                  .map(item => (item.id === conversation.id ? conversation : item))
                  .sort((a, b) =>
                    (b.updatedAt || b.createdAt).localeCompare(
                      a.updatedAt || a.createdAt,
                    ),
                  ),
              }
            : previous,
        );
        client.setQueryData<Transcript>(['conversation', conversation.id], previous =>
          previous ? { ...previous, ...conversation } : previous,
        );
        void client.invalidateQueries({ queryKey: ['conversation-search'] });
      } else {
        if (!streamConnected) void sync.catchUp();
        if (path.startsWith('/connectors/boss'))
          client.setQueryData(['boss-connection'], result);
      }
      if (path === '/connectors/boss/recheck') {
        const check = result as {
          checkMessage?: string;
          contactLimitDetected?: boolean;
          status?: string;
          message?: string;
          connected?: boolean;
        };
        await sync.catchUp();
        toast.add({
          type:
            check.status === 'access_paused' || check.contactLimitDetected
              ? 'error'
              : check.connected
                ? 'success'
                : 'info',
          title:
            check.status === 'access_paused'
              ? 'BOSS 访问仍处于暂停状态'
              : check.contactLimitDetected
                ? '当前账号今日沟通已达上限'
                : check.connected
                  ? '当前 BOSS 账号已核实'
                  : '正在等待 BOSS 页面核实',
          description: check.checkMessage || check.message,
        });
      } else if (/^\/contact-batches\/[^/]+\/recheck$/.test(path)) {
        const checked = result as {
          confirmed: number;
          remaining: number;
          attempted?: number;
        };
        toast.add({
          type: checked.remaining ? 'info' : 'success',
          title: `本次检查 ${checked.attempted ?? 0} 条，确认 ${checked.confirmed} 条发送成功`,
          description: checked.remaining
            ? `还有 ${checked.remaining} 条未取得可靠回执。下次优先检查尚未检查的记录；可在待核实清单中逐条处理。`
            : '本批待核实记录已全部确认。',
        });
      } else if (path === '/contact') {
        const r = result as {
          accepted: string[];
          skipped: string[];
          batch?: ContactBatch;
          simulated?: boolean;
        };
        toast.add({
          type: r.accepted.length ? 'success' : 'info',
          title: r.simulated
            ? '演示联系已完成'
            : r.accepted.length
              ? `已加入发送队列：${r.accepted.length} 位招聘方`
              : '本次没有新增发送',
          description: r.skipped.length
            ? `跳过 ${r.skipped.length} 位：已联系、条件或名额限制`
            : '发送进度和最终结果会保留在对话中。',
        });
      } else if (success) toast.add({ type: 'success', title: success });
      return result;
    } catch (error) {
      if (
        error instanceof ApiError &&
        [
          'BOSS_CONNECTION_REQUIRED',
          'BOSS_PAGE_UNAVAILABLE',
          'BOSS_SEND_PERMISSION_REQUIRED',
          'BOSS_ACCESS_RESTRICTED',
          'VERIFICATION_REQUIRED',
          'SECURITY_CHECK_LOOP',
        ].includes(error.code || '')
      ) {
        setBossActionRequired(true);
        void client.invalidateQueries({ queryKey: ['boss-connection'] });
      }
      toast.add({
        type: 'error',
        title: error instanceof Error ? error.message : '操作失败',
      });
      return null;
    } finally {
      setPending(n => n - 1);
    }
  };
  const deleteConversation = async (id: string, onDeleted: () => void) => {
    setPending(n => n + 1);
    try {
      const result = (await mutation.mutateAsync({
        path: '/conversations/' + id,
        body: {},
        method: 'DELETE',
      })) as { taskIds: string[] };
      await Promise.all([
        client.cancelQueries({ queryKey: ['dashboard'] }),
        client.cancelQueries({ queryKey: ['conversation', id] }),
      ]);
      const taskIds = new Set(result.taskIds);
      client.setQueriesData<Dashboard>({ queryKey: ['dashboard'] }, previous => {
        if (!previous) return previous;
        const jobs = previous.jobs
          .filter(
            job => !job.taskIds.length || job.taskIds.some(task => !taskIds.has(task)),
          )
          .map(job => ({
            ...job,
            taskIds: job.taskIds.filter(task => !taskIds.has(task)),
          }));
        const jobIds = new Set(jobs.map(job => job.id));
        return {
          ...previous,
          conversations: previous.conversations.filter(
            conversation => conversation.id !== id,
          ),
          tasks: previous.tasks.filter(task => !taskIds.has(task.id)),
          greetingBatches: previous.greetingBatches?.filter(
            batch => !taskIds.has(batch.taskId),
          ),
          contactBatches: previous.contactBatches?.filter(
            batch => !taskIds.has(batch.taskId),
          ),
          jobs,
          threads: previous.threads.filter(thread => jobIds.has(thread.jobId)),
          resumes: previous.resumes.filter(resume => jobIds.has(resume.jobId)),
          stats: {
            jobs: jobs.length,
            matched: jobs.filter(job => job.match.eligible).length,
            contacted: jobs.filter(job =>
              ['contacted', 'replied', 'resume_ready', 'submitted'].includes(
                job.status,
              ),
            ).length,
            replies: jobs.filter(job =>
              ['replied', 'resume_ready', 'submitted'].includes(job.status),
            ).length,
          },
        };
      });
      // The route update may not have committed yet. Evicting an active query
      // would recreate its observer and request the deleted conversation.
      client.setQueryData(['conversation', id], null);
      void client.invalidateQueries({
        queryKey: ['conversation', id],
        refetchType: 'none',
      });
      client.removeQueries({
        queryKey: ['conversation', id],
        type: 'inactive',
      });
      onDeleted();
      if (!streamConnected) void sync.catchUp();
      toast.add({ type: 'success', title: '对话已删除' });
    } catch (error) {
      toast.add({
        type: 'error',
        title: error instanceof Error ? error.message : '删除失败，请重试',
      });
    } finally {
      setPending(n => n - 1);
    }
  };
  const sendMessage = (input: MessageInput) => submitMessage(client, input);
  return {
    sendMessage,
    dashboard,
    transcript,
    act,
    deleteConversation,
    streamConnected,
    bossActionRequired,
    setBossActionRequired,
    pending: pending > 0,
  };
}
