"""
CLASS HRY Decode — NVL Package Array HRY Analysis
Companion script to the class-hry-decode Claude skill.

Decodes PrimeArrayHryTestMethod (XSA_ATOM_HRY_*, LSA_ATOM_HRY_*) ITUFF output
from TRACE into per-sub-block PRE/POST comparison tables using the HSR_HRY_config
XML from the CLASS TP network share.

Usage:
    # Auto-resolves TP version from AQUA (no --tp needed):
    python class_hry_decode.py --vids D6J47Q4600834 --ops 7874 7875

    # Override TP version manually:
    python class_hry_decode.py --vids D6J47Q4600834 --ops 7874 --tp NVLS763B0H02T5GS614

    # Print sub-block map for a TP without running analysis:
    python class_hry_decode.py --map-only --tp NVLS763B0H02T5GS614

    python class_hry_decode.py --help

Outputs:
    - Console table: per-VID per-op per-subblock PRE/POST/delta
    - CSV: class_hry_results.csv in current directory

Dependencies: xml, requests, argparse; pandas optional (for CSV)

Known consumers (check before making a breaking change to CLI args, output
schema, or the TraceMCPClient interface):
  - nvl-elfe-dashboard: elfe_pipeline.py::run_hry_class_pull() shells out to
    this script for the ELFE dashboard's "HRY (Class)" independent pull.
"""

import argparse
import json
import os
import sys
import time
import xml.etree.ElementTree as ET
from collections import defaultdict, Counter
from pathlib import Path

try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False

try:
    import pandas as pd
    HAS_PANDAS = True
except ImportError:
    HAS_PANDAS = False

# ─── CONFIGURATION ────────────────────────────────────────────────────────────

TP_SHARE_ROOT = r"\\gar.corp.intel.com\ec\proj\mdl\pg\intel\tpvalidation\hdmxprogs\nvl"

# Path to the aqua-rest-api-client directory (for AQUA_API_KEY .env loading)
_AQUA_CLIENT_DIR = Path(r"C:\Users\ravindre\OneDrive - Intel Corporation\Product QRE and CQN\AI projects\aqua-rest-api-client")

AQUA_HOST = "aqua-api.intel.com"
AQUA_CERT = str(_AQUA_CLIENT_DIR / "certs" / "Intel SHA256 Root CA.crt")

TRACE_MCP_URL = "http://localhost:9100/mcp"

# raw.csv "Facility" -> TRACE find_jobs "site" enum. Derived from live ELFE
# CLASS data (2026-08-02): every op-7874/7875 row across HV/LV ELFE is
# Facility="PDLPG", and TRACE find_jobs(site="PG") is what actually returns
# jobs for those lots (site omitted times out -- it scans every site).
# An unmapped facility raises rather than silently guessing a site.
FACILITY_TO_SITE = {
    "PDLPG": "PG",
}

# Relative path to HSR_HRY_config XML within any TP folder.
# Same structure across all B0 NVL CLASS TPs (T5GS614 through V0KCX18).
_HRY_XML_REL = {
    "816": r"Modules\ARR\ARR_ATOM_CXX\InputFiles\816\B0\arr_cdie_x_pbist_atom_direct_all_vatom_hry_all_f1_tito_class_list.xml",
    "48":  r"Modules\ARR\ARR_ATOM_CXX\InputFiles\48\T0\arr_cdie_x_pbist_atom_direct_all_vatom_hry_all_f1_tito_class_list.xml",
}

# Known TP names whose ATOM module is fully removed (no HRY data expected)
ATOM_DISABLED_TPS = {
    "NVLS763B0H02T6GS616",  # bad-ATOM lots: FUN_ATOM removed from SubTestPlan
    "NVLS763B0H02T6GS617",  # precursor to T6GS616, failed with b9847
}

# HRY instance name substrings that identify PRE/POST captures
# Order matters: check longer/more specific patterns first
HRY_INSTANCE_PATTERNS = {
    "XSA_PRE_MIN":  "XSA_ATOM_HRY_E_BEGINCPUNOM_TITO_VCCIA_MIN_X_PRE",
    "XSA_POST_MIN": "XSA_ATOM_HRY_E_BEGINCPUNOM_TITO_VCCIA_MIN_X_POST",
    "XSA_PRE_MAX":  "XSA_ATOM_HRY_E_BEGINCPUNOM_TITO_VCCIA_MAX_X_PRE",
    "XSA_POST_MAX": "XSA_ATOM_HRY_E_BEGINCPUNOM_TITO_VCCIA_MAX_X_POST",
    "LSA_POST_MIN_LFM":   "LSA_ATOM_HRY_E_BEGINCPUNOM_TITO_X_MIN_LFM_POST",
    "LSA_POST_NOM_MPORT": "LSA_ATOM_HRY_E_BEGINCPUNOM_TITO_X_NOM_X_MPORT_POST",
    "LSA_POST_MAX_LFM":   "LSA_ATOM_HRY_E_BEGINCPUNOM_TITO_X_MAX_LFM_POST",
}

