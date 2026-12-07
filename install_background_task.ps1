param(
    [int]$IntervalMinutes = 2,
    [string]$TaskName = "StarCineplexTicketAlert"
)

$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
if (-not $Pythonw) {
    $Pythonw = (Get-Command python.exe -ErrorAction Stop | Select-Object -First 1 -ExpandProperty Source)
}

$LauncherVbs = Join-Path $ProjectDir "run_hidden_check.vbs"
$CmdLine = "`"`"$Pythonw`"`" `"`"$ProjectDir\monitor.py`"`" --once --open-browser --config `"`"$ProjectDir\config.json`"`" --state-file `"`"$ProjectDir\state.json`"`" --log-file `"`"$ProjectDir\monitor.log`"`""
$VbsContent = @"
Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = "$ProjectDir"
shell.Run "$CmdLine", 0, False
"@
Set-Content -Path $LauncherVbs -Value $VbsContent -Encoding ASCII

$TaskRun = "wscript.exe `"$LauncherVbs`""
schtasks /Create /TN $TaskName /TR $TaskRun /SC MINUTE /MO $IntervalMinutes /F | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "schtasks /Create failed with exit code $LASTEXITCODE"
}

schtasks /Run /TN $TaskName | Out-Null
Write-Host "Installed and started Windows Scheduled Task '$TaskName' (runs silently every $IntervalMinutes min)."
Write-Host "Logs will be written to: $ProjectDir\monitor.log"
