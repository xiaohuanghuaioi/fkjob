import { useState } from 'react';

import {
  Check,
  ChevronDown,
  ChevronRight,
  CircleAlert,
  Clock,
  Download,
  FileText,
  LoaderCircle,
  Play,
  Search,
  Send,
  Sparkles,
} from 'lucide-react';

import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Badge } from '@/components/ui/badge';
import { Bubble, BubbleContent } from '@/components/ui/bubble';
import { Button } from '@/components/ui/button';
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible';
import { Message, MessageContent } from '@/components/ui/message';
import {
  MessageScroller,
  MessageScrollerViewport,
  MessageScrollerContent,
  MessageScrollerItem,
  MessageScrollerButton,
  MessageScrollerProvider,
} from '@/components/ui/message-scroller';
import {
  Trace,
  TraceCollapsible,
  TraceCollapsibleContent,
  TraceCollapsibleTrigger,
  TraceIcon,
  TraceLine,
  TraceTitle,
} from '@/components/ui/trace';
import { contactable, greetingReady, labels, time } from '@/lib/api';

import type {
  Dashboard,
  GreetingBatch,
  Job,
  MessageInput,
  SearchBatchTelemetry,
  Task,
  Transcript,
} from '@shared/types';

import { ContactProgress } from './contact-progress';
import type { Act } from './use-agent';

export function AgentTranscript({
  transcript,
  data,
  act,
  pending,
  onJob,
  onResume,
  onConnectBoss,
  onRetryMessage,
}: {
  transcript: Transcript;
  data: Dashboard;
  act: Act;
  pending: boolean;
  onJob: (id: string) => void;
  onResume: (id: string) => void;
  onConnectBoss: () => void;
  onRetryMessage: (input: MessageInput) => void;
}) {
  const continuations = latestTaskContinuations(transcript);
  const turns = [
    ...transcript.tasks.map(task => ({
      task,
      at: task.createdAt,
      message: undefined,
    })),
    ...transcript.messages
      .filter(message => message.role === 'user' && !!message.turnId && !message.runId)
      .map(message => ({ message, at: message.at, task: undefined })),
  ].sort((a, b) => a.at.localeCompare(b.at));
  return (
    <MessageScrollerProvider
      key={
        turns.at(-1)?.task?.turnId ||
        turns.at(-1)?.task?.id ||
        turns.at(-1)?.message?.turnId ||
        transcript.id
      }
      autoScroll
      defaultScrollPosition="last-anchor"
    >
      <MessageScroller>
        <MessageScrollerViewport>
          <MessageScrollerContent
            className="transcript-content"
            aria-label="求职对话记录"
          >
            {turns.map(turn => {
              if (turn.message) {
                const user = turn.message;
                const answer = transcript.messages.find(
                  m => m.role === 'assistant' && m.turnId === user.turnId,
                );
                const continuedTask = transcript.tasks.find(
                  task => continuations.get(task.id) === user.turnId,
                );
                return (
                  <MessageScrollerItem
                    key={user.turnId}
                    messageId={user.turnId || user.id}
                    scrollAnchor
                    className="agent-turn"
                  >
                    <Message align="end">
                      <MessageContent>
                        <Bubble variant="muted" align="end">
                          <BubbleContent>{user.text}</BubbleContent>
                        </Bubble>
                      </MessageContent>
                    </Message>
                    <Message>
                      <MessageContent>
                        <div className="assistant-identity">
                          <span className="assistant-glyph">f</span>
                          <span>FKJOB</span>
                        </div>
                        <div
                          className="assistant-answer"
                          aria-busy={answer?.status === 'in_progress'}
                        >
                          {answer &&
                          ['sending', 'queued', 'in_progress'].includes(
                            answer.status || '',
                          ) ? (
                            <p
                              className="flex items-center gap-2 text-muted-foreground"
                              role="status"
                            >
                              <LoaderCircle
                                className="size-4 animate-spin"
                                aria-hidden="true"
                              />
                              {answer.status === 'sending'
                                ? '正在提交…'
                                : answer.status === 'queued'
                                  ? '等待处理…'
                                  : answer.text
                                    ? '正在回复…'
                                    : '正在处理…'}
                            </p>
                          ) : null}
                          {answer?.text.split('\n\n').map((paragraph, index) => (
                            <p key={index} className="whitespace-pre-line">
                              {paragraph}
                            </p>
                          ))}
                          {answer?.status === 'failed' ? (
                            <Button
                              size="sm"
                              variant="outline"
                              onClick={() => {
                                if (answer.retryInput)
                                  onRetryMessage(answer.retryInput);
                                else void act('/messages/' + user.turnId + '/retry');
                              }}
                            >
                              重试
                            </Button>
                          ) : null}
                        </div>
                        {continuedTask ? (
                          <SearchTaskDetails
                            task={continuedTask}
                            data={data}
                            act={act}
                            pending={pending}
                            onJob={onJob}
                            onResume={onResume}
                            onConnectBoss={onConnectBoss}
                          />
                        ) : null}
                      </MessageContent>
                    </Message>
                  </MessageScrollerItem>
                );
              }
              const { task } = turn;
              const user = transcript.messages.find(
                m =>
                  m.role === 'user' &&
                  (m.runId === task.id ||
                    (!m.runId && !m.turnId && m.conversationId === task.id)),
              );
              const answer = transcript.messages.find(
                m =>
                  m.role === 'assistant' &&
                  (m.runId === task.id ||
                    (!m.runId && !m.turnId && m.conversationId === task.id)),
              );
              return (
                <MessageScrollerItem
                  key={task.id}
                  messageId={task.id}
                  scrollAnchor
                  className="agent-turn"
                >
                  <Message align="end">
                    <MessageContent>
                      <Bubble variant="muted" align="end">
                        <BubbleContent>{user?.text || task.prompt}</BubbleContent>
                      </Bubble>
                    </MessageContent>
                  </Message>
                  <Message>
                    <MessageContent>
                      <div className="assistant-identity">
                        <span className="assistant-glyph">f</span>
                        <span>FKJOB</span>
                      </div>
                      {continuations.has(task.id) ? (
                        <div className="assistant-answer">
                          <p>搜索进度和岗位结果已移至后续的继续消息。</p>
                        </div>
                      ) : (
                        <SearchTaskDetails
                          task={task}
                          data={data}
                          text={answer?.text}
                          replying={answer?.status === 'in_progress'}
                          act={act}
                          pending={pending}
                          onJob={onJob}
                          onResume={onResume}
                          onConnectBoss={onConnectBoss}
                        />
                      )}
                    </MessageContent>
                  </Message>
                </MessageScrollerItem>
              );
            })}
          </MessageScrollerContent>
        </MessageScrollerViewport>
        <MessageScrollerButton aria-label="跳到最新消息" />
      </MessageScroller>
    </MessageScrollerProvider>
  );
}

