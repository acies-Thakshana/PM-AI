"""Joining extra files onto the shipment table: finding the key, keeping every shipment, one row per key.

Run from backend/:  python -m unittest discover -s tests
"""
import unittest

import pandas as pd

from app.services.audit import dataset_merge as dm


def shipments():
    return pd.DataFrame({
        "Trip ID": [1001, 1002, 1003, 1004],
        "Serial No": ["SN-A", "SN-B", "SN-C", "SN-D"],
        "Carrier": ["X", "Y", "X", "Y"],
        "Transit Hours": [30.5, 41.0, 28.2, 55.9],
    })


class DetectKeyTest(unittest.TestCase):
    def test_same_named_id_column_is_found(self):
        other = pd.DataFrame({"trip id": ["1001", "1002", "1003"], "Battery": [90, 80, 70]})
        key = dm.detect_join_key(shipments(), other)
        self.assertEqual((key.base, key.other), ("Trip ID", "trip id"))

    def test_a_differently_named_column_is_found_by_its_values(self):
        other = pd.DataFrame({"Logger": ["sn-a ", "SN-B", "SN-D"], "Model": ["m1", "m2", "m3"]})
        key = dm.detect_join_key(shipments(), other)
        self.assertEqual((key.base, key.other), ("Serial No", "Logger"))

    def test_numbers_that_read_as_floats_still_match(self):
        other = pd.DataFrame({"Trip": [1001.0, 1002.0, 1004.0], "Note": ["a", "b", "c"]})
        self.assertEqual(dm.detect_join_key(shipments(), other).base, "Trip ID")

    def test_a_low_cardinality_column_is_not_a_key(self):
        other = pd.DataFrame({"Carrier": ["X", "Y", "X"], "Rate": [1, 2, 3]})
        self.assertIsNone(dm.detect_join_key(shipments(), other))

    def test_an_id_that_repeats_per_sensor_is_still_a_key(self):
        rows = pd.DataFrame({"Trip ID": [i for i in range(100, 140) for _ in (0, 1)], "Sensor": ["Temperature", "Light"] * 40})
        other = pd.DataFrame({"Trip ID": [100, 101, 105], "Alarm": ["a", "b", "c"]})
        self.assertEqual(dm.detect_join_key(rows, other).base, "Trip ID")
        merged, _ = dm.merge_files(rows, [("alarms.xlsx", other)])
        self.assertEqual(len(merged), 80)                       # no row is added or lost
        self.assertEqual(merged["Alarm"].notna().sum(), 6)      # both rows of a matched trip get its columns

    def test_nothing_in_common_gives_none(self):
        other = pd.DataFrame({"Code": ["q1", "q2", "q3"], "V": [1, 2, 3]})
        self.assertIsNone(dm.detect_join_key(shipments(), other))


class MergeFilesTest(unittest.TestCase):
    def test_every_shipment_is_kept_and_columns_are_added(self):
        other = pd.DataFrame({"Trip ID": [1001, 1003], "Battery": [90, 70]})
        merged, info = dm.merge_files(shipments(), [("loggers.csv", other)])
        self.assertEqual(len(merged), 4)
        self.assertEqual(list(merged["Battery"].dropna()), [90, 70])
        self.assertTrue(pd.isna(merged.loc[1, "Battery"]))
        self.assertEqual((info[0].shipments_matched, info[0].added_columns), (2, ["Battery"]))
        self.assertNotIn("__join_key", merged.columns)

    def test_several_rows_per_key_become_one(self):
        readings = pd.DataFrame({"Trip ID": [1001, 1001, 1002], "Temp": [2.0, 4.0, 5.0], "Alarm": ["no", "yes", "no"]})
        merged, info = dm.merge_files(shipments(), [("readings.xlsx", readings)])
        self.assertEqual(len(merged), 4)
        self.assertEqual(merged.loc[0, "Temp"], 3.0)
        self.assertEqual(merged.loc[0, "Alarm"], "no")
        self.assertEqual(merged.loc[0, "readings: rows per shipment"], 2)
        self.assertTrue(info[0].aggregated)

    def test_a_clashing_column_name_is_kept_apart(self):
        other = pd.DataFrame({"Trip ID": [1001, 1002], "Carrier": ["Z", "Z"]})
        merged, _ = dm.merge_files(shipments(), [("lanes.csv", other)])
        self.assertEqual(list(merged["Carrier"]), ["X", "Y", "X", "Y"])
        self.assertEqual(list(merged["Carrier (lanes)"].dropna()), ["Z", "Z"])

    def test_a_second_file_may_link_through_the_first(self):
        first = pd.DataFrame({"Trip ID": [1001, 1002, 1003], "Device": ["d1", "d2", "d3"]})
        second = pd.DataFrame({"Device": ["d1", "d3"], "Firmware": ["1.0", "2.0"]})
        merged, info = dm.merge_files(shipments(), [("a.csv", first), ("b.csv", second)])
        self.assertEqual(merged.loc[2, "Firmware"], "2.0")
        self.assertEqual(info[1].key_in_shipments, "Device")

    def test_an_unlinkable_file_names_itself(self):
        other = pd.DataFrame({"Code": ["q1", "q2", "q3"], "V": [1, 2, 3]})
        with self.assertRaises(dm.MergeError) as raised:
            dm.merge_files(shipments(), [("mystery.csv", other)])
        self.assertIn("mystery.csv", str(raised.exception))

    def test_the_summary_reads_in_plain_words(self):
        other = pd.DataFrame({"Trip ID": [1001, 1002, 9999], "Battery": [1, 2, 3]})
        _, info = dm.merge_files(shipments(), [("loggers.csv", other)])
        text = info[0].sentence()
        self.assertIn("2 of 4 shipments", text)
        self.assertIn("1 of its 3 keys match no shipment", text)


if __name__ == "__main__":
    unittest.main()
