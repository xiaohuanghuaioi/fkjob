import { useState } from 'react';

import { useQuery } from '@tanstack/react-query';
import {
  ArrowDownToLine,
  ArrowUpRight,
  Copy,
  FileText,
  Send,
  Sparkles,
} from 'lucide-react';

import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from '@/components/ui/dialog';
import { Field, FieldGroup, FieldLabel } from '@/components/ui/field';
import { Separator } from '@/components/ui/separator';
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
  SheetDescription,
} from '@/components/ui/sheet';
import { Textarea } from '@/components/ui/textarea';
import { toast } from '@/components/ui/toast';
import { api, contactable, greetingReady, labels, time } from '@/lib/api';
import { resumeChanges, usesBaseResume } from '@/lib/resume';

import type { Command, Dashboard, Job, Resume } from '@shared/types';

import { ContactLimitAlert } from './contact-limit-alert';
import type { Act } from './use-agent';

export function JobDetail({
  job,
  data,
  onClose,
  act,
  pending,
  onResume,
}: {
  job?: Job;
  data: Dashboard;
  onClose: () => void;
  act: Act;
  pending: boolean;
  onResume: (id: string) => void;
}) {
  return (
    <Sheet
      open={!!job}
      onOpenChange={open => {
        if (!open) onClose();
      }}
    >
      <SheetContent className="job-sheet" side="right">
        <SheetHeader>
          <SheetTitle>{job?.title || '岗位详情'}</SheetTitle>
          <SheetDescription>
            {job?.company} · {job?.city} · {job?.salaryText}
          </SheetDescription>
        </SheetHeader>
        {job ? (
          <JobDetailBody
            key={job.id}
            job={job}
            data={data}
            act={act}
            pending={pending}
            onResume={onResume}
          />
        ) : null}
      </SheetContent>
    </Sheet>
  );
}

