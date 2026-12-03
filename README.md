# medical-pdf-ocr

Agent skills for turning **scanned medical courseware into searchable, structured text** — local only, no API calls, no per-page fees, nothing uploaded.

Built for the real-world case: a lecture deck exported from a classroom platform as 100+ page images, zero text layer, diagrams and formulas everywhere.

```
scanned PDF ──► text-layer probe ──┬── digital ──► MinerU (txt mode) ──┐
                                   │                                   │
                                   └── image-only ─► MinerU (ocr mode) ─┤
                                                     PaddleOCR (conf) ──┤
                                                                        ▼
                                              ┌─────────────────────────┴──────────┐
                                              │ document.md   (tables=HTML, $$=TeX) │
                                              │ document.json (per-line confidence) │
                                              │ searchable.pdf(invisible text layer)│
                                              │ images/       (figures, referenced) │
                                              │ review.md     (what to verify)      │
                                              └─────────────────────────────────────┘
```

## What's in here

| Skill | Role |
| --- | --- |
| [`medical-pdf-ocr`](skills/medical-pdf-ocr/SKILL.md) | The pipeline: probe → OCR → merge → 4 output formats, batch/resume/retry |
| [`paddleocr`](skills/paddleocr/SKILL.md) | Thin local wrapper for per-line confidence scoring and cross-checks |

