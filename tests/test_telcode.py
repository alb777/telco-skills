import contextlib
import importlib.util
import io
import json
import re
import shlex
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "skills" / "telcode" / "scripts" / "telcode.py"
spec = importlib.util.spec_from_file_location("telcode", SCRIPT)
assert spec and spec.loader
telcode = importlib.util.module_from_spec(spec)
sys.modules["telcode"] = telcode
spec.loader.exec_module(telcode)


def run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = telcode.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class DataIntegrity(unittest.TestCase):
    def test_tables_are_well_formed(self) -> None:
        for path in (telcode.ASSETS / "codes").glob("*.json"):
            with self.subTest(table=path.name):
                raw = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(raw["family"], path.stem)
                codes = [c["code"] for c in raw["codes"]]
                self.assertEqual(len(codes), len(set(codes)), "duplicate codes")
                self.assertTrue(all(c["name"].strip() for c in raw["codes"]), "empty name")
                self.assertTrue(all(r["from"] <= r["to"] for r in raw["ranges"]), "inverted range")

    def test_sba_causes_are_well_formed(self) -> None:
        causes = json.loads((telcode.ASSETS / "codes" / "sba-cause.json").read_text(encoding="utf-8"))["causes"]
        keys = [(c["cause"], c["status"], c["description"].lower(), c["ref"].split(",")[0]) for c in causes]
        self.assertEqual(len(keys), len(set(keys)), "same cause and wording twice in one spec")
        for c in causes:
            with self.subTest(cause=c["cause"], ref=c["ref"]):
                self.assertRegex(c["cause"], r"^[A-Z][A-Z0-9_ ]*$")
                self.assertTrue(300 <= c["status"] <= 599)
                self.assertTrue(c["description"].strip())
                self.assertNotIn("NOTE", c["description"])
                self.assertRegex(c["ref"], r"^3GPP TS 29\.5\d\d, \S")

    def test_expected_tables_are_present(self) -> None:
        self.assertEqual([t.family for t in telcode.load_tables()], list(telcode.TABLE_ORDER))

    def test_every_note_points_at_a_known_code(self) -> None:
        notes = json.loads((telcode.ASSETS / "notes.json").read_text(encoding="utf-8"))
        tables = {t.family: t for t in telcode.load_tables()}
        for family, by_code in notes.items():
            for code in by_code:
                with self.subTest(family=family, code=code):
                    self.assertIn(int(code), tables[family].codes)

    def test_cross_references_in_notes_exist(self) -> None:
        # The S6a to NAS mapping (TS 29.272 Annex A) is written into the notes on both sides.
        notes = json.loads((telcode.ASSETS / "notes.json").read_text(encoding="utf-8"))
        tables = {t.family: t for t in telcode.load_tables()}
        diameter = set(tables["diameter-result"].codes) | set(tables["diameter-experimental-3gpp"].codes)
        for family, by_code in notes.items():
            for code, note in by_code.items():
                with self.subTest(family=family, code=code):
                    for emm in re.findall(r"EMM #(\d+)(?:, #(\d+))?(?:,? or #(\d+))?", note):
                        for value in filter(None, emm):
                            self.assertIn(int(value), tables["emm-cause"].codes)
                    if family == "emm-cause":
                        for value in re.findall(r"\b([345]\d{3})\b", note):
                            self.assertIn(int(value), diameter)


