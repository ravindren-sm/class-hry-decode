---
name: class-hry-decode
description: Decode CLASS TP HRY strings for NVL packages using PrimeArrayHryTestMethod output from TRACE. Produces per-sub-block PRE/POST comparison tables showing which ATOM L2 repair elements degraded post-BI stress. Use when analyzing CLASS ARR HRY data, comparing HRY across ELFE cycles, or building SORT+CLASS combined repair state views. Complements brita-workflow (which handles SORT HRY).
---

# CLASS HRY Decode Skill

## Overview

NVL CLASS TPs (e.g., T5GS614, T6GS616) run `PrimeArrayHryTestMethod` (test class:
`XSA_ATOM_HRY_*`, `LSA_ATOM_HRY_*`) during each BEGINCPUNOM phase. These test instances
capture CTV data from the `CPU_TDO` pin and decode it into HRY strings using an
`HSR_HRY_config` XML that maps each bit position to a named array sub-block.

The sub-block names (e.g., `ARR_ATOM_CXX.L2_C6S_SCBD_0_0_0_0`) are identical to those
in the SORT BRITA indicator XML (`brita_type2_Indicator_ARR_ATOM.xml`), enabling
SORT + CLASS joint analysis.

**Key distinction from SORT HRY:**

* SORT HRY: bit = 1 → sub-block was failing and needs/has repair (fused at SORT)
* CLASS HRY: bit = 1 → sub-block is STILL failing even after SORT repair was applied
* CLASS HRY = 8 → sub-block not tested (bypass condition met for this die config)
* CLASS PRE vs POST: captured before and after CLASS repair operations within one session

---

## Data Sources

### Where CLASS HRY lives

| Source | Content | Access |
|--------|---------|--------|
| TRACE | CLASS job results including HRY test instance ITUFF tokens | `find_jobs` + `get_test_results` via TRACE MCP |
| AQUA MIDAS | Same data as `mip_arry_hry` or similar token columns | `aqua_rest_query` |

**TRACE coverage note:** CLASS ops 7874/7875 (NVL ELFE qual) ARE in TRACE AMR as job
type "Class". Unlike SORT HRY for NVL compute tile (which is in STT XEUS only and
NOT in TRACE AMR), CLASS HRY is fully accessible via TRACE.

### HSR_HRY_config XML (decode mapping)

The CTV-to-HRY bit mapping is defined per TP version at:

```
\\gar.corp.intel.com\ec\proj\mdl\pg\intel\tpvalidation\hdmxprogs\nvl\
  {TP_VERSION}\Modules\ARR\ARR_ATOM_CXX\InputFiles\816\B0\
  arr_cdie_x_pbist_atom_direct_all_vatom_hry_all_f1_tito_class_list.xml
```

Default paths by TP:

| TP | Silicon | Path suffix |
|----|---------|-------------|
| T5GS614 | B0 | `InputFiles/816/B0/` |
| T6GS616 | B0 | `InputFiles/816/B0/` (ATOM removed from module) |
| V0KCX18 | B0 | `InputFiles/816/B0/` |

Schema: `HSR_HRY_config` (namespace: `GEN_HSR_HRY.xsd`)

```xml
<Criteria
  hry_index="0"           <!-- position in output HRY string -->
  pin="CPU_TDO"           <!-- CTV capture pin -->
  ctv_index_range="2-2"   <!-- which CTV bits to read -->
  condition="CPU_TDO,0-1,00"  <!-- bypass condition: if bits 0-1 = 00, output bypass value -->
  hry_output_on_condition_fail="8"  <!-- bypass = 8 (not tested) -->
  bypass_global="ARR_ATOM_CXX.L2_C6S_SCBD_0_0_0_0"  <!-- sub-block identifier -->
/>
```

The `bypass_global` names match SORT BRITA sub-block identifiers exactly.

---

## TP Auto-Resolution from AQUA

The script automatically queries AQUA DeviceTracking to resolve which TP version
ran on each VID at the given operation. No `--tp` flag needed:

```bash
# TP auto-resolved from AQUA — just provide VIDs and ops
python class_hry_decode.py --vids D6J47Q4600834 --ops 7874 7875
```

The resolution uses `call_aqua_rest_api.py` (the existing working AQUA client)
via direct import. It:

