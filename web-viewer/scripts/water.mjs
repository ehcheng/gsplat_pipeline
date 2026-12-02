// Underwater scenes: the viewer's "Water" mode, and the water.json it reads.
//
// pipeline/underwater/uw_train.py trains a "drained" splat: every splat carries the wreck's own
// colour under a white strobe, with the lake taken out. The lake is kept separately as a few
// numbers (medium.json): attenuation and backscatter coefficients per colour channel, the water
// colour by viewing direction (degree-2 spherical harmonics), the ambient light colour at depth
// and the strobe's strength and softening distance.
//
// Water mode puts the lake back from wherever the visitor is. Each splat's colour is recomputed
// for its distance d from the viewer's camera:
//
//   colour = rho * ambient * e^(-beta d)                       light from the surface, attenuated
//          + rho * strobe * beam / (d^2 + tau^2) * e^(-2 beta d) a dive light on the camera
//          + Binf(dir) * (1 - e^(-beta_b d))                    water haze in front of it
//
// so the wreck goes blue and hazy with distance and its colours come up as you swim in, as they
// did for the photographer. The background is the water colour in the view direction. Turning
// Water off (settings panel, or ?water=0) shows the drained wreck on a dark background.
//
// The shader goes in through the engine's user hook for splat colour (gsplatModifyVS on
// app.scene.gsplat.material), which works for streamed LOD scenes too. The engine runs that
// hook in its splat render shader every frame, but copies the material's parameters into that
// shader only when the material's version changes, so the runtime calls material.update()
// whenever the camera pose or the switch changes.
//
// Nothing here runs for scenes without "water" in their registry entry.

