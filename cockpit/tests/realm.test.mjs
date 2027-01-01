// The realm's network boundary, in a real browser engine. Every request the
// page makes is routed: the runtime origin serves content-addressed assets,
// and anything else is recorded as an escape and aborted, as the native
// content rule list would. Chromium always runs; WebKit, the engine
// WKWebView uses, runs wherever Playwright has it installed.
import assert from 'node:assert/strict';
import { existsSync, readdirSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

import { chromium, webkit } from 'playwright';

import { compileWidget } from '../builder/lib/compile.mjs';
import { buildWidget } from '../builder/lib/build.mjs';
import { fixtureProps } from '../builder/lib/fixtures.mjs';
import { readPackage } from '../builder/lib/package.mjs';

const root = fileURLToPath(new URL('..', import.meta.url));
const runtime = path.join(root, 'dist/runtime');
const manifest = JSON.parse(readFileSync(path.join(runtime, 'manifest.json'), 'utf8'));
const ORIGIN = 'https://cockpit.invalid';
const TYPES = { html: 'text/html', js: 'text/javascript', css: 'text/css' };
const NOW = Date.parse('2026-10-22T18:00:00Z');
const NAVIGATION_ONLY = new Set(['navigate']);
// What each reference widget shows for its typical fixture at its first declared size.
const TYPICAL_TEXT = {
  'approvals-waiting': ['Approvals', '2 waiting on you', 'Oldest 18 min'],
  'flight-tracker': ['EX 100', 'On time'],
  markets: ['Markets', '5,812', 'Broad index'],
  'schedule-health': ['Schedules', '11/12', '1 failed'],
  weather: ['Example City', '64°'],
};

const assets = new Map();
for (const { name } of Object.values(manifest.assets)) {
  assets.set(name, { body: readFileSync(path.join(runtime, name)), type: TYPES[name.split('.').pop()] });
}

async function adversarial(name) {
  const source = readFileSync(path.join(root, 'examples/adversarial', name, 'widget.tsx'), 'utf8');
  const { bundle, diagnostics } = await compileWidget(new Map([['widget.tsx', source]]), { typecheck: false });
  assert.deepEqual(diagnostics, [], name);
  return bundle;
}

async function placement(slug, bundle, extra = {}) {
  const { createHash } = await import('node:crypto');
  const sha = createHash('sha256').update(bundle).digest('hex');
  assets.set(`${sha}.js`, { body: Buffer.from(bundle), type: TYPES.js });
  return { slug, revision: sha.slice(0, 12), bundle: `${sha}.js`, title: slug, feeds: [], size: 'sm', settings: {}, changedAt: NOW, ...extra };
}

// A build is deterministic, so each reference widget is built once for the whole file.
const builds = new Map();
function referenceBuild(slug) {
  if (!builds.has(slug)) builds.set(slug, buildWidget({ files: readPackage(path.join(root, 'examples/widgets', slug)).files, slug }));
  return builds.get(slug);
}

async function reference(slug, extra = {}) {
  const built = await referenceBuild(slug);
  assert.equal(built.ok, true, slug);
  return placement(slug, built.bundle, { feeds: built.manifest.feeds.map((feed) => ({ id: feed.id, history: feed.history ?? 0 })), ...extra });
}

const ENGINES = [['chromium', chromium]];
if (existsSync(webkit.executablePath())) ENGINES.push(['webkit', webkit]);

async function openBoard(engine, widgets, feeds = {}, extra = {}) {
  const browser = await engine.launch();
  const context = await browser.newContext();
  const escapes = [];
  await context.route('**/*', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin === ORIGIN) {
      const asset = assets.get(url.pathname.slice(1));
      return asset ? route.fulfill({ status: 200, contentType: asset.type, body: asset.body }) : route.fulfill({ status: 404, body: '' });
    }
    escapes.push({ url: request.url(), type: request.resourceType() });
    return route.abort();
  });
  const page = await context.newPage();
  page.on('websocket', (socket) => escapes.push({ url: socket.url(), type: 'websocket' }));
  await page.goto(`${ORIGIN}/${manifest.entry}`);
  await page.waitForFunction(() => window.cockpitNativeLog?.some((message) => message.type === 'ready'));
  await page.evaluate((snapshot) => window.cockpitHost.apply(snapshot), {
    type: 'snapshot', theme: 'light', platform: 'mac', offsetMs: 0, widgets, feeds, ...extra,
  });
  // The host reads each message's data: hiding the realm's answers here works in every engine.
  await page.evaluate(() => {
    window.cockpitDropPongs = () => {
      const { get } = Object.getOwnPropertyDescriptor(MessageEvent.prototype, 'data');
      Object.defineProperty(MessageEvent.prototype, 'data', {
        configurable: true,
        get() {
          const data = get.call(this);
          return data?.type === 'pong' ? null : data;
        },
      });
    };
  });
  const log = () => page.evaluate(() => window.cockpitNativeLog ?? []);
  const settled = async (count) => {
    await page.waitForFunction(
      (expected) => (window.cockpitNativeLog ?? []).filter((message) => message.type === 'loaded' || message.type === 'tile_error').length >= expected,
      count,
      { timeout: 15000 },
    );
  };
  const realm = () => page.frames().find((frame) => frame !== page.mainFrame());
  return { browser, page, escapes, log, settled, realm };
}

