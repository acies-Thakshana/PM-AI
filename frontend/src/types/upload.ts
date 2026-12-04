export type UploadSlotId = "sensiwatch" | "customerKpis" | "analysisProfile";

export interface UploadSlotConfig {
  id: UploadSlotId;
  title: string;
  description: string;
  required: boolean;
  accept: string;
  acceptLabel: string;
}
