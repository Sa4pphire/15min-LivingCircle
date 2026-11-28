<script setup>
import { computed, onUnmounted, ref, watch } from "vue";
import RealMapStage from "./RealMapStage.vue";
import LifeCircleReport from "./LifeCircleReport.vue";
import NeighborhoodFooter from "./NeighborhoodFooter.vue";
import NavigationSearch from "./NavigationSearch.vue";
import AgentChatPanel from "./AgentChatPanel.vue";
import { poiCategoryStyles, visiblePois } from "./poiFacilities.js";
import { normalizeCppPoiRoute, requestCppMapAnalysis, requestCppPoiRoute } from "./cppAnalysisClient.js";
import { normalizeSampledPoiRoute, requestSampledMapAnalysis, requestSampledPoiRoute } from "./sampledAnalysisClient.js";
import { requestAgentJourneyRoute, sameAgentContext, sameAgentScope } from "./agentClient.js";
import { createLocalBd09Alignment } from "./mapAsset.js";
import { wgsToLocal } from "./mapGeometry.js";
import { getActiveRegion } from "./regionLoader.js";
import { requestServiceCoverage, serviceLabels, coverageDescription, coverageView,
  missingCountColors } from './serviceCoverage.js';
import { useNavigationSearch } from './useNavigationSearch.js';

const region = getActiveRegion();
const osmRoads = region.source?.provider === 'OpenStreetMap contributors';
const osmPlaces = (region.poiSource ?? region.pois?.source)?.provider === 'OpenStreetMap contributors';
const emit = defineEmits(['choose-region']);
const pageViewport = ref(null);
const detailPage = ref(null);
const activePage = ref(0);
const mapMode = ref("synthetic");
const showBlindZones = ref(false);
const sharedMapMounted = ref(true);
const mapModes = [
  { id: "real", label: "在线计算", description: "暂未开放" },
  { id: "synthetic", label: "合成模拟", description: "用现有区域数据体验步行范围" },
];
const mapZoomTier = ref("medium");
const mapOverviewRequestId = ref(0);
const realCandidate = ref(null);
const realAnalysisResult = ref(null);
const realAnalysisState = ref("idle");
const realAnalysisError = ref("");
const realPoiRoute = ref(null);
const realPoiFocusRequest = ref(null);
let realPoiFocusSequence = 0;
let realPoiRouteAbort;
let realPoiRouteSequence = 0;
let realAnalysisAbort;
const cppCandidate = ref(null);
const cppAnalysisResult = ref(null);
const cppAnalysisState = ref("idle");
const cppAnalysisError = ref("");
const cppPoiFocusRequest = ref(null);
const cppPoiRoute = ref(null);
let cppPoiRouteAbort;
let cppPoiRouteSequence = 0;
let cppPoiFocusSequence = 0;
let cppAnalysisAbort;
const navigationOrigin = computed(() => mapMode.value === 'synthetic' ? cppCandidate.value : realCandidate.value);
const {
  query: navigationQuery, notice: navigationSearchNotice, candidates: navigationCandidates,
  searchState: navigationSearchState, hasMore: navigationHasMore, selectedId: navigationSelectedId,
  route: navigationRoute, destination: navigationDestination, focusRequest: navigationFocusRequest,
  routing: navigationRouting, updateQuery: updateNavigationQuery, search: submitNavigationSearch,
  select: selectNavigationCandidate, navigateMapPoi: navigateToMapPoi, dismiss: dismissNavigation,
} = useNavigationSearch({ region, origin: navigationOrigin, mode: mapMode, onSelect: () => {
  cancelAgentJourney(false);
  clearRealPoiRoute();
  clearCppPoiRoute();
  showBlindZones.value = false;
  goToPage(0);
} });
const showAgentChat = false;
const agentMapError = ref('');
const agentScope = computed(() => ({ regionId: region.id, mode: mapMode.value }));
const agentJourneyState = ref({ phase: 'idle', message: '' });
const agentJourneyDestination = ref(null);
const agentResetVersion = ref(0);
let agentJourneyAbort, agentJourneyCached, agentJourneyScope;
let agentJourneyGeneration = 0, agentJourneyOwned = false;
const agentContext = computed(() => {
  const result = mapMode.value === 'real' ? realAnalysisResult.value : cppAnalysisResult.value;
  const state = mapMode.value === 'real' ? realAnalysisState.value : cppAnalysisState.value;
  if (state !== 'complete' || !result?.analysisId || !Number.isInteger(result.resultRevision) || result.resultRevision < 0) return null;
  return { regionId: region.id, mode: mapMode.value, analysisId: result.analysisId, resultRevision: result.resultRevision };
});
const serviceCoverage = ref(null);
const coverageCategory = ref('all');
const coverageEstimate = ref(false);
const coverageLoading = ref(false);
const coverageError = ref('');
const coverageSelection = ref(null);
let coverageAbort;
const coverageKey = computed(() => JSON.stringify(agentContext.value));
const currentCoverage = computed(() => coverageView(serviceCoverage.value, coverageCategory.value, coverageEstimate.value));
const canEstimateSelection = computed(() => {
  const data = serviceCoverage.value;
  const category = coverageCategory.value;
  return data?.canEstimate && (category === 'all' || (!data.categoryCompleteness[category]
    && data.estimated.properties.assessedCategoryIds.includes(category)));
});
const coverageStatus = computed(() => {
  if (!agentContext.value) return '先生成步行范围，再查看服务覆盖。';
  if (coverageLoading.value) return '正在计算五类地点的服务覆盖…';
  if (coverageError.value) return coverageError.value;
  const view = currentCoverage.value;
  if (!view) return '正在准备服务覆盖数据。';
  if (!view.included.length) return '灰色斜线表示当前类别的数据不足，覆盖情况未知。';
  const result = view.estimated ? '按已收录点位估算。' : '按已完成查询的类别计算。';
  const excluded = view.unknown.map(key => serviceLabels[key]).join('、');
  return result + (excluded ? `${excluded}的数据不足，未计入缺失类别数。` : '')
    + (view.features.length ? '' : '当前筛选下没有可显示的缺口。');
});
async function loadCoverage(online = false) {
  coverageAbort?.abort();
  const context = agentContext.value;
  if (!context || !showBlindZones.value) return;
  const controller = new AbortController();
  coverageAbort = controller;
  coverageLoading.value = true;
  coverageError.value = '';
  coverageSelection.value = null;
  try {
    const result = await requestServiceCoverage(context, { online, signal: controller.signal });
    if (!controller.signal.aborted) serviceCoverage.value = result;
  } catch (error) {
    if (!controller.signal.aborted) coverageError.value = error.message;
  } finally {
    if (coverageAbort === controller) coverageLoading.value = false;
  }
}
watch([coverageKey, showBlindZones], () => {
  coverageAbort?.abort();
  serviceCoverage.value = null;
  coverageLoading.value = false;
  coverageError.value = '';
  coverageSelection.value = null;
  coverageEstimate.value = false;
  if (showBlindZones.value) loadCoverage();
});
watch([coverageCategory, coverageEstimate], () => { coverageSelection.value = null; });
onUnmounted(() => coverageAbort?.abort());
const agentMapBinding = computed(() => {
  const candidate = mapMode.value === 'real' ? realCandidate.value : cppCandidate.value;
  const result = mapMode.value === 'real' ? realAnalysisResult.value : cppAnalysisResult.value;
  const state = mapMode.value === 'real' ? realAnalysisState.value : cppAnalysisState.value;
  return JSON.stringify([region.id, mapMode.value, candidate?.lng, candidate?.lat, candidate?.coordType,
    candidate?.local?.x, candidate?.local?.y, state, result?.analysisId, result?.resultRevision]);
});
const agentResetKey = computed(() => JSON.stringify([region.id, mapMode.value, agentResetVersion.value]));
watch(agentMapBinding, () => {
  // The assistant's own selection and analysis belong to the same dialogue.
  // User changes still invalidate it immediately, including direct mode changes.
  if (agentJourneyOwned && sameAgentScope(agentJourneyScope, agentScope.value)) return;
  cancelAgentJourney(false);
  agentResetVersion.value += 1;
}, { flush: 'sync' });
let pageWheelDistance = 0;
let pageTurnTimer;
let pageTurning = false;

