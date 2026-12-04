// Changing the report from the chat. Pure functions over the deck the Report page edits (utils/deck.ts), so the
// chat and the page change exactly the same things, and this can be read and tested without React.
//
//  * reportContext: what the assistant is shown about the report (the slides it may point at, by id).
//  * applyReportEdit: one edit_report action applied to a deck; the new deck, or the reason it could not be done.
import type { EditReportAction } from "../api/chat";
import type { AnalysisRepositoryEntry } from "../api/audit";
import { moveSibling } from "../utils/deck";
import type { DeckState } from "../utils/deck";
import { buildReportTree, drilldownSubtitle, isStaleEntry } from "../utils/reportTree";

const MAX_SLIDES_SHOWN = 40;
const MAX_TEXT_SHOWN = 240;

const clip = (text: string | undefined | null): string => {
  const clean = (text ?? "").replace(/\s+/g, " ").trim();
  return clean.length > MAX_TEXT_SHOWN ? `${clean.slice(0, MAX_TEXT_SHOWN - 1)}…` : clean;
};

/** The analyses and drill-downs that can be slides: the ones that ran. */
export const slideEntries = (entries: AnalysisRepositoryEntry[]): AnalysisRepositoryEntry[] =>
  entries.filter((e) => e.run_status === "done");

interface Layout {
  /** Every slide candidate in display order, with its parent. */
  tree: ReturnType<typeof buildReportTree>;
  /** Slide numbers as the Report page shows them: only included, non-stale slides are numbered. */
  numbers: Map<string, string>;
  stale: Set<string>;
  byId: Map<string, AnalysisRepositoryEntry>;
}

function layoutOf(entries: AnalysisRepositoryEntry[], deck: DeckState): Layout {
  const done = slideEntries(entries);
  const byId = new Map(entries.map((e) => [e.id, e]));
  const stale = new Set(done.filter((e) => isStaleEntry(e, byId)).map((e) => e.id));
  const tree = buildReportTree(done, deck.order);
  const included = buildReportTree(
    done.filter((e) => deck.selected[e.id] && !stale.has(e.id)),
    deck.order
  );
  return { tree, numbers: new Map(included.map((n) => [n.entry.id, n.number])), stale, byId };
}

/** What the assistant sees of the report: the slides in order (with the text they carry now), the added slides, the
 * cover, the summary and the languages. The ids are the ones an edit_report action may name. */
export function reportContext(
  entries: AnalysisRepositoryEntry[],
  deck: DeckState,
  language: string,
  languages: Record<string, string>
) {
  const { tree, numbers, stale } = layoutOf(entries, deck);
  return {
    slides: tree.slice(0, MAX_SLIDES_SHOWN).map(({ entry, parentId }) => ({
      id: entry.id,
      number: numbers.get(entry.id) ?? null,
      name: entry.name,
      included: !!deck.selected[entry.id] && !stale.has(entry.id),
      stale: stale.has(entry.id) || undefined,
      heading: deck.edits[entry.id]?.heading || entry.name,
      explanation: clip(deck.edits[entry.id]?.explanation ?? entry.interpretation),
      caption: clip(deck.edits[entry.id]?.caption ?? (entry.chain ? drilldownSubtitle(entry.chain) : "")),
      parent: parentId,
    })),
    added_slides: deck.custom.map((c) => ({ id: c.id, heading: c.heading })),
    cover: { title: deck.cover.title ?? null, subtitle: deck.cover.subtitle ?? null },
    summary: deck.bullets,
    language,
    languages,
  };
}

export type EditOutcome = { deck: DeckState; said: string } | { error: string };

const nameOf = (deck: DeckState, entry: AnalysisRepositoryEntry) => deck.edits[entry.id]?.heading || entry.name;

/** Applies one edit_report action to the deck. Language changes are not a deck change (the Report page keeps the
 * language on its own), so the caller handles "set_language" and "regenerate_summary" beyond what is returned here. */