import { closeSync, existsSync, openSync, readFileSync, readSync, writeFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

// ------------------------------------------------------------------ water.json
// medium: uw_train.py's medium.json; frame: frame.mjs's frame.json (for the leveling rotation)
// options: registry "water" entry: { clarity, exposure, strobe, beam, background }
export function buildWaterJson(mediumPath, framePath, options = {}) {
  const medium = JSON.parse(readFileSync(mediumPath, 'utf8'));
  const frame = framePath ? JSON.parse(readFileSync(framePath, 'utf8')) : null;
  // World (leveled engine space) = R * F * colmap, F = diag(-1, -1, 1) (see frame.mjs).
  // Directions back to the COLMAP frame the medium was fitted in: colmap = F * R^T * world.
  const R = frame?.rotate ? matFromEulers(...frame.rotate) : [[1, 0, 0], [0, 1, 0], [0, 0, 1]];
  const toMedium = [0, 1, 2].map((r) => [0, 1, 2].map((c) => (r < 2 ? -1 : 1) * R[c][r]));
  for (const key of ['beta', 'beta_b', 'tau', 'ambient', 'binf_sh_raw', 'white_scale', 'strobe_phi0', 'beam_power', 'ambient_exposure_mean']) {
    if (medium[key] === undefined) throw new Error(`water: ${mediumPath} has no "${key}"; retrain with the current uw_train.py.`);
  }
  // The trainer fits the strobe's camera-fixed beam pattern as phi0 * cos(theta)^k, at the
  // median photo's exposure (per-photo exposure residuals are zero-mean). Ambient light reaches
  // each surface by a learned fraction; the viewer has one colour per splat, so it uses the
  // opacity-weighted mean fraction.
  const sh = medium.binf_sh_raw; // [9][3], softplus applied in the shader
  return {
    version: 1,
    beta: medium.beta,
    betaB: medium.beta_b,
    tau: medium.tau,
    ambient: medium.ambient.map((a) => a * medium.ambient_exposure_mean),
    strobe: medium.strobe_phi0 * (options.strobe ?? 1),
    beamPower: options.beam ?? medium.beam_power,
    white: medium.white_scale,
    binfSh: sh,
    toMedium,
    clarity: options.clarity ?? 1,
    exposure: options.exposure ?? 1,
    // Drained mode background (sRGB 0..1).
    background: options.background ?? [0.11, 0.12, 0.13],
    defaultOn: options.defaultOn ?? true
  };
}

function matFromEulers(ex, ey, ez) {
  const rad = (d) => (d * Math.PI) / 180;
  const s1 = Math.sin(-rad(ex)), c1 = Math.cos(-rad(ex));
  const s2 = Math.sin(-rad(ey)), c2 = Math.cos(-rad(ey));
  const s3 = Math.sin(-rad(ez)), c3 = Math.cos(-rad(ez));
  return [
    [c2 * c3, c1 * s3 + c3 * s1 * s2, s1 * s3 - c1 * c3 * s2],
    [-c2 * s3, c1 * c3 - s1 * s2 * s3, c3 * s1 + c1 * s2 * s3],
    [s2, -c2 * s1, c1 * c2]
  ];
}

// ------------------------------------------------------------------ shaders
const UNIFORMS = [
  ['uWaterOn', 'float'], ['uWaterCam', 'vec3'], ['uWaterFwd', 'vec3'],
  ['uWaterM0', 'vec3'], ['uWaterM1', 'vec3'], ['uWaterM2', 'vec3'],
  ['uWaterBeta', 'vec3'], ['uWaterBetaB', 'vec3'], ['uWaterAmb', 'vec3'],
  ['uWaterTau', 'float'], ['uWaterStrobe', 'float'], ['uWaterBeam', 'float'], ['uWaterWhite', 'float'], ['uWaterExposure', 'float'],
  ...Array.from({ length: 9 }, (_, i) => [`uWaterSH${i}`, 'vec3'])
];

const GLSL = `
${UNIFORMS.map(([n, t]) => `uniform ${t} ${n};`).join('\n')}
vec3 waterToLinear(vec3 c) { return mix(c / 12.92, pow((c + 0.055) / 1.055, vec3(2.4)), step(0.04045, c)); }
vec3 waterToSrgb(vec3 c) { c = max(c, vec3(0.0)); return mix(c * 12.92, 1.055 * pow(c, vec3(1.0 / 2.4)) - 0.055, step(0.0031308, c)); }
vec3 waterBinf(vec3 w) {
    vec3 d = vec3(dot(uWaterM0, w), dot(uWaterM1, w), dot(uWaterM2, w));
    vec3 r = 0.28209479 * uWaterSH0 - 0.48860251 * d.y * uWaterSH1 + 0.48860251 * d.z * uWaterSH2 - 0.48860251 * d.x * uWaterSH3
        + 1.09254843 * d.x * d.y * uWaterSH4 - 1.09254843 * d.y * d.z * uWaterSH5 + 0.31539157 * (2.0 * d.z * d.z - d.x * d.x - d.y * d.y) * uWaterSH6
        - 1.09254843 * d.x * d.z * uWaterSH7 + 0.54627422 * (d.x * d.x - d.y * d.y) * uWaterSH8;
    return max(r, vec3(0.0)) + log(1.0 + exp(-abs(r)));
}
void modifySplatCenter(inout vec3 center) {
}
void modifySplatRotationScale(vec3 originalCenter, vec3 modifiedCenter, inout vec4 rotation, inout vec3 scale) {
}
void modifySplatColor(vec3 center, inout vec4 color) {
    if (uWaterOn < 0.5) return;
    vec3 rel = center - uWaterCam;
    float d = length(rel);
    vec3 dir = rel / max(d, 1e-6);
    vec3 rho = waterToLinear(clamp(color.rgb, 0.0, 1.0)) / uWaterWhite;
    vec3 T = exp(-uWaterBeta * d);
    float beam = pow(max(dot(dir, uWaterFwd), 0.0), uWaterBeam);
    vec3 lit = rho * (uWaterAmb * T + (uWaterStrobe * beam / (d * d + uWaterTau * uWaterTau)) * T * T);
    vec3 haze = waterBinf(dir) * (1.0 - exp(-uWaterBetaB * d));
    color.rgb = waterToSrgb(uWaterExposure * (lit + haze));
}
`;

const wgslType = { float: 'f32', vec3: 'vec3f' };
const WGSL = `
${UNIFORMS.map(([n, t]) => `uniform ${n}: ${wgslType[t]};`).join('\n')}
fn waterToLinear(c: vec3f) -> vec3f { return select(pow((c + 0.055) / 1.055, vec3f(2.4)), c / 12.92, c <= vec3f(0.04045)); }
fn waterToSrgb(x: vec3f) -> vec3f { let c = max(x, vec3f(0.0)); return select(1.055 * pow(c, vec3f(1.0 / 2.4)) - 0.055, c * 12.92, c <= vec3f(0.0031308)); }
fn waterBinf(w: vec3f) -> vec3f {
    let d = vec3f(dot(uniform.uWaterM0, w), dot(uniform.uWaterM1, w), dot(uniform.uWaterM2, w));
    let r = 0.28209479 * uniform.uWaterSH0 - 0.48860251 * d.y * uniform.uWaterSH1 + 0.48860251 * d.z * uniform.uWaterSH2 - 0.48860251 * d.x * uniform.uWaterSH3
        + 1.09254843 * d.x * d.y * uniform.uWaterSH4 - 1.09254843 * d.y * d.z * uniform.uWaterSH5 + 0.31539157 * (2.0 * d.z * d.z - d.x * d.x - d.y * d.y) * uniform.uWaterSH6
        - 1.09254843 * d.x * d.z * uniform.uWaterSH7 + 0.54627422 * (d.x * d.x - d.y * d.y) * uniform.uWaterSH8;
    return max(r, vec3f(0.0)) + log(1.0 + exp(-abs(r)));
}
fn modifySplatCenter(center: ptr<function, vec3f>) {
}
fn modifySplatRotationScale(originalCenter: vec3f, modifiedCenter: vec3f, rotation: ptr<function, vec4f>, scale: ptr<function, vec3f>) {
}
fn modifySplatColor(center: vec3f, color: ptr<function, vec4f>) {
    if (uniform.uWaterOn < 0.5) { return; }
    let rel = center - uniform.uWaterCam;
    let d = length(rel);
    let dir = rel / max(d, 1e-6);
    let rho = waterToLinear(clamp((*color).rgb, vec3f(0.0), vec3f(1.0))) / uniform.uWaterWhite;
    let T = exp(-uniform.uWaterBeta * d);
    let beam = pow(max(dot(dir, uniform.uWaterFwd), 0.0), uniform.uWaterBeam);
    let lit = rho * (uniform.uWaterAmb * T + (uniform.uWaterStrobe * beam / (d * d + uniform.uWaterTau * uniform.uWaterTau)) * T * T);
    let haze = waterBinf(dir) * (1.0 - exp(-uniform.uWaterBetaB * d));
    *color = vec4f(waterToSrgb(uniform.uWaterExposure * (lit + haze)), (*color).a);
}
`;

// ------------------------------------------------------------------ runtime (injected into the bundle)
// Called once the scene's gsplat component and camera exist: installWater(app, cameraEntity, gsplat).
export const WATER_RUNTIME = String.raw`// ---- underwater "Water" mode (see scripts/water.mjs) ----
const WATER_GLSL = ${JSON.stringify(GLSL)};
const WATER_WGSL = ${JSON.stringify(WGSL)};
const waterState = { on: true, data: null };
const installWaterSetting = () => {
    if (typeof document === 'undefined' || document.getElementById('waterRow') || !waterState.data) {
        return;
    }
    // Viewer 1.38 builds its settings panel from sse- prefixed classes (no ids); the Quality row
    // is always shown, so the switch goes right after it, styled like the stock toggles.
    const anchor = document.querySelector('.sse-qualityRow');
    if (!anchor) {
        return;
    }
    const row = document.createElement('div');
    row.id = 'waterRow';
    row.className = 'sse-settingsRow';
    row.title = 'Show the wreck in the water, as a diver sees it, or with the lake drained away';
    row.innerHTML = '<div class="sse-waterOption">Water</div><div class="sse-toggleSwitch"><div class="sse-toggleTrack"><div class="sse-toggleThumb"></div></div></div>';
    const check = row.lastElementChild;
    const sync = () => check.classList.toggle('sse-active', waterState.on);
    row.addEventListener('click', () => {
        waterState.on = !waterState.on;
        try {
            localStorage.setItem('waterMode', String(waterState.on));
        }
        catch { /* private mode */ }
        sync();
        waterState.changed?.();
    });
    sync();
    // below the Quality slider row, which follows the Quality label row
    (document.querySelector('.sse-qualitySliderRow') ?? anchor).after(row);
};
const softplus = (x) => Math.max(x, 0) + Math.log1p(Math.exp(-Math.abs(x)));
const waterBinfAt = (w, dir) => {
    const M = w.toMedium;
    const d = [0, 1, 2].map((r) => M[r][0] * dir[0] + M[r][1] * dir[1] + M[r][2] * dir[2]);
    const [x, y, z] = d;
    const basis = [0.28209479, -0.48860251 * y, 0.48860251 * z, -0.48860251 * x, 1.09254843 * x * y, -1.09254843 * y * z,
        0.31539157 * (2 * z * z - x * x - y * y), -1.09254843 * x * z, 0.54627422 * (x * x - y * y)];
    return [0, 1, 2].map((c) => softplus(basis.reduce((s, b, i) => s + b * w.binfSh[i][c], 0)));
};
const toSrgb = (c) => (c <= 0.0031308 ? c * 12.92 : 1.055 * Math.pow(c, 1 / 2.4) - 0.055);
const installWater = (app, cameraEntity, gsplat) => {
    fetch('./water.json').then((r) => (r.ok ? r.json() : null)).then((w) => {
        if (!w) {
            return;
        }
        waterState.data = w;
        const param = new URL(location.href).searchParams.get('water');
        let stored = null;
        try {
            stored = localStorage.getItem('waterMode');
        }
        catch { /* private mode */ }
        waterState.on = param !== null ? param !== '0' : stored !== null ? stored === 'true' : w.defaultOn !== false;
        const material = gsplat.material;
        material.getShaderChunks(SHADERLANGUAGE_WGSL).set('gsplatModifyVS', WATER_WGSL);
        material.getShaderChunks(SHADERLANGUAGE_GLSL).set('gsplatModifyVS', WATER_GLSL);
        material.shaderChunksVersion = '2.23';
        material.update();
        const k = w.clarity;
        material.setParameter('uWaterBeta', w.beta.map((b) => b * k));
        material.setParameter('uWaterBetaB', w.betaB.map((b) => b * k));
        material.setParameter('uWaterAmb', w.ambient);
        material.setParameter('uWaterTau', w.tau);
        material.setParameter('uWaterStrobe', w.strobe);
        material.setParameter('uWaterBeam', w.beamPower);
        material.setParameter('uWaterWhite', w.white);
        material.setParameter('uWaterExposure', w.exposure);
        w.toMedium.forEach((row, i) => material.setParameter('uWaterM' + i, row));
        w.binfSh.forEach((c, i) => material.setParameter('uWaterSH' + i, c));
        const camera = cameraEntity.camera;
        // The engine copies this material's parameters into its splat render material only when the
        // material's version changes (material.update()); the modify chunk runs in that render
        // shader every frame. So: new camera pose or a toggle -> new parameters -> update().
        let last = '';
        waterState.changed = () => {
            last = '';
            app.renderNextFrame = true;
        };
        app.on('prerender', () => {
            const pos = cameraEntity.getPosition();
            const fwd = cameraEntity.forward;
            const key = waterState.on + ':' + pos.x + ',' + pos.y + ',' + pos.z + ':' + fwd.x + ',' + fwd.y + ',' + fwd.z;
            if (key === last) {
                return;
            }
            last = key;
            material.setParameter('uWaterOn', waterState.on ? 1 : 0);
            material.setParameter('uWaterCam', [pos.x, pos.y, pos.z]);
            material.setParameter('uWaterFwd', [fwd.x, fwd.y, fwd.z]);
            material.update();
            if (waterState.on) {
                const b = waterBinfAt(w, [fwd.x, fwd.y, fwd.z]).map((c) => Math.min(1, toSrgb(c * w.exposure)));
                camera.clearColor.set(b[0], b[1], b[2], 1);
            }
            else {
                camera.clearColor.set(w.background[0], w.background[1], w.background[2], 1);
            }
        });
        installWaterSetting();
        app.renderNextFrame = true;
    }).catch(() => { /* no water.json: an ordinary scene */ });
};
`;

// ------------------------------------------------------------------ offline bake (thumbnails, clips)
// The water shading depends only on each splat's distance and direction from the camera, so for
// one camera position it can be baked into the splat colours exactly. Offline renderers
// (splat-transform's, used for thumbnail.jpg and the wiggle clip) then show what the viewer's
// Water mode shows from the same spot.
const C0 = 0.28209479177387814;
const srgbToLinear = (c) => (c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4));
const linearToSrgb = (c) => (c <= 0.0031308 ? c * 12.92 : 1.055 * Math.pow(Math.max(c, 0), 1 / 2.4) - 0.055);

