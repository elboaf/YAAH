import '@testing-library/jest-dom/vitest'

// jsdom does not implement the Drag Events spec, so `DragEvent` is undefined
// in the test environment. The composer's drop handler reads e.dataTransfer off
// a DragEvent; absent a polyfill that path throws ReferenceError, which escapes
// as an uncaught exception and fails the whole vitest run even though the test
// itself passes (the composer catches the error). Provide it as an Event
// subclass carrying the drag properties the composer reads.
if (typeof globalThis.DragEvent === 'undefined') {
  class DragEventPolyfill extends Event {
    dataTransfer: unknown = null
    clientX = 0
    clientY = 0
  }
  globalThis.DragEvent = DragEventPolyfill as unknown as typeof DragEvent
}

// jsdom does not implement ClipboardEvent, but Lexical's clipboard module
// references it as a value (objectKlassEquals(event, ClipboardEvent)) and the
// composer's paste listener types its event as ClipboardEvent. Absent a
// polyfill that throws ReferenceError, which escapes as an uncaught exception
// and fails the whole vitest run even though the asserting test passes. Provide
// it as an Event subclass carrying the clipboardData the handlers read.
if (typeof globalThis.ClipboardEvent === 'undefined') {
  class ClipboardEventPolyfill extends Event {
    clipboardData = { files: [] as File[], getData: () => '', setData: () => {} }
  }
  globalThis.ClipboardEvent = ClipboardEventPolyfill as unknown as typeof ClipboardEvent
}

// jsdom's Range has no getBoundingClientRect(), but Lexical's caret/selection
// code calls it (getCaretRect → $updateDOMSelection) on every commit. Absent a
// polyfill that throws TypeError as an uncaught exception and fails the whole
// vitest run even though the asserting test passes. Return a zero rect — the
// composer tests don't care about geometry, only that the call resolves.
if (typeof globalThis.Range !== 'undefined' && typeof globalThis.Range.prototype.getBoundingClientRect !== 'function') {
  globalThis.Range.prototype.getBoundingClientRect = function () {
    return { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0, x: 0, y: 0 } as DOMRect
  }
}

// jsdom does not implement window.matchMedia. Components that gate layout
// on viewport width (the phone pass, #988 follow-ups) read it at mount;
// absent, they throw TypeError and fail unrelated tests. Provide the
// minimal MediaQueryList contract: always-unmatched, no listeners.
if (typeof window !== 'undefined' && typeof window.matchMedia !== 'function') {
  window.matchMedia = ((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => {}, // deprecated but still called by some libs
    removeListener: () => {}, // deprecated but still called by some libs
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia
}
