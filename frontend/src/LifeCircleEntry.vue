<script setup>
import { computed, nextTick, onMounted, onUnmounted, ref, shallowRef } from 'vue';
import { activateRegion, readDisplayRegion } from './regionLoader.js';
import { chinaMapViewBox, chinaOutlinePaths } from './data/chinaOutline.js';
import { groupRegionLocations, regionAtlasPoint } from './regionAtlas.js';
import './regionEntry.css';

const packages = ref([]), selected = ref(''), opened = shallowRef(null);
const viewComponent = shallowRef(null), groupPanel = ref(null);
const loading = ref(true), opening = ref(''), error = ref(''), activeGroupId = ref('');
const cache = new Map();
let listController, entryController, disposed = false, viewImport;
const available = computed(() => packages.value.filter(item => item.displayReady));
const unavailable = computed(() => packages.value.filter(item => !item.displayReady));
const locations = computed(() => groupRegionLocations(packages.value));
const activeGroup = computed(() => locations.value.find(group => group.id === activeGroupId.value));
const enteringPackage = computed(() => packages.value.find(item => item.id === opening.value));

function size(item) {
  const b = item.boundsMeters;
  return b ? `${((b.maxX - b.minX) / 1000).toFixed(1)} × ${((b.maxY - b.minY) / 1000).toFixed(1)} 公里` : '';
}
function warmView() {
  viewImport ??= import('./App.vue');
  return viewImport.catch(exc => { viewImport = null; throw exc; });
}
async function list() {
  if (opening.value) return;
  listController?.abort();
  const controller = new AbortController(); listController = controller;
  loading.value = true; error.value = ''; activeGroupId.value = '';
  try {
    const response = await fetch('/api/v1/regions', { cache: 'no-cache', signal: controller.signal });
    const data = await response.json();
    if (!response.ok || !Array.isArray(data.items)) throw new Error(data.detail?.message || '区域列表暂时不可用');
    if (disposed || controller.signal.aborted) return;
    packages.value = data.items;
    const preferred = new URLSearchParams(location.search).get('region') || selected.value || data.defaultRegionId;
    selected.value = data.items.find(item => item.id === preferred && item.displayReady)?.id || '';
    cache.clear();
  } catch (exc) {
    if (!disposed && !controller.signal.aborted) error.value = `无法读取区域列表：${exc.message}。请重试。`;
  } finally { if (!disposed && !controller.signal.aborted) loading.value = false; }
}
async function enter(item) {
  if (loading.value || opening.value || !item?.displayReady) return;
  entryController?.abort();
  const controller = new AbortController(); entryController = controller;
  selected.value = item.id; opening.value = item.id; error.value = '';
  try {
    const [region, { default: App }] = await Promise.all([
      cache.get(item.id) ?? readDisplayRegion(item.id, fetch, { signal: controller.signal }), warmView(),
    ]);
    if (disposed || controller.signal.aborted) return;
    cache.set(item.id, region);
    // App captures its region during setup; activate it before mounting.
    activateRegion(region);
    viewComponent.value = App;
    const url = new URL(location.href); url.searchParams.set('region', region.id);
    history.replaceState(null, '', url);
    opened.value = region;
  } catch (exc) {
    if (!disposed && !controller.signal.aborted) error.value = `“${item.name}”暂时无法打开：${exc.message}。请再次点击区域重试。`;
  } finally { if (!disposed && !controller.signal.aborted) opening.value = ''; }
}
async function chooseLocation(group) {
  if (loading.value || opening.value) return;
  if (group.items.length === 1) { await enter(group.items[0]); return; }
  activeGroupId.value = activeGroupId.value === group.id ? '' : group.id;
  if (activeGroupId.value) {
    await nextTick();
    groupPanel.value?.querySelector('button[data-region-id]')?.focus({ preventScroll: true });
    groupPanel.value?.scrollIntoView({ block: 'nearest', behavior: 'instant' });
  }
}
function closeGroup() {
  const identity = activeGroupId.value;
  activeGroupId.value = '';
  nextTick(() => document.getElementById(`region-location-${identity}`)?.focus({ preventScroll: true }));
}
function chooseRegion() {
  if (opened.value) cache.delete(opened.value.id);
  opened.value = null;
}
async function onEntered() {
  await nextTick();
  const heading = document.querySelector(opened.value ? '.life-region-view .brand-title' : '.region-library-title');
  heading?.setAttribute('tabindex', '-1'); heading?.focus({ preventScroll: true });
}
onMounted(() => { void list(); void warmView().catch(() => {}); });
onUnmounted(() => { disposed = true; listController?.abort(); entryController?.abort(); });
</script>