1. Builds a FilterSet DSL with `@ Domain : PostAssembly`, VisualId + Operation filters
2. Calls `ExecuteMiniQuery(user_id, cfg, "", "DeviceTracking")`
3. Polls until Completed, downloads result, parses `Test_Program_Name` column
4. Returns `{vid: most_common_tp_name}` — handles multi-SSID rows by majority vote

**Manual override** (use when AQUA is slow or you know the TP):

```bash
python class_hry_decode.py --vids D6J47Q4600834 --ops 7874 --tp NVLS763B0H02T5GS614
```

**New silicon revision handling**: If the resolved TP has no `HSR_HRY_config` XML
at the expected share path, the script prints exact instructions for the one-time
registration and exits with a non-zero code.

**ATOM-disabled TPs**: If the resolved TP is in `ATOM_DISABLED_TPS`
(e.g., T6GS616 for bad-ATOM lots), the script warns and skips HRY decode for
those VIDs — no HRY strings exist in TRACE for those insertions by design.

## Workflow

### Step 1 — Pull CLASS HRY from TRACE

```python
# Find CLASS jobs for the operation
jobs = find_jobs(filter={
    "type": "Class",
    "operation": "7874",          # or 7875, 6248, etc.
    "testProgramName": "NVLS763"  # optional prefix filter
})

# Pull HRY test instance results
results = get_test_results(
    jobs=jobs,
    testInstanceNames=["HRY"],    # substring match — catches XSA_ATOM_HRY_*, LSA_ATOM_HRY_*
    visualIds=["D6J47Q4600834"],  # optional: filter to specific units
    saveToFile=True
)
```

**HRY test instance naming in CLASS TP (T5GS614):**

| Pattern | Type | Phase | Voltage | Notes |
|---------|------|-------|---------|-------|
| `XSA_ATOM_HRY_E_BEGINCPUNOM_TITO_VCCIA_MIN_X_PRE` | XSA | PRE | MIN | Cross-die capture before repair |
| `XSA_ATOM_HRY_E_BEGINCPUNOM_TITO_VCCIA_MIN_X_POST` | XSA | POST | MIN | After repair ops |
| `XSA_ATOM_HRY_E_BEGINCPUNOM_TITO_VCCIA_MAX_X_PRE` | XSA | PRE | MAX | Max voltage corner |
| `XSA_ATOM_HRY_E_BEGINCPUNOM_TITO_VCCIA_MAX_X_POST` | XSA | POST | MAX | After repair at MAX |
| `LSA_ATOM_HRY_E_BEGINCPUNOM_TITO_X_MIN_LFM_POST` | LSA | POST | MIN | Last Stage Array LFM |
| `LSA_ATOM_HRY_E_BEGINCPUNOM_TITO_X_NOM_X_MPORT_POST` | LSA | POST | NOM | Multi-port |
| `LSA_ATOM_HRY_E_BEGINCPUNOM_TITO_X_MAX_LFM_POST` | LSA | POST | MAX | Last Stage Array MAX |

**Recommended primary pair for ELFE degradation tracking:**

* PRE: `XSA_ATOM_HRY_E_BEGINCPUNOM_TITO_VCCIA_NOM_X_PRE` (or MIN/MAX variant)
* POST: `XSA_ATOM_HRY_E_BEGINCPUNOM_TITO_VCCIA_NOM_X_POST`

### Step 2 — Parse HSR_HRY_config XML

```python
import xml.etree.ElementTree as ET

def load_class_hry_map(xml_path):
    """Parse HSR_HRY_config XML into {hry_index: subblock_name} dict."""
    tree = ET.parse(xml_path)
    root = tree.getroot()
    mapping = {}
    for criteria in root.findall('.//Criteria'):
        idx = int(criteria.get('hry_index'))
        subblock = criteria.get('bypass_global', '')
        ctv_range = criteria.get('ctv_index_range', '')
        bypass_val = criteria.get('hry_output_on_condition_fail', '8')
        mapping[idx] = {
            'subblock': subblock,
            'ctv_range': ctv_range,
            'bypass_value': bypass_val
        }
    return mapping
```

### Step 3 — Decode HRY string

```python
def decode_class_hry(hry_string, hry_map):
    """Decode a CLASS HRY string using the HSR_HRY_config mapping.
    
    Returns list of dicts: {index, subblock, state, meaning}
    State values: 0=pass, 1=fail, 8=not_tested/bypass
    """
    results = []
    for i, char in enumerate(hry_string):
        if i in hry_map:
            state = int(char)
            meaning = {0: 'pass', 1: 'FAIL', 8: 'not_tested'}.get(state, f'unknown({char})')
            results.append({
                'index': i,
                'subblock': hry_map[i]['subblock'],
                'state': state,
                'meaning': meaning
            })
    return results
```

