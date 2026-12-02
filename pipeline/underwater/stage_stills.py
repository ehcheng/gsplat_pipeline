"""Stage a flat folder of stills into per-camera folders for COLMAP.

COLMAP gives one set of intrinsics per folder (single_camera_per_folder), so every distinct
(body serial, model, pixel orientation) gets its own camN folder. Portrait exports from
Lightroom are rotated pixels, so they cannot share intrinsics with landscape frames.

Files are hard-linked (never copied, never written through) as <capture index>_<name> so the
name order is the capture order across all folders. A manifest records the mapping.

Usage: python -I stage_stills.py <source folder> <staged folder>
"""
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

from PIL import ExifTags, Image

EXTS = ('.jpg', '.jpeg', '.png', '.tif', '.tiff')
TAGS = {v: k for k, v in ExifTags.TAGS.items()}


def read(path):
    with Image.open(path) as im:
        exif = im.getexif()
        sub = exif.get_ifd(0x8769)
        get = lambda k: sub.get(TAGS[k], exif.get(TAGS[k]))
        w, h = im.size
        if exif.get(TAGS['Orientation']) in (5, 6, 7, 8):
            w, h = h, w
        return dict(name=os.path.basename(path), w=w, h=h,
                    model=str(exif.get(TAGS['Model']) or ''), serial=str(get('BodySerialNumber') or ''),
                    time=str(get('DateTimeOriginal') or ''), subsec=str(get('SubsecTimeOriginal') or '0'),
                    fnumber=float(get('FNumber') or 0), exposure=float(get('ExposureTime') or 0),
                    iso=int(get('ISOSpeedRatings') or 0), focal=float(get('FocalLength') or 0))


def main(source, staged):
    files = sorted(os.path.join(source, f) for f in os.listdir(source) if f.lower().endswith(EXTS))
    if not files:
        raise SystemExit(f'No stills in {source}')
    with ThreadPoolExecutor(16) as pool:
        rows = list(pool.map(read, files))
    rows.sort(key=lambda r: (r['time'], r['subsec'].ljust(3, '0'), r['name']))
    groups = {}
    for r in rows:
        key = (r['model'], r['serial'], 'landscape' if r['w'] >= r['h'] else 'portrait', r['w'], r['h'])
        groups.setdefault(key, []).append(r)
    # Largest group is cam1.
    order = sorted(groups, key=lambda k: -len(groups[k]))
    cams = {k: f'cam{i + 1}' for i, k in enumerate(order)}
    width = len(str(len(rows)))
    manifest = dict(source=os.path.abspath(source), cameras={}, images=[])
    for i, r in enumerate(rows):
        key = (r['model'], r['serial'], 'landscape' if r['w'] >= r['h'] else 'portrait', r['w'], r['h'])
        cam = cams[key]
        dest_dir = os.path.join(staged, cam)
        os.makedirs(dest_dir, exist_ok=True)
        staged_name = f'{i:0{width}d}_{r["name"]}'
        dest = os.path.join(dest_dir, staged_name)
        if not os.path.exists(dest):
            os.link(os.path.join(source, r['name']), dest)
        manifest['images'].append(dict(r, index=i, camera=cam, staged=f'{cam}/{staged_name}'))
    for key, cam in cams.items():
        manifest['cameras'][cam] = dict(model=key[0], serial=key[1], orientation=key[2], width=key[3], height=key[4], images=len(groups[key]))
    with open(os.path.join(staged, '..', 'staged.manifest.json'), 'w') as f:
        json.dump(manifest, f, indent=1)
    for cam, info in manifest['cameras'].items():
        print(cam, info)


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2])
