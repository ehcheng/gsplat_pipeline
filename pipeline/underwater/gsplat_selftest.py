"""Compile (first run) and smoke-test the gsplat CUDA backend used by uw_train.py.

Renders random Gaussians through a fisheye camera with 3DGUT, 6 colour channels and expected
depth, then backpropagates, which exercises every kernel the trainer needs.
"""
import time

import torch

t = time.time()
from gsplat.rendering import rasterization

dev = 'cuda'
n = 20000
means = (torch.randn(n, 3, device=dev) * 0.5 + torch.tensor([0, 0, 3.0], device=dev)).requires_grad_()
quats = torch.randn(n, 4, device=dev).requires_grad_()
scales = torch.full((n, 3), -4.0, device=dev).requires_grad_()
opac = torch.zeros(n, device=dev).requires_grad_()
cols = torch.rand(n, 6, device=dev).requires_grad_()
W, H = 640, 427
K = torch.tensor([[300.0, 0, W / 2], [0, 300.0, H / 2], [0, 0, 1]], device=dev)[None]
view = torch.eye(4, device=dev)[None]
img, alpha, meta = rasterization(means, quats, torch.exp(scales), torch.sigmoid(opac), cols, view, K, W, H,
                                 render_mode='RGB+ED', camera_model='fisheye', with_ut=True, with_eval3d=True,
                                 radial_coeffs=torch.tensor([[0.02, -0.01, 0.0, 0.0]], device=dev), packed=False)
print('render', tuple(img.shape), tuple(alpha.shape), 'depth range', float(img[..., 6].min()), float(img[..., 6].max()))
(img[..., :6].mean() + img[..., 6].mean() * 0.1).backward()
print('grads ok', float(means.grad.abs().sum()) > 0, float(cols.grad.abs().sum()) > 0)
print(f'total {time.time() - t:.1f}s')
