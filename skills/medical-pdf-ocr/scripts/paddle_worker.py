"""PaddleOCR worker — runs inside the dedicated PaddlePaddle virtualenv.

Contract: read one JSON request object, write one JSON response object.
No floating logs on stdout; stdout carries only the JSON payload.

Request:
    {"images": ["C:/a.png", ...], "lang": "ch", "device": "cpu",
     "use_textline_orientation": true, "min_score": 0.0}

Response:
    {"ok": true,
     "results": [{"image": "...", "lines": [{"text": "...", "score": 0.97,
                                             "box": [[x,y], ...]}],
                  "mean_score": 0.94, "engine": "PaddleOCR 3.x",
                  "models": {...}}],
     "errors": [{"image": "...", "error": "..."}]}

This worker performs recognition only. It never rewrites, corrects,
completes or guesses text. Whatever the model returns is what is emitted.
"""

from __future__ import annotations

import json
import os
import sys
import traceback

# PaddleX/PaddleOCR model hosting: HuggingFace is unreachable on many mainland
# networks, so default to ModelScope unless the caller overrides it.
os.environ.setdefault("PADDLE_PDX_MODEL_SOURCE", "modelscope")
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("GLOG_minloglevel", "3")
os.environ.setdefault("FLAGS_call_stack_level", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

# PaddlePaddle 3.3.1 oneDNN kernels raise
# "ConvertPirAttribute2RuntimeAttribute not support" on current desktop CPUs.
# Turning oneDNN off costs little accuracy and removes the hard failure.
os.environ.setdefault("FLAGS_use_mkldnn", "0")

# Keep the ~150 MB of PaddleOCR model weights out of the user profile.
_pdx_cache = os.environ.get("PADDLE_PDX_CACHE_HOME")
if not _pdx_cache:
    _root = os.environ.get("MEDICAL_OCR_ROOT") or os.path.join(
        os.path.expanduser("~"), "medical-ocr"
    )
    if not os.path.isdir(_root) and os.path.isdir(r"D:\medical-ocr"):
        _root = r"D:\medical-ocr"
    _pdx_cache = os.path.join(_root, "paddlex-cache")
os.environ["PADDLE_PDX_CACHE_HOME"] = _pdx_cache

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _quiet() -> None:
    """Silence framework chatter that would corrupt the JSON channel."""
    for name in ("ppocr", "paddle", "paddlex"):
        import logging

        logging.getLogger(name).setLevel(logging.ERROR)


def _poly_to_list(poly):
    try:
        return [[float(p[0]), float(p[1])] for p in poly]
    except Exception:
        return []


def _extract(result):
    """Normalise a PaddleOCR 3.x result object into plain dicts."""
    texts, scores, polys = [], [], []
    for key in ("rec_texts", "rec_scores", "rec_polys"):
        try:
            value = result[key]
        except Exception:
            value = None
        if value is None:
            try:
                value = getattr(result, key)
            except Exception:
                value = None
        if value is None:
            continue
        if key == "rec_texts":
            texts = list(value)
        elif key == "rec_scores":
            scores = [float(x) for x in value]
        else:
            polys = list(value)

    if not polys:
        try:
            polys = list(result["dt_polys"])
        except Exception:
            polys = []

    lines = []
    for i, text in enumerate(texts):
        text = str(text)
        if not text.strip():
            continue  # watermark artefacts and empty detections carry no content
        score = scores[i] if i < len(scores) else 0.0
        box = _poly_to_list(polys[i]) if i < len(polys) else []
        lines.append({"text": text, "score": round(score, 4), "box": box})
    return lines


def main() -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        print(json.dumps({"ok": False, "error": "empty request"}, ensure_ascii=False))
        return 2
    request = json.loads(raw)

    images = request.get("images") or []
    lang = request.get("lang") or "ch"
    device = request.get("device") or "cpu"
    min_score = float(request.get("min_score") or 0.0)
    orientation = bool(request.get("use_textline_orientation", True))
    quality = request.get("quality") or "fast"

    response = {"ok": True, "results": [], "errors": []}

    try:
        _quiet()
        from paddleocr import PaddleOCR

        kwargs = dict(
            lang=lang,
            enable_mkldnn=False,
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=orientation,
        )
        if quality == "fast":
            # PP-OCRv5 mobile: ~10 s/page on this CPU vs ~90 s/page for the
            # default medium models. PaddleOCR's job here is a confidence
            # cross-check, and MinerU already produces the primary text, so
            # the mobile models are the right trade.
            kwargs.update(
                ocr_version="PP-OCRv5",
                text_detection_model_name="PP-OCRv5_mobile_det",
                text_recognition_model_name="PP-OCRv5_mobile_rec",
            )
        try:
            ocr = PaddleOCR(device=device, **kwargs)
        except TypeError:
            # Older builds do not accept `device`.
            ocr = PaddleOCR(**kwargs)
        response["quality"] = quality
    except Exception as exc:  # noqa: BLE001
        response["ok"] = False
        response["errors"].append(
            {"image": None, "error": f"init failed: {exc}",
             "traceback": traceback.format_exc(limit=4)}
        )
        print(json.dumps(response, ensure_ascii=False))
        return 1

    for image in images:
        if not os.path.exists(image):
            response["errors"].append({"image": image, "error": "missing file"})
            continue
        try:
            output = ocr.predict(input=image)
            lines = []
            for item in output:
                lines.extend(_extract(item))
            lines = [ln for ln in lines if ln["score"] >= min_score]
            scores = [ln["score"] for ln in lines]
            response["results"].append(
                {
                    "image": image,
                    "lines": lines,
                    "mean_score": round(sum(scores) / len(scores), 4) if scores else 0.0,
                    "min_score": round(min(scores), 4) if scores else 0.0,
                    "engine": "PaddleOCR 3.x",
                }
            )
        except Exception as exc:  # noqa: BLE001
            response["errors"].append(
                {"image": image, "error": str(exc),
                 "traceback": traceback.format_exc(limit=3)}
            )

    print(json.dumps(response, ensure_ascii=False))
    return 0 if response["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
