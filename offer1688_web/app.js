const $ = (id) => document.getElementById(id);

const LS_COOKIE_1688 = "offer1688_web_cookie_1688";

let hasSavedCookie = false;
let loginPollTimer = null;
let activeLoginSessionId = null;
let cookieSessions = [];
let activeCookieSessionId = null;
let fetchPollTimer = null;

function loadLocal() {
  const c1688 = localStorage.getItem(LS_COOKIE_1688);
  if (c1688) $("cookie1688").value = c1688;
}

function saveLocal() {
  localStorage.setItem(LS_COOKIE_1688, $("cookie1688").value.trim());
}

function hasCookieReady(body) {
  return Boolean(body.cookie_1688 || hasSavedCookie || activeCookieSessionId);
}

function formatSessionOption(s) {
  const when = s.saved_at_local || s.saved_at || "";
  const mark = s.is_active ? "✓ " : "";
  return `${mark}${s.label} · ${when} · ${s.cookie_count || "?"}条`;
}

function renderCookieSessionSelect() {
  const sel = $("cookieSession");
  if (!cookieSessions.length) {
    sel.innerHTML = '<option value="">暂无已保存账号（请先登录一次）</option>';
    $("cookieSessionHint").textContent = "登录成功后会自动记入本地库，下次直接选择即可。";
    return;
  }
  sel.innerHTML = cookieSessions
    .map(
      (s) =>
        `<option value="${escapeAttr(s.id)}"${s.is_active ? " selected" : ""}>${escapeHtml(
          formatSessionOption(s)
        )}</option>`
    )
    .join("");
  const active = cookieSessions.find((s) => s.is_active) || cookieSessions[0];
  activeCookieSessionId = active?.id || null;
  $("cookieSessionHint").textContent = `已保存 ${cookieSessions.length} 个账号，当前：${active?.label || "未选择"}`;
}

async function loadCookieSessions(autoActivate = true) {
  try {
    const res = await fetch("/api/cookie1688/sessions");
    const data = await res.json();
    cookieSessions = data.sessions || [];
    renderCookieSessionSelect();
    if (!cookieSessions.length) {
      hasSavedCookie = false;
      return;
    }
    hasSavedCookie = true;
    if (autoActivate) {
      const active = cookieSessions.find((s) => s.is_active) || cookieSessions[0];
      if (active) {
        await activateCookieSession(active.id, { silent: true });
      }
    }
  } catch {
    $("cookieSession").innerHTML = '<option value="">加载账号列表失败</option>';
  }
}

async function activateCookieSession(sessionId, opts = {}) {
  if (!sessionId) return;
  const { silent = false } = opts;
  try {
    const { data } = await api("/api/cookie1688/activate", { id: sessionId });
    if (!data.ok) throw new Error(data.error || "切换失败");
    activeCookieSessionId = sessionId;
    if (data.session?.cookie_header) {
      $("cookie1688").value = data.session.cookie_header;
      saveLocal();
      hasSavedCookie = true;
    }
    cookieSessions = cookieSessions.map((s) => ({
      ...s,
      is_active: s.id === sessionId,
    }));
    renderCookieSessionSelect();
    $("cookieSession").value = sessionId;
    const label = data.session?.label || "已选账号";
    setLoginStatus(`已选用：${label}`, "ok");
    if (!silent) {
      setStatus(`已切换账号：${label}`, "ok");
    }
  } catch (e) {
    if (!silent) setStatus(`切换账号失败: ${e.message}`, "err");
  }
}

async function onUseCookieSession() {
  const sessionId = $("cookieSession").value;
  if (!sessionId) {
    setStatus("请先选择已保存账号，或新登录", "err");
    return;
  }
  await activateCookieSession(sessionId);
}

