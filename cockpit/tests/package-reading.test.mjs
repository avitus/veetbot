// Reading a widget directory happens on the developer's own machine, before
// anything reaches the sandbox, over a checkout of the public widget branch.
// A directory must not be able to make the reader hang, read without bound or
// die: each of those is a diagnostic (docs/plan/cockpit.md, the build, step 1).
import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { closeSync, ftruncateSync, mkdirSync, mkdtempSync, openSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

const library = fileURLToPath(new URL('../builder/lib/package.mjs', import.meta.url));
const PACKAGE = {
  'widget.json': '{}',
  'widget.tsx': 'export default function Widget() { return null; }\n',
  'fixtures/typical.json': '{}',
  'fixtures/empty.json': '{}',
  'fixtures/stale.json': '{}',
};

function directory(t) {
  const root = mkdtempSync(path.join(tmpdir(), 'cockpit-reading-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  mkdirSync(path.join(root, 'fixtures'));
  for (const [name, content] of Object.entries(PACKAGE)) writeFileSync(path.join(root, name), content);
  return root;
}

// In a child process, so a reader that blocks or dies fails this test rather than the run.
function read(root) {
  const program = `
    import { readPackage } from ${JSON.stringify(library)};
    const { files, diagnostics } = readPackage(${JSON.stringify(root)});
    process.stdout.write(JSON.stringify({ files: [...files.keys()].sort(), diagnostics }));
  `;
  const run = spawnSync(process.execPath, ['--input-type=module', '--eval', program], { encoding: 'utf8', timeout: 20_000 });
  assert.equal(run.error, undefined, `the reader did not return: ${run.error?.message}`);
  assert.equal(run.status, 0, run.stderr);
  return JSON.parse(run.stdout);
}

const rules = (diagnostics) => diagnostics.map((diagnostic) => diagnostic.rule).sort();

test('a complete directory reads as its five files', (t) => {
  const { files, diagnostics } = read(directory(t));
  assert.deepEqual(diagnostics, []);
  assert.deepEqual(files, Object.keys(PACKAGE).sort());
});

test('a named pipe is refused without being opened', (t) => {
  const root = directory(t);
  execFileSync('mkfifo', [path.join(root, 'fixtures', 'stream.json')]);
  const { files, diagnostics } = read(root);
  assert.deepEqual(rules(diagnostics), ['package.file_not_allowed']);
  assert.equal(diagnostics[0].file, 'fixtures/stream.json');
  assert.ok(!files.includes('fixtures/stream.json'));
});

test('a file over the cap is reported by its size and never read', (t) => {
  const root = directory(t);
  // Sparse: a gigabyte on paper, more than one string can hold once read.
  const huge = openSync(path.join(root, 'widget.tsx'), 'w');
  ftruncateSync(huge, 1024 ** 3);
  closeSync(huge);
  const { files, diagnostics } = read(root);
  assert.deepEqual(rules(diagnostics), ['package.file_too_large']);
  assert.equal(diagnostics[0].file, 'widget.tsx');
  assert.match(diagnostics[0].message, /^1073741824 bytes exceeds 65536$/);
  assert.ok(!files.includes('widget.tsx'));
});

test('a directory with far more entries than a package is not walked to the end', (t) => {
  const root = directory(t);
  for (let index = 0; index < 400; index += 1) {
    mkdirSync(path.join(root, `extra-${index}`));
    writeFileSync(path.join(root, `extra-${index}`, 'note.txt'), 'x');
  }
  const { files, diagnostics } = read(root);
  assert.deepEqual(rules(diagnostics), ['package.too_many_files']);
  assert.deepEqual(files, []);
});
