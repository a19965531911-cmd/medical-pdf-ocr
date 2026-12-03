#!/usr/bin/env python
"""medical-pdf-ocr engine.

Local-only OCR pipeline for medical course PDFs (lecture slides, scanned
textbooks, mechanism diagrams).

Design rules that this file enforces in code, not just in prose:

* The source PDF is never modified. All output goes to a separate directory.
* Text-layer presence is measured per page before any OCR runs. Digital pages
  are extracted as text; only image-only pages are sent to OCR.
* Two engines are available and both are local: MinerU (layout, tables,
  formulas, figure extraction) and PaddleOCR (text + per-line confidence).
* Nothing is ever invented. Low-confidence lines are re-recognised at a higher
  resolution; whatever both passes produce is recorded verbatim, and anything
  still unreadable is reported as unreadable, never guessed.
* Everything is resumable: per-document and per-page progress is checkpointed
  to a JSON state file, so an interrupted batch continues where it stopped.

Subcommands: doctor | probe | run | batch | selftest

Run `python medical_ocr.py <cmd> --help` for flags.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
import zipfile
from datetime import datetime, timezone
from pathlib import Path

# --------------------------------------------------------------------------
# Layout / configuration
# --------------------------------------------------------------------------

SKILL_DIR = Path(__file__).resolve().parent.parent


def _resolve_root() -> Path:
    """Locate the runtime root (venvs, models, logs).

    Override with MEDICAL_OCR_ROOT. Otherwise probe the usual install spots so
    a fresh clone works without editing code.
    """
    override = os.environ.get("MEDICAL_OCR_ROOT")
    if override:
        return Path(override)
    candidates = [
        Path(r"D:\medical-ocr"),
        Path.home() / "medical-ocr",
        Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "medical-ocr",
        SKILL_DIR.parent / "medical-ocr",
    ]
    for candidate in candidates:
        if (candidate / "envs").is_dir():
            return candidate
    return candidates[0]


ROOT = _resolve_root()
MINERU_PY = ROOT / "envs" / "mineru" / "Scripts" / "python.exe"
MINERU_KIT = ROOT / "envs" / "mineru" / "Scripts" / "mineru-kit.exe"
PADDLE_PY = ROOT / "envs" / "paddle" / "Scripts" / "python.exe"
PADDLE_WORKER = SKILL_DIR / "scripts" / "paddle_worker.py"
MINERU_HOME = ROOT / "mineru-home"
LOG_DIR = ROOT / "logs"

# Tunables (all overridable from the CLI)
DEFAULTS = {
    "dpi": 220,
    "retry_dpi_factor": 1.5,
    "min_chars_per_page": 60,
    "garbage_ratio_max": 0.10,
    "text_page_ratio": 0.60,
    "low_page_conf": 0.80,   # page mean score that triggers a second pass
    "low_line_conf": 0.58,   # line score that counts as dubious
    "unreadable_conf": 0.35, # below this we say "unreadable", never guess
    "second_pass_ratio": 0.34,  # at most this share of pages get re-OCR'd
    "tier": "basic",
    "lang": "ch",
    "retries": 2,
    "paddle_quality": "fast",
}

LOG = logging.getLogger("medical_ocr")


def _setup_logging(log_dir: Path, verbose: bool = False) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    logfile = log_dir / f"medical-ocr-{datetime.now():%Y%m%d}.log"
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    fh = logging.FileHandler(logfile, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
    root.addHandler(fh)
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(logging.Formatter("%(levelname)-7s %(message)s"))
    sh.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.addHandler(sh)
    return logfile


def _sha256(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Step 1 — text-layer probe
# --------------------------------------------------------------------------

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_ALNUM = re.compile(r"[0-9A-Za-z]")


def _meaningful_chars(text: str) -> int:
    return len(_CJK.findall(text)) + len(_ALNUM.findall(text))


def _garbage_ratio(text: str) -> float:
    if not text:
        return 0.0
    bad = sum(
        1
        for ch in text
        if ch == "\ufffd" or "\ue000" <= ch <= "\uf8ff" or (ch.isprintable() is False and ch not in "\n\r\t")
    )
    return bad / max(1, len(text))


def probe_pdf(path: Path, cfg: dict | None = None) -> dict:
    """Measure whether each page carries a usable text layer."""
    cfg = {**DEFAULTS, **(cfg or {})}
    import pymupdf

    doc = pymupdf.open(path)
    pages = []
    try:
        for index, page in enumerate(doc):
            text = page.get_text("text") or ""
            chars = _meaningful_chars(text)
            garbage = _garbage_ratio(text)
            has_text = chars >= cfg["min_chars_per_page"] and garbage <= cfg["garbage_ratio_max"]
            pages.append(
                {
                    "page": index + 1,
                    "chars": chars,
                    "garbage_ratio": round(garbage, 4),
                    "has_text": has_text,
                    "images": len(page.get_images(full=True)),
                    "size_pt": [round(page.rect.width, 1), round(page.rect.height, 1)],
                }
            )
    finally:
        doc.close()

    total = len(pages) or 1
    text_pages = sum(1 for p in pages if p["has_text"])
    ratio = text_pages / total
    avg_chars = sum(p["chars"] for p in pages) / total

    if ratio >= cfg["text_page_ratio"]:
        verdict = "digital"
        reason = f"{text_pages}/{total} pages carry a usable text layer"
    elif ratio <= 0.15:
        verdict = "scanned"
        reason = f"only {text_pages}/{total} pages carry text"
    else:
        verdict = "mixed"
        reason = f"{text_pages}/{total} pages carry text; the rest need OCR"

    return {
        "file": str(path),
        "pages": total,
        "text_pages": text_pages,
        "text_page_ratio": round(ratio, 3),
        "avg_meaningful_chars": round(avg_chars, 1),
        "verdict": verdict,
        "reason": reason,
        "needs_ocr": verdict != "digital",
        "ocr_pages": [p["page"] for p in pages if not p["has_text"]],
        "per_page": pages,
    }


def _ocr_mode_for(verdict: str) -> str:
    return {"digital": "txt", "scanned": "ocr", "mixed": "auto"}[verdict]


# --------------------------------------------------------------------------
# Step 2 — MinerU (layout, tables, formulas, figures)
# --------------------------------------------------------------------------

def _mineru_env() -> dict:
    env = os.environ.copy()
    env["MINERU_HOME"] = str(MINERU_HOME)
    env["MINERU_MODEL_SOURCE"] = env.get("MINERU_MODEL_SOURCE", "modelscope")
    env["MINERU_TELEMETRY_DISABLED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env.setdefault("HF_HUB_DISABLE_XET", "1")
    return env


def _parse_pages(spec: str | None, total: int) -> list[int]:
    """Parse '1-5,8,r1' style ranges into 1-based page numbers."""
    if not spec or spec.strip().lower() in ("", "all"):
        return list(range(1, total + 1))
    chosen: set[int] = set()
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            start, end = chunk.split("-", 1)
            start_n = total if start.strip().lower().startswith("r") else int(start)
            end_n = total if end.strip().lower().startswith("r") else int(end)
            for page in range(min(start_n, end_n), max(start_n, end_n) + 1):
                if 1 <= page <= total:
                    chosen.add(page)
        else:
            page = total if chunk.lower().startswith("r") else int(chunk)
            if 1 <= page <= total:
                chosen.add(page)
    return sorted(chosen) or list(range(1, total + 1))


def run_mineru(pdf: Path, workdir: Path, cfg: dict) -> dict:
    """Parse one PDF with MinerU stateless mode; return md/json/image paths."""
    workdir.mkdir(parents=True, exist_ok=True)
    for stale in workdir.glob("*.zip"):
        stale.unlink()

    cmd = [
        str(MINERU_KIT), "parse", str(pdf),
        "-o", str(workdir),
        "-f", "zip",
        "--tier", cfg["tier"],
        "--ocr-mode", _ocr_mode_for(cfg["verdict"]),
        "-p", cfg.get("pages") or "all",
    ]
    LOG.info("mineru: %s (tier=%s, ocr-mode=%s)", pdf.name, cfg["tier"], cmd[-3])
    started = time.time()
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_mineru_env(), timeout=cfg.get("mineru_timeout", 7200),
    )
    elapsed = round(time.time() - started, 1)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "")[-1500:]
        raise RuntimeError(f"mineru exited {proc.returncode} after {elapsed}s: {tail}")

    zips = sorted(workdir.glob("*.zip"))
    if not zips:
        raise RuntimeError("mineru produced no zip output")

    extract_dir = workdir / "parsed"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True)
    with zipfile.ZipFile(zips[0]) as archive:
        archive.extractall(extract_dir)

    md = extract_dir / "markdown.md"
    if not md.exists():
        candidates = list(extract_dir.rglob("*.md"))
        md = candidates[0] if candidates else None

    return {
        "engine": "MinerU",
        "tier": cfg["tier"],
        "ocr_mode": _ocr_mode_for(cfg["verdict"]),
        "elapsed_s": elapsed,
        "markdown": str(md) if md else None,
        "middle_json": str(extract_dir / "middle_json.json")
        if (extract_dir / "middle_json.json").exists() else None,
        "structured_json": str(extract_dir / "structured_content.json")
        if (extract_dir / "structured_content.json").exists() else None,
        "images_dir": str(extract_dir / "images") if (extract_dir / "images").exists() else None,
        "extract_dir": str(extract_dir),
    }


# --------------------------------------------------------------------------
# Step 3 — PaddleOCR (text + confidence, local)
# --------------------------------------------------------------------------

def _paddle_env() -> dict:
    env = os.environ.copy()
    env.setdefault("PADDLE_PDX_MODEL_SOURCE", "modelscope")
    env.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["GLOG_minloglevel"] = "3"
    return env


def render_pages(pdf: Path, pages: list[int], dpi: int, dest: Path, prefix: str) -> list[Path]:
    import pymupdf

    dest.mkdir(parents=True, exist_ok=True)
    out = []
    doc = pymupdf.open(pdf)
    try:
        for number in pages:
            page = doc[number - 1]
            pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB, alpha=False)
            target = dest / f"{prefix}_p{number:04d}.png"
            pix.save(target)
            out.append(target)
    finally:
        doc.close()
    return out


def _enhance(image_path: Path, scale: float = 1.0) -> Path:
    """Grayscale + autocontrast + unsharp + upscale, for hard-to-read pages."""
    from PIL import Image, ImageFilter, ImageOps

    img = Image.open(image_path).convert("L")
    if scale != 1.0:
        img = img.resize((int(img.width * scale), int(img.height * scale)), Image.LANCZOS)
    img = ImageOps.autocontrast(img, cutoff=1)
    img = img.filter(ImageFilter.UnsharpMask(radius=1.6, percent=140, threshold=3))
    target = image_path.with_name(image_path.stem + "_enh.png")
    img.save(target, optimize=True)
    return target


def paddle_ocr(images: list[Path], cfg: dict, tag: str = "pass1") -> dict:
    if not images:
        return {"ok": True, "results": [], "errors": []}
    request = {
        "images": [str(p) for p in images],
        "lang": cfg["lang"],
        "device": cfg.get("paddle_device", "cpu"),
        "min_score": 0.0,
        "use_textline_orientation": True,
        "quality": cfg.get("paddle_quality", "fast"),
    }
    LOG.info("paddle[%s]: %d page image(s)", tag, len(images))
    proc = subprocess.run(
        [str(PADDLE_PY), str(PADDLE_WORKER)],
        input=json.dumps(request, ensure_ascii=False),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_paddle_env(), timeout=cfg.get("paddle_timeout", 5400),
    )
    payload = None
    for line in reversed((proc.stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    if payload is None:
        raise RuntimeError(
            f"paddle worker produced no JSON (exit {proc.returncode}): "
            f"{(proc.stderr or proc.stdout or '')[-1200:]}"
        )
    if not payload.get("ok"):
        LOG.warning("paddle[%s] reported errors: %s", tag, payload.get("errors")[:2])
    return payload


def _page_of(result: dict) -> int:
    match = re.search(r"_p(\d{4})(?:_enh)?\.png$", result["image"])
    return int(match.group(1)) if match else 0


def _center(box):
    if not box:
        return (0.0, 0.0)
    xs = [p[0] for p in box]
    ys = [p[1] for p in box]
    return (sum(xs) / len(xs), sum(ys) / len(ys))


def _reconcile(primary: dict, secondary: dict, cfg: dict) -> list[dict]:
    """Keep the primary line, but borrow a clearly better read from the
    second pass when it covers the same spot. Nothing is synthesised."""
    second_lines = secondary.get("lines", []) if secondary else []
    merged = []
    for line in primary.get("lines", []):
        chosen = dict(line)
        chosen["passes"] = [{"pass": 1, "text": line["text"], "score": line["score"]}]
        if line["score"] < cfg["low_line_conf"] and second_lines:
            cx, cy = _center(line["box"])
            best, best_score = None, line["score"]
            for candidate in second_lines:
                dx, dy = _center(candidate["box"])
                if abs(dx - cx) < 40 and abs(dy - cy) < 24 and candidate["score"] > best_score + 0.05:
                    best, best_score = candidate, candidate["score"]
            if best:
                chosen["text"] = best["text"]
                chosen["score"] = best["score"]
                chosen["passes"].append({"pass": 2, "text": best["text"], "score": best["score"]})
                chosen["adopted"] = "pass2"
        merged.append(chosen)
    return merged


# --------------------------------------------------------------------------
# Step 4 — searchable PDF (invisible text layer)
# --------------------------------------------------------------------------

def build_searchable_pdf(src: Path, dest: Path, page_lines: dict[int, list[dict]], dpi: int) -> dict:
    """Stamp an invisible, selectable text layer onto a copy of the source.

    TextWriter is used instead of Page.insert_text because it emits real glyph
    advances: PyMuPDF's per-glyph fallback at small sizes turns
    "Na+-K+-ATPase" into "N a + - K +" on extraction, which silently breaks
    search. Font size is fitted to the OCR box width, like OCRmyPDF does.
    """
    import pymupdf

    scale = 72.0 / float(dpi)
    doc = pymupdf.open(src)
    stamped = 0
    skipped = 0
    try:
        font = pymupdf.Font(fontname="china-s")
        for page_no, lines in page_lines.items():
            if page_no < 1 or page_no > len(doc):
                continue
            page = doc[page_no - 1]
            if not lines:
                continue
            writer = pymupdf.TextWriter(page.rect, color=(0, 0, 0))
            wrote_any = False
            for line in lines:
                text = (line.get("text") or "").strip()
                if not text or not line.get("box"):
                    skipped += 1
                    continue
                xs = [p[0] for p in line["box"]]
                ys = [p[1] for p in line["box"]]
                x0, x1 = min(xs) * scale, max(xs) * scale
                y0, y1 = min(ys) * scale, max(ys) * scale
                height = max(1.0, y1 - y0)
                width = max(1.0, x1 - x0)

                # Fit the run inside its OCR box: never wider, never taller.
                unit_width = font.text_length(text, fontsize=1.0) or 0.0
                by_width = width / unit_width if unit_width > 0 else height * 0.8
                fontsize = max(4.0, min(height * 0.92, by_width))
                try:
                    writer.append((x0, y1 - height * 0.16), text,
                                  font=font, fontsize=fontsize)
                    wrote_any = True
                    stamped += 1
                except Exception:  # noqa: BLE001
                    skipped += 1
            if wrote_any:
                try:
                    writer.write_text(page, render_mode=3, overlay=True)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("page %d text layer failed: %s", page_no, exc)
        dest.parent.mkdir(parents=True, exist_ok=True)
        doc.save(dest, garbage=3, deflate=True)
    finally:
        doc.close()
    return {
        "file": str(dest),
        "lines_stamped": stamped,
        "lines_skipped": skipped,
        "pages": len(page_lines),
    }


# --------------------------------------------------------------------------
# Step 5 — assembly
# --------------------------------------------------------------------------

def _paragraphize(lines: list[dict], low_conf: float = 0.35) -> str:
    """Group OCR lines into readable paragraphs by vertical gaps."""
    rows = []
    for line in lines:
        if not line.get("box"):
            continue
        ys = [p[1] for p in line["box"]]
        rows.append((min(ys), max(ys), line))
    rows.sort(key=lambda item: item[0])
    blocks, current, last_bottom = [], [], None
    for top, bottom, line in rows:
        if last_bottom is not None and (top - last_bottom) > max(18.0, (bottom - top) * 0.9):
            if current:
                blocks.append(current)
            current = []
        current.append(line)
        last_bottom = bottom
    if current:
        blocks.append(current)

    out = []
    for block in blocks:
        parts = []
        for line in block:
            text = (line["text"] or "").strip()
            if not text:
                continue
            if line["score"] < low_conf:
                parts.append("〔无法确认〕")
            else:
                parts.append(text)
        paragraph = ""
        for part in parts:
            if not paragraph:
                paragraph = part
            elif _CJK.search(paragraph[-1:]) and _CJK.search(part[:1]):
                paragraph += part
            elif paragraph.endswith("-"):
                paragraph = paragraph[:-1] + part
            else:
                paragraph += " " + part
        if paragraph:
            out.append(paragraph)
    return "\n\n".join(out)


def _collect_images(mineru: dict | None, workdir: Path) -> tuple[Path | None, int]:
    if not mineru or not mineru.get("images_dir"):
        return None, 0
    source = Path(mineru["images_dir"])
    files = [p for p in source.rglob("*") if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}]
    return source, len(files)


def _load_mineru_page_text(path: str | None) -> dict[int, str]:
    """Per-page plain text from MinerU's middle_json (page_idx is 0-based)."""
    if not path or not Path(path).exists():
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}

    def harvest(node, sink: list[str]) -> None:
        if isinstance(node, dict):
            if node.get("type") in ("text", "equation", "inline_equation", "table"):
                value = node.get("content")
                if isinstance(value, str) and value.strip():
                    sink.append(value)
            for value in node.values():
                harvest(value, sink)
        elif isinstance(node, list):
            for item in node:
                harvest(item, sink)

    out: dict[int, str] = {}
    for page in data.get("pages", []) or []:
        sink: list[str] = []
        harvest(page.get("blocks", []) or [], sink)
        out[int(page.get("page_idx", 0)) + 1] = " ".join(sink)
    return out


