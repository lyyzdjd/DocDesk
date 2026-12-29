# DocDesk

[English](README.en.md) · [使用说明](使用说明.md) · [发布指南](PUBLISH.md) · [更新记录](CHANGELOG.md)

把一批 PDF、Office 文件、图片和文本整理为统一的 Markdown、JSON 和 JSONL。适用于 Windows 10 / 11 x64，桌面界面为简体中文。基础版在本机运行，无需安装 Office 或登录账号。

![DocDesk 桌面界面](assets/desktop.png)

## 第一次运行

1. 在 Releases 下载 Windows ZIP，完整解压到可写目录。也可克隆源码。
2. 双击 **启动文档解析.cmd**。首次运行自动检查 64 位 Python 3.12 和依赖。按提示安装，或提前运行 **Setup.cmd**。安装器先尝试复用本机环境，缺少 Python 时尝试 uv 或 WinGet。若不可用，请先安装 [Python 3.12 x64](https://www.python.org/downloads/windows/)。
3. 拖入文件或文件夹，选择输出目录，点击 **开始解析**。完成后打开 **浏览结果**，检查标记为「需复核」或「失败」的条目。

默认每批写入「结果」下的独立目录。打开 浏览结果.html 离线检索，或逐行读取 documents.jsonl。单篇 Markdown 和 JSON 在 docs 目录。清单.csv 和 manifest.json 可定位失败文件及所用引擎。导出数据含正文与原始文件路径，分享前请检查。

## 按需安装

基础版适合 Office、文本和有文字层的 PDF。扫描页和图片使用 Windows OCR，中文识别需要相应语言组件。通过右上角 **环境与存储** 查看版本、安装扩展或扫描占用。

| 可选引擎 | 适用场景 |
| --- | --- |
| MarkItDown | Office 和常用文档转换 |
| Docling | 版面、表格和结构化文档 |
| MinerU | 扫描件、论文和复杂 PDF |

智能模式按内容选择已安装的引擎，记录尝试与质量指标。无需一次装齐三个引擎。默认关闭缺失模型下载。安装和手动检查更新可能联网。开启离线策略后，安装所需依赖必须提前备齐。详见[路由、缓存与输出格式](使用说明.md)。

## PowerShell 示例

~~~powershell
.\解析.cmd "D:\资料" --out "D:\解析结果" --engine auto
.\解析.cmd "D:\资料\扫描.pdf" --engine native --ocr always
.\Manage.cmd storage
~~~

如需独立环境并限制下载，在已备好本地依赖的目录运行下列命令。

~~~powershell
$env:DOCDESK_OFFLINE = "1"
.\Setup.cmd --local-env --offline
.\安装可选引擎.cmd markitdown --offline
~~~

## 开发与测试

~~~powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe tools\package.py
~~~

本机完整测试需要微软雅黑和简体中文 OCR。无此组件时，设置 DOCDESK_TEST_NO_OCR=1 可模拟 OCR 返回值。Windows CI 使用这种模式，并在解压后的目录验证桌面入口。

DocDesk 自有代码采用 [MIT](LICENSE)。外部引擎和模型见[第三方声明](THIRD_PARTY_NOTICES.md)。
