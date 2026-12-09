import { readFileSync } from 'node:fs';

import { Window } from 'happy-dom';
import { describe, expect, it, vi } from 'vitest';
const source = readFileSync(
  new URL('../../extension/page.js', import.meta.url),
  'utf8',
);
type Result = {
  ok: boolean;
  code?: string;
  uncertain?: boolean;
  message?: string;
  data?: unknown;
  meta?: {
    stopReason: string;
    target: number;
    loads: number;
    loadActions?: number;
    duplicateCount?: number;
    repeatedScanCount?: number;
    steps?: {
      seq: number;
      at: string;
      action: string;
      phase: string;
      scrollTop: number;
      loadedNew?: boolean;
      newCards?: number;
    }[];
    cursor?: { url: string; scrollTop: number; staleLoads?: number };
  };
};
function fixture(html: string, url = 'https://www.zhipin.com/job_detail/test.html') {
  const window = new Window({
    url,
    settings: { enableJavaScriptEvaluation: true },
  });
  window.document.body.innerHTML = html;
  window.HTMLElement.prototype.getBoundingClientRect = function () {
    if (this.closest('[style="display:none"]')) return new window.DOMRect(0, 0, 0, 0);
    return new window.DOMRect(0, 0, 100, 20);
  };
  window.setTimeout = ((callback: () => void) => {
    queueMicrotask(callback);
    return 1;
  }) as unknown as typeof window.setTimeout;
  window.eval(source);
  const { execute } = (
    window as unknown as {
      FKJOBPage: {
        execute: (action: string, args: unknown) => Promise<Result>;
      };
    }
  ).FKJOBPage;
  return { window, execute };
}
describe('BOSS DOM adapter', () => {
  it('stops before scrolling when the user switches the operation tab into the background', async () => {
    const { window, execute } = fixture(`
      <div class="job-card-wrapper"><a class="job-name" href="/job_detail/old.html">前端工程师</a><span class="company-name">公司</span></div>`);
    const moved = vi.fn();
    let visibility = 'visible';
    Object.defineProperty(window.document, 'visibilityState', {
      get: () => visibility,
    });
    Object.defineProperty(window.document.documentElement, 'scrollTop', {
      get: () => 0,
      set: moved,
    });
    window.setTimeout = ((callback: () => void) => {
      visibility = 'hidden';
      queueMicrotask(callback);
      return 1;
    }) as unknown as typeof window.setTimeout;
    expect(
      await execute('search', {
        maxJobs: 30,
        allowEmpty: true,
        excludeIds: ['/job_detail/old.html'],
        _pacing: { scrollIntervalMs: 20000, waitVariationRatio: 0 },
      }),
    ).toMatchObject({ ok: false, code: 'PAGE_NOT_ACTIVE' });
    expect(moved).not.toHaveBeenCalled();
    await window.happyDOM.close();
  });
  it('rejects a different job detail after a manual navigation without returning its content', async () => {
    const { window, execute } = fixture(
      '<h1>另一个岗位</h1><div class="job-sec-text">其他岗位内容</div>',
      'https://www.zhipin.com/job_detail/other.html',
    );
    const result = await execute('detail', {
      url: 'https://www.zhipin.com/job_detail/expected.html',
    });
    expect(result).toMatchObject({ ok: false, code: 'PAGE_CHANGED' });
    expect(result.data).toBeUndefined();
    await window.happyDOM.close();
  });
  it('refuses background detail reads while leaving local account checks available', async () => {
    const { window, execute } = fixture(
      '<h1>前端工程师</h1><div class="job-sec-text">职位内容</div>',
    );
    Object.defineProperty(window.document, 'visibilityState', { value: 'hidden' });
    expect(await execute('detail', {})).toMatchObject({
      ok: false,
      code: 'PAGE_NOT_ACTIVE',
    });
    expect(await execute('session', {})).toMatchObject({ ok: true });
    await window.happyDOM.close();
  });
  it('reads loaded cards immediately without another paced page action', async () => {
    const { window, execute } = fixture(`
      <div class="job-card-wrapper"><a class="job-name" href="/job_detail/ready.html">前端工程师</a><span class="company-name">公司</span></div>`);
    const wait = vi.spyOn(window, 'setTimeout');
    const result = await execute('search', {
      maxJobs: 1,
      cursor: { scrollTop: 900 },
    });
    expect(result.data).toHaveLength(1);
    expect(wait).not.toHaveBeenCalled();
    expect(result.meta?.cursor?.scrollTop).toBe(0);
    await window.happyDOM.close();
  });
  it('restores a saved position with one paced action when the caller allows one load', async () => {
    const { window, execute } = fixture(`
      <div class="job-card-wrapper"><a class="job-name" href="/job_detail/old.html">前端工程师</a><span class="company-name">公司</span></div>`);
    const moved = vi.fn();
    Object.defineProperty(window.document.documentElement, 'scrollTop', {
      get: () => 0,
      set: moved,
    });
    const wait = vi.spyOn(window, 'setTimeout');
    const result = await execute('search', {
      maxJobs: 30,
      maxPages: 1,
      allowEmpty: true,
      cursor: { scrollTop: 30000 },
      excludeIds: ['/job_detail/old.html'],
    });
    expect(result.meta).toMatchObject({ loadActions: 1, stopReason: 'load_limit' });
    expect(moved).toHaveBeenCalledTimes(1);
    expect(wait).toHaveBeenCalled();
    await window.happyDOM.close();
  });
  it('counts unchanged scrolls as failed but keeps moving to reach a later batch of jobs', async () => {
    const { window, execute } = fixture(`
      <div class="job-card-wrapper"><a class="job-name" href="/job_detail/old.html">前端工程师</a><span class="company-name">公司</span></div>`);
    const root = window.document.documentElement;
    Object.defineProperty(root, 'clientHeight', { value: 600 });
    Object.defineProperty(root, 'scrollHeight', { value: 30000 });
    const steps: number[] = [];
    let top = 0;
    Object.defineProperty(root, 'scrollTop', {
      get: () => top,
      set: (value: number) => {
        steps.push(value - top);
        top = value;
        if (steps.length === 4) {
          window.document.body.insertAdjacentHTML(
            'beforeend',
            '<div class="job-card-wrapper"><a class="job-name" href="/job_detail/fresh.html">前端工程师</a><span class="company-name">公司</span></div>',
          );
        }
      },
    });
    const result = await execute('search', {
      maxJobs: 1,
      maxPages: 40,
      allowEmpty: true,
      excludeIds: ['/job_detail/old.html'],
      _pacing: { scrollIntervalMs: 20000, waitVariationRatio: 0 },
    });
    expect(result.meta).toMatchObject({
      loadActions: 4,
      failedLoads: 3,
      successfulLoads: 1,
      stopReason: 'target_reached',
    });
    expect(steps).toEqual(Array.from({ length: 4 }, () => 570));
    const receipts = result.meta?.steps ?? [];
    expect(receipts.map(step => step.seq)).toEqual(
      receipts.map((_, index) => index + 1),
    );
    expect(receipts[0]).toMatchObject({ action: 'read', phase: 'started' });
    expect(receipts.at(-1)).toMatchObject({ action: 'read', phase: 'completed' });
    expect(
      receipts.filter(step => step.action === 'scroll' && step.phase === 'completed'),
    ).toMatchObject([
      { scrollTop: 570, loadedNew: false, newCards: 0 },
      { scrollTop: 1140, loadedNew: false, newCards: 0 },
      { scrollTop: 1710, loadedNew: false, newCards: 0 },
      { scrollTop: 2280, loadedNew: true, newCards: 1 },
    ]);
    expect(receipts.every(step => Number.isFinite(Date.parse(step.at)))).toBe(true);
    expect(result.data).toEqual([
      expect.objectContaining({ externalId: '/job_detail/fresh.html' }),
    ]);
    await window.happyDOM.close();
  });
  it('reaches the end of already mounted cards in one paced scroll', async () => {
    const { window, execute } = fixture(`
      <div id="list" style="overflow-y:auto">
        <div class="job-card-wrapper"><a class="job-name" href="/job_detail/old.html">旧岗位</a></div>
      </div>`);
    const list = window.document.getElementById('list');
    const card = list?.querySelector('.job-card-wrapper');
    if (!list || !card) throw new Error('Scroll fixture missing');
    let top = 0;
    const moves: number[] = [];
    Object.defineProperties(list, {
      clientHeight: { value: 600 },
      scrollHeight: { value: 6000 },
      scrollTop: {
        get: () => top,
        set: (value: number) => {
          moves.push(value);
          top = value;
          if (top === 5400) {
            list.insertAdjacentHTML(
              'beforeend',
              '<div class="job-card-wrapper"><a class="job-name" href="/job_detail/fresh.html">新岗位</a></div>',
            );
          }
        },
      },
    });
    card.getBoundingClientRect = () => new window.DOMRect(0, 5800 - top, 100, 200);
    const wait = vi.spyOn(window, 'setTimeout');
    const result = await execute('search', {
      maxJobs: 1,
      excludeIds: ['/job_detail/old.html'],
      _pacing: { scrollIntervalMs: 20000, waitVariationRatio: 0 },
    });
    expect(moves).toEqual([5400]);
    expect(wait).toHaveBeenCalledWith(expect.any(Function), 20000);
    expect(result.meta).toMatchObject({ loadActions: 1, stopReason: 'target_reached' });
    expect(result.data).toEqual([
      expect.objectContaining({ externalId: '/job_detail/fresh.html' }),
    ]);
    await window.happyDOM.close();
  });
  it('restores a saved list position gradually after a paced wait and preserves progress', async () => {
    const { window, execute } = fixture(
      '<main id="jobs"></main>',
      'https://www.zhipin.com/web/geek/jobs?query=前端&city=101020100',
    );
    const delays: number[] = [];
    window.setTimeout = ((callback: () => void, delay = 0) => {
      delays.push(delay);
      queueMicrotask(callback);
      return 1;
    }) as unknown as typeof window.setTimeout;
    let top = 0;
    Object.defineProperty(window.document.documentElement, 'scrollTop', {
      get: () => top,
      set: (value: number) => {
        expect(delays.length).toBeGreaterThan(0);
        top = value;
        window.document
          .querySelector('#jobs')
          ?.insertAdjacentHTML(
            'beforeend',
            '<div class="job-card-wrapper"><a class="job-name" href="/job_detail/resumed.html">前端工程师</a><span class="company-name">公司</span></div>',
          );
      },
    });
    const result = await execute('search', {
      maxJobs: 1,
      cursor: { scrollTop: 2400 },
      _pacing: { scrollIntervalMs: 5000, waitVariationRatio: 0 },
    });
    expect(result.data).toEqual([
      expect.objectContaining({ externalId: '/job_detail/resumed.html' }),
    ]);
    expect(result.meta?.cursor).toMatchObject({
      url: 'https://www.zhipin.com/web/geek/jobs?query=%E5%89%8D%E7%AB%AF&city=101020100',
      scrollTop: Math.floor(window.innerHeight * 0.95),
    });
    expect(delays.every(delay => delay >= 5000)).toBe(true);
    await window.happyDOM.close();
  });
  it('continues to the next page after one empty scroll at the bottom across chunks', async () => {
    const { window, execute } = fixture(
      `
      <main id="jobs"><div class="job-card-wrapper"><a class="job-name" href="/job_detail/old.html">前端工程师</a><span class="company-name">公司</span></div></main>
      <button aria-label="下一页">下一页</button>`,
      'https://www.zhipin.com/web/geek/jobs?query=前端&city=101020100',
    );
    const next = window.document.querySelector('button');
    const clicked = vi.fn(() => {
      const jobs = window.document.querySelector('#jobs');
      if (jobs)
        jobs.innerHTML =
          '<div class="job-card-wrapper"><a class="job-name" href="/job_detail/new-page.html">前端工程师</a><span class="company-name">新公司</span></div>';
    });
    next?.addEventListener('click', clicked);
    const args = {
      maxJobs: 1,
      maxPages: 1,
      allowEmpty: true,
      excludeIds: ['/job_detail/old.html'],
      _pacing: { scrollIntervalMs: 5000, waitVariationRatio: 0 },
    };
    const first = await execute('search', args);
    const second = await execute('search', { ...args, cursor: first.meta?.cursor });
    expect(first.meta).toMatchObject({ stopReason: 'load_limit', failedLoads: 2 });
    expect(second.meta).toMatchObject({
      stopReason: 'target_reached',
      successfulLoads: 1,
    });
    expect(clicked).toHaveBeenCalledTimes(1);
    expect(second.data).toEqual([
      expect.objectContaining({ externalId: '/job_detail/new-page.html' }),
    ]);
    await window.happyDOM.close();
  });
  it('distinguishes an unchanging result path from an explicit empty search', async () => {
    const { window, execute } = fixture(
      '<div class="job-card-wrapper"><a class="job-name" href="/job_detail/old.html">前端工程师</a><span class="company-name">公司</span></div>',
    );
    const args = {
      maxJobs: 1,
      maxPages: 2,
      allowEmpty: true,
      excludeIds: ['/job_detail/old.html'],
      _pacing: {
        scrollIntervalMs: 5000,
        waitVariationRatio: 0,
        maxSearchLoadActions: 4,
      },
    };
    const first = await execute('search', args);
    const result = await execute('search', { ...args, cursor: first.meta?.cursor });
    expect(first.meta).toMatchObject({ stopReason: 'no_more_results', loadActions: 2 });
    expect(result.ok).toBe(true);
    expect(result.meta).toMatchObject({
      stopReason: 'no_more_results',
      loadActions: 2,
      endEvidence: 'bottom_retry_no_new',
    });
    expect(result.data).toEqual([]);
    const resumed = await execute('search', {
      ...args,
      cursor: { ...result.meta?.cursor, staleLoads: 0 },
    });
    expect(resumed.meta).toMatchObject({
      stopReason: 'no_more_results',
      loadActions: 2,
      endEvidence: 'bottom_retry_no_new',
    });
    await window.happyDOM.close();
  });
  it('keeps reading after two unchanged bottom loads until late jobs arrive', async () => {
    const { window, execute } = fixture(`
      <main id="jobs"><div class="job-card-wrapper"><a class="job-name" href="/job_detail/old.html">前端工程师</a></div></main>`);
    let steps = 0;
    Object.defineProperty(window.document.documentElement, 'scrollTop', {
      get: () => 0,
      set: () => {
        if (++steps === 4) {
          window.document
            .querySelector('#jobs')
            ?.insertAdjacentHTML(
              'beforeend',
              '<div class="job-card-wrapper"><a class="job-name" href="/job_detail/late.html">前端工程师</a></div>',
            );
        }
      },
    });
    const result = await execute('search', {
      maxJobs: 1,
      allowEmpty: true,
      excludeIds: ['/job_detail/old.html'],
    });
    expect(result.meta).toMatchObject({
      loadActions: 4,
      failedLoads: 3,
      stopReason: 'target_reached',
    });
    expect(result.data).toEqual([
      expect.objectContaining({ externalId: '/job_detail/late.html' }),
    ]);
    await window.happyDOM.close();
  });
  it('recognizes the explicit end of a populated BOSS results list', async () => {
    const { window, execute } = fixture(`
      <main class="job-list-box">
        <div class="job-card-wrapper"><a class="job-name" href="/job_detail/old.html">前端工程师</a></div>
        <div class="no-more">没有更多职位了</div>
      </main>`);
    const result = await execute('search', { maxJobs: 10, allowEmpty: true });
    expect(result.meta).toMatchObject({
      stopReason: 'no_more_results',
      loadActions: 0,
    });
    expect(result.data).toEqual([
      expect.objectContaining({ externalId: '/job_detail/old.html' }),
    ]);
    await window.happyDOM.close();
  });
  it('pauses a clamped viewport after three unchanged bottom checks without claiming exhaustion', async () => {
    const { window, execute } = fixture(`
      <div class="job-card-wrapper"><a class="job-name" href="/job_detail/old.html">AI应用工程师</a></div>`);
    const viewport = window.document.documentElement;
    const setTop = vi.fn();
    Object.defineProperties(viewport, {
      clientHeight: { value: 600 },
      scrollHeight: { value: 45000 },
      scrollTop: { get: () => 44400, set: setTop },
    });
    const result = await execute('search', {
      maxJobs: 10,
      maxPages: 20,
      allowEmpty: true,
      excludeIds: ['/job_detail/old.html'],
    });
    expect(setTop).toHaveBeenCalledTimes(3);
    expect(result.meta).toMatchObject({
      stopReason: 'no_more_results',
      loadActions: 2,
      endEvidence: 'bottom_retry_no_new',
    });
    expect(result.data).toEqual([]);
    await window.happyDOM.close();
  });
  it('persists the actual clamped position instead of an unreachable saved offset', async () => {
    const { window, execute } = fixture(
      '<div class="job-card-wrapper"><a class="job-name" href="/job_detail/old.html">前端工程师</a><span class="company-name">公司</span></div>',
    );
    let top = 0;
    Object.defineProperty(window.document.documentElement, 'scrollTop', {
      get: () => top,
      set: (value: number) => {
        top = Math.min(100, value);
      },
    });
    const result = await execute('search', {
      maxJobs: 1,
      maxPages: 2,
      allowEmpty: true,
      excludeIds: ['/job_detail/old.html'],
      cursor: { scrollTop: 2400 },
      _pacing: { scrollIntervalMs: 5000, waitVariationRatio: 0 },
    });
    expect(result.meta?.cursor?.scrollTop).toBe(100);
    await window.happyDOM.close();
  });
  it('reads modern nested cards with company labels, locations and rendered salary digits', async () => {
    const { window, execute } = fixture(`
      <div class="job-card-wrap"><li class="job-card-box">
        <div class="job-info"><div class="job-title clearfix">
          <a class="job-name" href="/job_detail/modern.html">全栈工程师</a>
          <span class="job-salary">\ue032\ue036-\ue033\ue036K·\ue032\ue034薪</span>
        </div><ul class="tag-list"><li>5-10年</li><li>本科</li></ul></div>
        <div class="job-card-footer"><a class="boss-info"><span class="boss-name">测试公司</span></a>
        <span class="company-location">上海·黄浦区·打浦桥</span></div>
      </li></div>`);
    const result = await execute('search', { maxJobs: 1, maxPages: 1 });
    expect(result.ok).toBe(true);
    expect(result.data).toEqual([
      expect.objectContaining({
        title: '全栈工程师',
        company: '测试公司',
        city: '上海·黄浦区·打浦桥',
        salaryText: '15-25K·13薪',
        recruiter: '',
        experience: '5-10年',
        education: '本科',
      }),
    ]);
    await window.happyDOM.close();
  });
  it('keeps classic company and recruiter fields distinct and deduplicates nested cards', async () => {
    const { window, execute } = fixture(`
      <div class="job-card-wrapper"><div class="job-card-box">
        <a class="job-name" href="/job_detail/classic.html">前端工程师</a>
        <span class="company-name">测试公司</span><span class="boss-name">测试招聘方</span>
        <span class="job-area">上海</span><span class="salary">22-30K</span>
      </div></div>`);
    const result = await execute('search', { maxJobs: 1, maxPages: 1 });
    expect(result.data).toEqual([
      expect.objectContaining({
        company: '测试公司',
        recruiter: '测试招聘方',
        city: '上海',
        salaryText: '22-30K',
      }),
    ]);
    await window.happyDOM.close();
  });
  it('reads exact detail company names and normalizes salary without swallowing company metadata', async () => {
    const { window, execute } = fixture(`
      <div class="job-name"><h1>前端工程师</h1><span class="salary">\ue033\ue033-\ue034\ue031K·\ue032\ue035薪</span></div>
      <div class="sider-company"><div class="company-info"><span class="name">测试公司</span><p>互联网 100-499人</p></div></div>
      <div class="job-sec-text">负责 React TypeScript 开发。</div>`);
    const result = await execute('detail', {});
    expect(result.data).toMatchObject({
      company: '测试公司',
      salaryText: '22-30K·14薪',
      description: '负责 React TypeScript 开发。',
    });
    await window.happyDOM.close();
  });
  it('replaces an already injected older adapter when the source is updated', async () => {
    const { window } = fixture('<main>已有页面</main>');
    window.eval("window.FKJOBPage = {version:'0.17'}");
    window.eval(source);
    expect(
      (window as unknown as { FKJOBPage: { version: string } }).FKJOBPage.version,
    ).toBe('0.33');
    await window.happyDOM.close();
  });
  it('uses the target company sidebar and ignores job titles and recommended companies', async () => {
    const { window, execute } = fixture(`
      <div class="job-banner"><h1>全栈开发工程师</h1><span class="text-desc text-city">上海</span></div>
      <div class="company-info"><div class="name">全栈开发工程师 18-23K</div></div>
      <div class="similar-job-company"><span class="company-name">其他公司</span></div>
      <div class="sider-company"><p>公司基本信息</p><div class="company-info">
        <a href="/gongsi/target.html"><img /></a><a href="/gongsi/target.html">目标公司</a>
      </div><p>500-999人</p></div>
      <div class="job-boss-info"><h2 class="name">测试招聘方</h2></div>
      <div class="job-sec-text">负责全栈应用开发。</div>`);
    const result = await execute('detail', {});
    expect(result.data).toMatchObject({
      company: '目标公司',
      title: '全栈开发工程师',
      city: '上海',
      recruiter: '测试招聘方',
    });
    window.document.querySelector('.sider-company')?.remove();
    expect((await execute('detail', {})).data).toMatchObject({ company: '' });
    await window.happyDOM.close();
  });
  it('requires account evidence and rejects logged-out public job pages', async () => {
    const { window, execute } = fixture(
      '<h1>上海前端岗位</h1><div class="user-nav"><a>登录/注册</a></div>',
    );
    expect((await execute('session', {})).data).toEqual({
      state: 'waiting_login',
    });
    window.document.body.innerHTML =
      '<div class="user-nav"><div class="nav-figure"><span>测试求职者</span></div></div>';
    expect((await execute('session', {})).data).toEqual({ state: 'connected' });
    window.document.body.innerHTML +=
      '<div class="verify-container">请完成安全验证</div>';
    expect((await execute('session', {})).data).toEqual({
      state: 'verification_required',
    });
    await window.happyDOM.close();
  });
  it('recognizes a dated access restriction before login and prevents every operation', async () => {
    const { window, execute } = fixture(`
      <h1>访问受限</h1><p>抱歉，您暂时无法访问此页面</p>
      <p>您的账户存在异常行为，已暂时被限制访问！</p>
      <p>将于 2026-11-19 14:40 恢复正常</p><p>请勿频繁提交刷新请求，耐心等待</p>
      <p>当前IP：2001:db8::1</p>
      <div class="user-nav"><a>登录/注册</a></div>`);
    expect((await execute('session', {})).data).toMatchObject({
      state: 'access_restricted',
      accessGuard: {
        code: 'BOSS_ACCESS_RESTRICTED',
        resumeAfter: '2026-11-19T14:40:00+08:00',
      },
    });
    for (const action of [
      'search',
      'detail',
      'greet',
      'greet_recheck',
      'messages',
      'resume',
    ]) {
      const result = await execute(action, {});
      expect(result).toMatchObject({
        ok: false,
        code: 'BOSS_ACCESS_RESTRICTED',
        uncertain: false,
      });
      expect(result.message).not.toContain('2001:db8');
    }
    await window.happyDOM.close();
  });
  it('does not confuse a quoted restriction in a JD with a platform error', async () => {
    const { window, execute } = fixture(`
      <h1>前端工程师</h1><div class="job-sec-text">开发访问受限提示页面，
      文案包括：您的账户存在异常行为，已暂时被限制访问，将于2026-11-19 14:40 恢复正常。</div>`);
    expect((await execute('session', {})).data).not.toHaveProperty('accessGuard');
    expect((await execute('detail', {})).ok).toBe(true);
    await window.happyDOM.close();
  });
  it('detects a restriction dialog over a logged-in job page', async () => {
    const { window, execute } = fixture(`
      <div class="user-nav"><div class="nav-figure">测试账号</div></div>
      <h1>前端工程师</h1><div class="job-sec-text">负责前端工程</div>
      <div role="dialog">访问受限，您的账号存在异常行为，已暂时被限制访问！请勿频繁提交刷新请求</div>`);
    expect((await execute('session', {})).data).toMatchObject({
      state: 'access_restricted',
      accessGuard: { code: 'BOSS_ACCESS_RESTRICTED' },
    });
    await window.happyDOM.close();
  });
  it('preserves the source paragraphs, blank lines and bullet items in a JD', async () => {
    const { window, execute } = fixture(`
      <h1>全栈工程师</h1><div class="job-sec-text">岗位职责<br>1. 开发业务系统。<br>2. 完成代码评审。<br><br>任职要求<br>• 熟悉 React。<br>• 熟悉 Python。</div>`);
    const result = await execute('detail', {});
    expect(result.data).toMatchObject({
      description:
        '岗位职责\n1. 开发业务系统。\n2. 完成代码评审。\n\n任职要求\n• 熟悉 React。\n• 熟悉 Python。',
    });
    await window.happyDOM.close();
  });
  it('reaches 150 unique jobs across resumable paced batches without burst loading', async () => {
    const { window, execute } = fixture('<main id="jobs"></main>');
    const root = window.document.documentElement;
    Object.defineProperty(window.document, 'scrollingElement', { value: root });
    let batch = 0;
    const append = () => {
      const html = Array.from({ length: 15 }, (_, i) => {
        const id = batch * 15 + i;
        return `<div class="job-card-wrapper"><a class="job-name" href="/job_detail/${id}.html">前端工程师</a><span class="company-name">公司${id}</span></div>`;
      }).join('');
      window.document.querySelector('#jobs')?.insertAdjacentHTML('beforeend', html);
      batch++;
    };
    append();
    Object.defineProperty(root, 'scrollTop', {
      get: () => 0,
      set: () => append(),
    });
    const ids = new Set<string>();
    for (let i = 0; i < 15 && ids.size < 150; i++) {
      const before = batch;
      const result = await execute('search', {
        maxJobs: 150 - ids.size,
        maxPages: 40,
        allowEmpty: true,
        excludeIds: [...ids],
      });
      expect(result.ok).toBe(true);
      expect(batch - before).toBeLessThanOrEqual(20);
      expect(result.meta?.loadActions).toBeLessThanOrEqual(20);
      for (const row of result.data as { externalId: string }[])
        ids.add(row.externalId);
    }
    expect(ids.size).toBe(150);
    expect(batch).toBe(10);
    await window.happyDOM.close();
  });
  it('keeps traversing newly loaded historical rows until a fresh job appears', async () => {
    const { window, execute } = fixture('<main id="jobs"></main>');
    const root = window.document.documentElement;
    Object.defineProperty(window.document, 'scrollingElement', { value: root });
    let index = 0;
    const append = () => {
      window.document
        .querySelector('#jobs')
        ?.insertAdjacentHTML(
          'beforeend',
          `<div class="job-card-wrapper"><a class="job-name" href="/job_detail/${index}.html">前端工程师</a><span class="company-name">公司${index}</span></div>`,
        );
      index++;
    };
    append();
    Object.defineProperty(root, 'scrollTop', {
      get: () => 0,
      set: () => append(),
    });
    let result: Result = { ok: false };
    for (let i = 0; i < 10; i++) {
      result = await execute('search', {
        maxJobs: 1,
        maxPages: 2,
        allowEmpty: true,
        excludeIds: Array.from(
          { length: 8 },
          (_, excludedIndex) => `/job_detail/${excludedIndex}.html`,
        ),
      });
      if ((result.data as unknown[]).length) break;
      expect(result.meta?.stopReason).toBe('load_limit');
    }
    expect(result.ok).toBe(true);
    expect(result.data).toEqual([
      expect.objectContaining({ externalId: '/job_detail/8.html' }),
    ]);
    expect(result.meta?.stopReason).toBe('target_reached');
    await window.happyDOM.close();
  });
  it('reports stalled loading without claiming source exhaustion and excludes existing jobs on resume', async () => {
    const { window, execute } = fixture(`
      <div class="job-card-wrapper"><a class="job-name" href="/job_detail/old.html">旧岗位</a><span class="company-name">公司A</span></div>
      <div class="job-card-wrapper"><a class="job-name" href="/job_detail/new.html">新岗位</a><span class="company-name">公司B</span></div>`);
    const args = {
      maxJobs: 150,
      maxPages: 12,
      excludeIds: ['/job_detail/old.html'],
    };
    await execute('search', args);
    await execute('search', args);
    const result = await execute('search', args);
    expect(result.data).toEqual([expect.objectContaining({ title: '新岗位' })]);
    expect(result.meta?.stopReason).toBe('no_more_results');
    // One excluded job remains one duplicate even after many DOM polls.
    expect(result.meta).toMatchObject({ duplicateCount: 1, uniqueObserved: 2 });
    expect(result.meta?.repeatedScanCount).toBeGreaterThan(1);
    await window.happyDOM.close();
  });
  it.each([0, 1])(
    'paces each search load with variation %s and yields resumable work before timeout',
    async ratio => {
      const { window, execute } = fixture(`
      <div id="jobs"><div class="job-card-wrapper"><a class="job-name" href="/job_detail/0.html">前端工程师</a><span class="company-name">公司0</span></div></div>`);
      let elapsed = 0;
      const delays: number[] = [];
      const random = vi.spyOn(window.Math, 'random').mockReturnValue(1);
      window.Date.now = () => elapsed;
      window.setTimeout = ((callback: () => void, delay = 0) => {
        delays.push(delay);
        elapsed += delay;
        queueMicrotask(callback);
        return 1;
      }) as unknown as typeof window.setTimeout;
      let index = 1;
      Object.defineProperty(window.document.documentElement, 'scrollTop', {
        get: () => 0,
        set: () => {
          window.document
            .querySelector('#jobs')
            ?.insertAdjacentHTML(
              'beforeend',
              `<div class="job-card-wrapper"><a class="job-name" href="/job_detail/${index}.html">前端工程师</a><span class="company-name">公司${index}</span></div>`,
            );
          index++;
        },
      });
      const first = await execute('search', {
        maxJobs: 150,
        maxPages: 40,
        allowEmpty: true,
        _pacing: { scrollIntervalMs: 5000, waitVariationRatio: ratio },
      });
      expect(first.ok).toBe(true);
      expect(first.meta).toMatchObject({ stopReason: 'load_limit', target: 150 });
      expect(elapsed).toBeLessThanOrEqual(305000);
      expect(delays.every(delay => delay === 5000 * (1 + ratio))).toBe(true);
      expect(delays).toHaveLength(20);
      const rows = first.data as { externalId: string }[];
      const second = await execute('search', {
        maxJobs: 150 - rows.length,
        maxPages: 40,
        allowEmpty: true,
        excludeIds: rows.map(row => row.externalId),
        _pacing: { scrollIntervalMs: 5000, waitVariationRatio: ratio },
      });
      expect(second.ok).toBe(true);
      expect(
        (second.data as { externalId: string }[]).some(row =>
          rows.some(prior => prior.externalId === row.externalId),
        ),
      ).toBe(false);
      random.mockRestore();
      await window.happyDOM.close();
    },
  );
  it('varies successive page waits while keeping every delay above its configured minimum', async () => {
    const { window, execute } = fixture(
      '<div class="job-card-wrapper"><a class="job-name" href="/job_detail/a.html">前端工程师</a><span class="company-name">公司</span></div>',
    );
    const delays: number[] = [];
    const random = vi
      .spyOn(window.Math, 'random')
      .mockReturnValue(0.5)
      .mockReturnValueOnce(0)
      .mockReturnValueOnce(1);
    window.setTimeout = ((callback: () => void, delay = 0) => {
      delays.push(delay);
      queueMicrotask(callback);
      return 1;
    }) as unknown as typeof window.setTimeout;
    const result = await execute('search', {
      maxJobs: 150,
      _pacing: { scrollIntervalMs: 5000, waitVariationRatio: 1 },
    });
    expect(result.ok).toBe(true);
    await execute('search', {
      maxJobs: 150,
      _pacing: { scrollIntervalMs: 5000, waitVariationRatio: 1 },
    });
    const actionDelays = delays.filter(delay => delay >= 5000);
    expect(actionDelays.slice(0, 2)).toEqual([5000, 10000]);
    expect(actionDelays.every(delay => delay >= 5000)).toBe(true);
    random.mockRestore();
    await window.happyDOM.close();
  });
  it('stops a paced search when restriction appears during its wait', async () => {
    const { window, execute } = fixture(
      '<div class="job-card-wrapper"><a class="job-name" href="/job_detail/a.html">前端工程师</a><span class="company-name">公司</span></div>',
    );
    let loads = 0;
    const moved = vi.fn();
    Object.defineProperty(window.document.documentElement, 'scrollTop', {
      get: () => 0,
      set: moved,
    });
    window.setTimeout = ((callback: () => void, delay = 0) => {
      if (delay === 5000) {
        loads++;
        window.document.body.innerHTML =
          '<h1>访问受限</h1><p>您的账户存在异常行为，已暂时被限制访问！将于 2099-11-19 14:40 恢复正常</p>';
      }
      queueMicrotask(callback);
      return 1;
    }) as unknown as typeof window.setTimeout;
    expect(
      await execute('search', {
        maxJobs: 150,
        _pacing: { scrollIntervalMs: 5000, waitVariationRatio: 0 },
      }),
    ).toMatchObject({ ok: false, code: 'BOSS_ACCESS_RESTRICTED' });
    expect(loads).toBe(1);
    expect(moved).not.toHaveBeenCalled();
    await window.happyDOM.close();
  });
  it.each(['操作过于频繁，请稍后再试', '请求太频繁', '请降低访问频率'])(
    'stops on the platform rate warning %s before another page action',
    async notice => {
      const { window, execute } = fixture(`<div role="alert">${notice}</div>`);
      const wait = vi.spyOn(window, 'setTimeout');
      expect(await execute('search', { maxJobs: 30 })).toMatchObject({
        ok: false,
        code: 'VERIFICATION_REQUIRED',
      });
      expect(wait).not.toHaveBeenCalled();
      await window.happyDOM.close();
    },
  );
  it('does not infer login from resume links outside BOSS', async () => {
    const { window, execute } = fixture(
      '<a href="/web/geek/resume">我的简历</a>',
      'https://other.example/',
    );
    expect((await execute('session', {})).data).toEqual({ state: 'loading' });
    await window.happyDOM.close();
  });
  it('continues a later batch in the same search page without returning old rows', async () => {
    const { window, execute } = fixture(`
      <div class="job-card-wrapper"><a class="job-name" href="/job_detail/a.html">前端A</a><span class="company-name">公司A</span></div>
      <div class="job-card-wrapper"><a class="job-name" href="/job_detail/b.html">前端B</a><span class="company-name">公司B</span></div>`);
    const first = await execute('search', { maxJobs: 1, allowEmpty: true });
    const second = await execute('search', {
      maxJobs: 1,
      allowEmpty: true,
      excludeIds: ['/job_detail/a.html'],
    });
    expect(first.data).toEqual([expect.objectContaining({ title: '前端A' })]);
    expect(second.data).toEqual([expect.objectContaining({ title: '前端B' })]);
    await window.happyDOM.close();
  });
  it('finishes an exhausted batch of historical jobs so another group can run', async () => {
    const { window, execute } = fixture(`
      <div class="job-card-wrapper"><a class="job-name" href="/job_detail/old.html">历史岗位</a><span class="company-name">公司A</span></div>`);
    const args = {
      maxJobs: 10,
      allowEmpty: true,
      excludeIds: ['/job_detail/old.html'],
    };
    await execute('search', args);
    await execute('search', args);
    const result = await execute('search', args);
    expect(result.ok).toBe(true);
    expect(result.data).toEqual([]);
    expect(result.meta?.stopReason).toBe('no_more_results');
    await window.happyDOM.close();
  });
  it.each([
    '暂无相关职位',
    '没有找到相关职位',
    '暂时没有符合条件的岗位',
    '未找到相关职位',
  ])('recognizes an empty search: %s', async message => {
    const empty = fixture(`<main>${message}</main>`);
    expect(await empty.execute('search_empty', {})).toMatchObject({
      ok: true,
      data: true,
    });
    const result = await empty.execute('search', {
      maxJobs: 10,
      allowEmpty: true,
    });
    expect(result.ok).toBe(true);
    expect(result.meta?.stopReason).toBe('no_more_results');
    await empty.window.happyDOM.close();
  });
  it('keeps an unrecognized search page as a read failure', async () => {
    const broken = fixture('<main>页面内容无法识别</main>');
    expect(await broken.execute('search_empty', {})).toMatchObject({
      ok: true,
      data: false,
    });
    expect((await broken.execute('search', { maxJobs: 10, allowEmpty: true })).ok).toBe(
      false,
    );
    await broken.window.happyDOM.close();
  });
  it('keeps authenticated homepage evidence despite hidden login forms and fallback links', async () => {
    const { window, execute } = fixture(`
      <div class="user-nav"><li class="nav-figure"><img src="avatar.png" /></li><a>登录/注册</a></div>
      <div style="display:none"><div class="sign-form">扫码 手机号 验证码</div></div>`);
    expect((await execute('session', {})).data).toEqual({ state: 'connected' });
    window.document.body.innerHTML = '<main>加载中</main>';
    expect((await execute('session', {})).data).toEqual({ state: 'loading' });
    await window.happyDOM.close();
  });
  it('session probes cannot erase the uncertainty of an ongoing communication click', async () => {
    const { window, execute } = fixture(
      '<div class="job-name"><h1>前端工程师</h1></div><div class="company-name">测试公司</div><div class="job-boss-info"><div class="name">测试招聘方</div></div><button>立即沟通</button>',
    );
    let probe: Promise<Result> | undefined;
    window.document.querySelector('button')?.addEventListener('click', () => {
      probe = execute('session', {});
    });
    const result = await execute('greet', {
      title: '前端工程师',
      company: '测试公司',
      text: '您好',
    });
    expect(probe).toBeDefined();
    await probe;
    expect(result.uncertain).toBe(true);
    await window.happyDOM.close();
  });
  it('stops on verification before causing a side effect', async () => {
    const { window, execute } = fixture('<p>请完成安全验证</p>');
    const result = await execute('greet', {});
    expect(result.ok).toBe(false);
    expect(result.uncertain).toBe(false);
    await window.happyDOM.close();
  });
  it('marks an unconfirmed communication click as uncertain', async () => {
    const { window, execute } = fixture(
      '<div class="job-name"><h1>前端工程师</h1></div><div class="company-name">测试公司</div><div class="job-boss-info"><div class="name">测试招聘方</div></div><button>立即沟通</button>',
    );
    const result = await execute('greet', {
      title: '前端工程师',
      company: '测试公司',
      text: '您好',
    });
    expect(result.ok).toBe(false);
    expect(result.uncertain).toBe(true);
    await window.happyDOM.close();
  });
  it('rejects a mismatched company before clicking', async () => {
    const { window, execute } = fixture(
      '<div class="job-name"><h1>前端工程师</h1></div><div class="company-name">其他公司</div><button>立即沟通</button>',
    );
    const result = await execute('greet', {
      title: '前端工程师',
      company: '测试公司',
      text: '您好',
    });
    expect(result.ok).toBe(false);
    expect(result.uncertain).toBe(false);
    await window.happyDOM.close();
  });
});

