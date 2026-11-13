<script setup>
import { computed, nextTick, onUnmounted, ref, watch } from 'vue';
import { requestAgentChat, requestAgentJourneySelection, requestAgentStatus, sameAgentContext } from './agentClient.js';
import { useAgentDock } from './useAgentDock.js';
import './agentChat.css';

const props = defineProps({
  context: { type: Object, default: null },
  scope: { type: Object, default: null },
  journeyState: { type: Object, default: () => ({ phase: 'idle' }) },
  resetKey: { type: String, required: true },
  regionName: { type: String, default: '当前区域' },
  routeError: { type: String, default: '' },
});
const emit = defineEmits(['show-route', 'reset', 'start-journey', 'cancel-journey', 'show-journey-route']);
const opened = ref(false), input = ref(''), messages = ref([]), conversationId = ref(null);
const status = ref(null), statusLoading = ref(false), statusError = ref('');
const sending = ref(false), error = ref(''), inputElement = ref(null), messageList = ref(null);
const launcherElement = ref(null), panelElement = ref(null), selectingJourney = ref(false);
let chatController, statusController, selectionController;
let requestSequence = 0, statusSequence = 0, selectionSequence = 0, messageSequence = 0;
const launcherDock = useAgentDock(launcherElement, {
  storageKey: 'vct-agent-launcher-dock-v1', fallbackSize: { width: 166, height: 54 },
  initialPosition: ({ bounds, size }) => ({ x: bounds.left + bounds.width - size.width - 20,
    y: bounds.top + bounds.height - size.height - 24 }),
});
const panelDock = useAgentDock(panelElement, {
  storageKey: 'vct-agent-panel-dock-v1', fallbackSize: { width: 400, height: 654 },
  initialPosition: ({ size }) => ({ x: launcherDock.position.value.x + launcherDock.size.value.width - size.width,
    y: launcherDock.position.value.y - size.height - 14 }),
});
const shortcuts = ['附近有哪些医疗设施', '最近的医院怎么走'];
const configured = computed(() => status.value?.configured === true && status.value?.enabled === true);
const journeyBusy = computed(() => ['analyzing', 'routing'].includes(props.journeyState?.phase));
const canSend = computed(() => configured.value && validScope(props.scope)
  && !sending.value && !selectingJourney.value && !journeyBusy.value);
const configurationNote = computed(() => {
  if (statusLoading.value) return '正在读取助手配置…';
  if (statusError.value) return statusError.value;
  if (!status.value) return '打开后可查看助手状态。';
  if (!status.value.configured) return '助手尚未配置模型 API，请先完成后端环境配置。';
  if (!status.value.enabled) return '助手尚未启用，请在后端环境配置中启用后重启服务。';
  return '';
});
const analysisLabel = computed(() => props.context
  ? `${props.regionName} · ${props.context.mode === 'real' ? '在线计算' : '合成模拟'}`
  : `${props.regionName} · 输入起点与终点即可询路`);

function validScope(scope) {
  return typeof scope?.regionId === 'string' && Boolean(scope.regionId) && ['real', 'synthetic'].includes(scope.mode);
}

function sameScope(first, second) {
  return validScope(first) && validScope(second) && first.regionId === second.regionId && first.mode === second.mode;
}

function sameOptionalContext(first, second) {
  return (!first && !second) || sameAgentContext(first, second);
}

function resetPositions() {
  launcherDock.reset();
  panelDock.reset();
}

function activateLauncher(event) {
  if (!launcherDock.consumeDragClick(event)) toggle();
}

function closePanel() {
  opened.value = false;
  void nextTick(() => launcherElement.value?.focus({ preventScroll: true }));
}

function handleEscape(event) {
  if (event.isComposing) return;
  event.preventDefault();
  closePanel();
}

async function focusInput() {
  await nextTick();
  if (opened.value) inputElement.value?.focus();
}

async function scrollToLatest() {
  await nextTick();
  const list = messageList.value;
  if (list) list.scrollTop = list.scrollHeight;
}

async function refreshStatus() {
  statusController?.abort();
  const controller = new AbortController(), sequence = ++statusSequence;
  statusController = controller;
  statusLoading.value = true;
  statusError.value = '';
  try {
    const result = await requestAgentStatus({ signal: controller.signal });
    if (sequence === statusSequence && !controller.signal.aborted) {
      status.value = result;
      void focusInput();
    }
  } catch (failure) {
    if (sequence !== statusSequence || controller.signal.aborted) return;
    status.value = null;
    statusError.value = failure.message || '暂时无法读取助手配置。';
  } finally {
    if (sequence === statusSequence) {
      statusController = null;
      statusLoading.value = false;
    }
  }
}

