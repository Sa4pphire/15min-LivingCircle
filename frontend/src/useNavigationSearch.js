import { computed, onUnmounted, ref, watch } from 'vue';
import { createLocalBd09Alignment } from './mapAsset.js';
import { requestNavigationPlaces, requestNavigationPoiRoute, requestNavigationRoute } from './navigationClient.js';

export function mapNavigationDestination(place, region, identity, route = null) {
  const marker = { id: identity, name: place.name, address: place.address, navigation: true,
    category: 'navigation_destination' };
  const endpoint = route?.status === 'ready' && route.poiId === identity &&
    route.coordinateSystem === 'preview-local-v1' ? route.points?.at(-1) : null;
  if (Array.isArray(endpoint) && endpoint.length === 2 && endpoint.every(Number.isFinite)) {
    // These points already use the renderer's east-south coordinates. Clear the
    // provider position so the native map cannot prefer the old campus centre.
    return { ...marker, point: [...endpoint], bd09: null, routeEndpoint: true, referenceMarker: false };
  }
  let position = place.displayPoint;
  const displayLocal = place.displayLocalPointMeters;
  let point = Array.isArray(displayLocal) ? [displayLocal[0], -displayLocal[1]] : null;
  if (!point && position && region.alignment) {
    point = createLocalBd09Alignment(region.alignment).toLocal([position.lng, position.lat]);
  }
  // A bound entrance can be inside the graph even when both provider points are
  // outside it. Let both renderers derive their marker from this local reference;
  // a stale provider coordinate would otherwise override it on the native map.
  const referenceMarker = !point && Array.isArray(place.localPointMeters);
  if (referenceMarker) {
    point = [place.localPointMeters[0], -place.localPointMeters[1]];
    position = null;
  }
  return { ...marker, point, referenceMarker, routeEndpoint: false,
    bd09: position ? [position.lng, position.lat] : null };
}

