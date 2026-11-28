<script setup>
import { computed, nextTick, onMounted, onUnmounted, ref, shallowRef, useId, watch } from "vue";
import BMapLoader from "@baidumap/jsapi-loader";
import { createLocalBd09Alignment, sampleLocalArea, sampleLocalPath } from "./mapAsset.js";
import { getActiveRegion } from "./regionLoader.js";
import { boundsCorners, containsBounds, constrainMapView, metricScale, coverageCorrection } from "./mapCoverage.js";
import { baiduMapStyle } from "./baiduMapStyle";
import {
  baiduZoomForFactor, clampMapZoomFactor,
  MAX_MAP_ZOOM_FACTOR, zoomFactor, zoomedFit,
} from "./mapZoom";
import {
  fitLocalPoints,
  geometryToSvgPath,
  localToWgs,
  wgsToLocal,
  pointInPolygon,
} from "./mapGeometry";
import "./realMap.css";
import { maxPoiRankForZoom, poiAccessLabel, poiCategoryStyles, poiRank, regionPoiCandidates, visiblePois } from "./poiFacilities.js";
import { createNativeViewportBounds, createViewportPoiCache, localViewportBounds } from './viewportPoiClient.js';
import PoiIcon from './PoiIcon.vue';
import { cppOverviewFit, cppOverviewInsets, cppOverviewPoints } from "./cppOverview.js";
import { navigationOverviewFit, navigationOverviewPoints } from './navigationOverview.js';
import { createNativeNavigationCamera, interpolateNavigationCamera } from './navigationCamera.js';
import { coverageColor, coverageDescription } from './serviceCoverage.js';

const props = defineProps({
  candidate: { type: Object, default: null },
  analysisResult: { type: Object, default: null },
  analysisComplete: { type: Boolean, default: false },
  zoomTier: { type: String, default: "medium" },
  overviewRequestId: { type: Number, default: 0 },
  poiFocusRequest: { type: Object, default: null },
  poiRoute: { type: Object, default: null },
  navigationDestination: { type: Object, default: null },
  analysisMode: { type: String, default: "preview" },
  selectionDisabled: { type: Boolean, default: false },
  showBlindZones: { type: Boolean, default: false },
  coverageView: { type: Object, default: null },
  coverageCategory: { type: String, default: 'all' },
});
const emit = defineEmits(["select", "poi-select", "poi-navigate", "poi-route-retry", "poi-dismiss", "coverage-select"]);
const blindClipId = useId();

const browserAk = import.meta.env.VITE_BAIDU_BROWSER_AK?.trim();
const region = getActiveRegion();
const preparedMapAsset = region.alignment;
const fallbackOrigin = region.geographicOrigin;
const coverageBounds = region.displayBounds;
const displayCornersLocal = boundsCorners(coverageBounds);
const fallbackRing = [...displayCornersLocal, displayCornersLocal[0]];
const fallbackBoundary = geometryToSvgPath({ type: "Polygon", coordinates: [fallbackRing] }, point => point);

const stageEl = ref(null);
const baiduEl = ref(null);
const contextEl = ref(null);
const probeEl = ref(null);
const mapState = ref(browserAk ? "loading" : "no-key");
const mapError = ref("");
const boundaryState = ref("pending");
const boundaryError = ref("");
const notice = ref("");
const context = shallowRef(region.context);
const boundaryBd09 = shallowRef(null);
const displayCornersBd09 = shallowRef(null);
const regionCenterBd09 = shallowRef(null);
const mapAlignment = shallowRef(null);
const viewport = ref({ width: 1, height: 1 });
// A container resize reveals more map; it is not a request to change scale.
const fallbackFitViewport = shallowRef(null);
const fallbackOverviewViewport = shallowRef(null);
const liveBoundaryPath = ref("");
const projectionVersion = ref(0);
const hoverInside = ref(true);
const probeVisible = ref(false);
const fallbackAnimated = ref(false);
const fallbackPan = ref({ x: 0, y: 0 });
const fallbackMotionView = shallowRef(null);
const viewZoomFactor = ref(zoomFactor(props.zoomTier));
const nativeMinimumZoom = ref(null);
const manualZoom = ref(false);
// Freeze the camera's overview input until the user explicitly requests a
// refit. Clearing/replacing analysis layers must not move the map.
const overviewResult = shallowRef(props.zoomTier === "result" ? props.analysisResult : null);
const fallbackDragging = ref(false);
const selectedPoi = ref(null);
const viewportPoiItems = shallowRef(region.pois?.items ?? []);
const viewportPoiStatus = ref('');
const nativePoiBounds = createNativeViewportBounds(region);
const viewportPoiCache = region.poiQueryUrl ? createViewportPoiCache(region) : null;
let stopViewportPoiWatch;
let viewportPoiTimer;
let viewportPoiGeneration = 0;
let map;
let BMap;
let observer;
let frame;
let probeFrame;
let wheelFrame;
let noticeTimer;
let fittedZoom;
let baseFittedZoom;
let baseFittedViewport;
let fittedCenter;
let fallbackDrag;
let suppressFallbackClick = false;
let lastNativeDragAt = 0;
let destroyed = false;
let mapSetupPromise;
let pendingPoiFocusRequest = null;
let focusFrame = 0;
let nativeFocusActive = false;
let focusGeneration = 0;
const POI_FOCUS_DURATION = 500;

const fallbackActive = computed(() => mapState.value !== "ready");
const fallbackFit = computed(() => {
  const size = fallbackFitViewport.value ?? viewport.value;
  const fit = fitLocalPoints(displayCornersLocal, size.width, size.height, 0.04);
  return { ...fit,
    translateX: fit.translateX + (viewport.value.width - size.width) / 2,
    translateY: fit.translateY + (viewport.value.height - size.height) / 2 };
});
const fallbackCamera = computed(() => {
  const overviewSize = fallbackOverviewViewport.value ?? fallbackFitViewport.value ?? viewport.value;
  const overview = !manualZoom.value && props.zoomTier === "result" && props.analysisMode === "cpp"
    ? cppOverviewFit(overviewResult.value, overviewSize.width, overviewSize.height) : null;
  const fitted = zoomedFit(
    fallbackFit.value,
    viewport.value.width,
    viewport.value.height,
    props.zoomTier,
    props.candidate?.coordType === region.geographicCoordType
      ? wgsToLocal([props.candidate.lng, props.candidate.lat], fallbackOrigin) : null,
    manualZoom.value ? viewZoomFactor.value : zoomFactor(props.zoomTier),
  );
  if (overview) {
    const scale = fallbackFit.value.scale * clampMapZoomFactor(overview.scale / fallbackFit.value.scale);
    const ratio = scale / overview.scale;
    fitted.scale = scale;
    fitted.translateX = viewport.value.width / 2 + (overview.translateX - overviewSize.width / 2) * ratio;
    fitted.translateY = viewport.value.height / 2 + (overview.translateY - overviewSize.height / 2) * ratio;
  }
  return fitted;
});
const fallbackView = computed(() => fallbackMotionView.value ?? constrainMapView({ ...fallbackCamera.value,
  translateX: fallbackCamera.value.translateX + fallbackPan.value.x,
  translateY: fallbackCamera.value.translateY + fallbackPan.value.y,
}, viewport.value.width, viewport.value.height, coverageBounds));

function setFallbackPan(pan) {
  const camera = fallbackCamera.value;
  const limited = constrainMapView({ ...camera, translateX: camera.translateX + pan.x,
    translateY: camera.translateY + pan.y }, viewport.value.width, viewport.value.height, coverageBounds);
  const x = (viewport.value.width / 2 - limited.translateX) / limited.scale;
  const y = (viewport.value.height / 2 - limited.translateY) / limited.scale;
  fallbackPan.value = { x: viewport.value.width / 2 - x * camera.scale - camera.translateX,
    y: viewport.value.height / 2 - y * camera.scale - camera.translateY };
}

function setFallbackCenter([x, y]) {
  const camera = fallbackCamera.value;
  setFallbackPan({ x: viewport.value.width / 2 - x * camera.scale - camera.translateX,
    y: viewport.value.height / 2 - y * camera.scale - camera.translateY });
}

