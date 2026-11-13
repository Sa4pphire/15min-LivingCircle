// Native Baidu coordinates stay BD-09. Preview points are the explicitly
// approximate graph-meter alignment, NEVER unlabelled WGS-84 coordinates.
export const poiCategoryStyles = {
  education: { label: "学校", color: "#2f6e91" },
  healthcare: { label: "医院", color: "#a53e50" },
  shopping: { label: "商超", color: "#795d18" },
  public_service: { label: "公共服务", color: "#68509b" },
  dining: { label: "餐饮", color: "#b45f2f" },
};

// Display priority only; smaller ranks appear earlier as the map zooms in.
const defaultPoiRanks = { education: 1, healthcare: 1, public_service: 1, shopping: 2, dining: 3 };

export function poiRank(poi) {
  if (Number.isInteger(poi.rank) && poi.rank >= 1 && poi.rank <= 3) return poi.rank;
  return Math.min(3, ...(poi.categories ?? [poi.category]).map(category => defaultPoiRanks[category] ?? 3));
}

// Split the usable zoom interval, not the unconstrained full-region fit.
// Log scale matches map zoom: equal steps multiply the rendered scale equally.
export function maxPoiRankForZoom(factor, minimum, maximum) {
  if (![factor, minimum, maximum].every(Number.isFinite) || factor <= 0 ||
      minimum <= 0 || maximum <= minimum) return 1;
  const progress = Math.log2(factor / minimum) / Math.log2(maximum / minimum);
  return progress >= 2 / 3 ? 3 : progress >= 1 / 3 ? 2 : 1;
}

export function validRegionPoiItems(items) {
  return Array.isArray(items) && items.every(item => typeof item?.uid === 'string' && item.uid &&
    typeof item.name === 'string' && item.name && item.coordType === 'bd09ll' &&
    (!Object.hasOwn(item, 'rank') || (Number.isInteger(item.rank) && item.rank >= 1 && item.rank <= 3)) &&
    Array.isArray(item.localPointMeters) && item.localPointMeters.length === 2 && item.localPointMeters.every(Number.isFinite) &&
    Number.isFinite(item.lng) && Number.isFinite(item.lat) && Math.abs(item.lng) <= 180 && Math.abs(item.lat) < 85 &&
    Array.isArray(item.categories) && item.categories.length && item.category === item.categories[0] &&
    item.categories.every(key => Object.hasOwn(poiCategoryStyles, key)) &&
    new Set(item.categories).size === item.categories.length) &&
    new Set(items.map(item => item.uid)).size === items.length;
}

export function regionPoiCandidates(region, items = region?.pois?.items ?? []) {
  const bounds = region?.boundsMeters;
  if (!bounds) return [];
  return items.filter(item => Object.hasOwn(poiCategoryStyles, item.category) &&
    item.localPointMeters[0] >= bounds.minX && item.localPointMeters[0] <= bounds.maxX &&
    item.localPointMeters[1] >= bounds.minY && item.localPointMeters[1] <= bounds.maxY).map(item => ({
      ...item, id: item.uid, inventoryOnly: true, rank: poiRank(item), bd09: [item.lng, item.lat],
      point: [item.localPointMeters[0], -item.localPointMeters[1]],
      categoryLabel: poiCategoryStyles[item.category].label,
      modelReachable: null, accessVerified: false, accessStatus: 'unverified_access',
  }));
}

export function poiCandidates(result) {
  if (Array.isArray(result?.poiFacilities)) {
    return result.poiFacilities.filter(poi => poi && Object.hasOwn(poiCategoryStyles, poi.category))
      .map(poi => ({ ...poi, rank: poiRank(poi) }));
  }
  const collection = result?.poiFacilities;
  if (collection?.coordType !== "bd09ll") return [];
  return (collection.features ?? []).filter((feature) =>
    feature.geometry?.type === "Point" &&
    Array.isArray(feature.geometry.coordinates) && feature.geometry.coordinates.length === 2 &&
    feature.geometry.coordinates.every(Number.isFinite) &&
    Math.abs(feature.geometry.coordinates[0]) <= 180 && Math.abs(feature.geometry.coordinates[1]) < 90 &&
    typeof feature.properties?.id === "string" && Object.hasOwn(poiCategoryStyles, feature.properties.category),
  ).map((feature) => {
    const point = feature.properties.localPointMeters;
    return { ...feature.properties, rank: poiRank(feature.properties), bd09: [...feature.geometry.coordinates],
      point: Array.isArray(point) && point.length === 2 && point.every(Number.isFinite)
        ? [point[0], -point[1]] : null };
  });
}