export function latestTaskContinuations(transcript: Transcript): Map<string, string> {
  const tasks = new Set(transcript.tasks.map(task => task.id));
  const continuations = new Map<string, string>();
  for (const message of [...transcript.messages].sort((a, b) =>
    a.at.localeCompare(b.at),
  )) {
    if (message.role !== 'assistant' || !message.turnId) continue;
    const taskId =
      message.taskId || message.toolResults?.find(result => result.task?.id)?.task?.id;
    if (taskId && message.runId !== taskId && tasks.has(taskId))
      continuations.set(taskId, message.turnId);
  }
  return continuations;
}

function SearchTaskDetails({
  task,
  data,
  text,
  replying = false,
  act,
  pending,
  onJob,
  onResume,
  onConnectBoss,
}: {
  task: Task;
  data: Dashboard;
  text?: string;
  replying?: boolean;
  act: Act;
  pending: boolean;
  onJob: (id: string) => void;
  onResume: (id: string) => void;
  onConnectBoss: () => void;
}) {
  return (
    <>
      <RunActivity task={task} data={data} />
      <div className="assistant-answer" aria-busy={replying}>
        {replying ? <p role="status">正在回复…</p> : null}
        <p className="whitespace-pre-line">{task.message}</p>
        {text && text !== task.message ? (
          replying ? (
            <p className="whitespace-pre-line">{text}</p>
          ) : (
            <Collapsible>
              <CollapsibleTrigger render={<Button variant="ghost" size="sm" />}>
                查看创建任务时的说明
              </CollapsibleTrigger>
              <CollapsibleContent>
                <p className="whitespace-pre-line">{text}</p>
              </CollapsibleContent>
            </Collapsible>
          )
        ) : null}
        {task.searchPlan ? (
          <SearchPlanSummary task={task} />
        ) : (
          <p className="criteria-line">
            {task.criteria.city} · {task.criteria.roles.join(' / ')} ·{' '}
            {task.criteria.salaryMin}–{task.criteria.salaryMax}K
            {` · 目标 ${task.criteria.budget} 个岗位`}
            {task.criteria.excludes.length
              ? ' · 排除' + task.criteria.excludes.join('、')
              : ''}
          </p>
        )}
        {task.stage === 'scheduled' ? (
          <Button
            size="sm"
            variant="outline"
            disabled={pending}
            onClick={() => void act('/tasks/' + task.id + '/cancel', {})}
          >
            取消定时搜索
          </Button>
        ) : null}
        {task.status === 'required_action' &&
        task.stage !== 'scheduled' &&
        task.searchReview?.status !== 'pending' ? (
          <div className="inline-actions">
            {task.source === 'liepin' ? (
              <Button
                size="sm"
                variant="outline"
                disabled={pending}
                onClick={() => void act('/connectors/liepin/connect')}
              >
                打开猎聘窗口
              </Button>
            ) : (
              task.mode === 'live' && (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={pending}
                  onClick={
                    task.stage === 'connect'
                      ? onConnectBoss
                      : () => void act('/connectors/boss/connect')
                  }
                >
                  {task.stage === 'connect' ? '连接 BOSS 插件' : '打开 BOSS 窗口'}
                </Button>
              )
            )}
            <Button
              size="sm"
              variant="outline"
              disabled={
                pending ||
                (task.mode === 'live' &&
                  task.source !== 'liepin' &&
                  (!data.bridge.connected || data.bridge.ready === false))
              }
              onClick={() => void act('/tasks/' + task.id + '/resume', {})}
            >
              <Play data-icon="inline-start" />
              继续任务
            </Button>
          </div>
        ) : null}
        {task.canContinueSearch ? (
          <div className="inline-actions">
            {task.source === 'liepin' ? (
              <Button
                size="sm"
                variant="outline"
                disabled={pending}
                onClick={() => void act('/connectors/liepin/connect')}
              >
                打开猎聘窗口
              </Button>
            ) : null}
            {task.mode === 'live' &&
            task.source !== 'liepin' &&
            !data.bridge.connected ? (
              <Button
                size="sm"
                variant="outline"
                disabled={pending}
                onClick={onConnectBoss}
              >
                打开 BOSS 窗口
              </Button>
            ) : null}
            <Button
              size="sm"
              variant="outline"
              disabled={
                pending ||
                (task.mode === 'live' &&
                  task.source !== 'liepin' &&
                  (!data.bridge.connected || data.bridge.ready === false))
              }
              onClick={() => void act('/tasks/' + task.id + '/resume', {})}
            >
              <Play data-icon="inline-start" />
              继续搜索
            </Button>
          </div>
        ) : null}
        {task.error ? <p className="error-text">{task.error}</p> : null}
      </div>
      <SearchOutcome task={task} />
      <JobResults
        jobs={data.jobs.filter(
          j =>
            j.taskIds.includes(task.id) &&
            !(
              task.searchReview?.status === 'pending' &&
              task.searchReview.candidates.some(row => row.id === j.id)
            ),
        )}
        task={task}
        act={act}
        pending={pending}
        onJob={onJob}
        batch={data.greetingBatches?.find(b => b.taskId === task.id)}
        hasApiKey={data.settings.hasApiKey}
        contactLimited={!!data.contactLimit}
      />
      {data.contactBatches
        ?.filter(batch => batch.taskId === task.id)
        .map(batch => (
          <ContactProgress
            key={batch.id}
            batch={batch}
            bridge={data.bridge}
            onJob={onJob}
            jobs={data.jobs}
            quota={data.quota}
            act={act}
            contactLimited={!!data.contactLimit}
            pending={pending}
            onRecheck={
              task.source === 'liepin'
                ? undefined
                : () => void act('/contact-batches/' + batch.id + '/recheck', {})
            }
          />
        ))}
      <RunDeliveries task={task} data={data} onJob={onJob} onResume={onResume} />
    </>
  );
}

