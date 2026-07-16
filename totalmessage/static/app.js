const state = {
  chats: [], selectedId: null, selectedChat: null, mode: "demo",
  filter: "people", statusFilter: "all", query: "", classifier: null, sorting: false,
  chatCursor: null, chatHasMore: false, loadingOlderChats: false, messageCursor: null,
  syncCursor: null, capabilities: {},
  liveSyncing: false, liveSyncReady: false,
  messengerLive: false, messengerCanLoadMore: true,
  messengerActivityCount: 0, messengerActivityMessage: "", messengerRemoteSyncing: false,
  refreshingChatIds: new Set(), chatRefreshTimes: new Map(), messengerRefreshTimer: null,
  loadingOlderMessages: false,
  pendingSend: null,
  cacheEpoch: 0,
};

const LIVE_SYNC_INTERVAL_MS = 3000;

const $ = (selector) => document.querySelector(selector);
const els = {
  shell: $(".app-shell"), list: $("#conversationList"), search: $("#searchInput"),
  refresh: $("#refreshButton"), connection: $("#connectionCard"),
  connectionTitle: $("#connectionTitle"), connectionDetail: $("#connectionDetail"),
  classifierStatus: $("#classifierStatus"), title: $("#chatTitle"),
  subtitle: $("#chatSubtitle"), avatar: $("#headerAvatar"), empty: $("#emptyState"),
  sourceBadge: $("#headerSourceBadge"),
  scroll: $("#messageScroll"), messages: $("#messages"), composer: $("#composer"),
  input: $("#messageInput"), send: $("#sendButton"), sendStatus: $("#sendStatus"),
  hint: $("#composerHint"), back: $("#backButton"), routingBar: $("#routingBar"),
  routingCategory: $("#routingCategory"), routingReason: $("#routingReason"),
  olderMessages: $("#olderMessagesButton"),
  externalChat: $("#externalChatButton"), messengerSetup: $("#messengerSetup"),
  messengerSetupButton: $("#messengerSetupButton"), messengerSetupClose: $("#messengerSetupClose"),
  messengerConnect: $("#messengerConnectButton"), messengerSync: $("#messengerSyncButton"),
  messengerSetupStatus: $("#messengerSetupStatus"),
  messengerDelete: $("#messengerDeleteButton"), messengerSyncStatus: $("#messengerSyncStatus"),
  messengerSetupTitle: $("#messengerSetupTitle"),
};

const CATEGORY_LABELS = { people: "People", attention: "Needs Attention", spam: "Spam" };
const SOURCE_APPS = {
  imessage: {
    label: "Messages",
    icon: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4.25c-4.83 0-8.75 3.23-8.75 7.21 0 2.25 1.28 4.28 3.31 5.59-.1.91-.48 1.82-1.14 2.7 1.68-.2 3.08-.73 4.15-1.59.78.2 1.6.3 2.43.3 4.83 0 8.75-3.22 8.75-7s-3.92-7.21-8.75-7.21Z"/></svg>',
  },
  messenger: {
    label: "Messenger",
    icon: '<span aria-hidden="true">f</span>',
  },
};
const escapeHtml = (value = "") => String(value).replace(/[&<>'"]/g, (char) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;",
}[char]));
const URL_PATTERN = /(?:https?:\/\/|www\.)[^\s<>]+|(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,24}(?:\/[^\s<>]*)?/gi;

function sourceApp(chat) {
  const id = chat?.source_app || chat?.provider || "imessage";
  return { id, ...(SOURCE_APPS[id] || { label: id, icon: "" }) };
}

function sourceBadge(chat, extraClass = "") {
  const app = sourceApp(chat);
  const fallback = app.icon ? "" : `<span aria-hidden="true">${escapeHtml(app.label.slice(0, 1).toUpperCase())}</span>`;
  return `<span class="source-app-badge source-${escapeHtml(app.id)} ${extraClass}" title="${escapeHtml(app.label)}" aria-label="From ${escapeHtml(app.label)}">${app.icon || fallback}</span>`;
}

function avatarMarkup(chat, extraClass = "") {
  const fallback = `<span class="avatar-fallback">${escapeHtml(chat?.initials || "?")}</span>`;
  const image = chat?.avatar_url
    ? `<img class="avatar-image" src="${escapeHtml(chat.avatar_url)}" alt="" loading="lazy" referrerpolicy="no-referrer">`
    : "";
  return `<span class="avatar ${extraClass}">${fallback}${image}</span>`;
}

function bindAvatarFallbacks(root = document) {
  root.querySelectorAll(".avatar-image").forEach((image) => {
    image.addEventListener("error", () => image.remove(), { once: true });
  });
}

function updateHeaderAvatar(chat) {
  els.avatar.innerHTML = `<span class="avatar-fallback">${escapeHtml(chat?.initials || "?")}</span>${chat?.avatar_url ? `<img class="avatar-image" src="${escapeHtml(chat.avatar_url)}" alt="" referrerpolicy="no-referrer">` : ""}`;
  bindAvatarFallbacks(els.avatar);
}

function updateHeaderSource(chat) {
  const app = sourceApp(chat);
  els.sourceBadge.className = `source-app-badge source-${app.id}`;
  els.sourceBadge.title = app.label;
  els.sourceBadge.setAttribute("aria-label", `From ${app.label}`);
  els.sourceBadge.innerHTML = app.icon || `<span aria-hidden="true">${escapeHtml(app.label.slice(0, 1).toUpperCase())}</span>`;
}

