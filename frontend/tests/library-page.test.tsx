// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

import { LibraryPage } from '../src/features/agent/library-page';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function mount(fetchMock: typeof fetch) {
  vi.stubGlobal('fetch', fetchMock);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <LibraryPage act={vi.fn()} pending={false} />
    </QueryClientProvider>,
  );
}

it('shows an empty library after a successful empty response', async () => {
  mount(vi.fn().mockResolvedValue(Response.json({ documents: [] })));
  expect(await screen.findByText('还没有资料')).toBeTruthy();
  expect(screen.getByRole('button', { name: '导入资料' })).toBeTruthy();
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.queryByRole('button', { name: '重试' })).toBeNull();
  expect(screen.queryByLabelText('搜索资料')).toBeNull();
});

it('shows a service error without reporting an empty library or exposing Not Found', async () => {
  mount(
    vi.fn().mockResolvedValue(Response.json({ detail: 'Not Found' }, { status: 404 })),
  );
  expect(await screen.findByRole('alert')).toBeTruthy();
  expect(
    screen.getByText('暂时无法获取已上传的资料，请检查资料库后端服务。'),
  ).toBeTruthy();
  expect(screen.queryByText('还没有资料')).toBeNull();
  expect(screen.queryByText('Not Found')).toBeNull();
  expect(screen.queryByRole('button', { name: '重试' })).toBeNull();
});

it('imports multiple Markdown files and keeps going when one upload fails', async () => {
  const documents = [
    { id: 'a', filename: '简历.md', content: '# 简历' },
    { id: 'b', filename: '项目.MD', content: '# 项目' },
  ];
  const fetchMock = vi
    .fn<typeof fetch>()
    .mockResolvedValueOnce(Response.json({ documents: [] }))
    .mockResolvedValueOnce(Response.json(documents[0]))
    .mockResolvedValueOnce(Response.json({ error: '文件为空' }, { status: 400 }))
    .mockResolvedValueOnce(Response.json(documents[1]))
    .mockResolvedValueOnce(Response.json({ documents }));
  mount(fetchMock);
  await screen.findByText('还没有资料');

  const input = screen.getByLabelText<HTMLInputElement>('选择资料文件');
  expect(input.multiple).toBe(true);
  fireEvent.change(input, {
    target: {
      files: [
        new File(['# 简历'], '简历.md'),
        new File([''], '空.md'),
        new File(['PDF'], '简历.pdf'),
        new File(['# 项目'], '项目.MD'),
      ],
    },
  });

  expect(await screen.findByRole('heading', { name: '简历.md' })).toBeTruthy();
  expect(screen.getByRole('button', { name: '项目.MD' })).toBeTruthy();
  expect(
    fetchMock.mock.calls
      .filter(([, options]) => options?.method === 'POST')
      .map(([, options]) => {
        if (typeof options?.body !== 'string') throw new Error('Expected JSON upload');
        const body = JSON.parse(options.body) as { filename: string };
        return body.filename;
      }),
  ).toEqual(['简历.md', '空.md', '项目.MD']);
  expect(fetchMock).toHaveBeenCalledTimes(5);
});