function searchOutcome(task: Task) {
  const target = task.searchPlan?.total ?? task.criteria.budget;
  const listOnly = !!task.searchPlan?.listOnly;
  const found =
    task.searchProgress?.found ??
    (listOnly ? task.counts.collected : task.counts.matched);
  return (
    task.searchSummary ?? {
      target,
      found,
      remaining: Math.max(0, target - found),
      pendingDetails: listOnly
        ? 0
        : Math.max(
            0,
            task.counts.collected -
              task.counts.detailed -
              (task.counts.unavailable ?? 0),
          ),
      listOnly,
      targetReached:
        target > 0 &&
        found >= target &&
        (listOnly ||
          task.counts.detailed + (task.counts.unavailable ?? 0) >=
            task.counts.collected),
      exhausted: false,
    }
  );
}

function SearchOutcome({ task }: { task: Task }) {
  const result = searchOutcome(task);
  const running = ['queued', 'in_progress'].includes(task.status);
  return (
    <Alert aria-label="搜索进度与下一步">
      <Search />
      <AlertTitle>
        {task.source === 'liepin' ? '猎聘' : 'BOSS'} ·{' '}
        {result.targetReached
          ? '已收齐目标岗位'
          : running
            ? '搜索进行中'
            : task.status === 'canceled'
              ? '搜索已取消'
              : '目标尚未收齐'}
      </AlertTitle>
      <AlertDescription>
        <p>
          已收集 {task.counts.collected} · 完整 JD {task.counts.detailed} ·{' '}
          {result.listOnly ? '列表初筛通过' : '符合条件'} {result.found}/{result.target}
          {task.counts.unavailable ? ` · 已停止招聘 ${task.counts.unavailable}` : ''}
          {result.remaining > 0 ? ` · 还差 ${result.remaining} 个` : ''}
        </p>
        <p>
          {task.searchReview?.status === 'pending' && task.status !== 'canceled'
            ? '请先在输入框上方确认新一批候选，确认前不会继续读取详情或搜索。'
            : task.status === 'canceled'
              ? '任务已取消。已收集的岗位仍可查看，需要继续找时请发起新搜索。'
              : result.listOnly
                ? '当前仅做列表初筛，需读取完整 JD 后才能生成并发送招呼。'
                : result.targetReached
                  ? '下一步：查看匹配岗位，生成或检查招呼，再点击发送招呼。'
                  : result.exhausted && !result.pendingDetails
                    ? '当前搜索词的可用结果已读完，可调整搜索条件发起新搜索。'
                    : result.pendingDetails
                      ? `还有 ${result.pendingDetails} 份 JD 待读取，${running ? '任务会继续处理。' : '可继续任务补全详情和搜索。'}`
                      : running
                        ? '任务会继续搜索，按符合条件的岗位数量计算进度。'
                        : '可从原进度继续搜索；异常原因见上方任务状态。'}
          找到岗位不代表已发送招呼。
        </p>
      </AlertDescription>
    </Alert>
  );
}

