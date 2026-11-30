const el = {
  googleButton: document.getElementById("google-button"),
  oneTapAnchor: document.getElementById("one-tap-anchor"),
  state: document.getElementById("login-state"),
  googleStart: document.getElementById("google-start"),
  googleAlternative: document.getElementById("google-alternative"),
  safariGuide: document.getElementById("safari-guide"),
  copySafariLink: document.getElementById("copy-safari-link"),
  safariLink: document.getElementById("safari-link"),
  copySafariState: document.getElementById("copy-safari-state"),
};
const GOOGLE_LOCALE = "ru";
const reportClientError = window.reportClientError || (() => {});
const LOGIN_RECOVERY_STARTED_KEY = "anime-login-recovery-started-at";
const LOGIN_RECOVERY_MAX_AGE_MS = 60_000;
const LOGIN_SESSION_POLL_INTERVAL_MS = 5_000;
const LOGIN_RECOVERY_POLL_INTERVAL_MS = 250;
const LOGIN_RECOVERY_FAST_WINDOW_MS = 12_000;
const LOGIN_RECOVERY_MAX_CHECKS = 10;
const LOGIN_OTHER_SESSION_WAIT_MS = 65_000;
const LOGIN_AUTO_START_KEY = "anime-login-auto-started-at";
const LOGIN_AUTO_START_COOLDOWN_MS = 30_000;

let credentialSubmitInFlight = false;
let googleAuthState = "";
let sessionCheckInFlight = false;
let sessionCheckTimer = 0;
let fastSessionChecksUntil = 0;
let sessionWatcherMode = "idle";
let sessionCheckAttempts = 0;
let redirectingAfterSession = false;
let sessionCheckErrorReported = false;
let lastSessionCheckStatus = null;

function setLoginState(message, tone = "") {
  el.state.textContent = message || "";
  if (tone) {
    el.state.dataset.tone = tone;
  } else {
    delete el.state.dataset.tone;
  }
}

function renderUnavailableGoogleButton() {
  el.googleButton.replaceChildren();
  const button = document.createElement("button");
  button.className = "google-fallback-button";
  button.type = "button";
  button.disabled = true;
  button.textContent = "Войти через Google";
  el.googleButton.append(button);
}

function nextPath() {
  const raw = new URLSearchParams(window.location.search).get("next") || "/";
  try {
    const url = new URL(raw, window.location.origin);
    if (url.origin !== window.location.origin) return "/";
    // HTTP redirects cannot send a fragment to the server; browsers may
    // preserve the original fragment on the resulting /login URL instead.
    const inheritedHash = /^#[A-Za-z0-9._~-]{1,80}$/.test(window.location.hash || "")
      ? window.location.hash : "";
    return `${url.pathname}${url.search}${url.hash || inheritedHash}`;
  } catch (error) {
    return "/";
  }
}

function authError() {
  const raw = new URLSearchParams(window.location.search).get("auth_error");
  return raw ? raw.trim() : "";
}

function authComplete() {
  return new URLSearchParams(window.location.search).get("auth_complete") === "1";
}

function wasLoggedOut() {
  return new URLSearchParams(window.location.search).get("logged_out") === "1";
}

function waitingForOtherSession() {
  return new URLSearchParams(window.location.search).get("auth_wait") === "1";
}

function autoStartWasRecent() {
  try {
    const startedAt = Number(window.sessionStorage.getItem(LOGIN_AUTO_START_KEY) || 0);
    return startedAt > 0 && Date.now() - startedAt < LOGIN_AUTO_START_COOLDOWN_MS;
  } catch (_) {
    // Without storage, keep a manual route instead of risking a redirect loop.
    return true;
  }
}

function markAutoStart() {
  try {
    window.sessionStorage.setItem(LOGIN_AUTO_START_KEY, String(Date.now()));
    return true;
  } catch (_) {
    return false;
  }
}

function clearAutoStart() {
  try { window.sessionStorage.removeItem(LOGIN_AUTO_START_KEY); } catch (_) { /* Optional. */ }
}