# Primary PRE/POST pair for default ELFE degradation tracking
PRIMARY_PRE  = "XSA_PRE_MIN"
PRIMARY_POST = "XSA_POST_MIN"

HRY_STATE_LABELS = {0: "pass", 1: "FAIL", 8: "not_tested"}


# ─── AQUA API KEY LOADING ─────────────────────────────────────────────────────

def _load_aqua_key() -> str:
    """Load AQUA_API_KEY from environment or the aqua-rest-api-client .env file."""
    key = os.environ.get("AQUA_API_KEY", "")
    if key:
        return key
    env_file = _AQUA_CLIENT_DIR / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                if k.strip() == "AQUA_API_KEY":
                    return v.strip()
    return ""


# ─── AQUA TP AUTO-RESOLUTION ──────────────────────────────────────────────────

def _get_aqua_module():
    """Import call_aqua_rest_api from its known location. Cached after first call."""
    import importlib.util
    mod_path = _AQUA_CLIENT_DIR / "call_aqua_rest_api.py"
    if not mod_path.exists():
        raise RuntimeError(
            f"call_aqua_rest_api.py not found at {mod_path}\n"
            "Check that the aqua-rest-api-client directory is accessible."
        )
    spec = importlib.util.spec_from_file_location("call_aqua_rest_api", str(mod_path))
    mod  = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # The module hardcodes cert = "...certs/Intel SHA256 Root CA.crt" which may not
    # exist. Since truststore.inject_into_ssl() is called at script startup,
    # the Windows certificate store (which already trusts Intel CA) is used when
    # verify=True — so we can safely replace the cert path with True.
    actual_pem = _AQUA_CLIENT_DIR / "certs" / "IntelChain.pem"
    if actual_pem.exists():
        mod.cert = str(actual_pem)
    else:
        mod.cert = True   # fall back to truststore-patched system trust store

    return mod


def resolve_tp_from_aqua(visual_ids: list, operation: str) -> dict:
    """Query AQUA DeviceTracking to find which TP ran on each VID at a given operation.

    Uses call_aqua_rest_api.py (already tested and working) via direct import.

    Returns: {vid: tp_name} for VIDs that have data at this operation.
    VIDs with no CLASS data at this operation are omitted.
    Raises RuntimeError if the API key is missing or the query fails.
    """
    import tempfile

    print(f"  [AQUA] Resolving TP for {len(visual_ids)} VID(s) at op {operation}...")

    try:
        aqua = _get_aqua_module()
    except RuntimeError as e:
        raise RuntimeError(f"Cannot import AQUA module: {e}") from e

    if not aqua.apiKey:
        raise RuntimeError(
            "AQUA_API_KEY not found.\n"
            f"Add it to: {_AQUA_CLIENT_DIR / '.env'}\n"
            "Generate with: AquaCmdLine.exe -aquaserver AMR -restapikey"
        )

    # Build the FilterSet DSL config file.
    # CRITICAL: tabs for indentation, trailing space after block-opening colons,
    # "= value" syntax for filter values. Spaces instead of tabs silently drop
    # filters and cause full-table scans → TDWM kills.
    user_id = os.environ.get("USERNAME", "ravindre").lower()

    vid_block  = "\n".join(f"\t\t = {v}" for v in visual_ids)
    dsl = (
        "####################\n"
        "@ FilterSet : HRY_TP_Resolve\n"
        "####################\n"
        "\n"
        "@ Domain : PostAssembly\n"
        "@ Attributes : \n"
        "\t@@ VisualId : \n"
        f"{vid_block}\n"
        "\t; \n"
        "\t@@ Operation : \n"
        f"\t\t = {operation}\n"
        "\t; \n"
    )

    with tempfile.TemporaryDirectory() as tmp_dir:
        cfg_path = os.path.join(tmp_dir, "hry_tp_resolve.csv")
        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write(dsl)

        # Submit job — outputPath="" → AQUA writes to managed share
        job_id = aqua.ExecuteMiniQuery(user_id, cfg_path, "", "DeviceTracking")
        if not job_id or str(job_id) == "0":
            raise RuntimeError("AQUA job submission failed — check API key and connectivity")

        # Poll until complete
        shared_path = aqua.PollJobStatus(job_id)
        if not shared_path:
            raise RuntimeError(f"AQUA job {job_id} failed or timed out")

        # Download result to temp dir
        local_file = aqua.DownloadResult(job_id, tmp_dir)
        if not local_file:
            raise RuntimeError(f"AQUA result download failed for job {job_id}")

        # Parse tab-delimited result
        rows = aqua.ReadResult(local_file)

    vid_to_tp = _extract_tp_from_rows(rows, visual_ids)
    print(f"  [AQUA] Resolved: {vid_to_tp}")
    return vid_to_tp


