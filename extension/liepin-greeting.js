async ({ text, title, company }) => {
  const visible = (node) =>
    node &&
    node.getClientRects().length &&
    getComputedStyle(node).visibility !== "hidden" &&
    getComputedStyle(node).display !== "none";
  const clean = (value) => (value || "").replace(/\s+/g, " ").trim();
  const exact = (value) => clean(value) === clean(text);
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const verification = /访问受限|安全验证|访问异常|账号异常|验证码/;
  const notices = [
    ...document.querySelectorAll(
      '[role="alert"], [role="dialog"], .toast, .toast-message',
    ),
  ]
    .filter(visible)
    .map((node) => node.innerText || node.textContent || "")
    .join(" ");
  if (verification.test(document.title + " " + notices)) {
    return {
      ok: false,
      uncertain: false,
      code: "VERIFICATION_REQUIRED",
      message: "猎聘页面要求验证，请处理后再继续",
    };
  }

  const chatContainer = (node) =>
    /chat|im-|message|conversation|dialog/i.test(
      [
        node.getAttribute("class"),
        node.getAttribute("data-selector"),
        node.getAttribute("data-testid"),
      ].join(" "),
    ) || node.getAttribute("role") === "dialog";
  const sendControls = (root) => [
    ...new Set(
      [
        ...root.querySelectorAll(
          'button, a, [role="button"], [data-selector], [class*="send"]',
        ),
      ]
        .filter(visible)
        .map((node) => node.closest('button, a, [role="button"]') || node)
        .filter((node) => {
          const labels = [
            node.innerText || node.textContent,
            node.getAttribute("aria-label"),
            node.getAttribute("title"),
          ].map(clean);
          const identity = [
            node.getAttribute("class"),
            node.getAttribute("data-selector"),
          ].join(" ");
          return (
            labels.some((label) =>
              /^(发送|发送消息|立即发送|send)(\b|\s|$)/i.test(label),
            ) || /send/i.test(identity)
          );
        }),
    ),
  ];
  const composer = () => {
    const candidates = [
      ...document.querySelectorAll(
        'textarea, input, [contenteditable="true"], [role="textbox"]',
      ),
    ]
      .filter(visible)
      .filter((node) => {
        const type = (node.getAttribute("type") || "").toLowerCase();
        const placeholder = clean(
          [
            node.getAttribute("placeholder"),
            node.getAttribute("aria-label"),
          ].join(" "),
        );
        return (
          ![
            "search",
            "password",
            "hidden",
            "checkbox",
            "radio",
            "button",
            "submit",
          ].includes(type) && !/搜索|职位|公司|城市|薪资/.test(placeholder)
        );
      })
      .sort(
        (a, b) =>
          Number(b.tagName === "TEXTAREA" || b.isContentEditable) -
          Number(a.tagName === "TEXTAREA" || a.isContentEditable),
      );
    for (const input of candidates) {
      let scope = input.parentElement;
      let fallback = null;
      for (
        let depth = 0;
        scope && depth < 12;
        depth++, scope = scope.parentElement
      ) {
        if (chatContainer(scope)) return { input, scope };
        if (!sendControls(scope).length) continue;
        const placeholder = clean(
          [
            input.getAttribute("placeholder"),
            input.getAttribute("aria-label"),
          ].join(" "),
        );
        if (
          !fallback &&
          (input.tagName === "TEXTAREA" ||
            input.isContentEditable ||
            /消息|沟通|打招呼|回复|输入/.test(placeholder))
        )
          fallback = scope;
      }
      if (fallback) return { input, scope: fallback };
    }
    return null;
  };
  const waitForComposer = async (timeout) => {
    for (let attempt = 0; attempt < timeout / 250; attempt++) {
      const found = composer();
      if (found) return found;
      await wait(250);
    }
    return composer();
  };
  const contactEntry = [
    ...document.querySelectorAll(
      '[data-selector="chat-chat"], .btn-chat, .btn-main, button, a, [role="button"]',
    ),
  ]
    .filter(visible)
    .find((node) =>
      /聊一聊|继续聊|立即沟通|发消息/.test(
        clean(node.innerText || node.textContent),
      ),
    );

  let chat = composer();
  if (!chat && contactEntry) {
    contactEntry.click();
    chat = await waitForComposer(10000);
  }
  if (!chat) {
    return {
      ok: false,
      uncertain: false,
      code: "LIEPIN_CHAT_NOT_READY",
      message: `未找到「${company} · ${title}」的聊天输入框`,
    };
  }

  const messageNodes = () =>
    [
      ...chat.scope.querySelectorAll(
        '[class*="message"], [data-selector*="message"], [data-testid*="message"]',
      ),
    ].filter(visible);
  if (
    messageNodes().some((node) => exact(node.innerText || node.textContent))
  ) {
    return {
      ok: true,
      status: "already_sent",
      message: "猎聘聊天中已存在相同招呼",
    };
  }

  const input = chat.input;
  input.focus();
  if (input.isContentEditable || input.getAttribute("role") === "textbox") {
    document.execCommand("selectAll");
    document.execCommand("insertText", false, text);
    if (!input.isContentEditable) input.textContent = text;
    input.dispatchEvent(
      new InputEvent("input", {
        bubbles: true,
        data: text,
        inputType: "insertText",
      }),
    );
  } else {
    const prototype =
      input instanceof HTMLTextAreaElement
        ? HTMLTextAreaElement.prototype
        : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(prototype, "value")?.set?.call(input, text);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }
  const attempts = sendControls(chat.scope).length ? 12 : 0;
  let send = sendControls(chat.scope).find(
    (node) => !node.disabled && node.getAttribute("aria-disabled") !== "true",
  );
  for (let attempt = 0; !send && attempt < attempts; attempt++) {
    await wait(250);
    send = sendControls(chat.scope).find(
      (node) => !node.disabled && node.getAttribute("aria-disabled") !== "true",
    );
  }
  if (!send) {
    return {
      ok: false,
      uncertain: false,
      code: "LIEPIN_SEND_NOT_READY",
      message: "猎聘聊天发送按钮尚未就绪",
    };
  }
  send.click();
  for (let attempt = 0; attempt < 20; attempt++) {
    if (
      messageNodes().some((node) => exact(node.innerText || node.textContent))
    ) {
      return { ok: true, status: "sent", message: "猎聘招呼已发送" };
    }
    await wait(250);
  }
  return {
    ok: false,
    uncertain: true,
    code: "LIEPIN_DELIVERY_UNCERTAIN",
    message: "已点击发送，但猎聘未显示可核实的消息记录",
  };
};
