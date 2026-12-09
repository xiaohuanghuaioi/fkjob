// @vitest-environment happy-dom
import { MemoryRouter } from 'react-router';

import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import type { Dashboard, Transcript } from '../shared/types';
import App from '../src/App';

const state = vi.hoisted(() => ({
  sendMessage: vi.fn().mockResolvedValue(null),
  conversations: new Map<string, Transcript>(),
}));
vi.mock('../src/features/agent/use-agent', () => ({
  useAgent: (_mode: string, id: string | null) => ({
    dashboard: {
      data: {
        bridge: { connected: true },
        jobs: [],
        resumes: [],
        tasks: [],
        conversations: [],
        settings: {},
        profile: { name: '', years: 0, facts: [] },
      } as unknown as Dashboard,
    },
    transcript: { data: id ? state.conversations.get(id) : undefined },
    sendMessage: state.sendMessage,
    act: vi.fn(),
    streamConnected: true,
    pending: false,
    setBossActionRequired: vi.fn(),
  }),
}));
vi.mock('../src/features/agent/sidebar', () => ({
  AgentSidebar: ({ onNew }: { onNew: () => void }) => (
    <button onClick={onNew}>测试新对话</button>
  ),
}));

beforeEach(() => {
  state.sendMessage.mockClear();
  state.conversations.clear();
  vi.stubGlobal(
    'fetch',
    vi
      .fn()
      .mockImplementation(
        () =>
          new Response(
            JSON.stringify({ connected: true, status: 'connected', commands: [] }),
          ),
      ),
  );
  vi.stubGlobal('matchMedia', () => ({
    matches: false,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function mount(url: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(['liepin-connection'], {
    status: 'connected',
    connected: true,
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[url]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function send(prompt: string) {
  fireEvent.change(screen.getByLabelText('求职需求'), { target: { value: prompt } });
  fireEvent.click(screen.getByRole('button', { name: '发送需求' }));
}

it.each([
  ['boss', '在猎聘找上海前端岗位'],
  ['liepin', '找50个前端和全栈岗位'],
])(
  'uses the %s plugin selection when sending natural language',
  (connector, prompt) => {
    mount('/?view=plugins&plugin=' + connector);
    fireEvent.click(screen.getByRole('button', { name: '在对话中使用' }));
    expect(screen.getByLabelText('当前搜索平台').textContent).toBe(
      connector === 'liepin' ? '猎聘' : 'BOSS 直聘',
    );
    expect(screen.getByRole('button', { name: '选择插件' }).textContent).toBe(
      connector === 'liepin' ? '猎聘' : 'BOSS 直聘',
    );
    send(prompt);
    expect(state.sendMessage).toHaveBeenCalledWith(
      expect.objectContaining({ connector, prompt }),
    );
    expect(screen.getByRole('button', { name: '选择插件' }).textContent).toBe(
      connector === 'liepin' ? '猎聘' : 'BOSS 直聘',
    );
  },
);

it('preserves a selected connector when the chat page is refreshed', () => {
  mount('/?connector=liepin');
  send('继续找工作');
  expect(state.sendMessage).toHaveBeenCalledWith(
    expect.objectContaining({ connector: 'liepin' }),
  );
});

it('restores the conversation connector and clears it when starting another conversation', () => {
  state.conversations.set('saved', {
    id: 'saved',
    mode: 'live',
    connector: 'liepin',
    createdAt: '2026-11-20',
    messages: [],
    tasks: [],
  });
  mount('/?chat=saved');
  expect(screen.getByLabelText('当前搜索平台').textContent).toBe('猎聘');
  expect(screen.getByRole('button', { name: '选择插件' }).textContent).toBe('猎聘');
  fireEvent.click(screen.getByRole('button', { name: '测试新对话' }));
  expect(screen.getByLabelText('当前搜索平台').textContent).toBe('BOSS 直聘');
  send('找上海的前端岗位');
  expect(state.sendMessage.mock.calls[0][0]).not.toHaveProperty('connector');
  expect(state.sendMessage.mock.calls[0][0]).not.toHaveProperty('conversationId');
});

it('keeps the chosen connector when visiting the plugin directory and returning', () => {
  mount('/?connector=liepin');
  fireEvent.click(screen.getByRole('button', { name: '选择插件' }));
  fireEvent.click(screen.getByRole('button', { name: '返回对话' }));
  expect(screen.getByRole('button', { name: '选择插件' }).textContent).toBe('猎聘');
  send('继续找上海的岗位');
  expect(state.sendMessage).toHaveBeenCalledWith(
    expect.objectContaining({ connector: 'liepin' }),
  );
});
