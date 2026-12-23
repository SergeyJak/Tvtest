"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const fmt = new Intl.NumberFormat("ru-RU");
  const app = $("app");
  const loginScreen = $("login-screen");
  const state = {overview: null, channels: [], epgStatus: "", page: 0, size: 50, lastCatalog: 0, view: "overview", busy: false, cdnHome: null, cdnChannelByHome: {}};
  const views = {stability:"СТАБИЛЬНОСТЬ", overview:"ОБЗОР", cdn:"CDN-МОНИТОР", channels:"КАНАЛЫ", epg:"ТЕЛЕПРОГРАММА", tv:"КАБИНЕТЫ ТВ", history:"ПРОСМОТРЫ", incidents:"ОШИБКИ И ЗАВИСАНИЯ", system:"ДИАГНОСТИКА"};

  function text(id, value) {
    const node = $(id);
    if (node) node.textContent = value === null || value === undefined ? "—" : String(value);
  }
  function n(value) { return value === null || value === undefined ? "—" : fmt.format(value); }
  function requestLoad(source) {
    if (source?.upstream_requests_active == null || source.upstream_request_limit == null) return "—";
    return n(source.upstream_requests_active) + " / " + n(source.upstream_request_limit);
  }
  function subscriptionLoad(source) {
    if (source?.subscription_streams_active == null || source.subscription_stream_limit == null) return "—";
    return n(source.subscription_streams_active) + " / " + n(source.subscription_stream_limit);
  }
  function bytes(value) {
    if (!value && value !== 0) return "—";
    return value < 1048576 ? Math.round(value / 1024) + " КБ" : (value / 1048576).toFixed(1).replace(".", ",") + " МБ";
  }
  function date(value) {
    if (!value) return "—";
    const parsed = new Date(value);
    return Number.isFinite(parsed.getTime()) ? parsed.toLocaleString("ru-RU", {day:"2-digit", month:"short", hour:"2-digit", minute:"2-digit"}) : "—";
  }
  function pct(covered, total) {
    return Number.isInteger(covered) && total > 0 ? Math.round(1000 * covered / total) / 10 : null;
  }
  function view(name) {
    if (!views[name]) return;
    state.view = name;
    for (const key of Object.keys(views)) $("view-" + key).hidden = key !== name;
    document.querySelectorAll(".nav-button").forEach(button => button.classList.toggle("active", button.dataset.target === name));
    text("crumb", views[name]);
    if (name === "channels") renderChannels();
    if (name === "epg") renderGroups();
    if (name === "tv") loadTvProfiles();
    if (name === "stability") loadStability();
    if (name === "history") loadHistory();
    if (name === "incidents") loadIncidents();
  }
  function showLogin() {
    closePreview();
    state.overview = null;
    cpuHistory.length = 0;
    stabilityRequest++;
    resetStability();
    text("stability-reset-status", "");
    state.cdnHome = null;
    state.cdnChannelByHome = {};
    $("connection-error").hidden = true;
    state.channels = [];
    $("profiles-container").replaceChildren();
    app.hidden = true;
    historyPages.rank = historyPages.recent = 0;
    historyRequest++;
    historySelection = null;
    $("history-events").hidden = true;
    loginScreen.hidden = false;
    $("password").value = "";
    $("password").focus();
  }
  function showApp() {
    loginScreen.hidden = true;
    app.hidden = false;
  }
  async function api(path, options) {
    const request = Object.assign({credentials:"same-origin", cache:"no-store"}, options || {});
    const controller = new AbortController();
    const timeout = request.method ? null : setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch("/admin/api/" + path, {...request, signal: controller.signal});
      if (response.status === 401 && path !== "login") { showLogin(); throw new Error("Требуется вход"); }
      if (!response.ok) { const details = await response.json().catch(() => ({})); throw new Error(details.error && /[а-яА-Я]/.test(details.error) ? details.error : "HTTP " + response.status); }
      return await response.json();
    } finally {
      clearTimeout(timeout);
    }
  }
  function badge(id, value, isBad) {
    const node = $(id);
    node.textContent = value;
    node.classList.toggle("danger", !!isBad);
  }
  function element(tag, cls, value) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (value !== undefined) node.textContent = value;
    return node;
  }
  function storage(value) {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return "—";
    const amount = Number(value);
    if (amount < 1024) return Math.round(amount) + " Б";
    if (amount < 1048576) return (amount / 1024).toFixed(1).replace(".", ",") + " КБ";
    if (amount < 1073741824) return (amount / 1048576).toFixed(1).replace(".", ",") + " МБ";
    return (amount / 1073741824).toFixed(2).replace(".", ",") + " ГБ";
  }
  function rate(value) { return value === null || value === undefined ? "—" : storage(value) + "/с"; }
  function percentLabel(value) {
    return value === null || value === undefined || !Number.isFinite(Number(value))
      ? "—" : Number(value).toLocaleString("ru-RU", {maximumFractionDigits:1}) + "%";
  }
  function resourceBar(id, value) {
    const bar = $(id);
    if (!bar) return;
    const available = value !== null && value !== undefined && Number.isFinite(Number(value));
    const pctValue = available ? Math.max(0, Math.min(100, Number(value))) : 0;
    bar.style.width = pctValue + "%";
    bar.classList.toggle("high", available && Number(value) >= 85);
    bar.classList.toggle("critical", available && Number(value) >= 95);
    bar.parentElement.setAttribute("role", "progressbar");
    bar.parentElement.setAttribute("aria-valuemin", "0");
    bar.parentElement.setAttribute("aria-valuemax", "100");
    bar.parentElement.setAttribute("aria-valuenow", available ? String(Math.round(pctValue)) : "0");
    bar.parentElement.setAttribute("aria-valuetext", available ? percentLabel(value) : "Нет данных");
  }
  const cpuHistory = [];
  function renderCpuHistory(data) {
    const sample = data.resources?.sampled_at;
    const value = data.resources?.vps?.cpu_percent;
    if (data.connection_lost || !Number.isFinite(sample) ||
        !Number.isFinite(value) || value < 0 || value > 100) {
      cpuHistory.length = 0;
    } else {
      const last = cpuHistory.at(-1);
      if (!last || sample > last.time) {
        cpuHistory.push({time: sample, value});
        while (cpuHistory.length > 21 || sample - cpuHistory[0].time > 300)
          cpuHistory.shift();
      }
    }
    const graph = $("cpu-history");
    const count = cpuHistory.length;
    const start = cpuHistory[0]?.time ?? 0;
    const span = (cpuHistory.at(-1)?.time ?? 0) - start;
    const points = cpuHistory.map(point =>
      String(Math.round((span ? 100 * (point.time - start) / span : 50) * 100) / 100) +
      "," + String(100 - point.value)).join(" ");
    graph.querySelector("polyline").setAttribute("points", points);
    const dot = graph.querySelector("circle");
    dot.toggleAttribute("hidden", count !== 1);
    if (count === 1) dot.setAttribute("cy", String(100 - cpuHistory[0].value));
    // A single real sample remains visible as a dot instead of a fabricated line.
    graph.dataset.samples = count;
    graph.setAttribute("aria-label", count ? "CPU: " + count + " замеров за " + span + " с" : "График CPU: нет замеров");
    text("cpu-history-note", count > 1 ? span + " с · " + count + " зам." :
      count ? "1 замер · ждём следующий" : "Нет замеров");
  }
  function updateResources(data) {
    const vps = data.resources?.vps || {};
    const service = data.resources?.service || {};
    const gateway = service.gateway || {};
    const admin = service.admin || {};
    const ram = vps.memory || {};
    const disk = vps.disk || {};
    text("vps-cpu", percentLabel(vps.cpu_percent));
    text("vps-ram", percentLabel(ram.percent));
    text("vps-ram-detail", ram.total_bytes === undefined ? "Нет данных" :
         storage(ram.used_bytes) + " / " + storage(ram.total_bytes));
    text("vps-disk", percentLabel(disk.percent));
    text("vps-disk-detail", disk.total_bytes === undefined ? "Нет данных" :
         storage(disk.used_bytes) + " / " + storage(disk.total_bytes));
    text("vps-load", vps.load_1m === null || vps.load_1m === undefined ? "—" :
         Number(vps.load_1m).toLocaleString("ru-RU") +
         (vps.cores ? " / " + vps.cores + " CPU" : ""));
    text("vps-rx", rate(vps.rx_bytes_per_second));
    text("vps-tx", rate(vps.tx_bytes_per_second));
    renderCpuHistory(data);
    resourceBar("vps-cpu-bar", vps.cpu_percent);
    resourceBar("vps-ram-bar", ram.percent);
    resourceBar("vps-disk-bar", disk.percent);
    text("service-cpu", percentLabel(gateway.cpu_percent));
    text("service-ram", storage(gateway.rss_bytes));
    const serviceShare = ram.total_bytes && gateway.rss_bytes !== null &&
                         gateway.rss_bytes !== undefined
      ? (100 * gateway.rss_bytes / ram.total_bytes) : null;
    resourceBar("service-cpu-bar", gateway.cpu_percent);
    resourceBar("service-ram-bar", serviceShare);
    text("service-cache", !data.gateway_online || data.cached_mib == null ? "—" :
         Number(data.cached_mib).toLocaleString("ru-RU") + " МБ");
    text("service-stalled", n(data.stalled_streams));
    text("service-admin-ram", storage(admin.rss_bytes));
    text("service-admin-cpu", percentLabel(admin.cpu_percent));
    text("service-health", data.gateway_online ? "● На связи" : "● Нет связи");
    text("sys-vps-cpu", percentLabel(vps.cpu_percent));
    text("sys-vps-ram", percentLabel(ram.percent));
    text("sys-vps-disk", percentLabel(disk.percent));
    text("sys-service-cpu", percentLabel(gateway.cpu_percent));
    text("sys-service-ram", storage(gateway.rss_bytes));
    const cabins = $("service-cabins");
    cabins.replaceChildren();
    if (!data.gateway_online || !data.cabins?.length) {
      cabins.append(element("div", "resource-note", "Кабинеты недоступны для мониторинга"));
    } else {
      data.cabins.forEach(item => {
        const row = element("div", "resource-cabin");
        row.append(element("span", "", item.name || "Кабинет " + item.slot));
        row.append(element("strong", "", "Потоки " + subscriptionLoad(item) + " · HTTP " + requestLoad(item) + " · В очереди: " + n(item.upstream_requests_waiting)));
        cabins.append(row);
      });
    }
  }
  function isLiveCdn(report) {
    return !!report && !!state.overview?.gateway_online &&
      (report.tuned ?? (report.seconds_since_last_probe == null || report.seconds_since_last_probe < 35));
  }
  let previewHls = null, previewActive = null, previewSerial = 0;
  let previewPoll = null, previewAbort = null;
  function closePreview() {
    previewSerial++;
    previewActive = null;
    clearInterval(previewPoll); previewPoll = null;
    if (previewAbort) { previewAbort.abort(); previewAbort = null; }
    if (previewHls) { previewHls.destroy(); previewHls = null; }
    const video = $("preview-video"), dialog = $("stream-preview");
    if (video && typeof video.pause === "function") { video.pause(); video.removeAttribute("src"); video.load(); }
    if (dialog?.open) dialog.close();
  }
  function previewFailed(message) {
    closePreview();
    window.alert(message);
  }
  function updatePreviewDetails(data) {
    if (!previewActive) return;
    const report = (data?.multi_cdn || []).find(item => isLiveCdn(item) &&
      (item.preview_id === previewActive || item.viewer_devices?.some(device => device.preview_id === previewActive)));
    if (!report) { text("preview-details", "Текущие параметры неизвестны"); return; }
    const selected = report.selected_cabinet;
    const source = (report.sources || []).find(item => item.cabinet === selected);
    const cabin = (data.cabins || []).find(item => item.slot === selected);
    const parts = ["CDN: " + (cabin?.name || "Кабинет " + selected)];
    if (source?.buffer_seconds != null) parts.push("Буфер: " + duration(source.buffer_seconds));
    if (source?.errors != null) parts.push("Ошибок CDN: " + n(source.errors));
    text("preview-details", parts.join(" · "));
  }
  function openPreview(id, name) {
    if (!/^[0-9a-f]{24}$/.test(id)) return;
    closePreview();
    const dialog = $("stream-preview"), video = $("preview-video");
    if (!dialog || typeof dialog.showModal !== "function") return window.alert("Браузер не поддерживает окно просмотра.");
    const serial = previewSerial;
    const url = "/admin/api/preview/" + id + "/index.m3u8";
    previewActive = id;
    text("preview-title", name);
    updatePreviewDetails(state.overview);
    text("preview-status", "Подключение к опубликованному буферу…");
    dialog.showModal();
    video.muted = true;
    const play = () => { if (serial === previewSerial) video.play().catch(() => {}); };
    if (video.canPlayType("application/vnd.apple.mpegurl")) {
      video.src = url;
      play();
    } else if (window.Hls && window.Hls.isSupported()) {
      const hls = previewHls = new window.Hls({enableWorker:false, lowLatencyMode:false,
        maxBufferLength:18, maxMaxBufferLength:24, backBufferLength:12, liveSyncDurationCount:3});
      hls.on(window.Hls.Events.MANIFEST_PARSED, play);
      hls.on(window.Hls.Events.ERROR, (_event, data) => {
        if (serial !== previewSerial) return;
        if (data.fatal) previewFailed("Поток недоступен или формат видео не поддерживается браузером.");
      });
      hls.loadSource(url);
      hls.attachMedia(video);
    } else {
      previewFailed("Этот браузер не поддерживает HLS-видео.");
      return;
    }
    // A separate read-only probe stops the preview on retune or expired
    // admin session, even if the media player has buffered old video.
    let checking = false;
    previewPoll = setInterval(async () => {
      if (checking || serial !== previewSerial) return;
      checking = true;
      const controller = previewAbort = new AbortController();
      const timer = setTimeout(() => controller.abort(), 4000);
      try {
        const response = await fetch(url, {method:"HEAD", credentials:"same-origin", cache:"no-store", signal:controller.signal});
        if (serial !== previewSerial) return;
        if (response.status === 401) { showLogin(); return; }
        if (response.status === 404) previewFailed("Клиент завершил просмотр или переключил канал.");
      } catch (_error) {} finally {
        clearTimeout(timer);
        if (previewAbort === controller) previewAbort = null;
        checking = false;
      }
    }, 5000);
  }
  $("preview-close")?.addEventListener("click", closePreview);
  $("stream-preview")?.addEventListener("cancel", event => { event.preventDefault(); closePreview(); });
  $("stream-preview")?.addEventListener("close", () => { if (previewActive && !$("stream-preview").open) closePreview(); });
  $("preview-video")?.addEventListener("playing", () => text("preview-status", "Воспроизведение опубликованного потока"));
  $("preview-video")?.addEventListener("waiting", () => text("preview-status", "Ожидание видеосегментов…"));
  $("preview-video")?.addEventListener("error", () => { if (previewActive) previewFailed("Не удалось воспроизвести поток в браузере."); });
  window.addEventListener?.("pagehide", closePreview);
  function playlistAge(session) {
    const age = session.last_playlist_progress_seconds;
    return typeof age === "number" && Number.isFinite(age) && age >= 0 ? age : null;
  }
  function isOutputDelayed(session) {
    return (playlistAge(session) ?? 0) >= 18;
  }
  function topologyNode(icon, title, detail, health) {
    const node = element("div", "topology-node");
    node.dataset.health = health;
    const medal = element("span", "topology-icon");
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", "#" + icon);
    svg.append(use);
    medal.append(svg);
    const copy = element("div", "topology-copy");
    copy.append(element("strong", "", title), element("small", "", detail));
    node.append(medal, copy);
    return node;
  }
  function renderTopology(data, sessions, items, names) {
    const sources = $("map-sources"), viewers = $("map-viewers");
    sources.replaceChildren();
    viewers.replaceChildren();
    for (const row of [sources, viewers]) {
      row.dataset.count = "0";
      row.style.removeProperty("--map-columns");
      row.style.removeProperty("--bus-width");
    }
    $("topology-map").dataset.online = String(!!data.gateway_online);
    const gateway = $("map-gateway");
    gateway.dataset.health = data.gateway_online ? "selected" : "unknown";
    text("map-gateway-status", data.gateway_online ? "Шлюз на связи" : "Нет связи со шлюзом");
    text("map-gateway-detail", data.gateway_online && data.delay_seconds != null
      ? "Настроенная задержка · " + n(data.delay_seconds) + " с" : data.gateway_online ? "Публикация HLS" : "Замеры недоступны");
    if (!data.gateway_online) {
      sources.append(element("p", "topology-empty", "Нет актуальных данных об источниках"));
      viewers.append(element("p", "topology-empty", "Сведения о сессиях недоступны"));
      return;
    }
    const sourceSlots = new Set(names.keys());
    // Selected sources and reserves are per channel. A slot may be both for
    // different channels; this is never a global health or availability test.
    const selected = new Map(), reserve = new Map(), unavailable = new Map();
    for (const session of sessions) {
      if (session.selected_cabinet != null) {
        const slot = session.selected_cabinet;
        sourceSlots.add(slot);
        selected.set(slot, (selected.get(slot) || 0) + 1);
      }
      for (const source of session.sources || []) {
        if (source.cabinet == null) continue;
        sourceSlots.add(source.cabinet);
        if (availableReserve(session, source)) {
          reserve.set(source.cabinet, (reserve.get(source.cabinet) || 0) + 1);
        } else if (source.cabinet !== session.selected_cabinet &&
                   (source.fresh === false || source.guest_full === true)) {
          unavailable.set(source.cabinet, (unavailable.get(source.cabinet) || 0) + 1);
        }
      }
    }
    for (const slot of [...sourceSlots].sort((a,b) => a-b)) {
      const active = selected.get(slot) || 0, ready = reserve.get(slot) || 0, blocked = unavailable.get(slot) || 0;
      const detail = [
        active ? "Выбран · " + active + " сесс." : "",
        ready ? "Резерв · " + ready + " сесс." : "",
        blocked ? "Резерв недоступен · " + blocked + " сесс." : ""
      ].filter(Boolean).join(" / ") || "Нет замера готовности";
      const node = topologyNode("cloud", "CDN · " + (names.get(slot) || "Кабинет " + slot),
        detail, active ? "selected" : ready ? "reserve" : blocked ? "unavailable" : "unknown");
      node.dataset.slot = slot;
      sources.append(node);
    }
    if (!sourceSlots.size)
      sources.append(element("p", "topology-empty", "Нет данных о кабинетах CDN"));
    const totals = new Map(), counters = new Map();
    for (const {session} of items) totals.set(session.home_cabinet, (totals.get(session.home_cabinet) || 0) + 1);
    for (const {session, device} of items) {
      const home = session.home_cabinet;
      const cabin = session.home_name || names.get(home) || "Кабинет " + home;
      const index = (counters.get(home) || 0) + 1;
      counters.set(home, index);
      const identity = device?.name || (totals.get(home) > 1 ? cabin + " " + index : cabin);
      const age = playlistAge(session);
      const delayed = isOutputDelayed(session);
      const node = topologyNode("tv", identity + (device?.identified ? "" : " (оценка)"),
        (session.channel || "Канал неизвестен") + " · " +
        (delayed ? "Задержка выдачи" : age !== null ? "Есть обновления HLS" : "Нет замера"),
        delayed ? "delayed" : age !== null ? "selected" : "unknown");
      viewers.append(node);
    }
    if (!items.length)
      viewers.append(element("p", "topology-empty", "Нет сессий Multi-CDN. Обычные HLS-потоки показаны ниже."));
    for (const row of [sources, viewers]) {
      const count = row.querySelectorAll(".topology-node").length;
      row.dataset.count = String(count);
      if (count > 0 && count <= 5) {
        row.style.setProperty("--map-columns", String(count));
        row.style.setProperty("--bus-width", (100 * (count - 1) / count) + "%");
      }
    }
  }
  function renderMultiCdn(data) {
    updatePreviewDetails(data);
    const card = $("cdn-pilot-panel");
    const sessions = (data.multi_cdn || []).filter(isLiveCdn)
      .sort((a, b) => a.home_cabinet - b.home_cabinet);
    const target = $("cdn-sources");
    target.replaceChildren();
    card.hidden = false;
    const names = new Map((data.cabins || []).map(cabin => [cabin.slot, cabin.name]));
    const items = sessions.flatMap(session => {
      const devices = session.viewer_devices || [];
      return (devices.length ? devices : [null]).map(device => ({session, device}));
    });
    renderTopology(data, sessions, items, names);
    const exact = items.length > 0 && items.every(item => item.device?.identified);
    const measuredCount = sessions.filter(session => playlistAge(session) !== null).length;
    const delayedCount = sessions.filter(isOutputDelayed).length;
    text("overview-viewers", data.gateway_online ? n(items.length) : "—");
    text("map-viewer-count", !data.gateway_online ? "Multi-CDN: —" :
      "Multi-CDN: " + n(items.length) + (items.length && !exact ? " (оценка)" : ""));
    text("overview-viewers-note", !data.gateway_online ? "Нет данных о просмотрах" :
      !items.length ? "Нет сессий Multi-CDN" : exact ? "Устройства определены" : "Количество оценочное");
    text("overview-delayed", data.gateway_online && (!sessions.length || measuredCount) ?
      n(delayedCount) : "—");
    text("overview-delayed-note", !data.gateway_online ? "Нет данных от шлюза" :
      sessions.length && !measuredCount ? "Нет замеров плейлиста" :
      "Плейлист без обновления ≥ 18 с" + (measuredCount < sessions.length ? " · Не все измерены" : ""));
    $("overview-alert").classList.toggle("overview-alert-active", delayedCount > 0);
    $("viewer-columns").hidden = !items.length;
    text("cdn-viewer-count", !data.gateway_online ? "Нет данных" :
      "Телевизоров" + (exact ? "" : " (оценка)") + " · " + n(items.length));
    text("viewer-summary", !data.gateway_online ? "Шлюз недоступен" :
      "CDN-кабинетов: " + n(names.size) + " · Входящих потоков: " +
      n(data.active_streams) + (data.max_streams != null ? " / " + n(data.max_streams) : ""));
    if (!items.length) {
      const empty = element("div", "overview-empty");
      const icon = element("span", "overview-empty-icon" + (data.gateway_online ? " is-idle" : ""),
        data.gateway_online ? "" : "!");
      icon.setAttribute("aria-hidden", "true");
      empty.append(icon, element("strong", "", data.gateway_online ? "Нет активных сессий Multi-CDN" : "Текущие просмотры неизвестны"),
        element("span", "", data.gateway_online ? "Другие входящие потоки показаны ниже." :
          "Нет связи со шлюзом. Попробуй обновить данные."));
      target.append(empty);
      return;
    }
    const totals = new Map(), counters = new Map();
    items.forEach(({session}) => totals.set(session.home_cabinet,
      (totals.get(session.home_cabinet) || 0) + 1));
    items.forEach(({session, device}) => {
      const home = session.home_cabinet;
      const cabin = session.home_name || names.get(home) || "Кабинет " + home;
      const index = (counters.get(home) || 0) + 1;
      counters.set(home, index);
      const fallback = totals.get(home) > 1 ? cabin + " " + index : cabin;
      const tile = element("div", "viewer-tile");
      const row = element("button", "cdn-source cdn-session");
      row.type = "button";
      row.dataset.home = home;
      row.dataset.channel = session.channel_id || "";
      const selected = session.selected_cabinet;
      const source = (session.sources || []).find(item => item.cabinet === selected);
      const age = playlistAge(session);
      const delayed = isOutputDelayed(session);
      tile.dataset.delayed = String(delayed);
      const identity = element("span", "viewer-cell");
      identity.append(element("span", "viewer-name", device?.name || fallback),
        element("span", "cdn-source-note", "Кабинет · " + cabin));
      if (device && !device.identified)
        identity.append(element("span", "cdn-source-note", "Устройство определено приблизительно"));
      const channel = element("strong", "viewer-channel", session.channel);
      const facts = element("span", "viewer-cell viewer-facts");
      const health = delayed ? "Плейлист не меняется" : age !== null ?
        "Плейлист обновляется" : selected ? "Нет замера" : "Прогрев";
      facts.append(element("span", "overview-feed-state" + (delayed ? " is-delayed" :
        age !== null ? " is-active" : ""), health));
      if (age !== null)
        facts.append(element("span", "cdn-source-note", "Последнее обновление: " + duration(age) + " назад"));
      const sourceCell = element("span", "viewer-cell viewer-source", selected ?
        (names.get(selected) || "Кабинет " + selected) : "Не выбран");
      if (source?.buffer_seconds != null)
        sourceCell.append(element("span", "cdn-source-note", "Буфер источника: " + duration(source.buffer_seconds)));
      row.append(identity, channel, facts, sourceCell);
      tile.append(row);
      const actions = element("div", "viewer-actions");
      const previewId = device ? device.preview_id : session.preview_id;
      if (previewId) {
        const preview = element("button", "viewer-rename viewer-preview", "▶ Смотреть");
        preview.type = "button";
        preview.dataset.preview = previewId;
        preview.dataset.name = (device?.name || fallback) + " · " + session.channel;
        actions.append(preview);
      }
      if (device?.id) {
        const rename = element("button", "viewer-rename", "Переименовать");
        rename.type = "button";
        rename.dataset.viewer = device.id;
        rename.dataset.name = device.name || fallback;
        actions.append(rename);
      }
      tile.append(actions);
      target.append(tile);
    });
  }
  function availableReserve(report, source) {
    return source.cabinet !== report.selected_cabinet && source.fresh && source.guest_full === false;
  }
  function renderCdnDiagnostics(data, active, home) {
    const target = $("cdn-monitor-diagnostic");
    target.replaceChildren();
    const diag = (data.multi_cdn_diagnostics_by_cabin || {})[String(home)] ||
      (home === 1 ? data.multi_cdn_diagnostics : null);
    let message = "";
    let detail = "";
    let state = "neutral";
    if (data.connection_lost) {
      message = "Нет связи с админкой.";
      detail = "Текущее состояние телевизоров неизвестно.";
      state = "warn";
    } else if (!data.gateway_online) {
      message = "Шлюз IPTV недоступен.";
      detail = "Проверь iptv-gateway.service на VPS.";
      state = "warn";
    } else if (!diag) {
      message = "Шлюз не отдаёт данные диагностики CDN.";
      detail = "Возможны разные версии админки и IPTV-шлюза. Обнови код на VPS и перезапусти iptv-gateway.service.";
      state = "warn";
    } else if (!diag.enabled) {
      message = "Эксперимент Multi-CDN отключён.";
      detail = "На VPS существует .iptv_profiles/multicdn.disabled.";
      state = "warn";
    } else if (!diag.primary_channel_found) {
      message = "Каталог выбранного кабинета пуст.";
      detail = "Проверь M3U-ссылку и обновление списка каналов в этом кабинете.";
      state = "warn";
    } else if (active && !isLiveCdn(active)) {
      message = "Просмотр этого канала завершён.";
      detail = "Ниже показаны данные последнего просмотра.";
    } else if (!active) {
      if (diag.cabins?.some(cabin => cabin.slot === home && cabin.playing)) {
        message = "Есть активная трансляция, но её Multi-CDN ещё не активирован.";
        detail = "Проверь, что плеер открывает актуальную ссылку /channel/.../index.m3u8.";
      } else {
        message = "Этот телевизор пока не запрашивал канал.";
        detail = "Включи любой канал через M3U своего кабинета.";
      }
    } else if (!active.sources?.some(source => availableReserve(active, source))) {
      message = "Сейчас у этого канала нет готового резерва.";
      detail = "Проверь состояние источников и свободное гостевое место ниже.";
      state = "warn";
    } else {
      message = "Multi-CDN активирован, данные о переключениях доступны.";
      detail = "Источник и буфер обновляются при запросах плейлиста телевизором.";
      state = "good";
    }
    target.classList.toggle("warn", state === "warn");
    target.classList.toggle("good", state === "good");
    target.append(element("strong", "", message));
    target.append(element("p", "", detail));
    if (data.gateway_online && (!active || isLiveCdn(active)) && diag?.cabins?.length) {
      const list = element("div", "cdn-diagnostic-cabins");
      diag.cabins.forEach(cabin => {
        const label = !cabin.configured ? "Кабинет не настроен" :
          !cabin.channel_found ? "Канал не найден" :
          cabin.playing ? "Идёт просмотр" : "Канал доступен";
        const row = element("div", "cdn-diagnostic-cabin");
        row.append(element("span", "", (cabin.name || "Кабинет " + cabin.slot) +
                   " · " + label));
        list.append(row);
      });
      target.append(list);
    }
  }

  function renderCdnMonitor(data) {
    const rows = Array.isArray(data.multi_cdn) ? data.multi_cdn : [];
    const available = rows.find(isLiveCdn);
    if (![1, 2, 3, 4, 5].includes(state.cdnHome)) {
      state.cdnHome = available ? Number(available.home_cabinet) : 1;
    }
    const namesForSelector = new Map((data.cabins || []).map(cabin =>
      [Number(cabin.slot), cabin.name || "Кабинет " + cabin.slot]));
    const switcher = $("cdn-cabin-switch");
    switcher.replaceChildren();
    [1, 2, 3, 4, 5].forEach(slot => {
      const button = element("button", "cdn-cabin-button" +
        (state.cdnHome === slot ? " active" : ""),
        namesForSelector.get(slot) || "Кабинет " + slot);
      button.type = "button";
      button.dataset.slot = String(slot);
      button.setAttribute("aria-pressed", String(state.cdnHome === slot));
      if (rows.some(item => Number(item.home_cabinet) === slot && isLiveCdn(item))) {
        button.append(element("span", "cdn-cabin-online", " ●"));
      }
      switcher.append(button);
    });
    const homeRows = rows.filter(item => Number(item.home_cabinet) === state.cdnHome)
      .sort((a,b) => Number(isLiveCdn(b)) - Number(isLiveCdn(a)) || Number(a.seconds_since_last_probe ?? 1e9) -
                      Number(b.seconds_since_last_probe ?? 1e9));
    const selectedId = state.cdnChannelByHome[state.cdnHome];
    const active = (selectedId && homeRows.find(item => item.channel_id === selectedId)) ||
      homeRows[0] || null;
    const picker = $("cdn-channel-select");
    picker.replaceChildren();
    if (!homeRows.length) {
      const option = element("option", "", "Нет просмотренных каналов");
      option.value = "";
      picker.append(option);
      picker.disabled = true;
    } else {
      picker.disabled = false;
      homeRows.forEach(item => {
        const option = element("option", "",
          (isLiveCdn(item) ? "● " : "○ ") +
          (item.channel || "Без названия"));
        option.value = item.channel_id || "";
        picker.append(option);
      });
      picker.value = active.channel_id || "";
    }
    text("cdn-channel-help", !data.gateway_online ? "Текущий канал неизвестен" : !active
      ? "Начни просмотр любого канала в этом кабинете."
      : isLiveCdn(active)
        ? "Сейчас смотрят: " + active.channel
        : "Последний просмотр: " + active.channel + " (неактивен)");
    renderCdnDiagnostics(data, active, state.cdnHome);
    const streamLive = !!data.gateway_online && isLiveCdn(active);
    const names = new Map((data.cabins || []).map(cabin =>
      [Number(cabin.slot), cabin.name || "Кабинет " + cabin.slot]));
    const sourceItems = active?.sources || [];
    sourceItems.forEach(item => {
      if (item.name) names.set(Number(item.cabinet), item.name);
    });
    const cabinName = slot => slot == null ? "—" : (names.get(Number(slot)) || "Кабинет " + slot);
    const selectedName = active?.selected_cabinet ? cabinName(active.selected_cabinet) : null;
    const progress = active?.last_playlist_progress_seconds;
    const delayed = streamLive && progress != null && Number(progress) >= 18;
    badge("cdn-monitor-status", data.connection_lost ? "● Нет связи с админкой" :
      !data.gateway_online ? "● Шлюз недоступен" :
      !active ? "○ Ожидание просмотра" :
      !streamLive ? "○ Канал неактивен" :
      delayed ? "● Плейлист задерживается" :
      selectedName ? "● Источник выбран" : "○ Прогрев",
      !data.gateway_online || delayed);
    text("cdn-monitor-selected", streamLive ? (selectedName || "Прогрев") : "—");
    text("cdn-monitor-selected-sub", !data.gateway_online ? "Нет актуальных данных" :
      !active ? "Включи любой канал в выбранном кабинете" :
      !streamLive ? "Нет текущего просмотра" : "Источник сегментов для телевизора");
    text("cdn-monitor-progress", streamLive && progress != null ? duration(progress) : "—");
    text("cdn-monitor-cache", streamLive && active.cached_video_seconds != null
      ? duration(active.cached_video_seconds) : "—");
    text("cdn-monitor-cache-sub", !streamLive ? "Нет текущих данных о кеше" : active.virtual_segment_sequence == null ?
      "Нет опубликованных сегментов" : "Последний виртуальный сегмент № " + n(active.virtual_segment_sequence));
    text("cdn-monitor-switches", active ? n(active.switches || 0) : "—");
    const sourceContainer = $("cdn-monitor-sources");
    sourceContainer.replaceChildren();
    [1, 2, 3, 4, 5].forEach(slot => {
      const source = sourceItems.find(item => Number(item.cabinet) === slot);
      const selected = streamLive && Number(active?.selected_cabinet) === slot;
      const card = element("div", "cdn-monitor-source" + (selected ? " selected" : ""));
      const top = element("div", "cdn-monitor-source-top");
      const label = element("div", "");
      label.append(element("span", "eyebrow", "КАБИНЕТ " + slot));
      label.append(element("h3", "", cabinName(slot)));
      const healthy = streamLive && source?.fresh;
      const full = streamLive && !selected && source?.guest_full;
      const ready = streamLive && source && availableReserve(active, source);
      const statusText = !data.gateway_online ? "Нет данных" : !streamLive ? "Нет просмотра" :
        !source ? "Нет телеметрии" :
        selected && healthy ? "● Выбран" :
        selected ? "● Выбран · задержка" :
        full ? "Гостевое место занято" :
        ready ? "● Готовый резерв" :
        healthy ? "Ёмкость неизвестна" :
        source.ready ? "● Поток задерживается" : "○ Буферизация";
      top.append(label, element("span", "cdn-monitor-source-status " +
        (selected && healthy || ready ? "good" : full || source?.ready && streamLive ? "warn" : ""), statusText));
      card.append(top);
      const buffer = source?.buffer_seconds;
      const video = source?.contiguous_tail_seconds;
      const bufferPercent = streamLive && Number.isFinite(Number(buffer))
        ? Math.min(100, Math.max(0, 100 * Number(buffer) / 90)) : 0;
      const meterHead = element("div", "cdn-monitor-meter-head");
      meterHead.append(element("span", "", "Запас HLS"));
      meterHead.append(element("strong", "",
        streamLive && buffer != null ? duration(buffer) : "—"));
      card.append(meterHead);
      const track = element("div", "cdn-buffer-track");
      track.setAttribute("role", "progressbar");
      track.setAttribute("aria-label", "Запас HLS относительно 90 секунд");
      track.setAttribute("aria-valuemin", "0");
      track.setAttribute("aria-valuemax", "90");
      track.setAttribute("aria-valuenow", streamLive && buffer != null
        ? String(Math.max(0, Math.min(90, Math.round(buffer)))) : "0");
      const bar = element("div", "cdn-buffer-fill" + (bufferPercent < 20 ? " low" : ""));
      bar.style.width = bufferPercent + "%";
      track.append(bar);
      card.append(track);
      const details = element("div", "cdn-source-facts");
      [
        ["Телевизоров на CDN", streamLive && active?.source_viewer_load
          ? n(active.source_viewer_load[String(slot)] || 0) : "—"],
        ["Потоки подписки", subscriptionLoad((data.cabins || []).find(c => Number(c.slot) === slot))],
        ["Запросы к Edem", (() => {
          const cabin = (data.cabins || []).find(c => Number(c.slot) === slot);
          return requestLoad(cabin);
        })()],
        ["Видео в кэше", streamLive && video != null ? duration(video) : "—"],
        ["Новый сегмент", streamLive && source?.age_seconds != null
          ? duration(source.age_seconds) + " назад" : "—"],
        ["Плейлист CDN", streamLive && source?.published_age_seconds != null
          ? duration(source.published_age_seconds) + " назад" : "—"],
        ["Скачан сегмент", streamLive && source?.downloaded_sequence != null
          ? "#" + n(source.downloaded_sequence) : "—"],
        ["Выдан CDN", streamLive && source?.published_sequence != null
          ? "#" + n(source.published_sequence) : "—"],
        ["Медленных сегментов", streamLive ? n(source?.slow_segments) : "—"],
      ].forEach(([title, value]) => {
        const fact = element("div", "cdn-source-fact");
        fact.append(element("span", "", title), element("strong", "", value));
        details.append(fact);
      });
      card.append(details);
      sourceContainer.append(card);
    });
    const events = $("cdn-monitor-events");
    events.replaceChildren();
    const history = active?.switch_history || [];
    text("cdn-last-event", history.length ? "Событий: " + n(history.length) : "Нет событий");
    if (!active || !history.length) {
      events.append(element("div", "empty-state", !active
        ? "История появится после первого просмотра любого канала."
        : "Пока переключений не было."));
      return;
    }
    const reasons = {
      START:"Начало просмотра", PUBLISH_STALL:"Плейлист перестал продвигаться",
      SOURCE_UNAVAILABLE:"Источник недоступен",
      VERIFIED_CACHED_RECOVERY:"Продолжили с проверенного резерва",
      HOME_RECOVERED:"Домашний CDN восстановился",
      SOURCE_RESTARTED:"Перезапуск исходного потока"
    };
    history.forEach(event => {
      const item = element("div", "cdn-monitor-event");
      const time = Number(event.at);
      item.append(element("time", "", Number.isFinite(time) && time > 0
        ? new Date(time * 1000).toLocaleString("ru-RU", {
          day:"2-digit", month:"2-digit", hour:"2-digit", minute:"2-digit", second:"2-digit"
        }) : "—"));
      item.append(element("strong", "", event.kind === "start"
        ? "Начальный источник: " + cabinName(event.to_cabinet)
        : cabinName(event.from_cabinet) + " → " + cabinName(event.to_cabinet)));
      item.append(element("span", "", reasons[event.reason] || "Переключение источника"));
      events.append(item);
    });
  }

  function updateOverview(data) {
    state.overview = data;
    $("connection-error").hidden = !data.connection_lost;
    const online = data.gateway_online;
    text("side-state", data.connection_lost ? "Нет связи с админкой" :
      online ? "Сервер работает" : "Нет связи со шлюзом");
    $("side-dot").classList.toggle("off", !online);
    $("header-dot").classList.toggle("off", !online);
    text("header-state", data.connection_lost ? "Админка недоступна" : online ? "Шлюз на связи" : "Шлюз недоступен");
    badge("overall-status", data.connection_lost ? "● Нет связи с админкой" :
      online ? "● Шлюз на связи" : "● Шлюз недоступен", !online);
    badge("system-badge", online ? "● На связи" : "● Нет связи", !online);
    text("metric-channels", n(data.channels));
    text("metric-streams", online ? n(data.upstream_requests_active) : "—");
    text("metric-queue", online ? n(data.upstream_requests_waiting) : "—");
    text("metric-capacity", online && data.upstream_request_limit != null ?
      " / " + n(data.upstream_request_limit) : "");
    const inputLimit = data.max_streams, inputActive = data.active_streams;
    const inputKnown = online && Number.isFinite(inputLimit) && inputLimit > 0 &&
      Number.isFinite(inputActive) && inputActive >= 0;
    text("overview-input-load", inputKnown ? n(inputActive) + " / " + n(inputLimit) : "—");
    const inputMeter = $("overview-input-meter");
    inputMeter.hidden = !inputKnown;
    if (inputKnown) {
      inputMeter.max = inputLimit;
      inputMeter.value = Math.min(inputActive, inputLimit);
    }
    const percent = pct(data.epg.covered, data.channels);
    text("metric-coverage", percent === null ? "—" : percent.toLocaleString("ru-RU") + "%");
    text("metric-coverage-sub", percent === null ? "Идёт проверка EPG" : n(data.epg.covered) + " каналов с программой");
    text("metric-programmes", n(data.epg.programmes));
    text("coverage-percent", percent === null ? "—" : percent.toLocaleString("ru-RU") + "%");
    text("legend-covered", n(data.epg.covered));
    text("legend-missing", data.epg.covered === null ? "—" : n(Math.max(0, data.channels - data.epg.covered)));
    $("coverage-circle").style.background = percent === null
      ? "conic-gradient(#364751 0% 100%)"
      : "conic-gradient(#80c69e 0% " + percent + "%, #364751 " + percent + "% 100%)";
    text("status-gateway", online ? "Работает" : "Недоступен");
    text("status-limit", n(data.subscription_stream_limit ?? data.upstream_request_limit));
    text("status-delay", data.delay_seconds === null ? "—" : n(data.delay_seconds) + " с");
    text("status-epg-date", date(data.epg.updated_at));
    text("status-epg-size", bytes(data.epg.size_bytes));
    const epgLabels = {ready:"Готова", loading:"Анализируется", missing:"Нет файла", error:"Ошибка"};
    text("status-epg-state", epgLabels[data.epg.status] || "Проверка");
    badge("epg-badge", data.epg.status === "ready" ? "● EPG доступен" : "● " + (epgLabels[data.epg.status] || "Проверка"), data.epg.status === "error" || data.epg.status === "missing");
    text("epg-big", percent === null ? "—" : percent.toLocaleString("ru-RU") + "%");
    text("epg-covered-total", data.epg.covered === null ? "Загрузка EPG…" : n(data.epg.covered) + " с EPG");
    text("epg-uncovered-total", data.epg.covered === null ? "—" : n(Math.max(0, data.channels - data.epg.covered)) + " без EPG");
    $("epg-progress").style.width = (percent || 0) + "%";
    text("epg-file-size", bytes(data.epg.size_bytes));
    text("epg-programmes", n(data.epg.programmes));
    text("epg-updated", date(data.epg.updated_at));
    text("sys-capacity", requestLoad(data));
    text("sys-subscription-capacity", subscriptionLoad(data));
    text("sys-delay", data.delay_seconds === null ? "—" : data.delay_seconds + " с");
    text("sys-denials", n(data.stream_limit_denials));
    text("sys-timeouts", n(data.warmup_timeouts));
    text("sys-online", data.connection_lost ? "—" : online ? "Online" : "Offline");
    text("sys-catalog", n(data.catalog_requests));
    text("sys-uptime", data.admin_uptime_seconds == null ? "—" :
      Math.floor(data.admin_uptime_seconds / 3600) + " ч " + Math.floor(data.admin_uptime_seconds % 3600 / 60) + " мин");
    if (!data.connection_lost)
      text("last-updated", "Обновлено в " + new Date().toLocaleTimeString("ru-RU", {hour:"2-digit",minute:"2-digit",second:"2-digit"}));
    text("footer-time", new Date().getFullYear());
    updateResources(data);
    renderMultiCdn(data);
    renderCdnMonitor(data);
    renderStreams(data);
  }
  function renderStreams(data) {
    const list = $("streams-list");
    list.replaceChildren();
    const streams = data.streams;
    $("streams-live").hidden = !data.gateway_online || !streams.length;
    if (!data.gateway_online) {
      list.append(element("div", "empty-state", "Нет данных о текущих потоках."));
      return;
    }
    if (!streams.length) {
      list.append(element("div", "empty-state", "Во входящих потоках нет отдельных записей. Сессии Multi-CDN показаны выше."));
      return;
    }
    streams.forEach(stream => {
      const row = element("div", "stream-card");
      row.append(element("div", "stream-avatar", "▶"));
      const info = element("div", "stream-details");
      info.append(element("div", "stream-name", stream.name || "Канал"));
      const viewers = (stream.viewers || []).map(slot =>
        (data.cabins || []).find(cabin => cabin.slot === slot)?.name || "Кабинет " + slot);
      const subtitle = [stream.profile_name, stream.standby ? "Резервный поток" : stream.pinned ? "Закреплён" : "По запросу",
                        viewers.length ? "Смотрят · " + viewers.join(", ") : "",
                        stream.cached_mib === null ? "" : "Кэш " + stream.cached_mib + " МБ",
                        stream.delay_seconds === null ? "" : "Буфер " + stream.delay_seconds + " с"].filter(Boolean).join(" · ");
      info.append(element("div", "stream-meta", subtitle));
      row.append(info);
      const mode = stream.stalled ? "error" : stream.ready ? "" : "warn";
      row.append(element("span", "stream-state " + mode,
                         stream.stalled ? "Сбой" : !stream.ready ? "Буферизация" :
                           viewers.length ? "В эфире" : stream.standby ? "Резерв" : "Буфер готов"));
      list.append(row);
    });
  }
  function updateGroups() {
    const select = $("channel-group");
    const value = select.value;
    const groups = [...new Set(state.channels.map(c => c.group || "Без категории"))].sort((a,b) => a.localeCompare(b, "ru"));
    select.replaceChildren(element("option", "", "Все категории"));
    select.firstChild.value = "";
    groups.forEach(group => { const option = element("option", "", group); option.value = group; select.append(option); });
    select.value = groups.includes(value) ? value : "";
  }
  function filtered() {
    const query = $("channel-search").value.toLocaleLowerCase("ru").trim();
    const group = $("channel-group").value;
    const filter = $("channel-filter").value;
    return state.channels.filter(c =>
      (!query || c.name.toLocaleLowerCase("ru").includes(query)) &&
      (!group || (c.group || "Без категории") === group) &&
      (filter === "all" || (filter === "epg" && c.epg === true) ||
       (filter === "missing" && c.epg === false) || (filter === "active" && c.active)));
  }
  function renderChannels() {
    const rows = filtered();
    const pageCount = Math.max(1, Math.ceil(rows.length / state.size));
    state.page = Math.max(0, Math.min(state.page, pageCount - 1));
    const table = $("channels-table");
    table.replaceChildren();
    const start = state.page * state.size;
    rows.slice(start, start + state.size).forEach(c => {
      const tr = document.createElement("tr");
      const name = document.createElement("td");
      name.append(element("span", "", c.name));
      name.append(element("small", "channel-id", c.id));
      tr.append(name);
      tr.append(element("td", "", c.group || "Без категории"));
      const epg = document.createElement("td");
      epg.append(element("span", "table-badge " + (c.epg ? "good" : "muted"),
                         c.epg === null ? "Проверка" : c.epg ? "Есть EPG" : "Нет EPG"));
      tr.append(epg);
      const active = document.createElement("td");
      active.append(element("span", "table-badge " + (c.active ? "good" : "muted"),
                            c.active ? "Активен" : "Не активен"));
      tr.append(active);
      table.append(tr);
    });
    if (!rows.length) {
      const tr = document.createElement("tr");
      const td = element("td", "", "По выбранным фильтрам каналы не найдены");
      td.colSpan = 4;
      tr.append(td);
      table.append(tr);
    }
    text("channels-total", n(state.channels.length) + " каналов");
    text("table-count", rows.length ? n(start + 1) + "–" + n(Math.min(start + state.size, rows.length)) + " из " + n(rows.length) : "0 каналов");
    text("page-info", n(state.page + 1) + " / " + n(pageCount));
    $("prev-page").disabled = state.page === 0;
    $("next-page").disabled = state.page + 1 >= pageCount;
  }
  function renderGroups() {
    const container = $("group-coverage");
    container.replaceChildren();
    if (!state.channels.length) {
      container.append(element("div", "empty-state", "Загрузка каталога каналов…"));
      return;
    }
    if (state.epgStatus !== "ready") {
      container.append(element("div", "empty-state", "Телепрограмма анализируется, покрытие появится после сканирования XMLTV."));
      return;
    }
    const groups = new Map();
    state.channels.forEach(channel => {
      const group = channel.group || "Без категории";
      const row = groups.get(group) || {name: group, total: 0, covered: 0};
      row.total++;
      if (channel.epg) row.covered++;
      groups.set(group, row);
    });
    const ranked = [...groups.values()].sort((a,b) => b.total - a.total).slice(0, 16);
    ranked.forEach(item => {
      const percent = pct(item.covered, item.total) || 0;
      const section = element("div", "group-item");
      const heading = element("div", "group-title");
      heading.append(element("span", "", item.name));
      heading.append(element("small", "", item.covered + " / " + item.total + " · " + percent.toLocaleString("ru-RU") + "%"));
      section.append(heading);
      const track = element("div", "group-track");
      const fill = document.createElement("div");
      fill.style.width = percent + "%";
      track.append(fill);
      section.append(track);
      container.append(section);
    });
  }
  async function loadChannels(force) {
    if (!force && Date.now() - state.lastCatalog < 45000) return;
    const data = await api("channels");
    state.channels = data.channels;
    state.epgStatus = data.epg_status;
    state.lastCatalog = Date.now();
    updateGroups();
    renderChannels();
    renderGroups();
  }
  function duration(seconds) {
    const value = Math.max(0, Math.round(Number(seconds) || 0));
    if (value < 60) return value + " с";
    const hours = Math.floor(value / 3600);
    const minutes = Math.floor((value % 3600) / 60);
    return hours ? hours + " ч " + minutes + " мин" : minutes + " мин";
  }
  function localTime(seconds) {
    if (!Number.isFinite(Number(seconds))) return "—";
    return new Date(Number(seconds) * 1000).toLocaleString("ru-RU", {
      day:"2-digit", month:"short", hour:"2-digit", minute:"2-digit"
    });
  }
  function profileField(card, id, title, value, placeholder, readonly, type) {
    const container = element("div", "profile-field");
    const label = element("label", "", title);
    label.htmlFor = id;
    container.append(label);
    const input = element("input", "");
    input.id = id;
    input.type = type || "text";
    input.autocomplete = "off";
    input.spellcheck = false;
    input.readOnly = !!readonly;
    input.value = value || "";
    input.placeholder = placeholder || "";
    if (id.endsWith("-name")) { input.maxLength = 50; input.required = true; }
    container.append(input);
    card.append(container);
    return input;
  }
  function renderTvProfiles(profiles) {
    const container = $("profiles-container");
    container.replaceChildren();
    profiles.forEach(profile => {
      const slot = profile.slot;
      const card = element("article", "panel tv-profile-card");
      const header = element("div", "profile-card-head");
      const left = element("div", "");
      left.append(element("div", "eyebrow", "КАБИНЕТ " + slot));
      left.append(element("h2", "", profile.name));
      header.append(left);
      const badge = element("span", "profile-state " + (profile.configured ? "ready" : ""),
                            profile.configured ? "● Настроен" : "○ Не настроен");
      header.append(badge);
      card.append(header);
      const detail = profile.legacy ? "Работает с существующим локальным M3U"
        : profile.source_host ? "Источник: " + profile.source_host
        : "Вставь M3U от своего провайдера";
      card.append(element("p", "profile-source", detail));
      const form = element("form", "profile-edit-form");
      profileField(form, "profile-" + slot + "-name", "Название кабинета", profile.name, "Название", false);
      profileField(form, "profile-" + slot + "-source", "Новая ссылка на M3U", "",
                   profile.configured ? "Оставь пустым, чтобы сохранить текущий источник" : "https://provider.example/playlist.m3u", false, "url");
      profileField(form, "profile-" + slot + "-epg-source", "Отдельный EPG URL (необязательно)", "",
                   "Если в M3U нет XMLTV или хочешь указать другой", false, "url");
      for (const [field, suffix, label, fallback] of [
        ["max_streams", "limit", "Активные каналы подписки Edem", "По настройкам шлюза"],
        ["max_requests", "requests", "Параллельные HTTP-запросы к Edem", "По лимиту каналов"]
      ]) {
        const container = element("div", "profile-field");
        const select = element("select", "");
        select.id = "profile-" + slot + "-" + suffix;
        const caption = element("label", "", label);
        caption.htmlFor = select.id;
        if (profile[field] == null) select.add(new Option(fallback, ""));
        [1, 2].forEach(value => select.add(new Option(String(value), String(value))));
        select.value = String(profile[field] ?? "");
        container.append(caption, select);
        form.append(container);
      }
      const save = element("button", "primary-btn profile-save-btn", "Сохранить кабинет ↗");
      save.type = "submit";
      form.append(save);
      const feedback = element("div", "profile-feedback");
      feedback.id = "profile-" + slot + "-feedback";
      feedback.setAttribute("role", "status");
      form.append(feedback);
      form.addEventListener("submit", event => { event.preventDefault(); saveTvProfile(slot, save); });
      card.append(form);

      const urls = element("div", "profile-links");
      const linkHeader = element("div", "eyebrow", "ССЫЛКИ ДЛЯ ТЕЛЕВИЗОРА");
      urls.append(linkHeader);
      [["m3u", "M3U · каналы", profile.m3u],
       ["epg", "XMLTV · программа", profile.epg]].forEach(([kind, label, value]) => {
        const group = element("div", "profile-url-row");
        const id = "profile-" + slot + "-" + kind + "-url";
        const title = element("label", "", label);
        title.htmlFor = id;
        group.append(title);
        const inner = element("div", "tv-link-control");
        const input = element("input", "");
        input.id = id; input.readOnly = true; input.spellcheck = false;
        input.value = value || "";
        input.placeholder = kind === "epg" && profile.epg_status === "pending"
          ? "EPG подготавливается" : kind === "epg" ? "EPG не найден" : "Сначала добавь M3U";
        inner.append(input);
        const button = element("button", "copy-link-btn", "Копировать");
        button.type = "button"; button.dataset.copy = id; button.disabled = !value;
        inner.append(button);
        group.append(inner);
        urls.append(group);
      });
      const epgLabels = {ready: "EPG готов", pending: "EPG подготавливается",
                         unavailable: "Нет источника EPG", error: "Ошибка генерации EPG. Проверь XMLTV URL."};
      urls.append(element("div", "profile-epg-hint", epgLabels[profile.epg_status] || ""));
      card.append(urls);
      container.append(card);
    });
  }
  async function loadTvProfiles() {
    try {
      const data = await api("profiles");
      renderTvProfiles(data.profiles || []);
    } catch (_error) {
      if (!app.hidden) $("profiles-container").replaceChildren(
        element("div", "empty-state", "Не удалось загрузить кабинеты ТВ."));
    }
  }
  async function saveTvProfile(slot, button) {
    const name = $("profile-" + slot + "-name").value.trim();
    const source = $("profile-" + slot + "-source").value.trim();
    const epg = $("profile-" + slot + "-epg-source").value.trim();
    const body = {name};
    const limit = $("profile-" + slot + "-limit").value;
    if (limit) body.max_streams = Number(limit);
    const requests = $("profile-" + slot + "-requests").value;
    if (requests) body.max_requests = Number(requests);
    if (source) body.m3u_url = source;
    if (epg) body.epg_url = epg;
    button.disabled = true;
    text("profile-" + slot + "-feedback", "Проверяем и сохраняем настройки…");
    try {
      const result = await api("profiles/" + slot, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify(body)
      });
      // Clear source URL from editable controls, then redraw from sanitized
      // data; the provider's private query strings are never displayed again.
      renderTvProfiles(result.profiles);
      text("profile-" + slot + "-feedback", "Сохранено. Скопируй ссылку M3U для телевизора.");
    } catch (error) {
      text("profile-" + slot + "-feedback", error.message || "Не удалось сохранить профиль.");
      button.disabled = false;
    }
  }
  async function copyTvLink(button) {
    const input = $(button.dataset.copy);
    if (!input || !input.value || button.disabled) return;
    const original = button.textContent;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(input.value);
      } else {
        input.focus();
        input.select();
        if (!document.execCommand("copy")) throw new Error("copy unavailable");
      }
      button.textContent = "Скопировано ✓";
      text("profiles-page-message", "Ссылка скопирована. Вставь её в настройки плеера.");
    } catch (_error) {
      input.focus();
      input.select();
      text("profiles-page-message", "Выдели адрес и скопируй вручную.");
    }
    setTimeout(() => { if (button.isConnected) button.textContent = original; }, 1800);
  }

  let historyRequest = 0;
  let historySelection = null;
  const historyPages = {rank: 0, recent: 0};

  function resetHistorySelection() {
    historySelection = null;
    $("history-events").hidden = true;
    $("history-rank-pages").hidden = $("history-recent-pages").hidden = true;
    text("history-ranking", "Загрузка истории…");
    $("history-recent").replaceChildren();
    for (const id of ["history-total-time", "history-sessions", "history-channels"]) text(id, "—");
    loadHistory();
  }

  function eventControl(row, cabin) {
    if (!row.event_count) return element("span", "activity-sub", "Событий нет");
    const button = element("button", "history-event-link", "События · " + n(row.event_count));
    button.type = "button";
    button.setAttribute("aria-label", "События · " + cabin + " · " + row.channel_name +
      (row.id ? " · " + localTime(row.started_at) : ""));
    button.addEventListener("click", () => {
      historySelection = {channel: row.channel_id, session: row.id || 0, page: 0,
        title: cabin + " · " + row.channel_name,
        scope: row.id ? "Сеанс " + localTime(row.started_at) + " — " + localTime(row.last_seen)
                      : "Все сеансы за выбранный период"};
      $("history-events").hidden = false;
      text("history-event-title", historySelection.title);
      text("history-event-scope", historySelection.scope);
      text("history-event-list", "Загрузка событий…");
      $("history-event-pages").hidden = true;
      $("history-event-title").focus();
      loadHistory();
    });
    return button;
  }

  function renderHistoryEvents(data) {
    const list = $("history-event-list");
    const selection = historySelection;
    if (!selection) return;
    const page = data.event_page;
    list.replaceChildren();
    const scope = page?.interval ? "Сеанс " + localTime(page.interval.started_at) + " — " + localTime(page.interval.last_seen) : selection.scope;
    text("history-event-scope", scope + " · Записи канала между первым и последним запросами видео.");
    if (!page || !page.rows.length) {
      list.append(element("p", "empty-state", page ? "На этой странице событий нет." : "Журнал недоступен."));
    }
    for (const event of page?.rows || []) {
      const item = element("div", "history-event-row");
      const kind = incidentType(event);
      item.append(element("time", "", new Date(event.occurred_at * 1000).toLocaleString("ru-RU")),
        element("span", "incident-type " + kind[1], kind[0]),
        element("span", "incident-details", incidentDetail(event)),
        element("span", "", event.duration_seconds == null ? "" : duration(event.duration_seconds)));
      list.append(item);
    }
    $("history-event-pages").hidden = !selection.page && !page?.more;
    $("history-event-prev").disabled = selection.page === 0;
    $("history-event-next").disabled = !page?.more;
    text("history-event-page", "Страница " + (selection.page + 1));
  }

  async function loadHistory() {
    const days = $("history-days").value;
    const slot = $("history-slot").value;
    const request = ++historyRequest;
    const params = new URLSearchParams({days, slot, rank_page: historyPages.rank, recent_page: historyPages.recent});
    if (historySelection) {
      for (const key of ["channel", "session", "page"]) params.set(key, historySelection[key]);
    }
    const ranking = $("history-ranking");
    const recent = $("history-recent");
    try {
      const data = await api("history?" + params);
      if (request !== historyRequest || app.hidden) return;
      const cabins = new Map(data.cabins.map(cabin => [cabin.slot, cabin.name]));
      const selector = $("history-slot");
      selector.replaceChildren(new Option("Все кабинеты", "0"),
        ...data.cabins.map(cabin => new Option(cabin.name, String(cabin.slot))));
      selector.value = slot;
      for (const [list, size, total] of [["rank", 20, data.unique_channels], ["recent", 12, data.total_sessions]]) {
        const index = historyPages[list];
        $("history-" + list + "-pages").hidden = index === 0 && total <= size;
        $("history-" + list + "-prev").disabled = index === 0;
        $("history-" + list + "-next").disabled = (index + 1) * size >= total;
        text("history-" + list + "-page", "Страница " + (index + 1));
      }
      renderHistoryEvents(data);
      text("history-total-time", duration(data.total_seconds));
      text("history-sessions", n(data.total_sessions));
      text("history-channels", n(data.unique_channels));
      text("history-recording", data.recording_active ? "Включена" : "Выключена");
      $("history-notice").textContent = data.recording_active
        ? "Учёт включён. Длительность приблизительная: учитываются успешные запросы HLS-сегментов, а не состояние экрана телевизора."
        : "Сбор данных на шлюзе не включён. Добавь --telemetry-db в действующий systemd ExecStart. Прошлые просмотры восстановить нельзя.";
      ranking.replaceChildren();
      recent.replaceChildren();
      if (!data.channels.length) ranking.append(element("div", "empty-state", "За выбранный период просмотренные каналы пока не обнаружены."));
      const longest = Math.max(1, ...data.channels.map(row => row.seconds));
      data.channels.slice(0, 20).forEach((row, i) => {
        const wrapper = element("div", "rank-row");
        wrapper.append(element("span", "rank-number", String(i + 1 + historyPages.rank * 20).padStart(2, "0")));
        const info = element("div", "");
        const cabin = cabins.get(row.slot);
        info.append(element("div", "rank-title", row.channel_name));
        if (slot === "0") info.append(element("div", "activity-sub", cabin));
        info.append(element("div", "rank-sub", n(row.sessions) + " сессий · Последний запрос " + localTime(row.last_seen)));
        const track = element("div", "rank-progress");
        const bar = document.createElement("div");
        bar.style.width = Math.max(2, Math.round(row.seconds / longest * 100)) + "%";
        track.append(bar);
        info.append(track, eventControl(row, cabin));
        wrapper.append(info);
        wrapper.append(element("div", "rank-duration", duration(row.seconds)));
        ranking.append(wrapper);
      });
      if (!data.sessions.length) recent.append(element("div", "empty-state", "История пока пуста."));
      data.sessions.slice(0, 12).forEach(row => {
        const node = element("div", "activity-row");
        const heading = element("div", "activity-row-top");
        heading.append(element("span", "activity-title", row.channel_name));
        heading.append(element("span", "activity-duration", duration(row.seconds)));
        node.append(heading);
        node.append(element("div", "activity-sub", localTime(row.started_at) + " → " +
          localTime(row.last_seen) + " · Устройство " + row.viewer.slice(0, 6)));
        if (slot === "0") node.append(element("div", "activity-sub", cabins.get(row.slot)));
        node.append(eventControl(row, cabins.get(row.slot)));
        recent.append(node);
      });
    } catch (error) {
      if (request !== historyRequest || app.hidden) return;
      if (historySelection) {
        text("history-event-list", "Не удалось загрузить события.");
        $("history-event-pages").hidden = true;
      }
      for (const id of ["history-total-time", "history-sessions", "history-channels", "history-recording"]) text(id, "—");
      ranking.replaceChildren(element("div", "empty-state", "Не удалось получить историю просмотров."));
      recent.replaceChildren();
    }
  }
  const incidentLabels = {
    cdn_decision:["Выбор CDN", "neutral"],
    cdn_probe_rotated:["Замена проверяемого источника", "neutral"],
    stream_stalled:["Зависание", "danger"], stream_recovered:["Восстановление", "success"],
    upstream_error:["Ошибка источника", "danger"], client_error:["Ошибка клиента", "warning"],
    startup_timeout:["Таймаут запуска", "warning"], segment_slow:["Медленный сегмент", "warning"]
  };
  function incidentType(row) {
    if (row.kind === "cdn_decision" && row.detail === "START") return ["Запуск канала", "neutral"];
    return incidentLabels[row.kind] || [row.kind, "neutral"];
  }
  function upstreamExplanation(detail) {
    const match = /^(MANIFEST|SEGMENT|SOURCE_REFRESH)_(HTTP_(\d{3})|[A-Za-z_]+)$/.exec(detail || "");
    if (!match) return [];
    const [, stage, reason, code] = match;
    const target = {MANIFEST:"Плейлист источника", SEGMENT:"Видео-сегмент", SOURCE_REFRESH:"Обновление адреса источника"}[stage];
    const http = {"401":"отказ авторизации", "403":"доступ запрещён", "404":"ресурс не найден или истёк", "429":"ограничение частоты запросов", "500":"внутренняя ошибка источника", "502":"ошибка вышестоящего сервера", "503":"временно недоступен", "504":"истёк срок ответа вышестоящего сервера"};
    const network = {ConnectionResetError:"Соединение было сброшено", NETWORK_ERROR:"Сетевая ошибка (точная причина неизвестна)", TIMEOUT:"Истёк срок ожидания ответа", INCOMPLETE_READ:"Получен неполный ответ", RemoteDisconnected:"Удалённая сторона закрыла соединение"};
    const explanation = code ? target + (code === "503" && stage !== "SOURCE_REFRESH" ? " временно недоступен" : http[code] ? ": " + http[code] : ": ошибка") + " (HTTP " + code + ")"
      : network[reason] ? target + ": " + network[reason] : null;
    const parts = explanation ? [explanation] : [];
    // Describe the existing recovery policy, not an action that this row proves occurred.
    if (stage === "MANIFEST" && (["500","502","503","504","401"].includes(code) || network[reason])) {
      parts.push("Политика: повтор запроса, пауза до 6 с при серии ошибок" +
        (["500","502","503","504","401"].includes(code) ? "; при повторе проверяется адрес источника (не чаще раза в 20 с)" : ""));
    } else if (stage === "MANIFEST" && code === "404") {
      parts.push("Политика: проверка актуальности адреса с ограничением частоты");
    }
    return parts;
  }
  function incidentDetail(row) {
    const d = row.diagnostics;
    const parts = [row.detail || "—"];
    if (row.kind === "upstream_error") parts.push(...upstreamExplanation(row.detail));
    if (!d) return parts.join(" · ");
    if (row.kind === "upstream_error") {
      if (d.buffer_state === "READY") parts.push("Буфер источника готов (не подтверждает картинку на ТВ)");
      else if (d.buffer_state === "WAITING_FOR_VIDEO") parts.push("Источник ожидает видео");
      else if (d.buffer_state === "WARMING_OR_REBUILDING_BUFFER") parts.push("Буфер источника набирается");
      if (d.seconds_since_segment_download != null) parts.push("Последний сегмент загружен " + d.seconds_since_segment_download + " с назад");
    }
    if (d.active) parts.push("Занято " + d.active.length + " из " + d.max_streams);
    if (d.client) parts.push("Клиент " + d.client);
    if (row.kind === "cdn_probe_rotated") {
      parts.push("Исходный кабинет " + d.from_cabinet);
      if (Array.isArray(d.available_replacements)) parts.push("Доступные кабинеты " + d.available_replacements.join(", "));
    }
    if (d.from_slot != null) parts.push("Был кабинет " + d.from_slot);
    if (d.selected_slot != null) parts.push("Источник " + d.selected_slot);
    if (d.contiguous_tail_seconds != null) parts.push("Кэш источника " + d.contiguous_tail_seconds + " с");
    if (d.effective_buffer_delay_seconds != null) {
      parts.push("Запас источника вперёд " + d.effective_buffer_delay_seconds + " с");
    }
    if (d.seconds_since_published_advance != null) {
      parts.push("Источник обновился " + d.seconds_since_published_advance + " с назад");
    }
    if (d.publish_age_seconds != null) {
      parts.push("Выходной плейлист обновился " + d.publish_age_seconds + " с назад");
    }
    return parts.join(" · ");
  }
  async function exportIncidents() {
    const button = $("incident-export");
    const days = $("incident-days").value;
    const kind = $("incident-filter").value;
    button.disabled = true;
    text("incident-action-status", "Подготавливаем CSV…");
    try {
      const path = "incidents/export?days=" + encodeURIComponent(days) +
                   "&kind=" + encodeURIComponent(kind);
      const response = await fetch("/admin/api/" + path,
                                   {credentials:"same-origin", cache:"no-store"});
      if (response.status === 401) { showLogin(); return; }
      if (!response.ok) throw new Error("export_failed");
      const blob = await response.blob();
      const link = document.createElement("a");
      const downloadUrl = URL.createObjectURL(blob);
      link.href = downloadUrl;
      link.download = "tv-incidents-" + days + "d-" + kind + ".csv";
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(downloadUrl), 1000);
      text("incident-action-status", "CSV экспортирован. Можно сохранить его перед очисткой журнала.");
    } catch (_error) {
      text("incident-action-status", "Не удалось экспортировать журнал. Повтори попытку.");
    } finally {
      button.disabled = false;
    }
  }
  async function clearIncidents() {
    const confirmText = "Удалить ВЕСЬ журнал событий, включая обычные запуски, без возможности восстановления?\n" +
      "История просмотров останется. Рекомендуем сначала экспортировать CSV.";
    if (!window.confirm(confirmText)) return;
    const button = $("incident-clear");
    button.disabled = true;
    text("incident-action-status", "Очищаем журнал…");
    try {
      const data = await api("incidents/clear", {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"},
        body: JSON.stringify({confirm:"DELETE_INCIDENTS"})
      });
      text("incident-action-status", "Удалено записей: " + n(data.deleted) +
        ". Новые ошибки продолжат фиксироваться.");
      await loadIncidents();
    } catch (_error) {
      text("incident-action-status", "Очистка не удалась. Данные сохранены.");
    } finally {
      button.disabled = false;
    }
  }

  async function loadIncidents() {
    const days = $("incident-days").value;
    const kind = $("incident-filter").value;
    const table = $("incident-table");
    try {
      const data = await api("incidents?days=" + encodeURIComponent(days) + "&kind=" + encodeURIComponent(kind));
      text("incident-stalls", n(data.summary.stream_stalled || 0));
      text("incident-upstream", n(data.summary.upstream_error || 0));
      text("incident-client", n((data.summary.client_error || 0) + (data.summary.startup_timeout || 0)));
      text("incident-slow", n(data.summary.segment_slow || 0));
      const hiddenStarts = kind === "no_start" && data.start_total > 0
        ? " · " + (data.start_total === 1 ? "1 обычный запуск скрыт" : "Скрыто обычных запусков: " + n(data.start_total)) : "";
      text("incident-total", n(data.total) + " событий" + hiddenStarts);
      $("incident-notice").textContent = data.recording_active
        ? "Журнал собирается автоматически. «Зависание» означает отсутствие новых сегментов у источника, а не гарантированную остановку изображения на ТВ."
        : "Учёт событий на IPTV-шлюзе пока выключен. Для сбора добавь --telemetry-db в его ExecStart.";
      table.replaceChildren();
      if (!data.events.length) {
        const tr = document.createElement("tr");
        const td = element("td", "", "За выбранный период событий не найдено.");
        td.colSpan = 5;
        tr.append(td);
        table.append(tr);
      }
      data.events.forEach(row => {
        const tr = document.createElement("tr");
        tr.append(element("td", "", localTime(row.occurred_at)));
        tr.append(element("td", "", row.channel_name));
        const type = document.createElement("td");
        const info = incidentType(row);
        type.append(element("span", "incident-type " + info[1], info[0]));
        tr.append(type);
        tr.append(element("td", "incident-details", incidentDetail(row)));
        tr.append(element("td", "", row.duration_seconds === null ? "—" : duration(row.duration_seconds)));
        table.append(tr);
      });
    } catch (error) {
      if (app.hidden) return;
      table.replaceChildren();
      const tr = document.createElement("tr");
      const td = element("td", "", "Не удалось загрузить журнал.");
      td.colSpan = 5;
      tr.append(td);
      table.append(tr);
    }
  }

  let stabilityRequest = 0;
  let stabilityPage = 0;
  let stabilityData = null;
  const deliveryStates = {
    playing:["Видео отдаётся", "success"], backup:["Видео через резерв", "success"],
    interrupted:["Проблема с выдачей", "danger"], error:["Отказ запроса", "warning"],
    stale_playlist:["Плейлист без обновлений", "warning"], waiting:["Ожидание видео", "neutral"]
  };
  function resetStability() {
    stabilityData = null;
    stabilityPage = 0;
    for (const id of ["live", "channels", "episodes", "total"]) $("stability-" + id).replaceChildren();
    $("stability-pages").hidden = true;
  }
  function renderStabilityChannels() {
    if (!stabilityData) return;
    const rows = stabilityData.channels;
    const count = Math.max(1, Math.ceil(rows.length / 20));
    stabilityPage = Math.min(stabilityPage, count - 1);
    const table = $("stability-channels");
    table.replaceChildren();
    for (const row of rows.slice(stabilityPage * 20, stabilityPage * 20 + 20)) {
      const tr = element("tr");
      for (const value of [row.cabinet, row.channel_name, n(row.errors), n(row.episodes)]) tr.append(element("td", "", value));
      table.append(tr);
    }
    if (!rows.length) {
      const tr = element("tr"), td = element("td", "", "За этот период записей нет.");
      td.colSpan = 4;
      tr.append(td);
      table.append(tr);
    }
    $("stability-pages").hidden = count === 1;
    $("stability-prev").disabled = stabilityPage === 0;
    $("stability-next").disabled = stabilityPage + 1 === count;
    text("stability-page", (stabilityPage + 1) + " / " + count);
  }
  let stabilityResetting = false;
  async function clearStability() {
    if (stabilityResetting || !window.confirm("Сбросить статистику стабильности всех кабинетов? История просмотров и журнал ошибок сохранятся.")) return;
    stabilityResetting = true;
    stabilityRequest++;
    const button = $("stability-reset");
    button.disabled = true;
    text("stability-reset-status", "Сбрасываем статистику…");
    try {
      await api("stability/reset", {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"},
        body: JSON.stringify({confirm: "RESET_STABILITY"})
      });
      resetStability();
      text("stability-reset-status", "Статистика сброшена для всех кабинетов.");
    } catch (_error) {
      text("stability-reset-status", "Не удалось сбросить статистику.");
    } finally {
      stabilityResetting = false;
      button.disabled = false;
      if (!app.hidden && state.view === "stability") await loadStability();
    }
  }
  async function loadStability() {
    if (stabilityResetting) return;
    const request = ++stabilityRequest;
    const selector = $("stability-slot"), slot = Number(selector.value), days = $("stability-days").value;
    try {
      const data = await api("stability?days=" + days + "&slot=" + slot);
      if (request !== stabilityRequest || state.view !== "stability" || app.hidden) return;
      if (!data.available) {
        resetStability();
        text("stability-notice", "Нет данных мониторинга. Проверь обновление шлюза и запись телеметрии.");
        return;
      }
      const names = new Map(data.cabins.map(c => [c.slot, c.name]));
      selector.replaceChildren(new Option("Все кабинеты", "0"), ...data.cabins.map(c => new Option(c.name, c.slot)));
      selector.value = String(slot);
      text("stability-notice", (data.recording ? "Активность за последние 90 секунд." : "Свежие данные шлюза недоступны.") +
        " Ошибки — ответы 404 и 503 на запросы видео и плейлиста. Сбор эпизодов с " + localTime(data.since) + ".");
      const live = $("stability-live");
      live.replaceChildren();
      for (const cabin of data.cabins.filter(c => !slot || slot === c.slot)) {
        const card = element("article", "panel");
        card.append(element("h2", "", cabin.name));
        const clients = data.live.filter(row => row.slot === cabin.slot);
        if (!cabin.recording || !clients.length) card.append(element("p", "resource-note", cabin.recording ? "Нет активного просмотра" : "Нет связи с телеметрией"));
        else for (const row of clients) {
          const group = element("div", "activity-row");
          const [label, tone] = deliveryStates[row.state];
          group.append(element("div", "activity-title", row.channel_name),
            element("span", "incident-type " + tone, label),
            element("div", "activity-sub", "Клиент " + row.viewer.slice(0, 8) +
              (row.source ? " · Источник: " + names.get(row.source) : "") +
              (row.last_video ? " · Последняя выдача " + new Date(row.last_video * 1000).toLocaleTimeString("ru-RU") : "")));
          card.append(group);
        }
        live.append(card);
      }
      for (const row of data.channels) row.cabinet = names.get(row.slot);
      stabilityData = data;
      renderStabilityChannels();
      text("stability-total", "Ошибок: " + n(data.channels.reduce((a,r) => a + r.errors, 0)) +
        " · Эпизодов: " + n(data.channels.reduce((a,r) => a + r.episodes, 0)));
      const episodes = $("stability-episodes");
      episodes.replaceChildren();
      if (!data.episodes.length) episodes.append(element("p", "resource-note", "За этот период эпизодов не зафиксировано."));
      for (const row of data.episodes) {
        const group = element("div", "activity-row");
        const open = data.cabins.some(c => c.slot === row.slot && c.recording) && data.live.some(r => r.episode === row.id);
        group.append(element("div", "activity-title", names.get(row.slot) + " · " + row.channel_name),
          element("div", "activity-sub", localTime(row.started) + " · Клиент " + row.viewer.slice(0, 8) + " · " +
            (row.reason === "playlist" ? "Плейлист перестал обновляться" :
              row.reason === "startup" ? "Повторные отказы при открытии" : "Повторные отказы запросов") + " · " +
            (row.recovered != null ? "Выдача возобновилась через " + duration(row.recovered - row.started) +
              (row.recovery_slot !== row.slot ? " · Резерв: " + names.get(row.recovery_slot) : "") :
              open ? "Продолжается" : "Возобновление не зафиксировано")));
        episodes.append(group);
      }
    } catch (error) {
      if (request !== stabilityRequest || state.view !== "stability" || app.hidden) return;
      resetStability();
      text("stability-notice", "Не удалось загрузить данные стабильности.");
    }
  }

  async function refresh(force) {
    if (state.busy || app.hidden) return;
    state.busy = true;
    $("refresh-button").disabled = true;
    let received = false;
    try {
      if (state.view === "stability") await loadStability();
      const data = await api("overview");
      updateOverview(data);
      received = true;
      await loadChannels(force || state.epgStatus !== data.epg.status);
      if (state.view === "history") await loadHistory();
      if (state.view === "incidents") await loadIncidents();
    } catch (error) {
      if (!app.hidden && !received) {
        const last = state.overview || {channels: null, epg: {covered: null}};
        text("connection-error", "Нет связи с админкой. Текущие показатели недоступны.");
        updateOverview({...last, connection_lost: true, gateway_online: false,
          resources: {}, cached_mib: null, stalled_streams: null, active_streams: null,
          max_streams: null, streams: [], upstream_requests_active: null,
          upstream_requests_waiting: null, upstream_request_limit: null,
          delay_seconds: null, stream_limit_denials: null,
          warmup_timeouts: null, catalog_requests: null, admin_uptime_seconds: null});
      } else if (!app.hidden) {
        text("last-updated", "Не удалось обновить дополнительные данные");
      }
    } finally {
      state.busy = false;
      $("refresh-button").disabled = false;
    }
  }

  document.querySelectorAll(".nav-button").forEach(button => button.addEventListener("click", () => view(button.dataset.target)));
  document.querySelectorAll("[data-go]").forEach(button => button.addEventListener("click", () => view(button.dataset.go)));
  ["channel-search", "channel-group", "channel-filter"].forEach(id => $(id).addEventListener("input", () => { state.page = 0; renderChannels(); }));
  $("prev-page").addEventListener("click", () => { state.page--; renderChannels(); });
  $("next-page").addEventListener("click", () => { state.page++; renderChannels(); });
  $("cdn-cabin-switch").addEventListener("click", event => {
    const button = event.target.closest("button[data-slot]");
    if (!button) return;
    state.cdnHome = Number(button.dataset.slot);
    if (state.overview) {
      renderCdnMonitor(state.overview);
    }
  });
  $("cdn-sources").addEventListener("click", async event => {
    const preview = event.target.closest("button[data-preview]");
    if (preview) { openPreview(preview.dataset.preview, preview.dataset.name); return; }
    const rename = event.target.closest("button[data-viewer]");
    if (rename) {
      const name = window.prompt("Имя телевизора (до 50 символов; пустое имя сбрасывает название)", rename.dataset.name);
      if (name === null) return;
      if (name.trim().length > 50) { window.alert("Максимум 50 символов"); return; }
      rename.disabled = true;
      try {
        await api("viewer-label", {method:"POST", headers:{"Content-Type":"application/json",
          "X-Requested-With":"XMLHttpRequest"}, body:JSON.stringify({id:rename.dataset.viewer, name})});
        await refresh(true);
      } catch (error) { window.alert(error.message); }
      finally { rename.disabled = false; }
      return;
    }
    const button = event.target.closest("button[data-home]");
    if (!button || !state.overview) return;
    state.cdnHome = Number(button.dataset.home);
    if (button.dataset.channel) state.cdnChannelByHome[state.cdnHome] = button.dataset.channel;
    else delete state.cdnChannelByHome[state.cdnHome];
    view("cdn");
    renderCdnMonitor(state.overview);
  });
  $("cdn-channel-select").addEventListener("change", event => {
    state.cdnChannelByHome[state.cdnHome] = event.target.value;
    if (state.overview) renderCdnMonitor(state.overview);
  });
  $("refresh-button").addEventListener("click", () => refresh(true));
  $("profiles-container").addEventListener("click", event => {
    const button = event.target.closest("button[data-copy]");
    if (button) copyTvLink(button);
  });
  for (const id of ["history-days", "history-slot"]) {
    $(id).addEventListener("change", () => {
      historyPages.rank = historyPages.recent = 0;
      resetHistorySelection();
    });
  }
  for (const list of ["rank", "recent"]) {
    for (const [direction, step] of [["prev", -1], ["next", 1]]) {
      $("history-" + list + "-" + direction).addEventListener("click", () => {
        historyPages[list] += step;
        $("history-" + list + "-prev").disabled = $("history-" + list + "-next").disabled = true;
        resetHistorySelection();
      });
    }
  }
  $("history-event-close").addEventListener("click", () => {
    resetHistorySelection();
    $("history-slot").focus();
  });
  for (const [id, step] of [["history-event-prev", -1], ["history-event-next", 1]]) {
    $(id).addEventListener("click", () => {
      if (!historySelection) return;
      historySelection.page += step;
      $("history-event-prev").disabled = $("history-event-next").disabled = true;
      text("history-event-list", "Загрузка событий…");
      loadHistory();
    });
  }
  for (const id of ["stability-slot", "stability-days"]) $(id).addEventListener("change", () => {
    resetStability();
    text("stability-notice", "Загрузка данных…");
    loadStability();
  });
  $("stability-reset").addEventListener("click", clearStability);
  $("stability-prev").addEventListener("click", () => { stabilityPage--; renderStabilityChannels(); });
  $("stability-next").addEventListener("click", () => { stabilityPage++; renderStabilityChannels(); });
  $("incident-days").addEventListener("change", loadIncidents);
  $("incident-filter").addEventListener("change", loadIncidents);
  $("incident-refresh").addEventListener("click", loadIncidents);
  $("incident-export").addEventListener("click", exportIncidents);
  $("incident-clear").addEventListener("click", clearIncidents);
  $("login-form").addEventListener("submit", async event => {
    event.preventDefault();
    text("login-error", "");
    $("login-button").disabled = true;
    try {
      await api("login", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({password:$("password").value})});
      $("password").value = "";
      showApp();
      view("overview");
      await refresh(true);
    } catch (_error) {
      text("login-error", "Неверный пароль или временная блокировка входа.");
    } finally {
      $("login-button").disabled = false;
    }
  });
  $("logout-button").addEventListener("click", async () => {
    try { await api("logout", {method:"POST"}); } catch (_error) {}
    showLogin();
  });
  (async () => {
    try {
      await api("session");
      showApp();
      await refresh(true);
    } catch (_error) {
      showLogin();
    }
  })();
  setInterval(() => refresh(false), 15000);
})();
