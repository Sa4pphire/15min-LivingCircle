// Only the application backend knows the model endpoint and API key.
export class AgentClientError extends Error {
  constructor(code, message, status = 0) {
    super(message);
    this.name = 'AgentClientError';
    this.code = code;
    this.status = status;
  }
}

export function validAgentContext(context) {
  return typeof context?.regionId === 'string' && Boolean(context.regionId)
    && ['real', 'synthetic'].includes(context.mode)
    && typeof context.analysisId === 'string' && Boolean(context.analysisId)
    && Number.isInteger(context.resultRevision) && context.resultRevision >= 0;
}

export function validAgentScope(scope) {
  return typeof scope?.regionId === 'string' && Boolean(scope.regionId) && ['real', 'synthetic'].includes(scope.mode);
}

export function sameAgentScope(first, second) {
  return validAgentScope(first) && validAgentScope(second) && first.regionId === second.regionId && first.mode === second.mode;
}

export function sameAgentContext(first, second) {
  return validAgentContext(first) && validAgentContext(second)
    && ['regionId', 'mode', 'analysisId', 'resultRevision'].every(key => first[key] === second[key]);
}

async function readJson(response) {
  let data;
  try {
    data = await response.json();
  } catch {
    throw new AgentClientError('AGENT_INVALID_RESPONSE', '助手服务返回了无法读取的响应。', response.status);
  }
  if (!response.ok) {
    throw new AgentClientError(data?.detail?.code || 'AGENT_HTTP_ERROR',
      typeof data?.detail?.message === 'string' ? data.detail.message : '助手请求未完成，请稍后重试。', response.status);
  }
  return data;
}

async function requestJson(path, options, { signal, fetchImpl = fetch, timeoutMs }) {
  const controller = new AbortController();
  let timedOut = false;
  const cancel = () => controller.abort();
  signal?.addEventListener('abort', cancel, { once: true });
  if (signal?.aborted) controller.abort();
  const timer = setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs);
  try {
    return await readJson(await fetchImpl(path, { ...options, signal: controller.signal }));
  } catch (error) {
    if (timedOut) {
      throw new AgentClientError('AGENT_CLIENT_TIMEOUT', '等待助手响应超时，请稍后重试。');
    }
    if (controller.signal.aborted) throw new DOMException('Assistant request cancelled', 'AbortError');
    if (error instanceof AgentClientError) throw error;
    throw new AgentClientError('AGENT_NETWORK_ERROR', '暂时无法连接助手服务，请检查后端是否已启动。');
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener('abort', cancel);
  }
}

export async function requestAgentStatus(options = {}) {
  const data = await requestJson('/api/v1/agent/status', { cache: 'no-store' }, { ...options, timeoutMs: 10_000 });
  if (typeof data?.enabled !== 'boolean' || typeof data.configured !== 'boolean') {
    throw new AgentClientError('AGENT_INVALID_RESPONSE', '助手配置状态无法读取。');
  }
  return { enabled: data.enabled, configured: data.configured };
}

function validPlace(place) {
  return typeof place?.id === 'string' && Boolean(place.id) && typeof place.name === 'string' && Boolean(place.name)
    && typeof place.address === 'string' && ['bd09ll', 'wgs84ll'].includes(place.coordType)
    && Number.isFinite(place.lng) && Math.abs(place.lng) <= 180 && Number.isFinite(place.lat) && Math.abs(place.lat) < 85;
}

function validNavigation(navigation, scope) {
  return /^[a-f0-9]{32}$/.test(navigation?.planId) && sameAgentScope(navigation.scope, scope)
    && ['ready', 'needs_selection'].includes(navigation.status)
    && ['originCandidates', 'destinationCandidates'].every(key => Array.isArray(navigation[key])
      && navigation[key].length > 0 && navigation[key].length <= 5 && navigation[key].every(validPlace))
    && [['originCandidates', 'selectedOriginId'], ['destinationCandidates', 'selectedDestinationId']]
      .every(([list, selected]) => navigation[selected] == null ? navigation.status !== 'ready'
        : navigation[list].some(place => place.id === navigation[selected]));
}

function validJourneyStart(action, scope) {
  return action?.type === 'start_journey' && /^[a-f0-9]{32}$/.test(action.planId)
    && sameAgentScope(action.scope, scope) && validPlace(action.origin) && validPlace(action.destination);
}