function markLoginRecovery() {
  try {
    window.sessionStorage.setItem(LOGIN_RECOVERY_STARTED_KEY, String(Date.now()));
  } catch (error) {
    reportClientError(error, { action: "mark login recovery" });
  }
}

function clearLoginRecovery() {
  try {
    window.sessionStorage.removeItem(LOGIN_RECOVERY_STARTED_KEY);
  } catch (error) {
    reportClientError(error, { action: "clear login recovery" });
  }
}

function hasRecentLoginRecovery() {
  if (authComplete()) return true;
  try {
    const startedAt = Number(window.sessionStorage.getItem(LOGIN_RECOVERY_STARTED_KEY) || 0);
    return startedAt > 0 && Date.now() - startedAt < LOGIN_RECOVERY_MAX_AGE_MS;
  } catch (error) {
    reportClientError(error, { action: "read login recovery" });
    return false;
  }
}

function stopSessionWatcher() {
  if (sessionCheckTimer) {
    window.clearTimeout(sessionCheckTimer);
    sessionCheckTimer = 0;
  }
  sessionWatcherMode = "idle";
  sessionCheckAttempts = 0;
}

async function checkExistingSession() {
  if (sessionCheckInFlight || redirectingAfterSession) return false;
  sessionCheckInFlight = true;
  try {
    const response = await fetch("/api/me", {
      cache: "no-store",
      credentials: "same-origin",
    });
    lastSessionCheckStatus = response.status;
    if (response.ok) {
      redirectingAfterSession = true;
      clearLoginRecovery();
      clearAutoStart();
      stopSessionWatcher();
      window.location.replace(nextPath());
      return true;
    }
  } catch (error) {
    lastSessionCheckStatus = null;
    if (!sessionCheckErrorReported) {
      sessionCheckErrorReported = true;
      reportClientError(error, { action: "check existing login session" });
    }
  } finally {
    sessionCheckInFlight = false;
  }
  return false;
}

function scheduleSessionCheck(delayMs = 0) {
  if (sessionCheckTimer || redirectingAfterSession || sessionWatcherMode === "idle") return;
  if (document.hidden) return;
  sessionCheckTimer = window.setTimeout(runSessionCheck, delayMs);
}

async function runSessionCheck() {
  sessionCheckTimer = 0;
  if (document.hidden) return;
  const foundSession = await checkExistingSession();
  if (foundSession || redirectingAfterSession) return;
  sessionCheckAttempts += 1;
  if (sessionWatcherMode !== "recovery") {
    stopSessionWatcher();
    return;
  }
  const waiting = waitingForOtherSession();
  if (Date.now() >= fastSessionChecksUntil || sessionCheckAttempts >= (waiting ? 30 : LOGIN_RECOVERY_MAX_CHECKS)) {
    const attempts = sessionCheckAttempts;
    clearLoginRecovery();
    stopSessionWatcher();
    reportClientError(new Error("Login session recovery timed out"), {
      type: "login.session_recovery_timeout",
      action: "recover existing login session",
      attempts,
      recoveryWindowMs: waiting ? LOGIN_OTHER_SESSION_WAIT_MS : LOGIN_RECOVERY_FAST_WINDOW_MS,
      lastStatus: lastSessionCheckStatus,
      authComplete: authComplete(),
      online: navigator.onLine,
      visibilityState: document.visibilityState,
    });
    setLoginState("Сессия пока не появилась. Попробуйте войти ещё раз.", "warn");
    if (waiting) {
      el.googleStart.hidden = false;
      enableGoogleFallback();
    }
    return;
  }
  const delayMs = Math.min(
    LOGIN_SESSION_POLL_INTERVAL_MS,
    Math.round(LOGIN_RECOVERY_POLL_INTERVAL_MS * (1.7 ** Math.max(0, sessionCheckAttempts - 1))),
  );
  scheduleSessionCheck(delayMs);
}

