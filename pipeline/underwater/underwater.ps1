#requires -Version 7.0
<#
Underwater still set, photos to a splat cropped to the subject. Topside scenes keep using
reconstruct.cmd / run.ps1; nothing here changes them. See pipeline/docs/UNDERWATER.md.

Stages (each skips when its output exists, unless -Force):
  stage     stills in <scene>\source -> <scene>\staged\camN (hard links, capture order, one
            folder per body and orientation)                         stage_stills.py
  extract   run.ps1 -Stage extract -InputPath staged -Lens <lens>   (images\, capture.json)
  masks     divers and dive lights -> colmap\masks                   masks.py (pyseg venv)
  sfm       temporal + loop-closure matching, global_mapper          sfm.ps1
            then run.ps1 -Stage sfm (metrics) and check_trajectory.py
  baseline  LichtFeld on the photos as shot (lfs\splat_<iter>.ply); PPISP and exposure
            correction on, masks ignored                            run.ps1 -Stage train
  crop      drop the open-water fog splats: keep splats near SfM structure (and any
            -Structure mesh, mapped by the to_colmap.json beside it from
            align_metashape.py, or by -StructureTransform)
            -> lfs\splat_<iter>_crop.ply                              crop_to_structure.py
  train     experimental, not in the defaults: water-aware training -> uw\splat_<iter>.ply,
            uw\medium.json (soft on large sets; see the doc)        uw_train.py

Example:
  pwsh -File pipeline\underwater\underwater.ps1 -Scene <scene> -Lens fisheye
  pwsh -File pipeline\underwater\underwater.ps1 -Scene <scene> -Stages crop -Force -Structure <scene>\metashape\mesh.ply -MaxDist 0.06
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $Scene,
    [string] $Root = (Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) '_workspace'),
    [ValidateSet('fisheye', 'pinhole')] [string] $Lens = 'fisheye',
    [string[]] $Stages = @('stage', 'extract', 'masks', 'sfm', 'baseline', 'crop'),
    [string[]] $Structure = @(),
    [string] $StructureTransform,
    [double] $MaxDist = 0,
    [string[]] $CropArgs = @(),
    [ValidateRange(1000, 8192)] [int] $Width = 3840,
    [ValidateRange(1000, 200000)] [int] $Iterations = 30000,
    [ValidateRange(100000, 10000000)] [int] $Cap = 5000000,
    [ValidateRange(0, 100)] [int] $EvalEvery = 0,
    [string[]] $TrainArgs = @(),
    [switch] $Force
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$scenePath = if ([IO.Path]::IsPathRooted($Scene)) { [IO.Path]::GetFullPath($Scene) } else { [IO.Path]::GetFullPath((Join-Path $Root $Scene)) }
$pipeline = Split-Path -Parent $PSScriptRoot
$tools = Join-Path $pipeline 'tools'
$pwsh = (Get-Process -Id $PID).Path
$pyseg = Join-Path $tools 'pyseg\Scripts\python.exe'
$log = Join-Path $scenePath 'log.txt'
function Write-Log([string] $m) { $l = "[{0}] underwater {1}" -f (Get-Date -Format 'yyyy-MM-ddTHH:mm:ss.fffK'), $m; Add-Content -LiteralPath $log -Value $l -Encoding utf8; Write-Host $l }
function Invoke-Step([string] $Name, [scriptblock] $Body) {
    $t = [Diagnostics.Stopwatch]::StartNew()
    Write-Log "START $Name"
    & $Body
    if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw "$Name failed with exit code $LASTEXITCODE" }
    Write-Log ("DONE {0} in {1:N1} min" -f $Name, $t.Elapsed.TotalMinutes)
}
$runPs1 = Join-Path $pipeline 'run.ps1'
$forceArg = if ($Force) { @('-Force') } else { @() }

