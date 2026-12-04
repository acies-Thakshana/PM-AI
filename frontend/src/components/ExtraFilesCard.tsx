import { useRef, useState } from "react";
import type { DragEvent } from "react";
import "./FileUploadCard.css";

import { AirSvg } from "./icons";
export const MAX_EXTRA_FILES = 3;
const ACCEPT = ".xlsx,.xls,.xlsm,.csv";

interface ExtraFilesCardProps {
  files: File[];
  highlighted?: boolean;
  disabled?: boolean;
  onAdd: (files: File[]) => void;
  onRemove: (index: number) => void;
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** Up to three more files (sensor logs, device lists ...) joined onto the shipment data by a shared id column. */
export default function ExtraFilesCard({ files, highlighted, disabled, onAdd, onRemove }: ExtraFilesCardProps) {
  const [dragOver, setDragOver] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const room = MAX_EXTRA_FILES - files.length;

  const take = (picked: FileList | null) => {
    const list = Array.from(picked ?? []).filter((f) => /\.(xlsx|xlsm|xls|csv)$/i.test(f.name));
    const fresh = list.filter((f) => !files.some((have) => have.name === f.name && have.size === f.size));
    setNote(
      list.length < (picked?.length ?? 0)
        ? "Only Excel or CSV files can be added."
        : fresh.length > room
          ? `Only ${MAX_EXTRA_FILES} extra files fit: the first ${room} were added.`
          : null
    );
    if (fresh.length && room > 0) onAdd(fresh.slice(0, room));
  };

  const onDrop = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    setDragOver(false);
    if (!disabled) take(e.dataTransfer.files);
  };

  return (
    <div className={`upload-card upload-card--${files.length ? "selected" : "empty"}${highlighted ? " upload-card--highlighted" : ""}`}>
      <div className="upload-card__header">
        <h3 className="upload-card__title">
          Additional Data Files
          <span className="upload-card__badge upload-card__badge--optional">Optional</span>
        </h3>
        <p className="upload-card__description">
          Up to {MAX_EXTRA_FILES} more files about the same shipments (sensor logs, device or lane tables). They are linked to the SensiWatch
          export by a shared column such as trip id or serial number, found automatically, and their columns join the data audit, features
          and analyses.
        </p>
      </div>

      <div className="upload-card__body">
        {files.map((f, i) => (
          <div key={`${f.name}-${f.size}`} className="upload-card__file">
            <div className="upload-card__file-info">
              <span className="upload-card__file-name" title={f.name}>
                {f.name}
              </span>
              <span className="upload-card__file-size">{formatBytes(f.size)}</span>
            </div>
            <button type="button" className="upload-card__remove" disabled={disabled} onClick={() => onRemove(i)} aria-label={`Remove ${f.name}`}>
              <AirSvg name="clear" />
            </button>
          </div>
        ))}

        {room > 0 && (
          <div
            className={`upload-card__dropzone${dragOver ? " upload-card__dropzone--active" : ""}`}
            onDragOver={(e) => {
              e.preventDefault();
              setDragOver(true);
            }}
            onDragLeave={() => setDragOver(false)}
            onDrop={onDrop}
            onClick={() => !disabled && input.current?.click()}
            role="button"
            tabIndex={0}
            onKeyDown={(e) => {
              if ((e.key === "Enter" || e.key === " ") && !disabled) input.current?.click();
            }}
          >
            <p className="upload-card__dropzone-text">
              <span className="upload-card__link">Click to browse</span>
              {files.length ? ` to add another file (${room} more allowed)` : " or drag files here"}
            </p>
            <p className="upload-card__accept-label">Excel or CSV (.xlsx, .xls, .csv)</p>
            <input
              ref={input}
              type="file"
              className="upload-card__input"
              multiple
              accept={ACCEPT}
              onChange={(e) => {
                take(e.target.files);
                e.target.value = "";
              }}
            />
          </div>
        )}
        {note && <p className="upload-card__error">{note}</p>}
      </div>
    </div>
  );
}
