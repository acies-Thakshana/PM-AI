"""The team analysis library end to end, on the real app, in local mode with every folder it writes to redirected to a
temporary one (nothing under backend/data is touched). Two signed-in users are simulated by overriding the sign-in
dependency, so "who is calling" is chosen per request with an X-Test-User header.

Covers: publishing from a report, what gets skipped, the list (program from the session, fit, duplicates), importing, the
"already added" and name-clash rules, owner-only unpublish, and that nothing of the owner's data crosses over.

Run from backend/:  python -m pytest tests/test_library_flow.py
"""
from unittest import mock

import pandas as pd
import pytest
from fastapi import Header
from fastapi.testclient import TestClient

from app.main import app
from app.routers import deps, report
from app.schemas import AnalysisResult
from app.services.analysis import analysis_cache, analysis_repository
from app.services.audit.audit_store import store as session_store
from app.services.common import audit_log, doc_store, file_store, request_context, session_repo
from app.services.library import publisher, store

PROGRAM = "P-1042"
CODE = "result_table = df.groupby('lane')['hours'].mean().reset_index()"


@pytest.fixture(autouse=True)
def isolated(tmp_path):
    patches = [
        mock.patch.object(doc_store, "_SESSIONS_DIR", tmp_path / "sessions"),
        mock.patch.object(session_repo, "_SESSIONS_DIR", tmp_path / "sessions"),
        mock.patch.object(file_store, "_LOCAL_DIR", tmp_path / "sessions"),
        mock.patch.object(file_store, "_SHARED_LOCAL_DIR", tmp_path / "shared"),
        mock.patch.object(audit_log, "LOCAL_LOG_PATH", tmp_path / "audit_log.jsonl"),
        mock.patch.object(store, "_LIBRARY_DIR", tmp_path / "library"),
        mock.patch.object(store, "USE_AWS_STORAGE", False),
        mock.patch.object(store, "LIBRARY_ENABLED", True),
    ]
    for p in patches:
        p.start()

    async def fake_user(x_test_user: str = Header(default="priya")):
        request_context.current_user_id.set(x_test_user)
        request_context.current_user_name.set(x_test_user.capitalize())
        return deps.User(id=x_test_user, name=x_test_user.capitalize())

    app.dependency_overrides[deps.get_user] = fake_user
    yield
    app.dependency_overrides.pop(deps.get_user, None)
    for p in patches:
        p.stop()


@pytest.fixture
def client():
    return TestClient(app, raise_server_exceptions=False)


def make_session(user, columns=("lane", "hours", "carrier"), program=PROGRAM):
    df = pd.DataFrame({c: ([1.5, 2.5] if c == "hours" else ["a", "b"]) for c in columns})
    return session_store.create(source="upload", filename="f.xlsx", df=df, user_id=user, program_id=program)


def add_run_analysis(session, name="Avg transit time by lane", *, code=CODE, intent="mean hours per lane",
                     columns=("lane", "hours"), run=True, source="custom"):
    """An analysis the user added and ran: in the repository, its code cached, and a finished result on the session."""
    entry = analysis_repository.add_custom_entry(session.session_id, name, "desc", intent, list(columns))
    if source != "custom":
        analysis_repository.update_entry(session.session_id, entry["id"], {"source": source})
        entry["source"] = source
    if code:
        analysis_cache.set(session.session_id, entry, "plan", code, chart_recommendation={"chart_type": "bar"})
    if run:
        session.analysis_results[entry["id"]] = AnalysisResult(id=entry["id"], run_status="done", chart_type="bar")
        session_store.save(session)
    return entry


def publish(session, *entries):
    request_context.current_user_name.set(session.user_id.capitalize())     # as get_user does for a real request
    return publisher.publish_report_entries(session, [{"id": e["id"], "chart_type": "bar"} for e in entries])


def rows(client, session_id, as_user, **params):
    r = client.get(f"/api/analysis-library/{session_id}", params=params, headers={"X-Test-User": as_user})
    assert r.status_code == 200, r.text
    return r.json()


def cards(body):
    return {c["name"]: c for p in body["people"] for c in p["items"]}


# ------------------------------------------------------------------------------------------ publishing
def test_a_report_publishes_the_analysis_as_a_recipe_with_no_data():
    priya = make_session("priya")
    entry = add_run_analysis(priya)
    assert publish(priya, entry) == ["avg_transit_time_by_lane"]
    item = store.get(PROGRAM, "priya", "avg_transit_time_by_lane")
    assert item.summary.owner_name == "Priya"
    assert item.summary.input_columns == ["lane", "hours"]
    assert item.summary.input_column_types == {"lane": "text", "hours": "number"}
    assert item.detail.code.generated_code == CODE
    assert item.detail.provenance.report_chart_type == "bar"
    dumped = item.model_dump_json()
    for forbidden in ("result_table", "interpretation", "chart_spec"):
        assert f'"{forbidden}"' not in dumped          # no such field is stored (the code text may mention a variable)