function toggle() {
  opened.value = !opened.value;
  if (opened.value) {
    if (!status.value && !statusLoading.value) void refreshStatus();
    void focusInput();
    void scrollToLatest();
  }
}

function resetConversation() {
  requestSequence += 1;
  selectionSequence += 1;
  chatController?.abort();
  selectionController?.abort();
  chatController = null;
  selectionController = null;
  selectingJourney.value = false;
  sending.value = false;
  conversationId.value = null;
  messages.value = [];
  input.value = '';
  error.value = '';
  emit('cancel-journey');
  emit('reset');
}

watch(() => props.resetKey, resetConversation, { flush: 'sync' });
watch(() => props.journeyState?.phase, phase => {
  if (phase === 'error') conversationId.value = null;
});

function appendMessage(message) {
  // At most six question/answer pairs are retained by the panel.
  messages.value = [...messages.value, { id: ++messageSequence, ...message }].slice(-12);
  void scrollToLatest();
}

async function send(text = input.value, selectedPoiId = null) {
  const message = text.trim();
  if (!message || message.length > 2000 || !canSend.value) return;
  const context = props.context ? { ...props.context } : null;
  const scope = { ...props.scope }, sequence = ++requestSequence;
  const controller = new AbortController();
  chatController = controller;
  sending.value = true;
  input.value = '';
  error.value = '';
  emit('reset');
  appendMessage({ role: 'user', text: message });
  try {
    // Preserve an explicitly clicked card's identity without showing internal
    // IDs in the conversation. The server still checks analysis membership.
    const requestMessage = selectedPoiId ? `${message}\n当前已选设施ID：${selectedPoiId}` : message;
    const response = await requestAgentChat({ message: requestMessage, context, scope, conversationId: conversationId.value },
      { signal: controller.signal });
    if (sequence !== requestSequence || controller.signal.aborted || !sameScope(scope, props.scope)
      || !sameOptionalContext(context, props.context)) return;
    conversationId.value = response.conversationId;
    appendMessage({ role: 'assistant', text: response.reply, facilities: response.facilities,
      comparison: response.comparison, action: response.mapAction, context, scope,
      conversationId: response.conversationId,
      navigation: response.navigation, originId: response.navigation?.selectedOriginId || '',
      destinationId: response.navigation?.selectedDestinationId || '' });
    dispatchAction(response.mapAction, response.conversationId, context);
  } catch (failure) {
    if (sequence !== requestSequence || controller.signal.aborted) return;
    error.value = failure.message || '这次提问没有完成，请稍后重试。';
    // A stale server session must not keep resolving old facility references.
    if (failure.status === 409 && !String(failure.code).includes('BUSY')) {
      conversationId.value = null;
      messages.value = [];
    }
  } finally {
    if (sequence === requestSequence) {
      chatController = null;
      sending.value = false;
      void scrollToLatest();
    }
  }
}

function dispatchAction(action, id, context) {
  if (action?.type === 'start_journey') emit('start-journey', { action, conversationId: id });
  else if (action?.type === 'show_route') emit('show-route', { context, action });
}

function candidates(message, field) {
  const list = message.navigation?.[`${field}Candidates`];
  return Array.isArray(list) ? list.filter(item => typeof item?.id === 'string' && typeof item.name === 'string') : [];
}

function selectedPlace(message, field) {
  return candidates(message, field).find(item => item.id === message[`${field}Id`]);
}

async function selectJourney(message) {
  if (!canSend.value || !conversationId.value || message.conversationId !== conversationId.value
    || !message.navigation?.planId || !sameScope(message.scope, props.scope)
    || !selectedPlace(message, 'origin') || !selectedPlace(message, 'destination')) return;
  const controller = new AbortController(), sequence = ++selectionSequence, chatSequence = requestSequence;
  selectionController = controller;
  selectingJourney.value = true;
  error.value = '';
  try {
    const response = await requestAgentJourneySelection({ conversationId: conversationId.value,
      planId: message.navigation.planId, scope: { ...props.scope },
      originId: message.originId, destinationId: message.destinationId }, { signal: controller.signal });
    if (sequence !== selectionSequence || chatSequence !== requestSequence || controller.signal.aborted
      || !sameScope(message.scope, props.scope)) return;
    message.navigation = response.navigation;
    message.originId = response.navigation?.selectedOriginId || '';
    message.destinationId = response.navigation?.selectedDestinationId || '';
    message.action = response.mapAction;
    dispatchAction(response.mapAction, conversationId.value, props.context);
  } catch (failure) {
    if (sequence === selectionSequence && !controller.signal.aborted) {
      error.value = failure.message || '地点确认未完成，请重新选择。';
      if (failure.status === 409 && !String(failure.code).includes('BUSY')) conversationId.value = null;
    }
  } finally {
    if (sequence === selectionSequence) {
      selectingJourney.value = false;
      selectionController = null;
    }
  }
}