function startSessionWatcher({ recovery = false } = {}) {
  stopSessionWatcher();
  lastSessionCheckStatus = null;
  sessionWatcherMode = recovery ? "recovery" : "single";
  if (recovery) {
    fastSessionChecksUntil = Math.max(
      fastSessionChecksUntil,
      Date.now() + (waitingForOtherSession() ? LOGIN_OTHER_SESSION_WAIT_MS : LOGIN_RECOVERY_FAST_WINDOW_MS),
    );
    setLoginState(waitingForOtherSession()
      ? "Завершаю предыдущий вход. Если сессия не появится, через минуту можно будет попробовать снова."
      : "Завершаю вход...", "ok");
  }
  scheduleSessionCheck(0);
}

function requestSingleSessionCheck() {
  if (redirectingAfterSession || sessionCheckInFlight || document.hidden) return;
  if (sessionWatcherMode === "recovery") {
    scheduleSessionCheck(0);
    return;
  }
  startSessionWatcher();
}

function recoverExistingSession() {
  if (!hasRecentLoginRecovery()) return false;
  startSessionWatcher({ recovery: true });
  return true;
}

function waitForGoogle() {
  return new Promise((resolve, reject) => {
    const startedAt = Date.now();
    const timer = window.setInterval(() => {
      if (window.google?.accounts?.id) {
        window.clearInterval(timer);
        resolve(window.google);
      } else if (Date.now() - startedAt > 8000) {
        window.clearInterval(timer);
        reject(new Error("Google Sign-In не загрузился"));
      }
    }, 80);
  });
}

async function submitCredential(response) {
  if (credentialSubmitInFlight || redirectingAfterSession) return;
  if (!response?.credential) {
    setLoginState("Google не вернул credential", "warn");
    return;
  }
  credentialSubmitInFlight = true;
  setLoginState("Проверяю вход...", "ok");
  try {
    const authResponse = await fetch("/api/auth/google", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        credential: response.credential,
        state: googleAuthState,
      }),
    });
    const payload = await authResponse.json().catch(() => ({}));
    if (!authResponse.ok) {
      throw new Error(payload.error || `${authResponse.status} ${authResponse.statusText}`);
    }
    if (!payload.complete_url) {
      throw new Error("Сервер не вернул завершение входа");
    }
    markLoginRecovery();
    window.location.replace(payload.complete_url);
  } catch (error) {
    credentialSubmitInFlight = false;
    throw error;
  }
}

function handleCredential(response) {
  submitCredential(response).catch(error => {
    clearLoginRecovery();
    reportClientError(error, { action: "submit google credential" });
    setLoginState(error.message || "Не удалось войти", "warn");
    // The response may have been lost after the state was consumed. A fresh
    // button gets a fresh nonce and leaves retry under the user's control.
    setupGoogleFallback().catch(fallbackError => {
      reportClientError(fallbackError, { action: "refresh google login fallback" });
    });
    console.error(error);
  });
}

function handleGoogleButtonClick() {
  setLoginState("Открываю вход Google...", "ok");
}

async function setupGoogleFallback() {
  const configResponse = await fetch(`/api/auth/config?next=${encodeURIComponent(nextPath())}`);
  const config = await configResponse.json().catch(() => ({}));
  if (!configResponse.ok) {
    throw new Error(config.error || `${configResponse.status} ${configResponse.statusText}`);
  }
  if (redirectingAfterSession) return;
  if (!config.configured || !config.client_id) {
    renderUnavailableGoogleButton();
    setLoginState(
      "Ошибка конфигурации деплоймента: Google OAuth Client ID не настроен. Настройте Sign in with Google для этого окружения.",
      "warn",
    );
    return;
  }
  if (!config.state || !config.nonce) {
    renderUnavailableGoogleButton();
    setLoginState(
      "Ошибка конфигурации деплоймента: Sign in with Google не настроен для этого окружения.",
      "warn",
    );
    return;
  }

  const google = await waitForGoogle();
  googleAuthState = config.state;
  if (redirectingAfterSession) return;
  google.accounts.id.initialize({
    client_id: config.client_id,
    callback: handleCredential,
    nonce: config.nonce,
    auto_select: false,
    itp_support: true,
    prompt_parent_id: el.oneTapAnchor?.id,
  });
  google.accounts.id.renderButton(el.googleButton, {
    theme: "filled_black",
    size: "large",
    type: "standard",
    shape: "rectangular",
    text: "signin_with",
    locale: GOOGLE_LOCALE,
    click_listener: handleGoogleButtonClick,
    state: config.state,
    width: Math.min(360, el.googleButton.clientWidth || 360),
  });
}

