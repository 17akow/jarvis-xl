// The centrepiece: J.A.R.V.I.S as a presence rather than a widget.
//
// This is a particle cloud, not a ring chart. The rings it replaced were
// honest but inert — a set of arcs whose only moving part was a spectrum
// ring, so when a reply started the whole thing effectively stopped and
// waited for numbers. The owner's word for it was that the core froze
// while Jarvis spoke, which is exactly what it did: everything else on
// screen was static geometry.
//
// So the core is now a body: ~2400 points on a slowly turning sphere,
// with a corona of spikes and a hot nucleus. It rotates and shimmers from
// its own clock at all times, in every mode. Speech does not ANIMATE it —
// speech DEFORMS something that was already alive. That distinction is
// the whole fix: there is no state in which this can stop moving, and no
// gap between audio messages long enough to look like a freeze.
//
// WHAT IS REAL AND WHAT IS NOT — the load-bearing distinction:
//
//   speaking   Each point's distance from the centre is pushed out by the
//              backend's eight MEASURED per-band levels (voice_manager.py's
//              _band_levels: a real FFT over the audio actually playing).
//              Bands map to latitude, so low frequencies swell the bottom
//              of the body and high ones the top — a deep voice and a
//              bright one visibly differ. Verified rather than asserted:
//              with the low bands pinned the cloud reaches 319px below
//              centre against 259 above, and with the high bands pinned
//              347 above against 256 below. The displacement is measured;
//              the rotation and shimmer underneath it are not, and are
//              identical in every mode, so they encode nothing.
//
//   listening  A travelling highlight, deliberately NOT amplitude-shaped.
//              The microphone lives in the backend now, so the browser has
//              no spectrum to read; points that rose and fell here would
//              look like levels while showing nothing measured. This
//              component has refused to draw fabricated amplitude since
//              Phase 7.1 and still does.
//
//   thinking   A scanning sweep — a state, not a measurement.
//   dormant    A slow breath, likewise.
//
// Levels are eased toward per FRAME rather than per message. The backend
// emits a level set every 100 ms (_CHUNK_MS); snapping to those would
// step ten times a second, which reads as stuttering rather than
// speaking. The easing is a rendering choice over real values, not an
// invention of values between them.
//
// Drawn with one canvas, one requestAnimationFrame loop and one time base
// so every layer stays phase-coherent. Points are bucketed by brightness
// and filled a bucket at a time: ~2400 points cost ~16 fillStyle changes
// a frame instead of 2400, which is what keeps this at 60fps next to a
// HUD full of polling panels.

import { useEffect, useRef, type RefObject } from "react";

export type CoreMode = "dormant" | "listening" | "thinking" | "speaking";

interface JarvisCoreProps {
  mode: CoreMode;
  /** Eight real per-band levels (0..1) from the backend while speaking.
   * A ref, not state: written per WS message, read per animation frame, so
   * it never triggers a React re-render. */
  levelsRef: RefObject<number[]>;
  accent?: string;
}

/** The body. Density is the whole effect: at 2200 the cloud read as
 * scattered dust rather than a volume, because additive blending only
 * produces a luminous core where points actually overlap.
 *
 * 6000 costs 0.72 ms per frame at 1183x1420 (measured in this browser,
 * whole draw: points, filaments, gradients and arcs) against a 16.67 ms
 * budget — 23x headroom. The count is set by how it looks, not by fear
 * of the number; there is room to go further if it ever wants to. */
const BODY_POINTS = 6000;
/** Corona spikes — the "virus" silhouette: a dense nucleus that is not
 * smooth, throwing club-tipped projections outward. */
const SPIKES = 64;
const POINTS_PER_SPIKE = 7;
/** Radiating filaments, as in the field lines of the reference image. */
const FILAMENTS = 34;
/** Brightness quantisation — see the fillStyle note in the header. */
const SHADES = 16;
/** Perspective strength. Large enough that the far side reads as far
 * without the near side ballooning. */
const FOCAL = 2.7;
const BANDS = 8;
const TAU = Math.PI * 2;
/** Per-frame easing toward the measured levels. */
const SMOOTHING = 0.18;

