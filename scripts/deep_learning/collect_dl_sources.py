#!/usr/bin/env python3
"""Dedicated deep-learning dataset + literature discovery.

The 2026-11-26 snapshot showed **zero documents tagged `deep_learning`**. The
existing global collector returns API search-result metadata, which is not the
same thing as dataset records. This script fixes that gap by pulling *real*
records from two providers that publish them as structured data:

  * Hugging Face Hub  - dataset records with licence, tags, size, card data
  * arXiv             - real papers with abstract, authors, categories, DOI

Every file is written with its URL, licence, citation and SHA-256, and the run
fails loudly if nothing usable comes back. No model training happens here: this
is source collection only, per DEEP_LEARNING_DATA_STRATEGY.md.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(os.environ.get("VISUAL_DL_RAW_DIR", "deep-learning-raw-data/source-collections")).resolve()
MAX_FILE = int(os.environ.get("VISUAL_DL_MAX_FILE_BYTES", str(64 * 1024 * 1024)))
MAX_TOTAL = int(os.environ.get("VISUAL_DL_MAX_TOTAL_BYTES", str(256 * 1024 * 1024)))
HF_LIMIT = int(os.environ.get("VISUAL_DL_HF_LIMIT", "100"))
ARXIV_MAX = int(os.environ.get("VISUAL_DL_ARXIV_MAX", "100"))
TOTAL = 0
UA = "VISUAL-DeepLearning-Knowledge-Base/1.0 (research data acquisition; contact via repository)"

# Tasks that actually define the deep-learning field. Used to tag/filter records
# so a "dataset record" means something here rather than "whatever is popular".
DL_TAGS = {
    "text-generation", "text-classification", "token-classification", "question-answering",
    "translation", "summarization", "automatic-speech-recognition", "text-to-speech",
    "audio-classification", "image-classification", "object-detection", "image-segmentation",
    "image-to-text", "text-to-image", "image-to-image", "video-classification",
    "depth-estimation", "reinforcement-learning", "sentence-similarity", "feature-extraction",
    "zero-shot-classification", "fill-mask", "tabular-classification", "time-series-forecasting",
    "robotics", "graph-ml", "3d-object-detection",
}
ARXIV_CATEGORIES = ["cs.LG", "cs.CL", "cs.CV", "cs.AI", "stat.ML"]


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
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < tries - 1:
                time.sleep(2 ** attempt * 2)
    raise RuntimeError(str(last)[:600])


# --------------------------------------------------------------------------- #
# Hugging Face Hub - dataset records (not search metadata)
# --------------------------------------------------------------------------- #
def collect_hf_datasets():
    url = ("https://huggingface.co/api/datasets?"
           + urllib.parse.urlencode({
               "limit": HF_LIMIT,
               "full": "true",
               "sort": "downloads",
               "direction": "-1",
           }))
    payload = get_bytes(url, timeout=120)
    data = json.loads(payload.decode("utf-8"))
    if not isinstance(data, list) or not data:
        raise RuntimeError("Hugging Face returned no dataset records")

    dl_records, licensed = [], 0
    for rec in data:
        tags = {t.lower() for t in (rec.get("tags") or [])}
        card = rec.get("cardData") or {}
        license_value = card.get("license") or rec.get("license")
        if license_value:
            licensed += 1
        if tags & DL_TAGS or (card.get("task_categories") or []):
            dl_records.append(rec)

    if not dl_records:
        raise RuntimeError("no deep-learning-tagged dataset records in the response")
    if licensed == 0:
        raise RuntimeError("no dataset record carried a licence field")

    v = {
        "json_parse": "ok",
        "records": len(data),
        "deep_learning_records": len(dl_records),
        "records_with_license": licensed,
        "sample_ids": [r.get("id") for r in dl_records[:10]],
    }
    files = [save_bytes(
        "huggingface", "hf_datasets_dl_records.json", url, payload,
        license_text="Hugging Face Hub metadata is public; each dataset carries its own licence in cardData.license",
        citation="Hugging Face Hub datasets API, sorted by downloads",
        source_type="dataset records with licence and card metadata",
        validation=v,
    )]

    # Per-dataset detail for the top records - gives the actual dataset card,
    # size, and files list, which is what an acceptance gate needs.
    for rec in dl_records[:10]:
        dsid = rec.get("id")
        if not dsid:
            continue
        durl = f"https://huggingface.co/api/datasets/{dsid}"
        try:
            dpayload = get_bytes(durl, timeout=60, tries=2)
            ddata = json.loads(dpayload.decode("utf-8"))
            # A dataset's `siblings` list can hold tens of thousands of file names
            # (18 MB for one record). Keep the count and a bounded sample, not the
            # whole listing - provenance needs the identity, not the file dump.
            sibs = ddata.get("siblings") or []
            trimmed = {k: v for k, v in ddata.items() if k != "siblings"}
            trimmed["siblings_count"] = len(sibs)
            trimmed["siblings_sample"] = [s.get("rfilename") for s in sibs[:50]]
            dpayload = json.dumps(trimmed, indent=1, ensure_ascii=False).encode("utf-8")
            dv = {"json_parse": "ok", "id": dsid,
                  "has_card": bool(ddata.get("cardData")),
                  "siblings": len(sibs),
                  "license": (ddata.get("cardData") or {}).get("license")}
            safe = dsid.replace("/", "__")
            files.append(save_bytes(
                "huggingface/dataset-cards", f"{safe}.json", durl, dpayload,
                license_text="Dataset card metadata; licence per cardData.license",
                citation=f"Hugging Face dataset card for {dsid}",
                source_type="dataset card",
                validation=dv,
            ))
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"skip": f"hf card {dsid}", "error": str(exc)[:200]}), flush=True)

    return files, {**v, "cards_saved": len(files) - 1}


# --------------------------------------------------------------------------- #
# arXiv - real papers, one file per category
# --------------------------------------------------------------------------- #
ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV_NS = "{http://arxiv.org/schemas/atom}"


def collect_arxiv():
    files = []
    total_papers = 0
    for cat in ARXIV_CATEGORIES:
        query = urllib.parse.urlencode({
            "search_query": f"cat:{cat}",
            "start": 0,
            "max_results": ARXIV_MAX,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
        })
        url = f"https://export.arxiv.org/api/query?{query}"
        payload = get_bytes(url, timeout=120)
        root = ET.fromstring(payload.decode("utf-8", errors="strict"))
        entries = root.findall(f"{ATOM}entry")
        if not entries:
            raise RuntimeError(f"arXiv returned no entries for {cat}")

        papers = []
        for e in entries:
            papers.append({
                "id": (e.findtext(f"{ATOM}id") or "").strip(),
                "title": " ".join((e.findtext(f"{ATOM}title") or "").split()),
                "published": e.findtext(f"{ATOM}published"),
                "updated": e.findtext(f"{ATOM}updated"),
                "summary": " ".join((e.findtext(f"{ATOM}summary") or "").split())[:2000],
                "authors": [a.findtext(f"{ATOM}name") for a in e.findall(f"{ATOM}author")],
                "primary_category": (e.find(f"{ARXIV_NS}primary_category").get("term")
                                     if e.find(f"{ARXIV_NS}primary_category") is not None else None),
                "categories": [c.get("term") for c in e.findall(f"{ATOM}category")],
                "doi": e.findtext(f"{ARXIV_NS}doi"),
                "pdf": next((ln.get("href") for ln in e.findall(f"{ATOM}link")
                             if ln.get("title") == "pdf"), None),
            })
        total_papers += len(papers)
        normalised = json.dumps({"category": cat, "count": len(papers), "papers": papers},
                                indent=1, ensure_ascii=False).encode("utf-8")
        v = {"xml_parse": "ok", "entries": len(entries), "papers": len(papers),
             "with_abstract": sum(1 for p in papers if p["summary"]),
             "with_authors": sum(1 for p in papers if p["authors"])}
        if v["with_abstract"] != len(papers):
            raise RuntimeError(f"{cat}: {len(papers) - v['with_abstract']} papers without abstract")
        files.append(save_bytes(
            "arxiv", f"arxiv_{cat.replace('.', '_')}_papers.json", url, normalised,
            license_text="arXiv metadata; arXiv non-exclusive distribution licence applies to abstracts; verify per-paper licence before reuse of full text",
            citation=f"arXiv API, category {cat}, most recent {len(papers)} submissions",
            source_type="paper metadata with abstracts",
            validation=v,
        ))

    if total_papers < 20:
        raise RuntimeError(f"too few arXiv papers overall: {total_papers}")
    return files, {"categories": len(ARXIV_CATEGORIES), "papers": total_papers}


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
        ("deep_learning_datasets", "Hugging Face Hub datasets", collect_hf_datasets),
        ("deep_learning_literature", "arXiv cs.LG/cs.CL/cs.CV/cs.AI/stat.ML", collect_arxiv),
    ]
    for topic, source, fn in tasks:
        attempt(results, topic, source, fn)

    ok = [r for r in results if r["status"] != "failed_or_blocked"]
    manifest = {
        "schema_version": 1,
        "collection": "VISUAL Deep Learning dataset + literature tranche",
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "sources": results,
        "summary": {
            "sources_attempted": len(results),
            "sources_ok": len(ok),
            "sources_failed": len(results) - len(ok),
            "files": sum(len(r.get("files") or []) for r in results),
            "total_bytes": TOTAL,
        },
        "budgets": {"max_file_bytes": MAX_FILE, "max_total_bytes": MAX_TOTAL,
                    "hf_limit": HF_LIMIT, "arxiv_max": ARXIV_MAX},
        "note": ("Source collection only. No tokenizer, training, fine-tuning or benchmark "
                 "execution is performed here; see DEEP_LEARNING_DATA_STRATEGY.md."),
    }
    (ROOT / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
    print(json.dumps(manifest["summary"], ensure_ascii=False), flush=True)

    if not ok:
        print("ERROR: every deep-learning source failed", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