def test_only_the_analyses_in_the_report_are_published():
    priya = make_session("priya")
    in_report = add_run_analysis(priya, "In the report")
    add_run_analysis(priya, "Not in the report", intent="something else")
    publish(priya, in_report)
    assert {s.name for s in store.list_summaries(PROGRAM)} == {"In the report"}


def test_predefined_drilldown_and_imported_are_never_published():
    priya = make_session("priya")
    entry = add_run_analysis(priya)
    for source in ("drilldown", "shared", "predefined"):
        definition = dict(analysis_repository.get_entry(priya.session_id, entry["id"]), source=source)
        assert publisher.build_item(priya, definition, owner_name="Priya") is None
    definition = dict(analysis_repository.get_entry(priya.session_id, entry["id"]), shared_from={"user_id": "x"})
    assert publisher.build_item(priya, definition, owner_name="Priya") is None


def test_a_session_without_a_program_publishes_nothing():
    priya = make_session("priya", program="")
    assert publish(priya, add_run_analysis(priya)) == []
    assert store.list_summaries("") == []


def test_publishing_again_with_no_change_writes_nothing_and_a_change_updates_the_same_row():
    priya = make_session("priya")
    entry = add_run_analysis(priya)
    publish(priya, entry)
    first = store.get(PROGRAM, "priya", "avg_transit_time_by_lane")
    assert publish(priya, entry) == []                      # unchanged
    analysis_cache.set(priya.session_id, analysis_repository.get_entry(priya.session_id, entry["id"]), "plan", CODE + "  # v2")
    assert publish(priya, entry) == ["avg_transit_time_by_lane"]
    second = store.get(PROGRAM, "priya", "avg_transit_time_by_lane")
    assert second.version == first.version + 1
    assert second.summary.published_at == first.summary.published_at     # the first publish time is kept
    assert len(store.list_summaries(PROGRAM)) == 1


def test_a_publish_failure_never_breaks_the_caller():
    priya = make_session("priya")
    entry = add_run_analysis(priya)
    with mock.patch.object(store, "put", side_effect=RuntimeError("boom")):
        assert publish(priya, entry) == []


def test_the_report_download_publishes_after_building_the_file(client):
    priya = make_session("priya")
    entry = add_run_analysis(priya)
    with mock.patch.object(report.ai_cache, "get_or_make", return_value=["bullet"]), \
            mock.patch.object(report, "_stored_report", return_value=b"pptx"):
        r = client.get(f"/api/report/{priya.session_id}/download", params={"entry_id": entry["id"]}, headers={"X-Test-User": "priya"})
    assert r.status_code == 200
    assert [s.name for s in store.list_summaries(PROGRAM)] == ["Avg transit time by lane"]


def test_a_publish_error_does_not_fail_the_download(client):
    priya = make_session("priya")
    entry = add_run_analysis(priya)
    with mock.patch.object(report.ai_cache, "get_or_make", return_value=["bullet"]), \
            mock.patch.object(report, "_stored_report", return_value=b"pptx"), \
            mock.patch.object(store, "put", side_effect=RuntimeError("boom")):
        r = client.get(f"/api/report/{priya.session_id}/download", params={"entry_id": entry["id"]}, headers={"X-Test-User": "priya"})
    assert r.status_code == 200 and r.content == b"pptx"


# --------------------------------------------------------------------------------------------- the list
def test_a_teammate_sees_it_grouped_by_person_with_a_fit_and_cannot_see_other_programs(client):
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya))
    other_program = make_session("zed", program="P-9")
    publish(other_program, add_run_analysis(other_program, "Secret"))

    ashok = make_session("ashok")
    body = rows(client, ashok.session_id, "ashok")
    assert body["program_id"] == PROGRAM and body["total"] == 1 and body["applicable"] == 1
    assert [p["user_name"] for p in body["people"]] == ["Priya"]
    card = cards(body)["Avg transit time by lane"]
    assert card["fit"]["status"] == "ok" and card["is_mine"] is False and card["has_code"] is True
    assert "generated_code" not in str(body)


def test_fit_says_what_is_missing(client):
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya))
    narrow = make_session("ashok", columns=("lane", "carrier"))            # no "hours"
    card = cards(rows(client, narrow.session_id, "ashok"))["Avg transit time by lane"]
    assert card["fit"]["status"] == "blocked" and card["fit"]["missing_columns"] == ["hours"]
    assert rows(client, narrow.session_id, "ashok")["applicable"] == 0


def test_a_type_difference_is_only_a_warning(client):
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya))
    ashok = make_session("ashok")
    ashok.df["hours"] = ["x", "y"]
    session_store.save(ashok, frames=["df"])
    fit_ = cards(rows(client, ashok.session_id, "ashok"))["Avg transit time by lane"]["fit"]
    assert fit_["status"] == "ok" and fit_["type_warnings"]


