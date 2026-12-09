import { z } from 'zod';

export const criteriaSchema = z.object({
  city: z.string().default('上海'),
  roles: z.array(z.string()).min(1).default(['前端工程师']),
  salaryMin: z.number().min(0).max(300).default(22),
  salaryMax: z.number().min(0).max(300).default(30),
  salaryPolicy: z.enum(['overlap', 'minimum']).default('overlap'),
  companySizeMin: z.number().int().min(1).max(1_000_000).nullable().default(null),
  budget: z.number().int().min(1).max(150).default(150),
  excludes: z.array(z.string()).default([]),
  keywords: z.array(z.string()).default([]),
});
export type Criteria = z.infer<typeof criteriaSchema>;
export type Mode = 'live' | 'demo';
export type RunStatus =
  'queued' | 'in_progress' | 'required_action' | 'completed' | 'failed' | 'canceled';
export interface Fact {
  id: string;
  project: string;
  text: string;
  tags: string[];
  status: 'confirmed' | 'review' | 'excluded';
  source: string;
  section: string;
  excerpt: string;
  hash: string;
}
export interface Profile {
  name: string;
  city: string;
  headline: string;
  years: number;
  phone: string;
  email: string;
  education: string;
  employment: { company: string; role: string; period: string }[];
  facts: Fact[];
}
export interface Match {
  score: number;
  eligible: boolean;
  reasons: string[];
  gaps: string[];
  factIds: string[];
  method: 'rules' | 'model';
}
export interface Job {
  id: string;
  externalId: string;
  platform: 'boss' | 'liepin' | '51job' | 'manual';
  mode: Mode;
  title: string;
  company: string;
  city: string;
  salaryText: string;
  description: string;
  detailStatus?: 'unavailable';
  detailMessage?: string;
  url: string;
  recruiter: string;
  recruiterId: string;
  activeText: string;
  experience: string;
  education: string;
  fetchedAt: string;
  taskIds: string[];
  match: Match;
  greeting: string;
  greetingMeta?: {
    method: 'rules' | 'model' | 'manual';
    promptVersion?: number;
    model?: string;
    generatedAt?: string;
    factIds?: string[];
    sources?: {
      id: string;
      source: string;
      section: string;
      excerpt: string;
    }[];
  };
  status:
    | 'new'
    | 'shortlisted'
    | 'queued'
    | 'contacted'
    | 'replied'
    | 'resume_ready'
    | 'submitted'
    | 'skipped'
    | 'uncertain';
}
export interface Task {
  id: string;
  conversationId?: string;
  source?: 'liepin';
  prompt: string;
  turnId?: string;
  mode: Mode;
  criteria: Criteria;
  searchPlan?: {
    city: string;
    companySizeMin?: number | null;
    total: number;
    strategy: 'round_robin' | 'sequential';
    rotationRequested?: boolean;
    listOnly?: boolean;
    batchSize: number;
    excludeSeen: boolean;
    excludes: string[];
    keywords: string[];
    groups: {
      id: string;
      name: string;
      roles: string[];
      queries: string[];
      count: number;
      salaryMin: number;
      salaryMax: number;
      salaryPolicy: 'overlap' | 'minimum';
      companySizeMin?: number | null;
    }[];
  };
  searchProgress?: {
    target: number;
    found: number;
    groups: {
      id: string;
      name: string;
      target: number;
      found: number;
      pending: number;
      scanned: number;
      exhausted: boolean;
      latestBatch?: SearchBatchTelemetry | null;
    }[];
  };
  status: RunStatus;
  canContinueSearch?: boolean;
  searchSummary?: {
    target: number;
    found: number;
    remaining: number;
    pendingDetails: number;
    listOnly: boolean;
    targetReached: boolean;
    exhausted: boolean;
  };
  stage: string;
  scheduledAt?: string;
  scheduleTriggeredAt?: string;
  message: string;
  createdAt: string;
  updatedAt: string;
  counts: {
    collected: number;
    detailed: number;
    matched: number;
    unavailable?: number;
  };
  parser: 'rules' | 'model';
  searchReview?: SearchReview;
  error?: string;
}