// Water colour (sRGB, 0..1) looking along a world (leveled engine space) direction.
export const waterBackground = (w, dir) => {
  const n = Math.hypot(...dir);
  return waterBinf(w, dir.map((v) => v / n)).map((c) => Math.min(1, linearToSrgb(c * w.exposure)));
};

function waterBinf(w, dir) {
  const M = w.toMedium;
  const [x, y, z] = [0, 1, 2].map((r) => M[r][0] * dir[0] + M[r][1] * dir[1] + M[r][2] * dir[2]);
  const basis = [0.28209479, -0.48860251 * y, 0.48860251 * z, -0.48860251 * x, 1.09254843 * x * y, -1.09254843 * y * z,
    0.31539157 * (2 * z * z - x * x - y * y), -1.09254843 * x * z, 0.54627422 * (x * x - y * y)];
  const softplus = (v) => Math.max(v, 0) + Math.log1p(Math.exp(-Math.abs(v)));
  return [0, 1, 2].map((c) => softplus(basis.reduce((s, b, i) => s + b * w.binfSh[i][c], 0)));
}

// Rewrites f_dc of a binary little-endian float PLY (PLY space: engine = (-x, -y, z)) with the
// water shading seen from camera { position, target } (engine space).
export function bakeWater(plyIn, plyOut, w, camera) {
  const buf = readFileSync(plyIn);
  const headerEnd = buf.indexOf('end_header\n') + 'end_header\n'.length;
  const header = buf.subarray(0, headerEnd).toString('latin1');
  if (!header.includes('format binary_little_endian')) throw new Error(`${plyIn}: only binary little-endian PLY is supported`);
  const count = Number(/element vertex (\d+)/.exec(header)[1]);
  const props = [...header.matchAll(/property (\w+) (\w+)/g)].map((m) => ({ type: m[1], name: m[2] }));
  if (props.some((p) => p.type !== 'float')) throw new Error(`${plyIn}: expected float properties only`);
  const at = (name) => { const i = props.findIndex((p) => p.name === name); if (i < 0) throw new Error(`${plyIn}: no ${name}`); return i; };
  const [ix, iy, iz, r0, g0, b0] = ['x', 'y', 'z', 'f_dc_0', 'f_dc_1', 'f_dc_2'].map(at);
  const stride = props.length;
  // The header length is arbitrary, so copy the body into its own (4-byte aligned) buffer.
  const data = new Float32Array(buf.buffer.slice(buf.byteOffset + headerEnd, buf.byteOffset + headerEnd + count * stride * 4));
  const cam = camera.position;
  const t = camera.target;
  const fl = Math.hypot(t[0] - cam[0], t[1] - cam[1], t[2] - cam[2]);
  const fwd = [0, 1, 2].map((i) => (t[i] - cam[i]) / fl);
  const k = w.clarity;
  const beta = w.beta.map((b) => b * k);
  const betaB = w.betaB.map((b) => b * k);
  for (let s = 0; s < count; s++) {
    const o = s * stride;
    const p = [-data[o + ix], -data[o + iy], data[o + iz]];
    const rel = [p[0] - cam[0], p[1] - cam[1], p[2] - cam[2]];
    const d = Math.max(Math.hypot(...rel), 1e-6);
    const dir = rel.map((v) => v / d);
    const beam = Math.pow(Math.max(dir[0] * fwd[0] + dir[1] * fwd[1] + dir[2] * fwd[2], 0), w.beamPower);
    const strobe = (w.strobe * beam) / (d * d + w.tau * w.tau);
    const binf = waterBinf(w, dir);
    for (const [c, i] of [[0, r0], [1, g0], [2, b0]]) {
      const srgb = Math.min(1, Math.max(0, 0.5 + C0 * data[o + i]));
      const rho = srgbToLinear(srgb) / w.white;
      const T = Math.exp(-beta[c] * d);
      const lin = w.exposure * (rho * (w.ambient[c] * T + strobe * T * T) + binf[c] * (1 - Math.exp(-betaB[c] * d)));
      data[o + i] = (Math.min(1, linearToSrgb(lin)) - 0.5) / C0;
    }
  }
  writeFileSync(plyOut, Buffer.concat([buf.subarray(0, headerEnd), Buffer.from(data.buffer)]));
}