function chooseRealPoint(point) {
  cancelAgentJourney(false);
  clearRealPoiRoute();
  realPoiFocusRequest.value = null;
  realAnalysisAbort?.abort();
  realCandidate.value = point;
  realAnalysisResult.value = null;
  realAnalysisState.value = "idle";
  realAnalysisError.value = "";
}

async function runRealAnalysis() {
  cancelAgentJourney(false);
  if (!realCandidate.value?.local || realAnalysisState.value === "running") return;
  clearRealPoiRoute();
  realAnalysisAbort?.abort();
  const controller = new AbortController();
  realAnalysisAbort = controller;
  realAnalysisResult.value = null;
  realAnalysisError.value = "";
  realAnalysisState.value = "running";
  try {
    const result = await requestSampledMapAnalysis(
      realCandidate.value,
      { signal: controller.signal, regionId: region.id, packageVersionId: region.packageVersionId },
    );
    if (controller.signal.aborted) return;
    realAnalysisResult.value = result;
    realAnalysisState.value = "complete";
  } catch (error) {
    if (controller.signal.aborted) return;
    realAnalysisState.value = "error";
    realAnalysisError.value = "这次计算没有完成，请重新选点后再试。";
    console.warn("真实区域合成分析失败。", error);
  }
}

function clearRealPoiRoute() {
  realPoiRouteAbort?.abort();
  realPoiRouteAbort = null;
  realPoiRouteSequence += 1;
  realPoiRoute.value = null;
}

async function selectRealPoi(poi) {
  const target = visiblePois(realAnalysisResult.value).find(entry => entry.id === poi?.id);
  if (!target || mapMode.value !== 'real') return;
  if (realPoiRoute.value?.poiId === target.id && ['loading', 'ready'].includes(realPoiRoute.value.status)) return;
  clearRealPoiRoute();
  const analysisId = realAnalysisResult.value.analysisId;
  if (!analysisId) {
    realPoiRoute.value = { poiId: target.id, status: 'error', message: '请先重新计算步行范围，再查看路线。' };
    return;
  }
  const sequence = realPoiRouteSequence;
  const controller = new AbortController();
  realPoiRouteAbort = controller;
  realPoiRoute.value = { poiId: target.id, status: 'loading', algorithm: 'baidu_walking' };
  let timedOut = false;
  const timeout = setTimeout(() => { timedOut = true; controller.abort(); }, 30_000);
  try {
    const route = await requestSampledPoiRoute({ analysisId, poiId: target.id }, { signal: controller.signal });
    if (sequence !== realPoiRouteSequence || controller.signal.aborted) return;
    realPoiRoute.value = { ...route, sequence };
  } catch (error) {
    if (sequence !== realPoiRouteSequence || (controller.signal.aborted && !timedOut)) return;
    realPoiRoute.value = { poiId: target.id, status: 'error', algorithm: 'baidu_walking',
      message: timedOut ? '百度路线查询超时，请稍后重试。'
        : String(error?.message).includes('ROUTE_CONTEXT_EXPIRED') ? '这个结果已过期，请重新计算步行范围。'
        : '百度步行路线暂时无法获取，请稍后重试。' };
  } finally {
    clearTimeout(timeout);
    if (sequence === realPoiRouteSequence) realPoiRouteAbort = null;
  }
}