export interface SearchReview {
  id: string;
  taskId: string;
  kind?: 'list_batch' | 'candidate_batch';
  status: 'pending' | 'answered';
  query: string;
  groupId?: string;
  observedCount?: number;
  recognizedCount?: number;
  unreadableCount?: number;
  duplicateCount?: number;
  repeatedScanCount?: number;
  loadActions?: number;
  failedLoads?: number;
  scrollTopBefore?: number | null;
  scrollTopAfter?: number | null;
  scannedCount?: number;
  candidates: (Pick<
    Job,
    'id' | 'externalId' | 'title' | 'company' | 'salaryText' | 'url'
  > & { city?: string; recommended?: boolean; recommendationReason?: string })[];
  choice?: 'keep' | 'skip' | 'pause';
  selectedIds?: string[];
  autoAcceptFuture?: boolean;
  createdAt: string;
  answeredAt?: string;
}

export interface SearchBatchTelemetry {
  commandId?: string;
  at?: string;
  query?: string;
  verified?: number;
  candidates?: number;
  newCards?: number;
  loadActions?: number;
  successfulLoads?: number;
  observed?: number;
  uniqueObserved?: number;
  duplicates?: number;
  repeatedScans?: number;
  failedLoads?: number;
  scrollTopBefore?: number | null;
  scrollTopAfter?: number | null;
  bottomRetry?: {
    attempted?: boolean;
    from?: number;
    to?: number;
    loadedNew?: boolean;
  } | null;
  endEvidence?: 'bottom_retry_no_new' | 'page_marker_or_empty' | null;
  advanced?: boolean;
  stopReason?: string;
}
export interface Conversation {
  id: string;
  connector?: 'boss' | 'liepin';
  title?: string;
  mode: Mode;
  createdAt: string;
  updatedAt?: string;
}
export interface AgentMessage {
  id: string;
  conversationId: string;
  runId?: string;
  taskId?: string;
  toolResults?: { tool?: string; taskId?: string; task?: { id: string } }[];
  turnId?: string;
  role: 'user' | 'assistant';
  text: string;
  at: string;
  status?: 'sending' | 'sent' | 'queued' | 'in_progress' | 'completed' | 'failed';
  error?: boolean;
  retryInput?: MessageInput;
}
export interface Transcript extends Conversation {
  syncCursor?: number;
  tasks: Task[];
  messages: AgentMessage[];
}
export interface RunEvent {
  seq: number;
  runId: string;
  type: string;
  message: string;
  at: string;
}
export interface ThreadMessage {
  id: string;
  role: 'recruiter' | 'candidate';
  text: string;
  at: string;
}
export interface ReplyMonitor {
  id: 'reply_monitor';
  commandId: string;
  status: Command['status'];
  createdAt: string;
  updatedAt: string;
  message: string;
  total: number;
  checked: number;
  skipped: { jobId: string; reason: string }[];
  lastCompletedAt?: string | null;
}
export interface Thread {
  id: string;
  jobId: string;
  mode: Mode;
  recruiter: string;
  company: string;
  title: string;
  messages: ThreadMessage[];
  intent:
    'resume_request' | 'question' | 'interview' | 'rejection' | 'welcome' | 'unknown';
  suggestedReply: string;
  updatedAt: string;
  unread: boolean;
  checkedAt?: string;
}
export interface Resume {
  id: string;
  jobId: string;
  mode: Mode;
  title: string;
  createdAt: string;
  factIds: string[];
  content?: string;
  html?: string;
  pdfPath: string | null;
  hash: string;
  state: 'ready' | 'rendering' | 'failed';
  error?: string;
  pageCount?: number;
  generation?: {
    templateVersion?: number;
    templateName?: string;
    selection?: { port: boolean; knowledge: boolean; reason: string };
  };
}
export interface Command {
  id: string;
  taskId: string;
  jobId?: string;
  type: 'search' | 'detail' | 'greet' | 'messages' | 'resume';
  args: Record<string, unknown>;
  status: 'queued' | 'leased' | 'completed' | 'failed' | 'uncertain' | 'canceled';
  createdAt: string;
  leasedAt?: string;
  result?: {
    ok?: boolean;
    uncertain?: boolean;
    code?: string;
    message?: string;
  };
}
export interface Settings {
  dailyBudget: number;
  monitorReplies: boolean;
  autoPrepareResume: boolean;
  searchBatchReview?: boolean;
  baseUrl: string;
  model: string;
  hasApiKey: boolean;
}
export interface Bridge {
  lastSeen: string | null;
  connected: boolean;
  ready?: boolean;
  message?: string;
  tabUrl: string;
  version: string;
  availableQuota: number | null;
  armed: boolean;
  accessGuard?: BossAccessGuard | null;
}
export interface Dashboard {
  syncCursor: number;
  eventCursor: number;
  conversations: Conversation[];
  profile: Profile;
  settings: Settings;
  bridge: Bridge;
  contactLimit?: ContactLimit | null;
  tasks: Task[];
  jobs: Job[];
  greetingBatches?: GreetingBatch[];
  contactBatches?: ContactBatch[];
  threads: Thread[];
  replyMonitor?: ReplyMonitor | null;
  resumes: Resume[];
  events: RunEvent[];
  quota: {
    used: number;
    confirmed?: number;
    uncertain?: number;
    reserved: number;
    limit: number;
    localRemaining?: number;
    remaining: number;
    platform?: {
      used: number | null;
      remaining: number | null;
      localUsedSinceObservation: number;
      observedAt: string;
      day: string;
      message: string;
    } | null;
  };
  stats: { jobs: number; matched: number; contacted: number; replies: number };
}