async function onSaveCookieToStore() {
  const header = $("cookie1688").value.trim();
  if (!header) {
    setStatus("Cookie 文本框为空", "err");
    return;
  }
  try {
    const { data } = await api("/api/cookie1688/save", { cookie_header: header });
    if (!data.ok) throw new Error(data.error || "保存失败");
    await loadCookieSessions(false);
    if (data.session?.id) {
      activeCookieSessionId = data.session.id;
      $("cookieSession").value = data.session.id;
    }
    setLoginStatus(`已保存：${data.session?.label || "账号"}`, "ok");
    setStatus("Cookie 已写入本地库", "ok");
  } catch (e) {
    setStatus(`保存失败: ${e.message}`, "err");
  }
}

function setLoginStatus(text, kind = "") {
  const el = $("loginStatus");
  el.textContent = text;
  el.className = "login-status" + (kind ? ` ${kind}` : "");
}

function payload() {
  return {
    urls: $("urls").value,
    cookie_1688: $("cookie1688").value.trim(),
    source: $("source").value || "direct1688",
    platform: $("platform").value,
    replace: $("replace").checked,
  };
}

function setStatus(text, kind = "") {
  const el = $("statusText");
  el.textContent = text;
  el.className = "status" + (kind ? ` ${kind}` : "");
}

function renderProducts(results) {
  const box = $("preview");
  if (!results?.length) {
    box.className = "preview empty";
    box.textContent = "暂无数据";
    return;
  }

  box.className = "preview";
  box.innerHTML = results
    .map((item) => {
      if (item.status === "captcha_or_blocked") {
        return `<div class="product fail">
          <h3>1688 验证码拦截（不是掉线）</h3>
          <div class="meta">${escapeHtml(item.url || "")}</div>
          <div>${escapeHtml(item.error || "请用「浏览器采集（过验证码）」")}</div>
        </div>`;
      }
      if (item.status === "need_login") {
        return `<div class="product fail">
          <h3>需要重新登录 1688</h3>
          <div class="meta">${escapeHtml(item.url || "")}</div>
          <div>${escapeHtml(item.error || "会话失效")}</div>
        </div>`;
      }
      if (!item.ok) {
        return `<div class="product fail">
          <h3>采集失败</h3>
          <div class="meta">${escapeHtml(item.url || "")}</div>
          <div>${escapeHtml(item.error || item.status || "unknown")}</div>
        </div>`;
      }
      const imgs = (item.main_images || [])
        .slice(0, 5)
        .map((u) => `<img src="${escapeAttr(u)}" alt="" loading="lazy" />`)
        .join("");
      const skuCount = (item.skus || []).length;
      const price = item.price_range
        ? `${item.price_range.min ?? "?"} ~ ${item.price_range.max ?? "?"}`
        : "—";
      return `<div class="product">
        <h3>${escapeHtml(item.title || "(无标题)")}</h3>
        <div class="meta">
          ${escapeHtml(item.source_platform || "1688")} ·
          ID ${escapeHtml(item.source_item_id || "")} ·
          ${escapeHtml(item.source || "")}
        </div>
        <div class="thumbs">${imgs || "<span class='meta'>无图</span>"}</div>
        <div class="skus">SKU ${skuCount} 个 · 价格 ${escapeHtml(String(price))}</div>
      </div>`;
    })
    .join("");
}