class Lookup(unittest.TestCase):
    def test_same_number_in_two_diameter_tables(self) -> None:
        code, out, _ = run("5001", "--json")
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertTrue(result["ambiguous"])
        names = {m["table"]: m["name"] for m in result["matches"]}
        self.assertEqual(names["diameter-result"], "DIAMETER_AVP_UNSUPPORTED")
        self.assertEqual(names["diameter-experimental-3gpp"], "DIAMETER_ERROR_USER_UNKNOWN")

    def test_table_prefix_filter(self) -> None:
        _, out, _ = run("27", "--table", "map", "--json")
        result = json.loads(out)
        self.assertFalse(result["ambiguous"])
        self.assertEqual(result["matches"][0]["name"], "absentSubscriber")

    def test_unassigned_code_reports_reserved_range_and_class(self) -> None:
        _, out, _ = run("5430", "-t", "diameter-exp", "--json")
        match = json.loads(out)["matches"][0]
        self.assertIsNone(match["name"])
        self.assertEqual(match["class"], "Permanent Failure")
        self.assertEqual(match["ranges"], ["Reserved for 3GPP TS 29.272"])

    def test_hex_input(self) -> None:
        _, out, _ = run("0x0b", "-t", "sccp", "--json")
        self.assertEqual(json.loads(out)["matches"][0]["name"], "SCCP failure")

    def test_not_found_exits_1(self) -> None:
        code, _, err = run("-t", "q850", "200")
        self.assertEqual(code, 1)
        self.assertIn("not found", err)

    def test_unknown_table_is_a_usage_error(self) -> None:
        code, _, err = run("1", "-t", "radius")
        self.assertEqual(code, 2)
        self.assertIn("no table starts with", err)

    def test_nas_cause_collides_with_ss7_tables(self) -> None:
        _, out, _ = run("27", "--json")
        tables = {m["table"] for m in json.loads(out)["matches"]}
        self.assertEqual(
            tables,
            {"5gmm-cause", "5gsm-cause", "esm-cause", "ngap-radio", "s1ap-radio", "map-error", "q850-cause"},
        )

    def test_emm_note_names_the_s6a_root_cause(self) -> None:
        _, out, _ = run("15", "-t", "emm", "--json")
        match = json.loads(out)["matches"][0]
        self.assertEqual(match["name"], "No Suitable Cells In tracking area")
        self.assertIn("5420", match["note"])

    def test_gtpv2_class_and_spare_range(self) -> None:
        _, out, _ = run("200", "-t", "gtp", "--json")
        match = json.loads(out)["matches"][0]
        self.assertIsNone(match["name"])
        self.assertEqual(match["class"], "Rejection in a Response / triggered message")
        self.assertEqual(len(match["ranges"]), 1)
        self.assertTrue(match["ranges"][0].startswith("Spare"))

    def test_value_from_earlier_versions_is_not_a_name(self) -> None:
        for table, code in (("gtpv2c", "71"), ("esm", "46")):
            with self.subTest(table=table):
                _, out, _ = run(code, "-t", table, "--json")
                match = json.loads(out)["matches"][0]
                self.assertIsNone(match["name"])
                self.assertIn("earlier versions", match["ranges"][0])


class SbaCause(unittest.TestCase):
    def test_lookup_ignores_case_and_lists_every_api(self) -> None:
        code, out, _ = run("user_not_found", "--json")
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual(result["code"], "USER_NOT_FOUND")
        self.assertTrue(result["ambiguous"])
        self.assertEqual({m["table"] for m in result["matches"]}, {"sba-cause"})
        self.assertEqual({m["status"] for m in result["matches"]}, {404})
        refs = " ".join(m["ref"] for m in result["matches"])
        for api in ("Nudm_SubscriberDataManagement", "Nudr_DataRepository", "Nausf_UEAuthentication"):
            self.assertIn(api, refs)

    def test_common_and_scp_entries_from_ts_29_500(self) -> None:
        _, out, _ = run("NF_CONGESTION", "--json")
        refs = {m["ref"] for m in json.loads(out)["matches"]}
        self.assertEqual(refs, {"3GPP TS 29.500, any NF", "3GPP TS 29.500, SCP or SEPP"})

    def test_spec_typo_is_found_by_its_wire_spelling(self) -> None:
        # TS 29.504 writes "DATABASE INCONSISTENCY" with a space.
        _, out, _ = run("DATABASE_INCONSISTENCY", "--json")
        match = json.loads(out)["matches"][0]
        self.assertEqual(match["code"], "DATABASE INCONSISTENCY")
        self.assertEqual(match["status"], 500)

    def test_unknown_name_exits_1(self) -> None:
        code, _, err = run("NOT_A_REAL_CAUSE")
        self.assertEqual(code, 1)
        self.assertIn("no 5G SBA cause", err)

    def test_oauth_errors_of_the_access_token_api_are_not_causes(self) -> None:
        code, _, _ = run("invalid_request")
        self.assertEqual(code, 1)

    def test_numbers_never_match_sba_causes(self) -> None:
        _, out, _ = run("404", "--json")
        self.assertEqual({m["table"] for m in json.loads(out)["matches"]}, {"sip-response"})

    def test_search_by_specification(self) -> None:
        _, out, _ = run("search", "29.518", "--json")
        matches = json.loads(out)["matches"]
        self.assertTrue(matches)
        self.assertTrue(all(m["table"] == "sba-cause" and "29.518" in m["ref"] for m in matches))
        self.assertIn("Namf_Communication", " ".join(m["ref"] for m in matches))


