"""Title-screen panorama: a physically based deep-space cube map.

Scene (everything is procedural and original):
  * a Schwarzschild black hole with a thin, turbulent accretion disk, faint
    polar jets and a photon ring; every pixel of every face is a light ray
    traced through the black hole's curved space, so the sky behind it is
    gravitationally lensed (Einstein ring, the disk's far side bent over and
    under the shadow) and the disk shows Doppler beaming and gravitational
    redshift (approaching side brighter and bluer)
  * a supernova: a blinding point with diffraction spikes, the bright
    equatorial ring and two faint outer rings of an SN 1987A-like explosion,
    inside an older filamentary remnant shell and a faint light echo
  * the Milky Way with star clouds, a bulge, dust lanes that redden the light
    behind them and pink hydrogen clouds; a large star-forming nebula with
    dust pillars and a young blue cluster; a barred spiral galaxy; a scatter of
    tiny distant galaxies; about 60 000 stars with black-body colours

Rendering is in linear HDR: an unlensed environment cube is rendered first
(background at infinity), then each final face traces its rays past the black
hole and samples that cube where they end up, adding what they picked up on
the way (disk, jets). Bloom from the disk, an ACES tone curve and sRGB
encoding finish it.

The scene is defined on the sphere of view directions, so the six faces join
without seams. Face/axis mapping follows the game's cube map loader
(+X=_1, -X=_3, +Y=_5, -Y=_4, +Z=_0, -Z=_2) and its rotationX(pi) model view,
which makes panorama_4 the sky and panorama_5 the floor. In world space +Y is
up and panorama_0 looks along -Z, with +X to its right.

Usage: python3 tools/art/panorama.py <out_dir> [size]     (size 1024 by default)
"""
import os
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from aero_common import fbm3, value_noise3, smoothstep, normalize  # noqa: E402

# suffix -> axis in cube-map (model) space
FACES = {0: "+Z", 1: "+X", 2: "-Z", 3: "-X", 4: "-Y", 5: "+Y"}
SUPERSAMPLE = 2


# ------------------------------------------------------------- cube maths --
def face_dirs(face, size):
    """Model-space direction for every pixel of a cube face (standard GL layout)."""
    v, u = np.mgrid[0:size, 0:size]
    a = (u + 0.5) / size * 2.0 - 1.0
    b = (v + 0.5) / size * 2.0 - 1.0
    one = np.ones_like(a)
    if face == "+X":
        d = (one, -b, -a)
    elif face == "-X":
        d = (-one, -b, a)
    elif face == "+Y":
        d = (a, one, b)
    elif face == "-Y":
        d = (a, -one, -b)
    elif face == "+Z":
        d = (a, -b, one)
    else:
        d = (-a, -b, -one)
    return normalize(np.stack(d, axis=-1))


def project(face, dm, size):
    """Model-space directions (n, 3) -> (column, row, facing) on a cube face."""
    x, y, z = dm[:, 0], dm[:, 1], dm[:, 2]
    with np.errstate(divide="ignore", invalid="ignore"):
        if face == "+X":
            m, a, b = x, -z / x, -y / x
        elif face == "-X":
            m, a, b = -x, z / -x, -y / -x
        elif face == "+Y":
            m, a, b = y, x / y, z / y
        elif face == "-Y":
            m, a, b = -y, x / -y, -z / -y
        elif face == "+Z":
            m, a, b = z, x / z, -y / z
        else:
            m, a, b = -z, -x / -z, -y / -z
    return (a + 1.0) * 0.5 * size - 0.5, (b + 1.0) * 0.5 * size - 0.5, m


def model_to_world(d):
    return d * np.array([1.0, -1.0, -1.0])


def world_to_model(d):
    return d * np.array([1.0, -1.0, -1.0])


def major_face(dm):
    """Index into FACES order for each model-space direction."""
    ax = np.abs(dm)
    k = np.argmax(ax, axis=-1)
    s = np.take_along_axis(dm, k[..., None], axis=-1)[..., 0] > 0
    lut = {(0, True): 1, (0, False): 3, (1, True): 5, (1, False): 4, (2, True): 0, (2, False): 2}
    out = np.zeros(k.shape, dtype=np.int64)
    for (axis, pos), suffix in lut.items():
        out[(k == axis) & (s == pos)] = suffix
    return out


def sample_cube(env, dw):
    """Bilinear lookup of world directions (n, 3) in an environment cube {suffix: (s, s, 3)}."""
    size = env[0].shape[0]
    dm = world_to_model(dw)
    which = major_face(dm)
    out = np.zeros((len(dw), 3), dtype=np.float32)
    for suffix, face in FACES.items():
        sel = np.nonzero(which == suffix)[0]
        if not len(sel):
            continue
        px, py, _ = project(face, dm[sel], size)
        px = np.clip(px, 0.0, size - 1.0)
        py = np.clip(py, 0.0, size - 1.0)
        x0 = np.minimum(np.floor(px).astype(np.int64), size - 2)
        y0 = np.minimum(np.floor(py).astype(np.int64), size - 2)
        fx = (px - x0)[:, None]
        fy = (py - y0)[:, None]
        img = env[suffix]
        out[sel] = ((img[y0, x0] * (1 - fx) + img[y0, x0 + 1] * fx) * (1 - fy)
                    + (img[y0 + 1, x0] * (1 - fx) + img[y0 + 1, x0 + 1] * fx) * fy)
    return out


