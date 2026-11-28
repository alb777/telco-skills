#!/usr/bin/env python3
"""Regenerate telcode's machine-readable tables from the official sources.

Downloads the IANA registries and the latest releases of the 3GPP specs the
tables come from, parses them with the standard library only and rewrites the
JSON files under skills/telcode/assets/codes/. The ITU-T tables (Q.850, Q.713)
are small, stable and published as PDF, so they are maintained by hand next to
these.

Usage: python3 tools/update_data.py
"""

from __future__ import annotations

import io
import json
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

CODES = Path(__file__).resolve().parent.parent / "skills" / "telcode" / "assets" / "codes"

IANA_AAA = "https://www.iana.org/assignments/aaa-parameters/aaa-parameters.xml"
IANA_SIP = "https://www.iana.org/assignments/sip-parameters/sip-parameters.xml"
TGPP_ARCHIVE = "https://www.3gpp.org/ftp/Specs/archive/{series}_series/{spec}/"

IANA_NS = "{http://www.iana.org/assignments}"
W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

# 3GPP's FTP answers 403 to the default urllib user agent.
USER_AGENT = "telcode-update-data/1.0"

Entry = dict[str, Any]


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data: bytes = resp.read()
    return data


def write_family(name: str, family: dict[str, Any]) -> None:
    family["codes"].sort(key=lambda e: e["code"])
    family["ranges"].sort(key=lambda r: (r["from"], r["to"]))
    path = CODES / f"{name}.json"
    path.write_text(json.dumps(family, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    sizes = ", ".join(f"{len(family[key])} {key}" for key in ("codes", "ranges", "causes") if family.get(key))
    print(f"{path.name}: {sizes}")


# IANA


def iana_ref(record: ET.Element) -> str:
    refs = []
    for xref in record.findall(f"{IANA_NS}xref"):
        data = xref.get("data", "")
        if xref.get("type") == "rfc":
            refs.append("RFC " + data.removeprefix("rfc"))
        elif data:
            refs.append(data)
    return ", ".join(refs)


def iana_registry(root: ET.Element, registry_id: str) -> ET.Element:
    for reg in root.iter(f"{IANA_NS}registry"):
        if reg.get("id") == registry_id:
            return reg
    raise SystemExit(f"IANA registry {registry_id} not found, the XML layout changed")


def parse_value(value: str) -> tuple[int, int]:
    low, _, high = value.partition("-")
    return int(low), int(high or low)


def diameter_result() -> None:
    root = ET.fromstring(fetch(IANA_AAA))
    updated = root.findtext(f"{IANA_NS}updated")
    classes = {
        "aaa-parameters-5": "Informational",
        "aaa-parameters-6": "Success",
        "aaa-parameters-7": "Protocol Error",
        "aaa-parameters-8": "Transient Failure",
        "aaa-parameters-9": "Permanent Failure",
    }
    codes: list[Entry] = []
    ranges: list[Entry] = []
    for reg_id, class_name in classes.items():
        reg = iana_registry(root, reg_id)
        low = high = None
        for record in reg.findall(f"{IANA_NS}record"):
            first, last = parse_value(record.findtext(f"{IANA_NS}value", ""))
            low = first if low is None else min(low, first)
            high = last if high is None else max(high, last)
            name = (record.findtext(f"{IANA_NS}name") or "").strip()
            if name in ("Reserved", "Unassigned"):
                ranges.append({"from": first, "to": last, "name": name})
            else:
                codes.append({"code": first, "name": name, "ref": iana_ref(record)})
        ranges.append({"from": low, "to": high, "name": class_name, "class": True})
    write_family(
        "diameter-result",
        {
            "family": "diameter-result",
            "title": "Diameter Result-Code (AVP 268)",
            "source": f"IANA AAA Parameters, Result-Code AVP Values (registry updated {updated})",
            "url": "https://www.iana.org/assignments/aaa-parameters/",
            "codes": codes,
            "ranges": ranges,
        },
    )


def sip_response() -> None:
    root = ET.fromstring(fetch(IANA_SIP))
    updated = root.findtext(f"{IANA_NS}updated")
    reg = iana_registry(root, "sip-parameters-7")
    codes = [
        {
            "code": int(record.findtext(f"{IANA_NS}value", "")),
            "name": (record.findtext(f"{IANA_NS}description") or "").strip(),
            "ref": iana_ref(record),
        }
        for record in reg.findall(f"{IANA_NS}record")
    ]
    classes = ["Provisional", "Successful", "Redirection", "Request Failure", "Server Failure", "Global Failure"]
    ranges: list[Entry] = [
        {"from": n * 100, "to": n * 100 + 99, "name": name, "class": True} for n, name in enumerate(classes, start=1)
    ]
    write_family(
        "sip-response",
        {
            "family": "sip-response",
            "title": "SIP response code",
            "source": f"IANA SIP Parameters, Response Codes (registry updated {updated})",
            "url": "https://www.iana.org/assignments/sip-parameters/",
            "codes": codes,
            "ranges": ranges,
        },
    )


# 3GPP


def latest_3gpp_docs(spec: str) -> tuple[list[ET.Element], str]:
    """Return the document bodies of the newest published version of a 3GPP spec, and its version.

    Large specs such as TS 24.501 ship as several .docx files in one archive.
    """
    url = TGPP_ARCHIVE.format(series=spec.split(".")[0], spec=spec)
    listing = fetch(url).decode("utf-8", "replace")
    prefix = spec.replace(".", "")
    versions = set(re.findall(rf"{prefix}-([0-9a-z]{{3}})\.zip", listing))
    if not versions:
        raise SystemExit(f"no versions of TS {spec} found in the 3GPP archive listing")
    # Version digits are base 36: 'j30' is 19.3.0.
    newest = max(versions, key=lambda v: [int(c, 36) for c in v])
    archive = zipfile.ZipFile(io.BytesIO(fetch(url + f"{prefix}-{newest}.zip")))
    bodies = []
    for name in sorted(n for n in archive.namelist() if n.endswith(".docx")):
        docx = zipfile.ZipFile(io.BytesIO(archive.read(name)))
        body = ET.fromstring(docx.read("word/document.xml")).find(f"{W_NS}body")
        if body is None:
            raise SystemExit(f"TS {spec}: no document body in {name}")
        bodies.append(body)
    if not bodies:
        raise SystemExit(f"TS {spec}: no .docx in {prefix}-{newest}.zip")
    version = ".".join(str(int(c, 36)) for c in newest)
    return bodies, version


def text_of(element: ET.Element) -> str:
    return "".join(t.text or "" for t in element.iter(f"{W_NS}t")).replace("\xa0", " ").strip()


def cells(row: ET.Element) -> list[str]:
    return [text_of(cell) for cell in row.findall(f"{W_NS}tc")]


def rows_of(table: ET.Element, sep: str = " ") -> list[list[str]]:
    """One string per cell. Paragraphs in a cell are joined with a space, so wrapped names keep their word breaks."""
    return [
        [sep.join(filter(None, (text_of(p) for p in cell.iter(f"{W_NS}p")))) for cell in row]
        for row in (r.findall(f"{W_NS}tc") for r in table.findall(f"{W_NS}tr"))
    ]


def table_rows(bodies: list[ET.Element], caption: str) -> list[list[str]]:
    """Rows of the first table whose caption starts with `caption`."""
    for body in bodies:
        last = ""
        for element in body:
            if element.tag == f"{W_NS}p":
                last = text_of(element) or last
            elif element.tag == f"{W_NS}tbl" and last.startswith(caption):
                return rows_of(element)
    raise SystemExit(f"table {caption!r} not found, the document layout changed")


def spec_list(cell: str) -> str:
    """'29.209 [8],29.211 [17] ,29.214 [18]' -> '3GPP TS 29.209, 29.211, 29.214'."""
    specs = re.findall(r"\d{2}\.\d{3}", cell)
    return "3GPP TS " + ", ".join(specs)


def diameter_experimental_3gpp() -> None:
    bodies, version = latest_3gpp_docs("29.230")
    tables = {
        "Table 8.1.2": ("Success", 2000),
        "Table 8.1.3": ("Transient Failure", 4000),
        "Table 8.1.4": ("Permanent Failure", 5000),
    }
    note_re = re.compile(r"from (\d+) to (\d+) are reserved for (?:the )?(.+?)\.?$")
    codes: list[Entry] = []
    ranges: list[Entry] = []
    caption = ""
    for element in (e for body in bodies for e in body):
        if element.tag == f"{W_NS}p":
            caption = text_of(element) or caption
            continue
        if element.tag != f"{W_NS}tbl":
            continue
        table = next((t for t in tables if caption.startswith(t + ":")), None)
        if table is None:
            continue
        class_name, base = tables[table]
        ranges.append({"from": base, "to": base + 999, "name": class_name, "class": True})
        spec = ""
        for row in element.findall(f"{W_NS}tr")[1:]:
            values = cells(row)
            if len(values) == 1:
                note = note_re.search(values[0])
                if not note:
                    raise SystemExit(f"{table}: unexpected note row {values[0]!r}")
                ranges.append({"from": int(note[1]), "to": int(note[2]), "name": f"Reserved for 3GPP {note[3]}"})
                spec = ""  # a note closes the group of the spec above it
                continue
            code, name, spec_cell = values
            # The spec cell is merged vertically: only the first row of a group carries it.
            spec = spec_list(spec_cell) if spec_cell else spec
            if not code:
                continue
            if not spec:
                raise SystemExit(f"{table}: code {code} has no specifying TS")
            if name.lower() in ("unassigned", "reserved"):
                ranges.append({"from": int(code), "to": int(code), "name": name.capitalize()})
            else:
                codes.append({"code": int(code), "name": name, "ref": spec})
    if len(ranges) < 3:
        raise SystemExit("TS 29.230: result code tables not found, the document layout changed")
    write_family(
        "diameter-experimental-3gpp",
        {
            "family": "diameter-experimental-3gpp",
            "title": "Diameter Experimental-Result-Code (AVP 298), 3GPP, Vendor-Id 10415",
            "source": f"3GPP TS 29.230 V{version}, tables 8.1.2 to 8.1.4",
            "url": "https://www.3gpp.org/dynareport/29230.htm",
            "codes": codes,
            "ranges": ranges,
        },
    )


def map_error() -> None:
    bodies, version = latest_3gpp_docs("29.002")
    # Paragraph text drops the <w:tab/> elements, so "CODE<tab>local:34" reads "CODElocal:34".
    text = "\n".join(text_of(p) for body in bodies for p in body.iter(f"{W_NS}p"))
    errors = re.findall(r"^([a-z][\w-]*)\s+ERROR\s*::=\s*\{(.*?)\}\s*$", text, re.S | re.M)
    codes: list[Entry] = []
    for name, block in errors:
        local = re.search(r"CODE\s*local\s*:\s*(\d+)", block)
        if not local:
            raise SystemExit(f"TS 29.002: MAP error {name} has no local code")
        codes.append({"code": int(local[1]), "name": name, "ref": "3GPP TS 29.002, MAP-Errors"})
    if len({c["code"] for c in codes}) != len(codes) or len(codes) < 50:
        raise SystemExit(f"TS 29.002: expected 50+ unique MAP error codes, parsed {len(codes)}")
    write_family(
        "map-error",
        {
            "family": "map-error",
            "title": "GSM MAP error code (TCAP ReturnError, local value)",
            "source": f"3GPP TS 29.002 V{version}, ASN.1 module MAP-Errors",
            "url": "https://www.3gpp.org/dynareport/29002.htm",
            "codes": codes,
            "ranges": [],
        },
    )


def nas_cause(family: str, title: str, spec: str, table: str, bodies: list[ET.Element], version: str) -> None:
    """NAS cause tables list each value as eight bit cells followed by its name."""
    codes: list[Entry] = []
    ranges: list[Entry] = []
    for row in table_rows(bodies, table):
        bits, name = row[:8], " ".join(c for c in row[8:] if c)
        if len(row) < 9 or not name or not all(b in ("0", "1") for b in bits):
            continue
        code = int("".join(bits), 2)
        if name.startswith("Unused"):
            ranges.append({"from": code, "to": code, "name": "Unused, allocated in earlier versions"})
        else:
            codes.append({"code": code, "name": name, "ref": f"3GPP TS {spec}"})
    if len({c["code"] for c in codes}) != len(codes) or len(codes) < 30:
        raise SystemExit(f"TS {spec} {table}: expected 30+ unique cause values, parsed {len(codes)}")
    write_family(
        family,
        {
            "family": family,
            "title": title,
            "source": f"3GPP TS {spec} V{version}, {table.lower()}",
            "url": f"https://www.3gpp.org/dynareport/{spec.replace('.', '')}.htm",
            "codes": codes,
            "ranges": ranges,
        },
    )


def response_cause(family: str, title: str, spec: str, table: str) -> None:
    """GTPv2-C and PFCP cause tables: message type group, value or range, meaning."""
    bodies, version = latest_3gpp_docs(spec)
    codes: list[Entry] = []
    ranges: list[Entry] = []
    classes: list[Entry] = []
    group = ""
    for row in table_rows(bodies, table)[1:]:
        if len(row) < 3:
            continue  # the notes row under the table
        # The message type column is merged vertically and carries "See NOTE n" remarks.
        group = re.sub(r"\s+", " ", re.sub(r"\.?\s*See NOTE \d+\.?", "", row[0])).strip() or group
        value = re.fullmatch(r"(\d+)(?:\s*(?:-|to)\s*(\d+))?", row[1])
        if not value:
            raise SystemExit(f"TS {spec} {table}: unexpected cause value {row[1]!r}")
        low, high = int(value[1]), int(value[2] or value[1])
        meaning = re.sub(r"\.?\s*(?:See )?\(?NOTE \d+(?: and NOTE \d+)?\)?\.?|\s*\[\d+\]|\.$", "", row[2]).strip()
        if meaning.startswith("Shall not be used"):
            ranges.append({"from": low, "to": high, "name": "Shall not be used, allocated in earlier versions"})
        elif meaning.startswith(("Reserved", "Spare")):
            ranges.append({"from": low, "to": high, "name": meaning})
        else:
            codes.append({"code": low, "name": meaning, "ref": f"3GPP TS {spec}"})
        if not group:
            continue
        if classes and classes[-1]["name"] == group and classes[-1]["to"] + 1 == low:
            classes[-1]["to"] = high
        else:
            classes.append({"from": low, "to": high, "name": group, "class": True})
    ranges += classes
    if len({c["code"] for c in codes}) != len(codes) or len(codes) < 25:
        raise SystemExit(f"TS {spec} {table}: expected 25+ unique cause values, parsed {len(codes)}")
    write_family(
        family,
        {
            "family": family,
            "title": title,
            "source": f"3GPP TS {spec} V{version}, {table.lower()}",
            "url": f"https://www.3gpp.org/dynareport/{spec.replace('.', '')}.htm",
            "codes": codes,
            "ranges": ranges,
        },
    )


SBA_SPECS = (
    "29.500",
    "29.502",
    "29.503",
    "29.504",
    "29.507",
    "29.509",
    "29.510",
    "29.512",
    "29.514",
    "29.518",
    "29.531",
)
# TS 29.500 has no service API of its own: its two tables hold the causes any NF, or an SCP or SEPP, may send.
SBA_COMMON_TABLES = {"5.2.7.2-1": "any NF", "5.2.7.4-1": "SCP or SEPP"}


def sba_cause() -> None:
    """ProblemDetails causes from the application error tables of the SBI specs.

    A cause name is only unique within one service API, so an entry is a cause, HTTP status and description as one
    spec writes them, with the APIs that share that wording.
    """
    entries: dict[tuple[str, int, str, str], Entry] = {}
    versions = []
    for spec in SBA_SPECS:
        bodies, version = latest_3gpp_docs(spec)
        versions.append(f"{spec} V{version}")
        apis: dict[str, str] = {}
        caption = ""
        for element in (e for body in bodies for e in body):
            if element.tag == f"{W_NS}p":
                text = text_of(element)
                # Headings lose their tab ("6.1Nudm_SubscriberDataManagement Service API"); TOC lines end in a page.
                heading = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(N[a-z]+_\w+) (?:Service )?API", text)
                if heading:
                    apis[heading[1]] = heading[2]
                caption = text or caption
                continue
            table = re.match(r"Table (([\d.]+)-\d+): (?:Protocol and a|A)pplication errors", caption, re.I)
            if element.tag != f"{W_NS}tbl" or not table:
                continue
            section = table[2].split(".")
            label = apis.get(".".join(section[:2])) or apis.get(section[0]) or SBA_COMMON_TABLES.get(table[1])
            if not label:
                raise SystemExit(f"TS {spec} table {table[1]}: no service API heading above it")
            if "notification" in caption:
                label += " (from the notification receiver)"
            rows = rows_of(element, sep="\n")
            if rows[0][0].lower() not in ("application error", "protocol or application error"):
                raise SystemExit(f"TS {spec} table {table[1]}: unexpected header {rows[0]!r}")
            for row in rows[1:]:
                if len(row) < 3 or not row[0]:
                    continue  # the notes row under the table, or an empty row
                cause, status_cell, description = row[:3]
                if cause.islower():
                    continue  # the OAuth 2.0 errors (RFC 6749) Nnrf_AccessToken lists are not ProblemDetails causes
                status = re.match(r"(\d{3}) [A-Za-z ]+$", status_cell)
                # The spec spelling is kept, typos included: TS 29.504 writes "DATABASE INCONSISTENCY".
                if not status or not re.fullmatch(r"[A-Z][A-Z0-9_ ]*", cause):
                    raise SystemExit(f"TS {spec} table {table[1]}: unexpected row {row[:2]!r}")
                # A paragraph without a full stop followed by a new sentence: "The user does not exist" "This error...".
                description = re.sub(r"(?<=\w)\n(?=[A-Z])", ". ", description).replace("\n", " ")
                description = re.sub(r"\s*\(NOTE(?: \d+)?\)|\s*\[\d+\]", "", description)
                description = re.sub(r"\s+", " ", description).strip().rstrip(".")
                # Specs now and then differ in case only ("The User does not exist"): that does not split an entry.
                entry = entries.setdefault(
                    (cause, int(status[1]), description.lower(), spec),
                    {"cause": cause, "status": int(status[1]), "description": description, "spec": spec, "apis": []},
                )
                if label not in entry["apis"]:
                    entry["apis"].append(label)
    causes = [
        {
            "cause": e["cause"],
            "status": e["status"],
            "description": e["description"],
            "ref": f"3GPP TS {e['spec']}, " + ", ".join(e["apis"]),
        }
        for e in entries.values()
    ]
    causes.sort(key=lambda c: (c["cause"], c["ref"]))
    if len({c["cause"] for c in causes}) < 150:
        raise SystemExit(f"SBI specs: expected 150+ distinct causes, parsed {len(causes)} entries")
    write_family(
        "sba-cause",
        {
            "family": "sba-cause",
            "title": "5G SBA ProblemDetails cause (AMF, SMF, UDM, UDR, AUSF, PCF, NRF, NSSF, SCP, SEPP)",
            "source": f"3GPP TS {', '.join(versions)}, application error tables",
            "url": "https://www.3gpp.org/dynareport/29500.htm",
            "codes": [],
            "ranges": [],
            "causes": causes,
        },
    )


# RAN cause tables: NGAP (TS 38.413) and S1AP (TS 36.413) list a name and a meaning per value, while the
# ASN.1 ENUMERATED assigns the numbers. 3GPP omits the explicit numbers, so the values are the order of
# the names, extension additions included; that is also what Wireshark's generated dissector uses.
RAN_CAUSES = (
    ("radio", "RadioNetwork", "Radio Network Layer cause", "radio network layer"),
    ("transport", "Transport", "Transport Layer cause", "transport layer"),
    ("nas", "Nas", "NAS cause", "NAS"),
    ("protocol", "Protocol", "Protocol cause", "protocol"),
    ("misc", "Misc", "Miscellaneous cause", "miscellaneous"),
)


def asn1_enum(text: str, name: str) -> list[str]:
    """Names of an ENUMERATED in order, extension additions included, without the explicit value syntax."""
    match = re.search(rf"{name}\s*::=\s*ENUMERATED\s*\{{(.*?)\}}", text, re.S)
    if not match:
        raise SystemExit(f"{name}: ENUMERATED not found, the ASN.1 layout changed")
    names = []
    for item in match[1].split(","):
        item = item.strip()
        if not item or item == "...":
            continue
        names.append(re.sub(r"\(.*", "", item).strip())
    return names


def ran_cause(spec: str, prefix: str, title: str) -> None:
    bodies, version = latest_3gpp_docs(spec)
    text = "\n".join(text_of(p) for body in bodies for p in body.iter(f"{W_NS}p"))
    for suffix, asn_name, caption, group_title in RAN_CAUSES:
        names = asn1_enum(text, f"Cause{asn_name}")
        rows = []
        for body in bodies:
            for element in body:
                if element.tag == f"{W_NS}tbl":
                    values = rows_of(element)
                    if values and values[0] and values[0][0] == caption:
                        rows = values[1:]
                        break
            if rows:
                break
        if not rows:
            raise SystemExit(f"TS {spec}: table {caption!r} not found")
        # The table and the ENUMERATED list the same values in the same order, so position is the number.
        if len(rows) != len(names):
            raise SystemExit(
                f"TS {spec} Cause{asn_name}: {len(rows)} table rows but {len(names)} ASN.1 names, check the table"
            )
        codes = []
        for code, (row, name) in enumerate(zip(rows, names, strict=True)):
            if len(row) < 2 or not row[0]:
                raise SystemExit(f"TS {spec} Cause{asn_name}: incomplete row {row!r}")
            codes.append({"code": code, "name": row[0], "ref": f"3GPP TS {spec}, Cause{asn_name} ({name})"})
        if len(codes) < 2:
            raise SystemExit(f"TS {spec} Cause{asn_name}: expected at least two values, parsed {len(codes)}")
        write_family(
            f"{prefix}-{suffix}",
            {
                "family": f"{prefix}-{suffix}",
                "title": f"{title} Cause{asn_name} ({group_title})",
                "source": f"3GPP TS {spec} V{version}, clause 9.3.1.2",
                "url": f"https://www.3gpp.org/dynareport/{spec.replace('.', '')}.htm",
                "codes": codes,
                "ranges": [],
            },
        )


def main() -> int:
    CODES.mkdir(parents=True, exist_ok=True)
    diameter_result()
    diameter_experimental_3gpp()
    map_error()
    sip_response()
    bodies, version = latest_3gpp_docs("24.501")
    nas_cause(
        "5gmm-cause",
        "5GMM cause (5G NAS mobility management: registration, service and deregistration)",
        "24.501",
        "Table 9.11.3.2.1",
        bodies,
        version,
    )
    nas_cause(
        "5gsm-cause",
        "5GSM cause (5G NAS session management: PDU session establishment and modification)",
        "24.501",
        "Table 9.11.4.2.1",
        bodies,
        version,
    )
    bodies, version = latest_3gpp_docs("24.301")
    nas_cause(
        "emm-cause",
        "EMM cause (4G NAS mobility management: attach, TAU and service, incl. LTE-M and NB-IoT)",
        "24.301",
        "Table 9.9.3.9.1",
        bodies,
        version,
    )
    nas_cause(
        "esm-cause",
        "ESM cause (4G NAS session management: PDN connectivity and bearers)",
        "24.301",
        "Table 9.9.4.4.1",
        bodies,
        version,
    )
    response_cause("gtpv2c-cause", "GTPv2-C cause (S11, S4, S5/S8, S10)", "29.274", "Table 8.4-1")
    response_cause("pfcp-cause", "PFCP cause (N4, Sxa, Sxb, Sxc)", "29.244", "Table 8.2.1-1")
    sba_cause()
    ran_cause("38.413", "ngap", "NGAP")
    ran_cause("36.413", "s1ap", "S1AP")
    return 0


if __name__ == "__main__":
    sys.exit(main())