def test_the_same_analysis_by_two_people_is_one_card_naming_both(client):
    priya, rahul = make_session("priya"), make_session("rahul")
    publish(priya, add_run_analysis(priya, "Avg transit by lane"))
    publish(rahul, add_run_analysis(rahul, "Mean hours per lane"))        # same columns and intent, another name
    body = rows(client, make_session("ashok").session_id, "ashok")
    assert body["total"] == 1
    card = next(iter(cards(body).values()))
    assert len(card["also_by"]) == 1


def test_your_own_items_show_under_you_and_an_added_one_is_marked(client):
    priya = make_session("priya")
    entry = add_run_analysis(priya)
    publish(priya, entry)
    fresh = make_session("priya")                                         # a new session of the same person
    body = rows(client, fresh.session_id, "priya")
    assert body["people"][0]["is_me"] is True
    assert cards(body)["Avg transit time by lane"]["already_added"] is False
    same_session = rows(client, priya.session_id, "priya")                # the session it came from already has it
    assert cards(same_session)["Avg transit time by lane"]["already_added"] is True


def test_filter_by_person_and_search_apply_before_the_cap(client):
    priya, rahul = make_session("priya"), make_session("rahul")
    publish(priya, add_run_analysis(priya, "Lane transit"))
    publish(rahul, add_run_analysis(rahul, "Carrier excursions", intent="count excursions", columns=("carrier",)))
    ashok = make_session("ashok")
    assert [p["user_id"] for p in rows(client, ashok.session_id, "ashok", user="rahul")["people"]] == ["rahul"]
    assert list(cards(rows(client, ashok.session_id, "ashok", q="excursions"))) == ["Carrier excursions"]
    assert rows(client, ashok.session_id, "ashok", q="nothing here")["total"] == 0


def test_the_cap_is_reported(client):
    priya = make_session("priya")
    entries = [add_run_analysis(priya, f"Analysis {i}", intent=f"intent {i}") for i in range(4)]
    publish(priya, *entries)
    body = rows(client, make_session("ashok").session_id, "ashok", limit=2)
    assert body["total"] == 4 and body["truncated"] is True and len([c for c in cards(body)]) == 2


def test_a_session_with_no_program_gets_an_empty_list(client):
    body = rows(client, make_session("ashok", program="").session_id, "ashok")
    assert body["program_id"] == "" and body["people"] == []


def test_someone_elses_session_is_not_found(client):
    priya = make_session("priya")
    assert client.get(f"/api/analysis-library/{priya.session_id}", headers={"X-Test-User": "ashok"}).status_code == 404
    assert client.post(f"/api/analysis-library/{priya.session_id}/import", json={"owner_id": "x", "key": "y"},
                       headers={"X-Test-User": "ashok"}).status_code == 404


def test_the_preview_has_the_definition_and_no_code(client):
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya))
    ashok = make_session("ashok")
    r = client.get(f"/api/analysis-library/{ashok.session_id}/priya/avg_transit_time_by_lane", headers={"X-Test-User": "ashok"})
    assert r.status_code == 200
    assert r.json()["definition"]["calculation_intent"] == "mean hours per lane"
    assert "generated_code" not in r.text
    assert client.get(f"/api/analysis-library/{ashok.session_id}/priya/nope", headers={"X-Test-User": "ashok"}).status_code == 404


# -------------------------------------------------------------------------------------------- importing
def import_(client, session, owner="priya", key="avg_transit_time_by_lane", user="ashok"):
    return client.post(f"/api/analysis-library/{session.session_id}/import", json={"owner_id": owner, "key": key},
                       headers={"X-Test-User": user})


def test_importing_adds_a_shared_entry_with_the_code_seeded_and_no_results(client):
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya))
    ashok = make_session("ashok")
    r = import_(client, ashok)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "shared" and body["status"] == "approved" and body["run_status"] == "not_run"
    assert body["shared_from"]["user_name"] == "Priya" and body["shared_from"]["program_id"] == PROGRAM
    assert body["result_table"] is None
    stored = analysis_repository.get_entry(ashok.session_id, body["id"])
    assert stored["source"] == "shared"
    assert analysis_cache.get(ashok.session_id, stored)["generated_code"] == CODE       # the first run replays it


def test_importing_the_same_analysis_twice_is_refused(client):
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya))
    ashok = make_session("ashok")
    assert import_(client, ashok).status_code == 200
    again = import_(client, ashok)
    assert again.status_code == 409 and "already" in again.json()["detail"]
    assert cards(rows(client, ashok.session_id, "ashok"))["Avg transit time by lane"]["already_added"] is True