def tangent_basis(center):
    """Orthonormal (east, north) basis for the tangent plane at a world direction."""
    up = np.array([0.0, 1.0, 0.0]) if abs(center[1]) < 0.95 else np.array([1.0, 0.0, 0.0])
    east = normalize(np.cross(up, center))
    north = np.cross(center, east)
    return east, north


def gnomonic(dw, center):
    """World directions -> tangent-plane coordinates (radians, near the centre) and facing."""
    east, north = tangent_basis(center)
    c = dw @ center
    with np.errstate(divide="ignore", invalid="ignore"):
        x = (dw @ east) / c
        y = (dw @ north) / c
    return x, y, c


def ridged(v):
    return 1.0 - np.abs(2.0 * v - 1.0)


# --------------------------------------------------------------- colours --
def blackbody(temp):
    """Linear-light RGB of a black body at temp kelvin (n,), normalised to luminance ~1."""
    t = np.clip(np.asarray(temp, dtype=np.float64), 1000.0, 40000.0) / 100.0
    r = np.where(t <= 66, 255.0, 329.698727446 * np.power(np.maximum(t - 60, 1e-6), -0.1332047592))
    g = np.where(t <= 66, 99.4708025861 * np.log(t) - 161.1195681661,
                 288.1221695283 * np.power(np.maximum(t - 60, 1e-6), -0.0755148492))
    b = np.where(t >= 66, 255.0, np.where(t <= 19, 0.0, 138.5177312231 * np.log(np.maximum(t - 10, 1e-6)) - 305.0447927307))
    c = np.clip(np.stack([r, g, b], axis=-1), 0.0, 255.0) / 255.0
    c = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)        # sRGB -> linear
    lum = c @ np.array([0.2126, 0.7152, 0.0722])
    return c / np.maximum(lum, 1e-4)[..., None]


def col(*c):
    return np.array(c, dtype=np.float64)


# ------------------------------------------------------------------ scene --
# Black hole (units of the Schwarzschild radius rs = 1, so M = 0.5)
BH_DIR = normalize(np.array([0.10, 0.07, -1.0]))     # in front, a little right of centre and up
BH_DIST = 24.0
CAMERA = -BH_DIST * BH_DIR                            # camera position relative to the hole
DISK_IN, DISK_OUT = 3.0, 17.0                         # ISCO .. outer edge
DISK_ELEV = np.radians(8.5)                           # camera height above the disk plane
DISK_ROLL = np.radians(-11.0)                         # tilt of the disk across the view
DISK_TEMP = 5200.0                                    # hottest emitted temperature (K)
SPIN = 1.0                                            # +1: the left side comes towards the camera


def _disk_frame():
    toward_cam = -BH_DIR
    up = normalize(np.array([0.0, 1.0, 0.0]) - BH_DIR * BH_DIR[1])
    # roll the "up" axis around the line of sight
    side = np.cross(BH_DIR, up)
    up = up * np.cos(DISK_ROLL) + side * np.sin(DISK_ROLL)
    normal = normalize(up * np.cos(DISK_ELEV) + toward_cam * np.sin(DISK_ELEV))
    e1 = normalize(np.cross(normal, toward_cam))
    e2 = np.cross(normal, e1)
    return normal, e1, e2


DISK_N, DISK_E1, DISK_E2 = _disk_frame()

# Milky Way: its plane passes behind the black hole, so the hole lenses it
NEB_DIR = normalize(np.array([-1.0, 0.18, 0.22]))     # star-forming nebula, left
BAND_N = normalize(np.cross(BH_DIR, NEB_DIR))
GAL_CENTER = normalize(BH_DIR * 0.45 + NEB_DIR)       # bulge between them
SN_DIR = normalize(np.array([-0.22, 0.16, 1.0]))      # supernova, behind
GALAXY_DIR = normalize(np.array([1.0, 0.30, 0.12]))   # spiral galaxy, right
SKY_FLOOR = col(0.0009, 0.0011, 0.0019)               # faint airglow-free sky


