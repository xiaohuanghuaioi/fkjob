import type { QueryClient } from '@tanstack/react-query';

import type {
  AgentMessage,
  Command,
  ContactLimit,
  Conversation,
  Dashboard,
  Mode,
  ReplyMonitor,
  StatePatch,
  StateUpdate,
  Task,
  Transcript,
} from '@shared/types';

import { reconcileQuota } from './quota';

function merge<T extends { id: string }>(rows: T[], patch: StatePatch): T[] {
  const at = rows.findIndex(row => row.id === patch.id);
  // A partial update cannot resurrect a record removed by another operation.
  if (at < 0 && !patch.replace) return rows;
  const next = {
    ...(patch.replace ? {} : rows[at]),
    ...patch.data,
    id: patch.id,
  } as T;
  for (const field of patch.unset) delete (next as Record<string, unknown>)[field];
  return at < 0 ? [...rows, next] : rows.map((row, i) => (i === at ? next : row));
}

function mergeMany<T extends { id: string }>(rows: T[], patches: StatePatch[]): T[] {
  const changes = new Map(patches.map(patch => [patch.id, patch]));
  const next = rows.map(row => {
    const patch = changes.get(row.id);
    if (!patch) return row;
    changes.delete(row.id);
    return merge([row], patch)[0];
  });
  for (const patch of changes.values())
    if (patch.replace) next.push(merge<T>([], patch)[0]);
  return next;
}
const recent = (a: Conversation, b: Conversation) =>
  (b.updatedAt || b.createdAt).localeCompare(a.updatedAt || a.createdAt);

export function patchTranscript(
  previous: Transcript,
  update: StateUpdate,
): Transcript | null {
  if (update.cursor <= (previous.syncCursor ?? 0)) return previous;
  let next = previous;
  for (const patch of update.changes ?? []) {
    if (patch.scope.mode && patch.scope.mode !== previous.mode) continue;
    if (patch.kind === 'conversation' && patch.id === previous.id) {
      if (patch.data.deletedAt) return null;
      next = { ...next, ...patch.data };
    }
    if (
      patch.kind === 'task' &&
      (patch.scope.conversationId === previous.id ||
        next.tasks.some(task => task.id === patch.id))
    )
      next = {
        ...next,
        tasks: merge(next.tasks, patch).sort((a, b) =>
          a.createdAt.localeCompare(b.createdAt),
        ),
      };
    if (patch.kind === 'message' && patch.scope.conversationId === previous.id)
      next = {
        ...next,
        messages: merge<AgentMessage>(next.messages, patch).sort((a, b) =>
          a.at.localeCompare(b.at),
        ),
      };
  }
  return { ...next, syncCursor: update.cursor };
}