function cleanUrl(value) {
  return value.replace(/[),.!?;:'\"]+$/, "");
}

function normalizedUrl(value) {
  const cleaned = cleanUrl(value);
  return /^https?:\/\//i.test(cleaned) ? cleaned : `https://${cleaned}`;
}

function urlsIn(text = "") {
  return [...String(text).matchAll(URL_PATTERN)].map((match) => normalizedUrl(match[0])).slice(0, 3);
}

function looksLikeImageUrl(url) {
  try {
    return /\.(?:avif|gif|jpe?g|png|webp)$/i.test(new URL(url).pathname);
  } catch (_) { return false; }
}

function linkifyText(text = "") {
  let html = "";
  let cursor = 0;
  for (const match of String(text).matchAll(URL_PATTERN)) {
    const label = cleanUrl(match[0]);
    const trailing = match[0].slice(label.length);
    html += escapeHtml(String(text).slice(cursor, match.index));
    html += `<a class="message-link" href="${escapeHtml(normalizedUrl(label))}" target="_blank" rel="noopener noreferrer">${escapeHtml(label)}</a>${escapeHtml(trailing)}`;
    cursor = match.index + match[0].length;
  }
  return html + escapeHtml(String(text).slice(cursor));
}

function linkPreview(url) {
  try {
    const parsed = new URL(url);
    const detail = `${parsed.pathname === "/" ? "" : parsed.pathname}${parsed.search}` || "Open link";
    return `<div class="url-preview">
      ${looksLikeImageUrl(url) ? `<img class="url-image-candidate" src="${escapeHtml(url)}" alt="Image shared from ${escapeHtml(parsed.hostname)}" loading="lazy" referrerpolicy="no-referrer">` : ""}
      <a class="link-card" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">
        <span class="link-domain">${escapeHtml(parsed.hostname.replace(/^www\./, ""))}</span>
        <span class="link-detail">${escapeHtml(detail)}</span>
        <span class="link-open" aria-hidden="true">↗</span>
      </a>
    </div>`;
  } catch (_) { return ""; }
}

function attachmentPreview(attachment) {
  const label = escapeHtml(attachment.name || "Attachment");
  if (attachment.is_image) {
    return `<a class="attachment-image" href="${escapeHtml(attachment.url)}" target="_blank" rel="noopener noreferrer">
      <span class="image-fallback">Image unavailable<br><small>${label}</small></span>
      <img src="${escapeHtml(attachment.url)}" alt="${label}" loading="lazy">
    </a>`;
  }
  return `<a class="attachment-file" href="${escapeHtml(attachment.url)}" target="_blank" rel="noopener noreferrer"><span aria-hidden="true">↗</span>${label}</a>`;
}

function messageContent(message) {
  const attachments = (message.attachments || []).map(attachmentPreview).join("");
  const text = message.has_text ? `<div class="message-text">${linkifyText(message.text)}</div>` : "";
  const previews = message.has_text ? urlsIn(message.text).map(linkPreview).join("") : "";
  const fallback = !message.has_text && !attachments ? `<div class="rich-fallback">${escapeHtml(message.text || "Attachment or rich message")}</div>` : "";
  return `${attachments}${text}${previews}${fallback}`;
}

function bindMediaFallbacks(pinToBottom = false) {
  els.messages.querySelectorAll(".url-image-candidate").forEach((image) => {
    const update = () => image.classList.toggle("loaded", image.naturalWidth > 0);
    image.addEventListener("load", update, { once: true });
    image.addEventListener("error", () => image.remove(), { once: true });
    if (image.complete) update();
  });
  els.messages.querySelectorAll(".attachment-image img").forEach((image) => {
    const loaded = () => {
      image.closest(".attachment-image")?.classList.add("loaded");
      if (pinToBottom) requestAnimationFrame(() => { els.scroll.scrollTop = els.scroll.scrollHeight; });
    };
    image.addEventListener("load", loaded, { once: true });
    image.addEventListener("error", () => image.remove(), { once: true });
    if (image.complete && image.naturalWidth > 0) loaded();
  });
}

function timeLabel(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  const today = new Date();
  if (date.toDateString() === today.toDateString()) return new Intl.DateTimeFormat([], { hour: "numeric", minute: "2-digit" }).format(date);
  const days = Math.floor((today - date) / 86400000);
  if (days < 7) return new Intl.DateTimeFormat([], { weekday: "short" }).format(date);
  return new Intl.DateTimeFormat([], { month: "short", day: "numeric" }).format(date);
}

async function api(path, options = {}) {
  const { timeoutMs = 30000, ...fetchOptions } = options;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(path, { ...fetchOptions, signal: controller.signal });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(body.detail || "Something went wrong.");
      error.status = response.status;
      throw error;
    }
    return body;
  } catch (error) {
    if (error.name === "AbortError") throw new Error("This request took longer than expected.");
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}

function categoryOf(chat) {
  return chat.classification?.category || "people";
}

