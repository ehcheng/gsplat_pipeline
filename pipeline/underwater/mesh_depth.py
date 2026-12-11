"""Mesh depth maps and a mesh-sampled init cloud for LichtFeld, from an aligned survey mesh.

LichtFeld's depth loss (--use-depth-loss) reads one-channel 16-bit PNGs from <dataset>\\depths,
named like the images (cam1\\0001_x.png for images\\cam1\\0001_x.jpg); 0 means "no depth here".
It fits each map to the render with a scale and shift anchored on SfM points, so the encoding
scale does not matter, but the quantity must be the one LichtFeld renders: distance along the
ray for fisheye cameras, z for pinhole ones.

This casts every training pixel's ray against the mesh (NVIDIA Warp BVH on the GPU), with
the COLMAP intrinsics at the training width, and writes:

  <out>\\depths\\camN\\<image>.png   ray distance (fisheye) or z (pinhole), 16-bit, 0 = open water
  <out>\\images, masks, sparse        junctions to the scene's own, so <out> is a LichtFeld dataset
  <out>\\mesh_init.ply               --init-points area-weighted samples of the mesh with its
                                     vertex colours, for LichtFeld --init
  <out>\\mesh_depth.json             encoding scale, hit rates

Usage (pyuw venv):
  pipeline\\underwater\\uw-env.cmd pipeline\\underwater\\mesh_depth.py <scene>
      [--mesh <scene>\\metashape\\mesh.ply] [--transform <scene>\\metashape\\to_colmap.json]
      [--out <scene>\\colmap_mesh] [--width 3840] [--init-points 2000000]
"""
import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import warp as wp
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from crop_to_structure import qvec_to_R, read_mesh, sample_faces, structure_transform  # noqa: E402
from uw_train import camera_intrinsics, camera_rays, read_cameras, read_images  # noqa: E402

DEV = 'cuda'


@wp.kernel
def cast(mesh: wp.uint64, origin: wp.vec3, c2w: wp.mat33, rays: wp.array(dtype=wp.vec3), along_z: int,
         max_t: float, scale: float, out: wp.array(dtype=wp.uint16)):
    """Camera-space ray i, rotated to the world, against the mesh -> quantised range (0 = no hit)."""
    i = wp.tid()
    q = wp.mesh_query_ray(mesh, origin, c2w * rays[i], max_t)
    d = float(0.0)
    if q.result:
        d = q.t
        if along_z != 0:
            d = q.t * rays[i][2]
    out[i] = wp.uint16(wp.clamp(wp.round(d * scale), 0.0, 65535.0))


def junction(link, target):
    """Directory junction link -> target, replacing one that points elsewhere (a moved scene)."""
    if os.path.lexists(link):
        if os.path.realpath(link) == os.path.realpath(target):
            return
        os.rmdir(link)  # removes the junction only
    import _winapi
    _winapi.CreateJunction(os.path.abspath(target), link)