function showRoute(message) {
  if (!message.action || !sameAgentContext(message.context, props.context)) {
    error.value = '当前分析已经变化，请重新询问这条路线。';
    return;
  }
  emit('show-route', { context: message.context, action: message.action });
}

function askRoute(facility) {
  if (typeof facility?.name === 'string' && typeof facility.id === 'string') {
    void send(`去${facility.name}怎么走？`, facility.id);
  }
}

function handleEnter(event) {
  if (event.isComposing) return;
  event.preventDefault();
  void send();
}

function facilityType(facility) {
  const labels = { community_health_center: '社区卫生服务中心', hospital: '医院', medical_facility: '医疗设施' };
  return labels[facility.facilityType] || facility.facilityType || (facility.category === 'healthcare' ? '医疗设施' : '地点');
}

function walkingTime(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return '';
  return seconds < 60 ? '步行不足 1 分钟' : `步行约 ${(seconds / 60).toFixed(1)} 分钟`;
}

function distance(meters) {
  if (!Number.isFinite(meters) || meters < 0) return '';
  return meters >= 1000 ? `${(meters / 1000).toFixed(1)} 公里` : `${Math.round(meters)} 米`;
}

function comparisonNote(comparison) {
  if (!comparison) return '';
  const total = comparison.totalCandidates, checked = comparison.checkedCandidates, successful = comparison.successfulCandidates;
  if (![total, checked, successful].every(Number.isInteger)) return comparison.partial ? '比较尚未覆盖全部候选，结果仅限已成功查询的地点。' : '';
  return `${comparison.partial ? '部分比较' : '当前候选比较'}：已检查 ${checked}/${total} 个，成功查询 ${successful} 个。${comparison.partial ? '最短结果仅限已成功查询候选。' : '不代表现实设施清单完整。'}`;
}

onUnmounted(() => {
  requestSequence += 1;
  statusSequence += 1;
  selectionSequence += 1;
  chatController?.abort();
  statusController?.abort();
  selectionController?.abort();
  emit('cancel-journey');
});
</script>

