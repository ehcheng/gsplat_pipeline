"""Crop an underwater splat to the photographed surfaces.

A trainer that knows nothing about water (LichtFeld, plain 3DGS) explains the water colour
with fog: large, semi-transparent splats in open water between the cameras and the subject.
On the reference dive set 35 % of LichtFeld's splats lay more than 0.8 x the median camera
range from any SfM point and they carried 99 % of the model's opacity x area, so every view
from outside the capture looked through a blue cloud. Training views look fine; novel views
do not.

This keeps only the splats that sit on something:

  1. Structure = SfM points with at least --min-neighbors others within --density-radius
     (isolated points from marine snow or bad matches do not count), plus the points of any
     --structure PLY (a surveyor's mesh or dense cloud, mapped into the COLMAP frame by the
     to_colmap.json beside it or --structure-transform; mesh faces are sampled by area).
  2. Keep a splat if its centre is within --max-dist of the structure and its largest axis is
     below --max-size.

Distances are multiples of d_med, the median distance from an SfM point to its nearest camera
(about 0.5 units on the reference set), so the defaults carry over between COLMAP scales:
--max-dist 0.2 and --max-size 0.2 there are 0.1 units, which kept 2.57 M of 5 M splats.

Usage (pyuw venv, for scipy/plyfile; --preview also needs torch + gsplat):
  pipeline\\underwater\\uw-env.cmd pipeline\\underwater\\crop_to_structure.py <scene>
      [--ply <scene>\\lfs\\splat_30000.ply] [--out <ply>_crop.ply]
      [--max-dist 0.2] [--max-size 0.2] [--density-radius 0.1] [--min-neighbors 8]
      [--structure mesh.ply ...] [--structure-transform T.json] [--structure-only]
      [--preview]

Writes the cropped PLY (every property kept, SH included), <out>.crop.json with the counts,
and with --preview <out>.preview.jpg: four outside views before (top) and after (bottom).
"""
import argparse
import glob
import json
import math
import os
import re
import struct
import sys
import time

import numpy as np
from plyfile import PlyData, PlyElement
from scipy.spatial import cKDTree

FAR_SHARE = (0.2, 0.4, 0.8)  # x d_med: the report gives the share of splats beyond each


def qvec_to_R(q):
    w, x, y, z = q
    return np.array([[1 - 2 * y * y - 2 * z * z, 2 * x * y - 2 * w * z, 2 * x * z + 2 * w * y],
                     [2 * x * y + 2 * w * z, 1 - 2 * x * x - 2 * z * z, 2 * y * z - 2 * w * x],
                     [2 * x * z - 2 * w * y, 2 * y * z + 2 * w * x, 1 - 2 * x * x - 2 * y * y]], np.float64)


def read_image_poses(path):
    """images.bin -> [(name, world-to-camera R, camera centre)]."""
    out = []
    with open(path, 'rb') as f:
        n = struct.unpack('<Q', f.read(8))[0]
        for _ in range(n):
            f.read(4)
            q = struct.unpack('<dddd', f.read(32))
            t = np.array(struct.unpack('<ddd', f.read(24)))
            f.read(4)
            name = bytearray()
            while (c := f.read(1)) != b'\x00':
                name += c
            npts = struct.unpack('<Q', f.read(8))[0]
            f.seek(24 * npts, 1)
            R = qvec_to_R(q)
            out.append((name.decode(), R, -R.T @ t))
    return out


def read_camera_centers(path):
    poses = read_image_poses(path)
    centers = np.asarray([c for _, _, c in poses])
    ups = np.asarray([-R[1] for _, R, _ in poses])  # camera -y in world: "up" in the photo
    return centers, ups


def read_points(path):
    xyz = []
    with open(path, 'rb') as f:
        n = struct.unpack('<Q', f.read(8))[0]
        for _ in range(n):
            xyz.append(struct.unpack('<Qddd', f.read(32))[1:])
            f.seek(11, 1)  # rgb + error
            tl = struct.unpack('<Q', f.read(8))[0]
            f.seek(8 * tl, 1)
    return np.asarray(xyz, np.float64)