export function applyReportEdit(deck: DeckState, entries: AnalysisRepositoryEntry[], edit: EditReportAction, newId: () => string): EditOutcome {
  const { tree, stale, byId } = layoutOf(entries, deck);
  const entry = edit.id ? byId.get(edit.id) : undefined;
  const slide = entry && tree.some((n) => n.entry.id === entry.id) ? entry : undefined;
  const needSlide = (): string | null => (slide ? null : "that slide is not on the report page any more");
  const withEdit = (field: "heading" | "explanation" | "caption", text: string): DeckState => ({
    ...deck,
    edits: { ...deck.edits, [slide!.id]: { ...deck.edits[slide!.id], [field]: text } },
  });

  switch (edit.op) {
    case "set_heading": {
      const missing = needSlide();
      if (missing) return { error: missing };
      return { deck: withEdit("heading", edit.text ?? ""), said: `Slide "${nameOf(deck, slide!)}" is now titled "${edit.text}".` };
    }
    case "set_explanation": {
      const missing = needSlide();
      if (missing) return { error: missing };
      return { deck: withEdit("explanation", edit.text ?? ""), said: `Updated the explanation of "${nameOf(deck, slide!)}".` };
    }
    case "set_caption": {
      const missing = needSlide();
      if (missing) return { error: missing };
      return { deck: withEdit("caption", edit.text ?? ""), said: `Updated the caption of "${nameOf(deck, slide!)}".` };
    }
    case "include": {
      const missing = needSlide();
      if (missing) return { error: missing };
      if (stale.has(slide!.id)) return { error: `"${slide!.name}" is stale (an earlier level changed): refresh it on the Analysis page first` };
      return { deck: { ...deck, selected: { ...deck.selected, [slide!.id]: true } }, said: `"${nameOf(deck, slide!)}" is in the report.` };
    }
    case "exclude": {
      const missing = needSlide();
      if (missing) return { error: missing };
      return { deck: { ...deck, selected: { ...deck.selected, [slide!.id]: false } }, said: `"${nameOf(deck, slide!)}" is left out of the report.` };
    }
    case "move": {
      const missing = needSlide();
      if (missing) return { error: missing };
      const parentOf = new Map(tree.map((n) => [n.entry.id, n.parentId]));
      const order = tree.map((n) => n.entry.id);
      const siblings = order.filter((id) => parentOf.get(id) === parentOf.get(slide!.id));
      const target = edit.target_id ?? (edit.to === "first" ? siblings[0] : siblings[siblings.length - 1]);
      const after = edit.target_id ? !!edit.after : edit.to === "last";
      if (!target || !order.includes(target)) return { error: "I could not tell where to move it" };
      if (target === slide!.id) return { deck, said: `"${nameOf(deck, slide!)}" is already there.` };
      if (parentOf.get(target) !== parentOf.get(slide!.id)) {
        return { error: "a drill-down stays under its own analysis, so it can only move among its siblings" };
      }
      const next = moveSibling(order, parentOf, slide!.id, target, after);
      return { deck: { ...deck, order: next }, said: `Moved "${nameOf(deck, slide!)}" ${edit.to ? `to the ${edit.to}` : after ? "after" : "before"}${edit.target_id ? ` "${nameOf(deck, byId.get(target)!)}"` : ""}.` };
    }
    case "set_cover": {
      const cover = { ...deck.cover };
      if (typeof edit.title === "string") cover.title = edit.title;
      if (typeof edit.subtitle === "string") cover.subtitle = edit.subtitle;
      return { deck: { ...deck, cover }, said: "Updated the cover." };
    }
    case "set_summary": {
      const bullets = (edit.bullets ?? []).filter((b) => b.trim());
      if (!bullets.length) return { error: "the summary needs at least one bullet" };
      return { deck: { ...deck, bullets, bulletsEdited: true }, said: `The closing summary now has ${bullets.length} bullet${bullets.length > 1 ? "s" : ""}.` };
    }
    case "regenerate_summary":
      return { deck: { ...deck, bulletsEdited: false }, said: "The closing summary is being written again from the slides." };
    case "add_slide": {
      const heading = (edit.heading ?? "").trim();
      if (!heading) return { error: "the new slide needs a title" };
      const custom = [...deck.custom, { id: newId(), heading, bullets: (edit.bullets ?? []).filter((b) => b.trim()) }];
      return { deck: { ...deck, custom }, said: `Added the slide "${heading}" after the analysis slides.` };
    }
    case "remove_slide": {
      const gone = deck.custom.find((c) => c.id === edit.id);
      if (!gone) return { error: "only slides you added can be removed this way: leave an analysis out instead" };
      return { deck: { ...deck, custom: deck.custom.filter((c) => c.id !== gone.id) }, said: `Removed the added slide "${gone.heading || "Untitled"}".` };
    }
    case "set_language":
      return { deck, said: "" };
  }
}
