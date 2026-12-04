// Icon set shared across pages. Every icon is an Air Design System icon (Outlined variant), copied from the
// Air icon library (fds.dev.carrier.io, Foundations / Icon Library). They are 24x24 filled paths that follow
// the text colour (currentColor), so they are sized and coloured from CSS like the old ones.
//
// Air has no icon for: shield + magnifier, shield + tick (nearest used: search, verified), undo / redo
// (nearest used: arrowBack / arrowForward) and clipboard (nearest used: formatListBulleted).
import { AIR_PATHS } from "./airIconPaths";
import { AIR_EXTRAS } from "./airIconExtras";

const PATHS: Record<string, string> = { ...AIR_PATHS, ...AIR_EXTRAS };

/** One Air icon by its library name (without the Outlined suffix), e.g. <AirSvg name="search" />. */
export function AirSvg({ name, className }: { name: string; className?: string }) {
  return (
    <svg
      className={className ? `air-icon ${className}` : "air-icon"}
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
      focusable="false"
      dangerouslySetInnerHTML={{ __html: PATHS[name] ?? "" }}
    />
  );
}

const air = (name: string) => () => <AirSvg name={name} />;

export const IconDoc = air("documentation");
export const IconGrid = air("gridView");
export const IconSparkle = air("sparkles");
export const IconChatBot = air("chat"); // the assistant's launcher
export const IconWarnTriangle = air("warningTriangle");
export const IconShieldSearch = air("search"); // nearest: Air has no shield icon
export const IconShieldCheck = air("verified");
export const IconUpload = air("upload");
export const IconDownload = air("download");
export const IconEye = air("visibility");
export const IconChevronDown = air("chevronDown");
export const IconChevronLeft = air("chevronLeft");
export const IconChevronRight = air("chevronRight");
export const IconChevronUp = air("chevronUp");
export const IconSearch = air("search");
export const IconClipboard = air("formatListBulleted"); // nearest: Air has no clipboard icon
export const IconExpand = air("fullScreen");
export const IconInfo = air("info");
export const IconSnowflake = air("snowflake");
export const IconZap = air("bolt");
export const IconClock = air("timeClock");
export const IconPercent = air("percentage");
export const IconCalendar = air("calendar");
export const IconTag = air("tag");
export const IconLayers = air("apps");
export const IconBarChart = air("analysis");
export const IconFilter = air("filterList");
export const IconPlus = air("add");
export const IconGripVertical = air("dragIndicator");
export const IconTrash = air("deleteOutline");
export const IconUndo = air("arrowBack"); // nearest: Air has no undo icon
export const IconRedo = air("arrowForward"); // nearest: Air has no redo icon
