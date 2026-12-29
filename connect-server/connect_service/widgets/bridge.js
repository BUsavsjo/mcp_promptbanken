/* Promptbanken MCP Apps-brygga (MCP Apps 2026-01-26).
 * Standardbryggan över postMessage först; window.openai bara som tillägg när
 * värden är ChatGPT och standardvägen saknas. Sätter aldrig HTML från data. */
(function () {
  "use strict";
  var PROTOCOL_VERSION = "2026-01-26";
  var APP_INFO = { name: "promptbanken-connect-widgets", version: "0.8.1" };
  var FALLBACK_MS = 2000;
  var INIT_TIMEOUT_MS = 60000;
  var REQUEST_TIMEOUT_MS = 10000;
  /* Värden kan fråga användaren om lov innan verktyget körs. */
  var TOOL_TIMEOUT_MS = 120000;
  var pending = {};
  var nextId = 1;
  var handlers = [];
  var hostContext = {};
  var hostCapabilities = {};
  var connected = false;
  var received = false;
  var sizeScheduled = false;
  var lastSize = { width: 0, height: 0 };
  var lastIntrinsicHeight = 0;

  function post(message) { window.parent.postMessage(message, "*"); }

  /* onLate: ett svar som kommer efter timeout tas ändå emot (långsamma värdar). */
  function request(method, params, timeoutMs, onLate) {
    var id = nextId++;
    post({ jsonrpc: "2.0", id: id, method: method, params: params || {} });
    return new Promise(function (resolve, reject) {
      pending[id] = { resolve: resolve, reject: reject };
      setTimeout(function () {
        var entry = pending[id];
        if (!entry || entry.late) return;
        if (onLate) pending[id] = { late: true, resolve: onLate, reject: function () {} };
        else delete pending[id];
        reject(new Error("timeout: " + method));
      }, timeoutMs || REQUEST_TIMEOUT_MS);
    });
  }

  function notify(method, params) { post({ jsonrpc: "2.0", method: method, params: params || {} }); }

  function openai() { return window.openai || null; }

  function applyContext(context) {
    if (!context) return;
    hostContext = Object.assign({}, hostContext, context);
    var root = document.documentElement;
    if (context.theme === "light" || context.theme === "dark") root.setAttribute("data-theme", context.theme);
    var variables = context.styles && context.styles.variables;
    if (variables) {
      Object.keys(variables).forEach(function (name) {
        if (name.indexOf("--") === 0) root.style.setProperty(name, String(variables[name]));
      });
    }
  }

  /* Samma mätning som SDK:ns autoResize: bredd från innerWidth (beror inte på
   * scrollbar, ingen återkopplingsloop), höjd som max-content, rAF-batchat och
   * bara skickat när de avrundade värdena ändrats. setTimeout är reserv om
   * värden stryper rAF i en dold iframe. */
  function measureAndSend() {
    if (!sizeScheduled) return;
    sizeScheduled = false;
    var html = document.documentElement;
    var originalHeight = html.style.height;
    html.style.height = "max-content";
    var height = Math.ceil(html.getBoundingClientRect().height);
    html.style.height = originalHeight;
    var width = Math.ceil(window.innerWidth);
    if (connected) {
      if (width !== lastSize.width || height !== lastSize.height) {
        lastSize = { width: width, height: height };
        notify("ui/notifications/size-changed", { width: width, height: height });
      }
      return;
    }
    var host = openai();
    if (host && typeof host.notifyIntrinsicHeight === "function" && height !== lastIntrinsicHeight) {
      lastIntrinsicHeight = height;
      host.notifyIntrinsicHeight(height);
    }
  }

  function scheduleSize() {
    if (sizeScheduled) return;
    sizeScheduled = true;
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(measureAndSend);
    setTimeout(measureAndSend, 100);
  }

  function observeSize() {
    if (typeof ResizeObserver !== "function") return;
    var observer = new ResizeObserver(scheduleSize);
    observer.observe(document.documentElement);
    if (document.body) observer.observe(document.body);
  }

  function onInitialized(result) {
    if (connected) return;
    connected = true;
    hostCapabilities = (result && result.hostCapabilities) || {};
    applyContext(result && result.hostContext);
    notify("ui/notifications/initialized");
    scheduleSize();
  }

  function deliver(data, meta) {
    received = true;
    handlers.forEach(function (handler) { handler(data, meta || {}); });
    scheduleSize();
  }

  function fromOpenAi() {
    var host = openai();
    if (host && host.toolOutput) { deliver(host.toolOutput, host.toolResponseMetadata); return true; }
    return false;
  }

  window.addEventListener("message", function (event) {
    if (event.source !== window.parent) return;
    var message = event.data;
    if (!message || message.jsonrpc !== "2.0") return;
    if (message.id !== undefined && !message.method && pending[message.id]) {
      var entry = pending[message.id];
      delete pending[message.id];
      if (message.error) entry.reject(new Error(message.error.message || "error"));
      else entry.resolve(message.result);
      return;
    }
    if (message.id !== undefined && message.method) {
      if (message.method === "ping" || message.method === "ui/resource-teardown") {
        post({ jsonrpc: "2.0", id: message.id, result: {} });
      } else {
        post({ jsonrpc: "2.0", id: message.id, error: { code: -32601, message: "Method not found" } });
      }
      return;
    }
    var params = message.params || {};
    if (message.method === "ui/notifications/tool-result" && params.structuredContent) deliver(params.structuredContent, params._meta);
    if (message.method === "ui/notifications/host-context-changed") applyContext(params);
  });

  /* Listor börjar kort: tre rader, sedan fem till i taget. */
  var FIRST_ROWS = 3;
  var MORE_ROWS = 5;
  var ui = { key: null };

  function safeUrl(url) { return typeof url === "string" && /^https:[/]{2}/.test(url) ? url : null; }

  /* En värd får svara med isError i stället för att avvisa anropet. */
  function accepted(result) {
    if (result && result.isError) throw new Error("refused");
    return result;
  }

  /* Verktygets svar som objekt, eller ett fel med serverns text. */
  function toolData(result) {
    var text = result && (typeof result.result === "string" ? result.result : result.content && result.content[0] && result.content[0].text);
    if (result && result.isError) throw new Error(text || "refused");
    return (result && result.structuredContent) || JSON.parse(text);
  }

  var PB = {
    onData: function (handler) { handlers.push(handler); },
    start: function (onNothing) {
      if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
        document.documentElement.setAttribute("data-theme", "dark");
      }
      if (openai()) applyContext({ theme: openai().theme });
      observeSize();
      request("ui/initialize", {
        protocolVersion: PROTOCOL_VERSION,
        appInfo: APP_INFO,
        appCapabilities: { availableDisplayModes: ["inline"] }
      }, INIT_TIMEOUT_MS, onInitialized).then(onInitialized).catch(function () {});
      window.addEventListener("openai:set_globals", function () { if (!received) fromOpenAi(); });
      setTimeout(function () {
        if (received || connected) return;
        if (!fromOpenAi() && onNothing) { onNothing(); scheduleSize(); }
      }, FALLBACK_MS);
    },
    sendMessage: function (text) {
      if (connected) return request("ui/message", { role: "user", content: [{ type: "text", text: text }] }).then(accepted);
      var host = openai();
      if (host && host.sendFollowUpMessage) return host.sendFollowUpMessage({ prompt: text });
      return Promise.reject(new Error("no host"));
    },
    canCallTools: function () {
      var host = openai();
      return Boolean((connected && hostCapabilities.serverTools) || (host && host.callTool));
    },
    callTool: function (name, args) {
      var call = connected && hostCapabilities.serverTools ? request("tools/call", { name: name, arguments: args }, TOOL_TIMEOUT_MS) : openai().callTool(name, args);
      return Promise.resolve(call).then(toolData);
    },
    /* Berättar för modellen vad användaren gjorde i kortet. Får gärna misslyckas. */
    tellModel: function (text) {
      if (!connected || !hostCapabilities.updateModelContext) return Promise.reject(new Error("unsupported"));
      return request("ui/update-model-context", { content: [{ type: "text", text: text }] }).then(accepted);
    },
    openLink: function (url) {
      if (connected) return request("ui/open-link", { url: url }).then(accepted);
      var host = openai();
      if (host && host.openExternal) return Promise.resolve(host.openExternal({ href: url }));
      return Promise.reject(new Error("no host"));
    },
    /* Lokalt läge (utfällt, antal rader) överlever att värden ritar om samma svar. */
    ui: function (key) {
      if (ui.key === key) return ui;
      var host = openai();
      var saved = host && host.widgetState;
      ui = saved && saved.key === key ? Object.assign({}, saved) : { key: key };
      return ui;
    },
    saveUi: function () {
      var host = openai();
      if (host && host.setWidgetState) host.setWidgetState(Object.assign({}, ui));
      scheduleSize();
    },
    el: function (tag, className, text) {
      var node = document.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined && text !== null) node.textContent = String(text);
      return node;
    },
    button: function (text, className, onClick) {
      var node = PB.el("button", className, text);
      node.type = "button";
      node.addEventListener("click", function () { onClick(node); });
      return node;
    },
    /* Kortets ram. Statusraden är det enda som läses upp när något ändras. */
    card: function (label, title, description) {
      var node = PB.el("section", "pb-card");
      var head = PB.el("p", "pb-label");
      var mark = PB.el("span", "pb-mark", "▤");
      mark.setAttribute("aria-hidden", "true");
      head.append(mark, PB.el("span", null, "Promptbanken · " + label));
      node.append(head);
      if (title) node.append(PB.el("h2", null, title));
      if (description) node.append(PB.el("p", "pb-lead", description));
      return node;
    },
    show: function (card) {
      var status = PB.el("p", "pb-status");
      status.setAttribute("role", "status");
      card.append(status);
      document.getElementById("app").replaceChildren(card);
      scheduleSize();
    },
    notice: function (text, label, message) {
      var card = PB.card(label || "Meddelande", null, text);
      if (message) card.append(PB.actions(PB.button(message[0], "pb-primary", function (b) { PB.send(b, message[1]); })));
      PB.show(card);
    },
    actions: function () {
      var node = PB.el("div", "pb-actions");
      node.append.apply(node, arguments);
      return node;
    },
    status: function (text, failed) {
      var node = document.querySelector(".pb-status");
      if (!node) return;
      node.textContent = text;
      node.classList.toggle("pb-failed", Boolean(failed));
      scheduleSize();
    },
    run: function (button, promise, done, failed, once) {
      button.disabled = true;
      PB.status("");
      promise.then(function () { PB.status(done); button.disabled = Boolean(once); },
        function () { PB.status(failed, true); button.disabled = false; });
    },
    send: function (button, text) {
      PB.run(button, PB.sendMessage(text), "Skickat till chatten.", "Kunde inte skicka. Skriv i chatten: " + text, true);
    },
    link: function (text, className, url) {
      return PB.button(text, className, function (b) {
        PB.run(b, PB.openLink(url), "Länken öppnas i webbläsaren.", "Kunde inte öppna länken: " + url);
      });
    },
    toggle: function (state, shown, hidden, panel) {
      function draw() {
        panel.hidden = !state.open;
        button.textContent = state.open ? hidden : shown;
        button.setAttribute("aria-expanded", String(Boolean(state.open)));
      }
      var button = PB.button("", "pb-secondary", function () { state.open = !state.open; draw(); PB.saveUi(); });
      draw();
      return button;
    },
    image: function (url, className) {
      if (!safeUrl(url)) return null;
      var node = PB.el("img", className);
      node.alt = "";
      node.addEventListener("error", function () { node.remove(); scheduleSize(); });
      node.addEventListener("load", scheduleSize);
      node.src = url;
      return node;
    },
    row: function (item, onClick) {
      var button = PB.button("", "pb-row", onClick);
      var image = item.image && PB.image(item.image, "pb-thumb");
      if (image) button.append(image);
      if (item.number) button.append(PB.el("span", "pb-number", item.number));
      var text = PB.el("span", "pb-row-text");
      text.append(PB.el("strong", null, item.title));
      if (item.summary) text.append(PB.el("span", "pb-row-summary", item.summary));
      if (item.meta) text.append(PB.el("span", "pb-meta", item.meta));
      var arrow = PB.el("span", "pb-arrow", item.external ? "↗" : "›");
      arrow.setAttribute("aria-hidden", "true");
      button.append(text, arrow);
      if (item.current) button.setAttribute("aria-current", "step");
      var li = PB.el("li");
      li.append(button);
      return li;
    },
    list: function (rows, state) {
      var wrap = PB.el("div", "pb-list");
      var list = PB.el("ul", "pb-rows");
      var more = PB.button("", "pb-more", function () {
        var from = state.rows;
        state.rows += MORE_ROWS;
        draw();
        PB.saveUi();
        var next = list.children[from];
        if (next) next.firstChild.focus();
      });
      function draw() {
        state.rows = state.rows || FIRST_ROWS;
        rows.slice(list.children.length, state.rows).forEach(function (row) { list.append(row); });
        var left = rows.length - list.children.length;
        more.hidden = left <= 0;
        more.textContent = left > MORE_ROWS ? "Visa " + MORE_ROWS + " till av " + left : "Visa " + left + " till";
      }
      draw();
      wrap.append(list, more);
      return wrap;
    },
    safeUrl: safeUrl,
    date: function (value) {
      var date = new Date(String(value) + "T12:00:00");
      return isNaN(date) ? "" : date.toLocaleDateString("sv-SE", { day: "numeric", month: "long", year: "numeric" });
    },
    typeLabel: function (type) {
      return type === "workflow" ? "Arbetsflöde" : type === "collection" ? "Samling" : "Paket";
    }
  };
  window.PB = PB;
})();