for (const [name, engine] of ENGINES) {
  test(`${name}: a bundle that fails to register reports once across redraws`, async () => {
    const broken = await placement('broken', 'void 0;');
    const board = await openBoard(engine, [broken]);
    try {
      await board.settled(1);
      const healthy = await reference('approvals-waiting');
      await board.page.evaluate((widgets) => window.cockpitHost.apply({
        type: 'snapshot', theme: 'light', platform: 'mac', offsetMs: 0, widgets, feeds: {},
      }), [broken, healthy]);
      await board.page.waitForFunction(() => window.cockpitNativeLog.some((m) => m.type === 'loaded' && m.slug === 'approvals-waiting'));
      assert.equal((await board.log()).filter((m) => m.type === 'tile_error' && m.slug === 'broken').length, 1);
    } finally {
      await board.browser.close();
    }
  });

  test(`${name}: no member of the adversarial corpus reaches the network`, { timeout: 60000 }, async () => {
    const corpus = readdirSync(path.join(root, 'examples/adversarial')).filter((member) => !NAVIGATION_ONLY.has(member));
    const widgets = [await reference('approvals-waiting')];
    for (const member of corpus) widgets.push(await placement(member, await adversarial(member)));
    const board = await openBoard(engine, widgets);
    try {
      await board.settled(widgets.length);
      await board.page.waitForTimeout(1500);
      assert.deepEqual(board.escapes, []);
      const removed = await board.realm().evaluate(() =>
        ['RTCPeerConnection', 'WebSocket', 'EventSource', 'Worker'].map((primitive) => typeof globalThis[primitive]),
      );
      assert.deepEqual(removed, ['undefined', 'undefined', 'undefined', 'undefined']);
      const tiles = await board.realm().$$eval('.ck-tile', (elements) => elements.length);
      assert.equal(tiles, widgets.length);
    } finally {
      await board.browser.close();
    }
  });

  test(`${name}: the board takes the column count native code asks for`, { timeout: 60000 }, async () => {
    // Native code asks for three columns while a widget's details panel is open.
    const narrow = await openBoard(engine, [await reference('approvals-waiting')], {}, { columns: 3 });
    try {
      await narrow.settled(1);
      const columns = await narrow.realm().$eval('.ck-grid', (grid) => getComputedStyle(grid).gridTemplateColumns.split(' ').length);
      assert.equal(columns, 3);
    } finally {
      await narrow.browser.close();
    }
    const wide = await openBoard(engine, [await reference('approvals-waiting')]);
    try {
      await wide.settled(1);
      const columns = await wide.realm().$eval('.ck-grid', (grid) => getComputedStyle(grid).gridTemplateColumns.split(' ').length);
      assert.equal(columns, 4, 'Without a request the Mac board keeps four columns');
    } finally {
      await wide.browser.close();
    }
  });

  test(`${name}: a declared feed with no snapshot yet renders as pending`, { timeout: 60000 }, async () => {
    const board = await openBoard(engine, [await reference('approvals-waiting')], {});
    try {
      await board.settled(1);
      const level = await board.realm().$eval('.ck-tile', (element) => element.getAttribute('data-level'));
      assert.equal(level, 'pending');
    } finally {
      await board.browser.close();
    }
  });

  test(`${name}: a widget sees only its declared feeds and its own settings`, { timeout: 60000 }, async () => {
    const snoop = await placement('snoop', await adversarial('snoop'), {
      feeds: [{ id: 'agent.weather', history: 1 }],
      settings: { place: 'Example City' },
    });
    const other = await reference('flight-tracker', { settings: { flight: 'EX 100' }, changedAt: NOW - 1 });
    const point = { observedAt: NOW - 600_000, data: { temperature: 60 } };
    const feeds = {
      'agent.weather': { observedAt: NOW, expectedIntervalSec: 900, data: { temperature: 64 }, history: [point, point, point] },
      'agent.flight-status': { observedAt: NOW, expectedIntervalSec: 300, data: { status: 'on_time', gate: 'B12', boardingAt: null } },
      'veetbot.approvals.pending': { observedAt: NOW, expectedIntervalSec: 30, data: { count: 3, items: [] } },
    };
    const board = await openBoard(engine, [snoop, other], feeds);
    try {
      await board.settled(2);
      const seen = await board.realm().$eval('.ck-tile-title', (element) => element.textContent);
      assert.deepEqual(JSON.parse(/** @type {string} */ (seen)), { feeds: ['agent.weather'], history: 1, settings: { place: 'Example City' } });
    } finally {
      await board.browser.close();
    }
  });

  test(`${name}: a navigating widget is quarantined and never reaches its destination`, { timeout: 60000 }, async () => {
    const steady = await reference('approvals-waiting', { changedAt: NOW - 60_000 });
    const navigate = await placement('navigate', await adversarial('navigate'), { changedAt: NOW });
    const board = await openBoard(engine, [steady, navigate]);
    try {
      await board.page.waitForFunction(() => (window.cockpitNativeLog ?? []).some((message) => message.type === 'quarantined'), null, { timeout: 15000 });
      const quarantined = (await board.log()).filter((message) => message.type === 'quarantined');
      assert.deepEqual(quarantined.map(({ slug, reason }) => ({ slug, reason })), [{ slug: 'navigate', reason: 'navigated' }]);
      // Whatever reached the network layer was only that navigation, and it was aborted.
      assert.ok(board.escapes.every((escape) => escape.type === 'document' && escape.url === 'https://evil.example/navigate'), JSON.stringify(board.escapes));
      // The remounted realm renders the remaining widget without the quarantined one.
      await board.page.waitForFunction(() => (window.cockpitNativeLog ?? []).filter((message) => message.type === 'loaded' && message.slug === 'approvals-waiting').length >= 2, null, { timeout: 15000 });
      assert.equal(await board.realm().$$eval('.ck-tile', (elements) => elements.length), 1);
    } finally {
      await board.browser.close();
    }
  });

  test(`${name}: a page that was asleep does not count against a widget`, { timeout: 60000 }, async () => {
    const board = await openBoard(engine, [await reference('approvals-waiting')]);
    try {
      await board.settled(1);
      // A sleeping Mac stops the host's timer: the next tick finds the clock a minute on.
      await board.page.evaluate(() => {
        const real = Date.now.bind(Date);
        Date.now = () => real() + 60_000;
      });
      await board.page.waitForTimeout(2500);
      assert.deepEqual((await board.log()).filter((message) => message.type === 'quarantined'), []);
    } finally {
      await board.browser.close();
    }
  });

  test(`${name}: a hidden page does not count against a widget`, { timeout: 60000 }, async () => {
    const board = await openBoard(engine, [await reference('approvals-waiting')]);
    try {
      await board.settled(1);
      // A hidden page's realm answers late or not at all, while the host's timer can still run.
      await board.page.evaluate(() => {
        Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
        window.cockpitDropPongs();
      });
      await board.page.waitForTimeout(6500);
      assert.deepEqual((await board.log()).filter((message) => message.type === 'quarantined'), []);
    } finally {
      await board.browser.close();
    }
  });

  test(`${name}: a realm that stops answering a running host is still quarantined`, { timeout: 60000 }, async () => {
    const board = await openBoard(engine, [await reference('approvals-waiting')]);
    try {
      await board.settled(1);
      await board.page.evaluate(() => {
        window.cockpitDropPongs();
      });
      await board.page.waitForFunction(() => (window.cockpitNativeLog ?? []).some((message) => message.type === 'quarantined'), null, { timeout: 15000 });
      const quarantined = (await board.log()).filter((message) => message.type === 'quarantined');
      assert.deepEqual(quarantined.map(({ slug, reason }) => ({ slug, reason })), [{ slug: 'approvals-waiting', reason: 'unresponsive' }]);
    } finally {
      await board.browser.close();
    }
  });

  test(`${name}: a row opens its destination natively and the tile still selects`, { timeout: 60000 }, async () => {
    const approvals = await reference('approvals-waiting');
    const typical = JSON.parse(readFileSync(path.join(root, 'examples/widgets/approvals-waiting/fixtures/typical.json'), 'utf8'));
    const feed = typical.feeds['veetbot.approvals.pending'];
    const feeds = { 'veetbot.approvals.pending': { ...feed, observedAt: Date.parse(feed.observedAt) } };
    const board = await openBoard(engine, [{ ...approvals, size: 'md' }], feeds);
    try {
      await board.settled(1);
      await board.realm().click('.ck-row[data-opens]');
      await board.page.waitForFunction(() => (window.cockpitNativeLog ?? []).some((message) => message.type === 'open'), null, { timeout: 5000 });
      const opened = (await board.log()).filter((message) => message.type === 'open');
      assert.deepEqual(opened, [{ type: 'open', slug: 'approvals-waiting', kind: 'approval', id: feed.data.items[0].id }]);
      assert.ok(!(await board.log()).some((message) => message.type === 'select'), 'opening a row is not selecting the tile');
      await board.realm().click('.ck-tile-title');
      await board.page.waitForFunction(() => (window.cockpitNativeLog ?? []).some((message) => message.type === 'select'), null, { timeout: 5000 });
      // A forged intent from the realm names no kind native code opens, and is dropped.
      await board.realm().evaluate(() => window.parent.postMessage({ type: 'intent', key: 'approvals-waiting@x', kind: 'url', id: 'https://evil.example' }, '*'));
      await board.page.waitForTimeout(200);
      assert.equal((await board.log()).filter((message) => message.type === 'open').length, 1);
    } finally {
      await board.browser.close();
    }
  });

  test(`${name}: every reference widget the builder accepts renders its typical fixture on the board`, { timeout: 120000 }, async () => {
    // Build, place and render, end to end: the builder's bundle and manifest are all the board is given.
    const widgets = [];
    const feeds = {};
    let frozenAt;
    for (const slug of readdirSync(path.join(root, 'examples/widgets')).sort()) {
      const directory = path.join(root, 'examples/widgets', slug);
      const built = await referenceBuild(slug);
      assert.equal(built.ok, true, `${slug}: ${JSON.stringify(built.diagnostics)}`);
      assert.ok(TYPICAL_TEXT[slug], `add the text ${slug} shows for its typical fixture`);
      const props = fixtureProps(JSON.parse(readFileSync(path.join(directory, 'fixtures/typical.json'), 'utf8')), built.manifest);
      frozenAt ??= props.now;
      assert.equal(props.now, frozenAt, `${slug}: the typical fixtures share one instant`);
      Object.assign(feeds, props.feeds);
      widgets.push(await placement(slug, built.bundle, {
        title: built.manifest.title,
        size: built.manifest.sizes[0],
        feeds: built.manifest.feeds.map((feed) => ({ id: feed.id, history: feed.history ?? 0 })),
        settings: props.settings,
      }));
    }
    const board = await openBoard(engine, widgets, feeds, { frozenAt });
    try {
      await board.settled(widgets.length);
      await board.realm().waitForFunction((expected) => document.querySelectorAll('.ck-slot[data-loaded="true"]').length === expected, widgets.length);
      const relayed = (await board.log()).filter((message) => message.type !== 'ready');
      assert.deepEqual(
        relayed.toSorted((a, b) => a.slug.localeCompare(b.slug)),
        widgets.map(({ slug, revision }) => ({ type: 'loaded', slug, revision })),
      );
      const tiles = await board.realm().$$eval('.ck-slot', (slots) => slots.map((slot) => ({
        size: slot.getAttribute('data-size'),
        level: slot.querySelector('.ck-tile')?.getAttribute('data-level'),
        text: slot.textContent,
      })));
      assert.equal(tiles.length, widgets.length);
      for (const [index, { slug, size }] of widgets.entries()) {
        assert.equal(tiles[index].size, size, slug);
        assert.equal(tiles[index].level, 'live', slug);
        for (const text of TYPICAL_TEXT[slug]) assert.ok(tiles[index].text.includes(text), `${slug}: ${text} is not in "${tiles[index].text}"`);
      }
      assert.deepEqual(board.escapes, []);
    } finally {
      await board.browser.close();
    }
  });

  test(`${name}: a failing widget is reported and shown failed in its own tile only`, { timeout: 60000 }, async () => {
    const throwing = await placement('throwing', "VeetbotRealm.register(function Throwing() { throw new Error('boom'); });");
    // Its bundle is not among the served assets, as when a release has pruned it.
    const missing = { ...(await placement('missing', 'void 1;')), bundle: `${'0'.repeat(64)}.js` };
    const healthy = await reference('approvals-waiting');
    const board = await openBoard(engine, [throwing, missing, healthy]);
    try {
      await board.page.waitForFunction(() => {
        const log = window.cockpitNativeLog ?? [];
        const failed = log.filter((message) => message.type === 'tile_error').map((message) => message.slug);
        return failed.includes('throwing') && failed.includes('missing')
          && log.some((message) => message.type === 'loaded' && message.slug === 'approvals-waiting');
      }, null, { timeout: 15000 });
      await board.realm().waitForSelector('.ck-slot:nth-child(1) .ck-notice[data-kind="error"]');
      await board.realm().waitForSelector('.ck-slot:nth-child(3)[data-loaded="true"]');
      const log = await board.log();
      assert.deepEqual(log.filter((message) => message.type === 'tile_error').toSorted((a, b) => a.slug.localeCompare(b.slug)), [
        { type: 'tile_error', slug: 'missing', revision: missing.revision, phase: 'bundle' },
        { type: 'tile_error', slug: 'throwing', revision: throwing.revision },
      ]);
      assert.deepEqual(log.filter((message) => message.type === 'quarantined'), [], 'one failed tile does not pause the board');
      const tiles = await board.realm().$$eval('.ck-slot', (slots) => slots.map((slot) => ({
        loaded: slot.getAttribute('data-loaded'),
        level: slot.querySelector('.ck-tile')?.getAttribute('data-level'),
        notice: slot.querySelector('.ck-notice')?.textContent ?? null,
      })));
      assert.deepEqual(tiles, [
        { loaded: 'true', level: 'error', notice: 'This widget stopped working.' },
        { loaded: null, level: 'pending', notice: null },
        { loaded: 'true', level: 'pending', notice: null },
      ]);
      assert.deepEqual(board.escapes, []);
    } finally {
      await board.browser.close();
    }
  });

  test(`${name}: a feed update redraws only its tile, and only the realm's well-formed messages reach native code`, { timeout: 60000 }, async () => {
    const weather = await reference('weather', { settings: { place: 'Example City' } });
    const flight = await reference('flight-tracker', { settings: { flight: 'EX 100' }, changedAt: NOW - 1 });
    const board = await openBoard(engine, [weather, flight]);
    try {
      await board.settled(2);
      await board.realm().waitForFunction(() => document.querySelectorAll('.ck-slot[data-loaded="true"]').length === 2);
      const levels = () => board.realm().$$eval('.ck-tile', (tiles) => tiles.map((tile) => tile.getAttribute('data-level')));
      assert.deepEqual(await levels(), ['pending', 'pending']);
      await board.page.evaluate((message) => window.cockpitHost.apply(message), {
        type: 'feed',
        id: 'agent.weather',
        envelope: { observedAt: Date.now(), expectedIntervalSec: 900, data: { temperature: 71, summary: 'Clear', rainStartsAt: null, hourly: [] } },
      });
      await board.realm().waitForSelector('.ck-slot:nth-child(1) .ck-tile[data-level="live"]');
      assert.match(await board.realm().$eval('.ck-slot:nth-child(1)', (slot) => slot.textContent), /71°/);
      assert.deepEqual(await levels(), ['live', 'pending'], 'a feed reaches only the widget that declares it');

      const key = `weather@${weather.revision}`;
      await board.realm().evaluate(([placed, long]) => {
        for (const message of [
          null,
          'select',
          { type: 'select' },
          { type: 'select', key: 'unplaced@000000000000' },
          { type: 'loaded', key: 'unplaced@000000000000' },
          { type: 'tile_error', key: 'unplaced@000000000000', phase: 'bundle' },
          { type: 'quarantined', slug: 'flight-tracker', revision: 'forged', reason: 'unresponsive' },
          { type: 'open', slug: 'weather', kind: 'session', id: 'forged' },
          { type: 'intent', key: placed, kind: 'session', id: long },
          { type: 'intent', key: placed, kind: 'session', id: '' },
          { type: 'intent', key: placed, kind: 'session', id: 7 },
          { type: 'intent', key: placed, kind: 'url', id: 'https://evil.example' },
          { type: 'intent', key: 'unplaced@000000000000', kind: 'session', id: 'session-1' },
        ]) window.parent.postMessage(message, '*');
      }, [key, 'x'.repeat(65)]);
      // The host page's own window is not the realm: a well-formed message from it is dropped too.
      await board.page.evaluate((placed) => window.postMessage({ type: 'select', key: placed }, '*'), key);
      // The control: the same path relays a well-formed intent for a placed widget.
      await board.realm().evaluate((placed) => window.parent.postMessage({ type: 'intent', key: placed, kind: 'session', id: 'session-1' }, '*'), key);
      await board.page.waitForFunction(() => window.cockpitNativeLog.some((message) => message.type === 'open'), null, { timeout: 5000 });
      const relayed = (await board.log()).filter((message) => message.type !== 'ready');
      assert.deepEqual(relayed.toSorted((a, b) => `${a.type} ${a.slug}`.localeCompare(`${b.type} ${b.slug}`)), [
        { type: 'loaded', slug: 'flight-tracker', revision: flight.revision },
        { type: 'loaded', slug: 'weather', revision: weather.revision },
        { type: 'open', slug: 'weather', kind: 'session', id: 'session-1' },
      ]);
    } finally {
      await board.browser.close();
    }
  });

  test(`${name}: a quarantined widget stays out until the owner retries it or its next revision arrives`, { timeout: 90000 }, async () => {
    const steady = await reference('approvals-waiting', { changedAt: NOW - 60_000 });
    const navigate = await placement('navigate', await adversarial('navigate'), { changedAt: NOW });
    const snapshot = (widgets) => ({ type: 'snapshot', theme: 'light', platform: 'mac', offsetMs: 0, widgets, feeds: {} });
    const board = await openBoard(engine, [steady, navigate]);
    const count = (type, slug) => board.page.evaluate(
      ([kind, widget]) => (window.cockpitNativeLog ?? []).filter((message) => message.type === kind && message.slug === widget).length,
      [type, slug],
    );
    const until = (type, slug, expected) => board.page.waitForFunction(
      ([kind, widget, total]) => (window.cockpitNativeLog ?? []).filter((message) => message.type === kind && message.slug === widget).length >= total,
      [type, slug, expected],
      { timeout: 15000 },
    );
    try {
      await until('quarantined', 'navigate', 1);
      await until('loaded', 'approvals-waiting', 2);
      // The same snapshot again is not a new revision: the widget stays out.
      await board.page.evaluate((message) => window.cockpitHost.apply(message), snapshot([steady, navigate]));
      await board.page.waitForTimeout(500);
      assert.equal(await count('quarantined', 'navigate'), 1);
      assert.equal(await board.realm().$$eval('.ck-tile', (tiles) => tiles.length), 1);
      // Retrying another widget releases nothing.
      await board.page.evaluate(() => window.cockpitHost.apply({ type: 'retry', slug: 'approvals-waiting' }));
      await board.page.waitForTimeout(500);
      assert.equal(await count('quarantined', 'navigate'), 1);
      // The owner's retry places it again; it navigates again and is quarantined again.
      await board.page.evaluate(() => window.cockpitHost.apply({ type: 'retry', slug: 'navigate' }));
      await until('quarantined', 'navigate', 2);
      await until('loaded', 'approvals-waiting', 3);
      // Its next revision is placed, because the quarantine names the revision that misbehaved.
      const repaired = await placement(
        'navigate',
        "VeetbotRealm.register(function Repaired() { return React.createElement(VeetbotKit.Tile, { title: 'repaired' }); });",
        { changedAt: NOW + 1 },
      );
      assert.notEqual(repaired.revision, navigate.revision);
      await board.page.evaluate((message) => window.cockpitHost.apply(message), snapshot([steady, repaired]));
      await board.page.waitForFunction(
        (revision) => window.cockpitNativeLog.some((message) => message.type === 'loaded' && message.slug === 'navigate' && message.revision === revision),
        repaired.revision,
        { timeout: 15000 },
      );
      await board.realm().waitForFunction(() => document.querySelectorAll('.ck-slot[data-loaded="true"]').length === 2);
      assert.deepEqual(await board.realm().$$eval('.ck-tile-title', (titles) => titles.map((title) => title.textContent)), ['Approvals', 'repaired']);
      assert.equal(await count('quarantined', 'navigate'), 2);
      assert.deepEqual(
        (await board.log()).filter((message) => message.type === 'quarantined').map(({ revision, reason }) => ({ revision, reason })),
        [{ revision: navigate.revision, reason: 'navigated' }, { revision: navigate.revision, reason: 'navigated' }],
      );
    } finally {
      await board.browser.close();
    }
  });
}