<template>
  <Teleport to="body">
  <aside class="agent-chat" aria-label="生活圈助手" @wheel.stop @keydown.stop @pointerdown.stop @dblclick.stop>
    <span id="life-agent-keyboard-help" class="agent-chat-visually-hidden">方向键移动，松开后靠边；Shift 加方向键加速，Alt 加方向键更换靠边方向，Home 恢复位置。</span>
    <Transition name="agent-panel">
    <section v-if="opened" id="life-agent-panel" ref="panelElement" class="agent-chat-panel"
      :class="{ 'is-dragging': panelDock.dragging.value }" :style="panelDock.style.value"
      :data-dock-edge="panelDock.edge.value" aria-labelledby="life-agent-title" @keydown.esc="handleEscape">
      <header class="agent-chat-heading" tabindex="0" aria-label="助手面板移动区域" aria-describedby="life-agent-move-help life-agent-keyboard-help"
        title="拖动标题移动；方向键移动，Alt + 方向键换边，Home 恢复位置"
        @pointerdown="panelDock.onPointerDown" @keydown="panelDock.onKeydown" @keyup="panelDock.onKeyup" @blur="panelDock.finishKeyboard">
        <div class="agent-chat-heading-main">
          <svg class="agent-chat-map-symbol" viewBox="0 0 34 34" fill="none" aria-hidden="true"><path d="m4 9 8-3 10 4 8-3v20l-8 3-10-4-8 3V9Z" stroke="currentColor" stroke-width="1.3"/><path d="M12 6v20M22 10v20" stroke="currentColor" stroke-width="1.1" opacity=".45"/><path d="M9 20c2-7 6 4 10-4s6-1 7-3" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/><circle cx="9" cy="20" r="2" fill="currentColor"/><circle cx="26" cy="13" r="2" fill="currentColor"/></svg>
          <div><h2 id="life-agent-title">生活圈助手</h2><p id="life-agent-move-help"><span class="agent-chat-grip" aria-hidden="true">⠿</span> 拖动标题，松开靠边</p></div>
        </div>
        <div class="agent-chat-heading-actions">
          <button type="button" @click="resetConversation(); focusInput()">新对话</button>
          <button type="button" class="agent-chat-position-reset" aria-label="恢复入口与面板位置" title="恢复位置" @click="resetPositions">
            <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><path d="M3 6V2m0 4h4M3 6a7 7 0 1 1-1 7"/><path d="M10 6v4l3 2"/></svg>
          </button>
          <button type="button" class="agent-chat-close" aria-label="收起生活圈助手" @click="closePanel">×</button>
        </div>
      </header>
      <p class="agent-chat-context"><span class="agent-chat-context-dot" aria-hidden="true"></span>{{ analysisLabel }}</p>
      <div v-if="configurationNote" class="agent-chat-configuration" role="status">
        <p>{{ configurationNote }}</p>
        <button type="button" :disabled="statusLoading" @click="refreshStatus">重新读取配置</button>
      </div>
      <div ref="messageList" class="agent-chat-messages" role="log" aria-label="助手对话记录" aria-live="polite" aria-relevant="additions text">
        <div v-if="!messages.length" class="agent-chat-welcome">
          <div class="agent-chat-welcome-route" aria-hidden="true"><span></span><i></i><span></span></div>
          <h3>想从哪里，走到哪里？</h3>
          <p>告诉我起点与目的地，在地图上查看步行路线。完成生活圈分析后，也可以问问附近的医疗设施。</p>
          <p class="agent-chat-data-note">医疗设施包含社区卫生服务中心。附近比较以当前已取得的候选为准，路线和入口可能尚未核实。</p>
        </div>
        <article v-for="message in messages" :key="message.id" class="agent-chat-message" :class="`is-${message.role}`">
          <span class="agent-chat-author">{{ message.role === 'user' ? '你' : '生活圈助手' }}</span>
          <p class="agent-chat-message-text">{{ message.text }}</p>
          <div v-if="message.navigation" class="agent-chat-places">
            <p class="agent-chat-places-heading">{{ message.navigation.status === 'needs_selection' ? '确认你说的地点' : '这段路线的起点与终点' }}</p>
            <label><span class="agent-chat-place-dot is-origin" aria-hidden="true"></span><span>起点</span>
              <select v-model="message.originId" :disabled="selectingJourney || journeyBusy || message.conversationId !== conversationId" aria-label="选择起点">
                <option value="" disabled>选择起点</option>
                <option v-for="place in candidates(message, 'origin')" :key="place.id" :value="place.id">{{ place.name }}{{ place.address ? `（${place.address}）` : '' }}</option>
              </select>
            </label>
            <label><span class="agent-chat-place-dot is-destination" aria-hidden="true"></span><span>终点</span>
              <select v-model="message.destinationId" :disabled="selectingJourney || journeyBusy || message.conversationId !== conversationId" aria-label="选择终点">
                <option value="" disabled>选择终点</option>
                <option v-for="place in candidates(message, 'destination')" :key="place.id" :value="place.id">{{ place.name }}{{ place.address ? `（${place.address}）` : '' }}</option>
              </select>
            </label>
            <p v-if="!candidates(message, 'origin').length || !candidates(message, 'destination').length" class="agent-chat-place-note">地点还没有找到，请补充附近的路名或完整名称后重新提问。</p>
            <button type="button" :disabled="!canSend || !conversationId || message.conversationId !== conversationId || !selectedPlace(message, 'origin') || !selectedPlace(message, 'destination')"
              @click="selectJourney(message)">{{ selectingJourney ? '正在确认地点…' : '按这些地点规划' }}</button>
          </div>
          <p v-if="message.comparison" class="agent-chat-comparison">{{ comparisonNote(message.comparison) }}</p>
          <ul v-if="message.facilities?.length" class="agent-chat-facilities">
            <li v-for="facility in message.facilities" :key="facility.id" class="agent-chat-facility">
              <div class="agent-chat-facility-title"><strong>{{ facility.name }}</strong><span>{{ facilityType(facility) }}</span></div>
              <p v-if="facility.address" class="agent-chat-facility-address">{{ facility.address }}</p>
              <p v-if="walkingTime(facility.travelTimeSeconds)" class="agent-chat-facility-metrics">
                {{ walkingTime(facility.travelTimeSeconds) }}<span v-if="distance(facility.lengthMeters)"> · {{ distance(facility.lengthMeters) }}</span>
              </p>
              <p v-if="facility.withinThreshold === false" class="agent-chat-threshold">已超过本次 15 分钟预算</p>
              <p v-if="facility.message" class="agent-chat-facility-note">{{ facility.message }}</p>
              <button v-if="message.action?.type === 'show_route' && message.action.poiId === facility.id" type="button" @click="showRoute(message)">显示路线 <span aria-hidden="true">↗</span></button>
              <button v-else type="button" :disabled="!canSend" @click="askRoute(facility)">询问路线 <span aria-hidden="true">→</span></button>
            </li>
          </ul>
          <button v-if="message.action?.type === 'show_route' && !message.facilities?.some(facility => facility.id === message.action.poiId)"
            class="agent-chat-route-button" type="button" @click="showRoute(message)">显示路线 ↗</button>
        </article>
        <p v-if="sending" class="agent-chat-pending" role="status">正在查询地点和路线信息…</p>
      </div>
      <div v-if="journeyState.phase !== 'idle'" class="agent-chat-journey" :class="`is-${journeyState.phase}`" role="status">
        <span class="agent-chat-journey-symbol" aria-hidden="true">{{ journeyState.phase === 'complete' ? '✓' : journeyState.phase === 'error' ? '!' : '⋯' }}</span>
        <p>{{ journeyState.reply || journeyState.message || (journeyBusy ? '正在规划步行路线…' : '') }}</p>
        <button v-if="journeyBusy" type="button" title="停止本次等待；已开始的生活圈计算可能继续完成" @click="emit('cancel-journey')">停止等待</button>
        <button v-else-if="journeyState.phase === 'complete' && journeyState.action?.type === 'show_journey_route'" type="button"
          @click="emit('show-journey-route', { context: journeyState.action.context, action: journeyState.action })">显示路线</button>
      </div>
      <div v-if="error || routeError" class="agent-chat-error" role="alert">{{ error || routeError }}</div>
      <div class="agent-chat-shortcuts" aria-label="快捷提问">
        <button v-for="question in shortcuts" :key="question" type="button" :disabled="!canSend" @click="send(question)">{{ question }}</button>
      </div>
      <form class="agent-chat-compose" @submit.prevent="send()">
        <label class="agent-chat-visually-hidden" for="life-agent-input">输入关于当前生活圈的问题</label>
        <textarea id="life-agent-input" ref="inputElement" v-model="input" rows="2" maxlength="2000"
          :disabled="!configured || !validScope(scope)" :placeholder="context ? '例如：最近的医院怎么走？' : '例如：从某地到某地怎么走？'"
          @keydown.enter.exact="handleEnter"></textarea>
        <button type="submit" :disabled="!canSend || !input.trim()">{{ sending ? '查询中' : '发送' }}</button>
      </form>
      <p class="agent-chat-bottom-note">Shift + Enter 换行；拖动入口或标题可调整位置</p>
    </section>
    </Transition>
    <button ref="launcherElement" type="button" class="agent-chat-launcher" :class="{ 'is-dragging': launcherDock.dragging.value, 'is-open': opened }"
      :style="launcherDock.style.value" :data-dock-edge="launcherDock.edge.value" :aria-expanded="opened" aria-controls="life-agent-panel"
      aria-describedby="life-agent-keyboard-help"
      title="拖动入口移动；方向键移动，Alt + 方向键换边，Home 恢复位置"
      @pointerdown="launcherDock.onPointerDown" @keydown="launcherDock.onKeydown" @keyup="launcherDock.onKeyup"
      @blur="launcherDock.finishKeyboard" @click="activateLauncher">
      <span class="agent-chat-launcher-mark" aria-hidden="true"><svg viewBox="0 0 30 30" fill="none"><path d="m4 7 7-2 8 3 7-2v18l-7 2-8-3-7 2V7Z" stroke="currentColor" stroke-width="1.3"/><path d="M11 5v18M19 8v18" stroke="currentColor" opacity=".4"/><path d="M8 18c3-7 7 4 13-4" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/><circle cx="8" cy="18" r="1.8" fill="currentColor"/><circle cx="21" cy="14" r="1.8" fill="currentColor"/></svg></span>
      <span class="agent-chat-launcher-label">{{ opened ? '收起助手' : '生活圈助手' }}<small>{{ opened ? '继续探索地图' : '问地点，查步行路线' }}</small></span>
      <span class="agent-chat-launcher-grip" aria-hidden="true">⠿</span>
    </button>
  </aside>
  </Teleport>
</template>
