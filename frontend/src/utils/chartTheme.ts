// One chart palette for the whole app, taken from the AIR Design System "Data Vis" colours (dark blue,
// light blue, dark green, light green, gold, light purple). NOTE: the exported PowerPoint charts still use
// the older palette in backend/app/services/report/report_style.py BAR_PALETTE_HEX.
export const CHART_PALETTE = ["#154479", "#5D96D7", "#0A6327", "#7BBA32", "#D1B412", "#BA68C8", "#4B0082", "#B35900", "#DC3C14", "#FF8C00"]; // Air Data Vis, 10 colours

export const CHART_COLORS = {
  primary: CHART_PALETTE[0], // first series, bars that are fine
  secondary: CHART_PALETTE[1], // second series, line series, the Low limit
  neutral: "#999D9F", // reference lines such as an average
  negative: "#DC3C14", // breaches and outliers (same red as errors elsewhere)
  highlight: "#FF8C00", // a selected bar and the outlier threshold line
  text: "#64686B",
  grid: "#F1F3F5",
};

// Sequential scale for heatmaps: pale blue to the primary navy.
export const CHART_HEATMAP_SCALE: [number, string][] = [
  [0, "#EDF7FE"],
  [1, CHART_PALETTE[0]],
];
