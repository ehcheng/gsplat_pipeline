@echo off
rem Runs the pyuw Python with MSVC + CUDA 12.8 on PATH, which gsplat needs to (re)compile its
rem CUDA extension. Usage: uw-env.cmd <script.py> [args...]
set "PATH=C:\Program Files (x86)\Microsoft Visual Studio\Installer;%PATH%"
call "C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat" >nul 2>&1
if not defined CUDA_HOME set "CUDA_HOME=C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.8"
set "PATH=%CUDA_HOME%\bin;%PATH%"
if not defined TORCH_CUDA_ARCH_LIST set "TORCH_CUDA_ARCH_LIST=8.9"
set DISTUTILS_USE_SDK=1
if not defined MAX_JOBS set MAX_JOBS=32
set PYTHONUNBUFFERED=1
"%~dp0..\tools\pyuw\Scripts\python.exe" %*