function prefersReducedMotion() {
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

function stopPoiFocusMotion() {
  focusGeneration += 1;
  if (focusFrame) cancelAnimationFrame(focusFrame);
  focusFrame = 0;
  if (fallbackMotionView.value) {
    // Commit the displayed frame so a drag or a new target starts here.
    const current = fallbackMotionView.value;
    manualZoom.value = true;
    viewZoomFactor.value = clampMapZoomFactor(current.scale / fallbackFit.value.scale);
    setFallbackCenter([(viewport.value.width / 2 - current.translateX) / current.scale,
      (viewport.value.height / 2 - current.translateY) / current.scale]);
    fallbackMotionView.value = null;
  }
  if (nativeFocusActive && map) {
    nativeFocusActive = false;
    const level = map.getZoom();
    manualZoom.value = true;
    viewZoomFactor.value = clampMapZoomFactor(2 ** (level - baseFittedZoom));
    map.centerAndZoom(map.getCenter(), level, { noAnimation: true });
    scheduleProjection();
  }
}

function moveNativePoiCamera(center, level) {
  stopPoiFocusMotion();
  const pixelToPoint = map.pixelToPoint ?? map.overlayPixelToPoint;
  // This application's camera is a north-up, flat map. Keep the current view
  // if the SDK cannot provide a frame in which the whole viewport can be bounded.
  if (!map.lnglatToMercator || !map.mercatorToLnglat || !pixelToPoint ||
      Math.abs(map.getHeading?.() ?? 0) > 1e-6 || Math.abs(map.getTilt?.() ?? 0) > 1e-6) {
    showNotice("当前地图无法计算区域内的定位视野，已保持原视野。");
    return;
  }
  const current = map.getCenter();
  const limits = nativeZoomLimits();
  const camera = createNativeNavigationCamera({ ...viewport.value, bounds: coverageBounds,
    grid: preparedMapAsset?.alignment, toBd09: localToBd09,
    project: ([lng, lat]) => map.lnglatToMercator(lng, lat),
    unproject: ([x, y]) => map.mercatorToLnglat(x, y),
    geographicAtPixel: (x, y) => {
      const point = pixelToPoint.call(map, new BMap.Pixel(x, y));
      return point ? [point.lng, point.lat] : null;
    },
    center: [current.lng, current.lat], zoom: map.getZoom(),
    minimumZoom: limits.minimum, maximumZoom: limits.maximum,
  });
  const target = camera?.target([center.lng, center.lat], level);
  if (!target) {
    showNotice("当前地图无法计算区域内的定位视野，已保持原视野。");
    return;
  }
  manualZoom.value = true;
  const apply = view => {
    const pose = camera.geographic(view);
    if (!pose) return false;
    viewZoomFactor.value = clampMapZoomFactor(2 ** (pose.zoom - baseFittedZoom));
    map.centerAndZoom(new BMap.Point(...pose.center), pose.zoom, { noAnimation: true });
    scheduleProjection();
    return true;
  };
  if (prefersReducedMotion()) { apply(target); return; }
  // No SDK flyTo: its intermediate zoom/center is not constrained to this package.
  if (!apply(camera.from)) return;
  nativeFocusActive = true;
  const generation = focusGeneration;
  const started = performance.now();
  const step = now => {
    if (destroyed || generation !== focusGeneration) return;
    const progress = Math.min(1, (now - started) / POI_FOCUS_DURATION);
    const view = interpolateNavigationCamera(camera.from, target, focusEasing(progress),
      viewport.value, camera.bounds);
    if (!apply(view) || progress >= 1) {
      focusFrame = 0;
      nativeFocusActive = false;
      return;
    }
    focusFrame = requestAnimationFrame(step);
  };
  focusFrame = requestAnimationFrame(step);
}

function focusEasing(progress) {
  // cubic-bezier(0.22, 1, 0.36, 1), shared with the UI's position transitions.
  let low = 0, high = 1;
  for (let i = 0; i < 14; i += 1) {
    const t = (low + high) / 2, inverse = 1 - t;
    const x = 3 * inverse * inverse * t * .22 + 3 * inverse * t * t * .36 + t ** 3;
    if (x < progress) low = t; else high = t;
  }
  return 1 - (1 - (low + high) / 2) ** 3;
}

function moveFallbackPoiCamera(point, fitted) {
  stopPoiFocusMotion();
  let from = { ...fallbackView.value };
  // An earlier zoom preset may still be in its CSS transition. Capture the
  // rendered matrix before replacing that transition with the shared camera.
  if (contextEl.value) {
    const transform = window.getComputedStyle(contextEl.value).transform;
    if (transform && transform !== "none") {
      const matrix = new DOMMatrixReadOnly(transform);
      if ([matrix.a, matrix.e, matrix.f].every(Number.isFinite) && matrix.a > 0) {
        from = { scale: matrix.a, translateX: matrix.e, translateY: matrix.f };
      }
    }
  }
  if (fitted) {
    manualZoom.value = true;
    viewZoomFactor.value = clampMapZoomFactor(fitted.scale / fallbackFit.value.scale);
    setFallbackCenter([(viewport.value.width / 2 - fitted.translateX) / fitted.scale,
      (viewport.value.height / 2 - fitted.translateY) / fitted.scale]);
  } else setFallbackCenter(point);
  const to = { ...fallbackView.value };
  if (prefersReducedMotion()) return;
  from = constrainMapView(from, viewport.value.width, viewport.value.height, coverageBounds);
  fallbackMotionView.value = from;
  const generation = focusGeneration;
  const started = performance.now();
  const step = now => {
    if (destroyed || generation !== focusGeneration) return;
    const progress = Math.min(1, (now - started) / POI_FOCUS_DURATION);
    const eased = focusEasing(progress);
    // Every layer reads this camera, including the screen-space POIs/routes.
    fallbackMotionView.value = interpolateNavigationCamera(from, to, eased, viewport.value, coverageBounds);
    if (progress < 1) focusFrame = requestAnimationFrame(step);
    else { focusFrame = 0; fallbackMotionView.value = null; }
  };
  focusFrame = requestAnimationFrame(step);
}

const scaleBar = computed(() => {
  projectionVersion.value;
  if (mapState.value === "ready" && map && BMap) {
    const projector = map.pixelToPoint ?? map.overlayPixelToPoint;
    if (projector) {
      const at = offset => {
        const point = projector.call(map, new BMap.Pixel(viewport.value.width / 2 + offset,
          viewport.value.height / 2));
        return bd09ToLocal([point.lng, point.lat]);
      };
      const a = at(-40), b = at(40);
      if (a && b) return metricScale(Math.hypot(b[0] - a[0], b[1] - a[1]) / 80);
    }
    return null;
  }
  return metricScale(1 / fallbackView.value.scale);
});
const fallbackTransform = computed(() => {
  const { scale, translateX, translateY } = fallbackView.value;
  return `translate(${translateX}px, ${translateY}px) scale(${scale})`;
});
const contextGroups = computed(() => {
  const groups = {};
  for (const feature of context.value?.features ?? []) {
    (groups[feature.kind] ??= []).push(feature);
  }
  return groups;
});
const fallbackCandidate = computed(() => {
  if (props.candidate?.coordType !== region.geographicCoordType) return null;
  const [x, y] = wgsToLocal([props.candidate.lng, props.candidate.lat], fallbackOrigin);
  const { scale, translateX, translateY } = fallbackView.value;
  return { x: translateX + x * scale, y: translateY + y * scale };
});
const fallbackCandidateTransform = computed(() => fallbackCandidate.value
  ? `translate(${fallbackCandidate.value.x}px, ${fallbackCandidate.value.y}px)` : "");
const liveCandidate = computed(() => {
  projectionVersion.value;
  if (mapState.value !== "ready" || props.candidate?.coordType !== "bd09ll" || !map || !BMap) return null;
  const pixel = mapPointToOverlayPixel([props.candidate.lng, props.candidate.lat]);
  return { x: pixel.x, y: pixel.y };
});
function localToBd09(point) {
  return mapAlignment.value?.toBd09(point) ?? null;
}

function bd09ToLocal(point) {
  return mapAlignment.value?.toLocal(point) ?? null;
}

// The route/area SVG is a sibling of the map container, not a child of a
// Baidu overlay pane. Its origin is the map viewport, so use pointToPixel.
// pointToOverlayPixel is only for overlays mounted inside BMap's pane and
// would introduce a pane offset here.
function mapPointToOverlayPixel(point) {
  if (!map || !BMap) return { x: 0, y: 0 };
  const projector = map.pointToPixel ?? map.pointToOverlayPixel;
  const pixel = projector.call(map, new BMap.Point(point[0], point[1]));
  return { x: pixel.x, y: pixel.y };
}

function linePath(points) {
  return points.map((point, index) => `${index ? "L" : "M"} ${point[0]} ${point[1]}`).join(" ");
}

function circlePath(center, radius, project) {
  const points = Array.from({ length: 65 }, (_, index) => {
    const angle = index * Math.PI * 2 / 64;
    return project([center.x + radius * Math.cos(angle), center.y + radius * Math.sin(angle)]);
  });
  return `M ${points.map((point) => point.join(" ")).join(" L ")} Z`;
}

function routeDelay(segment, result) {
  const progress = segment.startProgress ?? (segment.startDistance ?? 0) /
    (result.animationMaxDistance ?? result.displayArea?.radius ?? 900);
  return `${0.08 + Math.max(0, Math.min(1, progress)) * 0.48}s`;
}

function localAreaPath(result, area = result.displayArea) {
  return geometryToSvgPath(area.geometry, (point) => point);
}

// Render the accepted smoothing result directly. Business geometry and
// blind-zone clipping continue to use the original displayArea.
function renderedDisplayArea(result) {
  return props.analysisMode === "cpp" &&
    result?.source === "synthetic-cpp-engine" &&
    result.boundarySmoothing?.mode === "unconstrained" &&
    result.smoothedDisplayArea?.type === "polygon"
    ? result.smoothedDisplayArea : result.displayArea;
}

const fallbackDemoResult = computed(() => {
  const result = props.analysisResult;
  if (result?.coordinateSystem === 'preview-local-v1') return result;
  if (result?.source === 'baidu-sampled-idw' && result.fallbackDisplayArea) {
    return { ...result, displayArea: result.fallbackDisplayArea, routeSegments: [], accessLink: null };
  }
  return null;
});
function blindZoneStyle(properties, surface) {
  const color = coverageColor(properties, props.coverageCategory);
  return { '--blind-fill': properties.unknown ? `url(#${blindClipId}-${surface}-unknown)` : `${color}38`, '--blind-stroke': `${color}99` };
}
const visibleCoverage = computed(() => props.showBlindZones ? props.coverageView?.features ?? [] : []);
const fallbackBlindZones = computed(() => {
  if (!mapAlignment.value) return [];
  return visibleCoverage.value.flatMap(feature => {
    try {
      const d = geometryToSvgPath(feature.geometry, point => {
        const local = bd09ToLocal(point);
        if (!finitePoint(local)) throw new Error('OUTSIDE_ALIGNMENT');
        return local;
      });
      return d ? [{ d, properties: feature.properties }] : [];
    } catch { return []; }
  });
});
const cppSyntheticResult = computed(() => props.analysisResult?.source === "synthetic-cpp-engine");
const liveDemoResult = computed(() => {
  projectionVersion.value;
  const result = props.analysisResult;
  if (props.analysisMode === "cpp" && result?.displayArea?.type !== "polygon") return null;
  if (mapState.value !== "ready" ||
    !["preview-local-v1", "bd09ll"].includes(result?.coordinateSystem) ||
    !map || !BMap || !displayCornersBd09.value) return null;
  // Both directions use the same precomputed official calibration grid.
  const project = (point) => {
    const converted = result.coordinateSystem === "preview-local-v1" ? localToBd09(point) : point;
    const pixel = mapPointToOverlayPixel(converted);
    return [pixel.x, pixel.y];
  };
  const projectPath = points => (result.coordinateSystem === "preview-local-v1"
    ? sampleLocalPath(points) : points).map(project);
  const areaPath = area => area.type === "circle"
    ? circlePath(area.center, area.radius, project)
    : geometryToSvgPath(result.coordinateSystem === "preview-local-v1"
      ? sampleLocalArea(area.geometry) : area.geometry, project);
  const displayArea = renderedDisplayArea(result);
  const rawArea = areaPath(result.displayArea);
  return {
    area: displayArea === result.displayArea ? rawArea : areaPath(displayArea),
    rawArea,
    routes: [],
    poiRoutes: (props.analysisMode === "preview" && !props.poiRoute ? result.routeSegments ?? [] : []).map((segment) => ({
      id: segment.id,
      d: linePath(projectPath(segment.points)),
      delay: routeDelay(segment, result),
    })),
    samplingRoutes: (props.analysisMode === "preview" ? result.samplingRouteSegments ?? [] : []).map((segment) => ({
      id: segment.id,
      d: linePath(projectPath(segment.points)),
      delay: routeDelay(segment, result),
    })),
    access: result.accessLink ? linePath(projectPath(result.accessLink.points)) : "",
  };
});
const projectedResult = computed(() => {
  projectionVersion.value;
  if (mapState.value !== "ready" || !props.analysisResult || !map || !BMap) return null;
  const project = ([lng, lat]) => {
    const pixel = mapPointToOverlayPixel([lng, lat]);
    return [pixel.x, pixel.y];
  };
  const result = props.analysisResult;
  const projectGeometry = (geometry) => {
    if (!geometry) return "";
    const projectPoint = result.coordinateSystem === "preview-local-v1"
      ? (point) => project(localToBd09(point)) : project;
    return geometryToSvgPath(geometry, projectPoint);
  };
  return {
    area: projectGeometry(result.isochrone?.geometry),
    walkways: (props.analysisMode === "cpp" ? [] : result.reachableWalkways?.features ?? []).map((feature) =>
      projectGeometry(feature.geometry)),
    blindZones: visibleCoverage.value.map((feature) => ({
      d: geometryToSvgPath(feature.geometry, project), properties: feature.properties,
    })),
  };
});
const genericPoiStyle = Object.freeze({ label: '目的地', color: '#247e70' });
function poiStyle(poi) {
  return Object.hasOwn(poiCategoryStyles, poi?.category) ? poiCategoryStyles[poi.category] : genericPoiStyle;
}

const navigationPoi = computed(() => {
  const destination = props.navigationDestination;
  if (typeof destination?.id !== 'string' || !destination.id
      || typeof destination.name !== 'string' || !destination.name) return null;
  const point = finitePoint(destination.point) ? [...destination.point] : null;
  const bd09 = finitePoint(destination.bd09) && Math.abs(destination.bd09[0]) <= 180
    && Math.abs(destination.bd09[1]) < 90 ? [...destination.bd09] : null;
  if (!point && !bd09) return null;
  return { ...destination, point, bd09, category: 'navigation_destination', navigation: true };
});

// A named journey endpoint is separate from the analysis inventory: it may be
// outside the approximate 15-minute polygon or outside the five POI categories.
const inventoryPois = computed(() => regionPoiCandidates(region, viewportPoiItems.value));
const displayPois = computed(() => {
  const candidates = props.candidate && props.analysisComplete && props.analysisResult
    ? visiblePois(props.analysisResult) : [];
  const entries = new Map(inventoryPois.value.map(poi => [poi.id, poi]));
  // Computed facilities carry route eligibility; viewport-only points do not.
  for (const poi of candidates) entries.set(poi.id, poi);
  if (selectedPoi.value && !selectedPoi.value.navigation && !entries.has(selectedPoi.value.id)) {
    entries.set(selectedPoi.value.id, selectedPoi.value);
  }
  if (navigationPoi.value) entries.set(navigationPoi.value.id, navigationPoi.value);
  return [...entries.values()];
});

function nativeZoomLimits() {
  return {
    minimum: Math.max(baseFittedZoom, nativeMinimumZoom.value ?? 3, map.getMinZoom?.() ?? 3),
    maximum: Math.min(baseFittedZoom + Math.log2(MAX_MAP_ZOOM_FACTOR), map.getMaxZoom?.() ?? 21),
  };
}

const visiblePoiRank = computed(() => {
  projectionVersion.value;
  if (mapState.value === 'ready' && map && Number.isFinite(baseFittedZoom)) {
    const { minimum, maximum } = nativeZoomLimits();
    return maxPoiRankForZoom(2 ** (map.getZoom() - minimum), 1, 2 ** (maximum - minimum));
  }
  // A wide viewport can force the cover scale far above the original fit.
  // Both rank endpoints must stay inside the camera's actually usable range.
  const minimum = Math.max(fallbackFit.value.scale,
    viewport.value.width / (coverageBounds.maxX - coverageBounds.minX),
    viewport.value.height / (coverageBounds.maxY - coverageBounds.minY));
  const maximum = Math.max(minimum, fallbackFit.value.scale * MAX_MAP_ZOOM_FACTOR);
  return maxPoiRankForZoom(fallbackView.value.scale, minimum, maximum);
});

function nativeViewportCorners(width, height, margin = 0) {
  const unproject = map.pixelToPoint ?? map.overlayPixelToPoint;
  if (!unproject) return [];
  const left = -margin, top = -margin, right = width + margin, bottom = height + margin;
  return [[left, top], [right, top], [right, bottom], [left, bottom]].map(([x, y]) => {
    const point = unproject.call(map, new BMap.Pixel(x, y));
    return [point.lng, point.lat];
  });
}

function currentPoiBounds() {
  const { width, height } = viewport.value;
  if (width <= 1 || height <= 1) return null;
  if (mapState.value === 'ready' && map && BMap) {
    if (!mapAlignment.value) return null;
    return nativePoiBounds(nativeViewportCorners(width, height), bd09ToLocal);
  }
  const { scale, translateX, translateY } = fallbackView.value;
  return localViewportBounds([[0, 0], [width, height]].map(([x, y]) =>
    [(x - translateX) / scale, (y - translateY) / scale]), region.boundsMeters);
}

function showViewportPois(batch) {
  viewportPoiItems.value = batch.items;
  viewportPoiStatus.value = batch.truncated ? '当前视口地点较多，仅显示部分，请放大地图查看。' : '';
  if (batch === viewportPoiCache.peekFull()) {
    clearTimeout(viewportPoiTimer);
    stopViewportPoiWatch?.(); // The immutable inventory now covers every camera position and rank.
  }
}

function scheduleViewportPois() {
  if (!viewportPoiCache) return;
  clearTimeout(viewportPoiTimer);
  const generation = ++viewportPoiGeneration;
  const full = viewportPoiCache.peekFull();
  if (full) {
    showViewportPois(full);
    return;
  }
  viewportPoiTimer = setTimeout(async () => {
    if (destroyed) return;
    const bounds = currentPoiBounds();
    if (!bounds) {
      viewportPoiStatus.value = mapState.value === 'ready' && !mapAlignment.value
        ? '地点坐标尚未准备好，暂时无法读取当前视口。' : '';
      return;
    }
    const rank = visiblePoiRank.value;
    const cached = viewportPoiCache.peek(bounds, rank);
    if (cached) {
      showViewportPois(cached);
      return;
    }
    viewportPoiStatus.value = '正在读取当前视口地点…';
    try {
      const result = await viewportPoiCache.load(bounds, rank);
      if (destroyed) return;
      // A completed full snapshot also serves a camera that moved during its download.
      if (generation === viewportPoiGeneration || result === viewportPoiCache.peekFull()) showViewportPois(result);
    } catch (error) {
      if (destroyed || generation !== viewportPoiGeneration || error.name === 'AbortError') return;
      viewportPoiStatus.value = error.message || '当前视口地点读取失败，请移动地图后重试。';
    }
  }, 180);
}

const poiMarkers = computed(() => {
  projectionVersion.value;
  const { width, height } = viewport.value;
  if (!displayPois.value.length || width <= 1 || height <= 1) return [];
  const margin = 32; // Icon and selection ring at the viewport edge.
  const native = mapState.value === 'ready' && map && BMap;
  const corners = native ? nativeViewportCorners(width, height, margin) : [];
  const bounds = corners.length && corners.every(finitePoint)
    ? { west: Math.min(...corners.map(p => p[0])), east: Math.max(...corners.map(p => p[0])),
        south: Math.min(...corners.map(p => p[1])), north: Math.max(...corners.map(p => p[1])) }
    : null;
  const markers = [];
  const selectedId = selectedPoi.value?.id;
  const maxRank = visiblePoiRank.value;
  const localView = native ? null : fallbackView.value;
  let selectedMarker;
  for (const poi of displayPois.value) {
    const selected = poi.id === selectedId;
    if (!poi.navigation && !selected && poiRank(poi) > maxRank) continue;
    let x, y;
    if (native) {
      const coordinate = finitePoint(poi.bd09) ? poi.bd09
        : finitePoint(poi.point) ? localToBd09(poi.point) : null;
      if (!finitePoint(coordinate)) continue;
      if (!selected && !poi.navigation && bounds && (coordinate[0] < bounds.west || coordinate[0] > bounds.east
        || coordinate[1] < bounds.south || coordinate[1] > bounds.north)) continue;
      const pixel = mapPointToOverlayPixel(coordinate);
      x = pixel.x;
      y = pixel.y;
    } else {
      const point = poiLocalPoint(poi);
      if (!point) continue;
      x = localView.translateX + point[0] * localView.scale;
      y = localView.translateY + point[1] * localView.scale;
    }
    if (!selected && !poi.navigation && (x < -margin || y < -margin || x > width + margin || y > height + margin)) continue;
    const marker = { ...poi, pixel: [x, y] };
    if (selected) selectedMarker = marker;
    else markers.push(marker);
  }
  if (selectedMarker) markers.push(selectedMarker);
  return markers;
});
const selectedPoiRoute = computed(() => props.poiRoute?.poiId === selectedPoi.value?.id ? props.poiRoute : null);
function routeScreenPoint(point, geographic) {
  if (mapState.value === 'ready' && map && BMap) {
    const coordinate = geographic ? point : localToBd09(point);
    if (!finitePoint(coordinate)) return null;
    const pixel = mapPointToOverlayPixel(coordinate);
    return [pixel.x, pixel.y];
  }
  const local = geographic ? bd09ToLocal(point) : point;
  if (!finitePoint(local)) return null;
  const { scale, translateX, translateY } = fallbackView.value;
  return [translateX + local[0] * scale, translateY + local[1] * scale];
}
const projectedEndpoints = computed(() => {
  projectionVersion.value;
  const info = selectedPoiRoute.value?.projection;
  if (!info) return [];
  const pixel = point => point && routeScreenPoint([point[0], -point[1]], false);
  return [info.origin, info.destination].map((endpoint, i) => ({
    name: i ? '终点' : '起点', original: pixel(endpoint.originalPointMeters),
    projected: pixel(endpoint.projectedPointMeters), distance: endpoint.distanceMeters,
  }));
});
const selectedRoutePaths = computed(() => {
  projectionVersion.value;
  const route = selectedPoiRoute.value;
  if (route?.status !== "ready") return [];
  const geographic = route.coordinateSystem === 'bd09ll';
  return route.segments.flatMap(segment => {
    const samples = geographic ? segment.points : mapState.value === 'ready' ? sampleLocalPath(segment.points) : segment.points;
    const parts = [];
    let part = [];
    for (const point of samples) {
      const projected = routeScreenPoint(point, geographic);
      if (finitePoint(projected)) part.push(projected);
      else { if (part.length >= 2) parts.push(part); part = []; }
    }
    if (part.length >= 2) parts.push(part);
    return parts.map((points, index) => ({ ...segment, id: `${segment.id}:${index}`, d: linePath(points),
      delay: `${segment.startProgress * .65}s`, baidu: geographic,
      access: ["origin_access", "facility_access"].includes(segment.kind) }));
  });
});
const selectedRouteClipped = computed(() => selectedPoiRoute.value?.status === 'ready' &&
  selectedPoiRoute.value.coordinateSystem === 'bd09ll' && mapState.value !== 'ready' &&
  selectedPoiRoute.value.segments.some(segment => segment.points.some(point => !finitePoint(bd09ToLocal(point)))));

function selectPoi(poi) {
  pendingPoiFocusRequest = null;
  stopPoiFocusMotion();
  selectedPoi.value = poi;
  emit("poi-select", poi);
}

function dismissPoi() {
  pendingPoiFocusRequest = null;
  stopPoiFocusMotion();
  selectedPoi.value = null;
  emit("poi-dismiss");
}

function retrySelectedPoiRoute() {
  if (selectedPoiRoute.value?.requiresOriginReselection) {
    dismissPoi();
    showNotice("请点击步行道路附近重新选择起点，再选择目的地。");
  } else if (selectedPoi.value) emit("poi-route-retry", selectedPoi.value);
}

function finitePoint(point) {
  return Array.isArray(point) && point.length === 2 && point.every(Number.isFinite);
}

function poiLocalPoint(poi) {
  return finitePoint(poi.point) ? poi.point : finitePoint(poi.bd09) ? bd09ToLocal(poi.bd09) : null;
}

function focusRequestedPoi() {
  const request = pendingPoiFocusRequest;
  if (!request) return;
  const poi = displayPois.value.find(entry => entry.id === request.id);
  if (!poi) {
    pendingPoiFocusRequest = null;
    selectedPoi.value = null;
    return;
  }
  // Fit a completed independent route only on this explicit focus request.
  // Ordinary POI selection keeps its current zoom; camera gestures do not refit.
  if (viewport.value.width <= 1 || viewport.value.height <= 1) return;
  const routePoints = navigationOverviewPoints(props.poiRoute, poi);
  if (mapState.value === "ready" && map && BMap) {
    const coordinate = finitePoint(poi.bd09) ? poi.bd09
      : finitePoint(poi.point) ? localToBd09(poi.point) : null;
    if (!finitePoint(coordinate)) {
      pendingPoiFocusRequest = null;
      selectedPoi.value = null;
      showNotice("该设施缺少可用的地图坐标，暂时无法定位。");
      return;
    }
    let level = map.getZoom();
    if (!Number.isFinite(level)) return;
    let center = new BMap.Point(...coordinate);
    if (routePoints.length) {
      const points = routePoints.map(localToBd09).filter(finitePoint);
      const inset = cppOverviewInsets(viewport.value.width, viewport.value.height);
      const fitted = map.getViewport([...points, coordinate].map(point => new BMap.Point(...point)), {
        margins: [inset.top, inset.right, inset.bottom, inset.left],
      });
      if (Number.isFinite(fitted?.zoom) && fitted.center) {
        const limits = nativeZoomLimits();
        level = Math.min(limits.maximum, Math.max(limits.minimum, fitted.zoom));
        center = fitted.center;
      }
    }
    moveNativePoiCamera(center, level);
    pendingPoiFocusRequest = null;
  } else {
    // BD-09-only cached POIs can also be displayed on the SVG fallback using
    // the prepared calibration. Never treat their coordinates as WGS-84.
    if (!mapAlignment.value && finitePoint(poi.bd09)) loadPreparedBoundary();
    const point = poiLocalPoint(poi);
    if (!point) {
      pendingPoiFocusRequest = null;
      selectedPoi.value = null;
      showNotice("该设施缺少可用的地图坐标，暂时无法定位。");
      return;
    }
    const fitted = navigationOverviewFit(routePoints, viewport.value.width, viewport.value.height);
    moveFallbackPoiCamera(point, fitted);
    // Retain a pending request only while the native SDK is still loading.
    if (mapState.value !== "loading") pendingPoiFocusRequest = null;
  }
  selectedPoi.value = poi;
  nextTick(() => {
    if (!destroyed && selectedPoi.value?.id === poi.id) {
      stageEl.value?.querySelector(".real-poi-marker.is-selected")?.focus({ preventScroll: true });
    }
  });
}

function showNotice(message) {
  notice.value = message;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { notice.value = ""; }, 3200);
}

