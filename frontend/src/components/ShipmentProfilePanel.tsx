import { useEffect, useState } from "react";
import AudienceSelect from "./AudienceSelect";
import { Spinner } from "./ThinkingLoader";
import { fetchProfile, saveProfile } from "../api/planner";
import type { FocusArea, ProfileChoices, ShipmentProfile } from "../api/planner";
import { useStoredState } from "../state/sessionStore";
import "./ShipmentProfilePanel.css";

/** The key the Planner page waits on: true once the PM has confirmed the profile of this session. */
export const profileConfirmedKey = (sessionId: string | null) => `planner.profileConfirmed.${sessionId ?? "none"}`;

type Choice<T extends string> = { value: T; label: string }[];
const PRODUCT: Choice<"single" | "multi"> = [
  { value: "single", label: "Single product" },
  { value: "multi", label: "Multiple products" },
];
const LEGS: Choice<"single" | "multi"> = [
  { value: "single", label: "Single leg" },
  { value: "multi", label: "Multi-leg" },
];
const DIRECTION: Choice<"inbound" | "outbound"> = [
  { value: "inbound", label: "Inbound" },
  { value: "outbound", label: "Outbound" },
];

const EFFECT = {
  product: { single: "Suppliers and carriers, and the best supplier/carrier combinations.", multi: "High-volume and high-value products." },
  legs: { single: "Overall trip performance by carrier.", multi: "Performance by segment, including stopovers at DCs, and the best and worst segment/carrier combinations." },
  direction: { inbound: "Suppliers.", outbound: "Receivers." },
} as const;

