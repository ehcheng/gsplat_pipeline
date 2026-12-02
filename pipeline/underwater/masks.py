"""Training masks for underwater still sets: other divers and their lights.

White = train, black = ignore. One PNG per image at the image's own resolution, written as
<out>/<cam>/<stem>.png (LichtFeld's --mask-mode layout; uw_train.py reads the same files).

* Divers: YOLO instance segmentation (class "person"), low confidence because divers in
  blue water are small and low contrast. Dilated. False positives on encrusted wreckage are
  cheap (those pixels are seen in many other photos); a missed diver leaves a ghost.
* Lights: compact, near-white saturated blobs (dive lights pointed at the camera), masked
  together with their glow: a disc several times the core radius. Elongated or very large
  saturated regions are left alone; those are strobe-lit surfaces, not lamps.

A preview sheet of the frames with the most masked area is written for review.

Usage: python -I masks.py <images dir> <out masks dir> [--weights yolo11x-seg.pt]
"""
import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
from PIL import Image

EXTS = ('.jpg', '.jpeg', '.png', '.tif', '.tiff')
SCALE = 4  # analyse at 1/4 resolution (JPEG DCT draft decode is fast)


def load_small(path):
    im = Image.open(path)
    full = im.size
    im.draft('RGB', (full[0] // SCALE, full[1] // SCALE))
    return np.asarray(im.convert('RGB')), full


def light_mask(rgb, glow=4.0, sat=245, max_frac=0.02):
    h, w = rgb.shape[:2]
    core = (rgb.min(axis=2) >= sat).astype(np.uint8)
    core = cv2.morphologyEx(core, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    n, labels, stats, cents = cv2.connectedComponentsWithStats(core, 8)
    out = np.zeros((h, w), np.uint8)
    lights = []
    for i in range(1, n):
        x, y, bw, bh, area = stats[i]
        if area < 6 or area > max_frac * h * w:
            continue
        fill = area / float(bw * bh)
        aspect = max(bw, bh) / max(1, min(bw, bh))
        if fill < 0.45 or aspect > 2.5:
            continue
        # A lamp's glow: the ring just outside the core stays bright (the lamp lights the water).
        r = np.sqrt(area / np.pi)
        ring = np.zeros_like(core)
        cv2.circle(ring, (int(cents[i][0]), int(cents[i][1])), int(r * 2.2 + 2), 1, -1)
        ring[labels == i] = 0
        # A lamp lights the water around it, so the ring just outside the core stays bright. Lamps
        # behind wreckage (a diver on the far side) still glow through; the glow and the rim it
        # paints on the wreck are masked with it, since they change from frame to frame.
        ring_px = rgb[ring.astype(bool)] if ring.any() else np.zeros((1, 3))
        if ring_px.mean() < 120:
            continue
        cv2.circle(out, (int(cents[i][0]), int(cents[i][1])), int(r * glow + 6), 255, -1)
        lights.append(dict(x=float(cents[i][0] * SCALE), y=float(cents[i][1] * SCALE), r=float(r * SCALE)))
    return out, lights


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('images')
    ap.add_argument('out')
    ap.add_argument('--weights', default=os.path.join(os.path.dirname(__file__), '..', 'tools', 'pyseg', 'weights', 'yolo11x-seg.pt'))
    ap.add_argument('--conf', type=float, default=0.2)
    ap.add_argument('--dilate', type=int, default=24, help='dilation in full-res pixels')
    args = ap.parse_args()
    from ultralytics import YOLO
    model = YOLO(args.weights)

    files = []
    for root, _, names in os.walk(args.images):
        for n in sorted(names):
            if n.lower().endswith(EXTS):
                files.append(os.path.join(root, n))
    files.sort()
    report = []
    pool = ThreadPoolExecutor(12)
    writer = ThreadPoolExecutor(8)
    batch = 8
    loaded = pool.map(load_small, files)
    pending = []
    buf = []

    def flush(buf):
        imgs = [b[1] for b in buf]
        results = model.predict([im[:, :, ::-1] for im in imgs], imgsz=1280, conf=args.conf, classes=[0], retina_masks=True, verbose=False)
        for (path, rgb, full), res in zip(buf, results):
            h, w = rgb.shape[:2]
            ignore = np.zeros((h, w), np.uint8)
            divers = 0
            if res.masks is not None:
                for m in res.masks.data.cpu().numpy():
                    m = cv2.resize(m.astype(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST)
                    ignore |= (m > 0).astype(np.uint8) * 255
                    divers += 1
            lmask, lights = light_mask(rgb)
            ignore |= lmask
            k = max(1, args.dilate // SCALE)
            if ignore.any():
                ignore = cv2.dilate(ignore, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * k + 1, 2 * k + 1)))
            frac = float((ignore > 0).mean())
            rel = os.path.relpath(path, args.images)
            dest = os.path.join(args.out, os.path.splitext(rel)[0] + '.png')
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            keep = cv2.resize(255 - ignore, full, interpolation=cv2.INTER_NEAREST)
            pending.append(writer.submit(cv2.imwrite, dest, keep, [cv2.IMWRITE_PNG_COMPRESSION, 3]))
            report.append(dict(image=rel.replace('\\', '/'), divers=divers, lights=len(lights), maskedFraction=round(frac, 5)))

    for path, (rgb, full) in zip(files, loaded):
        buf.append((path, rgb, full))
        if len(buf) == batch:
            flush(buf)
            buf = []
            if len(report) % 200 == 0:
                print(f'{len(report)}/{len(files)}', flush=True)
    if buf:
        flush(buf)
    for p in pending:
        if not p.result():
            raise SystemExit('mask write failed')
    masked = [r for r in report if r['maskedFraction'] > 0]
    summary = dict(images=len(report), withMask=len(masked), withDivers=sum(r['divers'] > 0 for r in report),
                   withLights=sum(r['lights'] > 0 for r in report), meanMaskedFraction=float(np.mean([r['maskedFraction'] for r in report])))
    json.dump(dict(summary=summary, images=report), open(os.path.join(args.out, '..', 'masks.report.json'), 'w'), indent=1)
    print(summary)

    # Review sheet: the 20 frames with the largest masked area, masked pixels tinted red.
    top = sorted(report, key=lambda r: -r['maskedFraction'])[:20]
    tiles = []
    for r in top:
        rgb, _ = load_small(os.path.join(args.images, r['image']))
        m = cv2.imread(os.path.join(args.out, os.path.splitext(r['image'])[0] + '.png'), cv2.IMREAD_GRAYSCALE)
        m = cv2.resize(m, (rgb.shape[1], rgb.shape[0]), interpolation=cv2.INTER_NEAREST) < 128
        t = rgb.copy()
        t[m] = (0.5 * t[m] + [127, 0, 0]).astype(np.uint8)
        t = cv2.resize(t, (480, int(480 * t.shape[0] / t.shape[1])))
        t = cv2.copyMakeBorder(t, 0, 480 - t.shape[0], 0, 0, cv2.BORDER_CONSTANT) if t.shape[0] < 480 else t[:480]
        tiles.append(t)
    while len(tiles) % 5:
        tiles.append(np.zeros_like(tiles[0]))
    rows = [np.hstack(tiles[i:i + 5]) for i in range(0, len(tiles), 5)]
    cv2.imwrite(os.path.join(args.out, '..', 'masks.review.jpg'), np.vstack(rows)[:, :, ::-1], [cv2.IMWRITE_JPEG_QUALITY, 85])


if __name__ == '__main__':
    main()