def test_an_analysis_that_does_the_same_as_one_you_already_have_is_refused_under_any_name(client):
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya, "Avg transit by lane"))
    ashok = make_session("ashok")
    analysis_repository.add_custom_entry(ashok.session_id, "My own version", "d", "mean hours per lane", ["lane", "hours"])
    r = import_(client, ashok, key="avg_transit_by_lane")
    assert r.status_code == 409 and "My own version" in r.json()["detail"]


def test_the_same_name_with_different_logic_is_imported_with_a_suffix(client):
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya, "Avg transit by lane"))
    ashok = make_session("ashok")
    analysis_repository.add_custom_entry(ashok.session_id, "Avg transit by lane", "d", "max hours per carrier", ["carrier", "hours"])
    assert cards(rows(client, ashok.session_id, "ashok"))["Avg transit by lane"]["name_clash"] is True
    body = import_(client, ashok, key="avg_transit_by_lane").json()
    assert body["name"] == "Avg transit by lane (from Priya)"


def test_importing_does_not_touch_the_owners_session_or_the_library(client):
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya))
    before = store.get(PROGRAM, "priya", "avg_transit_time_by_lane").model_dump()
    import_(client, make_session("ashok"))
    assert store.get(PROGRAM, "priya", "avg_transit_time_by_lane").model_dump() == before
    own = [e["name"] for e in analysis_repository.get_repository(priya.session_id) if e["source"] in ("custom", "shared")]
    assert own == ["Avg transit time by lane"]


def test_a_missing_or_unshared_analysis_cannot_be_imported(client):
    ashok = make_session("ashok")
    assert import_(client, ashok, key="nope").status_code == 404
    assert import_(client, make_session("ashok", program=""), key="nope").status_code == 422


def test_an_imported_analysis_is_not_republished_by_the_importer():
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya))
    ashok = make_session("ashok")
    from app.services.library import importer

    entry = importer.import_item(ashok, "priya", "avg_transit_time_by_lane")
    ashok.analysis_results[entry["id"]] = AnalysisResult(id=entry["id"], run_status="done")
    assert publish(ashok, entry) == []
    assert [s.owner_id for s in store.list_summaries(PROGRAM)] == ["priya"]


# ------------------------------------------------------------------------------------------ unpublishing
def test_only_the_owner_can_stop_sharing(client):
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya))
    ashok = make_session("ashok")
    assert client.delete(f"/api/analysis-library/{ashok.session_id}/avg_transit_time_by_lane", headers={"X-Test-User": "ashok"}).status_code == 404
    assert store.get(PROGRAM, "priya", "avg_transit_time_by_lane") is not None
    assert client.delete(f"/api/analysis-library/{priya.session_id}/avg_transit_time_by_lane", headers={"X-Test-User": "priya"}).status_code == 204
    assert store.get(PROGRAM, "priya", "avg_transit_time_by_lane") is None


def test_an_imported_copy_survives_the_owner_unpublishing(client):
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya))
    ashok = make_session("ashok")
    entry = import_(client, ashok).json()
    client.delete(f"/api/analysis-library/{priya.session_id}/avg_transit_time_by_lane", headers={"X-Test-User": "priya"})
    assert analysis_repository.get_entry(ashok.session_id, entry["id"]) is not None


def test_the_feature_can_be_switched_off(client):
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya))
    with mock.patch.object(store, "LIBRARY_ENABLED", False):
        assert rows(client, make_session("ashok").session_id, "ashok")["enabled"] is False
        assert publish(priya, add_run_analysis(priya, "Another", intent="x")) == []


# ------------------------------------------------------------------------------------------------- chat
from app.routers import chat                                  # noqa: E402
from app.services.chat import tools as chat_tools            # noqa: E402


def as_user(user):
    request_context.current_user_id.set(user)
    request_context.current_user_name.set(user.capitalize())


def tool(session, user, **args):
    as_user(user)
    return chat_tools.run_tool("list_team_analyses", args, chat_tools.ToolContext(session.session_id))


def two_people_published():
    priya, rahul = make_session("priya"), make_session("rahul")
    publish(priya, add_run_analysis(priya, "Lane transit"))
    publish(rahul, add_run_analysis(rahul, "Carrier excursions", intent="count excursions", columns=("carrier",)))
    publish(rahul, add_run_analysis(rahul, "Carrier delays", intent="count delays", columns=("carrier",)))
    return make_session("ashok")


def test_the_tool_lists_a_persons_analyses_by_name():
    ashok = two_people_published()
    out = tool(ashok, "ashok", person="Rahul")
    assert sorted(m["name"] for m in out["matches"]) == ["Carrier delays", "Carrier excursions"]
    assert all(m["made_by"] == "Rahul" and m["fits_this_data"] for m in out["matches"])
    assert "generated_code" not in str(out)


