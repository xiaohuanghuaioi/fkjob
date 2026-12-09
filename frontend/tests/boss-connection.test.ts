// @vitest-environment happy-dom
import { createElement } from 'react';

import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

import type { BossConnection, Dashboard } from '../shared/types';
import { BossConnectionDialog } from '../src/features/plugins/boss-connection';

afterEach(cleanup);

function renderPaused(canRecheck: boolean) {
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false } },
  });
  client.setQueryData<BossConnection>(['boss-connection'], {
    status: 'access_paused',
    connected: false,
    ready: false,
    armed: false,
    transport: 'browser',
    canRecheck,
    message: '平台提示恢复时间：2026-11-19 14:40（北京时间）。请勿频繁刷新。',
  });
  client.setQueryData(['commands'], { commands: [] });
  const action = vi.fn().mockResolvedValue(undefined);
  render(
    createElement(
      QueryClientProvider,
      { client },
      createElement(BossConnectionDialog, {
        open: true,
        onOpenChange: vi.fn(),
        data: { bridge: { connected: false }, jobs: [] } as unknown as Dashboard,
        streamConnected: true,
        act: action,
        pending: false,
        onUse: vi.fn(),
      }),
    ),
  );
  return action;
}

it('keeps automatic access paused but lets a user report early recovery for one explicit check', () => {
  const action = renderPaused(false);
  expect(screen.getByText('BOSS 访问保护已暂停任务')).toBeTruthy();
  expect(screen.getByText(/2026-11-19 14:40/)).toBeTruthy();
  const button = screen.getByRole('button', { name: '账号已恢复，检测一次' });
  expect(button.hasAttribute('disabled')).toBe(false);
  expect(action).not.toHaveBeenCalled();
  fireEvent.click(button);
  expect(action).toHaveBeenCalledExactlyOnceWith('/connectors/boss/recheck', {
    userConfirmedRestored: true,
  });
});

it('requires an explicit recovery check after the displayed time', () => {
  const action = renderPaused(true);
  expect(action).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '手动检测是否恢复' }));
  expect(action).toHaveBeenCalledExactlyOnceWith('/connectors/boss/recheck');
});
