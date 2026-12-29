# 第三方组件 / Third-party notices

[MIT](LICENSE) 仅适用于 DocDesk 自有代码和文档。发行包不包含第三方运行库、解释器、引擎或模型。安装时获取的组件受各自版本的许可证约束。重新打包这些组件时，请保留上游版权与许可文件，并检查间接依赖和模型许可。

The archive contains DocDesk sources and project assets. Separately installed dependencies and models retain their own terms. Check notices from the versions you distribute, including native libraries, model weights and transitive dependencies.

| 组件 | 用途 | 上游许可或说明 |
| --- | --- | --- |
| [python-docx](https://github.com/python-openxml/python-docx) | Word | MIT |
| [openpyxl](https://pypi.org/project/openpyxl/) | Excel | MIT |
| [python-pptx](https://github.com/scanny/python-pptx) | PowerPoint | MIT |
| [Pillow](https://github.com/python-pillow/Pillow) | 图像 | MIT-CMU / HPND，依版本而定 |
| [pdfplumber](https://github.com/jsvine/pdfplumber) | PDF 文本和表格 | MIT |
| [pypdfium2](https://github.com/pypdfium2-team/pypdfium2) | PDF 渲染 | Apache-2.0 / BSD-3-Clause，另见 PDFium 和附带库的许可 |
| [ReportLab](https://pypi.org/project/reportlab/) | 仅生成测试文档 | BSD |
| [MarkItDown](https://github.com/microsoft/markitdown) | 可选转换器 | MIT |
| [Docling](https://github.com/docling-project/docling) | 可选结构化解析 | MIT，模型另计 |
| [MinerU](https://github.com/opendatalab/MinerU) | 可选 PDF 与图片识别 | [MinerU License](https://github.com/opendatalab/MinerU/blob/master/LICENSE.md)，有附加条款 |

若使用 MinerU 向第三方提供在线服务，请先核查显著署名、商业许可门槛等要求。模型下载渠道、权重和数据集可能适用其他条款。For hosted services or commercial use, review MinerU's attribution and commercial licensing conditions before deployment.

Windows、Windows OCR、PowerShell、Python、pip、uv 和 WinGet 是外部平台或工具。项目与这些组件的作者无隶属关系。