<template>
  <div class="life-entry">
    <Transition name="region-scene" mode="out-in" @after-enter="onEntered">
      <section v-if="opened" :key="`view-${opened.id}`" class="life-region-view">
        <component :is="viewComponent" :key="opened.id" @choose-region="chooseRegion" />
      </section>
      <main v-else key="atlas" class="region-library" :aria-busy="loading || Boolean(opening)">
        <header class="region-library-header">
          <div class="region-library-brand">
            <svg viewBox="0 0 36 36" aria-hidden="true" fill="none"><circle cx="18" cy="18" r="13.5" stroke="currentColor" stroke-width="1.5"/><circle cx="18" cy="18" r="8.5" stroke="currentColor" stroke-width="1.5" stroke-dasharray="3 3"/><circle cx="18" cy="18" r="3.2" fill="currentColor"/></svg>
            <span><span class="brand-name-full">Vision China Terminal</span><span class="brand-name-short" aria-label="Vision China Terminal">VCT</span><small>15 分钟生活圈</small></span>
          </div>
          <div class="region-header-actions"><span>区域地图</span><button type="button" :disabled="loading || Boolean(opening)" @click="list">{{ loading ? '读取中…' : '刷新区域' }}</button></div>
        </header>
        <div class="region-library-body">
          <section class="region-library-intro" aria-labelledby="region-library-title">
            <p class="region-eyebrow">从一片熟悉的街区开始</p>
            <h1 id="region-library-title" class="region-library-title">在地图上，<br>找到你的生活圈。</h1>
            <p class="region-library-description">点击亮起的位置，走进一片区域。<br>看看从这里出发，15 分钟能到哪里。</p>
            <div class="region-summary" aria-live="polite"><strong class="region-summary-count">{{ loading ? '—' : available.length }}</strong><span>个区域已开放<small>{{ loading ? '正在读取区域数据' : `${locations.length} 处地图位置` }}</small></span></div>
            <p class="region-intro-note">一个位置可以包含多个区域，<br>展开后选择你想探索的那一片。</p>
          </section>
          <aside class="region-library-directory" aria-label="区域名称与准备状态">
            <details v-if="available.length" class="region-quick-list">
              <summary>按名称查找区域 <span>{{ available.length }}</span></summary>
              <ul><li v-for="item in available" :key="item.id"><button type="button" class="region-quick-row" :disabled="loading || Boolean(opening)" @click="enter(item)"><span><strong>{{ item.name }}</strong><small>{{ size(item) }}<template v-if="!regionAtlasPoint(item)"> · 位置待补充</template></small></span><span aria-hidden="true">↗</span></button></li></ul>
            </details>
            <details v-if="unavailable.length" class="region-unavailable"><summary>{{ unavailable.length }} 个区域准备中</summary><ul><li v-for="item in unavailable" :key="item.id"><strong>{{ item.name }}</strong><small>{{ item.unavailableReason || '区域数据尚未准备完成' }}</small></li></ul></details>
            <p v-if="error" class="region-library-error" role="alert">{{ error }}</p>
          </aside>
          <section class="region-atlas" aria-label="在中国地图上选择展示区域">
            <div class="region-atlas-frame">
              <svg class="region-china-map" :viewBox="chinaMapViewBox" aria-hidden="true" focusable="false">
                <g class="region-map-guides"><path d="M48 380H952M500 48V712"/><circle cx="500" cy="380" r="290"/><circle cx="500" cy="380" r="190"/></g>
                <path v-for="(path, index) in chinaOutlinePaths" :key="index" :d="path" class="region-china-land" fill-rule="evenodd" />
              </svg>
              <button v-for="group in locations" :id="`region-location-${group.id}`" :key="group.id" type="button" class="region-map-marker"
                :class="{ 'is-selected': activeGroupId === group.id, 'is-highlighted': group.items.some(item => item.id === selected), 'is-opening': group.items.some(item => item.id === opening), 'is-west': group.x > 650 }"
                :style="{ left: `${group.x / 10}%`, top: `${group.y / 7.6}%` }" :disabled="loading || Boolean(opening)"
                :aria-label="group.items.length === 1 ? `进入${group.items[0].name}` : `${group.items[0].name}附近，展开${group.items.length}个可用区域`"
                :aria-expanded="group.items.length > 1 ? activeGroupId === group.id : undefined" :aria-controls="group.items.length > 1 && activeGroupId === group.id ? 'region-location-options' : undefined"
                @click="chooseLocation(group)">
                <span class="region-marker-dot" aria-hidden="true"></span>
                <span class="region-marker-label"><strong>{{ group.items[0].name }}</strong><small>{{ group.items.length === 1 ? '点击进入' : `${group.items.length} 个区域 · 点击展开` }}</small></span>
                <span v-if="group.items.length > 1" class="region-marker-count" aria-hidden="true">{{ group.items.length }}</span>
              </button>
            </div>
            <div class="region-map-caption"><span><i aria-hidden="true"></i>可进入的区域</span><span>中国地图 · 区域位置示意</span></div>
            <p v-if="loading || opening || !available.length || !locations.length" class="region-map-status" role="status">{{ opening ? `正在打开 ${enteringPackage?.name ?? '区域'}…` : loading ? '正在寻找可用区域…' : !available.length ? '这里还没有开放的区域，准备好路网后就会在地图上亮起。' : '可用区域的位置尚未补充，请按名称进入。' }}</p>
            <section v-if="activeGroup" id="region-location-options" ref="groupPanel" class="region-group-panel" aria-labelledby="region-group-title" @keydown.esc.stop="closeGroup">
              <header><div><h2 id="region-group-title">选择这里的区域</h2><p>这些区域位置相邻，点击名称即可进入。</p></div><button type="button" aria-label="收起区域选择" :disabled="Boolean(opening)" @click="closeGroup">×</button></header>
              <ul><li v-for="item in activeGroup.items" :key="item.id"><button type="button" :data-region-id="item.id" :disabled="Boolean(opening) || loading" @click="enter(item)"><span><strong>{{ item.name }}</strong><small>{{ size(item) }}</small></span><span>{{ opening === item.id ? '正在进入…' : '进入' }} <span aria-hidden="true">↗</span></span></button></li></ul>
            </section>
          </section>
        </div>
        <footer class="region-library-footer"><span>每一次探索，从家门口开始。</span><span>亮点表示已有区域数据，具体步行范围进入后查看。</span></footer>
      </main>
    </Transition>
  </div>
</template>
