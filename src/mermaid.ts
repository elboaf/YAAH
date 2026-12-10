// #1140: mermaid diagram-fence rendering for agent chat messages.
//
// A ```mermaid fence draws as a themed SVG diagram instead of a code block.
// The renderer is Pele (MIT, zero runtime dependencies, synchronous): the
// SVG output is themed through CSS variables (--pele-*) mapped onto the
// app's zinc ladder in index.css, so diagrams follow the app theme without
// a re-render.
//
// SANITIZE-THEN-INSERT (the one documented exception to this file family's
// no-raw-HTML stance): Pele's render(source) returns an SVG *string*, and
// chat content is untrusted, so the string never goes in raw. verifySvg
// parses it with DOMParser ('fragment' mode - an inert document that never
// touches the live page) and accepts it ONLY as a single <svg> root whose
// subtree contains no <script>, no <foreignObject>, no on* event-attribute
// names, and no element outside the SVG namespace. Anything else rejects,
// and the caller falls back to the plain code block. Pele already escapes
// diagram text and filters links/styles internally; this check is
// defense-in-depth, test-enforced by the hostile-fence tests.
//
// The engine loads lazily on first mermaid fence (ensurePeleEngine, below)
// so its ~230 kB never joins the app's first paint; the fence renders as
// its code block until the engine lands, then as the diagram.

import { render } from 'pele/core'
import type { Diagram } from 'pele/core'

let engineReady: Promise<void> | null = null

/**
 * Load and register every diagram type exactly once (idempotent).
 *
 * The diagram imports are STATIC here, not dynamic: a dynamic
 * `import(\`pele/diagrams/${name}\`)` with a template-literal specifier is
 * unanalyzable - Vite leaves it as a runtime import that 404s in the
 * built app (only dev resolves it), breaking every diagram offline. The
 * whole engine is ~230 kB gzip and the markdown surface lazy-mounts it,
 * so bundling it with the mermaid module keeps the main chunk clean
 * enough and guarantees the bundle works air-gapped (#1140 AC).
 */
export function ensurePeleEngine(): Promise<void> {
  engineReady ??= (async () => {
    const core = await import('pele/core')
    const [
      agentflow,
      architecture,
      block,
      c4,
      classDiagram,
      cynefin,
      er,
      eventmodeling,
      flowchart,
      gantt,
      gitGraph,
      info,
      ishikawa,
      journey,
      kanban,
      mindmap,
      packet,
      pie,
      quadrantChart,
      radar,
      railroad,
      requirement,
      sankey,
      sequence,
      state,
      swimlane,
      timeline,
      treeView,
      treemap,
      usecase,
      venn,
      wardley,
      xychart,
    ] = await Promise.all([
      import('pele/diagrams/agentflow'),
      import('pele/diagrams/architecture'),
      import('pele/diagrams/block'),
      import('pele/diagrams/c4'),
      import('pele/diagrams/class'),
      import('pele/diagrams/cynefin'),
      import('pele/diagrams/er'),
      import('pele/diagrams/eventmodeling'),
      import('pele/diagrams/flowchart'),
      import('pele/diagrams/gantt'),
      import('pele/diagrams/gitGraph'),
      import('pele/diagrams/info'),
      import('pele/diagrams/ishikawa'),
      import('pele/diagrams/journey'),
      import('pele/diagrams/kanban'),
      import('pele/diagrams/mindmap'),
      import('pele/diagrams/packet'),
      import('pele/diagrams/pie'),
      import('pele/diagrams/quadrantChart'),
      import('pele/diagrams/radar'),
      import('pele/diagrams/railroad'),
      import('pele/diagrams/requirement'),
      import('pele/diagrams/sankey'),
      import('pele/diagrams/sequence'),
      import('pele/diagrams/state'),
      import('pele/diagrams/swimlane'),
      import('pele/diagrams/timeline'),
      import('pele/diagrams/treeView'),
      import('pele/diagrams/treemap'),
      import('pele/diagrams/usecase'),
      import('pele/diagrams/venn'),
      import('pele/diagrams/wardley'),
      import('pele/diagrams/xychart'),
    ])
    core.register(
      ...[
        agentflow,
        architecture,
        block,
        c4,
        classDiagram,
        cynefin,
        er,
        eventmodeling,
        flowchart,
        gantt,
        gitGraph,
        info,
        ishikawa,
        journey,
        kanban,
        mindmap,
        packet,
        pie,
        quadrantChart,
        radar,
        railroad,
        requirement,
        sankey,
        sequence,
        state,
        swimlane,
        timeline,
        treeView,
        treemap,
        usecase,
        venn,
        wardley,
        xychart,
      ].map((d) => d.default as Diagram<unknown>),
    )
  })().catch((e) => {
    // A failed chunk load must not poison later attempts.
    engineReady = null
    throw e
  })
  return engineReady
}

