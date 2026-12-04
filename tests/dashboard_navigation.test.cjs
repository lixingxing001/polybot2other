const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const assert = require("node:assert/strict");
const test = require("node:test");
const vm = require("node:vm");

const dir = join(__dirname, "../src/polybot2other/static");
const html = readFileSync(join(dir, "index.html"), "utf8");
const app = readFileSync(join(dir, "app.js"), "utf8");
const retired = ["tail", "split", "james", "twap", "bands"];
const visible = ["bot", "copy", "kelly", "status"];

test("dashboard renders only the retained navigation and loads its assets", () => {
  const buttons = [...html.matchAll(/<button id="nav-([^"]+)" class="([^"]+)"/g)];
  assert.deepEqual(buttons.filter(m => !m[2].includes("retired-feature")).map(m => m[1]), visible);
  for (const key of visible) assert.ok(html.includes('data-page="' + key + '"'));
  for (const key of retired) assert.ok(!html.includes('id="' + key + '-page"'));
  assert.doesNotMatch(html, /(?:src|href)="\/static\/(?:tail-|split-tab|james-tab|twap-tab|bands-tab)/);
  assert.doesNotMatch(html, /btc-band-report-(?:begin|end)/);
});

test("old bookmarks return to BTC while supported deep links stay on their page", () => {
  const keys = app.match(/^const APP_PAGE_KEYS = .*?;$/m)[0];
  const locationRouting = app.slice(app.indexOf("function normalizeAppPage("), app.indexOf("function setActiveAppPage("));
  for (const key of [...retired, ...visible]) {
    const changes = [];
    const window = {location: {hash: "#" + key}, history: {replaceState(_s, _t, url) {changes.push(url);}}};
    assert.equal(vm.runInNewContext(keys + "\n" + locationRouting + "\nlocationAppPage()", {window}),
      visible.includes(key) ? key : "bot");
    assert.deepEqual(changes, visible.includes(key) ? [] : ["#bot"]);
  }
});

test("non-BTC pages update shared runtime controls without rendering hidden BTC tables", () => {
  const rendering = app.slice(app.indexOf("function renderAllNow("), app.indexOf("function scopedOpenRows("));
  const snapshot = {runtime: {sequence: 31}};
  for (const page of ["copy", "kelly", "status"]) {
    const updates = [];
    const context = {activeAppPage: page, snapshot, renderRuntime: (runtime) => updates.push(runtime)};
    vm.runInNewContext(rendering + "\nrenderAllNow(snapshot)", context);
    assert.deepEqual(updates, [snapshot.runtime]);
  }
});
