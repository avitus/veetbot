#!/usr/bin/env node
// Public launcher. Widget code runs only in the offline builder image.
import { spawnSync } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';

import { runCli } from './lib/command.mjs';

const IMAGE = 'veetbot-cockpit-builder:dev';

await runCli(({ files, slug, screen, preview }) => {
  const name = `veetbot-cockpit-build-${randomUUID()}`;
  const result = spawnSync('docker', [
    'run', '--rm', '--interactive', '--name', name, '--pull=never',
    '--runtime', 'runsc', '--network', 'none', '--read-only',
    '--user', '65534:65534', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
    '--pids-limit', '512', '--memory', '2g', '--cpus', '2',
    '--tmpfs', '/tmp:rw,noexec,nosuid,nodev,size=67108864',
    '--entrypoint', '/usr/bin/env', IMAGE, '-i', 'PATH=/usr/local/bin:/usr/bin:/bin',
    '/usr/bin/timeout', '--kill-after=5s', '300s',
    'node', '/opt/cockpit/builder/worker.mjs', 'build', '--stdin', '--emit-bundle', '--', slug,
  ], {
    input: JSON.stringify({ files: Object.fromEntries(files), screen, preview }),
    encoding: 'utf8', timeout: 315_000, maxBuffer: 8 * 1024 * 1024,
  });
  if (result.error && result.error.code !== 'ENOENT') {
    spawnSync('docker', ['rm', '--force', name], { stdio: 'ignore', timeout: 5000 });
  }
  if (result.error?.code === 'ENOENT' || result.status === 125) {
    throw new Error('build requires Docker with runsc and the local Cockpit builder image (make cockpit-builder-image)');
  }
  if (result.error || (result.status !== 0 && result.status !== 1)) {
    throw new Error('the sandbox build failed or exceeded a limit');
  }

  let report;
  try {
    report = JSON.parse(result.stdout);
  } catch {
    throw new Error('the sandbox returned no valid build report');
  }
  if (report?.ok !== (result.status === 0) || report.slug !== slug || !Array.isArray(report.diagnostics)
    || (report.ok && (typeof report.bundle !== 'string'
      || createHash('sha256').update(report.bundle).digest('hex') !== report.sha256))) {
    throw new Error('the sandbox returned an invalid build report');
  }
  return report;
});
