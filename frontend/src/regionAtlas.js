import { projectChinaPoint } from './data/chinaOutline.js';

// National-scale positions only. BD-09 locations remain approximate display
// points in their source frame, never converted navigation coordinates.
export function regionAtlasPoint(region) {
  const origin = region.geographicCoordType === 'bd09ll' ? region.originBd09
    : region.geographicCoordType === 'wgs84ll' ? region.originWgs84 : null;
  const b = region.boundsMeters;
  if (!Array.isArray(origin) || origin.length !== 2 || !origin.every(Number.isFinite) ||
      !b || ![b.minX, b.maxX, b.minY, b.maxY].every(Number.isFinite) || Math.abs(origin[1]) >= 85) return null;
  const point = projectChinaPoint([
    origin[0] + (b.minX + b.maxX) / 2 / (111320 * Math.cos(origin[1] * Math.PI / 180)),
    origin[1] + (b.minY + b.maxY) / 2 / 111320,
  ]);
  return point && point.every(Number.isFinite) && point[0] >= 0 && point[0] <= 1000 &&
    point[1] >= 0 && point[1] <= 760 ? point : null;
}

export function groupRegionLocations(regions) {
  const groups = [];
  for (const region of [...regions].filter(item => item.displayReady).sort((a, b) => a.id.localeCompare(b.id))) {
    const point = regionAtlasPoint(region);
    if (!point) continue;
    const existing = groups.find(group => Math.hypot(group.x - point[0], group.y - point[1]) < 32);
    if (existing) existing.items.push(region);
    else groups.push({ id: region.id, x: point[0], y: point[1], items: [region] });
  }
  return groups;
}