# ------------------------------------------------------- environment cube --
def milky_way(dw):
    lat = dw @ BAND_N
    warp = np.stack([fbm3(dw * 1.7 + 3.1, 4, 11), fbm3(dw * 1.7 + 9.7, 4, 13), fbm3(dw * 1.7 + 5.3, 4, 17)], -1) - 0.5
    p = dw + warp * 0.32
    width = 0.10 + 0.06 * fbm3(p * 2.2, 3, 19)
    ang = np.arccos(np.clip(dw @ GAL_CENTER, -1, 1))
    disk = np.exp(-(lat / width) ** 2)
    bulge = (np.exp(-(ang / 0.22) ** 2) + 0.35 * np.exp(-(ang / 0.55) ** 2)) * np.exp(-(lat / 0.20) ** 2)
    clouds = fbm3(p * 5.5, 7, 23)
    sc = 0.30 + 1.6 * smoothstep(0.38, 0.82, clouds)
    grain = 0.82 + 0.36 * value_noise3(dw * 420.0, 29)
    light = (disk * sc * 0.085 + bulge * 0.16 * (0.7 + 0.6 * clouds)) * grain
    tint = np.clip(bulge * 2.0, 0, 1)[..., None]
    rgb = light[..., None] * (col(0.80, 0.87, 1.0) * (1 - tint) + col(1.0, 0.82, 0.60) * tint)

    # hydrogen clouds (pink) and a few teal oxygen knots, along the plane
    h = smoothstep(0.60, 0.86, fbm3(p * 4.2 + 40.0, 6, 31)) * np.exp(-(lat / 0.16) ** 2)
    o = smoothstep(0.70, 0.90, fbm3(p * 6.0 + 70.0, 5, 37)) * np.exp(-(lat / 0.10) ** 2)
    rgb = rgb + h[..., None] * col(1.0, 0.18, 0.26) * 0.09 + o[..., None] * col(0.20, 0.75, 0.80) * 0.035

    # dust: filaments plus the great rift down the middle; it reddens what is behind it
    dust = ridged(fbm3(p * 7.5 + 13.0, 6, 41)) ** 4
    rift = np.exp(-((lat - 0.008) / 0.03) ** 2) * smoothstep(0.38, 0.70, fbm3(p * 2.6 + 7.0, 5, 43))
    tau = (2.6 * dust * np.exp(-(lat / (width * 0.8)) ** 2) + 2.2 * rift
           + 0.9 * smoothstep(0.52, 0.80, fbm3(p * 3.1 - 4.0, 5, 47)) * np.exp(-(lat / 0.22) ** 2))
    rgb = rgb * np.exp(-tau[..., None] * col(0.72, 1.0, 1.42))
    return rgb, tau


PILLARS = (  # angle (towards the base), tip distance, base width, length
    (-1.62, 0.060, 0.075, 0.32),
    (-2.25, 0.125, 0.038, 0.22),
    (-0.98, 0.160, 0.024, 0.16),
)


def nebula(dw):
    """Large star-forming nebula with dust pillars pointing at its young cluster."""
    x, y, c = gnomonic(dw, NEB_DIR)
    rho = np.sqrt(x * x + y * y)
    warp = np.stack([fbm3(dw * 6.0 + 1.0, 4, 51), fbm3(dw * 6.0 + 2.0, 4, 53), fbm3(dw * 6.0 + 3.0, 4, 57)], -1) - 0.5
    p = dw + warp * 0.10
    shape = 0.27 * (0.45 + 1.1 * fbm3(p * 3.0 + 20.0, 4, 59))
    env = np.exp(-(rho / shape) ** 2) * (1.0 - smoothstep(0.30, 0.55, rho)) * (c > 0)
    gas = fbm3(p * 9.0, 7, 61)
    fil = ridged(fbm3(p * 18.0 + 5.0, 6, 67)) ** 3
    wisps = ridged(fbm3(p * 40.0 + 2.0, 5, 69)) ** 6
    ha = (smoothstep(0.30, 0.88, gas) ** 1.4 * 0.85 + fil * 0.55 + wisps * 0.35) * env
    core = np.exp(-(rho / 0.10) ** 2)
    cavity = 1.0 - 0.55 * np.exp(-(rho / 0.05) ** 2)          # blown out by the cluster's winds
    oiii = smoothstep(0.35, 0.80, gas) * core
    rgb = (ha * cavity)[..., None] * col(1.0, 0.22, 0.30) * 0.40 + (oiii * cavity)[..., None] * col(0.25, 0.85, 0.95) * 0.26
    rgb = rgb + (smoothstep(0.5, 0.9, gas) * core * 0.10)[..., None] * col(1.0, 0.85, 0.75)
    rgb = rgb + (np.exp(-(rho / 0.035) ** 2) * 0.10)[..., None] * col(0.70, 0.82, 1.0)   # starlight haze

    # a dark dust bank below the cluster, with pillars rising out of it towards the stars
    texture = fbm3(p * 55.0 + 3.0, 6, 71)
    big_edge = fbm3(p * 16.0 + 8.0, 5, 72) - 0.5
    bank_edge = -0.20 + 0.08 * (fbm3(p * 7.0 + 1.0, 4, 73) - 0.5)
    bank = smoothstep(bank_edge, bank_edge - 0.07, y) * np.exp(-(rho / (shape * 1.1)) ** 4)
    dens = bank * 0.9
    lit = np.zeros_like(rho)
    for ang, tip, width, length in PILLARS:
        ux, uy = np.cos(ang), np.sin(ang)
        along = x * ux + y * uy - tip                         # 0 at the tip, growing towards the base
        perp = -x * uy + y * ux
        s_ = np.clip(along / length, 0.0, 1.0)
        w = width * (0.40 + 0.45 * s_ + 0.9 * s_ * s_) * (1.0 + 1.4 * big_edge + 0.45 * (texture - 0.5))
        cap = np.sqrt(perp * perp + np.minimum(along, 0.0) ** 2 * 1.6)     # rounded, lumpy tip
        d = cap / np.maximum(w, 1e-4)
        dp = (1.0 - smoothstep(0.35, 1.0, d)) * (1.0 - smoothstep(length, length * 1.6, along)) * np.exp(-(rho / (shape * 1.1)) ** 4)
        dens = np.maximum(dens, dp * (0.65 + 0.35 * s_))
        # the tip and the edges facing the cluster are lit (ionisation fronts)
        lit = lit + (smoothstep(0.45, 0.95, d) - smoothstep(0.95, 1.25, d)) * np.exp(-np.maximum(along, 0.0) / 0.03) \
            * (along > -0.02)
    dens = dens * (0.55 + 0.9 * texture)
    tau = dens * 3.2 * (c > 0)
    rgb = rgb * np.exp(-tau[..., None] * col(0.85, 1.0, 1.25))
    glow_rim = lit * (0.6 + 0.8 * texture)
    rgb = rgb + (glow_rim * (c > 0))[..., None] * col(1.0, 0.58, 0.40) * 0.10
    rgb = rgb + (smoothstep(0.3, 0.7, dens) * (1 - smoothstep(0.7, 1.0, dens)) * texture * env * 0.04)[..., None] \
        * col(0.9, 0.5, 0.35)                                 # reflected light on the dust
    return rgb, tau