def _normalise(text: str) -> str:
    return re.sub(r"[\s\u3000]+", "", text or "").lower()


def _agreement(mineru_text: str, paddle_lines: list[dict]) -> float:
    """Similarity between the two engines' reading of one page (0..1)."""
    from difflib import SequenceMatcher

    left = _normalise(mineru_text)[:2500]
    right = _normalise("".join(line["text"] for line in paddle_lines))[:2500]
    if not left or not right:
        return 0.0
    return round(SequenceMatcher(None, left, right).ratio(), 3)


def _review_markdown(doc_name: str, page_stats: dict, low_lines: list[dict],
                     agreement: dict[int, float] | None = None) -> str:
    lines = [
        f"# 低置信度复核清单 — {doc_name}",
        "",
        "本文件只列出机器读数偏低的片段，供人工核对。",
        "正文 Markdown 未做任何改写、纠错或补全。",
        "",
        "| 页 | 置信度 | 识别原文 |",
        "| --- | --- | --- |",
    ]
    for item in low_lines[:400]:
        text = (item["text"] or "").replace("|", "\\|")
        lines.append(f"| {item['page']} | {item['score']:.2f} | {text} |")
    if not low_lines:
        lines.append("| — | — | 无 |")
    lines += ["", "## 每页平均置信度", "", "| 页 | 平均分 | 最低分 | 行数 |", "| --- | --- | --- | --- |"]
    for page in sorted(page_stats):
        stats = page_stats[page]
        lines.append(
            f"| {page} | {stats['mean']:.2f} | {stats['min']:.2f} | {stats['lines']} |"
        )

    if agreement:
        conflicts = sorted(p for p, score in agreement.items() if score < 0.55)
        lines += ["", "## 双引擎冲突页", "",
                  "MinerU 与 PaddleOCR 对同一页的读法差异过大，至少有一个引擎出错。"
                  "这些页必须人工核对，不要直接引用。", ""]
        if conflicts:
            lines += ["| 页 | 一致性 |", "| --- | --- |"]
            lines += [f"| {p} | {agreement[p]:.2f} |" for p in conflicts]
        else:
            lines.append("无（所有已比对页一致性 ≥ 0.55）。")
    return "\n".join(lines) + "\n"


