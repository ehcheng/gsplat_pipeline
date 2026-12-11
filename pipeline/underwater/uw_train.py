"""Water-aware Gaussian-splat trainer for strobe-lit underwater still sets.

Built on gsplat (Apache-2.0). The ideas come from WaterSplatting, SeaSplat, RUSplatting, Bryson et al.
(camera-fixed strobe pattern fitted from many ranges), "Beyond NeRF Underwater" (co-moving
light with attenuation on both legs) and DarkGS (inverse-square falloff with a softening
term). This code is written from scratch; none of it is copied from those projects.

Image formation, linear RGB, pixel u of photo k, ray distance d (from the rendered depth):

  I = V(u) * [ g_amb_k * ( a * Q * exp(-beta d) + Binf(dir) * (1 - A exp(-beta_b d)) )
             + g_str_k * ( P * Phi(u) / (d^2 + tau^2) * exp(-2 beta d) + Bs(u) ) ]

  P = sum_i w_i rho_i        albedo (the "drained", true colour under a white strobe)
  Q = sum_i w_i rho_i s_i    albedo times per-Gaussian ambient exposure s_i in [0, 1]
  A = sum_i w_i              alpha
  a        ambient (downwelling) light colour at depth, global
  beta     attenuation per channel; the strobe light travels out and back, hence 2 beta d
  beta_b   backscatter coefficient per channel
  Binf     water colour seen along a ray of world direction dir (degree-2 SH, smooth)
  Phi      strobe beam pattern, camera-fixed, per camera folder (low-res grid)
  Bs       strobe backscatter, camera-fixed additive map, per camera folder
  V        lens/dome vignetting, radial polynomial per camera folder
  g_amb_k  ambient exposure of photo k: EXIF t/N^2 prior times a learned residual
  g_str_k  strobe exposure of photo k: EXIF 1/N^2 prior times a learned residual
           (a flash is far shorter than the shutter, so only the aperture scales it)

The strobe colour is fixed to white (it is the gauge that makes rho identifiable); Camera Raw
white balance for strobe light is assumed. Loss is computed in sRGB against the JPEGs, with
diver/lamp masks and a marine-snow trim (pixels much brighter than predicted are skipped).

Outputs in <scene>/uw/:
  splat_<iter>.ply     drained splat (3DGS PLY, SH degree 0), colours = rho * white_scale
  medium.json          every medium parameter, for the viewer's in-water mode
  ckpt_<iter>.pt       everything needed to re-render or re-export (--render-from)
  previews/            [photo | prediction | viewer Water mode | drained | depth] strips
  training.metrics.json  (with --eval-every: held-out PSNR/SSIM; held-out photos take their
                       neighbours' exposure)

Regularisers: an albedo prior toward grey on visible splats (--albedo-prior), and an opacity
cost for splats far from the SfM structure (--floater-penalty), which keeps open water in the
medium model instead of in floaters. See pipeline/docs/UNDERWATER.md for the pilot numbers.

Colour-only pass (--init-ply <splat.ply> --freeze-geometry [--surface-mask]): start from a
trained splat (e.g. LichtFeld with mesh depth supervision, cropped), keep its geometry fixed and
learn only albedo, ambient fraction and the medium. This is the recommended use on large sets.
"""
import argparse
import json
import math
import os
import queue
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image

from gsplat.rendering import rasterization
from gsplat.strategy import MCMCStrategy

DEV = 'cuda'
C0 = 0.28209479177387814


# ----------------------------------------------------------------------------- COLMAP I/O
CAMERA_PARAMS = {0: 3, 1: 4, 2: 4, 3: 5, 4: 8, 5: 8, 6: 12, 7: 5, 8: 4, 9: 5, 10: 12}
CAMERA_NAMES = {0: 'SIMPLE_PINHOLE', 1: 'PINHOLE', 2: 'SIMPLE_RADIAL', 3: 'RADIAL', 4: 'OPENCV', 5: 'OPENCV_FISHEYE', 6: 'FULL_OPENCV'}


def read_cameras(path):
    cams = {}
    with open(path, 'rb') as f:
        n = struct.unpack('<Q', f.read(8))[0]
        for _ in range(n):
            cid, model, w, h = struct.unpack('<iiQQ', f.read(24))
            params = struct.unpack('<' + 'd' * CAMERA_PARAMS[model], f.read(8 * CAMERA_PARAMS[model]))
            cams[cid] = dict(model=CAMERA_NAMES.get(model, str(model)), w=w, h=h, params=params)
    return cams


def read_images(path):
    imgs = []
    with open(path, 'rb') as f:
        n = struct.unpack('<Q', f.read(8))[0]
        for _ in range(n):
            iid = struct.unpack('<i', f.read(4))[0]
            qvec = struct.unpack('<dddd', f.read(32))
            tvec = struct.unpack('<ddd', f.read(24))
            cid = struct.unpack('<i', f.read(4))[0]
            name = b''
            while (c := f.read(1)) != b'\x00':
                name += c
            npts = struct.unpack('<Q', f.read(8))[0]
            f.seek(24 * npts, 1)
            imgs.append(dict(id=iid, q=qvec, t=tvec, cam=cid, name=name.decode()))
    return imgs


def read_points(path):
    xyz, rgb = [], []
    with open(path, 'rb') as f:
        n = struct.unpack('<Q', f.read(8))[0]
        for _ in range(n):
            data = f.read(43)
            _, x, y, z, r, g, b, _err = struct.unpack('<QdddBBBd', data)
            tl = struct.unpack('<Q', f.read(8))[0]
            f.seek(8 * tl, 1)
            xyz.append((x, y, z))
            rgb.append((r, g, b))
    return np.asarray(xyz, np.float32), np.asarray(rgb, np.uint8)


def qvec_to_R(q):
    w, x, y, z = q
    return np.array([[1 - 2 * y * y - 2 * z * z, 2 * x * y - 2 * w * z, 2 * x * z + 2 * w * y],
                     [2 * x * y + 2 * w * z, 1 - 2 * x * x - 2 * z * z, 2 * y * z - 2 * w * x],
                     [2 * x * z - 2 * w * y, 2 * y * z + 2 * w * x, 1 - 2 * x * x - 2 * y * y]], np.float64)


# ----------------------------------------------------------------------------- colour
def srgb_to_linear(x):
    return torch.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4)


def linear_to_srgb(x):
    x = x.clamp_min(0)
    return torch.where(x <= 0.0031308, x * 12.92, 1.055 * x.clamp_min(1e-8) ** (1 / 2.4) - 0.055)


def sh2_basis(d):
    """Real SH basis up to degree 2 for unit directions d [..., 3] -> [..., 9]."""
    x, y, z = d[..., 0], d[..., 1], d[..., 2]
    return torch.stack([
        torch.full_like(x, 0.28209479177387814),
        -0.4886025119029199 * y, 0.4886025119029199 * z, -0.4886025119029199 * x,
        1.0925484305920792 * x * y, -1.0925484305920792 * y * z, 0.31539156525252005 * (2 * z * z - x * x - y * y),
        -1.0925484305920792 * x * z, 0.5462742152960396 * (x * x - y * y)], -1)


