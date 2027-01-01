// Widget code is agent-authored and untrusted. Whatever it throws, and however
// it throws it, the render check must answer with a diagnostic the author can
// act on, never with a builder that dies (docs/plan/cockpit.md, the build,
// step 6: a throw rejects the revision).
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

import { buildWidget } from '../builder/lib/build.mjs';
import { readPackage } from '../builder/lib/package.mjs';

const root = fileURLToPath(new URL('..', import.meta.url));
// These worker runs execute only repository-controlled widget fixtures.
const worker = path.join(root, 'builder/worker.mjs');

function flightTracker(edit) {
  const files = readPackage(path.join(root, 'examples/widgets/flight-tracker')).files;
  const source = /** @type {string} */ (files.get('widget.tsx'));
  const edited = edit(source);
  assert.notEqual(edited, source, 'the edit must change the reference widget');
  files.set('widget.tsx', edited);
  return files;
}

const inRender = (statement) => (source) => source.replace('const flight =', `${statement}\n  const flight =`);
const atLoad = (statement) => (source) => `${source}\n${statement}\n`;

test('a render that throws something other than an error is a render.throws diagnostic', async () => {
  const cases = [
    ['null', /null/],
    ['undefined', /undefined/],
    ["'no departure yet'", /no departure yet/],
    ['Object.create(null)', /cannot be described/],
  ];
  for (const [thrown, described] of cases) {
    const files = flightTracker(inRender(`if (!feed?.data) throw ${thrown};`));
    const result = await buildWidget({ files, slug: 'flight-tracker' });
    assert.equal(result.ok, false, thrown);
    assert.equal(result.bundle, undefined, thrown);
    assert.ok(result.diagnostics.length > 0, thrown);
    for (const diagnostic of result.diagnostics) {
      assert.equal(diagnostic.rule, 'render.throws', thrown);
      assert.equal(diagnostic.file, 'fixtures/empty.json', thrown);
      assert.match(diagnostic.message, described, thrown);
    }
  }
});

test('an error keeps its own message in the diagnostic', async () => {
  const files = flightTracker(inRender("if (!feed?.data) throw new Error('missing feed');"));
  const result = await buildWidget({ files, slug: 'flight-tracker' });
  assert.equal(result.ok, false);
  assert.ok(result.diagnostics.every((diagnostic) => diagnostic.rule === 'render.throws'));
  assert.ok(result.diagnostics.every((diagnostic) => /^\w+: missing feed$/.test(diagnostic.message)), JSON.stringify(result.diagnostics));
});

test('a bundle that throws a non-error while loading is a render.load diagnostic', async () => {
  for (const [thrown, described] of [['null', /null/], ['Object.create(null)', /cannot be described/]]) {
    const files = flightTracker(atLoad(`if (Date.now() > 0) throw ${thrown};`));
    const result = await buildWidget({ files, slug: 'flight-tracker' });
    assert.equal(result.ok, false, thrown);
    assert.deepEqual(result.diagnostics.map((diagnostic) => diagnostic.rule), ['render.load'], thrown);
    assert.match(result.diagnostics[0].message, described, thrown);
  }
});

// Run through the worker: an unhandled rejection is a property of the process.
function work(files) {
  const input = JSON.stringify({ files: Object.fromEntries(files), screen: {} });
  const run = spawnSync(process.execPath, [worker, 'build', '--stdin', 'flight-tracker'], { encoding: 'utf8', input });
  return { run, report: run.stdout ? JSON.parse(run.stdout) : undefined };
}

test('a promise the widget leaves rejected is a diagnostic, not a dead builder', () => {
  const statement = "void Promise.reject(new Error('departure board unavailable'));";
  for (const [where, edit] of [['while rendering', inRender(statement)], ['while loading', atLoad(statement)]]) {
    const { run, report } = work(flightTracker(edit));
    assert.equal(run.status, 1, `${where}: ${run.stderr}`);
    assert.equal(run.stderr, '', where);
    assert.equal(report?.ok, false, where);
    assert.equal(report.slug, 'flight-tracker', where);
    assert.deepEqual(report.diagnostics.map((diagnostic) => diagnostic.rule), ['render.rejection'], where);
    assert.equal(report.diagnostics[0].file, 'widget.tsx', where);
    assert.match(report.diagnostics[0].message, /departure board unavailable/, where);
  }
});

test('a rejection the widget handles itself does not reject the revision', () => {
  const { run, report } = work(flightTracker(inRender("void Promise.reject(new Error('handled')).catch(() => undefined);")));
  assert.equal(run.status, 0, run.stderr);
  assert.equal(report?.ok, true);
});
