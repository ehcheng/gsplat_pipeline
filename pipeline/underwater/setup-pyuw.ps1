#requires -Version 5.1
<#
Creates pipeline\tools\pyuw, the Python environment for the underwater trainer (uw_train.py):
torch built for CUDA 12.8 (matching the installed toolkit, so gsplat's kernels can be compiled)
and gsplat 1.5.3, which JIT-compiles its CUDA extension on first use.

gsplat_patches.py then fixes gsplat's build flags for MSVC and its fisheye field-of-view cap
(see that file). Finally run, once (about 10 minutes, compiles the extension):
  pipeline\underwater\uw-env.cmd pipeline\underwater\gsplat_selftest.py
#>
param([string] $Python = 'C:\python311\python.exe')
$ErrorActionPreference = 'Stop'
$venv = Join-Path $PSScriptRoot '..\tools\pyuw'
if (-not (Test-Path (Join-Path $venv 'Scripts\python.exe'))) { & $Python -m venv $venv }
$py = Join-Path $venv 'Scripts\python.exe'
& $py -m pip install -q --upgrade pip
& $py -m pip install -q torch==2.11.0 torchvision --index-url https://download.pytorch.org/whl/cu128
& $py -m pip install -q gsplat==1.5.3 ninja numpy pillow opencv-python plyfile scipy packaging jaxtyping rich setuptools wheel
& $py (Join-Path $PSScriptRoot 'gsplat_patches.py') (Join-Path $venv 'Lib\site-packages\gsplat')
if ($LASTEXITCODE -ne 0) { throw 'gsplat_patches.py failed.' }