# ----------------------------------------------------------------------------- dataset
class Frame:
    pass


def camera_intrinsics(cam, width):
    """COLMAP camera scaled so its long side is width -> (w, h, fx, fy, cx, cy, 'fisheye'|'pinhole', radial)."""
    s = width / max(cam['w'], cam['h'])
    w, h = int(round(cam['w'] * s)), int(round(cam['h'] * s))
    p = cam['params']
    if cam['model'] == 'OPENCV_FISHEYE':
        return w, h, p[0] * s, p[1] * s, p[2] * s, p[3] * s, 'fisheye', list(p[4:8])
    if cam['model'] not in ('PINHOLE', 'OPENCV', 'SIMPLE_PINHOLE'):
        raise SystemExit(f'Unsupported camera model {cam["model"]}')
    if cam['model'] == 'OPENCV' and any(abs(v) > 1e-9 for v in p[4:8]):
        raise SystemExit('OPENCV with distortion: undistort first (colmap image_undistorter) or use a fisheye model.')
    fx, fy, cx, cy = (p[0], p[0], p[1], p[2]) if cam['model'] == 'SIMPLE_PINHOLE' else p[:4]
    return w, h, fx * s, fy * s, cx * s, cy * s, 'pinhole', None


def camera_rays(fx, fy, cx, cy, w, h, model, radial):
    """Unit camera-space ray per pixel, (h, w, 3), for camera_intrinsics() output."""
    return fisheye_rays(fx, fy, cx, cy, radial, w, h) if model == 'fisheye' else pinhole_rays(fx, fy, cx, cy, w, h)


def fisheye_rays(fx, fy, cx, cy, k, w, h):
    """Unit camera-space rays for every pixel of an OPENCV_FISHEYE camera, by Newton inversion
    of theta_d = theta (1 + k1 theta^2 + k2 theta^4 + k3 theta^6 + k4 theta^8)."""
    ys, xs = torch.meshgrid(torch.arange(h, device=DEV, dtype=torch.float64) + 0.5,
                            torch.arange(w, device=DEV, dtype=torch.float64) + 0.5, indexing='ij')
    xd, yd = (xs - cx) / fx, (ys - cy) / fy
    rd = torch.sqrt(xd * xd + yd * yd).clamp_min(1e-12)
    th = rd.clone()
    for _ in range(20):
        t2 = th * th
        f = th * (1 + k[0] * t2 + k[1] * t2 ** 2 + k[2] * t2 ** 3 + k[3] * t2 ** 4) - rd
        df = 1 + 3 * k[0] * t2 + 5 * k[1] * t2 ** 2 + 7 * k[2] * t2 ** 3 + 9 * k[3] * t2 ** 4
        th = (th - f / df).clamp(0, math.radians(89.0))
    s = torch.sin(th) / rd
    rays = torch.stack([xd * s, yd * s, torch.cos(th)], -1)
    return rays.float()


def pinhole_rays(fx, fy, cx, cy, w, h):
    ys, xs = torch.meshgrid(torch.arange(h, device=DEV, dtype=torch.float32) + 0.5,
                            torch.arange(w, device=DEV, dtype=torch.float32) + 0.5, indexing='ij')
    r = torch.stack([(xs - cx) / fx, (ys - cy) / fy, torch.ones_like(xs)], -1)
    return r / r.norm(dim=-1, keepdim=True)


def build_cache(scene, frames, width, masks_dir, cache_root):
    """Resize every photo (and mask) once to the training width; cached as JPEG q95 / PNG."""
    cache = os.path.join(cache_root, f'cache_{width}')

    def one(fr):
        dst = os.path.join(cache, 'images', fr.name)
        dm = os.path.join(cache, 'masks', os.path.splitext(fr.name)[0] + '.png')
        if not os.path.exists(dst):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            im = Image.open(os.path.join(scene, 'images', fr.name))
            im.draft('RGB', (fr.w, fr.h))
            im.convert('RGB').resize((fr.w, fr.h), Image.LANCZOS).save(dst, quality=95)
        src_mask = os.path.join(masks_dir, os.path.splitext(fr.name)[0] + '.png') if masks_dir else None
        if src_mask and os.path.exists(src_mask) and not os.path.exists(dm):
            os.makedirs(os.path.dirname(dm), exist_ok=True)
            Image.open(src_mask).convert('L').resize((fr.w, fr.h), Image.NEAREST).save(dm)
        fr.image_path = dst
        fr.mask_path = dm if os.path.exists(dm) else None

    with ThreadPoolExecutor(16) as pool:
        list(pool.map(one, frames))
    return cache


def load_frames(scene, width, masks_dir, cache_root, subset=0, sparse=None):
    sparse = sparse or os.path.join(scene, 'colmap', 'sparse', '0')
    cams = read_cameras(os.path.join(sparse, 'cameras.bin'))
    imgs = sorted(read_images(os.path.join(sparse, 'images.bin')), key=lambda r: os.path.basename(r['name']))
    exif = {}
    manifest = os.path.join(scene, 'staged.manifest.json')
    if os.path.exists(manifest):
        for r in json.load(open(manifest))['images']:
            exif[r['staged']] = r
    if subset:
        imgs = imgs[:subset]
    frames, rays = [], {}
    for r in imgs:
        fr = Frame()
        fr.name, fr.cam = r['name'], r['cam']
        fr.folder = r['name'].split('/')[0]
        fr.w, fr.h, fx, fy, cx, cy, fr.model, fr.radial = camera_intrinsics(cams[r['cam']], width)
        fr.K = torch.tensor([[fx, 0, cx], [0, fy, cy], [0, 0, 1]], dtype=torch.float32)
        R = qvec_to_R(r['q'])
        vm = np.eye(4)
        vm[:3, :3], vm[:3, 3] = R, r['t']
        fr.viewmat = torch.tensor(vm, dtype=torch.float32)
        fr.R_c2w = torch.tensor(R.T, dtype=torch.float32)
        fr.center = torch.tensor(-R.T @ np.asarray(r['t']), dtype=torch.float32)
        e = exif.get(r['name'], {})
        fr.fnumber, fr.exposure, fr.iso = float(e.get('fnumber') or 0), float(e.get('exposure') or 0), float(e.get('iso') or 0)
        key = (r['cam'], fr.w, fr.h)
        if key not in rays:
            rays[key] = camera_rays(fx, fy, cx, cy, fr.w, fr.h, fr.model, fr.radial)
        fr.rays_key = key
        frames.append(fr)
    build_cache(scene, frames, width, masks_dir, cache_root)
    return frames, rays