foreach ($stage in $Stages) {
    switch ($stage) {
        'stage' {
            if ((Test-Path (Join-Path $scenePath 'staged')) -and -not $Force) { Write-Log 'SKIP stage: staged\ exists.'; break }
            Invoke-Step 'stage' { & $pyseg -I (Join-Path $PSScriptRoot 'stage_stills.py') (Join-Path $scenePath 'source') (Join-Path $scenePath 'staged') }
        }
        'extract' {
            Invoke-Step 'extract' { & $pwsh -NoProfile -File $runPs1 -Scene $scenePath -Stage extract -InputPath (Join-Path $scenePath 'staged') -Lens $Lens @forceArg }
        }
        'masks' {
            if ((Test-Path (Join-Path $scenePath 'colmap\masks.report.json')) -and -not $Force) { Write-Log 'SKIP masks: report exists.'; break }
            Invoke-Step 'masks' { & $pyseg -I (Join-Path $PSScriptRoot 'masks.py') (Join-Path $scenePath 'images') (Join-Path $scenePath 'colmap\masks') }
        }
        'sfm' {
            $model = Join-Path $scenePath 'colmap\sparse\0\images.bin'
            if (-not (Test-Path $model) -or $Force) {
                $model3 = if ($Lens -eq 'fisheye') { 'OPENCV_FISHEYE' } else { 'OPENCV' }
                Invoke-Step 'sfm' { & $pwsh -NoProfile -File (Join-Path $PSScriptRoot 'sfm.ps1') -Scene $scenePath -CameraModel $model3 @forceArg }
            }
            Invoke-Step 'sfm metrics' { & $pwsh -NoProfile -File $runPs1 -Scene $scenePath -Stage sfm }
            # Breaks are reported, not fatal: a diver can leave the wreck and come back.
            & $pyseg -I (Join-Path $PSScriptRoot 'check_trajectory.py') $scenePath
            if ($LASTEXITCODE -ne 0) { Write-Log 'WARN trajectory check found breaks; see colmap\trajectory.check.json before training.' }
            $global:LASTEXITCODE = 0
        }
        'train' {
            $out = Join-Path $scenePath 'uw'
            if ((Test-Path (Join-Path $out 'training.metrics.json')) -and -not $Force) { Write-Log 'SKIP train: uw\training.metrics.json exists.'; break }
            $trainArgs = @((Join-Path $PSScriptRoot 'uw_train.py'), $scenePath, '--width', "$Width", '--iters', "$Iterations", '--cap', "$Cap", '--eval-every', "$EvalEvery") + $TrainArgs
            Invoke-Step 'train (water-aware)' { & cmd /c (Join-Path $PSScriptRoot 'uw-env.cmd') @trainArgs 2>&1 | Tee-Object -FilePath (Join-Path $scenePath 'uw.train.log') }
        }
        'baseline' {
            Invoke-Step 'baseline (LichtFeld, photos as shot)' { & $pwsh -NoProfile -File $runPs1 -Scene $scenePath -Stage train -MaskMode ignore -TrainArgs @('--ppisp') @forceArg }
        }
        'crop' {
            $splat = Get-ChildItem -LiteralPath (Join-Path $scenePath 'lfs') -Filter 'splat_*.ply' -ErrorAction SilentlyContinue |
                Where-Object { $_.Name -match '^splat_(\d+)\.ply$' } | Sort-Object { [int]($_.Name -replace '\D', '') } | Select-Object -Last 1
            if (-not $splat) { throw 'crop: no lfs\splat_<iter>.ply; run the baseline stage first.' }
            $cropOut = Join-Path $splat.DirectoryName ($splat.BaseName + '_crop.ply')
            if ((Test-Path $cropOut) -and -not $Force) { Write-Log "SKIP crop: $cropOut exists."; break }
            $cropCmd = @((Join-Path $PSScriptRoot 'crop_to_structure.py'), $scenePath, '--ply', $splat.FullName, '--preview')
            if ($Structure.Count) { $cropCmd += @('--structure') + $Structure }
            if ($StructureTransform) { $cropCmd += @('--structure-transform', $StructureTransform) }
            if ($MaxDist -gt 0) { $cropCmd += @('--max-dist', $MaxDist.ToString([cultureinfo]::InvariantCulture)) }
            $cropCmd += $CropArgs
            Invoke-Step 'crop to structure' { & cmd /c (Join-Path $PSScriptRoot 'uw-env.cmd') @cropCmd }
        }
        default { throw "Unknown stage $stage" }
    }
}
Write-Log "SUCCESS stages=$($Stages -join ',')"
