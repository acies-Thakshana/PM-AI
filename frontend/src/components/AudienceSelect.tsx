import { AUDIENCE_OPTIONS } from "../api/planner";
import type { AudienceId } from "../api/planner";
import "./AudienceSelect.css";

interface AudienceSelectProps {
  value: AudienceId | null;
  onChange: (value: AudienceId | null) => void;
  disabled?: boolean;
}

/** Who reads the report: it shapes which analyses are suggested (strict quality view, logistics view, management summary). */
export default function AudienceSelect({ value, onChange, disabled }: AudienceSelectProps) {
  return (
    <div className="audience" role="radiogroup" aria-label="Who is the report for?">
      {AUDIENCE_OPTIONS.map((option) => {
        const on = value === option.id;
        return (
          <button
            key={option.id}
            type="button"
            role="radio"
            aria-checked={on}
            disabled={disabled}
            className={`audience__option${on ? " audience__option--on" : ""}`}
            // choosing the selected one again clears it: the audience is optional
            onClick={() => onChange(on ? null : option.id)}
          >
            <span className="audience__label">{option.label}</span>
            <span className="audience__summary">{option.summary}</span>
          </button>
        );
      })}
    </div>
  );
}