function selectMapPoi(poi) {
  // Opening a map card must not start a route. Cancel work for another target
  // so a late reply cannot move the map away from the card just selected.
  if (poi?.id === navigationDestination.value?.id || poi?.id === agentJourneyDestination.value?.id) return;
  const reportRoute = mapMode.value === 'real' ? realPoiRoute.value : cppPoiRoute.value;
  if (poi?.id === reportRoute?.poiId) return;
  cancelAgentJourney(false);
  // Clearing navigation must not reveal a previous report's focus request.
  realPoiFocusRequest.value = null;
  cppPoiFocusRequest.value = null;
  dismissNavigation();
  clearRealPoiRoute();
  clearCppPoiRoute();
}

function navigateMapPoi(poi) {
  if (poi?.id === agentJourneyDestination.value?.id && agentJourneyCached) {
    showAgentJourneyRoute(agentJourneyCached);
    return;
  }
  void navigateToMapPoi(poi);
}

function retryMapPoiRoute(poi) {
  if (poi?.id === navigationDestination.value?.id) {
    void navigateToMapPoi(poi);
    return;
  }
  dismissNavigation();
  if (poi?.id === agentJourneyDestination.value?.id && agentJourneyCached) {
    showAgentJourneyRoute(agentJourneyCached);
    return;
  }
  if (mapMode.value === 'real') void selectRealPoi(poi);
  else void selectCppPoi(poi);
}

function dismissMapPoi() {
  dismissNavigation();
  if (mapMode.value === 'real') clearRealPoiRoute();
  else clearCppPoiRoute();
}

function chooseCppPoint(point) {
  cancelAgentJourney(false);
  if (cppAnalysisState.value === "running") return;
  clearCppPoiRoute();
  cppPoiFocusRequest.value = null;
  cppAnalysisAbort?.abort();
  cppCandidate.value = point;
  cppAnalysisResult.value = null;
  if (mapZoomTier.value === "result") mapZoomTier.value = "medium";
  cppAnalysisState.value = "idle";
  cppAnalysisError.value = "";
}

async function runCppAnalysis(refreshPois = false) {
  cancelAgentJourney(false);
  if (!cppCandidate.value?.local || cppAnalysisState.value === "running") return;
  clearCppPoiRoute();
  cppPoiFocusRequest.value = null;
  cppAnalysisAbort?.abort();
  const controller = new AbortController();
  cppAnalysisAbort = controller;
  cppAnalysisResult.value = null;
  cppAnalysisError.value = "";
  cppAnalysisState.value = "running";
  try {
    const result = await requestCppMapAnalysis({ origin: cppCandidate.value.local,
      includePois: true, refreshPois: refreshPois === true },
      { signal: controller.signal,
        onResult: (partial, { complete }) => {
          if (controller.signal.aborted) return;
          cppAnalysisResult.value = partial;
          cppAnalysisState.value = complete ? "complete" : "enriching";
        } });
    if (controller.signal.aborted) return;
    cppAnalysisResult.value = result;
    cppAnalysisState.value = "complete";
  } catch (error) {
    if (controller.signal.aborted) return;
    cppAnalysisState.value = cppAnalysisResult.value ? "complete" : "error";
    cppAnalysisError.value = String(error?.message).includes("ORIGIN_NOT_ON_WALKWAY")
      ? "这个起点离可走的道路太远，请在道路附近重新选点。"
      : "这次计算没有完成，请稍后重试。";
    console.warn("合成路网 C++ 分析失败。", error);
  }
}

function showCppPoiOnMap(poi) {
  // Resolve by ID from the current report, not a stale list item or its name.
  const target = visiblePois(cppAnalysisResult.value).find(entry => entry.id === poi?.id);
  if (!target) return;
  cancelAgentJourney(false);
  dismissNavigation();
  switchMapMode("synthetic");
  cppPoiFocusRequest.value = { id: target.id, sequence: ++cppPoiFocusSequence };
  goToPage(0);
  void selectCppPoi(target);
}

function showReportPoiOnMap(poi) {
  if (mapMode.value === 'synthetic') { showCppPoiOnMap(poi); return; }
  const target = visiblePois(realAnalysisResult.value).find(entry => entry.id === poi?.id);
  if (!target) return;
  cancelAgentJourney(false);
  dismissNavigation();
  realPoiFocusRequest.value = { id: target.id, sequence: ++realPoiFocusSequence };
  goToPage(0);
  void selectRealPoi(target);
}

