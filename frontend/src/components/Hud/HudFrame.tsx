// The frame the instrument sits in: corner brackets, a scanline wash and a
// vignette. Pure decoration, and deliberately inert — `pointer-events-none`
// throughout, so none of it can ever intercept a click meant for a panel
// underneath.
//
// Scanlines are drawn as a repeating CSS gradient rather than an image so
// they stay crisp at any DPR and cost nothing to load. Kept very low
// contrast on purpose: at full strength they read as a broken screen
// rather than a CRT, and they must never make the conversation text
// harder to read.

export function HudFrame() {
  return (
    <div className="pointer-events-none absolute inset-0 z-20">
      {/* Vignette — pulls the eye to the centre where the core is. */}
      <div
        className="absolute inset-0"
        style={{
          background:
            "radial-gradient(ellipse at center, rgba(7,10,16,0) 45%, rgba(7,10,16,0.28) 82%, rgba(7,10,16,0.6) 100%)",
        }}
      />
      {/* Scanlines. */}
      <div
        className="absolute inset-0 opacity-[0.12]"
        style={{
          backgroundImage:
            "repeating-linear-gradient(to bottom, rgba(79,216,255,0.08) 0px, rgba(79,216,255,0.08) 1px, transparent 1px, transparent 3px)",
        }}
      />
      {/* Corner brackets. */}
      <Bracket className="left-3 top-12" corner="tl" />
      <Bracket className="right-3 top-12" corner="tr" />
      <Bracket className="bottom-3 left-3" corner="bl" />
      <Bracket className="bottom-3 right-3" corner="br" />
    </div>
  );
}

const EDGES: Record<string, string> = {
  tl: "border-l border-t",
  tr: "border-r border-t",
  bl: "border-b border-l",
  br: "border-b border-r",
};

function Bracket({ className, corner }: { className: string; corner: keyof typeof EDGES }) {
  return <div className={`absolute h-6 w-6 border-hud-accent/40 ${EDGES[corner]} ${className}`} />;
}