def read_ply_lists(path):
    """PlyData, reading triangle faces with a fixed list length when the file allows it.

    A 28 M-face mesh takes minutes through plyfile's per-face list path and seconds with
    known_list_len; a mesh with any non-triangle face falls back to the slow path.
    """
    try:
        return PlyData.read(path, known_list_len={'face': {'vertex_indices': 3}})
    except Exception:
        return PlyData.read(path)


def read_mesh(path, M=np.eye(4)):
    """PLY -> (vertices mapped by M, triangles or None, vertex record array)."""
    ply = read_ply_lists(path)
    v = ply['vertex'].data
    xyz = np.stack([v['x'], v['y'], v['z']], 1).astype(np.float64) @ M[:3, :3].T + M[:3, 3]
    if 'face' not in [e.name for e in ply.elements]:
        return xyz, None, v
    faces = ply['face'].data
    col = faces['vertex_indices' if 'vertex_indices' in faces.dtype.names else faces.dtype.names[0]]
    if col.dtype != object:
        tri = np.asarray(col).reshape(-1, 3)
    else:
        tri = np.array([f for f in col if len(f) == 3], np.int64)
    return xyz, tri, v


def face_areas(xyz, tri):
    """Triangle areas (float32 corners: ~4 GB less peak memory than float64 on a 28 M-face mesh)."""
    p = xyz.astype(np.float32)
    a = p[tri[:, 0]]
    return 0.5 * np.linalg.norm(np.cross(p[tri[:, 1]] - a, p[tri[:, 2]] - a), axis=1)


def sample_faces(xyz, tri, n, seed=0):
    """n area-weighted uniform samples on the triangles -> (points, face index, barycentric weights)."""
    area = face_areas(xyz, tri)
    rng = np.random.default_rng(seed)
    pick = rng.choice(len(tri), n, p=area / area.sum())
    s, r2 = np.sqrt(rng.random(n)), rng.random(n)
    w = np.stack([1 - s, s * (1 - r2), s * r2], 1)
    t = tri[pick]
    pts = w[:, :1] * xyz[t[:, 0]] + w[:, 1:2] * xyz[t[:, 1]] + w[:, 2:] * xyz[t[:, 2]]
    return pts, pick, w


def structure_points(path, spacing, M=np.eye(4)):
    """Vertices of a point cloud, or area-weighted samples of a mesh's faces (one per spacing^2),
    mapped by M into the COLMAP frame. spacing is in COLMAP units."""
    xyz, tri, _ = read_mesh(path, M)
    if tri is None:
        return xyz
    n = int(min(max(face_areas(xyz, tri).sum() / spacing ** 2, len(xyz)), 40e6))
    return np.concatenate([xyz, sample_faces(xyz, tri, n)[0]])


def structure_transform(path):
    """4x4 from a to_colmap.json (align_metashape.py)."""
    return np.asarray(json.load(open(path))['matrix'], np.float64)


def newest_splat(scene):
    plys = [p for p in glob.glob(os.path.join(scene, 'lfs', 'splat_*.ply')) if re.search(r'splat_\d+\.ply$', p)]
    if not plys:
        sys.exit(f'No lfs\\splat_<iter>.ply in {scene}; pass --ply.')
    return max(plys, key=lambda p: int(re.search(r'splat_(\d+)\.ply$', p).group(1)))


