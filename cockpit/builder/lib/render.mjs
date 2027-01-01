// Render every fixture at every declared size with the server renderer. A
// throw or an empty render rejects the revision before anything is committed.
// The VM loads the bundle with host React objects; the offline builder
// container is the security boundary for untrusted widgets.
import vm from 'node:vm';

import React, { createElement as h } from 'react';
import * as ReactJSXRuntime from 'react/jsx-runtime';
import { renderToString } from 'react-dom/server';

import { fixtureProps } from './fixtures.mjs';

const MAX_RENDER_BYTES = 512 * 1024;

// Widget code may throw anything: null, text, or an object that cannot even be
// converted to text. Describe it without trusting it.
function thrownText(thrown) {
  try {
    if (thrown !== null && typeof thrown === 'object' && typeof thrown.message === 'string') return thrown.message;
    return `the non-error value ${typeof thrown === 'string' ? JSON.stringify(thrown) : String(thrown)}`;
  } catch {
    return 'a value that cannot be described';
  }
}

function renderAll(files, bundle, manifest, kit) {
  const registered = [];
  const context = vm.createContext({
    React,
    ReactJSXRuntime,
    VeetbotKit: kit,
    VeetbotRealm: { register: (component) => registered.push(component) },
  });
  try {
    vm.runInContext(bundle, context, { timeout: 2000 });
  } catch (error) {
    return [{ rule: 'render.load', file: 'widget.tsx', message: thrownText(error) }];
  }
  const [Widget] = registered;
  if (typeof Widget !== 'function') {
    return [{ rule: 'render.no_component', file: 'widget.tsx', message: 'the bundle registered no component' }];
  }
  const frame = (props, size, child) =>
    h(kit.CockpitRoot, { theme: 'light', platform: 'mac' },
      h(kit.CockpitClock, { frozenAt: props.now }, h(kit.TileHost, { size }, child)));
  const diagnostics = [];
  for (const file of [...files.keys()].filter((name) => name.startsWith('fixtures/')).sort()) {
    const props = fixtureProps(JSON.parse(/** @type {string} */ (files.get(file))), manifest);
    for (const size of manifest.sizes) {
      const report = (rule, message) => diagnostics.push({ rule, file, size, message });
      let html;
      try {
        html = renderToString(frame(props, size, h(Widget, { feeds: props.feeds, settings: props.settings, size, theme: 'light' })));
      } catch (error) {
        report('render.throws', `${size}: ${thrownText(error)}`);
        continue;
      }
      if (html === renderToString(frame(props, size, null))) report('render.empty', `${size}: the widget rendered nothing`);
      else if (Buffer.byteLength(html) > MAX_RENDER_BYTES) report('render.too_large', `${size}: render exceeds ${MAX_RENDER_BYTES} bytes`);
    }
  }
  return diagnostics;
}

/**
 * @param {Map<string, string>} files
 * @param {string} bundle the compiled widget
 * @param {{sizes: string[], feeds: {id: string}[]}} manifest
 */
export async function renderFixtures(files, bundle, manifest) {
  const kit = await import(new URL('../../dist/kit/index.mjs', import.meta.url).href);
  // A promise widget code leaves rejected would end this process after the
  // verdict is decided, so the caller would get a dead builder instead of a
  // report. Collect it while the widget runs and report it as a diagnostic.
  const rejections = [];
  const collect = (reason) => rejections.push(reason);
  process.on('unhandledRejection', collect);
  try {
    const diagnostics = renderAll(files, bundle, manifest, kit);
    // Node reports an unhandled rejection once the current turn's microtasks drain.
    await new Promise((resolve) => setImmediate(resolve));
    if (rejections.length) {
      diagnostics.push({ rule: 'render.rejection', file: 'widget.tsx', message: `a promise was left rejected: ${thrownText(rejections[0])}` });
    }
    return diagnostics;
  } finally {
    process.off('unhandledRejection', collect);
  }
}
