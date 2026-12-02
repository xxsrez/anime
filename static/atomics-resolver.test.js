const assert = require("node:assert/strict");
const { test } = require("node:test");
const resolver = require("./atomics-resolver.js");

const descriptor = {
  embed_url: "https://api.atomics.ws/embed/kp/77?season=1&episode=2",
  season: 1, episode: "2", playlist_episode_id: 42,
};
const stream = "https://cdn.interkh.com/example/master.m3u8?signature=test";
const page = entries => `const player = {seasons: ${JSON.stringify([{ season: 1, episodes: entries }])}};`;
const valid = { id: 42, episode: "2", hls: stream, blocked: false };

test("the matching unblocked season and episode resolve without executing the page", () => {
  assert.equal(resolver.playlistFromPage(page([valid]), descriptor), stream);
  for (const entries of [[], [{ ...valid, id: 43 }], [{ ...valid, blocked: true }],
    [valid, { ...valid }], [valid, { ...valid, episode: "3" }]]) {
    assert.throws(() => resolver.playlistFromPage(page(entries), descriptor));
  }
  assert.throws(() => resolver.playlistFromPage(`${page([valid])} ${page([valid])}`, descriptor));
});

test("only the exact provider and its CDN are accepted", () => {
  for (const url of [
    "https://api.atomics.ws.evil.test/embed/kp/77?season=1&episode=2",
    "https://user@api.atomics.ws/embed/kp/77?season=1&episode=2",
    "https://api.atomics.ws:443/embed/kp/77?season=1&episode=2",
    "https://api.atomics.ws/embed/kp/77?season=1&episode=2&episode=3",
  ]) assert.equal(resolver.validDescriptor({ ...descriptor, embed_url: url }), false);
  for (const url of [
    "http://cdn.interkh.com/example/master.m3u8",
    "https://cdn.interkh.com.evil.test/example/master.m3u8",
    "https://user@cdn.interkh.com/example/master.m3u8",
    "https://cdn.interkh.com/example/other.m3u8",
  ]) assert.equal(resolver.validStream(url), false);
});

test("region errors and redirects fail without another route", async () => {
  let requests = 0;
  await assert.rejects(resolver.resolve(descriptor, async (_url, options) => {
    requests += 1;
    assert.equal(options.credentials, "omit");
    assert.equal(options.redirect, "error");
    return { ok: false, status: 410 };
  }));
  assert.equal(requests, 1);
});