async function loadFallbackContext() {
  if (!destroyed) context.value = region.context;
}

function scheduleProjection() {
  if (frame) cancelAnimationFrame(frame);
  frame = requestAnimationFrame(() => {
    frame = 0;
    if (!map || !BMap) return;
    constrainNativeViewport();
    liveBoundaryPath.value = boundaryBd09.value ? geometryToSvgPath(
      { type: "Polygon", coordinates: [boundaryBd09.value] },
      ([lng, lat]) => {
        const pixel = mapPointToOverlayPixel([lng, lat]);
        return [pixel.x, pixel.y];
      },
    ) : "";
    projectionVersion.value += 1;
  });
}

let constrainingNative = false;
function constrainNativeViewport() {
  if (constrainingNative || !map || !BMap || !boundaryBd09.value?.length) return;
  const pixels = boundaryBd09.value.map(mapPointToOverlayPixel);
  const xs = pixels.map(p => p.x), ys = pixels.map(p => p.y);
  const west = Math.min(...xs), east = Math.max(...xs);
  const north = Math.min(...ys), south = Math.max(...ys);
  const width = viewport.value.width, height = viewport.value.height;
  const ratio = Math.max(width / (east - west), height / (south - north));
  if (![ratio, west, east, north, south].every(Number.isFinite) || ratio <= 0) return;
  let level = map.getZoom();
  let target = map.getCenter();
  if (ratio > 1.001) {
    level = Math.ceil(level + Math.log2(ratio));
    nativeMinimumZoom.value = level;
    map.setMinZoom?.(level);
  } else {
    const dx = west > 0 ? -west : east < width ? width - east : 0;
    const dy = north > 0 ? -north : south < height ? height - south : 0;
    const unproject = map.pixelToPoint ?? map.overlayPixelToPoint;
    if (!unproject) return;
    if (Math.abs(dx) >= .5 || Math.abs(dy) >= .5) {
      target = unproject.call(map, new BMap.Pixel(width / 2 - dx, height / 2 - dy));
    } else {
      // The official datum grid is nonlinear. Check the viewport in local
      // meters too, rather than trusting only its projected bounding box.
      const samples = [[0,0], [width/2,0], [width,0], [width,height/2],
        [width,height], [width/2,height], [0,height], [0,height/2]].map(([x,y]) => {
        const point = unproject.call(map, new BMap.Pixel(x,y));
        return bd09ToLocal([point.lng, point.lat]);
      });
      if (samples.some(point => !point)) return;
      const correction = coverageCorrection(samples, coverageBounds);
      if (correction.zoomRatio > 1.0001) {
        level = Math.ceil(level + Math.log2(correction.zoomRatio));
        nativeMinimumZoom.value = level;
        map.setMinZoom?.(level);
      } else if (Math.abs(correction.dx) > .05 || Math.abs(correction.dy) > .05) {
        const center = bd09ToLocal([target.lng, target.lat]);
        if (!center) return;
        const coordinate = localToBd09([center[0] + correction.dx, center[1] + correction.dy]);
        if (!coordinate) return;
        target = new BMap.Point(...coordinate);
      } else return;
    }
  }
  constrainingNative = true;
  try { map.centerAndZoom(target, level, { noAnimation: true }); }
  finally { constrainingNative = false; }
  viewZoomFactor.value = clampMapZoomFactor(2 ** (level - baseFittedZoom));
}

