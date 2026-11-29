# Verify the helper as a recipient would run it, without an MSYS2 installation.
[CmdletBinding()]
param([Parameter(Mandatory = $true)][string]$Directory)

$ErrorActionPreference = 'Stop'
$Directory = (Resolve-Path -LiteralPath $Directory).Path
foreach ($name in 'lame.exe', 'libmp3lame-0.dll', 'libiconv-2.dll', 'libcharset-1.dll') {
    if (!(Test-Path -LiteralPath (Join-Path $Directory $name) -PathType Leaf)) {
        throw "Missing staged LAME runtime: $name"
    }
}
if ((Test-Path -LiteralPath (Join-Path $Directory 'libmpg123-0.dll')) -and
    !(Test-Path -LiteralPath (Join-Path $Directory 'licenses/mpg123/COPYING') -PathType Leaf)) {
    throw 'Missing staged mpg123 license: licenses/mpg123/COPYING'
}

# Both PATH and the working directory participate in Windows DLL resolution.
# An ordinary --version check on a build host can silently use unstaged DLLs.
$originalPath = $env:PATH
Push-Location -LiteralPath $Directory
try {
    $env:PATH = (Join-Path $env:SystemRoot 'System32') + ';' + $env:SystemRoot
    & (Join-Path $Directory 'lame.exe') --version
    if ($LASTEXITCODE -ne 0) {
        $hexExit = ([int64]$LASTEXITCODE -band 0xffffffffL).ToString('X8')
        throw "Staged LAME failed without MSYS2 on PATH (exit $LASTEXITCODE, 0x$hexExit). Check its DLL dependencies."
    }
}
finally {
    $env:PATH = $originalPath
    Pop-Location
}