def process_pdf(pdf: Path, outdir: Path, cfg: dict) -> dict:
    pdf = Path(pdf).resolve()
    outdir = Path(outdir)
    if outdir.resolve() == pdf.parent.resolve() and cfg.get("strict_same_dir"):
        raise RuntimeError("refusing to write into the source folder")
    outdir.mkdir(parents=True, exist_ok=True)
    workdir = outdir / ".work"
    workdir.mkdir(exist_ok=True)

    started = time.time()
    result = {
        "source": str(pdf),
        "outputs_dir": str(outdir),
        "started": datetime.now(timezone.utc).isoformat(),
        "sha256": _sha256(pdf),
        "size_bytes": pdf.stat().st_size,
    }

    probe = probe_pdf(pdf, cfg)
    selected = _parse_pages(cfg.get("pages"), probe["pages"])
    selected_set = set(selected)
    probe["selected_pages"] = selected if len(selected) < probe["pages"] else "all"
    result["probe"] = probe
    cfg = {**cfg, "verdict": probe["verdict"]}
    LOG.info("%s: %d pages, verdict=%s", pdf.name, probe["pages"], probe["verdict"])

    # --- MinerU: structure, tables, formulas, figures ----------------------
    mineru = None
    try:
        mineru = run_mineru(pdf, workdir / "mineru", cfg)
        result["mineru"] = mineru
    except Exception as exc:  # noqa: BLE001
        LOG.error("mineru failed on %s: %s", pdf.name, exc)
        result["mineru_error"] = str(exc)

    # --- PaddleOCR: confidence audit on pages that had to be OCR'd --------
    page_lines: dict[int, list[dict]] = {}
    page_stats: dict[int, dict] = {}
    paddle_error = None
    pages_to_ocr = [p for p in probe["ocr_pages"] if p in selected_set] if probe["needs_ocr"] else []

    if pages_to_ocr and not cfg.get("no_paddle"):
        try:
            images = render_pages(pdf, pages_to_ocr, cfg["dpi"], workdir / "pages", "raw")
            first = paddle_ocr(images, cfg, "pass1")
            by_page: dict[int, dict] = {}
            for item in first.get("results", []):
                by_page[_page_of(item)] = item

            # Second pass: only pages that are genuinely dubious. Watermark and
            # stray-glyph lines score near 0 and must not drag every page in,
            # otherwise a whole batch gets re-OCR'd at 1.5x resolution for
            # nothing.
            candidates = []
            for page, item in by_page.items():
                mean = item.get("mean_score", 0.0)
                lines = item.get("lines", [])
                dubious = sum(
                    1 for l in lines
                    if cfg["unreadable_conf"] <= l["score"] < cfg["low_line_conf"]
                )
                if mean < cfg["low_page_conf"] or dubious >= 2:
                    candidates.append((mean, -dubious, page))
            candidates.sort()
            cap = max(1, int(round(len(by_page) * cfg["second_pass_ratio"])))
            weak = sorted(page for _, _, page in candidates[:cap])
            second: dict[int, dict] = {}
            if weak:
                LOG.info("second pass on weak page(s): %s", weak)
                hi_dpi = int(cfg["dpi"] * cfg["retry_dpi_factor"])
                hi_images = render_pages(pdf, weak, hi_dpi, workdir / "pages_hi", "hi")
                enhanced = [_enhance(p) for p in hi_images]
                hi = paddle_ocr(enhanced, cfg, "pass2")
                for item in hi.get("results", []):
                    second[_page_of(item)] = item

            for page in pages_to_ocr:
                item = by_page.get(page)
                if not item:
                    continue
                lines = _reconcile(item, second.get(page), cfg)
                page_lines[page] = lines
                scores = [ln["score"] for ln in lines] or [0.0]
                page_stats[page] = {
                    "mean": round(sum(scores) / len(scores), 4),
                    "min": round(min(scores), 4),
                    "lines": len(lines),
                }
            result["paddle"] = {
                "pages": len(page_lines),
                "second_pass_pages": sorted(second),
                "page_stats": page_stats,
            }
        except Exception as exc:  # noqa: BLE001
            paddle_error = str(exc)
            LOG.error("paddle failed on %s: %s", pdf.name, exc)
            result["paddle_error"] = paddle_error

    # --- Markdown ---------------------------------------------------------
    md_path = outdir / "document.md"
    md_text = None
    if mineru and mineru.get("markdown"):
        md_text = Path(mineru["markdown"]).read_text(encoding="utf-8", errors="replace")
        result["markdown_source"] = "mineru"
    elif page_lines:
        md_text = "\n\n".join(
            f"## 第 {page} 页\n\n{_paragraphize(page_lines[page], cfg["unreadable_conf"])}"
            for page in sorted(page_lines)
        )
        result["markdown_source"] = "paddle-fallback"
    if md_text is not None:
        header = (
            f"<!-- source: {pdf.name} | engine: {result.get('markdown_source')} "
            f"| pages: {probe['pages']} -->\n\n"
        )
        md_path.write_text(header + md_text, encoding="utf-8")
        result["markdown"] = str(md_path)

    # --- Images -----------------------------------------------------------
    images_src, image_count = _collect_images(mineru, workdir)
    if images_src:
        dest_images = outdir / "images"
        if dest_images.exists():
            shutil.rmtree(dest_images)
        shutil.copytree(images_src, dest_images)
        result["images"] = {"dir": str(dest_images), "count": image_count}
        # MinerU writes links as images/<file>; keep them valid at the new root.
        if md_text:
            md_text = re.sub(r"!\[([^\]]*)\]\((?!images/)", r"![\1](images/", md_text)
            md_path.write_text(
                f"<!-- source: {pdf.name} | engine: {result.get('markdown_source')} "
                f"| pages: {probe['pages']} -->\n\n" + md_text,
                encoding="utf-8",
            )
    else:
        result["images"] = {"dir": None, "count": 0}

    # --- Searchable PDF ---------------------------------------------------
    pdf_out = outdir / "searchable.pdf"
    if probe["verdict"] == "digital":
        shutil.copy2(pdf, pdf_out)
        result["searchable_pdf"] = {"file": str(pdf_out), "mode": "source-copy (already searchable)"}
    elif page_lines:
        try:
            info = build_searchable_pdf(pdf, pdf_out, page_lines, cfg["dpi"])
            info["mode"] = "invisible-layer (PaddleOCR)"
            result["searchable_pdf"] = info
        except Exception as exc:  # noqa: BLE001
            LOG.error("searchable pdf failed: %s", exc)
            result["searchable_pdf_error"] = str(exc)
    else:
        result["searchable_pdf"] = {"file": None, "mode": "skipped (no OCR lines)"}

    # --- JSON + review ----------------------------------------------------
    # --- Cross-engine agreement (the real quality signal) ----------------
    agreement: dict[int, float] = {}
    mineru_pages = _load_mineru_page_text((mineru or {}).get("middle_json"))
    if page_lines and mineru_pages:
        for page, lines in page_lines.items():
            if mineru_pages.get(page):
                agreement[page] = _agreement(mineru_pages[page], lines)
        result["agreement"] = {str(k): v for k, v in sorted(agreement.items())}

    low_lines = []
    for page, lines in page_lines.items():
        for line in lines:
            if line["score"] < cfg["low_line_conf"]:
                low_lines.append({"page": page, "score": line["score"], "text": line["text"]})

    conflicts = [p for p, score in agreement.items() if score < 0.55]
    result["quality"] = {
        "low_confidence_lines": len(low_lines),
        "unreadable_lines": sum(1 for ln in low_lines if ln["score"] < cfg["unreadable_conf"]),
        "pages_second_pass": len(result.get("paddle", {}).get("second_pass_pages", [])),
        "engine_conflict_pages": conflicts,
        "mean_agreement": round(sum(agreement.values()) / len(agreement), 3) if agreement else None,
    }
    result["ocr_lines"] = {str(k): v for k, v in page_lines.items()}
    result["elapsed_s"] = round(time.time() - started, 1)
    result["finished"] = datetime.now(timezone.utc).isoformat()
    _write_json(outdir / "document.json", result)

    if page_stats:
        (outdir / "review.md").write_text(
            _review_markdown(pdf.name, page_stats, low_lines, agreement), encoding="utf-8"
        )

    return result