function SearchPlanSummary({ task }: { task: Task }) {
  const plan = task.searchPlan;
  if (!plan) return null;
  return (
    <div className="criteria-line flex flex-col gap-1" aria-label="搜索计划">
      <p>
        {plan.city} · 共 {plan.total} 个岗位 ·{' '}
        {plan.strategy === 'round_robin' && plan.rotationRequested
          ? '分组轮换收集'
          : '按分组顺序收集'}
        {plan.excludeSeen ? ' · 排除历史岗位' : ' · 包含历史岗位'}
        {plan.listOnly ? ' · 仅列表初筛，完整 JD 未核实' : ''}
      </p>
      {plan.groups.map(group => {
        const progress = task.searchProgress?.groups.find(item => item.id === group.id);
        const batch = progress?.latestBatch;
        return (
          <div key={group.id} className="flex flex-col gap-0.5">
            <p>
              {group.name} · {group.salaryMin}–{group.salaryMax}K · 优先 {group.count}{' '}
              个
              {progress
                ? ` · ${plan.listOnly ? '初筛通过' : '已找到'} ${progress.found} 个`
                : ''}
              {progress?.pending ? ` · 待核实 ${progress.pending} 个` : ''}
            </p>
            {batch ? <SearchBatchStatus batch={batch} /> : null}
          </div>
        );
      })}
      {plan.excludes.length ? <p>排除：{plan.excludes.join('、')}</p> : null}
    </div>
  );
}

