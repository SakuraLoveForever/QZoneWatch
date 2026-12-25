$ErrorActionPreference = 'Stop'
# PyInstaller's hook discovery imports NumPy; avoid large OpenBLAS thread pools on low-memory hosts.
$env:OPENBLAS_NUM_THREADS = '1'
$env:OMP_NUM_THREADS = '1'
Push-Location $PSScriptRoot
try {
    python -m unittest discover
    if ($LASTEXITCODE -ne 0) { throw 'Tests failed' }
    # Tcl/Tk 9 on Windows embeds the script libraries as ZIPs in its DLLs.
    # PyInstaller 6.20 looks for filesystem directories instead.
    $uiDir = Join-Path $PSScriptRoot 'ui'
    $extra = @('--add-data', "$uiDir;ui")
    $iconFile = Join-Path $uiDir 'icon.ico'
    if (Test-Path $iconFile) {
        $extra += @('--icon', $iconFile)
    }
    $dlls = python -c "import sys; print(sys.base_prefix)"
    if (Test-Path "$dlls\DLLs\tcl9tk90.dll") {
        $tkRes = Join-Path $PSScriptRoot 'build\tk-resources'
        python -m zipfile -e "$dlls\DLLs\tcl90.dll" $tkRes
        if ($LASTEXITCODE -ne 0) { throw 'Cannot extract Tcl scripts' }
        python -m zipfile -e "$dlls\DLLs\tcl9tk90.dll" $tkRes
        if ($LASTEXITCODE -ne 0) { throw 'Cannot extract Tk scripts' }
        $extra += @('--add-data', "$tkRes\tcl_library;_tcl_data", '--add-data', "$tkRes\tk_library;_tk_data")
    }
    python -m PyInstaller --onefile --windowed --name QZoneWatch --specpath build --noconfirm --log-level WARN @extra main.py
    if ($LASTEXITCODE -ne 0) { throw 'Build failed' }
    Get-Item .\dist\QZoneWatch.exe
} finally {
    Pop-Location
}
