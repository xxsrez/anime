/* Browser detection is a usability hint, never an authentication decision. */
(function (root) {
  function isIphone(userAgent) {
    return /iPhone|iPod/i.test(userAgent || "");
  }

  function shouldRecommendSafari(userAgent, browser) {
    if (!isIphone(userAgent)) return false;
    const otherBrowserOrApp = /CriOS|FxiOS|EdgiOS|OPiOS|OPR\/|DuckDuckGo|GSA\/|YaBrowser|Yandex|Brave|AlohaBrowser|Chrome|Firefox|Instagram|FBAN|FBAV|FB_IAB|FBIOS|Telegram|Line\/|MicroMessenger|LinkedInApp|TikTok|Bytedance|Snapchat|Pinterest|Twitter|Threads/i;
    if (otherBrowserOrApp.test(userAgent)) return true;
    if (!/Version\/[\d.]+.*Mobile\/\S+.*Safari\//i.test(userAgent)) return true;
    try {
      const handlers = browser.webkit?.messageHandlers;
      return Boolean(
        (handlers && (typeof handlers === "object" || typeof handlers === "function"))
        || browser.TelegramWebviewProxy || browser.TelegramWebviewProxyProto
        || browser.ReactNativeWebView || browser.flutter_inappwebview
        || browser.WeixinJSBridge || browser.AlipayJSBridge
      );
    } catch (_) {
      return true;
    }
  }

  function safariLink(origin, next) {
    const url = new URL(next, origin);
    if (url.origin !== origin || /^\/(?:login(?:\/|$)|api(?:\/|$)|static(?:\/|$))/i.test(url.pathname)) {
      return new URL("/", origin).href;
    }
    // Only catalog navigation parameters belong in a link copied across
    // browsers; never copy OAuth state, codes, tokens or arbitrary fragments.
    const allowed = new Set(["anime", "episode", "source", "translation", "provider", "view", "q", "sort", "dir", "days", "event"]);
    const filterKeys = new Set(["genre", "year", "kind", "status", "source", "editorial_status", "video"]);
    for (const key of [...url.searchParams.keys()]) {
      if (!allowed.has(key) && !(key.startsWith("filter.") && filterKeys.has(key.slice(7)))) {
        url.searchParams.delete(key);
      }
    }
    if (!/^#[A-Za-z0-9._~-]{1,80}$/.test(url.hash)
        || /^#(?:code|state|token|credential|id_token|access_token)$/i.test(url.hash)) url.hash = "";
    return url.href;
  }

  const api = { isIphone, shouldRecommendSafari, safariLink };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.loginEntry = api;
})(typeof window === "undefined" ? globalThis : window);