const SVG_NS = 'http://www.w3.org/2000/svg'

/**
 * Verify a Pele render output before it is inserted: a single <svg> root,
 * SVG-namespace-only elements, no <script>, no <foreignObject>, no on*
 * event attributes. Returns the parsed <svg> element or null (reject).
 */
export function verifySvg(svg: string): SVGSVGElement | null {
  const doc = new DOMParser().parseFromString(svg, 'image/svg+xml')
  // DOMParser signals a hard parse failure with a <parsererror> document.
  if (doc.getElementsByTagName('parsererror').length > 0) return null
  const root = doc.documentElement
  if (root === null || root.tagName !== 'svg' || root.namespaceURI !== SVG_NS) return null
  // The on* check covers the root's own attributes too: a root
  // `<svg onload=...>` is not in the descendant list, but the root is
  // imported into the live document like any other node (CodeRabbit #1144).
  for (let a = 0; a < root.attributes.length; a++) {
    if (/^on/i.test(root.attributes[a].name)) return null
  }
  const all = root.getElementsByTagName('*')
  for (let i = 0; i < all.length; i++) {
    const el = all[i]
    if (el.namespaceURI !== SVG_NS) return null
    const name = el.tagName
    if (name === 'script' || name === 'foreignObject') return null
    for (let a = 0; a < el.attributes.length; a++) {
      if (/^on/i.test(el.attributes[a].name)) return null
    }
  }
  return root as unknown as SVGSVGElement
}

/**
 * Render mermaid source to a verified SVG string. Synchronous: throws
 * PeleError (unsupported type, syntax, semantic, limit) or an Error from
 * the verifier when the source cannot be drawn safely. The caller turns
 * any throw into the plain code-block fallback - a broken diagram must
 * never take down message rendering.
 */
export function renderVerifiedMermaid(source: string): string {
  // responsive: false drops Pele's inline `max-width:100%;height:auto;`
  // (CodeRabbit #1144): an inline declaration beats any stylesheet rule,
  // so wide diagrams would shrink instead of scrolling horizontally. The
  // scroll container and height cap live in CSS and are unaffected.
  const result = render(source, { responsive: false })
  const svgEl = verifySvg(result.svg)
  if (svgEl === null) throw new Error('mermaid renderer output failed verification')
  return result.svg
}

/** Case-insensitive `mermaid` info string (a fence's first word). */
export function isMermaidLang(lang: string | undefined): boolean {
  return (lang ?? '').toLowerCase() === 'mermaid'
}

/**
 * Render memo (#1140 AC): keyed by fence source, so streamed re-renders
 * and remounts never re-run layout for a source already drawn. Holds the
 * verified SVG string; a source that fails verification is NOT cached -
 * a transient mid-stream failure must not stick after the source
 * completes. Bounded so a long conversation cannot grow it without
 * limit; eviction is insertion-order (a diagram already on screen keeps
 * its cache entry until the oldest 200 entries are dropped).
 */
const RENDER_CACHE_MAX = 200
const renderCache = new Map<string, string>()

export function memoizedMermaidRender(source: string): string {
  const hit = renderCache.get(source)
  if (hit !== undefined) return hit
  const svg = renderVerifiedMermaid(source)
  renderCache.set(source, svg)
  if (renderCache.size > RENDER_CACHE_MAX) {
    const oldest = renderCache.keys().next().value
    if (oldest !== undefined) renderCache.delete(oldest)
  }
  return svg
}

/** Test seam: drop the render memo. */
export function __clearMermaidRenderCache(): void {
  renderCache.clear()
}