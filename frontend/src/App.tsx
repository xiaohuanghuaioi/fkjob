import { useEffect, useRef, useState } from 'react';
import { useSearchParams } from 'react-router';

import { PanelLeft, Search, SquarePen, CircleAlert, ArrowLeft } from 'lucide-react';

import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { Sheet, SheetContent, SheetHeader, SheetTitle } from '@/components/ui/sheet';
import { Skeleton } from '@/components/ui/skeleton';
import { Toaster } from '@/components/ui/toast';
import { AgentComposer } from '@/features/agent/composer';
import { ContactLimitAlert } from '@/features/agent/contact-limit-alert';
import { ConversationSearch } from '@/features/agent/conversation-search';
import { DeleteConversationDialog } from '@/features/agent/delete-conversation';
import { JobDetail, ResumePreview } from '@/features/agent/job-detail';
import { LibraryPage } from '@/features/agent/library-page';
import { RenameConversationDialog } from '@/features/agent/rename-conversation';
import { SettingsDialog } from '@/features/agent/settings';
import { AgentSidebar } from '@/features/agent/sidebar';
import { AgentTranscript } from '@/features/agent/transcript';
import { useAgent } from '@/features/agent/use-agent';
import { BossConnectionDialog } from '@/features/plugins/boss-connection';
import { PluginsPage } from '@/features/plugins/plugins-page';
import { applyTheme, readThemeMode, THEME_STORAGE_KEY } from '@/lib/theme';
import type { ThemeMode } from '@/lib/theme';

import type { Conversation, MessageInput, Mode } from '@shared/types';