def test_the_tool_asks_when_a_name_matches_two_people_and_says_so_when_nobody_matches():
    ashok = make_session("ashok")
    for uid, name in (("p1", "Priya N."), ("p2", "Priya K."), ("rahul", "Rahul")):
        other = make_session(uid)
        request_context.current_user_name.set(name)
        publisher.publish_report_entries(other, [{"id": add_run_analysis(other, f"Lane {uid}", intent=uid)["id"]}])
    ambiguous = tool(ashok, "ashok", person="priya")
    assert sorted(p["name"] for p in ambiguous["ambiguous_people"]) == ["Priya K.", "Priya N."]
    assert len(tool(ashok, "ashok", person="Priya N.")["matches"]) == 1
    gone = tool(ashok, "ashok", person="Zorro")
    assert gone["matches"] == [] and "Rahul" in gone["people_with_shared_analyses"]


def test_the_tool_flags_several_matches_for_one_named_analysis():
    ashok = two_people_published()
    out = tool(ashok, "ashok", person="rahul", query="carrier")
    assert len(out["matches"]) == 2 and "ask which one" in out["note"]
    assert len(tool(ashok, "ashok", person="rahul", query="excursions")["matches"]) == 1


def test_me_means_the_user_and_a_session_without_a_program_says_so():
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya))
    assert [m["name"] for m in tool(make_session("priya"), "priya", person="me")["matches"]] == ["Avg transit time by lane"]
    assert "no program" in tool(make_session("ashok", program=""), "ashok")["note"].lower()


def test_what_someone_only_reused_is_offered_separately_not_as_theirs(client):
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya))
    rahul = make_session("rahul")
    assert import_(client, rahul, user="rahul").status_code == 200       # Rahul reuses Priya's as it is
    out = tool(make_session("raj"), "raj", person="rahul")
    assert out["matches"] == [] and "not shared an analysis of their own" in out["note"]   # he made nothing of his own
    assert [u["name"] for u in out["also_used_from_others"]] == ["Avg transit time by lane"]
    assert out["also_used_from_others"][0]["made_by"] == "Priya"


def test_the_tool_changes_nothing():
    ashok = two_people_published()
    before = [s.model_dump() for s in store.list_summaries(PROGRAM)]
    tool(ashok, "ashok", person="rahul")
    assert [s.model_dump() for s in store.list_summaries(PROGRAM)] == before
    assert [e["source"] for e in analysis_repository.get_repository(ashok.session_id) if e["source"] == "shared"] == []


def test_an_import_action_is_kept_only_for_a_real_team_analysis_and_only_for_a_change():
    real = {("priya", "lane_transit")}
    action = {"type": "import_analysis", "owner_id": "priya", "key": "lane_transit", "name": "Lane transit"}
    kept = chat._clean_actions([action], True, "change", team_items=real)
    assert kept.actions == [action]
    assert chat._clean_actions([dict(action, key="invented")], True, "change", team_items=real).actions == []
    assert chat._clean_actions([action], True, "change", team_items=set()).actions == []
    assert chat._clean_actions([action], True, "change").actions == []                 # nothing known: nothing passes
    asked = chat._clean_actions([action], True, "ask", team_items=real)
    assert asked.actions == [] and asked.off_intent == ["import_analysis"]
    refused = chat._clean_actions([action], False, "change", team_items=real)
    assert refused.actions == [] and refused.needs_audit == ["import_analysis"]


def test_the_ids_an_import_may_use_are_the_programs_real_rows():
    ashok = two_people_published()
    as_user("ashok")
    ids = chat_tools.team_item_ids(ashok.session_id)
    assert ("rahul", "carrier_excursions") in ids and ("priya", "lane_transit") in ids and ("x", "y") not in ids
    assert chat_tools.team_item_ids(make_session("ashok", program="").session_id) == set()


def test_the_import_tool_is_in_the_assistants_tool_list():
    assert "list_team_analyses" in chat_tools.TOOLS and "list_team_analyses" in chat_tools.describe_tools()


# ------------------------------------------------------------------------------------------ features and columns
import types                                                         # noqa: E402

from app.routers import audit as audit_router                         # noqa: E402
from app.services.audit.audit_store import get_or_404                 # noqa: E402
from app.services.features import feature_cache, feature_repository   # noqa: E402
from app.services.library import fit as library_fit, importer         # noqa: E402

FORMULA = "df['arrive'] - df['depart']"


def priya_with_feature(*, formula=FORMULA, sources=None):
    """Priya has a computed feature 'Dwell Hours' and an analysis that reads it (and the lane)."""
    priya = make_session("priya", columns=("lane", "dwell_hours", "arrive", "depart"))
    feature = feature_repository.add_custom_entry(priya.session_id, "Dwell Hours", "dwell", "arrive minus depart", ["arrive", "depart"], formula=formula)
    feature_cache.set(priya.session_id, feature, "plan", "result = df['arrive']")
    if sources:
        priya.column_sources = sources
    entry = add_run_analysis(priya, "Dwell by lane", intent="mean dwell per lane", columns=("lane", "dwell_hours"))
    publish(priya, entry)
    return priya


