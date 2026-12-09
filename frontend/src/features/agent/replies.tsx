import { useState } from 'react';

import { ArrowUpRight, FileText, Inbox, RefreshCw } from 'lucide-react';

import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyTitle,
} from '@/components/ui/empty';
import { Input } from '@/components/ui/input';
import { toast } from '@/components/ui/toast';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { labels, time } from '@/lib/api';
import { usesBaseResume } from '@/lib/resume';

import type { Dashboard, Resume, Thread } from '@shared/types';

import type { Act } from './use-agent';

export const lastRecruiterMessage = (thread: Thread) =>
  thread.messages.findLast(message => message.role === 'recruiter');

export function RecruiterReplies({
  data,
  act,
  pending,
  onJob,
  onResume,
  onConnect,
}: {
  data: Dashboard;
  act: Act;
  pending: boolean;
  onJob: (id: string) => void;
  onResume: (id: string) => void;
  onConnect: () => void;
}) {
  const [filter, setFilter] = useState('all');
  const [search, setSearch] = useState('');
  const [checking, setChecking] = useState(false);
  const [generating, setGenerating] = useState<string | null>(null);
  const threads = data.threads
    .filter(lastRecruiterMessage)
    .sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));
  const monitor = data.replyMonitor;
  const scanning =
    checking || monitor?.status === 'queued' || monitor?.status === 'leased';
  const filters = [
    ['all', '全部'],
    ['resume_request', '索要简历'],
    ['rejection', '不合适'],
    ['interview', '面试邀约'],
    ['other', '其他回复'],
  ];
  const inFilter = (thread: Thread, value: string) =>
    value === 'all' ||
    (value === 'other'
      ? !['resume_request', 'rejection', 'interview'].includes(thread.intent)
      : thread.intent === value);
  const visible = threads.filter(
    thread =>
      inFilter(thread, filter) &&
      `${thread.company} ${thread.recruiter} ${thread.title} ${thread.messages.map(m => m.text).join(' ')}`
        .toLowerCase()
        .includes(search.trim().toLowerCase()),
  );
  const check = async () => {
    setChecking(true);
    try {
      const result = await act<{ message: string }>('/monitor');
      if (result) {
        toast.add({ type: 'info', title: result.message });
      }
    } finally {
      setChecking(false);
    }
  };
  const openJob = (thread: Thread) => {
    if (thread.unread) void act('/threads/' + thread.id + '/read');
    onJob(thread.jobId);
  };
  return (
    <div className="hr-replies-page">
      <div className="hr-replies-heading">
        <div>
          <h1>HR 回复</h1>
          <p className="muted-note">
            {threads.length} 位招聘方已回复 · {threads.filter(t => t.unread).length}{' '}
            条未查看
          </p>
        </div>
        <Button
          variant="outline"
          disabled={pending || scanning || !data.bridge.connected}
          onClick={() => void check()}
        >
          <RefreshCw
            data-icon="inline-start"
            className={scanning ? 'animate-spin' : undefined}
          />
          {scanning ? '正在检查回复…' : '检查新回复'}
        </Button>
      </div>
      {!data.bridge.connected ? (
        <Alert>
          <Inbox />
          <AlertTitle>连接 BOSS 后可检查新回复</AlertTitle>
          <AlertDescription>
            <p>已保存的回复可以继续查看。连接后点击“检查新回复”更新。</p>
            <Button variant="outline" size="sm" onClick={onConnect}>
              连接 BOSS
            </Button>
          </AlertDescription>
        </Alert>
      ) : null}
      {monitor ? (
        <Alert variant={monitor.status === 'failed' ? 'destructive' : 'default'}>
          <AlertTitle>
            {scanning
              ? '正在读取 BOSS 聊天记录'
              : monitor.status === 'failed'
                ? '上次检查未完成'
                : '回复检查结果'}
          </AlertTitle>
          <AlertDescription>
            <p role="status">{monitor.message}</p>
            {monitor.lastCompletedAt ? (
              <p>上次成功检查：{time(monitor.lastCompletedAt)}</p>
            ) : null}
            {monitor.skipped?.length ? (
              <details>
                <summary>
                  {monitor.skipped.length} 个会话暂未读到，不能判断是否有回复
                </summary>
                <ul>
                  {monitor.skipped.map(row => {
                    const job = data.jobs.find(j => j.id === row.jobId);
                    return (
                      <li key={row.jobId}>
                        {job?.company || '招聘方'} · {job?.title}：{row.reason}
                      </li>
                    );
                  })}
                </ul>
              </details>
            ) : null}
          </AlertDescription>
        </Alert>
      ) : null}
      <div className="hr-replies-controls">
        <ToggleGroup
          value={[filter]}
          onValueChange={values => {
            if (values[0]) setFilter(values[0]);
          }}
          aria-label="按 HR 回复分类"
          className="hr-reply-filters"
        >
          {filters.map(([value, label]) => (
            <ToggleGroupItem key={value} value={value}>
              {label} <span>{threads.filter(t => inFilter(t, value)).length}</span>
            </ToggleGroupItem>
          ))}
        </ToggleGroup>
        <Input
          placeholder="搜索公司、HR、岗位或回复"
          aria-label="搜索 HR 回复"
          value={search}
          onChange={event => setSearch(event.target.value)}
        />
      </div>
      {!visible.length ? (
        <Empty>
          <EmptyHeader>
            <EmptyTitle>
              {threads.length ? '没有符合条件的回复' : '还没有读取到 HR 回复'}
            </EmptyTitle>
            <EmptyDescription>
              {threads.length
                ? '切换分类或调整搜索词。'
                : '点击“检查新回复”，读取已沟通岗位的聊天记录。没有读到记录，不代表 HR 没有回复。'}
            </EmptyDescription>
          </EmptyHeader>
        </Empty>
      ) : (
        <div className="hr-reply-list">
          {visible.map(thread => {
            const job = data.jobs.find(j => j.id === thread.jobId);
            const resume = data.resumes.find(r => r.jobId === thread.jobId);
            const message = lastRecruiterMessage(thread);
            if (!message) return null;
            return (
              <article key={thread.id} className="hr-reply-item">
                <button
                  className="hr-reply-open"
                  onClick={() => openJob(thread)}
                  aria-label={`查看 ${thread.company} ${thread.recruiter} 的回复`}
                >
                  <span className="hr-reply-title">
                    <strong>{thread.company}</strong>
                    <span>{thread.recruiter || '招聘方'}</span>
                    <Badge
                      variant={thread.intent === 'rejection' ? 'outline' : 'secondary'}
                    >
                      {thread.intent === 'rejection' ? '不合适' : labels[thread.intent]}
                    </Badge>
                    {thread.unread ? <Badge variant="outline">未查看</Badge> : null}
                  </span>
                  <span className="muted-note">
                    {thread.title}
                    {job?.salaryText ? ' · ' + job.salaryText : ''}
                  </span>
                  <span className="hr-reply-text">{message.text}</span>
                  <span className="muted-note">{time(thread.updatedAt)}</span>
                </button>
                <div className="inline-actions">
                  <Button size="sm" variant="ghost" onClick={() => openJob(thread)}>
                    查看完整对话
                  </Button>
                  {thread.intent === 'resume_request' ? (
                    resume && usesBaseResume(resume) && resume.state !== 'failed' ? (
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => onResume(resume.id)}
                      >
                        <FileText data-icon="inline-start" />
                        {resume.state === 'ready'
                          ? '查看岗位简历'
                          : resume.state === 'rendering'
                            ? '简历生成中'
                            : '查看简历状态'}
                      </Button>
                    ) : (
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={
                          pending ||
                          generating === thread.jobId ||
                          !data.settings.hasApiKey
                        }
                        onClick={() => {
                          setGenerating(thread.jobId);
                          void act<Resume>(
                            '/jobs/' + thread.jobId + '/resume',
                            {},
                            '岗位简历已生成',
                          )
                            .then(result => {
                              if (result) onResume(result.id);
                            })
                            .finally(() => setGenerating(null));
                        }}
                      >
                        <FileText data-icon="inline-start" />
                        {generating === thread.jobId
                          ? '正在生成…'
                          : resume
                            ? '按底稿重新生成'
                            : '生成岗位简历'}
                      </Button>
                    )
                  ) : null}
                  {job?.url ? (
                    <Button
                      variant="ghost"
                      size="sm"
                      nativeButton={false}
                      render={<a href={job.url} target="_blank" rel="noreferrer" />}
                    >
                      原始岗位
                      <ArrowUpRight data-icon="inline-end" />
                    </Button>
                  ) : null}
                </div>
              </article>
            );
          })}
        </div>
      )}
    </div>
  );
}