class RanCause(unittest.TestCase):
    def test_ngap_radio_cause_by_value(self) -> None:
        _, out, _ = run("21", "-t", "ngap", "--json")
        match = json.loads(out)["matches"][0]
        self.assertEqual(match["table"], "ngap-radio")
        self.assertEqual(match["name"], "Radio connection with UE lost")
        self.assertIn("radio-connection-with-ue-lost", match["ref"])

    def test_s1ap_cause_by_value(self) -> None:
        _, out, _ = run("11", "-t", "s1ap", "--json")
        match = json.loads(out)["matches"][0]
        self.assertEqual(match["table"], "s1ap-radio")
        self.assertEqual(match["name"], "Unknown Target ID")

    def test_extension_values_keep_their_number(self) -> None:
        # NGAP CauseRadioNetwork has 65 values; the extension additions after the root values follow in order.
        _, out, _ = run("64", "-t", "ngap-radio", "--json")
        self.assertEqual(json.loads(out)["matches"][0]["name"], "Multiple A-IoT Session instances")
        _, out, _ = run("44", "-t", "s1ap-radio", "--json")
        self.assertEqual(json.loads(out)["matches"][0]["name"], "Release due to discontinuous coverage")

    def test_same_value_in_every_ngap_group_is_ambiguous(self) -> None:
        _, out, _ = run("0", "-t", "ngap", "--json")
        result = json.loads(out)
        self.assertTrue(result["ambiguous"])
        self.assertEqual(
            {m["table"] for m in result["matches"]},
            {"ngap-radio", "ngap-transport", "ngap-nas", "ngap-protocol", "ngap-misc"},
        )

    def test_asn1_name_is_found_by_search(self) -> None:
        _, out, _ = run("search", "ho target not allowed", "-t", "ngap", "--json")
        matches = json.loads(out)["matches"]
        self.assertEqual([(m["table"], m["code"]) for m in matches], [("ngap-radio", 8)])


class Readme(unittest.TestCase):
    def test_examples_match_real_output(self) -> None:
        readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
        block = re.search(r"```console\n(.*?)```", readme, re.S)
        assert block
        examples = re.findall(r"^\$ telcode ([^\n]*)\n(.*?)(?=^\$ |\Z)", block[1], re.S | re.M)
        self.assertGreater(len(examples), 3)
        for args, expected in examples:
            with self.subTest(command=args):
                _, out, _ = run(*shlex.split(args))
                self.assertEqual(out.rstrip(), expected.rstrip())


class Search(unittest.TestCase):
    def test_camel_case_and_snake_case_names(self) -> None:
        _, out, _ = run("search", "absent", "subscriber", "--json")
        found = {(m["table"], m["code"]) for m in json.loads(out)["matches"]}
        self.assertIn(("map-error", 6), found)
        self.assertIn(("map-error", 27), found)
        self.assertIn(("q850-cause", 20), found)
        self.assertIn(("sba-cause", "ABSENT_SUBSCRIBER_SM"), found)

    def test_search_by_specification(self) -> None:
        _, out, _ = run("search", "29.272", "--json")
        codes = {m["code"] for m in json.loads(out)["matches"]}
        self.assertTrue({4181, 5420, 5421, 5422, 5423} <= codes)

    def test_no_match_exits_1(self) -> None:
        code, _, _ = run("search", "zzzz-not-a-code")
        self.assertEqual(code, 1)


class Imsi(unittest.TestCase):
    def test_both_mnc_lengths_by_default(self) -> None:
        self.assertEqual(
            telcode.split_imsi("262011234567890", None),
            [
                {"mcc": "262", "mnc": "01", "msin": "1234567890"},
                {"mcc": "262", "mnc": "011", "msin": "234567890"},
            ],
        )

    def test_known_mnc_length(self) -> None:
        self.assertEqual(telcode.split_imsi("310410123456789", 3), [{"mcc": "310", "mnc": "410", "msin": "123456789"}])

    def test_rejects_non_digits_and_bad_length(self) -> None:
        for bad in ("12ab56789", "12345", "1234567890123456"):
            with self.subTest(imsi=bad), self.assertRaises(telcode.UsageError):
                telcode.split_imsi(bad, None)


class Tbcd(unittest.TestCase):
    def test_even_digit_count(self) -> None:
        self.assertEqual(telcode.decode_tbcd("62 02 10 21 43 65 87 09"), "2620011234567890")

    def test_imsi_with_filler(self) -> None:
        # IMSI 262011234567890 has 15 digits, so 'f' fills the high nibble of the last octet.
        self.assertEqual(telcode.decode_tbcd("62:02:11:32:54:76:98:f0"), "262011234567890")

    def test_special_digits(self) -> None:
        self.assertEqual(telcode.decode_tbcd("0xba"), "*#")
        self.assertEqual(telcode.decode_tbcd("dc fe"), "abc")

    def test_trailing_padding_octets(self) -> None:
        self.assertEqual(telcode.decode_tbcd("21 f3 ff ff"), "123")

    def test_rejects_bad_input(self) -> None:
        for bad in ("1f23", "123", "zz", ""):
            with self.subTest(hex=bad), self.assertRaises(telcode.UsageError):
                telcode.decode_tbcd(bad)


if __name__ == "__main__":
    unittest.main()