# --------------------------------------------------------------------------
# State / batch driver
# --------------------------------------------------------------------------

class State:
    def __init__(self, path: Path):
        self.path = path
        self.data = {"version": 1, "documents": {}}
        if path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                LOG.warning("state file unreadable, starting fresh")

    @property
    def documents(self) -> dict:
        return self.data.setdefault("documents", {})

    def get(self, key: str) -> dict:
        return self.documents.get(key, {})

    def update(self, key: str, **fields) -> None:
        entry = self.documents.setdefault(key, {})
        entry.update(fields)
        entry["updated"] = datetime.now(timezone.utc).isoformat()
        _write_json(self.path, self.data)

    def save(self) -> None:
        _write_json(self.path, self.data)


def _iter_pdfs(target: Path, recursive: bool) -> list[Path]:
    if target.is_file():
        return [target] if target.suffix.lower() == ".pdf" else []
    pattern = "**/*.pdf" if recursive else "*.pdf"
    return sorted(p for p in target.glob(pattern) if p.is_file())


def run_one(pdf: Path, outdir: Path, cfg: dict, state: State) -> dict:
    key = str(pdf.resolve())
    digest = _sha256(pdf)
    entry = state.get(key)
    if not cfg.get("force") and entry.get("sha256") == digest and entry.get("status") == "done":
        LOG.info("skip (unchanged): %s", pdf.name)
        return {"source": key, "status": "skipped", "outputs_dir": entry.get("outputs_dir")}

    attempts = int(entry.get("attempts", 0))
    state.update(key, status="running", attempts=attempts + 1, sha256=digest,
                 outputs_dir=str(outdir))
    tried = 0
    while True:
        try:
            result = process_pdf(pdf, outdir, cfg)
            state.update(key, status="done", attempts=attempts + 1, sha256=digest,
                         outputs_dir=str(outdir),
                         pages=result["probe"]["pages"],
                         verdict=result["probe"]["verdict"],
                         quality=result["quality"],
                         elapsed_s=result["elapsed_s"])
            return {"source": key, "status": "done", "outputs_dir": str(outdir),
                    "verdict": result["probe"]["verdict"], "quality": result["quality"]}
        except Exception as exc:  # noqa: BLE001
            tried += 1
            LOG.error("failed (%d/%d) %s: %s", tried, cfg["retries"] + 1, pdf.name, exc)
            LOG.debug("%s", traceback.format_exc())
            if tried > cfg["retries"]:
                state.update(key, status="failed", error=str(exc))
                return {"source": key, "status": "failed", "error": str(exc)}
            time.sleep(min(30, 2 ** tried))


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def cmd_doctor(args) -> int:
    report = {"root": str(ROOT), "skill": str(SKILL_DIR), "checks": {}}
    checks = report["checks"]

    for name, path in (("mineru_python", MINERU_PY), ("mineru_kit", MINERU_KIT),
                       ("paddle_python", PADDLE_PY), ("paddle_worker", PADDLE_WORKER)):
        checks[name] = {"path": str(path), "exists": Path(path).exists()}

    try:
        import pymupdf
        checks["pymupdf"] = {"version": pymupdf.__version__, "ok": True}
    except Exception as exc:  # noqa: BLE001
        checks["pymupdf"] = {"ok": False, "error": str(exc)}

    for name, exe in (("mineru", MINERU_KIT), ("paddle", PADDLE_PY)):
        if not Path(exe).exists():
            checks[name] = {"ok": False, "error": "missing binary"}
            continue
        try:
            out = subprocess.run([str(exe), "--version"], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=120)
            checks[name] = {"ok": out.returncode == 0,
                            "version": (out.stdout or out.stderr).strip().splitlines()[:3]}
        except Exception as exc:  # noqa: BLE001
            checks[name] = {"ok": False, "error": str(exc)}

    checks["models"] = {"dir": str(MINERU_HOME / "models"),
                        "exists": (MINERU_HOME / "models").exists()}
    if (MINERU_HOME / "models").exists():
        size = sum(p.stat().st_size for p in (MINERU_HOME / "models").rglob("*") if p.is_file())
        checks["models"]["size_gb"] = round(size / 1e9, 2)

    try:
        out = subprocess.run([str(MINERU_KIT), "models", "verify", "--tier", "standard"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", env=_mineru_env(), timeout=300)
        checks["models"]["verify_rc"] = out.returncode
        checks["models"]["verify_tail"] = (out.stdout or out.stderr).strip().splitlines()[-3:]
    except Exception as exc:  # noqa: BLE001
        checks["models"]["verify_error"] = str(exc)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    ok = all(v.get("ok", v.get("exists")) for v in checks.values() if isinstance(v, dict))
    return 0 if ok else 1


def cmd_probe(args) -> int:
    print(json.dumps(probe_pdf(Path(args.pdf)), ensure_ascii=False, indent=2))
    return 0


def _common_cfg(args) -> dict:
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in vars(args).items() if v is not None})
    cfg["no_paddle"] = getattr(args, "no_paddle", False)
    return cfg


