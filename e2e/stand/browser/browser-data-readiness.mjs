export const presentRuntimeDataStates = ['ready', 'refreshing']

// Installed only in the test document. Record the browser input clock before
// application handlers run, independently of Playwright actionability waits.
export function installSwitchInputObservation() {
  if (window.top !== window) return
  let sequence = 0
  window.addEventListener('click', event => {
    if (!event.isTrusted || !(event.target instanceof Element)) return
    const entry = event.target.closest('.application-switch-menu .switch-entry[data-scenario-id]')
    if (!entry) return
    window.__adaosE2eSwitchInput = {
      sequence: ++sequence,
      scenario: entry.getAttribute('data-scenario-id'),
      inputMs: event.timeStamp,
      dispatchMs: performance.now(),
    }
  }, {capture:true, passive:true})
}

// Read the same widget-host attributes for the first visible target and the
// readiness wait. This function runs in the browser document via Playwright.
export function switchPresentationSnapshot({scenario, wantedIds, requireReady=false, requireMenuClosed=false, afterInputSequence}) {
  const input = window.__adaosE2eSwitchInput
  if (afterInputSequence !== undefined && (!(input?.sequence > afterInputSequence) || input.scenario !== scenario))
    return false
  const button = document.querySelector('ada-application-switcher .scenario-badge')
  const current = button?.getAttribute('data-scenario-id') === scenario &&
    new URL(location.href).searchParams.get('scenario_id') === scenario
  if (requireReady && !current) return false
  const visible = element => {
    const bounds = element.getBoundingClientRect(), style = getComputedStyle(element)
    return bounds.width > 0 && bounds.height > 0 && style.visibility !== 'hidden' && style.display !== 'none'
  }
  const all = [...document.querySelectorAll('ada-desktop [data-webui-widget-id]')].filter(visible)
  const selected = all.filter(el => !wantedIds.length || wantedIds.includes(el.getAttribute('data-webui-widget-id')))
  const widgets = selected.slice(0,64).map(el => ({
    id: el.getAttribute('data-webui-widget-id'), render: el.getAttribute('data-webui-render-state'),
    dataKind: el.getAttribute('data-webui-data-kind'), dataState: el.getAttribute('data-webui-data-state'),
    hasValue: el.getAttribute('data-webui-data-has-value') === 'true',
  }))
  const runtime = widgets.filter(widget => widget.dataKind && widget.dataKind !== 'static')
  const requiredPresent = wantedIds.every(id => widgets.some(widget => widget.id === id))
  const rendererReady = current && widgets.length > 0 && selected.length === widgets.length && requiredPresent &&
    widgets.every(widget => widget.render === 'ready')
  const currentDataReady = runtime.length > 0 && runtime.every(widget => widget.dataState === 'ready' && widget.hasValue)
  const retainedDataUsable = runtime.length > 0 && runtime.every(widget => ['ready','refreshing'].includes(widget.dataState) && widget.hasValue)
  const snapshot = {current, visibleHosts:all.length, targetHosts:selected.length, requiredPresent, widgets,
    rendererReady, runtimeDataSources:runtime.length, currentDataReady, retainedDataUsable,
    state: !current ? 'target_lost' : !rendererReady ? 'renderer_incomplete' :
      !runtime.length ? 'renderer_only' : currentDataReady ? 'current_data_ready' : 'data_incomplete'}
  if (current && input?.scenario === scenario) {
    const observationMs = performance.now()
    if (afterInputSequence !== undefined) {
      input.selectionMs ??= observationMs
      if (rendererReady) input.rendererReadyMs ??= observationMs
      const skills = runtime.filter(widget => widget.dataKind === 'skill')
      if (requiredPresent && skills.length && skills.every(widget => widget.dataState === 'ready' && widget.hasValue))
        input.skillDataReadyMs ??= observationMs
      if (rendererReady && currentDataReady) input.firstCurrentDataReadyMs ??= observationMs
    }
    snapshot.switchInput = {...input, observationMs}
  }
  if (requireMenuClosed && [...document.querySelectorAll('.application-switch-menu')].some(visible)) return false
  return requireReady && !['renderer_only','current_data_ready'].includes(snapshot.state) ? false : snapshot
}

export function missingRequiredData(required, states, runtimeKinds = ['api', 'mcp', 'skill', 'resourceQuery']) {
  return required.filter(id => !states.some(state => state.id === id && presentRuntimeDataStates.includes(state.state)
    && state.has_value === 'true' && runtimeKinds.includes(state.kind)))
}

export function switchPresentationQualification(samples, expected, requested) {
  const measured = samples.filter(row => !row.warmup)
  return {
    requested, measured:measured.length,
    rendererReady:measured.filter(row => row.presentation?.final?.rendererReady === true).length,
    currentDataReady:measured.filter(row => row.presentation?.final?.state === 'current_data_ready').length,
    rendererOnly:measured.filter(row => row.presentation?.final?.state === 'renderer_only').length,
    complete:requested && measured.length === expected &&
      measured.every(row => row.ready && row.presentation?.final?.state === 'current_data_ready'),
  }
}

export function warmUsefulDataQualification(samples, expected, thresholdMs) {
  const measured = samples.filter(row => !row.warmup)
  const times = measured
    .filter(row => row.ready && row.presentation?.final?.state === 'current_data_ready')
    .map(row => row.browserInputTiming?.currentDataReadyMs)
    .filter(value => Number.isFinite(value) && value >= 0)
  const complete = expected > 0 && measured.length === expected && times.length === expected
  times.sort((left, right) => left - right)
  const p95Ms = complete ? times[Math.ceil(times.length * .95) - 1] : null
  return {thresholdMs, expected, measured: measured.length, timed: times.length, p95Ms,
    passed: complete && p95Ms <= thresholdMs}
}
