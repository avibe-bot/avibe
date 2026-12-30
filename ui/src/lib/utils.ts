import { clsx, type ClassValue } from "clsx"
import { extendTailwindMerge } from "tailwind-merge"

// The elevation and light-by-meaning shadows (index.css `--shadow-elevation-*`,
// `--shadow-unread`, `--shadow-decor-*`, `--shadow-mark-*`) are box-shadow sizes,
// so a caller's `shadow-none` or `shadow-elevation-3` replaces a primitive's
// default instead of both landing in the class list.
const ACCENT_SHADOWS = ["sm", "md"].flatMap((size) =>
  ["mint", "cyan", "violet", "gold"].map((accent) => `decor-${size}-${accent}`))
const twMerge = extendTailwindMerge({
  extend: {
    theme: {
      shadow: [
        "elevation-0", "elevation-1", "elevation-2", "elevation-2-live", "elevation-3", "elevation-3-up", "unread",
        ...ACCENT_SHADOWS, "decor-lg-mint", "decor-xl-mint", "mark-sm-mint", "mark-md-mint", "mark-sm-cyan",
      ],
    },
  },
})

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

function copyTextViaContainer(text: string, container: HTMLElement): boolean {
  const textarea = document.createElement('textarea')
  textarea.value = text
  textarea.setAttribute('readonly', '')
  textarea.tabIndex = -1
  textarea.style.position = 'fixed'
  textarea.style.top = '0'
  textarea.style.left = '0'
  textarea.style.width = '1px'
  textarea.style.height = '1px'
  textarea.style.padding = '0'
  textarea.style.border = '0'
  textarea.style.opacity = '0'
  textarea.style.pointerEvents = 'none'
  textarea.style.userSelect = 'text'
  textarea.style.setProperty('-webkit-user-select', 'text')

  const activeElement = document.activeElement instanceof HTMLElement ? document.activeElement : null
  const selection = document.getSelection()
  const rawRange = selection && selection.rangeCount > 0 ? selection.getRangeAt(0) : null
  const originalRange = rawRange && typeof rawRange.cloneRange === 'function' ? rawRange.cloneRange() : rawRange

  container.appendChild(textarea)

  try {
    textarea.focus({ preventScroll: true })
    textarea.select()
    textarea.setSelectionRange(0, textarea.value.length)
    return document.execCommand('copy')
  } catch {
    return false
  } finally {
    if (activeElement && activeElement.isConnected && activeElement !== document.body && activeElement !== document.documentElement) {
      activeElement.focus({ preventScroll: true })
    }
    textarea.remove()

    if (selection) {
      selection.removeAllRanges()
      if (originalRange) {
        try {
          selection.addRange(originalRange)
        } catch {
          // Ignore if the original range is no longer valid in the document.
        }
      }
    }
  }
}

export async function copyTextToClipboard(
  text: string,
  options?: { container?: HTMLElement | null },
): Promise<boolean> {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      // Fall through to the legacy copy path.
    }
  }

  if (typeof document === 'undefined' || !document.body) {
    return false
  }

  if (options && 'container' in options && options.container !== undefined) {
    const explicitContainer = options.container
    if (!(explicitContainer instanceof HTMLElement) || !explicitContainer.isConnected) {
      return false
    }
    return copyTextViaContainer(text, explicitContainer)
  }

  const textarea = document.createElement('textarea')
  textarea.value = text
  textarea.setAttribute('readonly', '')
  textarea.style.position = 'fixed'
  textarea.style.top = '0'
  textarea.style.left = '0'
  textarea.style.opacity = '0'
  textarea.style.pointerEvents = 'none'

  const activeElement = document.activeElement instanceof HTMLElement ? document.activeElement : null
  const selection = document.getSelection()
  const originalRange = selection && selection.rangeCount > 0 ? selection.getRangeAt(0) : null

  document.body.appendChild(textarea)
  textarea.focus()
  textarea.select()
  textarea.setSelectionRange(0, textarea.value.length)

  try {
    return document.execCommand('copy')
  } catch {
    return false
  } finally {
    document.body.removeChild(textarea)

    if (selection) {
      selection.removeAllRanges()
      if (originalRange) {
        selection.addRange(originalRange)
      }
    }

    activeElement?.focus()
  }
}