function showAgentRoute({ context, action }) {
  agentMapError.value = '';
  if (!sameAgentContext(context, agentContext.value)) {
    agentMapError.value = '地图分析已变化，请在当前分析中重新询问路线。';
    return;
  }
  const result = context.mode === 'real' ? realAnalysisResult.value : cppAnalysisResult.value;
  const target = visiblePois(result).find(entry => entry.id === action?.poiId);
  if (action?.type !== 'show_route' || !target || action.route?.status !== 'ready') {
    agentMapError.value = '这条路线不属于当前可展示的设施，请重新询问。';
    return;
  }
  try {
    // Validate and localize the authoritative result; do not request the route again.
    const expected = { analysisId: context.analysisId, poiId: target.id };
    if (context.mode === 'real') {
      const route = normalizeSampledPoiRoute(action.route, expected);
      cancelAgentJourney(false);
      dismissNavigation();
      clearRealPoiRoute();
      realPoiFocusRequest.value = { id: target.id, sequence: ++realPoiFocusSequence };
      realPoiRoute.value = { ...route, sequence: realPoiRouteSequence };
    } else {
      const route = normalizeCppPoiRoute(action.route, expected);
      cancelAgentJourney(false);
      dismissNavigation();
      clearCppPoiRoute();
      cppPoiFocusRequest.value = { id: target.id, sequence: ++cppPoiFocusSequence };
      cppPoiRoute.value = { ...route, sequence: cppPoiRouteSequence };
    }
    showBlindZones.value = false;
    goToPage(0);
  } catch {
    agentMapError.value = '路线数据无法用于当前地图，请重新计算生活圈后再试。';
  }
}

function journeyLocalPoint(place) {
  let point;
  if (place.coordType === 'bd09ll' && region.alignment) {
    point = createLocalBd09Alignment(region.alignment).toLocal([place.lng, place.lat]);
  } else if (place.coordType === region.geographicCoordType) {
    point = wgsToLocal([place.lng, place.lat], region.geographicOrigin);
  }
  if (!Array.isArray(point) || point.length !== 2 || !point.every(Number.isFinite)) {
    throw new Error('该地点缺少当前地图可用的坐标校准，请切换到支持的区域后重试。');
  }
  return point;
}

function journeyDestination(place) {
  return { id: place.id, name: place.name, address: place.address, navigation: true,
    category: 'navigation_destination', point: journeyLocalPoint(place),
    bd09: place.coordType === 'bd09ll' ? [place.lng, place.lat] : null };
}

function cancelAgentJourney(resetDialogue = true) {
  const owned = agentJourneyOwned;
  agentJourneyGeneration += 1;
  agentJourneyAbort?.abort();
  agentJourneyAbort = null;
  if (owned) {
    // Cancelling polling does not revoke a job already admitted by the server.
    const real = agentJourneyScope?.mode === 'real';
    const state = real ? realAnalysisState : cppAnalysisState;
    const result = real ? realAnalysisResult : cppAnalysisResult;
    if (['running', 'enriching'].includes(state.value)) {
      result.value = null;
      state.value = 'idle';
    }
  }
  agentJourneyOwned = false;
  agentJourneyScope = null;
  agentJourneyCached = null;
  agentJourneyDestination.value = null;
  agentJourneyState.value = { phase: 'idle', message: '' };
  if (owned && resetDialogue !== false) agentResetVersion.value += 1;
}

function showAgentJourneyRoute({ context, action }) {
  if (!sameAgentContext(context, agentContext.value) || action?.type !== 'show_journey_route'
      || !sameAgentContext(action.context, context)) {
    agentMapError.value = '地图分析已变化，请重新规划这段路线。';
    return;
  }
  try {
    const destination = journeyDestination(action.destination);
    const expected = { analysisId: context.analysisId, poiId: destination.id };
    const route = context.mode === 'real' ? normalizeSampledPoiRoute(action.route, expected)
      : normalizeCppPoiRoute(action.route, expected);
    dismissNavigation();
    agentJourneyDestination.value = destination;
    agentJourneyCached = { context, action };
    if (context.mode === 'real') {
      clearRealPoiRoute();
      realPoiFocusRequest.value = { id: destination.id, sequence: ++realPoiFocusSequence };
      realPoiRoute.value = { ...route, sequence: realPoiRouteSequence };
    } else {
      clearCppPoiRoute();
      cppPoiFocusRequest.value = { id: destination.id, sequence: ++cppPoiFocusSequence };
      cppPoiRoute.value = { ...route, sequence: cppPoiRouteSequence };
    }
    agentMapError.value = '';
    showBlindZones.value = false;
    goToPage(0);
  } catch (error) {
    agentMapError.value = error.message || '这条路线无法用于当前地图，请重新规划。';
  }
}

