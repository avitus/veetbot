// The public launcher's sandbox contract, and the command line it shares with
// the sandbox worker (docs/plan/cockpit.md, "Validation, the privacy screen and
// the build"). Docker is a stub on PATH and no browser starts: the worker cases
// run only repository-controlled fixtures and stop before any preview.
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { cpSync, existsSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

import { readPackage } from '../builder/lib/package.mjs';

const root = fileURLToPath(new URL('..', import.meta.url));
const weather = path.join(root, 'examples/widgets/weather');
const cli = path.join(root, 'builder/cli.mjs');
const worker = path.join(root, 'builder/worker.mjs');
const files = Object.fromEntries(readPackage(weather).files);
const BUNDLE = 'bundle';
const DIGEST = createHash('sha256').update(BUNDLE).digest('hex');
const BUILT = { ok: true, slug: 'weather', diagnostics: [], bundle: BUNDLE, sha256: DIGEST };
const REJECTED = { ok: false, slug: 'weather', diagnostics: [{ rule: 'lint.banned', file: 'widget.tsx', message: 'fetch is not allowed' }] };

/** A directory whose `docker` answers a `run` with one scripted exit status and output. */
function sandbox(t, { status, stdout }) {
  const work = mkdtempSync(path.join(tmpdir(), 'cockpit-launcher-'));
  t.after(() => rmSync(work, { recursive: true, force: true }));
  const calls = path.join(work, 'calls.jsonl');
  // .cjs keeps the stub independent of any package type above the temporary directory.
  writeFileSync(path.join(work, 'docker.cjs'), `const fs = require('node:fs');
const args = process.argv.slice(2);
fs.appendFileSync(${JSON.stringify(calls)}, JSON.stringify(args) + '\\n');
if (args[0] !== 'run') process.exit(0);
fs.readFileSync(0);
process.stdout.write(${JSON.stringify(stdout)});
process.exit(${JSON.stringify(status)});
`);
  writeFileSync(path.join(work, 'docker'), `#!/bin/sh\nexec '${process.execPath}' '${path.join(work, 'docker.cjs')}' "$@"\n`, { mode: 0o700 });
  const out = path.join(work, 'out');
  return {
    out,
    calls: () => readFileSync(calls, 'utf8').trim().split('\n').map((line) => JSON.parse(line)),
    launch: (environment = {}) => spawnSync(process.execPath, [cli, 'build', '--stdin', 'weather', '--out', out], {
      encoding: 'utf8', env: { ...process.env, ...environment, PATH: work }, input: JSON.stringify({ files, screen: {} }),
    }),
  };
}

function valueOf(args, flag) {
  const index = args.indexOf(flag);
  assert.notEqual(index, -1, `${flag} is missing`);
  return args[index + 1];
}

test('the launcher starts the build unprivileged, bounded, and with an empty environment', (t) => {
  const box = sandbox(t, { status: 0, stdout: JSON.stringify(BUILT) });
  const run = box.launch({ COCKPIT_TEST_HOST_VALUE: 'host-only-value' });
  assert.equal(run.status, 0, run.stderr);
  const [args] = box.calls();
  assert.equal(args[0], 'run');
  assert.ok(args.includes('--rm'));
  assert.ok(args.includes('--pull=never'), 'the image is never fetched at build time');
  assert.equal(valueOf(args, '--user'), '65534:65534');
  assert.equal(valueOf(args, '--cap-drop'), 'ALL');
  assert.equal(valueOf(args, '--security-opt'), 'no-new-privileges');
  for (const limit of ['--pids-limit', '--memory', '--cpus']) assert.match(valueOf(args, limit), /^\d/, limit);
  const temporary = valueOf(args, '--tmpfs');
  assert.match(temporary, /^\/tmp:/);
  assert.match(temporary, /\bnoexec\b/);
  assert.match(temporary, /\bsize=\d+/);
  for (const forbidden of ['--privileged', '--env', '-e', '--env-file', '-v', '--volume', '--mount', '--cap-add', '--device']) {
    assert.ok(!args.includes(forbidden), forbidden);
  }
  // `env -i` is the entry point, so the worker starts with only the PATH named here.
  const image = args.indexOf(valueOf(args, '--entrypoint')) + 1;
  assert.equal(valueOf(args, '--entrypoint'), '/usr/bin/env');
  assert.match(args[image], /^veetbot-cockpit-builder:/);
  assert.equal(args[image + 1], '-i');
  assert.ok(!JSON.stringify(args).includes('host-only-value'));
  // A wall-clock limit inside the sandbox ends a build that never returns.
  const timeout = args.indexOf('/usr/bin/timeout');
  assert.notEqual(timeout, -1);
  assert.match(args[timeout + 1], /^--kill-after=\d+s$/);
  assert.match(args[timeout + 2], /^\d+s$/);
  // The slug follows `--`, so a hostile slug is never read as an option.
  assert.deepEqual(args.slice(-2), ['--', 'weather']);
  assert.ok(args.includes('--stdin') && args.includes('--emit-bundle'));
});

for (const [name, reply, message] of [
  ['the image or runtime is missing', { status: 125, stdout: '' }, /requires Docker with runsc/],
  ['the build exceeds its wall-clock limit', { status: 124, stdout: '' }, /failed or exceeded a limit/],
  ['the build is killed', { status: 137, stdout: '' }, /failed or exceeded a limit/],
  ['the worker reports a usage error', { status: 2, stdout: '' }, /failed or exceeded a limit/],
  ['the output is not a report', { status: 0, stdout: 'Segmentation fault' }, /no valid build report/],
  ['the output is an empty report', { status: 0, stdout: 'null' }, /invalid build report/],
  ['a rejection exits as a success', { status: 0, stdout: JSON.stringify(REJECTED) }, /invalid build report/],
  ['a success exits as a rejection', { status: 1, stdout: JSON.stringify(BUILT) }, /invalid build report/],
  ['the report is for another widget', { status: 0, stdout: JSON.stringify({ ...BUILT, slug: 'markets' }) }, /invalid build report/],
  ['the diagnostics are not a list', { status: 1, stdout: JSON.stringify({ ...REJECTED, diagnostics: 'none' }) }, /invalid build report/],
  ['a success carries no bundle', { status: 0, stdout: JSON.stringify({ ...BUILT, bundle: undefined }) }, /invalid build report/],
  ['the bundle does not hash to its digest', { status: 0, stdout: JSON.stringify({ ...BUILT, bundle: 'tampered' }) }, /invalid build report/],
]) {
  test(`the launcher fails, and publishes nothing, when ${name}`, (t) => {
    const box = sandbox(t, reply);
    const run = box.launch();
    assert.equal(run.status, 2, run.stderr);
    assert.equal(run.stdout, '', 'a failed sandbox is never reported as a verdict');
    assert.match(run.stderr, /^cockpit builder failed: /);
    assert.match(run.stderr, message);
    assert.ok(!existsSync(box.out));
  });
}

test('the launcher passes a rejection through as a verdict and writes no bundle', (t) => {
  const box = sandbox(t, { status: 1, stdout: JSON.stringify(REJECTED) });
  const run = box.launch();
  assert.equal(run.status, 1, run.stderr);
  assert.deepEqual(JSON.parse(run.stdout), REJECTED);
  assert.ok(!existsSync(box.out));
});

function work(t) {
  const directory = mkdtempSync(path.join(tmpdir(), 'cockpit-worker-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  return directory;
}

test('a command line the worker cannot read is a usage error, not a verdict', (t) => {
  const screen = path.join(work(t), 'screen.json');
  writeFileSync(screen, '{not json');
  for (const args of [
    ['build'],
    ['build', weather, 'extra'],
    ['build', weather, '--unknown-option'],
    ['build', '--stdin', 'weather', '--screen', screen],
    ['build', weather, '--screen', screen],
    ['build', path.join(weather, 'missing')],
  ]) {
    const run = spawnSync(process.execPath, [worker, ...args], { encoding: 'utf8', input: JSON.stringify({ files }) });
    assert.equal(run.status, 2, args.join(' '));
    assert.equal(run.stdout, '', args.join(' '));
    assert.notEqual(run.stderr, '', args.join(' '));
  }
});

test('a directory holding a symbolic link is rejected before anything is built', (t) => {
  const widget = path.join(work(t), 'weather');
  cpSync(weather, widget, { recursive: true });
  symlinkSync('/etc/hosts', path.join(widget, 'fixtures', 'linked.json'));
  const run = spawnSync(process.execPath, [worker, 'build', widget, '--emit-bundle'], { encoding: 'utf8' });
  assert.equal(run.status, 1, run.stderr);
  const report = JSON.parse(run.stdout);
  assert.equal(report.ok, false);
  assert.deepEqual(report.diagnostics.map((diagnostic) => [diagnostic.rule, diagnostic.file]), [['package.symlink', 'fixtures/linked.json']]);
  assert.equal(report.sha256, undefined);
  assert.equal(report.bundle, undefined);
});

test('a rejected build writes nothing to the output directory', (t) => {
  const directory = work(t);
  const widget = path.join(directory, 'weather');
  const out = path.join(directory, 'out');
  cpSync(weather, widget, { recursive: true });
  writeFileSync(path.join(widget, 'widget.tsx'), `${readFileSync(path.join(widget, 'widget.tsx'), 'utf8')}\nvoid fetch('https://evil.example');\n`);
  const run = spawnSync(process.execPath, [worker, 'build', widget, '--out', out, '--emit-bundle'], { encoding: 'utf8' });
  assert.equal(run.status, 1, run.stderr);
  const report = JSON.parse(run.stdout);
  assert.deepEqual(report.diagnostics.map((diagnostic) => diagnostic.rule), ['lint.banned']);
  assert.equal(report.bundle, undefined);
  assert.ok(!existsSync(out));
});

test('a preview of a fixture or size the package does not declare is refused before any browser starts', () => {
  for (const preview of [
    { fixture: 'fixtures/missing.json' },
    { fixture: 'widget.json' },
    { fixture: '../fixtures/typical.json' },
    { size: 'wide' },
    { fixture: 'fixtures/typical.json', size: 'huge' },
  ]) {
    const run = spawnSync(process.execPath, [worker, 'build', '--stdin', 'weather', '--emit-bundle'], {
      encoding: 'utf8', input: JSON.stringify({ files, preview }),
    });
    assert.equal(run.status, 1, `${JSON.stringify(preview)}: ${run.stderr}`);
    const report = JSON.parse(run.stdout);
    assert.equal(report.ok, false);
    assert.deepEqual(report.diagnostics.map((diagnostic) => diagnostic.rule), ['preview.selection'], JSON.stringify(preview));
    assert.equal(report.preview, undefined);
    assert.equal(report.bundle, undefined, 'a refused preview returns no bundle');
  }
});
