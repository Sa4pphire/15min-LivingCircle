import { computed, onMounted, onUnmounted, ref, watch } from 'vue';

const EDGES = ['left', 'right', 'top', 'bottom'];
const clamp = (value, minimum, maximum) => Math.min(Math.max(value, minimum), maximum);

function viewport() {
  if (typeof window === 'undefined') return { left: 0, top: 0, width: 1024, height: 768 };
  const visual = window.visualViewport;
  return { left: visual?.offsetLeft || 0, top: visual?.offsetTop || 0,
    width: visual?.width || window.innerWidth, height: visual?.height || window.innerHeight };
}

function readDock(key) {
  try {
    const value = JSON.parse(window.localStorage.getItem(key));
    if (value?.version === 1 && EDGES.includes(value.edge) && Number.isFinite(value.ratio)) {
      return { edge: value.edge, ratio: clamp(value.ratio, 0, 1) };
    }
  } catch { /* Storage may be unavailable or contain an older format. */ }
  return null;
}

// Independent, viewport-relative docking for the launcher and the conversation.
// Persist an edge and a proportion, so a desktop position remains usable on mobile.
export function useAgentDock(element, { storageKey, fallbackSize, initialPosition, margin = 12 }) {
  const bounds = ref(viewport()), dragging = ref(false), dock = ref(readDock(storageKey));
  const size = ref({ ...fallbackSize });
  const position = ref({ x: 0, y: 0 });
  let gesture = null, observer, observedElement, keyboardMoving = false, suppressClickUntil = 0;
  let needsInitialMeasurement = !dock.value;

  function range() {
    const minX = bounds.value.left + Math.min(margin, bounds.value.width / 2);
    const minY = bounds.value.top + Math.min(margin, bounds.value.height / 2);
    return { minX, minY,
      maxX: Math.max(minX, bounds.value.left + bounds.value.width - margin - size.value.width),
      maxY: Math.max(minY, bounds.value.top + bounds.value.height - margin - size.value.height) };
  }

  function constrain(point) {
    const { minX, minY, maxX, maxY } = range();
    return { x: clamp(point.x, minX, maxX), y: clamp(point.y, minY, maxY) };
  }

  function applyDock() {
    const { minX, minY, maxX, maxY } = range();
    const { edge, ratio } = dock.value;
    position.value = ['left', 'right'].includes(edge)
      ? { x: edge === 'left' ? minX : maxX, y: minY + (maxY - minY) * ratio }
      : { x: minX + (maxX - minX) * ratio, y: edge === 'top' ? minY : maxY };
  }

  function remember() {
    try { window.localStorage.setItem(storageKey, JSON.stringify({ version: 1, ...dock.value })); }
    catch { /* Position memory is optional, including in private browsing. */ }
  }

  function snap({ persist = true } = {}) {
    position.value = constrain(position.value);
    const { minX, minY, maxX, maxY } = range();
    const distances = { left: position.value.x - minX, right: maxX - position.value.x,
      top: position.value.y - minY, bottom: maxY - position.value.y };
    const edge = EDGES.reduce((nearest, current) => distances[current] < distances[nearest] ? current : nearest, 'right');
    const ratio = ['left', 'right'].includes(edge)
      ? (position.value.y - minY) / Math.max(1, maxY - minY)
      : (position.value.x - minX) / Math.max(1, maxX - minX);
    dock.value = { edge, ratio: clamp(ratio, 0, 1) };
    applyDock();
    if (persist) remember();
  }

  function reset() {
    finishGesture(false);
    keyboardMoving = false;
    dragging.value = false;
    position.value = constrain(initialPosition({ bounds: bounds.value, size: size.value }));
    snap();
  }

  function refresh() {
    bounds.value = viewport();
    if (element.value?.offsetWidth && element.value?.offsetHeight) {
      size.value = { width: element.value.offsetWidth, height: element.value.offsetHeight };
      if (needsInitialMeasurement) {
        needsInitialMeasurement = false;
        position.value = constrain(initialPosition({ bounds: bounds.value, size: size.value }));
        snap({ persist: false });
        return;
      }
    }
    if (gesture || keyboardMoving) position.value = constrain(position.value);
    else if (dock.value) applyDock();
    else {
      position.value = constrain(initialPosition({ bounds: bounds.value, size: size.value }));
      snap({ persist: false });
    }
  }

  function isControl(event) {
    const control = event.target instanceof Element
      ? event.target.closest('button, a, input, textarea, select, [data-agent-no-drag]') : null;
    return control && control !== event.currentTarget;
  }

  function onPointerDown(event) {
    if (event.isPrimary === false || event.button !== 0 || isControl(event)) return;
    finishGesture(false);
    refresh();
    const handle = event.currentTarget;
    gesture = { id: event.pointerId, handle, startX: event.clientX, startY: event.clientY,
      origin: { ...position.value }, moved: false };
    handle.addEventListener('lostpointercapture', onLostCapture);
    try { handle.setPointerCapture(event.pointerId); } catch { /* Window listeners are the fallback. */ }
  }

  function onPointerMove(event) {
    if (!gesture || event.pointerId !== gesture.id) return;
    const dx = event.clientX - gesture.startX, dy = event.clientY - gesture.startY;
    if (!gesture.moved && Math.hypot(dx, dy) < 6) return;
    gesture.moved = true;
    dragging.value = true;
    event.preventDefault();
    position.value = constrain({ x: gesture.origin.x + dx, y: gesture.origin.y + dy });
  }

  function finishGesture(persist = true) {
    if (!gesture) return;
    const current = gesture;
    gesture = null;
    current.handle.removeEventListener('lostpointercapture', onLostCapture);
    try {
      if (current.handle.hasPointerCapture(current.id)) current.handle.releasePointerCapture(current.id);
    } catch { /* The browser may already have released a cancelled pointer. */ }
    dragging.value = false;
    if (current.moved) {
      suppressClickUntil = Date.now() + 350;
      snap({ persist });
    }
  }

  function onPointerEnd(event) {
    if (gesture?.id === event.pointerId) finishGesture();
  }

  function onLostCapture(event) {
    if (gesture?.id === event.pointerId) finishGesture();
  }

  function consumeDragClick(event) {
    // detail=0 denotes keyboard activation, which should always remain usable.
    if (event.detail !== 0 && Date.now() < suppressClickUntil) {
      event.preventDefault();
      event.stopPropagation();
      return true;
    }
    return false;
  }

  function onKeydown(event) {
    if (isControl(event)) return;
    if (event.key === 'Home') {
      event.preventDefault();
      reset();
      return;
    }
    const direction = { ArrowLeft: 'left', ArrowRight: 'right', ArrowUp: 'top', ArrowDown: 'bottom' }[event.key];
    if (!direction) return;
    event.preventDefault();
    if (event.altKey) {
      if (!dock.value) snap({ persist: false });
      dock.value = { edge: direction, ratio: dock.value.ratio };
      applyDock();
      remember();
      return;
    }
    keyboardMoving = true;
    dragging.value = true;
    const distance = event.shiftKey ? 48 : 16;
    position.value = constrain({ x: position.value.x + (direction === 'left' ? -distance : direction === 'right' ? distance : 0),
      y: position.value.y + (direction === 'top' ? -distance : direction === 'bottom' ? distance : 0) });
  }

  function finishKeyboard() {
    if (!keyboardMoving) return;
    keyboardMoving = false;
    dragging.value = false;
    snap();
  }

  function onKeyup(event) {
    if (event.key.startsWith('Arrow')) finishKeyboard();
  }

  function onViewportChange() {
    finishGesture();
    finishKeyboard();
    refresh();
  }

  const stopElementWatch = watch(element, value => {
    if (observedElement) observer?.unobserve(observedElement);
    observedElement = value;
    if (value) {
      observer?.observe(value);
      refresh();
    } else {
      finishGesture(false);
      finishKeyboard();
    }
  }, { flush: 'post' });

  onMounted(() => {
    if (typeof ResizeObserver !== 'undefined') {
      observer = new ResizeObserver(refresh);
      if (element.value) observer.observe(element.value);
    }
    window.addEventListener('pointermove', onPointerMove, { passive: false, capture: true });
    window.addEventListener('pointerup', onPointerEnd, true);
    window.addEventListener('pointercancel', onPointerEnd, true);
    window.addEventListener('resize', onViewportChange);
    window.addEventListener('blur', onViewportChange);
    window.visualViewport?.addEventListener('resize', onViewportChange);
    window.visualViewport?.addEventListener('scroll', onViewportChange);
    refresh();
  });

  onUnmounted(() => {
    stopElementWatch();
    finishGesture(false);
    finishKeyboard();
    observer?.disconnect();
    window.removeEventListener('pointermove', onPointerMove, true);
    window.removeEventListener('pointerup', onPointerEnd, true);
    window.removeEventListener('pointercancel', onPointerEnd, true);
    window.removeEventListener('resize', onViewportChange);
    window.removeEventListener('blur', onViewportChange);
    window.visualViewport?.removeEventListener('resize', onViewportChange);
    window.visualViewport?.removeEventListener('scroll', onViewportChange);
  });

  refresh();
  const style = computed(() => ({ left: `${position.value.x}px`, top: `${position.value.y}px`,
    maxWidth: `${Math.max(1, bounds.value.width - margin * 2)}px`,
    maxHeight: `${Math.max(1, bounds.value.height - margin * 2)}px`,
    '--agent-dock-origin': ({ left: 'left center', right: 'right center', top: 'center top', bottom: 'center bottom' })[dock.value?.edge || 'right'],
    '--agent-reveal-x': dock.value?.edge === 'left' ? '-18px' : dock.value?.edge === 'right' ? '18px' : '0px',
    '--agent-reveal-y': dock.value?.edge === 'top' ? '-18px' : dock.value?.edge === 'bottom' ? '18px' : '0px' }));
  return { style, dragging, position, size, edge: computed(() => dock.value?.edge || 'right'),
    onPointerDown, consumeDragClick, onKeydown, onKeyup, finishKeyboard, reset, refresh };
}
