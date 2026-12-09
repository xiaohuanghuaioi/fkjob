import { readFileSync } from 'node:fs';

import { Window } from 'happy-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

const source = readFileSync(
  new URL('../../extension/liepin-greeting.js', import.meta.url),
  'utf8',
)
  .trim()
  .replace(/;$/, '');
const payload = {
  text: '您好，我有相关项目经验，希望进一步沟通。',
  title: '全栈工程师',
  company: '测试公司',
};
const windows: Window[] = [];

function fixture(html: string) {
  const window = new Window({
    url: 'https://www.liepin.com/job/123.shtml',
    settings: { enableJavaScriptEvaluation: true },
  });
  windows.push(window);
  window.document.body.innerHTML = html;
  window.HTMLElement.prototype.getBoundingClientRect = function () {
    return new window.DOMRect(0, 0, 100, 24);
  };
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
  const execute = window.eval(`(${source})`) as (args: typeof payload) => Promise<{
    ok: boolean;
    uncertain?: boolean;
    code?: string;
    status?: string;
  }>;
  return { window, execute };
}

afterEach(async () => {
  await Promise.all(windows.splice(0).map(window => window.happyDOM.close()));
});

describe('Liepin greeting DOM adapter', () => {
  it('waits for the chat panel and finds an icon-only send button by aria label', async () => {
    const { window, execute } = fixture('<button class="btn-chat">聊一聊</button>');
    window.document.querySelector('button')?.addEventListener('click', () => {
      window.setTimeout(() => {
        window.document.body.insertAdjacentHTML(
          'beforeend',
          '<section class="chat-panel"><div class="message-list"></div><textarea placeholder="请输入消息"></textarea><button aria-label="发送消息" title="发送"><svg></svg></button></section>',
        );
        window.document
          .querySelector('[aria-label="发送消息"]')
          ?.addEventListener('click', () => {
            const list = window.document.querySelector('.message-list');
            if (!list) throw new Error('Message list fixture missing');
            list.textContent = payload.text;
          });
      }, 20);
    });

    const result = await execute(payload);

    expect(result).toMatchObject({ ok: true, status: 'sent' });
    expect(window.document.querySelector('textarea')?.value).toBe(payload.text);
  });

  it('does not click the contact button when no chat entry exists', async () => {
    const { execute } = fixture('<h1>职位详情</h1>');

    const result = await execute(payload);

    expect(result).toMatchObject({
      ok: false,
      uncertain: false,
      code: 'LIEPIN_CHAT_NOT_READY',
    });
  });

  it('returns a clear failure when the chat has no send control', async () => {
    const { execute } = fixture(
      '<section class="chat-panel"><textarea placeholder="请输入消息"></textarea></section>',
    );

    const result = await execute(payload);

    expect(result).toMatchObject({
      ok: false,
      uncertain: false,
      code: 'LIEPIN_SEND_NOT_READY',
    });
  });
});
