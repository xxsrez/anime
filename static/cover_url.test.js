const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync(require("node:path").join(__dirname, "app.js"), "utf8");
const match = source.match(/function displayCoverUrl\(url\) \{[\s\S]*?\n\}/);
assert.ok(match);
const displayCoverUrl = vm.runInNewContext(`(${match[0]})`);

test("AnimeGO covers use the site origin and unrelated URLs stay unchanged", () => {
  assert.equal(displayCoverUrl("https://img.cdngos.com/anime/65/659f8e0dae3dc844032465"),
    "/api/covers/anime/65/659f8e0dae3dc844032465");
  assert.equal(displayCoverUrl("https://img.cdngos.com/anime/5a/5a3063c1be23d"),
    "/api/covers/anime/5a/5a3063c1be23d");
  assert.equal(displayCoverUrl("https://img.cdngos.com.evil.test/anime/65/659f8e0dae3dc844032465"),
    "https://img.cdngos.com.evil.test/anime/65/659f8e0dae3dc844032465");
});
