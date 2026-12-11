# Underwater scenes

Underwater photos break the assumption every splat trainer makes: that a surface looks the same
from wherever it is seen. Water absorbs red first, then green, so the same timber is orange at
arm's length and blue-grey at ten metres. Particles scatter light back toward the camera, which
paints a veil of water colour over everything in proportion to distance. A camera-mounted strobe
adds a light that travels with the camera and falls off with distance. A plain trainer can only
explain those changes with semi-transparent "fog" splats in open water and colours that average
all distances. The training views still look right; every other view looks through a blue
cloud.

Nothing here changes topside scenes. The underwater path has its own driver
(`pipeline/underwater/underwater.ps1`), and the web build only adds the experimental Water mode
to a scene whose registry entry has a `water` key.

## What to use

| Path | Status | Result on the reference set |
| --- | --- | --- |
| LichtFeld (MCMC, 3DGUT, PPISP) + `crop_to_structure.py` | **default** | sharp; close to a Metashape mesh of the same photos from outside views |
| LichtFeld alone | fallback | sharp training views, fog from every outside view |
| `uw_train.py --init-ply --freeze-geometry` colour pass on the cropped LichtFeld model + viewer Water mode | optional, after the default | drained colours plus a Water switch; 1.3 dB below LichtFeld held out (no PPISP, no view-dependent colour) |
| `uw_train.py` water-aware trainer from SfM points | experimental | won on a 400-photo pilot, soft and streaky on the full 2,285-photo set |

The default path keeps what LichtFeld does well (sharp geometry and colour) and deletes the fog
it builds to explain the water. The water model is kept as a colour-only pass on that fixed
geometry, which gives the drained view and the viewer's Water mode (see "With a surveyor's
mesh", item 3).

## Running it

```powershell
# photos (Camera Raw JPEGs or similar) in _workspace\<scene>\source\
pwsh -File pipeline\underwater\underwater.ps1 -Scene <scene> -Lens fisheye
```

The default stages are `stage, extract, masks, sfm, baseline, crop`:

| Stage | What it does | Script |
| --- | --- | --- |
| `stage` | hard-links the stills into `staged\camN` in capture order, one folder per camera body and orientation (portrait frames cannot share intrinsics with landscape ones) | `stage_stills.py` |
| `extract` | `run.ps1 -Stage extract` on the staged folders | `run.ps1` |
| `masks` | YOLO person masks for other divers, plus a detector for dive lights (a saturated compact core with a bright halo), dilated; review sheet in `colmap\masks.review.jpg` | `masks.py` |
| `sfm` | SIFT on the GPU at 3200 px; temporal pairs (window 20) plus a vocabulary tree for loop closure; `global_mapper`; then a trajectory check for teleported segments | `sfm.ps1`, `check_trajectory.py` |
| `baseline` | LichtFeld, MCMC, 3DGUT, PPISP, 5 M splats, 30,000 steps, masks ignored | `run.ps1 -Stage train` |
| `crop` | keeps splats near the photographed surfaces, writes `lfs\splat_<iter>_crop.ply`, `.crop.json` and a before/after `.preview.jpg` | `crop_to_structure.py` |
| `train` | not a default; the water-aware trainer from SfM points, `uw\` (for the colour pass on frozen geometry, run `uw_train.py` directly; see "With a surveyor's mesh") | `uw_train.py` |

`crop_to_structure.py` builds "structure" from SfM points that have at least 8 neighbours within
0.1 × d_med (isolated points from marine snow do not count), where d_med is the median distance
from an SfM point to its nearest camera. It keeps a splat when its centre is within 0.2 × d_med
of structure and its largest axis is under 0.2 × d_med. Tune with
`-MaxDist 0.3` (other flags through `-CropArgs`), and judge from the preview. Add a mesh with
`-Structure <mesh.ply>` (in the COLMAP frame; see below).

Then frame and publish the cropped PLY like any other scene. Frame from outside: the default
ring (one capture radius) lands inside the wreck, because the diver swam through it.

```powershell
node web-viewer\scripts\frame.mjs _workspace\<scene> --ply _workspace\<scene>\lfs\splat_30000_crop.ply
node web-viewer\scripts\frame.mjs _workspace\<scene> --ply _workspace\<scene>\lfs\splat_30000_crop.ply --azimuth <deg> --distance 2.4 --elevation 30
node web-viewer\scripts\build-viewer.mjs _workspace\<scene>\lfs\splat_30000_crop.ply <slug>
```

The viewer's background is near-black, which suits a cropped wreck.

## Reference run

A Great Lakes wooden steamer wreck at 35-45 m, shot for photogrammetry on one 50-minute dive:
2,286 Camera Raw JPEGs at 8256 × 5504 from a Nikon D850 with a 16 mm fisheye behind a dome, two
strobes, and bright ambient light (the open water is cyan, not black). The photographer had
already built a Metashape mesh from the same photos, which made a good yardstick.

| Step | Result |
| --- | --- |
| Staging | 2,218 landscape (`cam1`) and 68 portrait (`cam2`) frames |
| Masks | divers in 42 frames, dive lights in 193, 0.07 % of all pixels |
| Features | 12.7 min (SIFT on the GPU, 3200 px) |
| Temporal matching | 45,510 pairs, 2.6 min |
| Loop closure | vocabulary tree, 40 images per query, 28.6 min (indexing is single-threaded) |
| `global_mapper` | 39.9 min; 2,285 of 2,286 registered, 1.46 px mean reprojection error, no trajectory breaks |
| LichtFeld baseline | 118 min at 3840 px, 5 M splats |
| Crop | 48 s; 2.58 M of 5 M splats kept |

### Why the crop works

The uncropped LichtFeld model is sharp on every training view. From outside it is a blue cloud:
35 % of its splats lie more than 0.8 × d_med from any SfM point, and those splats carry 99 % of
the model's opacity × area. They are the water. Distance to structure separates them cleanly;
the size limit removes the few large blankets that sit close to the wreck.

Crop levels compared on four outside views (distances in units of a scene where d_med was 0.51):

| Kept | Splats | Look |
| --- | --- | --- |
| everything | 5.00 M | blue cloud, wreck barely visible |
| within 0.2 units | 2.90 M | wreck clear, haze patches and long streaks |
| within 0.1 units | 2.64 M | cleaner, some streaks |
| **within 0.1 units, no splat wider than 0.1** | **2.57 M** | **clean; chosen** |
| within 0.05 units, no splat wider than 0.05 | 2.21 M | starts eating thin structure and seabed |

What is left: streaky splats on surfaces only seen from far away (hull edges, the seabed toward
the edges of the site), a ragged crop edge, and gaps where SfM found few points (dark or
featureless surfaces), which the crop also cuts.

Compared with the Metashape mesh of the same photos, the cropped splat is close in overall look.
The mesh shows sharp surfaces with no fog by construction and colours taken from the best views,
cropped tightly to the wreck, the sand around it and the rock wall, on a dark background. The
splat keeps finer detail on rope, rivets and encrustation, and view-dependent sheen.

## With a surveyor's mesh

When the photographer has a mesh of the same photos (Metashape, RealityCapture), ask for:

1. The mesh at full resolution as a binary PLY with vertex colours, or OBJ with its texture
   images.
2. The camera export (Metashape: File > Export > Export Cameras, Agisoft XML), in the same local
   coordinate system as the mesh, with no shift or reprojection.
3. Optionally the dense point cloud as PLY.

Put the exports in `<scene>\metashape\` (`cameras.xml`, `mesh.ply`) and align them:

```
pipeline\underwater\uw-env.cmd pipeline\underwater\align_metashape.py <scene>
```

It matches the photos by name (Metashape label = COLMAP image name without folder and
extension), fits a similarity transform (Umeyama) from their camera centres to ours, drops
outliers and refits, and writes `metashape\to_colmap.json` (`{"matrix": 4x4}` plus residuals)
for `crop_to_structure.py`, which uses it for any structure file in the same folder (or pass
`--structure-transform`). The camera rotations are a check the fit never
used. On the reference set all 2,285 photos matched; the centre residual was a median 2.6 % of
d_med, smooth along the capture (the two solves bend slightly against each other, not noise),
and rotations agreed to a median 0.6°, mostly a constant 0.33° camera-frame offset from the
different fisheye models. Dense SfM points then sat a median 0.013 d_med from the mesh, none
beyond 0.1 d_med. Without a camera export, ICP of the mesh against the SfM points also works,
less precisely.

Then crop against it (mesh faces are sampled every 0.02 d_med; a 28 M-face mesh loads in
about 20 s):

```
pwsh -File pipeline\underwater\underwater.ps1 -Scene <scene> -Stages crop -Force `
  -Structure <scene>\metashape\mesh.ply -MaxDist <x d_med>
```