function required<T>(value: T | null): T {
  if (value === null) throw new Error('Missing fixture element');
  return value;
}

const popupArgs = {
  url: 'https://www.zhipin.com/job_detail/test.html',
  title: 'AI应用前端开发工程师',
  company: '目标公司',
  text: '您好，我负责前端架构与 AI 应用开发。\n期待交流。',
};
const popupDetail = `<div class="job-banner"><h1>${popupArgs.title}</h1></div>
  <div class="sider-company"><div class="company-info"><a href="/gongsi/target.html">目标公司</a></div></div>
  <div class="job-boss-info"><h2 class="name">测试招聘方<i></i><span class="boss-active-time">2周内活跃</span></h2></div>`;
function popupHtml(company = '目标公司', recruiter = '测试招聘方') {
  return `<div class="dialog-wrap startchat-dialog"><div class="dialog-container">
    <div class="dialog-title"><div class="startchat-title"><div class="boss-info">
      <div class="name">${recruiter}</div><div class="position">${company}·HR总监</div>
    </div></div></div><div class="startchat-content"><div class="left">
      <div class="message"><ul class="message-list"></ul></div>
      <div class="edit-area"><textarea class="input-area"></textarea><div class="send-message disable">发送</div></div>
    </div></div></div></div>`;
}

