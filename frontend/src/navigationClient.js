import { wgsToLocal } from './mapGeometry.js';

const finitePoint = point => Array.isArray(point) && point.length === 2 && point.every(Number.isFinite);
const geographicPoint = point => finitePoint(point) && Math.abs(point[0]) <= 180 && Math.abs(point[1]) < 85;
const placePoint = point => point == null || (point.coordType === 'bd09ll' && geographicPoint([point.lng, point.lat]));
const nonnegative = value => Number.isFinite(value) && value >= 0;

function validProjectionEndpoint(endpoint) {
  if (!finitePoint(endpoint?.originalPointMeters)) return false;
  if (endpoint.projectedPointMeters === null) return endpoint.distanceMeters === null && endpoint.edgeId === null;
  return finitePoint(endpoint.projectedPointMeters) && nonnegative(endpoint.distanceMeters) && typeof endpoint.edgeId === 'string';
}

async function responseJson(response) {
  let body;
  try { body = await response.json(); }
  catch { throw new Error('导航服务返回了无法读取的结果，请稍后重试。'); }
  if (!response.ok) {
    // FastAPI's missing-route response has a string detail. A business 404
    // (such as an unavailable POI) has its own structured message and code.
    const missingEndpoint = response.status === 404 && body?.detail === 'Not Found';
    const error = new Error(missingEndpoint
      ? '当前服务尚未提供此导航功能，请更新或重启本地服务后刷新页面。'
      : body?.detail?.message || '导航服务暂时不可用，请稍后重试。');
    error.code = missingEndpoint ? 'NAVIGATION_ENDPOINT_UNAVAILABLE' : body?.detail?.code;
    error.status = response.status;
    throw error;
  }
  return body;
}

export async function requestNavigationPlaces({ query, regionId, regionVersion }, { signal, fetchImpl = fetch } = {}) {
  const params = new URLSearchParams({ query: query.trim(), regionId });
  if (regionVersion) params.set('regionVersion', regionVersion);
  const body = await responseJson(await fetchImpl(`/api/navigation/places?${params}`, { signal }));
  if (body?.regionId !== regionId || typeof body.regionVersion !== 'string' || !body.regionVersion ||
      (regionVersion && body.regionVersion !== regionVersion) || !Array.isArray(body.candidates) ||
      body.candidates.length > 20 || typeof body.hasMore !== 'boolean' || body.candidates.some(item =>
        typeof item?.id !== 'string' || !item.id || typeof item.name !== 'string' || !item.name ||
        typeof item.address !== 'string' || !['poi', 'query', 'region', 'address'].includes(item.kind) ||
        item.provider !== 'baidu' || !['inside', 'outside', 'unavailable'].includes(item.coverage) ||
        typeof item.routeEligible !== 'boolean' || !placePoint(item.displayPoint) || !placePoint(item.navigationPoint))) {
    throw new Error('搜索结果与当前区域不一致，请重新选择区域后搜索。');
  }
  return body;
}

// A route is tied to a region and a selected destination, never an analysis ID.
export function normalizeNavigationRoute(route, expected, region) {
  if (route?.schemaVersion !== 1 || route.regionId !== expected.regionId ||
      route.regionVersion !== expected.regionVersion || route.candidateId !== expected.candidateId ||
      !['ready', 'unmapped', 'unreachable'].includes(route.status) ||
      !validRouteAlgorithm(route) ||
      route.coordType !== region.geographicCoordType) {
    throw new Error('路线与当前区域或目的地不一致，请重新搜索。');
  }
  if (route.projection && (!validProjectionEndpoint(route.projection.origin) ||
      !validProjectionEndpoint(route.projection.destination) ||
      (route.status === 'ready' && (!route.projection.origin.edgeId || !route.projection.destination.edgeId)))) {
    throw new Error('导航返回的路网投影坐标无效，请重新计算。');
  }
  const destination = route.destination;
  if (!destination || typeof destination.name !== 'string' || typeof destination.address !== 'string' ||
      !placePoint(destination.displayPoint) || !placePoint(destination.navigationPoint) ||
      (destination.localPointMeters != null && !finitePoint(destination.localPointMeters)) ||
      (destination.displayLocalPointMeters != null && !finitePoint(destination.displayLocalPointMeters))) {
    throw new Error('目的地坐标无法用于当前地图，请重新搜索。');
  }
  const normalized = { ...route, poiId: route.candidateId, independentNavigation: true,
    coordinateSystem: 'preview-local-v1', points: [], segments: [] };
  if (route.status !== 'ready') return normalized;
  const localize = geometry => {
    if (geometry?.type !== 'LineString' || !Array.isArray(geometry.coordinates) ||
        geometry.coordinates.length < 2 || !geometry.coordinates.every(geographicPoint)) {
      throw new Error('导航路线几何数据无效，请重新计算。');
    }
    return geometry.coordinates.map(point => wgsToLocal(point, region.geographicOrigin));
  };
  if (!nonnegative(route.travelTimeSeconds) || !nonnegative(route.lengthMeters) ||
      !nonnegative(route.crossingWaitSeconds) || !Array.isArray(route.segments) ||
      (route.destinationAccessMode === 'estimated_straight_line' && !nonnegative(route.destinationAccessDistanceMeters))) {
    throw new Error('导航路线数据不完整，请重新计算。');
  }
  let elapsed = 0;
  const points = localize(route.geometry);
  const segments = route.segments.map((segment, index) => {
    const seconds = segment.properties?.travelTimeSeconds;
    const kind = segment.properties?.kind;
    if (!nonnegative(seconds) || !['origin_access', 'facility_access', 'walkway', 'sidewalk', 'shared_way', 'turn', 'crossing'].includes(kind)) {
      throw new Error('导航路段数据无效，请重新计算。');
    }
    const startProgress = elapsed / Math.max(1, route.travelTimeSeconds);
    elapsed += seconds;
    return { id: `navigation:${route.candidateId}:${index}`, kind, points: localize(segment.geometry), startProgress };
  });
  return { ...normalized, points, segments };
}

function validRouteAlgorithm(route) {
  if (route.status === 'unmapped') return route.algorithm === null;
  if (route.status === 'unreachable' && route.projection && route.algorithm === null) return true;
  return route.algorithm === 'astar';
}

export async function requestNavigationRoute(request, region, { signal, fetchImpl = fetch } = {}) {
  const body = await responseJson(await fetchImpl('/api/navigation/routes', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(request), signal,
  }));
  return normalizeNavigationRoute(body, request, region);
}

export async function requestNavigationPoiRoute(request, region, { signal, fetchImpl = fetch } = {}) {
  const body = await responseJson(await fetchImpl('/api/navigation/poi-routes', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(request), signal,
  }));
  return normalizeNavigationRoute(body, { ...request, candidateId: request.poiUid }, region);
}