export function applyState(
  client: QueryClient,
  mode: Mode,
  update: StateUpdate,
): boolean {
  const key = ['dashboard', mode];
  const current = client.getQueryData<Dashboard>(key);
  if (!current || update.reset || update.from > current.syncCursor) return false;
  if (update.cursor <= current.syncCursor) return true;
  const patches = update.changes ?? [];
  const applicable = patches.filter(
    patch => !patch.scope.mode || patch.scope.mode === mode,
  );
  const jobsChanged = applicable.some(patch => patch.kind === 'job');
  client.setQueryData<Dashboard>(key, previous => {
    if (!previous) return previous;
    let next = { ...previous, syncCursor: update.cursor };
    const grouped = new Map<StatePatch['kind'], StatePatch[]>();
    for (const patch of applicable) {
      const group = grouped.get(patch.kind) ?? [];
      group.push(patch);
      grouped.set(patch.kind, group);
    }
    for (const [kind, group] of grouped) {
      switch (kind) {
        case 'conversation':
          next.conversations = mergeMany(next.conversations, group)
            .filter(row => !(row as Conversation & { deletedAt?: string }).deletedAt)
            .sort(recent);
          break;
        case 'task':
          next.tasks = mergeMany(next.tasks, group)
            .filter(
              row =>
                !(row as Task & { conversationDeletedAt?: string })
                  .conversationDeletedAt,
            )
            .sort((a, b) => b.createdAt.localeCompare(a.createdAt));
          break;
        case 'job':
          next.jobs = mergeMany(next.jobs, group)
            .filter(row => !(row as typeof row & { archived?: boolean }).archived)
            .sort((a, b) => b.match.score - a.match.score);
          break;
        case 'greeting_batch':
          next.greetingBatches = mergeMany(next.greetingBatches ?? [], group).sort(
            (a, b) => b.createdAt.localeCompare(a.createdAt),
          );
          break;
        case 'contact_batch':
          next.contactBatches = mergeMany(next.contactBatches ?? [], group).sort(
            (a, b) => b.createdAt.localeCompare(a.createdAt),
          );
          break;
        case 'thread':
          next.threads = mergeMany(next.threads, group);
          break;
        case 'resume':
          next.resumes = mergeMany(next.resumes, group).sort((a, b) =>
            b.createdAt.localeCompare(a.createdAt),
          );
          break;
        case 'meta':
          for (const patch of group) {
            if (patch.id === 'reply_monitor')
              next.replyMonitor = {
                ...next.replyMonitor,
                ...patch.data,
              } as ReplyMonitor;
            if (patch.id === 'profile')
              next = { ...next, profile: { ...next.profile, ...patch.data } };
            if (patch.id === 'settings')
              next = { ...next, settings: { ...next.settings, ...patch.data } };
            if (patch.id === 'boss_contact_limit')
              next.contactLimit =
                patch.data.active === false
                  ? null
                  : ({ ...next.contactLimit, ...patch.data } as ContactLimit);
          }
          break;
        case 'command':
        case 'message':
          // These patch kinds update the command/message caches below.
          break;
      }
    }
    const taskIds = new Set(next.tasks.map(task => task.id));
    if (next.greetingBatches)
      next.greetingBatches = next.greetingBatches.filter(batch =>
        taskIds.has(batch.taskId),
      );
    if (next.contactBatches)
      next.contactBatches = next.contactBatches.filter(batch =>
        taskIds.has(batch.taskId),
      );
    const jobIds = new Set(next.jobs.map(job => job.id));
    next.threads = next.threads.filter(thread => jobIds.has(thread.jobId));
    next.resumes = next.resumes.filter(resume => jobIds.has(resume.jobId));
    if (update.events?.length)
      next.events = [
        ...new Map(
          [...next.events, ...update.events].map(event => [event.seq, event]),
        ).values(),
      ]
        .sort((a, b) => a.seq - b.seq)
        .slice(-80);
    if (update.quota) next.quota = update.quota;
    if (next.quota)
      next.quota = reconcileQuota(next.quota, next.bridge, !!next.contactLimit);
    if (jobsChanged)
      next.stats = {
        jobs: next.jobs.length,
        matched: next.jobs.filter(job => job.match.eligible).length,
        contacted: next.jobs.filter(job =>
          ['contacted', 'replied', 'resume_ready', 'submitted'].includes(job.status),
        ).length,
        replies: next.jobs.filter(job =>
          ['replied', 'resume_ready', 'submitted'].includes(job.status),
        ).length,
      };
    return next;
  });
  for (const query of client.getQueryCache().findAll({ queryKey: ['conversation'] })) {
    client.setQueryData<Transcript | null>(query.queryKey, previous => {
      if (!previous || previous.mode !== mode) return previous;
      return patchTranscript(previous, update);
    });
  }
  const commands = patches.filter(
    patch =>
      patch.kind === 'command' &&
      (!patch.replace || patch.data.type === 'greet' || patch.data.type === 'resume'),
  );
  if (commands.length)
    client.setQueryData<{ commands: Command[] }>(['commands'], previous =>
      previous
        ? {
            commands: commands.reduce(
              (rows, patch) => merge(rows, patch),
              previous.commands,
            ),
          }
        : previous,
    );
  if (patches.some(patch => ['conversation', 'message'].includes(patch.kind)))
    void client.invalidateQueries({ queryKey: ['conversation-search'] });
  return true;
}