function fitBaiduViewport(animate = false) {
  if (!map || !BMap || !displayCornersBd09.value) return;
  const margin = Math.max(16, Math.round(Math.min(viewport.value.width, viewport.value.height) * 0.04));
  const overview = !manualZoom.value && props.zoomTier === "result" && props.analysisMode === "cpp"
    ? cppOverviewPoints(overviewResult.value) : [];
  // A requested result overview needs one fit, not another fit of the same
  // base region first. Its established scale baseline remains unchanged.
  const base = overview.length && baseFittedViewport ? baseFittedViewport
    : map.getViewport(displayCornersBd09.value.map(([lng, lat]) => new BMap.Point(lng, lat)), {
    margins: [margin, margin, margin, margin],
  });
  if (!Number.isFinite(base?.zoom) || !base.center) return;
  baseFittedViewport = base;
  baseFittedZoom = base.zoom;
  const points = overview.length ? [
    ...overview.map(localToBd09), ...visiblePois(overviewResult.value).map(poi => poi.bd09),
  ].filter(point => Array.isArray(point) && point.length === 2 && point.every(Number.isFinite))
    : displayCornersBd09.value;
  const inset = cppOverviewInsets(viewport.value.width, viewport.value.height);
  // Calculate only: setViewport schedules a camera change, so immediately
  // reading getZoom/getCenter after it captures the previous (already scaled)
  // view. Reusing that value makes each tier switch multiply the zoom again.
  const fitted = overview.length ? map.getViewport(points.map(([lng, lat]) => new BMap.Point(lng, lat)), {
    margins: [inset.top, inset.right, inset.bottom, inset.left],
  }) : base;
  if (!Number.isFinite(fitted?.zoom) || !fitted.center) return;
  fittedZoom = fitted.zoom;
  fittedCenter = fitted.center;
  // One absolute camera target, with no preceding queued viewport mutation.
  applyBaiduZoom(animate);
}

