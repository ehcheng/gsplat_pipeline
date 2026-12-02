"""Checks a solved COLMAP trajectory for breaks.

global_mapper can report full registration and a low reprojection error while placing pieces
of the path in rigidly offset positions (seen on pasadenafig: doubled floors). A diver or
walker moves smoothly between frames shot about a second apart, so a step between consecutive
frames (capture order = the staged index prefix) far above the median step marks a break,
unless the frames are also far apart in time.

Usage: python -I check_trajectory.py <scene> [--factor 6]
Exit code 1 when breaks are found. Writes <scene>/colmap/trajectory.check.json.
"""
import argparse
import json
import os
import struct
import sys

import numpy as np


def read_images(path):
    out = []
    with open(path, 'rb') as f:
        n = struct.unpack('<Q', f.read(8))[0]
        for _ in range(n):
            f.read(4)
            q = np.array(struct.unpack('<dddd', f.read(32)))
            t = np.array(struct.unpack('<ddd', f.read(24)))
            f.read(4)
            name = b''
            while (c := f.read(1)) != b'\x00':
                name += c
            npts = struct.unpack('<Q', f.read(8))[0]
            f.seek(24 * npts, 1)
            w, x, y, z = q
            R = np.array([[1 - 2 * y * y - 2 * z * z, 2 * x * y - 2 * w * z, 2 * x * z + 2 * w * y],
                          [2 * x * y + 2 * w * z, 1 - 2 * x * x - 2 * z * z, 2 * y * z - 2 * w * x],
                          [2 * x * z - 2 * w * y, 2 * y * z + 2 * w * x, 1 - 2 * x * x - 2 * y * y]])
            out.append((name.decode(), -R.T @ t))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('scene')
    ap.add_argument('--factor', type=float, default=6.0)
    ap.add_argument('--model', default=None)
    args = ap.parse_args()
    model = args.model or os.path.join(args.scene, 'colmap', 'sparse', '0')
    imgs = sorted(read_images(os.path.join(model, 'images.bin')), key=lambda r: os.path.basename(r[0]))
    times = {}
    man = os.path.join(args.scene, 'staged.manifest.json')
    if os.path.exists(man):
        from datetime import datetime
        for r in json.load(open(man))['images']:
            try:
                t = datetime.strptime(r['time'], '%Y:%m:%d %H:%M:%S').timestamp() + float('0.' + (r['subsec'] or '0'))
                times[r['staged']] = t
            except ValueError:
                pass
    c = np.array([p for _, p in imgs])
    steps = np.linalg.norm(np.diff(c, axis=0), axis=1)
    med = float(np.median(steps))
    dts = [times[imgs[i + 1][0]] - times[imgs[i][0]] for i in range(len(imgs) - 1) if imgs[i][0] in times and imgs[i + 1][0] in times]
    med_dt = float(np.median(dts)) if dts else None
    breaks = []
    for i, s in enumerate(steps):
        if s > args.factor * med:
            a, b = imgs[i][0], imgs[i + 1][0]
            dt = (times[b] - times[a]) if a in times and b in times else None
            # A pause or a stretch of unregistered frames can legitimately move far: judge the
            # step per typical frame interval.
            if dt is not None and med_dt and dt > 0 and s / max(dt / med_dt, 1.0) <= args.factor * med:
                continue
            breaks.append(dict(after=a, before=b, step=round(float(s), 4), ratio=round(float(s / med), 1), seconds=dt))
    report = dict(images=len(imgs), medianStep=med, factor=args.factor, breaks=breaks,
                  extent=float(np.linalg.norm(c.max(0) - c.min(0))))
    with open(os.path.join(args.scene, 'colmap', 'trajectory.check.json'), 'w') as f:
        json.dump(report, f, indent=1)
    print(f'{len(imgs)} registered; median step {med:.4f}; extent {report["extent"]:.2f}; {len(breaks)} break(s)')
    for b in breaks[:30]:
        print(f'  {b["after"]} -> {b["before"]}: {b["step"]} ({b["ratio"]}x median, {b["seconds"]} s)')
    sys.exit(1 if breaks else 0)


if __name__ == '__main__':
    main()
