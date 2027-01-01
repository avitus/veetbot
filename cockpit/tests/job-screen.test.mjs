// The saved-job screen's own contract: exactly a bounded job.json and main.py,
// screened as text and never evaluated. Anything it cannot read is one invalid
// verdict, never a pass (docs/plan/cockpit.md, "Saved job implementation").
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import test from 'node:test';

const PROGRAM = new URL('../builder/job-screen.mjs', import.meta.url).pathname;
const FILES = {
  'job.json': '{"title":"Count items"}',
  'main.py': "def main(inputs, job):\n    return {'count': len(inputs['items'])}\n",
};
const INVALID = {
  ok: false,
  diagnostics: [{ rule: 'job.package_invalid', file: '', message: 'The job package or privacy screen is invalid.' }],
};

function run(input) {
  const raw = typeof input === 'string' ? input : JSON.stringify(input);
  const done = spawnSync(process.execPath, [PROGRAM], { input: raw, encoding: 'utf8', maxBuffer: 4 * 1024 * 1024 });
  return { status: done.status, stdout: done.stdout, report: JSON.parse(done.stdout) };
}

test('a clean job package passes, with or without a screen', () => {
  for (const input of [{ files: FILES }, { files: FILES, screen: {} }, { files: FILES, screen: { names: ['Synthetic Private Owner'], commitMessage: 'jobs: save count-items' } }]) {
    const { status, report } = run(input);
    assert.deepEqual(report, { ok: true, diagnostics: [] });
    assert.equal(status, 0);
  }
});

test('a finding in either file or the commit message names its file and never the value', () => {
  const { status, stdout, report } = run({
    files: {
      'job.json': '{"title":"Mail jordan@personal-mail.com"}',
      'main.py': "def main(inputs, job):\n    return 'private-account-value'\n",
    },
    screen: {
      names: ['Synthetic Private Owner'],
      settingsValues: ['private-account-value'],
      commitMessage: 'jobs: save for Synthetic Private Owner',
    },
  });
  assert.equal(status, 1);
  assert.equal(report.ok, false);
  assert.deepEqual(report.diagnostics.map(({ rule, file }) => [rule, file]), [
    ['screen.email', 'job.json'],
    ['screen.setting', 'main.py'],
    ['screen.name', 'commit message'],
  ]);
  for (const value of ['jordan@', 'private-account-value', 'Synthetic Private Owner']) {
    assert.ok(!stdout.includes(value), value);
  }
});

test('source is screened as text: a credential-shaped identifier is refused and nothing runs', () => {
  const { status, report } = run({
    files: { ...FILES, 'main.py': "raise SystemExit('never evaluated')\napi_key = 'abc'\n" },
  });
  assert.equal(status, 1);
  assert.deepEqual(report.diagnostics.map(({ rule, file }) => [rule, file]), [['screen.credential', 'main.py']]);
});

for (const [label, input] of Object.entries({
  'text that is not JSON': '{not json',
  'a list': [],
  'no files': { screen: {} },
  'files as a list': { files: [FILES['job.json'], FILES['main.py']] },
  'a missing main.py': { files: { 'job.json': FILES['job.json'] } },
  'a missing job.json': { files: { 'main.py': FILES['main.py'] } },
  'an extra file': { files: { ...FILES, 'helper.py': 'VALUE = 1\n' } },
  'a file under another name': { files: { 'job.json': FILES['job.json'], '../main.py': FILES['main.py'] } },
  'a file that is not text': { files: { ...FILES, 'main.py': { text: FILES['main.py'] } } },
  'a file over 64 KiB': { files: { ...FILES, 'main.py': `# ${'x'.repeat(64 * 1024)}\n` } },
  'an input over 512 KiB': { files: FILES, padding: 'x'.repeat(512 * 1024) },
  'a screen that is not an object': { files: FILES, screen: null },
  'screen names that are not a list': { files: FILES, screen: { names: 'Synthetic Private Owner' } },
})) {
  test(`${label} is an invalid package, never a pass`, () => {
    const { status, report } = run(input);
    assert.deepEqual(report, INVALID);
    assert.equal(status, 1);
  });
}
