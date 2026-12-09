import type { QueryClient } from '@tanstack/react-query';

import type { Dashboard, Mode, Resume } from '@shared/types';

// Matches the supported versions in backend domain/resume_template.py.
export const usesBaseResume = (resume?: Resume) =>
  resume?.generation?.templateVersion === 1 ||
  resume?.generation?.templateVersion === 2;

export function cacheResumeResult(client: QueryClient, mode: Mode, resume: Resume) {
  const saved = { ...resume };
  delete saved.content;
  delete saved.html;
  client.setQueryData<Dashboard>(['dashboard', mode], previous => {
    if (
      !previous ||
      resume.mode !== mode ||
      !previous.jobs.some(job => job.id === resume.jobId)
    )
      return previous;
    return {
      ...previous,
      resumes: [saved, ...previous.resumes.filter(item => item.id !== saved.id)].sort(
        (a, b) => b.createdAt.localeCompare(a.createdAt),
      ),
    };
  });
}

export function resumeChanges(resume?: Resume): string {
  if (resume?.generation?.templateVersion === 2) return '根据资料库和岗位 JD 生成';
  if (!usesBaseResume(resume)) return '旧版简历，请在岗位中重新生成。';
  const selection = resume?.generation?.selection;
  if (!selection) return '正在按14号底稿选择项目，保留 Phoenix 和 PDF2App。';
  const projects = [
    selection.knowledge && '研发知识库',
    selection.port && '港口机械智能照明系统',
  ].filter(Boolean);
  return projects.length
    ? `基于14号底稿 · 补充${projects.join('、')} · Wiki 移至其他项目`
    : '基于14号底稿 · 沿用原稿项目和正文';
}