function SearchBatchStatus({ batch }: { batch: SearchBatchTelemetry }) {
  const before = batch.scrollTopBefore;
  const after = batch.scrollTopAfter;
  const movement =
    before !== null && before !== undefined && after !== null && after !== undefined
      ? `滚动 ${Math.round(before)}→${Math.round(after)}`
      : null;
  const observed = batch.uniqueObserved ?? batch.observed;
  const added = batch.newCards ?? batch.candidates;
  const evidence =
    batch.endEvidence === 'bottom_retry_no_new'
      ? '回滚再下滚后无新增，已判定本词无更多'
      : batch.endEvidence === 'page_marker_or_empty'
        ? '页面返回结束标记'
        : batch.stopReason === 'loading_stalled'
          ? '加载停滞，未确认到底'
          : batch.stopReason === 'load_limit'
            ? '达到本批滚动上限'
            : batch.stopReason === 'target_reached'
              ? '已达到本批目标'
              : null;
  const retry = batch.bottomRetry?.attempted
    ? batch.bottomRetry.loadedNew
      ? '回滚重试后有新增'
      : '已回滚重试'
    : null;
  const details = [
    batch.query ? `词：${batch.query}` : null,
    movement,
    observed !== null && observed !== undefined ? `观察 ${observed}` : null,
    added !== null && added !== undefined ? `新增 ${added}` : null,
    batch.duplicates !== null && batch.duplicates !== undefined
      ? `重复 ${batch.duplicates}`
      : null,
    batch.repeatedScans !== null && batch.repeatedScans !== undefined
      ? `同卡反复扫描 ${batch.repeatedScans} 次`
      : null,
    batch.loadActions !== null &&
    batch.loadActions !== undefined &&
    batch.successfulLoads !== null &&
    batch.successfulLoads !== undefined
      ? `加载 ${batch.successfulLoads}/${batch.loadActions} 次成功`
      : null,
    batch.failedLoads !== null && batch.failedLoads !== undefined
      ? `加载失败 ${batch.failedLoads}`
      : null,
    retry,
  ].filter(Boolean);
  if (!details.length && !evidence) return null;
  return (
    <p className="text-xs text-muted-foreground" aria-label="最近搜索批次诊断">
      最近批次：{details.join(' · ')}
      {evidence ? ` · ${evidence}` : ''}
    </p>
  );
}

function RunActivity({ task, data }: { task: Task; data: Dashboard }) {
  const running = ['queued', 'in_progress'].includes(task.status);
  const events = data.events.filter(e => e.runId === task.id);
  const Icon =
    task.stage === 'scheduled'
      ? Clock
      : running
        ? LoaderCircle
        : ['failed', 'required_action'].includes(task.status) ||
            (task.status === 'completed' && !searchOutcome(task).targetReached)
          ? CircleAlert
          : Check;
  return (
    <Trace>
      <TraceCollapsible>
        <TraceCollapsibleTrigger>
          <TraceLine
            status={
              running ? 'running' : task.status === 'failed' ? 'error' : undefined
            }
          >
            <TraceIcon>
              <Icon className={running ? 'animate-spin' : undefined} />
            </TraceIcon>
            <TraceTitle>
              {task.stage === 'scheduled'
                ? '等待定时启动'
                : running
                  ? task.message
                  : task.status === 'completed'
                    ? searchOutcome(task).targetReached
                      ? '已收齐目标岗位'
                      : '本轮搜索已结束，目标尚未收齐'
                    : labels[task.status]}
            </TraceTitle>
          </TraceLine>
        </TraceCollapsibleTrigger>
        <TraceCollapsibleContent>
          <div className="run-events">
            {events.map(e => (
              <p key={e.seq}>
                <span>
                  {new Date(e.at).toLocaleTimeString('zh-CN', {
                    hour12: false,
                  })}
                </span>
                {e.message}
              </p>
            ))}
          </div>
          <p className="muted-note">
            {task.parser === 'model' ? '模型解析' : '规则解析'} · 收集{' '}
            {task.counts.collected} · 完整 JD {task.counts.detailed} · 匹配{' '}
            {task.counts.matched}
          </p>
          <a
            className="text-xs text-muted-foreground underline underline-offset-4"
            href={`/api/tasks/${encodeURIComponent(task.id)}/diagnostics/export`}
            download
          >
            下载完整执行日志
          </a>
        </TraceCollapsibleContent>
      </TraceCollapsible>
    </Trace>
  );
}