function Segmented<T extends string>({
  options, value, onChange, disabled,
}: { options: Choice<T>; value: T | null; onChange: (v: T) => void; disabled?: boolean }) {
  return (
    <div className="profile__segmented" role="radiogroup">
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          role="radio"
          aria-checked={value === o.value}
          disabled={disabled}
          className={`profile__seg${value === o.value ? " profile__seg--on" : ""}`}
          onClick={() => onChange(o.value)}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

interface ShipmentProfilePanelProps {
  sessionId: string;
  /** Suggestions exist already: the panel folds away and its button saves for the next suggestions. */
  planned: boolean;
  /** The Planner is generating right now. */
  generating: boolean;
}

/**
 * The Planner page's first step: who the report is for, and what the data says about the shipments (single or multi-product,
 * single or multi-leg, inbound or outbound, which focus areas the columns support). The PM confirms or changes it, and only
 * then are the features and analyses generated, shaped by these choices.
 */
export default function ShipmentProfilePanel({ sessionId, planned, generating }: ShipmentProfilePanelProps) {
  const [profile, setProfile] = useState<ShipmentProfile | null>(null);
  const [draft, setDraft] = useState<ProfileChoices | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [confirmed, setConfirmed] = useStoredState<boolean>(profileConfirmedKey(sessionId), false);

  useEffect(() => {
    let live = true;
    fetchProfile(sessionId)
      .then((p) => {
        if (!live) return;
        setProfile(p);
        const d = p.detected;
        // What the PM chose before wins; what is still open starts from what the data says.
        setDraft({
          audience: p.choices.audience,
          product_mode: p.choices.product_mode ?? d.product_mode.value,
          leg_mode: p.choices.leg_mode ?? d.leg_mode.value,
          direction: p.choices.direction ?? d.direction.value,
          focus_areas: p.choices.confirmed ? p.choices.focus_areas : p.choices.focus_areas.length ? p.choices.focus_areas : d.suggested_focus,
          confirmed: p.choices.confirmed,
        });
        if (p.choices.confirmed) setConfirmed(true);
      })
      .catch((err) => live && setError(err instanceof Error ? err.message : "Could not read the shipment profile."));
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId]);

  if (error && !profile) {
    // The profile only sharpens the suggestions: without it the Planner still runs.
    return (
      <section className="profile profile--error" role="status">
        <p>{error} The Planner can still run without it.</p>
        <button type="button" className="btn btn--secondary btn--sm" onClick={() => setConfirmed(true)}>
          Continue without it
        </button>
      </section>
    );
  }
  if (!profile || !draft) {
    return (
      <section className="profile" role="status">
        <Spinner /> Reading what your data says about the shipments…
      </section>
    );
  }

  const d = profile.detected;
  const set = (patch: Partial<ProfileChoices>) => setDraft((prev) => (prev ? { ...prev, ...patch } : prev));
  const toggleFocus = (area: FocusArea) =>
    set({ focus_areas: draft.focus_areas.includes(area) ? draft.focus_areas.filter((a) => a !== area) : [...draft.focus_areas, area] });

  const confirm = async () => {
    setSaving(true);
    setError(null);
    try {
      await saveProfile(sessionId, { ...draft, confirmed: true });
      setDraft({ ...draft, confirmed: true });
      setConfirmed(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not save the choices.");
    } finally {
      setSaving(false);
    }
  };

  const body = (
    <>
      <p className="profile__lede">
        Tell the Planner who reads the report and check what it found in your data ({d.rows.toLocaleString()} rows). The features and
        analyses are generated from your confirmation.
      </p>

      <h3 className="profile__heading">Who is the report for?</h3>
      <AudienceSelect value={draft.audience} onChange={(audience) => set({ audience })} disabled={saving || generating} />

      <h3 className="profile__heading">What the data shows</h3>
      <dl className="profile__rows">
        <div className="profile__row">
          <dt>Products</dt>
          <dd>
            <Segmented options={PRODUCT} value={draft.product_mode} onChange={(product_mode) => set({ product_mode })} disabled={saving || generating} />
            <p className="profile__evidence">{d.product_mode.evidence}</p>
            {draft.product_mode && <p className="profile__effect">Focus: {EFFECT.product[draft.product_mode]}</p>}
          </dd>
        </div>
        <div className="profile__row">
          <dt>Transport</dt>
          <dd>
            <Segmented options={LEGS} value={draft.leg_mode} onChange={(leg_mode) => set({ leg_mode })} disabled={saving || generating} />
            <p className="profile__evidence">{d.leg_mode.evidence}</p>
            {draft.leg_mode && <p className="profile__effect">Focus: {EFFECT.legs[draft.leg_mode]}</p>}
          </dd>
        </div>
        <div className="profile__row">
          <dt>Direction</dt>
          <dd>
            <Segmented options={DIRECTION} value={draft.direction} onChange={(direction) => set({ direction })} disabled={saving || generating} />
            <p className="profile__evidence">{d.direction.evidence}</p>
            {draft.direction && <p className="profile__effect">Focus: {EFFECT.direction[draft.direction]}</p>}
          </dd>
        </div>
        <div className="profile__row">
          <dt>Focus areas</dt>
          <dd>
            <div className="profile__chips">
              {(Object.keys(profile.focus_labels) as FocusArea[]).map((area) => {
                const info = d.focus_areas[area];
                const on = draft.focus_areas.includes(area);
                return (
                  <button
                    key={area}
                    type="button"
                    role="checkbox"
                    aria-checked={on}
                    disabled={saving || generating || !info?.available}
                    title={info?.available ? `Columns: ${info.columns.join(", ")}` : info?.empty_columns?.length ? `${info.empty_columns.join(", ")} exist but hold (almost) no values` : "No column in the data supports this"}
                    className={`profile__chip${on ? " profile__chip--on" : ""}`}
                    onClick={() => toggleFocus(area)}
                  >
                    {profile.focus_labels[area]}
                    {!info?.available && <span className="profile__chip-note">{info?.empty_columns?.length ? " (column is empty)" : " (no column)"}</span>}
                  </button>
                );
              })}
            </div>
            <p className="profile__evidence">
              Only focus areas the data can support are offered.{" "}
              {d.geographic_hotspots_possible
                ? "Geographic hotspots for alarms and delays, including long transit times, are always included."
                : "No geographic column was found, so hotspots for alarms and delays cannot be shown by place."}
            </p>
          </dd>
        </div>
      </dl>

      {error && <p className="profile__error">{error}</p>}
      <div className="profile__actions">
        <button type="button" className="btn btn--primary" disabled={saving || generating} onClick={confirm}>
          {saving || generating ? <><Spinner />{generating ? "Generating…" : "Saving…"}</> : planned ? "Save changes" : "Confirm and generate suggestions"}
        </button>
        {planned && <span className="profile__hint">Changes apply to the suggestions made from now on (more suggestions, Suggest with AI).</span>}
        {!planned && confirmed && !generating && <span className="profile__hint">Confirmed. Generating starts once the assistant's questions are done.</span>}
      </div>
    </>
  );

  return planned ? (
    <details className="profile profile--folded">
      <summary>Audience and shipment profile</summary>
      {body}
    </details>
  ) : (
    <section className="profile">{body}</section>
  );
}
