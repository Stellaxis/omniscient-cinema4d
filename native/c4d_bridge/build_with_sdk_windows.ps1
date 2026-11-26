# Build omniscient_c4d_bridge.xdl64 using the Cinema 4D 2026 C++ SDK on Windows x64.
param(
    [string]$SdkRoot = $(if ($env:C4D_SDK_ROOT) { $env:C4D_SDK_ROOT } else { Join-Path $HOME "SDKs\Maxon\Cinema4D\current" }),
    [string]$BuildDir = $(if ($env:C4D_BUILD_DIR) { $env:C4D_BUILD_DIR } else { Join-Path $PSScriptRoot "_sdk_build_vs2022" }),
    [string]$Generator = $(if ($env:C4D_CMAKE_GENERATOR) { $env:C4D_CMAKE_GENERATOR } else { "Visual Studio 17 2022" })
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$ModuleDir = Join-Path $PSScriptRoot "omniscient_c4d_bridge"
$TargetName = "omniscient_c4d_bridge"

if (-not (Test-Path (Join-Path $SdkRoot "CMakeLists.txt"))) {
    throw "Invalid Cinema 4D SDK root (missing CMakeLists.txt): $SdkRoot"
}
if (-not (Test-Path $ModuleDir)) {
    throw "Native module directory not found: $ModuleDir"
}

New-Item -ItemType Directory -Force -Path $BuildDir | Out-Null
$CustomPathsFile = Join-Path $BuildDir "custom_paths.txt"
"MODULE $($ModuleDir -replace '\\', '/')" | Set-Content -Encoding Ascii -Path $CustomPathsFile

cmake -S $SdkRoot `
    -B $BuildDir `
    -G $Generator `
    -A x64 `
    "-DMAXON_SDK_CUSTOM_PATHS_FILE=$CustomPathsFile"

cmake --build $BuildDir --config Release --target $TargetName

$OutputXdl = Join-Path $BuildDir "bin\Release\plugins\$TargetName\$TargetName.xdl64"
if (-not (Test-Path $OutputXdl)) {
    throw "Build succeeded but output not found: $OutputXdl"
}

$DestDir = Join-Path $RepoRoot "Omniscient\native"
$StagedDir = Join-Path $RepoRoot "Omniscient\native_plugin\$TargetName"
New-Item -ItemType Directory -Force -Path $DestDir, $StagedDir | Out-Null

Copy-Item -Force $OutputXdl (Join-Path $DestDir "$TargetName.xdl64")
Copy-Item -Force $OutputXdl (Join-Path $StagedDir "$TargetName.xdl64")
$StagedRes = Join-Path $StagedDir "res"
if (Test-Path $StagedRes) { Remove-Item -Recurse -Force $StagedRes }
Copy-Item -Recurse -Force (Join-Path $ModuleDir "res") $StagedRes

Write-Host "Installed $(Join-Path $DestDir "$TargetName.xdl64")"
Write-Host "Staged plugin folder $StagedDir"