def _extract_tp_from_rows(rows, visual_ids: list) -> dict:
    """Extract {vid: most_common_tp_name} from AQUA DeviceTracking rows (list of dicts)."""
    vid_tps = defaultdict(list)
    for row in (rows or []):
        vid = row.get("Visual_ID") or row.get("visual_id") or row.get("VisualId", "")
        tp  = (row.get("Test_Program_Name") or row.get("test_program_name", "")).strip()
        if vid and tp:
            vid_tps[vid].append(tp)
    return {vid: Counter(tps).most_common(1)[0][0]
            for vid, tps in vid_tps.items() if tps}


# ─── XML LOADING ──────────────────────────────────────────────────────────────

def find_hry_xml(tp_version: str) -> str:
    """Resolve the HSR_HRY_config XML path for a given TP version.

    Auto-selects the 816-core vs 48-core XML based on TP version characteristics.
    Raises FileNotFoundError with actionable instructions if the XML is missing
    (new silicon revision requiring one-time registration).
    """
    atom_config = "48" if "s16c" in tp_version.lower() or "S16C" in tp_version else "816"
    rel_path = _HRY_XML_REL[atom_config]
    full_path = os.path.join(TP_SHARE_ROOT, tp_version, rel_path)

    if os.path.exists(full_path):
        return full_path

    # Not found — give actionable guidance
    expected_dir = os.path.join(TP_SHARE_ROOT, tp_version, r"Modules\ARR\ARR_ATOM_CXX\InputFiles")
    raise FileNotFoundError(
        f"\n"
        f"  HSR_HRY_config XML not found for TP: {tp_version}\n"
        f"  Expected at: {full_path}\n\n"
        f"  This usually means a new silicon revision with a different ATOM L2 structure.\n"
        f"  To register it (one-time, ~5 minutes):\n"
        f"    1. Check what XMLs exist:  ls \"{expected_dir}\"\n"
        f"    2. Preview the sub-blocks: python class_hry_decode.py --map-only --tp {tp_version} --xml <path>\n"
        f"    3. Add to _HRY_XML_REL dict in this script if the new XML covers the same sub-blocks,\n"
        f"       or create a new key for the new architecture.\n"
        f"    4. Re-run — all future units on this TP version will work automatically.\n"
    )


def load_hry_map(xml_path: str) -> dict:
    """Parse HSR_HRY_config XML into {hry_index: subblock_info} dict.

    Returns:
        {
          0: {'subblock': 'ARR_ATOM_CXX.L2_C6S_SCBD_0_0_0_0',
              'ctv_range': '2-2', 'bypass_value': 8},
          1: {...},
          ...
        }
    """
    tree = ET.parse(xml_path)
    root = tree.getroot()
    mapping = {}
    for criteria in root.findall(".//Criteria"):
        idx = int(criteria.get("hry_index", -1))
        if idx < 0:
            continue
        mapping[idx] = {
            "subblock":    criteria.get("bypass_global", f"UNKNOWN_{idx}"),
            "ctv_range":   criteria.get("ctv_index_range", ""),
            "bypass_value": int(criteria.get("hry_output_on_condition_fail", "8")),
        }
    return mapping


# ─── TRACE MCP HTTP client ─────────────────────────────────────────────────────
# Same pattern as sort_hry_decode.py's TraceMCPClient (proven there for SORT
# HRY): a thin HTTP JSON-RPC client for the TRACE MCP daemon, so this script
# can pull live data as a plain subprocess with no Claude agent in the loop.