The dense cloud is not needed for the crop: the mesh covers every SfM surface, and a 400 M-point
cloud (12 GB) is too big to load whole.

What it buys, in order of certainty:

1. **A better crop** (measured). The mesh covers the surfaces SfM misses, so the crop can be
   tighter without cutting real structure. On the reference set, 0.03 units (0.06 d_med) from
   mesh + SfM kept 2.26 M of 5 M splats against 2.57 M for the SfM crop, with a cleaner outer
   edge and fewer stray specks. It does not remove the large blurry splats lying on real
   surfaces; capping splat size does, but leaves the surfaces see-through (a 0.05-unit cap
   already drops half the opacity x area), so that needs retraining.
2. **Depth-supervised retraining** (measured on pilots). `mesh_depth.py` casts every training
   pixel's ray against the aligned mesh (NVIDIA Warp, about 100 s for 2,285 photos at 3840 px)
   and writes `<scene>\colmap_mesh\`: a LichtFeld dataset (junctions to images, masks and the
   sparse model) plus `depths\` (16-bit PNG, distance along the ray for fisheye cameras, 0 for
   rays into open water). LichtFeld's own depth loss then uses it:

   ```
   LichtFeld-Studio --headless --train -d <scene>\colmap_mesh ... --use-depth-loss
     --depth-loss-mode ssi-depth --depth-loss-weight 8 --no-depth-auto-generate
   ```

   `--no-depth-auto-generate` matters: without it LichtFeld generates MoGe-2 depth for any photo
   whose map is missing. The loss is scale-and-shift invariant, anchored on SfM points (the mesh
   depth and SfM agreed at a mean correlation of 0.99), and decays to 2 % of its weight by the
   last step. Pilots on the full reference set (7k steps, 1536 px, 2 M cap, every 8th photo held
   out, compared after the same mesh crop):

   | Run | Held-out PSNR | depth AbsRel vs SfM |
   | --- | --- | --- |
   | baseline | 21.70 dB | 0.248 |
   | depth loss, weight 2 (default) | 21.82 dB | 0.043 |
   | depth loss, weight 8 | 21.92 dB | 0.032 |
   | weight 2 + init from 1 M mesh samples | 21.30 dB | 0.061 |

   Depth supervision costs nothing in held-out quality and puts the geometry on the surfaces.
   Starting from mesh samples was worse: the mesh extends over seabed the photos barely cover,
   and splats started there stay as a soft blue carpet. Keep the SfM init. (A pilot on a
   400-photo subset with its own COLMAP solve is useless for the crop and init comparisons:
   the mesh transform belongs to the full solve's frame.)
3. **Water mode on the depth-supervised geometry** (measured). The water model below failed on
   the full set because it had to infer distances from a foggy model while solving for the
   water. Run it instead as a colour-only pass on the cropped, depth-supervised LichtFeld model:

   ```
   pipeline\underwater\uw-env.cmd pipeline\underwater\uw_train.py <scene> --init-ply <cropped LichtFeld PLY>
     --freeze-geometry --surface-mask --width 3840 --iters 15000 --res-schedule 0:4,3000:2,8000:1
   ```

   `--init-ply` takes positions, shapes, opacities and the base colour from the PLY;
   `--freeze-geometry` then trains only each splat's albedo and ambient fraction plus the medium
   (no MCMC, about 30 steps a second at 1536 px). `--surface-mask` drops pixels where the mesh
   depth maps (`<scene>\colmap\depths`, so point `<scene>\colmap` at `colmap_mesh`) see a
   surface the cropped splats do not cover; otherwise the medium learns to paint that seabed as
   water. Open water (depth 0) stays in the loss, and is what fits the water colour. The masks are
   cached at 1/8 of the training size in `<out>\cache_<width>\surface\`; delete that folder after
   rewriting the depth maps.

   Before training, check that the photos see each surface from a range of distances, or the
   medium cannot be told from the albedo: on the reference set the median mesh point is seen in
   157 photos with a farthest/nearest distance ratio of 7.8 (90 % of points above 3). Also
   render the LichtFeld PLY through gsplat (3DGUT fisheye) and compare with the photos after a
   per-photo colour fit, since PPISP's corrections are not in the PLY: 23.4 dB uncropped there.

   Results on the reference set: pilot (1536 px, 4k steps, every 8th photo held out) 20.6 dB
   held out, 21.4 dB on pixels the splats cover, against 21.9 dB for LichtFeld with PPISP and
   view-dependent colour. The full run (3840 px, 15k steps, all photos) took 41 min. The fitted
   ambient light at depth is strongly blue-green (linear RGB 0.11, 1.19, 1.48) while attenuation
   along the camera ray came out nearly grey (0.44 to 0.45 per unit): the photos were white-
   balanced in Camera Raw, which removes most of the path's red loss before the trainer sees it.
   The drained splats show rust and wood colours; the viewer's Water mode puts the lake back.
4. Smaller: a check of our camera solve against theirs, and a pose for any photo we failed to
   register.

Areas nobody photographed stay empty: splats cannot show what the camera never saw.

## Experimental: the water-aware trainer

`uw_train.py` (gsplat 1.5.3, venv `pipeline/tools/pyuw`; `setup-pyuw.ps1` builds it) learns each
splat's colour as if lit by a white strobe in air, plus a handful of numbers that describe the
water, and the viewer puts the water back around the visitor.

### Image formation

For pixel u of photo k, with d the distance along the pixel's ray to the surface (from the
rendered depth), everything in linear RGB:

```text
I = V(u) · [ g_amb,k · ( a ⊙ Q ⊙ e^(−β d)  +  B∞(dir) ⊙ (1 − A · e^(−β_B d)) )
           + g_str,k · ( P ⊙ Φ(u) / (d² + τ²) ⊙ e^(−2 β d)  +  B_s(u) ) ]
