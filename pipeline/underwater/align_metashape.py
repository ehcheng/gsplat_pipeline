"""Fit the similarity transform from a Metashape project's frame to our COLMAP frame.

Both solves used the same photos, so the camera centres pair up by name. Umeyama gives the
scale, rotation and translation that map Metashape centres onto COLMAP centres; outliers
(either solve placing a photo badly) are dropped and the fit repeated. The camera rotations
are then compared as an independent check: a correct fit makes them agree to a fraction of a
degree, because nothing in the fit used them.

Export from Metashape (all in the same frame: the chunk's local coordinates, no shift):
  File > Export > Export Cameras    -> Agisoft XML (cameras.xml)
  File > Export > Export Model      -> binary PLY with vertex colours (mesh.ply)

Usage (pyuw venv):
  pipeline\\underwater\\uw-env.cmd pipeline\\underwater\\align_metashape.py <scene>
      [--xml <scene>\\metashape\\cameras.xml] [--sparse <scene>\\colmap\\sparse\\0]
      [--out <scene>\\metashape\\to_colmap.json] [--outlier 5]

Writes {"matrix": 4x4, ...stats} for crop_to_structure.py --structure-transform. Metashape
camera labels are matched to COLMAP image names without folder and extension.
"""
import argparse
import json
import os
import sys
import xml.etree.ElementTree as ET

import numpy as np
from scipy.spatial import cKDTree

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from crop_to_structure import read_image_poses, read_points  # noqa: E402


def read_colmap_images(path):
    """name stem -> (centre, camera-to-world rotation)."""
    return {os.path.splitext(os.path.basename(name))[0]: (c, R.T) for name, R, c in read_image_poses(path)}


def read_metashape_cameras(path):
    """label -> (centre, camera-to-world rotation) in the chunk's exported frame."""
    root = ET.parse(path).getroot()
    chunk = root.find('chunk')
    S = np.eye(4)
    ct = chunk.find('transform')  # chunk transform, present when the chunk is referenced
    if ct is not None:
        R = np.array(ct.findtext('rotation', '1 0 0 0 1 0 0 0 1').split(), float).reshape(3, 3)
        t = np.array(ct.findtext('translation', '0 0 0').split(), float)
        s = float(ct.findtext('scale', '1'))
        S[:3, :3], S[:3, 3] = s * R, t
    out = {}
    for cam in chunk.iter('camera'):
        tr = cam.findtext('transform')
        if not tr or cam.get('enabled', 'true') in ('false', '0'):
            continue
        T = S @ np.array(tr.split(), float).reshape(4, 4)
        s = np.cbrt(np.linalg.det(T[:3, :3]))
        out[cam.get('label')] = (T[:3, 3], T[:3, :3] / s)
    return out, ct is not None


def umeyama(src, dst):
    mu_s, mu_d = src.mean(0), dst.mean(0)
    a, b = src - mu_s, dst - mu_d
    U, D, Vt = np.linalg.svd(b.T @ a / len(src))
    E = np.eye(3)
    if np.linalg.det(U) * np.linalg.det(Vt) < 0:
        E[2, 2] = -1
    R = U @ E @ Vt
    s = np.trace(np.diag(D) @ E) / a.var(0).sum()
    return s, R, mu_d - s * R @ mu_s


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('scene')
    ap.add_argument('--xml', help='Metashape camera export (default <scene>\\metashape\\cameras.xml)')
    ap.add_argument('--sparse', help='COLMAP model (default <scene>\\colmap\\sparse\\0)')
    ap.add_argument('--out', help='transform JSON (default next to the XML: to_colmap.json)')
    ap.add_argument('--outlier', type=float, default=5.0, help='drop cameras beyond this x median residual, then refit')
    args = ap.parse_args()

    scene = os.path.abspath(args.scene)
    xml = args.xml or os.path.join(scene, 'metashape', 'cameras.xml')
    sparse = args.sparse or os.path.join(scene, 'colmap', 'sparse', '0')
    out = args.out or os.path.join(os.path.dirname(xml), 'to_colmap.json')

    ms, had_chunk_transform = read_metashape_cameras(xml)
    cm = read_colmap_images(os.path.join(sparse, 'images.bin'))
    names = sorted(set(ms) & set(cm))
    print(f'Metashape {len(ms)} aligned cameras, COLMAP {len(cm)}, matched {len(names)}', flush=True)
    if len(names) < 10:
        sys.exit('Too few matched cameras: check the labels against the COLMAP image names.')
    src = np.array([ms[n][0] for n in names])
    dst = np.array([cm[n][0] for n in names])

    # d_med as crop_to_structure measures it (to every camera), so residuals compare with its thresholds.
    sfm = read_points(os.path.join(sparse, 'points3D.bin'))
    d_med = float(np.median(cKDTree(np.array([c for c, _ in cm.values()])).query(sfm, workers=-1)[0]))

    use = np.ones(len(names), bool)
    for _ in range(5):
        s, R, t = umeyama(src[use], dst[use])
        res = np.linalg.norm(src @ (s * R).T + t - dst, axis=1)
        new = res < args.outlier * np.median(res[use])
        if (new == use).all():
            break
        use = new

    rot_err = np.array([np.degrees(np.arccos(np.clip((np.trace(cm[n][1].T @ R @ ms[n][1]) - 1) / 2, -1, 1)))
                        for n in names])
    M = np.eye(4)
    M[:3, :3], M[:3, 3] = s * R, t
    pct = lambda a, p: float(np.percentile(a, p))
    worst = np.argsort(-res)[:15]
    report = dict(
        matrix=M.tolist(), scale=float(s), xml=xml, sparse=sparse, chunk_transform=had_chunk_transform,
        matched=len(names), used=int(use.sum()), d_med=d_med,
        only_metashape=sorted(set(ms) - set(cm)), only_colmap=sorted(set(cm) - set(ms)),
        residual_units=dict(median=pct(res[use], 50), p90=pct(res[use], 90), max_used=float(res[use].max()),
                            max_all=float(res.max())),
        rotation_deg=dict(median=pct(rot_err, 50), p90=pct(rot_err, 90), max=float(rot_err.max())),
        worst=[dict(name=names[i], residual=float(res[i]), rotation_deg=float(rot_err[i]), used=bool(use[i]))
               for i in worst],
    )
    with open(out, 'w') as f:
        json.dump(report, f, indent=2)
    r, q = report['residual_units'], report['rotation_deg']
    print(f'scale {s:.6f} (COLMAP units per Metashape unit); used {use.sum()} of {len(names)}')
    print(f'centre residual: median {r["median"]:.5f}  p90 {r["p90"]:.5f}  max {r["max_all"]:.5f} units '
          f'(d_med {d_med:.4f}; median = {r["median"] / d_med * 100:.2f} % of d_med)')
    print(f'rotation check: median {q["median"]:.3f} deg  p90 {q["p90"]:.3f}  max {q["max"]:.3f}')
    print(f'-> {out}')


if __name__ == '__main__':
    main()
