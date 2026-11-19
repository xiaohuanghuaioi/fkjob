import {
  Search,
  Inbox,
  SquarePen,
  Settings2,
  PanelLeftClose,
  UserRound,
  ChevronsUpDown,
  Puzzle,
  MoreHorizontal,
  Trash2,
  Pencil,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Avatar, AvatarFallback } from '@/components/ui/avatar';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { cn } from '@/lib/utils';
import type { Conversation, Dashboard } from '../../../shared/types';

export function AgentSidebar({
  data,
  selected,
  onSelect,
  onNew,
  onSearch,
  onSettings,
  onProfile,
  onClose,
  pluginsActive,
  repliesActive,
  onReplies,
  onPlugins,
  onDelete,
  onRename,
  pending,
}: {
  data?: Dashboard;
  selected: string | null;
  onSelect: (id: string) => void;
  onNew: () => void;
  onSearch: () => void;
  onSettings: () => void;
  onProfile: () => void;
  onClose: () => void;
  pluginsActive: boolean;
  repliesActive: boolean;
  onReplies: () => void;
  onPlugins: () => void;
  onDelete: (conversation: Conversation) => void;
  onRename: (conversation: Conversation) => void;
  pending: boolean;
}) {
  const title = (c: Conversation) =>
    c.title || data?.tasks.find(t => t.id === c.id)?.prompt || '求职会话';
  const conversations = data?.conversations ?? [];
  return (
    <div className="agent-sidebar-body">
      <div className="sidebar-brand-row">
        <button className="agent-brand" onClick={onNew} aria-label="FKJOB 首页">
          <span className="brand-glyph">f</span>fkjob
        </button>
        <div className="sidebar-brand-tools">
          <Button
            variant="ghost"
            size="icon"
            aria-label="搜索对话"
            title="搜索对话 (⌘/Ctrl + K)"
            onClick={onSearch}
          >
            <Search />
          </Button>
          <Button
            variant="ghost"
            size="icon"
            aria-label="收起侧栏"
            title="收起侧栏"
            onClick={onClose}
          >
            <PanelLeftClose />
          </Button>
        </div>
      </div>
      <div className="sidebar-actions">
        <Button
          variant="ghost"
          className="sidebar-new"
          aria-current={
            !selected && !pluginsActive && !repliesActive ? 'page' : undefined
          }
          onClick={onNew}
        >
          <SquarePen data-icon="inline-start" />
          新对话
        </Button>
        <Button
          variant="ghost"
          className="sidebar-new"
          aria-current={pluginsActive ? 'page' : undefined}
          onClick={onPlugins}
        >
          <Puzzle data-icon="inline-start" />
          插件
        </Button>
        <Button
          variant="ghost"
          className="sidebar-new"
          aria-current={repliesActive ? 'page' : undefined}
          onClick={onReplies}
        >
          <Inbox data-icon="inline-start" />
          HR 回复
          {!!data?.threads.filter(
            t => t.unread && t.messages.some(m => m.role === 'recruiter'),
          ).length && (
            <Badge variant="secondary" className="ml-auto">
              {
                data.threads.filter(
                  t => t.unread && t.messages.some(m => m.role === 'recruiter'),
                ).length
              }
            </Badge>
          )}
        </Button>
      </div>
      <div className="history-label">最近对话</div>
      <nav className="conversation-list" aria-label="历史对话">
        {conversations.map(c => (
          <div
            key={c.id}
            className={cn('conversation-row', selected === c.id && 'is-active')}
          >
            <button
              className="conversation-link"
              onClick={() => onSelect(c.id)}
              title={title(c)}
              aria-current={selected === c.id ? 'page' : undefined}
            >
              <span>{title(c)}</span>
            </button>
            <DropdownMenu>
              <DropdownMenuTrigger
                aria-label={`对话操作：${title(c)}`}
                disabled={pending}
                render={
                  <Button
                    variant="ghost"
                    size="icon-sm"
                    className="conversation-actions"
                  />
                }
              >
                <MoreHorizontal />
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                <DropdownMenuGroup>
                  <DropdownMenuItem onClick={() => onRename(c)}>
                    <Pencil />
                    重命名
                  </DropdownMenuItem>
                  <DropdownMenuItem variant="destructive" onClick={() => onDelete(c)}>
                    <Trash2 />
                    删除对话
                  </DropdownMenuItem>
                </DropdownMenuGroup>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
        ))}
        {!conversations.length && <p className="history-empty">开始一段新的求职对话</p>}
      </nav>
      <div className="sidebar-footer">
        <DropdownMenu>
          <DropdownMenuTrigger
            aria-label="用户菜单"
            render={<Button variant="ghost" className="sidebar-user" />}
          >
            <Avatar>
              <AvatarFallback>我</AvatarFallback>
            </Avatar>
            <span className="truncate">我的求职空间</span>
            <ChevronsUpDown data-icon="inline-end" className="ml-auto" />
          </DropdownMenuTrigger>
          <DropdownMenuContent side="top" align="start" sideOffset={8}>
            <DropdownMenuGroup>
              <DropdownMenuItem disabled={!data} onClick={onProfile}>
                <UserRound />
                我的经历
              </DropdownMenuItem>
              <DropdownMenuItem disabled={!data} onClick={onSettings}>
                <Settings2 />
                设置
              </DropdownMenuItem>
            </DropdownMenuGroup>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
    </div>
  );
}
