(function () {
  const PAGE_SIZE = 50;
  const LOAD_MORE_ROOT_MARGIN = "0px 0px 300px 0px";
  const DEFAULT_FETCH_TIMEOUT_MS = 15000;
  const LONG_FETCH_TIMEOUT_MS = 90000;
  const RESUME_COOLDOWN_MS = 3000;
  const LONG_ABSENCE_REFRESH_MS = 5 * 60 * 1000;

  let csrfToken = document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";
  let csrfRefreshPromise = null;
  let redirectingToLogin = false;

  function setCsrfToken(token) {
    if (!token) return;
    csrfToken = String(token);
    const meta = document.querySelector('meta[name="csrf-token"]');
    if (meta) meta.setAttribute("content", csrfToken);
  }

  function postHeaders(extra) {
    const h = { ...(extra || {}) };
    if (csrfToken) h["X-CSRF-Token"] = csrfToken;
    return h;
  }

  function redirectToLogin() {
    if (redirectingToLogin) return;
    redirectingToLogin = true;
    showToast("Session expired — redirecting to sign in…");
    window.setTimeout(() => {
      window.location.assign("/login");
    }, 300);
  }

  async function refreshCsrfToken() {
    if (csrfRefreshPromise) return csrfRefreshPromise;
    csrfRefreshPromise = (async () => {
      const controller = new AbortController();
      const timer = window.setTimeout(() => controller.abort(), DEFAULT_FETCH_TIMEOUT_MS);
      try {
        const resp = await fetch("/api/auth/csrf", {
          method: "GET",
          credentials: "same-origin",
          cache: "no-store",
          signal: controller.signal,
        });
        if (resp.status === 401) {
          redirectToLogin();
          throw new Error("Session expired");
        }
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const headerTok = resp.headers.get("X-CSRF-Token");
        if (headerTok) setCsrfToken(headerTok);
        const data = await resp.json();
        if (data && data.csrf_token) setCsrfToken(data.csrf_token);
        return csrfToken;
      } finally {
        window.clearTimeout(timer);
        csrfRefreshPromise = null;
      }
    })();
    return csrfRefreshPromise;
  }

  function waitMs(ms) {
    return new Promise((resolve) => window.setTimeout(resolve, ms));
  }

  async function apiFetch(url, options = {}) {
    const method = String(options.method || "GET").toUpperCase();
    const timeoutMs = Number(options.timeoutMs || DEFAULT_FETCH_TIMEOUT_MS);
    const externalSignal = options.signal || null;
    const retryOnNetwork =
      options.retryOnNetwork !== undefined
        ? Boolean(options.retryOnNetwork)
        : method === "GET" || method === "HEAD";
    const includeCsrf = method !== "GET" && method !== "HEAD" && method !== "OPTIONS";

    async function performOnce(allowCsrfRetry, allowNetRetry) {
      const controller = new AbortController();
      let timedOut = false;
      const timer = window.setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, timeoutMs);
      const onExternalAbort = () => controller.abort();
      if (externalSignal) {
        if (externalSignal.aborted) {
          window.clearTimeout(timer);
          const err = new DOMException("Aborted", "AbortError");
          err.isExternalAbort = true;
          throw err;
        }
        externalSignal.addEventListener("abort", onExternalAbort, { once: true });
      }
      const headers = includeCsrf ? postHeaders(options.headers) : { ...(options.headers || {}) };
      try {
        const resp = await fetch(url, {
          method,
          headers,
          body: options.body,
          credentials: "same-origin",
          cache: options.cache || (method === "GET" ? "no-cache" : undefined),
          signal: controller.signal,
        });
        const nextCsrf = resp.headers.get("X-CSRF-Token");
        if (nextCsrf) setCsrfToken(nextCsrf);

        if (resp.status === 401) {
          redirectToLogin();
          const err = new Error("Session expired");
          err.status = 401;
          throw err;
        }
        if (
          allowCsrfRetry &&
          includeCsrf &&
          resp.status === 403 &&
          resp.headers.get("X-CSRF-Error") === "1"
        ) {
          await refreshCsrfToken();
          return performOnce(false, allowNetRetry);
        }
        return resp;
      } catch (err) {
        if (err && err.name === "AbortError") {
          if (timedOut) {
            const timeoutErr = new Error("Request timed out");
            timeoutErr.isTimeout = true;
            throw timeoutErr;
          }
          err.isExternalAbort = true;
          throw err;
        }
        if (
          allowNetRetry &&
          retryOnNetwork &&
          err instanceof TypeError &&
          (typeof navigator === "undefined" || navigator.onLine !== false)
        ) {
          await waitMs(350);
          return performOnce(allowCsrfRetry, false);
        }
        if (typeof navigator !== "undefined" && navigator.onLine === false) {
          const offErr = new Error("You appear to be offline");
          offErr.isOffline = true;
          throw offErr;
        }
        throw err;
      } finally {
        window.clearTimeout(timer);
        if (externalSignal) {
          externalSignal.removeEventListener("abort", onExternalAbort);
        }
      }
    }

    return performOnce(true, true);
  }

  async function extractErrorDetail(resp) {
    try {
      const data = await resp.json();
      if (data && data.detail) return String(data.detail);
    } catch (_e) {
      // ignore non-JSON error body
    }
    return `HTTP ${resp.status}`;
  }
  function safeExternalUrl(raw) {
    if (!raw) return "#";
    try {
      const parsed = new URL(String(raw), window.location.origin);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        return parsed.href;
      }
    } catch (_e) {}
    return "#";
  }
  const appEl = document.getElementById("articles-app");
  const metaEl = document.getElementById("feeds-meta-json");
  const feedsMeta = metaEl ? JSON.parse(metaEl.textContent || "{}") : {};
  const groupIconsEl = document.getElementById("group-icons-json");
  const groupIcons = groupIconsEl ? JSON.parse(groupIconsEl.textContent || "{}") : {};

  const state = {
    view: appEl ? appEl.dataset.view || "all" : "all",
    category: appEl ? appEl.dataset.category || "" : "",
    feedId: appEl && appEl.dataset.feedId ? Number(appEl.dataset.feedId) : null,
    fromTs: appEl ? appEl.dataset.fromTs || "" : "",
    toTs: appEl ? appEl.dataset.toTs || "" : "",
    preset: appEl ? appEl.dataset.preset || "all" : "all",
    onlyUnread: appEl ? appEl.dataset.onlyUnread === "1" : true,
    showRead: appEl ? appEl.dataset.showRead === "1" : false,
    includeIgnored: appEl ? appEl.dataset.includeIgnored === "1" : false,
    sortOrder: appEl ? appEl.dataset.sortOrder || "oldest" : "oldest",
    readSince: appEl ? appEl.dataset.readSince || "" : "",
    totalUnread: appEl ? Number(appEl.dataset.totalUnread || 0) : 0,
    savedCount: appEl ? Number(appEl.dataset.savedCount || 0) : 0,
    showArticlePreview: appEl ? appEl.dataset.showArticlePreview === "1" : false,
    autoMarkReadMode: appEl ? appEl.dataset.autoMarkReadMode || "tldr_and_timer" : "tldr_and_timer",
    autoMarkReadDelaySec:
      appEl && appEl.dataset.autoMarkReadDelay !== undefined
        ? Math.max(0, Number(appEl.dataset.autoMarkReadDelay || 0))
        : 3,
    mobileAfterMarkRead: appEl ? appEl.dataset.mobileAfterMarkRead || "back_to_list" : "back_to_list",
    shareButtonAction: appEl ? appEl.dataset.shareButtonAction || "share" : "share",
    activeArticleId: null,
    activeTab: "tldr",
    listHasMore: false,
    listNextOffset: 0,
  };

  let loadedArticles = [];
  const articleCache = new Map();
  const inFlightExtract = new Map();
  const inFlightCompress = new Map();
  const inFlightControllers = new Map();
  const compressErrors = new Map();
  const extractErrors = new Map();

  let loadSeq = 0;
  let readerSeq = 0;
  let markAllInFlight = false;
  let listLoadingMore = false;
  let listLoadMoreError = null;
  let loadMoreObserver = null;
  let loadMoreObserverMode = null;
  let toastTimer = null;
  let autoReadTimer = null;
  let autoReadTargetId = null;
  let autoReadDeadlineMs = null;
  let manualUnreadForOpenId = null;
  let lastHiddenAt = null;
  let lastResumeAt = 0;
  let resumeInFlight = null;

  function isMobileReaderLayout() {
    return window.innerWidth < 1100;
  }

  function clearAutoMarkReadTimer() {
    if (autoReadTimer !== null) {
      window.clearTimeout(autoReadTimer);
      autoReadTimer = null;
    }
    autoReadTargetId = null;
    autoReadDeadlineMs = null;
  }

  function firePendingAutoMarkRead(id, fallbackArt) {
    autoReadTimer = null;
    autoReadTargetId = null;
    autoReadDeadlineMs = null;
    const latest = articleCache.get(id) || fallbackArt;
    if (
      Number(state.activeArticleId) === id &&
      manualUnreadForOpenId !== id &&
      !(latest && (latest.read_at || latest.is_read))
    ) {
      toggleArticleRead(id, true, { source: "auto" });
    }
  }

  function flushDueAutoMarkRead() {
    if (
      autoReadTargetId !== null &&
      autoReadDeadlineMs !== null &&
      Date.now() >= autoReadDeadlineMs
    ) {
      if (autoReadTimer !== null) {
        window.clearTimeout(autoReadTimer);
      }
      const id = autoReadTargetId;
      firePendingAutoMarkRead(id, articleCache.get(id));
    }
  }

  function abortStaleActionRequests() {
    inFlightControllers.forEach((ctrl) => {
      try {
        ctrl.abort();
      } catch (_e) {}
    });
    inFlightControllers.clear();
    inFlightCompress.clear();
    inFlightExtract.clear();
    compressErrors.clear();
    extractErrors.clear();
  }

  async function reconnectAndReload({ reason, awayMs = 0, force = false } = {}) {
    flushDueAutoMarkRead();
    const now = Date.now();
    if (!force && resumeInFlight) return resumeInFlight;
    if (!force && reason !== "online" && reason !== "pageshow" && now - lastResumeAt < RESUME_COOLDOWN_MS) {
      return;
    }
    lastResumeAt = now;

    resumeInFlight = (async () => {
      abortStaleActionRequests();
      articleCache.clear();
      if (markAllInFlight) markAllInFlight = false;

      const activeId = state.activeArticleId !== null ? Number(state.activeArticleId) : null;
      const tasks = [
        pollFeedStatuses({ skipAutoListReload: true }),
        loadCurrentArticles(0, { silent: true }),
      ];

      if (activeId !== null) {
        tasks.push(
          (async () => {
            const seq = readerSeq;
            try {
              const resp = await apiFetch(`/api/articles/${encodeURIComponent(activeId)}`);
              if (!resp.ok) return;
              const freshArt = await resp.json();
              if (seq !== readerSeq || Number(state.activeArticleId) !== activeId) return;
              articleCache.set(activeId, freshArt);
              renderReaderView(freshArt, false);
              if (state.activeTab === "tldr" && !freshArt.compressed_text) {
                triggerAutoCompress(activeId);
              }
            } catch (_err) {
              // Keep current reader view if transient error occurs on resume
            }
          })(),
        );
      }

      await Promise.allSettled(tasks);
      renderViewHeader();

      if (awayMs >= LONG_ABSENCE_REFRESH_MS && state.view !== "saved") {
        triggerRefreshAllFeeds({ silentError: true });
      }
    })().finally(() => {
      resumeInFlight = null;
    });

    return resumeInFlight;
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      lastHiddenAt = Date.now();
      return;
    }
    const awayMs = lastHiddenAt ? Date.now() - lastHiddenAt : 0;
    lastHiddenAt = null;
    flushDueAutoMarkRead();
    if (awayMs >= RESUME_COOLDOWN_MS) {
      reconnectAndReload({ reason: "visibilitychange", awayMs });
    }
  });
  window.addEventListener("pagehide", () => {
    lastHiddenAt = Date.now();
  });
  document.addEventListener("freeze", () => {
    lastHiddenAt = Date.now();
  });
  document.addEventListener("resume", () => {
    const awayMs = lastHiddenAt ? Date.now() - lastHiddenAt : 0;
    lastHiddenAt = null;
    reconnectAndReload({ reason: "resume", awayMs });
  });
  window.addEventListener("pageshow", (ev) => {
    if (ev && ev.persisted) {
      const awayMs = lastHiddenAt ? Date.now() - lastHiddenAt : 0;
      lastHiddenAt = null;
      reconnectAndReload({ reason: "pageshow", awayMs, force: true });
    }
  });
  window.addEventListener("online", () => {
    reconnectAndReload({ reason: "online", awayMs: 0, force: true });
  });
  window.addEventListener("focus", flushDueAutoMarkRead);

  function evaluateAutoMarkRead(art, options = {}) {
    if (!art || state.autoMarkReadMode === "off") return;
    const id = Number(art.id);
    if (Number(state.activeArticleId) !== id) return;
    if (art.read_at || art.is_read) return;
    if (manualUnreadForOpenId === id) return;

    const mode = state.autoMarkReadMode;
    const delayMs = Math.max(0, Number(state.autoMarkReadDelaySec || 0)) * 1000;
    const tldrReady = Boolean(art.compressed_text) || Boolean(options.compressFailed);

    if (mode === "tldr_ready") {
      if (!tldrReady) return;
      clearAutoMarkReadTimer();
      toggleArticleRead(id, true, { source: "auto" });
      return;
    }
    if (mode === "tldr_and_timer" && !tldrReady) {
      return;
    }
    if (autoReadTargetId === id && autoReadTimer !== null) {
      return;
    }
    clearAutoMarkReadTimer();
    if (delayMs === 0) {
      toggleArticleRead(id, true, { source: "auto" });
      return;
    }
    autoReadTargetId = id;
    autoReadDeadlineMs = Date.now() + delayMs;
    autoReadTimer = window.setTimeout(() => {
      firePendingAutoMarkRead(id, art);
    }, delayMs);
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function showToast(message, actionLabel, onAction) {
    const toast = document.getElementById("app-toast");
    const msgEl = document.getElementById("app-toast-msg");
    const actBtn = document.getElementById("app-toast-action");
    if (!toast || !msgEl || !actBtn) return;
    msgEl.textContent = message;
    if (actionLabel && onAction) {
      actBtn.textContent = actionLabel;
      actBtn.style.display = "";
      actBtn.onclick = () => {
        toast.classList.remove("is-visible");
        onAction();
      };
    } else {
      actBtn.style.display = "none";
      actBtn.onclick = null;
    }
    toast.classList.add("is-visible");
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => {
      toast.classList.remove("is-visible");
    }, 4000);
  }

  function htmlToCleanText(str) {
    const doc = new DOMParser().parseFromString(str, "text/html");
    doc.querySelectorAll("script, style, noscript, svg, iframe").forEach((n) => n.remove());
    const walker = doc.createTreeWalker(doc.body, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      if (!node.parentElement || !node.parentElement.closest("pre, code")) {
        node.nodeValue = node.nodeValue.replace(/\s+/g, " ");
      }
    }
    doc.querySelectorAll("br").forEach((br) => br.replaceWith("\n"));
    doc.querySelectorAll("li").forEach((li) => {
      li.prepend(document.createTextNode("\n• "));
      li.append(document.createTextNode("\n"));
    });
    doc
      .querySelectorAll("p, div, h1, h2, h3, h4, h5, h6, blockquote, tr, section, article, ul, ol, hr")
      .forEach((blk) => {
        blk.prepend(document.createTextNode("\n\n"));
        blk.append(document.createTextNode("\n\n"));
      });
    return doc.body.textContent || "";
  }

  function formatReadableText(raw) {
    if (!raw) return "";
    let text = String(raw)
      .replace(/[\u200b\u200c\u200d\ufeff]/g, "")
      .replace(/\u00a0/g, " ")
      .replace(/\r\n?|\u2028|\u2029/g, "\n");
    const htmlTagRe = /<\/?(p|br|div|a|span|ul|ol|li|strong|em|b|i|h[1-6]|blockquote|section|article|table|tr|td|img)\b[^>]*>/i;
    const entityRe = /&(?:#\d+|#x[0-9a-f]+|[a-z]+);/i;
    if (htmlTagRe.test(text) || entityRe.test(text)) {
      text = htmlToCleanText(text);
      if (htmlTagRe.test(text)) text = htmlToCleanText(text);
    }
    const paragraphs = text
      .replace(/\r\n?/g, "\n")
      .split(/\n[ \t]*\n+/)
      .map((para) => {
        const lines = para
          .split("\n")
          .map((l) => l.replace(/[ \t]+/g, " ").trim())
          .filter(Boolean);
        if (lines.length === 0) return "";
        const out = [];
        for (const line of lines) {
          const isBullet = /^(?:[•\-*–—]|\d+[.)])\s+/.test(line);
          if (out.length === 0 || isBullet) {
            out.push(line);
          } else {
            const prev = out[out.length - 1];
            if (/[a-z]-$/i.test(prev) && /^[a-z]/.test(line)) {
              out[out.length - 1] = prev.slice(0, -1) + line;
            } else {
              out[out.length - 1] = `${prev} ${line}`;
            }
          }
        }
        return out.join("\n");
      })
      .filter(Boolean);
    return paragraphs.join("\n\n").trim();
  }

  function formatTimeAgo(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    const diffSec = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
    if (diffSec < 60) return `${diffSec}s`;
    const diffMin = Math.floor(diffSec / 60);
    if (diffMin < 60) return `${diffMin}m`;
    const diffHr = Math.floor(diffMin / 60);
    if (diffHr < 24) return `${diffHr}h`;
    return `${Math.floor(diffHr / 24)}d`;
  }

  function formatLocalTs(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function formatLocalTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    const pad = (n) => String(n).padStart(2, "0");
    return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function formatDurationShort(sec) {
    const s = Math.max(0, Math.floor(sec));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m`;
    const h = Math.floor(m / 60);
    if (h < 24) return `${h}h`;
    return `${Math.floor(h / 24)}d`;
  }

  function formatLastRunLabel(iso) {
    if (!iso) return "never";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    const ago = formatDurationShort((Date.now() - d.getTime()) / 1000);
    return `${formatLocalTime(iso)} (${ago} ago)`;
  }

  function formatNextRunLabel(iso, intervalMinutes) {
    const iv = Number(intervalMinutes || 0);
    if (iv <= 0) return "manual";
    if (!iso) return `planned (every ${iv}m)`;
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    const diffSec = Math.floor((d.getTime() - Date.now()) / 1000);
    const plannedTime = formatLocalTime(iso);
    if (diffSec <= 0) return `due now (${plannedTime} · ${iv}m)`;
    return `next ${plannedTime} (in ${formatDurationShort(diffSec)})`;
  }

  function toLocalInputValue(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function createSvgIcon(paths, filled) {
    const svgNS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(svgNS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", filled ? "currentColor" : "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    for (const d of paths) {
      const path = document.createElementNS(svgNS, "path");
      path.setAttribute("d", d);
      svg.appendChild(path);
    }
    return svg;
  }

  function createShareOrCopySvg(mode) {
    const svgNS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(svgNS, "svg");
    svg.setAttribute("width", "16");
    svg.setAttribute("height", "16");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    if (mode === "copied") {
      const p = document.createElementNS(svgNS, "path");
      p.setAttribute("d", "M20 6 9 17l-5-5");
      svg.appendChild(p);
      return svg;
    }
    if (mode === "copy") {
      const rect = document.createElementNS(svgNS, "rect");
      rect.setAttribute("x", "9");
      rect.setAttribute("y", "9");
      rect.setAttribute("width", "13");
      rect.setAttribute("height", "13");
      rect.setAttribute("rx", "2");
      rect.setAttribute("ry", "2");
      const p = document.createElementNS(svgNS, "path");
      p.setAttribute("d", "M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1");
      svg.appendChild(rect);
      svg.appendChild(p);
      return svg;
    }
    [
      [18, 5],
      [6, 12],
      [18, 19],
    ].forEach(([cx, cy]) => {
      const c = document.createElementNS(svgNS, "circle");
      c.setAttribute("cx", String(cx));
      c.setAttribute("cy", String(cy));
      c.setAttribute("r", "3");
      svg.appendChild(c);
    });
    [
      [8.59, 13.51, 15.42, 17.49],
      [15.41, 6.51, 8.59, 10.49],
    ].forEach(([x1, y1, x2, y2]) => {
      const line = document.createElementNS(svgNS, "line");
      line.setAttribute("x1", String(x1));
      line.setAttribute("y1", String(y1));
      line.setAttribute("x2", String(x2));
      line.setAttribute("y2", String(y2));
      svg.appendChild(line);
    });
    return svg;
  }

  function getEffectiveShareMode() {
    if (
      state.shareButtonAction === "share" &&
      typeof navigator !== "undefined" &&
      typeof navigator.share === "function"
    ) {
      return "share";
    }
    return "copy";
  }

  const copiedFeedbackTimers = new WeakMap();

  function applyShareButtonAppearance(btn, mode) {
    if (!btn) return;
    const isCopied = mode === "copied";
    const resolvedMode = isCopied ? "copied" : mode || getEffectiveShareMode();
    const labelText = isCopied ? "Copied" : resolvedMode === "share" ? "Share" : "Copy link";
    const titleText = isCopied
      ? "Link copied"
      : resolvedMode === "share"
        ? "Share article"
        : "Copy link";

    btn.classList.toggle("is-copied", isCopied);
    btn.title = titleText;
    btn.setAttribute("aria-label", titleText);

    const existingSvg = btn.querySelector("svg");
    const nextSvg = createShareOrCopySvg(resolvedMode);
    if (existingSvg) existingSvg.replaceWith(nextSvg);
    else btn.prepend(nextSvg);

    const labelEl = btn.querySelector(".btn-label");
    if (labelEl) labelEl.textContent = labelText;
  }

  function clearCopiedFeedback(btn) {
    if (!btn) return;
    const prevTimer = copiedFeedbackTimers.get(btn);
    if (prevTimer) {
      window.clearTimeout(prevTimer);
      copiedFeedbackTimers.delete(btn);
    }
    applyShareButtonAppearance(btn, getEffectiveShareMode());
  }

  function flashCopiedState(btn) {
    if (!btn) return;
    const prevTimer = copiedFeedbackTimers.get(btn);
    if (prevTimer) window.clearTimeout(prevTimer);
    applyShareButtonAppearance(btn, "copied");
    const timer = window.setTimeout(() => {
      copiedFeedbackTimers.delete(btn);
      applyShareButtonAppearance(btn, getEffectiveShareMode());
    }, 1500);
    copiedFeedbackTimers.set(btn, timer);
  }

  function syncAllShareButtons() {
    const mode = getEffectiveShareMode();
    const readerShareBtn = document.getElementById("reader-share-btn");
    if (readerShareBtn && !readerShareBtn.classList.contains("is-copied")) {
      applyShareButtonAppearance(readerShareBtn, mode);
    }
    document.querySelectorAll(".row-share-btn").forEach((btn) => {
      if (!btn.classList.contains("is-copied")) {
        applyShareButtonAppearance(btn, mode);
      }
    });
  }

  async function copyTextToClipboard(text) {
    if (typeof navigator !== "undefined" && navigator.clipboard && navigator.clipboard.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch (_err) {
        // Fall through to legacy textarea copy (e.g. non-secure context or restricted permission)
      }
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.left = "-9999px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    try {
      ta.focus();
      ta.select();
      ta.setSelectionRange(0, text.length);
      const ok = document.execCommand("copy");
      if (!ok) throw new Error("Copy command failed");
    } finally {
      ta.remove();
    }
  }

  async function shareArticle(art, triggerBtn) {
    const url = safeExternalUrl(art && art.canonical_url);
    if (url === "#") return;
    if (getEffectiveShareMode() === "share") {
      try {
        await navigator.share({
          title: art && art.title ? String(art.title) : "",
          url,
        });
        return;
      } catch (err) {
        if (err && err.name === "AbortError") return;
      }
    }
    try {
      await copyTextToClipboard(url);
      flashCopiedState(triggerBtn);
      showToast("Link copied");
    } catch (_err) {
      showToast("Could not copy link");
    }
  }

  function createDefaultEntitySvg(fallbackKind) {
    if (fallbackKind === "group") {
      return createSvgIcon([
        "M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z",
      ]);
    }
    const svgNS = "http://www.w3.org/2000/svg";
    const svg = createSvgIcon(["M4 11a9 9 0 0 1 9 9", "M4 4a16 16 0 0 1 16 16"]);
    const circle = document.createElementNS(svgNS, "circle");
    circle.setAttribute("cx", "5");
    circle.setAttribute("cy", "19");
    circle.setAttribute("r", "1");
    circle.setAttribute("fill", "currentColor");
    svg.appendChild(circle);
    return svg;
  }

  function createEntityIconEl(iconMeta, fallbackKind = "feed", extraClass = "") {
    const cls = extraClass ? `entity-icon ${extraClass}` : "entity-icon";
    if (iconMeta && iconMeta.kind === "emoji" && iconMeta.value) {
      const span = el("span", `${cls} entity-icon-emoji`, iconMeta.value);
      span.setAttribute("aria-hidden", "true");
      return span;
    }
    if (iconMeta && iconMeta.kind === "image" && iconMeta.value) {
      const wrap = el("span", `${cls} entity-icon-wrap`);
      wrap.setAttribute("aria-hidden", "true");
      const img = el("img", "entity-icon-img");
      img.src = iconMeta.value;
      img.alt = "";
      img.loading = "lazy";
      img.addEventListener("error", () => wrap.classList.add("is-fallback"));
      const fallbackSvg = createDefaultEntitySvg(fallbackKind);
      fallbackSvg.setAttribute("class", "entity-icon-fallback");
      wrap.appendChild(img);
      wrap.appendChild(fallbackSvg);
      return wrap;
    }
    const wrap = el("span", `${cls} entity-icon-wrap is-default`);
    wrap.setAttribute("aria-hidden", "true");
    const fallbackSvg = createDefaultEntitySvg(fallbackKind);
    fallbackSvg.setAttribute("class", "entity-icon-fallback");
    wrap.appendChild(fallbackSvg);
    return wrap;
  }

  function createIconBadge(className, label, paths) {
    const badge = el("span", `badge badge-icon ${className}`);
    badge.title = label;
    badge.setAttribute("aria-label", label);
    badge.appendChild(createSvgIcon(paths));
    return badge;
  }

  function createExtractedIconBadge() {
    return createIconBadge("badge-pending badge-extracted", "Extracted", [
      "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z",
      "M14 2v6h6",
      "M16 13H8",
      "M16 17H8",
      "M10 9H8",
    ]);
  }

  function createCompressedIconBadge() {
    return createIconBadge("badge-done badge-compressed", "Compressed", [
      "M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3z",
      "M19 16l.9 2.1L22 19l-2.1.9L19 22l-.9-2.1L16 19l2.1-.9L19 16z",
    ]);
  }

  function parseCompressedPayload(raw) {
    if (!raw) return null;
    const trimmed = String(raw).trim();
    if (trimmed.startsWith("{")) {
      try {
        const obj = JSON.parse(trimmed);
        if (
          obj &&
          (typeof obj.tldr === "string" ||
            typeof obj.body === "string" ||
            Array.isArray(obj.key_points))
        ) {
          return obj;
        }
      } catch (_e) {
        return null;
      }
    }
    return null;
  }

  function appendInlineMarkdown(parent, text) {
    const src = String(text || "");
    const tokenRe = /`([^`\n]+)`|\*\*([^*\n](?:.*?[^*\n])?)\*\*|\*([^*\s\n](?:[^*\n]*?[^*\s\n])?)\*/g;
    let lastIndex = 0;
    let match;
    while ((match = tokenRe.exec(src)) !== null) {
      if (match.index > lastIndex) {
        parent.appendChild(document.createTextNode(src.slice(lastIndex, match.index)));
      }
      if (match[1] !== undefined) {
        parent.appendChild(el("code", "md-code", match[1]));
      } else if (match[2] !== undefined) {
        const strong = document.createElement("strong");
        appendInlineMarkdown(strong, match[2]);
        parent.appendChild(strong);
      } else if (match[3] !== undefined) {
        const em = document.createElement("em");
        appendInlineMarkdown(em, match[3]);
        parent.appendChild(em);
      }
      lastIndex = tokenRe.lastIndex;
    }
    if (lastIndex < src.length) {
      parent.appendChild(document.createTextNode(src.slice(lastIndex)));
    }
  }

  function renderSafeMarkdown(raw) {
    const root = el("div", "tldr-body-md");
    const lines = String(raw || "").replace(/\r\n?/g, "\n").split("\n");
    const isHeading = (l) => /^#{1,6}\s+/.test(l);
    const isHr = (l) => /^(?:---+|\*\*\*+)\s*$/.test(l);
    const isQuote = (l) => /^>\s?/.test(l);
    const isUl = (l) => /^[-*•]\s+/.test(l);
    const isOl = (l) => /^\d+[.)]\s+/.test(l);
    const isBlockStart = (l) => !l.trim() || isHeading(l) || isHr(l) || isQuote(l) || isUl(l) || isOl(l);

    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      const trimmed = line.trim();
      if (!trimmed) {
        i += 1;
        continue;
      }
      const hMatch = trimmed.match(/^#{1,6}\s+(.*)$/);
      if (hMatch) {
        const h = document.createElement("h4");
        h.className = "md-heading";
        appendInlineMarkdown(h, hMatch[1].trim());
        root.appendChild(h);
        i += 1;
        continue;
      }
      if (isHr(trimmed)) {
        root.appendChild(el("hr", "md-hr"));
        i += 1;
        continue;
      }
      if (isQuote(trimmed)) {
        const qLines = [];
        while (i < lines.length && isQuote(lines[i].trim())) {
          qLines.push(lines[i].trim().replace(/^>\s?/, ""));
          i += 1;
        }
        const bq = el("blockquote", "md-blockquote");
        qLines.forEach((ql, idx) => {
          if (idx > 0) bq.appendChild(document.createElement("br"));
          appendInlineMarkdown(bq, ql);
        });
        root.appendChild(bq);
        continue;
      }
      if (isUl(trimmed)) {
        const ul = el("ul", "md-list");
        while (i < lines.length) {
          const cur = lines[i];
          const curTrim = cur.trim();
          const m = curTrim.match(/^[-*•]\s+(.*)$/);
          if (!m) break;
          let itemText = m[1].trim();
          i += 1;
          while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !isBlockStart(lines[i].trim())) {
            itemText += ` ${lines[i].trim()}`;
            i += 1;
          }
          const li = document.createElement("li");
          appendInlineMarkdown(li, itemText);
          ul.appendChild(li);
        }
        root.appendChild(ul);
        continue;
      }
      if (isOl(trimmed)) {
        const firstMatch = trimmed.match(/^(\d+)[.)]\s+(.*)$/);
        const ol = el("ol", "md-list md-list-ordered");
        const startNum = firstMatch ? Number(firstMatch[1]) : 1;
        if (startNum > 1) ol.start = startNum;
        while (i < lines.length) {
          const cur = lines[i];
          const curTrim = cur.trim();
          const m = curTrim.match(/^\d+[.)]\s+(.*)$/);
          if (!m) break;
          let itemText = m[1].trim();
          i += 1;
          while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !isBlockStart(lines[i].trim())) {
            itemText += ` ${lines[i].trim()}`;
            i += 1;
          }
          const li = document.createElement("li");
          appendInlineMarkdown(li, itemText);
          ol.appendChild(li);
        }
        root.appendChild(ol);
        continue;
      }
      const pLines = [];
      while (i < lines.length && !isBlockStart(lines[i].trim())) {
        pLines.push(lines[i].trim());
        i += 1;
      }
      const p = el("p", "md-p");
      appendInlineMarkdown(p, pLines.join(" "));
      root.appendChild(p);
    }
    return root;
  }

  function buildPageUrl(overrides = {}) {
    const v = overrides.view !== undefined ? overrides.view : state.view;
    const cat = overrides.category !== undefined ? overrides.category : state.category;
    const fid = overrides.feedId !== undefined ? overrides.feedId : state.feedId;
    const fromTs = overrides.fromTs !== undefined ? overrides.fromTs : state.fromTs;
    const toTs = overrides.toTs !== undefined ? overrides.toTs : state.toTs;
    const preset = overrides.preset !== undefined ? overrides.preset : state.preset;
    const showRead = overrides.showRead !== undefined ? overrides.showRead : state.showRead;
    const includeIgnored = overrides.includeIgnored !== undefined ? overrides.includeIgnored : state.includeIgnored;
    const sortOrder = overrides.sortOrder !== undefined ? overrides.sortOrder : state.sortOrder;

    const params = new URLSearchParams();
    if (v && v !== "all") params.set("view", v);
    if (v === "group" && cat) params.set("category", cat);
    if ((v === "feed" || v === "saved") && fid) params.set("feed_id", String(fid));
    if (fromTs) params.set("from_ts", fromTs);
    if (toTs) params.set("to_ts", toTs);
    if (!fromTs && !toTs && preset && preset !== "all") params.set("preset", preset);
    if (showRead) params.set("show_read", "1");
    if (includeIgnored) params.set("show_ignored", "1");
    if (sortOrder && sortOrder !== "oldest") params.set("sort", sortOrder);
    const qs = params.toString();
    return qs ? `/articles?${qs}` : "/articles";
  }

  function closeMobileDrawer() {
    if (window.innerWidth < 768) {
      const cb = document.getElementById("drawer-toggle");
      if (cb) cb.checked = false;
    }
  }

  function computeGroupUnread(category) {
    let sum = 0;
    for (const f of Object.values(feedsMeta)) {
      if (f.category === category) sum += Number(f.unread_count || 0);
    }
    return sum;
  }

  function computeActiveViewCount() {
    if (state.view === "saved") {
      if (state.feedId && feedsMeta[String(state.feedId)]) {
        return Number(feedsMeta[String(state.feedId)].saved_count || 0);
      }
      return Number(state.savedCount || 0);
    }
    if (state.view === "feed" && state.feedId && feedsMeta[String(state.feedId)]) {
      return Number(feedsMeta[String(state.feedId)].unread_count || 0);
    }
    if (state.view === "group" && state.category) {
      return computeGroupUnread(state.category);
    }
    return Number(state.totalUnread || 0);
  }

  function syncTopPrimaryNav(totalUnread) {
    const unreadIds = ["nav-unread-badge", "nav-more-unread-badge"];
    if (totalUnread !== undefined && totalUnread !== null) {
      unreadIds.forEach((id) => {
        const badge = document.getElementById(id);
        if (!badge) return;
        badge.textContent = String(totalUnread);
        badge.style.display = totalUnread > 0 ? "inline-flex" : "none";
      });
    }
    document
      .querySelectorAll("#top-primary-nav .nav-tab, #nav-more-menu .nav-more-item")
      .forEach((item) => {
        if (item.dataset.topNav === "all") item.classList.add("active");
      });
    if (typeof window.__rssDistillLayoutTopNav === "function") {
      window.__rssDistillLayoutTopNav();
    }
  }

  function syncSidebarActiveClass() {
    document.querySelectorAll("#articles-sidebar-nav a.sidebar-nav-item").forEach((link) => {
      const lv = link.dataset.navView || "all";
      const lcat = link.dataset.category || "";
      const lfid = link.dataset.feedId ? Number(link.dataset.feedId) : null;
      let isActive = false;
      if (state.view === "all" && lv === "all") isActive = true;
      else if (state.view === "saved" && lv === "saved" && lfid === state.feedId) isActive = true;
      else if (state.view === "group" && lv === "group" && lcat === state.category) isActive = true;
      else if (state.view === "feed" && lv === "feed" && lfid === state.feedId) isActive = true;
      link.classList.toggle("active", isActive);
    });
  }

  function syncSidebarCounts() {
    const allBadge = document.getElementById("sidebar-all-count");
    if (allBadge) {
      allBadge.textContent = String(state.totalUnread);
      allBadge.classList.toggle("has-unread", state.totalUnread > 0);
    }
    const savedBadge = document.getElementById("sidebar-saved-count");
    const savedLink = document.getElementById("sidebar-link-saved");
    if (savedBadge) {
      savedBadge.textContent = String(state.savedCount);
      savedBadge.classList.toggle("has-saved", state.savedCount > 0);
    }
    if (savedLink) {
      savedLink.classList.toggle("is-muted", state.savedCount <= 0);
    }

    document.querySelectorAll(".sidebar-group").forEach((grpEl) => {
      const cat = grpEl.dataset.groupCategory || "";
      const unread = computeGroupUnread(cat);
      const countEl = grpEl.querySelector(".sidebar-group-count");
      if (countEl) {
        countEl.textContent = String(unread);
        countEl.classList.toggle("has-unread", unread > 0);
      }
      const grpLink = grpEl.querySelector(".sidebar-group-link");
      if (grpLink) grpLink.classList.toggle("is-muted", unread <= 0);
    });

    document.querySelectorAll("li[data-sidebar-feed-id]").forEach((li) => {
      const fid = li.dataset.sidebarFeedId;
      const meta = feedsMeta[fid];
      if (!meta) return;
      const unread = Number(meta.unread_count || 0);
      const link = li.querySelector("a.sidebar-nav-item");
      if (link) {
        link.classList.toggle("is-muted", unread <= 0);
        const existingIcon = link.querySelector(".sidebar-item-left > .entity-icon");
        if (existingIcon && meta.icon) {
          existingIcon.replaceWith(createEntityIconEl(meta.icon, "feed"));
        }
      }
      const badge = li.querySelector(".sidebar-feed-count");
      if (badge) {
        badge.textContent = String(unread);
        badge.classList.toggle("has-unread", unread > 0);
      }
      const dot = li.querySelector(".sidebar-status-dot");
      if (dot) {
        dot.classList.toggle("is-refreshing", Boolean(meta.refreshing));
        dot.classList.toggle("is-error", !meta.refreshing && Number(meta.consecutive_failures || 0) > 0);
        dot.title = meta.refreshing
          ? "Refreshing…"
          : Number(meta.consecutive_failures || 0) > 0
            ? `Error (${meta.consecutive_failures}x)`
            : "";
      }
    });
  }

  function rebuildSavedFeedsSidebar(savedCountsByFeed) {
    if (savedCountsByFeed && typeof savedCountsByFeed === "object") {
      for (const [fid, meta] of Object.entries(feedsMeta)) {
        meta.saved_count = Number(savedCountsByFeed[fid] || 0);
      }
    }
    const list = document.getElementById("sidebar-saved-feeds");
    if (!list) return;
    list.textContent = "";
    const entries = Object.values(feedsMeta)
      .filter((f) => Number(f.saved_count || 0) > 0)
      .sort((a, b) => String(a.name).localeCompare(String(b.name)));
    if (entries.length === 0) {
      list.style.display = "none";
      return;
    }
    list.style.display = "";
    for (const f of entries) {
      const li = el("li");
      li.dataset.savedFeedId = String(f.id);
      const a = el("a", "sidebar-nav-item sidebar-subitem");
      a.href = buildPageUrl({ view: "saved", feedId: f.id, category: "" });
      a.dataset.navView = "saved";
      a.dataset.feedId = String(f.id);
      if (state.view === "saved" && state.feedId === f.id) a.classList.add("active");
      const left = el("span", "sidebar-item-left");
      left.appendChild(createEntityIconEl(f.icon, "feed", "entity-icon-sm"));
      left.appendChild(el("span", "sidebar-item-label", f.name));
      const right = el("span", "sidebar-item-right");
      right.appendChild(el("span", "sidebar-count has-saved sidebar-saved-feed-count", String(f.saved_count)));
      a.appendChild(left);
      a.appendChild(right);
      li.appendChild(a);
      list.appendChild(li);
    }
  }

  function updateGlobalUnreadBadges(filteredUnread, totalUnread) {
    if (filteredUnread !== undefined && filteredUnread !== null) {
      state.totalUnread = Number(filteredUnread);
    }
    syncTopPrimaryNav(totalUnread);
    syncSidebarCounts();
    renderViewHeader();
  }

  function renderViewHeader() {
    const titleIconEl = document.getElementById("view-title-icon");
    const titleEl = document.getElementById("view-title");
    const catBadge = document.getElementById("view-category-badge");
    const countBadge = document.getElementById("total-unread-badge");
    const refBadge = document.getElementById("view-refreshing-badge");
    const errBadge = document.getElementById("view-error-badge");
    const feedMetaEl = document.getElementById("view-feed-meta");
    const lastRunEl = document.getElementById("view-feed-last-run");
    const nextRunEl = document.getElementById("view-feed-next-run");
    const errDetailEl = document.getElementById("view-feed-error-detail");
    const refreshBtn = document.getElementById("view-refresh-btn");
    const markBtn = document.getElementById("mark-all-read-btn");
    const nonSavedFields = document.getElementById("filters-non-saved-fields");
    const filterCheckboxes = document.getElementById("filters-checkboxes");

    const isSaved = state.view === "saved";
    const feedMeta = state.feedId ? feedsMeta[String(state.feedId)] : null;
    const activeCount = computeActiveViewCount();

    if (titleIconEl) {
      titleIconEl.textContent = "";
      if (isSaved && feedMeta) {
        titleIconEl.appendChild(createEntityIconEl(feedMeta.icon, "feed", "entity-icon-lg"));
      } else if (state.view === "group" && state.category) {
        titleIconEl.appendChild(createEntityIconEl(groupIcons[state.category], "group", "entity-icon-lg"));
      } else if (state.view === "feed" && feedMeta) {
        titleIconEl.appendChild(createEntityIconEl(feedMeta.icon, "feed", "entity-icon-lg"));
      }
    }

    if (titleEl) {
      if (isSaved) {
        titleEl.textContent = feedMeta ? `Saved · ${feedMeta.name}` : "Saved";
      } else if (state.view === "group" && state.category) {
        titleEl.textContent = state.category;
      } else if (state.view === "feed" && feedMeta) {
        titleEl.textContent = feedMeta.name;
      } else {
        titleEl.textContent = "All Articles";
      }
    }

    if (catBadge) {
      if (state.view === "feed" && feedMeta) {
        catBadge.textContent = "";
        catBadge.appendChild(createEntityIconEl(groupIcons[feedMeta.category], "group", "entity-icon-sm"));
        catBadge.appendChild(document.createTextNode(feedMeta.category));
        catBadge.style.display = "inline-flex";
        catBadge.style.alignItems = "center";
        catBadge.style.gap = "0.3rem";
      } else {
        catBadge.style.display = "none";
      }
    }

    if (countBadge) {
      countBadge.textContent = String(activeCount);
      const label = isSaved ? `${activeCount} saved` : `${activeCount} new`;
      countBadge.title = label;
      countBadge.setAttribute("aria-label", label);
      const colorCls = isSaved
        ? (activeCount > 0 ? "badge-warning" : "badge-idle")
        : (activeCount > 0 ? "badge-new" : "badge-idle");
      countBadge.className = `badge badge-count ${colorCls}`;
    }

    if (state.view === "feed" && feedMeta) {
      if (feedMetaEl) feedMetaEl.style.display = "";
      if (lastRunEl) {
        lastRunEl.dataset.iso = feedMeta.last_checked_at || "";
        lastRunEl.textContent = formatLastRunLabel(feedMeta.last_checked_at);
        lastRunEl.title = feedMeta.last_checked_at ? formatLocalTs(feedMeta.last_checked_at) : "Never checked";
      }
      if (nextRunEl) {
        nextRunEl.dataset.iso = feedMeta.next_run_at || "";
        nextRunEl.dataset.interval = String(feedMeta.refresh_interval_minutes || 0);
        nextRunEl.textContent = formatNextRunLabel(feedMeta.next_run_at, feedMeta.refresh_interval_minutes);
      }
      const failures = Number(feedMeta.consecutive_failures || 0);
      if (refBadge) refBadge.style.display = feedMeta.refreshing ? "" : "none";
      if (errBadge) {
        errBadge.textContent = failures > 0 ? `Error (${failures}x)` : "Error";
        errBadge.style.display = failures > 0 ? "" : "none";
      }
      if (errDetailEl) {
        errDetailEl.textContent = failures > 0 && feedMeta.last_error ? `· ${feedMeta.last_error}` : "";
        errDetailEl.style.display = failures > 0 && feedMeta.last_error ? "" : "none";
      }
    } else {
      if (feedMetaEl) feedMetaEl.style.display = "none";
      if (refBadge) refBadge.style.display = "none";
      if (errBadge) errBadge.style.display = "none";
    }

    if (refreshBtn) {
      refreshBtn.style.display = isSaved ? "none" : "";
      const isRef = state.view === "feed" && feedMeta
        ? Boolean(feedMeta.refreshing)
        : state.view === "group"
          ? Object.values(feedsMeta).some((f) => f.category === state.category && f.refreshing)
          : Object.values(feedsMeta).some((f) => f.refreshing);
      refreshBtn.disabled = isRef;
      refreshBtn.classList.toggle("is-refreshing", isRef);
      const refLabel = state.view === "feed" ? "Refresh feed" : state.view === "group" ? `Refresh ${state.category}` : "Refresh all feeds";
      refreshBtn.title = refLabel;
      refreshBtn.setAttribute("aria-label", refLabel);
    }

    if (markBtn) {
      markBtn.style.display = isSaved ? "none" : "";
      markBtn.disabled = markAllInFlight || activeCount === 0;
      const markLabel = getMarkAllReadLabel();
      markBtn.title = markLabel;
      markBtn.setAttribute("aria-label", markLabel);
    }

    if (nonSavedFields) nonSavedFields.style.display = isSaved ? "none" : "";
    if (filterCheckboxes) filterCheckboxes.style.display = isSaved ? "none" : "flex";

    renderActiveFilterChips();
    renderListEndActions();
  }

  function getMarkAllReadLabel() {
    if (state.view === "feed") return "Mark feed as read";
    if (state.view === "group") return `Mark ${state.category} as read`;
    return "Mark all as read";
  }

  function disconnectLoadMoreObserver() {
    if (loadMoreObserver) {
      loadMoreObserver.disconnect();
      loadMoreObserver = null;
    }
    loadMoreObserverMode = null;
  }

  function loadMoreArticles() {
    if (!state.listHasMore || listLoadingMore) return;
    listLoadMoreError = null;
    loadCurrentArticles(state.listNextOffset);
  }

  function syncLoadMoreObserver() {
    const sentinel = document.getElementById("list-load-more-sentinel");
    if (
      !sentinel ||
      !state.listHasMore ||
      listLoadingMore ||
      listLoadMoreError ||
      typeof IntersectionObserver !== "function"
    ) {
      disconnectLoadMoreObserver();
      return;
    }
    const mode = isMobileReaderLayout() ? "mobile" : "desktop";
    const rootEl = mode === "mobile" ? null : document.getElementById("articles-list");
    if (!loadMoreObserver || loadMoreObserverMode !== mode) {
      disconnectLoadMoreObserver();
      loadMoreObserverMode = mode;
      loadMoreObserver = new IntersectionObserver(
        (entries) => {
          if (entries.some((entry) => entry.isIntersecting)) {
            disconnectLoadMoreObserver();
            loadMoreArticles();
          }
        },
        {
          root: rootEl,
          rootMargin: LOAD_MORE_ROOT_MARGIN,
        },
      );
    }
    loadMoreObserver.observe(sentinel);
  }

  function renderListEndActions() {
    const list = document.getElementById("articles-list");
    if (!list) return;
    const existing = list.querySelector("#list-end-actions, .load-more-wrap");
    if (existing) existing.remove();
    if (list.querySelectorAll(".article-row").length === 0) {
      disconnectLoadMoreObserver();
      return;
    }

    const activeCount = computeActiveViewCount();
    const showLoadMore = Boolean(state.listHasMore);
    const showMarkAll = state.view !== "saved" && activeCount > 0;
    if (!showLoadMore && !showMarkAll) {
      disconnectLoadMoreObserver();
      return;
    }

    const wrap = el("div", "list-end-actions");
    wrap.id = "list-end-actions";

    if (showLoadMore) {
      const sentinel = el("div", "list-load-more-sentinel");
      sentinel.id = "list-load-more-sentinel";
      if (listLoadingMore) {
        const status = el("div", "list-load-more-status", "Loading more articles…");
        status.setAttribute("role", "status");
        status.setAttribute("aria-live", "polite");
        sentinel.appendChild(status);
      } else if (listLoadMoreError) {
        const errWrap = el("div", "list-load-more-error");
        errWrap.appendChild(el("span", "", `Could not load more articles (${listLoadMoreError})`));
        const retryBtn = el("button", "load-more-retry-btn", "Retry");
        retryBtn.type = "button";
        retryBtn.addEventListener("click", () => {
          listLoadMoreError = null;
          loadMoreArticles();
        });
        errWrap.appendChild(retryBtn);
        sentinel.appendChild(errWrap);
      } else if (typeof IntersectionObserver !== "function") {
        const fallbackBtn = el("button", "load-more-retry-btn", "Load more articles");
        fallbackBtn.type = "button";
        fallbackBtn.addEventListener("click", loadMoreArticles);
        sentinel.appendChild(fallbackBtn);
      }
      wrap.appendChild(sentinel);
    }

    if (showMarkAll) {
      const footerMarkBtn = el("button", "btn-mark-all-read list-end-mark-all-btn");
      footerMarkBtn.type = "button";
      footerMarkBtn.id = "list-end-mark-all-read-btn";
      footerMarkBtn.disabled = markAllInFlight;
      const labelText = `${getMarkAllReadLabel()} (${activeCount})`;
      footerMarkBtn.setAttribute("aria-label", labelText);
      footerMarkBtn.appendChild(createSvgIcon(["M18 6 7 17l-5-5", "m22 10-7.5 7.5L13 16"], false));
      footerMarkBtn.appendChild(el("span", "", labelText));
      footerMarkBtn.addEventListener("click", markAllVisibleAsRead);
      wrap.appendChild(footerMarkBtn);

      if (!showLoadMore) {
        wrap.appendChild(el("div", "list-end-caption", `End of list · ${activeCount} unread`));
      }
    }

    list.appendChild(wrap);
    syncLoadMoreObserver();
  }

  function renderActiveFilterChips() {
    const bar = document.getElementById("active-filter-chips");
    const dot = document.getElementById("filters-active-dot");
    const toggleBtn = document.getElementById("filters-toggle-btn");
    if (!bar) return;
    bar.textContent = "";

    const chips = [];
    if (state.view !== "saved") {
      if (state.fromTs || state.toTs) {
        if (state.preset === "today") chips.push({ label: "Today", clear: () => navigateWithFilters({ preset: "all", fromTs: "", toTs: "" }) });
        else if (state.preset === "24h") chips.push({ label: "Last 24h", clear: () => navigateWithFilters({ preset: "all", fromTs: "", toTs: "" }) });
        else if (state.preset === "7d") chips.push({ label: "Last 7d", clear: () => navigateWithFilters({ preset: "all", fromTs: "", toTs: "" }) });
        else {
          const rangeLabel = `${state.fromTs ? formatLocalTs(state.fromTs) : "…"} → ${state.toTs ? formatLocalTs(state.toTs) : "…"}`;
          chips.push({ label: rangeLabel, clear: () => navigateWithFilters({ preset: "all", fromTs: "", toTs: "" }) });
        }
      }
      if (state.showRead) {
        chips.push({ label: "Showing read", clear: () => navigateWithFilters({ showRead: false }) });
      }
      if (state.includeIgnored) {
        chips.push({ label: "Showing ignored", clear: () => navigateWithFilters({ includeIgnored: false }) });
      }
    }
    if (state.sortOrder !== "oldest") {
      chips.push({ label: "Newest first", clear: () => navigateWithFilters({ sortOrder: "oldest" }) });
    }

    if (dot) dot.style.display = chips.length > 0 ? "" : "none";
    if (toggleBtn) toggleBtn.classList.toggle("is-active", chips.length > 0);
    if (chips.length === 0) {
      bar.style.display = "none";
      return;
    }
    bar.style.display = "flex";
    for (const chip of chips) {
      const span = el("span", "filter-chip");
      span.appendChild(document.createTextNode(chip.label));
      const rm = el("button", "filter-chip-remove", "×");
      rm.type = "button";
      rm.setAttribute("aria-label", `Remove ${chip.label} filter`);
      rm.addEventListener("click", chip.clear);
      span.appendChild(rm);
      bar.appendChild(span);
    }
  }

  function navigateWithFilters(overrides) {
    window.location.href = buildPageUrl(overrides);
  }

  // Filter drawer / bottom sheet wiring
  const filterForm = document.getElementById("articles-filter-form");
  const fromLocalEl = document.getElementById("filter-from-local");
  const toLocalEl = document.getElementById("filter-to-local");
  const fromUtcEl = document.getElementById("filter-from-utc");
  const toUtcEl = document.getElementById("filter-to-utc");
  const filtersPanel = document.getElementById("filters-panel");
  const filtersBackdrop = document.getElementById("filters-backdrop");
  const filtersToggleBtn = document.getElementById("filters-toggle-btn");
  const filtersCloseBtn = document.getElementById("filters-close-btn");
  const filtersResetBtn = document.getElementById("filters-reset-btn");

  const readerSettingsPanel = document.getElementById("reader-settings-panel");
  const readerSettingsBackdrop = document.getElementById("reader-settings-backdrop");
  const readerSettingsToggleBtn = document.getElementById("reader-settings-toggle-btn");
  const readerSettingsCloseBtn = document.getElementById("reader-settings-close-btn");
  const readerSettingsForm = document.getElementById("reader-settings-form");

  if (fromLocalEl && fromLocalEl.dataset.iso) fromLocalEl.value = toLocalInputValue(fromLocalEl.dataset.iso);
  if (toLocalEl && toLocalEl.dataset.iso) toLocalEl.value = toLocalInputValue(toLocalEl.dataset.iso);

  function setReaderSettingsOpen(open) {
    if (!readerSettingsPanel || !readerSettingsToggleBtn) return;
    if (open) setFiltersOpen(false);
    readerSettingsPanel.hidden = !open;
    readerSettingsToggleBtn.setAttribute("aria-expanded", open ? "true" : "false");
    readerSettingsToggleBtn.classList.toggle("is-active", open);
    if (readerSettingsBackdrop) readerSettingsBackdrop.classList.toggle("is-open", open);
  }

  function setFiltersOpen(open) {
    if (!filtersPanel || !filtersToggleBtn) return;
    if (open && readerSettingsPanel && !readerSettingsPanel.hidden) {
      setReaderSettingsOpen(false);
    }
    filtersPanel.hidden = !open;
    filtersToggleBtn.setAttribute("aria-expanded", open ? "true" : "false");
    if (filtersBackdrop) filtersBackdrop.classList.toggle("is-open", open);
  }

  if (filtersToggleBtn && filtersPanel) {
    filtersToggleBtn.addEventListener("click", () => setFiltersOpen(filtersPanel.hidden));
  }
  if (filtersCloseBtn) filtersCloseBtn.addEventListener("click", () => setFiltersOpen(false));
  if (filtersBackdrop) filtersBackdrop.addEventListener("click", () => setFiltersOpen(false));

  if (readerSettingsToggleBtn && readerSettingsPanel) {
    readerSettingsToggleBtn.addEventListener("click", () =>
      setReaderSettingsOpen(readerSettingsPanel.hidden)
    );
  }
  if (readerSettingsCloseBtn) {
    readerSettingsCloseBtn.addEventListener("click", () => setReaderSettingsOpen(false));
  }
  if (readerSettingsBackdrop) {
    readerSettingsBackdrop.addEventListener("click", () => setReaderSettingsOpen(false));
  }

  if (readerSettingsForm) {
    readerSettingsForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const saveBtn = document.getElementById("reader-settings-save-btn");
      const modeEl = document.getElementById("reader-setting-auto-mark-mode");
      const delayEl = document.getElementById("reader-setting-auto-mark-delay");
      const mobileEl = document.getElementById("reader-setting-mobile-after-read");
      const shareEl = document.getElementById("reader-setting-share-action");
      const previewEl = document.getElementById("reader-setting-show-preview");
      const payload = {
        auto_mark_read_mode: modeEl ? modeEl.value : state.autoMarkReadMode,
        auto_mark_read_delay_seconds: delayEl ? Number(delayEl.value || 0) : state.autoMarkReadDelaySec,
        mobile_after_mark_read: mobileEl ? mobileEl.value : state.mobileAfterMarkRead,
        share_button_action: shareEl ? shareEl.value : state.shareButtonAction,
        show_article_preview: previewEl ? previewEl.checked : state.showArticlePreview,
      };
      if (saveBtn) saveBtn.disabled = true;
      try {
        const resp = await apiFetch("/api/reader/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        if (!resp.ok) {
          throw new Error(await extractErrorDetail(resp));
        }
        const saved = await resp.json();
        const previewChanged = state.showArticlePreview !== Boolean(saved.show_article_preview);
        state.showArticlePreview = Boolean(saved.show_article_preview);
        state.autoMarkReadMode = saved.auto_mark_read_mode;
        state.autoMarkReadDelaySec = Math.max(0, Number(saved.auto_mark_read_delay_seconds || 0));
        state.mobileAfterMarkRead = saved.mobile_after_mark_read;
        state.shareButtonAction = saved.share_button_action || "share";
        if (appEl) {
          appEl.dataset.showArticlePreview = state.showArticlePreview ? "1" : "0";
          appEl.dataset.autoMarkReadMode = state.autoMarkReadMode;
          appEl.dataset.autoMarkReadDelay = String(state.autoMarkReadDelaySec);
          appEl.dataset.mobileAfterMarkRead = state.mobileAfterMarkRead;
          appEl.dataset.shareButtonAction = state.shareButtonAction;
        }
        syncAllShareButtons();
        setReaderSettingsOpen(false);
        if (previewChanged) {
          await loadCurrentArticles(0);
        }
        showToast("Reader settings saved");
      } catch (err) {
        showToast(err.message || "Failed to save reader settings");
      } finally {
        if (saveBtn) saveBtn.disabled = false;
      }
    });
  }

  if (filtersResetBtn) {
    filtersResetBtn.addEventListener("click", () => {
      navigateWithFilters({
        fromTs: "",
        toTs: "",
        preset: "all",
        showRead: false,
        includeIgnored: false,
        sortOrder: "oldest",
      });
    });
  }

  document.querySelectorAll("#filter-preset-pills .preset-pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      navigateWithFilters({ preset: pill.dataset.preset || "all", fromTs: "", toTs: "" });
    });
  });

  if (filterForm) {
    filterForm.addEventListener("submit", () => {
      const viewIn = document.getElementById("filter-view-input");
      const catIn = document.getElementById("filter-category-input");
      const fidIn = document.getElementById("filter-feed-id-input");
      if (viewIn) viewIn.value = state.view;
      if (catIn) catIn.value = state.category || "";
      if (fidIn) fidIn.value = state.feedId ? String(state.feedId) : "";
      if (fromLocalEl && fromUtcEl) {
        fromUtcEl.value = fromLocalEl.value ? new Date(fromLocalEl.value).toISOString() : "";
      }
      if (toLocalEl && toUtcEl) {
        toUtcEl.value = toLocalEl.value ? new Date(toLocalEl.value).toISOString() : "";
      }
    });
  }

  // On-demand extract / compress with deduplicated in-flight promises
  async function runArticleAction(articleId, action, options = {}) {
    const id = Number(articleId);
    const force = Boolean(options.force);
    const map = action === "compress" ? inFlightCompress : inFlightExtract;
    const ctrlKey = `${action}:${id}`;
    if (map.has(id) && !force) return map.get(id);
    if (map.has(id) && force) {
      await map.get(id).catch(() => {});
    }
    const controller = new AbortController();
    inFlightControllers.set(ctrlKey, controller);
    const qs = force && action === "compress" ? "?force=1" : "";
    const promise = (async () => {
      const resp = await apiFetch(`/api/articles/${encodeURIComponent(id)}/${action}${qs}`, {
        method: "POST",
        timeoutMs: LONG_FETCH_TIMEOUT_MS,
        signal: controller.signal,
        retryOnNetwork: true,
      });
      if (!resp.ok) throw new Error(await extractErrorDetail(resp));
      const art = await resp.json();
      articleCache.set(id, art);
      if (action === "compress") compressErrors.delete(id);
      if (action === "extract") extractErrors.delete(id);
      syncListRowFromArticle(art);
      return art;
    })();
    map.set(id, promise);
    try {
      return await promise;
    } catch (err) {
      if (err && err.isExternalAbort) {
        throw err;
      }
      if (action === "compress") compressErrors.set(id, err.message || "Compression failed");
      if (action === "extract") extractErrors.set(id, err.message || "Extraction failed");
      throw err;
    } finally {
      if (inFlightControllers.get(ctrlKey) === controller) {
        inFlightControllers.delete(ctrlKey);
      }
      if (map.get(id) === promise) {
        map.delete(id);
      }
    }
  }

  function syncListRowFromArticle(art) {
    const row = document.querySelector(`.article-row[data-article-id="${art.id}"]`);
    if (!row) return;
    const isRead = Boolean(art.read_at);
    const isSaved = Boolean(art.saved_at);
    row.dataset.isRead = isRead ? "1" : "0";
    row.dataset.isSaved = isSaved ? "1" : "0";
    row.classList.toggle("article-read", isRead);
    row.classList.toggle("article-saved", isSaved);

    if (!state.showArticlePreview) {
      const existingExcerpt = row.querySelector(".article-row-excerpt");
      if (existingExcerpt) existingExcerpt.remove();
    } else {
      const parsedComp = parseCompressedPayload(art.compressed_text);
      if (parsedComp && parsedComp.tldr) {
        let excerptEl = row.querySelector(".article-row-excerpt");
        if (!excerptEl) {
          excerptEl = el("p", "article-row-excerpt");
          const titleEl = row.querySelector(".article-row-title");
          if (titleEl) titleEl.after(excerptEl);
        }
        excerptEl.textContent = parsedComp.tldr;
      }
    }

    const meta = row.querySelector(".article-row-meta");
    if (meta) {
      const existingSource = meta.querySelector(".article-source-label");
      if (shouldShowSourcePill() && !existingSource) {
        const feedInfo = feedsMeta[String(art.feed_id)];
        const feedName = art.feed_name || (feedInfo ? feedInfo.name : "");
        if (feedName) {
          const tsEl = meta.querySelector(".tabular");
          appendSourcePill(meta, { ...art, feed_name: feedName }, tsEl);
        }
      }
    }

    const badges = row.querySelector(".article-badges");
    if (badges) {
      if (art.extracted_text && !badges.querySelector(".badge-extracted")) {
        badges.appendChild(createExtractedIconBadge());
      }
      if (art.compressed_text && !badges.querySelector(".badge-compressed")) {
        badges.appendChild(createCompressedIconBadge());
      }
    }

    const imgCount = Array.isArray(art.images) ? art.images.length : Number(art.image_count || 0);
    if (art.has_image) {
      let thumbWrap = row.querySelector(".article-thumb-wrap");
      if (!thumbWrap) {
        thumbWrap = buildListThumb(art.id, imgCount);
        row.appendChild(thumbWrap);
      } else {
        let countBadge = thumbWrap.querySelector(".article-thumb-count");
        if (imgCount > 1) {
          if (!countBadge) {
            countBadge = el("span", "article-thumb-count");
            thumbWrap.appendChild(countBadge);
          }
          countBadge.textContent = `+${imgCount - 1}`;
        } else if (countBadge) {
          countBadge.remove();
        }
      }
    }

    const rowSaveBtn = row.querySelector(".row-save-btn");
    if (rowSaveBtn) {
      rowSaveBtn.title = isSaved ? "Remove from Saved" : "Save for later";
      rowSaveBtn.setAttribute("aria-label", rowSaveBtn.title);
      rowSaveBtn.textContent = "";
      rowSaveBtn.appendChild(createSvgIcon(["M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"], isSaved));
    }

    const rowReadBtn = row.querySelector(".row-read-btn");
    if (rowReadBtn) {
      rowReadBtn.title = isRead ? "Mark unread" : "Mark as read";
      rowReadBtn.setAttribute("aria-label", rowReadBtn.title);
      rowReadBtn.textContent = "";
      rowReadBtn.appendChild(
        createSvgIcon(
          isRead
            ? ["M3 7v6h6", "M21 17a9 9 0 0 0-9-9 9 9 0 0 0-6 2.3L3 13"]
            : ["M20 6L9 17l-5-5"],
        ),
      );
    }
  }

  function renderDetailsGroup(title, rows) {
    const group = el("div", "details-group");
    group.appendChild(el("div", "details-group-title", title));
    const dl = el("dl", "meta-kv");
    rows.forEach(([label, value]) => {
      const row = el("div", "meta-kv-row");
      row.appendChild(el("dt", "meta-kv-key", label));
      const val = value === null || value === undefined || value === "" ? "—" : String(value);
      row.appendChild(el("dd", "meta-kv-val", val));
      dl.appendChild(row);
    });
    group.appendChild(dl);
    return group;
  }

  function buildSkeletonBlock(labelText) {
    const box = el("div", "reader-loading-card");
    const title = el("div", "reader-loading-title");
    title.appendChild(el("span", "skeleton-pulse-dot"));
    title.appendChild(el("span", null, labelText));
    box.appendChild(title);
    box.appendChild(el("div", "skeleton-line"));
    box.appendChild(el("div", "skeleton-line"));
    box.appendChild(el("div", "skeleton-line"));
    return box;
  }

  function getArticleImages(art) {
    if (Array.isArray(art.images) && art.images.length > 0) {
      return art.images;
    }
    if (art.has_image) {
      return [
        {
          id: 0,
          position: 0,
          alt_text: art.title || "",
          width: null,
          height: null,
          url: `/api/articles/${encodeURIComponent(art.id)}/image`,
        },
      ];
    }
    return [];
  }

  let activeLightboxCleanup = null;

  function openImageLightbox(images, startIndex) {
    if (!images || images.length === 0) return;
    if (activeLightboxCleanup) activeLightboxCleanup();

    let idx = Math.max(0, Math.min(startIndex || 0, images.length - 1));
    const overlay = el("div", "image-lightbox");
    overlay.setAttribute("role", "dialog");
    overlay.setAttribute("aria-modal", "true");
    overlay.setAttribute("aria-label", "Image viewer");

    const topbar = el("div", "image-lightbox-topbar");
    const counter = el("span", "image-lightbox-counter");
    const closeBtn = el("button", "image-lightbox-close", "✕");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", "Close image viewer");
    topbar.appendChild(counter);
    topbar.appendChild(closeBtn);
    overlay.appendChild(topbar);

    const stage = el("div", "image-lightbox-stage");
    const prevBtn = el("button", "image-lightbox-nav image-lightbox-prev", "‹");
    prevBtn.type = "button";
    prevBtn.setAttribute("aria-label", "Previous image");
    const imgEl = el("img", "image-lightbox-img");
    const nextBtn = el("button", "image-lightbox-nav image-lightbox-next", "›");
    nextBtn.type = "button";
    nextBtn.setAttribute("aria-label", "Next image");
    stage.appendChild(prevBtn);
    stage.appendChild(imgEl);
    stage.appendChild(nextBtn);
    overlay.appendChild(stage);

    const captionEl = el("div", "image-lightbox-caption");
    overlay.appendChild(captionEl);

    function syncSlide() {
      const cur = images[idx];
      imgEl.src = cur.url;
      imgEl.alt = cur.alt_text || "";
      counter.textContent = images.length > 1 ? `${idx + 1} / ${images.length}` : "";
      captionEl.textContent = cur.alt_text || "";
      captionEl.style.display = cur.alt_text ? "" : "none";
      prevBtn.style.display = images.length > 1 ? "" : "none";
      nextBtn.style.display = images.length > 1 ? "" : "none";
      prevBtn.disabled = idx <= 0;
      nextBtn.disabled = idx >= images.length - 1;
    }

    function close() {
      document.removeEventListener("keydown", onKey);
      overlay.remove();
      activeLightboxCleanup = null;
    }

    function onKey(e) {
      if (e.key === "Escape") close();
      else if (e.key === "ArrowLeft" && idx > 0) {
        idx -= 1;
        syncSlide();
      } else if (e.key === "ArrowRight" && idx < images.length - 1) {
        idx += 1;
        syncSlide();
      }
    }

    closeBtn.addEventListener("click", close);
    overlay.addEventListener("click", (e) => {
      if (e.target === overlay || e.target === stage) close();
    });
    prevBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      if (idx > 0) {
        idx -= 1;
        syncSlide();
      }
    });
    nextBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      if (idx < images.length - 1) {
        idx += 1;
        syncSlide();
      }
    });
    document.addEventListener("keydown", onKey);
    activeLightboxCleanup = close;

    syncSlide();
    document.body.appendChild(overlay);
  }

  function renderArticleGallery(images, articleTitle) {
    if (!images || images.length === 0) return null;
    const section = el("section", "reader-gallery");
    section.setAttribute("aria-label", "Article images");

    if (images.length === 1) {
      const imgMeta = images[0];
      const fig = el("figure", "reader-gallery-single");
      const img = el("img", "reader-gallery-img");
      img.src = imgMeta.url;
      img.alt = imgMeta.alt_text || articleTitle || "";
      img.loading = "lazy";
      if (imgMeta.width && imgMeta.height) {
        img.width = imgMeta.width;
        img.height = imgMeta.height;
        img.style.aspectRatio = `${imgMeta.width} / ${imgMeta.height}`;
      }
      img.addEventListener("error", () => section.remove());
      img.addEventListener("click", () => openImageLightbox(images, 0));
      fig.appendChild(img);
      if (imgMeta.alt_text) {
        fig.appendChild(el("figcaption", "reader-gallery-caption", imgMeta.alt_text));
      }
      section.appendChild(fig);
      return section;
    }

    section.appendChild(el("div", "takeaways-heading", `Images (${images.length})`));
    const grid = el("div", "reader-gallery-grid");
    images.forEach((imgMeta, index) => {
      const fig = el("figure", "reader-gallery-item");
      const img = el("img", "reader-gallery-img");
      img.src = imgMeta.url;
      img.alt = imgMeta.alt_text || articleTitle || "";
      img.loading = "lazy";
      if (imgMeta.width && imgMeta.height) {
        img.width = imgMeta.width;
        img.height = imgMeta.height;
        img.style.aspectRatio = `${imgMeta.width} / ${imgMeta.height}`;
      }
      img.addEventListener("error", () => fig.remove());
      img.addEventListener("click", () => openImageLightbox(images, index));
      fig.appendChild(img);
      if (imgMeta.alt_text) {
        fig.appendChild(el("figcaption", "reader-gallery-caption", imgMeta.alt_text));
      }
      grid.appendChild(fig);
    });
    section.appendChild(grid);
    return section;
  }

  function renderReaderTabContent(container, art) {
    container.textContent = "";
    const id = Number(art.id);
    const images = getArticleImages(art);

    if (state.activeTab === "tldr") {
      if (art.compressed_text && !inFlightCompress.has(id)) {
        const parsedComp = parseCompressedPayload(art.compressed_text);
        if (parsedComp) {
          if (parsedComp.tldr) {
            const callout = el("div", "tldr-callout");
            callout.appendChild(el("div", "tldr-callout-label", "TL;DR"));
            callout.appendChild(el("p", "tldr-callout-text", parsedComp.tldr));
            container.appendChild(callout);
          }
          if (typeof parsedComp.body === "string" && parsedComp.body.trim()) {
            container.appendChild(renderSafeMarkdown(parsedComp.body));
          } else {
            const kps = parsedComp.key_points || [];
            if (kps.length > 0) {
              container.appendChild(el("div", "takeaways-heading", "Key Takeaways"));
              const ul = el("ul", "takeaways-list");
              kps.forEach((pt) => {
                const li = document.createElement("li");
                appendInlineMarkdown(li, String(pt));
                ul.appendChild(li);
              });
              container.appendChild(ul);
            }
          }
        } else {
          container.appendChild(el("div", "article-reading-prose", art.compressed_text));
        }
        if (compressErrors.has(id)) {
          const notice = el("div", "reader-notice");
          notice.appendChild(
            el("span", null, `Could not regenerate TL;DR (${compressErrors.get(id)}).`)
          );
          container.appendChild(notice);
        }
        const actions = el("div", "tldr-actions");
        const regenBtn = el("button", "btn btn-sm tldr-regenerate-btn", "Regenerate TL;DR");
        regenBtn.type = "button";
        regenBtn.addEventListener("click", () => triggerForceCompress(id));
        actions.appendChild(regenBtn);
        container.appendChild(actions);
        const gallery = renderArticleGallery(images, art.title);
        if (gallery) container.appendChild(gallery);
        return;
      }

      if (inFlightCompress.has(id)) {
        const msg = art.compressed_text
          ? "Regenerating AI TL;DR…"
          : "Generating AI TL;DR automatically…";
        container.appendChild(buildSkeletonBlock(msg));
      } else if (compressErrors.has(id)) {
        const notice = el("div", "reader-notice");
        notice.appendChild(el("span", null, `Could not generate TL;DR (${compressErrors.get(id)}).`));
        const retryBtn = el("button", "btn btn-sm", "Retry TL;DR");
        retryBtn.type = "button";
        retryBtn.addEventListener("click", () => triggerAutoCompress(id));
        notice.appendChild(retryBtn);
        container.appendChild(notice);
      } else {
        container.appendChild(buildSkeletonBlock("Preparing TL;DR…"));
      }

      const instantText = formatReadableText(art.extracted_text || art.rss_text || art.summary);
      if (instantText) {
        container.appendChild(el("div", "takeaways-heading", "RSS Preview"));
        container.appendChild(el("div", "article-reading-prose", instantText));
      }
      const gallery = renderArticleGallery(images, art.title);
      if (gallery) container.appendChild(gallery);
      return;
    }

    if (state.activeTab === "full") {
      if (art.extracted_text) {
        const pretty = formatReadableText(art.extracted_text);
        if (pretty) container.appendChild(el("div", "article-reading-prose", pretty));
        else container.appendChild(el("p", "meta", "No extracted article text available."));
      } else if (inFlightExtract.has(id)) {
        container.appendChild(buildSkeletonBlock("Extracting full article…"));
      } else if (extractErrors.has(id)) {
        const notice = el("div", "reader-notice");
        notice.appendChild(el("span", null, `Extraction failed (${extractErrors.get(id)}).`));
        const retryBtn = el("button", "btn btn-sm", "Retry Extraction");
        retryBtn.type = "button";
        retryBtn.addEventListener("click", () => triggerAutoExtract(id));
        notice.appendChild(retryBtn);
        container.appendChild(notice);
      } else {
        container.appendChild(buildSkeletonBlock("Fetching full article…"));
      }
      const gallery = renderArticleGallery(images, art.title);
      if (gallery) container.appendChild(gallery);
      return;
    }

    if (state.activeTab === "rss") {
      const pretty = formatReadableText(art.rss_text || art.summary);
      if (pretty) container.appendChild(el("div", "article-reading-prose", pretty));
      else container.appendChild(el("p", "meta", "No RSS summary text available."));
      const gallery = renderArticleGallery(images, art.title);
      if (gallery) container.appendChild(gallery);
      return;
    }

    // Details tab
    const groups = el("div", "details-groups");
    const costLabel =
      art.compression_cost_usd === null || art.compression_cost_usd === undefined
        ? "—"
        : `$${Number(art.compression_cost_usd).toFixed(6)}`;
    groups.appendChild(
      renderDetailsGroup("Identity & Links", [
        ["ID", art.id],
        ["UUID", art.uuid],
        ["GUID", art.guid],
        ["Issue / Story", `${art.issue_id ?? "—"} / ${art.story_id ?? "—"}`],
        ["URL Hash", art.url_hash],
        ["Canonical URL", art.canonical_url],
        ["Image URL", art.image_url],
        ["Images Cached", images.length],
      ]),
    );
    groups.appendChild(
      renderDetailsGroup("Timestamps", [
        ["Published At", formatLocalTs(art.published_at)],
        ["Discovered At", formatLocalTs(art.discovered_at)],
        ["Read At", formatLocalTs(art.read_at)],
        ["Saved At", formatLocalTs(art.saved_at)],
        ["Compressed At", formatLocalTs(art.compressed_at)],
      ]),
    );
    groups.appendChild(
      renderDetailsGroup("Processing & Extraction", [
        ["Status", art.status],
        ["Ignore Reason", art.ignore_reason],
        ["Attempts", art.attempts],
        ["Extraction Method", art.extraction_method],
      ]),
    );
    groups.appendChild(
      renderDetailsGroup("Compression & Cost", [
        ["Provider", art.compression_provider],
        ["Model", art.compression_model],
        ["Tokens (In / Out)", `${art.compression_input_tokens ?? 0} / ${art.compression_output_tokens ?? 0}`],
        ["Estimated Cost", costLabel],
      ]),
    );
    container.appendChild(groups);
  }

  function syncReaderActionBars(art) {
    const isRead = Boolean(art && art.read_at);
    const isSaved = Boolean(art && art.saved_at);
    const url = art ? art.canonical_url : "#";
    const feedInfo = art && feedsMeta[String(art.feed_id)] ? feedsMeta[String(art.feed_id)] : null;
    const feedName = (art && art.feed_name) || (feedInfo ? feedInfo.name : "Article");
    const tsIso = art ? art.published_at || art.discovered_at : "";

    const topMeta = document.getElementById("reader-topbar-meta");
    if (topMeta) {
      topMeta.textContent = "";
      if (art) {
        const iconMeta = art.feed_icon || (feedInfo ? feedInfo.icon : null);
        topMeta.appendChild(createEntityIconEl(iconMeta, "feed", "entity-icon-sm"));
        topMeta.appendChild(el("span", "reader-topbar-feed", feedName));
        topMeta.appendChild(el("span", "reader-topbar-time-mobile", `· ${formatTimeAgo(tsIso)} ago`));
        topMeta.appendChild(
          el("span", "reader-topbar-time-desktop", `· ${formatLocalTs(tsIso)} (${formatTimeAgo(tsIso)} ago)`),
        );
      }
    }

    const saveBtn = document.getElementById("reader-save-btn");
    if (saveBtn) {
      saveBtn.disabled = !art;
      saveBtn.classList.toggle("is-saved", isSaved);
      const labelEl = saveBtn.querySelector(".btn-label");
      if (labelEl) labelEl.textContent = isSaved ? "Saved" : "Save";
      const saveTitle = isSaved ? "Remove from Saved" : "Save for later";
      saveBtn.title = saveTitle;
      saveBtn.setAttribute("aria-label", saveTitle);
    }

    const origLink = document.getElementById("reader-orig-btn");
    const safeUrl = safeExternalUrl(url);
    if (origLink) {
      origLink.href = safeUrl;
      origLink.rel = "noopener noreferrer";
      origLink.style.pointerEvents = art ? "" : "none";
      origLink.style.opacity = art ? "" : "0.5";
    }

    const shareBtn = document.getElementById("reader-share-btn");
    if (shareBtn) {
      shareBtn.disabled = !art || safeUrl === "#";
      clearCopiedFeedback(shareBtn);
    }

    const readBtn = document.getElementById("reader-read-btn");
    if (readBtn) {
      readBtn.disabled = !art;
      readBtn.classList.toggle("btn-primary", !isRead);
      readBtn.classList.toggle("is-read-done", isRead);
      const readLabel = isRead ? "Mark Unread" : "Mark Read";
      const labelEl = readBtn.querySelector(".btn-label");
      if (labelEl) labelEl.textContent = readLabel;
      readBtn.title = readLabel;
      readBtn.setAttribute("aria-label", readLabel);
    }
  }

  function renderReaderView(art, isInitialLoad) {
    const emptyEl = document.getElementById("reader-empty-state");
    const bodyEl = document.getElementById("reader-article-wrap");
    if (!emptyEl || !bodyEl) return;

    if (!art) {
      emptyEl.hidden = false;
      bodyEl.hidden = true;
      bodyEl.textContent = "";
      syncReaderActionBars(null);
      return;
    }

    emptyEl.hidden = true;
    bodyEl.hidden = false;
    bodyEl.textContent = "";
    syncReaderActionBars(art);

    const articleEl = el("article", "reader-article");

    if (art.status && art.status !== "pending") {
      const kicker = el("div", "reader-article-kicker");
      kicker.appendChild(el("span", `badge ${art.status === "ignored" ? "badge-warning" : "badge-idle"}`, art.status));
      articleEl.appendChild(kicker);
    }

    articleEl.appendChild(el("h2", "reader-article-title", art.title));

    const tabs = el("div", "reader-tabs");
    tabs.setAttribute("role", "tablist");
    [
      { id: "tldr", label: "TL;DR" },
      { id: "full", label: "Full Article" },
      { id: "rss", label: "RSS" },
      { id: "details", label: "Details" },
    ].forEach((tabDef) => {
      const btn = el("button", `reader-tab-btn${state.activeTab === tabDef.id ? " is-active" : ""}`, tabDef.label);
      btn.type = "button";
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", state.activeTab === tabDef.id ? "true" : "false");
      btn.addEventListener("click", () => {
        state.activeTab = tabDef.id;
        renderReaderView(articleCache.get(Number(art.id)) || art, false);
        if (tabDef.id === "full" && !art.extracted_text && !isInitialLoad) {
          triggerAutoExtract(art.id);
        }
      });
      tabs.appendChild(btn);
    });
    articleEl.appendChild(tabs);

    const contentArea = el("div", "reader-tab-content");
    if (isInitialLoad) {
      contentArea.appendChild(buildSkeletonBlock("Loading article & generating TL;DR…"));
    } else {
      renderReaderTabContent(contentArea, art);
    }
    articleEl.appendChild(contentArea);

    bodyEl.appendChild(articleEl);
  }

  async function triggerAutoCompress(articleId) {
    const id = Number(articleId);
    const cached = articleCache.get(id);
    if (cached && cached.compressed_text) return;
    compressErrors.delete(id);
    if (Number(state.activeArticleId) === id && cached) {
      renderReaderView(cached, false);
    }
    try {
      const updated = await runArticleAction(id, "compress");
      if (Number(state.activeArticleId) === id) {
        renderReaderView(updated, false);
        evaluateAutoMarkRead(updated);
      }
    } catch (err) {
      if (err && err.isExternalAbort) return;
      const fallbackArt = articleCache.get(id) || cached;
      if (Number(state.activeArticleId) === id) {
        renderReaderView(fallbackArt, false);
        evaluateAutoMarkRead(fallbackArt, { compressFailed: true });
      }
    }
  }

  async function triggerForceCompress(articleId) {
    const id = Number(articleId);
    const cached = articleCache.get(id);
    compressErrors.delete(id);
    const actionPromise = runArticleAction(id, "compress", { force: true });
    if (Number(state.activeArticleId) === id && cached) {
      renderReaderView(cached, false);
    }
    try {
      const updated = await actionPromise;
      if (Number(state.activeArticleId) === id) {
        renderReaderView(updated, false);
      }
    } catch (err) {
      if (err && err.isExternalAbort) return;
      const fallbackArt = articleCache.get(id) || cached;
      if (Number(state.activeArticleId) === id && fallbackArt) {
        renderReaderView(fallbackArt, false);
      }
    }
  }

  async function triggerAutoExtract(articleId) {
    const id = Number(articleId);
    const cached = articleCache.get(id);
    if (cached && cached.extracted_text) return;
    extractErrors.delete(id);
    if (Number(state.activeArticleId) === id && cached) {
      renderReaderView(cached, false);
    }
    try {
      const updated = await runArticleAction(id, "extract");
      if (Number(state.activeArticleId) === id) {
        renderReaderView(updated, false);
      }
    } catch (err) {
      if (err && err.isExternalAbort) return;
      if (Number(state.activeArticleId) === id) {
        renderReaderView(articleCache.get(id) || cached, false);
      }
    }
  }

  function highlightActiveRow() {
    document.querySelectorAll("#articles-list .article-row").forEach((row) => {
      row.classList.toggle("is-selected", Number(row.dataset.articleId) === Number(state.activeArticleId));
    });
  }

  function closeReader(fromPopstate) {
    clearAutoMarkReadTimer();
    manualUnreadForOpenId = null;
    state.activeArticleId = null;
    const readerEl = document.getElementById("article-reader");
    if (readerEl) readerEl.classList.remove("is-open");
    document.body.classList.remove("reader-open");
    highlightActiveRow();
    renderReaderView(null, false);
    if (!fromPopstate && window.history.state && window.history.state.openArticleId) {
      window.history.back();
    }
  }

  async function openArticle(articleId, options = {}) {
    const id = Number(articleId);
    const seq = ++readerSeq;
    clearAutoMarkReadTimer();
    manualUnreadForOpenId = null;
    state.activeArticleId = id;
    state.activeTab = "tldr";

    const readerEl = document.getElementById("article-reader");
    if (readerEl) readerEl.classList.add("is-open");
    if (isMobileReaderLayout()) {
      document.body.classList.add("reader-open");
      if (!options.skipPushState) {
        const curState = window.history.state || { view: state.view, category: state.category, feedId: state.feedId };
        if (!curState.openArticleId) {
          window.history.pushState({ ...curState, openArticleId: id }, "", `${buildPageUrl()}#article-${id}`);
        } else {
          window.history.replaceState({ ...curState, openArticleId: id }, "", `${buildPageUrl()}#article-${id}`);
        }
      }
    }
    highlightActiveRow();

    const scrollBody = document.getElementById("reader-scroll-body");
    if (scrollBody) scrollBody.scrollTop = 0;

    const previewItem = loadedArticles.find((a) => Number(a.id) === id);
    const cached = articleCache.get(id);
    if (cached) {
      renderReaderView(cached, false);
      evaluateAutoMarkRead(cached);
      if (!cached.compressed_text) {
        triggerAutoCompress(id);
      }
      return;
    }

    if (previewItem) {
      renderReaderView(previewItem, true);
      if (state.autoMarkReadMode === "timer") {
        evaluateAutoMarkRead(previewItem);
      }
    }

    try {
      const resp = await apiFetch(`/api/articles/${encodeURIComponent(id)}`);
      if (!resp.ok) throw new Error(await extractErrorDetail(resp));
      const fullArt = await resp.json();
      if (previewItem && previewItem.feed_name && !fullArt.feed_name) {
        fullArt.feed_name = previewItem.feed_name;
      }
      articleCache.set(id, fullArt);
      if (seq !== readerSeq || Number(state.activeArticleId) !== id) return;
      renderReaderView(fullArt, false);
      evaluateAutoMarkRead(fullArt);
      if (!fullArt.compressed_text) {
        triggerAutoCompress(id);
      }
    } catch (err) {
      if (seq !== readerSeq) return;
      const bodyEl = document.getElementById("reader-article-wrap");
      if (bodyEl) {
        bodyEl.hidden = false;
        bodyEl.textContent = "";
        bodyEl.appendChild(el("p", "meta", `Failed to load article: ${err.message}`));
      }
    }
  }

  function ensureEmptyListCard() {
    const list = document.getElementById("articles-list");
    if (!list) return;
    if (list.querySelectorAll(".article-row").length === 0) {
      disconnectLoadMoreObserver();
      listLoadingMore = false;
      listLoadMoreError = null;
      const existingEnd = list.querySelector("#list-end-actions, .load-more-wrap");
      if (existingEnd) existingEnd.remove();
    }
    if (list.querySelectorAll(".article-row").length === 0 && !list.querySelector(".empty-articles-card")) {
      const card = el("div", "card empty-articles-card");
      const msgText = state.view === "saved"
        ? "No saved articles yet."
        : state.showRead
          ? "No articles found for the selected time range."
          : "No unread articles found for the selected time range.";
      const msg = el("p", "meta", msgText);
      msg.style.margin = "0";
      card.appendChild(msg);
      list.appendChild(card);
    }
  }

  async function toggleArticleRead(articleId, explicitRead, options = {}) {
    const id = Number(articleId);
    const source = options.source || "manual";
    const isAuto = source === "auto";
    const origin = options.origin || "row";
    const row = document.querySelector(`.article-row[data-article-id="${id}"]`);
    const cached = articleCache.get(id);
    const currentlyRead = cached ? Boolean(cached.read_at) : (row ? row.dataset.isRead === "1" : false);
    const nextRead = explicitRead !== undefined ? Boolean(explicitRead) : !currentlyRead;

    if (!isAuto) {
      clearAutoMarkReadTimer();
      if (nextRead === false && Number(state.activeArticleId) === id) {
        manualUnreadForOpenId = id;
      } else if (nextRead === true && manualUnreadForOpenId === id) {
        manualUnreadForOpenId = null;
      }
    }

    try {
      const resp = await apiFetch(`/api/articles/${encodeURIComponent(id)}/read`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          read: nextRead,
          from_ts: state.fromTs || null,
          to_ts: state.toTs || null,
          include_ignored: state.includeIgnored,
        }),
      });
      if (!resp.ok) throw new Error(await extractErrorDetail(resp));
      const data = await resp.json();
      const updated = data.article;
      articleCache.set(id, updated);

      const loadedIdx = loadedArticles.findIndex((a) => Number(a.id) === id);
      if (loadedIdx >= 0) {
        loadedArticles[loadedIdx] = {
          ...loadedArticles[loadedIdx],
          read_at: updated.read_at,
          is_read: Boolean(updated.read_at),
        };
      }

      const fid = String(updated.feed_id);
      if (feedsMeta[fid]) {
        feedsMeta[fid].unread_count = Number(data.feed_unread_count ?? 0);
      }
      updateGlobalUnreadBadges(data.filtered_unread_count, data.total_unread_count);

      if (state.view !== "saved" && state.onlyUnread && nextRead && !isAuto) {
        const idx = loadedArticles.findIndex((a) => Number(a.id) === id);
        loadedArticles = loadedArticles.filter((a) => Number(a.id) !== id);
        if (state.listNextOffset > 0) state.listNextOffset -= 1;
        if (row) row.remove();
        if (loadedArticles.length === 0 && state.listHasMore) {
          loadCurrentArticles(0);
        } else {
          ensureEmptyListCard();
        }

        showToast("Marked as read", "Undo", () => {
          toggleArticleRead(id, false).then(() => loadCurrentArticles(0));
        });

        if (Number(state.activeArticleId) === id) {
          if (isMobileReaderLayout() && state.mobileAfterMarkRead === "back_to_list") {
            closeReader(false);
          } else {
            const nextArt = loadedArticles[idx] || loadedArticles[idx - 1];
            if (nextArt) {
              openArticle(nextArt.id, { skipPushState: true });
            } else {
              closeReader(false);
            }
          }
        }
      } else {
        syncListRowFromArticle(updated);
        if (Number(state.activeArticleId) === id) {
          if (
            !isAuto &&
            nextRead &&
            origin === "reader" &&
            isMobileReaderLayout() &&
            state.mobileAfterMarkRead === "back_to_list"
          ) {
            closeReader(false);
          } else {
            syncReaderActionBars(updated);
          }
        }
      }
    } catch (err) {
      if (!isAuto && !redirectingToLogin) {
        showToast(`Failed to update read status (${err.message || "network error"})`);
      }
    }
  }

  async function toggleArticleSave(articleId) {
    const id = Number(articleId);
    const row = document.querySelector(`.article-row[data-article-id="${id}"]`);
    const cached = articleCache.get(id);
    const currentlySaved = cached ? Boolean(cached.saved_at) : (row ? row.dataset.isSaved === "1" : false);
    const nextSaved = !currentlySaved;

    const saveActionBtn = document.getElementById("reader-save-btn");
    if (saveActionBtn && Number(state.activeArticleId) === id) saveActionBtn.disabled = true;

    try {
      const resp = await apiFetch(`/api/articles/${encodeURIComponent(id)}/save`, {
        method: "POST",
        timeoutMs: LONG_FETCH_TIMEOUT_MS,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ saved: nextSaved }),
      });
      if (!resp.ok) throw new Error(await extractErrorDetail(resp));
      const data = await resp.json();
      const art = data.article;
      articleCache.set(id, art);
      state.savedCount = Number(data.saved_count ?? 0);
      rebuildSavedFeedsSidebar(data.saved_counts_by_feed);
      syncSidebarCounts();
      syncTopPrimaryNav(null);
      renderViewHeader();

      if (state.view === "saved" && !nextSaved) {
        const idx = loadedArticles.findIndex((a) => Number(a.id) === id);
        loadedArticles = loadedArticles.filter((a) => Number(a.id) !== id);
        if (state.listNextOffset > 0) state.listNextOffset -= 1;
        if (row) row.remove();
        if (loadedArticles.length === 0 && state.listHasMore) {
          loadCurrentArticles(0);
        } else {
          ensureEmptyListCard();
        }
        if (Number(state.activeArticleId) === id) {
          const nextArt = loadedArticles[idx] || loadedArticles[idx - 1];
          if (nextArt) openArticle(nextArt.id, { skipPushState: true });
          else closeReader(false);
        }
      } else {
        syncListRowFromArticle(art);
        if (Number(state.activeArticleId) === id) {
          renderReaderView(art, false);
        }
      }
      showToast(data.warning ? data.warning : (nextSaved ? "Saved for later" : "Removed from Saved"));
    } catch (err) {
      if (Number(state.activeArticleId) === id) {
        syncReaderActionBars(articleCache.get(id) || cached);
      }
      if (!redirectingToLogin) {
        showToast(`Failed to update saved state (${err.message || "network error"})`);
      }
    } finally {
      if (saveActionBtn) saveActionBtn.disabled = false;
    }
  }

  function shouldShowSourcePill() {
    return state.view === "all" || state.view === "group" || (state.view === "saved" && !state.feedId);
  }

  function appendSourcePill(meta, item, beforeEl = null) {
    const feedInfo = feedsMeta[String(item.feed_id)];
    const iconMeta = item.feed_icon || (feedInfo ? feedInfo.icon : null);
    const sourceLabel = el("span", "article-source-label");
    sourceLabel.appendChild(createEntityIconEl(iconMeta, "feed", "entity-icon-sm"));
    sourceLabel.appendChild(document.createTextNode(item.feed_name));
    const sep = el("span", "article-source-sep", "·");
    if (beforeEl) {
      meta.insertBefore(sourceLabel, beforeEl);
      meta.insertBefore(sep, beforeEl);
    } else {
      meta.appendChild(sourceLabel);
      meta.appendChild(sep);
    }
  }

  function buildListThumb(articleId, imageCount) {
    const wrap = el("div", "article-thumb-wrap");
    const thumb = el("img", "article-thumb");
    thumb.src = `/api/articles/${encodeURIComponent(articleId)}/image`;
    thumb.alt = "";
    thumb.loading = "lazy";
    thumb.addEventListener("error", () => wrap.remove());
    wrap.appendChild(thumb);
    if (Number(imageCount || 0) > 1) {
      wrap.appendChild(el("span", "article-thumb-count", `+${Number(imageCount) - 1}`));
    }
    return wrap;
  }

  function buildArticleRow(item, showSourcePill) {
    const isRead = Boolean(item.is_read || item.read_at);
    const isSaved = Boolean(item.is_saved || item.saved_at);
    const isIgnored = item.status === "ignored";
    const row = el(
      "div",
      `article-row${isRead ? " article-read" : ""}${isSaved ? " article-saved" : ""}${isIgnored ? " article-ignored" : ""}${Number(state.activeArticleId) === Number(item.id) ? " is-selected" : ""}`,
    );
    row.setAttribute("role", "button");
    row.setAttribute("tabindex", "0");
    row.dataset.articleId = item.id;
    row.dataset.feedId = item.feed_id;
    row.dataset.isRead = isRead ? "1" : "0";
    row.dataset.isSaved = isSaved ? "1" : "0";

    const main = el("div", "article-row-main");

    const meta = el("div", "article-row-meta");
    meta.appendChild(el("span", "article-unread-dot"));
    if (showSourcePill && item.feed_name) {
      appendSourcePill(meta, item);
    }
    const tsIso = item.published_at || item.discovered_at;
    const tsEl = el("span", "tabular", formatTimeAgo(tsIso));
    tsEl.title = formatLocalTs(tsIso);
    meta.appendChild(tsEl);
    main.appendChild(meta);

    main.appendChild(el("h3", "article-row-title", item.title));

    if (state.showArticlePreview && item.excerpt) {
      main.appendChild(el("p", "article-row-excerpt", item.excerpt));
    }

    const foot = el("div", "article-row-foot");
    const badges = el("div", "article-badges");
    if (item.status && item.status !== "pending") {
      badges.appendChild(el("span", `badge ${isIgnored ? "badge-warning badge-ignored" : "badge-idle"}`, item.status));
    }
    if (item.has_extracted) badges.appendChild(createExtractedIconBadge());
    if (item.has_compressed) badges.appendChild(createCompressedIconBadge());
    foot.appendChild(badges);

    const actions = el("div", "article-row-actions");
    const origBtn = el("a", "row-action-btn");
    origBtn.href = safeExternalUrl(item.canonical_url);
    origBtn.target = "_blank";
    origBtn.rel = "noopener noreferrer";
    origBtn.title = "Open original";
    origBtn.setAttribute("aria-label", "Open original");
    origBtn.appendChild(
      createSvgIcon([
        "M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6",
        "M15 3h6v6",
        "M10 14L21 3",
      ]),
    );
    origBtn.addEventListener("click", (e) => e.stopPropagation());
    actions.appendChild(origBtn);

    const rowShareBtn = el("button", "row-action-btn row-share-btn");
    rowShareBtn.type = "button";
    applyShareButtonAppearance(rowShareBtn, getEffectiveShareMode());
    rowShareBtn.disabled = safeExternalUrl(item.canonical_url) === "#";
    rowShareBtn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      shareArticle(item, rowShareBtn);
    });
    actions.appendChild(rowShareBtn);

    const saveBtn = el("button", "row-action-btn row-save-btn");
    saveBtn.type = "button";
    saveBtn.title = isSaved ? "Remove from Saved" : "Save for later";
    saveBtn.setAttribute("aria-label", saveBtn.title);
    saveBtn.appendChild(createSvgIcon(["M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"], isSaved));
    saveBtn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      toggleArticleSave(item.id);
    });
    actions.appendChild(saveBtn);

    const readBtn = el("button", "row-action-btn row-read-btn");
    readBtn.type = "button";
    readBtn.title = isRead ? "Mark unread" : "Mark as read";
    readBtn.setAttribute("aria-label", readBtn.title);
    readBtn.appendChild(
      createSvgIcon(
        isRead
          ? ["M3 7v6h6", "M21 17a9 9 0 0 0-9-9 9 9 0 0 0-6 2.3L3 13"]
          : ["M20 6L9 17l-5-5"],
      ),
    );
    readBtn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      toggleArticleRead(item.id);
    });
    actions.appendChild(readBtn);

    foot.appendChild(actions);
    main.appendChild(foot);
    row.appendChild(main);

    if (item.has_image) {
      row.appendChild(buildListThumb(item.id, item.image_count));
    }

    row.addEventListener("click", () => openArticle(item.id));
    row.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        openArticle(item.id);
      }
    });
    return row;
  }

  async function loadCurrentArticles(offset, options = {}) {
    const list = document.getElementById("articles-list");
    if (!list) return;
    if (offset > 0) {
      if (listLoadingMore || !state.listHasMore) return;
      listLoadingMore = true;
      listLoadMoreError = null;
      disconnectLoadMoreObserver();
      renderListEndActions();
    } else {
      listLoadingMore = false;
      listLoadMoreError = null;
      disconnectLoadMoreObserver();
    }
    const silent = Boolean(options.silent);
    const seq = ++loadSeq;
    if (offset === 0 && !silent) {
      loadedArticles = [];
      state.listHasMore = false;
      state.listNextOffset = 0;
      list.textContent = "";
      const p = el("p", "meta", state.view === "saved" ? "Loading saved articles…" : "Loading articles…");
      p.style.padding = "1.25rem 1rem";
      list.appendChild(p);
    }
    const params = new URLSearchParams({
      sort: state.sortOrder || "oldest",
      offset: String(offset),
      limit: String(PAGE_SIZE),
    });
    if (state.view === "saved") {
      params.set("only_saved", "true");
      if (state.feedId) params.set("feed_id", String(state.feedId));
    } else {
      if (state.view === "feed" && state.feedId) params.set("feed_id", String(state.feedId));
      else if (state.view === "group" && state.category) params.set("category", state.category);
      if (state.fromTs) params.set("from_ts", state.fromTs);
      if (state.toTs) params.set("to_ts", state.toTs);
      if (state.onlyUnread) params.set("only_unread", "true");
      else if (state.readSince) params.set("read_since", state.readSince);
      if (state.includeIgnored) params.set("include_ignored", "true");
    }
    const showSourcePill = shouldShowSourcePill();
    try {
      const resp = await apiFetch(`/api/articles?${params.toString()}`);
      if (!resp.ok) throw new Error(await extractErrorDetail(resp));
      const data = await resp.json();
      if (seq !== loadSeq) return;
      if (offset === 0) {
        loadedArticles = [];
        list.textContent = "";
      }
      const existingWrap = list.querySelector("#list-end-actions, .load-more-wrap");
      if (existingWrap) existingWrap.remove();

      const items = data.articles || [];
      if (offset === 0 && items.length === 0) {
        state.listHasMore = false;
        state.listNextOffset = 0;
        listLoadingMore = false;
        listLoadMoreError = null;
        ensureEmptyListCard();
        return;
      }
      const existingIds = new Set(loadedArticles.map((a) => Number(a.id)));
      for (const item of items) {
        const itemId = Number(item.id);
        if (offset > 0 && existingIds.has(itemId)) continue;
        existingIds.add(itemId);
        loadedArticles.push(item);
        list.appendChild(buildArticleRow(item, showSourcePill));
      }
      state.listHasMore = Boolean(data.has_more);
      state.listNextOffset = offset + items.length;
      listLoadingMore = false;
      listLoadMoreError = null;
      renderListEndActions();
      if (state.activeArticleId) syncReaderActionBars(articleCache.get(Number(state.activeArticleId)));
    } catch (err) {
      if (seq !== loadSeq) return;
      if (offset > 0) {
        listLoadingMore = false;
        listLoadMoreError = err.message || "network error";
        renderListEndActions();
        if (!silent && !redirectingToLogin) {
          showToast(`Could not load more articles (${listLoadMoreError})`);
        }
      } else if (!silent) {
        list.textContent = "";
        const p = el("p", "meta", `Failed to load articles: ${err.message}`);
        p.style.padding = "1.25rem 1rem";
        list.appendChild(p);
      } else if (!redirectingToLogin) {
        showToast(`Could not refresh articles (${err.message || "network error"})`);
      }
    } finally {
      if (seq === loadSeq) {
        listLoadingMore = false;
      }
    }
  }

  function selectView(nextView, nextCategory, nextFeedId, pushHistory) {
    state.view = nextView || "all";
    state.category = nextView === "group" ? (nextCategory || "") : "";
    state.feedId = (nextView === "feed" || nextView === "saved") && nextFeedId ? Number(nextFeedId) : null;
    if (pushHistory) {
      window.history.pushState(
        { view: state.view, category: state.category, feedId: state.feedId },
        "",
        buildPageUrl(),
      );
    }
    if (state.activeArticleId !== null) {
      clearAutoMarkReadTimer();
      manualUnreadForOpenId = null;
      state.activeArticleId = null;
      const readerEl = document.getElementById("article-reader");
      if (readerEl) readerEl.classList.remove("is-open");
      document.body.classList.remove("reader-open");
      renderReaderView(null, false);
    }
    syncSidebarActiveClass();
    syncTopPrimaryNav(null);
    renderViewHeader();
    closeMobileDrawer();
    loadCurrentArticles(0);
  }

  // Reader navigation & action button wiring
  const backBtn = document.getElementById("reader-back-btn");
  if (backBtn) backBtn.addEventListener("click", () => closeReader(false));

  const readerSaveBtn = document.getElementById("reader-save-btn");
  if (readerSaveBtn) {
    readerSaveBtn.addEventListener("click", () => {
      if (state.activeArticleId !== null) toggleArticleSave(state.activeArticleId);
    });
  }
  const readerShareBtn = document.getElementById("reader-share-btn");
  if (readerShareBtn) {
    applyShareButtonAppearance(readerShareBtn, getEffectiveShareMode());
    readerShareBtn.addEventListener("click", () => {
      if (state.activeArticleId === null) return;
      const id = Number(state.activeArticleId);
      const art =
        articleCache.get(id) || loadedArticles.find((a) => Number(a.id) === id);
      if (art) shareArticle(art, readerShareBtn);
    });
  }
  const readerReadBtn = document.getElementById("reader-read-btn");
  if (readerReadBtn) {
    readerReadBtn.addEventListener("click", () => {
      if (state.activeArticleId !== null) {
        toggleArticleRead(state.activeArticleId, undefined, { origin: "reader" });
      }
    });
  }

  // Desktop keyboard shortcuts
  document.addEventListener("keydown", (e) => {
    if (e.target && ["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName)) return;
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === "Escape" && state.activeArticleId !== null) {
      closeReader(false);
    } else if (e.key === "j" && loadedArticles.length > 0) {
      const idx = loadedArticles.findIndex((a) => Number(a.id) === Number(state.activeArticleId));
      const nextIdx = idx < 0 ? 0 : Math.min(loadedArticles.length - 1, idx + 1);
      openArticle(loadedArticles[nextIdx].id, { skipPushState: true });
      if (state.listHasMore && nextIdx >= loadedArticles.length - 3) {
        loadMoreArticles();
      }
    } else if (e.key === "k" && loadedArticles.length > 0) {
      const idx = loadedArticles.findIndex((a) => Number(a.id) === Number(state.activeArticleId));
      const prevIdx = idx <= 0 ? 0 : idx - 1;
      openArticle(loadedArticles[prevIdx].id, { skipPushState: true });
    } else if (e.key === "m" && state.activeArticleId !== null) {
      toggleArticleRead(state.activeArticleId, undefined, { origin: "reader" });
    } else if (e.key === "s" && state.activeArticleId !== null) {
      toggleArticleSave(state.activeArticleId);
    }
  });

  // Sidebar click delegation & group collapse toggles
  const sidebarNav = document.getElementById("articles-sidebar-nav");
  if (sidebarNav) {
    sidebarNav.addEventListener("click", (e) => {
      const toggleBtn = e.target.closest(".sidebar-group-toggle");
      if (toggleBtn) {
        const grp = toggleBtn.closest(".sidebar-group");
        if (grp) {
          const collapsed = grp.classList.toggle("is-collapsed");
          toggleBtn.setAttribute("aria-expanded", collapsed ? "false" : "true");
        }
        return;
      }
      const link = e.target.closest("a.sidebar-nav-item");
      if (!link || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
      e.preventDefault();
      selectView(
        link.dataset.navView || "all",
        link.dataset.category || "",
        link.dataset.feedId ? Number(link.dataset.feedId) : null,
        true,
      );
    });
  }

  // Top-right navigation seamless view switching when already on /articles
  const topNavWrap = document.getElementById("top-nav-wrap");
  if (topNavWrap) {
    topNavWrap.addEventListener("click", (e) => {
      const link = e.target.closest("a[data-top-nav]");
      if (!link || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
      const target = link.dataset.topNav;
      if (target === "all") {
        e.preventDefault();
        if (typeof window.__rssDistillCloseMoreMenu === "function") {
          window.__rssDistillCloseMoreMenu();
        }
        selectView("all", "", null, true);
      }
    });
  }

  window.addEventListener("popstate", (e) => {
    if (state.activeArticleId !== null && (!e.state || !e.state.openArticleId)) {
      closeReader(true);
      return;
    }
    const params = new URLSearchParams(window.location.search);
    const v = params.get("view") || "all";
    const cat = params.get("category") || "";
    const fid = params.get("feed_id") ? Number(params.get("feed_id")) : null;
    selectView(v, cat, fid, false);
  });

  // Mark all read buttons (header toolbar + end of article list)
  async function markAllVisibleAsRead() {
    if (markAllInFlight) return;
    markAllInFlight = true;
    const headerMarkBtn = document.getElementById("mark-all-read-btn");
    const footerMarkBtn = document.getElementById("list-end-mark-all-read-btn");
    if (headerMarkBtn) headerMarkBtn.disabled = true;
    if (footerMarkBtn) footerMarkBtn.disabled = true;
    const payload = {
      from_ts: state.fromTs || null,
      to_ts: state.toTs || null,
      include_ignored: state.includeIgnored,
    };
    if (state.view === "feed" && state.feedId) payload.feed_id = state.feedId;
    else if (state.view === "group" && state.category) payload.category = state.category;
    try {
      const resp = await apiFetch("/api/articles/mark-read", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) throw new Error(await extractErrorDetail(resp));
      const data = await resp.json();
      if (data.feed_unread_counts) {
        for (const [fid, meta] of Object.entries(feedsMeta)) {
          meta.unread_count = Number(data.feed_unread_counts[fid] || 0);
        }
      }
      if (state.onlyUnread) {
        loadedArticles = [];
        state.listHasMore = false;
        state.listNextOffset = 0;
        listLoadingMore = false;
        listLoadMoreError = null;
        disconnectLoadMoreObserver();
        document.querySelectorAll("#articles-list .article-row").forEach((c) => c.remove());
        ensureEmptyListCard();
        if (state.activeArticleId !== null) closeReader(false);
      } else {
        document.querySelectorAll("#articles-list .article-row").forEach((c) => {
          c.dataset.isRead = "1";
          c.classList.add("article-read");
        });
      }
      updateGlobalUnreadBadges(data.filtered_unread_count, data.total_unread_count);
      showToast("All visible articles marked as read");
    } catch (_err) {
      showToast("Failed to mark articles as read");
    } finally {
      markAllInFlight = false;
      renderViewHeader();
    }
  }

  const markAllBtn = document.getElementById("mark-all-read-btn");
  if (markAllBtn) {
    markAllBtn.addEventListener("click", markAllVisibleAsRead);
  }

  // Refresh button + background polling
  let _pollTimer = null;

  function scheduleFeedStatusPoll() {
    if (_pollTimer !== null) return;
    _pollTimer = window.setTimeout(async () => {
      _pollTimer = null;
      await pollFeedStatuses();
    }, 1200);
  }

  async function pollFeedStatuses(options = {}) {
    const skipAutoListReload = Boolean(options.skipAutoListReload);
    const params = new URLSearchParams();
    if (state.fromTs) params.set("from_ts", state.fromTs);
    if (state.toTs) params.set("to_ts", state.toTs);
    if (!state.onlyUnread) params.set("show_read", "true");
    if (state.includeIgnored) params.set("show_ignored", "true");
    if (state.readSince) params.set("read_since", state.readSince);
    try {
      const resp = await apiFetch(`/api/feeds/status?${params.toString()}`);
      if (!resp.ok) return;
      const data = await resp.json();
      const prevActiveCount = computeActiveViewCount();
      for (const item of data.feeds || []) {
        const key = String(item.id);
        const prevSaved = feedsMeta[key] ? feedsMeta[key].saved_count || 0 : 0;
        feedsMeta[key] = { ...item, saved_count: prevSaved };
      }
      if (data.saved_count !== undefined) state.savedCount = Number(data.saved_count);
      if (data.saved_counts_by_feed) rebuildSavedFeedsSidebar(data.saved_counts_by_feed);
      updateGlobalUnreadBadges(data.filtered_unread_count, data.total_unread_count);
      if (
        !skipAutoListReload &&
        state.view !== "saved" &&
        computeActiveViewCount() !== prevActiveCount
      ) {
        loadCurrentArticles(0, { silent: true });
      }
      if (data.any_refreshing) scheduleFeedStatusPoll();
    } catch (_err) {
      // Ignore transient polling errors
    }
  }

  async function triggerRefreshAllFeeds(options = {}) {
    const silentError = Boolean(options.silentError);
    try {
      const resp = await apiFetch("/api/feeds/refresh", { method: "POST" });
      if (!resp.ok) {
        if (!silentError) showToast(`Refresh failed (${await extractErrorDetail(resp)})`);
        return;
      }
      const data = await resp.json();
      for (const item of data.feeds || []) {
        const key = String(item.id);
        if (feedsMeta[key]) feedsMeta[key].refreshing = Boolean(item.refreshing);
      }
      syncSidebarCounts();
      renderViewHeader();
      if (data.any_refreshing) scheduleFeedStatusPoll();
      else await pollFeedStatuses();
    } catch (err) {
      if (!silentError && !redirectingToLogin) {
        showToast(`Refresh failed (${err.message || "network error"})`);
      }
    } finally {
      renderViewHeader();
    }
  }

  const viewRefreshBtn = document.getElementById("view-refresh-btn");
  if (viewRefreshBtn) {
    viewRefreshBtn.addEventListener("click", async () => {
      viewRefreshBtn.disabled = true;
      viewRefreshBtn.classList.add("is-refreshing");
      try {
        if (state.view === "feed" && state.feedId) {
          const resp = await apiFetch(`/api/feeds/${encodeURIComponent(state.feedId)}/refresh`, {
            method: "POST",
          });
          if (!resp.ok) {
            showToast(`Refresh failed (${await extractErrorDetail(resp)})`);
          } else {
            scheduleFeedStatusPoll();
          }
        } else if (state.view === "group" && state.category) {
          const targets = Object.values(feedsMeta).filter((f) => f.category === state.category);
          const results = await Promise.all(
            targets.map((f) =>
              apiFetch(`/api/feeds/${encodeURIComponent(f.id)}/refresh`, {
                method: "POST",
              }),
            ),
          );
          if (results.some((r) => !r.ok)) {
            showToast("Some feeds failed to start refreshing");
          }
          scheduleFeedStatusPoll();
        } else {
          await triggerRefreshAllFeeds();
        }
      } catch (err) {
        if (!redirectingToLogin) {
          showToast(`Refresh failed (${err.message || "network error"})`);
        }
      } finally {
        renderViewHeader();
      }
    });
  }

  // Desktop real-time split-pane resizers (sidebar & articles list)
  const SIDEBAR_WIDTH_STORAGE_KEY = "rss-distill-sidebar-width";
  const DEFAULT_SIDEBAR_WIDTH_PX = 264;
  const MIN_SIDEBAR_WIDTH_PX = 180;
  const LIST_WIDTH_STORAGE_KEY = "rss-distill-list-pane-width";
  const DEFAULT_LIST_WIDTH_PX = 410;
  const MIN_LIST_WIDTH_PX = 260;
  const MIN_READER_WIDTH_PX = 340;
  const RESIZER_WIDTH_PX = 8;

  const appShellEl = document.querySelector(".app-shell");
  const sidebarEl = appShellEl ? appShellEl.querySelector(".sidebar") : null;
  const sidebarResizerEl = document.getElementById("sidebar-pane-resizer");
  const listPaneEl = appEl ? appEl.querySelector(".articles-list-pane") : null;
  const listResizerEl = document.getElementById("articles-pane-resizer");

  function clampSidebarWidth(px) {
    const shellWidth = (appShellEl && appShellEl.clientWidth) || window.innerWidth;
    const maxAllowed = Math.max(
      MIN_SIDEBAR_WIDTH_PX,
      shellWidth - MIN_LIST_WIDTH_PX - MIN_READER_WIDTH_PX - RESIZER_WIDTH_PX * 2,
    );
    return Math.min(maxAllowed, Math.max(MIN_SIDEBAR_WIDTH_PX, Math.round(px)));
  }

  function clampListPaneWidth(px) {
    if (!appEl) return DEFAULT_LIST_WIDTH_PX;
    const workspaceWidth = appEl.clientWidth || window.innerWidth;
    const maxAllowed = Math.max(
      MIN_LIST_WIDTH_PX,
      workspaceWidth - MIN_READER_WIDTH_PX - RESIZER_WIDTH_PX,
    );
    return Math.min(maxAllowed, Math.max(MIN_LIST_WIDTH_PX, Math.round(px)));
  }

  function reclampCssVarWidth(targetEl, cssVar, clampFn) {
    if (!targetEl || isMobileReaderLayout()) return;
    const curVar = targetEl.style.getPropertyValue(cssVar);
    if (curVar) {
      const parsed = Number.parseFloat(curVar);
      if (Number.isFinite(parsed)) {
        targetEl.style.setProperty(cssVar, `${clampFn(parsed)}px`);
      }
    }
  }

  function initColumnResizer({
    resizerEl,
    paneEl,
    targetEl,
    cssVar,
    storageKey,
    defaultWidth,
    clampFn,
    onAfterApply,
  }) {
    if (!resizerEl || !paneEl || !targetEl) return;

    function applyWidth(px, persist) {
      const clamped = clampFn(px);
      targetEl.style.setProperty(cssVar, `${clamped}px`);
      if (onAfterApply) onAfterApply();
      if (persist) {
        try {
          localStorage.setItem(storageKey, String(clamped));
        } catch (_e) {}
      }
    }

    function resetWidth() {
      targetEl.style.removeProperty(cssVar);
      if (onAfterApply) onAfterApply();
      try {
        localStorage.removeItem(storageKey);
      } catch (_e) {}
    }

    if (!isMobileReaderLayout()) {
      try {
        const saved = localStorage.getItem(storageKey);
        if (saved !== null) {
          const parsed = Number(saved);
          if (Number.isFinite(parsed) && parsed > 0) {
            applyWidth(parsed, false);
          }
        }
      } catch (_e) {}
    }

    let dragging = false;
    let dragStartX = 0;
    let dragStartWidth = defaultWidth;

    resizerEl.addEventListener("pointerdown", (e) => {
      if (isMobileReaderLayout() || e.button !== 0) return;
      e.preventDefault();
      dragStartWidth = paneEl.getBoundingClientRect().width || defaultWidth;
      dragStartX = e.clientX;
      dragging = true;
      document.body.classList.add("is-resizing-panes");
      resizerEl.classList.add("is-resizing");
      if (resizerEl.setPointerCapture) {
        resizerEl.setPointerCapture(e.pointerId);
      }
    });

    resizerEl.addEventListener("pointermove", (e) => {
      if (!dragging) return;
      applyWidth(dragStartWidth + (e.clientX - dragStartX), false);
    });

    function stopResizeDrag(e) {
      if (!dragging) return;
      dragging = false;
      document.body.classList.remove("is-resizing-panes");
      resizerEl.classList.remove("is-resizing");
      if (
        e &&
        resizerEl.releasePointerCapture &&
        resizerEl.hasPointerCapture &&
        resizerEl.hasPointerCapture(e.pointerId)
      ) {
        resizerEl.releasePointerCapture(e.pointerId);
      }
      applyWidth(paneEl.getBoundingClientRect().width, true);
    }

    resizerEl.addEventListener("pointerup", stopResizeDrag);
    resizerEl.addEventListener("pointercancel", stopResizeDrag);
    resizerEl.addEventListener("dblclick", resetWidth);
    resizerEl.addEventListener("keydown", (e) => {
      if (isMobileReaderLayout()) return;
      const step = e.shiftKey ? 64 : 24;
      const curWidth = paneEl.getBoundingClientRect().width || defaultWidth;
      if (e.key === "ArrowLeft") {
        e.preventDefault();
        applyWidth(curWidth - step, true);
      } else if (e.key === "ArrowRight") {
        e.preventDefault();
        applyWidth(curWidth + step, true);
      } else if (e.key === "Enter") {
        e.preventDefault();
        resetWidth();
      }
    });
  }

  function reclampAllColumns() {
    reclampCssVarWidth(appShellEl, "--sidebar-w", clampSidebarWidth);
    reclampCssVarWidth(appEl, "--articles-list-w", clampListPaneWidth);
  }

  initColumnResizer({
    resizerEl: sidebarResizerEl,
    paneEl: sidebarEl,
    targetEl: appShellEl,
    cssVar: "--sidebar-w",
    storageKey: SIDEBAR_WIDTH_STORAGE_KEY,
    defaultWidth: DEFAULT_SIDEBAR_WIDTH_PX,
    clampFn: clampSidebarWidth,
    onAfterApply: () => reclampCssVarWidth(appEl, "--articles-list-w", clampListPaneWidth),
  });

  initColumnResizer({
    resizerEl: listResizerEl,
    paneEl: listPaneEl,
    targetEl: appEl,
    cssVar: "--articles-list-w",
    storageKey: LIST_WIDTH_STORAGE_KEY,
    defaultWidth: DEFAULT_LIST_WIDTH_PX,
    clampFn: clampListPaneWidth,
  });

  window.addEventListener("resize", () => {
    reclampAllColumns();
    const expectedMode = isMobileReaderLayout() ? "mobile" : "desktop";
    if (loadMoreObserverMode && loadMoreObserverMode !== expectedMode) {
      syncLoadMoreObserver();
    }
  });

  const drawerCheckbox = document.getElementById("drawer-toggle");
  if (drawerCheckbox) {
    drawerCheckbox.addEventListener("change", () => {
      window.setTimeout(reclampAllColumns, 220);
    });
  }

  // Initial render & load
  syncSidebarActiveClass();
  syncSidebarCounts();
  syncTopPrimaryNav(null);
  renderViewHeader();
  loadCurrentArticles(0);
  triggerRefreshAllFeeds();
})();