function hexToRgb(hex: string): [number, number, number] {
  const v = hex.replace("#", "");
  const n = parseInt(v.length === 3 ? v.replace(/./g, (c) => c + c) : v, 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

interface Point {
  /** Unit direction, unrotated. */
  x: number;
  y: number;
  z: number;
  /** Distance from the centre before any speech displacement. */
  r: number;
  /** Which measured band drives this point (by latitude). */
  band: number;
  /** Phase offset, so the cloud shimmers rather than pulsing as one. */
  seed: number;
  /** 0 = body, 1 = corona spike. Spikes reach further and burn hotter. */
  spike: number;
}

/** Deterministic pseudo-random in [0,1).
 *
 * The fractional part of a large-amplitude sine — the standard shader
 * hash. The obvious `(sin(i * k) + 1) / 2` is NOT a substitute and was
 * the first thing tried: it stays smooth in `i`, so neighbouring points
 * on the spiral get neighbouring radii and the golden-angle lattice
 * becomes visible as curved bands across the body. Taking the fraction
 * after a large multiply is what decorrelates it. */
function hash(n: number): number {
  const s = Math.sin(n * 127.1 + 311.7) * 43758.5453123;
  return s - Math.floor(s);
}

/** An evenly spread direction on the sphere.
 *
 * The golden-angle spiral rather than random directions: random ones clump
 * visibly at this count, and the clumps read as structure that isn't
 * there. Deterministic, so the body is the same object every mount. */
function fibonacci(i: number, count: number): [number, number, number] {
  const y = 1 - (i / (count - 1)) * 2;
  const radius = Math.sqrt(Math.max(0, 1 - y * y));
  const theta = i * 2.399963229728653;
  return [Math.cos(theta) * radius, y, Math.sin(theta) * radius];
}

/** Which measured band drives a point, from its latitude.
 *
 * INVERTED, and that is the point: canvas y grows downward, so a 3D +y of
 * +1 projects to the BOTTOM of the screen. Mapping band straight from
 * (y + 1) / 2 therefore put band 0 at the top and hung the low
 * frequencies — the loud ones, the ones that carry a voice — over the
 * head of the body instead of under it. Measured on synthetic speech
 * before the flip: bottom-to-top lit-pixel ratio 0.93, i.e. top-heavy,
 * the opposite of what this file has claimed since Phase 7.1. */
function bandForLatitude(y: number): number {
  return Math.min(BANDS - 1, Math.floor(((1 - y) / 2) * BANDS));
}

function buildCloud(): Point[] {
  const points: Point[] = [];

  for (let i = 0; i < BODY_POINTS; i++) {
    const [fx, fy, fz] = fibonacci(i, BODY_POINTS);
    // Jitter the direction as well as the radius. The lattice is regular
    // by construction, and a regular lattice on a rotating sphere shows
    // up as moiré; nudging each point off its lattice site costs the
    // evenness nothing at this count and removes the pattern.
    const x = fx + (hash(i) - 0.5) * 0.06;
    const y = fy + (hash(i + 7919) - 0.5) * 0.06;
    const z = fz + (hash(i + 104729) - 0.5) * 0.06;
    // A shell with thickness, not a soap bubble: without the spread the
    // silhouette is a hard-edged ball and the centre reads as empty.
    // Weighted toward the surface, which is what gives the dense rim and
    // luminous middle of the reference image — but only from 0.62, since
    // a long tail toward the centre just smears the cloud outward and
    // costs the definition the orb needs to read as an object.
    points.push({
      x,
      y,
      z,
      r: 0.62 + 0.38 * Math.pow(hash(i + 15485863), 0.55),
      band: bandForLatitude(fy),
      seed: hash(i + 32452843) * TAU,
      spike: 0,
    });
  }

  for (let s = 0; s < SPIKES; s++) {
    const [x, y, z] = fibonacci(s, SPIKES);
    const band = bandForLatitude(y);
    for (let k = 0; k < POINTS_PER_SPIKE; k++) {
      const along = k / (POINTS_PER_SPIKE - 1);
      points.push({
        x,
        y,
        z,
        // Short and club-tipped: a bumpy corona sitting ON the body. An
        // earlier reach of 1.34 turned each spike into a dotted ray a
        // third of the orb long, and sixty-four of those read as scratches
        // across the canvas rather than as a surface.
        r: 1.0 + along * 0.13,
        band,
        seed: hash(s * 31 + k) * TAU,
        spike: along,
      });
    }
  }

  return points;
}

export function JarvisCore({ mode, levelsRef, accent = "#4fd8ff" }: JarvisCoreProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const rafRef = useRef<number | null>(null);
  const smoothedRef = useRef<number[]>(new Array(BANDS).fill(0));
  // Mode in a ref as well as a prop: the draw loop is bound once, and
  // re-binding it on every state change would restart the animation phase
  // mid-sentence — a visible stutter exactly when the assistant starts
  // talking.
  const modeRef = useRef<CoreMode>(mode);
  modeRef.current = mode;

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const [ar, ag, ab] = hexToRgb(accent);
    const cloud = buildCloud();

    // Cyan at the rim, white at the heart. Precomputed per shade because
    // building a colour string per point per frame is the one thing that
    // actually shows up in a profile at this count.
    const shades: string[] = [];
    for (let i = 0; i < SHADES; i++) {
      const t = i / (SHADES - 1);
      const heat = Math.pow(t, 1.7);
      const r = Math.round(ar + (255 - ar) * heat);
      const g = Math.round(ag + (255 - ag) * heat);
      const b = Math.round(ab + (255 - ab) * heat);
      shades.push(`rgba(${r}, ${g}, ${b}, ${(0.1 + 0.9 * t).toFixed(3)})`);
    }
    // One reusable coordinate buffer per shade — allocating 2400 objects
    // every frame would hand the garbage collector a steady job and show
    // up as periodic hitching.
    const bucketXY: Float32Array[] = shades.map(() => new Float32Array(cloud.length * 3));
    const bucketCount = new Int32Array(SHADES);

    let phase = 0;
    let last = performance.now();

    function resize(): void {
      if (!canvas) return;
      const dpr = window.devicePixelRatio || 1;
      const rect = canvas.getBoundingClientRect();
      canvas.width = Math.max(1, Math.round(rect.width * dpr));
      canvas.height = Math.max(1, Math.round(rect.height * dpr));
      ctx?.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    resize();
    window.addEventListener("resize", resize);

    /** The eight numbers driving displacement this frame.
     *
     * Only the "speaking" branch returns anything measured; the others are
     * shapes of a state and say so in the header. */
    function bandLevels(activeMode: CoreMode): number[] {
      const smoothed = smoothedRef.current;
      let target: number[];

      if (activeMode === "speaking") {
        const raw = levelsRef.current ?? [];
        target = Array.from({ length: BANDS }, (_, i) => raw[i] ?? 0);
      } else if (activeMode === "listening") {
        // Attentive, not amplitude — see the header note.
        target = Array.from({ length: BANDS }, (_, i) => {
          const around = (i / BANDS - phase * 0.15 + 1) % 1;
          return 0.1 + 0.34 * Math.pow(1 - Math.abs(around - 0.5) * 2, 6);
        });
      } else if (activeMode === "thinking") {
        target = Array.from({ length: BANDS }, (_, i) => {
          const sweep = (i / BANDS + phase * 0.42) % 1;
          return 0.09 + 0.3 * Math.pow(1 - Math.abs(sweep - 0.5) * 2, 3);
        });
      } else {
        const breathe = (Math.sin(phase * 0.9) + 1) / 2;
        target = new Array(BANDS).fill(0.05 + breathe * 0.07);
      }

      for (let i = 0; i < BANDS; i++) {
        smoothed[i] += (target[i] - smoothed[i]) * SMOOTHING;
      }
      return smoothed;
    }

    function draw(now: number): void {
      if (!canvas || !ctx) return;
      // Time-based, not frame-based: on a 120 Hz display a per-frame
      // increment would spin the body twice as fast as on a 60 Hz one.
      const dt = Math.min(0.05, (now - last) / 1000);
      last = now;
      phase += dt;

      const w = canvas.clientWidth;
      const h = canvas.clientHeight;
      const cx = w / 2;
      const cy = h / 2;
      const unit = Math.min(w, h) / 2;
      const activeMode = modeRef.current;

      const levels = bandLevels(activeMode);
      let energy = 0;
      for (let i = 0; i < BANDS; i++) energy += levels[i];
      energy /= BANDS;

      ctx.clearRect(0, 0, w, h);
      // Additive: overlapping points accumulate into the bright core
      // instead of painting over each other, which is what makes a cloud
      // of dim dots read as one luminous body.
      ctx.globalCompositeOperation = "lighter";

      const yaw = phase * 0.17;
      const pitch = Math.sin(phase * 0.11) * 0.38;
      const cosY = Math.cos(yaw);
      const sinY = Math.sin(yaw);
      const cosX = Math.cos(pitch);
      const sinX = Math.sin(pitch);
      // The orb occupies a defined part of the frame rather than filling
      // it. Spread over the whole canvas the same points read as thin,
      // because density per pixel is what additive blending turns into
      // light.
      const scale = unit * 0.4;

      drawFilaments(cx, cy, unit, energy, yaw);

      bucketCount.fill(0);

      for (let i = 0; i < cloud.length; i++) {
        const p = cloud[i];

        // Rotate about Y, then X. Latitude is preserved by the yaw, so a
        // band stays attached to its part of the body as it turns.
        const x1 = p.x * cosY + p.z * sinY;
        const z1 = p.z * cosY - p.x * sinY;
        const y2 = p.y * cosX - z1 * sinX;
        const z2 = z1 * cosX + p.y * sinX;

        // Shimmer is decoration and is present in every mode; the band
        // term is the measured part while speaking.
        const shimmer = 0.012 * Math.sin(phase * 2.1 + p.seed);
        const drive = levels[p.band];
        const reach = p.r * (1 + drive * (0.34 + p.spike * 0.55) + shimmer);

        const zz = z2 * reach;
        const depth = FOCAL / (FOCAL - zz);
        const sx = cx + x1 * reach * scale * depth;
        const sy = cy + y2 * reach * scale * depth;

        // Nearer points are brighter and larger; the hot centre of the
        // body outranks both, so the middle burns through the near face.
        const nearness = (depth - FOCAL / (FOCAL + 1)) / (FOCAL / (FOCAL - 1) - FOCAL / (FOCAL + 1));
        const heat = Math.min(
          1,
          (1 - p.r) * 1.15 + nearness * 0.32 + drive * 0.5 + p.spike * 0.25,
        );
        const shade = Math.min(SHADES - 1, Math.max(0, Math.round(heat * (SHADES - 1))));

        const n = bucketCount[shade]++;
        const buf = bucketXY[shade];
        buf[n * 3] = sx;
        buf[n * 3 + 1] = sy;
        // The club at the end of each spike, and a gentle size falloff
        // with distance for everything else. The club stays modest: these
        // are axis-aligned rects, so past about three pixels they stop
        // reading as bright points and start reading as stray squares.
        buf[n * 3 + 2] = (p.spike === 1 ? 1.7 : 1) * (0.8 + nearness * 0.9) * (unit / 340);
      }

      for (let s = 0; s < SHADES; s++) {
        const n = bucketCount[s];
        if (n === 0) continue;
        ctx.fillStyle = shades[s];
        const buf = bucketXY[s];
        for (let i = 0; i < n; i++) {
          const size = buf[i * 3 + 2];
          ctx.fillRect(buf[i * 3] - size / 2, buf[i * 3 + 1] - size / 2, size, size);
        }
      }

      drawNucleus(cx, cy, unit, energy);
      drawInstrumentRings(cx, cy, unit, energy);

      ctx.globalCompositeOperation = "source-over";
      rafRef.current = requestAnimationFrame(draw);
    }

    /** Field lines curving away from the body, as in the reference image.
     *
     * They start AT the orb's edge and reach a bounded distance past it.
     * An earlier version started them near the centre and let them run to
     * the frame: long near-straight strokes across open black read as
     * scratches on the screen rather than as anything leaving the object.
     * Pure atmosphere either way — they carry no value, and differ
     * between modes only in how far they reach. */
    function drawFilaments(
      cx: number,
      cy: number,
      unit: number,
      energy: number,
      yaw: number,
    ): void {
      if (!ctx) return;
      ctx.lineWidth = 1;
      for (let i = 0; i < FILAMENTS; i++) {
        const angle = (i / FILAMENTS) * TAU + yaw * 0.5;
        const bend = 0.34 + 0.16 * Math.sin(phase * 0.7 + i * 1.3);
        const from = unit * 0.34;
        const to = unit * (0.5 + 0.1 * energy + 0.04 * Math.sin(phase * 1.1 + i));
        ctx.beginPath();
        ctx.moveTo(cx + Math.cos(angle) * from, cy + Math.sin(angle) * from);
        ctx.quadraticCurveTo(
          cx + Math.cos(angle + bend * 0.5) * (from + to) * 0.5,
          cy + Math.sin(angle + bend * 0.5) * (from + to) * 0.5,
          cx + Math.cos(angle + bend) * to,
          cy + Math.sin(angle + bend) * to,
        );
        ctx.strokeStyle = `rgba(${ar}, ${ag}, ${ab}, ${(0.07 + energy * 0.1).toFixed(3)})`;
        ctx.stroke();
      }
    }

    /** The arc-reactor heart: a tight white centre inside a wider wash.
     *
     * Two gradients rather than one. A single stop from white to nothing
     * fades out long before the cloud's inner edge, leaving a grey smudge;
     * a small hard core plus a broad halo is what actually reads as
     * something burning inside the body. */
    function drawNucleus(cx: number, cy: number, unit: number, energy: number): void {
      if (!ctx) return;
      const halo = unit * 0.34 * (1 + energy * 0.26);
      const wash = ctx.createRadialGradient(cx, cy, 0, cx, cy, halo);
      wash.addColorStop(0, `rgba(${ar}, ${ag}, ${ab}, ${(0.3 + energy * 0.3).toFixed(3)})`);
      wash.addColorStop(0.45, `rgba(${ar}, ${ag}, ${ab}, ${(0.1 + energy * 0.16).toFixed(3)})`);
      wash.addColorStop(1, `rgba(${ar}, ${ag}, ${ab}, 0)`);
      ctx.fillStyle = wash;
      ctx.beginPath();
      ctx.arc(cx, cy, halo, 0, TAU);
      ctx.fill();

      const heart = unit * 0.12 * (1 + energy * 0.4);
      const hot = ctx.createRadialGradient(cx, cy, 0, cx, cy, heart);
      hot.addColorStop(0, `rgba(255, 255, 255, ${(0.7 + energy * 0.3).toFixed(3)})`);
      hot.addColorStop(0.4, `rgba(220, 248, 255, ${(0.34 + energy * 0.3).toFixed(3)})`);
      hot.addColorStop(1, `rgba(${ar}, ${ag}, ${ab}, 0)`);
      ctx.fillStyle = hot;
      ctx.beginPath();
      ctx.arc(cx, cy, heart, 0, TAU);
      ctx.fill();
    }

    /** Two thin arcs, counter-rotating. The body alone is organic to the
     * point of being shapeless; these are what keep it reading as an
     * instrument someone built rather than a lava lamp. */
    function drawInstrumentRings(cx: number, cy: number, unit: number, energy: number): void {
      if (!ctx) return;
      const spans: [number, number, number, number][] = [
        [unit * 0.62, -phase * 0.22, 0.5, 2],
        [unit * 0.68, phase * 0.15, 0.28, 1],
      ];
      for (const [radius, rotation, alpha, width] of spans) {
        ctx.lineWidth = width;
        ctx.strokeStyle = `rgba(${ar}, ${ag}, ${ab}, ${(alpha * (0.4 + energy)).toFixed(3)})`;
        for (const [from, to] of [
          [0.1, 1.15],
          [1.7, 2.6],
          [3.3, 4.4],
          [4.8, 5.5],
        ]) {
          ctx.beginPath();
          ctx.arc(cx, cy, radius, from + rotation, to + rotation);
          ctx.stroke();
        }
      }
    }

    rafRef.current = requestAnimationFrame(draw);
    return () => {
      window.removeEventListener("resize", resize);
      if (rafRef.current) cancelAnimationFrame(rafRef.current);
    };
    // accent is the only thing that changes how colours are computed; mode
    // is read through a ref on purpose (see modeRef above).
  }, [accent, levelsRef]);

  return <canvas ref={canvasRef} className="h-full w-full" aria-hidden="true" />;
}