function updateCounts() {
  const counts = { people: 0, attention: 0, spam: 0 };
  state.chats.forEach((chat) => { counts[categoryOf(chat)] += 1; });
  Object.entries(counts).forEach(([category, count]) => {
    const target = document.querySelector(`[data-count="${category}"]`);
    if (target) target.textContent = count;
  });
  const currentCategory = state.chats.filter((chat) => categoryOf(chat) === state.filter);
  const statusCounts = {
    unread: currentCategory.filter((chat) => chat.is_unread).length,
    reply: currentCategory.filter((chat) => chat.needs_reply).length,
  };
  Object.entries(statusCounts).forEach(([status, count]) => {
    const target = document.querySelector(`[data-status-count="${status}"]`);
    if (target) target.textContent = count;
  });
  const unreadTotal = state.chats.filter((chat) => chat.is_unread).length;
  document.title = unreadTotal ? `(${unreadTotal}) TotalMessage` : "TotalMessage — all your conversations";
}

function chatVersion(chat) {
  return `${chat.updated_at || ""}|${chat.preview || ""}|${chat.unread_count || 0}`;
}

function newestMessage(chat) {
  return chat?.messages?.[chat.messages.length - 1] || null;
}

function mergeLiveMessages(current, latest) {
  const messages = new Map(current.messages.map((message) => [String(message.id), message]));
  latest.messages.forEach((message) => messages.set(String(message.id), message));
  return [...messages.values()].sort((left, right) => {
    const byTime = Date.parse(left.sent_at || 0) - Date.parse(right.sent_at || 0);
    const bySequence = Number(left.sequence || 0) - Number(right.sequence || 0);
    return byTime || bySequence || String(left.id).localeCompare(String(right.id));
  });
}

function renderChats() {
  updateCounts();
  const query = state.query.toLowerCase();
  const chats = state.chats.filter((chat) => {
    const matchesSearch = `${chat.title} ${chat.preview}`.toLowerCase().includes(query);
    const matchesStatus = state.statusFilter === "all"
      || (state.statusFilter === "unread" && chat.is_unread)
      || (state.statusFilter === "reply" && chat.needs_reply);
    return matchesSearch && matchesStatus && categoryOf(chat) === state.filter;
  });
  if (!chats.length) {
    const label = CATEGORY_LABELS[state.filter];
    els.list.innerHTML = `<div class="list-message"><strong>No matching ${escapeHtml(label.toLowerCase())} messages here.</strong><br>${state.query ? "Try another search." : "Load older conversations to look farther back."}</div>${olderChatsButton()}`;
    bindOlderChatsButton();
    return;
  }
  els.list.innerHTML = chats.map((chat) => {
    const classification = chat.classification || {};
    const pending = classification.source === "pending";
    const status = chat.is_unread ? "unread" : chat.needs_reply ? "reply" : "";
    return `
      <button class="conversation ${chat.id === state.selectedId ? "active" : ""} ${status}" data-id="${escapeHtml(chat.id)}">
        <span class="avatar-card">
          ${avatarMarkup(chat)}
          ${sourceBadge(chat)}
        </span>
        <span class="conversation-copy">
          <span class="conversation-name">${escapeHtml(chat.title)}</span>
          <span class="conversation-preview">${escapeHtml(chat.preview)}</span>
        </span>
        <span class="conversation-meta">
          <span class="conversation-time">${timeLabel(chat.updated_at)}</span>
          ${status ? `<span class="message-status ${status}">${status === "unread" ? "Unread" : "Reply"}</span>` : pending ? '<span class="pending-dot" title="Waiting for API classification"></span>' : ""}
        </span>
      </button>`;
  }).join("") + olderChatsButton();
  els.list.querySelectorAll(".conversation").forEach((button) => button.addEventListener("click", () => selectChat(button.dataset.id)));
  bindAvatarFallbacks(els.list);
  bindOlderChatsButton();
}

function olderChatsButton() {
  if (!state.chatHasMore) return "";
  return `<button class="load-older load-conversations" id="olderChatsButton" type="button" ${state.loadingOlderChats ? "disabled" : ""}>${state.loadingOlderChats ? "Loading…" : "Load older conversations"}</button>`;
}

function bindOlderChatsButton() {
  $("#olderChatsButton")?.addEventListener("click", loadOlderChats);
}

function normalizedSender(value) {
  return String(value || "").trim().toLocaleLowerCase();
}

function isGroupConversation(chat) {
  if (chat.is_group) return true;
  if (sourceApp(chat).id !== "messenger") return false;
  const senders = [...new Set(chat.messages
    .filter((message) => !message.from_me && message.sender)
    .map((message) => normalizedSender(message.sender)))];
  if (senders.length > 1) return true;
  return senders.some((sender) => sender !== normalizedSender(chat.title));
}

function conversationSubtitle(chat) {
  if (!isGroupConversation(chat)) return chat.service;
  const participantCount = Number(chat.participants?.length || 0);
  const groupLabel = participantCount > 1 ? `${participantCount} people` : "Group";
  return `${groupLabel} · ${chat.service}`;
}

