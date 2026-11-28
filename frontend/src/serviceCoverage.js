import { poiCategoryStyles } from './poiFacilities.js';

export const serviceLabels = Object.fromEntries(
  Object.entries(poiCategoryStyles).map(([key, style]) => [key, style.label]),
);
const categoryIds = Object.keys(serviceLabels);
export const missingCountColors = ['#d2aa32', '#e39839', '#da763d', '#ca5851', '#aa3447'];
const unknownColor = '#7b878b';

export async function requestServiceCoverage(context, { online = false, signal } = {}) {
  const path = context.mode === 'real' ? 'sampled-analyses' : 'analyses';
  const query = new URLSearchParams({ revision: context.resultRevision, online });
  const response = await fetch(`/api/v1/${path}/${encodeURIComponent(context.analysisId)}/service-coverage?${query}`,
    { method: 'POST', signal });
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.detail?.message || '服务覆盖查询未完成');
  return payload;
}

export function coverageView(coverage, category = 'all', estimate = false) {
  if (!coverage) return null;
  const selected = category === 'all' ? categoryIds : [category];
  const estimated = estimate && coverage.canEstimate
    && selected.some(key => !coverage.categoryCompleteness[key]);
  const layer = estimated ? coverage.estimated : coverage.assessed;
  const included = selected.filter(key => layer.properties.assessedCategoryIds.includes(key));
  const unknown = selected.filter(key => !included.includes(key));
  const features = included.length ? layer.features.filter(feature =>
    category === 'all' || feature.properties.missingCategories.includes(category))
    : [{ type: 'Feature', geometry: coverage.domain, properties: {
      unknown: true, unknownCategories: unknown, missingCategories: [], confidence: 'unknown',
    } }];
  return { features, included, unknown, estimated };
}

export function coverageColor(properties, category = 'all') {
  if (properties.unknown) return unknownColor;
  if (category !== 'all') return poiCategoryStyles[category].color;
  return missingCountColors[properties.missingCategories.length - 1] ?? unknownColor;
}

export function coverageDescription(properties, category = 'all') {
  if (properties.unknown) {
    const labels = properties.unknownCategories.map(key => serviceLabels[key]).join('、');
    return `${labels}数据不足，此处覆盖情况待核实。`;
  }
  const missing = category === 'all' ? properties.missingCategories : [category];
  const labels = missing.map(key => serviceLabels[key]).join('、');
  return `此处在${labels}的服务半径外。${properties.confidence === 'estimate'
    ? '根据已收录点位估算。' : '依据已完成查询的点位计算。'}`;
}
