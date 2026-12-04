import { useEffect, useId, useRef, useState } from "react";
import { AirSvg } from "./icons";
import "./AirSelect.css";

export interface AirSelectOption {
  value: string;
  label: string;
}

interface AirSelectProps {
  options: AirSelectOption[];
  /** Selected value; "" shows the placeholder. */
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  ariaLabel?: string;
  id?: string;
  /** "sm" = 32px high field (inline in a sentence or toolbar), default 48px. */
  size?: "sm" | "md";
  className?: string;
  /** Show the menu wider than the field (long option text). */
  wideMenu?: boolean;
}

/** Air-style select: 8px radius field, outlined #D5D8D9, 4px radius menu with 40px items.
 *  Replaces the browser's own drop-down, which can't be styled. */
export default function AirSelect({
  options,
  value,
  onChange,
  placeholder = "Select",
  ariaLabel,
  id,
  size = "md",
  className = "",
  wideMenu = false,
}: AirSelectProps) {
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const root = useRef<HTMLDivElement>(null);
  const listId = useId();
  const selected = options.find((o) => o.value === value);

  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent) => {
      if (root.current && !root.current.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, [open]);

  const openMenu = () => {
    setActive(Math.max(0, options.findIndex((o) => o.value === value)));
    setOpen(true);
  };
  const pick = (v: string) => {
    onChange(v);
    setOpen(false);
  };

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "Escape") {
      setOpen(false);
    } else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (!open) return openMenu();
      const step = e.key === "ArrowDown" ? 1 : -1;
      setActive((a) => (a + step + options.length) % options.length);
    } else if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      if (!open) openMenu();
      else if (options[active]) pick(options[active].value);
    } else if (e.key === "Tab") {
      setOpen(false);
    }
  };

  return (
    <div ref={root} className={`air-select air-select--${size} ${open ? "is-open" : ""} ${className}`}>
      <button
        type="button"
        id={id}
        className="air-select__field"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? listId : undefined}
        aria-label={ariaLabel}
        onClick={() => (open ? setOpen(false) : openMenu())}
        onKeyDown={onKeyDown}
      >
        <span className={selected ? "air-select__value" : "air-select__value air-select__value--placeholder"}>
          {selected ? selected.label : placeholder}
        </span>
        <AirSvg className="air-select__chevron" name="chevronDown" />
      </button>
      {open && (
        <ul id={listId} className={`air-select__menu ${wideMenu ? "air-select__menu--wide" : ""}`} role="listbox">
          {options.map((o, i) => (
            <li
              key={o.value}
              role="option"
              aria-selected={o.value === value}
              className={`air-select__item ${o.value === value ? "is-selected" : ""} ${i === active ? "is-active" : ""}`}
              onMouseEnter={() => setActive(i)}
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => pick(o.value)}
            >
              {o.label}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
