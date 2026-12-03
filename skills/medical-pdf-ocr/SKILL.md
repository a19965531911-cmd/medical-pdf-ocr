---
name: medical-pdf-ocr
description: 本地 PDF OCR 与医学课件解析流水线（MinerU + PaddleOCR，全离线、无 API 费用）。当任务涉及纯图片/扫描版 PDF、医学教材或课件截图、需要文字层/可搜索 PDF、需要识别表格/公式/希腊字母/上下标/化学式、需要保留机制图并在 Markdown 中引用、或需要批量处理整个 PDF 文件夹时，优先使用本技能，而不是直接用 pypdf/pdfplumber/普通文本提取工具。
license: AGPL-3.0
---

# Medical PDF OCR

把医学课件、扫描教材、图片型讲义转成可检索、可引用的结构化资料。全流程本地推理，不联网调 API，不产生费用，不上传任何文件。

## 核心原则（先读这段）

1. **不覆盖源文件。** 输出永远写到独立目录，源 PDF 只读。
2. **先判断文字层，再决定是否 OCR。** 逐页测量有效字符数与乱码率，纯图片页才走 OCR，有文字层的页面直接抽取。不要对所有 PDF 无脑 OCR。
3. **不编造。** 引擎返回什么就写什么。低置信度做二次识别（提高 DPI + 灰度/锐化），仍然读不出的标注为「无法确认」，绝不猜测、不补全、不做"顺手纠正"。
4. **机制图必须保留。** MinerU 抽出的图片复制到 `images/`，Markdown 内的 `![](images/xxx.jpg)` 引用保持可解析。

## 环境

`$ROOT` 指运行根目录，默认 `D:\medical-ocr`，可用环境变量 `MEDICAL_OCR_ROOT` 覆盖。脚本会按 `MEDICAL_OCR_ROOT` → `D:\medical-ocr` → `~/medical-ocr` → `%LOCALAPPDATA%\medical-ocr` 的顺序自动探测，找不到就报错退出。

| 项 | 路径（相对 `$ROOT`） |
| --- | --- |
| 编排解释器（含 PyMuPDF） | `envs\mineru\Scripts\python.exe` |
| MinerU 命令 | `envs\mineru\Scripts\mineru-kit.exe` |
| PaddleOCR 解释器 | `envs\paddle\Scripts\python.exe` |
| MinerU 模型 | `mineru-home\models`（basic+standard 档约 2.1 GB） |
| PaddleOCR 模型 | `paddlex-cache` |
| 日志 | `logs\medical-ocr-YYYYMMDD.log` |

判断状态是否正常，先跑：

```bash
<ROOT>/envs/mineru/Scripts/python.exe <SKILL_DIR>/scripts/medical_ocr.py doctor
```

`checks` 里每一项都要是 `ok: true` / `exists: true`，`models.verify_rc` 必须是 0。异常先看 `references/troubleshooting.md`。

## 主流程

### 单文件

```bash
<ROOT>/envs/mineru/Scripts/python.exe <SKILL_DIR>/scripts/medical_ocr.py run "课件.pdf" -o "<ROOT>/workspace/课件"
```

### 整批（增量 + 断点续传）

```bash
<ROOT>/envs/mineru/Scripts/python.exe <SKILL_DIR>/scripts/medical_ocr.py batch "<课程目录>" -o "<ROOT>/workspace/病生"
```

`batch` 会递归扫描，用 SHA-256 判断文件是否变过：没变就跳过（增量），中断后重跑只补未完成的（断点续传），每个文件失败自动重试 2 次（指数退避）。进度写在 `_ocr_out/.medical_ocr_state.json`。

### 只看文字层，不做识别

```bash
... medical_ocr.py probe "可疑文件.pdf"
```

### 产物结构

```
<输出目录>/
├── document.md       # 正文，表格=HTML，公式=LaTeX，图片=![](images/..)
├── document.json     # 探针结果 + 每行文字的框/置信度 + 双通道原文
├── searchable.pdf    # 带不可见文字层的可搜索 PDF
├── review.md         # 低置信度复核清单（页码 + 原文）
├── images/           # 抽出的原始图片（机制图、切片图、表格截图）
└── .work/            # 中间产物，可删
```

## 参数怎么选

| 场景 | 参数 |
| --- | --- |
| 默认（课件、讲义、成段文字） | `--tier basic`（实测约 4 秒/页） |
| 表格多、公式密集、版面复杂 | `--tier standard`（实测约 40 秒/页，含 VLM） |
| 只要快，草稿/预览 | `--tier flash`（质量最低，不要当最终稿） |
| 老扫描件、模糊、双栏 | `--tier advanced`（最慢） |
| 中文为主、含英文术语 | `--lang ch`（默认，中英混排） |
| 全英文资料 | `--lang en` |
| 低质量扫描、字小 | `--dpi 300` |
| 置信度复核用更高精度模型 | `--paddle-quality server`（约 90 秒/页，默认 fast 约 10 秒/页） |
| 跳过置信度复核（快） | `--no-paddle` |
| 只跑部分页 | `--pages 1-10,15` |
| 强制重跑 | `--force` |

**档位怎么定：** 114 页课件在 `basic` 档约 8 分钟跑完，`standard` 约 76 分钟。批量解剖整门课时先用 `basic` 全跑一遍，对含表格/公式的重点章节再单独用 `standard` 重跑到另一个输出目录。不要为了"质量更好"无脑上 `standard`，那是十几倍的等待。

**不要用** `--remote`：那是 MinerU 官方云服务，会把文件上传出去并计费。本技能默认全本地。

## 结果怎么读

- **`document.md` 是主产物。** 表格是 HTML `<table>`，公式是 `$...$` / `$$...$$`，上下标和希腊字母按 LaTeX 保留。转 Word/PPT 时按需转换，不要改字符。
- **`review.md` 是质检单。** 置信度低于 0.55 的行都列在里面。给用户交付时，如果 `quality.low_confidence_lines` 大于页面数×3，提醒用户抽查。
- **`document.json` 是追溯依据。** `ocr_lines` 里每行都带 `score` 和两次识别的原文（`passes`），有争议时以它为准。
- **`searchable.pdf`** 用于在阅读器里 Ctrl+F 检索，视觉上与原文件一致（文字层透明）。

## 硬性禁止

- 禁止把 OCR 结果交给模型"润色""补全""纠正错别字"后再写入 `document.md`。
- 禁止在未跑 `probe` 的情况下假设 PDF 是扫描件。
- 禁止覆盖、移动、删除用户原始 PDF。
- 禁止为了省事跳过失败重试后直接声称处理成功；失败要在汇报里明说。

## 已踩过的坑（不要重复调查）

- `mineru[pipeline]` / `mineru[vlm]` 是 3.x 的旧写法；当前 4.3.0 用 `--tier` 和 `--ocr-mode`。
- MinerU 模型默认从 HuggingFace 下载，本机不可达，必须 `MINERU_MODEL_SOURCE=modelscope`（脚本已内置）。
- PaddlePaddle 3.3.1 的 oneDNN 在部分 CPU 上报 `ConvertPirAttribute2RuntimeAttribute not support`，必须 `enable_mkldnn=False`（脚本已内置）。
- 沙箱内 DirectML 可能不可用，MinerU 会退回 CPU（约 4.5 秒/页）；这是环境限制，不是安装错误。