function renderMessages(chat, scrollToBottom = true) {
  const isGroup = isGroupConversation(chat);
  els.messages.innerHTML = chat.messages.map((message, index) => {
    const previous = chat.messages[index - 1];
    const startsIncomingRun = !message.from_me && (
      !previous
      || previous.from_me
      || normalizedSender(previous.sender) !== normalizedSender(message.sender)
    );
    const showSender = isGroup && startsIncomingRun;
    const continuation = isGroup && !message.from_me && !startsIncomingRun;
    return `
    <div class="message-row ${message.from_me ? "mine" : ""} ${continuation ? "continuation" : ""}">
      ${showSender ? `<div class="sender-label">${escapeHtml(message.sender || "Unknown sender")}</div>` : ""}
      <div class="bubble message-content">${messageContent(message)}</div>
      <div class="message-time">${timeLabel(message.sent_at)}</div>
    </div>`;
  }).join("");
  bindMediaFallbacks(scrollToBottom);
  els.olderMessages.classList.toggle("hidden", !chat.has_more);
  els.olderMessages.disabled = false;
  els.olderMessages.textContent = "Load older messages";
  if (scrollToBottom) requestAnimationFrame(() => requestAnimationFrame(() => { els.scroll.scrollTop = els.scroll.scrollHeight; }));
}

function renderRouting(classification) {
  const category = classification?.category || "people";
  els.routingCategory.textContent = CATEGORY_LABELS[category];
  els.routingReason.textContent = classification?.reason ? `· ${classification.reason}` : "";
  els.routingBar.dataset.category = category;
  els.routingBar.querySelectorAll("button[data-category]").forEach((button) => {
    button.classList.toggle("active", button.dataset.category === category);
  });
}

async function selectChat(id) {
  const cacheEpoch = state.cacheEpoch;
  const summary = state.chats.find((chat) => chat.id === id);
  const tracksMessenger = sourceApp(summary).id === "messenger";
  state.selectedId = id;
  renderChats();
  els.shell.classList.add("chat-open");
  els.empty.classList.add("hidden");
  els.scroll.classList.remove("hidden");
  els.composer.classList.remove("hidden");
  els.routingBar.classList.remove("hidden");
  els.messages.innerHTML = `<div class="list-message">Loading conversation…</div>`;
  els.sendStatus.textContent = "";
  try {
    const chat = await api(`/api/chats/${encodeURIComponent(id)}?limit=100`, { timeoutMs: 10000 });
    if (cacheEpoch !== state.cacheEpoch || state.selectedId !== id) return;
    state.selectedChat = chat;
    state.messageCursor = chat.next_cursor;
    els.title.textContent = chat.title;
    els.subtitle.textContent = conversationSubtitle(chat);
    updateHeaderAvatar(chat);
    updateHeaderSource(chat);
    const externalUrl = chat.external_url || "";
    els.externalChat.classList.toggle("hidden", !externalUrl);
    if (externalUrl) els.externalChat.href = externalUrl;
    const canSend = Boolean(chat.capabilities?.send);
    els.input.disabled = !canSend;
    els.send.disabled = !canSend;
    els.input.placeholder = canSend ? "Message" : (externalUrl ? "Open Messenger to reply" : "Connect Messages to reply");
    els.hint.textContent = canSend ? "Return to send · Shift + Return for a new line" : (chat.snapshot ? "Imported snapshot · open Messenger to reply" : "Read-only conversation");
    renderRouting(chat.classification);
    renderMessages(chat);
    if (tracksMessenger && state.messengerLive) scheduleMessengerRefresh(id, chat);
  } catch (error) {
    if (cacheEpoch !== state.cacheEpoch || state.selectedId !== id) return;
    els.externalChat.classList.add("hidden");
    els.messages.innerHTML = `<div class="list-message">${escapeHtml(error.message)}</div>`;
  }
}

function scheduleMessengerRefresh(id, chat) {
  clearTimeout(state.messengerRefreshTimer);
  if (!state.messengerLive) return;
  const lastRefresh = state.chatRefreshTimes.get(id) || 0;
  if (Date.now() - lastRefresh < 30000) return;
  state.messengerRefreshTimer = setTimeout(() => {
    if (state.selectedId !== id || !state.messengerLive) return;
    // Opening a conversation refreshes only the newest rendered viewport.
    // Older history is fetched exclusively through "Load older messages" so
    // the chat cannot jump backward during an ordinary open or resync.
    refreshMessengerChat(id, null);
  }, 250);
}

async function refreshMessengerChat(id, targetCount) {
  if (!state.messengerLive || state.refreshingChatIds.has(id)) return;
  const cacheEpoch = state.cacheEpoch;
  state.refreshingChatIds.add(id);
  beginMessengerActivity("Checking this Messenger chat for new messages…");
  let continueBackfill = false;
  try {
    const targetQuery = targetCount
      ? `?target_count=${encodeURIComponent(targetCount)}`
      : "";
    const result = await api(
      `/api/chats/${encodeURIComponent(id)}/sync${targetQuery}`,
      { method: "POST", timeoutMs: 180000 },
    );
    if (cacheEpoch !== state.cacheEpoch) return;
    state.chatRefreshTimes.set(id, Date.now());
    if (state.selectedId !== id) return;
    const latest = await api(`/api/chats/${encodeURIComponent(id)}?limit=100`, { timeoutMs: 10000 });
    if (cacheEpoch !== state.cacheEpoch || state.selectedId !== id) return;
    const wasNearBottom = els.scroll.scrollHeight - els.scroll.scrollTop - els.scroll.clientHeight < 100;
    if (state.selectedChat?.id === latest.id) {
      latest.messages = mergeLiveMessages(state.selectedChat, latest);
    }
    state.selectedChat = latest;
    state.messageCursor = latest.next_cursor;
    renderMessages(latest, wasNearBottom);
    continueBackfill = Boolean(
      targetCount
      &&
      latest.has_more
      && latest.messages.length < 100
      && result.sync?.added > 0
    );
  } catch (error) {
    if (error.status === 401 || error.status === 503) state.messengerLive = false;
    if (state.selectedId === id && !state.selectedChat?.messages?.length) {
      els.sendStatus.textContent = "Messenger could not refresh this conversation yet.";
    }
  } finally {
    state.refreshingChatIds.delete(id);
    endMessengerActivity();
    if (continueBackfill && state.selectedId === id) {
      const nextTarget = Math.min(100, targetCount + 25);
      setTimeout(() => refreshMessengerChat(id, nextTarget), 500);
    }
  }
}