export function visiblePois(result, category = "all") {
  return poiCandidates(result).filter((poi) =>
    poi.insideDisplayPolygon === true &&
    (category === "all" || (poi.categories ?? [poi.category]).includes(category)));
}

export function poiInfo(result) {
  return result?.poiInfo ?? result?.metadata?.poi ?? null;
}

export function poiCacheLabel(result) {
  const info = poiInfo(result);
  if (!info) return "待加载";
  if (info.dataSource === 'region_package') return `区域包地点 ${info.candidateCount ?? 0} 项`;
  if (info.status === "pending") return info.cacheOnly ? "读取本地缓存" : "更新设施中";
  if (info.cacheOnly && info.status === "unavailable") return "本地缓存待补充";
  if (info.status === "unavailable") return "检索不可用";
  if (info.stalePages) return "旧缓存 · 待更新";
  if (info.apiRequests > 0) return `API ${info.apiRequests} 次 · 缓存 ${info.cacheHits ?? 0} 项`;
  if (info.cacheHits > 0) return `缓存命中 ${info.cacheHits} 项`;
  return "百度 POI 候选";
}

export function poiSearchProgress(result) {
  const info = poiInfo(result);
  if (info?.dataSource === 'region_package') return '使用区域包内已保存的地点，清单可能不完整。';
  if (!info || !Number.isFinite(info.plannedQueries)) return "";
  const progress = `检索 ${info.completedQueries ?? 0}/${info.plannedQueries} 个网格关键词`;
  if (info.cacheOnly && info.refreshRequired) return `${progress} · 本次仅使用本地缓存，清单待补全。可刷新 POI 或先预采集，不将缺失数据判为匮乏。`;
  if (info.status === "ready") return `${progress} · 已完成当前检索计划，非设施普查`;
  if (info.quotaLimited) return `${progress} · 百度限流／配额限制。待限制恢复后再普通计算补查，缓存已保留；不要强制刷新。`;
  if (info.authFailed) return `${progress} · 百度鉴权／权限错误，请检查服务端 AK 配置；缓存已保留。`;
  const reason = info.requestBudgetReached ? "请求预算" : info.timeBudgetReached ? "时间预算" : "分页／数据限制";
  return `${progress} · 未完整：${reason}。再次普通计算可复用缓存补查，不必强制刷新。`;
}

// Count POI records, not unique institutions: a school's gates may have their
// own Baidu UIDs. Model reachability is deliberately separate from containment.
export function poiCategoryCounts(result) {
  return Object.entries(poiCategoryStyles).map(([category, style]) => {
    const summary = result?.poiCategories?.find(item => item.category === category);
    const displayed = visiblePois(result, category);
    return { category, label: style.label, color: style.color,
      queried: Number.isFinite(summary?.queriedCount) ? summary.queriedCount : null,
      displayed: displayed.length,
      modelReachable: displayed.filter(poi => poi.modelReachable === true).length };
  });
}

export function poiEmptyLabel(result, category = "all") {
  if (poiInfo(result)?.status === "pending") return "等时圈已显示，设施正在补充；此时的空清单不表示没有设施。";
  if (poiInfo(result)?.status === "unavailable") {
    return "未取得设施数据，不将空结果解释为没有设施。";
  }
  const row = poiCategoryCounts(result).find(item => item.category === category);
  if (row) return `近似圈内暂无${row.label}候选点位${row.queried !== null
    ? `（检索范围返回 ${row.queried} 个）` : ""}。不代表真实设施匮乏。`;
  return "当前范围未展示候选设施；请留意检索范围、分页上限和数据状态。";
}

export function poiAccessLabel(poi) {
  if (poi.modelReachable === true && Number.isFinite(poi.modelTravelTimeSeconds)) {
    return `路网模型约 ${(poi.modelTravelTimeSeconds / 60).toFixed(1)} 分钟 · 入口未核实`;
  }
  if (poi.modelReachable === false) return "路网模型不可达 · 非真实出行结论";
  return ({ missing_navigation_point: "无导航入口，尚未接入路网",
    not_on_modeled_way: "导航点不在已建模步行边上",
    ambiguous_side: "道路侧有歧义，尚未接入路网",
    coordinate_alignment_outside_grid: "点位超出已校准区域，尚未接入路网",
    coordinate_alignment_unavailable: "坐标校准未完成，尚未接入路网" })[poi.accessStatus] ?? "入口待核实";
}
