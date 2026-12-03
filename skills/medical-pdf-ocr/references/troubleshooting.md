# 故障排查

按症状查。每一条都是本机实际踩过的，不要凭猜测改配置。

## `doctor` 报错

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `mineru.executable not found` | PATH 里没有 `D:\medical-ocr\envs\mineru\Scripts` | 重新登录或 `set PATH=%PATH%;D:\medical-ocr\envs\mineru\Scripts`；持久化用 PowerShell `[Environment]::SetEnvironmentVariable('Path',...,'User')` |
| `models.verify_rc != 0` | 模型缺失或损坏 | `D:\medical-ocr\envs\mineru\Scripts\mineru-kit.exe models download --tier standard --source modelscope`，再 `models verify` |
| `pymupdf` 缺失 | 装到了别的解释器 | 必须装进 `D:\medical-ocr\envs\mineru`：`...\python.exe -m pip install pymupdf`（清华源没有这个包，用 `-i https://pypi.org/simple`） |

## MinerU

**下载模型卡住 / 403**
HuggingFace 在本机不可达。必须 `MINERU_MODEL_SOURCE=modelscope`（已写入用户环境变量）。仍失败时试 `HF_ENDPOINT=https://hf-mirror.com` 或直接 `mineru-kit models download --tier standard --source modelscope`。

**`quality_tier_unavailable` / `no_engine`**
对应的档位模型没下全。先 `mineru-kit models show` 看已装组合，再补齐；不要改 `config.yaml` 猜参数。

**DirectML provider unavailable，退回 CPU**
沙箱或驱动层面拿不到 D3D12 设备。功能不受影响，只是慢（约 4-5 秒/页）。要 GPU 就在普通终端（非沙箱）里跑，`mineru-kit hardware info` 会显示 `dml:gpu`。

**解析出空 markdown**
- 检查是不是页码选错了（`--pages` 用的是 1-based）。
- 该页可能整页是图且无文字：`document.json` 里看 `probe.per_page[i].chars`。
- MinerU 的 VLM 对极低分辨率扫描件会整页判空，把 `--dpi` 提到 300 重跑。

**不要用 `--remote`**
那是官方云服务：文件会上传、按页计费、超出免费额度要付费。本技能默认全本地，任何情况下都不要静默切换。

## PaddleOCR

**`ConvertPirAttribute2RuntimeAttribute not support [pir::ArrayAttribute<pir::DoubleAttribute>]`**
paddlepaddle 3.3.1 的 oneDNN 内核在新 CPU 上不兼容。修法固定两条：环境变量 `FLAGS_use_mkldnn=0` + 构造参数 `enable_mkldnn=False`。脚本已内置；如果自己写调用必须照做。

**下载模型超时**
`PADDLE_PDX_MODEL_SOURCE=modelscope`（默认已设）。缓存目录由 `PADDLE_PDX_CACHE_HOME` 控制，当前是 `D:\medical-ocr\paddlex-cache`。

**识别结果里字母被空格拆开（`Na + - K +`）**
这是模型真实输出，不是程序 bug。常见于字号很小、字距很宽的扫描件。允许的做法是提高 `--dpi` 重扫；**不允许**用脚本或模型把空格"修回去"再当识别结果写盘。

**显存/内存炸**
本机是 CPU 版，不占显存。批量时 `batch` 串行执行，不要并发跑多个 worker。

## 输出 / 文字层

**`searchable.pdf` 里搜不到中文**
确认 PDF 阅读器用的是嵌入字体检索；用 `python -c "import pymupdf;print(pymupdf.open('searchable.pdf')[0].get_text())"` 先验证文字层确实存在。若这里也为空，说明 `document.json` 的 `ocr_lines` 为空——即该页没跑 OCR。

**Markdown 里图片路径断了**
MinerU 原始引用是 `images/xxx.jpg`，复制到输出根目录后仍然有效。如果手动搬动过文件，重新指向 `images/` 即可，不要删图。

**低置信度太多（`quality.low_confidence_lines` 很大）**
先看 `review.md` 定位页码。常见原因：扫描倾斜、双栏被当单栏、水印压字。处理顺序：`--dpi 300` → `--tier advanced` → 人工复核，**不要**让模型"补全"。

## 批量

**重跑后没跳过已完成文件**
状态文件是 `<输出目录>/.medical_ocr_state.json`，键是绝对路径 + SHA-256。文件被重新保存过（哪怕内容一致、mtime 变了）SHA 不变仍会跳过；哈希变了就会重跑，这是预期行为。要强制重跑用 `--force`。

**中途断电 / 中断**
直接重跑同样的 `batch` 命令，只会补未完成的文件。单文件内部是"整篇原子提交"，中断的那一篇会从头再来，不会产出半截文件冒充完整结果。