describe('BOSS detail-page chat popup', () => {
  it('stops before send if an access restriction appears while the greeting is being filled', async () => {
    const { window, execute } = fixture(popupDetail + popupHtml());
    const input = required(window.document.querySelector('textarea'));
    const send = required(window.document.querySelector('.send-message'));
    let sends = 0;
    input.addEventListener('input', () => {
      send.classList.remove('disable');
      window.document.body.insertAdjacentHTML(
        'beforeend',
        '<div role="alert">访问受限，您的账户存在异常行为，已暂时被限制访问！请勿频繁提交刷新请求</div>',
      );
    });
    send.addEventListener('click', () => sends++);
    expect(await execute('greet_finish', popupArgs)).toMatchObject({
      ok: false,
      code: 'BOSS_ACCESS_RESTRICTED',
      uncertain: false,
    });
    expect(sends).toBe(0);
    await window.happyDOM.close();
  });
  it('opens the real popup, fills its textarea and waits for the platform success status', async () => {
    const { window, execute } = fixture(popupDetail + '<a>继续沟通</a>');
    let opens = 0;
    let sends = 0;
    let sentText = '';
    window.document.querySelector('a:not([href])')?.addEventListener('click', () => {
      opens++;
      window.document.body.insertAdjacentHTML('beforeend', popupHtml());
      const input = required(window.document.querySelector('textarea'));
      const send = required(window.document.querySelector('.send-message'));
      input.addEventListener('input', () => send.classList.remove('disable'));
      send.addEventListener('click', () => {
        sends++;
        sentText = input.value;
        const row = window.document.createElement('li');
        row.className = 'message-item';
        row.innerHTML =
          '<span class="status sending">发送中</span><p class="text"></p>';
        required(row.querySelector('.text')).textContent = sentText;
        required(window.document.querySelector('.message-list')).append(row);
        window.setTimeout(() => {
          required(row.querySelector('.status')).className = 'status success';
          required(row.querySelector('.status')).textContent = '已发送';
        });
      });
    });
    const result = await execute('greet', popupArgs);
    expect(result, JSON.stringify(result)).toMatchObject({ ok: true });
    expect(opens).toBe(1);
    expect(sends).toBe(1);
    expect(sentText).toBe(popupArgs.text);
    await window.happyDOM.close();
  });

  it('can inspect a popup without filling, clicking or resetting another action', async () => {
    const { window, execute } = fixture(popupDetail + popupHtml());
    let effects = 0;
    window.document.addEventListener('click', () => effects++);
    window.document.addEventListener('input', () => effects++);
    expect(await execute('greet_status', popupArgs)).toMatchObject({
      ok: true,
      data: {
        detailMatches: true,
        chatReady: true,
        sendControlPresent: true,
        draftPresent: false,
        alreadySent: false,
      },
    });
    expect(effects).toBe(0);
    await window.happyDOM.close();
  });

  it.each([
    ['other company', popupHtml('其他公司'), popupArgs],
    ['other recruiter', popupHtml('目标公司', '另一位招聘方'), popupArgs],
    [
      'other job URL',
      popupHtml(),
      { ...popupArgs, url: 'https://www.zhipin.com/job_detail/other.html' },
    ],
    ['company prefix', popupHtml(), { ...popupArgs, company: '目标' }],
    ['ambiguous popups', popupHtml() + popupHtml(), popupArgs],
  ])('does not fill or send to %s', async (_name, html, args) => {
    const { window, execute } = fixture(popupDetail + html);
    let effects = 0;
    window.document.addEventListener('click', () => effects++);
    window.document.addEventListener('input', () => effects++);
    expect(await execute('greet', args)).toMatchObject({
      ok: false,
      uncertain: false,
      code: 'CHAT_TARGET_MISMATCH',
    });
    expect(effects).toBe(0);
    await window.happyDOM.close();
  });

  it('preserves an existing user draft', async () => {
    const { window, execute } = fixture(popupDetail + popupHtml());
    const input = required(window.document.querySelector('textarea'));
    input.value = '用户未发出的草稿';
    expect(await execute('greet', popupArgs)).toMatchObject({
      ok: false,
      uncertain: false,
      code: 'CHAT_DRAFT_PRESENT',
    });
    expect(input.value).toBe('用户未发出的草稿');
    await window.happyDOM.close();
  });

  it.each(['sending', 'error'])(
    'does not treat a message with status %s as delivered',
    async status => {
      const { window, execute } = fixture(popupDetail + popupHtml());
      const input = required(window.document.querySelector('textarea'));
      const send = required(window.document.querySelector('.send-message'));
      input.addEventListener('input', () => send.classList.remove('disable'));
      send.addEventListener('click', () => {
        const row = window.document.createElement('li');
        row.className = 'message-item';
        row.innerHTML = `<span class="status ${status}"></span><p class="text"></p>`;
        required(row.querySelector('.text')).textContent = popupArgs.text;
        required(window.document.querySelector('.message-list')).append(row);
      });
      expect(await execute('greet', popupArgs)).toMatchObject({
        ok: false,
        uncertain: true,
      });
      await window.happyDOM.close();
    },
  );

  it('does not send a duplicate when the exact text has already succeeded', async () => {
    const { window, execute } = fixture(popupDetail + popupHtml());
    const row = window.document.createElement('li');
    row.className = 'message-item';
    row.innerHTML = '<span class="status success">已发送</span><p class="text"></p>';
    required(row.querySelector('.text')).textContent = popupArgs.text;
    required(window.document.querySelector('.message-list')).append(row);
    let effects = 0;
    window.document.addEventListener('click', () => effects++);
    window.document.addEventListener('input', () => effects++);
    const result = await execute('greet', popupArgs);
    expect(result, JSON.stringify(result)).toMatchObject({ ok: true });
    expect(effects).toBe(0);
    await window.happyDOM.close();
  });
});