function applyBaiduZoom(animate = true) {
  if (!map || !BMap || !Number.isFinite(fittedZoom) || !fittedCenter) return;
  stopPoiFocusMotion();
  // Scale presets must not disable the primary left-button map gesture.
  map.enableDragging?.();
  const candidate = props.candidate?.coordType === "bd09ll" ? props.candidate : null;
  const center = manualZoom.value ? (map.getCenter() ?? fittedCenter)
    : props.zoomTier === "large" && candidate
      ? new BMap.Point(candidate.lng, candidate.lat) : fittedCenter;
  const limits = nativeZoomLimits();
  const zoom = baiduZoomForFactor(
    manualZoom.value ? baseFittedZoom : fittedZoom,
    manualZoom.value ? viewZoomFactor.value : zoomFactor(props.zoomTier),
    limits.minimum,
    limits.maximum,
  );
  viewZoomFactor.value = clampMapZoomFactor(2 ** (zoom - baseFittedZoom));
  if (animate && mapState.value === "ready" && map.flyTo &&
    !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    try {
      map.flyTo(center, zoom, { duration: 420, callback: scheduleProjection });
    } catch {
      map.centerAndZoom(center, zoom, { noAnimation: true, callback: scheduleProjection });
    }
  } else {
    map.centerAndZoom(center, zoom, { noAnimation: true, callback: scheduleProjection });
  }
  scheduleProjection();
}

function handleMapWheel(event) {
  if (event.ctrlKey || !Number.isFinite(event.deltaY) || event.deltaY === 0 ||
    Math.abs(event.deltaX) > Math.abs(event.deltaY)) return;
  // Consume vertical wheel gestures even at either limit, so they never turn pages.
  event.preventDefault();
  pendingPoiFocusRequest = null;
  stopPoiFocusMotion();
  const delta = event.deltaY * (event.deltaMode === 1 ? 16
    : event.deltaMode === 2 ? viewport.value.height : 1);
  const previous = fallbackActive.value
    ? clampMapZoomFactor(fallbackView.value.scale / fallbackFit.value.scale) : viewZoomFactor.value;
  const next = clampMapZoomFactor(previous * 2 ** (-Math.max(-240, Math.min(240, delta)) / 400));
  if (Math.abs(next - previous) < 1e-6) return;

  // Preserve the fallback camera center when leaving an explicitly fitted overview.
  const before = fallbackView.value;
  const center = [(viewport.value.width / 2 - before.translateX) / before.scale,
    (viewport.value.height / 2 - before.translateY) / before.scale];
  viewZoomFactor.value = next;
  manualZoom.value = true;
  if (fallbackActive.value) {
    setFallbackCenter(center);
  }
  // Only one camera write per frame, including rapid mouse/trackpad wheel input.
  if (!wheelFrame) wheelFrame = requestAnimationFrame(() => {
    wheelFrame = 0;
    if (!destroyed && mapState.value === "ready") applyBaiduZoom(false);
  });
}

function zoomMap(direction) {
  handleMapWheel({ deltaY: -direction * 200, deltaX: 0, deltaMode: 0, ctrlKey: false,
    preventDefault() {} });
}

function resetMapViewport() {
  pendingPoiFocusRequest = null;
  stopPoiFocusMotion();
  manualZoom.value = true;
  viewZoomFactor.value = 1;
  fallbackPan.value = { x: 0, y: 0 };
  if (mapState.value === "ready" && map && baseFittedViewport) {
    map.centerAndZoom(baseFittedViewport.center, baseFittedZoom, { noAnimation: true });
    scheduleProjection();
  }
}

function loadPreparedBoundary() {
  try {
    const alignment = createLocalBd09Alignment(preparedMapAsset);
    const corners = displayCornersLocal.map(alignment.toBd09);
    const ring = sampleLocalPath(fallbackRing).map(alignment.toBd09);
    if (corners.some(point => !point) || ring.some(point => !point)) {
      throw new Error("路网范围超出本地坐标校准网格");
    }
    boundaryBd09.value = ring;
    displayCornersBd09.value = corners;
    mapAlignment.value = alignment;
    regionCenterBd09.value = alignment.toBd09([
      (coverageBounds.minX + coverageBounds.maxX) / 2,
      (coverageBounds.minY + coverageBounds.maxY) / 2,
    ]);
    boundaryState.value = "ready";
    boundaryError.value = "";
  } catch (error) {
    boundaryBd09.value = null;
    displayCornersBd09.value = null;
    mapAlignment.value = null;
    boundaryState.value = "error";
    boundaryError.value = error.message;
  }
}

function selectPoint(lng, lat, coordType, localPoint = null) {
  if (props.selectionDisabled) {
    showNotice("当前分析尚未完成，请稍候再选点。");
    return;
  }
  if (coordType === "bd09ll" && !localPoint && boundaryState.value !== "ready") {
    showNotice("选区数据尚未准备好，暂不能在百度底图上选点。");
    return;
  }
  const local = localPoint ?? (coordType === "bd09ll"
    ? bd09ToLocal([lng, lat]) : wgsToLocal([lng, lat], fallbackOrigin));
  if (!local) {
    showNotice("坐标尚未准备好，请稍后再选点。");
    return;
  }
  if (!containsBounds(local, coverageBounds)) {
    showNotice("当前位置超出现有路网数据范围，请在有数据的地区选点。");
    return;
  }
  emit("select", { lng, lat, coordType, local: { x: local[0], y: local[1] } });
  showNotice(props.analysisMode === "cpp"
    ? "起点已选；点击右上角，计算模拟步行范围。"
    : "起点已选；点击右上角，在线计算步行范围。");
}

function handleMapClick(event) {
  if (performance.now() - lastNativeDragAt < 260) return;
  if (event.point && inspectCoverage([event.point.lng, event.point.lat])) return;
  if (event.point) selectPoint(event.point.lng, event.point.lat, "bd09ll");
}

function inspectCoverage(point) {
  if (!props.showBlindZones || !props.coverageView || !point) return false;
  const feature = visibleCoverage.value.find(item => {
    const polygons = item.geometry.type === 'Polygon' ? [item.geometry.coordinates] : item.geometry.coordinates;
    return polygons.some(polygon => pointInPolygon(point, polygon));
  });
  emit('coverage-select', feature?.properties ?? null);
  if (!feature) showNotice('此处没有当前筛选项的覆盖缺失标记。关闭服务覆盖后可重新选起点。');
  return true;
}

function handleFallbackClick(event) {
  if (!fallbackActive.value || suppressFallbackClick ||
    event.target.closest("button, a, .real-map-toast, .real-poi-marker, .real-poi-popover")) return;
  const local = fallbackPointFromClient(event.clientX, event.clientY);
  if (!local) return;
  if (inspectCoverage(localToBd09(local))) return;
  const [lng, lat] = localToWgs(local, fallbackOrigin);
  selectPoint(lng, lat, region.geographicCoordType, local);
}