async function loadOlderMessages() {
  if (!state.selectedChat?.has_more || state.selectedId === null || state.loadingOlderMessages) return;
  state.loadingOlderMessages = true;
  const selectedId = state.selectedId;
  const previousHeight = els.scroll.scrollHeight;
  const previousTop = els.scroll.scrollTop;
  els.olderMessages.disabled = true;
  els.olderMessages.textContent = "Loading…";
  const tracksMessenger = sourceApp(state.selectedChat).id === "messenger";
  if (tracksMessenger) beginMessengerActivity("Loading older Messenger messages…");
  try {
    const requestedCursor = state.messageCursor || "0";
    let page = await api(`/api/chats/${encodeURIComponent(selectedId)}?limit=100&cursor=${encodeURIComponent(requestedCursor)}`, { timeoutMs: 10000 });
    if (tracksMessenger && !page.messages.length && page.has_more) {
      const targetCount = Number(requestedCursor || 0) + 25;
      await api(
        `/api/chats/${encodeURIComponent(selectedId)}/sync?older=true&target_count=${encodeURIComponent(targetCount)}`,
        { method: "POST", timeoutMs: 180000 },
      );
      page = await api(`/api/chats/${encodeURIComponent(selectedId)}?limit=100&cursor=${encodeURIComponent(requestedCursor)}`, { timeoutMs: 10000 });
    }
    if (state.selectedId !== selectedId) return;
    state.selectedChat.messages = mergeLiveMessages(page, state.selectedChat);
    state.selectedChat.has_more = page.has_more;
    state.messageCursor = page.next_cursor;
    renderMessages(state.selectedChat, false);
    requestAnimationFrame(() => { els.scroll.scrollTop = previousTop + els.scroll.scrollHeight - previousHeight; });
  } catch (error) {
    els.sendStatus.textContent = error.message;
    els.olderMessages.disabled = false;
    els.olderMessages.textContent = "Try loading older messages again";
  } finally {
    state.loadingOlderMessages = false;
    if (tracksMessenger) endMessengerActivity();
  }
}

function setClassifierStatus(message, tone = "") {
  els.classifierStatus.className = `classifier-state ${tone}`;
  els.classifierStatus.innerHTML = `<span></span>${escapeHtml(message)}`;
}

function renderMessengerActivity() {
  const syncing = state.messengerActivityCount > 0 || state.messengerRemoteSyncing;
  const visible = state.messengerLive || syncing;
  els.messengerSyncStatus.classList.toggle("hidden", !visible);
  els.messengerSyncStatus.classList.toggle("syncing", syncing);
  els.messengerSyncStatus.querySelector("span:last-child").textContent = syncing
    ? (state.messengerActivityMessage || "Checking Messenger for new messages…")
    : "Messenger connected · checks for new messages automatically";
  els.refresh.classList.toggle("syncing", syncing);
  els.messengerSync.disabled = syncing;
  els.messengerDelete.disabled = syncing;
}

function beginMessengerActivity(message) {
  state.messengerActivityCount += 1;
  state.messengerActivityMessage = message;
  renderMessengerActivity();
}

function endMessengerActivity() {
  state.messengerActivityCount = Math.max(0, state.messengerActivityCount - 1);
  if (!state.messengerActivityCount) state.messengerActivityMessage = "";
  renderMessengerActivity();
}

async function sortInbox() {
  if (state.sorting) return;
  state.sorting = true;
  setClassifierStatus("Sorting new senders…", "working");
  try {
    const result = await api("/api/classifications/run", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ limit: 20 }), timeoutMs: 120000,
    });
    if (result.errors?.length) {
      setClassifierStatus(`Sorter paused: ${result.errors[0]}`, "warning");
    } else if (result.api_configured) {
      setClassifierStatus("Messages are sorted into People, Attention, and Spam", "ready");
    } else {
      setClassifierStatus("Rules active · add API key for uncertain senders", "warning");
    }
    if (result.classified > 0) await load(false);
  } catch (error) {
    setClassifierStatus(
      error.message.includes("longer than expected")
        ? "Sorting paused · messages remain available"
        : error.message,
      "warning",
    );
  } finally {
    state.sorting = false;
  }
}

