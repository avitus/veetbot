import assert from 'node:assert/strict';
import test from 'node:test';

import { checkFixtures, fixtureProps } from '../builder/lib/fixtures.mjs';

const MANIFEST = {
  feeds: [{ id: 'agent.flight-status', history: 2 }],
  settings: {
    type: 'object',
    additionalProperties: false,
    required: ['flight'],
    properties: { flight: { type: 'string', maxLength: 12 } },
  },
};

const TYPICAL = {
  now: '2026-10-22T18:00:00Z',
  settings: { flight: 'EX 100' },
  feeds: {
    'agent.flight-status': {
      observedAt: '2026-10-22T17:59:30Z',
      expectedIntervalSec: 300,
      data: { gate: 'B12' },
      history: [{ observedAt: '2026-10-22T17:54:30Z', data: { gate: 'B10' } }],
    },
  },
};

function files(fixture) {
  const text = typeof fixture === 'string' ? fixture : JSON.stringify(fixture);
  return new Map([
    ['fixtures/typical.json', text],
    ['fixtures/empty.json', JSON.stringify({ now: TYPICAL.now, settings: TYPICAL.settings, feeds: {} })],
    ['fixtures/stale.json', JSON.stringify(TYPICAL)],
  ]);
}

function rules(diagnostics) {
  return diagnostics.map((diagnostic) => diagnostic.rule);
}

test('fixtures with declared feeds and valid settings pass', () => {
  assert.deepEqual(checkFixtures(files(TYPICAL), MANIFEST), []);
});

test('a fixture must be JSON of the fixture shape', () => {
  assert.deepEqual(rules(checkFixtures(files('{not json'), MANIFEST)), ['fixture.invalid_json']);
  assert.deepEqual(rules(checkFixtures(files({ ...TYPICAL, extra: 1 }), MANIFEST)), ['fixture.shape']);
  assert.deepEqual(rules(checkFixtures(files({ ...TYPICAL, now: 'yesterday' }), MANIFEST)), ['fixture.shape']);
});

test('a fixture may supply only declared feeds, within the declared history', () => {
  const undeclared = { ...TYPICAL, feeds: { ...TYPICAL.feeds, 'veetbot.approvals.pending': TYPICAL.feeds['agent.flight-status'] } };
  assert.deepEqual(rules(checkFixtures(files(undeclared), MANIFEST)), ['fixture.undeclared_feed']);
  const history = Array.from({ length: 3 }, () => TYPICAL.feeds['agent.flight-status'].history[0]);
  const deep = { ...TYPICAL, feeds: { 'agent.flight-status': { ...TYPICAL.feeds['agent.flight-status'], history } } };
  assert.deepEqual(rules(checkFixtures(files(deep), MANIFEST)), ['fixture.history']);
});

test('fixture settings must satisfy the manifest settings schema', () => {
  assert.deepEqual(rules(checkFixtures(files({ ...TYPICAL, settings: {} }), MANIFEST)), ['fixture.settings']);
  assert.deepEqual(rules(checkFixtures(files({ ...TYPICAL, settings: { flight: 'x'.repeat(13) } }), MANIFEST)), ['fixture.settings']);
});

test('fixture props are what a widget receives', () => {
  const props = fixtureProps(TYPICAL, MANIFEST);
  assert.equal(props.now, Date.parse(TYPICAL.now));
  assert.deepEqual(props.settings, { flight: 'EX 100' });
  assert.deepEqual(props.feeds['agent.flight-status'], {
    observedAt: Date.parse('2026-10-22T17:59:30Z'),
    expectedIntervalSec: 300,
    error: null,
    data: { gate: 'B12' },
    history: [{ observedAt: Date.parse('2026-10-22T17:54:30Z'), data: { gate: 'B10' } }],
  });
  // A declared feed with no snapshot yet reaches the widget as pending, not missing.
  assert.deepEqual(fixtureProps({ ...TYPICAL, feeds: {} }, MANIFEST).feeds, {
    'agent.flight-status': { observedAt: null, expectedIntervalSec: 0, error: null, data: null, history: [] },
  });
});

test('a feed envelope is bounded: a positive interval, a short error, and nothing undeclared', () => {
  const feed = TYPICAL.feeds['agent.flight-status'];
  const withFeed = (changes) => ({ ...TYPICAL, feeds: { 'agent.flight-status': { ...feed, ...changes } } });
  for (const changes of [
    { expectedIntervalSec: 0 },
    { expectedIntervalSec: 1.5 },
    { observedAt: 1761156000000 },
    { error: 'x'.repeat(201) },
    { url: 'https://evil.example/feed' },
    { history: [{ observedAt: 'yesterday', data: null }] },
    { history: [{ observedAt: '2026-10-22T17:54:30Z' }] },
  ]) {
    assert.deepEqual(rules(checkFixtures(files(withFeed(changes)), MANIFEST)), ['fixture.shape'], JSON.stringify(changes));
  }
  assert.deepEqual(checkFixtures(files(withFeed({ observedAt: null, error: 'The source did not answer.' })), MANIFEST), []);
  for (const missing of ['now', 'settings', 'feeds']) {
    const partial = { ...TYPICAL };
    delete partial[missing];
    assert.deepEqual(rules(checkFixtures(files(partial), MANIFEST)), ['fixture.shape'], missing);
  }
  for (const value of [null, [], 'text', 7]) {
    assert.deepEqual(rules(checkFixtures(files(JSON.stringify(value)), MANIFEST)), ['fixture.shape'], JSON.stringify(value));
  }
});

test('fixture settings may not carry a field the manifest does not declare', () => {
  assert.deepEqual(rules(checkFixtures(files({ ...TYPICAL, settings: { flight: 'EX 100', seat: '12A' } }), MANIFEST)), ['fixture.settings']);
  assert.deepEqual(rules(checkFixtures(files({ ...TYPICAL, settings: { flight: 100 } }), MANIFEST)), ['fixture.settings']);
});

test('every failing fixture is reported under its own file', () => {
  const broken = new Map([
    ['fixtures/typical.json', '{not json'],
    ['fixtures/empty.json', JSON.stringify({ now: TYPICAL.now, settings: {}, feeds: {} })],
    ['fixtures/stale.json', JSON.stringify(TYPICAL)],
  ]);
  assert.deepEqual(
    checkFixtures(broken, MANIFEST).map(({ rule, file }) => ({ rule, file })),
    [{ rule: 'fixture.settings', file: 'fixtures/empty.json' }, { rule: 'fixture.invalid_json', file: 'fixtures/typical.json' }],
  );
});

test('a feed error and an unobserved feed reach the widget as given', () => {
  const failing = { ...TYPICAL, feeds: { 'agent.flight-status': { observedAt: null, expectedIntervalSec: 300, error: 'The source did not answer.' } } };
  assert.deepEqual(fixtureProps(failing, MANIFEST).feeds['agent.flight-status'], {
    observedAt: null, expectedIntervalSec: 300, error: 'The source did not answer.', data: null, history: [],
  });
});
