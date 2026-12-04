"""The report audience and shipment profile: what is read from the data, and the guidance it becomes.

Run from backend/:  python -m unittest discover -s tests
"""
import unittest
from unittest import mock

import pandas as pd

from app.services.planner import shipment_profile as sp


def multi_product():
    return pd.DataFrame({
        "Trip ID": [1, 2, 3, 4], "Product": ["Grapes", "Apples", "Pears", "Grapes"], "Supplier": list("ABCD"),
        "Carrier": list("XYXY"), "Origin": list("PQRS"), "Destination": list("WXYZ"), "Transit Hours": [30, 40, 50, 60],
    })


class DetectTest(unittest.TestCase):
    def test_several_products_is_multi_product(self):
        out = sp.detect(multi_product())
        self.assertEqual(out["product_mode"]["value"], "multi")
        self.assertEqual(out["product_mode"]["columns"], ["Product"])

    def test_one_product_is_single_product(self):
        df = multi_product().assign(Product="Grapes")
        self.assertEqual(sp.detect(df)["product_mode"]["value"], "single")

    def test_without_a_product_column_nothing_is_claimed(self):
        out = sp.detect(multi_product().drop(columns=["Product"]))
        self.assertIsNone(out["product_mode"]["value"])

    def test_no_leg_column_means_single_leg(self):
        self.assertEqual(sp.detect(multi_product())["leg_mode"]["value"], "single")

    def test_a_trip_on_several_rows_with_a_segment_is_multi_leg(self):
        df = pd.DataFrame({"Trip ID": [1, 1, 2, 2], "Segment": ["A-B", "B-C", "A-B", "B-C"]})
        self.assertEqual(sp.detect(df)["leg_mode"]["value"], "multi")

    def test_direction_comes_from_the_data_or_is_left_to_the_pm(self):
        self.assertIsNone(sp.detect(multi_product())["direction"]["value"])
        df = multi_product().assign(**{"Trip Direction": "Inbound"})
        self.assertEqual(sp.detect(df)["direction"]["value"], "inbound")

    def test_focus_areas_follow_the_columns(self):
        out = sp.detect(multi_product())
        self.assertTrue(out["focus_areas"]["supplier"]["available"])
        self.assertTrue(out["focus_areas"]["lane"]["available"])
        self.assertFalse(out["focus_areas"]["receiver"]["available"])
        self.assertTrue(out["focus_areas"]["logistics_performance"]["available"])
        self.assertIn("carrier", out["suggested_focus"])


class ChoicesTest(unittest.TestCase):
    def test_unknown_values_are_dropped(self):
        out = sp.clean_choices({"audience": "ceo", "product_mode": "multi", "focus_areas": ["lane", "weather", "lane"]})
        self.assertEqual((out["audience"], out["product_mode"], out["focus_areas"]), (None, "multi", ["lane"]))

    def test_save_merges_into_what_was_saved(self):
        store = {}
        with mock.patch.object(sp.doc_store, "get", side_effect=lambda s, d: store.get((s, d))), \
                mock.patch.object(sp.doc_store, "put", side_effect=lambda s, d, v: store.__setitem__((s, d), v)):
            sp.save("s1", {"audience": "quality"})
            out = sp.save("s1", {"direction": "inbound", "confirmed": True})
        self.assertEqual((out["audience"], out["direction"], out["confirmed"]), ("quality", "inbound", True))


class GuidanceTest(unittest.TestCase):
    def test_nothing_chosen_means_no_guidance(self):
        self.assertEqual(sp.guidance_text(sp.clean_choices({})), "")

    def test_choices_become_prompt_lines(self):
        text = sp.guidance_text(sp.clean_choices({
            "audience": "management", "product_mode": "single", "leg_mode": "multi", "direction": "outbound",
            "focus_areas": ["carrier", "logistics_performance"],
        }))
        self.assertIn("Senior management", text)
        self.assertIn("best-performing supplier/carrier combinations", text)
        self.assertIn("best- and worst-performing segment/carrier", text)
        self.assertIn("focus on the receivers", text)
        self.assertIn("planned versus actual", text)
        self.assertIn("geographic hotspots", text)

    def test_a_storage_failure_only_removes_the_guidance(self):
        with mock.patch.object(sp.doc_store, "get", side_effect=RuntimeError("down")):
            self.assertEqual(sp.guidance_for_session("s1"), "")


if __name__ == "__main__":
    unittest.main()
