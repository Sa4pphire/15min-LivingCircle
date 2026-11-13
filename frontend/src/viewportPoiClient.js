import { poiRank, validRegionPoiItems } from './poiFacilities.js';

const PAGE_SIZE = 500;
const MAX_PAGES = 4;
const finitePoint = point => Array.isArray(point) && point.length === 2 && point.every(Number.isFinite);

// Both renderers produce east/south local coordinates; the query contract is
// east/north. Clamp to the published graph frame, then round outward in meters.
export function localViewportBounds(points, bounds) {
  if (!points.length || !points.every(finitePoint)) return null;
  const west = Math.max(bounds.minX, Math.floor(Math.min(...points.map(point => point[0]))));
  const east = Math.min(bounds.maxX, Math.ceil(Math.max(...points.map(point => point[0]))));
  const south = Math.max(bounds.minY, Math.floor(-Math.max(...points.map(point => point[1]))));
  const north = Math.min(bounds.maxY, Math.ceil(-Math.min(...points.map(point => point[1]))));
  return west < east && south < north ? [west, south, east, north] : null;
}

// For the nonlinear BD-09 calibration, viewport corners may lie outside the
// calibration even when part of the region is visible. Select intersecting
// calibration cells conservatively instead of substituting WGS-84 coordinates.
export function createNativeViewportBounds(region) {
  const grid = region.alignment?.alignment;
  const cells = [];
  if (grid?.kind === 'bilinear_grid') {
    const { columns, rows, stepMeters: step, minLocalMeters: minimum, pointsBd09: points } = grid;
    if (Number.isInteger(columns) && Number.isInteger(rows) && columns >= 2 && rows >= 2 &&
        columns <= 128 && rows <= 128 && Number.isFinite(step) && step > 0 && finitePoint(minimum) &&
        Array.isArray(points) && points.length === columns * rows && points.every(finitePoint)) {
      for (let row = 0; row < rows - 1; row += 1) {
        for (let column = 0; column < columns - 1; column += 1) {
          const corners = [points[row * columns + column], points[row * columns + column + 1],
            points[(row + 1) * columns + column], points[(row + 1) * columns + column + 1]];
          cells.push({ west: Math.min(...corners.map(point => point[0])), east: Math.max(...corners.map(point => point[0])),
            south: Math.min(...corners.map(point => point[1])), north: Math.max(...corners.map(point => point[1])),
            x: minimum[0] + column * step, y: minimum[1] + row * step, step });
        }
      }
    }
  }
  return (geographicCorners, toLocal) => {
    if (!geographicCorners.length || !geographicCorners.every(finitePoint)) return null;
    if (grid?.kind === 'bd09_local_meters') {
      return localViewportBounds(geographicCorners.map(toLocal), region.boundsMeters);
    }
    const west = Math.min(...geographicCorners.map(point => point[0]));
    const east = Math.max(...geographicCorners.map(point => point[0]));
    const south = Math.min(...geographicCorners.map(point => point[1]));
    const north = Math.max(...geographicCorners.map(point => point[1]));
    const local = [];
    for (const cell of cells) {
      if (cell.east < west || cell.west > east || cell.north < south || cell.south > north) continue;
      local.push([cell.x, cell.y], [cell.x + cell.step, cell.y + cell.step]);
    }
    return localViewportBounds(local, region.boundsMeters);
  };
}

export async function readViewportPois(region, bounds, maxRank, { signal, fetchImpl = fetch } = {}) {
  const records = new Map();
  const seenCursors = new Set();
  let cursor = null;
  let truncated = false;
  for (let page = 0; page < MAX_PAGES; page += 1) {
    const params = new URLSearchParams({ bbox: bounds.join(','), coordType: 'localMeters',
      maxRank: String(maxRank), limit: String(PAGE_SIZE) });
    if (cursor) params.set('cursor', cursor);
    const separator = region.poiQueryUrl.includes('?') ? '&' : '?';
    const response = await fetchImpl(`${region.poiQueryUrl}${separator}${params}`, { signal });
    const body = await response.json();
    if (!response.ok) {
      throw new Error(response.status === 409 ? '区域数据已更新，请重新选择区域。'
        : body?.detail?.message || '当前视口地点读取失败，请移动地图后重试。');
    }
    if (body.packageVersionId !== region.packageVersionId || !validRegionPoiItems(body.items) ||
        body.items.length > PAGE_SIZE ||
        (body.nextCursor != null && (typeof body.nextCursor !== 'string' || !body.nextCursor))) {
      throw new Error('地点数据与当前区域版本不一致，请重新选择区域。');
    }
    for (const item of body.items) {
      const [x, y] = item.localPointMeters;
      if (x >= bounds[0] && y >= bounds[1] && x <= bounds[2] && y <= bounds[3] && poiRank(item) <= maxRank) {
        records.set(item.uid, item);
      }
    }
    cursor = body.nextCursor ?? null;
    truncated = Boolean(body.truncated || cursor);
    if (!cursor) break;
    if (seenCursors.has(cursor)) throw new Error('地点分页没有推进，请移动地图后重试。');
    seenCursors.add(cursor);
  }
  return { items: [...records.values()], truncated };
}
