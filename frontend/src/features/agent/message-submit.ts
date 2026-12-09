import type { QueryClient } from '@tanstack/react-query';

import { api } from '@/lib/api';

import type { AgentMessage, Dashboard, MessageInput, Transcript } from '@shared/types';

export function messageIds(input: MessageInput) {
  return {
    conversationId: input.conversationId || 'chat_' + input.requestId,
    turnId: 'turn_' + input.requestId,
  };
}

/** Render before waiting for HTTP; reuse the request id for uncertain retries. */
export async function submitMessage(
  client: QueryClient,
  input: MessageInput,
  request = (path: string, body: MessageInput) =>
    api<{ conversationId: string }>(path, body, 'POST', AbortSignal.timeout(15000)),
) {
  const { conversationId, turnId } = messageIds(input);
  const key = ['conversation', conversationId];
  void client.cancelQueries({ queryKey: key });
  const at = new Date(Date.now() + 8 * 60 * 60 * 1000)
    .toISOString()
    .replace('Z', '+08:00');
  const messages: AgentMessage[] = [
    {
      id: 'user_' + turnId,
      conversationId,
      turnId,
      role: 'user',
      text: input.prompt,
      at,
      status: 'sending',
    },
    {
      id: 'assistant_' + turnId,
      conversationId,
      turnId,
      role: 'assistant',
      text: '',
      at,
      status: 'sending',
      retryInput: input,
    },
  ];
  client.setQueryData<Transcript>(key, previous => ({
    ...(previous || {
      id: conversationId,
      mode: input.mode,
      title: input.prompt.slice(0, 60),
      createdAt: at,
      tasks: [],
      messages: [],
    }),
    ...(input.connector ? { connector: input.connector } : {}),
    messages: [
      ...(previous?.messages.filter(m => m.turnId !== turnId) || []),
      ...messages,
    ],
  }));
  let ack: { conversationId: string };
  try {
    ack = await request('/messages', input);
  } catch (error) {
    // An SSE receipt is stronger evidence than a lost HTTP response.
    client.setQueryData<Transcript>(key, previous =>
      previous
        ? {
            ...previous,
            messages: previous.messages.map(m =>
              m.turnId === turnId && m.status === 'sending'
                ? {
                    ...m,
                    status: 'failed',
                    error: true,
                    text:
                      m.role === 'user'
                        ? m.text
                        : '消息提交未确认，请检查本地服务后重试。' +
                          (error instanceof Error ? error.message : ''),
                    ...(m.role === 'assistant' ? { retryInput: input } : {}),
                  }
                : m,
            ),
          }
        : previous,
    );
    return null;
  }
  client.setQueryData<Transcript>(key, previous =>
    previous
      ? {
          ...previous,
          messages: previous.messages.map(m => {
            if (m.turnId !== turnId || m.status !== 'sending') return m;
            const next = {
              ...m,
              status: m.role === 'user' ? ('sent' as const) : ('queued' as const),
            };
            delete next.retryInput;
            return next;
          }),
        }
      : previous,
  );
  // The ACK succeeded; a failed snapshot read must never mark submission failed.
  try {
    const saved = await api<Transcript>(
      '/conversations/' + ack.conversationId,
      undefined,
      'GET',
      AbortSignal.timeout(10000),
    );
    client.setQueryData<Transcript | null>(key, previous => {
      if (previous === null) return null; // Deleted while the request was in flight.
      if (!previous) return saved;
      if ((previous.syncCursor ?? 0) > (saved.syncCursor ?? 0)) return previous;
      const ids = new Set(saved.messages.map(m => m.id));
      return {
        ...saved,
        messages: [...saved.messages, ...previous.messages.filter(m => !ids.has(m.id))],
      };
    });
    client.setQueryData<Dashboard>(['dashboard', input.mode], previous =>
      previous && !previous.conversations.some(c => c.id === saved.id)
        ? {
            ...previous,
            conversations: [
              {
                id: saved.id,
                title: saved.title,
                mode: saved.mode,
                createdAt: saved.createdAt,
                updatedAt: saved.updatedAt,
              },
              ...previous.conversations,
            ],
          }
        : previous,
    );
  } catch {
    /* SSE replay or the active-message fallback will reconcile later. */
  }
  return ack;
}
