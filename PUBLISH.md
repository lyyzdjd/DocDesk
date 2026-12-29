# 在 GitHub 发布 DocDesk

## 首次建仓

1. 确认自有代码使用 MIT，检查 LICENSE 中的署名和第三方声明。新建一个空的 GitHub 仓库，按需要选择可见性。不要预生成 README、许可证或 .gitignore。
2. 把发行包解压到全新目录，在包含 VERSION 的 DocDesk 文件夹打开 PowerShell。只从这里初始化 Git，避免带入日常工作的结果和本地环境。把下面的 OWNER 换成实际账号或组织名。
3. 在执行提交之前核对暂存清单。应包括 .github/workflows/windows.yml、源码、文档、图标和测试。不要提交个人文件、凭据、模型或安装环境。

~~~powershell
git init -b main
git add .
git status --short
git diff --cached --stat
~~~

确认文件和远端目标后执行以下命令。

~~~powershell
git commit -m "Release DocDesk 2.1.0"
git remote add origin https://github.com/OWNER/DocDesk.git
git push -u origin main
~~~

## 创建发行草稿

确认 GitHub Actions 的 Windows 测试通过。更新 VERSION 和 CHANGELOG.md 后，推送与 VERSION 完全一致的版本标签。首次可用以下命令。

~~~powershell
git tag v2.1.0
git push origin v2.1.0
~~~

工作流再次执行测试，通过后创建草稿，附带 Windows ZIP 和 .sha256 文件。仓库需允许对应任务写入内容。到 Releases 核对草稿、校验值及附件，完成干净环境试用后再点击 Publish release。草稿不会作为正式更新推送。

## 本地预演

~~~powershell
python tools/package.py --repository OWNER/DocDesk --tag v2.1.0
Get-FileHash .\dist\DocDesk-v2.1.0-Windows.zip -Algorithm SHA256
Get-Content .\dist\DocDesk-v2.1.0-Windows.zip.sha256
~~~

打包只读取 tools/package.py 的文件清单。新增源码时同步维护清单和 .gitignore。指定仓库后仅在 ZIP 中生成 REPOSITORY，文件内容为 OWNER/DocDesk。未绑定的源码包可通过设置 DOCDESK_REPO 或识别 GitHub origin 检查更新。手动检查只读取公开正式版信息。