def preview(v, keep, centers, ups, sfm, out_path):
    import torch
    from gsplat import rasterization
    from PIL import Image, ImageDraw
    dev = 'cuda'
    T = lambda a: torch.tensor(np.ascontiguousarray(a), device=dev, dtype=torch.float32)
    means = T(np.stack([v['x'], v['y'], v['z']], 1))
    scales = torch.exp(T(np.stack([v['scale_0'], v['scale_1'], v['scale_2']], 1)))
    quats = torch.nn.functional.normalize(T(np.stack([v[f'rot_{i}'] for i in range(4)], 1)), dim=-1)
    opac = torch.sigmoid(T(v['opacity']))
    rest = sorted((n for n in v.dtype.names if n.startswith('f_rest_')), key=lambda n: int(n[7:]))
    deg = int(round(math.sqrt(len(rest) // 3 + 1))) - 1
    sh = T(np.stack([v[f'f_dc_{i}'] for i in range(3)], 1))[:, None]
    if deg > 0:
        sh = torch.cat([sh, T(np.stack([v[n] for n in rest], 1)).reshape(-1, 3, len(rest) // 3).transpose(1, 2)], 1)
    up = ups.mean(0); up /= np.linalg.norm(up)
    c = np.median(sfm, 0)
    radius = np.median(np.linalg.norm(centers - c, axis=1))
    a = np.cross(up, [1.0, 0, 0]) if abs(up[0]) < 0.9 else np.cross(up, [0, 1.0, 0]); a /= np.linalg.norm(a)
    b = np.cross(up, a)
    W, H = 960, 640
    f = 0.5 * H / math.tan(math.radians(30))
    K = torch.tensor([[f, 0, W / 2], [0, f, H / 2], [0, 0, 1]], device=dev, dtype=torch.float32)
    km = T(keep).bool()
    rows = []
    for label, m in (('before', torch.ones_like(km)), ('after', km)):
        tiles = []
        for az in (0, 90, 180, 270):
            t, e = math.radians(az), math.radians(30)
            eye = c + 2.2 * radius * (math.cos(e) * (math.cos(t) * a + math.sin(t) * b) + math.sin(e) * up)
            z = c - eye; z /= np.linalg.norm(z)
            x = np.cross(z, up); x /= np.linalg.norm(x)
            y = np.cross(z, x)
            M = np.eye(4); M[:3, :3] = np.stack([x, y, z]); M[:3, 3] = -M[:3, :3] @ eye
            with torch.no_grad():
                img, alpha, _ = rasterization(means[m], quats[m], scales[m], opac[m], sh[m], T(M)[None], K[None], W, H,
                                              sh_degree=deg, near_plane=0.01)
            img = (img + (1 - alpha) * 0.11)[0].clamp(0, 1)
            im = Image.fromarray((img * 255).byte().cpu().numpy())
            ImageDraw.Draw(im).text((8, 8), f'{label}  az {az}  {int(m.sum()) / 1e6:.2f} M', fill=(255, 255, 0))
            tiles.append(im)
        row = Image.new('RGB', (W * 4, H))
        for i, im in enumerate(tiles):
            row.paste(im, (i * W, 0))
        rows.append(row)
    grid = Image.new('RGB', (W * 4, H * 2))
    for i, r in enumerate(rows):
        grid.paste(r, (0, i * H))
    grid.save(out_path, quality=88)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('scene')
    ap.add_argument('--ply', help='splat to crop (default: newest <scene>\\lfs\\splat_<iter>.ply)')
    ap.add_argument('--out', help='output PLY (default: <ply>_crop.ply)')
    ap.add_argument('--sparse', help='COLMAP model (default <scene>\\colmap\\sparse\\0)')
    ap.add_argument('--max-dist', type=float, default=0.2, help='x d_med: farthest a splat centre may be from structure')
    ap.add_argument('--max-size', type=float, default=0.2, help='x d_med: largest splat axis kept')
    ap.add_argument('--density-radius', type=float, default=0.1, help='x d_med: neighbourhood for the SfM density test')
    ap.add_argument('--min-neighbors', type=int, default=8, help='SfM points with fewer neighbours are not structure')
    ap.add_argument('--structure', nargs='*', default=[], help='extra structure PLYs in the COLMAP frame (mesh or points)')
    ap.add_argument('--structure-transform', help='JSON {"matrix": 4x4} mapping --structure files into the COLMAP frame '
                    '(default: to_colmap.json beside the first --structure file, if any)')
    ap.add_argument('--structure-only', action='store_true', help='ignore SfM points; crop to --structure alone')
    ap.add_argument('--preview', action='store_true', help='render before/after outside views (needs torch + gsplat)')
    args = ap.parse_args()

    t0 = time.time()
    scene = os.path.abspath(args.scene)
    sparse = args.sparse or os.path.join(scene, 'colmap', 'sparse', '0')
    ply_path = args.ply or newest_splat(scene)
    out = args.out or os.path.splitext(ply_path)[0] + '_crop.ply'

    centers, ups = read_camera_centers(os.path.join(sparse, 'images.bin'))
    sfm = read_points(os.path.join(sparse, 'points3D.bin'))
    d_cam, _ = cKDTree(centers).query(sfm, workers=-1)
    d_med = float(np.median(d_cam))
    print(f'{len(sfm)} SfM points, {len(centers)} cameras, d_med {d_med:.4f}', flush=True)

    parts = []
    if not args.structure_only:
        tree = cKDTree(sfm)
        counts = tree.query_ball_point(sfm, args.density_radius * d_med, workers=-1, return_length=True)
        dense = sfm[counts >= args.min_neighbors]
        print(f'SfM structure: {len(dense)} of {len(sfm)} points pass the density test', flush=True)
        parts.append(dense)
    if args.structure:
        tf = args.structure_transform
        if not tf and os.path.exists(beside := os.path.join(os.path.dirname(os.path.abspath(args.structure[0])), 'to_colmap.json')):
            tf = beside
            print(f'structure transform: {tf} (found beside the structure file)', flush=True)
        M = structure_transform(tf) if tf else np.eye(4)
        for p in args.structure:
            pts = structure_points(p, 0.02 * d_med, M)
            print(f'structure {os.path.basename(p)}: {len(pts)} points', flush=True)
            parts.append(pts)
    if not parts:
        sys.exit('No structure: drop --structure-only or pass --structure.')
    structure = np.concatenate(parts)

    ply = PlyData.read(ply_path)
    v = ply['vertex'].data
    xyz = np.stack([v['x'], v['y'], v['z']], 1).astype(np.float64)
    sc = np.exp(np.stack([v['scale_0'], v['scale_1'], v['scale_2']], 1))
    smax = sc.max(1)
    opac = 1 / (1 + np.exp(-v['opacity'].astype(np.float64)))
    # Exact distances are only needed up to the largest threshold used; beyond it the query
    # returns inf. Far open-water splats are the slow queries (13 min uncapped on 29 M points).
    bound = max(args.max_dist, *FAR_SHARE) * d_med
    dist, _ = cKDTree(structure).query(xyz, workers=-1, distance_upper_bound=bound)
    keep = (dist < args.max_dist * d_med) & (smax < args.max_size * d_med)

    weight = opac * np.sort(sc, 1)[:, 1:].prod(1)  # opacity x area of the two largest axes
    report = dict(
        input=ply_path, output=out, d_med=d_med,
        max_dist_units=args.max_dist * d_med, max_size_units=args.max_size * d_med,
        density_radius_units=args.density_radius * d_med, min_neighbors=args.min_neighbors,
        structure_files=args.structure, structure_only=args.structure_only, structure_points=int(len(structure)),
        splats_in=int(len(v)), splats_kept=int(keep.sum()),
        removed_share_of_opacity_area=float(weight[~keep].sum() / weight.sum()),
        far_share={f'>{k}x d_med': float((dist > k * d_med).mean()) for k in FAR_SHARE},
    )
    PlyData([PlyElement.describe(v[keep], 'vertex')], comments=ply.comments).write(out)
    with open(os.path.splitext(out)[0] + '.crop.json', 'w') as f:
        json.dump(report, f, indent=2)
    print(f'kept {keep.sum()} of {len(v)} splats ({report["removed_share_of_opacity_area"] * 100:.1f} % of opacity x area '
          f'removed) -> {out} in {time.time() - t0:.0f}s', flush=True)
    if args.preview:
        preview(v, keep, centers, ups, sfm, os.path.splitext(out)[0] + '.preview.jpg')
        print('preview:', os.path.splitext(out)[0] + '.preview.jpg')


if __name__ == '__main__':
    main()