def save_png(q, h, w, dst):
    Image.fromarray(q.reshape(h, w)).save(dst, compress_level=1)
    return np.count_nonzero(q) / q.size


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('scene')
    ap.add_argument('--mesh')
    ap.add_argument('--transform')
    ap.add_argument('--sparse', help='COLMAP model (default <scene>\\colmap\\sparse\\0)')
    ap.add_argument('--out', help='dataset folder to write (default <scene>\\colmap_mesh)')
    ap.add_argument('--width', type=int, default=3840, help='long side of the depth maps (= LichtFeld --max-width)')
    ap.add_argument('--init-points', type=int, default=2_000_000)
    ap.add_argument('--max-range', type=float, default=0, help='encoding ceiling in COLMAP units (default: mesh bbox diagonal)')
    ap.add_argument('--force', action='store_true')
    args = ap.parse_args()

    scene = os.path.abspath(args.scene)
    mesh_path = args.mesh or os.path.join(scene, 'metashape', 'mesh.ply')
    tf_path = args.transform or os.path.join(scene, 'metashape', 'to_colmap.json')
    sparse = args.sparse or os.path.join(scene, 'colmap', 'sparse', '0')
    out = args.out or os.path.join(scene, 'colmap_mesh')
    init_path = os.path.join(out, 'mesh_init.ply')
    os.makedirs(out, exist_ok=True)
    t0 = time.time()

    for name, target in (('images', os.path.join(scene, 'images')), ('masks', os.path.join(scene, 'colmap', 'masks'))):
        if os.path.isdir(target):
            junction(os.path.join(out, name), target)
    os.makedirs(os.path.join(out, 'sparse'), exist_ok=True)
    junction(os.path.join(out, 'sparse', '0'), sparse)

    cams = read_cameras(os.path.join(sparse, 'cameras.bin'))
    imgs = sorted(read_images(os.path.join(sparse, 'images.bin')), key=lambda r: r['name'])
    todo = [(r, os.path.join(out, 'depths', os.path.splitext(r['name'])[0] + '.png')) for r in imgs]
    todo = [(r, dst) for r, dst in todo if args.force or not os.path.exists(dst)]
    make_init = args.init_points and (args.force or not os.path.exists(init_path))
    if not todo and not make_init:
        print(f'nothing to do: all {len(imgs)} depth maps exist in {out} (--force to redo)')
        return

    xyz, tri, v = read_mesh(mesh_path, structure_transform(tf_path))
    print(f'mesh {len(xyz)} vertices, {len(tri)} faces in {time.time() - t0:.0f}s', flush=True)
    max_range = args.max_range or float(np.linalg.norm(xyz.max(0) - xyz.min(0)))

    # Init cloud: area-weighted samples, colour interpolated from the vertices.
    if make_init:
        p, pick, w = sample_faces(xyz, tri, args.init_points)
        col = np.full((len(p), 3), 128, np.uint8)
        if 'red' in v.dtype.names:
            rgb = np.stack([v['red'], v['green'], v['blue']], 1).astype(np.float32)
            col = (w[:, :, None] * rgb[tri[pick]]).sum(1).round().clip(0, 255).astype(np.uint8)
        arr = np.empty(len(p), dtype=[('x', 'f4'), ('y', 'f4'), ('z', 'f4'), ('red', 'u1'), ('green', 'u1'), ('blue', 'u1')])
        arr['x'], arr['y'], arr['z'] = p[:, 0], p[:, 1], p[:, 2]
        arr['red'], arr['green'], arr['blue'] = col[:, 0], col[:, 1], col[:, 2]
        from plyfile import PlyData, PlyElement
        PlyData([PlyElement.describe(arr, 'vertex')]).write(init_path)
        print(f'init cloud {len(p)} points -> {init_path}', flush=True)
        del p, pick, w, col, arr

    wp.init()
    mesh = wp.Mesh(points=wp.array(xyz.astype(np.float32), dtype=wp.vec3, device=DEV),
                   indices=wp.array(tri.astype(np.int32, copy=False).ravel(), dtype=wp.int32, device=DEV))
    del xyz, tri, v  # the BVH holds its own copy; ~2 GB of host memory freed for the loop
    print(f'BVH ready, {time.time() - t0:.0f}s', flush=True)

    per_cam = {}  # (camera, w, h) -> intrinsics, camera-space rays and an output buffer on the GPU
    pool = ThreadPoolExecutor(8)
    pending, hit_rates = [], []
    scale = 65535.0 / max_range
    for k, (r, dst) in enumerate(todo):
        cam = cams[r['cam']]
        intr = camera_intrinsics(cam, args.width)
        w, h, model = intr[0], intr[1], intr[6]
        key = (r['cam'], w, h)
        if key not in per_cam:
            rays = camera_rays(*intr[2:6], w, h, model, intr[7]).reshape(-1, 3).float().cpu().numpy()
            per_cam[key] = (wp.array(rays, dtype=wp.vec3, device=DEV), wp.empty(w * h, dtype=wp.uint16, device=DEV))
        rays, buf = per_cam[key]
        R = qvec_to_R(r['q'])  # world-to-camera; camera-to-world is R^T
        center = -R.T @ np.asarray(r['t'])
        wp.launch(cast, dim=w * h, device=DEV,
                  inputs=[mesh.id, wp.vec3(*center), wp.mat33(*R.T.ravel()), rays, int(model == 'pinhole'), max_range, scale],
                  outputs=[buf])
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        pending.append(pool.submit(save_png, buf.numpy(), h, w, dst))  # numpy() waits for the cast
        if len(pending) > 32:
            hit_rates.append(pending.pop(0).result())
        if k % 100 == 0:
            print(f'{k}/{len(todo)} {r["name"]} ({time.time() - t0:.0f}s)', flush=True)
    hit_rates += [f.result() for f in pending]
    report = dict(mesh=mesh_path, transform=tf_path, sparse=sparse, width=args.width, max_range=max_range,
                  encoding='uint16 = range * 65535 / max_range (fisheye: distance along the ray; pinhole: z); 0 = no hit',
                  images=len(imgs), written=len(hit_rates),
                  hit_rate=dict(median=float(np.median(hit_rates)), min=float(np.min(hit_rates))) if hit_rates else None,
                  init_cloud=init_path if args.init_points else None, seconds=round(time.time() - t0))
    json.dump(report, open(os.path.join(out, 'mesh_depth.json'), 'w'), indent=2)
    print(f'done: {len(hit_rates)} depth maps, {report["seconds"]}s -> {out}', flush=True)


if __name__ == '__main__':
    main()