async function startAgentJourney({ action, conversationId }) {
  if (action?.type !== 'start_journey' || !sameAgentScope(action.scope, agentScope.value)) {
    agentMapError.value = '地图区域或模式已变化，请重新询问起终点。';
    return;
  }
  dismissNavigation();
  cancelAgentJourney(false);
  const sequence = ++agentJourneyGeneration;
  const controller = new AbortController();
  const scope = { ...action.scope };
  agentJourneyAbort = controller;
  agentJourneyScope = scope;
  agentJourneyOwned = true;
  const current = () => sequence === agentJourneyGeneration && !controller.signal.aborted
    && sameAgentScope(scope, agentScope.value);
  agentMapError.value = '';
  agentJourneyState.value = { phase: 'analyzing', planId: action.planId,
    message: `已定位${action.origin.name}，正在计算生活圈；完成后查询到${action.destination.name}的路线。` };
  try {
    const local = journeyLocalPoint(action.origin);
    const candidate = { lng: action.origin.lng, lat: action.origin.lat, coordType: action.origin.coordType,
      local: { x: local[0], y: local[1] } };
    agentJourneyDestination.value = journeyDestination(action.destination);
    clearRealPoiRoute();
    clearCppPoiRoute();
    goToPage(0);
    showBlindZones.value = false;
    let result;
    if (scope.mode === 'real') {
      realAnalysisAbort?.abort();
      realCandidate.value = candidate;
      realAnalysisResult.value = null;
      realAnalysisError.value = '';
      realAnalysisState.value = 'running';
      realAnalysisAbort = controller;
      result = await requestSampledMapAnalysis(candidate, { signal: controller.signal, regionId: region.id,
        packageVersionId: region.packageVersionId });
      if (!current()) return;
      realAnalysisResult.value = result;
      realAnalysisState.value = 'complete';
    } else {
      cppAnalysisAbort?.abort();
      cppCandidate.value = candidate;
      cppAnalysisResult.value = null;
      cppAnalysisError.value = '';
      cppAnalysisState.value = 'running';
      cppAnalysisAbort = controller;
      result = await requestCppMapAnalysis({ origin: candidate.local, includePois: true }, {
        signal: controller.signal,
        onResult: (partial, { complete }) => {
          if (!current()) return;
          cppAnalysisResult.value = partial;
          cppAnalysisState.value = complete ? 'complete' : 'enriching';
        },
      });
      if (!current()) return;
      cppAnalysisResult.value = result;
      cppAnalysisState.value = 'complete';
    }
    const context = { ...scope, analysisId: result.analysisId, resultRevision: result.resultRevision };
    agentJourneyState.value = { phase: 'routing', planId: action.planId, message: '生活圈已完成，正在查询起点到终点的步行路线…' };
    const response = await requestAgentJourneyRoute({ conversationId, planId: action.planId, context }, { signal: controller.signal });
    if (!current() || !sameAgentContext(context, agentContext.value)) return;
    showAgentJourneyRoute({ context, action: response.mapAction });
    if (agentMapError.value) throw new Error(agentMapError.value);
    agentJourneyState.value = { phase: 'complete', planId: action.planId, message: response.reply, action: response.mapAction };
  } catch (error) {
    if (!current()) return;
    const state = scope.mode === 'real' ? realAnalysisState : cppAnalysisState;
    const analysisError = scope.mode === 'real' ? realAnalysisError : cppAnalysisError;
    if (['running', 'enriching'].includes(state.value)) {
      state.value = 'error';
      analysisError.value = error.message || '自动分析未完成，请重新规划。';
    }
    agentJourneyState.value = { phase: 'error', planId: action.planId,
      message: error.message || '这次规划没有完成，请检查地点后重新询问。' };
  } finally {
    if (sequence === agentJourneyGeneration) {
      agentJourneyOwned = false;
      agentJourneyAbort = null;
    }
  }
}

function showReportServices() {
  showBlindZones.value = true;
  goToPage(0);
}

function clearCppPoiRoute() {
  cppPoiRouteAbort?.abort();
  cppPoiRouteAbort = null;
  cppPoiRouteSequence += 1;
  cppPoiRoute.value = null;
}

async function selectCppPoi(poi) {
  const target = visiblePois(cppAnalysisResult.value).find(entry => entry.id === poi?.id);
  if (!target || mapMode.value !== "synthetic") return;
  clearCppPoiRoute();
  const analysisId = cppAnalysisResult.value.analysisId;
  if (!analysisId) {
    cppPoiRoute.value = { poiId: target.id, status: "error", message: "请重新计算等时圈后再规划设施路径。" };
    return;
  }
  const sequence = cppPoiRouteSequence;
  const controller = new AbortController();
  cppPoiRouteAbort = controller;
  cppPoiRoute.value = { poiId: target.id, status: "loading" };
  let timedOut = false;
  const timeout = setTimeout(() => { timedOut = true; controller.abort(); }, 30_000);
  try {
    const route = await requestCppPoiRoute({ analysisId, poiId: target.id }, { signal: controller.signal });
    if (sequence !== cppPoiRouteSequence || controller.signal.aborted) return;
    cppPoiRoute.value = { ...route, sequence };
  } catch (error) {
    if (sequence !== cppPoiRouteSequence || (controller.signal.aborted && !timedOut)) return;
    cppPoiRoute.value = { poiId: target.id, status: "error",
      message: timedOut ? "路径计算超时，请稍后重试。" : String(error?.message).includes("ROUTE_CONTEXT_EXPIRED")
        ? "该分析已过期，请重新计算等时圈。" : "路径暂时无法生成，请确认后端与最新 C++ 引擎已启动。" };
  } finally {
    clearTimeout(timeout);
    if (sequence === cppPoiRouteSequence) cppPoiRouteAbort = null;
  }
}

watch(mapMode, mode => {
  if (mode !== 'synthetic') clearCppPoiRoute();
  if (mode !== 'real') { clearRealPoiRoute(); realPoiFocusRequest.value = null; }
});

function switchMapMode(mode) {
  if (mode !== "synthetic") return;
  showBlindZones.value = false;
  if (mapMode.value === mode) return;
  cancelAgentJourney(false);
  if (mapZoomTier.value === "result") mapZoomTier.value = "medium";
  mapMode.value = mode;
}

function toggleBlindZones() {
  showBlindZones.value = !showBlindZones.value;
}

