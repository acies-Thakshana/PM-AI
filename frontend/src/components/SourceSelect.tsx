import { UPLOAD_SLOTS } from "../constants/uploadSlots";
import type { UploadSlotId } from "../types/upload";
import "./SourceSelect.css";
import AirSelect from "./AirSelect";

interface SourceSelectProps {
  files: Record<UploadSlotId, File | null>;
  onSelect: (id: UploadSlotId) => void;
}

export default function SourceSelect({ files, onSelect }: SourceSelectProps) {
  return (
    <div className="source-select">
      <AirSelect
        value=""
        placeholder="Jump to a data source…"
        ariaLabel="Jump to a data source"
        wideMenu
        options={UPLOAD_SLOTS.map((slot) => ({
          value: slot.id,
          label: `${slot.title} (${files[slot.id] ? `uploaded: ${files[slot.id]!.name}` : slot.required ? "required, not uploaded" : "optional, not uploaded"})`,
        }))}
        onChange={(id) => onSelect(id as UploadSlotId)}
      />
    </div>
  );
}