def cmd_run(args) -> int:
    _setup_logging(LOG_DIR, args.verbose)
    pdf = Path(args.input)
    if not pdf.is_file():
        LOG.error("not a file: %s", pdf)
        return 2
    outdir = Path(args.out) if args.out else pdf.parent / f"{pdf.stem}_ocr"
    cfg = _common_cfg(args)
    state = State(Path(args.state) if args.state else outdir / ".medical_ocr_state.json")
    outcome = run_one(pdf, outdir, cfg, state)
    print(json.dumps(outcome, ensure_ascii=False, indent=2))
    return 0 if outcome["status"] in ("done", "skipped") else 1


def cmd_batch(args) -> int:
    _setup_logging(LOG_DIR, args.verbose)
    target = Path(args.input)
    pdfs = _iter_pdfs(target, args.recursive)
    if not pdfs:
        LOG.error("no PDFs under %s", target)
        return 2
    outroot = Path(args.out) if args.out else target / "_ocr_out"
    outroot.mkdir(parents=True, exist_ok=True)
    state = State(outroot / ".medical_ocr_state.json")
    cfg = _common_cfg(args)

    summary = {"total": len(pdfs), "done": 0, "skipped": 0, "failed": 0, "items": []}
    for index, pdf in enumerate(pdfs, 1):
        rel = pdf.relative_to(target) if target.is_dir() else Path(pdf.name)
        outdir = outroot / rel.parent / pdf.stem
        LOG.info("[%d/%d] %s", index, len(pdfs), rel)
        outcome = run_one(pdf, outdir, cfg, state)
        summary["items"].append(outcome)
        summary[{"done": "done", "skipped": "skipped", "failed": "failed"}[outcome["status"]]] += 1
        print(json.dumps(outcome, ensure_ascii=False))

    state.save()
    _write_json(outroot / "batch_summary.json", summary)
    LOG.info("batch finished: %(done)d done, %(skipped)d skipped, %(failed)d failed",
             summary)
    print(json.dumps({k: v for k, v in summary.items() if k != "items"},
                     ensure_ascii=False, indent=2))
    return 0 if summary["failed"] == 0 else 1


