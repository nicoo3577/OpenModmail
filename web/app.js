"use strict";

(() => {
  const TOKEN_KEY = "openmodmail_inbox_token";
  const MAX_LENGTH = 2000;
  const LIST_POLL_MS = 12000;
  const TICKET_POLL_MS = 6000;

  const state = {
    token: sessionStorage.getItem(TOKEN_KEY) || "",
    me: null,
    status: "awaiting_reply",
    query: "",
    tickets: [],
    total: 0,
    selectedKey: null,
    ticket: null,
    ticketSignature: "",
    mode: "reply",
    sending: false,
    listTimer: null,
    ticketTimer: null,
    toastTimer: null,
    searchTimer: null,
    lastListLoad: null,
  };

  const $ = (id) => document.getElementById(id);
  const els = {
    loginView: $("login-view"),
    loginForm: $("login-form"),
    loginBtn: $("login-btn"),
    loginError: $("login-error"),
    tokenInput: $("token-input"),
    appView: $("app-view"),
    identityChip: $("identity-chip"),
    refreshBtn: $("refresh-btn"),
    logoutBtn: $("logout-btn"),
    ticketList: $("ticket-list"),
    listFooter: $("list-footer"),
    searchForm: $("search-form"),
    searchInput: $("search-input"),
    emptyState: $("empty-state"),
    ticketView: $("ticket-view"),
    backBtn: $("back-btn"),
    ticketTitle: $("ticket-title"),
    ticketMeta: $("ticket-meta"),
    ticketState: $("ticket-state"),
    closeBtn: $("close-btn"),
    closedBanner: $("closed-banner"),
    closePanel: $("close-panel"),
    closeMessage: $("close-message"),
    closeSilent: $("close-silent"),
    closeCancel: $("close-cancel"),
    closeConfirm: $("close-confirm"),
    messages: $("messages"),
    composer: $("composer"),
    modeReply: $("mode-reply"),
    modeNote: $("mode-note"),
    replyInput: $("reply-input"),
    optAnonymousWrap: $("opt-anonymous-wrap"),
    optPlainWrap: $("opt-plain-wrap"),
    optAnonymous: $("opt-anonymous"),
    optPlain: $("opt-plain"),
    noteHint: $("note-hint"),
    charCount: $("char-count"),
    sendBtn: $("send-btn"),
    toast: $("toast"),
  };

  class ApiFailure extends Error {
    constructor(message, code, status) {
      super(message);
      this.name = "ApiFailure";
      this.code = code;
      this.status = status;
    }
  }

  // ---------- Small DOM helpers ----------

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function safeHttpUrl(value) {
    if (typeof value !== "string" || !value) return null;
    try {
      const parsed = new URL(value);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") return parsed.href;
    } catch (error) {
      return null;
    }
    return null;
  }

  function parseDate(value) {
    if (!value) return null;
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? null : date;
  }

  function relativeTime(value) {
    const date = parseDate(value);
    if (!date) return "";
    const diffSeconds = Math.round((date.getTime() - Date.now()) / 1000);
    const abs = Math.abs(diffSeconds);
    if (abs < 45) return "just now";
    const formatter = typeof Intl !== "undefined" && Intl.RelativeTimeFormat
      ? new Intl.RelativeTimeFormat(undefined, { numeric: "auto" })
      : null;
    if (abs < 3600) {
      const minutes = Math.round(diffSeconds / 60);
      return formatter ? formatter.format(minutes, "minute") : `${Math.abs(minutes)}m ago`;
    }
    if (abs < 86400) {
      const hours = Math.round(diffSeconds / 3600);
      return formatter ? formatter.format(hours, "hour") : `${Math.abs(hours)}h ago`;
    }
    if (abs < 86400 * 7) {
      const days = Math.round(diffSeconds / 86400);
      return formatter ? formatter.format(days, "day") : `${Math.abs(days)}d ago`;
    }
    return date.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  }

  function absoluteTime(value) {
    const date = parseDate(value);
    return date ? date.toLocaleString() : (value || "");
  }

  function formatTime(value) {
    const date = parseDate(value);
    if (!date) return value || "";
    const now = new Date();
    const sameYear = date.getFullYear() === now.getFullYear();
    return date.toLocaleString(undefined, {
      month: "short",
      day: "numeric",
      ...(sameYear ? {} : { year: "numeric" }),
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function stateLabel(value) {
    switch (value) {
      case "awaiting_reply":
        return "Needs reply";
      case "replied":
        return "Replied";
      case "closed":
        return "Closed";
      case "snoozed":
        return "Snoozed";
      default:
        return "Open";
    }
  }

  function hasPermission(permission) {
    return Boolean(state.me && Array.isArray(state.me.permissions) && state.me.permissions.includes(permission));
  }

  // ---------- API ----------

  async function api(path, options = {}) {
    const headers = { Authorization: `Bearer ${state.token}` };
    const init = { method: options.method || "GET", headers, cache: "no-store" };
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }

    let response;
    try {
      response = await fetch(path, init);
    } catch (error) {
      throw new ApiFailure("Could not reach the inbox server. Check your connection and try again.", "network_error", 0);
    }

    let data = null;
    try {
      data = await response.json();
    } catch (error) {
      data = null;
    }

    if (!response.ok) {
      const message = data && data.error && data.error.message
        ? data.error.message
        : `Request failed (${response.status}).`;
      const code = data && data.error && data.error.code ? data.error.code : "request_failed";
      if (response.status === 401 && state.token) {
        handleUnauthorized(message);
      }
      throw new ApiFailure(message, code, response.status);
    }
    return data;
  }

  // ---------- Session ----------

  function showToast(message, kind) {
    clearTimeout(state.toastTimer);
    els.toast.textContent = message;
    els.toast.className = `toast${kind ? ` ${kind}` : ""}`;
    els.toast.hidden = false;
    state.toastTimer = setTimeout(() => {
      els.toast.hidden = true;
    }, kind === "error" ? 6500 : 3200);
  }

  function stopPolling() {
    clearInterval(state.listTimer);
    clearInterval(state.ticketTimer);
    state.listTimer = null;
    state.ticketTimer = null;
  }

  function resetWorkspace() {
    state.me = null;
    state.tickets = [];
    state.total = 0;
    state.selectedKey = null;
    state.ticket = null;
    state.ticketSignature = "";
    state.query = "";
    state.mode = "reply";
    els.appView.classList.remove("show-ticket");
    els.ticketView.hidden = true;
    els.emptyState.hidden = false;
    els.closePanel.hidden = true;
    els.searchInput.value = "";
    els.replyInput.value = "";
    updateCharCount();
    clear(els.messages);
    clear(els.ticketList);
    els.toast.hidden = true;
  }

  function showLogin(message) {
    stopPolling();
    resetWorkspace();
    els.appView.hidden = true;
    els.loginView.hidden = false;
    els.tokenInput.value = "";
    els.loginError.textContent = message || "";
    els.loginError.hidden = !message;
    els.loginBtn.disabled = false;
    els.loginBtn.textContent = "Open inbox";
  }

  function handleUnauthorized(message) {
    state.token = "";
    sessionStorage.removeItem(TOKEN_KEY);
    history.replaceState(null, "", window.location.pathname + window.location.search);
    showLogin(message || "That token is not valid.");
  }

  async function enterApp() {
    els.loginView.hidden = true;
    els.appView.hidden = false;
    els.identityChip.textContent = state.me.name;
    els.identityChip.title = `Permissions: ${state.me.permissions.length ? state.me.permissions.join(", ") : "none"}`;
    els.modeNote.hidden = !hasPermission("note");
    if (!hasPermission("note") && state.mode === "note") setMode("reply");
    setMode(state.mode);
    syncFilterButtons();
    startPolling();

    const hashKey = readTicketHash();
    await loadTickets({ autoSelect: !hashKey });
    if (hashKey) {
      await selectTicket(hashKey, { updateHash: false });
    }
  }

  async function login(token) {
    state.token = token;
    const data = await api("/api/v1/me");
    state.me = data.identity;
    sessionStorage.setItem(TOKEN_KEY, token);
    await enterApp();
  }

  async function boot() {
    if (!state.token) {
      showLogin();
      return;
    }
    els.loginView.hidden = true;
    try {
      const data = await api("/api/v1/me");
      state.me = data.identity;
      await enterApp();
    } catch (error) {
      if (error.status !== 401) showLogin(error.message);
    }
  }

  // ---------- Routing ----------

  function readTicketHash() {
    const match = window.location.hash.match(/^#ticket\/(.+)$/);
    if (!match) return null;
    try {
      return decodeURIComponent(match[1]);
    } catch (error) {
      return null;
    }
  }

  function writeTicketHash(key) {
    const next = key ? `#ticket/${encodeURIComponent(key)}` : "";
    history.replaceState(null, "", window.location.pathname + window.location.search + next);
  }

  // ---------- Ticket list ----------

  function startPolling() {
    stopPolling();
    state.listTimer = setInterval(() => {
      if (!document.hidden && state.token && state.me) loadTickets({ silent: true });
    }, LIST_POLL_MS);
    state.ticketTimer = setInterval(() => {
      if (!document.hidden && state.token && state.me && state.selectedKey && !state.sending) {
        loadTicket({ silent: true });
      }
    }, TICKET_POLL_MS);
  }

  function syncFilterButtons() {
    document.querySelectorAll(".filter-btn").forEach((button) => {
      const active = button.dataset.status === state.status;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    });
  }

  async function loadTickets({ silent = false, autoSelect = false } = {}) {
    if (!state.token || !state.me) return;
    const params = new URLSearchParams({ status: state.status, limit: "100" });
    if (state.query) params.set("q", state.query);
    try {
      const data = await api(`/api/v1/tickets?${params.toString()}`);
      if (!state.token) return;
      state.tickets = Array.isArray(data.tickets) ? data.tickets : [];
      state.total = Number.isFinite(data.total) ? data.total : state.tickets.length;
      state.lastListLoad = new Date();
      renderTicketList();
      if (autoSelect && !state.selectedKey && state.tickets.length > 0 && window.innerWidth > 700) {
        selectTicket(state.tickets[0].key);
      }
    } catch (error) {
      if (!silent && error.status !== 401) showToast(error.message, "error");
    }
  }

  function renderTicketList() {
    clear(els.ticketList);
    if (!state.tickets.length) {
      const emptyText = state.query
        ? "No tickets match that search."
        : state.status === "awaiting_reply"
          ? "Nothing is waiting for a reply."
          : "No tickets in this view.";
      els.ticketList.appendChild(el("div", "list-empty", emptyText));
    } else {
      const fragment = document.createDocumentFragment();
      for (const ticket of state.tickets) {
        fragment.appendChild(renderTicketItem(ticket));
      }
      els.ticketList.appendChild(fragment);
    }

    if (state.lastListLoad) {
      const shown = state.tickets.length;
      const total = state.total;
      const countText = total > shown ? `Showing ${shown} of ${total}` : `${total} ticket${total === 1 ? "" : "s"}`;
      els.listFooter.textContent = `${countText} · updated ${relativeTime(state.lastListLoad.toISOString())}`;
    } else {
      els.listFooter.textContent = "";
    }
  }

  function renderTicketItem(ticket) {
    const button = el("button", `ticket-item${ticket.key === state.selectedKey ? " selected" : ""}`);
    button.type = "button";
    button.dataset.key = ticket.key;
    button.addEventListener("click", () => selectTicket(ticket.key));

    const top = el("div", "ticket-item-top");
    top.appendChild(el("span", "ticket-name", (ticket.recipient && ticket.recipient.name) || "Unknown user"));
    const time = el("span", "ticket-time", relativeTime(ticket.last_activity));
    time.title = absoluteTime(ticket.last_activity);
    top.appendChild(time);
    button.appendChild(top);

    const preview = el("div", "ticket-preview");
    if (ticket.last_message) {
      const last = ticket.last_message;
      let prefix = "";
      if (last.kind === "staff") prefix = `${last.author}: `;
      else if (last.kind === "user") prefix = `${last.author}: `;
      else if (last.kind === "note") prefix = `Note by ${last.author}: `;
      else prefix = `${last.author}: `;
      preview.appendChild(el("span", "who", prefix));
      preview.appendChild(document.createTextNode(last.preview || "Attachment"));
      preview.title = `${prefix}${last.preview || "Attachment"}`;
    } else {
      preview.textContent = "No messages yet";
    }
    button.appendChild(preview);

    const bottom = el("div", "ticket-item-bottom");
    bottom.appendChild(el("span", `badge state-${ticket.state}`, stateLabel(ticket.state)));
    bottom.appendChild(el("span", "ticket-key", `#${ticket.key}`));
    button.appendChild(bottom);
    return button;
  }

  // ---------- Ticket detail ----------

  async function selectTicket(key, { updateHash = true } = {}) {
    if (!key) return;
    state.selectedKey = key;
    state.ticketSignature = "";
    els.appView.classList.add("show-ticket");
    if (updateHash) writeTicketHash(key);
    renderTicketList();
    els.closePanel.hidden = true;
    await loadTicket({ scroll: true, showErrors: true });
  }

  function leaveTicket() {
    state.selectedKey = null;
    state.ticket = null;
    state.ticketSignature = "";
    writeTicketHash(null);
    els.appView.classList.remove("show-ticket");
    els.ticketView.hidden = true;
    els.emptyState.hidden = false;
    renderTicketList();
  }

  function ticketSignature(ticket) {
    const messages = Array.isArray(ticket.messages) ? ticket.messages : [];
    const last = messages.length ? messages[messages.length - 1] : null;
    return JSON.stringify([
      ticket.key,
      ticket.state,
      ticket.status,
      ticket.title || "",
      ticket.closed_at || "",
      ticket.closer ? ticket.closer.name : "",
      messages.length,
      last ? last.id : "",
      last ? last.edited : false,
      messages.reduce((count, message) => count + (Array.isArray(message.attachments) ? message.attachments.length : 0), 0),
    ]);
  }

  function applyTicket(ticket, { scroll = false } = {}) {
    if (!ticket || state.selectedKey !== ticket.key) return;
    state.ticket = ticket;
    state.ticketSignature = ticketSignature(ticket);
    renderTicket({ scroll });
    renderTicketList();
  }

  async function loadTicket({ scroll = false, silent = false, showErrors = false } = {}) {
    if (!state.token || !state.selectedKey) return;
    const key = state.selectedKey;
    try {
      const data = await api(`/api/v1/tickets/${encodeURIComponent(key)}`);
      if (state.selectedKey !== key) return;
      const ticket = data.ticket;
      const signature = ticketSignature(ticket);
      const changed = signature !== state.ticketSignature;
      if (changed || scroll) applyTicket(ticket, { scroll: scroll || (!silent && changed) });
    } catch (error) {
      if (error.status === 401) return;
      if (error.status === 404 && state.selectedKey === key) {
        showToast(error.message, "error");
        leaveTicket();
        return;
      }
      if (!silent || showErrors) showToast(error.message, "error");
    }
  }

  function renderTicket({ scroll = false } = {}) {
    const ticket = state.ticket;
    if (!ticket) return;

    els.emptyState.hidden = true;
    els.ticketView.hidden = false;

    const recipient = ticket.recipient || {};
    els.ticketTitle.textContent = recipient.name || "Unknown user";
    const metaParts = [];
    if (recipient.id) metaParts.push(`User ID ${recipient.id}`);
    metaParts.push(`Ticket #${ticket.key}`);
    if (ticket.title) metaParts.push(ticket.title);
    if (ticket.created_at) metaParts.push(`Opened ${formatTime(ticket.created_at)}`);
    els.ticketMeta.textContent = metaParts.join(" · ");
    els.ticketMeta.title = metaParts.join(" · ");

    els.ticketState.textContent = stateLabel(ticket.state);
    els.ticketState.className = `badge state-${ticket.state}`;

    const isOpen = ticket.status === "open";
    const isSnoozed = ticket.state === "snoozed";
    const canClose = isOpen && !isSnoozed && hasPermission("close");
    els.closeBtn.hidden = !canClose;
    els.composer.hidden = !isOpen || isSnoozed;

    if (!isOpen) {
      els.closedBanner.hidden = false;
      els.closedBanner.className = "closed-banner";
      const closerName = ticket.closer && ticket.closer.name ? ticket.closer.name : null;
      let text = "Closed";
      if (closerName) text += ` by ${closerName}`;
      if (ticket.closed_at) text += ` · ${formatTime(ticket.closed_at)}`;
      text += ". The user can start a new thread by messaging the bot again.";
      els.closedBanner.textContent = text;
    } else if (isSnoozed) {
      els.closedBanner.hidden = false;
      els.closedBanner.className = "closed-banner snoozed";
      els.closedBanner.textContent = "This ticket is snoozed in Discord. Unsnooze it there before replying or adding notes here.";
    } else {
      els.closedBanner.hidden = true;
    }

    if (!isOpen || isSnoozed) {
      els.closePanel.hidden = true;
    }

    els.modeNote.hidden = !hasPermission("note");
    if (state.mode === "note" && !hasPermission("note")) setMode("reply");
    els.sendBtn.disabled = state.sending || !hasPermission(state.mode === "note" ? "note" : "reply");
    if (isOpen && !isSnoozed) {
      els.replyInput.placeholder = state.mode === "note"
        ? "Write an internal note for staff…"
        : `Write a reply to ${recipient.name || "the user"}…`;
    }

    renderMessages(Array.isArray(ticket.messages) ? ticket.messages : [], scroll);
  }

  function renderMessages(messages, scroll) {
    const box = els.messages;
    const wasNearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 140;
    clear(box);
    if (!messages.length) {
      box.appendChild(el("div", "messages-empty", "No messages yet."));
      return;
    }
    const fragment = document.createDocumentFragment();
    for (const message of messages) {
      fragment.appendChild(renderMessage(message));
    }
    box.appendChild(fragment);
    if (scroll || wasNearBottom) {
      requestAnimationFrame(() => {
        box.scrollTop = box.scrollHeight;
      });
    }
  }

  function renderMessage(message) {
    const kind = ["user", "staff", "note", "internal"].includes(message.kind) ? message.kind : "user";
    const wrap = el("article", `msg kind-${kind}`);

    const meta = el("div", "msg-meta");
    const author = message.author || {};
    meta.appendChild(el("span", "msg-author", author.name || "Unknown"));
    const roleText = kind === "staff" ? "Staff" : kind === "user" ? "User" : kind === "note" ? "Note" : "Staff chat";
    meta.appendChild(el("span", "msg-role", roleText));
    const time = el("time", "msg-time", formatTime(message.timestamp));
    time.title = absoluteTime(message.timestamp);
    if (message.timestamp) time.dateTime = message.timestamp;
    meta.appendChild(time);
    if (message.edited) meta.appendChild(el("span", "msg-edited", "edited"));
    wrap.appendChild(meta);

    const bubble = el("div", "msg-bubble");
    if (message.content) {
      bubble.appendChild(document.createTextNode(message.content));
    } else {
      bubble.appendChild(el("span", "msg-empty", "No text content"));
    }

    const attachments = Array.isArray(message.attachments) ? message.attachments : [];
    if (attachments.length) {
      const box = el("div", "attachments");
      for (const attachment of attachments) {
        box.appendChild(renderAttachment(attachment));
      }
      bubble.appendChild(box);
    }

    wrap.appendChild(bubble);
    return wrap;
  }

  function renderAttachment(attachment) {
    const url = safeHttpUrl(attachment.url);
    let node;
    if (url) {
      node = el("a", "attachment");
      node.href = url;
      node.target = "_blank";
      node.rel = "noopener noreferrer";
    } else {
      node = el("span", "attachment attachment-missing");
    }
    node.appendChild(el("span", "attachment-icon", "📎"));
    node.appendChild(el("span", "attachment-name", attachment.filename || "Attachment"));
    if (attachment.archived) node.appendChild(el("span", "attachment-tag", "archived"));
    node.title = attachment.archived
      ? "Opens the original Discord link. A copy is also archived in S3."
      : "Opens the original Discord link";
    return node;
  }

  // ---------- Composer ----------

  function updateCharCount() {
    const length = els.replyInput.value.length;
    els.charCount.textContent = `${length} / ${MAX_LENGTH}`;
    els.charCount.classList.toggle("over", length > MAX_LENGTH);
  }

  function setMode(mode) {
    if (mode === "note" && !hasPermission("note")) mode = "reply";
    state.mode = mode;
    const note = mode === "note";
    els.modeReply.classList.toggle("active", !note);
    els.modeReply.setAttribute("aria-selected", String(!note));
    els.modeNote.classList.toggle("active", note);
    els.modeNote.setAttribute("aria-selected", String(note));
    els.optAnonymousWrap.hidden = note;
    els.optPlainWrap.hidden = note;
    els.noteHint.hidden = !note;
    els.sendBtn.textContent = note ? "Save note" : "Send reply";
    els.sendBtn.disabled = state.sending || !hasPermission(note ? "note" : "reply");
    if (state.ticket) {
      const name = (state.ticket.recipient && state.ticket.recipient.name) || "the user";
      els.replyInput.placeholder = note ? "Write an internal note for staff…" : `Write a reply to ${name}…`;
    }
  }

  async function sendMessage() {
    if (state.sending) return;
    const ticket = state.ticket;
    if (!ticket) return;
    if (ticket.status !== "open" || ticket.state === "snoozed") {
      showToast("This ticket is not open for replies.", "error");
      return;
    }
    const content = els.replyInput.value.trim();
    if (!content) {
      showToast("Write a message first.", "error");
      els.replyInput.focus();
      return;
    }
    if (content.length > MAX_LENGTH) {
      showToast(`Messages are limited to ${MAX_LENGTH} characters.`, "error");
      return;
    }
    const mode = state.mode;
    const needed = mode === "note" ? "note" : "reply";
    if (!hasPermission(needed)) {
      showToast(`This token cannot ${mode === "note" ? "add notes" : "send replies"}.`, "error");
      return;
    }

    state.sending = true;
    els.sendBtn.disabled = true;
    els.sendBtn.textContent = mode === "note" ? "Saving…" : "Sending…";

    try {
      let data;
      if (mode === "note") {
        data = await api(`/api/v1/tickets/${encodeURIComponent(ticket.key)}/notes`, {
          method: "POST",
          body: { content, persistent: false },
        });
        showToast("Internal note saved.", "success");
      } else {
        data = await api(`/api/v1/tickets/${encodeURIComponent(ticket.key)}/reply`, {
          method: "POST",
          body: {
            content,
            anonymous: els.optAnonymous.checked,
            plain: els.optPlain.checked,
          },
        });
        showToast("Reply delivered.", "success");
        els.optAnonymous.checked = false;
        els.optPlain.checked = false;
      }
      els.replyInput.value = "";
      updateCharCount();
      if (data && data.ticket) {
        applyTicket(data.ticket, { scroll: true });
      } else {
        await loadTicket({ scroll: true, silent: true });
      }
      loadTickets({ silent: true });
    } catch (error) {
      if (error.status !== 401) {
        showToast(error.message, "error");
        if (error.status === 404 || error.status === 409) {
          await loadTicket({ silent: true });
          loadTickets({ silent: true });
        }
      }
    } finally {
      state.sending = false;
      els.sendBtn.disabled = !hasPermission(state.mode === "note" ? "note" : "reply");
      els.sendBtn.textContent = state.mode === "note" ? "Save note" : "Send reply";
      if (state.token && state.me) els.replyInput.focus();
    }
  }

  // ---------- Close ticket ----------

  async function confirmClose() {
    const ticket = state.ticket;
    if (!ticket || state.sending) return;
    const message = els.closeMessage.value.trim();
    if (message.length > MAX_LENGTH) {
      showToast(`Closing messages are limited to ${MAX_LENGTH} characters.`, "error");
      return;
    }
    if (!hasPermission("close")) {
      showToast("This token cannot close tickets.", "error");
      return;
    }

    state.sending = true;
    els.closeConfirm.disabled = true;
    els.closeConfirm.textContent = "Closing…";
    try {
      const data = await api(`/api/v1/tickets/${encodeURIComponent(ticket.key)}/close`, {
        method: "POST",
        body: { message: message || null, silent: els.closeSilent.checked },
      });
      els.closePanel.hidden = true;
      els.closeMessage.value = "";
      els.closeSilent.checked = false;
      if (data && data.ticket) applyTicket(data.ticket, { scroll: true });
      if (data && data.warning) showToast(data.warning, "error");
      else showToast("Ticket closed.", "success");
      loadTickets({ silent: true });
    } catch (error) {
      if (error.status !== 401) {
        showToast(error.message, "error");
        if (error.status === 404 || error.status === 409) await loadTicket({ silent: true });
      }
    } finally {
      state.sending = false;
      els.closeConfirm.disabled = false;
      els.closeConfirm.textContent = "Confirm close";
    }
  }

  // ---------- Event wiring ----------

  els.loginForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const token = els.tokenInput.value.trim();
    if (!token) return;
    els.loginError.hidden = true;
    els.loginBtn.disabled = true;
    els.loginBtn.textContent = "Checking…";
    try {
      await login(token);
    } catch (error) {
      if (state.token) {
        state.token = "";
        sessionStorage.removeItem(TOKEN_KEY);
        showLogin(error.message);
      } else {
        els.loginError.textContent = error.message;
        els.loginError.hidden = false;
      }
    } finally {
      els.loginBtn.disabled = false;
      els.loginBtn.textContent = "Open inbox";
    }
  });

  els.logoutBtn.addEventListener("click", () => {
    state.token = "";
    sessionStorage.removeItem(TOKEN_KEY);
    writeTicketHash(null);
    showLogin();
  });

  els.refreshBtn.addEventListener("click", async () => {
    els.refreshBtn.disabled = true;
    try {
      await loadTickets({ silent: false });
      if (state.selectedKey) await loadTicket({ silent: false, showErrors: true });
    } finally {
      els.refreshBtn.disabled = false;
    }
  });

  document.querySelectorAll(".filter-btn").forEach((button) => {
    button.addEventListener("click", () => {
      state.status = button.dataset.status || "awaiting_reply";
      syncFilterButtons();
      loadTickets();
    });
  });

  els.searchForm.addEventListener("submit", (event) => {
    event.preventDefault();
    clearTimeout(state.searchTimer);
    state.query = els.searchInput.value.trim();
    loadTickets();
  });

  els.searchInput.addEventListener("input", () => {
    clearTimeout(state.searchTimer);
    state.searchTimer = setTimeout(() => {
      state.query = els.searchInput.value.trim();
      loadTickets({ silent: true });
    }, 320);
  });

  els.backBtn.addEventListener("click", leaveTicket);

  els.modeReply.addEventListener("click", () => setMode("reply"));
  els.modeNote.addEventListener("click", () => setMode("note"));

  els.replyInput.addEventListener("input", updateCharCount);
  els.replyInput.addEventListener("keydown", (event) => {
    if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      event.preventDefault();
      sendMessage();
    }
  });
  els.sendBtn.addEventListener("click", sendMessage);

  els.closeBtn.addEventListener("click", () => {
    els.closePanel.hidden = !els.closePanel.hidden;
    if (!els.closePanel.hidden) els.closeMessage.focus();
  });
  els.closeCancel.addEventListener("click", () => {
    els.closePanel.hidden = true;
    els.closeMessage.value = "";
    els.closeSilent.checked = false;
  });
  els.closeConfirm.addEventListener("click", confirmClose);
  els.closeMessage.addEventListener("keydown", (event) => {
    if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      event.preventDefault();
      confirmClose();
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.token && state.me) {
      loadTickets({ silent: true });
      if (state.selectedKey) loadTicket({ silent: true });
    }
  });

  updateCharCount();
  boot();
})();
