<script setup>
import { ref, watch } from 'vue';

const props = defineProps({
  modelValue: { type: String, default: '' },
  notice: { type: String, default: '' },
  candidates: { type: Array, default: () => [] },
  searchState: { type: String, default: 'idle' },
  hasMore: { type: Boolean, default: false },
  selectedId: { type: String, default: null },
  routing: { type: Boolean, default: false },
});
const emit = defineEmits(['update:modelValue', 'search', 'select']);
const input = ref(null);
const composing = ref(false);
const resultsOpen = ref(false);
watch(() => props.searchState, state => { resultsOpen.value = ['loading', 'complete', 'error'].includes(state); });

function clearQuery() {
  emit('update:modelValue', '');
  input.value?.focus();
}

function handleEscape(event) {
  if (event.isComposing) return;
  event.preventDefault();
  if (resultsOpen.value) resultsOpen.value = false;
  else clearQuery();
}

function submitSearch() {
  const query = props.modelValue.trim();
  if (query && !composing.value && props.searchState !== 'loading') emit('search', query);
}

function selectCandidate(candidate) {
  if (candidate.kind !== 'query') resultsOpen.value = false;
  emit('select', candidate);
}
</script>

<template>
  <div class="navigation-search">
    <section v-if="resultsOpen" id="navigation-search-results" class="navigation-results" aria-label="地点搜索结果" :aria-busy="searchState === 'loading'">
      <div class="navigation-results-heading">
        <strong>{{ searchState === 'loading' ? '正在搜索地点' : '选择目的地' }}</strong>
        <button type="button" @click="resultsOpen = false" aria-label="收起搜索结果">收起</button>
      </div>
      <div v-if="searchState === 'loading'" class="navigation-loading" aria-hidden="true"><span></span><span></span></div>
      <p v-else-if="!candidates.length" class="navigation-results-empty">{{ notice }}</p>
      <ul v-else class="navigation-candidates">
        <li v-for="candidate in candidates" :key="candidate.id">
          <button type="button" class="navigation-candidate" :class="{ 'is-selected': selectedId === candidate.id }"
            :disabled="candidate.kind !== 'query' && !candidate.routeEligible"
            :aria-pressed="selectedId === candidate.id" @click="selectCandidate(candidate)">
            <span class="navigation-candidate-name">{{ candidate.name }}</span>
            <span class="navigation-candidate-address">{{ candidate.address || (candidate.kind === 'query' ? '搜索这个关键词' : '未提供详细地址') }}</span>
            <span class="navigation-candidate-action">{{ candidate.kind === 'query' ? '继续搜索' : !candidate.routeEligible ? candidate.reason || '当前路网暂不支持' : selectedId === candidate.id && routing ? '正在计算路线…' : candidate.coverage !== 'inside' ? '核对入口后导航' : '步行前往' }}</span>
          </button>
        </li>
      </ul>
      <p v-if="hasMore" class="navigation-results-footnote">还有更多相关地点，可补充名称或地址缩小范围。</p>
      <p v-if="candidates.length" class="navigation-results-footnote">地点检索由百度地图提供 · 路线按当前区域步行路网计算</p>
    </section>
    <form class="navigation-search-bar" role="search" aria-label="搜索目的地" @submit.prevent="submitSearch">
      <button type="submit" class="navigation-search-submit" :disabled="!modelValue.trim() || searchState === 'loading'" aria-label="搜索目的地" title="搜索目的地">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true">
          <circle cx="10.5" cy="10.5" r="6.5" /><path d="m16 16 5 5" />
        </svg>
      </button>
      <input ref="input" :value="modelValue" type="search" name="destination" maxlength="100"
        autocomplete="off" enterkeyhint="search" aria-label="地点或目的地" aria-describedby="navigation-search-hint"
        placeholder="搜索地点或目的地" @input="emit('update:modelValue', $event.target.value)"
        @compositionstart="composing = true" @compositionend="composing = false"
        @keydown.enter="($event.isComposing || $event.keyCode === 229) && $event.preventDefault()"
        @keydown.esc="handleEscape" />
      <button v-if="candidates.length && !resultsOpen" type="button" class="navigation-results-toggle"
        aria-controls="navigation-search-results" :aria-expanded="resultsOpen" @click="resultsOpen = true" title="查看候选地点" aria-label="查看候选地点">{{ candidates.length }}</button>
      <button v-if="modelValue" type="button" class="navigation-search-clear" aria-label="清空搜索" title="清空搜索" @click="clearQuery">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true">
          <path d="m7 7 10 10M17 7 7 17" />
        </svg>
      </button>
    </form>
    <p id="navigation-search-hint" class="navigation-search-hint" :class="{ 'is-visible': notice && !resultsOpen }" role="status">{{ notice || '输入地点后按回车搜索，再选择目的地。' }}</p>
  </div>
</template>

