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
