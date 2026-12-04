import { useEffect, useLayoutEffect, useRef, useState } from "react";
import "./AirTooltipLayer.css";

interface Tip {
  text: string;
  /** Horizontal centre of the element, and its top and bottom edge, in window coordinates. */
  cx: number;
  top: number;
  bottom: number;
}

const EDGE = 8; // the tooltip never gets closer than this to a window edge
const GAP = 8; // space between the element and the tooltip

/** Air tooltip for every element that has a `title` attribute: white box, 12px text, 4px radius, elevation 4.
 *  The browser's own tooltip is suppressed by moving the text out of `title` while the pointer is on the element
 *  (the text is kept as the accessible name when the element has none). Mount once, near the app root. */
export default function AirTooltipLayer() {
  const [tip, setTip] = useState<Tip | null>(null);
  const timer = useRef<number | undefined>(undefined);
  const current = useRef<HTMLElement | null>(null);
  const box = useRef<HTMLDivElement>(null);
  const [pos, setPos] = useState<{ left: number; top: number } | null>(null);

  // Once the box is drawn, measure it and keep it fully inside the window (a button at the right edge would
  // otherwise leave it only a sliver of room and squeeze the text into a narrow column).
  useLayoutEffect(() => {
    if (!tip || !box.current) return setPos(null);
    const { width, height } = box.current.getBoundingClientRect();
    const left = Math.min(Math.max(tip.cx - width / 2, EDGE), Math.max(EDGE, window.innerWidth - width - EDGE));
    const above = tip.top - GAP - height;
    const top = above >= EDGE ? above : Math.min(tip.bottom + GAP, Math.max(EDGE, window.innerHeight - height - EDGE));
    setPos({ left, top });
  }, [tip]);

  useEffect(() => {
    const hide = () => {
      window.clearTimeout(timer.current);
      const el = current.current;
      if (el?.dataset.airTip) {
        el.setAttribute("title", el.dataset.airTip);
        delete el.dataset.airTip;
      }
      current.current = null;
      setTip(null);
    };

    const show = (el: HTMLElement) => {
      const text = el.getAttribute("title")?.trim();
      if (!text) return;
      if (current.current && current.current !== el) hide();
      current.current = el;
      el.dataset.airTip = text;
      if (!el.getAttribute("aria-label") && !el.textContent?.trim()) el.setAttribute("aria-label", text);
      el.removeAttribute("title");
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => {
        if (!el.isConnected) return hide();
        const r = el.getBoundingClientRect();
        setTip({ text, cx: r.left + r.width / 2, top: r.top, bottom: r.bottom });
      }, 350);
    };

    const onOver = (e: Event) => {
      const el = (e.target as HTMLElement | null)?.closest?.("[title]") as HTMLElement | null;
      if (el) show(el);
    };
    const onOut = (e: Event) => {
      const el = current.current;
      if (el && !el.contains((e as MouseEvent).relatedTarget as Node | null)) hide();
    };

    document.addEventListener("mouseover", onOver);
    document.addEventListener("focusin", onOver);
    document.addEventListener("mouseout", onOut);
    document.addEventListener("focusout", hide);
    document.addEventListener("mousedown", hide);
    document.addEventListener("keydown", hide);
    window.addEventListener("scroll", hide, true);
    return () => {
      document.removeEventListener("mouseover", onOver);
      document.removeEventListener("focusin", onOver);
      document.removeEventListener("mouseout", onOut);
      document.removeEventListener("focusout", hide);
      document.removeEventListener("mousedown", hide);
      document.removeEventListener("keydown", hide);
      window.removeEventListener("scroll", hide, true);
      hide();
    };
  }, []);

  if (!tip) return null;
  return (
    <div
      role="tooltip"
      ref={box}
      className="air-tooltip"
      style={pos ? { left: pos.left, top: pos.top } : { left: 0, top: 0, visibility: "hidden" }}
    >
      {tip.text}
    </div>
  );
}