function fallbackPointFromClient(clientX, clientY) {
  const matrix = contextEl.value?.getScreenCTM();
  if (!matrix) return null;
  const point = new DOMPoint(clientX, clientY).matrixTransform(matrix.inverse());
  return [point.x, point.y];
}

function beginFallbackDrag(event) {
  if ((event.pointerType === "mouse" && event.button !== 0) ||
    event.target.closest("button, a, .real-map-toast, .real-poi-marker, .real-poi-popover")) return;
  pendingPoiFocusRequest = null;
  stopPoiFocusMotion();
  if (!fallbackActive.value) return;
  contextEl.value?.getAnimations().forEach((animation) => animation.finish());
  fallbackDrag = {
    pointerId: event.pointerId,
    startX: event.clientX,
    startY: event.clientY,
    pan: { ...fallbackPan.value },
  };
}

function moveFallbackDrag(event) {
  if (!fallbackDrag || fallbackDrag.pointerId !== event.pointerId) return;
  const dx = event.clientX - fallbackDrag.startX;
  const dy = event.clientY - fallbackDrag.startY;
  if (!fallbackDragging.value && Math.hypot(dx, dy) < 6) return;
  if (!fallbackDragging.value) {
    fallbackDragging.value = true;
    suppressFallbackClick = true;
    stageEl.value?.setPointerCapture(event.pointerId);
    leaveProbe();
  }
  setFallbackPan({ x: fallbackDrag.pan.x + dx, y: fallbackDrag.pan.y + dy });
}

function endFallbackDrag(event) {
  if (event && fallbackDrag?.pointerId !== event.pointerId) return;
  if (event && stageEl.value?.hasPointerCapture?.(event.pointerId)) {
    stageEl.value.releasePointerCapture(event.pointerId);
  }
  if (fallbackDragging.value) setTimeout(() => { suppressFallbackClick = false; }, 0);
  fallbackDrag = null;
  fallbackDragging.value = false;
}

function handlePointerMove(event) {
  moveFallbackDrag(event);
  if (!fallbackDragging.value) moveProbe(event);
}

function moveProbe(event) {
  if (!stageEl.value || !probeEl.value || props.selectionDisabled ||
    (event.pointerType && event.pointerType !== "mouse") || event.buttons > 0 ||
    !window.matchMedia("(hover: hover) and (pointer: fine)").matches ||
    event.target?.closest("button, a, .real-map-toast, .real-poi-marker, .real-poi-popover")) {
    leaveProbe();
    return;
  }
  const bounds = stageEl.value.getBoundingClientRect();
  // This is the ring's centre, not the top-left of a ring/caption flex row.
  const x = event.clientX - bounds.left;
  const y = event.clientY - bounds.top;
  if (probeFrame) cancelAnimationFrame(probeFrame);
  probeFrame = requestAnimationFrame(() => {
    probeEl.value?.style.setProperty("transform", `translate3d(${x}px, ${y}px, 0)`);
    probeFrame = 0;
  });
  probeVisible.value = true;
  if (mapState.value === "ready" && map && BMap) {
    if (!boundaryBd09.value) {
      hoverInside.value = false;
      return;
    }
    const point = (map.pixelToPoint ?? map.overlayPixelToPoint).call(
      map,
      new BMap.Pixel(x, y),
    );
    const local = bd09ToLocal([point.lng, point.lat]);
    hoverInside.value = Boolean(local && containsBounds(local, coverageBounds));
  } else {
    const local = fallbackPointFromClient(event.clientX, event.clientY);
    if (local) hoverInside.value = containsBounds(local, coverageBounds);
  }
}

function leaveProbe() {
  probeVisible.value = false;
  if (probeFrame) cancelAnimationFrame(probeFrame);
  probeFrame = 0;
}

function setupBaidu() {
  // Share an in-flight initialization too, rather than launching another SDK.
  mapSetupPromise ??= initializeBaidu();
  return mapSetupPromise;
}

async function initializeBaidu() {
  // Overlay validation must not prevent a valid base map from opening.
  loadPreparedBoundary();
  if (!regionCenterBd09.value) {
    mapError.value = "本地 BD-09 地图中心缺失，请重新生成地图数据";
    mapState.value = "error";
    await loadFallbackContext();
    return;
  }
  try {
    BMap = await BMapLoader.load({ ak: browserAk, version: "4.0", timeout: 18000 });
    if (destroyed) return;
    await nextTick();
    if (destroyed || !baiduEl.value) return;
    map = new BMap.Map(baiduEl.value, { enableMapClick: false });
    nativeMinimumZoom.value = null;
    map.centerAndZoom(new BMap.Point(...regionCenterBd09.value), 14);
    fittedZoom = map.getZoom();
    baseFittedZoom = fittedZoom;
    fittedCenter = map.getCenter();
    map.enableDragging?.();
    // A single bounded controller handles both the native map and SVG fallback.
    map.disableScrollWheelZoom?.();
    map.disableDoubleClickZoom?.();
    map.disableKeyboard?.();
    map.disablePinchToZoom?.();
    try {
      map.setMapStyle?.({ styleJson: baiduMapStyle });
    } catch {
      console.warn("百度底图样式不可用，继续显示默认底图。");
    }
    map.addEventListener("click", handleMapClick);
    map.addEventListener("dragstart", interruptPoiFocus);
    map.addEventListener("dragend", handleNativeDragEnd);
    map.addEventListener("moving", scheduleProjection);
    map.addEventListener("zooming", scheduleProjection);
    map.addEventListener("moveend", scheduleProjection);
    map.addEventListener("zoomend", scheduleProjection);
    fitBaiduViewport();
    if (boundaryState.value !== "ready") applyBaiduZoom(false);
    mapState.value = "ready";
    scheduleProjection();
  } catch {
    if (destroyed) return;
    console.warn("百度底图初始化失败，已切换到区域包的本地地图预览。");
    mapError.value = "请检查网络、浏览器 AK、服务权限和域名白名单";
    mapState.value = "error";
    await loadFallbackContext();
  }
}

function updateSize() {
  // ResizeObserver tracks layout changes. Preserve the user's
  // zoom and dragged centre; only redraw the viewport-aligned SVG layers.
  if (!stageEl.value?.clientWidth || !stageEl.value.clientHeight) return;
  if (!fallbackFitViewport.value) fallbackFitViewport.value = {
    width: stageEl.value.clientWidth, height: stageEl.value.clientHeight,
  };
  if (stageEl.value.clientWidth === viewport.value.width &&
    stageEl.value.clientHeight === viewport.value.height) return;
  stopPoiFocusMotion();
  viewport.value = {
    width: Math.max(1, stageEl.value.clientWidth),
    height: Math.max(1, stageEl.value.clientHeight),
  };
  if (mapState.value === "ready") scheduleProjection();
}

function handleNativeDragEnd() {
  lastNativeDragAt = performance.now();
  scheduleProjection();
}

function interruptPoiFocus() {
  pendingPoiFocusRequest = null;
  stopPoiFocusMotion();
}

watch([() => props.zoomTier, () => props.overviewRequestId], () => {
  interruptPoiFocus();
  if (wheelFrame) cancelAnimationFrame(wheelFrame);
  wheelFrame = 0;
  manualZoom.value = false;
  viewZoomFactor.value = zoomFactor(props.zoomTier);
  overviewResult.value = props.zoomTier === "result" ? props.analysisResult : null;
  fallbackOverviewViewport.value = { ...viewport.value };
  fallbackPan.value = { x: 0, y: 0 };
  if (mapState.value === "ready") fitBaiduViewport(true);
});
watch(() => props.candidate, () => {
  stopPoiFocusMotion();
  pendingPoiFocusRequest = null;
  selectedPoi.value = null;
  if (props.zoomTier === "large" && !manualZoom.value) {
    fallbackPan.value = { x: 0, y: 0 };
    if (mapState.value === "ready") applyBaiduZoom();
  } else if (mapState.value === "ready") scheduleProjection();
});
watch(() => props.analysisResult, (next, previous) => {
  if ((!next?.analysisId || next.analysisId !== previous?.analysisId) && !props.poiRoute?.independentNavigation) {
    pendingPoiFocusRequest = null;
    selectedPoi.value = null;
  }
  if (mapState.value === "ready") scheduleProjection();
});
watch(() => props.analysisComplete, (complete) => {
  if (!complete && !props.poiRoute?.independentNavigation) {
    pendingPoiFocusRequest = null;
    selectedPoi.value = null;
  }
});
watch(() => props.analysisMode, () => {
  stopPoiFocusMotion();
  pendingPoiFocusRequest = null;
  selectedPoi.value = null;
  notice.value = "";
  leaveProbe();
  overviewResult.value = props.zoomTier === "result" ? props.analysisResult : null;
  if (mapState.value === "ready") scheduleProjection();
});
watch(() => props.selectionDisabled, (disabled) => {
  if (disabled) leaveProbe();
});
watch(() => props.poiFocusRequest, (request) => {
  stopPoiFocusMotion();
  pendingPoiFocusRequest = request;
  focusRequestedPoi();
}, { flush: "post", immediate: true });
watch(() => props.navigationDestination, () => {
  if (selectedPoi.value?.navigation) {
    selectedPoi.value = displayPois.value.find(poi => poi.id === selectedPoi.value.id) ?? null;
  }
  if (pendingPoiFocusRequest) focusRequestedPoi();
}, { flush: "post" });
watch([mapState, viewport], () => {
  if (pendingPoiFocusRequest) focusRequestedPoi();
}, { flush: "post" });
if (viewportPoiCache) {
  stopViewportPoiWatch = watch([projectionVersion, fallbackView, viewport, visiblePoiRank, mapState, mapAlignment],
    scheduleViewportPois, { flush: 'post' });
}
onMounted(() => {
  updateSize();
  scheduleViewportPois();
  observer = new ResizeObserver(updateSize);
  observer.observe(stageEl.value);
  requestAnimationFrame(() => requestAnimationFrame(() => {
    if (!destroyed) fallbackAnimated.value = true;
  }));
  if (browserAk) setupBaidu();
  else {
    loadPreparedBoundary();
    loadFallbackContext();
  }
});
onUnmounted(() => {
  destroyed = true;
  stopPoiFocusMotion();
  viewportPoiCache?.dispose();
  clearTimeout(viewportPoiTimer);
  observer?.disconnect();
  clearTimeout(noticeTimer);
  if (frame) cancelAnimationFrame(frame);
  if (probeFrame) cancelAnimationFrame(probeFrame);
  if (wheelFrame) cancelAnimationFrame(wheelFrame);
  if (map) {
    map.removeEventListener("click", handleMapClick);
    map.removeEventListener("dragstart", interruptPoiFocus);
    map.removeEventListener("dragend", handleNativeDragEnd);
    map.removeEventListener("moving", scheduleProjection);
    map.removeEventListener("zooming", scheduleProjection);
    map.removeEventListener("moveend", scheduleProjection);
    map.removeEventListener("zoomend", scheduleProjection);
    map.destroy?.();
  }
});
</script>

