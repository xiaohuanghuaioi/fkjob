import { useState } from 'react';

import { ChevronDown, ChevronUp } from 'lucide-react';

import type { SearchReview } from '@shared/types';

import type { Act } from './use-agent';

export function SearchBatchReview({
  review,
  act,
  pending,
}: {
  review: SearchReview;
  act: Act;
  pending: boolean;
}) {
  const [open, setOpen] = useState(true);
  const [choice, setChoice] = useState('');
  const [selectedIds, setSelectedIds] = useState(
    () => new Set(review.candidates.filter(job => job.recommended).map(job => job.id)),
  );
  const [autoAcceptFuture, setAutoAcceptFuture] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [answered, setAnswered] = useState(false);
  const busy = pending || submitting;
  if (review.status !== 'pending' || answered) return null;
  const recommendedIds = new Set(
    review.candidates.filter(job => job.recommended).map(job => job.id),
  );
  const matchesRecommendation =
    selectedIds.size === recommendedIds.size &&
    [...selectedIds].every(id => recommendedIds.has(id));
  const canTrustRecommendation = recommendedIds.size > 0 && matchesRecommendation;
  const selectedCount = selectedIds.size;
  const observedCount = review.observedCount ?? review.candidates.length;
  const recognizedCount = review.recognizedCount ?? review.candidates.length;

  const submit = async () => {
    if (!choice || busy) return;
    setSubmitting(true);
    try {
      const result = await act('/tasks/' + review.taskId + '/search-review', {
        reviewId: review.id,
        choice,
        ...(choice === 'keep' ? { selectedIds: [...selectedIds] } : {}),
        autoAcceptFuture: choice === 'keep' && autoAcceptFuture,
      });
      if (result) {
        if (choice === 'pause') setOpen(false);
        else setAnswered(true);
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="search-review-frame">
      <section
        className="search-review-panel"
        data-minimized={!open || undefined}
        aria-label="待确认岗位批次"
        aria-labelledby="search-review-title"
      >
        <header className="search-review-header">
          <div className="search-review-heading">
            <p>
              {review.kind === 'list_batch' ? '新一批列表项' : '新一批候选岗位'} ·{' '}
              {review.candidates.length} 个
            </p>
            <h2 id="search-review-title">核对这批搜索结果</h2>
          </div>
          <button
            type="button"
            className="search-review-icon-button"
            aria-label={open ? '收起岗位确认' : '展开岗位确认'}
            aria-expanded={open}
            disabled={busy}
            onClick={() => setOpen(value => !value)}
          >
            {open ? <ChevronDown size={16} /> : <ChevronUp size={16} />}
          </button>
        </header>
        {open ? (
          <>
            <div className="search-review-body">
              <p className="search-review-description">
                搜索「{review.query}」期间，页面观测到 {observedCount}{' '}
                个不同职位卡片，系统识别 {recognizedCount} 条并列在下方；已见过{' '}
                {review.duplicateCount ?? 0} 条，重复扫描{' '}
                {review.repeatedScanCount ?? 0} 次，系统建议保留 {recommendedIds.size}{' '}
                条。请和 BOSS 页面核对职位、公司、地点、薪资及岗位 ID，再勾选要读完整 JD
                的岗位。
              </p>
              {review.unreadableCount ? (
                <p className="search-review-description">
                  另有 {review.unreadableCount}{' '}
                  张页面卡片缺少可核验字段，当前无法作为可选岗位；请留意浏览器中是否也有这些卡片。
                </p>
              ) : null}
              <ul className="search-review-candidates" aria-label="本批全部列表项">
                {review.candidates.map(job => (
                  <li key={job.id}>
                    <label className="search-review-candidate-select">
                      <input
                        type="checkbox"
                        checked={selectedIds.has(job.id)}
                        disabled={busy}
                        onChange={event => {
                          const { checked } = event.currentTarget;
                          setSelectedIds(previous => {
                            const next = new Set(previous);
                            if (checked) next.add(job.id);
                            else next.delete(job.id);
                            return next;
                          });
                          setAutoAcceptFuture(false);
                        }}
                        aria-label={`选择 ${job.title}`}
                      />
                      <span className="search-review-candidate-content">
                        <a href={job.url} target="_blank" rel="noreferrer">
                          {job.title} · {job.salaryText}
                        </a>
                        <span>
                          {job.company}
                          {job.city ? ` · ${job.city}` : ''}
                        </span>
                        <small>
                          岗位 ID：{job.externalId} ·{' '}
                          {job.recommendationReason ??
                            (job.recommended
                              ? '符合系统列表初筛'
                              : '未通过系统列表初筛')}
                        </small>
                      </span>
                    </label>
                  </li>
                ))}
              </ul>
              <label className="search-review-auto-accept">
                <input
                  type="checkbox"
                  checked={autoAcceptFuture}
                  disabled={busy || choice !== 'keep' || !canTrustRecommendation}
                  onChange={event => setAutoAcceptFuture(event.currentTarget.checked)}
                />
                <span>
                  本批系统筛选结果全对；本任务后续批次按此规则自动处理
                  {!matchesRecommendation ? (
                    <small>当前选择与系统建议不同，后续批次仍需逐批核对</small>
                  ) : recommendedIds.size === 0 ? (
                    <small>本批没有系统推荐项，需继续逐批核对</small>
                  ) : null}
                  {choice !== 'keep' &&
                  recommendedIds.size > 0 &&
                  matchesRecommendation ? (
                    <small>选择“保留”并确认后，才能启用此选项</small>
                  ) : null}
                </span>
              </label>
              <div
                className="search-review-options"
                role="radiogroup"
                aria-label="本批列表项如何处理"
              >
                {[
                  { value: 'keep', label: `保留勾选的 ${selectedCount} 个，继续读 JD` },
                  { value: 'skip', label: '跳过本批，继续搜索' },
                  { value: 'pause', label: '先暂停，稍后确认' },
                ].map((option, index) => {
                  const selected = choice === option.value;
                  return (
                    <div
                      key={option.value}
                      className="search-review-option-row"
                      data-selected={selected || undefined}
                      data-interactive={!busy || undefined}
                    >
                      <button
                        type="button"
                        className="search-review-option"
                        role="radio"
                        aria-checked={selected}
                        tabIndex={selected || (!choice && index === 0) ? 0 : -1}
                        disabled={busy}
                        onClick={() => setChoice(option.value)}
                        onKeyDown={event => {
                          if (
                            ![
                              'ArrowDown',
                              'ArrowRight',
                              'ArrowUp',
                              'ArrowLeft',
                            ].includes(event.key)
                          )
                            return;
                          event.preventDefault();
                          const options = Array.from(
                            event.currentTarget.parentElement?.parentElement?.querySelectorAll<HTMLButtonElement>(
                              '[role="radio"]',
                            ) ?? [],
                          );
                          const direction =
                            event.key === 'ArrowDown' || event.key === 'ArrowRight'
                              ? 1
                              : -1;
                          const next =
                            (options.indexOf(event.currentTarget) +
                              direction +
                              options.length) %
                            options.length;
                          options[next]?.focus();
                          setChoice(
                            [{ value: 'keep' }, { value: 'skip' }, { value: 'pause' }][
                              next
                            ]?.value ?? '',
                          );
                        }}
                      >
                        <span className="search-review-option-index" aria-hidden="true">
                          {index + 1}
                        </span>
                        <span className="search-review-option-label">
                          {option.label}
                        </span>
                      </button>
                    </div>
                  );
                })}
              </div>
            </div>
            <footer className="search-review-footer">
              <button
                type="button"
                className="search-review-wait-button"
                disabled={busy}
                onClick={() => setOpen(false)}
              >
                收起，先看对话
              </button>
              <button
                type="button"
                className="search-review-confirm-button"
                disabled={busy || !choice}
                onClick={() => void submit()}
              >
                {busy ? '正在提交…' : '确认选择'}
                {busy
                  ? ''
                  : choice === 'keep' && autoAcceptFuture
                    ? '并自动处理后续'
                    : ''}
              </button>
            </footer>
          </>
        ) : null}
      </section>
    </div>
  );
}