function JobDetailBody({
  job,
  data,
  act,
  pending,
  onResume,
}: {
  job: Job;
  data: Dashboard;
  act: Act;
  pending: boolean;
  onResume: (id: string) => void;
}) {
  const [draft, setDraft] = useState(job.greeting);
  const [savedDraft, setSavedDraft] = useState(job.greeting);
  const [generating, setGenerating] = useState(false);
  const commands = useQuery({
    queryKey: ['commands'],
    queryFn: ({ signal }) =>
      api<{ commands: Command[] }>(
        '/commands?writesOnly=true',
        undefined,
        'GET',
        signal,
      ),
    enabled: job.mode === 'live',
    staleTime: 5000,
    refetchOnWindowFocus: false,
  });
  const contact = commands.data?.commands
    .filter(command => command.type === 'greet' && command.jobId === job.id)
    .sort((a, b) => b.createdAt.localeCompare(a.createdAt))[0];
  const batchItem = data.greetingBatches
    ?.flatMap(batch =>
      ['queued', 'in_progress'].includes(batch.status) ? batch.items : [],
    )
    .find(
      item => item.jobId === job.id && ['queued', 'in_progress'].includes(item.status),
    );
  // Polling may refresh the saved draft; keep local edits intact.
  if (savedDraft !== job.greeting) {
    setSavedDraft(job.greeting);
    if (draft === savedDraft) setDraft(job.greeting);
  }
  const thread = data.threads.find(t => t.jobId === job.id);
  const resumes = data.resumes.filter(r => r.jobId === job.id);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(draft);
      toast.add({ title: '招呼已复制', type: 'success' });
    } catch {
      toast.add({ title: '复制失败，请手动复制', type: 'error' });
    }
  };
  return (
    <div className="detail-body">
      <div className="inline-actions">
        {job.platform === 'liepin' ? <Badge variant="outline">猎聘</Badge> : null}
        <Badge variant="secondary">匹配 {job.match.score}</Badge>
        <Badge variant="outline">{labels[job.status]}</Badge>
        {job.url ? (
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
      {thread ? (
        <>
          <Separator />
          <section>
            <h3>
              招聘方回复{' '}
              <Badge variant="secondary">
                {thread.intent === 'rejection' ? '不合适' : labels[thread.intent]}
              </Badge>
            </h3>
            {thread?.messages.map(m => (
              <div className="recruiter-message" key={m.id}>
                <small>
                  {m.role === 'recruiter' ? '招聘方' : '我'} · {time(m.at)}
                </small>
                <p>{m.text}</p>
              </div>
            ))}
            {thread?.suggestedReply ? (
              <div className="suggested-reply">
                <small>建议回复</small>
                <p>{thread.suggestedReply}</p>
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => {
                    void navigator.clipboard
                      .writeText(thread.suggestedReply)
                      .then(() => toast.add({ title: '回复建议已复制' }))
                      .catch(() => toast.add({ title: '复制失败', type: 'error' }));
                  }}
                >
                  复制回复建议
                </Button>
              </div>
            ) : null}
          </section>
        </>
      ) : null}
      <section>
        <h3>匹配依据</h3>
        <ul className="reason-list">
          {job.match.reasons.map((r, i) => (
            <li key={i}>{r}</li>
          ))}
        </ul>
        {job.match.gaps.length > 0 ? (
          <div className="match-gaps">
            <h4>待核实</h4>
            <ul>
              {job.match.gaps.map((g, i) => (
                <li key={i}>{g}</li>
              ))}
            </ul>
          </div>
        ) : null}
        <Button
          size="sm"
          variant="ghost"
          disabled={pending || !data.settings.hasApiKey}
          onClick={() => void act('/jobs/' + job.id + '/analyze', {}, '匹配说明已更新')}
        >
          <Sparkles data-icon="inline-start" />
          模型分析{!data.settings.hasApiKey ? '（需配置模型）' : null}
        </Button>
      </section>
      <Separator />
      <section>
        <h3>岗位描述</h3>
        <p className="jd-text">
          {job.description || job.detailMessage || '尚未读取完整 JD'}
        </p>
        <p className="muted-note">
          {job.experience} · {job.education} · {job.recruiter} {job.activeText}
        </p>
      </section>
      <Separator />
      <section>
        {job.platform !== 'liepin' ? (
          <ContactLimitAlert
            limit={data.contactLimit}
            pending={pending}
            onRecheck={() => void act('/connectors/boss/recheck')}
          />
        ) : null}
        {contact && contact.status !== 'canceled' ? (
          <Alert
            variant={
              ['failed', 'uncertain'].includes(contact.status)
                ? 'destructive'
                : 'default'
            }
          >
            <AlertTitle>
              {job.platform === 'liepin'
                ? contact.status === 'uncertain'
                  ? '猎聘招呼结果待核实'
                  : contact.status === 'completed'
                    ? '猎聘招呼已发送'
                    : contact.status === 'failed'
                      ? '猎聘招呼未发送成功'
                      : '猎聘招呼发送中'
                : contact.status === 'uncertain'
                  ? '招呼发送结果待核实'
                  : contact.result?.code === 'BOSS_CONTACT_LIMIT'
                    ? data.contactLimit
                      ? 'BOSS 今日沟通已达上限'
                      : '此前发送遇到沟通上限'
                    : {
                        queued: '招呼已加入发送队列',
                        leased: '正在通过 BOSS 发送招呼',
                        completed: '招呼已发送',
                        failed: '招呼未发送成功',
                        uncertain: '招呼发送结果待核实',
                      }[contact.status]}
            </AlertTitle>
            <AlertDescription>
              <p>
                {contact.status === 'queued'
                  ? '等待浏览器执行，完成后会自动更新结果。'
                  : contact.status === 'leased'
                    ? `正在核实${job.platform === 'liepin' ? '猎聘' : 'BOSS'}聊天框、填写招呼语并等待平台确认。`
                    : contact.result?.message ||
                      `请查看${job.platform === 'liepin' ? '猎聘' : 'BOSS'}中的实际聊天记录。`}
              </p>
              {contact.status === 'uncertain' ? (
                <>
                  <p>
                    请先核对{job.platform === 'liepin' ? '猎聘' : 'BOSS'}
                    中是否已发出这条招呼，再选择实际结果。
                  </p>
                  <div className="inline-actions">
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={pending}
                      onClick={() =>
                        void act(
                          '/commands/' + contact.id + '/resolve',
                          { outcome: 'not_sent' },
                          '已确认未发出，可以重新点击联系招聘方',
                        )
                      }
                    >
                      确认未发出
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={pending}
                      onClick={() =>
                        void act(
                          '/commands/' + contact.id + '/resolve',
                          { outcome: 'sent' },
                          '已记录为发送成功',
                        )
                      }
                    >
                      已在{job.platform === 'liepin' ? '猎聘' : 'BOSS'}发出
                    </Button>
                  </div>
                </>
              ) : null}
            </AlertDescription>
          </Alert>
        ) : null}
        {batchItem ? (
          <p className="muted-note" role="status">
            {batchItem.status === 'in_progress'
              ? '正在根据 JD 与项目报告生成招呼…'
              : '已加入整批生成队列，等待生成招呼'}
          </p>
        ) : null}
        <p className="muted-note">
          {job.greetingMeta?.method === 'model'
            ? `${job.greetingMeta.model} · 已结合岗位 JD 与项目报告生成`
            : job.greetingMeta?.method === 'manual'
              ? '已手动编辑'
              : '当前为规则模板，尚未使用大模型生成'}
        </p>
        <FieldGroup>
          <Field>
            <FieldLabel htmlFor="greeting-draft">针对这个 JD 的招呼</FieldLabel>
            <Textarea
              id="greeting-draft"
              disabled={generating}
              value={draft}
              onChange={e => setDraft(e.target.value)}
              rows={5}
              maxLength={3000}
            />
          </Field>
        </FieldGroup>
        <div className="inline-actions">
          <Button
            variant="outline"
            size="sm"
            disabled={
              pending ||
              generating ||
              !!batchItem ||
              !data.settings.hasApiKey ||
              draft !== job.greeting ||
              job.description.trim().length < 80 ||
              !['new', 'shortlisted', 'skipped'].includes(job.status)
            }
            onClick={() => {
              setGenerating(true);
              void act<Job>(
                '/jobs/' + job.id + '/greeting',
                {},
                '已根据 JD 与项目报告生成招呼',
              )
                .then(result => {
                  if (result) {
                    setDraft(result.greeting);
                    setSavedDraft(result.greeting);
                  }
                })
                .finally(() => setGenerating(false));
            }}
          >
            <Sparkles data-icon="inline-start" />
            {generating ? '正在结合 JD 与报告生成…' : '根据 JD 与项目报告生成'}
          </Button>
          <Button
            variant="outline"
            size="sm"
            disabled={pending || draft === job.greeting}
            onClick={() =>
              void act('/jobs/' + job.id, { greeting: draft }, '招呼已保存', 'PATCH')
            }
          >
            保存修改
          </Button>
          <Button variant="ghost" size="sm" onClick={() => void copy()}>
            <Copy data-icon="inline-start" />
            复制
          </Button>
          <Button
            size="sm"
            disabled={
              pending ||
              !!batchItem ||
              !contactable(job) ||
              draft !== job.greeting ||
              (job.mode === 'live' && !greetingReady(job)) ||
              (job.platform !== 'liepin' && !!data.contactLimit)
            }
            onClick={() =>
              void act('/contact', { jobIds: [job.id] }, '招呼已加入发送队列')
            }
          >
            <Send data-icon="inline-start" />
            发送招呼
          </Button>
        </div>
        {draft !== job.greeting ? (
          <p className="muted-note">先保存修改，再重新生成或发送招呼。</p>
        ) : null}
        {job.greetingMeta?.sources ? (
          <details className="muted-note">
            <summary>参考资料（{job.greetingMeta.sources.length} 处）</summary>
            {job.greetingMeta.sources.map(source => (
              <div key={source.id}>
                <p>{source.section}</p>
                <p className="jd-text">{source.excerpt}</p>
              </div>
            ))}
          </details>
        ) : null}
      </section>
      <Separator />
      <section>
        <h3>岗位简历</h3>
        <p className="muted-note">结合岗位 JD 和资料库里的材料生成定向简历。</p>
        <div className="inline-actions">
          <Button
            variant="outline"
            size="sm"
            disabled={pending}
            onClick={() => {
              void act<Resume>('/jobs/' + job.id + '/resume', {}, '简历已生成').then(
                r => {
                  if (r) onResume(r.id);
                },
              );
            }}
          >
            <FileText data-icon="inline-start" />
            生成定向简历
          </Button>
          {resumes[0] ? (
            <Button variant="ghost" size="sm" onClick={() => onResume(resumes[0].id)}>
              预览已有简历
            </Button>
          ) : null}
        </div>
      </section>
      <Button
        variant="ghost"
        size="sm"
        disabled={pending || !['new', 'shortlisted', 'skipped'].includes(job.status)}
        onClick={() =>
          void act(
            '/jobs/' + job.id,
            { status: job.status === 'skipped' ? 'new' : 'skipped' },
            job.status === 'skipped' ? '已恢复岗位' : '已忽略岗位',
            'PATCH',
          )
        }
      >
        {job.status === 'skipped' ? '恢复此岗位' : '忽略此岗位'}
      </Button>
    </div>
  );
}