def supernova_remnant(dw):
    x, y, c = gnomonic(dw, SN_DIR)
    rho = np.sqrt(x * x + y * y)
    theta = np.arctan2(y, x)
    ring_dir = np.stack([np.cos(theta), np.sin(theta), np.zeros_like(theta)], -1)
    shell_r = 0.17 * (1.0 + 0.16 * (fbm3(ring_dir * 2.2 + 3.0, 4, 81) - 0.5))
    u = rho / shell_r
    warp = np.stack([fbm3(dw * 22.0 + 1.0, 3, 83), fbm3(dw * 22.0 + 2.0, 3, 87), fbm3(dw * 22.0 + 3.0, 3, 89)], -1) - 0.5
    p = dw + warp * 0.012
    fil = ridged(fbm3(p * 55.0, 6, 91)) ** 9
    fil2 = ridged(fbm3(p * 90.0 + 4.0, 5, 92)) ** 10
    broken = smoothstep(0.42, 0.70, fbm3(p * 14.0, 4, 93))
    shell = np.exp(-((u - 1.0) / 0.07) ** 2)
    blast = shell * (0.15 + 1.8 * fil + 1.2 * fil2) * broken           # blue shock front
    ejecta = (fil * 1.4 + fil2) * smoothstep(0.35, 0.95, u) * (1 - smoothstep(0.95, 1.08, u)) * \
        smoothstep(0.45, 0.75, fbm3(p * 24.0 + 9.0, 4, 95))           # red / orange ejecta knots
    oxy = fil2 * smoothstep(0.2, 0.8, u) * (u < 1.0) * smoothstep(0.55, 0.8, fbm3(p * 30.0, 3, 97))
    rgb = (blast[..., None] * col(0.35, 0.70, 1.0) * 0.20
           + ejecta[..., None] * col(1.0, 0.30, 0.12) * 0.22
           + oxy[..., None] * col(0.30, 1.0, 0.75) * 0.10
           + (np.clip(1 - u * u, 0, 1) ** 2 * 0.006)[..., None] * col(0.6, 0.7, 1.0))

    # SN 1987A-style rings around the explosion: a beaded equatorial ring, two faint outer rings
    def ellipse(cx, cy, a, b, ang):
        ca, sa = np.cos(ang), np.sin(ang)
        xr = (x - cx) * ca + (y - cy) * sa
        yr = -(x - cx) * sa + (y - cy) * ca
        return np.sqrt((xr / a) ** 2 + (yr / b) ** 2), np.arctan2(yr / b, xr / a)
    rr, th = ellipse(0.0, 0.0, 0.026, 0.017, 0.5)
    beads = 0.25 + 1.4 * np.maximum(0, np.cos(th * 11.0 + 0.7)) ** 10 + 0.5 * np.maximum(0, np.cos(th * 7.0)) ** 6
    ring = np.exp(-((rr - 1.0) / 0.06) ** 2) * beads
    o1, _ = ellipse(0.016, 0.030, 0.050, 0.031, 0.5)
    o2, _ = ellipse(-0.016, -0.030, 0.050, 0.031, 0.5)
    outer = np.exp(-((o1 - 1.0) / 0.035) ** 2) + np.exp(-((o2 - 1.0) / 0.035) ** 2)
    echo = np.exp(-((rho - 0.26) / 0.02) ** 2) * smoothstep(0.45, 0.8, fbm3(p * 12.0, 4, 99))
    rgb = (rgb + ring[..., None] * col(1.0, 0.78, 0.55) * 0.55 + outer[..., None] * col(1.0, 0.36, 0.48) * 0.10
           + echo[..., None] * col(0.85, 0.80, 1.0) * 0.02)
    # the explosion itself: core, halo and six-point diffraction spikes
    glow = (400.0 * np.exp(-(rho / 0.0012) ** 2) + 4.0 * np.exp(-rho / 0.004) + 0.45 * np.exp(-rho / 0.02)
            + 0.08 * np.exp(-rho / 0.07) + 0.015 * np.exp(-rho / 0.25))
    spikes = 0.0
    for k in range(6):
        a = np.pi / 2 + k * np.pi / 3
        along = x * np.cos(a) + y * np.sin(a)
        perp = -x * np.sin(a) + y * np.cos(a)
        spikes = spikes + (along > 0) * np.exp(-np.abs(perp) / 0.0006) * (np.exp(-along / 0.05) * 2.0 + np.exp(-along / 0.2) * 0.2)
    spikes = spikes + np.exp(-np.abs(x) / 0.0004) * np.exp(-np.abs(y) / 0.04) * 0.8     # thin vertical strut
    rgb = rgb + (glow + spikes)[..., None] * col(0.82, 0.90, 1.0)
    return rgb * (c > 0)[..., None]


