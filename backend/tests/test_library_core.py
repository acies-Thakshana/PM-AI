"""The team analysis library's foundations: program ids, keys and signatures, and the row store (local files and a
mocked DynamoDB). No app routes involved.

Run from backend/:  python -m pytest tests/test_library_core.py
"""
import os
import unittest
from unittest import mock

from app.services.common import program_id
from app.services.common.doc_store import VersionConflict
from app.services.library import keys, store
from app.services.library.models import (
    LibraryCode, LibraryDefinition, LibraryDetail, LibraryItem, LibraryProvenance, LibrarySummary,
)


def make_item(owner="u1", name="Avg transit time by lane", owner_name="Priya", updated="2026-12-09T10:00:00Z", **summary_kw):
    key = keys.analysis_key(name)
    summary = LibrarySummary(
        key=key, owner_id=owner, owner_name=owner_name, name=name, description="d", input_columns=["lane", "hours"],
        signature="sig", content_hash="hash", has_code=True, published_at=updated, updated_at=updated, **summary_kw,
    )
    detail = LibraryDetail(
        definition=LibraryDefinition(description="d", calculation_intent="mean hours per lane", input_columns=["lane", "hours"]),
        code=LibraryCode(basis="mean hours per lane", generated_code="result = df"),
        provenance=LibraryProvenance(session_id="s1", entry_id="custom_1"),
    )
    return LibraryItem(summary=summary, detail=detail)


class ProgramIdTest(unittest.TestCase):
    def test_trimmed_and_upper_cased(self):
        self.assertEqual(program_id.validate("  p-1042 "), "P-1042")

    def test_blank_is_allowed_and_means_no_program(self):
        self.assertEqual(program_id.validate(""), "")
        self.assertEqual(program_id.validate(None), "")

    def test_bad_characters_and_length_are_refused(self):
        with self.assertRaises(ValueError):
            program_id.validate("P 1042")
        with self.assertRaises(ValueError):
            program_id.validate("x" * 65)

    def test_or_blank_never_raises(self):
        self.assertEqual(program_id.or_blank("bad id!"), "")
        self.assertEqual(program_id.or_blank("abc"), "ABC")


class KeysTest(unittest.TestCase):
    def test_analysis_key_is_stable_and_safe(self):
        self.assertEqual(keys.analysis_key("Avg transit time / lane!"), "avg_transit_time_lane")
        self.assertEqual(keys.analysis_key("  "), "analysis")

    def test_row_key_round_trips(self):
        self.assertEqual(keys.parse_row_key(keys.row_key("abc", "my_key")), ("abc", "my_key"))

    def test_hash_key_is_namespaced(self):
        self.assertTrue(keys.hash_key("P-1").startswith("LIB#"))

    def test_signature_ignores_name_case_order_and_punctuation(self):
        a = keys.signature(input_columns=["Lane", "hours"], formula=None, calculation_intent="Mean hours, per lane.", template=None)
        b = keys.signature(input_columns=["hours", "lane"], formula=None, calculation_intent="mean hours per lane", template=None)
        self.assertEqual(a, b)

    def test_signature_changes_with_the_logic(self):
        a = keys.signature(input_columns=["lane"], formula=None, calculation_intent="mean hours", template=None)
        b = keys.signature(input_columns=["lane"], formula=None, calculation_intent="max hours", template=None)
        c = keys.signature(input_columns=["lane", "x"], formula=None, calculation_intent="mean hours", template=None)
        self.assertEqual(len({a, b, c}), 3)

    def test_content_hash_ignores_the_cache_time(self):
        d = {"description": "x"}
        self.assertEqual(
            keys.content_hash(d, {"generated_code": "c", "cached_at": "1"}),
            keys.content_hash(d, {"generated_code": "c", "cached_at": "2"}),
        )
        self.assertNotEqual(keys.content_hash(d, {"generated_code": "c"}), keys.content_hash(d, {"generated_code": "d"}))


