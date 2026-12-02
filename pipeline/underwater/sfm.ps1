#requires -Version 7.0
<#
Structure from motion for large single-diver still sets (underwater or not).

Differs from run.ps1's sfm stage, which is tuned for 300-800 frame GoPro sets:
  * Pairs come from capture order across all camera folders (staged names start with the
    capture index), so portrait and landscape frames shot seconds apart still get matched.
  * A vocabulary-tree pass adds loop closures for repeat passes over the subject.
  * global_mapper instead of the incremental mapper (hours faster past ~1,000 images).
  * The solved trajectory is checked for teleports: consecutive frames whose step is far
    above the median step (global_mapper can split a path into rigidly offset pieces).

The result lands in colmap/sparse/0; afterwards `run.ps1 -Stage sfm` only analyzes it.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $Scene,
    [string] $Root = (Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) '_workspace'),
    [ValidateSet('OPENCV', 'OPENCV_FISHEYE')] [string] $CameraModel = 'OPENCV_FISHEYE',
    [ValidateRange(2, 200)] [int] $Window = 20,
    [ValidateRange(0, 500)] [int] $LoopImages = 40,
    [ValidateRange(1000, 16384)] [int] $SiftMaxImageSize = 3200,
    [switch] $Force
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$scenePath = if ([IO.Path]::IsPathRooted($Scene)) { [IO.Path]::GetFullPath($Scene) } else { [IO.Path]::GetFullPath((Join-Path $Root $Scene)) }
$images = Join-Path $scenePath 'images'
$colmapDir = Join-Path $scenePath 'colmap'
$db = Join-Path $colmapDir 'database.db'
$sparse = Join-Path $colmapDir 'sparse'
$globalOut = Join-Path $colmapDir 'global'
$log = Join-Path $scenePath 'log.txt'
$colmap = if ($env:COLMAP_PATH) { $env:COLMAP_PATH } else { (Get-ChildItem (Join-Path $PSScriptRoot '..\tools\colmap*\bin\colmap.exe') | Sort-Object FullName | Select-Object -Last 1).FullName }
if (-not (Test-Path -LiteralPath $images)) { throw "Run extract first: $images is missing." }

function Write-Log([string] $m) { $l = "[{0}] uw-sfm {1}" -f (Get-Date -Format 'yyyy-MM-ddTHH:mm:ss.fffK'), $m; Add-Content -LiteralPath $log -Value $l -Encoding utf8; Write-Host $l }
function Invoke-Colmap([string[]] $a) {
    Write-Log ("COMMAND colmap " + ($a -join ' '))
    $t = [Diagnostics.Stopwatch]::StartNew()
    & $colmap @a 2>&1 | ForEach-Object { $_.ToString() } | Add-Content -LiteralPath $log -Encoding utf8
    if ($LASTEXITCODE -ne 0) { throw "colmap $($a[0]) failed with exit code $LASTEXITCODE" }
    Write-Log ("DONE colmap {0} in {1:N1} min" -f $a[0], $t.Elapsed.TotalMinutes)
}

New-Item -ItemType Directory -Force -Path $colmapDir, $sparse | Out-Null
if ($Force) { foreach ($p in @($db, $globalOut)) { if (Test-Path $p) { Remove-Item -Recurse -Force $p } }; Get-ChildItem $sparse -Directory | Remove-Item -Recurse -Force }
if (@(Get-ChildItem $sparse -Directory).Count -gt 0) { throw "colmap/sparse already holds a model; pass -Force to redo SfM." }

# 1. Features (one intrinsics set per camera folder).
if (-not (Test-Path $db)) {
    Invoke-Colmap @('feature_extractor', '--database_path', $db, '--image_path', $images, '--ImageReader.camera_model', $CameraModel,
        '--ImageReader.single_camera_per_folder', '1', '--FeatureExtraction.use_gpu', '1', '--FeatureExtraction.max_image_size', "$SiftMaxImageSize")
}

# 2. Temporal pairs across folders, by the capture-index prefix the staging step gave every file.
$names = @(Get-ChildItem -LiteralPath $images -Recurse -File -Include *.jpg, *.jpeg, *.png, *.tif, *.tiff |
    ForEach-Object { [IO.Path]::GetRelativePath($images, $_.FullName).Replace('\', '/') } |
    Sort-Object { [IO.Path]::GetFileName($_) })
$pairs = [Collections.Generic.List[string]]::new()
for ($i = 0; $i -lt $names.Count; $i++) { for ($j = $i + 1; $j -le [math]::Min($names.Count - 1, $i + $Window); $j++) { $pairs.Add("$($names[$i]) $($names[$j])") } }
$pairsPath = Join-Path $colmapDir 'pairs.temporal.txt'
[IO.File]::WriteAllLines($pairsPath, $pairs)
Write-Log "pairs: $($pairs.Count) temporal pairs (window $Window) over $($names.Count) images."
Invoke-Colmap @('matches_importer', '--database_path', $db, '--match_list_path', $pairsPath, '--match_type', 'pairs', '--FeatureMatching.use_gpu', '1')

# 3. Loop closures.
if ($LoopImages -gt 0) {
    Invoke-Colmap @('vocab_tree_matcher', '--database_path', $db, '--VocabTreeMatching.num_images', "$LoopImages", '--FeatureMatching.use_gpu', '1')
}

# 4. Global SfM.
if (Test-Path $globalOut) { Remove-Item -Recurse -Force $globalOut }
New-Item -ItemType Directory -Force -Path $globalOut | Out-Null
Invoke-Colmap @('global_mapper', '--database_path', $db, '--image_path', $images, '--output_path', $globalOut)
$models = @(Get-ChildItem $globalOut -Directory | Where-Object { Test-Path (Join-Path $_.FullName 'images.bin') })
if ($models.Count -eq 0) { throw 'global_mapper produced no model.' }
$best = $models | Sort-Object { (Get-Item (Join-Path $_.FullName 'images.bin')).Length } -Descending | Select-Object -First 1
Write-Log "global_mapper produced $($models.Count) model(s); keeping $($best.Name) (largest images.bin)."
Copy-Item -Recurse -LiteralPath $best.FullName -Destination (Join-Path $sparse '0')
Write-Log 'DONE uw-sfm: model in colmap/sparse/0. Next: run.ps1 -Stage sfm (analyze), then check_trajectory.py.'