```

| Term | Meaning | Learned as |
| --- | --- | --- |
| P = Σ wᵢ ρᵢ | albedo: the surface's colour under a white strobe, the "drained" colour | per splat, RGB |
| Q = Σ wᵢ ρᵢ sᵢ | albedo times how much ambient (sun) light reaches the surface | sᵢ per splat, scalar |
| A = Σ wᵢ | alpha | |
| β | attenuation per channel; strobe light travels out and back, hence 2βd | global, RGB |
| β_B, B∞(dir) | backscatter coefficient, and the water colour looking along world direction dir | global; B∞ as degree-2 spherical harmonics |
| a | colour of the ambient light at depth | global, RGB |
| Φ(u), τ | the strobe's beam pattern in the frame (camera-fixed), inverse-square softening | 24 × 16 grid per camera folder; scalar |
| B_s(u) | light the strobe scatters back from water near the port | grid per camera folder |
| V(u) | dome and lens vignetting | radial polynomial per camera folder |
| g_amb,k, g_str,k | exposure of photo k for ambient and for strobe light | EXIF prior × learned residual |

The exposure priors follow the physics of a flash: the flash is much shorter than the shutter,
so the strobe's contribution scales with the aperture only (1/N²) while ambient light scales with
shutter time too (t/N²). The strobe colour is fixed to white (Camera Raw's white balance for strobe
light), which is what makes the albedo identifiable.

The loss is 0.8·L1 + 0.2·D-SSIM in sRGB against the JPEGs, with diver and lamp masks and a
"marine snow" trim: after warm-up, pixels much brighter than the prediction (particles lit by
the strobe, in one frame only) are skipped, never more than the brightest 2 % of a photo. Other
regularisers: an albedo prior toward grey (0.02), and an opacity penalty on splats far from SfM
structure (0.5; the in-training cousin of the crop).

### What came from the literature

| Source | What it contributed here |
| --- | --- |
| WaterSplatting (Li et al. 2024; arXiv 2408.08206, Apache-2.0) | separating medium from scene; per-channel attenuation and backscatter |
| SeaSplat (Yang et al., ICRA 2025; arXiv 2409.17345) | the SeaThru image model applied to rendered depth; B∞ for open water |
| RUSplatting (BMVC 2025, paper 367) | per-channel medium terms for shipwrecks; robustness to particles |
| Bryson et al. (RSS 2012 / JFR 2016) | a camera-fixed strobe pattern fitted from the many ranges SfM provides |
| "Beyond NeRF Underwater" (Zhang & Johnson-Roberson 2023) | a light co-moving with the camera, attenuated on both legs, inverse-square |
| DarkGS (2024) | the softened inverse-square falloff 1/(d² + τ²) |
| Relative Illumination Fields (She et al. 2025) | light pattern in camera coordinates rather than world |

All of those except WaterSplatting carry non-commercial licences; nothing was copied from them.
`uw_train.py` is written from scratch on gsplat (Apache-2.0).

One lesson from that reading shaped the design: models that tie the water's appearance to world
direction alone (WaterSplatting's medium network) assume sunlight. With a light that moves with
the camera they can explain the subject as water; a 2026 comparison on ROV footage (arXiv
2608.25483) reported plain 3DGS beating both WaterSplatting and SeaSplat. Here B∞ is kept to
low-order spherical harmonics (it cannot draw detail), and everything the strobe does is in the
camera's frame.

### Viewer Water mode

`web-viewer/scripts/water.mjs`. The drained splat is published like any other. `water.json`
next to it carries β, β_B, τ, the ambient colour, the strobe as φ₀·cos(θ)^k, B∞ and the rotation
from the leveled viewer frame back to the frame B∞ was fitted in. A shader on the engine's
splat-colour hook (`gsplatModifyVS`) recomputes every splat's colour for its distance from the
visitor's camera, with a virtual dive light on the camera, and the background takes the water
colour in the view direction. The settings panel gets a Water switch; `?water=0` starts drained.
Uniforms only reach the render shader on `material.update()`, so the runtime calls it whenever
the camera or the switch changes.

It is enabled per scene by a `water` key in the registry (options: `clarity`, `exposure`,
`strobe`, `beam`, `background`, `defaultOn`; `medium` points at a `medium.json` other than
`uw\medium.json`). Scenes without the key get a viewer bundle identical to before.

```powershell
pwsh -File pipeline\underwater\underwater.ps1 -Scene <scene> -Stages train
node web-viewer\scripts\frame.mjs _workspace\<scene> --ply _workspace\<scene>\uw\splat_30000.ply [--azimuth ...]
node web-viewer\scripts\water.mjs thumbnail _workspace\<scene>    # thumbnail as Water mode shows it
node web-viewer\scripts\build-viewer.mjs _workspace\<scene>\uw\splat_30000.ply <slug>
```

### Pilot: what each part of the model is worth

Pilot set: the first 400 photos (399 registered, own `global_mapper` model), training at 1536 px,
7,000 iterations, 1 M splat cap, every 8th photo held out. PSNR and SSIM on the 50 held-out photos,
against the JPEGs, diver and lamp pixels excluded. Held-out photos take their neighbours'
exposure, as LichtFeld's PPISP does.

| Run | PSNR | SSIM |
| --- | --- | --- |
| LichtFeld v0.5.4.1, MCMC, 3DGUT, PPISP, masks (photos as shot) | 23.99 | 0.804 |
| uw_train, no EXIF exposure priors | 25.59 | 0.797 |
| uw_train, EXIF priors | 25.88 | 0.801 |
| + albedo prior 0.02 | 25.82 | 0.798 |
| + floater penalty 0.1 | 26.00 | 0.800 |
| **+ floater penalty 0.5 (default)** | **26.21** | **0.802** |

Open-water floaters (splats more than one median camera range from all SfM points) held 50 % of
the splats' opacity × area without the penalty and 11 % with it. The water model is physically
consistent in one checkable way: the brightest open-water direction it learned points 34° from
the cameras' mean up vector, where the refracted afternoon sun was.

### The full set: failure

The pilot settings did not survive the jump to 2,285 photos on a 30,000-step schedule: every
full run turned into thick water over big blurry splats (attenuation climbing, median splat
size 15× the pilot's), while the same data on a 3,000-step schedule trained cleanly. Eight-frame
render checks at 7,000 steps, one change at a time, on 1536 px photos:

| Change from the failing run | Result |
| --- | --- |
| splat cap 1.5 M instead of 5 M | fog |
| no floater penalty | fog |
| position learning rate settles within 3,000 steps | fog |
| no marine-snow trim | fog |
| **MCMC refinement stops at step 2,490** | **clean** |

So the defaults grow the splats early (refinement every 50 steps reaches the 5 M cap by about
step 2,000) and stop refinement at step 2,500. That stops the collapse, but splats can no
longer move to where detail is needed: the full 3840 px, 30,000-step run (104 min) was
recognisable but soft, with needle-shaped splats, far behind the LichtFeld model of the same
photos. Why relocation late in training tips this set into fog is not pinned down.

The likely deeper problem: the trainer had to find the geometry and separate surface from water
at the same time, from distances it rendered from its own (foggy) model. Geometry from a proven
trainer, cropped, did far better. The next attempt should fit the water model on fixed geometry
with mesh distances (see "With a surveyor's mesh").

Other fixes from the same hunt, still on: starting splat sizes capped at 0.25 × d_med (isolated
SfM outliers had started as half-opaque blankets 10 units across), sizes clamped at 2 × d_med,
coarse-to-fine resolution (1/4 to step 2,000, 1/2 to 6,000, then full), and judging a run from
several frames (`--render-from ckpt_latest.pt --render-frames every300`), never one preview.

## gsplat fixes

`gsplat_patches.py` (idempotent, run by `setup-pyuw.ps1`) patches two things in gsplat 1.5.3:

- MSVC builds: `/O2 /DWIN32_LEAN_AND_MEAN /DNOMINMAX /DNDEBUG` (and the CUDA equivalents).
  `NDEBUG` is required: a stale `assert(channels == 3)` fires on multi-channel renders.
- Fisheye field of view: gsplat capped the projectable angle at the normalised image radius,
  treating a radius as an angle; for a 16 mm fisheye that cut every photo off at 72° while the
  corners are at 81°. The patch inverts the lens polynomial for the farthest corner.

## Shooting notes

- A dome port with the lens's entrance pupil at the dome's centre keeps the camera a central
  projection, so COLMAP's ordinary models fit (fisheye: `OPENCV_FISHEYE`). A flat port bends rays
  non-centrally; small sets absorb it as distortion, large ones drift.
- Keep strobe power and position fixed for the dive.
- Shoot the same areas from several distances, and some overview passes: the crop keeps only
  what SfM saw, and the overview passes are what a visitor's view looks like.
- Portrait frames are a separate camera folder (`stage_stills.py` does it).