function goToPage(index) {
  const targetPage = Math.min(1, Math.max(0, index));
  if (!pageViewport.value) return;
  pageWheelDistance = 0;
  if (targetPage === activePage.value && Math.abs(pageViewport.value.scrollTop - targetPage * pageViewport.value.clientHeight) < 2) return;
  pageTurning = true;
  activePage.value = targetPage;
  clearTimeout(pageTurnTimer);
  pageViewport.value.scrollTo({
    top: targetPage === 0 ? 0 : detailPage.value?.offsetTop ?? pageViewport.value.clientHeight,
    behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
  });
  pageTurnTimer = setTimeout(() => { pageTurning = false; }, 720);
}

function syncPage() {
  if (!pageViewport.value) return;
  activePage.value = pageViewport.value.scrollTop >= pageViewport.value.clientHeight / 2 ? 1 : 0;
}

function handlePageWheel(event) {
  if (event.ctrlKey || Math.abs(event.deltaX) > Math.abs(event.deltaY)) return;
  // The map owns wheel gestures. Let Baidu zoom the live map instead of the
  // page-level snap scroller stealing the gesture.
  if (event.target instanceof Element && event.target.closest(".real-map-stage")) return;
  const delta = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? window.innerHeight : 1);
  if (!delta) return;
  const scroller = event.target instanceof Element
    ? event.target.closest(".detail-scroll") : null;
  if (scroller) {
    const remaining = scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop;
    if ((delta > 0 && remaining > 2) || (delta < 0 && scroller.scrollTop > 2)) {
      pageWheelDistance = 0;
      return;
    }
  }
  event.preventDefault();
  if (pageTurning) return;
  if (Math.sign(delta) !== Math.sign(pageWheelDistance)) pageWheelDistance = 0;
  pageWheelDistance += delta;
  if (Math.abs(pageWheelDistance) < 150) return;
  goToPage(activePage.value + Math.sign(pageWheelDistance));
}

function handlePageKeydown(event) {
  if (event.target instanceof Element && event.target.closest(".detail-scroll, input, select, textarea")) return;
  if (event.key === "PageDown" || event.key === "ArrowDown") {
    event.preventDefault();
    goToPage(1);
  } else if (event.key === "PageUp" || event.key === "ArrowUp") {
    event.preventDefault();
    goToPage(0);
  }
}

onUnmounted(() => {
  cancelAgentJourney(false);
  clearRealPoiRoute();
  clearCppPoiRoute();
  clearCppPoiRoute();
  realAnalysisAbort?.abort();
  cppAnalysisAbort?.abort();
  clearTimeout(pageTurnTimer);
});
</script>