async function load(runSorter = true) {
  const cacheEpoch = state.cacheEpoch;
  els.refresh.classList.add("loading");
  try {
    const [status, result, classifierStatus] = await Promise.all([
      api("/api/status"), api("/api/chats?limit=60"), api("/api/classifications/status"),
    ]);
    if (cacheEpoch !== state.cacheEpoch) return;
    state.mode = result.mode;
    state.chats = result.chats;
    state.chatCursor = result.next_cursor;
    state.chatHasMore = result.has_more;
    state.syncCursor = result.sync_cursor;
    state.capabilities = result.capabilities || {};
    state.classifier = classifierStatus;
    state.liveSyncReady = true;
    const iMessageConnected = Boolean(status.providers?.imessage?.connected);
    const messengerConnected = Boolean(status.providers?.messenger?.connected);
    const messengerCachePresent = Boolean(status.providers?.messenger?.metadata?.cache_present);
    const messengerBrowser = status.providers?.messenger?.metadata?.browser || {};
    const messengerLive = Boolean(messengerBrowser.authenticated && messengerBrowser.running);
    const messengerCanSync = messengerLive
      || Boolean(messengerBrowser.saved_login)
      || messengerBrowser.state === "awaiting_login";
    state.messengerLive = messengerLive;
    state.messengerRemoteSyncing = messengerBrowser.state === "syncing";
    if (state.messengerRemoteSyncing && !state.messengerActivityCount) {
      state.messengerActivityMessage = messengerBrowser.detail || "Messenger is syncing…";
    }
    state.chatHasMore = result.has_more || (messengerLive && state.messengerCanLoadMore);
    els.connection.classList.toggle("demo", !status.connected);
    els.connectionTitle.textContent = iMessageConnected && messengerLive
      ? "Messages + Messenger connected"
      : messengerLive ? "Messenger connected" : iMessageConnected ? "iMessage connected" : messengerConnected ? "Messenger snapshot" : "Preview mode";
    const contacts = result.contacts;
    els.connectionDetail.textContent = status.connected
      ? (contacts && contacts.state !== "ready" ? contacts.detail : (messengerLive ? (messengerBrowser.detail || "Messenger sync is live in a dedicated browser profile.") : messengerConnected ? "Saved Messenger history is read-only until you connect the browser." : "Messages stay local; only uncertain snippets use the API."))
      : "Grant Full Disk Access to load your chats.";
    els.messengerSetupButton.textContent = messengerLive ? "Messenger settings" : messengerConnected ? "Make Messenger live" : "Connect Messenger";
    els.messengerSetupTitle.textContent = messengerLive ? "Messenger connected" : "Connect Messenger";
    els.messengerConnect.textContent = messengerBrowser.state === "login_required" ? "Reconnect Messenger" : "Open Messenger login";
    els.messengerSync.classList.toggle("hidden", !messengerCanSync);
    els.messengerDelete.classList.toggle("hidden", !messengerCachePresent && !messengerLive);
    renderMessengerActivity();
    if (messengerBrowser.last_error) els.messengerSetupStatus.textContent = messengerBrowser.last_error;
    setClassifierStatus(
      classifierStatus.api_configured ? "Messages are sorted into People, Attention, and Spam" : "Basic sorting is on · add an API key for uncertain messages",
      classifierStatus.api_configured ? "ready" : "warning",
    );
    renderChats();
    if (state.selectedId && state.chats.some((chat) => chat.id === state.selectedId)) await selectChat(state.selectedId);
    if (runSorter) sortInbox();
  } catch (error) {
    els.list.innerHTML = `<div class="list-message">${escapeHtml(error.message)}</div>`;
  } finally {
    els.refresh.classList.remove("loading");
  }
}

async function liveSync() {
  if (!state.liveSyncReady || state.mode === "demo" || !state.capabilities?.sync || state.liveSyncing || document.visibilityState !== "visible") return;
  const cacheEpoch = state.cacheEpoch;
  state.liveSyncing = true;
  try {
    const sync = state.syncCursor ? `&sync_cursor=${encodeURIComponent(state.syncCursor)}` : "";
    const result = await api(`/api/chats?limit=60${sync}`, { timeoutMs: 10000 });
    if (cacheEpoch !== state.cacheEpoch) return;
    const messengerBrowser = result.browser || {};
    state.messengerRemoteSyncing = messengerBrowser.state === "syncing";
    if (state.messengerRemoteSyncing && !state.messengerActivityCount) {
      state.messengerActivityMessage = messengerBrowser.detail || "Messenger is syncing…";
    } else if (!state.messengerRemoteSyncing && !state.messengerActivityCount) {
      state.messengerActivityMessage = "";
    }
    renderMessengerActivity();
    if (result.unchanged) return;
    const previous = new Map(state.chats.map((chat) => [chat.id, chat]));
    const changedIncoming = result.chats.filter((chat) => {
      const old = previous.get(chat.id);
      return chat.needs_reply && (!old || chatVersion(old) !== chatVersion(chat));
    });

    const liveIds = new Set(result.chats.map((chat) => chat.id));
    const previouslyLoadedOlder = state.chats.filter((chat) => !liveIds.has(chat.id));
    state.mode = result.mode;
    state.syncCursor = result.sync_cursor;
    state.chats = [...result.chats, ...previouslyLoadedOlder];
    state.chatCursor = result.next_cursor ?? state.chatCursor;
    state.chatHasMore = result.has_more || previouslyLoadedOlder.length > 0;
    renderChats();

    const selectedSummary = result.chats.find((chat) => chat.id === state.selectedId);
    const oldSelectedSummary = previous.get(state.selectedId);
    if (state.selectedChat && selectedSummary && (!oldSelectedSummary || chatVersion(selectedSummary) !== chatVersion(oldSelectedSummary))) {
      const wasNearBottom = els.scroll.scrollHeight - els.scroll.scrollTop - els.scroll.clientHeight < 100;
      const oldNewest = newestMessage(state.selectedChat);
      const latest = await api(`/api/chats/${encodeURIComponent(state.selectedId)}?limit=100`, { timeoutMs: 10000 });
      if (cacheEpoch !== state.cacheEpoch) return;
      latest.messages = mergeLiveMessages(state.selectedChat, latest);
      latest.has_more = state.selectedChat.has_more || latest.has_more;
      state.messageCursor = latest.next_cursor;
      state.selectedChat = latest;
      els.title.textContent = latest.title;
      els.subtitle.textContent = conversationSubtitle(latest);
      updateHeaderAvatar(latest);
      updateHeaderSource(latest);
      renderRouting(latest.classification);
      renderMessages(latest, wasNearBottom);
      const latestNewest = newestMessage(latest);
      if (latestNewest && String(latestNewest.id) !== String(oldNewest?.id) && !latestNewest.from_me) {
        els.sendStatus.textContent = wasNearBottom ? "New message received" : "New message below";
      }
    }

    if (changedIncoming.some((chat) => chat.classification?.source === "pending")) sortInbox();
  } catch (_) {
    // A transient database lock or sleeping Mac should not replace the inbox with an error.
  } finally {
    state.liveSyncing = false;
  }
}