### Step 4 — PRE/POST comparison

```python
def compare_pre_post(pre_string, post_string, hry_map):
    """Compare PRE and POST HRY strings, return degraded sub-blocks.
    
    A sub-block is 'degraded' if PRE=pass(0) but POST=fail(1).
    A sub-block 'improved' if PRE=fail(1) but POST=pass(0) (repair took effect).
    """
    pre_decoded = decode_class_hry(pre_string, hry_map)
    post_decoded = decode_class_hry(post_string, hry_map)
    
    deltas = []
    for pre, post in zip(pre_decoded, post_decoded):
        if pre['state'] != post['state']:
            deltas.append({
                'index': pre['index'],
                'subblock': pre['subblock'],
                'pre': pre['meaning'],
                'post': post['meaning'],
                'delta': 'DEGRADED' if pre['state'] == 0 and post['state'] == 1
                         else 'REPAIRED' if pre['state'] == 1 and post['state'] == 0
                         else 'CHANGED'
            })
    return deltas
```

### Step 5 — Multi-cycle ELFE analysis

For ELFE experiments, call the above for each CLASS operation (readout cycle) and
stack results to show degradation trajectory per sub-block:

```python
# Example: VID at ops 7874 (cycle 1) and 7875 (cycle 2)
for op in ['7874', '7875']:
    hry_data = pull_hry_from_trace(vid, op)
    deltas = compare_pre_post(hry_data['pre'], hry_data['post'], hry_map)
    # Record: VID | Op | SubBlock | Delta
```

---

## Full End-to-End Script

Save to: `C:\Users\ravindre\OneDrive - Intel Corporation\Product QRE and CQN\AI projects\Test programs\class_hry_decode.py`

Usage:

```bash
python class_hry_decode.py --vids D6J47Q4600834 --ops 7874 7875 --tp T5GS614
```

See `class_hry_decode.py` for full implementation.

---

## Relationship to BRITA (Sort HRY)

| Dimension | BRITA (Sort) | This skill (Class) |
|-----------|-------------|-------------------|
| XML schema | `brita_type2_Indicator_*.xml` — `<HRYItem token=... bitloc=...>` | `HSR_HRY_config` — `<Criteria hry_index=... bypass_global=...>` |
| Sub-block names | `ARR_ATOM_CXX.L2_C6S_SCBD_0_0_0_0` | **Identical** |
| Data source | XEUS/SDS via BRITA+.exe | TRACE `get_test_results` |
| Bit=1 meaning | Needs/has repair | Failing after repair |
| Bit=8 meaning | N/A | Not tested (bypass condition) |
| PRE/POST | N/A (single snapshot) | PRE = before repair, POST = after |

**Joint analysis:** JOIN on `bypass_global` sub-block name to see:

* SORT HRY bit=1 (hard repair fused) + CLASS PRE bit=1 → repair failed at package level
* SORT HRY bit=1 + CLASS PRE bit=0 → repair held through assembly
* SORT HRY bit=0 + CLASS PRE bit=1 → new failure at CLASS not present at SORT (degradation)

---

## Known Limitations

1. **T6GS616**: `ARR_ATOM_CXX` is removed from SubTestPlan for bad-ATOM lots. No HRY
   instances run. All HRY tokens are NULL for T6GS616 insertions (e.g., lot P619004M).
   Use AQUA DeviceTracking to confirm which TP ran before attempting HRY pull.

2. **HSR_HRY_config path is TP-version-specific**: If the TP version changes and the
   InputFiles XML changes, the bit-to-subblock mapping may shift. Always confirm the
   XML path matches the TP version that produced the HRY data.

3. **Multiple HRY instances per phase**: There are ~8 distinct HRY test instances per
   ARR module. XSA (cross-sectional) and LSA (last-stage array) cover different
   array structures. Use XSA_NOM for primary tracking; use LSA variants for L2 State
   sub-array analysis.

4. **48-core ATOM config (S16C)**: Uses a different XML (`InputFiles/48/T0/`). Confirm
   BOMGROUP before selecting the XML path.
