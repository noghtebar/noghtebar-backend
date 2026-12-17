(() => {
  if (document.querySelector("[data-ops-live]")) {
    const edited = new WeakSet();
    let refreshing = false;
    document.addEventListener("input", (event) => {
      const region = event.target.closest("[data-ops-live]");
      if (region) edited.add(region);
    });
    const timer = setInterval(async () => {
      if (refreshing || document.hidden) return;
      refreshing = true;
      try {
        const response = await fetch(window.location.href, { cache: "no-store" });
        if (!response.ok || response.redirected) return;
        const parsed = new DOMParser().parseFromString(await response.text(), "text/html");
        const updates = new Map(Array.from(parsed.querySelectorAll("[data-ops-live]"),
          region => [region.dataset.opsLive, region]));
        for (const region of document.querySelectorAll("[data-ops-live]")) {
          if (edited.has(region) || region.contains(document.activeElement)) continue;
          const updated = updates.get(region.dataset.opsLive);
          if (updated && region.innerHTML !== updated.innerHTML) region.replaceWith(updated);
        }
      } catch {
        // Retry on the next interval.
      } finally {
        refreshing = false;
      }
    }, 5000);
    addEventListener("pagehide", () => clearInterval(timer), { once: true });
  }
  const chat = document.querySelector("[data-live-chat]");
  const tickets = new Map(
    Array.from(document.querySelectorAll("[data-live-ticket]"), (row) => [
      Number(row.dataset.liveTicket), row,
    ]),
  );
  if (!chat && !tickets.size) return;

  const picker = chat?.querySelector("[data-chat-channel]");
  const history = chat?.querySelector("[data-live-messages]");
  const status = chat?.querySelector("[data-chat-status]");
  const form = chat?.querySelector("[data-send-chat]");
  const selectedTicket = document.querySelector("[data-live-ticket][data-selected]");
  let socket;
  let ready = false;
  let retry;
  let subscribeTimer;
  let delay = 500;
  let lastSync = Date.now();
  let readVersion = 0;

  function renderMessages(list, rows) {
    list.replaceChildren(...rows.map(({ author_name, body }) => {
      const item = document.createElement("li");
      item.textContent = author_name ? `${author_name}: ${body}` : body;
      return item;
    }));
  }

  async function readJSON(url, options = {}) {
    const response = await fetch(url, { cache: "no-store", ...options });
    if (!response.ok) {
      const error = new Error(`HTTP ${response.status}`);
      error.status = response.status;
      throw error;
    }
    return response.json();
  }

  async function refreshChat() {
    if (!chat) return;
    const version = ++readVersion;
    try {
      const messages = await readJSON(`${chat.dataset.url}?channel=${picker.value}`);
      if (version === readVersion) {
        renderMessages(history, messages);
        status.textContent = "";
      }
    } catch (error) {
      if (version !== readVersion) return;
      if ([401, 403, 404].includes(error.status)) history.replaceChildren();
      status.textContent = "دریافت گفت‌وگو ممکن نشد.";
    }
  }

  const ticketReads = new WeakMap();
  async function refreshTicket(row) {
    const version = (ticketReads.get(row) || 0) + 1;
    ticketReads.set(row, version);
    try {
      const ticket = await readJSON(row.dataset.url);
      if (ticketReads.get(row) !== version) return;
      renderMessages(row.querySelector("[data-live-messages]"), ticket.messages);
      row.querySelector("[data-ticket-status]").textContent = ticket.status === "closed" ? "بسته" : "باز";
      if (ticket.status === "closed") row.querySelector("[data-ticket-actions]")?.remove();
    } catch (error) {
      if (ticketReads.get(row) === version && [401, 403, 404].includes(error.status)) {
        row.replaceChildren();
      }
    }
  }

  function reconcile() {
    lastSync = Date.now();
    void refreshChat();
    if (selectedTicket) void refreshTicket(selectedTicket);
  }

  function subscribe() {
    if (!ready || !chat) return;
    clearTimeout(subscribeTimer);
    subscribeTimer = setTimeout(() => {
      if (socket.readyState !== WebSocket.OPEN) return;
      socket.send(JSON.stringify({
        type: "chat.subscribe", resource_id: Number(chat.dataset.liveChat), channel: picker.value,
      }));
    }, 150);
  }

  function connect() {
    const url = new URL("/ws/v1/events/", location.href);
    url.searchParams.set("panel", "operator");
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    socket = new WebSocket(url);
    socket.onmessage = ({ data }) => {
      let event;
      try { event = JSON.parse(data); } catch { return; }
      if (event.v !== 1) return;
      if (event.type === "ready") {
        ready = true;
        delay = 500;
        subscribe();
        reconcile();
      } else if (
        Number(chat?.dataset.liveChat) === event.resource_id &&
        picker.value === event.channel &&
        ["shipment.messages.changed", "chat.subscribed"].includes(event.type)
      ) {
        void refreshChat();
      } else if (event.type === "ticket.changed" && tickets.has(event.resource_id)) {
        void refreshTicket(tickets.get(event.resource_id));
      }
    };
    socket.onclose = ({ code }) => {
      ready = false;
      if (code === 4401 || code === 4403) return;
      retry = setTimeout(connect, delay * (1 + Math.random() / 3));
      delay = Math.min(delay * 2, 30000);
    };
  }

  picker?.addEventListener("change", () => {
    history.replaceChildren();
    subscribe();
    void refreshChat();
  });

  form?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = form.querySelector("button");
    if (button.disabled) return;
    const { body, csrfmiddlewaretoken } = form.elements;
    if (!body.value.trim()) return;
    button.disabled = true;
    try {
      await readJSON(chat.dataset.url, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrfmiddlewaretoken.value },
        body: JSON.stringify({ body: body.value, channel: picker.value }),
      });
      body.value = "";
      await refreshChat();
    } catch {
      status.textContent = "ارسال پیام ممکن نشد. متن پیام برای تلاش دوباره حفظ شد.";
    } finally {
      button.disabled = false;
    }
  });

  const syncWhenVisible = () => { if (!document.hidden) reconcile(); };
  document.addEventListener("visibilitychange", syncWhenVisible);
  window.addEventListener("online", syncWhenVisible);
  setInterval(() => {
    if (Date.now() - lastSync >= (ready ? 60000 : 15000)) syncWhenVisible();
  }, 5000);
  window.addEventListener("pagehide", () => {
    clearTimeout(retry);
    clearTimeout(subscribeTimer);
    socket.onclose = null;
    socket.close();
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      reconcile();
      connect();
    }
  });
  reconcile();
  connect();
})();
