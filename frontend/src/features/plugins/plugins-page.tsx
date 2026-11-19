import { useState } from 'react';
import { ArrowLeft, ArrowUpRight, Check, Plus, Puzzle, Search } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Separator } from '@/components/ui/separator';
import {
  InputGroup,
  InputGroupAddon,
  InputGroupInput,
} from '@/components/ui/input-group';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import {
  Empty,
  EmptyContent,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from '@/components/ui/empty';
import type { Dashboard } from '../../../shared/types';
import type { Act } from '../agent/use-agent';
import { BossConnectionDialog } from './boss-connection';
import { plugins, type JobPlugin } from './registry';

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
  onUse: (prompt?: string) => void;
  act: Act;
  pending: boolean;
}) {
  const [search, setSearch] = useState('');
  const [filter, setFilter] = useState('all');
  const [connectOpen, setConnectOpen] = useState(false);
  const plugin = plugins.find(p => p.id === pluginId);
  const connected = data.bridge.connected;
  const accessPaused = !!data.bridge.accessGuard?.active;
  const found = plugins.filter(
    p =>
      `${p.name} ${p.summary} ${p.keywords}`
        .toLowerCase()
        .includes(search.trim().toLowerCase()) &&
      (filter === 'all' || (p.id === 'boss' && connected)),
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
                    {accessPaused ? '访问已暂停' : connected ? '已连接' : '未连接'}
                  </Badge>
                </div>
              </div>
              <div className="plugin-hero-actions">
                <Button
                  onClick={() => (connected ? onUse() : beginConnection())}
                  disabled={pending}
                >
                  {accessPaused
                    ? '查看暂停原因'
                    : connected
                      ? '在对话中使用'
                      : '一键连接'}
                </Button>
                {connected && (
                  <Button variant="outline" onClick={() => setConnectOpen(true)}>
                    管理连接
                  </Button>
                )}
              </div>
            </section>
            {plugin.prompts.length > 0 && (
              <section className="plugin-prompts" aria-label="试着这样问">
                <h2>试着这样问</h2>
                <div className="plugin-prompts-grid">
                  {plugin.prompts.map(example => (
                    <button
                      className="plugin-prompt"
                      key={example}
                      onClick={() => onUse(example)}
                    >
                      <Puzzle aria-hidden="true" />
                      <span>{example}</span>
                      <ArrowUpRight aria-hidden="true" />
                    </button>
                  ))}
                </div>
                <p className="muted-note">点击后填入对话，你可以修改后再发送。</p>
              </section>
            )}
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
                <p className="muted-note">
                  点击连接会打开专用的 BOSS
                  浏览器窗口，首次登录后会记住登录状态。发送招呼与投递简历需要开启发送权限，并由你在对话中发起。
                </p>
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
                {plugin.kind === 'browser' && (
                  <p className="muted-note">
                    浏览器适配还需要用你的登录账号完成实站验证。
                  </p>
                )}
              </section>
            </div>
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
                            {p.id === 'boss' && connected && (
                              <Badge variant="secondary">已连接</Badge>
                            )}
                            {p.id === 'boss' && accessPaused && (
                              <Badge variant="outline">访问已暂停</Badge>
                            )}
                          </span>
                          <span className="plugin-row-description">{p.summary}</span>
                        </span>
                      </button>
                      <Button
                        variant="ghost"
                        size="icon"
                        aria-label={`${connected || accessPaused ? '管理' : '连接'} ${p.name}`}
                        onClick={() =>
                          p.id === 'boss' ? beginConnection() : onSelect(p.id)
                        }
                      >
                        {p.id === 'boss' && connected ? <Check /> : <Plus />}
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
          onUse();
        }}
      />
    </div>
  );
}
