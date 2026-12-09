/** Shared Settings chrome (#1111): the card frame and the field input class.
 *  Used by the lazy-loaded SettingsView module and by LanHostingSettingsCard,
 *  which stays in components.tsx. Extracted verbatim - behavior unchanged. */
import type { ReactNode } from 'react'

/** Shared field chrome: raised fill, hairline border, blue focus border.
 *  Width is set per-use (w-full / flex-1 / fixed). */
export const settingsInputCls =
  'rounded   bg-zinc-800 px-2 py-1 font-mono text-xs text-zinc-100 focus:border-zinc-500 focus:outline-none'

export function SettingsCard({
  title,
  className = '',
  children,
}: {
  title: string
  className?: string
  children: ReactNode
}) {
  return (
    <section className={`rounded-lg border border-zinc-700 bg-zinc-800 p-3 ${className}`}>
      <h3 className="mb-2.5 font-mono text-[10px] font-medium uppercase tracking-[0.1em] text-zinc-500">
        {title}
      </h3>
      {children}
    </section>
  )
}
