#!/usr/bin/env python3
"""Original deep-learning DATA (not papers, not search metadata).

The first DL tranche collected dataset *records* and arXiv *papers*. That is
catalogue metadata, not data. This collector downloads the real thing: the actual
parquet / CSV / JSONL rows, with the licence, DOI and a SHA-256 for every file,
plus a parsed row count and a sample so the content can be eyeballed.

Sources (all public, all key-free):
  * Hugging Face Hub  - real data files from a curated dataset list
  * Zenodo            - real research dataset files, with DOI
  * data.gov.in       - Indian government open data (opt-in, needs a free API key)

Every file is bounded, validated by parsing it, and the run fails if no real
rows come back. No tokenizer or training happens here.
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
import zipfile
from pathlib import Path

ROOT = Path(os.environ.get("VISUAL_ORIG_RAW_DIR", "deep-learning-raw-data/original-data")).resolve()
MAX_PER_FILE = int(os.environ.get("VISUAL_ORIG_MAX_FILE_BYTES", str(8 * 1024 * 1024)))
MAX_TOTAL = int(os.environ.get("VISUAL_ORIG_MAX_TOTAL_BYTES", str(200 * 1024 * 1024)))
MAX_FILES_PER_SOURCE = int(os.environ.get("VISUAL_ORIG_MAX_FILES_PER_SOURCE", "2"))
ZENODO_RECORDS = int(os.environ.get("VISUAL_ORIG_ZENODO_RECORDS", "6"))
DATA_GOV_KEY = os.environ.get("DATA_GOV_IN_API_KEY", "").strip()
TOTAL = 0
UA = "VISUAL-Original-Data/1.0 (research data acquisition; contact via repository)"

# Curated on purpose: emotion (ties into the bhaav work), instruction tuning,
# reasoning, code, classification, summarisation. Each entry names its licence so
# the provenance is honest rather than assumed.
HF_TARGETS = [
    ("go_emotions", "google-research-datasets/go_emotions", "CC-BY-4.0",
     "multi-label emotion corpus - 28 emotion labels, directly useful for bhaav"),
    ("dair_emotion", "dair-ai/emotion", "MIT / see card",
     "6-class emotion corpus (sadness, joy, love, anger, fear, surprise)"),
    ("poem_sentiment", "google-research-datasets/poem_sentiment", "CC-BY-4.0",
     "sentiment/emotion in poetry - long-form emotional language"),
    ("gsm8k", "openai/gsm8k", "MIT", "grade-school maths reasoning chains"),
    ("dolly_15k", "databricks/databricks-dolly-15k", "CC-BY-SA-3.0",
     "human-written instruction/response pairs"),
    ("alpaca", "tatsu-lab/alpaca", "CC-BY-NC-4.0 (non-commercial)", "instruction tuning"),
    ("squad", "rajpurkar/squad", "CC-BY-SA-4.0", "extractive QA over Wikipedia"),
    ("ag_news", "fancyzhx/ag_news", "see card", "4-class news topic classification"),
    ("sst2", "stanfordnlp/sst2", "see card", "binary sentiment, GLUE benchmark"),
    ("wikitext", "Salesforce/wikitext", "CC-BY-SA-3.0", "language-modelling text"),
    ("xsum", "EdinburghNLP/xsum", "MIT", "abstractive summarisation"),
    ("mbpp", "google-research-datasets/mbpp", "CC-BY-4.0", "Python code generation"),
]

DATA_EXT = {".parquet", ".csv", ".jsonl", ".json", ".tsv"}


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
    if len(payload) > MAX_PER_FILE:
        raise ValueError(f"file exceeds per-file budget ({len(payload)} > {MAX_PER_FILE})")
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


def get_bytes(url: str, *, timeout=120, headers=None, tries=3, cap=None) -> bytes:
    limit = cap or MAX_PER_FILE
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as response:
                if response.status != 200:
                    raise RuntimeError(f"HTTP {response.status}")
                data = response.read(limit + 1)
            if len(data) > limit:
                raise RuntimeError(f"response exceeds cap ({len(data)} > {limit})")
            if not data:
                raise RuntimeError("empty response body")
            return data
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < tries - 1:
                time.sleep(2 ** attempt * 2)
    raise RuntimeError(str(last)[:600])


def parse_table(payload: bytes, suffix: str) -> dict:
    """Parse the real file and report rows, columns and a sample row.

    A file that cannot be parsed is rejected - a truncated or HTML error body must
    never be counted as data.
    """
    suffix = suffix.lower()
    if suffix == ".parquet":
        import pandas as pd
        df = pd.read_parquet(io.BytesIO(payload))
        if df.empty:
            raise RuntimeError("parquet has no rows")
        sample = {str(k): str(v)[:120] for k, v in df.iloc[0].items()}
        return {"parse": "ok", "rows": int(len(df)), "columns": [str(c) for c in df.columns][:30],
                "sample_row": sample}
    if suffix in (".csv", ".tsv"):
        text = payload.decode("utf-8-sig", errors="strict")
        delim = "\t" if suffix == ".tsv" else ","
        rows = list(csv.reader(io.StringIO(text), delimiter=delim, strict=True))
        useful = [r for r in rows if any(c.strip() for c in r)]
        if len(useful) < 2:
            raise RuntimeError(f"table has only {len(useful)} non-empty rows")
        header, first = useful[0], useful[1]
        return {"parse": "ok", "rows": len(useful) - 1, "columns": header[:30],
                "sample_row": dict(zip(header[:10], first[:10]))}
    if suffix in (".jsonl",):
        lines = [ln for ln in payload.decode("utf-8", errors="strict").splitlines() if ln.strip()]
        if not lines:
            raise RuntimeError("jsonl has no lines")
        first = json.loads(lines[0])
        return {"parse": "ok", "records": len(lines), "sample_keys": list(first)[:20],
                "sample_record": {k: str(v)[:100] for k, v in list(first.items())[:6]}}
    if suffix == ".json":
        data = json.loads(payload.decode("utf-8", errors="strict"))
        if isinstance(data, list):
            return {"parse": "ok", "records": len(data),
                    "sample_record": {k: str(v)[:100] for k, v in list(data[0].items())[:6]}
                    if data and isinstance(data[0], dict) else None}
        return {"parse": "ok", "top_keys": list(data)[:20]}
    raise RuntimeError(f"unsupported format: {suffix}")


def zip_member_names(payload: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(payload)) as z:
        bad = z.testzip()
        if bad:
            raise RuntimeError(f"ZIP CRC failure: {bad}")
        names = z.namelist()
        for n in names:
            p = Path(n)
            if p.is_absolute() or ".." in p.parts:
                raise RuntimeError(f"unsafe ZIP member: {n}")
        return {"zip_crc": "ok", "members": len(names), "sample_members": names[:10]}


# --------------------------------------------------------------------------- #
# Hugging Face - real data rows
# --------------------------------------------------------------------------- #
def collect_hf_original():
    files = []
    per_source = []
    for label, dsid, lic, why in HF_TARGETS:
        try:
            tree_url = f"https://huggingface.co/api/datasets/{dsid}/tree/main?recursive=true"
            tree = json.loads(get_bytes(tree_url, timeout=90, cap=32 * 1024 * 1024).decode("utf-8"))
            candidates = [t for t in tree
                          if t.get("type") == "file"
                          and Path(t["path"]).suffix.lower() in DATA_EXT
                          and 0 < (t.get("size") or 0) <= MAX_PER_FILE]
            if not candidates:
                per_source.append({"dataset": dsid, "status": "no_file_under_cap"})
                continue
            candidates.sort(key=lambda t: t["size"])
            picked = 0
            for item in candidates:
                if picked >= MAX_FILES_PER_SOURCE:
                    break
                path = item["path"]
                furl = f"https://huggingface.co/datasets/{dsid}/resolve/main/{urllib.parse.quote(path)}"
                try:
                    payload = get_bytes(furl, timeout=180)
                    suffix = Path(path).suffix.lower()
                    v = parse_table(payload, suffix)
                    safe = dsid.replace("/", "__")
                    fname = f"{safe}__{path.replace('/', '__')}"
                    files.append(save_bytes(
                        "huggingface", fname, furl, payload,
                        license_text=f"{lic} (dataset {dsid}; verify current card before reuse)",
                        citation=f"Hugging Face dataset {dsid}, file {path}",
                        source_type="original dataset rows",
                        validation={**v, "dataset": dsid, "why": why},
                    ))
                    picked += 1
                except Exception as exc:  # noqa: BLE001
                    print(json.dumps({"skip": f"{dsid}/{path}", "error": str(exc)[:200]}), flush=True)
            per_source.append({"dataset": dsid, "status": "downloaded" if picked else "failed",
                               "files": picked, "license": lic})
        except Exception as exc:  # noqa: BLE001
            per_source.append({"dataset": dsid, "status": "failed_or_blocked",
                               "error": str(exc)[:300]})
            print(json.dumps({"skip": dsid, "error": str(exc)[:200]}), flush=True)

    ok = [p for p in per_source if p.get("status") == "downloaded"]
    if not ok:
        raise RuntimeError("no Hugging Face dataset produced real rows")
    return files, {"datasets_attempted": len(HF_TARGETS), "datasets_ok": len(ok),
                   "files": len(files), "per_dataset": per_source}


# --------------------------------------------------------------------------- #
# Zenodo - original research data files with DOI
# --------------------------------------------------------------------------- #
def collect_zenodo():
    # Zenodo's search is Solr syntax: a literal space must stay %20, and the
    # `open_access:true` facet returns zero hits on this API version - filter on
    # the record metadata instead of trusting a query field that silently empties.
    url = "https://zenodo.org/api/records?q=type%3Adataset&size=25&sort=mostrecent"
    data = json.loads(get_bytes(url, timeout=90).decode("utf-8"))
    hits = (data.get("hits") or {}).get("hits") or []
    if not hits:
        raise RuntimeError("Zenodo returned no dataset records")

    files, taken = [], 0
    for rec in hits:
        if taken >= ZENODO_RECORDS:
            break
        rec_files = rec.get("files") or []
        # Prefer substantive tabular payloads. Skip README/metadata stubs - they are
        # provenance, not data - and take the largest usable file under the cap so we
        # get real rows rather than a 800-byte placeholder.
        skip_names = ("readme", "metadata", "license", "licence", "manifest", "changelog")
        usable = [f for f in rec_files
                  if Path(f.get("key", "")).suffix.lower() in DATA_EXT | {".zip"}
                  and not any(s in f.get("key", "").lower() for s in skip_names)
                  and 0 < (f.get("size") or 0) <= MAX_PER_FILE]
        if not usable:
            continue
        f0 = sorted(usable, key=lambda f: -(f["size"] or 0))[0]
        link = f0.get("links", {}).get("self") or \
            f"https://zenodo.org/api/records/{rec['id']}/files/{urllib.parse.quote(f0['key'])}/content"
        try:
            payload = get_bytes(link, timeout=180)
            suffix = Path(f0["key"]).suffix.lower()
            if suffix == ".zip":
                v = zip_member_names(payload)
            elif suffix == ".txt":
                text = payload.decode("utf-8", errors="replace")
                v = {"parse": "ok", "lines": len(text.splitlines()), "chars": len(text)}
            else:
                v = parse_table(payload, suffix)
            lic = rec["metadata"].get("license") or {}
            lic_text = lic.get("id") or lic.get("title") or "see Zenodo record"
            files.append(save_bytes(
                "zenodo", f"{rec['id']}__{f0['key'].replace('/', '__')}", link, payload,
                license_text=f"{lic_text} (Zenodo record {rec['id']}; verify record terms)",
                citation=f"{rec['metadata'].get('title', 'Zenodo dataset')} - DOI {rec.get('doi', '')}",
                source_type="original research dataset file",
                validation={**v, "record_id": rec["id"], "doi": rec.get("doi"),
                            "title": (rec["metadata"].get("title") or "")[:200]},
            ))
            taken += 1
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"skip": f"zenodo {rec['id']}", "error": str(exc)[:200]}), flush=True)

    if not files:
        raise RuntimeError("Zenodo produced no usable file under the cap")
    return files, {"records_scanned": len(hits), "files": len(files)}


# --------------------------------------------------------------------------- #
# data.gov.in - Indian open data (opt-in: needs a free personal API key)
# --------------------------------------------------------------------------- #
def collect_data_gov_in():
    if not DATA_GOV_KEY:
        raise RuntimeError("DATA_GOV_IN_API_KEY not set - Indian open data is opt-in "
                           "(free key from data.gov.in/user/register)")
    # A stable, well-known resource: daily mandi (wholesale) prices.
    resource = "9ef84268-d588-465a-a308-a864a43d0070"
    hosts = ["https://api.data.gov.in", "https://api.data.gov.in"]
    last = None
    for host in hosts:
        try:
            q = urllib.parse.urlencode({"api-key": DATA_GOV_KEY, "format": "json", "limit": 100})
            payload = get_bytes(f"{host}/resource/{resource}?{q}", timeout=90)
            data = json.loads(payload.decode("utf-8"))
            records = data.get("records") or []
            if not records:
                raise RuntimeError("data.gov.in returned zero records")
            v = {"parse": "ok", "records": len(records), "total": data.get("total"),
                 "fields": list(records[0])[:15], "sample_record":
                     {k: str(v)[:80] for k, v in list(records[0].items())[:6]}}
            return [save_bytes(
                "data-gov-in", "agmarknet_mandi_prices_sample.json", f"{host}/resource/{resource}",
                payload,
                license_text="Government Open Data Licence - India (Godl); check the dataset page for attribution terms",
                citation="data.gov.in resource 9ef84268-d588-465a-a308-a864a43d0070 (Agmarknet mandi prices)",
                source_type="original government open data records",
                validation=v,
            )], v
        except Exception as exc:  # noqa: BLE001
            last = exc
    raise RuntimeError(f"data.gov.in failed: {last}")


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
        ("deep_learning_original", "Hugging Face Hub original rows", collect_hf_original),
        ("research_original", "Zenodo original dataset files", collect_zenodo),
        ("india_open_data", "data.gov.in OGD API", collect_data_gov_in),
    ]
    for topic, source, fn in tasks:
        attempt(results, topic, source, fn)

    ok = [r for r in results if r["status"] != "failed_or_blocked"]
    total_rows = 0
    for r in results:
        for f in (r.get("files") or []):
            total_rows += int(f["validation"].get("rows") or f["validation"].get("records") or 0)

    manifest = {
        "schema_version": 1,
        "collection": "VISUAL Deep Learning ORIGINAL data tranche (real rows, not papers)",
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "sources": results,
        "summary": {
            "sources_attempted": len(results),
            "sources_ok": len(ok),
            "sources_failed": len(results) - len(ok),
            "files": sum(len(r.get("files") or []) for r in results),
            "rows_or_records": total_rows,
            "total_bytes": TOTAL,
        },
        "budgets": {"max_per_file_bytes": MAX_PER_FILE, "max_total_bytes": MAX_TOTAL,
                    "max_files_per_source": MAX_FILES_PER_SOURCE,
                    "zenodo_records": ZENODO_RECORDS,
                    "data_gov_in_key_present": bool(DATA_GOV_KEY)},
        "note": ("Real data rows with parsed row counts. Papers and search metadata are "
                 "deliberately excluded from this tranche. No training is performed."),
    }
    (ROOT / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
    print(json.dumps(manifest["summary"], ensure_ascii=False), flush=True)

    if total_rows < 100:
        print(f"ERROR: only {total_rows} rows collected - not enough to call this real data", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
