# Install Microsoft OpenJDK 17 on Windows target.
#
# Usage (from Windows target, or via WinRM/RDP):
#     powershell -ExecutionPolicy Bypass -File install_jdk_windows.ps1
#
# Behavior:
#   1. If java -version reports 17+, exit 0 (nothing to do)
#   2. If Microsoft OpenJDK 17 is already on disk, add to PATH and exit 0
#   3. Try winget (Microsoft.OpenJDK.17)
#   4. Fall back to MSI download from Microsoft CDN and msiexec /qn
#   5. Verify java -version reports 17+; non-zero exit if not

$ErrorActionPreference = "Stop"

function Test-Java17 {
    try {
        $out = & java -version 2>&1 | Out-String
        if ($out -match '"(1[7-9]|[2-9]\d)') { return $true }
    } catch {}
    return $false
}

function Add-JdkToPath([string]$JavaBinDir) {
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    if ($machinePath -notlike "*$JavaBinDir*") {
        [Environment]::SetEnvironmentVariable(
            "Path", "$machinePath;$JavaBinDir", "Machine")
        Write-Host "Added $JavaBinDir to machine PATH"
    }
    $env:Path = "$env:Path;$JavaBinDir"
}

# Step 1: already good?
if (Test-Java17) {
    Write-Host "Java 17+ already on PATH. Nothing to do."
    & java -version
    exit 0
}

# Step 2: installed but not on PATH?
$existing = Get-Item 'C:\Program Files\Microsoft\jdk-17*\bin\java.exe' `
    -ErrorAction SilentlyContinue | Select-Object -First 1
if ($existing) {
    Write-Host "Found existing JDK at $($existing.FullName) — adding to PATH"
    Add-JdkToPath (Split-Path $existing.FullName)
    if (Test-Java17) { & java -version; exit 0 }
}

# Step 3: try winget
$winget = Get-Command winget -ErrorAction SilentlyContinue
if ($winget) {
    Write-Host "Attempting winget install Microsoft.OpenJDK.17..."
    try {
        & winget install --id Microsoft.OpenJDK.17 --silent `
            --accept-source-agreements --accept-package-agreements `
            --scope machine
        # winget may not refresh PATH in current session
        $jdk = Get-Item 'C:\Program Files\Microsoft\jdk-17*\bin\java.exe' `
            -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($jdk) { Add-JdkToPath (Split-Path $jdk.FullName) }
        if (Test-Java17) { & java -version; exit 0 }
        Write-Warning "winget install finished but java -version did not confirm; trying MSI fallback"
    } catch {
        Write-Warning "winget install failed: $_ — trying MSI fallback"
    }
} else {
    Write-Host "winget not available — using MSI fallback"
}

# Step 4: MSI fallback
$msiUrl = "https://aka.ms/download-jdk/microsoft-jdk-17-windows-x64.msi"
$msiPath = Join-Path $env:TEMP "microsoft-jdk-17-windows-x64.msi"
Write-Host "Downloading $msiUrl -> $msiPath"
Invoke-WebRequest -Uri $msiUrl -OutFile $msiPath -UseBasicParsing
Write-Host "Installing $msiPath (silent)..."
$p = Start-Process msiexec.exe `
    -ArgumentList "/i", "`"$msiPath`"", "/qn", "/norestart", `
                  "ADDLOCAL=FeatureMain,FeatureEnvironment,FeatureJavaHome" `
    -Wait -PassThru
if ($p.ExitCode -ne 0) {
    throw "msiexec failed with exit code $($p.ExitCode)"
}
Remove-Item $msiPath -Force -ErrorAction SilentlyContinue

# Ensure the new install is on PATH for this session
$jdk = Get-Item 'C:\Program Files\Microsoft\jdk-17*\bin\java.exe' `
    -ErrorAction SilentlyContinue | Select-Object -First 1
if ($jdk) { Add-JdkToPath (Split-Path $jdk.FullName) }

# Step 5: verify
if (Test-Java17) {
    Write-Host "Install verified."
    & java -version
    exit 0
}
Write-Error "Java 17 install completed but 'java -version' does not report 17+. Manual investigation needed."
exit 1