// CLI:
//   node scripts/water.mjs thumbnail <scene> [--medium <medium.json>] [--clarity k] [--exposure e]
// renders <scene>/thumbnail.jpg in Water mode from the opening camera (after frame.mjs pass 2,
// which renders a drained one).
if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [cmd, sceneArg, ...rest] = process.argv.slice(2);
  const opts = {};
  for (let i = 0; i < rest.length; i += 2) opts[rest[i].replace(/^--/, '')] = rest[i + 1];
  if (cmd !== 'thumbnail' || !sceneArg) {
    console.error('Usage: node scripts/water.mjs thumbnail <scene> [--medium <medium.json>] [--clarity k] [--exposure e]');
    process.exit(2);
  }
  const scene = resolve(sceneArg);
  const framePath = join(scene, 'frame', 'frame.json');
  const frame = JSON.parse(readFileSync(framePath, 'utf8'));
  const options = {};
  for (const key of ['clarity', 'exposure', 'strobe', 'beam']) if (opts[key] !== undefined) options[key] = Number(opts[key]);
  const w = buildWaterJson(resolve(opts.medium ?? join(scene, 'uw', 'medium.json')), framePath, options);
  const camera = frame.chosen?.camera;
  if (!camera) throw new Error('frame.json has no chosen camera; run frame.mjs pass 2 first.');
  const publish = join(scene, 'frame', 'publish.ply');
  if (!existsSync(publish)) throw new Error(`Missing ${publish}; run frame.mjs pass 2 first.`);
  const baked = join(scene, 'frame', 'publish_water.ply');
  bakeWater(publish, baked, w, camera);
  const fwd = [0, 1, 2].map((i) => camera.target[i] - camera.position[i]);
  const background = [...waterBackground(w, fwd), 1].join(',');
  const { renderThumbnail } = await import('./thumbnail.mjs');
  frame.thumbnail = { ...renderThumbnail(scene, frame, { source: baked, background }), water: true };
  writeFileSync(framePath, `${JSON.stringify(frame, null, 2)}\n`);
  console.log(`Water thumbnail: ${frame.thumbnail.path} (baked ${baked}, background ${background})`);
}
