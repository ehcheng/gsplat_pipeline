"""Patches the pyuw venv's gsplat 1.5.3 in place. Idempotent; run by setup-pyuw.ps1.

1. Build flags for MSVC (gsplat/cuda/_backend.py)
   * '-Wno-attributes' is a GCC flag; cl.exe rejects it.
   * windows.h pulls in rpcndr.h, whose '#define small char' breaks a torch header;
     WIN32_LEAN_AND_MEAN keeps rpcndr.h out, NOMINMAX keeps min/max macros out.
   * NDEBUG: MSVC keeps C asserts by default, and a leftover assert(channels == 3) in the 3DGUT
     rasterizer rejects the extra colour channels uw_train.py renders (the kernels support them).

2. Fisheye field of view (gsplat/cuda/include/Cameras.cuh, OpenCVFisheyeCameraModel)
   gsplat caps the projectable angle at max_radius_pixels / focal_length, a normalised image
   radius used as if it were an angle. That holds only for an ideal equidistant lens. The
   Nikon 16 mm fisheye behind a dome maps its corners (normalised radius 1.257) to 81 degrees,
   but the cap stopped at 72 degrees, so splats never reached the corners of any photo and the
   loss there leaked into the vignette and water terms. The patch inverts the lens polynomial
   instead (Newton), keeping the monotonic-range limit gsplat already computes.

After patching, the extension recompiles on next use (uw-env.cmd gsplat_selftest.py).
"""
import os
import sys

root = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), '..', 'tools', 'pyuw', 'Lib', 'site-packages', 'gsplat')


def patch(path, old, new, marker):
    text = open(path, encoding='utf-8').read()
    if marker in text:
        print(f'already patched: {os.path.relpath(path, root)} ({marker})')
        return
    if text.count(old) != 1:
        raise SystemExit(f'{path}: expected one occurrence of the original code; gsplat changed upstream, review by hand.')
    open(path, 'w', encoding='utf-8', newline='\n').write(text.replace(old, new))
    print(f'patched: {os.path.relpath(path, root)} ({marker})')


backend = os.path.join(root, 'cuda', '_backend.py')
patch(backend,
      'extra_cflags = [opt_level, "-Wno-attributes"]',
      'extra_cflags = ([opt_level.replace("-O3", "/O2").replace("-O0", "/Od"), "/DWIN32_LEAN_AND_MEAN", "/DNOMINMAX", "/DNDEBUG"] if os.name == "nt" else [opt_level, "-Wno-attributes"])  # gsplats: MSVC',
      '/DNDEBUG')
patch(backend,
      'extra_cuda_cflags = [opt_level]\n',
      'extra_cuda_cflags = [opt_level] + (["-DWIN32_LEAN_AND_MEAN", "-DNOMINMAX", "-DNDEBUG"] if os.name == "nt" else [])  # gsplats: MSVC\n',
      '"-DNDEBUG"]')

cameras = os.path.join(root, 'cuda', 'include', 'Cameras.cuh')
patch(cameras,
      """        max_angle =
            min(max_angle,
                max(max_radius_pixels / parameters.focal_length[0],
                    max_radius_pixels / parameters.focal_length[1]));
""",
      """        // gsplats patch: invert the lens polynomial for the angle of the farthest image
        // corner (the stock code used the normalised radius as an angle, which is only
        // right for an equidistant lens), plus a small margin for splats straddling it.
        {
            float const r_max = max(max_radius_pixels / parameters.focal_length[0],
                                    max_radius_pixels / parameters.focal_length[1]);
            float th = min(r_max, max_angle);
            for (int it = 0; it < 30; ++it) {
                float const t2 = th * th;
                float const f = th * (1.f + t2 * (k1 + t2 * (k2 + t2 * (k3 + t2 * k4)))) - r_max;
                float const df = 1.f + t2 * (3.f * k1 + t2 * (5.f * k2 + t2 * (7.f * k3 + t2 * 9.f * k4)));
                if (!(df > 1e-6f)) break;
                th = min(max(th - f / df, 0.f), max_angle);
            }
            max_angle = min(max_angle, th + 0.05f);
        }
""",
      'gsplats patch: invert the lens polynomial')
