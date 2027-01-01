import assert from 'node:assert/strict';
import test from 'node:test';

import { validateManifest } from '../builder/lib/manifest.mjs';

function manifest(overrides = {}) {
  return {
    schema: 1,
    slug: 'flight-tracker',
    title: 'Flight tracker',
    purpose: 'Shows departure, delay and gate for one flight.',
    kit_api: 1,
    sizes: ['md', 'lg'],
    feeds: [{ id: 'agent.flight-status', history: 0 }],
    settings: {
      type: 'object',
      additionalProperties: false,
      required: ['flight'],
      properties: { flight: { type: 'string', maxLength: 12 } },
    },
    ...overrides,
  };
}

function rules(diagnostics) {
  return diagnostics.map((diagnostic) => diagnostic.rule);
}

test('a well-formed manifest has no diagnostics', () => {
  assert.deepEqual(validateManifest(manifest(), 'flight-tracker'), []);
});

test('the slug must match the widget directory', () => {
  assert.deepEqual(rules(validateManifest(manifest(), 'another-widget')), ['manifest.slug_mismatch']);
});

test('titles and purposes are bounded generic text', () => {
  const diagnostics = validateManifest(manifest({ title: 'x'.repeat(41), purpose: 'y'.repeat(201) }), 'flight-tracker');
  assert.deepEqual(rules(diagnostics), ['manifest.schema', 'manifest.schema']);
  assert.ok(diagnostics.every((diagnostic) => diagnostic.file === 'widget.json'));
});

test('sizes are the kit tile sizes', () => {
  assert.deepEqual(validateManifest(manifest({ sizes: ['sm', 'md', 'tall', 'lg', 'wide'] }), 'flight-tracker'), []);
  for (const size of ['huge', 's', 'l', 'xl']) {
    assert.deepEqual(rules(validateManifest(manifest({ sizes: [size] }), 'flight-tracker')), ['manifest.schema'], size);
  }
  for (const sizes of [[], ['sm', 'sm'], 'sm']) {
    assert.deepEqual(rules(validateManifest(manifest({ sizes }), 'flight-tracker')), ['manifest.schema'], JSON.stringify(sizes));
  }
});

test('unknown fields are refused, and every declared field is required', () => {
  assert.deepEqual(rules(validateManifest(manifest({ script: 'x' }), 'flight-tracker')), ['manifest.schema']);
  for (const field of ['schema', 'slug', 'title', 'purpose', 'kit_api', 'sizes', 'feeds', 'settings']) {
    const partial = manifest();
    delete partial[field];
    const diagnostics = validateManifest(partial, 'flight-tracker');
    assert.deepEqual(rules(diagnostics), ['manifest.schema'], field);
    assert.ok(diagnostics[0].message.includes(field), `${field}: ${diagnostics[0].message}`);
  }
});

test('the schema version, the kit version and the slug are well-formed', () => {
  for (const overrides of [{ schema: 2 }, { schema: '1' }, { kit_api: 0 }, { kit_api: 1.5 }, { title: '' }, { purpose: '' }]) {
    assert.deepEqual(rules(validateManifest(manifest(overrides), 'flight-tracker')), ['manifest.schema'], JSON.stringify(overrides));
  }
  // The slug names a directory on the public branch: lower case, starting with a letter, bounded.
  for (const slug of ['Flight-tracker', '1flight', 'f', 'flight_tracker', 'flight/tracker', '../flight', `f${'a'.repeat(48)}`]) {
    assert.deepEqual(rules(validateManifest(manifest({ slug }), slug)), ['manifest.schema'], slug);
  }
  assert.deepEqual(validateManifest(manifest({ slug: `f${'a'.repeat(47)}` }), `f${'a'.repeat(47)}`), []);
});