class TraceMCPClient:
    """Thin HTTP JSON-RPC client for the TRACE MCP daemon at localhost:9100/mcp."""

    def __init__(self, url=TRACE_MCP_URL, timeout=600):
        self.url = url
        self.timeout = timeout
        self._req_id = 0
        self._session = None
        self._initialized = False

    def _post(self, payload: dict) -> dict:
        if not HAS_REQUESTS:
            raise RuntimeError("requests package required: pip install requests")
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if self._session:
            headers["mcp-session-id"] = self._session
        r = requests.post(self.url, json=payload, headers=headers, timeout=self.timeout)
        r.raise_for_status()
        sid = r.headers.get("mcp-session-id")
        if sid:
            self._session = sid
        return r.json()

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def initialize(self):
        if self._initialized:
            return
        resp = self._post({
            "jsonrpc": "2.0", "id": self._next_id(), "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "class_hry_decode", "version": "1"},
            },
        })
        if "error" in resp:
            raise RuntimeError(f"TRACE MCP initialize failed: {resp['error']}")
        self._initialized = True

    def call_tool(self, name: str, arguments: dict) -> dict:
        self.initialize()
        resp = self._post({
            "jsonrpc": "2.0", "id": self._next_id(), "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        if "error" in resp:
            raise RuntimeError(f"TRACE MCP tool {name!r} failed: {resp['error']}")
        result = resp.get("result", {})
        content = result.get("content", [])
        if content and isinstance(content, list):
            text = "\n".join(c.get("text", "") for c in content if c.get("type") == "text")
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"raw": text}
        return result

    def find_jobs(self, filter_dict: dict) -> list:
        result = self.call_tool("find_jobs", {"filter": filter_dict})
        jobs = result if isinstance(result, list) else result.get("jobs", [])
        return jobs

    def get_test_results(self, jobs: list, test_instance_names: list,
                         visual_ids: list = None, save_to_file: bool = True) -> dict:
        args = {
            "jobs": jobs,
            "testInstanceNames": test_instance_names,
            "saveToFile": save_to_file,
        }
        if visual_ids:
            args["visualIds"] = visual_ids
        return self.call_tool("get_test_results", args)


# ─── CLASS lot/site discovery (for live TRACE pull) ───────────────────────────

def discover_class_origins(raw_csv: str, vids: list, operation: str) -> dict:
    """Return {vid: (lot, site)} for a CLASS operation, read from an experiment's
    raw.csv (Lot + Facility columns), mapped through FACILITY_TO_SITE.

    Raises RuntimeError if any VID's Facility has no known site mapping —
    fail loud rather than guess a site and silently search the wrong one.
    """
    if not HAS_PANDAS:
        raise ImportError("pandas required for raw.csv parsing: pip install pandas")

    df = pd.read_csv(raw_csv, usecols=["Visual_ID", "Operation", "Lot", "Facility",
                                       "Operation_Final_Latest_Flag"],
                     low_memory=False)
    df = df[df["Operation"].astype(str) == str(operation)]
    if vids:
        df = df[df["Visual_ID"].isin(vids)]

    # A VID can appear under more than one Lot at the same operation (retest
    # under a different lot number) -- live-found while testing this function:
    # D60S8W2500215 had rows for both P618003M (2026-05-01, an earlier retest)
    # and P626006M (2026-07-10, the actual final result). Without this filter,
    # drop_duplicates() below picks whichever row happens to come first in the
    # file, which sent TRACE lot lookups to the wrong (often stale/outside-
    # retention) lot. Operation_Final_Latest_Flag=="Y" is the authoritative row.
    df = df[df["Operation_Final_Latest_Flag"].astype(str) == "Y"]

    origins = {}
    unmapped_facilities = set()
    for row in df.drop_duplicates(subset=["Visual_ID"]).itertuples():
        facility = str(row.Facility)
        site = FACILITY_TO_SITE.get(facility)
        if site is None:
            unmapped_facilities.add(facility)
            continue
        origins[str(row.Visual_ID)] = (str(row.Lot), site)

    if unmapped_facilities:
        print(f"  [WARN] No site mapping for Facility(ies) {unmapped_facilities} "
              f"at op {operation} — add to FACILITY_TO_SITE in this script. "
              f"VIDs at those facilities are skipped.")
    return origins


# ─── TRACE DATA PULL ──────────────────────────────────────────────────────────

def pull_hry_from_trace(visual_ids: list, operation: str, trace: TraceMCPClient,
                        origins: dict) -> dict:
    """Pull CLASS HRY test instance results live from TRACE via the TRACE MCP
    daemon (no Claude agent required — see TraceMCPClient above).

    origins: {vid: (lot, site)} from discover_class_origins().

    Returns:
        {
          'D6J47Q4600834': {
            'XSA_PRE_MIN':  '<hry_string>',
            'XSA_POST_MIN': '<hry_string>',
            ...
          },
          ...
        }
    """
    # Group VIDs by (lot, site) — find_jobs needs a specific lot to avoid the
    # multi-minute timeout that comes from omitting it (verified live: omitting
    # site/lot scans every CLASS site/program and times out; scoping to one
    # lot + site returns in seconds).
    lot_site_vids = defaultdict(list)
    for vid in visual_ids:
        origin = origins.get(vid)
        if not origin:
            continue
        lot_site_vids[origin].append(vid)

    vid_data: dict = {}
    for (lot, site), lot_vids in lot_site_vids.items():
        print(f"  [TRACE] find_jobs: type=Class, operation={operation}, "
              f"lotName={lot}, site={site}...")
        try:
            jobs = trace.find_jobs({
                "type": "Class", "operation": operation,
                "lotName": lot, "site": site, "maxResults": 10,
            })
        except Exception as exc:
            print(f"  [TRACE] find_jobs failed for lot {lot}: {exc}")
            continue
        if not jobs:
            print(f"  [TRACE] No CLASS jobs found for lot {lot} at op {operation} "
                  f"(site={site}) — likely outside TRACE retention (~90 days).")
            continue
        print(f"  [TRACE] Found {len(jobs)} CLASS job(s) for lot {lot}")

        try:
            result = trace.get_test_results(
                jobs=jobs, test_instance_names=["HRY"],
                visual_ids=lot_vids, save_to_file=True,
            )
        except Exception as exc:
            print(f"  [TRACE] get_test_results failed for lot {lot}: {exc}")
            continue

        file_path = result.get("filePath") or result.get("file_path")
        if not file_path or not os.path.exists(file_path):
            print(f"  [TRACE] No HRY data returned for lot {lot} "
                  f"({len(lot_vids)} VID(s) requested)")
            continue

        parsed = parse_trace_csv(file_path, lot_vids)
        print(f"  [TRACE] Got HRY data for {len(parsed)}/{len(lot_vids)} VID(s) in lot {lot}")
        vid_data.update(parsed)

    return vid_data


def parse_trace_csv(csv_path: str, visual_ids: list = None) -> dict:
    """Parse a TRACE get_test_results CSV into {vid: {pattern_key: hry_string}} dict.

    The CSV is expected to have columns: VisualId, TestInstanceName, Value (HRY string).
    """
    if not HAS_PANDAS:
        raise ImportError("pandas required for CSV parsing: pip install pandas")

    df = pd.read_csv(csv_path)

    # Normalize column names
    col_map = {}
    for col in df.columns:
        lc = col.lower().strip()
        if "visual" in lc:      col_map[col] = "vid"
        # Live TRACE get_test_results CSV exports use the column name "TestName"
        # (not "TestInstanceName") -- without "testname" here this silently
        # dropped every row's instance name, so no HRY pattern ever matched.
        elif "testname" in lc or "testinstance" in lc or "instance" in lc: col_map[col] = "instance"
        elif "value" in lc or "hrystring" in lc or "rawstr" in lc: col_map[col] = "value"
    df = df.rename(columns=col_map)

    if visual_ids:
        df = df[df["vid"].isin(visual_ids)]

    result = defaultdict(dict)
    for _, row in df.iterrows():
        vid       = str(row.get("vid", ""))
        instance  = str(row.get("instance", ""))
        hry_str   = str(row.get("value", ""))
        if not hry_str or hry_str in ("nan", "None", ""):
            continue
        # Match to our pattern keys
        for key, pattern in HRY_INSTANCE_PATTERNS.items():
            if pattern in instance:
                result[vid][key] = hry_str
                break

    return dict(result)


# ─── DECODING ─────────────────────────────────────────────────────────────────

def decode_hry_string(hry_string: str, hry_map: dict) -> list:
    """Decode a CLASS HRY string using the HSR_HRY_config mapping.

    Returns list of dicts: {index, subblock, state, meaning}
    """
    decoded = []
    for i, char in enumerate(hry_string):
        if i not in hry_map:
            continue
        try:
            state = int(char)
        except ValueError:
            state = -1
        meaning = HRY_STATE_LABELS.get(state, f"unknown({char})")
        decoded.append({
            "index":    i,
            "subblock": hry_map[i]["subblock"],
            "state":    state,
            "meaning":  meaning,
        })
    return decoded


def compare_pre_post(pre_str: str, post_str: str, hry_map: dict) -> list:
    """Compare PRE and POST HRY strings; return all sub-block states.

    Each entry has PRE/POST state and a delta classification:
      - 'stable_pass'  : PRE=0, POST=0
      - 'stable_fail'  : PRE=1, POST=1
      - 'not_tested'   : either = 8
      - 'DEGRADED'     : PRE=0 → POST=1 (new failure post-BI)
      - 'REPAIRED'     : PRE=1 → POST=0 (repair took effect in this session)
      - 'changed'      : other state change
    """
    pre_map  = {d["index"]: d for d in decode_hry_string(pre_str,  hry_map)}
    post_map = {d["index"]: d for d in decode_hry_string(post_str, hry_map)}

    rows = []
    for idx in sorted(set(pre_map) | set(post_map)):
        pre  = pre_map.get(idx,  {"state": -1, "meaning": "missing", "subblock": hry_map.get(idx, {}).get("subblock", "?")})
        post = post_map.get(idx, {"state": -1, "meaning": "missing", "subblock": pre["subblock"]})
        ps, qs = pre["state"], post["state"]
        if ps == 8 or qs == 8:
            delta = "not_tested"
        elif ps == 0 and qs == 0:
            delta = "stable_pass"
        elif ps == 1 and qs == 1:
            delta = "stable_fail"
        elif ps == 0 and qs == 1:
            delta = "DEGRADED"
        elif ps == 1 and qs == 0:
            delta = "REPAIRED"
        else:
            delta = "changed"
        rows.append({
            "hry_index": idx,
            "subblock":  pre["subblock"],
            "pre":       pre["meaning"],
            "post":      post["meaning"],
            "delta":     delta,
        })
    return rows


def analyze_vids(vid_data: dict, hry_map: dict, operation: str,
                 pre_key: str = PRIMARY_PRE, post_key: str = PRIMARY_POST) -> list:
    """Run PRE/POST comparison for all VIDs at one operation.

    Returns flat list of rows: {vid, op, hry_index, subblock, pre, post, delta}
    """
    all_rows = []
    for vid, instances in vid_data.items():
        pre_str  = instances.get(pre_key)
        post_str = instances.get(post_key)
        if not pre_str or not post_str:
            print(f"  [WARN] VID {vid} at op {operation}: "
                  f"{'PRE' if not pre_str else 'POST'} HRY string missing "
                  f"(key={pre_key if not pre_str else post_key})")
            continue
        rows = compare_pre_post(pre_str, post_str, hry_map)
        for row in rows:
            row.update({"vid": vid, "op": operation})
            all_rows.append(row)
    return all_rows


# ─── MULTI-CYCLE ELFE ANALYSIS ────────────────────────────────────────────────

def multi_cycle_summary(all_results: list) -> dict:
    """Summarise degradation across multiple ELFE readout cycles.

    Input: flat list of rows from analyze_vids() across multiple ops.
    Returns: {vid: {subblock: [delta_op1, delta_op2, ...]}}
    """
    summary = defaultdict(lambda: defaultdict(list))
    for row in all_results:
        summary[row["vid"]][row["subblock"]].append({
            "op": row["op"], "delta": row["delta"]
        })
    return dict(summary)


# ─── DISPLAY ──────────────────────────────────────────────────────────────────

def print_table(rows: list, show_stable: bool = False):
    """Print a compact table. By default hides stable_pass rows."""
    filtered = rows if show_stable else [r for r in rows if r["delta"] != "stable_pass"]
    if not filtered:
        print("  (all sub-blocks pass — no degradation detected)")
        return

    # Column widths
    w_vid = max(14, max(len(r["vid"]) for r in filtered))
    w_sub = max(40, max(len(r["subblock"]) for r in filtered))
    hdr = f"{'VID':<{w_vid}} {'Op':<6} {'SubBlock':<{w_sub}} {'PRE':<12} {'POST':<12} {'Delta'}"
    print(hdr)
    print("-" * len(hdr))
    for r in filtered:
        mark = ">>>" if r["delta"] == "DEGRADED" else ("   " if r["delta"] in ("stable_pass","not_tested") else "***")
        print(f"{r['vid']:<{w_vid}} {r['op']:<6} {r['subblock']:<{w_sub}} "
              f"{r['pre']:<12} {r['post']:<12} {mark} {r['delta']}")


def save_csv(rows: list, output_path: str = "class_hry_results.csv"):
    if not HAS_PANDAS:
        print(f"[INFO] pandas not available; skipping CSV save.")
        return
    df = pd.DataFrame(rows)
    df.to_csv(output_path, index=False)
    print(f"\nSaved {len(rows)} rows → {output_path}")


# ─── DEMO / OFFLINE MODE ──────────────────────────────────────────────────────

def demo_from_xml_only(tp_version: str):
    """Print the sub-block map from the HSR_HRY_config XML (no TRACE needed)."""
    xml_path = find_hry_xml(tp_version)
    hry_map  = load_hry_map(xml_path)
    print(f"\nHSR_HRY_config loaded from: {xml_path}")
    print(f"Total Criteria entries: {len(hry_map)}\n")
    print(f"{'Index':<6} {'SubBlock'}")
    print("-" * 60)
    for idx in sorted(hry_map):
        print(f"  {idx:<4} {hry_map[idx]['subblock']}")
    return hry_map


# ─── CLI ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Decode CLASS HRY strings from TRACE CSV into sub-block tables.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__
    )
    parser.add_argument("--vids",  nargs="+", help="Visual IDs to analyze")
    parser.add_argument("--ops",   nargs="+", default=["7874"],
                        help="CLASS operations (default: 7874)")
    parser.add_argument("--tp",    default=None,
                        help="TP version override (default: auto-resolved from AQUA). "
                             "Use when you know the TP or want to bypass AQUA lookup.")
    parser.add_argument("--xml",   default=None,
                        help="Direct path to HSR_HRY_config XML (bypasses share lookup)")
    parser.add_argument("--csv",   help="Pre-fetched TRACE CSV file (skips live TRACE pull)")
    parser.add_argument("--raw-csv", default=None,
                        help="Experiment raw.csv (Visual_ID/Operation/Lot/Facility columns) — "
                             "enables a live TRACE pull with no --csv needed, same as "
                             "sort_hry_decode.py's --raw-csv.")
    parser.add_argument("--trace-url", default=TRACE_MCP_URL,
                        help=f"TRACE MCP HTTP URL (default: {TRACE_MCP_URL})")
    parser.add_argument("--pre",   default=PRIMARY_PRE,
                        help=f"PRE pattern key (default: {PRIMARY_PRE})")
    parser.add_argument("--post",  default=PRIMARY_POST,
                        help=f"POST pattern key (default: {PRIMARY_POST})")
    parser.add_argument("--show-stable", action="store_true",
                        help="Include stable_pass rows in output")
    parser.add_argument("--map-only", action="store_true",
                        help="Print sub-block map from XML and exit (requires --tp or --xml)")
    parser.add_argument("--out",   default="class_hry_results.csv",
                        help="Output CSV path")
    args = parser.parse_args()

    # ── map-only mode: just show the decode table, no data pull ─────────────
    if args.map_only:
        tp = args.tp or "NVLS763B0H02T5GS614"
        xml_path = args.xml or find_hry_xml(tp)
        hry_map = load_hry_map(xml_path)
        print(f"HSR_HRY_config: {xml_path}")
        print(f"Total sub-blocks: {len(hry_map)}\n")
        print(f"{'Index':<6} {'SubBlock'}")
        print("-" * 60)
        for idx in sorted(hry_map):
            print(f"  {idx:<4} {hry_map[idx]['subblock']}")
        return

    if not args.vids:
        parser.error("--vids is required (unless --map-only)")

    # ── TP resolution ────────────────────────────────────────────────────────
    # Per-operation TP map: {op: {vid: tp_name}}
    # If --tp is given, use it for all VIDs and all ops.
    # Otherwise, auto-resolve from AQUA for each op.
    op_vid_tp: dict[str, dict] = {}

    if args.tp:
        # Manual override: same TP for all ops and VIDs
        for op in args.ops:
            op_vid_tp[op] = {v: args.tp for v in args.vids}
        print(f"TP override: {args.tp} (applied to all ops and VIDs)")
    else:
        print("TP not specified — auto-resolving from AQUA...")
        for op in args.ops:
            try:
                resolved = resolve_tp_from_aqua(args.vids, op)
            except RuntimeError as e:
                print(f"\n[ERROR] AQUA resolution failed for op {op}:\n  {e}")
                print("\nFallback: use --tp <TP_NAME> to specify the TP manually.")
                sys.exit(1)

            op_vid_tp[op] = resolved

            # Warn about VIDs with no data at this op
            missing = set(args.vids) - set(resolved)
            for vid in missing:
                print(f"  [WARN] VID {vid} has no CLASS data at op {op} in AQUA — skipped.")

            # Warn about ATOM-disabled TPs
            for vid, tp in resolved.items():
                if tp in ATOM_DISABLED_TPS:
                    print(f"  [WARN] VID {vid} at op {op} used TP {tp} "
                          f"— ATOM module is removed in this TP. "
                          f"No HRY strings will be present (overstress material lot).")

    # ── XML loading (per-TP, cached) ─────────────────────────────────────────
    hry_maps: dict[str, dict] = {}  # {tp_name: hry_map}

    all_tps = {tp for vid_tp in op_vid_tp.values() for tp in vid_tp.values()}
    for tp in all_tps:
        if tp in ATOM_DISABLED_TPS:
            hry_maps[tp] = {}
            continue
        try:
            xml_path = args.xml or find_hry_xml(tp)
            hry_maps[tp] = load_hry_map(xml_path)
            print(f"Loaded HRY map ({len(hry_maps[tp])} sub-blocks) for TP: {tp}")
        except FileNotFoundError as e:
            print(str(e), file=sys.stderr)
            sys.exit(1)

    # ── Data source ──────────────────────────────────────────────────────────
    if args.csv:
        print(f"\nParsing TRACE CSV: {args.csv}")
        vid_data = parse_trace_csv(args.csv, args.vids)
    elif args.raw_csv:
        trace = TraceMCPClient(url=args.trace_url)
        try:
            trace.initialize()
            print(f"[class-hry] Connected to TRACE MCP at {args.trace_url}")
        except Exception as exc:
            print(f"[class-hry] ERROR: Cannot connect to TRACE MCP at {args.trace_url}: {exc}")
            print("  Is the TRACE MCP daemon running? Check: netstat -ano | findstr :9100")
            sys.exit(1)

        vid_data = {}
        for op in args.ops:
            print(f"\n[class-hry] Pulling live TRACE data for op {op}...")
            origins = discover_class_origins(args.raw_csv, args.vids, op)
            if not origins:
                print(f"  [class-hry] No lot/site origins found for op {op} in {args.raw_csv}")
                continue
            op_data = pull_hry_from_trace(args.vids, op, trace, origins)
            for vid, instances in op_data.items():
                vid_data.setdefault(vid, {}).update(instances)
    else:
        print(
            "\n[INFO] No --csv or --raw-csv provided. To pull live CLASS HRY data from TRACE:\n"
            "  1. In a Claude session, invoke: /class-hry-decode\n"
            "  2. Or use the TRACE MCP get_test_results tool directly with:\n"
            "       testInstanceNames=[\"HRY\"]  (substring match)\n"
            "       visualIds=[...]\n"
            "     Save the result CSV and pass with --csv <path>\n"
            "  3. Or pass --raw-csv <experiment raw.csv> for a fully automated live pull\n"
        )
        return

    print(f"Found HRY data for {len(vid_data)} VID(s)\n")

    # ── Analysis ─────────────────────────────────────────────────────────────
    all_rows = []
    for op in args.ops:
        print(f"=== Operation {op} ===")
        for vid in args.vids:
            tp = op_vid_tp.get(op, {}).get(vid)
            if not tp:
                print(f"  [SKIP] {vid}: no TP resolved for op {op}")
                continue
            hry_map = hry_maps.get(tp, {})
            if not hry_map:
                print(f"  [SKIP] {vid}: TP={tp} has no HRY map (ATOM disabled or unknown TP)")
                continue
            unit_data = {vid: vid_data.get(vid, {})}
            rows = analyze_vids(unit_data, hry_map, op,
                                pre_key=args.pre, post_key=args.post)
            all_rows.extend(rows)
        # Print table for this op
        op_rows = [r for r in all_rows if r["op"] == op]
        print_table(op_rows, show_stable=args.show_stable)
        print()

    if all_rows and args.out:
        save_csv(all_rows, args.out)

    # ── Multi-cycle degradation summary ──────────────────────────────────────
    if len(args.ops) > 1 and all_rows:
        summary = multi_cycle_summary(all_rows)
        degraded = {
            vid: {sub: cycles for sub, cycles in sub_data.items()
                  if any(c["delta"] == "DEGRADED" for c in cycles)}
            for vid, sub_data in summary.items()
        }
        degraded = {v: s for v, s in degraded.items() if s}
        if degraded:
            print("\n=== Degradation Trajectory (DEGRADED sub-blocks across cycles) ===")
            for vid, subs in degraded.items():
                print(f"\nVID: {vid}")
                for sub, cycles in subs.items():
                    states = " → ".join(f"op{c['op']}:{c['delta']}" for c in cycles)
                    print(f"  {sub}: {states}")
        else:
            print("\nNo DEGRADED sub-blocks detected across any cycle.")


if __name__ == "__main__":
    main()