def spiral_galaxy(dw, center=GALAXY_DIR, radius=0.17, incl=1.08, pa=0.55, seed=0, bright=1.0):
    x, y, c = gnomonic(dw, center)
    ca, sa = np.cos(pa), np.sin(pa)
    xr = x * ca + y * sa
    yr = (-x * sa + y * ca) / np.cos(incl)
    r = np.sqrt(xr * xr + yr * yr) / radius
    phi = np.arctan2(yr, xr)
    pitch = np.tan(np.radians(15.0))
    wind = np.log(r + 0.04) / pitch
    arm = 0.5 + 0.5 * np.cos(2.0 * (phi - wind))
    arm = arm ** 3
    q = np.stack([xr / radius * 9.0, yr / radius * 9.0, np.full_like(xr, seed * 7.0)], -1)
    clump = fbm3(q, 5, 101 + seed)
    bar = np.exp(-((xr / radius) / 0.22) ** 2 - ((yr / radius) / 0.07) ** 2)
    disk = np.exp(-r / 0.30) * (0.18 + 1.1 * arm * (0.5 + clump)) * (1 - smoothstep(1.1, 1.6, r))
    bulge = np.exp(-(r / 0.07) ** 1.2) * 2.2 + bar * 0.6
    hii = smoothstep(0.66, 0.85, clump) * arm * np.exp(-r / 0.5) * 0.8
    lane = 0.5 + 0.5 * np.cos(2.0 * (phi - wind) + 0.75)
    tau = (lane ** 6) * np.exp(-r / 0.5) * 1.6 * (yr > 0) * smoothstep(0.08, 0.2, r)
    rgb = (disk[..., None] * col(0.72, 0.82, 1.0) + bulge[..., None] * col(1.0, 0.84, 0.62)
           + hii[..., None] * col(1.0, 0.36, 0.55))
    rgb = rgb * np.exp(-tau[..., None] * col(0.7, 1.0, 1.4))
    return rgb * (0.15 * bright) * (c > 0)[..., None]


def tiny_galaxies(rng, count=70):
    """Faint distant galaxies: (dir, size, axis ratio, angle, kind, brightness)."""
    dirs = normalize(rng.normal(size=(count, 3)))
    keep = np.abs(dirs @ BAND_N) > 0.18          # not through the Milky Way's dust
    return [(d, rng.uniform(0.0015, 0.006), rng.uniform(0.3, 1.0), rng.uniform(0, np.pi), rng.random(), rng.uniform(0.3, 1.0))
            for d in dirs[keep]]


def tiny_galaxy(dw, g):
    d, size, q, ang, kind, b = g
    x, y, c = gnomonic(dw, d)
    xr = x * np.cos(ang) + y * np.sin(ang)
    yr = (-x * np.sin(ang) + y * np.cos(ang)) / q
    r = np.sqrt(xr * xr + yr * yr) / size
    if kind < 0.45:      # elliptical: warm, smooth
        return (np.exp(-(r / 0.35) ** 0.8) * 0.05 * b)[..., None] * col(1.0, 0.85, 0.65) * (c > 0)[..., None]
    phi = np.arctan2(yr, xr)
    arm = (0.5 + 0.5 * np.cos(2 * (phi - np.log(r + 0.05) / 0.3))) ** 2
    lum = np.exp(-r / 0.3) * (0.3 + arm) * 0.03 * b + np.exp(-(r / 0.08) ** 2) * 0.05 * b
    return lum[..., None] * col(0.85, 0.88, 1.0) * (c > 0)[..., None]