test('feeds name platform or assistant feeds with bounded history', () => {
  for (const feeds of [
    [{ id: 'https://evil.example/feed', history: 0 }],
    [{ id: 'agent.weather', history: 289 }],
    [{ id: 'agent.weather', history: -1 }],
    [{ id: 'other.weather' }],
    [{ id: 'agent.Weather' }],
    [{ id: `agent.${'w'.repeat(59)}` }],
    [{ history: 1 }],
    [{ id: 'agent.weather', url: 'https://evil.example/feed' }],
    Array.from({ length: 9 }, (_, index) => ({ id: `agent.feed-${index}` })),
  ]) {
    assert.deepEqual(rules(validateManifest(manifest({ feeds }), 'flight-tracker')), ['manifest.schema'], JSON.stringify(feeds));
  }
  const twice = validateManifest(
    manifest({ feeds: [{ id: 'veetbot.approvals.pending' }, { id: 'veetbot.approvals.pending' }] }),
    'flight-tracker',
  );
  assert.deepEqual(rules(twice), ['manifest.duplicate_feed']);
  assert.deepEqual(validateManifest(manifest({ feeds: [] }), 'flight-tracker'), [], 'a widget may declare no feed');
  assert.deepEqual(
    validateManifest(manifest({ feeds: [{ id: 'veetbot.approvals.pending', history: 288 }] }), 'flight-tracker'),
    [],
  );
});

test('the settings schema is closed and uses only bounded scalar fields', () => {
  const open = { type: 'object', properties: {} };
  const unbounded = { type: 'object', additionalProperties: false, properties: { note: { type: 'string' } } };
  const nested = {
    type: 'object',
    additionalProperties: false,
    properties: { inner: { type: 'object', properties: {} } },
  };
  for (const settings of [open, unbounded, nested]) {
    assert.deepEqual(rules(validateManifest(manifest({ settings }), 'flight-tracker')), ['manifest.schema']);
  }
});

test('a settings field is a bounded string, an enumeration, a bounded number or a boolean', () => {
  const closed = (properties, required) => ({ type: 'object', additionalProperties: false, properties, ...(required ? { required } : {}) });
  const accepted = closed({
    place: { type: 'string', minLength: 1, maxLength: 40, title: 'Place', description: 'Where to look.' },
    unit: { type: 'string', enum: ['c', 'f'] },
    days: { type: 'integer', minimum: 1, maximum: 7 },
    threshold: { type: 'number', minimum: 0, maximum: 1 },
    compact: { type: 'boolean' },
  }, ['place']);
  assert.deepEqual(validateManifest(manifest({ settings: accepted }), 'flight-tracker'), []);
  for (const [name, settings] of Object.entries({
    'a number without bounds': closed({ days: { type: 'number' } }),
    'a number with one bound': closed({ days: { type: 'integer', minimum: 1 } }),
    'a string over the length ceiling': closed({ note: { type: 'string', maxLength: 201 } }),
    'an empty enumeration': closed({ unit: { type: 'string', enum: [] } }),
    'an enumeration over fifty choices': closed({ unit: { type: 'string', enum: Array.from({ length: 51 }, (_, index) => `choice-${index}`) } }),
    'a list field': closed({ places: { type: 'array', maxItems: 3 } }),
    'a pattern on a string': closed({ place: { type: 'string', maxLength: 40, pattern: '.*' } }),
    'a default value': closed({ compact: { type: 'boolean', default: true } }),
    'a field name that is not a lower-case identifier': closed({ 'Place Name': { type: 'boolean' } }),
    'more than sixteen fields': closed(Object.fromEntries(Array.from({ length: 17 }, (_, index) => [`field_${index}`, { type: 'boolean' }]))),
    'a required name that is not an identifier': closed({ place: { type: 'boolean' } }, ['Place Name']),
    'a schema keyword beyond the closed set': { ...closed({}), patternProperties: {} },
  })) {
    assert.deepEqual(rules(validateManifest(manifest({ settings }), 'flight-tracker')), ['manifest.schema'], name);
  }
});

test('a non-object manifest is a single schema diagnostic', () => {
  for (const value of ['nope', null, [], 7, true]) {
    assert.deepEqual(rules(validateManifest(value, 'flight-tracker')), ['manifest.schema'], JSON.stringify(value));
  }
});