const limitNotice =
  '<div class="dialog-wrap"><h3>您已达到沟通上限</h3><p>您今天已与150位BOSS沟通，休息一下，明天再来吧～</p></div>';

describe('BOSS daily communication limit', () => {
  it('reads a platform count and explicit remaining balance without treating the count as a limit', async () => {
    const { window, execute } = fixture(
      '<div role="dialog">您今天已与120位BOSS沟通，还可与30位BOSS沟通</div>',
    );
    window.eval('window._PAGE = {uid: "account-a"}');
    expect((await execute('session', {})).data).toMatchObject({
      communicationQuota: { used: 120, remaining: 30, accountId: 'account-a' },
    });
    expect((await execute('contact_limit', {})).data).toBeNull();
    expect((await execute('communication_quota', {})).data).toMatchObject({
      used: 120,
      remaining: 30,
    });
    await window.happyDOM.close();
  });

  it('preserves unknown platform fields and treats an explicit zero remaining as exhausted', async () => {
    const { window, execute } = fixture(
      '<div role="alert">您今天已与120位BOSS沟通，</div>',
    );
    expect((await execute('communication_quota', {})).data).toMatchObject({
      used: 120,
      remaining: null,
    });
    window.document.body.innerHTML = '<div role="alert">今日还可沟通0位BOSS</div>';
    expect((await execute('communication_quota', {})).data).toMatchObject({
      used: null,
      remaining: 0,
    });
    expect((await execute('contact_limit', {})).data).toMatchObject({
      code: 'BOSS_CONTACT_LIMIT',
    });
    await window.happyDOM.close();
  });

  it.each([
    '<div class="job-sec-text"><div role="alert">今天已与150位BOSS沟通，剩余0位</div></div>',
    '<ul class="im-list"><li role="alert">今天已与150位BOSS沟通，剩余0位</li></ul>',
    '<div style="display:none"><div role="alert">今天已与150位BOSS沟通，剩余0位</div></div>',
    '<div role="alert">今日剩余30次查看简历机会</div>',
    '<main>页面没有展示今日沟通额度</main>',
  ])(
    'does not invent platform quota from hidden, unrelated or message content',
    async html => {
      const { window, execute } = fixture(html);
      expect((await execute('communication_quota', {})).data).toBeNull();
      await window.happyDOM.close();
    },
  );

  it.each([
    '您今天已与120位BOSS沟通，',
    '您今天已与120位BOSS沟通，还可与30位BOSS沟通',
    '您今天已与150位BOSS沟通，',
  ])(
    'does not mistake a communication count for an exhausted quota: %s',
    async message => {
      const { window, execute } = fixture(
        popupDetail +
          `<button>立即沟通</button><div role="dialog"><h3>温馨提示</h3><p>${message}</p></div>`,
      );
      expect((await execute('contact_limit', {})).data).toBeNull();
      expect((await execute('session', {})).data).not.toHaveProperty('contactLimit');
      expect(await execute('greet_prepare', popupArgs)).toMatchObject({ ok: true });
      await window.happyDOM.close();
    },
  );

  it('retains the complete evidence when the platform explicitly blocks at 120', async () => {
    const message = '您已达到沟通上限。您今天已与120位BOSS沟通，请明天再试';
    const { window, execute } = fixture(`<div role="alert">${message}</div>`);
    expect(await execute('contact_limit', {})).toMatchObject({
      data: { code: 'BOSS_CONTACT_LIMIT', message },
    });
    await window.happyDOM.close();
  });

  it('recognizes the actual limit dialog without claiming logout or performing any write', async () => {
    const { window, execute } = fixture(popupDetail + limitNotice);
    const effects = { clicks: 0, inputs: 0 };
    window.document.addEventListener('click', () => effects.clicks++);
    window.document.addEventListener('input', () => effects.inputs++);
    expect(await execute('greet_prepare', popupArgs)).toMatchObject({
      ok: false,
      uncertain: false,
      code: 'BOSS_CONTACT_LIMIT',
      message: expect.stringContaining('您今天已与150位BOSS沟通') as unknown,
    });
    expect(await execute('contact_limit', {})).toMatchObject({
      data: { code: 'BOSS_CONTACT_LIMIT' },
    });
    expect((await execute('session', {})).data).toMatchObject({
      contactLimit: { code: 'BOSS_CONTACT_LIMIT' },
    });
    expect(effects).toEqual({ clicks: 0, inputs: 0 });
    await window.happyDOM.close();
  });

  it('stops immediately when clicking communicate produces the platform limit', async () => {
    const { window, execute } = fixture(popupDetail + '<button>立即沟通</button>');
    let clicks = 0;
    window.document.querySelector('button')?.addEventListener('click', () => {
      clicks++;
      window.document.body.insertAdjacentHTML('beforeend', limitNotice);
    });
    expect(await execute('greet', popupArgs)).toMatchObject({
      ok: false,
      uncertain: false,
      code: 'BOSS_CONTACT_LIMIT',
    });
    expect(clicks).toBe(1);
    await window.happyDOM.close();
  });

  it('keeps a custom send uncertain when a limit appears after send without a receipt', async () => {
    const { window, execute } = fixture(popupDetail + popupHtml());
    const input = required(window.document.querySelector('textarea'));
    const send = required(window.document.querySelector('.send-message'));
    input.addEventListener('input', () => send.classList.remove('disable'));
    send.addEventListener('click', () =>
      window.document.body.insertAdjacentHTML('beforeend', limitNotice),
    );
    expect(await execute('greet_finish', popupArgs)).toMatchObject({
      ok: false,
      uncertain: true,
      code: 'BOSS_CONTACT_LIMIT',
    });
    await window.happyDOM.close();
  });

  it.each([
    `<div style="display:none">${limitNotice}</div>`,
    `<div class="job-sec-text">${limitNotice}</div>`,
    `<ul class="im-list"><li>${limitNotice}</li></ul>`,
    '<div class="ui-toast">对方职位已下线，暂时无法发送消息</div>',
  ])(
    'does not infer a daily limit from hidden content, JDs, chat history or offline jobs',
    async html => {
      const { window, execute } = fixture(popupDetail + html);
      expect((await execute('contact_limit', {})).data).toBeNull();
      await window.happyDOM.close();
    },
  );

  it('uses the actual account count instead of hardcoding 150', async () => {
    const { window, execute } = fixture(
      '<div role="alert">您今天已与80位BOSS沟通，休息一下，明天再来吧～</div>',
    );
    expect(await execute('contact_limit', {})).toMatchObject({
      data: {
        code: 'BOSS_CONTACT_LIMIT',
        message: expect.stringContaining('80位') as unknown,
      },
    });
    await window.happyDOM.close();
  });
});

