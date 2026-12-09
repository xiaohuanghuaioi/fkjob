import { readFileSync } from 'node:fs';

import { Window } from 'happy-dom';
import { expect, it } from 'vitest';

const source = readFileSync(
  new URL('../../extension/liepin.js', import.meta.url),
  'utf8',
);

function fixture(html: string) {
  const window = new Window({
    url: 'https://www.liepin.com/job/123.shtml',
    settings: { enableJavaScriptEvaluation: true },
  });
  window.document.body.innerHTML = html;
  Object.defineProperty(window.HTMLElement.prototype, 'getClientRects', {
    configurable: true,
    value(this: { closest: (selector: string) => unknown }) {
      return this.closest('[hidden]') ? [] : [{ width: 100, height: 20 }];
    },
  });
  return window;
}

it('identifies a closed original job instead of importing recommended jobs as its JD', async () => {
  const window = fixture(`
    <div>该职位已暂停招聘</div>
    <section class="love-job-container"><div class="job-card-pc-container">
      <a href="/job/456.shtml"><span class="job-name">AI 应用开发</span></a>
    </div></section>`);
  try {
    expect(window.eval(source)).toEqual({
      jobs: [],
      unavailable: { externalId: '123', reason: '该职位已暂停招聘' },
    });
  } finally {
    await window.happyDOM.close();
  }
});

it('ignores hidden closed notices when the original job detail is visible', async () => {
  const window = fixture(`
    <div hidden>该职位已暂停招聘</div>
    <div class="job-apply-content"><div class="name-box"><span class="name">AI应用工程师</span><span class="salary">25–40K</span></div></div>
    <div class="company-info-container"><div class="company-card"><span class="name">测试公司</span></div></div>
    <div class="job-intro-container"><dd>负责大模型应用开发和维护。</dd></div>`);
  try {
    expect(window.eval(source)).toMatchObject({
      jobs: [
        {
          externalId: '123',
          title: 'AI应用工程师',
          description: '负责大模型应用开发和维护。',
        },
      ],
    });
  } finally {
    await window.happyDOM.close();
  }
});
