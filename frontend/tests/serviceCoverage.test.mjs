import test from 'node:test';
import assert from 'node:assert/strict';
import { coverageView, coverageColor, coverageDescription, requestServiceCoverage, serviceLabels } from '../src/serviceCoverage.js';
import { poiCategoryStyles } from '../src/poiFacilities.js';
const domain = { type: 'Polygon', coordinates: [[[0,0],[2,0],[2,2],[0,0]]] };
const zone = missingCategories => ({ geometry: domain, properties: { missingCategories } });
const all = Object.keys(poiCategoryStyles);
const layer = (assessedCategoryIds, features = []) => ({ properties: { assessedCategoryIds }, features });

test('incomplete and empty inventory remains gray, never red', () => {
  const [feature] = coverageView({ domain, assessed: layer([]), canEstimate: false }, 'all', true).features;
  assert.equal(feature.properties.unknown, true);
  assert.deepEqual(feature.properties.unknownCategories, all);
  assert.equal(coverageColor(feature.properties), '#7b878b');
});
test('aggregate retains completed categories while others await data', () => {
  const onlySchool = zone(['education']);
  const value = { domain, complete: false, categoryCompleteness: { education: true }, canEstimate: true,
    assessed: layer(['education'], [onlySchool]), estimated: layer(['education', 'dining'], [zone(['dining'])]) };
  const view = coverageView(value);
  assert.deepEqual(view.features, [onlySchool]);
  assert.deepEqual(view.unknown, all.filter(key => key !== 'education'));
  const school = coverageView(value, 'education', true);
  assert.equal(school.estimated, false);
  assert.equal(school.features[0].geometry, onlySchool.geometry);
});
test('estimates follow layer eligibility even when the local count is zero', () => {
  const wholeDomain = zone(['public_service']);
  wholeDomain.properties.confidence = 'estimate';
  const value = { domain, canEstimate: true, categoryCompleteness: {}, categoryCounts: { public_service: 0, dining: 0 },
    assessed: layer([]), estimated: layer(['public_service'], [wholeDomain]) };
  assert.equal(coverageView(value, 'public_service').features[0].properties.unknown, true);
  const view = coverageView(value, 'public_service', true);
  assert.equal(view.features[0], wholeDomain);
  assert.match(coverageDescription(wholeDomain.properties), /公共服务.*估算/);
  assert.equal(coverageView(value, 'dining', true).features[0].properties.unknown, true);
  assert.deepEqual(coverageView(value, 'all', true).unknown, all.filter(key => key !== 'public_service'));
});
test('single categories share POI marker styles and aggregate deficiencies have five colors', () => {
  assert.deepEqual(Object.keys(serviceLabels), all);
  for (const key of all) {
    assert.equal(serviceLabels[key], poiCategoryStyles[key].label);
    assert.equal(coverageColor(zone([key]).properties, key), poiCategoryStyles[key].color);
  }
  const colors = all.map((_, index) => coverageColor(zone(all.slice(0, index + 1)).properties));
  assert.equal(new Set(colors).size, 5);
  assert.ok(!colors.includes(coverageColor({ unknown: true })));
});
test('coverage targets active mode and its analysis revision', async () => {
  const original = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (...args) => { calls.push(args); return { ok: true, json: async () => ({}) }; };
  try {
    await requestServiceCoverage({ mode: 'synthetic', analysisId: 'cpp-id', resultRevision: 2 });
    await requestServiceCoverage({ mode: 'real', analysisId: 'real-id', resultRevision: 1 }, { online: true });
    assert.equal(calls[0][0], '/api/v1/analyses/cpp-id/service-coverage?revision=2&online=false');
    assert.equal(calls[1][0], '/api/v1/sampled-analyses/real-id/service-coverage?revision=1&online=true');
  } finally { globalThis.fetch = original; }
});