The third piece, the official [MinerU skill](https://github.com/opendatalab/MinerU/tree/master/skills/mineru), is maintained upstream under AGPL-3.0 and is **not** vendored here. Install it from the source repo.

## Design rules (enforced in code, not just documented)

- **Measure before OCR.** Every page is scored for meaningful character count and replacement-character ratio. Digital pages are extracted as text; only image-only pages reach OCR. OCR-ing a text PDF wastes minutes per page and *lowers* accuracy.
- **Never invent text.** Engines' output is written verbatim. Low-confidence lines get a second pass at higher resolution — nothing is "polished", "corrected", or completed. Lines still unreadable are reported as unreadable.
- **Never touch the source.** Output goes to a separate directory. The original PDF is opened read-only.
- **Keep the diagrams.** Figures are extracted to `images/` and Markdown links are rewritten so they resolve from the output root.

## Requirements

- Windows 10/11 (Linux/macOS works; paths and `.exe` suffixes differ)
- Python 3.11–3.14 (3.13 tested)
- ~4 GB disk for virtualenvs + models
- Optional: any modern GPU. MinerU uses DirectML on Windows; CPU fallback is fine at ~4 s/page on `basic` tier.

## Install

### 1. Runtime root

Pick a folder for environments, models and logs. This guide uses `D:\medical-ocr`; anywhere works if you set `MEDICAL_OCR_ROOT`.

```powershell
$env:MEDICAL_OCR_ROOT = "D:\medical-ocr"
New-Item -ItemType Directory -Force "$env:MEDICAL_OCR_ROOT\envs","$env:MEDICAL_OCR_ROOT\workspace"
```

### 2. MinerU environment

```powershell
python -m venv "$env:MEDICAL_OCR_ROOT\envs\mineru"
& "$env:MEDICAL_OCR_ROOT\envs\mineru\Scripts\python.exe" -m pip install -U "mineru>=4.0,<5" -i https://pypi.org/simple
& "$env:MEDICAL_OCR_ROOT\envs\mineru\Scripts\python.exe" -m pip install pymupdf -i https://pypi.org/simple
```

`pymupdf` is needed for probing, page rendering and writing the invisible text layer.

Model weights (~2 GB) — **use ModelScope if huggingface.co is unreachable**:

```powershell
$env:MINERU_HOME = "$env:MEDICAL_OCR_ROOT\mineru-home"
& "$env:MEDICAL_OCR_ROOT\envs\mineru\Scripts\mineru-kit.exe" models download --tier standard --source modelscope
& "$env:MEDICAL_OCR_ROOT\envs\mineru\Scripts\mineru-kit.exe" models verify --tier standard
```

### 3. PaddleOCR environment

```powershell
python -m venv "$env:MEDICAL_OCR_ROOT\envs\paddle"
& "$env:MEDICAL_OCR_ROOT\envs\paddle\Scripts\python.exe" -m pip install paddlepaddle==3.3.1 paddleocr -i https://pypi.org/simple
```

`paddlepaddle` is often missing from mainland mirrors — use the official index.

### 4. Skills

```powershell
git clone https://github.com/<you>/medical-pdf-ocr.git
Copy-Item -Recurse medical-pdf-ocr\skills\* "$env:USERPROFILE\.codex\skills\"
```

### 5. Environment variables (persist them)

```powershell
$root = $env:MEDICAL_OCR_ROOT
[Environment]::SetEnvironmentVariable('MEDICAL_OCR_ROOT',   $root, 'User')
[Environment]::SetEnvironmentVariable('MINERU_HOME',        "$root\mineru-home", 'User')
[Environment]::SetEnvironmentVariable('MINERU_MODEL_SOURCE','modelscope', 'User')
[Environment]::SetEnvironmentVariable('MINERU_TELEMETRY_DISABLED','1', 'User')
[Environment]::SetEnvironmentVariable('PADDLE_PDX_MODEL_SOURCE','modelscope', 'User')
[Environment]::SetEnvironmentVariable('PADDLE_PDX_CACHE_HOME',"$root\paddlex-cache", 'User')
($userPath = [Environment]::GetEnvironmentVariable('Path','User')) | Out-Null
[Environment]::SetEnvironmentVariable('Path', "$userPath;$root\envs\mineru\Scripts", 'User')
```

### 6. Verify

```powershell
& "$env:MEDICAL_OCR_ROOT\envs\mineru\Scripts\python.exe" "$env:USERPROFILE\.codex\skills\medical-pdf-ocr\scripts\medical_ocr.py" doctor
```

Every entry must be `ok: true` and `models.verify_rc` must be `0`.

## Usage

```powershell
$PY  = "$env:MEDICAL_OCR_ROOT\envs\mineru\Scripts\python.exe"
$CLI = "$env:USERPROFILE\.codex\skills\medical-pdf-ocr\scripts\medical_ocr.py"

# one file
& $PY $CLI run "lecture.pdf"

# a whole course folder: recursive, incremental, resumable
& $PY $CLI batch "D:\courses\pathophysiology" -o "$env:MEDICAL_OCR_ROOT\workspace\patho"

# formula/table heavy chapters, better quality at ~10x the time
& $PY $CLI run "chapter3.pdf" --tier standard --pages 1-30

# just check whether a PDF even needs OCR
& $PY $CLI probe "suspect.pdf"
```

| Flag | Effect |
| --- | --- |
| `--tier basic` | default, ~4 s/page |
| `--tier standard` | +VLM, ~40 s/page, best formulas/tables |
| `--tier flash` | fastest, preview only |
| `--paddle-quality fast` | PP-OCRv5 mobile, ~10 s/page (default) |
| `--paddle-quality server` | medium models, ~90 s/page |
| `--pages 1-10,15` | partial run |
| `--dpi 300` | small print / poor scans |
| `--no-paddle` | skip the confidence audit |
| `--force` | ignore the incremental cache |

## Output

```
<outdir>/
├── document.md     tables as HTML, formulas as $...$, figures as ![](images/...)
├── document.json   probe result + every OCR line with box and score + both passes
├── searchable.pdf  original visuals + invisible selectable text layer
├── review.md       low-confidence lines and engine-disagreement pages
├── images/         extracted figures
└── .work/          intermediates, safe to delete
```

Read `document.json → quality.engine_conflict_pages` first. Those are pages where MinerU and PaddleOCR read the same page too differently — one of them is wrong, so verify before citing.

## Field notes

These cost hours to discover; they are the reason the code looks the way it does.

**MinerU is 4.x now.** Tutorials showing `mineru[pipeline]`, `mineru[vlm]`, `--backend` are obsolete. The current interface is `mineru-kit parse <pdf> -o <dir> -f zip --tier <tier> --ocr-mode <txt|ocr|auto>`, which emits `markdown.md` + `middle_json.json` + `images/` in one pass.

**basic tier is the right default.** Measured on a 114-page deck: ~4 s/page vs ~40 s/page on `standard`. Whole course in 8 minutes instead of 76. Quality delta on ordinary slides is small; on blurry scans `basic` can mangle formula LaTeX, so switch to `standard` for those pages.

**paddlepaddle 3.3.1 oneDNN is broken on recent desktop CPUs** — `ConvertPirAttribute2RuntimeAttribute not support [pir::ArrayAttribute<pir::DoubleAttribute>]` on any inference. Disabling PIR does not help. The only working combination is `FLAGS_use_mkldnn=0` + `enable_mkldnn=False`, which costs speed: default medium models then take ~90 s/page. Hence PP-OCRv5 mobile (~10 s/page) as the default.

**Never let the engine write its own text layer.** PyMuPDF's `insert_text` at small sizes emits per-glyph positioning, so `Na+-K+-ATPase` extracts as `N a + - K +` and search silently fails. `TextWriter` with width-fitted font size keeps real glyph advances.

**OCRmyPDF is not used.** On Windows it needs Tesseract *and* Ghostscript as native installs, and it would re-run OCR we already have. Stamping the layer ourselves with PyMuPDF is one dependency fewer and keeps per-line confidence.

## Limitations

- `basic` tier mangles formula LaTeX on genuinely blurry scans. Use `standard`.
- Mobile OCR scores are overconfident: a badly blurred page still averages ~0.92. Do not treat confidence alone as proof of quality — that is why the cross-engine agreement check exists.
- The agreement check compares whole pages, so a single wrong formula can hide inside a 0.93 page.
- Spaces inside Latin/chemical strings (`Na + - K +`) are genuine model output, preserved deliberately. Raising `--dpi` is the honest fix; rewriting them would be fabrication.

## License

**AGPL-3.0.** This project is licensed under the GNU Affero General Public License v3.0 — not because of a preference, but because it depends on AGPL-3.0 components at runtime (PyMuPDF for text-layer handling, MinerU for layout parsing). Distributing the pipeline under a looser license would misrepresent those obligations. See [NOTICE](NOTICE) for the component breakdown.

If you need this pipeline in a context where AGPL is unacceptable, the AGPL pieces can be replaced: PyMuPDF by pdfium, MinerU by a commercial layout service. The orchestration layer itself carries no such restriction.

中文说明见 [README.zh-CN.md](README.zh-CN.md)。