export function ResumePreview({
  resume,
  job,
  onClose,
  act,
  pending,
}: {
  resume?: Resume;
  job?: Job;
  onClose: () => void;
  act: Act;
  pending: boolean;
}) {
  return (
    <Dialog
      open={!!resume}
      onOpenChange={open => {
        if (!open) onClose();
      }}
    >
      <DialogContent className="resume-dialog">
        <DialogHeader>
          <DialogTitle>{resume?.title || '简历预览'}</DialogTitle>
          <DialogDescription>
            {resumeChanges(resume)}
            {resume?.pageCount ? ` · ${resume.pageCount}页` : ''}
          </DialogDescription>
        </DialogHeader>
        {resume ? (
          <>
            <iframe
              title="岗位简历预览"
              src={'/api/resumes/' + resume.id + '/html'}
              sandbox=""
            />
            <div className="inline-actions">
              <Button
                variant="outline"
                size="sm"
                disabled={!resume.pdfPath}
                nativeButton={false}
                render={<a href={'/api/resumes/' + resume.id + '/pdf'} download />}
              >
                <ArrowDownToLine data-icon="inline-start" />
                PDF
              </Button>
              <Button
                variant="ghost"
                size="sm"
                nativeButton={false}
                render={<a href={'/api/resumes/' + resume.id + '/markdown'} download />}
              >
                Markdown
              </Button>
              {job?.platform !== 'liepin' ? (
                <Button
                  size="sm"
                  disabled={
                    pending ||
                    resume.state !== 'ready' ||
                    !usesBaseResume(resume) ||
                    job?.status === 'submitted'
                  }
                  onClick={() =>
                    void act('/resumes/' + resume.id + '/submit', {}, '简历投递已排队')
                  }
                >
                  <Send data-icon="inline-start" />
                  {job?.status === 'submitted' ? '已投递' : '投递简历'}
                </Button>
              ) : null}
            </div>
            {resume.error ? <p className="error-text">{resume.error}</p> : null}
          </>
        ) : null}
      </DialogContent>
    </Dialog>
  );
}
