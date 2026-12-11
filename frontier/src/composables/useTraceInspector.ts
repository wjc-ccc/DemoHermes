import { computed, nextTick, onBeforeUnmount, onMounted, ref, type ComputedRef } from 'vue'
import type { TraceEvidence, TraceTab } from '@/types/traceReading'

/** Shared reading/inspector navigation for both trace details. */
export function useTraceInspector(evidence: ComputedRef<Map<string, TraceEvidence> | undefined>, close: () => void) {
  const selection = ref<{ key: string; tab: TraceTab } | null>(null)
  const selected = computed(() => selection.value ? evidence.value?.get(selection.value.key) : undefined)
  const dialog = ref<HTMLElement | null>(null), documentPane = ref<HTMLElement | null>(null)
  let scrollTop = 0, trigger: HTMLElement | null = null, priorFocus: HTMLElement | null = null

  function reset() { selection.value = null; scrollTop = 0; trigger = null }
  function captureScroll() { scrollTop = documentPane.value?.scrollTop || 0 }
  async function restoreScroll(isCurrent = () => true) {
    const lostSelection = selection.value && !evidence.value?.has(selection.value.key)
    if (lostSelection) selection.value = null
    await nextTick()
    if (isCurrent() && documentPane.value) {
      documentPane.value.scrollTop = scrollTop
      if (lostSelection) documentPane.value.focus({ preventScroll: true })
    }
  }
  async function inspect(key: string, tab?: TraceTab, event?: Event) {
    const item = evidence.value?.get(key)
    if (!item) return
    if (!selection.value) captureScroll()
    trigger = event?.currentTarget instanceof HTMLElement ? event.currentTarget : document.activeElement instanceof HTMLElement ? document.activeElement : null
    selection.value = { key, tab: tab || item.tabs[0]! }
    await nextTick()
    dialog.value?.querySelector<HTMLButtonElement>('.inspector-close')?.focus({ preventScroll: true })
  }
  async function closeEvidence() {
    selection.value = null
    await nextTick()
    if (documentPane.value) documentPane.value.scrollTop = scrollTop
    if (trigger?.isConnected) trigger.focus({ preventScroll: true })
    else documentPane.value?.focus({ preventScroll: true })
  }
  function dismiss() { if (selection.value) void closeEvidence(); else close() }
  function trapFocus(event: KeyboardEvent) {
    const controls = [...(dialog.value?.querySelectorAll<HTMLElement>('button:not(:disabled), select:not(:disabled), a[href], [tabindex="0"]') || [])].filter(control => control.getClientRects().length > 0)
    const first = controls[0], last = controls[controls.length - 1]
    if (event.shiftKey && (document.activeElement === first || document.activeElement === dialog.value)) { event.preventDefault(); last?.focus() }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus() }
  }
  onMounted(() => { priorFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null; dialog.value?.focus({ preventScroll: true }) })
  onBeforeUnmount(() => { if (priorFocus?.isConnected) priorFocus.focus({ preventScroll: true }) })
  return { selection, selected, dialog, documentPane, reset, captureScroll, restoreScroll, inspect, closeEvidence, dismiss, trapFocus }
}
