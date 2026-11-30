const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const entry = require("./login-entry.js");

const iphone = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15";
const safari = `${iphone} Version/18.0 Mobile/15E148 Safari/604.1`;

test("Safari recommendation is limited to recognizable iPhone browsers and bridges", () => {
  assert.equal(entry.shouldRecommendSafari(safari, { webkit: {} }), false);
  assert.equal(entry.shouldRecommendSafari("Mozilla/5.0 Android Chrome/130", {}), false);
  for (const ua of [
    `${iphone} CriOS/130 Mobile/15E148 Safari/604.1`,
    `${iphone} FxiOS/130 Mobile/15E148 Safari/604.1`,
    `${iphone} EdgiOS/130 Mobile/15E148 Safari/604.1`,
    `${iphone} Mobile/15E148 Telegram`,
    `${safari} Instagram`,
    `${iphone} Mobile/15E148`,
  ]) assert.equal(entry.shouldRecommendSafari(ua, {}), true, ua);
  for (const browser of [
    { webkit: { messageHandlers: {} } }, { TelegramWebviewProxy: {} },
    { ReactNativeWebView: {} }, { flutter_inappwebview: {} }, { WeixinJSBridge: {} },
  ]) assert.equal(entry.shouldRecommendSafari(safari, browser), true);
  const blocked = {};
  Object.defineProperty(blocked, "webkit", { get() { throw new Error("blocked"); } });
  assert.equal(entry.shouldRecommendSafari(safari, blocked), true);
});

test("copied Safari links preserve catalog navigation but exclude authentication data", () => {
  const origin = "https://anime.example";
  assert.equal(entry.safariLink(origin, "/title?episode=3&state=secret&code=secret#id_token=secret"),
    "https://anime.example/title?episode=3");
  assert.equal(entry.safariLink(origin, "/?view=favorites&filter.genre=drama&q=test"),
    "https://anime.example/?view=favorites&filter.genre=drama&q=test");
  assert.equal(entry.safariLink(origin, "/title?episode=3#details"),
    "https://anime.example/title?episode=3#details");
  assert.equal(entry.safariLink(origin, "/api/auth/complete?code=secret"), `${origin}/`);
  assert.equal(entry.safariLink(origin, "https://elsewhere.example/"), `${origin}/`);
});

function runLogin({ ua = "desktop", meStatus = 401, search = "?next=%2Ftitle%3Fepisode%3D3", storage = {}, clock = { value: Date.now() } } = {}) {
  const ids = ["google-button", "one-tap-anchor", "login-state", "google-start", "google-alternative",
    "safari-guide", "copy-safari-link", "safari-link", "copy-safari-state"];
  const elements = Object.fromEntries(ids.map(id => [id, {
    id, hidden: id === "safari-guide" || id === "google-alternative", dataset: {}, textContent: "",
    addEventListener(type, fn) { this[type] = fn; }, replaceChildren() {}, append() {}, focus() {}, select() {},
  }]));
  const timers = [];
  const destinations = [];
  const calls = [];
  const sessionStorage = {
    getItem: key => storage[key] || null,
    setItem: (key, value) => { storage[key] = value; },
    removeItem: key => { delete storage[key]; },
  };
  const window = {
    loginEntry: entry, sessionStorage,
    location: { search, origin: "https://anime.example", replace: value => destinations.push(value) },
    setTimeout: (fn, delay) => { timers.push({ fn, delay }); return timers.length; },
    clearTimeout() {}, setInterval() {}, clearInterval() {}, addEventListener() {},
  };
  const document = {
    hidden: false, visibilityState: "visible", getElementById: id => elements[id],
    createElement: () => ({}), addEventListener() {},
  };
  const fetch = async url => {
    calls.push(url);
    if (url === "/api/me") return { status: meStatus, ok: meStatus === 200 };
    return { ok: true, json: async () => ({ configured: false }) };
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "login.js"), "utf8"), {
    window, document, navigator: { userAgent: ua, onLine: true }, fetch,
    URL, URLSearchParams, Date: { now: () => clock.value }, console,
  });
  return { elements, timers, destinations, calls, window, clock };
}

const settle = () => new Promise(resolve => setImmediate(resolve));

test("an existing session wins before OAuth or Safari advice", async () => {
  const run = runLogin({ ua: `${iphone} CriOS/130 Mobile/15E148 Safari/604.1`, meStatus: 200 });
  await settle();
  assert.deepEqual(run.destinations, ["/title?episode=3"]);
  assert.equal(run.elements["safari-guide"].hidden, true);
  assert.deepEqual(run.calls, ["/api/me"]);
});

test("anonymous desktop goes directly to Google start; an iPhone app first gets a choice", async () => {
  const desktop = runLogin();
  await settle();
  assert.deepEqual(desktop.destinations, ["/api/auth/google/start?next=%2Ftitle%3Fepisode%3D3"]);
  const embedded = runLogin({ ua: `${iphone} CriOS/130 Mobile/15E148 Safari/604.1` });
  await settle();
  assert.deepEqual(embedded.destinations, []);
  embedded.timers.find(timer => timer.delay === 350).fn();
  await settle();
  assert.equal(embedded.elements["safari-guide"].hidden, false);
  assert.equal(embedded.elements["google-start"].href, "/api/auth/google/start?next=%2Ftitle%3Fepisode%3D3");
  assert.deepEqual(embedded.destinations, []);
});

test("a late Safari-like app bridge is detected before automatic login", async () => {
  const run = runLogin({ ua: safari });
  await settle();
  run.window.TelegramWebviewProxy = {};
  run.timers.find(timer => timer.delay === 350).fn();
  await settle();
  assert.equal(run.elements["safari-guide"].hidden, false);
  assert.deepEqual(run.destinations, []);
});

test("logout, auth errors, recovery and failed session checks do not auto-start", async () => {
  for (const options of [
    { search: "?logged_out=1" }, { search: "?auth_error=denied" },
    { search: "?auth_complete=1" }, { meStatus: 503 },
    { storage: { "anime-login-auto-started-at": String(Date.now()) } },
  ]) {
    const run = runLogin(options);
    await settle();
    assert.deepEqual(run.destinations, [], JSON.stringify(options));
  }
});

test("a competing completion waits before offering another attempt", async () => {
  const run = runLogin({ search: "?next=%2Ftitle&auth_complete=1&auth_wait=1" });
  await settle();
  assert.equal(run.elements["google-start"].hidden, true);
  assert.match(run.elements["login-state"].textContent, /через минуту/);
  run.clock.value += 65_001;
  run.timers.find(timer => timer.delay === 0).fn();
  await settle();
  assert.equal(run.elements["google-start"].hidden, false);
  assert.match(run.elements["login-state"].textContent, /Попробуйте войти ещё раз/);
  assert.deepEqual(run.destinations, []);
});
