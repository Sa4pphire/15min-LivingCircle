import { fitLocalPoints } from './mapGeometry.js';
import { cppOverviewInsets } from './cppOverview.js';

const finitePoint = point => Array.isArray(point) && point.length === 2 && point.every(Number.isFinite);

// Fit the complete route and its current marker. Successful navigation anchors
// that marker to the route endpoint, without extending the route geometry.
export function navigationOverviewPoints(route, destination) {
  if (!route?.independentNavigation || route.poiId !== destination?.id ||
      route.coordinateSystem !== 'preview-local-v1') return [];
  let points;
  if (route.status === 'ready') {
    points = (route.points ?? []).filter(finitePoint);
  } else if (route.projection) {
    const { origin, destination: end } = route.projection;
    points = [origin.originalPointMeters, origin.projectedPointMeters, end.originalPointMeters, end.projectedPointMeters]
      .filter(finitePoint).map(([x, y]) => [x, -y]);
  } else {
    return [];
  }
  if (points.length < 2) return [];
  if (finitePoint(destination.point)) points.push(destination.point);
  return points;
}

export function navigationOverviewFit(points, width, height) {
  if (points.length < 2) return null;
  const inset = cppOverviewInsets(width, height);
  const fit = fitLocalPoints(points, Math.max(1, width - inset.left - inset.right),
    Math.max(1, height - inset.top - inset.bottom), .08);
  return { ...fit, translateX: fit.translateX + inset.left, translateY: fit.translateY + inset.top };
}
