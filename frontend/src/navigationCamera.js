import { constrainMapView } from './mapCoverage.js';

const finitePoint = point => Array.isArray(point) && point.length === 2 && point.every(Number.isFinite);

// The calibration is bilinear within each grid cell. Include every cell edge
// along the four local sides before finding a rectangle inside their projection.
function axisStops(minimum, maximum, grid, axis) {
  const values = [minimum, maximum];
  if (grid?.kind === 'bilinear_grid') {
    const count = axis === 0 ? grid.columns : grid.rows;
    for (let index = 0; index < count; index += 1) {
      const value = grid.minLocalMeters[axis] + index * grid.stepMeters;
      if (value > minimum && value < maximum) values.push(value);
    }
  }
  return values;
}

export function createNativeNavigationCamera({ width, height, bounds, grid, toBd09,
  project, unproject, geographicAtPixel, center, zoom, minimumZoom, maximumZoom }) {
  // Work in the SDK's own Mercator frame, with Y flipped to screen-down.
  const projectDown = point => {
    if (!finitePoint(point)) return null;
    const projected = project(point);
    return finitePoint(projected) ? [projected[0], -projected[1]] : null;
  };
  const xs = axisStops(bounds.minX, bounds.maxX, grid, 0);
  const ys = axisStops(bounds.minY, bounds.maxY, grid, 1);
  const west = ys.map(y => projectDown(toBd09([bounds.minX, y])));
  const east = ys.map(y => projectDown(toBd09([bounds.maxX, y])));
  const north = xs.map(x => projectDown(toBd09([x, bounds.minY])));
  const south = xs.map(x => projectDown(toBd09([x, bounds.maxY])));
  if (![...west, ...east, ...north, ...south].every(finitePoint)) return null;

  const a = projectDown(geographicAtPixel(width / 2 - 50, height / 2));
  const b = projectDown(geographicAtPixel(width / 2 + 50, height / 2));
  const c = projectDown(geographicAtPixel(width / 2, height / 2 - 50));
  const d = projectDown(geographicAtPixel(width / 2, height / 2 + 50));
  const initialCenter = projectDown(center);
  if (!a || !b || !c || !d || !initialCenter || b[0] <= a[0] || d[1] <= c[1]) return null;
  const spanX = b[0] - a[0], spanY = d[1] - c[1];
  const span = Math.max(spanX, spanY);
  // The viewport constraint assumes an orthogonal, uniform 2D projection.
  if (Math.abs(b[1] - a[1]) > span * .001 || Math.abs(d[0] - c[0]) > span * .001 ||
      Math.abs(spanX - spanY) > span * .001) return null;
  const referenceScale = 100 / span;
  const minimumScale = referenceScale * 2 ** (minimumZoom - zoom);
  const maximumScale = referenceScale * 2 ** (maximumZoom - zoom);
  if (![referenceScale, minimumScale, maximumScale].every(value => Number.isFinite(value) && value > 0)
      || maximumScale < minimumScale) return null;

  // A bounding box around the warped boundary contains outside land. Use the
  // inward extrema instead, with two pixels of allowance at the smallest zoom.
  const margin = 2 / minimumScale;
  const safeBounds = {
    minX: Math.max(...west.map(point => point[0])) + margin,
    maxX: Math.min(...east.map(point => point[0])) - margin,
    minY: Math.max(...north.map(point => point[1])) + margin,
    maxY: Math.min(...south.map(point => point[1])) - margin,
  };
  if (safeBounds.maxX <= safeBounds.minX || safeBounds.maxY <= safeBounds.minY) return null;
  const coverScale = Math.max(minimumScale, width / (safeBounds.maxX - safeBounds.minX),
    height / (safeBounds.maxY - safeBounds.minY));
  if (coverScale > maximumScale) return null;

  const viewFor = (point, level) => {
    const scale = Math.min(maximumScale, Math.max(coverScale, referenceScale * 2 ** (level - zoom)));
    return constrainMapView({ scale, translateX: width / 2 - point[0] * scale,
      translateY: height / 2 - point[1] * scale }, width, height, safeBounds);
  };
  return {
    bounds: safeBounds,
    from: viewFor(initialCenter, zoom),
    target(point, level) {
      const projected = projectDown(point);
      return projected ? viewFor(projected, level) : null;
    },
    geographic(view) {
      const safe = constrainMapView(view, width, height, safeBounds);
      const center = unproject([(width / 2 - safe.translateX) / safe.scale,
        -(height / 2 - safe.translateY) / safe.scale]);
      return finitePoint(center) ? { center, zoom: zoom + Math.log2(safe.scale / referenceScale) } : null;
    },
  };
}

export function interpolateNavigationCamera(from, to, progress, { width, height }, bounds) {
  const view = Object.fromEntries(['scale', 'translateX', 'translateY'].map(key =>
    [key, from[key] + (to[key] - from[key]) * progress]));
  return constrainMapView(view, width, height, bounds);
}