def make_stars(seed=7, count=62000):
    rng = np.random.default_rng(seed)
    dirs = normalize(rng.normal(size=(count * 3, 3)))
    lat = np.abs(dirs @ BAND_N)
    keep = rng.random(len(dirs)) < (0.22 + 0.78 * np.exp(-(lat / 0.22) ** 2))
    dirs = dirs[keep][:count]
    n = len(dirs)
    flux = 0.006 * rng.random(n) ** (-1.0 / 1.25)                 # many faint, a few very bright
    flux = np.minimum(flux, 9.0)
    # mostly cool stars, some hot blue ones
    temp = np.where(rng.random(n) < 0.78, rng.uniform(3000, 6500, n), rng.uniform(7000, 26000, n))
    # a young, blue cluster in the nebula
    cl = 380
    cx, cy = tangent_basis(NEB_DIR)
    off = rng.normal(size=(cl, 2)) * 0.022
    cdirs = normalize(NEB_DIR[None] + off[:, :1] * cx[None] + off[:, 1:] * cy[None])
    dirs = np.concatenate([dirs, cdirs])
    flux = np.concatenate([flux, 0.02 * rng.random(cl) ** (-1 / 1.1)])
    temp = np.concatenate([temp, rng.uniform(12000, 30000, cl)])
    # the dust of the Milky Way and the nebula dims and reddens the stars behind it
    _, tau = milky_way(dirs)
    _, tau_n = nebula(dirs)
    ext = np.exp(-(0.8 * (tau + tau_n))[:, None] * col(0.72, 1.0, 1.42))
    colour = blackbody(temp) * ext
    return dirs, flux, colour


def splat_stars(img, face, size, stars):
    """Add stars to an environment face (HDR), with a PSF; the brightest get spikes."""
    dirs, flux, colour = stars
    dm = world_to_model(dirs)
    px, py, m = project(face, dm, size)
    scale = size / 2048.0
    ok = (m > 0.3) & (px > -40) & (px < size + 40) & (py > -40) & (py < size + 40)
    px, py, flux, colour = px[ok], py[ok], flux[ok], colour[ok]
    faint = flux < 0.08
    # faint stars: bilinear point deposit (subpixel, resolved by the final downsample)
    fx, fy, ff, fc = px[faint], py[faint], flux[faint], colour[faint]
    x0, y0 = np.floor(fx).astype(np.int64), np.floor(fy).astype(np.int64)
    tx, ty = fx - x0, fy - y0
    for dx, dy, w in ((0, 0, (1 - tx) * (1 - ty)), (1, 0, tx * (1 - ty)), (0, 1, (1 - tx) * ty), (1, 1, tx * ty)):
        xx, yy = x0 + dx, y0 + dy
        inside = (xx >= 0) & (xx < size) & (yy >= 0) & (yy < size)
        np.add.at(img, (yy[inside], xx[inside]), (fc[inside] * (ff[inside] * w[inside])[:, None] * 1.6).astype(img.dtype))
    # bright stars: gaussian core + halo (+ spikes)
    for x, y, f, c in zip(px[~faint], py[~faint], flux[~faint], colour[~faint]):
        sigma = (0.75 + 0.35 * min(f, 3.0)) * scale * 2
        reach = int(np.ceil(sigma * 4 + (40 * scale * min(f, 9.0) ** 0.5 if f > 3.0 else 6 * scale)))
        xa, xb = max(int(x) - reach, 0), min(int(x) + reach + 1, size)
        ya, yb = max(int(y) - reach, 0), min(int(y) + reach + 1, size)
        if xa >= xb or ya >= yb:
            continue
        yy, xx = np.mgrid[ya:yb, xa:xb]
        ddx, ddy = xx - x, yy - y
        r2 = ddx * ddx + ddy * ddy
        k = np.exp(-r2 / (2 * sigma * sigma)) / (2 * np.pi * sigma * sigma) * f * 9.0
        k = k + f * 0.012 * np.exp(-np.sqrt(r2) / (3.5 * scale * 2))
        if f > 3.0:
            sp = 0.0
            for j in range(6):
                a = np.pi / 2 + j * np.pi / 3
                along = ddx * np.cos(a) + ddy * np.sin(a)
                perp = -ddx * np.sin(a) + ddy * np.cos(a)
                sp = sp + (along > 0) * np.exp(-np.abs(perp) / (0.7 * scale * 2)) * np.exp(-along / (9 * scale * 2 * min(f, 9) ** 0.5))
            k = k + sp * 0.02 * f
        img[ya:yb, xa:xb] += (k[..., None] * c[None, None]).astype(img.dtype)


def env_face(args):
    """One face of the unlensed environment cube, written to path."""
    suffix, size, path, stars, galaxies = args
    face = FACES[suffix]
    dw = model_to_world(face_dirs(face, size))
    rgb, _ = milky_way(dw)
    rgb = rgb + SKY_FLOOR
    # objects are only evaluated where they can show
    sel = (dw @ NEB_DIR) > np.cos(0.62)
    if sel.any():
        add, tau = nebula(dw[sel])
        rgb[sel] = rgb[sel] * np.exp(-tau[:, None] * col(0.85, 1.0, 1.25)) + add
    for fn, center, reach in ((supernova_remnant, SN_DIR, 0.60), (spiral_galaxy, GALAXY_DIR, 0.36)):
        sel = (dw @ center) > np.cos(reach)
        if sel.any():
            rgb[sel] += fn(dw[sel])
    # a small companion galaxy near the big one
    comp = normalize(GALAXY_DIR + np.array([0.0, -0.17, 0.22]))
    sel = (dw @ comp) > np.cos(0.08)
    if sel.any():
        rgb[sel] += spiral_galaxy(dw[sel], comp, 0.03, 0.5, 2.2, seed=3, bright=0.4)
    for g in galaxies:
        sel = (dw @ g[0]) > np.cos(g[1] * 4)
        if sel.any():
            rgb[sel] += tiny_galaxy(dw[sel], g)
    img = rgb.astype(np.float32)
    splat_stars(img, face, size, stars)
    np.save(path, img)
    return path


