import { QueryClient } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';

import type { MessageInput, Transcript } from '../shared/types';
import { submitMessage, messageIds } from '../src/features/agent/message-submit';

const input: MessageInput = {
  requestId: 'request_fixture_001',
  prompt: '这个号投递多少？',
  mode: 'live',
};
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}
const transcript = (client: QueryClient, value = input) =>
  client.getQueryData<Transcript>([
    'conversation',
    messageIds(value).conversationId,
  ]) as Transcript;
afterEach(() => vi.unstubAllGlobals());

it('retains the selected plugin in optimistic conversation state and submission retries', async () => {
  const client = new QueryClient();
  const selected: MessageInput = { ...input, connector: 'liepin' };
  const request = vi.fn().mockRejectedValue(new Error('offline'));
  await submitMessage(client, selected, request);
  expect(request).toHaveBeenCalledWith('/messages', selected);
  expect(transcript(client).connector).toBe('liepin');
  expect(transcript(client).messages[1].retryInput?.connector).toBe('liepin');
});

it('renders user message immediately before HTTP acknowledgement and preserves the pending reply', async () => {
  const client = new QueryClient();
  const delayed = deferred<{ conversationId: string }>();
  const work = submitMessage(client, input, () => delayed.promise);
  const local = transcript(client);
  expect(local.messages.map(m => m.role)).toEqual(['user', 'assistant']);
  expect(local.messages[0].text).toBe(input.prompt);
  expect(local.messages[1].status).toBe('sending');
  const saved = {
    ...local,
    syncCursor: 5,
    messages: local.messages.map(m => ({
      ...m,
      status: m.role === 'user' ? 'sent' : 'in_progress',
      retryInput: undefined,
    })),
  };
  vi.stubGlobal(
    'fetch',
    vi.fn().mockResolvedValue(new Response(JSON.stringify(saved))),
  );
  delayed.resolve({ conversationId: local.id });
  await work;
  expect(transcript(client).messages[1].status).toBe('in_progress');
  expect(transcript(client).messages).toHaveLength(2);
});

it('retains failed submission and retries with the same id without duplicate bubbles', async () => {
  const client = new QueryClient();
  const fail = vi.fn().mockRejectedValue(new Error('offline'));
  await submitMessage(client, input, fail);
  expect(transcript(client).messages[1]).toMatchObject({
    status: 'failed',
    retryInput: input,
  });
  expect(transcript(client).messages[0].text).toBe(input.prompt);
  const retry = deferred<{ conversationId: string }>();
  const work = submitMessage(client, input, () => retry.promise);
  expect(transcript(client).messages).toHaveLength(2);
  retry.reject(new Error('offline'));
  await work;
  expect(transcript(client).messages).toHaveLength(2);
  expect(fail.mock.calls[0][1]).toEqual(input);
});

it('preserves a server receipt when the HTTP response is lost', async () => {
  const client = new QueryClient();
  const delayed = deferred<{ conversationId: string }>();
  const work = submitMessage(client, input, () => delayed.promise);
  client.setQueryData<Transcript>(
    ['conversation', transcript(client).id],
    previous => ({
      ...(previous as Transcript),
      messages: (previous as Transcript).messages.map(m => ({
        ...m,
        status: m.role === 'user' ? 'sent' : 'completed',
        text: m.role === 'assistant' ? '已回复' : m.text,
        retryInput: undefined,
      })),
    }),
  );
  delayed.reject(new Error('response lost'));
  await work;
  expect(transcript(client).messages[1]).toMatchObject({
    text: '已回复',
    status: 'completed',
  });
});

it('keeps a second optimistic turn when an earlier request snapshot arrives late', async () => {
  const client = new QueryClient();
  const first = deferred<{ conversationId: string }>();
  const work = submitMessage(client, input, () => first.promise);
  const earlier = { ...transcript(client), syncCursor: 2 };
  const second = {
    ...input,
    requestId: 'request_fixture_002',
    conversationId: earlier.id,
    prompt: '下一条消息',
  };
  const next = deferred<{ conversationId: string }>();
  const secondWork = submitMessage(client, second, () => next.promise);
  vi.stubGlobal(
    'fetch',
    vi.fn().mockResolvedValue(new Response(JSON.stringify(earlier))),
  );
  first.resolve({ conversationId: earlier.id });
  await work;
  expect(
    transcript(client)
      .messages.filter(m => m.role === 'user')
      .map(m => m.text),
  ).toEqual([input.prompt, second.prompt]);
  next.reject(new Error('offline'));
  await secondWork;
  expect(transcript(client).messages).toHaveLength(4);
});