export async function requestAgentChat({ message, conversationId, context = null, scope = context }, options = {}) {
  if (!validAgentScope(scope) || (context !== null && (!validAgentContext(context) || !sameAgentScope(context, scope)))) {
    throw new AgentClientError('AGENT_CONTEXT_CHANGED', '当前地图信息无效，请重新打开区域。');
  }
  const data = await requestJson('/api/v1/agent/chat', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ message, conversationId: conversationId || null, context, scope: { regionId: scope.regionId, mode: scope.mode } }),
  }, { ...options, timeoutMs: 110_000 });
  if (!(context === null ? data?.context === null : sameAgentContext(data?.context, context))
      || !sameAgentScope(data?.scope, scope) || typeof data.conversationId !== 'string' || !data.conversationId
      || typeof data.reply !== 'string' || !data.reply.trim() || !Array.isArray(data.facilities)
      || data.facilities.length > 30 || data.facilities.some(item => typeof item?.id !== 'string' || !item.id
        || typeof item.name !== 'string' || !item.name)) {
    throw new AgentClientError('AGENT_INVALID_RESPONSE', '助手返回的回答与当前分析不一致，请重新提问。');
  }
  if (data.navigation != null && !validNavigation(data.navigation, scope)) {
    throw new AgentClientError('AGENT_INVALID_RESPONSE', '助手返回的地点候选无效，请重新提问。');
  }
  if (data.mapAction?.type === 'start_journey') {
    if (!validJourneyStart(data.mapAction, scope) || data.navigation?.planId !== data.mapAction.planId
        || data.navigation.selectedOriginId !== data.mapAction.origin.id
        || data.navigation.selectedDestinationId !== data.mapAction.destination.id) {
      throw new AgentClientError('AGENT_INVALID_RESPONSE', '助手返回的起终点与当前地图不一致。');
    }
  } else if (data.mapAction != null && (!validAgentContext(context) || data.mapAction.type !== 'show_route'
      || typeof data.mapAction.poiId !== 'string' || !data.mapAction.poiId
      || data.mapAction.route?.poiId !== data.mapAction.poiId
      || data.mapAction.route?.analysisId !== context.analysisId || data.mapAction.route.status !== 'ready')) {
    throw new AgentClientError('AGENT_INVALID_RESPONSE', '助手返回的路线与当前分析不一致。');
  }
  return data;
}

export async function requestAgentJourneySelection({ conversationId, planId, scope, originId, destinationId }, options = {}) {
  if (!validAgentScope(scope) || !/^[a-f0-9]{32}$/.test(planId)) {
    throw new AgentClientError('AGENT_CONTEXT_CHANGED', '这份地点候选已失效，请重新提问。');
  }
  const data = await requestJson('/api/v1/agent/journeys/select', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ conversationId, planId, scope, originId, destinationId }),
  }, { ...options, timeoutMs: 110_000 });
  if (data.conversationId !== conversationId || !validNavigation(data.navigation, scope)
      || data.navigation.planId !== planId || !validJourneyStart(data.mapAction, scope) || data.mapAction.planId !== planId
      || data.mapAction.origin.id !== originId || data.mapAction.destination.id !== destinationId) {
    throw new AgentClientError('AGENT_INVALID_RESPONSE', '所选地点无法用于当前地图，请重新提问。');
  }
  return data;
}

export async function requestAgentJourneyRoute({ conversationId, planId, context }, options = {}) {
  if (!validAgentContext(context)) throw new AgentClientError('ANALYSIS_NOT_READY', '起点分析尚未完成。');
  const data = await requestJson('/api/v1/agent/journeys/route', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ conversationId, planId, context }),
  }, { ...options, timeoutMs: 110_000 });
  const action = data.mapAction;
  if (data.conversationId !== conversationId || !sameAgentContext(data.context, context)
      || typeof data.reply !== 'string' || action?.type !== 'show_journey_route' || action.planId !== planId
      || !sameAgentContext(action.context, context) || !validPlace(action.origin) || !validPlace(action.destination)
      || action.route?.analysisId !== context.analysisId || action.route?.poiId !== action.destination.id
      || action.route?.status !== 'ready') {
    throw new AgentClientError('AGENT_INVALID_RESPONSE', '路线与当前起点或终点不一致。');
  }
  return data;
}