# --------------------------------------------------------- the black hole --
def disk_texture(pc):
    """Turbulent streaks in the disk: pc (n, 3) crossing points in the hole's frame."""
    a = pc @ DISK_E1
    b = pc @ DISK_E2
    r = np.sqrt(a * a + b * b)
    phi = np.arctan2(b, a) - SPIN * 2.2 * np.log(r)           # sheared into spirals
    q = np.stack([np.cos(phi) * 2.6, np.sin(phi) * 2.6, np.log(r) * 16.0], -1)
    n = fbm3(q, 6, 131)
    streak = fbm3(q * np.array([3.0, 3.0, 1.4]) + 11.0, 4, 137)
    return np.clip(0.25 + 1.5 * (n - 0.5) + 0.6 * (streak - 0.5) + 0.5, 0.0, 1.6), r


def disk_flux(r):
    """Thin-disk emission profile (Novikov-Thorne shape), peak 1."""
    f = (DISK_IN / r) ** 3 * np.clip(1.0 - np.sqrt(DISK_IN / r), 0, None)
    rp = DISK_IN * 49.0 / 36.0
    fmax = (DISK_IN / rp) ** 3 * (1.0 - np.sqrt(DISK_IN / rp))
    return f / fmax


def trace(dw, max_steps=3000):
    """Trace rays from the camera past the hole.

    Returns (final directions, emission picked up, transmittance, disk-only
    emission for bloom). Captured rays end with transmittance 0.
    """
    n = len(dw)
    x = np.repeat(CAMERA[None], n, axis=0)
    v = dw.copy()
    h2 = np.sum(np.cross(x, v) ** 2, axis=-1)
    lz = (np.cross(CAMERA[None], dw) @ DISK_N)                 # conserved L_z / E of the traced ray
    emis = np.zeros((n, 3))
    disk_emis = np.zeros((n, 3))
    trans = np.ones(n)
    out_dir = dw.copy()
    alive = np.arange(n)

    def acc(p, hh):
        r2 = np.sum(p * p, axis=-1)
        return -1.5 * hh[:, None] * p / (r2 * r2 * np.sqrt(r2))[:, None]

    jet_col = col(0.55, 0.70, 1.0)
    for _ in range(max_steps):
        if not len(alive):
            break
        p, w, hh = x[alive], v[alive], h2[alive]
        r = np.linalg.norm(p, axis=-1)
        dt = np.where(r < 5, 0.022 * r, np.where(r < 40, 0.045 * r, 0.12 * r))
        dt = np.maximum(dt, 0.008)[:, None]
        k1v = acc(p, hh); k1x = w
        k2v = acc(p + 0.5 * dt * k1x, hh); k2x = w + 0.5 * dt * k1v
        k3v = acc(p + 0.5 * dt * k2x, hh); k3x = w + 0.5 * dt * k2v
        k4v = acc(p + dt * k3x, hh); k4x = w + dt * k3v
        pn = p + dt / 6.0 * (k1x + 2 * k2x + 2 * k3x + k4x)
        wn = w + dt / 6.0 * (k1v + 2 * k2v + 2 * k3v + k4v)
        rn = np.linalg.norm(pn, axis=-1)
        tr = trans[alive]

        # jets along the disk axis (faint, optically thin)
        near = r < 80
        if near.any():
            z = p[near] @ DISK_N
            rho2 = np.maximum(r[near] ** 2 - z * z, 0)
            wdt = 0.30 + 0.10 * np.abs(z)
            dens = np.exp(-rho2 / (wdt * wdt)) * smoothstep(1.5, 5.0, np.abs(z)) * np.exp(-np.abs(z) / 11.0)
            seg = np.linalg.norm(pn[near] - p[near], axis=-1)
            idx = alive[near]
            emis[idx] += (tr[near] * dens * seg * 0.0045)[:, None] * jet_col

        # disk crossings
        s0, s1 = p @ DISK_N, pn @ DISK_N
        cross = (s0 * s1 <= 0) & (s0 != s1)
        if cross.any():
            ci = np.nonzero(cross)[0]
            t = (s0[ci] / (s0[ci] - s1[ci]))[:, None]
            pc = p[ci] + t * (pn[ci] - p[ci])
            tex, rc = disk_texture(pc)
            inside = (rc > DISK_IN * 0.72) & (rc < DISK_OUT * 1.05)
            if inside.any():
                ci, pc, tex, rc = ci[inside], pc[inside], tex[inside], rc[inside]
                fade = smoothstep(DISK_IN * 0.72, DISK_IN, rc) * 0.85 + 0.15 * smoothstep(DISK_IN * 0.72, DISK_IN * 0.9, rc)
                fade = fade * (1.0 - smoothstep(DISK_OUT * 0.55, DISK_OUT * 1.05, rc))
                omega = SPIN * np.sqrt(0.5 / rc ** 3)
                lz_emit = -lz[alive[ci]]
                g = np.sqrt(np.clip(1.0 - 1.5 / rc, 0.02, 1)) / np.clip(1.0 + omega * lz_emit, 0.05, None)
                f = disk_flux(np.maximum(rc, DISK_IN))
                temp_obs = DISK_TEMP * f ** 0.25 * g
                inten = f * g ** 4 * tex * fade
                alpha = np.clip((0.35 + 0.65 * np.minimum(tex, 1.0)) * fade * 0.95, 0, 0.97)
                light = (blackbody(temp_obs) * (inten * 1.0)[:, None]) * (trans[alive[ci]] * alpha)[:, None]
                emis[alive[ci]] += light
                disk_emis[alive[ci]] += light
                trans[alive[ci]] *= (1.0 - alpha)

        x[alive], v[alive] = pn, wn
        captured = rn < 1.0
        escaped = (rn > 3000) & (np.sum(pn * wn, axis=-1) > 0)
        stuck = trans[alive] < 0.004
        done = captured | escaped | stuck
        if captured.any():
            trans[alive[captured]] = 0.0
        if escaped.any():
            out_dir[alive[escaped]] = normalize(wn[escaped])
        alive = alive[~done]
    if len(alive):
        trans[alive] = 0.0                                        # orbiting forever: part of the shadow
    return out_dir, emis, trans, disk_emis