<template>
  <div
    ref="stageEl"
    class="real-map-stage"
    :class="{ 'is-outside': !hoverInside, 'can-pan': fallbackActive, 'is-panning': fallbackDragging, 'is-focusing': !!fallbackMotionView, 'can-animate': fallbackAnimated, 'has-cpp-result': cppSyntheticResult, 'coverage-visible': showBlindZones }"
    role="group"
    aria-label="现有路网数据范围地图，可点击范围内位置设置候选起点"
    @click="handleFallbackClick"
    @pointerdown="beginFallbackDrag"
    @pointermove="handlePointerMove"
    @pointerup="endFallbackDrag"
    @pointercancel="endFallbackDrag"
    @lostpointercapture="endFallbackDrag"
    @pointerleave="leaveProbe"
    @wheel.capture.stop="handleMapWheel"
  >
    <div ref="baiduEl" class="real-baidu-map" :class="{ visible: mapState === 'ready' }" aria-hidden="true"></div>

    <div class="real-map-navigation" @pointerdown.stop @click.stop @dblclick.stop>
      <div class="real-map-zoom-buttons" role="group" aria-label="地图比例尺控制">
        <button type="button" aria-label="放大地图" title="放大" @click="zoomMap(1)">＋</button>
        <button type="button" aria-label="缩小地图" title="缩小" @click="zoomMap(-1)">−</button>
        <button type="button" class="real-map-reset" aria-label="回到路网范围中心" @click="resetMapViewport">复位</button>
      </div>
      <div v-if="scaleBar" class="real-map-scale" :aria-label="`地图比例尺 ${scaleBar.label}`">
        <span>{{ scaleBar.label }}</span><i :style="{ width: `${scaleBar.pixels}px` }"></i>
      </div>
    </div>

    <svg
      v-if="fallbackActive"
      class="real-fallback-svg"
      :viewBox="`0 0 ${viewport.width} ${viewport.height}`"
      preserveAspectRatio="none"
      role="img"
      aria-label="基于公开道路资料的演示区 SVG 轮廓示意"
    >
      <defs>
        <pattern :id="`${blindClipId}-fallback-unknown`" width="12" height="12" patternUnits="userSpaceOnUse">
          <rect width="12" height="12" fill="#7b878b15" /><path d="M0 12L12 0" stroke="#7b878b80" stroke-width="1" />
        </pattern>
        <pattern id="real-map-grid" width="30" height="30" patternUnits="userSpaceOnUse">
          <path d="M 30 0 L 0 0 0 30" fill="none" stroke="#dce8e1" stroke-width=".65" />
        </pattern>
        <clipPath :id="`${blindClipId}-fallback`" clipPathUnits="userSpaceOnUse">
          <path v-if="fallbackDemoResult?.displayArea.type === 'polygon'"
            :d="localAreaPath(fallbackDemoResult)" clip-rule="evenodd" fill-rule="evenodd" />
        </clipPath>
      </defs>
      <rect :width="viewport.width" :height="viewport.height" fill="#eaf0ec" />
      <rect :width="viewport.width" :height="viewport.height" fill="url(#real-map-grid)" opacity=".45" />
      <g ref="contextEl" :style="{ transform: fallbackTransform }" class="real-context">
        <path v-for="feature in contextGroups.waterArea" :key="feature.id" :d="feature.d" :fill-rule="feature.fillRule || 'nonzero'" class="real-water-area" />
        <path v-for="feature in contextGroups.park" :key="feature.id" :d="feature.d" :fill-rule="feature.fillRule || 'nonzero'" class="real-park-area" />
        <path v-for="feature in contextGroups.building" :key="feature.id" :d="feature.d" :fill-rule="feature.fillRule || 'nonzero'" class="real-building" />
        <path v-for="feature in contextGroups.waterLine" :key="feature.id" :d="feature.d" class="real-water-line" />
        <path v-for="feature in contextGroups.roadMajor" :key="`${feature.id}-base`" :d="feature.d" class="real-road-major-base" />
        <path v-for="feature in contextGroups.roadLocal" :key="`${feature.id}-base`" :d="feature.d" class="real-road-local-base" />
        <path v-for="feature in contextGroups.roadMajor" :key="feature.id" :d="feature.d" class="real-road-major" />
        <path v-for="feature in contextGroups.roadLocal" :key="feature.id" :d="feature.d" class="real-road-local" />
        <path v-for="feature in contextGroups.roadPath" :key="feature.id" :d="feature.d" class="real-road-path" />
        <path :d="fallbackBoundary" class="real-boundary-fill" />
        <path :d="fallbackBoundary" class="real-boundary-outline" />
        <g v-if="fallbackDemoResult" class="real-demo-result" aria-hidden="true">
          <circle v-if="analysisMode !== 'cpp' && fallbackDemoResult.displayArea.type === 'circle'" :cx="fallbackDemoResult.displayArea.center.x" :cy="fallbackDemoResult.displayArea.center.y" :r="fallbackDemoResult.displayArea.radius" class="real-demo-area" />
          <path v-else-if="fallbackDemoResult.displayArea.type === 'polygon'" :d="localAreaPath(fallbackDemoResult, renderedDisplayArea(fallbackDemoResult))" class="real-demo-area" fill-rule="evenodd" />
          <path v-for="segment in analysisMode === 'cpp' ? [] : fallbackDemoResult.routeSegments" :key="segment.id" :d="linePath(segment.points)" class="real-demo-route" pathLength="1" :style="{ '--route-delay': routeDelay(segment, fallbackDemoResult) }" />
          <path v-if="analysisMode !== 'cpp' && fallbackDemoResult.accessLink?.length > 2" :d="linePath(fallbackDemoResult.accessLink.points)" class="real-demo-access" />
        </g>
        <g v-if="fallbackDemoResult?.displayArea.type === 'polygon'" class="real-blind-zones"
          :clip-path="`url(#${blindClipId}-fallback)`">
          <path v-for="(zone, index) in fallbackBlindZones" :key="`blind-${index}`" :d="zone.d"
            class="real-blind-zone" :style="blindZoneStyle(zone.properties, 'fallback')" fill-rule="evenodd"
            @click.stop="emit('coverage-select', zone.properties)"><title>{{ coverageDescription(zone.properties, coverageCategory) }}</title></path>
        </g>
      </g>
      <g v-if="fallbackCandidate" :style="{ transform: fallbackCandidateTransform }" class="real-candidate-mark" aria-hidden="true">
        <g class="real-candidate-glyph">
          <circle r="6" class="real-candidate-halo" /><circle r="3.5" class="real-candidate-dot" />
        </g>
      </g>
    </svg>

    <svg
      v-else
      class="real-live-overlay"
      :viewBox="`0 0 ${viewport.width} ${viewport.height}`"
      preserveAspectRatio="none"
      aria-hidden="true"
    >
      <defs>
        <pattern :id="`${blindClipId}-live-unknown`" width="10" height="10" patternUnits="userSpaceOnUse">
          <rect width="10" height="10" fill="#7b878b15" /><path d="M-2 2L2 -2M0 10L10 0M8 12L12 8" stroke="#7b878b80" stroke-width="1" />
        </pattern>
        <clipPath :id="`${blindClipId}-live`" clipPathUnits="userSpaceOnUse">
          <path :d="liveDemoResult?.rawArea || projectedResult?.area || ''" clip-rule="evenodd" fill-rule="evenodd" />
        </clipPath>
      </defs>
      <path v-if="projectedResult?.area" :d="projectedResult.area" class="real-analysis-area" fill-rule="evenodd" />
      <path v-for="(path, index) in projectedResult?.walkways ?? []" :key="`walk-${index}`" :d="path" class="real-analysis-walkway" />
      <path :d="liveBoundaryPath" class="real-live-boundary-fill" fill-rule="evenodd" />
      <path :d="liveBoundaryPath" class="real-live-boundary-outline" />
      <g v-if="liveDemoResult" class="real-demo-result">
        <path :d="liveDemoResult.area" class="real-demo-area" fill-rule="evenodd" />
        <path v-for="segment in liveDemoResult.routes" :key="segment.id" :d="segment.d" class="real-demo-route" pathLength="1" :style="{ '--route-delay': segment.delay }" />
        <path v-for="segment in liveDemoResult.samplingRoutes" :key="`sample-${segment.id}`" :d="segment.d" class="real-sampled-route" pathLength="1" :style="{ '--route-delay': segment.delay }" />
        <path v-for="segment in liveDemoResult.poiRoutes" :key="`poi-${segment.id}`" :d="segment.d" class="real-poi-route" pathLength="1" :style="{ '--route-delay': segment.delay }" />
        <path v-if="analysisMode !== 'cpp' && analysisResult.accessLink?.length > 2" :d="liveDemoResult.access" class="real-demo-access" />
      </g>
      <g v-if="liveDemoResult?.area || projectedResult?.area" class="real-blind-zones"
        :clip-path="`url(#${blindClipId}-live)`">
        <path v-for="(zone, index) in projectedResult?.blindZones ?? []" :key="`blind-${index}`" :d="zone.d"
          class="real-blind-zone" :style="blindZoneStyle(zone.properties, 'live')" fill-rule="evenodd"
          @click.stop="emit('coverage-select', zone.properties)"><title>{{ coverageDescription(zone.properties, coverageCategory) }}</title></path>
      </g>
      <g v-if="liveCandidate" :transform="`translate(${liveCandidate.x} ${liveCandidate.y})`" class="real-candidate-mark">
        <g class="real-candidate-glyph">
          <circle r="6" class="real-candidate-halo" /><circle r="3.5" class="real-candidate-dot" />
        </g>
      </g>
    </svg>

    <svg v-if="selectedRoutePaths.length || projectedEndpoints.length" class="real-cpp-route-layer"
      :viewBox="`0 0 ${viewport.width} ${viewport.height}`" aria-hidden="true">
      <g :key="`${selectedPoiRoute.poiId}:${selectedPoiRoute.sequence}`">
        <path v-for="segment in selectedRoutePaths" :key="`casing-${segment.id}`" :d="segment.d" class="real-cpp-route-casing" />
        <path v-for="segment in selectedRoutePaths" :key="segment.id" :d="segment.d"
          class="real-cpp-selected-route" :class="{ 'is-access': segment.access, 'is-baidu': segment.baidu }"
          :pathLength="segment.access ? undefined : 1" :style="{ '--route-delay': segment.delay }" />
        <g v-for="end in projectedEndpoints" :key="end.name" class="route-projection-point">
          <path v-if="selectedPoiRoute.status !== 'ready' && end.original && end.projected"
            :d="linePath([end.original, end.projected])" class="real-cpp-selected-route is-access" />
          <circle v-if="end.original && end.distance > 0" :cx="end.original[0]" :cy="end.original[1]"
            r="3" fill="white" stroke="#b07754" stroke-width="1.5" />
          <circle v-if="end.projected" :cx="end.projected[0]" :cy="end.projected[1]"
            r="4" fill="#327793" stroke="white" stroke-width="1.5" />
        </g>
      </g>
    </svg>
    <svg v-if="poiMarkers.length" class="real-poi-layer"
      :viewBox="`0 0 ${viewport.width} ${viewport.height}`" role="group" aria-label="生活圈地点与步行目的地">
      <g v-for="poi in poiMarkers" :key="poi.id" class="real-poi-marker"
        :class="{ 'is-selected': selectedPoi?.id === poi.id }" :style="{ '--poi-color': poiStyle(poi).color }"
        :transform="`translate(${poi.pixel[0]} ${poi.pixel[1]})`" tabindex="0" role="button"
        :aria-pressed="selectedPoi?.id === poi.id"
        :aria-label="`${poiStyle(poi).label}：${poi.name}`"
        @pointerdown.stop @click.stop="selectPoi(poi)" @keydown.enter.stop="selectPoi(poi)" @keydown.space.prevent.stop="selectPoi(poi)">
        <title>{{ poi.name }} · {{ poi.navigation ? '步行目的地，入口与通行情况待核实' : poiAccessLabel(poi) }}</title>
        <rect class="real-poi-hit-area" x="-16" y="-16" width="32" height="32" />
        <g v-if="selectedPoi?.id === poi.id" class="real-poi-selection" aria-hidden="true">
          <circle r="19" class="real-poi-selection-ring" />
          <circle :key="poiFocusRequest?.sequence ?? poi.id" r="25" class="real-poi-selection-pulse" />
        </g>
        <g class="real-poi-icon">
          <PoiIcon :category="poi.category" x="-12" y="-12" width="24" height="24" />
        </g>
      </g>
    </svg>
    <div v-if="selectedPoi" class="real-poi-popover" role="status" @pointerdown.stop @click.stop>
      <button type="button" aria-label="关闭地点详情" @click.stop="dismissPoi">×</button>
      <strong>{{ selectedPoi.name }}</strong>
      <span>{{ selectedPoi.navigation ? (selectedPoi.routeEndpoint ? '步行目的地 · 路线终点' : '步行目的地 · 地点') : `${poiStyle(selectedPoi).label} · ${selectedPoi.inventoryOnly ? '区域地点' : '分析地点'}` }}</span>
      <small v-if="selectedPoi.referenceMarker">当前标记为目的地导航参考点。</small>
      <small v-if="selectedPoi.inventoryOnly">尚未计算该地点的步行路线，清单可能不完整。</small>
      <small v-if="selectedPoiRoute?.destinationAccessMode !== 'estimated_straight_line'">地点入口请以现场情况为准。</small>
      <small v-if="selectedPoiRoute?.status === 'loading'">正在查询步行路线…</small>
      <template v-else-if="selectedPoiRoute?.status === 'ready'">
        <strong class="real-cpp-route-summary">{{ (selectedPoiRoute.travelTimeSeconds / 60).toFixed(1) }} 分钟 · {{ Math.round(selectedPoiRoute.lengthMeters) }} 米</strong>
        <small v-if="selectedPoiRoute.algorithm === 'baidu_walking'">百度步行参考路线 · {{ selectedPoiRoute.cacheSource === 'analysis' ? '复用当前分析路线' : selectedPoiRoute.cacheSource === 'shared_cache' ? '使用路线缓存' : '路线查询完成' }}</small>
        <small v-else>{{ selectedPoiRoute.independentNavigation && !selectedPoiRoute.projection ? '区域路网步行路线' : '模拟步行路线' }} · 过街预计等待 {{ Math.round(selectedPoiRoute.crossingWaitSeconds) }} 秒</small>
        <small v-if="!selectedPoiRoute.projection && selectedPoiRoute.destinationAccessMode === 'estimated_straight_line'" class="real-cpp-route-warning">其中约 {{ Math.round(selectedPoiRoute.destinationAccessDistanceMeters) }} 米按直线估算，实际通行可能有差异。</small>
        <small v-if="selectedPoiRoute.withinThreshold === false">这条路线超过 15 分钟。</small>
        <small v-if="selectedRouteClipped">本地底图仅显示已校准范围内的路径；百度预计耗时与距离为全程数据。</small>
      </template>
      <small v-else-if="selectedPoiRoute?.message">{{ selectedPoiRoute.message }}</small>
      <small v-if="selectedPoiRoute?.projection" class="real-cpp-route-warning">
        模拟投影 · {{ projectedEndpoints.map(end => end.distance == null ? end.name + '无附近步道' : end.name + '偏移 ' + Math.round(end.distance) + ' 米').join('，') }}<template v-if="selectedPoiRoute.projection.adjusted">。已选附近互通步道</template>
      </small>
      <button v-if="selectedPoiRoute?.status === 'error'" type="button" class="real-cpp-route-retry" @click.stop="retrySelectedPoiRoute">{{ selectedPoiRoute.requiresOriginReselection ? '重新选择起点' : '重试路线' }}</button>
      <small v-if="selectedPoi.address">{{ selectedPoi.address }}</small>
      <button v-if="selectedPoiRoute?.status !== 'error'" type="button" class="real-poi-navigate"
        :disabled="!candidate || selectionDisabled || selectedPoiRoute?.status === 'loading'"
        :aria-busy="selectedPoiRoute?.status === 'loading'" @click.stop="emit('poi-navigate', selectedPoi)">
        {{ selectedPoiRoute?.status === 'loading' ? '正在规划路线…' : selectedPoiRoute?.independentNavigation && selectedPoiRoute.status === 'ready' ? '查看路线' : '导航到这里' }}
      </button>
      <small v-if="!candidate">请先在地图上选择起点。</small>
    </div>

    <div v-if="analysisResult?.coordinateSystem === 'preview-local-v1'" class="real-demo-legend" aria-label="合成示意图例">
      <span><i :class="cppSyntheticResult ? 'legend-area' : 'legend-circle'"></i>{{ cppSyntheticResult ? '模拟步行范围' : '参考步行范围' }}</span>
      <span v-if="analysisMode === 'cpp'"><i class="legend-cpp-route"></i>{{ selectedPoiRoute?.status === 'ready' ? '选中地点的步行路线' : '选中地点后点击导航' }}</span>
      <span v-else><i class="legend-route"></i>临时路网路线</span>
      <span v-if="selectedPoiRoute?.status === 'ready' && selectedRoutePaths.some(segment => segment.access)"><i class="legend-access"></i>估算接入 · 未核实</span>
    </div>
    <div ref="probeEl" class="real-map-probe" :class="{ visible: probeVisible, outside: !hoverInside }" aria-hidden="true">
      <span class="real-probe-ring"></span><small class="real-probe-caption">{{ mapState === 'ready' && boundaryState !== 'ready' ? '选区未就绪' : hoverInside ? '选起点' : '区外' }}</small>
    </div>
    <p v-if="notice || viewportPoiStatus" class="real-map-toast" role="status">{{ notice || viewportPoiStatus }}</p>
  </div>
</template>