export function useNavigationSearch({ region, origin, mode, onSelect }) {
  const query = ref('');
  const notice = ref('');
  const candidates = ref([]);
  const searchState = ref('idle');
  const hasMore = ref(false);
  const selectedId = ref(null);
  const route = ref(null);
  const destination = ref(null);
  const focusRequest = ref(null);
  let searchAbort, routeAbort, regionVersion;
  let activeTarget = null;
  let searchSequence = 0, routeSequence = 0, focusSequence = 0;
  const routing = computed(() => route.value?.status === 'loading');

  function clearRoute() {
    routeAbort?.abort();
    routeAbort = null;
    routeSequence += 1;
    route.value = null;
    destination.value = null;
    focusRequest.value = null;
    activeTarget = null;
  }

  function cancelSearch() {
    searchAbort?.abort();
    searchAbort = null;
    searchSequence += 1;
    searchState.value = 'idle';
  }

  function updateQuery(value) {
    query.value = value;
    cancelSearch();
    clearRoute();
    selectedId.value = null;
    candidates.value = [];
    hasMore.value = false;
    regionVersion = null;
    notice.value = '';
  }

  async function search(value = query.value) {
    const text = value.trim();
    if (!text) return;
    updateQuery(text);
    const sequence = searchSequence;
    const controller = new AbortController();
    searchAbort = controller;
    searchState.value = 'loading';
    notice.value = '正在搜索地点…';
    let timedOut = false;
    const timeout = setTimeout(() => { timedOut = true; controller.abort(); }, 35_000);
    try {
      const result = await requestNavigationPlaces({ query: text, regionId: region.id,
        regionVersion: region.packageVersionId }, { signal: controller.signal });
      if (sequence !== searchSequence || controller.signal.aborted) return;
      regionVersion = result.regionVersion;
      candidates.value = result.candidates;
      hasMore.value = result.hasMore;
      searchState.value = 'complete';
      notice.value = result.candidates.length ? '请选择目的地，使用当前区域步行路网计算路线。'
        : '没有找到匹配地点，请补充地点名称或地址后重试。';
    } catch (error) {
      if (sequence !== searchSequence || (controller.signal.aborted && !timedOut)) return;
      searchState.value = 'error';
      notice.value = timedOut ? '地点搜索超时，请稍后重试。' : error.message;
    } finally {
      clearTimeout(timeout);
      if (sequence === searchSequence) searchAbort = null;
    }
  }

  async function select(candidate) {
    const target = candidates.value.find(item => item.id === candidate?.id);
    if (!target) return;
    if (target.kind === 'query') { await search(target.name); return; }
    if (!target.routeEligible) { notice.value = target.reason || '当前路网暂不支持前往这个地点。'; return; }
    return navigate({ ...target, source: 'search', regionVersion });
  }

  async function navigateMapPoi(poi) {
    if (activeTarget?.id === poi?.id) return navigate(activeTarget);
    const uid = poi?.uid || poi?.id;
    if (typeof uid !== 'string' || !uid || uid.length > 255 || !poi?.name) {
      notice.value = '该地点缺少可用标识，请通过搜索选择目的地。';
      return;
    }
    cancelSearch();
    // Browser coordinates only place the temporary marker. The backend resolves
    // the destination by UID from this region version or an exact provider detail.
    const bd09 = poi.bd09 ?? (poi.coordType === 'bd09ll' ? [poi.lng, poi.lat] : null);
    const displayPoint = Array.isArray(bd09) && bd09.length === 2 && bd09.every(Number.isFinite)
      ? { lng: bd09[0], lat: bd09[1], coordType: 'bd09ll' } : null;
    const local = poi.point;
    const displayLocalPointMeters = Array.isArray(local) && local.length === 2 && local.every(Number.isFinite)
      ? [local[0], -local[1]] : null;
    return navigate({ id: uid, poiUid: uid, source: 'map', regionVersion: region.packageVersionId,
      name: poi.name, address: poi.address || '', displayPoint, displayLocalPointMeters });
  }

  async function navigate(target) {
    if (selectedId.value === target.id && routing.value) return;
    if (selectedId.value === target.id && route.value?.status === 'ready') {
      focusRequest.value = { id: target.id, sequence: ++focusSequence };
      return;
    }
    clearRoute();
    selectedId.value = target.id;
    activeTarget = target;
    if (!origin.value) {
      notice.value = '请先在地图上选择出发点，再点击这个目的地。';
      return;
    }
    onSelect?.();
    const sequence = routeSequence;
    const controller = new AbortController();
    routeAbort = controller;
    route.value = { poiId: target.id, status: 'loading', independentNavigation: true };
    notice.value = '正在匹配入口并计算步行路线…';
    let timedOut = false;
    const timeout = setTimeout(() => { timedOut = true; controller.abort(); }, 60_000);
    try {
      destination.value = mapNavigationDestination(target, region, selectedId.value);
      focusRequest.value = { id: target.id, sequence: ++focusSequence };
      const start = origin.value;
      const request = { regionId: region.id, regionVersion: target.regionVersion,
        origin: { lng: start.lng, lat: start.lat, coordType: start.coordType } };
      if (start.originEdgeId) request.originEdgeId = start.originEdgeId;
      const result = target.source === 'map'
        ? await requestNavigationPoiRoute({ ...request, poiUid: target.poiUid }, region, { signal: controller.signal })
        : await requestNavigationRoute({ ...request, candidateId: target.id }, region, { signal: controller.signal });
      if (sequence !== routeSequence || controller.signal.aborted) return;
      destination.value = mapNavigationDestination(result.destination, region, selectedId.value, result);
      route.value = { ...result, sequence };
      focusRequest.value = { id: target.id, sequence: ++focusSequence };
      notice.value = result.status === 'ready'
        ? `到${target.name}约 ${(result.travelTimeSeconds / 60).toFixed(1)} 分钟，入口与实际通行请以现场为准。`
        : result.message || '当前路网无法生成这条路线。';
    } catch (error) {
      if (sequence !== routeSequence || (controller.signal.aborted && !timedOut)) return;
      notice.value = timedOut ? '路线计算超时，请稍后重试。' : error.message;
      route.value = { poiId: target.id, status: 'error', independentNavigation: true, message: notice.value,
        errorCode: error.code,
        requiresOriginReselection: ['NAVIGATION_ORIGIN_OUTSIDE', 'NAVIGATION_ORIGIN_UNMAPPED',
          'ORIGIN_NOT_ON_WALKWAY', 'AMBIGUOUS_ORIGIN_SIDE'].includes(error.code) };
    } finally {
      clearTimeout(timeout);
      if (sequence === routeSequence) routeAbort = null;
    }
  }

  function dismiss() {
    clearRoute();
    selectedId.value = null;
    notice.value = candidates.value.length ? '请选择目的地。' : '';
  }

  // A changed origin invalidates both the in-flight result and the displayed route.
  const originKey = computed(() => JSON.stringify([mode.value, origin.value?.lng,
    origin.value?.lat, origin.value?.coordType, origin.value?.originEdgeId]));
  watch(originKey, () => {
    const pending = selectedId.value;
    clearRoute();
    if (pending) {
      notice.value = '起点已更新，点击目的地重新计算路线。';
      selectedId.value = null;
    }
  }, { flush: 'sync' });
  onUnmounted(() => { cancelSearch(); clearRoute(); });
  return { query, notice, candidates, searchState, hasMore, selectedId, route, destination, focusRequest,
    routing, updateQuery, search, select, navigateMapPoi, dismiss };
}