def raj_session(columns=("lane", "arrive", "depart")):
    return make_session("raj", columns=columns)


def fake_compute(add=True):
    """Stands in for the Features step's apply: adds the feature column to the session's data."""
    def compute(session_id):
        session = get_or_404(session_id)
        if add:
            session.df = session.df.assign(dwell_hours=1.0)
            session_store.save(session)
    return compute


def test_the_features_recipe_is_stored_and_its_code_only_in_the_detail():
    priya_with_feature()
    item = store.get(PROGRAM, "priya", "dwell_by_lane")
    recipe = item.detail.definition.required_features[0]
    assert (recipe.name, recipe.output_column, recipe.formula) == ("Dwell Hours", "dwell_hours", FORMULA)
    assert recipe.input_columns == ["arrive", "depart"] and recipe.generated_code == "result = df['arrive']"
    lean = item.summary.required_features[0]
    assert lean.formula == FORMULA and lean.generated_code is None and lean.plan_text is None


def test_a_missing_feature_with_its_columns_present_can_be_created(client):
    priya_with_feature()
    card = cards(rows(client, raj_session().session_id, "raj"))["Dwell by lane"]
    assert card["fit"]["status"] == "creates_features" and card["fit"]["needs_features"] == ["Dwell Hours"]
    states = {(r["kind"], r["name"]): r["state"] for r in card["fit"]["requirements"]}
    assert states == {("column", "lane"): "ok", ("feature", "Dwell Hours"): "creatable"}
    assert card["fit"]["status"] != "blocked"                          # so Add stays enabled


def test_a_feature_whose_columns_are_missing_blocks_and_names_the_source_file(client):
    priya_with_feature(sources={"depart": "alarm data"})
    card = cards(rows(client, raj_session(columns=("lane", "arrive")).session_id, "raj"))["Dwell by lane"]
    assert card["fit"]["status"] == "blocked"
    feature = next(r for r in card["fit"]["requirements"] if r["kind"] == "feature")
    assert feature["state"] == "blocked" and "depart (comes from the alarm data file)" in feature["note"]


def test_a_missing_column_says_which_extra_file_it_came_from(client):
    priya = make_session("priya", columns=("lane", "hours", "alarm_type"))
    priya.column_sources = {"alarm_type": "alarm data"}
    publish(priya, add_run_analysis(priya, columns=("lane", "alarm_type")))
    card = cards(rows(client, make_session("raj", columns=("lane", "hours")).session_id, "raj"))["Avg transit time by lane"]
    column = next(r for r in card["fit"]["requirements"] if r["name"] == "alarm_type")
    assert card["fit"]["status"] == "blocked" and column["state"] == "missing" and column["source"] == "alarm data"
    assert "alarm data" in column["note"]


def test_a_feature_the_session_already_has_is_fine_and_a_different_one_with_the_same_name_clashes(client):
    priya_with_feature()
    same = raj_session(columns=("lane", "arrive", "depart", "dwell_hours"))
    feature_repository.add_custom_entry(same.session_id, "Dwell Hours", "d", "x", ["arrive", "depart"], formula=FORMULA)
    assert cards(rows(client, same.session_id, "raj"))["Dwell by lane"]["fit"]["status"] == "ok"
    other = make_session("sam", columns=("lane", "arrive", "depart", "dwell_hours"))
    feature_repository.add_custom_entry(other.session_id, "Dwell Hours", "d", "x", ["arrive"], formula="df['arrive'] * 2")
    card = cards(rows(client, other.session_id, "sam"))["Dwell by lane"]
    assert card["fit"]["status"] == "blocked"
    assert next(r for r in card["fit"]["requirements"] if r["kind"] == "feature")["state"] == "clash"


def test_a_feature_without_a_formula_is_blocked(client):
    priya_with_feature(formula=None)
    assert cards(rows(client, raj_session().session_id, "raj"))["Dwell by lane"]["fit"]["status"] == "blocked"


def test_importing_builds_the_feature_first_and_then_adds_the_analysis(client):
    priya_with_feature()
    raj = raj_session()
    with mock.patch.object(audit_router, "apply_features", fake_compute()):
        r = import_(client, raj, user="raj", key="dwell_by_lane")
    assert r.status_code == 200, r.text
    built = [e for e in feature_repository.get_repository(raj.session_id) if e["output_column"] == "dwell_hours"]
    assert len(built) == 1 and built[0]["status"] == "approved" and built[0]["formula"] == FORMULA
    assert feature_cache.get(raj.session_id, built[0])["generated_code"] == "result = df['arrive']"     # seeded: no model call
    assert any(e["source"] == "shared" for e in analysis_repository.get_repository(raj.session_id))
    events = [e for e in audit_log.events_for_user("raj", limit=20) if e["event_type"] == "analysis_imported"]
    assert events[0]["payload"]["features_built"] == ["Dwell Hours"]


