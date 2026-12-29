$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'runtime.ps1')
try {
    $mode=$args[0]
    $rest=@($args | Select-Object -Skip 1)
    if ($mode -eq 'setup') {
        Initialize-DocDesk ($rest -contains '--offline') ($rest -contains '--local-env')
        exit 0
    }
    $python=Find-DocDeskPython
    if (!$python) {throw 'Run Setup.cmd first to install the base dependencies.'}
    $entry=@{parse='parse.py'; install='install.py'; manage='manage.py'}[$mode]
    if (!$entry) {throw 'Unknown DocDesk command.'}
    $flags = @('-I','-B')
    if ($env:DOCDESK_ISOLATED -eq '1') { $flags += '-S' }
    & $python @flags (Join-Path $PSScriptRoot 'host.py') $mode @rest
    exit $LASTEXITCODE
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