async function loadOlderChats() {
  if (!state.chatHasMore || state.loadingOlderChats) return;
  const cacheEpoch = state.cacheEpoch;
  state.loadingOlderChats = true;
  let tracksMessenger = false;
  renderChats();
  try {
    if (state.messengerLive && state.messengerCanLoadMore) {
      tracksMessenger = true;
      beginMessengerActivity("Loading older Messenger conversations…");
      const remote = await api("/api/providers/messenger/conversations/older", { method: "POST", timeoutMs: 180000 });
      if (cacheEpoch !== state.cacheEpoch) return;
      if (!remote.sync?.added) state.messengerCanLoadMore = false;
    }
    const cursor = state.chatCursor || String(state.chats.length);
    const result = await api(`/api/chats?limit=60&cursor=${encodeURIComponent(cursor)}`);
    if (cacheEpoch !== state.cacheEpoch) return;
    const known = new Set(state.chats.map((chat) => chat.id));
    state.chats.push(...result.chats.filter((chat) => !known.has(chat.id)));
    state.chatCursor = result.next_cursor;
    state.chatHasMore = result.has_more || (state.messengerLive && state.messengerCanLoadMore);
  } catch (error) {
    els.connectionDetail.textContent = error.message;
  } finally {
    if (tracksMessenger) endMessengerActivity();
    state.loadingOlderChats = false;
    renderChats();
  }
}

els.scroll.addEventListener("scroll", () => {
  if (els.scroll.scrollTop < 80) loadOlderMessages();
});

els.list.addEventListener("scroll", () => {
  if (els.list.scrollHeight - els.list.scrollTop - els.list.clientHeight < 120) loadOlderChats();
});

function showMessengerSetup() {
  els.messengerSetup.classList.remove("hidden");
}

async function connectMessenger() {
  els.messengerConnect.disabled = true;
  els.messengerSetupStatus.textContent = "Opening a dedicated Chrome window…";
  try {
    await api("/api/providers/messenger/connect", { method: "POST", timeoutMs: 90000 });
    els.messengerSetupStatus.textContent = "Sign in and complete any security prompts in Chrome, then press Sync now.";
    els.messengerSync.classList.remove("hidden");
  } catch (error) {
    els.messengerSetupStatus.textContent = error.message;
  } finally {
    els.messengerConnect.disabled = false;
  }
}

async function syncMessenger() {
  beginMessengerActivity("Checking Messenger login and syncing recent conversations…");
  els.messengerSetupStatus.textContent = "Checking login and syncing Messenger…";
  try {
    const result = await api("/api/providers/messenger/sync", { method: "POST", timeoutMs: 4 * 60 * 1000 });
    els.messengerSetupStatus.textContent = `Synced ${result.sync.conversations} recent conversations.`;
    await load(true);
  } catch (error) {
    els.messengerSetupStatus.textContent = error.message;
  } finally {
    endMessengerActivity();
  }
}

function clearSelectedChat() {
  clearTimeout(state.messengerRefreshTimer);
  state.messengerRefreshTimer = null;
  state.selectedId = null;
  state.selectedChat = null;
  state.messageCursor = null;
  state.loadingOlderMessages = false;
  state.pendingSend = null;
  els.shell.classList.remove("chat-open");
  els.empty.classList.remove("hidden");
  els.scroll.classList.add("hidden");
  els.composer.classList.add("hidden");
  els.routingBar.classList.add("hidden");
  els.externalChat.classList.add("hidden");
  els.messages.innerHTML = "";
  els.title.textContent = "Select a conversation";
  els.subtitle.textContent = "iMessage";
  els.avatar.textContent = "—";
  els.sendStatus.textContent = "";
}