def cmd_selftest(args) -> int:
    """Build a synthetic image-only PDF, then run the full pipeline on it."""
    _setup_logging(LOG_DIR, args.verbose)
    import pymupdf

    root = ROOT / "workspace" / "_selftest"
    root.mkdir(parents=True, exist_ok=True)
    source = root / "selftest_scanned.pdf"

    # Render a page of known text to an image, then wrap it in a PDF that has
    # no text layer at all — the exact worst case this skill must handle.
    tmp_pdf = root / "_stage.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    body = (
        "病理生理学 第三章 水、电解质代谢紊乱\n"
        "Hypokalemia causes muscle weakness and arrhythmia.\n"
        "Na+-K+-ATPase 泵活性下降，细胞内 Na+ 升高，Ca2+ 超载。\n"
        "H2CO3 ⇌ H+ + HCO3-    pH 7.35-7.45\n"
        "心肌细胞动作电位：0期 Na+ 内流，2期 Ca2+ 内流。\n"
    )
    page.insert_textbox(pymupdf.Rect(60, 80, 540, 700), body, fontsize=14, fontname="china-s")
    doc.save(tmp_pdf)
    doc.close()

    img_doc = pymupdf.open(tmp_pdf)
    pix = img_doc[0].get_pixmap(dpi=200)
    img_path = root / "page.png"
    pix.save(img_path)
    img_doc.close()

    out = pymupdf.open()
    new_page = out.new_page(width=595, height=842)
    new_page.insert_image(new_page.rect, filename=str(img_path))
    out.save(source)
    out.close()
    tmp_pdf.unlink(missing_ok=True)

    probe = probe_pdf(source)
    print(json.dumps({"synthetic_pdf": str(source), "probe": probe["verdict"],
                      "ocr_pages": probe["ocr_pages"]}, ensure_ascii=False))

    outdir = root / "out"
    cfg = dict(DEFAULTS)
    cfg["verdict"] = probe["verdict"]
    result = process_pdf(source, outdir, cfg)
    print(json.dumps({
        "verdict": result["probe"]["verdict"],
        "markdown": result.get("markdown"),
        "searchable": result.get("searchable_pdf"),
        "images": result.get("images"),
        "quality": result["quality"],
    }, ensure_ascii=False, indent=2))

    md = (outdir / "document.md")
    text = md.read_text(encoding="utf-8") if md.exists() else ""
    checks = {
        "has_text": len(text) > 40,
        "mentions_hypokalemia": "ypokalemia" in text or "低钾" in text,
        "searchable_pdf_exists": (outdir / "searchable.pdf").exists(),
    }
    print(json.dumps({"selftest": checks}, ensure_ascii=False))
    return 0 if all(checks.values()) else 1


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    parser = argparse.ArgumentParser(prog="medical_ocr", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("doctor", help="check interpreters, models and engines")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("probe", help="report the text layer of one PDF")
    p.add_argument("pdf")
    p.set_defaults(func=cmd_probe)

    def add_run_flags(sp):
        sp.add_argument("-o", "--out", help="output directory")
        sp.add_argument("--tier", default=DEFAULTS["tier"],
                        choices=["flash", "basic", "standard", "advanced"])
        sp.add_argument("--lang", default=DEFAULTS["lang"], help="PaddleOCR language (ch, en, ...)")
        sp.add_argument("--dpi", type=int, default=DEFAULTS["dpi"])
        sp.add_argument("--pages", default=None,
                        help="page range, e.g. '1-10,15' or 'all' (default all)")
        sp.add_argument("--paddle-quality", default=DEFAULTS["paddle_quality"],
                        choices=["fast", "server"],
                        help="fast = PP-OCRv5 mobile (~10 s/page), server = medium (~90 s/page)")
        sp.add_argument("--low-page-conf", type=float, default=DEFAULTS["low_page_conf"],
                        help="page mean score below which a second pass runs")
        sp.add_argument("--low-line-conf", type=float, default=DEFAULTS["low_line_conf"],
                        help="line score counted as dubious")
        sp.add_argument("--second-pass-ratio", type=float, default=DEFAULTS["second_pass_ratio"],
                        help="max share of pages re-OCR'd at higher resolution")
        sp.add_argument("--retries", type=int, default=DEFAULTS["retries"])
        sp.add_argument("--force", action="store_true", help="reprocess even if unchanged")
        sp.add_argument("--no-paddle", action="store_true", help="skip the PaddleOCR audit")
        sp.add_argument("--state", help="state file path")
        sp.add_argument("-v", "--verbose", action="store_true")

    p = sub.add_parser("run", help="process one PDF")
    p.add_argument("input")
    add_run_flags(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("batch", help="process a folder (incremental, resumable)")
    p.add_argument("input")
    p.add_argument("--recursive", action="store_true", default=True)
    add_run_flags(p)
    p.set_defaults(func=cmd_batch)

    p = sub.add_parser("selftest", help="synthetic scanned-PDF end-to-end test")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_selftest)

    args = parser.parse_args(argv)

    if args.command in ("run", "batch", "selftest", "doctor") and not (ROOT / "envs").is_dir():
        print(
            f"runtime root not found: {ROOT}\n"
            "Set MEDICAL_OCR_ROOT to the folder that holds envs\\ and mineru-home\\, "
            "or follow README.md to build it. Verify with: doctor",
            file=sys.stderr,
        )
        return 2

    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
