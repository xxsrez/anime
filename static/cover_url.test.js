const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync(require("node:path").join(__dirname, "app.js"), "utf8");
const match = source.match(/function displayCoverUrl\(url\) \{[\s\S]*?\n\}/);
assert.ok(match);
const displayCoverUrl = vm.runInNewContext(`(${match[0]})`);

test("external image URLs use the site origin and insecure URLs are rejected", () => {
  assert.equal(displayCoverUrl("https://img.cdngos.com/anime/65/659f8e0dae3dc844032465"),
    "/api/covers/proxy?url=https%3A%2F%2Fimg.cdngos.com%2Fanime%2F65%2F659f8e0dae3dc844032465");
  assert.equal(displayCoverUrl("https://img.cdngos.com/anime/5a/5a3063c1be23d"),
    "/api/covers/proxy?url=https%3A%2F%2Fimg.cdngos.com%2Fanime%2F5a%2F5a3063c1be23d");
  assert.equal(displayCoverUrl("https://shikimori.io/poster.jpg"),
    "/api/covers/proxy?url=https%3A%2F%2Fshikimori.io%2Fposter.jpg");
  assert.equal(displayCoverUrl("http://example.test/poster.jpg"), "");
  assert.equal(displayCoverUrl("//example.test/poster.jpg"), "");
});
