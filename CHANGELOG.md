# DocDesk 2.1.0 · 2026-12-29

- 增加首次启动检查和 Setup.cmd。支持复用本机 Python 3.12、独立安装和离线安装。
- 新增「环境与存储」。可查看引擎版本、安装可选引擎、去重统计硬链接并确认清理项目 uv 无用缓存。
- 更新 Windows 界面、图标和预览页。支持手动检查 GitHub 正式版本。
- 区分运行与测试依赖。新增双语说明、按清单打包、SHA-256 校验和 Windows 自动化测试。

从 2.0 升级前关闭程序并备份。解压后更新程序文件，保留 engines、.venv 和结果目录。数据结构维持 2.0。

Windows x64, CPython 3.12. Extract the Windows ZIP and launch 启动文档解析.cmd. Optional engines and models are installed separately.
