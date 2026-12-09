import { useState } from 'react';

import { useQuery } from '@tanstack/react-query';
import { ArrowLeft, ArrowUpRight, Check, Plus, Puzzle, Search } from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Empty,
  EmptyContent,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from '@/components/ui/empty';
import {
  InputGroup,
  InputGroupAddon,
  InputGroupInput,
} from '@/components/ui/input-group';
import { Separator } from '@/components/ui/separator';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { api } from '@/lib/api';

import type { Dashboard } from '@shared/types';

import { BossConnectionDialog } from './boss-connection';
import { LiepinSetup } from './liepin-setup';
import { plugins, type JobPlugin } from './registry';
import type { Act } from '../agent/use-agent';

function PluginIcon({ plugin }: { plugin: JobPlugin }) {
  return (
    <span className="plugin-icon" data-plugin={plugin.id} aria-hidden="true">
      {plugin.mark}
    </span>
  );
}

export function PluginsPage({
  data,
  streamConnected,
  pluginId,
  onSelect,
  onUse,
  act,
  pending,
}: {
  data: Dashboard;
  streamConnected: boolean;
  pluginId: string | null;
  onSelect: (id?: string) => void;
  onUse: (prompt: string | undefined, connector: 'boss' | 'liepin') => void;
  act: Act;
  pending: boolean;
}) {
  const [search, setSearch] = useState('');
  const [filter, setFilter] = useState('all');
  const [connectOpen, setConnectOpen] = useState(false);
  const plugin = plugins.find(p => p.id === pluginId);
  const { connected } = data.bridge;
  const accessPaused = !!data.bridge.accessGuard?.active;
  const liepin = useQuery({
    queryKey: ['liepin-connection'],
    queryFn: ({ signal }) =>
      api<{ status: string; connected: boolean; message: string }>(
        '/connectors/liepin',
        undefined,
        'GET',
        signal,
      ),
    refetchInterval: pluginId === 'liepin' ? 3000 : false,
  });
  const liepinConnected = !!liepin.data?.connected;
  const connectLiepin = async () => {
    onSelect('liepin');
    await act('/connectors/liepin/connect');
    await liepin.refetch();
  };
  const found = plugins.filter(
    p =>
      `${p.name} ${p.summary} ${p.keywords}`
        .toLowerCase()
        .includes(search.trim().toLowerCase()) &&
      (filter === 'all' || (p.id === 'boss' ? connected : liepinConnected)),
  );
  const beginConnection = () => {
    onSelect('boss');
    setConnectOpen(true);
    if (!connected && !accessPaused) void act('/connectors/boss/connect');
  };
  return (
    <div className="plugins-scroll" key={plugin?.id || 'directory'}>
      <div className="plugins-container">
        {plugin ? (
          <>
            <Button
              variant="ghost"
              size="sm"
              className="plugin-back"
              onClick={() => onSelect()}
            >
              <ArrowLeft data-icon="inline-start" />
              所有插件
            </Button>
            <section className="plugin-hero" aria-label={`${plugin.name} 插件详情`}>
              <PluginIcon plugin={plugin} />
              <div className="plugin-heading">
                <h1>{plugin.name}</h1>
                <p>{plugin.summary}</p>
                <div className="plugin-badges">
                  <Badge variant="secondary">浏览器连接</Badge>
                  <Badge variant="outline">
                    {plugin.id === 'boss'
                      ? accessPaused
                        ? '访问已暂停'
                        : connected
                          ? '已连接'
                          : '未连接'
                      : liepinConnected
                        ? '已连接'
                        : liepin.data?.status === 'waiting_login'
                          ? '等待登录'
                          : '未就绪'}
                  </Badge>
                </div>
              </div>
              {plugin.id === 'boss' ? (
                <div className="plugin-hero-actions">
                  <Button
                    onClick={() =>
                      connected ? onUse(undefined, 'boss') : beginConnection()
                    }
                    disabled={pending}
                  >
                    {accessPaused
                      ? '查看暂停原因'
                      : connected
                        ? '在对话中使用'
                        : '一键连接'}
                  </Button>
                  {connected ? (
                    <Button variant="outline" onClick={() => setConnectOpen(true)}>
                      管理连接
                    </Button>
                  ) : null}
                </div>
              ) : (
                <div className="plugin-hero-actions">
                  <Button
                    onClick={() =>
                      liepinConnected
                        ? onUse(plugin.prompts[0], 'liepin')
                        : void connectLiepin()
                    }
                    disabled={pending}
                  >
                    {liepinConnected
                      ? '在对话中使用'
                      : liepin.data?.status === 'disconnected' || !liepin.data
                        ? '一键连接'
                        : '打开猎聘窗口'}
                  </Button>
                  {liepinConnected ? (
                    <Button
                      variant="outline"
                      disabled={pending}
                      onClick={() => void connectLiepin()}
                    >
                      打开猎聘窗口
                    </Button>
                  ) : null}
                </div>
              )}
            </section>
            {plugin.id === 'liepin' ? (
              <p className="muted-note" role="status">
                {liepin.data?.message}
              </p>
            ) : null}
            {plugin.prompts.length > 0 ? (
              <section className="plugin-prompts" aria-label="试着这样问">
                <h2>试着这样问</h2>
                <div className="plugin-prompts-grid">
                  {plugin.prompts.map(example => (
                    <button
                      className="plugin-prompt"
                      key={example}
                      onClick={() => onUse(example, plugin.id)}
                    >
                      <Puzzle aria-hidden="true" />
                      <span>{example}</span>
                      <ArrowUpRight aria-hidden="true" />
                    </button>
                  ))}
                </div>
                <p className="muted-note">点击后填入对话，你可以修改后再发送。</p>
              </section>
            ) : null}
            <Separator />
            <div className="plugin-details-grid">
              <section className="plugin-about">
                <h2>关于此插件</h2>
                <p>{plugin.description}</p>
                <h2>可以帮你做什么</h2>
                {plugin.capabilities.map(([title, description]) => (
                  <div className="plugin-capability" key={title}>
                    <Check aria-hidden="true" />
                    <div>
                      <h3>{title}</h3>
                      <p>{description}</p>
                    </div>
                  </div>
                ))}
                {plugin.id === 'boss' ? (
                  <p className="muted-note">
                    点击连接会打开专用的 BOSS
                    浏览器窗口，首次登录后会记住登录状态。发送招呼与投递简历需要开启发送权限，并由你在对话中发起。
                  </p>
                ) : null}
              </section>
              <section className="plugin-info">
                <h2>插件信息</h2>
                <dl>
                  <div>
                    <dt>提供方</dt>
                    <dd>FKJOB</dd>
                  </div>
                  <div>
                    <dt>分类</dt>
                    <dd>求职与招聘</dd>
                  </div>
                  <div>
                    <dt>接入方式</dt>
                    <dd>一键打开本机浏览器</dd>
                  </div>
                  <div>
                    <dt>网站</dt>
                    <dd>
                      <a href={plugin.website} target="_blank" rel="noreferrer">
                        访问 {plugin.name}
                        <ArrowUpRight aria-hidden="true" />
                      </a>
                    </dd>
                  </div>
                </dl>
                <p className="muted-note">由本项目提供的平台适配，非平台官方插件。</p>
                {plugin.id === 'boss' ? (
                  <p className="muted-note">
                    浏览器适配还需要用你的登录账号完成实站验证。
                  </p>
                ) : null}
              </section>
            </div>
            {plugin.id === 'liepin' ? (
              <details className="muted-note">
                <summary>从 Chrome 扩展手动导入</summary>
                <LiepinSetup />
              </details>
            ) : null}
          </>
        ) : (
          <>
            <div className="plugins-heading">
              <div>
                <h1>插件</h1>
                <p>连接招聘平台，在对话中完成求职。</p>
              </div>
              <InputGroup className="plugins-search">
                <InputGroupInput
                  aria-label="搜索插件"
                  placeholder="搜索插件"
                  value={search}
                  onChange={e => setSearch(e.target.value)}
                />
                <InputGroupAddon>
                  <Search />
                </InputGroupAddon>
              </InputGroup>
            </div>
            <ToggleGroup
              value={[filter]}
              onValueChange={v => {
                if (v[0]) setFilter(v[0]);
              }}
              aria-label="插件筛选"
            >
              <ToggleGroupItem value="all">全部</ToggleGroupItem>
              <ToggleGroupItem value="connected">已连接</ToggleGroupItem>
            </ToggleGroup>
            {found.length ? (
              <>
                <h2 className="plugins-section-title">
                  {filter === 'connected'
                    ? '已连接的插件'
                    : search.trim()
                      ? '搜索结果'
                      : '求职平台'}
                </h2>
                <div className="plugins-grid">
                  {found.map(p => (
                    <article className="plugin-row" key={p.id}>
                      <button
                        className="plugin-row-main"
                        aria-label={`查看 ${p.name} 插件`}
                        onClick={() => onSelect(p.id)}
                      >
                        <PluginIcon plugin={p} />
                        <span className="plugin-row-body">
                          <span className="plugin-row-name">
                            {p.name}
                            {(p.id === 'boss' ? connected : liepinConnected) ? (
                              <Badge variant="secondary">已连接</Badge>
                            ) : null}
                            {p.id === 'boss' && accessPaused ? (
                              <Badge variant="outline">访问已暂停</Badge>
                            ) : null}
                          </span>
                          <span className="plugin-row-description">{p.summary}</span>
                        </span>
                      </button>
                      <Button
                        variant="ghost"
                        size="icon"
                        aria-label={
                          p.id === 'boss'
                            ? `${connected || accessPaused ? '管理' : '连接'} ${p.name}`
                            : `${liepinConnected ? '查看' : '连接'} ${p.name}`
                        }
                        onClick={() =>
                          p.id === 'boss'
                            ? beginConnection()
                            : liepinConnected
                              ? onSelect(p.id)
                              : void connectLiepin()
                        }
                      >
                        {(p.id === 'boss' ? connected : liepinConnected) ? (
                          <Check />
                        ) : (
                          <Plus />
                        )}
                      </Button>
                    </article>
                  ))}
                </div>
              </>
            ) : (
              <Empty className="plugins-empty">
                <EmptyHeader>
                  <EmptyMedia variant="icon">
                    <Puzzle />
                  </EmptyMedia>
                  <EmptyTitle>
                    {search.trim() ? '没有找到匹配的插件' : '还没有连接插件'}
                  </EmptyTitle>
                  <EmptyDescription>
                    {search.trim()
                      ? '试试平台名称，例如 BOSS。'
                      : '连接 BOSS 直聘后，就可以让 Agent 搜索岗位并整理名单。'}
                  </EmptyDescription>
                </EmptyHeader>
                <EmptyContent>
                  <Button
                    variant="outline"
                    onClick={() => {
                      setSearch('');
                      setFilter('all');
                    }}
                  >
                    查看全部插件
                  </Button>
                </EmptyContent>
              </Empty>
            )}
          </>
        )}
      </div>
      <BossConnectionDialog
        open={connectOpen}
        onOpenChange={setConnectOpen}
        data={data}
        streamConnected={streamConnected}
        act={act}
        pending={pending}
        onUse={() => {
          setConnectOpen(false);
          onUse(undefined, 'boss');
        }}
      />
    </div>
  );
}