<template>
  <div ref="pageViewport" class="app-shell" @wheel="handlePageWheel" @scroll.passive="syncPage" @keydown="handlePageKeydown">
    <section class="book-page map-page" aria-label="地图演示页">
    <header class="app-header">
      <div class="brand-lockup">
        <div class="brand-mark" aria-hidden="true">
          <svg viewBox="0 0 36 36" fill="none">
            <path d="M18 4.5c7.5 0 13.5 6 13.5 13.5S25.5 31.5 18 31.5 4.5 25.5 4.5 18 10.5 4.5 18 4.5Z" stroke="currentColor" stroke-width="1.5" />
            <path d="M18 9.5c4.7 0 8.5 3.8 8.5 8.5s-3.8 8.5-8.5 8.5-8.5-3.8-8.5-8.5 3.8-8.5 8.5-8.5Z" stroke="currentColor" stroke-width="1.5" stroke-dasharray="3 3" />
            <circle cx="18" cy="18" r="3.2" fill="currentColor" />
          </svg>
        </div>
        <div>
          <h1 class="brand-title" aria-label="Vision China Terminal（VCT）"><span class="brand-name-full">Vision China Terminal</span><span class="brand-name-short">VCT</span></h1>
          <div class="brand-subtitle">15 分钟可达性体检 · 演示版</div>
        </div>
      </div>
      <div class="header-message">
        <strong>从一个起点，看见城市的日常半径。</strong>
        <span>{{ region.name }}</span>
      </div>
      <div class="header-right">
        <button type="button" class="header-nav-button region-switch-button" @click="emit('choose-region')">切换区域</button>
        <button type="button" class="header-nav-button" @click="goToPage(1)">查看结果 <span aria-hidden="true">↓</span></button>
        <a class="header-contact" href="https://github.com/Sa4pphire" target="_blank" rel="noopener noreferrer" aria-label="在 GitHub 联系项目作者">联系 <span class="github-label">/ GitHub</span> <span aria-hidden="true">↗</span></a>
      </div>
    </header>

    <main class="dashboard">
      <section class="map-column" aria-label="生活圈地图">
        <div class="map-frame">
          <div class="map-topline">
            <button v-if="mapMode === 'real'" type="button" class="analyze-button map-analyze-button real-mode-action" :class="{ 'is-running': realAnalysisState === 'running', 'is-complete': realAnalysisState === 'complete' }" :disabled="!realCandidate || realAnalysisState === 'running'" @click="runRealAnalysis">
              <span class="button-label">{{ !realCandidate ? '先在地图选点' : realAnalysisState === 'running' ? '正在计算…' : realAnalysisState === 'complete' ? '重新计算范围' : '计算 15 分钟范围' }}</span><span class="button-arrow" aria-hidden="true">{{ realAnalysisState === 'complete' ? '✓' : realAnalysisState === 'running' ? '◌' : '↗' }}</span>
            </button>
            <button v-else-if="mapMode === 'synthetic'" type="button" class="analyze-button map-analyze-button real-mode-action"
              :class="{ 'is-running': cppAnalysisState === 'running', 'is-complete': cppAnalysisState === 'complete' }"
              :disabled="!cppCandidate || cppAnalysisState === 'running'" @click="runCppAnalysis">
              <span class="button-label">{{ !cppCandidate ? '先在地图选点' : cppAnalysisState === 'running' ? '正在计算…' : cppAnalysisResult ? '重新计算范围' : '计算 15 分钟范围' }}</span>
              <span class="button-arrow" aria-hidden="true">{{ cppAnalysisState === 'complete' ? '✓' : cppAnalysisState === 'running' ? '◌' : '↗' }}</span>
            </button>
          </div>

          <div class="map-canvas">
            <Transition name="map-mode">
              <RealMapStage v-if="sharedMapMounted"
                :analysis-mode="mapMode === 'synthetic' ? 'cpp' : 'preview'"
                :candidate="mapMode === 'synthetic' ? cppCandidate : realCandidate"
                :analysis-result="mapMode === 'synthetic' ? cppAnalysisResult : realAnalysisResult"
                :analysis-complete="mapMode === 'synthetic' ? cppAnalysisState === 'complete' : realAnalysisState === 'complete'"
                :zoom-tier="mapZoomTier" :overview-request-id="mapOverviewRequestId"
                :show-blind-zones="showBlindZones"
                :coverage-view="currentCoverage" :coverage-category="coverageCategory"
                @coverage-select="coverageSelection = $event"
                :poi-focus-request="navigationFocusRequest || (mapMode === 'synthetic' ? cppPoiFocusRequest : realPoiFocusRequest)"
                :poi-route="navigationRoute || (mapMode === 'synthetic' ? cppPoiRoute : realPoiRoute)"
                :navigation-destination="navigationDestination || agentJourneyDestination"
                :selection-disabled="mapMode === 'synthetic' && cppAnalysisState === 'running'"
                @poi-select="selectMapPoi" @poi-navigate="navigateMapPoi"
                @poi-route-retry="retryMapPoiRoute" @poi-dismiss="dismissMapPoi"
                @select="mapMode === 'synthetic' ? chooseCppPoint($event) : chooseRealPoint($event)" />
            </Transition>
            <!-- Replay a light reveal without remounting the shared base map. -->
            <div :key="mapMode" class="map-mode-wash" aria-hidden="true"></div>
            <aside v-if="showBlindZones" class="service-coverage-panel" aria-label="五类地点服务覆盖"
              @pointerdown.stop @click.stop @dblclick.stop @wheel.stop>
              <strong>五类地点服务覆盖</strong>
              <label>查看 <select v-model="coverageCategory">
                <option value="all">综合覆盖</option>
                <option v-for="(label, key) in serviceLabels" :key="key" :value="key">{{ label }}</option>
              </select></label>
              <p role="status">{{ coverageStatus }}</p>
              <p v-if="serviceCoverage" class="coverage-counts" aria-label="本次覆盖计算的候选地点数">
                <span v-for="(label, key) in serviceLabels" :key="key">{{ label }} {{ serviceCoverage.categoryCounts[key] }} · {{ serviceCoverage.categoryCompleteness[key] ? '查询完整' : '待补齐' }}</span>
              </p>
              <label v-if="canEstimateSelection">
                <input type="checkbox" v-model="coverageEstimate">按已收录点位估算覆盖
              </label>
              <div v-if="currentCoverage?.included.length" class="coverage-legend">
                <template v-if="coverageCategory === 'all'">
                  <span v-for="n in currentCoverage.included.length" :key="n"><i :style="{ background: missingCountColors[n - 1] }"></i>缺 {{ n }} 类</span>
                </template>
                <span v-else><i :style="{ background: poiCategoryStyles[coverageCategory].color }"></i>{{ serviceLabels[coverageCategory] }}服务半径外</span>
              </div>
              <button v-if="coverageError" type="button" @click="loadCoverage()">重新读取覆盖数据</button>
              <button v-else-if="serviceCoverage && serviceCoverage.metadata?.dataSource !== 'region_package' && !serviceCoverage.complete"
                type="button" :disabled="coverageLoading" @click="loadCoverage(true)">在线补充查询</button>
              <small v-if="serviceCoverage">服务半径为直线 {{ serviceCoverage.serviceRadiusMeters }} 米，含步行范围边缘附近的地点。实际步行距离取决于路网和入口。</small>
              <p v-if="coverageSelection">{{ coverageDescription(coverageSelection, coverageCategory) }}</p>
            </aside>
            <div class="map-mode-controls"
              @pointerdown.stop @click.stop @dblclick.stop>
              <div class="map-mode-switch" role="group" aria-label="地图展示模式"
                :style="{ '--mode-index': mapModes.findIndex(mode => mode.id === mapMode), '--mode-count': mapModes.length }">
                <span class="map-mode-indicator" aria-hidden="true"></span>
                <button v-for="mode in mapModes" :key="mode.id" type="button" :title="`${mode.label}：${mode.description}`" :aria-label="mode.label"
                  :disabled="mode.id === 'real'" :aria-pressed="mapMode === mode.id" :class="{ active: mapMode === mode.id }"
                  @click="switchMapMode(mode.id)">
                  <svg class="map-control-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                    stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <template v-if="mode.id === 'real'">
                      <circle cx="12" cy="12" r="9" /><ellipse cx="12" cy="12" rx="4" ry="9" /><path d="M3 12h18" />
                    </template>
                    <template v-else>
                      <path d="m3 8 9-5 9 5-9 5-9-5Zm0 4 9 5 9-5M3 16l9 5 9-5" />
                    </template>
                  </svg>
                </button>
              </div>
            </div>
            <div class="map-visibility-controls" @pointerdown.stop @click.stop @dblclick.stop>
              <button type="button" class="map-round-control map-blind-toggle" role="switch" aria-label="盲区显示" title="盲区显示"
                :aria-checked="showBlindZones" :class="{ 'is-on': showBlindZones }"
                @click="toggleBlindZones">
                <svg class="map-control-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                  stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M2.5 12s3.4-6 9.5-6 9.5 6 9.5 6-3.4 6-9.5 6-9.5-6-9.5-6Z" />
                  <circle cx="12" cy="12" r="2.6" />
                </svg>
              </button>
            </div>
            <div class="map-compass" aria-hidden="true"><span>北</span><i></i></div>
            <div v-if="mapMode === 'real' && realAnalysisResult" class="real-route-legend" aria-label="在线计算路线图例">
              <span><i class="legend-sampled-route"></i>步行参考路线 {{ realAnalysisResult.summary.samplingRouteCount }}</span>
              <span v-if="realPoiRoute?.status === 'ready'"><i class="legend-poi-route"></i>选中设施的百度步行路线</span>
              <span v-else><i class="legend-poi-route"></i>地点参考路线 {{ realAnalysisResult.summary.poiRouteCount }}<small v-if="realAnalysisResult.summary.poiRouteCount === 0">（暂时没有 15 分钟内的参考路线）</small></span>
            </div>
            <div class="navigation-search-dock" aria-label="目的地搜索"
              @pointerdown.stop @click.stop @dblclick.stop @wheel.stop @keydown.stop>
              <NavigationSearch :model-value="navigationQuery" :notice="navigationSearchNotice"
                :candidates="navigationCandidates" :search-state="navigationSearchState" :has-more="navigationHasMore"
                :selected-id="navigationSelectedId" :routing="navigationRouting"
                @update:model-value="updateNavigationQuery" @search="submitNavigationSearch" @select="selectNavigationCandidate" />
            </div>
          </div>

          <div class="map-bottomline real-mode">
            <span v-if="mapMode === 'real'"><span class="line-signal"></span>{{ realAnalysisState === 'error' ? realAnalysisError : realAnalysisState === 'running' ? '正在计算步行范围，请稍候' : realAnalysisResult ? '步行范围和参考路线已显示' : realCandidate ? '已选起点 · 点击右上角计算步行范围' : '点击地图，选个出发点' }}</span>
            <span v-else-if="mapMode === 'synthetic'" role="status"><span class="line-signal"></span>{{ cppAnalysisState === 'error' ? cppAnalysisError : cppAnalysisState === 'running' ? '正在计算步行范围' : cppAnalysisState === 'enriching' ? '范围已显示 · 正在补充地点' : cppAnalysisResult ? '范围已显示 · 选中地点后点击导航' : cppCandidate ? '已选起点 · 可选择地点导航或计算步行范围' : '合成模拟 · 点击地图选个起点' }}</span>
            <span><span class="line-signal"></span>{{ showBlindZones ? coverageStatus : '点击眼睛图标，查看五类地点的服务覆盖' }}</span>
            <span v-if="!osmRoads">区域轮廓与路网：{{ region.source?.provider || '当前区域包' }}</span>
            <span v-if="osmRoads || osmPlaces"><a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">{{ osmRoads && osmPlaces ? '区域轮廓、路网与区域包地点' : osmRoads ? '区域轮廓与路网' : '区域包地点' }} © OpenStreetMap contributors · ODbL</a></span>
          </div>
        </div>
      </section>
    </main>
    </section>

    <section ref="detailPage" class="book-page detail-page public-report-page" aria-label="生活圈结果">
      <div class="detail-page-inner">
        <LifeCircleReport :region="region" :mode="mapMode" :active="activePage === 1"
          :result="mapMode === 'real' ? realAnalysisResult : cppAnalysisResult"
          :state="mapMode === 'real' ? realAnalysisState : cppAnalysisState"
          :origin="mapMode === 'real' ? realCandidate : cppCandidate"
          :route="mapMode === 'real' ? realPoiRoute : cppPoiRoute"
          @map="goToPage(0)" @mode="switchMapMode" @select="showReportPoiOnMap" @services="showReportServices" />
      </div>
      <NeighborhoodFooter />
    </section>

    <nav class="page-pagination" aria-label="页面导航">
      <button type="button" :aria-current="activePage === 0 ? 'page' : undefined" aria-label="地图演示页" @click="goToPage(0)"><span></span></button>
      <button type="button" :aria-current="activePage === 1 ? 'page' : undefined" aria-label="生活圈结果" @click="goToPage(1)"><span></span></button>
    </nav>
  </div>
  <AgentChatPanel v-if="showAgentChat" :context="agentContext" :scope="agentScope" :journey-state="agentJourneyState"
    :reset-key="agentResetKey" :region-name="region.name" :route-error="agentMapError"
    @show-route="showAgentRoute" @start-journey="startAgentJourney" @cancel-journey="cancelAgentJourney"
    @show-journey-route="showAgentJourneyRoute" @reset="agentMapError = ''" />
</template>
