#!/usr/bin/env python
"""Minimal PaddleOCR CLI — text + per-line confidence for images or PDF pages.

Examples
--------
    python paddle_ocr_cli.py page.png
    python paddle_ocr_cli.py a.png b.jpg --json > out.json
    python paddle_ocr_cli.py scan.pdf --pages 1-3 --dpi 220 --json

Output (text mode):  score<TAB>text, one line per recognised line.
Output (--json):     list of pages, each with lines[{text, score, box}].

Recognition only: nothing is corrected, completed or guessed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile

os.environ.setdefault("PADDLE_PDX_MODEL_SOURCE", "modelscope")
if not os.environ.get("PADDLE_PDX_CACHE_HOME"):
    _root = os.environ.get("MEDICAL_OCR_ROOT") or os.path.join(
        os.path.expanduser("~"), "medical-ocr"
    )
    if not os.path.isdir(_root) and os.path.isdir(r"D:\medical-ocr"):
        _root = r"D:\medical-ocr"
    os.environ["PADDLE_PDX_CACHE_HOME"] = os.path.join(_root, "paddlex-cache")
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("FLAGS_use_mkldnn", "0")
os.environ.setdefault("GLOG_minloglevel", "3")


def _page_images(paths, pages, dpi, tmpdir):
    """Expand PDF inputs into page PNGs; pass images through untouched."""
    import pymupdf

    out = []
    for path in paths:
        if path.lower().endswith(".pdf"):
            doc = pymupdf.open(path)
            total = len(doc)
            wanted = range(1, total + 1)
            if pages:
                wanted = []
                for chunk in pages.split(","):
                    if "-" in chunk:
                        a, b = chunk.split("-", 1)
                        wanted += list(range(int(a), int(b) + 1))
                    else:
                        wanted.append(int(chunk))
            for number in wanted:
                if 1 <= number <= total:
                    pix = doc[number - 1].get_pixmap(dpi=dpi)
                    target = os.path.join(tmpdir, f"{os.path.basename(path)[:24]}_p{number:04d}.png")
                    pix.save(target)
                    out.append((target, os.path.basename(path), number))
            doc.close()
        else:
            out.append((path, os.path.basename(path), 0))
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="PaddleOCR local CLI")
    parser.add_argument("inputs", nargs="+", help="images and/or PDFs")
    parser.add_argument("--lang", default="ch", help="ch (中英混排), en, japan, ...")
    parser.add_argument("--pages", help="PDF page range, e.g. 1-3,5")
    parser.add_argument("--dpi", type=int, default=220)
    parser.add_argument("--device", default="cpu", help="cpu or gpu:0")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    for missing in [p for p in args.inputs if not os.path.exists(p)]:
        print(f"missing: {missing}", file=sys.stderr)
        return 2

    from paddleocr import PaddleOCR

    tmpdir = tempfile.mkdtemp(prefix="paddleocr_")
    jobs = _page_images(args.inputs, args.pages, args.dpi, tmpdir)

    kwargs = dict(lang=args.lang, enable_mkldnn=False,
                  use_doc_orientation_classify=False,
                  use_doc_unwarping=False,
                  use_textline_orientation=True)
    try:
        engine = PaddleOCR(device=args.device, **kwargs)
    except TypeError:
        engine = PaddleOCR(**kwargs)

    payload = []
    for path, source, page in jobs:
        result = engine.predict(input=path)
        lines = []
        for item in result:
            texts = list(item["rec_texts"])
            scores = [float(s) for s in item["rec_scores"]]
            polys = list(item["rec_polys"])
            for i, text in enumerate(texts):
                lines.append({
                    "text": text,
                    "score": round(scores[i], 4) if i < len(scores) else 0.0,
                    "box": [[float(p[0]), float(p[1])] for p in polys[i]] if i < len(polys) else [],
                })
        payload.append({"source": source, "page": page, "lines": lines})

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for entry in payload:
            header = entry["source"] + (f" p{entry['page']}" if entry["page"] else "")
            print(f"## {header}  ({len(entry['lines'])} lines)")
            for line in entry["lines"]:
                print(f"{line['score']:.3f}\t{line['text']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