it('returns a stable current account id and refuses writes after account changes', async () => {
  const { window, execute } = fixture(
    popupDetail + '<div class="user-nav"><span class="user-name">测试</span></div>',
  );
  window.eval('window._PAGE = {uid: 12345678}');
  expect((await execute('session', {})).data).toMatchObject({
    state: 'connected',
    accountId: '12345678',
  });
  let effects = 0;
  window.document.addEventListener('click', () => effects++);
  window.document.addEventListener('input', () => effects++);
  expect(
    await execute('greet', { ...popupArgs, _accountId: 'old-account' }),
  ).toMatchObject({
    ok: false,
    uncertain: false,
    code: 'BOSS_ACCOUNT_CHANGED',
  });
  expect(effects).toBe(0);
  await window.happyDOM.close();
});

const chatArgs = {
  title: '前端工程师',
  company: '目标公司',
  recruiter: '张女士',
  text: '您好，我主导 React 前端。',
};
function fullChat(message: string, title = chatArgs.title) {
  return `<div class="user-list"><ul><li><div class="friend-content"><span class="name-box"><span class="name-text">张女士</span><span>目标公司</span></span></div></li></ul></div>
    <div class="chat-conversation"><div class="top-info-content">
      <div class="user-info"><div class="base-info"><div class="name-content"><span class="name-text">张女士</span></div><span>目标公司</span><span class="base-title">HR</span></div></div>
      <div class="chat-position-content"><span class="position-name">${title}</span></div></div>
      <ul class="im-list">${message}</ul><textarea></textarea><button class="send-message">发送</button></div>`;
}
function deliveredRow(state = 'delivery', role = 'item-myself') {
  return `<li class="message-item ${role}" data-mid="server-message-123"><div class="message-content"><div class="text"><i class="message-status status-${state}">送达</i><p><span class="text-content">${chatArgs.text}</span></p></div></div></li>`;
}
describe('BOSS full chat delivery receipts', () => {
  it('finds an older conversation when scrolling replaces the mounted history rows', async () => {
    const { window, execute } = fixture(
      fullChat(deliveredRow())
        .replace(
          '<div class="user-list">',
          '<div class="user-list"><div class="user-list-content">',
        )
        .replace('</ul></div>', '</ul></div></div>'),
      'https://www.zhipin.com/web/geek/chat',
    );
    const scroller = window.document.querySelector('.user-list-content');
    const list = scroller?.querySelector('ul');
    if (!scroller || !list) throw new Error('History fixture missing');
    const original = list.innerHTML;
    list.innerHTML = original.replace('张女士', '另一位招聘方');
    Object.defineProperties(scroller, {
      scrollHeight: { value: 1000 },
      clientHeight: { value: 100 },
    });
    scroller.addEventListener('scroll', () => {
      list.innerHTML =
        scroller.scrollTop > 0 ? original : original.replace('张女士', '另一位招聘方');
    });
    let sends = 0;
    window.document
      .querySelector('.send-message')
      ?.addEventListener('click', () => sends++);
    window.document.addEventListener('input', () => sends++);
    expect(await execute('greet_recheck', chatArgs)).toMatchObject({ ok: true });
    expect(scroller.scrollTop).toBeGreaterThan(0);
    expect(sends).toBe(0);
    await window.happyDOM.close();
  });
  it.each(['在线', '刚刚活跃', '3日内活跃', '2周内活跃'])(
    'rechecks a recorded recruiter with the activity suffix %s',
    async activity => {
      const { window, execute } = fixture(
        fullChat(deliveredRow()),
        'https://www.zhipin.com/web/geek/chat',
      );
      let sends = 0;
      window.document
        .querySelector('.send-message')
        ?.addEventListener('click', () => sends++);
      window.document.addEventListener('input', () => sends++);
      expect(
        await execute('greet_recheck', {
          ...chatArgs,
          recruiter: `${chatArgs.recruiter} ${activity}`,
        }),
      ).toMatchObject({ ok: true });
      expect(sends).toBe(0);
      await window.happyDOM.close();
    },
  );
  it('matches a recorded activity suffix while preserving exact job and recruiter ids', async () => {
    const { window, execute } = fixture(
      fullChat(deliveredRow()),
      'https://www.zhipin.com/web/geek/chat?id=recruiter-1&jobId=job-1',
    );
    const target = {
      ...chatArgs,
      recruiter: `${chatArgs.recruiter} 在线`,
      recruiterId: 'recruiter-1',
      jobId: 'job-1',
    };
    expect(
      await execute('greet_status', { ...chatArgs, _chatTarget: target }),
    ).toMatchObject({ data: { alreadySent: true } });
    expect(
      await execute('greet_status', {
        ...chatArgs,
        _chatTarget: { ...target, recruiterId: 'other-recruiter' },
      }),
    ).toMatchObject({ data: { alreadySent: false, chatReady: false } });
    await window.happyDOM.close();
  });
  it('extracts the nested body without the receipt label, and never resends it', async () => {
    const { window, execute } = fixture(
      fullChat(deliveredRow()),
      'https://www.zhipin.com/web/geek/chat',
    );
    let effects = 0;
    window.document.addEventListener('click', () => effects++);
    window.document.addEventListener('input', () => effects++);
    expect(await execute('greet_status', chatArgs)).toMatchObject({
      data: { alreadySent: true },
    });
    expect(await execute('greet_finish', chatArgs)).toMatchObject({ ok: true });
    expect(effects).toBe(0);
    const result = await execute('messages', {
      jobs: [{ id: 'job1', ...chatArgs }],
    });
    expect(result).toMatchObject({
      data: [
        {
          messages: [
            {
              role: 'candidate',
              text: chatArgs.text,
              id: 'server-message-123',
            },
          ],
        },
      ],
    });
    await window.happyDOM.close();
  });
  it.each(['delivery', 'read'])(
    'rechecks %s history without input or send events, even at the daily limit',
    async state => {
      const { window, execute } = fixture(
        fullChat(deliveredRow(state)),
        'https://www.zhipin.com/web/geek/chat',
      );
      let sends = 0;
      window.document
        .querySelector('.send-message')
        ?.addEventListener('click', () => sends++);
      window.document.addEventListener('input', () => sends++);
      window.document.body.insertAdjacentHTML(
        'beforeend',
        '<div role="dialog">您已达到沟通上限。您今天已与150位BOSS沟通，休息一下，明天再来吧～</div>',
      );
      expect(await execute('greet_recheck', chatArgs)).toMatchObject({
        ok: true,
        meta: {
          delivery: {
            messageId: 'server-message-123',
            status: state,
            recruiter: '张女士',
            title: chatArgs.title,
            company: chatArgs.company,
          },
        },
      });
      expect(sends).toBe(0);
      await window.happyDOM.close();
    },
  );
  it.each([
    ['incoming', deliveredRow('delivery', 'item-friend'), chatArgs],
    ['pending', deliveredRow('loading'), chatArgs],
    ['failed', deliveredRow('error'), chatArgs],
    [
      'conflicting error',
      deliveredRow().replace('</p>', '</p><i class="status-error"></i>'),
      chatArgs,
    ],
    ['wrong content', deliveredRow().replace(chatArgs.text, '另一条招呼'), chatArgs],
    ['wrong job', deliveredRow(), { ...chatArgs, title: '其他岗位' }],
    ['wrong recruiter', deliveredRow(), { ...chatArgs, recruiter: '李女士' }],
    ['wrong company', deliveredRow(), { ...chatArgs, company: '其他公司' }],
    [
      'no server message id',
      deliveredRow().replace('data-mid="server-message-123"', ''),
      chatArgs,
    ],
  ])('keeps %s uncertain', async (_case, row, args) => {
    const { window, execute } = fixture(
      fullChat(row),
      'https://www.zhipin.com/web/geek/chat',
    );
    expect(await execute('greet_recheck', args)).toMatchObject({ ok: false });
    await window.happyDOM.close();
  });
  it('recognizes a newly sent full-chat message exactly once', async () => {
    const { window, execute } = fixture(
      fullChat(''),
      'https://www.zhipin.com/web/geek/chat',
    );
    let sends = 0;
    window.document.querySelector('.send-message')?.addEventListener('click', () => {
      sends++;
      window.document
        .querySelector('.im-list')
        ?.insertAdjacentHTML('beforeend', deliveredRow());
    });
    expect(await execute('greet_finish', chatArgs)).toMatchObject({
      ok: true,
      meta: { delivery: { status: 'delivery' } },
    });
    expect(sends).toBe(1);
    await window.happyDOM.close();
  });
});