export default function App() {
  const [params, setParams] = useSearchParams();
  const mode: Mode = 'live';
  const selected = params.get('chat');
  const libraryActive = ['library', 'replies'].includes(params.get('view') || '');
  const pluginsActive = params.get('view') === 'plugins';
  const pluginId = params.get('plugin');
  const [collapsed, setCollapsed] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const [searchOpen, setSearchOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [detailId, setDetailId] = useState<string | null>(null);
  const [resumeId, setResumeId] = useState<string | null>(null);
  const [theme, setTheme] = useState<ThemeMode>(readThemeMode);
  const [prompt, setPrompt] = useState('');
  const submitting = useRef(false);
  const [deleting, setDeleting] = useState<Conversation | null>(null);
  const [renaming, setRenaming] = useState<Conversation | null>(null);
  const {
    dashboard,
    transcript,
    act,
    sendMessage,
    deleteConversation,
    streamConnected,
    pending,
    bossActionRequired,
    setBossActionRequired,
  } = useAgent(mode, selected);
  const { data } = dashboard;
  const current = transcript.data?.mode === mode ? transcript.data : undefined;
  const latest = current?.tasks.at(-1);
  const pendingSearchReview = current?.tasks
    .slice()
    .reverse()
    .find(
      task => task.status !== 'canceled' && task.searchReview?.status === 'pending',
    )?.searchReview;
  const selectedConnector = params.get('connector');
  const connector =
    selectedConnector === 'boss' || selectedConnector === 'liepin'
      ? selectedConnector
      : current?.connector || (latest ? latest.source || 'boss' : undefined);
  useEffect(() => {
    if (selected && transcript.data === null) setParams({});
  }, [selected, transcript.data, setParams]);
  useEffect(() => {
    if (!params.has('mode')) return;
    const next = new URLSearchParams(params);
    next.delete('mode');
    setParams(next, { replace: true });
  }, [params, setParams]);
  useEffect(() => {
    applyTheme(theme);
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      // The current choice still applies when browser storage is unavailable.
    }
    if (theme !== 'system') return;
    const media = window.matchMedia('(prefers-color-scheme: dark)');
    const update = () => applyTheme('system');
    media.addEventListener('change', update);
    return () => media.removeEventListener('change', update);
  }, [theme]);
  const openPlugins = (plugin?: string) => {
    setParams(previous => {
      const next = new URLSearchParams(previous);
      next.set('view', 'plugins');
      if (plugin) {
        next.set('plugin', plugin);
        if (plugin === 'boss' || plugin === 'liepin') next.set('connector', plugin);
      } else {
        next.delete('plugin');
      }
      return next;
    });
    setMobileOpen(false);
  };
  const returnToChat = () => {
    setParams(previous => {
      const next = new URLSearchParams(previous);
      next.delete('view');
      next.delete('plugin');
      if (pluginId === 'boss' || pluginId === 'liepin') next.set('connector', pluginId);
      return next;
    });
    window.setTimeout(() => document.getElementById('agent-prompt')?.focus(), 0);
  };
  const usePlugin = (example: string | undefined, connectorId: 'boss' | 'liepin') => {
    if (example) setPrompt(example);
    setParams(previous => {
      const next = new URLSearchParams(previous);
      next.delete('view');
      next.delete('plugin');
      next.set('connector', connectorId);
      return next;
    });
    window.setTimeout(() => document.getElementById('agent-prompt')?.focus(), 0);
  };
  const setConversation = (id: string | null) => {
    setParams(id ? { chat: id } : {});
    setPrompt('');
    setMobileOpen(false);
    setDetailId(null);
    setResumeId(null);
  };
  useEffect(() => {
    const keydown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setMobileOpen(false);
        setSearchOpen(true);
      }
    };
    window.addEventListener('keydown', keydown);
    return () => window.removeEventListener('keydown', keydown);
  }, []);
  const send = async () => {
    if (submitting.current || pending || prompt.trim().length < 2) return;
    submitting.current = true;
    const input: MessageInput = {
      requestId: crypto.randomUUID(),
      prompt: prompt.trim(),
      mode,
      ...(connector ? { connector } : {}),
      ...(selected ? { conversationId: selected } : {}),
    };
    const result = sendMessage(input);
    setParams({
      chat: selected || 'chat_' + input.requestId,
      ...(connector ? { connector } : {}),
    });
    setPrompt('');
    setMobileOpen(false);
    requestAnimationFrame(() => document.getElementById('agent-prompt')?.focus());
    queueMicrotask(() => {
      submitting.current = false;
    });
    await result;
  };
  const sidebarProps = {
    data,
    selected: pluginsActive || libraryActive ? null : selected,
    libraryActive,
    onLibrary: () => {
      setParams(previous => {
        const next = new URLSearchParams(previous);
        next.set('view', 'library');
        next.delete('plugin');
        return next;
      });
      setMobileOpen(false);
    },
    pluginsActive,
    onPlugins: () => openPlugins(),
    onSelect: (id: string) => setConversation(id),
    onNew: () => setConversation(null),
    onSearch: () => {
      setMobileOpen(false);
      setSearchOpen(true);
    },
    pending,
    onDelete: (conversation: Conversation) => {
      setDeleting(conversation);
      setMobileOpen(false);
    },
    onRename: (conversation: Conversation) => {
      setRenaming(conversation);
      setMobileOpen(false);
    },
    onSettings: () => {
      setSettingsOpen(true);
      setMobileOpen(false);
    },
    onProfile: () => {
      setParams(previous => {
        const next = new URLSearchParams(previous);
        next.set('view', 'library');
        next.delete('plugin');
        return next;
      });
      setMobileOpen(false);
    },
    onClose: () => {
      setCollapsed(true);
      setMobileOpen(false);
    },
  };
  const composer = (
    <AgentComposer
      compact={!selected}
      prompt={prompt}
      setPrompt={setPrompt}
      onSend={() => void send()}
      onSettings={() => setSettingsOpen(true)}
      onPlugins={() => openPlugins()}
      onStop={() => {
        if (latest) void act('/tasks/' + latest.id + '/pause', {}, '任务已暂停');
      }}
      pending={pending || !data || (!!selected && !current)}
      mode={mode}
      task={latest}
      hasKey={data?.settings.hasApiKey}
      model={data?.settings.model}
      bossConnected={data?.bridge.connected}
      connector={connector}
      searchReview={pendingSearchReview}
      act={act}
    />
  );
  return (
    <Toaster>
      <div className="agent-shell" data-sidebar-collapsed={collapsed || undefined}>
        <aside className="agent-sidebar" inert={collapsed || undefined}>
          <AgentSidebar {...sidebarProps} />
        </aside>
        <Sheet open={mobileOpen} onOpenChange={setMobileOpen}>
          <SheetContent side="left" className="mobile-sidebar" showCloseButton={false}>
            <SheetHeader className="sr-only">
              <SheetTitle>对话导航</SheetTitle>
            </SheetHeader>
            <AgentSidebar {...sidebarProps} />
          </SheetContent>
        </Sheet>
        <main className="agent-main">
          <header
            className="agent-header"
            data-active={!!selected || pluginsActive || libraryActive || undefined}
          >
            <div className="header-leading">
              <Button
                className="sidebar-opener"
                variant="ghost"
                size="icon"
                aria-label="展开侧栏"
                onClick={() => {
                  if (window.matchMedia('(max-width: 900px)').matches)
                    setMobileOpen(true);
                  else setCollapsed(false);
                }}
              >
                <PanelLeft />
              </Button>
              {collapsed ? (
                <>
                  <Button
                    variant="ghost"
                    size="icon"
                    className="desktop-new"
                    aria-label="新对话"
                    title="新对话"
                    onClick={() => setConversation(null)}
                  >
                    <SquarePen />
                  </Button>
                  <Button
                    variant="ghost"
                    size="icon"
                    className="desktop-new"
                    aria-label="搜索对话"
                    title="搜索对话 (⌘/Ctrl + K)"
                    onClick={() => setSearchOpen(true)}
                  >
                    <Search />
                  </Button>
                </>
              ) : null}
              {pluginsActive || libraryActive ? (
                <Button variant="ghost" size="sm" onClick={returnToChat}>
                  <ArrowLeft data-icon="inline-start" />
                  返回对话
                </Button>
              ) : null}
              <span className="header-title">
                {libraryActive
                  ? '资料库'
                  : pluginsActive
                    ? '插件'
                    : selected
                      ? current?.title || current?.tasks[0]?.prompt || '求职对话'
                      : null}
              </span>
              {!pluginsActive && !libraryActive ? (
                <span
                  className="text-muted-foreground text-xs"
                  aria-label="当前搜索平台"
                >
                  {connector === 'liepin' ? '猎聘' : 'BOSS 直聘'}
                </span>
              ) : null}
            </div>
          </header>
          {data?.contactLimit ? (
            <div className="mx-auto w-full max-w-3xl px-4 py-2">
              <ContactLimitAlert
                limit={data.contactLimit}
                pending={!!pending}
                onRecheck={() => void act('/connectors/boss/recheck')}
              />
            </div>
          ) : null}
          {dashboard.isError ? (
            <div className="service-error">
              <Alert variant="destructive">
                <CircleAlert />
                <AlertTitle>无法连接本地服务</AlertTitle>
                <AlertDescription>
                  {dashboard.error.message}。请检查 Python 后端是否已启动。
                </AlertDescription>
              </Alert>
              <Button variant="outline" onClick={() => void dashboard.refetch()}>
                重试
              </Button>
            </div>
          ) : libraryActive ? (
            data ? (
              <LibraryPage act={act} pending={pending} />
            ) : (
              <div className="transcript-loading">
                <Skeleton className="h-20 w-full" />
              </div>
            )
          ) : pluginsActive ? (
            data ? (
              <PluginsPage
                data={data}
                streamConnected={streamConnected}
                pluginId={pluginId}
                onSelect={openPlugins}
                onUse={usePlugin}
                act={act}
                pending={pending}
              />
            ) : (
              <div className="transcript-loading">
                <Skeleton className="h-10 w-32" />
                <Skeleton className="h-20 w-80 max-w-full" />
              </div>
            )
          ) : selected ? (
            <>
              <div className="transcript-region">
                {transcript.isError ? (
                  <div className="service-error">
                    <Alert variant="destructive">
                      <AlertTitle>会话加载失败</AlertTitle>
                      <AlertDescription>{transcript.error.message}</AlertDescription>
                    </Alert>
                    <Button variant="outline" onClick={() => void transcript.refetch()}>
                      重试
                    </Button>
                    <Button variant="ghost" onClick={() => setConversation(null)}>
                      返回新对话
                    </Button>
                  </div>
                ) : current && data ? (
                  <AgentTranscript
                    transcript={current}
                    data={data}
                    act={act}
                    pending={pending}
                    onRetryMessage={input => void sendMessage(input)}
                    onJob={setDetailId}
                    onResume={setResumeId}
                    onConnectBoss={() => openPlugins('boss')}
                  />
                ) : (
                  <div className="transcript-loading">
                    <Skeleton className="h-16 w-2/3 self-end" />
                    <Skeleton className="h-6 w-1/2" />
                    <Skeleton className="h-36 w-full" />
                  </div>
                )}
              </div>
              <div className="composer-dock">{composer}</div>
            </>
          ) : (
            <div className="agent-home">
              <div className="home-stack">
                <h1>
                  <span className="hero-glyph">f</span>想找什么样的工作？
                </h1>
                {composer}
              </div>
            </div>
          )}
        </main>
      </div>
      <RenameConversationDialog
        key={renaming?.id || 'rename-closed'}
        conversation={renaming}
        pending={pending}
        onClose={() => setRenaming(null)}
        onRename={async title => {
          if (!renaming || pending) return;
          const result = await act<Conversation>(
            '/conversations/' + renaming.id,
            { title },
            '对话已重命名',
            'PATCH',
          );
          if (result) setRenaming(null);
        }}
      />
      <DeleteConversationDialog
        conversation={deleting}
        pending={pending}
        onClose={() => setDeleting(null)}
        onDelete={() => {
          if (!deleting || pending) return;
          void deleteConversation(deleting.id, () => {
            if (selected === deleting.id) setConversation(null);
            setDeleting(null);
          });
        }}
      />
      <ConversationSearch
        open={searchOpen}
        mode={mode}
        onOpenChange={setSearchOpen}
        onSelect={setConversation}
      />
      {data ? (
        <>
          <SettingsDialog
            key={settingsOpen ? 'settings-open' : 'settings-closed'}
            open={settingsOpen}
            onClose={() => setSettingsOpen(false)}
            data={data}
            theme={theme}
            onTheme={setTheme}
            act={act}
            pending={pending}
          />
          <JobDetail
            job={data.jobs.find(j => j.id === detailId)}
            data={data}
            onClose={() => setDetailId(null)}
            act={act}
            pending={pending}
            onResume={id => {
              setResumeId(id);
              setDetailId(null);
            }}
          />
          <ResumePreview
            resume={data.resumes.find(r => r.id === resumeId)}
            job={data.jobs.find(
              j => j.id === data.resumes.find(r => r.id === resumeId)?.jobId,
            )}
            onClose={() => setResumeId(null)}
            act={act}
            pending={pending}
          />
          <BossConnectionDialog
            open={bossActionRequired}
            onOpenChange={setBossActionRequired}
            data={data}
            streamConnected={streamConnected}
            act={act}
            pending={pending}
            onUse={() => setBossActionRequired(false)}
          />
        </>
      ) : null}
    </Toaster>
  );
}
