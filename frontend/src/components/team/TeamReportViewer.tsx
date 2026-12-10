import { useEffect, useState } from "react";
import { AuditApiError } from "../../api/audit";
import { fetchTeamReportSlides, type ReportCard, type ReportSlide } from "../../api/analysisLibrary";
import AnalysisChart from "../AnalysisChart";
import Modal from "../Modal";
import { ContentSlidePreview } from "../SlidePreview";

/** Read-only view of a shared report: its slides one at a time, exactly as the Report page draws them. */
export default function TeamReportViewer({ sessionId, report, onClose }: { sessionId: string; report: ReportCard; onClose: () => void }) {
  const [slides, setSlides] = useState<ReportSlide[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [index, setIndex] = useState(0);

  useEffect(() => {
    fetchTeamReportSlides(sessionId, report.owner_id, report.report_id)
      .then(setSlides)
      .catch((err) => setError(err instanceof AuditApiError ? err.message : "Could not open this report."));
  }, [sessionId, report.owner_id, report.report_id]);

  const slide = slides?.[index];
  return (
    <Modal title={`${report.name} (${report.owner_name})`} onClose={onClose}>
      {error && <p className="analysis-page__error">{error}</p>}
      {!slides && !error && <p className="analysis-page__ai-panel-hint">Opening…</p>}
      {slides && slides.length === 0 && <p className="analysis-page__ai-panel-hint">This report has no slides.</p>}
      {slide && (
        <>
          <ContentSlidePreview
            heading={slide.edit_heading || slide.name}
            explanation={slide.edit_explanation ?? slide.interpretation ?? null}
            caption={slide.edit_caption || slide.subtitle || null}
          >
            <AnalysisChart chartSpec={slide.chart_spec as never} chartType={slide.chart_type} resultTable={(slide.result_table ?? null) as never} fill />
          </ContentSlidePreview>
          <div className="team-viewer__nav">
            <button type="button" className="btn btn--secondary" disabled={index === 0} onClick={() => setIndex(index - 1)}>Previous</button>
            <span>{index + 1} of {slides!.length}</span>
            <button type="button" className="btn btn--secondary" disabled={index >= slides!.length - 1} onClick={() => setIndex(index + 1)}>Next</button>
          </div>
        </>
      )}
    </Modal>
  );
}
