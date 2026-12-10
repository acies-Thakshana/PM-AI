"""Builds and streams a session's downloadable .pptx report -- entirely from
analyses already computed on the Analysis page (session.analysis_results).
Never triggers a new Analysis Agent run itself; a PM computes those on the
Analysis page first, and this router only reads whatever is already there.
The report's own closing-slide bullet points (see final_summary_agent.py)
are the one thing generated fresh here, from whichever analyses are
included."""
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response

from app.schemas import (
    EntryTranslation,
    ReportExportRequest,
    LanguageOption,
    ReportSummaryResponse,
    ReportTranslationsResponse,
    TranslateTextsRequest,
    TranslateTextsResponse,
    SupportedLanguagesResponse,
)
from app.services.analysis import analysis_drilldown
from app.services.audit.audit_store import get_or_404
from app.services.common import ai_cache, file_store
from app.services.common.audit_log import log_event
from app.services.library import publisher as library_publisher
from app.services.report import final_summary_agent, report_generator, translation_service
from app.routers._errors import upstream_error
from app.routers.job_route import JobRoute

router = APIRouter(route_class=JobRoute, prefix="/api/report", tags=["report"])


@router.get("/languages", response_model=SupportedLanguagesResponse)
def get_supported_languages() -> SupportedLanguagesResponse:
    """English plus whatever Amazon Translate target languages translation_service
    currently lists -- see that module for what happens when Translate
    is unavailable (every language still lists here, but the actual download
    falls back to English text)."""
    languages = [LanguageOption(code="en", name="English")] + [
        LanguageOption(code=code, name=name)
        for code, (name, _) in sorted(translation_service.SUPPORTED_LANGUAGES.items(), key=lambda kv: kv[1][0])
    ]
    return SupportedLanguagesResponse(languages=languages)


_get_session_or_404 = get_or_404
_report_ready_entries = analysis_drilldown.report_ready_entries


PPTX_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


def _stored_report(session, entries: list[dict], bullets: list[str], language: str, extra: dict, build, cacheable: bool) -> bytes:
    """The finished .pptx for exactly these inputs. It is built (several AI/translate calls) once and
    kept in S3; asking again with the same analyses, summary, language and edits returns that file.
    The row/column counts come from the session header, so a stored report can be fetched even
    when the data frame is no longer in memory."""
    if not cacheable:
        return build()
    key = ai_cache.fingerprint({
        "entries": entries, "summary": bullets, "language": language, "file": session.filename,
        "rows": session.row_count, "columns": session.column_count, **extra,
    })
    name = f"reports/{key}.pptx"
    data = file_store.get(session.session_id, name)
    if data is None:
        data = build()
        file_store.put(session.session_id, name, data, PPTX_TYPE)
    return data


def _summary_inputs(entries: list[dict]) -> list:
    """What the closing summary is made from: each included analysis, in order, with its
    name and interpretation (a re-run that reads differently has a new fingerprint)."""
    return [[e.get("id"), e.get("name"), e.get("interpretation")] for e in entries]


@router.get("/{session_id}/summary", response_model=ReportSummaryResponse)
def get_report_summary(session_id: str, entry_id: list[str] | None = Query(default=None)) -> ReportSummaryResponse:
    """The Report page's own closing-slide bullet points, synthesized from
    the included analyses' interpretations. The agent runs once per distinct
    selection of finished analyses; asking again for the same selection returns
    the stored bullets."""
    session = _get_session_or_404(session_id)
    entries = _report_ready_entries(session, session_id, entry_id)
    try:
        bullets = ai_cache.get_or_make(
            session_id, "REPORT_SUMMARY", _summary_inputs(entries), lambda: final_summary_agent.generate_summary(entries),
        )
    except Exception as exc:
        raise upstream_error(502, "The report summary is unavailable right now. Please try again.", exc) from exc
    return ReportSummaryResponse(session_id=session_id, bullets=bullets)


@router.get("/{session_id}/translations", response_model=ReportTranslationsResponse)
def get_report_translations(
    session_id: str,
    language: str = Query(...),
    entry_id: list[str] | None = Query(default=None),
) -> ReportTranslationsResponse:
    """On-screen preview mirror of what build_report translates onto each
    slide -- lets the Report page show translated headings/interpretations
    before the PM downloads anything, using the same translate_entry_texts
    batch call the .pptx export itself uses, so the preview never drifts
    from what the download will actually say."""
    session = _get_session_or_404(session_id)
    if language != "en" and language not in translation_service.SUPPORTED_LANGUAGES:
        raise HTTPException(status_code=422, detail=f"'{language}' isn't a supported report language.")
    entries = _report_ready_entries(session, session_id, entry_id, include_stale=True)
    phrases = report_generator.translate_entry_texts(entries, language)

    translations: dict[str, EntryTranslation] = {}
    for entry in entries:
        name = entry.get("name") or "Analysis"
        interpretation = entry.get("interpretation")
        translations[entry["id"]] = EntryTranslation(
            name=phrases.get(name, name),
            interpretation=phrases.get(interpretation, interpretation) if interpretation else None,
        )
    return ReportTranslationsResponse(translations=translations)