def test_a_feature_that_cannot_be_built_leaves_nothing_behind():
    priya_with_feature()
    raj = raj_session()
    as_user("raj")
    with pytest.raises(importer.ImportRefused) as refused:
        importer.import_item(raj, "priya", "dwell_by_lane", compute_features=fake_compute(add=False))
    assert refused.value.status == 422 and "Dwell Hours" in refused.value.message
    assert [e for e in feature_repository.get_repository(raj.session_id) if e["output_column"] == "dwell_hours" and e["status"] == "approved"] == []
    assert [e for e in analysis_repository.get_repository(raj.session_id) if e["source"] == "shared"] == []


def test_a_blocked_analysis_is_refused_on_import(client):
    priya = make_session("priya")
    publish(priya, add_run_analysis(priya))
    r = import_(client, make_session("raj", columns=("lane", "carrier")), user="raj")
    assert r.status_code == 422 and "hours" in r.json()["detail"]


def test_extra_file_columns_are_remembered_with_the_session():
    session = make_session("priya")
    merges = [types.SimpleNamespace(added_columns=["Alarm Type: Critical", "alarms: rows per shipment"])]
    audit_router._record_column_sources(session, [("alarms.csv", pd.DataFrame({"alarm type": ["x"], "severity": ["y"]}))], merges)
    assert session.column_sources["Alarm Type: Critical"] == "alarm data"
    assert session_store.get(session.session_id).column_sources == session.column_sources


# ------------------------------------------------------------------------------------------ shared reports
PPTX = b"PK-fake-pptx-bytes"


def report_for(user="priya", *, with_feature=False):
    """A user who downloaded a report with one analysis in it."""
    session = priya_with_feature() if with_feature else make_session(user)
    entry = add_run_analysis(session) if not with_feature else analysis_repository.get_repository(session.session_id)[-1]
    request_context.current_user_name.set(user.capitalize())
    slide = {"id": entry["id"], "name": entry["name"], "chart_type": "bar", "chart_spec": {"data": [1]},
             "interpretation": "text", "result_table": [{"a": i} for i in range(300)], "result_columns": ["a"]}
    publisher.publish_report(session, [slide], PPTX, language="en")
    return session


def report_url(session_id, owner="priya", suffix=""):
    return f"/api/analysis-library/{session_id}/reports/{owner}/{REPORT_SESSION[0]}{suffix}"


REPORT_SESSION: list = [""]


def shared_report(user="priya", **kw):
    session = report_for(user, **kw)
    REPORT_SESSION[0] = session.session_id
    return session


def test_a_downloaded_report_is_shared_with_its_file_slides_and_a_default_name(client):
    priya = shared_report()
    r = client.get(f"/api/analysis-library/{make_session('raj').session_id}/reports", headers={"X-Test-User": "raj"}).json()
    [row] = r["reports"]
    assert row["report_id"] == priya.session_id and row["owner_name"] == "Priya" and row["is_mine"] is False
    assert row["name"].startswith("f - ") and row["has_file"] and row["has_snapshot"]
    assert row["analysis_keys"] == ["avg_transit_time_by_lane"] and r["people"][0]["user_name"] == "Priya"


def test_another_user_can_download_and_view_the_report_and_it_is_logged(client):
    priya = shared_report()
    raj = make_session("raj")
    base = f"/api/analysis-library/{raj.session_id}/reports/priya/{priya.session_id}"
    d = client.get(base + "/download", headers={"X-Test-User": "raj"})
    assert d.status_code == 200 and d.content == PPTX and ".pptx" in d.headers["content-disposition"]
    v = client.get(base + "/view", headers={"X-Test-User": "raj"}).json()
    assert v["slides"][0]["chart_spec"] == {"data": [1]} and len(v["slides"][0]["result_table"]) == 100      # trimmed
    assert v["slides"][0]["result_rows_total"] == 300
    kinds = {e["event_type"] for e in audit_log.events_for_user("raj", limit=20)}
    assert {"report_downloaded_by_other", "report_opened_by_other"} <= kinds


def test_a_second_download_replaces_the_report_instead_of_adding_one(client):
    priya = shared_report()
    publisher.publish_report(priya, [{"id": analysis_repository.get_repository(priya.session_id)[-1]["id"], "chart_type": "bar"}], PPTX + b"2")
    assert len(store.list_reports(PROGRAM)) == 1
    assert store.list_reports(PROGRAM)[0].created_at <= store.list_reports(PROGRAM)[0].updated_at


