---
name: paddleocr
description: 本地 PaddleOCR 3.x 文字识别（中英混排、逐行置信度、坐标框、表格文本）。当需要图片或 PDF 页面的 OCR 文本及其置信度分数、需要判断哪些行识别不可靠、或需要在 MinerU 之外做一次独立识别交叉验证时使用。所有推理本地完成，无 API 费用，不上传文件。
license: AGPL-3.0
---

# PaddleOCR (local)

PaddleOCR 官方仓库（PaddlePaddle/PaddleOCR）不提供 Codex Skill 文件，本 Skill 是对已安装 PaddleOCR 3.8.0 的薄封装，由 `medical-pdf-ocr` 共享同一套环境。

## 何时用

- 需要**逐行置信度**：MinerU 只给文本，PaddleOCR 给 `score`，用来判断哪些行必须复核。
- 需要**交叉验证**：同一页用两个引擎识别，文本差异处即风险点。
- 只要**纯文字**、不要版面/表格结构：PaddleOCR 更快。

需要表格结构、公式转 LaTeX、图片抽取、可搜索 PDF 时，改用 `medical-pdf-ocr`。

## 环境（不要另建环境）

| 项 | 值 |
| --- | --- |
| 解释器 | `D:\medical-ocr\envs\paddle\Scripts\python.exe` |
| 版本 | paddlepaddle 3.3.1 + paddleocr 3.8.0（CPU） |
| 模型缓存 | `D:\medical-ocr\paddlex-cache`（约 140 MB） |
| 模型源 | ModelScope（`PADDLE_PDX_MODEL_SOURCE=modelscope`） |

```bash
D:/medical-ocr/envs/paddle/Scripts/python.exe <SKILL_DIR>/scripts/paddle_ocr_cli.py 图片或.pdf
```

常用：

```bash
# 中英混排（默认就是 ch，覆盖简体中文+英文+数字+符号）
... paddle_ocr_cli.py "课件.pdf" --pages 1-3

# 结构化 JSON（含 box 坐标）
... paddle_ocr_cli.py page.png --json > page.json

# 全英文资料
... paddle_ocr_cli.py paper.pdf --lang en
```

输出格式：文本模式每行 `置信度<TAB>文字`；JSON 模式给出 `lines[{text, score, box}]`，`box` 是四点多边形像素坐标。

## 必须知道的坑

- **oneDNN 会崩**：paddlepaddle 3.3.1 在部分 CPU 上抛 `ConvertPirAttribute2RuntimeAttribute not support`。必须 `enable_mkldnn=False` + `FLAGS_use_mkldnn=0`，本 Skill 脚本已内置，别自己写 `PaddleOCR()`。
- **HuggingFace 不可达**：模型默认从 HF 拉，必须设 `PADDLE_PDX_MODEL_SOURCE=modelscope`。
- **lang=ch 不等于只认中文**：它同时覆盖英文与数字，医学中英混排就用 `ch`，不要用 `en`。
- **不要纠正输出**：`Na + - K +` 这种空格是模型真实输出，不是 bug。要做检索优化只能在消费端处理，不能回写"修正版"当识别结果。
- **没有 GPU**：本机装的是 CPU 版。要上 GPU 需换 `paddlepaddle-gpu`，Windows 轮子不覆盖所有 CUDA 版本，先确认再动。

## 与其他工具的边界

| 需求 | 用什么 |
| --- | --- |
| 医学课件整体解析（版面+表格+公式+图） | `medical-pdf-ocr` |
| 只要文字 + 置信度 | 本 Skill |
| 已有文字层，只想抽文本 | 直接用 PyMuPDF，不必 OCR |
