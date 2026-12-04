"""Chat actions that drill into an analysis and edit the report: what is passed on and what is dropped.

Run from backend/:  python -m unittest discover -s tests
"""
import unittest

from app.routers import chat

DRILL = {
    "type": "drill_down", "id": "a1", "focus_values": ["Table Grapes"], "child_dimensions": ["Origin"],
    "metric": "count", "rank": {"mode": "top", "n": 3, "by": "count"},
}
SLIDES = {"e1", "e2", "custom1"}


def edit(**fields):
    return {"type": "edit_report", **fields}


class DrillDownTest(unittest.TestCase):
    def clean(self, action, drillable=frozenset({"a1"}), intent="change"):
        return chat._clean_actions([action], True, intent, None, set(drillable), None).actions

    def test_a_complete_drill_down_passes_with_clean_fields(self):
        out = self.clean({**DRILL, "metric_column": "ignored"})
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["child_dimensions"], ["Origin"])
        self.assertEqual(out[0]["rank"], {"mode": "top", "n": 3, "by": "count"})
        self.assertIsNone(out[0]["metric_column"])  # a count has no column

    def test_three_levels_are_a_chain_each_inside_the_one_before(self):
        level2 = {"type": "drill_down", "id": "previous", "child_dimensions": ["Destination"]}
        level3 = {"type": "drill_down", "id": "previous", "child_dimensions": ["Is Alarmed"]}
        out = chat._clean_actions([DRILL, level2, level3], True, "change", None, {"a1"}, None).actions
        self.assertEqual([a["id"] for a in out], ["a1", "previous", "previous"])
        self.assertEqual(out[1]["focus_values"], [])  # the app picks the top group of the level before

    def test_previous_needs_a_drill_down_before_it(self):
        level2 = {"type": "drill_down", "id": "previous", "child_dimensions": ["Destination"]}
        self.assertEqual(chat._clean_actions([level2], True, "change", None, {"a1"}, None).actions, [])

    def test_the_parent_must_exist(self):
        self.assertEqual(self.clean(DRILL, drillable=set()), [])
        self.assertEqual(self.clean({**DRILL, "id": "nope"}), [])

    def test_columns_are_required_but_values_may_be_left_to_the_biggest_group(self):
        self.assertEqual(len(self.clean({**DRILL, "focus_values": []})), 1)
        self.assertEqual(self.clean({**DRILL, "child_dimensions": []}), [])

    def test_an_average_without_a_column_falls_back_to_a_count(self):
        out = self.clean({**DRILL, "metric": "mean"})
        self.assertEqual(out[0]["metric"], "count")
        out = self.clean({**DRILL, "metric": "mean", "metric_column": "Temp"})
        self.assertEqual((out[0]["metric"], out[0]["metric_column"]), ("mean", "Temp"))

    def test_bad_rank_values_are_repaired(self):
        out = self.clean({**DRILL, "rank": {"mode": "sideways", "n": 99, "by": "x"}})
        self.assertEqual(out[0]["rank"], {"mode": "all", "n": 10, "by": "count"})

    def test_split_needs_several_values(self):
        self.assertFalse(self.clean({**DRILL, "split": True})[0]["split"])
        self.assertTrue(self.clean({**DRILL, "focus_values": ["A", "B"], "split": True})[0]["split"])

    def test_a_question_cannot_drill_down(self):
        out = chat._clean_actions([DRILL], True, "ask", None, {"a1"}, None)
        self.assertEqual(out.actions, [])
        self.assertEqual(out.off_intent, ["drill_down"])


class EditReportTest(unittest.TestCase):
    def clean(self, action, ids=SLIDES, intent="change"):
        return chat._clean_actions([action], True, intent, None, None, ids)

    def test_a_heading_edit_passes(self):
        out = self.clean(edit(op="set_heading", id="e1", text="  New title  ")).actions
        self.assertEqual(out, [{"type": "edit_report", "op": "set_heading", "id": "e1", "text": "New title"}])

    def test_the_slide_must_be_on_the_report_page(self):
        self.assertEqual(self.clean(edit(op="set_heading", id="zzz", text="x")).actions, [])
        self.assertEqual(self.clean(edit(op="include")).actions, [])

    def test_without_the_report_page_the_edit_is_refused_with_a_note(self):
        out = self.clean(edit(op="set_summary", bullets=["a"]), ids=None)
        self.assertEqual(out.actions, [])
        self.assertTrue(out.needs_report)

    def test_unknown_ops_are_dropped(self):
        self.assertEqual(self.clean(edit(op="delete_everything", id="e1")).actions, [])

    def test_move_needs_a_target_or_an_end(self):
        self.assertEqual(self.clean(edit(op="move", id="e1")).actions, [])
        self.assertEqual(self.clean(edit(op="move", id="e1", target_id="e1")).actions, [])
        out = self.clean(edit(op="move", id="e1", target_id="e2", after=True)).actions
        self.assertEqual((out[0]["target_id"], out[0]["after"]), ("e2", True))
        self.assertEqual(self.clean(edit(op="move", id="e1", to="last")).actions[0]["to"], "last")

    def test_cover_and_summary_and_language(self):
        self.assertEqual(self.clean(edit(op="set_cover")).actions, [])
        self.assertEqual(self.clean(edit(op="set_cover", title="Q3")).actions[0]["title"], "Q3")
        self.assertEqual(self.clean(edit(op="set_summary", bullets=[" ", ""])).actions, [])
        self.assertEqual(self.clean(edit(op="set_summary", bullets=["One", "Two"])).actions[0]["bullets"], ["One", "Two"])
        self.assertEqual(self.clean(edit(op="set_language", language="de")).actions[0]["language"], "de")
        self.assertEqual(self.clean(edit(op="set_language")).actions, [])

    def test_added_slides(self):
        out = self.clean(edit(op="add_slide", heading="Next steps", bullets=["Review", ""])).actions
        self.assertEqual((out[0]["heading"], out[0]["bullets"]), ("Next steps", ["Review"]))
        self.assertEqual(self.clean(edit(op="add_slide", bullets=["x"])).actions, [])
        self.assertEqual(self.clean(edit(op="remove_slide", id="custom1")).actions[0]["id"], "custom1")

    def test_a_question_cannot_edit_the_report(self):
        out = self.clean(edit(op="include", id="e1"), intent="ask")
        self.assertEqual(out.actions, [])
        self.assertEqual(out.off_intent, ["edit_report"])


class ReportIdsTest(unittest.TestCase):
    def test_ids_come_from_the_slides_the_browser_sent(self):
        state = {"report": {"slides": [{"id": "e1"}, {"id": "e2"}, {}], "added_slides": [{"id": "c1"}]}}
        self.assertEqual(chat._report_slide_ids(state), {"e1", "e2", "c1"})

    def test_no_report_block_means_the_page_is_not_open(self):
        self.assertIsNone(chat._report_slide_ids({}))


if __name__ == "__main__":
    unittest.main()
