import { invoke } from '@tauri-apps/api/core'
import { listen } from '@tauri-apps/api/event'

import {
  projectBootstrapCard,
  selectLocale,
  type BootstrapCardView,
  type BootstrapCatalog,
  type BootstrapStatus,
} from '@/desktop/bootstrapView'

import { connect } from './connection'
import './styles.css'

declare const __DESKTOP_BOOTSTRAP_CATALOGS__: Record<'en' | 'zh', BootstrapCatalog>

const STATUS_EVENT = 'bootstrap-status'

const root = document.documentElement
const messageEl = requireElement('message')
const originRowEl = requireElement('origin-row')
const originEl = requireElement('origin')
const trackEl = requireElement('track')
const actionsEl = requireElement('actions')
const hintEl = requireElement('hint')
const retryEl = requireElement<HTMLButtonElement>('retry')
const helpEl = requireElement<HTMLButtonElement>('help')
const locale = selectLocale(navigator.languages)
const catalog = __DESKTOP_BOOTSTRAP_CATALOGS__[locale]

/** When a reader of a still-starting window may start to wonder. */
const SLOW_START_MS = 15_000

let sawEvent = false
let slow = false
// The page shows "not responding", not a status from the app.
let unavailable = false
let lastStatus: BootstrapStatus | null = null

root.lang = locale
hintEl.textContent = catalog.slowStart
retryEl.textContent = catalog.retry
helpEl.textContent = catalog.installationHelp
applyView(projectBootstrapCard(null, catalog, { slow: false, unavailable: false }))
let slowTimer = 0
startSlowClock()

/** Times the wait from the start of this attempt: page load, or a new start after a failure. */
function startSlowClock(): void {
  window.clearTimeout(slowTimer)
  slow = false
  slowTimer = window.setTimeout(() => {
    slow = true
    showSlowHint()
  }, SLOW_START_MS)
}

function requireElement<T extends HTMLElement = HTMLElement>(id: string): T {
  const element = document.getElementById(id)
  if (!element) {
    throw new Error(`bootstrap markup is missing #${id}`)
  }
  return element as T
}

function applyView(view: BootstrapCardView): void {
  root.dataset.phase = view.phase
  messageEl.textContent = view.message
  originEl.textContent = view.origin ?? ''
  originRowEl.hidden = view.origin === null
  trackEl.hidden = !view.showTrack
  retryEl.hidden = !view.showRetry
  helpEl.hidden = !view.showHelp
  actionsEl.hidden = !view.showActions
  hintEl.hidden = !view.showHint
  document.title = view.documentTitle
}

function render(status: BootstrapStatus): void {
  unavailable = false
  lastStatus = status
  if (root.dataset.phase === 'failed' && status.phase !== 'failed') {
    startSlowClock()
  }
  retryEl.disabled = false
  applyView(projectBootstrapCard(status, catalog, { slow, unavailable: false }))
}

/** The second line appears only while the app is still starting, and only once the wait is long. */
function showSlowHint(): void {
  hintEl.hidden = !projectBootstrapCard(lastStatus, catalog, { slow, unavailable }).showHint
}

/** The page's state before the first status arrives: the app is starting. */
function renderStarting(): void {
  unavailable = false
  lastStatus = null
  retryEl.disabled = false
  applyView(projectBootstrapCard(null, catalog, { slow, unavailable: false }))
}

retryEl.addEventListener('click', () => {
  // Disable synchronously so a double click cannot queue two runs. The native
  // command reports whether it acquired bootstrap ownership; a rejected retry
  // stays visible instead of waiting forever for an event that will not arrive.
  retryEl.disabled = true
  void invoke<boolean>('bootstrap_retry')
    .then((scheduled) => {
      // Once scheduled, status events own both visibility and enabled state.
      // A fast terminal event may already have rendered Retry again before this
      // promise resolves, so the response must not overwrite that newer state.
      if (!scheduled) {
        retryEl.disabled = false
      }
    })
    .catch((error: unknown) => {
      // The app answered a moment ago with the failure on screen; one refused
      // call does not make it unresponsive. Keep that failure and its actions.
      console.error('bootstrap retry failed', error)
      retryEl.disabled = false
    })
})

helpEl.addEventListener('click', () => {
  void invoke('open_install_docs').catch((error: unknown) => {
    console.error('installation docs could not be opened', error)
  })
})

function start(): Promise<void> {
  return connect({
    // Subscribe before asking for the current value, so a status published
    // while this page was still loading cannot be missed.
    subscribe: () =>
      listen<BootstrapStatus>(STATUS_EVENT, (event) => {
        sawEvent = true
        render(event.payload)
      }),
    snapshot: async () => {
      const current = await invoke<BootstrapStatus | null>('bootstrap_status')
      // If a newer event arrived before the snapshot resolved, keep that newer
      // state. The snapshot exists only to populate a page that loaded mid-run.
      if (current && !sawEvent) {
        render(current)
      }
    },
    heardFromApp: () => sawEvent,
    onStuck: reportUnavailable,
    onRecovered: () => {
      // A status may already have replaced the message; if not, the app has
      // answered without one yet, so it is starting.
      if (unavailable) {
        renderStarting()
      }
    },
  })
}

/**
 * The native side is the only thing that can answer these calls. When it has
 * not answered for a long time, the page says so plainly instead of sitting on
 * a spinner forever.
 */
function reportUnavailable(error: unknown): void {
  console.error('bootstrap command failed', error)
  unavailable = true
  applyView(projectBootstrapCard(lastStatus, catalog, { slow, unavailable: true }))
}

void start()
