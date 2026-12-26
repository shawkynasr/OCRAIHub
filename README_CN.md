# OCRAIHub (多引擎 AI OCR 文档解析工具)

![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)
![Python](https://img.shields.io/badge/python-3.12-green.svg)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)

**OCRAIHub** 是一款功能强大的多引擎桌面端 GUI 应用程序。它利用世界上最先进的视觉语言模型 (VLM)，能够从图像和 PDF 中高精度地提取文本、Markdown 表格、数学公式和图表，实现完美的文档数字化。

目前支持 **Google Gemini** 和 **百度 PaddleOCR-VL (1.6)**、**合合信息 TextIn (v1 xparse)** 和 **MinerU (vlm)**。

---

## 版本 3.3.0-rc.8

* 在未运行任务或测试连接时，可在“外观”旁选择 **English**、**العربية** 或 **简体中文**。软件会记住语言设置。切换语言不会修改提示词、识别结果或已有日志，也不会影响阿拉伯语从右到左的导出格式。
* Gemini 默认使用 `gemini-3.5-flash-lite`，也可选择 `gemini-3.1-flash-lite` 或 `gemini-3.8-flash`。运行前请查看 [Google 官方价格](https://aistudio.google.com/docs/pricing)。测试连接只检查所选模型的元数据，请另用一张小图验证识别效果。
* 设置文件现在保存模型 ID。若导入的旧模型不可用，请重新选择。自动保存遇到同名文件时会尝试在文件名后添加序号。若保存失败，请手动保存结果。使用结果前，请查看问题列表，确认是否有批次缺失或内容不完整。

## ✨ 核心功能

*   **🤖 多引擎支持：** 在 Google Gemini API 和百度 AI Studio PaddleOCR 接口之间无缝切换。
*   **📊 智能 Markdown 格式化：** 完美重构文档排版，包括标题、段落、复杂表格和 LaTeX 数学公式。
*   **📄 原生 PDF 与页面切分：** 
    *   *本地模式：* 使用 PyMuPDF 在本地将 PDF 转换为图像，支持高级图像预处理（Otsu 二值化 & 形态学降噪）。
    *   *原生模式（百度、TextIn、MinerU）：* 将 PDF 直接发送至云端引擎。如果选择了页码范围，只会在本地截取这些页面并上传。
*   **🖼️ 自动下载插图：** 自动检测、裁剪并下载文档中的图表、图片，保存至本地文件夹。
*   **✂️ 智能分栏切割：** 智能分割多栏文档（如词典或学术论文），防止文本混版。
*   **💾 自动保存与批量处理：** 自动处理包含上百张图片的文件夹或超大 PDF 书籍，内置 API 频率限制处理机制。结果会自动保存为 `.md`（可选同时保存 `.docx`），存放在源文件旁边；重新运行时会以新名称保存（`_2`、`_3` ……），不会覆盖之前的结果。
*   **🎨 浅色 / 深色 / 跟随系统外观：** 在窗口底部选择（“跟随系统”会随操作系统切换），选择会被记住。界面按“引擎 → 文件 → 选项”分组，开始/停止按钮始终可见，小窗口下设置栏可以滚动。
*   **📝 支持阿拉伯语/RTL 的 Word 导出：** 保存或自动保存 `.docx` 时，每个段落都有各自正确的方向（阿拉伯语为从右到左，英文为从左到右）；另提供支持 RTL 的 Markdown 选项和“复制到 Word”按钮。

---
## Screenshots
<img width="3360" height="1898" alt="Gemini OCR" src="https://github.com/user-attachments/assets/a23e11f7-9404-4306-a695-c040ee04e366" />
<img width="3360" height="1896" alt="Baidu VL 1 15" src="https://github.com/user-attachments/assets/e7efe9cb-d31a-447d-b370-c421121b92c9" />

---

## 🚀 安装指南

### 1. 安装依赖
本工具使用 Python 3.12 开发和测试。在终端运行以下命令：
```bash
pip install -r requirements.txt
```

### 2. 运行程序
```bash
python OCRAIHub.py
```

---

## ⚙️ API 配置方法

### Google Gemini
1. 前往 [Google AI Studio](https://aistudio.google.com/app/apikey) 免费获取 API Key。
2. 将 Key 粘贴至软件，选择所需模型（如 `gemini-3.5-flash-lite`），并输入您的提示词 (Prompt)。

### 百度 PaddleOCR-VL
1. 前往 [Baidu AI Studio](https://aistudio.baidu.com/) 并部署 `PaddleOCR-VL` 线上服务。
2. 复制您的 **Token** 和 **自定义 API URL**（例如：`https://aistudio.baidu.com/serving/online/xxxx?xxxx`）。

### TextIn
1. 在 [TextIn 官网](https://www.textin.com/) 获取 `App ID` 与 `Secret Code` 并填入软件。

### MinerU
1. 在 [MinerU 官网](https://mineru.net/) 获取 API Token 并填入软件。

## 🛡️ 可靠性与安全行为

*   **设置。** 选择“否”将排除密钥、密码、带登录信息的代理及服务地址，以及包含查询参数或片段的地址。选择“是”会以明文保存。分享前请检查提示词和路径。
*   **保存结果。** 停止或出错时，应用会尝试保存已完成的批次。自动保存不会覆盖已有文件。Linux 和 macOS 需要文件系统支持硬链接。若失败，请使用 Save 将合并结果保存到其他位置。CSV 仅导出表格。
*   **运行期间关闭窗口。** 确认停止后，应用会等待当前请求结束。若保存失败，窗口会保持打开。关闭、清空或开始新任务时可选择保存、取消或放弃结果。
*   **百度和 MinerU。** 百度每项最多提交三次，任务信息冲突或提交结果不确定时停止自动重试。请先查看服务商控制台。MinerU 可能在上传前重试创建批次。上传结果不确定时会检查原批次。
*   **Gemini 和 TextIn。** 应用不会自动重发处理状态不明的请求。TextIn 建立连接超时时最多尝试三次。空结果或无效响应会列入问题报告。各任务单独设置代理，系统代理设置仍可能生效。
*   **等待限制：** 等待单个任务最长 10 分钟，且连续 90 秒收不到有效状态响应即停止。这些是在网络操作之间以及收到数据时进行的耗时检查，并结合套接字的无活动超时；并不是严格的实际时钟（挂钟时间）保证。
*   **下载内容视为不可信：** 插图文件名会被净化，无法写出输出文件夹；不跟随符号链接；不覆盖已有文件；下载内容和 ZIP 压缩包设有大小和条目数限制（例如单张插图 50 MB、压缩包 5,000 个条目）。在 Windows 上，符号链接防护是在写入前检查，严格程度低于 macOS/Linux。
*   **已知限制：** *停止*无法中断已经在等待的网络请求；本地模式会先把所选 PDF 页面全部渲染到内存再发送；百度任务选择器已隐藏，因为该选项不会发送给服务。自动化测试使用模拟的服务商，实际行为最终取决于各服务商。

---

## 🧪 运行测试

```bash
export QT_QPA_PLATFORM=offscreen      # Windows PowerShell: $env:QT_QPA_PLATFORM="offscreen"
python tests/test_rtl_export.py
python tests/test_regressions.py
python tests/test_network_and_figures.py
python tests/test_gui_v33.py
python tests/test_rc6.py
python tests/test_i18n.py
python tests/test_rc7.py
python OCRAIHub.py --check-locales
```
无需网络连接或 API Key。相同的七个脚本也会在 CI 中运行，只有全部通过才会生成构建。

---    
## 🙏 致谢

本工具的诞生离不开开源社区与 AI 领域的杰出贡献：
*   特别感谢 the-cataloger 开源的 [Gemini-OCR-Arabic](https://github.com/the-cataloger/Gemini-OCR-Arabic) 项目。该项目是本工具早期版本的基础分支与灵感来源。
*[Google Gemini](https://deepmind.google/technologies/gemini/) 提供了前沿的多模态 VLM API。
*   [PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR) 百度开源的业界领先的版面分析与文档解析模型。
*   [TextIn](https://www.textin.com/)
*   [MinerU](https://github.com/opendatalab/MinerU)
*   [PyMuPDF (Fitz)](https://github.com/pymupdf/PyMuPDF) 提供了极速的本地 PDF 渲染功能。
*[PySide6](https://doc.qt.io/qtforpython-6/) 提供了稳定强大的 GUI 框架。

---  
## 📝 引用 (Citation)

如果您在研究或项目中使用了本工具，欢迎引用：

```bibtex
@software{Nasr_OCRAIHub_2026,
  author = {Nasr, Shawky},
  title = {OCRAIHub: Multi-Engine AI Document Parsing Tool},
  year = {2026},
  publisher = {GitHub},
  url = {https://github.com/shawkynasr/OCRAIHub}
}
```
## 📜 开源协议
本项目采用 **GNU General Public License v3.0** 开源协议 - 详情请参阅 [LICENSE](LICENSE) 文件。