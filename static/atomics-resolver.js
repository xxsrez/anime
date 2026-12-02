/* Read the provider's JSON playlist in the viewer's region without executing its page. */
(function (root) {
  "use strict";
  const MAX_PAGE_BYTES = 512 * 1024;

  function validDescriptor(value) {
    if (!value || value.season !== 1 || !/^[1-9]\d{0,3}$/.test(value.episode || "")
        || !Number.isSafeInteger(value.playlist_episode_id)
        || value.playlist_episode_id < 1 || value.playlist_episode_id >= 500000000
        || typeof value.embed_url !== "string" || value.embed_url.length > 4096
        || !/^https:\/\/api\.atomics\.ws\//.test(value.embed_url)) return false;
    try {
      const url = new URL(value.embed_url);
      const keys = [...url.searchParams.keys()];
      return url.origin === "https://api.atomics.ws" && !url.username && !url.password && !url.hash
        && /^\/embed\/kp\/[1-9]\d{0,14}$/.test(url.pathname)
        && keys.length === 2 && url.searchParams.getAll("season").length === 1
        && url.searchParams.getAll("episode").length === 1
        && url.searchParams.get("season") === "1"
        && url.searchParams.get("episode") === value.episode;
    } catch { return false; }
  }

  function validStream(value) {
    if (typeof value !== "string" || value.length > 4096) return false;
    try {
      const url = new URL(value);
      return url.protocol === "https:" && !url.username && !url.password && !url.hash && !url.port
        && (url.hostname === "interkh.com" || url.hostname.endsWith(".interkh.com"))
        && url.pathname.endsWith("/master.m3u8");
    } catch { return false; }
  }

  function playlistFromPage(page, descriptor) {
    if (!validDescriptor(descriptor) || typeof page !== "string" || page.length > MAX_PAGE_BYTES) {
      throw new Error("unsupported source");
    }
    const matches = [...page.matchAll(/\bseasons\s*:\s*\[/g)];
    if (matches.length !== 1) throw new Error("ambiguous playlist");
    const start = matches[0].index + matches[0][0].lastIndexOf("[");
    let depth = 0, quoted = false, escaped = false, end = -1;
    for (let i = start; i < page.length; i += 1) {
      const ch = page[i];
      if (quoted) {
        if (escaped) escaped = false;
        else if (ch === "\\") escaped = true;
        else if (ch === '"') quoted = false;
      } else if (ch === '"') quoted = true;
      else if (ch === "[") depth += 1;
      else if (ch === "]" && --depth === 0) { end = i + 1; break; }
    }
    if (end < 0) throw new Error("incomplete playlist");
    const seasons = JSON.parse(page.slice(start, end));
    if (!Array.isArray(seasons)) throw new Error("invalid playlist");
    const selected = seasons.filter(item => item && item.season === descriptor.season);
    if (selected.length !== 1 || selected[0].blocked || !Array.isArray(selected[0].episodes)) {
      throw new Error("season unavailable");
    }
    const entries = selected[0].episodes.filter(item => item && String(item.episode) === descriptor.episode);
    const sameIds = selected[0].episodes.filter(item => item && item.id === descriptor.playlist_episode_id);
    if (entries.length !== 1 || sameIds.length !== 1 || entries[0] !== sameIds[0]
        || entries[0].blocked || !validStream(entries[0].hls)) throw new Error("episode unavailable");
    return entries[0].hls;
  }

  async function resolve(descriptor, fetcher = root.fetch) {
    if (!validDescriptor(descriptor)) throw new Error("unsupported source");
    const controller = new AbortController();
    const timer = root.setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetcher(descriptor.embed_url, {
        credentials: "omit", redirect: "error", signal: controller.signal,
      });
      if (!response.ok) throw new Error("source unavailable");
      const declared = Number(response.headers.get("content-length"));
      if (Number.isFinite(declared) && declared > MAX_PAGE_BYTES) throw new Error("source too large");
      let page;
      if (response.body?.getReader) {
        const reader = response.body.getReader(), chunks = [];
        let size = 0;
        try {
          while (true) {
            const part = await reader.read();
            if (part.done) break;
            size += part.value.byteLength;
            if (size > MAX_PAGE_BYTES) {
              await reader.cancel();
              throw new Error("source too large");
            }
            chunks.push(part.value);
          }
        } finally { reader.releaseLock(); }
        const decoder = new TextDecoder("utf-8", { fatal: true });
        page = chunks.map((chunk, index) => decoder.decode(chunk, { stream: index < chunks.length - 1 })).join("");
      } else {
        page = await response.text();
        if (page.length > MAX_PAGE_BYTES) throw new Error("source too large");
      }
      return playlistFromPage(page, descriptor);
    } finally { root.clearTimeout(timer); }
  }

  const api = { validDescriptor, validStream, playlistFromPage, resolve };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.AnimeAtomicsResolver = api;
})(typeof window === "undefined" ? globalThis : window);
