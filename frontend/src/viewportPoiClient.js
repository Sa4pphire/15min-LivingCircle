import { poiRank, validRegionPoiItems } from './poiFacilities.js';
import { validateRegionPoiSnapshot } from './regionLoader.js';

const PAGE_SIZE = 500;
const MAX_PAGES = 4;
const SMALL_REGION_LIMIT = 1000;
const CACHE_ENTRIES = 8;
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

export async function readViewportPois(region, bounds, maxRank, { signal, fetchImpl = fetch, pageSize = PAGE_SIZE } = {}) {
  const records = new Map();
  const seenCursors = new Set();
  let cursor = null;
  let truncated = false;
  for (let page = 0; page < MAX_PAGES; page += 1) {
    const params = new URLSearchParams({ bbox: bounds.join(','), coordType: 'localMeters',
      maxRank: String(maxRank), limit: String(pageSize) });
    if (cursor) params.set('cursor', cursor);
    const separator = region.poiQueryUrl.includes('?') ? '&' : '?';
    const response = await fetchImpl(`${region.poiQueryUrl}${separator}${params}`, { signal });
    const body = await response.json();
    if (!response.ok) {
      throw new Error(response.status === 409 ? '区域数据已更新，请重新选择区域。'
        : body?.detail?.message || '当前视口地点读取失败，请移动地图后重试。');
    }
    if (body.packageVersionId !== region.packageVersionId || !validRegionPoiItems(body.items) ||
        body.items.length > pageSize ||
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

function sameBounds(a, b) {
  return a.every((coordinate, index) => coordinate === b[index]);
}

function covers(entry, bounds, rank) {
  const [west, south, east, north] = entry.bounds;
  return entry.rank >= rank && west <= bounds[0] && south <= bounds[1] && east >= bounds[2] && north >= bounds[3];
}

// A batch belongs to one immutable region/version. Return its stable item array;
// both renderers already apply camera and display-rank filtering to markers.
export function createViewportPoiCache(region, { fetchImpl = fetch } = {}) {
  const { minX, minY, maxX, maxY } = region.boundsMeters;
  const whole = [minX, minY, maxX, maxY];
  const small = Number.isInteger(region.poiCount) && region.poiCount >= 0 && region.poiCount <= SMALL_REGION_LIMIT;
  const asset = region.assets?.pois;
  const versionedAsset = asset?.split('?')[0].endsWith(`/versions/${region.packageVersionId}/assets/pois`);
  const entries = [];
  let pending = null;
  let disposed = false;

  if (region.poiCount === 0) entries.push({ bounds: whole, rank: 3, result: { items: [], truncated: false } });

  function peek(bounds, rank) {
    const index = entries.findIndex(entry => entry.result.truncated
      ? entry.rank === rank && sameBounds(entry.bounds, bounds) : covers(entry, bounds, rank));
    if (index < 0) return null;
    const entry = entries[index];
    if (index > 0) {
      entries.splice(index, 1);
      entries.unshift(entry);
    }
    return entry.result;
  }

  function peekFull() {
    const entry = entries.find(item => !item.result.truncated && covers(item, whole, 3));
    return entry?.result ?? null;
  }

  async function read(bounds, rank, signal) {
    if (small && versionedAsset) {
      // The versioned asset is immutable and can also be reused by the browser
      // after a page reload. Start this only when markers are first needed.
      const response = await fetchImpl(asset, { signal });
      if (!response.ok) throw new Error(response.status === 409 ? '区域数据已更新，请重新选择区域。' : '区域地点读取失败，请重试。');
      const snapshot = validateRegionPoiSnapshot(await response.json(), region);
      if (snapshot.items.length !== region.poiCount) throw new Error('区域地点数量与当前版本不一致，请重新选择区域。');
      return { items: snapshot.items, truncated: false };
    }
    return readViewportPois(region, bounds, rank, { fetchImpl, signal, pageSize: small ? SMALL_REGION_LIMIT : PAGE_SIZE });
  }

  function start(bounds, rank) {
    if (disposed) throw new DOMException('地图已关闭', 'AbortError');
    if (pending?.rank === rank && sameBounds(pending.bounds, bounds)) return pending.promise;
    pending?.controller.abort();
    const controller = new AbortController();
    const entry = { bounds, rank };
    const promise = read(bounds, rank, controller.signal).then(result => {
      controller.signal.throwIfAborted();
      entry.result = result;
      entries.unshift(entry);
      if (entries.length > CACHE_ENTRIES) entries.pop();
      return entry;
    }).finally(() => {
      if (pending?.controller === controller) pending = null;
    });
    pending = { ...entry, promise, controller };
    return promise;
  }

  async function load(bounds, rank) {
    const cached = peek(bounds, rank);
    if (cached) return cached;
    let batch;
    if (pending && covers(pending, bounds, rank)) {
      batch = await pending.promise;
    } else if (small) {
      batch = await start(whole, 3);
    } else if (entries.some(entry => entry.result.truncated && covers(entry, bounds, rank))) {
      batch = await start(bounds, rank);
    } else {
      // A half-viewport margin in every direction absorbs short pans.
      const dx = Math.ceil((bounds[2] - bounds[0]) / 2);
      const dy = Math.ceil((bounds[3] - bounds[1]) / 2);
      batch = await start([Math.max(minX, bounds[0] - dx), Math.max(minY, bounds[1] - dy),
        Math.min(maxX, bounds[2] + dx), Math.min(maxY, bounds[3] + dy)], rank);
    }
    // A large prefetched area may hit the page cap before it reaches the
    // visible area. Only an exact query can supply a valid partial result.
    if (batch.result.truncated && (rank !== batch.rank || !sameBounds(bounds, batch.bounds))) {
      batch = await start(bounds, rank);
    }
    return batch.result;
  }

  function dispose() {
    disposed = true;
    pending?.controller.abort();
    entries.length = 0;
  }

  return { peekFull, peek, load, dispose };
}
