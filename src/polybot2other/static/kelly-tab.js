(() => {
  "use strict";
  const host = document.getElementById("kelly-content");
  const connection = document.getElementById("kelly-connection");
  const displayTags = new Set((
    "section article div p span h2 h3 b strong small br dl dt dd code " +
    "table thead tbody tr th td ul li details summary pre"
  ).split(" "));
  let active = false;
  let timer;
  let pending;
  let content;
  let lastMarkup;

  function initView() {
    const root = host.attachShadow({ mode: "open" });
    const styles = document.createElement("link");
    styles.rel = "stylesheet";
    styles.href = "/static/kelly-tab.css?v=1";
    content = document.createElement("div");
    root.append(styles, content);
  }

  // Keep the runner's exact figures and labels. Never import scripts, handlers,
  // URLs, custom elements or form controls into the wallet dashboard.
  function copyDisplayNodes(source, target) {
    for (const node of source.childNodes) {
      if (node.nodeType === Node.TEXT_NODE) {
        target.append(node.textContent);
      } else if (node.namespaceURI === "http://www.w3.org/1999/xhtml" && displayTags.has(node.localName)) {
        const element = document.createElement(node.localName);
        for (const name of ["class", "role", "aria-label", "tabindex", "scope", "colspan"]) {
          if (node.hasAttribute(name)) element.setAttribute(name, node.getAttribute(name));
        }
        copyDisplayNodes(node, element);
        target.append(element);
      }
    }
  }

  function render(markup) {
    if (markup === lastMarkup) return;
    const template = document.createElement("template");
    template.innerHTML = markup;
    const next = document.createDocumentFragment();
    copyDisplayNodes(template.content, next);
    if (!next.querySelector(".overview") || !next.querySelector(".account-grid")) {
      throw new Error("incomplete Kelly view");
    }
    const scrollers = ".table-scroll, pre";
    const scrolls = [...content.querySelectorAll(scrollers)].map(el => [el.scrollLeft, el.scrollTop]);
    const detailsOpen = content.querySelector("details")?.open;
    const focusable = "summary, [tabindex]";
    const focusIndex = [...content.querySelectorAll(focusable)].indexOf(host.shadowRoot.activeElement);
    content.replaceChildren(next);
    const details = content.querySelector("details");
    if (details && detailsOpen) details.open = true;
    content.querySelectorAll(scrollers).forEach((el, index) => {
      if (scrolls[index]) el.scrollTo(...scrolls[index]);
    });
    if (focusIndex >= 0) content.querySelectorAll(focusable)[focusIndex]?.focus({ preventScroll: true });
    lastMarkup = markup;
  }

  async function refresh() {
    if (!active || document.hidden || pending) return;
    const request = new AbortController();
    pending = request;
    const timeout = setTimeout(() => request.abort(), 8000);
    try {
      const response = await fetch("/api/kelly-r1/view", { cache: "no-store", signal: request.signal });
      if (!response.ok) throw new Error("service unavailable");
      const { html } = await response.json();
      if (pending !== request) return;
      if (typeof html !== "string" || !html) throw new Error("missing Kelly view");
      render(html);
      connection.textContent = "只读连接正常 · 约每 5 秒刷新";
      connection.dataset.stale = "false";
    } catch {
      if (pending !== request) return;
      connection.textContent = lastMarkup ? "连接中断 · 显示上次快照，正在重试" : "暂时读不到凯利模拟盘，正在重试";
      connection.dataset.stale = "true";
    } finally {
      clearTimeout(timeout);
      if (pending === request) {
        pending = null;
        timer = setTimeout(refresh, 5000);
      }
    }
  }

  function syncVisibility() {
    clearTimeout(timer);
    pending?.abort();
    pending = null;
    if (active && !document.hidden) {
      if (!content) initView();
      refresh();
    }
  }
  document.addEventListener("visibilitychange", syncVisibility);
  window.KellyPaper = {
    setVisible(value) {
      if (active !== value) {
        active = value;
        syncVisibility();
      }
    },
  };
})();