export interface ContactLimit {
  id: 'boss_contact_limit';
  active: boolean;
  day: string;
  code: 'BOSS_CONTACT_LIMIT';
  message: string;
  detectedAt: string;
  resetAt: string;
}

export interface StatePatch {
  kind:
    | 'conversation'
    | 'task'
    | 'message'
    | 'job'
    | 'greeting_batch'
    | 'contact_batch'
    | 'thread'
    | 'resume'
    | 'command'
    | 'meta';
  id: string;
  replace: boolean;
  data: Record<string, unknown>;
  unset: string[];
  scope: {
    mode?: Mode;
    conversationId?: string;
    jobId?: string;
    taskId?: string;
  };
}
export interface StateUpdate {
  from: number;
  cursor: number;
  more?: boolean;
  reset?: boolean;
  changes?: StatePatch[];
  events?: RunEvent[];
  quota?: Dashboard['quota'];
}

export interface GreetingBatch {
  id: string;
  taskId: string;
  mode: Mode;
  status: 'queued' | 'in_progress' | 'completed' | 'canceled';
  createdAt: string;
  updatedAt: string;
  counts: {
    total: number;
    completed: number;
    failed: number;
    skipped: number;
    pending: number;
    active: number;
  };
  items: {
    jobId: string;
    title: string;
    company: string;
    status: string;
    message: string;
    attempts: number;
  }[];
}

export interface BossConnection {
  status:
    | 'disconnected'
    | 'opening'
    | 'checking'
    | 'page_unavailable'
    | 'waiting_login'
    | 'verification_required'
    | 'access_paused'
    | 'connected'
    | 'closed'
    | 'error';
  message: string;
  connected: boolean;
  armed: boolean;
  transport: 'browser' | 'extension';
  ready?: boolean;
  pageProblem?: { code: string; message: string } | null;
  accessGuard?: BossAccessGuard | null;
  canRecheck?: boolean;
}

export interface BossAccessGuard {
  code: 'BOSS_ACCESS_RESTRICTED' | 'VERIFICATION_REQUIRED' | 'SECURITY_CHECK_LOOP';
  message: string;
  resumeAfter?: string | null;
  detectedAt: string;
  active: boolean;
}

export interface ContactBatch {
  id: string;
  taskId: string;
  mode: Mode;
  platform?: 'boss' | 'liepin';
  source: 'request' | 'history';
  status: 'in_progress' | 'required_action' | 'completed';
  createdAt: string;
  updatedAt: string;
  finishedAt?: string;
  counts: {
    total: number;
    pending: number;
    active: number;
    completed: number;
    failed: number;
    uncertain: number;
    canceled: number;
    skipped: number;
  };
  items: {
    jobId: string;
    commandId: string | null;
    title: string;
    company: string;
    status: Command['status'] | 'skipped';
    message: string;
  }[];
}

export interface MessageInput {
  requestId: string;
  prompt: string;
  mode: Mode;
  connector?: 'boss' | 'liepin';
  conversationId?: string;
}