function enableGoogleFallback() {
  el.googleAlternative.hidden = false;
  let started = false;
  el.googleAlternative.addEventListener("toggle", () => {
    if (!el.googleAlternative.open || started) return;
    started = true;
    setupGoogleFallback().catch(error => {
      started = false;
      reportClientError(error, { action: "boot login fallback" });
      setLoginState(error.message || "Не удалось открыть вход", "warn");
    });
  });
}

function showSafariGuide() {
  el.safariGuide.hidden = false;
  el.googleStart.textContent = "Продолжить здесь через Google";
  el.copySafariLink.addEventListener("click", async () => {
    const cleanUrl = window.loginEntry.safariLink(window.location.origin, nextPath());
    try {
      if (!navigator.clipboard?.writeText) throw new Error("Clipboard unavailable");
      await navigator.clipboard.writeText(cleanUrl);
      el.copySafariState.textContent = "Ссылка скопирована. Вставьте её в Safari.";
    } catch (_) {
      el.safariLink.value = cleanUrl;
      el.safariLink.hidden = false;
      el.safariLink.focus();
      el.safariLink.select();
      el.copySafariState.textContent = "Выделите ссылку и скопируйте её вручную.";
    }
  });
}

async function bootLogin() {
  const redirectError = authError();
  const loggedOut = wasLoggedOut();
  const recoveringSession = !redirectError && recoverExistingSession();
  if (recoveringSession && waitingForOtherSession()) el.googleStart.hidden = true;
  el.googleStart.href = `/api/auth/google/start?next=${encodeURIComponent(nextPath())}`;
  if (redirectError) setLoginState(redirectError, "warn");

  // The server checks first; repeat here for a session that became visible
  // after the page was served. Never launch Google during cookie recovery.
  if (!recoveringSession) {
    if (await checkExistingSession()) return;
    if (redirectingAfterSession) return;
  }

  if (!recoveringSession && window.loginEntry.isIphone(navigator.userAgent)) {
    // Some in-app bridges appear after the document starts loading.
    await new Promise(resolve => window.setTimeout(resolve, 350));
    if (redirectingAfterSession) return;
    if (window.loginEntry.shouldRecommendSafari(navigator.userAgent, window)) {
      showSafariGuide();
      return;
    }
  }

  if (
    !recoveringSession && !redirectError && !loggedOut
    && lastSessionCheckStatus === 401 && !autoStartWasRecent() && markAutoStart()
  ) {
    setLoginState("Открываю вход Google...", "ok");
    window.location.replace(el.googleStart.href);
    // If navigation is blocked, or the user returns with Back, retain a way in.
    window.setTimeout(enableGoogleFallback, 1500);
    return;
  }

  if (!recoveringSession && lastSessionCheckStatus !== 401 && !redirectError) {
    setLoginState("Не удалось проверить сессию. Можно попробовать войти вручную.", "warn");
  }
  if (!recoveringSession || !waitingForOtherSession()) enableGoogleFallback();
}

bootLogin().catch(error => {
  reportClientError(error, { action: "boot login" });
  setLoginState(error.message || "Не удалось открыть вход", "warn");
  console.error(error);
});

window.addEventListener("focus", requestSingleSessionCheck);
window.addEventListener("pageshow", requestSingleSessionCheck);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) requestSingleSessionCheck();
});
