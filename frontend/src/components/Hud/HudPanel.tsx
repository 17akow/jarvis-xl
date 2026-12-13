// A consistent bordered/labeled card shell for every HUD region (Phase 7)
// -- keeps each panel's own component focused on its data, not repeated
// chrome.
//
// Phase 12: glass rather than a solid card. The core now fills the frame
// BEHIND these panels, so an opaque background would cut holes in it and
// the screen would read as boxes on a picture. A translucent fill plus a
// backdrop blur lets the glow through while keeping small text legible --
// the blur is what does that, not the opacity, which is why both are here.

import type { ReactNode } from "react";

interface HudPanelProps {
  title: string;
  children: ReactNode;
  className?: string;
}

export function HudPanel({ title, children, className }: HudPanelProps) {
  return (
    <section
      className={`rounded-md border border-hud-accent/15 bg-hud-panel/55 p-3 shadow-[0_0_24px_rgba(0,0,0,0.45)] backdrop-blur-md ${className ?? ""}`}
    >
      <h2 className="mb-2 font-hud-mono text-[11px] font-semibold tracking-[0.14em] text-hud-accent/60 uppercase">
        {title}
      </h2>
      {children}
    </section>
  );
}

/** An honest "nothing yet" state -- never fabricated placeholder data. */
export function HudEmptyState({ children }: { children: ReactNode }) {
  return <p className="text-xs text-hud-text-faint italic">{children}</p>;
}
