#!/usr/bin/env python3
"""Bounded chemistry / molecular acquisition with per-source provenance and validation.

Why this exists: the physics tranche only reached *materials* chemistry
(Materials Project structures, IAEA isotope tables). Real molecular chemistry
(PubChem) was listed in the catalog but never had a collector, and NOMAD plus the
NIST Atomic Spectra Database kept failing. This script closes those three gaps and
records, for every file, the source URL, licence, citation and SHA-256.

It is an incremental, bounded collector - not a mirror of any archive.
Every source is isolated: one failure never erases another source's data.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import time
import urllib.parse
import urllib.request
from pathlib import Path

import requests

ROOT = Path(os.environ.get("VISUAL_CHEM_RAW_DIR", "chemistry-raw-data/source-collections")).resolve()
MAX_FILE = int(os.environ.get("VISUAL_CHEM_MAX_FILE_BYTES", str(128 * 1024 * 1024)))
MAX_TOTAL = int(os.environ.get("VISUAL_CHEM_MAX_TOTAL_BYTES", str(512 * 1024 * 1024)))
MAX_COMPOUNDS = int(os.environ.get("VISUAL_CHEM_MAX_COMPOUNDS", "60"))
TOTAL = 0
UA = "VISUAL-Chemistry-Knowledge-Base/1.0 (research data acquisition; contact via repository)"

PUBCHEM = "https://pubchem.ncbi.nlm.nih.gov/rest/pug"

# A small, documented, reproducible set of CIDs (PubChem Compound IDs).
# Chosen to span water/organic/inorganic/drug/biomolecule classes so the sample
# is representative rather than whatever happens to sort first.
CID_BATCH = [
    962,    # water
    2244,   # aspirin
    2519,   # caffeine
    5793,   # glucose
    241,    # benzene
    702,    # ethanol
    297,    # methane
    222,    # ammonia
    1118,   # sulfuric acid
    5234,   # sodium chloride
    1983,   # paracetamol (acetaminophen)
    3672,   # ibuprofen
    5904,   # penicillin G
    6322,   # stearic acid
    5988,   # sucrose
    1176,   # urea
    96283,  # cholesterol
    5951,   # serine
    750,    # glycine
    1049,   # pyridine
    176,    # acetic acid
    784,    # hydrogen peroxide
    313,    # hydroxide
    24261,  # titanium dioxide
    5359268,# carbon dioxide
    123591, # calcium carbonate
    5280343,# quercetin
    445154, # resveratrol
    54670067,# ascorbic acid
    5280795,# cholecalciferol (vitamin D3)
]


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def save_bytes(topic: str, name: str, url: str, payload: bytes, *, license_text: str,
               citation: str, source_type: str, validation: dict | None = None) -> dict:
    global TOTAL
    if not payload:
        raise ValueError("empty response")
    if len(payload) > MAX_FILE:
        raise ValueError(f"file exceeds per-file budget ({len(payload)} > {MAX_FILE})")
    if TOTAL + len(payload) > MAX_TOTAL:
        raise ValueError("collection total byte budget reached")
    folder = ROOT / topic
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(payload)
    TOTAL += len(payload)
    return {
        "path": path.relative_to(ROOT).as_posix(),
        "url": url,
        "bytes": len(payload),
        "sha256": digest(path),
        "format": path.suffix.lstrip(".").lower() or "binary",
        "license": license_text,
        "citation": citation,
        "source_type": source_type,
        "validation": validation or {},
    }


def get_bytes(url: str, *, timeout=90, headers=None, tries=3) -> bytes:
    """GET with bounded retry/backoff. PubChem and NIST both rate-limit and 5xx."""
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as response:
                if response.status != 200:
                    raise RuntimeError(f"HTTP {response.status}")
                data = response.read(MAX_FILE + 1)
            if len(data) > MAX_FILE:
                raise RuntimeError("response exceeds per-file safety ceiling")
            if not data:
                raise RuntimeError("empty response body")
            return data
        except Exception as exc:  # noqa: BLE001 - we want the real cause surfaced
            last = exc
            if attempt < tries - 1:
                time.sleep(2 ** attempt * 2)
    raise RuntimeError(str(last)[:600])


def validate_json(payload: bytes) -> dict:
    data = json.loads(payload.decode("utf-8", errors="strict"))
    if not isinstance(data, (dict, list)):
        raise RuntimeError("JSON root is neither object nor array")
    return {"json_parse": "ok", "root": type(data).__name__,
            "top_keys": list(data)[:12] if isinstance(data, dict) else None,
            "records": len(data) if isinstance(data, list) else None}


def validate_csv(payload: bytes) -> dict:
    text = payload.decode("utf-8-sig", errors="strict")
    rows = list(csv.reader(io.StringIO(text), strict=True))
    useful = [r for r in rows if any(c.strip() for c in r)]
    if not useful:
        raise RuntimeError("CSV has no non-empty rows")
    return {"utf8": True, "csv_parse": "ok", "rows_including_header": len(useful),
            "columns_header": len(useful[0])}


# --------------------------------------------------------------------------- #
# PubChem - real molecular records
# --------------------------------------------------------------------------- #
def collect_pubchem_periodic_table():
    url = f"{PUBCHEM}/periodictable/JSON"
    payload = get_bytes(url)
    v = validate_json(payload)
    return [save_bytes(
        "pubchem", "periodic_table.json", url, payload,
        license_text="PubChem data is free to use; NCBI/PubChem attribution required",
        citation="PubChem Periodic Table (NCBI/NLM), retrieved via PUG REST",
        source_type="element reference table",
        validation=v,
    )], v


def collect_pubchem_compounds():
    """Batch property lookup for a documented CID set, then a full record each."""
    cids = ",".join(str(c) for c in CID_BATCH[:MAX_COMPOUNDS])
    props = ("MolecularFormula,MolecularWeight,CanonicalSMILES,IsomericSMILES,InChIKey,"
             "XLogP,HBondDonorCount,HBondAcceptorCount,TPSA,Charge")
    url = f"{PUBCHEM}/compound/cid/{cids}/property/{props}/JSON"
    payload = get_bytes(url, timeout=120)
    v = validate_json(payload)
    table = json.loads(payload.decode("utf-8"))
    records = (table.get("PropertyTable") or {}).get("Properties") or []
    if not records:
        raise RuntimeError("PubChem returned no compound property records")
    if len(records) < max(5, len(CID_BATCH[:MAX_COMPOUNDS]) // 2):
        raise RuntimeError(f"too few compound records: {len(records)}")
    files = [save_bytes(
        "pubchem", "compound_properties_batch.json", url, payload,
        license_text="PubChem data is free to use; NCBI/PubChem attribution required",
        citation=f"PubChem PUG REST compound properties for {len(records)} CIDs",
        source_type="molecular property records",
        validation={**v, "compound_records": len(records)},
    )]

    # Full compound records (heavier) for a bounded subset - structure, names,
    # computed descriptors and safety sections all live here.
    for cid in CID_BATCH[:10]:
        curl = f"{PUBCHEM}/compound/cid/{cid}/JSON"
        try:
            cpayload = get_bytes(curl, timeout=90)
            cv = validate_json(cpayload)
            files.append(save_bytes(
                "pubchem/full-records", f"cid_{cid}.json", curl, cpayload,
                license_text="PubChem data is free to use; NCBI/PubChem attribution required",
                citation=f"PubChem full compound record CID {cid}",
                source_type="molecular full record",
                validation=cv,
            ))
        except Exception as exc:  # noqa: BLE001 - one CID must not kill the batch
            print(json.dumps({"skip": f"pubchem cid {cid}", "error": str(exc)[:200]}), flush=True)

    return files, {**v, "compound_records": len(records), "full_records": len(files) - 1}


# --------------------------------------------------------------------------- #
# NOMAD - retry the endpoint that was 502-ing
# --------------------------------------------------------------------------- #
def collect_nomad():
    """Ti-O computational materials archives. The 502 was a gateway timeout, so we
    retry with backoff and, failing that, fall back to the public entry *metadata*
    route which is much lighter than the archive download."""
    url = "https://nomad-lab.eu/prod/v1/api/v1/entries/archive/download/query"
    body = {
        "query": {"results.material.elements": {"all": ["Ti", "O"]}},
        "pagination": {"page_size": 3},
        "required": {"results": {"material": "*", "method": "*"}},
    }
    last = None
    for attempt in range(3):
        try:
            r = requests.post(url, json=body, headers={"User-Agent": UA}, timeout=240)
            r.raise_for_status()
            payload = r.content
            if not payload:
                raise RuntimeError("empty NOMAD archive response")
            v = {"bytes_received": len(payload), "content_type": r.headers.get("content-type", "")}
            return [save_bytes(
                "nomad", "tio2_processed_archives_sample.zip", url, payload,
                license_text="NOMAD entry/dataset-specific license; inspect included manifest and each entry's terms",
                citation="NOMAD Repository, public Ti-O computational materials entries; query preserved in manifest",
                source_type="processed first-principles computational materials archives",
                validation=v,
            )], v
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(5 * (attempt + 1))

    # Fallback: metadata search (light, still real records with provenance)
    meta_url = "https://nomad-lab.eu/prod/v1/api/v1/entries/query"
    meta_body = {
        "query": {"results.material.elements": {"all": ["Ti", "O"]}},
        "pagination": {"page_size": 20},
        "required": {"include": ["entry_id", "results.material.chemical_formula_reduced",
                                 "results.method.simulation.program_name", "upload_id"]},
    }
    r = requests.post(meta_url, json=meta_body, headers={"User-Agent": UA}, timeout=180)
    r.raise_for_status()
    payload = r.content
    v = validate_json(payload)
    return [save_bytes(
        "nomad", "tio2_entry_metadata.json", meta_url, payload,
        license_text="NOMAD metadata terms; entry-level license varies - inspect per entry",
        citation="NOMAD Repository entry metadata query, Ti-O system",
        source_type="computational materials entry metadata",
        validation={**v, "archive_error": str(last)[:300]},
    )], {**v, "fallback": "archive download failed; metadata route used"}


# --------------------------------------------------------------------------- #
# NIST Atomic Spectra Database - was HTTP 500
# --------------------------------------------------------------------------- #
def collect_nist_asd():
    """NIST ASD line data for hydrogen + iron. The old request 500-ed; we now send
    the full documented parameter set and retry, and validate that real spectral
    lines came back rather than an HTML error page."""
    params = {
        "spectra": "H I,Fe I",
        "units": "1",
        "format": "2",          # 2 = ASCII table
        "line_out": "0",
        "en_unit": "0",
        "output": "0",
        "bibrefs": "1",
        "page_size": "15",
        "show_obs_wl": "1",
        "show_calc_wl": "1",
        "unc_out": "1",
        "order_out": "0",
        "max_low_enrg": "",
        "max_upp_enrg": "",
        "tsb_value": "0",
        "min_str": "",
        "A_out": "1",
        "intens_out": "on",
        "max_str": "",
        "allowed_out": "1",
        "forbid_out": "1",
        "min_accur": "",
        "min_intens": "",
        "conf_out": "on",
        "term_out": "on",
        "enrg_out": "on",
        "J_out": "on",
    }
    url = "https://physics.nist.gov/cgi-bin/ASD/lines1.pl?" + urllib.parse.urlencode(params)
    last = None
    for attempt in range(3):
        try:
            payload = get_bytes(url, timeout=120, tries=1,
                                headers={"Accept": "text/plain,*/*"})
            head = payload[:400].decode("utf-8", errors="replace").lower()
            if "<html" in head and "error" in head:
                raise RuntimeError("NIST ASD returned an HTML error page")
            v = validate_csv(payload)
            if v["rows_including_header"] < 3:
                raise RuntimeError(f"only {v['rows_including_header']} rows returned")
            return [save_bytes(
                "nist-asd", "atomic_spectra_H_Fe.txt", url, payload,
                license_text="NIST data reuse terms apply; retain NIST attribution and citation",
                citation="NIST Atomic Spectra Database, H I and Fe I lines",
                source_type="atomic spectral line table",
                validation=v,
            )], v
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(4 * (attempt + 1))
    raise RuntimeError(f"NIST ASD still failing after 3 tries: {last}")


# --------------------------------------------------------------------------- #
# Materials Project via OPTIMADE - extend beyond the single Si sample
# --------------------------------------------------------------------------- #
def collect_optimade(element: str):
    base = "https://optimade.materialsproject.org/v1/structures"
    query = urllib.parse.urlencode({
        "filter": f'chemical_formula_reduced CONTAINS "{element}"',
        "page_limit": "20",
        "response_fields": ("chemical_formula_reduced,lattice_vectors,cartesian_site_positions,"
                            "nsites,elements,nelements,space_group_symbol_hermann_mauguin,"
                            "_mp_stability,last_modified"),
    })
    url = f"{base}?{query}"
    payload = get_bytes(url, timeout=120)
    data = json.loads(payload.decode("utf-8"))
    records = data.get("data") or []
    if not records:
        raise RuntimeError(f"OPTIMADE returned no structures for {element}")
    v = {"json_parse": "ok", "records": len(records), "element": element}
    return [save_bytes(
        f"materials-project/{element.lower()}", f"optimade_{element.lower()}_structures.json", url, payload,
        license_text="Materials Project OPTIMADE data license/citation: CC BY 4.0 per provider listing; verify current record metadata",
        citation=f"Materials Project, OPTIMADE structures API, {element}-containing structures",
        source_type="computed materials crystal structures",
        validation=v,
    )], v


def attempt(results: list, topic: str, source: str, fn) -> None:
    started = time.time()
    try:
        files, details = fn()
        results.append({
            "topic": topic, "source": source,
            "status": "downloaded" if files else "metadata_only",
            "files": files, "details": details,
            "elapsed_seconds": round(time.time() - started, 2),
        })
        print(json.dumps({"topic": topic, "source": source, "status": results[-1]["status"],
                          "files": len(files), "details": details}, ensure_ascii=False), flush=True)
    except Exception as exc:  # noqa: BLE001
        results.append({"topic": topic, "source": source, "status": "failed_or_blocked",
                        "files": [], "error": str(exc)[:1200],
                        "elapsed_seconds": round(time.time() - started, 2)})
        print(json.dumps({"topic": topic, "source": source, "status": "failed_or_blocked",
                          "error": str(exc)[:400]}, ensure_ascii=False), flush=True)


def main() -> int:
    ROOT.mkdir(parents=True, exist_ok=True)
    results: list = []
    tasks = [
        ("molecular_chemistry", "PubChem periodic table", collect_pubchem_periodic_table),
        ("molecular_chemistry", "PubChem compound records", collect_pubchem_compounds),
        ("condensed_matter", "NOMAD public processed archives (retry)", collect_nomad),
        ("atomic_physics", "NIST Atomic Spectra Database (retry)", collect_nist_asd),
        ("condensed_matter", "Materials Project OPTIMADE - Al", lambda: collect_optimade("Al")),
        ("condensed_matter", "Materials Project OPTIMADE - Fe", lambda: collect_optimade("Fe")),
        ("condensed_matter", "Materials Project OPTIMADE - Ti", lambda: collect_optimade("Ti")),
    ]
    for topic, source, fn in tasks:
        attempt(results, topic, source, fn)

    ok = [r for r in results if r["status"] != "failed_or_blocked"]
    failed = [r for r in results if r["status"] == "failed_or_blocked"]
    manifest = {
        "schema_version": 1,
        "collection": "VISUAL Chemistry / Molecular Knowledge Base multi-source tranche",
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "sources": results,
        "summary": {
            "sources_attempted": len(results),
            "sources_ok": len(ok),
            "sources_failed": len(failed),
            "files": sum(len(r.get("files") or []) for r in results),
            "total_bytes": TOTAL,
        },
        "budgets": {"max_file_bytes": MAX_FILE, "max_total_bytes": MAX_TOTAL,
                    "max_compounds": MAX_COMPOUNDS},
        "note": ("Bounded incremental collection with per-file provenance. Not a full mirror of any "
                 "archive. Bulk flags stay disabled pending item-level rights checks."),
    }
    (ROOT / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
    print(json.dumps(manifest["summary"], ensure_ascii=False), flush=True)

    # A run where every source failed is a failure, not a quiet success.
    if not ok:
        print("ERROR: every chemistry source failed", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