@router.get("/{session_id}/download")
def download_report(
    session_id: str,
    entry_id: list[str] | None = Query(default=None),
    chart_type: list[str] | None = Query(default=None),
    language: str = Query(default="en"),
):
    session = _get_session_or_404(session_id)
    overrides = (
        dict(zip(entry_id, chart_type)) if entry_id and chart_type and len(entry_id) == len(chart_type) else None
    )
    entries = _report_ready_entries(session, session_id, entry_id, overrides)
    if not entries:
        raise HTTPException(
            status_code=422,
            detail="No completed analyses to include in the report -- run some on the Analysis page first.",
        )
    if language != "en" and language not in translation_service.SUPPORTED_LANGUAGES:
        raise HTTPException(status_code=422, detail=f"'{language}' isn't a supported report language.")

    # A failed summary shouldn't block the whole export -- degrade to a
    # plain note instead (unlike /summary above, there's no retry loop here).
    summary_ok = True
    try:
        summary_bullets = ai_cache.get_or_make(
            session_id, "REPORT_SUMMARY", _summary_inputs(entries), lambda: final_summary_agent.generate_summary(entries),
        )
    except Exception:
        summary_bullets = ["Final summary is unavailable right now."]
        summary_ok = False

    pptx_bytes = _stored_report(
        session, entries, summary_bullets, language, {},
        lambda: report_generator.build_report(session.filename, session.df, entries, summary_bullets, language),
        cacheable=summary_ok,
    )
    library_publisher.publish_report(session, entries, pptx_bytes, language=language)   # share it with the team (never raises)
    log_event(session_id, session.user_id, "report_downloaded", {"language": language, "entry_count": len(entries)})
    filename = f"{report_generator.REPORT_NAME}.pptx"
    return Response(
        content=pptx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/{session_id}/export")
def export_report(session_id: str, body: ReportExportRequest):
    """Like GET /download, but for a deck the PM edited in the Report preview: the slide order, any edited
    titles/explanations/captions, the cover text and the summary bullets all come from the request body.
    Slides the PM deleted are simply not in `body.slides`."""
    session = _get_session_or_404(session_id)
    if body.language != "en" and body.language not in translation_service.SUPPORTED_LANGUAGES:
        raise HTTPException(status_code=422, detail=f"'{body.language}' isn't a supported report language.")

    entry_ids = [s.entry_id for s in body.slides]
    overrides = {s.entry_id: s.chart_type for s in body.slides if s.chart_type}
    entries = _report_ready_entries(session, session_id, entry_ids, overrides)
    if not entries:
        raise HTTPException(
            status_code=422,
            detail="No completed analyses to include in the report -- run some on the Analysis page first.",
        )
    edits = {s.entry_id: s for s in body.slides}
    for entry in entries:
        edit = edits.get(entry["id"])
        if edit is None:
            continue
        if edit.heading is not None:
            entry["edit_heading"] = edit.heading.strip() or None
        if edit.explanation is not None:
            entry["edit_explanation"] = edit.explanation
        if edit.caption is not None:
            entry["edit_caption"] = edit.caption

    summary_ok = True
    if body.summary_bullets is not None:
        summary_bullets = [b.strip() for b in body.summary_bullets if b.strip()]
    else:
        try:
            summary_bullets = ai_cache.get_or_make(
                session_id, "REPORT_SUMMARY", _summary_inputs(entries), lambda: final_summary_agent.generate_summary(entries),
            )
        except Exception:
            summary_bullets = ["Final summary is unavailable right now."]
            summary_ok = False

    cover_title = (body.cover_title or "").strip() or None
    custom_slides = [{"heading": c.heading, "bullets": c.bullets} for c in body.custom_slides]
    pptx_bytes = _stored_report(
        session, entries, summary_bullets, body.language,
        {"cover_title": cover_title, "cover_subtitle": body.cover_subtitle, "custom_slides": custom_slides},
        lambda: report_generator.build_report(
            session.filename, session.df, entries, summary_bullets, body.language,
            cover_title=cover_title, cover_subtitle=body.cover_subtitle, custom_slides=custom_slides,
        ),
        cacheable=summary_ok,
    )
    library_publisher.publish_report(session, entries, pptx_bytes, language=body.language)   # share it with the team (never raises)
    log_event(session_id, session.user_id, "report_downloaded", {"language": body.language, "entry_count": len(entries)})
    filename = f"{report_generator.REPORT_NAME}.pptx"
    return Response(
        content=pptx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/translate", response_model=TranslateTextsResponse)
def translate_texts(body: TranslateTextsRequest) -> TranslateTextsResponse:
    """Translates free text for the Report page -- used for the closing-summary bullets, so the preview and
    the export both show the summary in the chosen language. Falls back to the original text on any failure."""
    if body.language != "en" and body.language not in translation_service.SUPPORTED_LANGUAGES:
        raise HTTPException(status_code=422, detail=f"'{body.language}' isn't a supported report language.")
    return TranslateTextsResponse(translations=translation_service.translate_many(body.texts, body.language))