# ------------------------------------------------------------ finishing --
def gauss_blur(img, sigma):
    """Separable gaussian blur of (h, w, c) via FFT (no wrap-around: padded)."""
    if sigma <= 0:
        return img
    pad = int(sigma * 3) + 1
    h, w = img.shape[:2]
    out = np.pad(img, ((pad, pad), (pad, pad), (0, 0)))
    for axis, length in ((0, h + 2 * pad), (1, w + 2 * pad)):
        k = np.exp(-0.5 * (np.fft.fftfreq(length) * length) ** 2 / (sigma * sigma))
        k /= k.sum()
        kf = np.fft.rfft(k)
        shape = [1, 1, 1]
        shape[axis] = -1
        out = np.fft.irfft(np.fft.rfft(out, axis=axis) * kf.reshape([kf.shape[0] if i == axis else 1 for i in range(3)]),
                           n=length, axis=axis)
    return out[pad:pad + h, pad:pad + w]


def aces(x):
    return np.clip(x * (2.51 * x + 0.03) / (x * (2.43 * x + 0.59) + 0.14), 0.0, 1.0)


def to_srgb8(x):
    x = np.clip(x, 0.0, 1.0)
    s = np.where(x <= 0.0031308, 12.92 * x, 1.055 * np.power(x, 1 / 2.4) - 0.055)
    return (s * 255.0 + 0.5).astype(np.uint8)


EXPOSURE = 1.35


def final_face(args):
    suffix, size, env_paths, out_path = args
    env = {s: np.load(p, mmap_mode="r") for s, p in env_paths.items()}
    big = size * SUPERSAMPLE
    face = FACES[suffix]
    dw = model_to_world(face_dirs(face, big)).reshape(-1, 3)
    hdr = np.zeros((len(dw), 3))
    bloom_src = np.zeros((len(dw), 3))
    chunk = 400_000
    for s in range(0, len(dw), chunk):
        d = dw[s:s + chunk]
        out_dir, emis, trans, disk = trace(d)
        bg = sample_cube(env, out_dir).astype(np.float64)
        hdr[s:s + chunk] = emis + bg * trans[:, None]
        bloom_src[s:s + chunk] = disk
    hdr = hdr.reshape(big, big, 3)
    bloom_src = bloom_src.reshape(big, big, 3)
    if bloom_src.max() > 0:
        hdr = (hdr + gauss_blur(bloom_src, 3.0 * big / 2048) * 0.35 + gauss_blur(bloom_src, 14.0 * big / 2048) * 0.22
               + gauss_blur(bloom_src, 48.0 * big / 2048) * 0.12)
    hdr = hdr.reshape(size, SUPERSAMPLE, size, SUPERSAMPLE, 3).mean(axis=(1, 3))
    ldr = aces(hdr * EXPOSURE)
    # The loader flips every face vertically (copyRect(..., swapY=true)), so the
    # PNG stores the GL face upside down, i.e. upright for the viewer.
    Image.fromarray(to_srgb8(ldr[::-1]), "RGB").save(out_path, optimize=True)
    return out_path


def generate(out_dir, size=1024, workers=None):
    os.makedirs(out_dir, exist_ok=True)
    big = size * SUPERSAMPLE
    stars = make_stars()
    galaxies = tiny_galaxies(np.random.default_rng(5))
    workers = workers or min(6, os.cpu_count() or 2)
    with tempfile.TemporaryDirectory() as tmp:
        jobs = [(s, big, os.path.join(tmp, "env_%d.npy" % s), stars, galaxies) for s in range(6)]
        with ProcessPoolExecutor(workers) as ex:
            env_paths = dict(zip(range(6), ex.map(env_face, jobs)))
        outs = [(s, size, env_paths, os.path.join(out_dir, "panorama_%d.png" % s)) for s in range(6)]
        with ProcessPoolExecutor(workers) as ex:
            list(ex.map(final_face, outs))


if __name__ == "__main__":
    generate(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 1024)