def scaled_frame(fr, f, rays):
    """The frame rendered 1/f as wide (coarse-to-fine training); rays cached per size."""
    if f == 1:
        return fr, rays[fr.rays_key]
    import copy
    sf = copy.copy(fr)
    sf.w, sf.h = fr.w // f, fr.h // f
    sx, sy = sf.w / fr.w, sf.h / fr.h
    K = fr.K.clone()
    K[0, 0] *= sx; K[0, 2] *= sx; K[1, 1] *= sy; K[1, 2] *= sy
    sf.K = K
    sf.rays_key = (fr.cam, sf.w, sf.h)
    if sf.rays_key not in rays:
        fx, fy, cx, cy = float(K[0, 0]), float(K[1, 1]), float(K[0, 2]), float(K[1, 2])
        rays[sf.rays_key] = camera_rays(fx, fy, cx, cy, sf.w, sf.h, fr.model, fr.radial)
    return sf, rays[sf.rays_key]


class Prefetcher:
    """Decodes upcoming photos on worker threads (PIL releases the GIL while decoding)."""

    def __init__(self, frames, order, workers=6, depth=12):
        self.frames, self.order = frames, order
        self.q = queue.Queue(depth)
        self.pool = ThreadPoolExecutor(workers)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _load(self, idx):
        fr = self.frames[idx]
        img = np.asarray(Image.open(fr.image_path).convert('RGB'))
        mask = np.asarray(Image.open(fr.mask_path)) if fr.mask_path else None
        return idx, img, mask

    def _run(self):
        futures = queue.Queue(8)

        def feeder():
            for idx in self.order:
                futures.put(self.pool.submit(self._load, idx))
            futures.put(None)
        threading.Thread(target=feeder, daemon=True).start()
        while (f := futures.get()) is not None:
            self.q.put(f.result())
        self.q.put(None)

    def __iter__(self):
        while (item := self.q.get()) is not None:
            yield item