function escapeHtml(s) {
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function escapeAttr(s) {
  return escapeHtml(s).replace(/'/g, "&#39;");
}

async function api(path, body) {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await res.json();
  return { res, data };
}

function stopLoginPoll() {
  if (loginPollTimer) {
    clearInterval(loginPollTimer);
    loginPollTimer = null;
  }
}

function startLoginPoll() {
  stopLoginPoll();
  loginPollTimer = setInterval(pollLoginStatus, 1000);
  pollLoginStatus();
}

async function checkHealth() {
  try {
    const res = await fetch("/api/health");
    const data = await res.json();
    $("healthBadge").textContent = "服务正常";
    $("healthBadge").className = "badge ok";
    if (data.queue_path) $("queuePath").textContent = data.queue_path;
    hasSavedCookie = Boolean(data.has_1688_cookie_file || (data.cookie_session_count || 0) > 0);
    await loadCookieSessions(hasSavedCookie);
    if (!hasSavedCookie) {
      setLoginStatus("暂无已保存账号", "");
    }
  } catch {
    $("healthBadge").textContent = "服务异常";
    $("healthBadge").className = "badge err";
  }
}

async function loadSavedCookie() {
  try {
    const res = await fetch("/api/cookie1688");
    if (!res.ok) return;
    const data = await res.json();
    if (data.cookie_header) {
      $("cookie1688").value = data.cookie_header;
      saveLocal();
      hasSavedCookie = true;
      if (data.session?.id) {
        activeCookieSessionId = data.session.id;
      }
      if (data.session?.label) {
        setLoginStatus(`已选用：${data.session.label}`, "ok");
      }
    }
    await loadCookieSessions(false);
  } catch {
    /* ignore */
  }
}

function isCurrentSession(st) {
  return Boolean(activeLoginSessionId && st.session_id === activeLoginSessionId);
}

async function pollLoginStatus() {
  if (!activeLoginSessionId) return;
  try {
    const res = await fetch("/api/login1688/status");
    const data = await res.json();
    const st = data.status || {};
    const state = st.state || "idle";

    if (!isCurrentSession(st) && state !== "idle") {
      return;
    }

    if (state === "starting" || state === "waiting") {
      const failed = (st.message || "").includes("验证未通过");
      setLoginStatus(st.message || "等待登录…", failed ? "err" : "busy");
      setStatus(st.message || (failed ? "验证失败" : "等待操作"), failed ? "err" : "");
      return;
    }
    if (state === "saving") {
      setLoginStatus(st.message || "正在验证…", "busy");
      setStatus("正在验证登录（约 30 秒）…");
      return;
    }
    if (state === "done" && isCurrentSession(st)) {
      stopLoginPoll();
      $("btnLogin1688").disabled = false;
      await loadSavedCookie();
      await loadCookieSessions(false);
      setLoginStatus(st.session_label ? `Cookie 已保存：${st.session_label}` : (st.message || "Cookie 已保存"), "ok");
      setStatus("登录成功，已记入本地账号库，下次可直接选用", "ok");
      activeLoginSessionId = null;
      return;
    }
    if ((state === "error" || state === "timeout" || state === "idle") && isCurrentSession(st)) {
      stopLoginPoll();
      $("btnLogin1688").disabled = false;
      activeLoginSessionId = null;
      if (state !== "idle") {
        setLoginStatus(st.message || state, "err");
        setStatus(st.message || "登录失败", "err");
      }
    }
  } catch (e) {
    setLoginStatus(`状态读取失败: ${e.message}`, "err");
  }
}

async function onLoginConfirm() {
  if (!activeLoginSessionId) {
    setStatus("请先点「打开浏览器登录 1688」", "err");
    return;
  }
  setStatus("正在验证登录…");
  setLoginStatus("正在验证…", "busy");
  try {
    const res = await fetch("/api/login1688/confirm", { method: "POST" });
    const data = await res.json();
    if (!data.ok) {
      setStatus(data.error || "确认失败", "err");
      return;
    }
    startLoginPoll();
  } catch (e) {
    setStatus(`确认失败: ${e.message}`, "err");
  }
}

async function onLogin1688() {
  stopLoginPoll();
  activeLoginSessionId = null;
  $("btnLogin1688").disabled = true;
  setLoginStatus("正在打开浏览器…", "busy");
  setStatus("步骤：弹出窗口登录 → 回到本页点「我已完成登录」");
  try {
    const body = payload();
    const { data } = await api("/api/login1688/start", {
      urls: body.urls,
      probe_url: body.urls.split("\n").map((s) => s.trim()).find(Boolean) || "",
    });
    if (!data.ok) {
      throw new Error(data.error || "启动失败");
    }
    activeLoginSessionId = data.session_id || data.status?.session_id || null;
    if (!activeLoginSessionId) {
      throw new Error("未获取到登录会话 ID，请重启 Web 服务后重试");
    }
    setLoginStatus(data.message || "请在弹出窗口登录", "busy");
    startLoginPoll();
  } catch (e) {
    activeLoginSessionId = null;
    $("btnLogin1688").disabled = false;
    setLoginStatus(`启动失败: ${e.message}`, "err");
    setStatus(`启动失败: ${e.message}`, "err");
  }
}

async function onFetch(interactive = false) {
  saveLocal();
  const body = payload();
  if (!hasCookieReady(body)) {
    setStatus("请先选择已保存账号，或新登录 1688", "err");
    return;
  }
  if (!body.urls.trim()) {
    setStatus("请填写链接", "err");
    return;
  }

  setStatus(interactive ? "已打开浏览器，请完成滑块/验证码…" : "采集中…");
  $("btnFetch").disabled = true;
  $("btnFetchHeaded").disabled = true;
  try {
    const { data } = await api("/api/fetch", { ...body, interactive });
    $("rawJson").classList.remove("hidden");
    $("rawJson").textContent = JSON.stringify(data, null, 2);
    renderProducts(data.results || []);
    const needLogin = (data.results || []).some((x) => x.status === "need_login");
    const captcha = (data.results || []).some((x) => x.status === "captcha_or_blocked");
    setStatus(
      data.ok
        ? `成功 ${data.count} 条`
        : captcha
          ? "1688 验证码拦截，请手动过验证后重试"
          : needLogin
            ? "需要重新登录 1688"
            : "部分失败",
      data.ok ? "ok" : "err"
    );
  } catch (e) {
    setStatus(`请求失败: ${e.message}`, "err");
  } finally {
    $("btnFetch").disabled = false;
    $("btnFetchHeaded").disabled = false;
  }
}

function stopFetchPoll() {
  if (fetchPollTimer) {
    clearInterval(fetchPollTimer);
    fetchPollTimer = null;
  }
}

function startFetchPoll() {
  stopFetchPoll();
  fetchPollTimer = setInterval(pollFetchStatus, 1000);
  pollFetchStatus();
}

async function pollFetchStatus() {
  try {
    const res = await fetch("/api/fetch/interactive/status");
    const data = await res.json();
    const st = data.status || {};
    const state = st.state || "idle";

    if (state === "starting" || state === "waiting") {
      setStatus(st.message || "等待验证码…");
      $("btnCaptchaConfirm").disabled = false;
      return;
    }
    if (state === "saving") {
      setStatus(st.message || "正在采集…");
      return;
    }
    if (state === "done") {
      stopFetchPoll();
      $("btnFetch").disabled = false;
      $("btnFetchHeaded").disabled = false;
      $("btnCaptchaConfirm").disabled = true;
      const result = st.result;
      if (result) {
        $("rawJson").classList.remove("hidden");
        $("rawJson").textContent = JSON.stringify({ ok: true, results: [result], count: 1 }, null, 2);
        renderProducts([result]);
        await loadCookieSessions(false);
        setStatus(result.ok ? "浏览器采集成功" : result.error || "采集失败", result.ok ? "ok" : "err");
      } else {
        setStatus("采集完成", "ok");
      }
      return;
    }
    if (state === "error") {
      stopFetchPoll();
      $("btnFetch").disabled = false;
      $("btnFetchHeaded").disabled = false;
      $("btnCaptchaConfirm").disabled = true;
      const result = st.result;
      if (result) {
        $("rawJson").classList.remove("hidden");
        $("rawJson").textContent = JSON.stringify({ ok: false, results: [result], count: 1 }, null, 2);
        renderProducts([result]);
      }
      setStatus(st.message || "采集失败", "err");
      return;
    }
    if (state === "idle") {
      stopFetchPoll();
      $("btnFetch").disabled = false;
      $("btnFetchHeaded").disabled = false;
      $("btnCaptchaConfirm").disabled = true;
      setStatus(st.message || "等待操作");
    }
  } catch (e) {
    setStatus(`状态读取失败: ${e.message}`, "err");
  }
}

async function onFetchHeaded() {
  saveLocal();
  const body = payload();
  if (!hasCookieReady(body)) {
    setStatus("请先选择已保存账号，或新登录 1688", "err");
    return;
  }
  if (!body.urls.trim()) {
    setStatus("请填写链接", "err");
    return;
  }

  setStatus("正在打开本机 Chrome…");
  $("btnFetch").disabled = true;
  $("btnFetchHeaded").disabled = true;
  $("btnCaptchaConfirm").disabled = false;
  try {
    const { data } = await api("/api/fetch/interactive/start", body);
    if (!data.ok) throw new Error(data.error || "启动失败");
    setStatus(data.message || "请在弹出窗口完成滑块，然后点「我已完成验证码」");
    startFetchPoll();
  } catch (e) {
    $("btnFetch").disabled = false;
    $("btnFetchHeaded").disabled = false;
    $("btnCaptchaConfirm").disabled = true;
    setStatus(`启动失败: ${e.message}`, "err");
  }
}

async function onCaptchaConfirm() {
  setStatus("已通知浏览器刷新，请稍候…");
  try {
    const res = await fetch("/api/fetch/interactive/confirm", { method: "POST" });
    const data = await res.json();
    if (!data.ok) throw new Error(data.error || "确认失败");
    startFetchPoll();
  } catch (e) {
    setStatus(`确认失败: ${e.message}`, "err");
  }
}


async function onPipeline() {
  saveLocal();
  const body = payload();
  if (!hasCookieReady(body)) {
    setStatus("请先选择已保存账号，或新登录 1688", "err");
    return;
  }
  if (!body.urls.trim()) {
    setStatus("请填写链接", "err");
    return;
  }

  setStatus("写入队列…");
  $("btnPipeline").disabled = true;
  try {
    const { data } = await api("/api/pipeline", body);
    $("rawJson").classList.remove("hidden");
    $("rawJson").textContent = JSON.stringify(data, null, 2);
    renderProducts(data.items || []);
    if (data.queue_path) $("queuePath").textContent = data.queue_path;
    setStatus(
      data.ok
        ? `已入队 ${data.added} 条，队列共 ${data.queue_count} 条`
        : `入队 ${data.added} 条，失败 ${(data.failures || []).length} 条`,
      data.ok ? "ok" : "err"
    );
  } catch (e) {
    setStatus(`请求失败: ${e.message}`, "err");
  } finally {
    $("btnPipeline").disabled = false;
  }
}

async function onQueue() {
  setStatus("加载队列…");
  try {
    const res = await fetch("/api/queue");
    const data = await res.json();
    $("rawJson").classList.remove("hidden");
    $("rawJson").textContent = JSON.stringify(data, null, 2);
    renderProducts(data.items || []);
    if (data.path) $("queuePath").textContent = data.path;
    setStatus(`队列 ${data.count ?? 0} 条`, "ok");
  } catch (e) {
    setStatus(`加载失败: ${e.message}`, "err");
  }
}

$("btnFetch").addEventListener("click", () => onFetch(false));
$("btnFetchHeaded").addEventListener("click", onFetchHeaded);
$("btnCaptchaConfirm").addEventListener("click", onCaptchaConfirm);
$("btnPipeline").addEventListener("click", onPipeline);
$("btnQueue").addEventListener("click", onQueue);
$("btnLogin1688").addEventListener("click", onLogin1688);
$("btnLoginConfirm").addEventListener("click", onLoginConfirm);
$("btnUseCookie").addEventListener("click", onUseCookieSession);
$("btnSaveCookie").addEventListener("click", onSaveCookieToStore);
$("cookieSession").addEventListener("change", () => {
  const id = $("cookieSession").value;
  if (id) activateCookieSession(id, { silent: true });
});

loadLocal();
$("btnCaptchaConfirm").disabled = true;
checkHealth();
