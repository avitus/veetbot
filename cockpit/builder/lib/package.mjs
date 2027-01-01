// The package-level rules: which files a widget may contain and how large.
import { lstatSync, readdirSync, readFileSync } from 'node:fs';
import path from 'node:path';

export const REQUIRED_FILES = ['widget.json', 'widget.tsx', 'fixtures/typical.json', 'fixtures/empty.json', 'fixtures/stale.json'];
const ALLOWED = /^(widget\.json|widget\.tsx|fixtures\/[a-z0-9][a-z0-9-]{0,31}\.json)$/;
const MAX_FILES = 12;
const MAX_FILE_BYTES = 64 * 1024;
const MAX_PACKAGE_BYTES = 256 * 1024;

function diagnostic(rule, file, message) {
  return { rule, file, message };
}

function escapes(name) {
  return (
    name.startsWith('/') ||
    name.includes('\\') ||
    path.posix.normalize(name) !== name ||
    name.split('/').includes('..')
  );
}

/**
 * Check a package's file set.
 * @param {Map<string, string>} files package-relative POSIX paths to UTF-8 content
 */
export function checkFiles(files) {
  const diagnostics = [];
  let total = 0;
  for (const [name, content] of files) {
    if (escapes(name)) {
      diagnostics.push(diagnostic('package.path', name, 'paths must be relative and stay inside the package'));
      continue;
    }
    if (!ALLOWED.test(name)) {
      diagnostics.push(diagnostic('package.file_not_allowed', name, 'only widget.json, widget.tsx and fixtures/*.json are allowed'));
      continue;
    }
    const bytes = Buffer.byteLength(content, 'utf8');
    total += bytes;
    if (bytes > MAX_FILE_BYTES) {
      diagnostics.push(diagnostic('package.file_too_large', name, `${bytes} bytes exceeds ${MAX_FILE_BYTES}`));
    }
  }
  for (const name of REQUIRED_FILES) {
    if (!files.has(name)) diagnostics.push(diagnostic('package.missing_file', name, 'required file is missing'));
  }
  if (files.size > MAX_FILES) {
    diagnostics.push(diagnostic('package.too_many_files', '', `${files.size} files exceeds ${MAX_FILES}`));
  }
  if (total > MAX_PACKAGE_BYTES) {
    diagnostics.push(diagnostic('package.too_large', '', `${total} bytes exceeds ${MAX_PACKAGE_BYTES}`));
  }
  return diagnostics;
}

// A package is at most twelve files under one directory and its `fixtures/`.
// A directory far past that is not a package, and is not read to find out.
const MAX_ENTRIES = 64;

/**
 * Read a widget directory without following links. The directory is a
 * checkout of the public widget branch, read outside the sandbox, so it is
 * judged before it is loaded: only regular files are opened, none past the
 * per-file cap, and the walk stops once the directory cannot be a package.
 * @param {string} root
 */
export function readPackage(root) {
  const files = new Map();
  const diagnostics = [];
  const unread = new Set();
  let entries = 0;
  const walk = (relative) => {
    for (const entry of readdirSync(path.join(root, relative))) {
      entries += 1;
      if (entries > MAX_ENTRIES) return false;
      const name = relative ? `${relative}/${entry}` : entry;
      const stats = lstatSync(path.join(root, name));
      if (stats.isSymbolicLink()) diagnostics.push(diagnostic('package.symlink', name, 'symbolic links are not allowed'));
      else if (stats.isDirectory()) {
        if (!walk(name)) return false;
      } else if (!stats.isFile()) {
        // A pipe, socket or device would block or never end if opened.
        diagnostics.push(diagnostic('package.file_not_allowed', name, 'only regular files are allowed'));
      } else if (stats.size <= MAX_FILE_BYTES) files.set(name, readFileSync(path.join(root, name), 'utf8'));
      else if (ALLOWED.test(name)) {
        unread.add(name);
        diagnostics.push(diagnostic('package.file_too_large', name, `${stats.size} bytes exceeds ${MAX_FILE_BYTES}`));
      } else files.set(name, ''); // Refused by its name below; its content never matters.
    }
    return true;
  };
  if (!walk('')) {
    const message = `more than ${MAX_ENTRIES} directory entries; a package holds at most ${MAX_FILES} files`;
    return { files: new Map(), diagnostics: [diagnostic('package.too_many_files', '', message)] };
  }
  // A file left unread for its size is present, not missing.
  const checked = checkFiles(files).filter((found) => !(found.rule === 'package.missing_file' && unread.has(found.file)));
  return { files, diagnostics: [...diagnostics, ...checked] };
}