def test_the_file_sharing_switch_shares_only_the_analyses(client):
    with mock.patch.object(publisher, "LIBRARY_SHARE_REPORT_FILES", False):
        priya = shared_report()
    [row] = store.list_reports(PROGRAM)
    assert not row.has_file and not row.has_snapshot and store.get(PROGRAM, "priya", "avg_transit_time_by_lane")
    assert client.get(f"/api/analysis-library/{make_session('raj').session_id}/reports/priya/{priya.session_id}/download",
                      headers={"X-Test-User": "raj"}).status_code == 404


def test_the_expanded_report_lists_its_analyses_with_how_each_fits(client):
    shared_report()
    raj = make_session("raj", columns=("lane", "carrier"))                    # no hours
    body = client.get(report_url(raj.session_id, suffix=""), headers={"X-Test-User": "raj"}).json()
    [item] = body["items"]
    assert item["fit"]["status"] == "blocked" and body["report"]["name"]


def test_use_the_whole_report_adds_what_fits_and_says_why_it_skipped_the_rest(client):
    priya = priya_with_feature()
    request_context.current_user_name.set("Priya")
    second = add_run_analysis(priya, "Needs hours", intent="needs hours", columns=("lane", "hours_missing"))
    publisher.publish_report(priya, [{"id": e["id"], "chart_type": "bar"} for e in analysis_repository.get_repository(priya.session_id) if e["name"] in ("Dwell by lane",)], PPTX)
    store.put_report(PROGRAM, store.get_report(PROGRAM, "priya", priya.session_id).model_copy(update={"analysis_keys": ["dwell_by_lane", "ghost"]}))
    raj = raj_session()
    with mock.patch.object(audit_router, "apply_features", fake_compute()):
        out = client.post(f"/api/analysis-library/{raj.session_id}/reports/priya/{priya.session_id}/import", headers={"X-Test-User": "raj"}).json()
    assert [a["name"] for a in out["added"]] == ["Dwell by lane"] and out["skipped"] == []
    with mock.patch.object(audit_router, "apply_features", fake_compute()):
        again = client.post(f"/api/analysis-library/{raj.session_id}/reports/priya/{priya.session_id}/import", headers={"X-Test-User": "raj"}).json()
    assert again["added"] == [] and "already" in again["skipped"][0]["reason"]
    assert second["id"]


def test_only_the_owner_can_stop_sharing_a_report(client):
    priya = shared_report()
    raj = make_session("raj")
    assert client.delete(f"/api/analysis-library/{raj.session_id}/reports/{priya.session_id}", headers={"X-Test-User": "raj"}).status_code == 404
    assert len(store.list_reports(PROGRAM)) == 1
    assert client.delete(f"/api/analysis-library/{priya.session_id}/reports/{priya.session_id}", headers={"X-Test-User": "priya"}).status_code == 204
    assert store.list_reports(PROGRAM) == [] and file_store.shared_get(PROGRAM, f"{priya.session_id}.pptx") is None
    assert store.get(PROGRAM, "priya", "avg_transit_time_by_lane") is not None          # the analysis stays


def test_reports_stay_inside_their_program(client):
    shared_report()
    other = make_session("raj", program="P-9")
    assert client.get(f"/api/analysis-library/{other.session_id}/reports", headers={"X-Test-User": "raj"}).json()["reports"] == []
    assert client.get(f"/api/analysis-library/{other.session_id}/reports/priya/{REPORT_SESSION[0]}", headers={"X-Test-User": "raj"}).status_code == 404


def test_reports_do_not_show_up_as_analyses_and_a_missing_program_shares_nothing(client):
    shared_report()
    assert [s.name for s in store.list_summaries(PROGRAM)] == ["Avg transit time by lane"]
    plain = make_session("priya", program="")
    publisher.publish_report(plain, [], PPTX)
    assert store.list_reports("") == []


def test_a_failure_while_sharing_the_report_never_raises():
    priya = make_session("priya")
    with mock.patch.object(publisher, "_share_report", side_effect=RuntimeError("boom")):
        publisher.publish_report(priya, [], PPTX)         # must not raise


def test_a_merged_upload_remembers_which_file_each_extra_column_came_from(client):
    shipments = b"lane,hours,trip_id\na,1.0,1\nb,2.0,2\n"
    alarms = b"trip_id,alarm type\n1,high\n1,low\n2,high\n"
    r = client.post("/api/audit/upload-merged", files=[("file", ("s.csv", shipments)), ("extra_files", ("alarms.csv", alarms))],
                    data={"source": "sensiwatch", "program_id": "p-1042"}, headers={"X-Test-User": "priya"})
    assert r.status_code == 200, r.text
    session = session_store.get(r.json()["session_id"])
    assert session.program_id == "P-1042"
    assert session.column_sources and set(session.column_sources.values()) == {"alarm data"}
    assert "lane" not in session.column_sources            # the main file's own columns are not listed