async function deleteMessengerData() {
  const confirmed = window.confirm(
    "Permanently delete every locally stored Messenger chat, message, attachment reference, copied export, and timestamp? Nothing will be synced afterward. Your dedicated Messenger login will remain available.",
  );
  if (!confirmed) return;

  state.cacheEpoch += 1;
  state.liveSyncReady = false;
  state.liveSyncing = false;
  state.syncCursor = null;
  state.chatCursor = null;
  state.chatHasMore = false;
  state.messengerCanLoadMore = true;
  state.refreshingChatIds.clear();
  state.chatRefreshTimes.clear();
  state.chats = state.chats.filter((chat) => sourceApp(chat).id !== "messenger");
  clearSelectedChat();
  renderChats();

  beginMessengerActivity("Deleting all local Messenger data…");
  els.messengerSetupStatus.textContent = "Deleting all cached Messenger data. Nothing is being retained…";
  try {
    const result = await api("/api/providers/messenger/cache", { method: "DELETE", timeoutMs: 5 * 60 * 1000 });
    const deleted = result.deleted || {};
    els.messengerSetupStatus.textContent = `Deleted ${deleted.chats || 0} chats and ${deleted.messages || 0} messages. Messenger data is empty; press Sync now when you want to fetch it again.`;
    await load(false);
  } catch (error) {
    els.messengerSetupStatus.textContent = error.message;
    await load(false);
  } finally {
    endMessengerActivity();
  }
}

els.search.addEventListener("input", (event) => { state.query = event.target.value; renderChats(); });
document.addEventListener("keydown", (event) => {
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") { event.preventDefault(); els.search.focus(); }
});
document.querySelectorAll(".inbox-tab").forEach((button) => button.addEventListener("click", () => {
  document.querySelectorAll(".inbox-tab").forEach((item) => {
    item.classList.remove("active"); item.setAttribute("aria-selected", "false");
  });
  button.classList.add("active"); button.setAttribute("aria-selected", "true");
  state.filter = button.dataset.filter; renderChats();
}));
document.querySelectorAll(".status-filter").forEach((button) => button.addEventListener("click", () => {
  document.querySelectorAll(".status-filter").forEach((item) => item.classList.remove("active"));
  button.classList.add("active"); state.statusFilter = button.dataset.status; renderChats();
}));
els.olderMessages.addEventListener("click", loadOlderMessages);
els.routingBar.querySelectorAll("button[data-category]").forEach((button) => button.addEventListener("click", async () => {
  if (state.selectedId === null) return;
  try {
    const result = await api(`/api/chats/${encodeURIComponent(state.selectedId)}/classification`, {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ category: button.dataset.category }),
    });
    const chat = state.chats.find((item) => item.id === state.selectedId);
    if (chat) chat.classification = result.classification;
    if (state.selectedChat) state.selectedChat.classification = result.classification;
    renderRouting(result.classification); renderChats();
    els.sendStatus.textContent = `Moved to ${CATEGORY_LABELS[result.classification.category]}`;
  } catch (error) { els.sendStatus.textContent = error.message; }
}));
els.refresh.addEventListener("click", () => load(true));
els.messengerSetupButton.addEventListener("click", showMessengerSetup);
els.messengerSetupClose.addEventListener("click", () => els.messengerSetup.classList.add("hidden"));
els.messengerConnect.addEventListener("click", connectMessenger);
els.messengerSync.addEventListener("click", syncMessenger);
els.messengerDelete.addEventListener("click", deleteMessengerData);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") liveSync();
});
els.back.addEventListener("click", () => els.shell.classList.remove("chat-open"));
els.input.addEventListener("input", () => { els.input.style.height = "auto"; els.input.style.height = `${Math.min(els.input.scrollHeight, 130)}px`; });
els.input.addEventListener("keydown", (event) => { if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); els.composer.requestSubmit(); } });
els.composer.addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = els.input.value.trim();
  if (!text || state.selectedId === null) return;
  const chatId = state.selectedId;
  const previous = state.pendingSend;
  const requestId = previous?.chatId === chatId && previous?.text === text
    ? previous.requestId
    : (globalThis.crypto?.randomUUID?.() || `send-${Date.now()}-${Math.random().toString(36).slice(2)}`);
  state.pendingSend = { chatId, text, requestId };
  els.send.disabled = true; els.sendStatus.textContent = "Sending…";
  try {
    const result = await api(`/api/chats/${encodeURIComponent(chatId)}/messages`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, request_id: requestId }),
    });
    if (state.pendingSend?.requestId === requestId) state.pendingSend = null;
    if (result.state === "confirmed") {
      if (state.selectedId === chatId) {
        if (els.input.value.trim() === text) {
          els.input.value = ""; els.input.style.height = "auto";
        }
        await selectChat(chatId);
        els.sendStatus.textContent = "Sent";
      }
    } else if (state.selectedId === chatId) {
      els.sendStatus.textContent = `Failed: ${result.error || "Messages did not confirm the send."}`;
    }
  } catch (error) {
    if (state.selectedId === chatId) {
      els.sendStatus.textContent = `${error.message} Retry will safely check the same send.`;
    }
  }
  finally { els.send.disabled = !state.selectedChat?.capabilities?.send; }
});

load(true);
setInterval(liveSync, LIVE_SYNC_INTERVAL_MS);