# ----------------------------------------------------------------------------- SSIM
def _gauss_window(size=11, sigma=1.5):
    g = torch.exp(-((torch.arange(size, device=DEV) - size // 2) ** 2) / (2 * sigma * sigma))
    return (g / g.sum()).float()


_WIN = None


def ssim_map(x, y):
    """x, y: [1, 3, H, W] in [0, 1]. Separable Gaussian SSIM map."""
    global _WIN
    if _WIN is None:
        _WIN = _gauss_window()
    c = x.shape[1]
    wx = _WIN.view(1, 1, 1, -1).repeat(c, 1, 1, 1)
    wy = _WIN.view(1, 1, -1, 1).repeat(c, 1, 1, 1)
    blur = lambda t: F.conv2d(F.conv2d(t, wx, padding=(0, 5), groups=c), wy, padding=(5, 0), groups=c)
    mx, my = blur(x), blur(y)
    sxx, syy, sxy = blur(x * x) - mx * mx, blur(y * y) - my * my, blur(x * y) - mx * my
    c1, c2 = 0.01 ** 2, 0.03 ** 2
    return ((2 * mx * my + c1) * (2 * sxy + c2)) / ((mx * mx + my * my + c1) * (sxx + syy + c2))


# ----------------------------------------------------------------------------- medium
class Medium(torch.nn.Module):
    def __init__(self, folders, n_frames, frame_folder_shapes, d_med, binf_init):
        super().__init__()
        self.folders = folders
        self.d_med = d_med
        inv = lambda v: math.log(math.expm1(max(v, 1e-6)))
        self.beta_raw = torch.nn.Parameter(torch.tensor([inv(0.8 / d_med), inv(0.4 / d_med), inv(0.3 / d_med)]))
        self.beta_b_raw = torch.nn.Parameter(torch.tensor([inv(0.8 / d_med), inv(0.4 / d_med), inv(0.3 / d_med)]))
        self.tau_raw = torch.nn.Parameter(torch.tensor(inv(0.15 * d_med)))
        self.ambient_raw = torch.nn.Parameter(torch.tensor([inv(v) for v in (binf_init * 2.0).tolist()]))
        sh = torch.zeros(9, 3)
        sh[0] = torch.tensor([inv(v) for v in binf_init.tolist()]) / C0
        self.binf_sh = torch.nn.Parameter(sh)
        # Strobe beam pattern (log intensity), camera-fixed, per folder. Initialised so that a
        # surface at the median range is about as bright as the ambient-lit water.
        t2 = math.exp(-2 * 0.4)
        phi0 = math.log(0.5 * (d_med ** 2 + (0.15 * d_med) ** 2) / t2)
        self.phi = torch.nn.ParameterDict()
        self.bs_raw = torch.nn.ParameterDict()
        self.vig = torch.nn.ParameterDict()
        for f, (gw, gh) in frame_folder_shapes.items():
            self.phi[f] = torch.nn.Parameter(torch.full((1, 1, gh, gw), phi0))
            self.bs_raw[f] = torch.nn.Parameter(torch.full((1, 3, gh, gw), -6.0))
            self.vig[f] = torch.nn.Parameter(torch.zeros(3))
        self.e_amb = torch.nn.Parameter(torch.zeros(n_frames))
        self.e_str = torch.nn.Parameter(torch.zeros(n_frames))

    def beta(self):
        return F.softplus(self.beta_raw)

    def beta_b(self):
        return F.softplus(self.beta_b_raw)

    def tau(self):
        return F.softplus(self.tau_raw)

    def ambient(self):
        return F.softplus(self.ambient_raw)

    def binf(self, dirs):
        return F.softplus(sh2_basis(dirs) @ self.binf_sh)

    def forward(self, P, Q, A, depth_z, rays, R_c2w, folder, idx, prior_amb, prior_str):
        """P, Q: [H, W, 3]; A, depth_z: [H, W, 1]; rays: [H, W, 3] camera-space unit rays."""
        H, W = P.shape[:2]
        d = (depth_z / rays[..., 2:3].clamp_min(0.02)).clamp_min(0)
        beta, beta_b = self.beta(), self.beta_b()
        T = torch.exp(-beta * d)
        dirs = rays @ R_c2w.T
        binf = self.binf(dirs)
        phi = torch.exp(F.interpolate(self.phi[folder], size=(H, W), mode='bilinear', align_corners=True))[0, 0][..., None]
        bs = F.softplus(F.interpolate(self.bs_raw[folder], size=(H, W), mode='bilinear', align_corners=True))[0].permute(1, 2, 0)
        r2 = (1 - rays[..., 2:3] ** 2)  # sin^2 of the off-axis angle
        v = self.vig[folder]
        vig = (1 + v[0] * r2 + v[1] * r2 ** 2 + v[2] * r2 ** 3).clamp_min(0.05)
        g_amb = prior_amb * torch.exp(self.e_amb[idx])
        g_str = prior_str * torch.exp(self.e_str[idx])
        strobe = phi / (d * d + self.tau() ** 2)
        amb = self.ambient() * Q * T + binf * (1 - A * torch.exp(-beta_b * d))
        lit = P * strobe * T * T + bs
        return vig * (g_amb * amb + g_str * lit), dict(d=d, binf=binf)

    @torch.no_grad()
    def beam_fit(self, folder, rays):
        """Fits the camera-fixed beam pattern as phi0 * cos(theta)^k over the off-axis angle theta,
        which is all a viewer's virtual dive light needs."""
        # A 1/8 subsample on the CPU: cuSOLVER rejects a 10 M-row problem at 3840 px.
        rays = rays[::8, ::8]
        H, W = rays.shape[:2]
        phi = F.interpolate(self.phi[folder], size=(H, W), mode='bilinear', align_corners=True)[0, 0]
        cos = rays[..., 2].clamp(0.05, 1)
        x, y = torch.log(cos).flatten().double().cpu(), phi.flatten().double().cpu()
        A = torch.stack([torch.ones_like(x), x], 1)
        sol = torch.linalg.lstsq(A, y[:, None]).solution[:, 0]
        return float(torch.exp(sol[0])), float(sol[1].clamp_min(0))

    def state(self):
        out = dict(beta=self.beta().tolist(), beta_b=self.beta_b().tolist(), tau=float(self.tau()),
                   ambient=self.ambient().tolist(), binf_sh_raw=self.binf_sh.detach().cpu().tolist(),
                   folders={})
        for f in self.folders:
            out['folders'][f] = dict(phi_log=self.phi[f].detach().cpu()[0, 0].tolist(), vignette=self.vig[f].detach().cpu().tolist(),
                                     strobe_backscatter=F.softplus(self.bs_raw[f]).detach().cpu()[0].mean((1, 2)).tolist())
        return out



# ----------------------------------------------------------------------------- structure field
class StructureField:
    """Distance from any point to the nearest SfM point, as a voxel distance transform on the GPU.

    Wreck and seabed carry SfM points; splats that hang in open water far from all of them are
    the trainer painting water (light shafts, haze, exposure differences) that the medium model
    should carry instead. Looking the distance up per splat every step is free; a KD-tree query
    every time MCMC moves splats around would not be."""

    def __init__(self, xyz, voxel, max_dim=512):
        from scipy import ndimage
        lo = np.quantile(xyz, 0.005, axis=0) - 20 * voxel
        hi = np.quantile(xyz, 0.995, axis=0) + 20 * voxel
        size = np.ceil((hi - lo) / voxel).astype(int)
        if size.max() > max_dim:
            voxel = float((hi - lo).max() / max_dim)
            size = np.ceil((hi - lo) / voxel).astype(int)
        occ = np.ones(tuple(size), bool)
        idx = np.floor((xyz - lo) / voxel).astype(int)
        ok = ((idx >= 0) & (idx < size)).all(1)
        occ[tuple(idx[ok].T)] = False
        dist = ndimage.distance_transform_edt(occ).astype(np.float32) * voxel
        self.grid = torch.tensor(dist, device=DEV)
        self.lo = torch.tensor(lo, dtype=torch.float32, device=DEV)
        self.voxel, self.size = voxel, torch.tensor(size, device=DEV)
        self.far = float(dist.max())

    def __call__(self, pts):
        i = torch.floor((pts - self.lo) / self.voxel).long()
        inside = ((i >= 0) & (i < self.size)).all(-1)
        i = torch.minimum(torch.clamp_min(i, 0), self.size - 1)
        d = self.grid[i[:, 0], i[:, 1], i[:, 2]]
        return torch.where(inside, d, torch.full_like(d, self.far))

# ----------------------------------------------------------------------------- model
def knn_scale(xyz, k=4):
    from scipy.spatial import cKDTree
    d, _ = cKDTree(xyz).query(xyz, k=k)
    return np.sqrt((d[:, 1:] ** 2).mean(1)).clip(1e-7, None)


def make_params(means, log_scales, quats, opacity_logits, srgb):
    """Trainable Gaussians; the starting albedo is the linearised colour x1.5 (the water dims
    every photo), so the drained surface starts brighter than it looks underwater."""
    rho = (srgb_to_linear(srgb) * 1.5).clamp(0.02, 0.98)
    return torch.nn.ParameterDict({
        'means': torch.nn.Parameter(means),
        'scales': torch.nn.Parameter(log_scales),
        'quats': torch.nn.Parameter(quats),
        'opacities': torch.nn.Parameter(opacity_logits),
        'albedo': torch.nn.Parameter(torch.logit(rho)),
        'amb': torch.nn.Parameter(torch.zeros(means.shape[0], 1)),
    }).to(DEV)


def init_gaussians(xyz, rgb, max_scale):
    n = xyz.shape[0]
    dist = torch.tensor(knn_scale(xyz), dtype=torch.float32)
    # Isolated SfM outliers would start as huge half-opaque blankets (up to 10 units across
    # on the full reference dive set, scene ~16): cap the starting size.
    return make_params(torch.tensor(xyz), torch.log(dist.clamp(max=max_scale))[:, None].repeat(1, 3), torch.rand(n, 4),
                       torch.logit(torch.full((n,), 0.5)), torch.tensor(rgb, dtype=torch.float32) / 255.0)


def load_ply_params(path):
    """Gaussians from a 3DGS PLY (e.g. a LichtFeld model): its geometry, and its base colour as the
    starting albedo (view-dependent SH is dropped; the medium model explains the water)."""
    from plyfile import PlyData
    v = PlyData.read(path)['vertex'].data
    col = lambda names: torch.tensor(np.stack([v[n] for n in names], 1), dtype=torch.float32)
    srgb = (col(['f_dc_0', 'f_dc_1', 'f_dc_2']) * C0 + 0.5).clamp(0, 1)  # inverse of save_ply's f_dc
    return make_params(col(['x', 'y', 'z']), col(['scale_0', 'scale_1', 'scale_2']), col(['rot_0', 'rot_1', 'rot_2', 'rot_3']),
                       torch.tensor(v['opacity'], dtype=torch.float32), srgb)


def load_surface_masks(scene, frames, cache, factor=8):
    """Per frame, on the GPU at 1/factor of the training size: True where the mesh depth map
    (<scene>/colmap/depths, mesh_depth.py) sees a surface (0 in a depth map = open water), or None
    without a map. Cached in <cache>/surface/ as small PNGs: decoding the full-size 16-bit depth
    maps takes far longer. Delete that folder after rewriting the depth maps."""
    def one(fr):
        stem = os.path.splitext(fr.name)[0] + '.png'
        dst = os.path.join(cache, 'surface', stem)
        if not os.path.exists(dst):
            path = os.path.join(scene, 'colmap', 'depths', stem)
            if not os.path.exists(path):
                return None
            hit = Image.fromarray((np.asarray(Image.open(path)) > 0).astype(np.uint8) * 255)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            hit.resize((max(1, fr.w // factor), max(1, fr.h // factor)), Image.BOX).save(dst)
        return torch.from_numpy(np.asarray(Image.open(dst)) > 127)
    with ThreadPoolExecutor(16) as pool:
        return [m if m is None else m.to(DEV) for m in pool.map(one, frames)]


def surface_keep(surf, A, h, w):
    """[h, w, 1] loss weight: 0 where the mesh sees a surface but the splats cover under half the
    pixel (a surface the crop removed), 1 elsewhere and for frames without a mask."""
    if surf is None:
        return 1.0
    s = F.interpolate(surf.float()[None, None], size=(h, w), mode='nearest')[0, 0][..., None]
    return 1 - s * (A.detach() < 0.5).float()


def render(params, fr, rays, sh_free=False):
    alb = torch.sigmoid(params['albedo'])
    s = torch.sigmoid(params['amb'])
    colors = torch.cat([alb, alb * s], -1)
    kw = dict(render_mode='RGB+ED', packed=False, rasterize_mode='antialiased')
    if fr.model == 'fisheye':
        kw.update(camera_model='fisheye', with_ut=True, with_eval3d=True, radial_coeffs=torch.tensor([fr.radial], device=DEV, dtype=torch.float32))
    out, alpha, info = rasterization(params['means'], params['quats'], torch.exp(params['scales']), torch.sigmoid(params['opacities']),
                                     colors, fr.viewmat[None].to(DEV), fr.K[None].to(DEV), fr.w, fr.h, near_plane=0.01, **kw)
    out = out[0]
    return out[..., 0:3], out[..., 3:6], alpha[0], out[..., 6:7], info


# ----------------------------------------------------------------------------- export
def save_ply(path, params, white):
    from plyfile import PlyData, PlyElement
    means = params['means'].detach().cpu().numpy()
    rho = torch.sigmoid(params['albedo']).detach()
    srgb = linear_to_srgb((rho * white).clamp(0, 1)).cpu().numpy()
    f_dc = (srgb - 0.5) / C0
    scales = params['scales'].detach().cpu().numpy()
    quats = F.normalize(params['quats'].detach(), dim=-1).cpu().numpy()
    opac = params['opacities'].detach().cpu().numpy()[:, None]
    amb = torch.sigmoid(params['amb']).detach().cpu().numpy()
    # SH degree 0: the drained colour is view-independent (the viewer's Water mode recolours
    # splats in its render shader every frame, see web-viewer/scripts/water.mjs).
    names = ['x', 'y', 'z', 'nx', 'ny', 'nz', 'f_dc_0', 'f_dc_1', 'f_dc_2',
             'opacity', 'scale_0', 'scale_1', 'scale_2', 'rot_0', 'rot_1', 'rot_2', 'rot_3']
    data = np.concatenate([means, np.zeros_like(means), f_dc, opac, scales, quats], 1).astype(np.float32)
    arr = np.empty(data.shape[0], dtype=[(n, 'f4') for n in names])
    for i, n in enumerate(names):
        arr[n] = data[:, i]
    PlyData([PlyElement.describe(arr, 'vertex')]).write(path)
    np.save(os.path.splitext(path)[0] + '.ambient.npy', amb.astype(np.float16))


# ----------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('scene')
    ap.add_argument('--width', type=int, default=3840, help='training width of the long image side')
    ap.add_argument('--iters', type=int, default=30000)
    ap.add_argument('--cap', type=int, default=5_000_000)
    ap.add_argument('--masks', default=None, help='mask folder (default <scene>/colmap/masks if present)')
    ap.add_argument('--eval-every', type=int, default=0, help='hold out every Nth photo (capture order) and score it')
    ap.add_argument('--subset', type=int, default=0, help='debug: first N photos only')
    ap.add_argument('--sparse', default=None, help='COLMAP model folder (default <scene>/colmap/sparse/0)')
    ap.add_argument('--out', default=None, help='output folder (default <scene>/uw)')
    ap.add_argument('--no-exif-exposure', action='store_true')
    ap.add_argument('--medium-start', type=int, default=500, help='iteration at which attenuation/backscatter start learning')
    ap.add_argument('--albedo-prior', type=float, default=0.02, help='weight of the pull toward grey on visible splats (0 = off)')
    ap.add_argument('--floater-penalty', type=float, default=0.5, help='opacity cost for splats far from SfM structure (0 = off)')
    ap.add_argument('--floater-radius', type=float, default=0.3, help='distance from structure, in median camera ranges, where the cost starts')
    ap.add_argument('--albedo-grey', type=float, default=0.3, help='linear albedo the prior pulls toward')
    ap.add_argument('--snow-trim', type=float, default=0.12, help='skip pixels brighter than predicted by this much (sRGB), after warm-up')
    ap.add_argument('--preview-every', type=int, default=2000)
    ap.add_argument('--seed', type=int, default=0)
    ap.add_argument('--means-decay-steps', type=int, default=7000, help='steps over which the position lr decays to 1%% (0 = all of --iters)')
    ap.add_argument('--spatial-scale', type=float, default=0.0, help='position LR length = min(camera spread, this x median camera range); 0 = camera spread')
    ap.add_argument('--stop-at', type=int, default=0, help='debug: stop after this step (the schedules still follow --iters)')
    ap.add_argument('--refine-stop', type=int, default=2500, help='last MCMC refinement step (0 = 83%% of --iters)')
    ap.add_argument('--refine-every', type=int, default=50, help='MCMC refinement interval (gsplat default 100)')
    ap.add_argument('--res-schedule', default='0:4,2000:2,6000:1', help='step:downscale pairs, coarse to fine')
    ap.add_argument('--max-scale', type=float, default=2.0, help='largest splat extent, in median camera ranges')
    ap.add_argument('--ckpt-every', type=int, default=5000, help='write ckpt_latest.pt every N steps (0 = off)')
    ap.add_argument('--render-from', default=None, help='checkpoint (ckpt_<iter>.pt): render strips instead of training')
    ap.add_argument('--render-frames', default='every100', help="with --render-from: 'eval', 'everyN', or a comma list of indices or image names")
    ap.add_argument('--init-ply', default=None, help='start from this 3DGS PLY (e.g. a LichtFeld model) instead of the SfM points')
    ap.add_argument('--freeze-geometry', action='store_true',
                    help='with --init-ply: learn colour, ambient exposure and the medium only; positions, shapes and opacities stay fixed (no MCMC)')
    ap.add_argument('--surface-mask', action='store_true',
                    help='skip pixels where the mesh depth maps (<scene>/colmap/depths) see a surface the splats do not cover')
    args = ap.parse_args()
    if args.freeze_geometry and not args.init_ply:
        ap.error('--freeze-geometry needs --init-ply')

    torch.manual_seed(args.seed)
    np.random.seed(args.seed)
    scene = os.path.abspath(args.scene)
    out_dir = args.out or os.path.join(scene, 'uw')
    os.makedirs(os.path.join(out_dir, 'previews'), exist_ok=True)
    masks_dir = args.masks or (os.path.join(scene, 'colmap', 'masks') if os.path.isdir(os.path.join(scene, 'colmap', 'masks')) else None)
    t0 = time.time()
    sparse = os.path.abspath(args.sparse) if args.sparse else os.path.join(scene, 'colmap', 'sparse', '0')
    frames, rays = load_frames(scene, args.width, masks_dir, out_dir, args.subset, sparse)
    print(f'{len(frames)} frames, cache ready in {time.time() - t0:.0f}s, masks: {masks_dir}', flush=True)

    eval_idx = set(range(0, len(frames), args.eval_every)) if args.eval_every else set()
    train_idx = [i for i in range(len(frames)) if i not in eval_idx]

    xyz, rgb = read_points(os.path.join(sparse, 'points3D.bin'))
    centers = torch.stack([fr.center for fr in frames]).numpy()
    from scipy.spatial import cKDTree
    d_cam, _ = cKDTree(centers).query(xyz, k=1)
    d_med = float(np.median(d_cam))
    scene_scale = float(np.linalg.norm(centers - centers.mean(0), axis=1).max()) * 1.1
    print(f'{xyz.shape[0]} SfM points; median point-to-nearest-camera {d_med:.3f}; scene scale {scene_scale:.2f}', flush=True)

    # Water colour: mean of the darkest-blue-dominant, low-texture image regions is overkill;
    # the median colour of all photos' top rows is a fine start (refined by training).
    tops = []
    for fr in frames[:: max(1, len(frames) // 40)]:
        im = np.asarray(Image.open(fr.image_path).convert('RGB'), np.float32)[: fr.h // 6] / 255.0
        tops.append(np.median(im.reshape(-1, 3), 0))
    binf_init = srgb_to_linear(torch.tensor(np.median(tops, 0))).clamp(0.005, 0.9)

    folders = sorted({fr.folder for fr in frames})
    shapes = {}
    for f in folders:
        fr = next(x for x in frames if x.folder == f)
        shapes[f] = (24, 16) if fr.w >= fr.h else (16, 24)
    medium = Medium(folders, len(frames), shapes, d_med, binf_init).to(DEV)

    # EXIF exposure priors relative to the median photo.
    fn = np.array([fr.fnumber or np.nan for fr in frames])
    ex = np.array([fr.exposure or np.nan for fr in frames])
    iso = np.array([fr.iso or np.nan for fr in frames])
    if args.no_exif_exposure or np.isnan(fn).all():
        prior_amb = np.ones(len(frames)); prior_str = np.ones(len(frames))
    else:
        fn = np.where(np.isnan(fn), np.nanmedian(fn), fn)
        ex = np.where(np.isnan(ex), np.nanmedian(ex), ex)
        iso = np.where(np.isnan(iso), np.nanmedian(iso) if not np.isnan(iso).all() else 1.0, iso)
        prior_str = (np.nanmedian(fn) / fn) ** 2 * iso / np.median(iso)
        prior_amb = prior_str * ex / np.nanmedian(ex)
    prior_amb = torch.tensor(prior_amb, dtype=torch.float32, device=DEV)
    prior_str = torch.tensor(prior_str, dtype=torch.float32, device=DEV)

    if args.render_from:
        # Strips [photo | prediction | viewer Water mode | drained | depth] for chosen frames.
        ck = torch.load(args.render_from, map_location=DEV, weights_only=False)
        params = torch.nn.ParameterDict({k: torch.nn.Parameter(v.to(DEV)) for k, v in ck['params'].items()})
        medium.load_state_dict(ck['medium'])
        prior_amb, prior_str = ck['prior_amb'].to(DEV), ck['prior_str'].to(DEV)
        names = [fr.name for fr in frames]
        if args.render_frames == 'eval':
            picks = sorted(eval_idx)
        elif args.render_frames.startswith('every'):
            picks = list(range(0, len(frames), int(args.render_frames[5:])))
        else:
            picks = [names.index(n) if not n.isdigit() else int(n) for n in args.render_frames.split(',')]
        rdir = os.path.join(out_dir, 'renders')
        os.makedirs(rdir, exist_ok=True)
        for i in picks:
            save_preview(rdir, i, params, medium, frames[i], rays, i, prior_amb, prior_str, d_med)
        print(f'rendered {len(picks)} strips to {rdir}')
        return

    frozen = args.freeze_geometry
    field = StructureField(xyz, 0.1 * d_med) if args.floater_penalty > 0 and not frozen else None
    params = load_ply_params(args.init_ply) if args.init_ply else init_gaussians(xyz, rgb, 0.25 * d_med)
    print(f'{params["means"].shape[0]} Gaussians from {args.init_ply or "SfM points"}{", geometry frozen" if frozen else ""}', flush=True)
    if frozen:
        for k in ('means', 'scales', 'quats', 'opacities'):
            params[k].requires_grad_(False)
    surf = [None] * len(frames)
    if args.surface_mask:
        surf = load_surface_masks(scene, frames, os.path.join(out_dir, f'cache_{args.width}'))
        print(f'surface masks for {sum(m is not None for m in surf)} of {len(frames)} frames', flush=True)
    max_log_scale = math.log(args.max_scale * d_med)
    # Position step size (and MCMC's noise, which is proportional to it) scales with a length. 3DGS
    # uses the camera spread, which suits a walk around one subject; a diver swimming a 15 m wreck
    # at half a metre from it has a camera spread 20x the working distance, and that step size
    # kept splats from settling (everything went to big blurry splats in thick water).
    spatial = min(scene_scale, args.spatial_scale * d_med) if args.spatial_scale > 0 else scene_scale
    print(f'position learning-rate scale {spatial:.3f} (scene {scene_scale:.2f}, d_med {d_med:.3f})', flush=True)
    lr = dict(means=1.6e-4 * spatial, scales=5e-3, quats=1e-3, opacities=5e-2, albedo=5e-3, amb=5e-3)
    optimizers = {k: torch.optim.Adam([{'params': params[k], 'lr': lr[k], 'name': k}], eps=1e-15)
                  for k in params if params[k].requires_grad}
    med_groups = [
        {'params': [medium.beta_raw, medium.beta_b_raw, medium.tau_raw], 'lr': 2e-3},
        {'params': [medium.ambient_raw, medium.binf_sh], 'lr': 2e-3},
        {'params': list(medium.phi.parameters()) + list(medium.bs_raw.parameters()) + list(medium.vig.parameters()), 'lr': 5e-3},
        {'params': [medium.e_amb, medium.e_str], 'lr': 2e-3},
    ]
    med_opt = torch.optim.Adam(med_groups, eps=1e-15)
    # MCMC grows to the cap early (refine every 50 steps) and stops relocating at --refine-stop.
    # On the full reference dive set (2,285 photos), refinement running past ~2,500 steps turned every
    # run into thick water over big blurry splats, whatever the cap, floater penalty, position
    # step or snow trim; stopping at 2,490 trained cleanly (pipeline/docs/UNDERWATER.md).
    if not frozen:
        strategy = MCMCStrategy(cap_max=args.cap, refine_every=args.refine_every, refine_stop_iter=args.refine_stop or int(args.iters * 0.83), verbose=False)
        strategy.check_sanity(params, optimizers)
        sstate = strategy.initialize_state()
    # Positions (and MCMC's noise, proportional to their lr) settle over the first
    # --means-decay-steps, then hold at 1 %; the rest keeps training to --iters. Decaying over the
    # whole 30k left the step size large for thousands of steps on a scene whose camera spread is
    # 20x the working distance, and splats inflated into blur (pilots that decayed within 7k were sharp).
    decay_steps = min(args.iters, args.means_decay_steps) if args.means_decay_steps > 0 else args.iters
    means_decay = 0.01 ** (1 / decay_steps)

    def epoch_order():
        while True:
            yield from np.random.permutation(train_idx).tolist()
    order_gen = epoch_order()
    order = [next(order_gen) for _ in range(args.iters)]
    fetch = Prefetcher(frames, order)

    preview_idx = eval_idx and sorted(eval_idx)[len(eval_idx) // 2] or train_idx[len(train_idx) // 2]
    log = []
    t_start = time.time()
    peak = 0
    res_schedule = sorted((int(a), int(b)) for a, b in (p.split(':') for p in args.res_schedule.split(',')))
    for step, (idx, img_np, mask_np) in enumerate(fetch, start=1):
        # Coarse to fine: at full resolution from the start, sensor noise and marine snow make fine
        # detail slow to fit, and the medium wins with thick water over big blurry splats (seen on
        # the full reference set at 3840 px; 1536 px trained cleanly).
        f = next(fac for start, fac in reversed(res_schedule) if step >= start)
        fr, r = scaled_frame(frames[idx], f, rays)
        gt = torch.from_numpy(img_np).to(DEV, non_blocking=True).float() / 255.0
        m = torch.ones(frames[idx].h, frames[idx].w, 1, device=DEV) if mask_np is None else (torch.from_numpy(mask_np).to(DEV).float()[..., None] > 127).float()
        if f > 1:
            gt = F.interpolate(gt.permute(2, 0, 1)[None], size=(fr.h, fr.w), mode='area')[0].permute(1, 2, 0)
            m = (F.interpolate(m.permute(2, 0, 1)[None], size=(fr.h, fr.w), mode='area')[0].permute(1, 2, 0) > 0.99).float()
        P, Q, A, Z, info = render(params, fr, r)
        learn_medium = step >= args.medium_start
        lin, aux = medium(P, Q, A, Z, r, fr.R_c2w.to(DEV), fr.folder, idx, prior_amb[idx], prior_str[idx])
        pred = linear_to_srgb(lin).clamp(0, 1)
        w = m * surface_keep(surf[idx], A, fr.h, fr.w)
        if step > 3000 and args.snow_trim > 0:
            # Marine snow is a few bright specks per photo: skip pixels brighter than predicted by
            # snow_trim, but never more than the brightest 2 % of residuals. Without the cap, a model
            # that is still foggy at step 3000 has the whole (brighter) wreck trimmed away and never
            # gets the signal to leave the fog.
            excess = (gt - pred).mean(-1, keepdim=True).detach()
            thr = max(args.snow_trim, float(torch.quantile(excess.flatten()[::97], 0.98)))
            w = w * (excess < thr).float()
        wsum = w.sum().clamp_min(1)
        l1 = ((pred - gt).abs() * w).sum() / (wsum * 3)
        ss = ssim_map(pred.permute(2, 0, 1)[None], gt.permute(2, 0, 1)[None])[0].permute(1, 2, 0)
        dssim = ((1 - ss) * w).sum() / (wsum * 3)
        loss = 0.8 * l1 + 0.2 * dssim
        if not frozen:
            loss = loss + 0.01 * torch.sigmoid(params['opacities']).mean() + 0.01 * torch.exp(params['scales']).mean() / scene_scale
        # Gauges: mean exposure residuals at zero; strobe backscatter small.
        loss = loss + 1e-2 * (medium.e_amb.mean() ** 2 + medium.e_str.mean() ** 2) + 1e-4 * (medium.e_amb ** 2 + medium.e_str ** 2).mean()
        loss = loss + 1e-3 * sum(F.softplus(b).mean() for b in medium.bs_raw.values())
        vis = (info['radii'][0] > 0).all(-1)
        # Open-water floaters: splats beyond floater_radius x d_med from all SfM structure pay for
        # their opacity (ramping in over one more radius), so MCMC moves them back onto surfaces and
        # the medium model carries the water.
        if field is not None and step > 500 and vis.any():
            r0 = args.floater_radius * d_med
            w_far = ((field(params['means'][vis].detach()) - r0) / r0).clamp(0, 1)
            loss = loss + args.floater_penalty * (w_far * torch.sigmoid(params['opacities'][vis])).mean()
        # Albedo prior on the splats drawn this step: a weak pull toward neutral grey. Surfaces seen
        # up close are held by the photos; ones only ever seen far away (light reaching them is a few
        # percent) would otherwise take any colour the division by e^(-beta d) gives them.
        if args.albedo_prior > 0 and vis.any():
            loss = loss + args.albedo_prior * ((torch.sigmoid(params['albedo'][vis]) - args.albedo_grey) ** 2).mean()
        loss.backward()

        if not frozen:
            cur_means_lr = lr['means'] * means_decay ** min(step, decay_steps)
            for g in optimizers['means'].param_groups:
                g['lr'] = cur_means_lr
        for o in optimizers.values():
            o.step(); o.zero_grad(set_to_none=True)
        if not learn_medium:
            medium.beta_raw.grad = None; medium.beta_b_raw.grad = None; medium.tau_raw.grad = None
        med_opt.step(); med_opt.zero_grad(set_to_none=True)
        if not frozen:  # MCMC relocation and the size cap only apply while the geometry trains
            strategy.step_post_backward(params, optimizers, sstate, step, info, lr=cur_means_lr)
            with torch.no_grad():  # no splat wider than max_scale x the median camera range
                params['scales'].clamp_(max=max_log_scale)
        if args.ckpt_every and step % args.ckpt_every == 0 and step < args.iters:
            torch.save(dict(params={k: v.detach().cpu() for k, v in params.items()}, medium=medium.state_dict(),
                            prior_amb=prior_amb.cpu(), prior_str=prior_str.cpu(), frames=[fr.name for fr in frames],
                            args=vars(args), d_med=d_med, step=step), os.path.join(out_dir, 'ckpt_latest.pt'))

        if step % 100 == 0 or step == 1:
            peak = max(peak, torch.cuda.max_memory_allocated() / 2 ** 30)
            el = time.time() - t_start
            b = medium.beta() * d_med
            print(f'step {step}/{args.iters} loss {loss.item():.4f} l1 {l1.item():.4f} n {params["means"].shape[0]} '
                  f'{step / el:.2f} it/s eta {(args.iters - step) / (step / el) / 60:.0f} min beta*d_med {b.tolist()} '
                  f'tau/d_med {float(medium.tau()) / d_med:.3f} vram {peak:.1f}G', flush=True)
            log.append(dict(step=step, loss=loss.item(), l1=l1.item(), n=params['means'].shape[0], elapsed=el))
        if step % args.preview_every == 0 or step == args.iters:
            try:  # a diagnostic must never end a run
                save_preview(os.path.join(out_dir, 'previews'), step, params, medium, frames[preview_idx], rays, preview_idx, prior_amb, prior_str, d_med)
            except Exception as e:
                print(f'preview at step {step} failed: {e!r}', flush=True)
        if step >= args.iters or (args.stop_at and step >= args.stop_at):
            break

    # Scale the drained colours so the brightest common albedos land near display white.
    rho = torch.sigmoid(params['albedo']).detach()
    lum = (rho * torch.tensor([0.2126, 0.7152, 0.0722], device=DEV)).sum(-1)
    white = float(0.85 / torch.quantile(lum[torch.randperm(lum.numel(), device=DEV)[:1_000_000]], 0.98).clamp_min(1e-3))
    ply = os.path.join(out_dir, f'splat_{args.iters}.ply')
    save_ply(ply, params, white)
    state = medium.state()
    main_folder = max(folders, key=lambda f: sum(fr.folder == f for fr in frames))
    fr0 = next(fr for fr in frames if fr.folder == main_folder)
    phi0, beam_power = medium.beam_fit(main_folder, rays[fr0.rays_key])
    op = torch.sigmoid(params['opacities']).detach()
    amb_mean = float((torch.sigmoid(params['amb'])[:, 0].detach() * op).sum() / op.sum())
    state.update(white_scale=white, d_med=d_med, scene_scale=scene_scale, iterations=args.iters,
                 strobe_phi0=phi0, beam_power=beam_power, beam_folder=main_folder, ambient_exposure_mean=amb_mean,
                 model='uw_train v1: strobe + ambient + attenuation + backscatter',
                 binf_note='Binf(dir) = softplus(SH2(dir_world) @ binf_sh_raw), linear RGB, COLMAP world frame',
                 exposure=dict(e_amb=medium.e_amb.detach().cpu().tolist(), e_str=medium.e_str.detach().cpu().tolist()))
    json.dump(state, open(os.path.join(out_dir, 'medium.json'), 'w'), indent=1)
    torch.save(dict(params={k: v.detach().cpu() for k, v in params.items()}, medium=medium.state_dict(),
                    prior_amb=prior_amb.cpu(), prior_str=prior_str.cpu(), frames=[fr.name for fr in frames],
                    args=vars(args), d_med=d_med, white=white), os.path.join(out_dir, f'ckpt_{args.iters}.pt'))

    metrics = dict(completedAt=time.strftime('%Y-%m-%dT%H:%M:%S'), iterations=args.iters, width=args.width, cap=args.cap,
                   splats=int(params['means'].shape[0]), wallTimeSeconds=round(time.time() - t_start, 1), peakVramGiB=round(peak, 2),
                   frames=len(frames), trainFrames=len(train_idx), evalFrames=len(eval_idx), dMed=d_med, ply=ply, log=log)
    if eval_idx:
        metrics['eval'] = evaluate(params, medium, frames, rays, sorted(eval_idx), prior_amb, prior_str, out_dir, surf)
        print('eval', metrics['eval']['mean'], flush=True)
    json.dump(metrics, open(os.path.join(out_dir, 'training.metrics.json'), 'w'), indent=1)
    print(f'DONE {ply} ({params["means"].shape[0]} splats) in {(time.time() - t_start) / 60:.1f} min', flush=True)


@torch.no_grad()
def predict(params, medium, fr, rays, idx, prior_amb, prior_str):
    r = rays[fr.rays_key]
    P, Q, A, Z, _ = render(params, fr, r)
    lin, aux = medium(P, Q, A, Z, r, fr.R_c2w.to(DEV), fr.folder, idx, prior_amb[idx], prior_str[idx])
    return linear_to_srgb(lin).clamp(0, 1), P, A, aux['d']


@torch.no_grad()
def save_preview(out_dir, step, params, medium, fr, rays, idx, prior_amb, prior_str, d_med):
    pred, P, A, d = predict(params, medium, fr, rays, idx, prior_amb, prior_str)
    gt = torch.from_numpy(np.asarray(Image.open(fr.image_path).convert('RGB'))).to(DEV).float() / 255
    rho = torch.sigmoid(params['albedo'])
    lum = (rho * torch.tensor([0.2126, 0.7152, 0.0722], device=DEV)).sum(-1)
    white = 0.85 / torch.quantile(lum[:1_000_000], 0.98).clamp_min(1e-3)
    drained = linear_to_srgb((P * white).clamp(0, 1))
    depth = (1 - (d / (3 * d_med)).clamp(0, 1)) * A
    # What the viewer's Water mode draws from this pose (scripts/water.mjs): global ambient
    # exposure, a cos^k dive light on the camera, haze toward Binf, no vignette or exposure.
    r = rays[fr.rays_key]
    phi0, k = medium.beam_fit(fr.folder, r)
    op = torch.sigmoid(params['opacities'])
    s_mean = (torch.sigmoid(params['amb'])[:, 0] * op).sum() / op.sum()
    T = torch.exp(-medium.beta() * d)
    beam = r[..., 2:3].clamp_min(0) ** k
    lit = P * (medium.ambient() * s_mean * T + phi0 * beam / (d * d + medium.tau() ** 2) * T * T)
    binf = medium.binf(r @ fr.R_c2w.to(DEV).T)
    viewer = linear_to_srgb(lit + binf * (1 - A * torch.exp(-medium.beta_b() * d))).clamp(0, 1)
    strip = torch.cat([gt, pred, viewer, drained, depth.repeat(1, 1, 3)], 1)
    im = Image.fromarray((strip.clamp(0, 1) * 255).byte().cpu().numpy())
    im.thumbnail((3200, 3200))
    im.save(os.path.join(out_dir, f'{step:06d}.jpg'), quality=88)


@torch.no_grad()
def evaluate(params, medium, frames, rays, idxs, prior_amb, prior_str, out_dir, surf):
    # A held-out photo never trains its exposure residuals; give it the mean of its neighbours'
    # in capture order (LichtFeld's PPISP evaluates held-out photos the same way, "nearest").
    held = set(idxs)
    for i in idxs:
        nb = [j for j in (i - 1, i + 1) if 0 <= j < len(frames) and j not in held]
        if nb:
            medium.e_amb.data[i] = medium.e_amb.data[nb].mean()
            medium.e_str.data[i] = medium.e_str.data[nb].mean()
    rows = []
    for i in idxs:
        fr = frames[i]
        pred, _, A, _ = predict(params, medium, fr, rays, i, prior_amb, prior_str)
        gt = torch.from_numpy(np.asarray(Image.open(fr.image_path).convert('RGB'))).to(DEV).float() / 255
        m = torch.ones_like(gt[..., :1]) if not fr.mask_path else (torch.from_numpy(np.asarray(Image.open(fr.mask_path))).to(DEV).float()[..., None] > 127).float()
        psnr = lambda mk: float(-10 * torch.log10((((pred - gt) ** 2) * mk).sum() / (mk.sum() * 3)))
        ss = ((ssim_map(pred.permute(2, 0, 1)[None], gt.permute(2, 0, 1)[None])[0].permute(1, 2, 0)) * m).sum() / (m.sum() * 3)
        row = dict(name=fr.name, psnr=psnr(m), ssim=float(ss))
        if surf[i] is not None:  # also scored without surfaces the splats do not cover
            row['psnr_covered'] = psnr(m * surface_keep(surf[i], A, fr.h, fr.w))
        rows.append(row)
    mean = dict(psnr=float(np.mean([r['psnr'] for r in rows])), ssim=float(np.mean([r['ssim'] for r in rows])), n=len(rows))
    if all('psnr_covered' in r for r in rows):
        mean['psnr_covered'] = float(np.mean([r['psnr_covered'] for r in rows]))
    return dict(mean=mean, images=rows)


if __name__ == '__main__':
    main()
