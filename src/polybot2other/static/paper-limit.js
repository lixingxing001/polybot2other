(() => {
  const definitions = {
    split: {endpoint: "/api/split-r1/settings", currentLabel: "新市场当前使用 ", savedHint: "，从下一个首次观察的市场起生效。"},
    kelly: {endpoint: "/api/kelly-r1/settings", currentLabel: "新模拟单当前上限 ", savedHint: "，用于后续模拟下单。"},
    twap: {endpoint: "/api/twap-r2/settings", currentLabel: "已设开仓上限 ", savedHint: "，从 L1 下一次判断起生效。"},
  };
  const money = value => "$" + value.toFixed(2);

  function mount(prefix, visible) {
    const {endpoint, currentLabel, savedHint} = definitions[prefix];
    const byId = name => document.getElementById(prefix + "-limit-" + name);
    const limitForm = byId("form");
    if (!limitForm) return null;
    let limitRead = null, limitReadAt = 0, dirtyLimit = false, savingLimit = false;
    let unconfirmed = null;

    function showLimit(data, saved = false) {
      if (data.min_usd !== 0.01 || data.max_usd !== 100 || !Number.isFinite(data.limit_usd)
          || data.limit_usd < data.min_usd || data.limit_usd > data.max_usd) throw new Error("invalid limit");
      const input = byId("input");
      if (saved || (!dirtyLimit && document.activeElement !== input)) input.value = data.limit_usd.toFixed(2);
      byId("current").textContent = currentLabel + money(data.limit_usd);
      if (!saved && unconfirmed !== null) {
        const confirmed = unconfirmed === data.limit_usd && Number(input.value) === data.limit_usd;
        dirtyLimit = !confirmed;
        const feedback = byId("feedback");
        feedback.dataset.ok = String(confirmed);
        feedback.textContent = confirmed ? "服务器已确认额度 " + money(data.limit_usd) + "。"
          : "当前已设 " + money(data.limit_usd) + "，输入的修改尚未保存。";
        unconfirmed = null;
      }
    }

    async function readLimit() {
      if (savingLimit || limitRead || Date.now() - limitReadAt < 30000) return;
      const read = new AbortController();
      limitRead = read;
      const timeout = setTimeout(() => read.abort(), 4500);
      try {
        const response = await fetch(endpoint, {cache: "no-store", signal: read.signal});
        if (!response.ok) throw new Error("unavailable");
        const data = await response.json();
        if (limitRead !== read) return;
        showLimit(data);
        limitReadAt = Date.now();
      } catch {
        if (limitRead === read) {
          byId("current").textContent = "当前额度暂时无法核实";
          if (unconfirmed !== null) byId("feedback").textContent = "保存结果仍待确认，可稍后重试。";
        }
      } finally {
        clearTimeout(timeout);
        if (limitRead === read) limitRead = null;
      }
    }

    function cancelLimitRead() {
      limitRead?.abort();
      limitRead = null;
    }

    const input = byId("input"), feedback = byId("feedback"), save = byId("save");
    input.addEventListener("input", () => {
      dirtyLimit = true;
      feedback.removeAttribute("data-ok");
      feedback.textContent = "修改尚未保存";
    });
    limitForm.addEventListener("submit", async event => {
      event.preventDefault();
      if (!visible() || document.hidden || savingLimit) return;
      const value = Number(input.value);
      if (!/^\d+(?:\.\d{1,2})?$/.test(input.value) || value < 0.01 || value > 100) {
        feedback.dataset.ok = "false";
        feedback.textContent = "请输入 $0.01 到 $100.00 的金额，最多两位小数。";
        return;
      }
      cancelLimitRead();
      savingLimit = true;
      unconfirmed = null;
      save.disabled = input.disabled = true;
      feedback.removeAttribute("data-ok");
      feedback.textContent = "正在保存额度…";
      const write = new AbortController();
      const timeout = setTimeout(() => write.abort(), 5000);
      try {
        const response = await fetch(endpoint, {method: "POST", signal: write.signal,
          headers: {"Content-Type":"application/json", "X-EdgePulse-Control":"paper-limit"},
          body: JSON.stringify({limit_usd: value})});
        if (!response.ok) throw new Error("save failed");
        const data = await response.json();
        if (data.limit_usd !== value) throw new Error("unconfirmed");
        showLimit(data, true);
        dirtyLimit = false;
        limitReadAt = Date.now();
        feedback.dataset.ok = "true";
        feedback.textContent = "已保存 " + money(value) + savedHint;
      } catch {
        limitReadAt = 0;
        unconfirmed = value;
        feedback.dataset.ok = "false";
        feedback.textContent = "保存结果未确认，正在重新读取已设额度。";
      } finally {
        clearTimeout(timeout);
        savingLimit = save.disabled = input.disabled = false;
        if (visible() && !document.hidden) readLimit();
      }
    });

    return {
      refresh: readLimit,
      hide() { cancelLimitRead(); limitReadAt = 0; },
    };
  }

  window.PaperLimit = {mount};
})();
