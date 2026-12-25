// Shared argument parsing and reporting for the host launcher and sandbox worker.
import { createHash } from 'node:crypto';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { parseArgs } from 'node:util';

import { readPackage } from './package.mjs';

function usage(message) {
  process.stderr.write(
    `${message}\nusage: cli.mjs build <widget-dir> [--screen <file>] [--out <dir>] [--emit-bundle]\n` +
      '       cli.mjs build --stdin <slug> [--out <dir>] [--emit-bundle]\n',
  );
  process.exit(2);
}

function strings(value) {
  return value === undefined || (Array.isArray(value) && value.every((item) => typeof item === 'string'));
}

function readStdinPackage() {
  let input;
  try {
    input = JSON.parse(readFileSync(0, 'utf8'));
  } catch (error) {
    usage(`stdin is not JSON: ${/** @type {Error} */ (error).message}`);
  }
  const { files, screen = {} } = input ?? {};
  if (!files || typeof files !== 'object' || Array.isArray(files) || !Object.values(files).every((text) => typeof text === 'string')) {
    usage('stdin files must map each package path to its text');
  }
  if (typeof screen !== 'object' || Array.isArray(screen) || !strings(screen.names) || !strings(screen.settingsValues)) {
    usage('stdin screen names and settingsValues must be lists of strings');
  }
  if (screen.commitMessage !== undefined && typeof screen.commitMessage !== 'string') {
    usage('stdin screen commitMessage must be text');
  }
  return { files: new Map(Object.entries(files)), screen, preview: input.preview, read: [] };
}

export async function runCli(buildReport) {
  let parsed;
  try {
    parsed = parseArgs({
      allowPositionals: true,
      options: {
        screen: { type: 'string' },
        out: { type: 'string' },
        'emit-bundle': { type: 'boolean' },
        stdin: { type: 'boolean' },
      },
    });
  } catch (error) {
    usage(/** @type {Error} */ (error).message);
  }
  const [command, target] = parsed.positionals;
  if (command !== 'build' || !target || parsed.positionals.length !== 2) usage('expected: build <widget-dir> or build --stdin <slug>');
  if (parsed.values.stdin && parsed.values.screen) usage('--stdin carries the screen; --screen does not apply');

  try {
    let slug;
    let source;
    if (parsed.values.stdin) {
      slug = target;
      source = readStdinPackage();
    } else {
      const root = path.resolve(target);
      const { files, diagnostics: read } = readPackage(root);
      const screen = parsed.values.screen ? JSON.parse(readFileSync(parsed.values.screen, 'utf8')) : {};
      slug = path.basename(root);
      source = { files, screen, read };
    }
    const { files, screen, read } = source;
    const report = read.length
      ? { ok: false, slug, diagnostics: read }
      : await buildReport({ files, slug, screen, preview: source.preview });
    if (report.ok && parsed.values.out) {
      const digest = createHash('sha256').update(report.bundle).digest('hex');
      if (report.sha256 !== digest) throw new Error('the builder returned an invalid bundle digest');
      mkdirSync(parsed.values.out, { recursive: true });
      writeFileSync(path.join(parsed.values.out, `${digest}.js`), report.bundle);
    }
    if (!parsed.values['emit-bundle']) {
      delete report.bundle;
      delete report.manifest;
    }
    process.stdout.write(`${JSON.stringify(report)}\n`);
    process.exitCode = report.ok ? 0 : 1;
  } catch (error) {
    process.stderr.write(`cockpit builder failed: ${/** @type {Error} */ (error).message}\n`);
    process.exit(2);
  }
}