class _StoreContract:
    """The same behaviour on every backend."""

    def test_put_get_round_trip_and_version(self):
        item = make_item()
        self.assertEqual(store.put("P-1", item), 1)
        got = store.get("P-1", "u1", item.summary.key)
        self.assertEqual(got.summary.name, "Avg transit time by lane")
        self.assertEqual(got.detail.code.generated_code, "result = df")
        self.assertEqual(got.version, 1)
        self.assertEqual(store.put("P-1", item), 2)

    def test_get_missing_is_none(self):
        self.assertIsNone(store.get("P-1", "u1", "nope"))

    def test_expected_version_conflict(self):
        item = make_item()
        store.put("P-1", item)
        with self.assertRaises(VersionConflict):
            store.put("P-1", item, expected_version=0)
        self.assertEqual(store.put("P-1", item, expected_version=1), 2)

    def test_list_is_per_program_and_filterable_by_owner(self):
        store.put("P-1", make_item("u1", "A one"))
        store.put("P-1", make_item("u2", "B two", owner_name="Rahul"))
        store.put("P-2", make_item("u1", "Other program"))
        self.assertEqual({s.name for s in store.list_summaries("P-1")}, {"A one", "B two"})
        self.assertEqual({s.name for s in store.list_summaries("P-1", "u2")}, {"B two"})
        self.assertEqual({s.name for s in store.list_summaries("P-2")}, {"Other program"})

    def test_owner_filter_does_not_match_a_longer_owner_id(self):
        store.put("P-1", make_item("u1", "Mine"))
        store.put("P-1", make_item("u10", "Not mine"))
        self.assertEqual({s.name for s in store.list_summaries("P-1", "u1")}, {"Mine"})

    def test_delete(self):
        item = make_item()
        store.put("P-1", item)
        store.delete("P-1", "u1", item.summary.key)
        self.assertIsNone(store.get("P-1", "u1", item.summary.key))
        store.delete("P-1", "u1", item.summary.key)   # deleting twice is fine

    def test_members_are_recorded_once_renamed_and_never_listed_as_analyses(self):
        store.touch_member("P-1", "u9", "Rahul")
        store.touch_member("P-1", "u9", "Rahul")
        store.touch_member("P-1", "u8", "Priya")
        store.touch_member("P-2", "u7", "Other program")
        self.assertEqual(sorted(store.list_members("P-1")), [("u8", "Priya"), ("u9", "Rahul")])
        store.touch_member("P-1", "u9", "Rahul K.")
        self.assertIn(("u9", "Rahul K."), store.list_members("P-1"))
        self.assertEqual(store.list_summaries("P-1"), [])          # a member is not an analysis
        store.put("P-1", make_item("u1", "Real one"))
        self.assertEqual([s.name for s in store.list_summaries("P-1")], ["Real one"])

    def test_newest_first(self):
        store.put("P-1", make_item("u1", "Old", updated="2026-01-01T00:00:00Z"))
        store.put("P-1", make_item("u1", "New", updated="2026-12-01T00:00:00Z"))
        self.assertEqual([s.name for s in store.list_summaries("P-1")], ["New", "Old"])


class LocalStoreTest(_StoreContract, unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path

        self._tmp = tempfile.TemporaryDirectory()
        patches = [
            mock.patch.object(store, "_LIBRARY_DIR", Path(self._tmp.name)),
            mock.patch.object(store, "DDB_PROFILES", ""),
            mock.patch.object(store, "USE_AWS_STORAGE", False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_a_broken_file_is_skipped_not_fatal(self):
        store.put("P-1", make_item("u1", "Good"))
        folder = store._LIBRARY_DIR / "P-1"
        (folder / "bad.json").write_text("{not json", encoding="utf-8")
        self.assertEqual([s.name for s in store.list_summaries("P-1")], ["Good"])


class DynamoStoreTest(_StoreContract, unittest.TestCase):
    """The same rows against a mocked DynamoDB shaped like the profiles table (partition user_id, sort profile)."""

    def setUp(self):
        from moto import mock_aws

        from app.services.common import aws_clients

        env = mock.patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_DEFAULT_REGION": "eu-north-1"})
        env.start()
        self.addCleanup(env.stop)
        self._aws = mock_aws()
        self._aws.start()
        self.addCleanup(self._aws.stop)
        aws_clients.reset()
        self.addCleanup(aws_clients.reset)
        aws_clients.dynamodb().create_table(
            TableName="profiles-test",
            KeySchema=[{"AttributeName": "user_id", "KeyType": "HASH"}, {"AttributeName": "profile", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "user_id", "AttributeType": "S"}, {"AttributeName": "profile", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        for p in (
            mock.patch.object(store, "DDB_PROFILES", "profiles-test"),
            mock.patch.object(store, "USE_AWS_STORAGE", True),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_rows_live_under_a_namespaced_partition_in_the_profiles_table(self):
        from app.services.common import aws_clients

        store.put("P-1", make_item("u1", "Mine"))
        items = aws_clients.dynamodb().scan(TableName="profiles-test")["Items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["user_id"]["S"], "LIB#P-1")
        self.assertTrue(items[0]["profile"]["S"].startswith("u1#"))
        self.assertIn("summary", items[0])

    def test_the_list_reads_only_the_summary_not_the_body(self):
        from app.services.common import doc_store

        store.put("P-1", make_item("u1", "Mine"))
        rows = doc_store.blob_query("profiles-test", "user_id", "LIB#P-1", "profile", fields=("summary",))
        self.assertEqual(len(rows), 1)
        self.assertNotIn("payload", rows[0])
        self.assertIn("summary", rows[0])

    def test_a_row_has_a_ten_year_ttl(self):
        import time

        from app.services.common import aws_clients

        store.put("P-1", make_item("u1", "Mine"))
        ttl = int(aws_clients.dynamodb().scan(TableName="profiles-test")["Items"][0]["ttl"]["N"])
        self.assertGreater(ttl, time.time() + 86400 * 3000)


class EnabledTest(unittest.TestCase):
    def test_enabled_locally(self):
        with mock.patch.object(store, "USE_AWS_STORAGE", False), mock.patch.object(store, "LIBRARY_ENABLED", True):
            self.assertTrue(store.enabled())

    def test_off_when_aws_is_on_but_no_table_is_set(self):
        with mock.patch.object(store, "USE_AWS_STORAGE", True), mock.patch.object(store, "DDB_PROFILES", ""):
            self.assertFalse(store.enabled())

    def test_switch_off(self):
        with mock.patch.object(store, "LIBRARY_ENABLED", False):
            self.assertFalse(store.enabled())


if __name__ == "__main__":
    unittest.main()
