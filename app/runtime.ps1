# Windows PowerShell 5.1. All interpreter checks are local and do not mutate PATH.
$script:HomeDir = Split-Path -Parent $PSScriptRoot
$env:PYTHONUTF8 = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
function Find-DocDeskUv {
    $command = Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($command) { return $command.Source }
    $file = Join-Path $env:USERPROFILE '.local\bin\uv.exe'
    if ([IO.File]::Exists($file)) { return $file }
}
function Test-DocDeskPython([string]$File, [bool]$Ready) {
    if (![IO.File]::Exists($File)) { return $false }
    $check = 'import sys,venv;assert sys.implementation.name==''cpython'' and sys.version_info[:2]==(3,12) and sys.maxsize>2**32'
    if ($Ready) { $check += ';import docx,openpyxl,pptx,PIL.Image,pdfplumber,pypdfium2;assert hasattr(docx.document.Document,''iter_inner_content'')' }
    try {
        & $File -B -I -c $check 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}
function Find-DocDeskPython([bool]$Ready=$true) {
    $env:DOCDESK_ISOLATED='0'
    $candidates = @(
        (Join-Path $HomeDir '.venv\Scripts\python.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'),
        (Join-Path $env:ProgramFiles 'Python312\python.exe')
    )
    $cmd = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd -and $cmd.Source -notmatch '\\WindowsApps\\') { $candidates += $cmd.Source }
    $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($launcher) {
        try {
            $env:PYTHON_MANAGER_AUTOMATIC_INSTALL='false'
            $found = & $launcher.Source -3.12 -I -B -c 'import sys;print(sys.executable)' 2>$null
            if ($LASTEXITCODE -eq 0 -and $found) { $candidates += $found }
        } catch {}
    }
    if ($env:DOCDESK_NO_BUNDLED -ne '1') { $candidates += (Join-Path $env:USERPROFILE '.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe') }
    $candidates += (Join-Path $HomeDir 'engines\runtime\cpython-3.12-windows-x86_64-none\python.exe')
    foreach ($file in ($candidates | Select-Object -Unique)) {
        if ($Ready -and $file -ne $candidates[0] -and [IO.File]::Exists($candidates[0]) -and (Test-DocDeskPython $file $false)) {
            try {
                & $file -B -I -S (Join-Path $PSScriptRoot 'host.py') check 2>$null | Out-Null
                if ($LASTEXITCODE -eq 0) { $env:DOCDESK_ISOLATED='1'; return $file }
            } catch {}
        }
        if (Test-DocDeskPython $file $Ready) { return $file }
    }
}
function Initialize-DocDesk([bool]$Offline=$false, [bool]$LocalEnv=$false) {
    $Offline = $Offline -or $env:DOCDESK_OFFLINE -match '^(1|true|yes|on)$' -or $env:UV_OFFLINE -match '^(1|true|yes|on)$' -or $env:PIP_NO_INDEX -match '^(1|true|yes|on)$'
    $current = Find-DocDeskPython
    if ($current -and !$LocalEnv) { Write-Host "Already ready.  $current"; return }
    $uv = Find-DocDeskUv
    $base = Find-DocDeskPython $false
    if (!$env:UV_CACHE_DIR) { $env:UV_CACHE_DIR = Join-Path $HomeDir 'engines\uv-cache' }
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $HomeDir 'engines\runtime'
    $env:PIP_CACHE_DIR = Join-Path $HomeDir 'engines\pip-cache'
    $env:PIP_DISABLE_PIP_VERSION_CHECK = '1'
    if (!$base -and $uv) {
        try {
            $found = & $uv python find --offline --no-python-downloads --no-project 3.12 2>$null
            if ($LASTEXITCODE -eq 0 -and (Test-DocDeskPython $found $false)) { $base=$found }
        } catch {}
        if (!$base -and !$Offline) {
            Write-Host 'Installing a project-local Python 3.12 using uv...'
            & $uv python install 3.12 --no-bin
            if ($LASTEXITCODE -ne 0) {throw 'Cannot install Python 3.12.'}
            $base = Find-DocDeskPython $false
        }
    }
    if (!$base -and !$Offline -and !$uv -and (Get-Command winget.exe -ErrorAction SilentlyContinue)) {
        Write-Host 'No Python 3.12 detected. Installing Python 3.12 for this Windows user via WinGet.'
        & winget.exe install --id Python.Python.3.12 --exact --source winget --scope user
        if ($LASTEXITCODE -eq 0) { $base = Find-DocDeskPython $false }
    }
    if (!$base) { throw 'Python 3.12 x64 is required. Install it from https://www.python.org/downloads/windows/ then run Setup.cmd.' }
    $target = Join-Path $HomeDir '.venv'
    $python = Join-Path $target 'Scripts\python.exe'
    Write-Host "Local Python  $base"
    if ([IO.Directory]::Exists($target)) {
        if ((Get-Item -LiteralPath $target -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {throw 'Refusing to install through a linked .venv.'}
        if (!(Test-DocDeskPython $python $false)) {throw 'Existing .venv is unusable. Preserve it and use a new DocDesk folder.'}
    } else {
        if ($uv) { & $uv venv --offline --no-python-downloads --python $base $target }
        else { & $base -B -I -m venv $target }
        if ($LASTEXITCODE -ne 0) {throw 'Virtual environment creation failed.'}
    }
    $req = Join-Path $HomeDir 'requirements.txt'
    $wheels = Join-Path $HomeDir 'engines\wheels'
    if ($uv) {
        if ($base -eq $python) {
            $runtime = (& $python -I -B -c 'import sys; print(sys._base_executable)')
            if ($runtime -and [IO.File]::Exists($runtime)) { $base = $runtime }
        }
        $exe = $uv
        $install = @('pip','install','--python',$base,'--prefix',$target,'--no-python-downloads','--link-mode','hardlink','-r',$req)
        $local = '--offline'
    } else {
        $exe = $python
        $install = @('-I','-m','pip','install','-r',$req)
        $local = '--no-index'
    }
    if ([IO.Directory]::Exists($wheels)) { $install += @('--find-links',$wheels) }
    Write-Host 'Trying local dependencies first...'
    & $exe @install $local
    if ($LASTEXITCODE -ne 0 -and !$Offline) {
        $customIndex = if ($uv) {
            $env:UV_INDEX -or $env:UV_DEFAULT_INDEX -or $env:UV_INDEX_URL -or $env:UV_EXTRA_INDEX_URL
        } else { $env:PIP_INDEX_URL -or $env:PIP_EXTRA_INDEX_URL }
        if ($customIndex) {
            Write-Host 'Using the configured package index...'
            & $exe @install
        } else {
            $sources = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'downloads.json') -Encoding UTF8 -Raw | ConvertFrom-Json
            foreach ($index in $sources.pypi) {
                Write-Host "Trying package index $index"
                & $exe @install --index-url $index
                if ($LASTEXITCODE -eq 0) { break }
            }
        }
    }
    $installStatus=$LASTEXITCODE
    $active=Find-DocDeskPython $true
    if ($installStatus -ne 0 -or !$active -or ($LocalEnv -and $active -ne $python -and $env:DOCDESK_ISOLATED -ne '1')) { throw 'Setup did not complete. Check the dependency log above.' }
    Write-Host "DocDesk is ready.  $python"
}