function JobResults({
  jobs,
  task,
  act,
  pending,
  onJob,
  batch,
  hasApiKey,
  contactLimited,
}: {
  jobs: Job[];
  task: Task;
  act: Act;
  pending: boolean;
  onJob: (id: string) => void;
  batch?: GreetingBatch;
  hasApiKey: boolean;
  contactLimited: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  if (!jobs.length) return null;
  const listOnly = task.searchPlan?.listOnly;
  const candidates = listOnly
    ? []
    : jobs.filter(contactable).slice(0, task.criteria.budget);
  const activeBatch = !!batch && ['queued', 'in_progress'].includes(batch.status);
  const ready = candidates.filter(
    j => (j.mode === 'demo' || j.description.trim().length >= 80) && greetingReady(j),
  );
  const canSend = !listOnly;
  const limited = task.source !== 'liepin' && contactLimited;
  const stopped = task.status === 'canceled' || task.stage === 'paused';
  const row = (j: Job, i: number) => (
    <button
      className="job-result"
      key={j.id}
      onClick={() => onJob(j.id)}
      aria-label={`查看岗位 ${j.title} ${j.company}`}
    >
      <span className="job-index">{String(i + 1).padStart(2, '0')}</span>
      <span className="job-result-body">
        <span className="job-result-title">{j.title}</span>
        <span className="job-result-meta">
          {j.company} · {j.city}
          {j.platform === 'liepin' ? ' · 猎聘' : ''}
          {j.recruiter ? ' · ' + j.recruiter : ''}
        </span>
      </span>
      <span className="job-result-end">
        <strong>{j.salaryText || '薪资待核实'}</strong>
        <span>
          {[
            'contacted',
            'replied',
            'resume_ready',
            'submitted',
            'queued',
            'uncertain',
          ].includes(j.status)
            ? labels[j.status]
            : listOnly
              ? '列表初筛'
              : j.match.eligible
                ? `匹配 ${j.match.score}`
                : j.detailStatus === 'unavailable'
                  ? '已停止招聘'
                  : j.description.trim().length < 80
                    ? '待补全 JD'
                    : '不符合条件'}
        </span>
      </span>
      <ChevronRight aria-hidden="true" />
    </button>
  );
  return (
    <section className="job-results" aria-label="岗位筛选结果">
      <div className="results-label">
        <Search />
        <span>{jobs.length} 个岗位</span>
      </div>
      {jobs.slice(0, 5).map(row)}
      {jobs.length > 5 ? (
        <Collapsible open={expanded} onOpenChange={setExpanded}>
          <CollapsibleContent>
            {jobs.slice(5).map((j, i) => row(j, i + 5))}
          </CollapsibleContent>
          <CollapsibleTrigger
            render={<Button variant="ghost" size="sm" className="show-results" />}
          >
            <ChevronDown data-icon="inline-start" />
            {expanded ? '收起岗位列表' : `查看其余 ${jobs.length - 5} 个岗位`}
          </CollapsibleTrigger>
        </Collapsible>
      ) : null}
      <div className="results-actions">
        {!listOnly ? (
          <Button
            size="sm"
            variant="outline"
            disabled={pending || activeBatch || !candidates.length || !hasApiKey}
            onClick={() =>
              void act(
                '/greetings/batches',
                { taskId: task.id, force: !!batch },
                '整批招呼已开始生成',
              )
            }
          >
            <Sparkles data-icon="inline-start" />
            {activeBatch
              ? '整批招呼生成中'
              : batch
                ? '重新生成整批招呼'
                : '整批生成招呼'}
            {candidates.length ? `（${candidates.length}）` : ''}
          </Button>
        ) : null}
        {canSend ? (
          <Button
            size="sm"
            variant="outline"
            disabled={pending || activeBatch || !ready.length || limited || stopped}
            onClick={() =>
              void act('/contact', {
                jobIds: ready.map(j => j.id),
                taskId: task.id,
              })
            }
          >
            <Send data-icon="inline-start" />
            {limited ? '今日沟通已达上限' : '发送招呼'}
            {ready.length ? `（${ready.length}）` : ''}
          </Button>
        ) : null}
        <Button
          size="sm"
          variant="ghost"
          nativeButton={false}
          render={<a href={'/api/export.csv?mode=' + task.mode} download />}
        >
          <Download data-icon="inline-start" />
          导出名单
        </Button>
      </div>
      {!listOnly ? (
        <p className="muted-note">
          尚未联系的匹配岗位 {candidates.length} 个 · 招呼已就绪 {ready.length} 个。
          {activeBatch
            ? '正在生成招呼，完成后可发送。'
            : ready.length
              ? '可先查看文案，再点击发送招呼；发送进度会按本批次显示。'
              : candidates.length
                ? '下一步：生成招呼，或打开岗位手动编辑招呼。'
                : '继续搜索并核实完整 JD 后，符合条件的岗位才可发送招呼。'}
        </p>
      ) : null}
      {batch ? (
        <div>
          <p className="muted-note" role="status" aria-live="polite">
            {activeBatch
              ? '招呼生成中'
              : batch.status === 'canceled'
                ? '招呼生成已停止'
                : '招呼文案生成已结束'}
            {' · '}
            {batch.counts.completed + batch.counts.failed + batch.counts.skipped}/
            {batch.counts.total}
            {' · '}已生成 {batch.counts.completed} · 保留 {batch.counts.skipped} · 失败{' '}
            {batch.counts.failed}
          </p>
          {activeBatch ? (
            <p className="muted-note">
              每个岗位分别结合 JD 和项目报告，刷新或关闭页面后仍会继续。
            </p>
          ) : null}
          <div className="inline-actions">
            {activeBatch ? (
              <Button
                variant="ghost"
                size="sm"
                disabled={pending}
                onClick={() =>
                  void act(
                    '/greetings/batches/' + batch.id + '/cancel',
                    {},
                    '已停止生成',
                  )
                }
              >
                停止生成
              </Button>
            ) : null}
            {!activeBatch && batch.counts.failed > 0 ? (
              <Button
                variant="outline"
                size="sm"
                disabled={pending}
                onClick={() =>
                  void act(
                    '/greetings/batches/' + batch.id + '/retry',
                    {},
                    '失败项已重新排队',
                  )
                }
              >
                重试失败项（{batch.counts.failed}）
              </Button>
            ) : null}
          </div>
          {batch.counts.failed > 0 ? (
            <details className="muted-note">
              <summary>查看生成失败的岗位</summary>
              {batch.items
                .filter(item => item.status === 'failed')
                .map(item => (
                  <p key={item.jobId}>
                    {item.company} · {item.title}：{item.message}
                  </p>
                ))}
            </details>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}

function RunDeliveries({
  task,
  data,
  onJob,
  onResume,
}: {
  task: Task;
  data: Dashboard;
  onJob: (id: string) => void;
  onResume: (id: string) => void;
}) {
  const ids = new Set(
    data.jobs.filter(j => j.taskIds.includes(task.id)).map(j => j.id),
  );
  const threads = data.threads.filter(t => ids.has(t.jobId));
  const resumes = data.resumes.filter(r => ids.has(r.jobId));
  if (!threads.length && !resumes.length) return null;
  return (
    <div className="run-deliveries">
      {threads.map(t => (
        <button className="reply-result" key={t.id} onClick={() => onJob(t.jobId)}>
          <span className="reply-heading">
            {t.recruiter || '招聘方'} · {t.company}
            <Badge variant="secondary">{labels[t.intent]}</Badge>
          </span>
          <span>{t.messages.at(-1)?.text}</span>
          <small>{time(t.updatedAt)}</small>
        </button>
      ))}
      {resumes.map(r => (
        <button className="resume-result" key={r.id} onClick={() => onResume(r.id)}>
          <FileText />
          <span>
            <strong>{r.title}</strong>
            <small>
              {r.state === 'ready'
                ? '岗位简历 · PDF 已就绪'
                : r.state === 'rendering'
                  ? '正在排版'
                  : 'PDF 生成失败'}{' '}
              · {r.factIds.length} 条经历依据
            </small>
          </span>
          <ChevronRight />
        </button>
      ))}
    </div>
  );
}
