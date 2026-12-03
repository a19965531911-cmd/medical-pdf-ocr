# medical-pdf-ocr

把**扫描版医学课件**变成可检索、可引用的结构化文本。全本地推理，不调用任何 API，不按页计费，不上传任何文件。

针对真实场景设计：从课堂平台导出的 100+ 页图片型课件，零文字层，满屏机制图与公式。

```
扫描 PDF ──► 文字层探测 ──┬── 有文字层 ──► MinerU (txt 模式) ──┐
                          │                                  │
                          └── 纯图片 ───► MinerU (ocr 模式) ──┤
                                          PaddleOCR (置信度) ─┤
                                                             ▼
                                    ┌────────────────────────┴───────────┐
                                    │ document.md   表格=HTML，公式=LaTeX │
                                    │ document.json 逐行置信度与坐标      │
                                    │ searchable.pdf 隐形文字层可搜索     │
                                    │ images/        机制图，已建引用     │
                                    │ review.md      待人工复核清单       │
                                    └────────────────────────────────────┘
```

## 包含两个技能

| 技能 | 作用 |
| --- | --- |
| [`medical-pdf-ocr`](skills/medical-pdf-ocr/SKILL.md) | 主流水线：探测 → OCR → 合并 → 四种输出，支持批量/续跑/重试 |
| [`paddleocr`](skills/paddleocr/SKILL.md) | PaddleOCR 本地薄封装，提供逐行置信度与交叉验证 |

第三个组件是 [MinerU 官方 Skill](https://github.com/opendatalab/MinerU/tree/master/skills/mineru)，由上游以 AGPL-3.0 维护，**不在本仓库重复分发**，请从源仓库安装。

## 四条硬规则（写在代码里，不只是文档）

- **先判断再 OCR。** 逐页统计有效字符数与乱码率。有文字层的页面直接抽取，只有纯图片页才进 OCR。对文字型 PDF 无脑 OCR 既浪费几分钟一页，还会让准确率下降。
- **绝不编造。** 引擎输出原样落盘。低置信度行会用更高分辨率做二次识别，但绝不做"润色""纠错""补全"。两次都读不出的，如实标注为无法确认。
- **绝不碰源文件。** 所有输出写到独立目录，原始 PDF 只读打开。
- **机制图必须留下。** 图片抽到 `images/`，Markdown 引用改写到能从输出根目录解析。

## 环境要求

- Windows 10/11（Linux/macOS 同样可用，路径与 `.exe` 后缀不同）
- Python 3.11–3.14（3.13 实测通过）
- 约 4 GB 磁盘用于虚拟环境与模型
- 可选 GPU。Windows 上 MinerU 走 DirectML；纯 CPU 在 `basic` 档约 4 秒/页，够用

## 安装

完整命令见英文版 [README.md](README.md)，六步：建运行根目录 → MinerU 环境 → 模型下载 → PaddleOCR 环境 → 复制技能 → 写入环境变量 → `doctor` 自检。

两个容易卡住的点：

1. **模型必须走 ModelScope**。`huggingface.co` 在不少网络下不可达，`MINERU_MODEL_SOURCE=modelscope` 是硬要求。
2. **`paddlepaddle` 在多数国内镜像缺失**，必须用 `-i https://pypi.org/simple`。

## 用法

```powershell
$PY  = "$env:MEDICAL_OCR_ROOT\envs\mineru\Scripts\python.exe"
$CLI = "$env:USERPROFILE\.codex\skills\medical-pdf-ocr\scripts\medical_ocr.py"

& $PY $CLI run "课件.pdf"                         # 单个文件
& $PY $CLI batch "D:\课程\病理生理学"              # 整门课，递归+增量+可中断续跑
& $PY $CLI run "第3章.pdf" --tier standard        # 公式密集章节
& $PY $CLI probe "可疑文件.pdf"                    # 只看有没有文字层
& $PY $CLI doctor                                 # 环境自检
```

输出固定六项：`document.md`、`document.json`、`searchable.pdf`、`images/`、`review.md`、`.work/`（中间产物，可删）。

**先看 `document.json → quality.engine_conflict_pages`。** 这些页 MinerU 与 PaddleOCR 读法差异过大，必有一个错，引用前必须人工核对。

## 踩过的坑

这几条花了好几个小时，也是代码长成现在这样的原因。

**MinerU 已经是 4.x。** 网上教程里的 `mineru[pipeline]`、`mineru[vlm]`、`--backend` 全部失效。现在的接口是 `mineru-kit parse <pdf> -o <dir> -f zip --tier <tier> --ocr-mode <txt|ocr|auto>`，一次输出 md + json + images。

**默认档位应该是 basic。** 114 页课件实测：`basic` 约 4 秒/页，`standard` 约 40 秒/页。整门课 8 分钟 vs 76 分钟。普通幻灯片质量差距很小；但模糊扫描件上 `basic` 会把公式 LaTeX 写坏，那几页要切 `standard`。

**paddlepaddle 3.3.1 的 oneDNN 在新 CPU 上直接崩** —— 任何推理都抛 `ConvertPirAttribute2RuntimeAttribute not support [pir::ArrayAttribute<pir::DoubleAttribute>]`。关 PIR 也没用。唯一可用组合是 `FLAGS_use_mkldnn=0` + `enable_mkldnn=False`，代价是慢：默认 medium 模型变成 90 秒/页。所以默认换 PP-OCRv5 mobile（10 秒/页）。

**不能让引擎自己写文字层。** PyMuPDF 的 `insert_text` 在小字号下会逐字定位，`Na+-K+-ATPase` 提取出来变成 `N a + - K +`，搜索直接失效。用 `TextWriter` 并按框宽拟合字号，字形推进才正常。

**没有用 OCRmyPDF。** Windows 上它必须额外装 Tesseract 和 Ghostscript 两个原生程序，而且会重复跑一遍我们已经做过的 OCR。用 PyMuPDF 自己盖隐形文字层，少两个依赖，还能保住逐行置信度。

## 已知限制

- `basic` 档在真正模糊的扫描件上会写坏公式 LaTeX，用 `standard`。
- mobile OCR 的置信度偏乐观：严重模糊的页仍能报到 0.92 均值。别把置信度当质量证明，这也是要做交叉验证的原因。
- 一致性比对是整页比对，一页里错一个公式，仍可能藏在 0.93 里。
- 拉丁字母与化学式内部的空格（`Na + - K +`）是模型真实输出，故意保留。提高 `--dpi` 是正当解法，改写它们就是编造。

## 许可证

**AGPL-3.0。** 不是偏好，是因为运行时依赖了 AGPL-3.0 的组件（PyMuPDF 负责文字层，MinerU 负责版面解析）。用更宽松的许可证分发这套流水线，等于掩盖这些义务。各组件归属见 [NOTICE](NOTICE)。

如果你的使用场景不能接受 AGPL，这两个依赖是可替换的：PyMuPDF 换成 pdfium，MinerU 换成商业版面服务。编排层本身没有这个限制。
