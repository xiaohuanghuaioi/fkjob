import { useEffect, useId, useRef, useState } from 'react';

import { useQuery } from '@tanstack/react-query';
import {
  ArrowDown,
  ArrowUp,
  CornerDownLeft,
  MessageSquare,
  Search,
  X,
} from 'lucide-react';

import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from '@/components/ui/dialog';
import {
  InputGroup,
  InputGroupAddon,
  InputGroupButton,
  InputGroupInput,
} from '@/components/ui/input-group';
import { Skeleton } from '@/components/ui/skeleton';
import { api, time } from '@/lib/api';
import { cn } from '@/lib/utils';

import type { Mode } from '@shared/types';

interface SearchResult {
  id: string;
  title: string;
  mode: Mode;
  createdAt: string;
  updatedAt: string;
  snippet: string;
}

export function ConversationSearch({
  open,
  mode,
  onOpenChange,
  onSelect,
}: {
  open: boolean;
  mode: Mode;
  onOpenChange: (open: boolean) => void;
  onSelect: (id: string) => void;
}) {
  const [query, setQuery] = useState('');
  const [debounced, setDebounced] = useState('');
  const [active, setActive] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const composing = useRef(false);
  const listId = useId();
  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(query.trim()), 180);
    return () => window.clearTimeout(timer);
  }, [query]);
  const search = useQuery({
    queryKey: ['conversation-search', mode, debounced],
    queryFn: () =>
      api<{ results: SearchResult[] }>(
        `/conversations/search?mode=${mode}&q=${encodeURIComponent(debounced)}`,
      ),
    enabled: open,
    retry: 1,
  });
  const waiting = query.trim() !== debounced || search.isLoading;
  const results = waiting ? [] : (search.data?.results ?? []);
  const activeId = results[active] ? `${listId}-${results[active].id}` : undefined;
  useEffect(() => {
    if (activeId)
      document.getElementById(activeId)?.scrollIntoView({ block: 'nearest' });
  }, [activeId]);
  const highlight = (text: string) => {
    if (!debounced) return text;
    const at = text.toLocaleLowerCase().indexOf(debounced.toLocaleLowerCase());
    if (at < 0) return text;
    return (
      <>
        {text.slice(0, at)}
        <mark>{text.slice(at, at + debounced.length)}</mark>
        {text.slice(at + debounced.length)}
      </>
    );
  };
  const choose = (id: string) => {
    onSelect(id);
    onOpenChange(false);
  };
  const onKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (
      composing.current ||
      event.nativeEvent.isComposing ||
      event.keyCode === 229 ||
      waiting
    )
      return;
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      setActive(index => (results.length ? (index + 1) % results.length : 0));
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      setActive(index =>
        results.length ? (index - 1 + results.length) % results.length : 0,
      );
    } else if (event.key === 'Enter' && results[active]) {
      event.preventDefault();
      choose(results[active].id);
    }
  };
  return (
    <Dialog
      open={open}
      onOpenChange={next => {
        if (!next) {
          setQuery('');
          setDebounced('');
          setActive(0);
        }
        onOpenChange(next);
      }}
    >
      <DialogContent
        className="conversation-search-dialog"
        showCloseButton={false}
        initialFocus={inputRef}
      >
        <DialogTitle className="sr-only">搜索对话</DialogTitle>
        <DialogDescription className="sr-only">
          搜索历史对话标题和消息内容，使用上下方向键选择。
        </DialogDescription>
        <InputGroup className="conversation-search-input">
          <InputGroupAddon>
            <Search />
          </InputGroupAddon>
          <InputGroupInput
            ref={inputRef}
            aria-label="搜索对话"
            role="combobox"
            aria-expanded="true"
            aria-autocomplete="list"
            aria-controls={listId}
            aria-activedescendant={activeId}
            autoComplete="off"
            maxLength={120}
            placeholder="搜索对话"
            value={query}
            onChange={event => {
              setQuery(event.target.value);
              setActive(0);
            }}
            onKeyDown={onKeyDown}
            onCompositionStart={() => {
              composing.current = true;
            }}
            onCompositionEnd={() => {
              composing.current = false;
            }}
          />
          <InputGroupAddon align="inline-end">
            <kbd className="conversation-search-esc">Esc</kbd>
            <DialogClose
              render={<InputGroupButton size="icon-sm" aria-label="关闭搜索" />}
            >
              <X />
            </DialogClose>
          </InputGroupAddon>
        </InputGroup>
        <div className="conversation-search-label" role="status" aria-live="polite">
          {waiting
            ? '正在搜索…'
            : search.isError
              ? '搜索失败'
              : debounced
                ? `找到 ${results.length} 条对话`
                : '最近对话'}
        </div>
        <div
          id={listId}
          className="conversation-search-results"
          role="listbox"
          aria-label="搜索结果"
          aria-busy={waiting}
        >
          {waiting ? (
            <div className="conversation-search-loading">
              <Skeleton className="h-11 w-full" />
              <Skeleton className="h-11 w-full" />
              <Skeleton className="h-11 w-full" />
            </div>
          ) : null}
          {!waiting
            ? results.map((result, index) => (
                <button
                  key={result.id}
                  id={`${listId}-${result.id}`}
                  type="button"
                  role="option"
                  aria-selected={index === active}
                  tabIndex={-1}
                  className={cn(
                    'conversation-search-result',
                    index === active && 'is-active',
                  )}
                  onMouseEnter={() => setActive(index)}
                  onClick={() => choose(result.id)}
                >
                  <MessageSquare aria-hidden="true" />
                  <span className="conversation-search-result-copy">
                    <strong>{highlight(result.title)}</strong>
                    <span>{highlight(result.snippet)}</span>
                  </span>
                  <time dateTime={result.updatedAt}>{time(result.updatedAt)}</time>
                </button>
              ))
            : null}
          {!waiting && !results.length ? (
            <div className="conversation-search-empty">
              {search.isError
                ? '搜索暂时不可用，请稍后重试'
                : debounced
                  ? '没有找到匹配的对话'
                  : '还没有历史对话'}
              {search.isError ? (
                <button
                  className="conversation-search-retry"
                  onClick={() => void search.refetch()}
                >
                  重试
                </button>
              ) : null}
            </div>
          ) : null}
        </div>
        <div className="conversation-search-hint" aria-hidden="true">
          <span>
            <ArrowUp /> <ArrowDown /> 选择
          </span>
          <span>
            <CornerDownLeft /> 打开
          </span>
          <span>Esc 关闭</span>
        </div>
      </DialogContent>
    </Dialog>
  );
}
