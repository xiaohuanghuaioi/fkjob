import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';

import { ArrowUp, Puzzle, Square, ChevronDown } from 'lucide-react';

import { Field, FieldGroup, FieldLabel } from '@/components/ui/field';
import {
  InputGroup,
  InputGroupAddon,
  InputGroupButton,
  InputGroupTextarea,
} from '@/components/ui/input-group';

import type { Mode, Task, SearchReview } from '@shared/types';

import { SearchBatchReview } from './search-review';
import type { Act } from './use-agent';
import { plugins } from '../plugins/registry';

export function AgentComposer({
  compact = false,
  prompt,
  setPrompt,
  onSend,
  onSettings,
  onPlugins,
  onStop,
  pending,
  mode,
  task,
  hasKey,
  model,
  bossConnected,
  connector,
  searchReview,
  act,
}: {
  compact?: boolean;
  prompt: string;
  setPrompt: (v: string) => void;
  onSend: () => void;
  onSettings: () => void;
  onPlugins: () => void;
  onStop: () => void;
  pending: boolean;
  mode: Mode;
  task?: Task;
  hasKey?: boolean;
  model?: string;
  bossConnected?: boolean;
  connector?: 'boss' | 'liepin';
  searchReview?: SearchReview;
  act: Act;
}) {
  const [expanded, setExpanded] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const previousTextLeft = useRef<number | null>(null);
  const textAnimation = useRef<Animation | null>(null);
  const running = task?.status === 'in_progress' || task?.status === 'queued';
  const pluginLabel =
    plugins.find(plugin => plugin.id === connector)?.name ||
    (mode === 'live' && bossConnected ? 'BOSS 直聘' : '插件');

  const resizePrompt = useCallback((textarea: HTMLTextAreaElement) => {
    const surface = textarea.closest<HTMLElement>('.composer-home');
    if (!surface) return;

    const style = window.getComputedStyle(textarea);
    const surfaceStyle = window.getComputedStyle(surface);
    const leading = surface.querySelector<HTMLElement>('.composer-leading');
    const actions = surface.querySelector<HTMLElement>('.composer-actions');
    const paddingLeft = Number.parseFloat(surfaceStyle.paddingLeft);
    const paddingRight = Number.parseFloat(surfaceStyle.paddingRight);
    const gap = 4;
    const inlineLeft = paddingLeft + (leading?.offsetWidth ?? 0) + gap;
    const inlineRight = paddingRight + (actions?.offsetWidth ?? 0) + gap;
    const collapsedWidth = Math.max(1, surface.clientWidth - inlineLeft - inlineRight);
    const expandedWidth = Math.max(1, surface.clientWidth - paddingLeft - paddingRight);

    // Measure both layouts without resizing the focused control. Changing its
    // height during a transition lets the browser scroll the caret on each frame.
    const probe = textarea.cloneNode(false) as HTMLTextAreaElement;
    probe.removeAttribute('id');
    probe.removeAttribute('name');
    probe.tabIndex = -1;
    probe.setAttribute('aria-hidden', 'true');
    probe.value = textarea.value;
    probe.rows = 1;
    Object.assign(probe.style, {
      position: 'fixed',
      visibility: 'hidden',
      pointerEvents: 'none',
      top: '0',
      left: '-10000px',
      width: `${collapsedWidth}px`,
      height: '0',
      minHeight: '0',
      maxHeight: 'none',
      overflow: 'hidden',
      boxSizing: 'border-box',
      font: style.font,
      lineHeight: style.lineHeight,
      letterSpacing: style.letterSpacing,
      wordSpacing: style.wordSpacing,
      textIndent: style.textIndent,
      padding: style.padding,
      border: '0',
      whiteSpace: style.whiteSpace,
      overflowWrap: style.overflowWrap,
      wordBreak: style.wordBreak,
    });
    probe.style.setProperty('field-sizing', 'fixed');
    document.body.appendChild(probe);

    const minHeight = 36;
    const maxHeight = 160;
    // Always decide from the inline width. Measuring the expanded width here
    // would alternate between layouts when the same text fits on one full row.
    const shouldExpand =
      textarea.value.length > 0 && probe.scrollHeight > minHeight + 1;
    if (shouldExpand) probe.style.width = `${expandedWidth}px`;
    const contentHeight = probe.scrollHeight;
    probe.remove();

    const targetHeight = Math.min(maxHeight, Math.max(minHeight, contentHeight));
    const paddingY =
      Number.parseFloat(surfaceStyle.paddingTop) +
      Number.parseFloat(surfaceStyle.paddingBottom);
    const surfaceHeight = Math.max(
      Number.parseFloat(surfaceStyle.minHeight),
      targetHeight + paddingY + (shouldExpand ? 36 : 0),
    );

    if (surface.classList.contains('composer-home-expanded') !== shouldExpand) {
      previousTextLeft.current = textarea.getBoundingClientRect().left;
    }
    surface.style.setProperty('--composer-inline-left', `${inlineLeft}px`);
    surface.style.setProperty('--composer-inline-right', `${inlineRight}px`);
    surface.style.setProperty('--composer-surface-height', `${surfaceHeight}px`);
    textarea.style.height = `${targetHeight}px`;
    textarea.style.overflowY = contentHeight > maxHeight ? 'auto' : 'hidden';
    if (contentHeight <= maxHeight) textarea.scrollTop = 0;
    setExpanded(current => (current === shouldExpand ? current : shouldExpand));
  }, []);

  useLayoutEffect(() => {
    if (!compact) return;
    const textarea = textareaRef.current;
    if (!textarea) return;
    resizePrompt(textarea);
  }, [compact, prompt, resizePrompt, pluginLabel, hasKey, model]);

  useLayoutEffect(() => {
    const textarea = textareaRef.current;
    const previousLeft = previousTextLeft.current;
    if (!compact || !textarea || previousLeft === null) return;
    previousTextLeft.current = null;
    textAnimation.current?.cancel();
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;

    const offset = previousLeft - textarea.getBoundingClientRect().left;
    if (Math.abs(offset) < 0.5) return;
    // Move the text into its new position without animating its wrapping width.
    textAnimation.current = textarea.animate(
      [{ transform: `translateX(${offset}px)` }, { transform: 'translateX(0)' }],
      { duration: 180, easing: 'cubic-bezier(0.2, 0, 0, 1)' },
    );
  }, [compact, expanded]);

  useEffect(() => {
    if (!compact) return;
    const textarea = textareaRef.current;
    const surface = textarea?.closest<HTMLElement>('.composer-home');
    if (!textarea || !surface) return;
    let previousWidth = surface.clientWidth;
    const observer = new ResizeObserver(() => {
      const width = surface.clientWidth;
      if (Math.abs(width - previousWidth) < 1) return;
      previousWidth = width;
      resizePrompt(textarea);
    });
    observer.observe(surface);
    return () => {
      observer.disconnect();
      textAnimation.current?.cancel();
    };
  }, [compact, resizePrompt]);

  const surfaceClass = compact
    ? `composer-surface composer-home${expanded ? ' composer-home-expanded' : ''}`
    : 'composer-surface';
  return (
    <div className="agent-composer-wrap">
      {searchReview ? (
        <SearchBatchReview
          key={searchReview.id}
          review={searchReview}
          act={act}
          pending={pending}
        />
      ) : null}
      <form
        className="agent-composer"
        onSubmit={e => {
          e.preventDefault();
          onSend();
        }}
      >
        <FieldGroup>
          <Field>
            <FieldLabel htmlFor="agent-prompt" className="sr-only">
              求职需求
            </FieldLabel>
            <InputGroup className={surfaceClass}>
              {compact ? (
                <InputGroupAddon
                  align="inline-start"
                  className="composer-tools composer-leading"
                >
                  <InputGroupButton onClick={onPlugins} aria-label="选择插件">
                    <Puzzle data-icon="inline-start" />
                    {pluginLabel}
                  </InputGroupButton>
                </InputGroupAddon>
              ) : null}
              <InputGroupTextarea
                id="agent-prompt"
                ref={textareaRef}
                placeholder={
                  compact
                    ? '描述你要找的工作，或询问投递情况…'
                    : '继续找工作，或询问进度、投递情况…'
                }
                value={prompt}
                onChange={e => setPrompt(e.target.value)}
                rows={compact ? 1 : 3}
                maxLength={3000}
                onKeyDown={e => {
                  if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                    e.preventDefault();
                    if (!pending && prompt.trim().length >= 2) onSend();
                  }
                }}
              />
              <InputGroupAddon
                align={compact ? 'inline-end' : 'block-end'}
                className="composer-tools composer-actions"
              >
                {!compact ? (
                  <InputGroupButton onClick={onPlugins} aria-label="选择插件">
                    <Puzzle data-icon="inline-start" />
                    {pluginLabel}
                  </InputGroupButton>
                ) : null}
                {!compact ? <span className="composer-spacer" /> : null}
                <InputGroupButton className="model-control" onClick={onSettings}>
                  {hasKey ? model : '配置模型'}
                  <ChevronDown data-icon="inline-end" />
                </InputGroupButton>
                {running && prompt.trim().length < 2 ? (
                  <InputGroupButton
                    size="icon-sm"
                    variant="default"
                    aria-label="停止任务"
                    disabled={pending}
                    onClick={onStop}
                  >
                    <Square />
                  </InputGroupButton>
                ) : (
                  <InputGroupButton
                    size="icon-sm"
                    variant="default"
                    type="submit"
                    aria-label="发送需求"
                    disabled={pending || prompt.trim().length < 2}
                  >
                    <ArrowUp />
                  </InputGroupButton>
                )}
              </InputGroupAddon>
            </InputGroup>
          </Field>
        </FieldGroup>
      </form>
    </div>
  );
}