<style scoped>
.navigation-search { position: relative; width: 100%; min-width: 0; pointer-events: auto; }
.navigation-search-bar {
  display: flex; align-items: center; gap: 12px; min-height: 64px; padding: 8px;
  border: 1px solid rgb(255 255 255 / 78%); border-radius: 9999px; background: rgb(247 252 242 / 62%); color: #173c3a;
  box-shadow: 0 8px 32px rgb(18 60 54 / 14%), inset 0 1px 0 rgb(255 255 255 / 65%);
  -webkit-backdrop-filter: blur(24px) saturate(145%); backdrop-filter: blur(24px) saturate(145%);
}
.navigation-search-bar:focus-within { border-color: #147d72; outline: 2px solid #147d72; outline-offset: 2px; }
.navigation-search-bar input {
  flex: 1; width: 0; min-width: 0; padding: 8px 12px 8px 0; border: 0; outline: none;
  background: transparent; color: inherit; font: inherit; font-size: 16px; line-height: 24px;
}
.navigation-search-bar input::placeholder { color: #637b70; opacity: 1; }
.navigation-search-bar input::-webkit-search-cancel-button { -webkit-appearance: none; }
.navigation-search-bar button {
  flex: none; display: inline-flex; align-items: center; justify-content: center; gap: 8px;
  width: 48px; min-height: 48px; padding: 8px; border: 0; border-radius: 9999px; font-size: 16px;
  line-height: 24px; font-weight: 600; cursor: pointer; transition: transform .3s cubic-bezier(.22, 1, .36, 1);
}
.navigation-search-bar button svg { width: 24px; height: 24px; }
.navigation-search-bar button:focus-visible { outline: 2px solid #147d72; outline-offset: 2px; }
.navigation-search-bar button:active:not(:disabled) { transform: scale(.98); }
.navigation-search-clear, .navigation-search-submit { background: transparent; color: #173c3a; }
.navigation-search-clear:hover, .navigation-search-submit:hover:not(:disabled) { background: rgb(255 255 255 / 55%); }
.navigation-search-submit:disabled { color: #637b70; opacity: 1; cursor: default; }
.navigation-search-hint {
  position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden;
  clip-path: inset(50%); white-space: nowrap;
}
.navigation-search-hint.is-visible {
  top: calc(100% + 4px); left: 50%; transform: translateX(-50%); width: max-content; max-width: 100%; height: auto;
  margin: 0; padding: 2px 8px; overflow: visible; clip-path: none; white-space: normal;
  border-radius: 9999px; background: rgb(251 253 252 / 90%); color: #173c3a; font-size: 12px; line-height: 16px; text-align: center;
}
.navigation-results {
  position: absolute; bottom: calc(100% + 8px); left: 0; width: 100%; padding: 16px;
  max-height: min(400px, 50dvh); overflow-y: auto; overscroll-behavior: contain;
  border: 1px solid #d9e7df; border-radius: 16px; background: #fbfdfc;
  box-shadow: 0 8px 32px rgb(18 60 54 / 14%); color: #173c3a; box-sizing: border-box;
}
.navigation-results-heading { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
.navigation-results-heading strong { font-size: 16px; line-height: 24px; font-weight: 600; }
.navigation-results-heading button { padding: 8px 12px; border: 0; border-radius: 8px; background: #edf4ef; color: inherit; font: inherit; font-size: 14px; line-height: 20px; cursor: pointer; }
.navigation-candidates { display: grid; gap: 8px; list-style: none; padding: 0; margin: 12px 0 0; }
.navigation-candidate { display: grid; width: 100%; gap: 4px; padding: 12px; border: 1px solid #e0ebe4; border-radius: 8px; background: #fff; color: inherit; text-align: left; font: inherit; cursor: pointer; }
.navigation-candidate:hover:not(:disabled), .navigation-candidate.is-selected { background: #edf6ef; border-color: #70a594; }
.navigation-candidate:disabled { background: #f3f5f3; color: #66786e; cursor: default; }
.navigation-candidate-name { font-size: 16px; line-height: 24px; font-weight: 600; overflow-wrap: anywhere; }
.navigation-candidate-address { font-size: 14px; line-height: 20px; color: #526a5c; overflow-wrap: anywhere; }
.navigation-candidate-action, .navigation-results-footnote { font-size: 12px; line-height: 16px; color: #526a5c; }
.navigation-results-footnote { margin: 12px 0 0; }
.navigation-results-empty { margin: 16px 0 0; font-size: 14px; line-height: 20px; }
.navigation-results button:focus-visible { outline: 2px solid #147d72; outline-offset: 2px; }
.navigation-results button:active:not(:disabled) { transform: scale(.98); }
.navigation-loading { display: grid; gap: 12px; padding: 16px 0; }
.navigation-loading span { display: block; height: 48px; border-radius: 8px; background: #edf4ef; }
@media (max-width: 600px) {
  .navigation-search-bar { gap: 8px; }
}
@supports not ((backdrop-filter: blur(1px)) or (-webkit-backdrop-filter: blur(1px))) {
  .navigation-search-bar { background: rgb(247 252 242 / 94%); }
}
@media (prefers-reduced-motion: reduce) {
  .navigation-search-bar button { transition: none; }
  .navigation-search-bar button:active:not(:disabled) { transform: none; }
}
</style>
