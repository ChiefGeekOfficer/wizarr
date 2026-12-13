// Shared by the dashboard's HTMX shell and direct settings URLs.
(() => {
  if (window.wizarrSettingsTabsBound) return;
  window.wizarrSettingsTabsBound = true;

  const tabs = () => document.getElementById("settings-tabs");
  const body = () => document.getElementById("tab-body");
  const buttons = () => Array.from(tabs().querySelectorAll("[data-section]"));
  const find = name => buttons().find(button => button.dataset.section === name);

  function select(button, remember) {
    for (const tab of buttons()) {
      tab.setAttribute("aria-pressed", String(tab === button));
    }
    if (!remember) return;
    const url = new URL(location.href);
    if (tabs().closest("#content")) {
      url.hash = "settings";
    } else {
      url.pathname = tabs().dataset.root;
      url.search = "";
    }
    const name = button.dataset.section;
    if (name === "general") url.searchParams.delete("tab");
    else url.searchParams.set("tab", name);
    history.replaceState(history.state, "", url);
    const outer = body().closest("#content");
    if (body().getBoundingClientRect().top < (outer?.getBoundingClientRect().top || 0)) {
      body().scrollIntoView({block: "start"});
    }
  }

  function changed(form) {
    if (form.dataset.modified) return true;
    return Array.from(form.elements).some(input => {
      if (["checkbox", "radio"].includes(input.type)) return input.checked !== input.defaultChecked;
      if (input.options) return Array.from(input.options).some(o => o.selected !== o.defaultSelected)
        && Array.from(input.options).some(o => o.defaultSelected);
      return ["INPUT", "TEXTAREA"].includes(input.tagName) && input.type !== "hidden"
        && input.value !== input.defaultValue;
    });
  }

  function dirty() {
    if (!body()) return false;
    const selector = body().querySelector("[data-panel]") ? "form[data-settings-form]" : "form[hx-post][hx-target='#tab-body']";
    return Array.from(body().querySelectorAll(selector)).some(changed);
  }

  window.addEventListener("beforeunload", event => {
    if (!dirty()) return;
    event.preventDefault();
    event.returnValue = true;
  });
  document.addEventListener("htmx:confirm", event => {
    const {target, elt} = event.detail;
    if (!tabs() || !target || ![body(), tabs().closest("#content")].includes(target)) return;
    if (elt.matches("form[data-settings-form]") || (elt.matches("form") && !elt.closest("[data-panel]"))) return;
    if (dirty() && !window.confirm(tabs().dataset.confirm)) event.preventDefault();
  });
  document.addEventListener("click", event => {
    const link = event.target.closest("#tab-body [data-switch]");
    if (link && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
      event.preventDefault();
      find(link.dataset.switch)?.click();
    }
  });
  document.addEventListener("htmx:beforeSwap", event => {
    const detail = event.detail;
    if (!tabs() || detail.target !== body() || detail.xhr.status !== 400) return;
    if (detail.xhr.getResponseHeader("X-Settings-Error") === "seerr") {
      detail.shouldSwap = false;
      detail.isError = false;
      const alert = body().querySelector("[data-save-error]");
      if (!alert) return;
      body().querySelectorAll("[data-panel] > .ps-stack > .ps-notice").forEach(el => el.remove());
      alert.textContent = detail.xhr.responseText;
      alert.hidden = false;
      alert.focus();
      alert.scrollIntoView({block: "center"});
      return;
    }
    if (detail.xhr.getResponseHeader("X-Settings-Panel")) {
      detail.shouldSwap = true;
      detail.isError = false;
    }
  });
  document.addEventListener("htmx:afterSwap", event => {
    if (!tabs() || event.detail.target !== body()) return;
    const source = event.detail.requestConfig?.elt;
    if (source?.matches("#settings-tabs [data-section]")) select(source, true);
    setupPanel();
  });

  function setupPanel() {
    const panel = body()?.querySelector("[data-panel]");
    if (!panel || panel.dataset.ready) return;
    panel.dataset.ready = "true";
    const list = panel.querySelector("#hub-resources");
    if (list) new MutationObserver(() => {
      list.closest("form").dataset.modified = "true";
    }).observe(list, {childList:true});
    for (const editor of panel.querySelectorAll(".hub-link-editor")) setupLink(editor, panel.dataset);
  }

  function setupLink(editor, labels) {
    const input = editor.querySelector("input[type=url]");
    const hide = editor.querySelector("input[type=checkbox]");
    const preview = editor.querySelector("[data-preview]");
    const discovery = editor.querySelector("[data-discover]");
    const fallback = editor.dataset.default;
    const result = discovery?.querySelector("[data-result]");
    let detected;
    const update = () => {
      const value = input.value.trim() || fallback;
      preview.textContent = hide.checked ? labels.hiddenLabel : !value ? labels.emptyLabel :
        input.validity.valid && /^https:\/\/[^?#@\s]+$/.test(value) ? value : labels.invalidLabel;
      if (!discovery) return;
      const differs = detected && detected.replace(/\/$/, "") !== value.replace(/\/$/, "");
      discovery.querySelector("[data-apply]").hidden = !differs;
      if (!detected) return;
      result.classList.toggle("ps-amber", Boolean(differs && value));
      result.textContent = (differs && value ? labels.differentLabel : labels.detectedLabel) + " · " + detected;
    };
    editor.addEventListener("input", update);
    update();
    if (!discovery) return;
    const refresh = discovery.querySelector("[data-refresh]");
    const apply = discovery.querySelector("[data-apply]");
    apply.addEventListener("click", () => {
      if (input.value && !confirm(labels.replaceLabel)) return;
      input.value = detected === fallback ? "" : detected;
      update();
    });
    async function check() {
      refresh.disabled = true;
      detected = null;
      update();
      result.textContent = labels.checkingLabel;
      result.classList.remove("ps-amber");
      try {
        const response = await fetch(discovery.dataset.discover, {cache:"no-store", redirect:"error"});
        if (response.ok) detected = (await response.json()).address;
      } catch { /* Retain the saved address when a server cannot be reached. */ }
      if (!detected) result.textContent = labels.unavailableLabel;
      refresh.disabled = false;
      update();
    }
    refresh.addEventListener("click", check);
    check();
  }

  function init() {
    const nav = tabs();
    if (!nav || nav.dataset.ready || !body()) return;
    nav.dataset.ready = "true";
    const panel = body().querySelector("[data-panel]");
    if (panel) {
      select(find(panel.dataset.panel), false);
      setupPanel();
    } else {
      const name = new URL(location.href).searchParams.get("tab");
      (find(name) || find("general")).click();
    }
  }
  document.addEventListener("htmx:load", init);
})();
