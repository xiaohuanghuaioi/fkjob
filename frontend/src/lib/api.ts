export class ApiError extends Error {
  readonly code?: string;

  constructor(message: string, code?: string) {
    super(message);
    this.name = 'ApiError';
    this.code = code;
  }
}

export async function api<T>(
  path: string,
  body?: unknown,
  method = 'POST',
  signal?: AbortSignal,
): Promise<T> {
  const response = await fetch(
    '/api' + path,
    body === undefined
      ? { signal }
      : {
          signal,
          method,
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        },
  );
  const data: unknown = await response.json();
  if (!response.ok) {
    const problem = data as { error?: string; detail?: unknown; code?: string };
    throw new ApiError(
      problem.error ||
        (typeof problem.detail === 'string'
          ? problem.detail
          : '请求失败，请检查输入或服务状态'),
      problem.code,
    );
  }
  return data as T;
}
export const labels: Record<string, string> = {
  new: '待筛选',
  shortlisted: '已入选',
  queued: '排队中',
  contacted: '已沟通',
  replied: '有回复',
  resume_ready: '简历已备好',
  submitted: '已投递',
  skipped: '已忽略',
  uncertain: '待核实',
  in_progress: '进行中',
  required_action: '等待处理',
  completed: '已完成',
  failed: '失败',
  canceled: '已取消',
  resume_request: '索要简历',
  question: '岗位问询',
  interview: '面试邀约',
  rejection: '暂不匹配',
  welcome: '欢迎消息',
  unknown: '待判断',
};
export function time(value: string) {
  return new Intl.DateTimeFormat('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  }).format(new Date(value));
}
export function contactable(job: { status: string; match: { eligible: boolean } }) {
  return job.match.eligible && ['new', 'shortlisted'].includes(job.status);
}

export function greetingReady(job: {
  greeting?: string;
  greetingMeta?: { method: string; promptVersion?: number };
}) {
  return (
    !!job.greeting?.trim() &&
    (job.greetingMeta?.method === 'manual' || job.greetingMeta?.method === 'model')
  );
}
