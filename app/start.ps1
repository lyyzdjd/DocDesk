$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms,System.Drawing,System.Web.Extensions
$env:DOCDESK_HOME = Split-Path -Parent $PSScriptRoot
try {
    . (Join-Path $PSScriptRoot 'runtime.ps1')
    $env:DOCDESK_PYTHON = Find-DocDeskPython
    if (!$env:DOCDESK_PYTHON) {
        if ($args -contains '--smoke') {throw 'Missing base environment'}
        $answer=[System.Windows.Forms.MessageBox]::Show('未找到可用的 Python 3.12 环境。是否启动安装向导？需要时会下载 Python 及基础依赖。','DocDesk','YesNo','Question')
        if ($answer -eq 'Yes') {
            $setup=Join-Path $env:DOCDESK_HOME 'Setup.cmd'
            Start-Process -FilePath $setup -WorkingDirectory $env:DOCDESK_HOME -Wait
            $env:DOCDESK_PYTHON = Find-DocDeskPython
        }
        if (!$env:DOCDESK_PYTHON) {exit 1}
    }
    $source = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'Desktop.cs') -Encoding UTF8 -Raw
    $source += [Environment]::NewLine + (Get-Content -LiteralPath (Join-Path $PSScriptRoot 'Manager.cs') -Encoding UTF8 -Raw)
    Add-Type -TypeDefinition $source -ReferencedAssemblies System,System.Core,System.Drawing,System.Web.Extensions,System.Windows.Forms
    [Desk]::Main([string[]]@($args))
    exit [Environment]::ExitCode
} catch {
    if ($args -contains '--smoke') {throw}
    [System.Windows.Forms.MessageBox]::Show($_.Exception.ToString(),'DocDesk') | Out-Null
    exit 1
}