it('reads an HR conversation by company and recruiter even when the sidebar omits the job title', async () => {
  const { window, execute } = fixture(
    fullChat(deliveredRow(), '其他岗位'),
    'https://www.zhipin.com/web/geek/chat',
  );
  const row = window.document.querySelector('.friend-content');
  const position = window.document.querySelector('.position-name');
  const messages = window.document.querySelector('.im-list');
  const send = window.document.querySelector('.send-message');
  if (!row || !position || !messages || !send) throw new Error('Chat fixture missing');
  row.addEventListener('click', () => {
    position.textContent = chatArgs.title;
    messages.innerHTML =
      '<li class="item-friend" data-mid="hr-request"><span class="text-content">方便发份简历吗？</span></li>';
  });
  let sends = 0;
  send.addEventListener('click', () => sends++);
  const result = await execute('messages', { jobs: [{ id: 'job1', ...chatArgs }] });
  expect(result).toMatchObject({
    ok: true,
    data: [
      { jobId: 'job1', messages: [{ role: 'recruiter', text: '方便发份简历吗？' }] },
    ],
    meta: { checked: 1, skipped: [] },
  });
  expect(sends).toBe(0);
  await window.happyDOM.close();
});

it('reports ambiguous recruiter identities as unchecked rather than attaching the wrong reply', async () => {
  const { window, execute } = fixture(
    fullChat(
      '<li class="item-friend"><span class="text-content">不合适</span></li>',
      '其他岗位',
    ),
    'https://www.zhipin.com/web/geek/chat',
  );
  const entry = window.document.querySelector('.user-list li');
  if (!entry?.parentElement) throw new Error('Recruiter list fixture missing');
  entry.parentElement.append(entry.cloneNode(true));
  const result = await execute('messages', { jobs: [{ id: 'job1', ...chatArgs }] });
  expect(result).toMatchObject({
    ok: false,
    code: 'CHAT_HISTORY_UNAVAILABLE',
    meta: {
      checked: 0,
      skipped: [{ jobId: 'job1', reason: '同名招聘方不唯一，未读取' }],
    },
  });
  await window.happyDOM.close();
});

it('ignores platform analysis cards and strips activity labels when matching HR names', async () => {
  const { window, execute } = fixture(
    fullChat(
      '<li class="item-friend" data-mid="system"><span class="text-content">你与该职位竞争者PK情况 查看详细分析</span></li><li class="item-friend" data-mid="actual"><span class="text-content">目前不合适</span></li>',
    ),
    'https://www.zhipin.com/web/geek/chat',
  );
  const result = await execute('messages', {
    jobs: [{ id: 'job1', ...chatArgs, recruiter: '张女士 刚刚活跃' }],
  });
  expect(result).toMatchObject({
    ok: true,
    data: [{ messages: [{ id: 'actual', role: 'recruiter', text: '目前不合适' }] }],
  });
  await window.happyDOM.close();
});
