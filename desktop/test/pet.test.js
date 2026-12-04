const assert = require("node:assert/strict");
const fs = require("node:fs");
const { test } = require("node:test");
const vm = require("node:vm");

const pet = fs.readFileSync(require("node:path").join(__dirname, "../ui/pet.js"), "utf8");

for (const [source, name, message] of [
  ["claude_code", "Claude", "Claude가 일을 마쳤어요"],
  ["codex", "Codex", "Codex가 일을 마쳤어요"],
  ["", "", "작업이 끝났어요"],
]) {
  test(`cloud announces a completed ${name || "unidentified"} session without an app link`, async () => {
    const notifications = [], lines = [];
    const session = { session: "session:test", title: "Example run", host: "worker", source, app_url: "" };
    let state = "working";
    const context = vm.createContext({
      window: { __TAURI__: {
        core: { invoke: async (command, payload) => {
          if (command === "status") return { waiting: [], sessions: [{ ...session, state, background: true }], working: 1 };
          assert.equal(command, "notify");
          notifications.push(payload);
        } },
        window: { getCurrentWindow: () => ({ outerPosition: () => new Promise(() => {}) }) },
      } },
      document: { getElementById: () => ({
        addEventListener() {},
        getContext: () => ({
          scale() {}, beginPath() {}, roundRect() {}, fill() {}, stroke() {},
          measureText: (text) => ({ width: text.length }), fillText: (text) => lines.push(text),
        }),
      }) },
      performance,
    });
    vm.runInContext(pet, context);
    await vm.runInContext("poll()", context);
    state = "ended";
    await vm.runInContext("poll()", context);
    await vm.runInContext("poll()", context);
    vm.runInContext("drawBubble()", context);

    assert.deepEqual(lines, ["✓ worker · Example run", message, "눌러서 thync 열기"]);
    assert.equal(notifications.length, 1);
    assert.equal(notifications[0].title, `thync · ${message}`);
    assert.equal(notifications[0].body, "worker · Example run");
  });
}

test("selecting a raster saves its resized copy, preserves it on invalid input, and can restore the cloud", async () => {
  const elements = new Map();
  const events = new Map();
  const storage = new Map();
  const png = "data:image/png;base64,example";
  let drawnSize;
  let imageCopies = 0;
  let closedBitmaps = 0;
  const window = {
    outerPosition: () => new Promise(() => {}),
    listen: (name, callback) => events.set(name, callback),
  };
  const context = vm.createContext({
    window: { __TAURI__: { core: {}, window: { getCurrentWindow: () => window } } },
    document: {
      getElementById(id) {
        if (!elements.has(id)) elements.set(id, {
          addEventListener: (name, callback) => events.set(`${id}:${name}`, callback),
          getContext: () => ({ scale() {} }),
          textContent: "Choose an image",
          showModal() { this.open = true; },
          close() { this.open = false; },
        });
        return elements.get(id);
      },
      createElement(tag) {
        assert.equal(tag, "canvas");
        return {
          getContext: () => ({ drawImage: (_bitmap, _x, _y, width, height) => { drawnSize = [width, height]; } }),
          toDataURL: () => png,
        };
      },
    },
    Image: class { async decode() { assert.equal(this.src, png); imageCopies++; } },
    createImageBitmap: async () => ({ width: 600, height: 300, close: () => { closedBitmaps++; } }),
    localStorage: {
      getItem: (key) => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: (key) => storage.delete(key),
    },
    performance,
  });
  vm.runInContext(pet, context);
  vm.runInContext("setupAppearance()", context);
  await new Promise(setImmediate);

  const dialog = elements.get("pet-appearance");
  const file = elements.get("pet-image-file");
  const select = events.get("pet-image-file:change");
  events.get("choose-pet-image")();
  assert.equal(dialog.open, true);
  file.files = [{ type: "image/jpeg", size: 1000 }];
  await select();
  assert.deepEqual(drawnSize, [140, 70]);
  assert.equal(closedBitmaps, 1);
  assert.equal(storage.get("thync.pet-image"), png);
  assert.equal(dialog.open, false);

  let contextMenuPrevented = false;
  events.get("pet:contextmenu")({ preventDefault: () => { contextMenuPrevented = true; } });
  assert.equal(contextMenuPrevented, true);
  for (const rejected of [{ type: "image/svg+xml", size: 1000 }, { type: "image/png", size: 10_000_001 }]) {
    file.files = [rejected];
    await select();
    assert.equal(storage.get("thync.pet-image"), png);
    assert.equal(dialog.open, true);
    assert.match(elements.get("pet-image-status").textContent, /10MB/);
  }

  vm.runInContext("petImage = null; setupAppearance()", context);
  await new Promise(setImmediate);
  assert.equal(vm.runInContext("petImage.src", context), png);
  assert.equal(imageCopies, 2);
  events.get("pet-image-reset:click")();
  assert.equal(storage.has("thync.pet-image"), false);
  assert.equal(vm.runInContext("petImage", context), null);
  assert.equal(dialog.open, false);
});
