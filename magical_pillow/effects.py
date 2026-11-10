"""Effects: stylized looks built from the filters' building blocks (imageops).

The Effects panel and the Filters ▸ Effects menu list `EFFECTS`, grouped by
`EFFECT_GROUPS`. Each effect is a plain function `fn(pim, **params) -> PIL image`, like a
filter: it runs on a worker thread (`jobs.run_op`), and the undo history re-runs it, so it
must give the same pixels every time. The random ones take a `seed` (filled in by the
panel / `run_pil_op`).

Most effects work on the whole image at once (not in strips): they look at neighbours
over long distances (strokes, dots, edges). They use OpenCV and big numpy operations,
which release the GIL, so the UI stays smooth while they run.
"""
from __future__ import annotations

import numpy as np
from PIL import Image

from . import imageops as io
from .imageops import _cv, _gauss, _luma, _smoothstep, _rgb01

# Whole-image float RGB (0..1) in, RGB out; clipped and rounded, alpha kept.
_rgb_image = io._noise_rgb


def _rgb8(fn):
    """Run fn(rgb: uint8 H×W×3) -> uint8 H×W×3 on the whole image; alpha is kept."""
    def run(pim):
        rgb, a = io._split_alpha(pim)
        im = Image.fromarray(np.ascontiguousarray(fn(np.asarray(rgb))), "RGB")
        im.putalpha(a)
        return im
    return run


# --------------------------------------------------------------------------- textures
# Random textures for paper, pencil strokes and dots. They all come from one
# np.random.Generator made from the effect's seed, always drawn in the same order, so a
# seed always gives the same texture.

def _noise_field(rng, h, w, size):
    """Smooth random texture, mean 0 and std 1, with blobs about `size` px across."""
    cv2 = _cv()
    sh, sw = max(2, round(h / size)), max(2, round(w / size))
    t = cv2.resize(rng.standard_normal((sh, sw), dtype=np.float32), (w, h), interpolation=cv2.INTER_CUBIC)
    t -= t.mean()
    t /= max(float(t.std()), 1e-6)
    return t


def _paper(rng, h, w):
    """Paper tooth: mostly fine grain with some larger soft bumps; mean 0, std ≈ 1."""
    t = 0.6 * _noise_field(rng, h, w, 1.2) + 0.3 * _noise_field(rng, h, w, 4) + 0.25 * _noise_field(rng, h, w, 16)
    return t / max(float(t.std()), 1e-6)


def _line_kernel(length, angle):
    """Normalized kernel with an anti-aliased straight line, `length` px at `angle` degrees."""
    cv2 = _cv()
    n = max(1, int(length))
    size = n + 2 + (n + 1) % 2
    k = np.zeros((size * 4, size * 4), np.float32)          # drawn 4× larger, then shrunk
    c = size * 2
    t = np.radians(angle)
    dx, dy = np.cos(t) * n * 2, -np.sin(t) * n * 2
    cv2.line(k, (round((c - dx) * 16), round((c - dy) * 16)), (round((c + dx) * 16), round((c + dy) * 16)),
             1.0, thickness=4, lineType=cv2.LINE_AA, shift=4)
    k = cv2.resize(k, (size, size), interpolation=cv2.INTER_AREA)
    return k / k.sum()


def _streaks(rng, h, w, length, angle):
    """Random streaks along `angle` (pencil hatching, crayon strokes): white noise smeared
    along a line. Mean 0, std 1."""
    cv2 = _cv()
    s = cv2.filter2D(rng.standard_normal((h, w), dtype=np.float32), -1, _line_kernel(length, angle),
                     borderType=cv2.BORDER_REFLECT)
    s -= s.mean()
    s /= max(float(s.std()), 1e-6)
    return s


def _sketch_lines(lum, size):
    """Pencil lines with the "color dodge" trick: gray / blurred gray. Flat areas become
    white (1), and the darker side of every edge gets a soft dark line `size` px wide."""
    return np.minimum(1.0, lum / np.maximum(_gauss(lum, size), 1e-3))


def _ink(lum, thickness, detail):
    """Ink lines from a difference of Gaussians (the "XDoG" look): 1 on a line, 0
    elsewhere. `thickness` is in px; `detail` 0..100 lets weaker edges through."""
    s = max(0.3, thickness / 2)
    d = _gauss(lum, s) - _gauss(lum, s * 1.6)               # < 0 on the dark side of an edge
    t = 0.004 + 0.05 * (1 - detail / 100) ** 2               # how strong an edge must be
    return np.clip((-d - t) / t, 0, 1)


def _smooth_colors(a, strength):
    """Edge-keeping smoothing (bilateral filter, a few passes): flat color areas, sharp
    borders. `strength` 0..100."""
    cv2 = _cv()
    out = a
    for _ in range(1 + int(strength) // 25):
        out = cv2.bilateralFilter(out, 9, 0.08 + strength / 600, 3 + strength / 20)
    return out


def _kmeans_palette(a, k, iters=12):
    """k colors that sum up the image (k-means on a fixed sample of pixels). The sample and
    the start colors come from a fixed seed, so the palette is always the same."""
    rng = np.random.default_rng(0)
    flat = a.reshape(-1, 3)
    sample = flat[rng.integers(0, len(flat), min(len(flat), 40000))]
    # start from evenly spread brightness levels: stable, and dark/light colors are kept
    order = np.argsort(_luma(sample))
    centers = sample[order[np.linspace(0, len(order) - 1, k).astype(int)]].copy()
    for _ in range(iters):
        lab = ((sample[:, None, :] - centers[None]) ** 2).sum(-1).argmin(1)
        for i in range(k):
            sel = sample[lab == i]
            if len(sel):
                centers[i] = sel.mean(0)
    return centers.astype(np.float32)


def _nearest_color(a, palette):
    """Replace every pixel by the closest palette color (in strips, to save memory)."""
    out = np.empty_like(a)
    for y in range(0, a.shape[0], 256):
        s = a[y:y + 256]
        d = ((s[..., None, :] - palette) ** 2).sum(-1)
        out[y:y + 256] = palette[d.argmin(-1)]
    return out


def _halftone(lum, cell, angle=45.0):
    """Ink coverage (0..1) of a dot screen: round dots on a grid of `cell` px turned by
    `angle`, bigger where `lum` is darker (like printed comics and newspapers)."""
    h, w = lum.shape
    t = np.radians(angle)
    c, s = np.float32(np.cos(t)), np.float32(np.sin(t))
    out = np.empty_like(lum)
    xs = np.arange(w, dtype=np.float32)
    for y0 in range(0, h, 256):
        ys = np.arange(y0, min(h, y0 + 256), dtype=np.float32)[:, None]
        u = (xs * c + ys * s) / cell
        v = (-xs * s + ys * c) / cell
        # distance to the nearest dot center, in cells (0 at a center, ≈0.71 at a corner)
        d = np.sqrt((u - np.round(u)) ** 2 + (v - np.round(v)) ** 2)
        # a dot of area (1 - lum) of the cell has radius sqrt((1 - lum) / π)
        r = np.sqrt(np.clip(1 - lum[y0:y0 + 256], 0, 1) / np.pi)
        out[y0:y0 + 256] = np.clip((r - d) * cell + 0.5, 0, 1)   # 1-px soft edge
    return out


# --------------------------------------------------------------------------- artistic / painting
def oil_painting(pim, size=4, levels=20, texture=30):
    """Oil paint ("oilify"): each pixel takes the most common brightness in a square
    brush of radius `size` around it, and the average color of those pixels. That turns
    detail into flat dabs of paint. `levels` is how many brightness steps are told apart;
    `texture` adds a little relief, as if lit from the top left."""
    def fn(a8):
        cv2 = _cv()
        r = max(1, int(size))
        n = max(2, int(levels))
        k = (2 * r + 1, 2 * r + 1)
        lum = cv2.cvtColor(a8, cv2.COLOR_RGB2GRAY)
        q = (lum.astype(np.uint16) * n // 256).astype(np.uint8)
        # A window sum fits in 16 bits up to radius 7 (15² × 255); bigger needs floats.
        depth = cv2.CV_16U if r <= 7 else cv2.CV_32F
        # Pass 1: the most common level in each window (only counts: cheap).
        best = np.zeros(lum.shape, np.float32 if depth == cv2.CV_32F else np.uint16)
        mode = np.zeros(lum.shape, np.uint8)
        for lv in range(n):
            m = cv2.compare(q, lv, cv2.CMP_EQ) // 255
            cnt = cv2.boxFilter(m, depth, k, normalize=False, borderType=cv2.BORDER_REFLECT)
            mode[cv2.compare(cnt, best, cv2.CMP_GT) > 0] = lv
            cv2.max(best, cnt, dst=best)
        # Pass 2: the color sum of those pixels, only where that level won.
        total = np.zeros(a8.shape, best.dtype)
        for lv in range(n):
            m = cv2.compare(q, lv, cv2.CMP_EQ)
            s = cv2.boxFilter(cv2.bitwise_and(a8, a8, mask=m), depth, k, normalize=False,
                              borderType=cv2.BORDER_REFLECT)
            cv2.copyTo(s, cv2.compare(mode, lv, cv2.CMP_EQ), total)
        out = total.astype(np.float32) / np.maximum(best, 1).astype(np.float32)[..., None]
        if texture:
            # Relief: light from the top left on the (slightly smoothed) paint surface.
            # The surface is smoothed over about a brush width, so the light catches the
            # edges of the dabs softly instead of drawing hard bright/dark lines.
            g = _gauss(_luma(out) / 255, max(1.0, r * 0.6))
            gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
            gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
            relief = np.clip((-gx - gy) * r, -1, 1)                  # tanh-like, never harsh
            out += (relief * (texture / 100) * 40)[..., None]
        return np.clip(out + 0.5, 0, 255).astype(np.uint8)
    return _rgb8(fn)(pim)


def watercolor(pim, size=6, edges=50, granulation=40, seed=None):
    """Watercolor: soft washes of lighter, flatter color; pigment pools at the edges of each
    wash (darker rims) and settles in the paper grain. `size` is the wash scale in px."""
    def fn(a):
        cv2 = _cv()
        rng = np.random.default_rng(seed)
        h, w = a.shape[:2]
        s = max(1.0, float(size))
        # Washes: smooth at a smaller scale (fast, and softer), then wobble the result a
        # little with smooth noise so the borders look painted, not traced.
        f = max(1, int(s // 3))
        small = cv2.resize(a, (max(1, w // f), max(1, h // f)), interpolation=cv2.INTER_AREA)
        small = _smooth_colors(small, 60)
        small = cv2.medianBlur((small * 255 + 0.5).astype(np.uint8), 5).astype(np.float32) / 255
        wash = cv2.resize(small, (w, h), interpolation=cv2.INTER_CUBIC)
        dx = _noise_field(rng, h, w, s * 6) * (s * 0.6)
        dy = _noise_field(rng, h, w, s * 6) * (s * 0.6)
        gx, gy = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
        wash = cv2.remap(wash, gx + dx, gy + dy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
        del gx, gy, dx, dy
        wash = 1 - (1 - wash) * 0.85                    # watercolor is see-through: lighter
        # Pigment density: > 1 darkens a color, < 1 lightens it (Bousseau et al. 2006):
        # C' = C − (C − C²)(d − 1). Darker rims where the wash changes, granulation from
        # the paper, and slow blotches (uneven water).
        lum = _luma(wash)
        rim = np.abs(lum - _gauss(lum, s * 1.5))
        rim = np.clip(rim * 12, 0, 1)
        d = 1 + (edges / 100) * 1.5 * rim
        d += (granulation / 100) * 0.35 * _paper(rng, h, w)
        d += 0.15 * _noise_field(rng, h, w, s * 25)
        out = wash - (wash - wash * wash) * (d - 1)[..., None]
        return out
    return _rgb_image(fn)(pim)


SKETCH_STYLES = ["Gray", "Colored pencil"]


def pencil_sketch(pim, size=6, darkness=50, shading=40, style="Gray", seed=None):
    """Pencil drawing on white paper: lines from the color-dodge trick (`size` = line
    width), plus hatching strokes in the darker areas (`shading`). "Colored pencil"
    tints the drawing with the picture's colors."""
    def fn(a):
        rng = np.random.default_rng(seed)
        h, w = a.shape[:2]
        lum = _luma(a)
        lines = _sketch_lines(lum, max(0.5, float(size))) ** (1 + darkness / 20)
        # Hatching: diagonal streaks that show up more where the picture is darker.
        tone = _gauss(lum, 2.0)
        hatch = _streaks(rng, h, w, 18 + size * 2, 45)
        strokes = _smoothstep(-0.3, 1.2, hatch - tone * 2.5 + 1.0)   # dark tone → most streaks show
        shade = 1 - (shading / 100) * 0.7 * strokes * (1 - tone)
        paper = 1 - 0.03 * np.clip(_paper(rng, h, w), 0, None)
        g = lines * shade * paper
        if style == "Colored pencil":
            col = 1 - (1 - a) * 0.75                      # lighter, pencil-like color
            lum_col = _luma(col)[..., None]
            col = lum_col + (col - lum_col) * 1.3          # but keep it colorful
            return col * g[..., None] + (1 - g[..., None]) * col * 0.25
        return np.repeat(g[..., None], 3, axis=-1)
    return _rgb_image(fn)(pim)


def charcoal(pim, size=5, darkness=60, smudge=40, grain=50, seed=None):
    """Charcoal on gray-white paper: bold dark strokes, broad smudged shadows, and the
    paper's grain showing through the charcoal."""
    def fn(a):
        rng = np.random.default_rng(seed)
        h, w = a.shape[:2]
        s = max(1.0, float(size))
        lum = _luma(a)
        lines = _sketch_lines(lum, s) ** (2 + darkness / 15)
        # Shading in a few bold steps, softened by the smudge.
        tone = _smoothstep(0.1, 0.9, _gauss(lum, 1 + smudge / 20))
        tone = np.round(tone * 4) / 4
        tone = _gauss(tone, 1 + s * smudge / 50)
        dark = (1 - lines) + (1 - tone) * (0.4 + darkness / 200)
        # Charcoal only sticks to the raised bits of paper: in mid tones the paper's pits
        # stay white. Smearing along strokes gives the rubbed look.
        paper = _paper(rng, h, w)
        stroke = _streaks(rng, h, w, 6 + s * 2, 60) * (smudge / 100)
        tooth = _smoothstep(-2.5, 2.5, paper * (grain / 60) + stroke)
        cover = np.clip(dark * (0.7 + 0.6 * tooth), 0, 1)
        cover = _gauss(cover, 0.4 + smudge / 100)
        g = 0.93 - 0.88 * cover                           # paper #eeeeee, charcoal #0d0d0d
        return np.repeat(g[..., None], 3, axis=-1) * np.array([1.0, 0.99, 0.96], np.float32)
    return _rgb_image(fn)(pim)


PASTEL_STYLES = ["Pastel", "Crayon"]


def pastel_crayon(pim, style="Pastel", size=6, texture=50, angle=60, seed=None):
    """Soft pastel or wax crayon on paper: simplified colors laid down in strokes at
    `angle`, with the paper showing where the stick skipped over its grain."""
    def fn(a):
        cv2 = _cv()
        rng = np.random.default_rng(seed)
        h, w = a.shape[:2]
        s = max(1.0, float(size))
        crayon = style == "Crayon"
        col = cv2.medianBlur((a * 255 + 0.5).astype(np.uint8), 5).astype(np.float32) / 255
        col = _smooth_colors(col, 40)
        lum = _luma(col)[..., None]
        if crayon:
            col = np.clip(lum + (col - lum) * 1.5, 0, 1)    # waxy, bold colors
        else:
            col = 1 - (1 - (lum + (col - lum) * 0.85)) * 0.8   # chalky, light, soft
        paper = _paper(rng, h, w)
        strokes = _streaks(rng, h, w, s * (6 if crayon else 3), angle)
        strokes = _gauss(strokes, 0.6 + s / 8)               # strokes as wide as the stick
        # How hard the stick presses: dark colors are laid down more thickly.
        press = 1.6 - 1.4 * _luma(col) + (0.2 if not crayon else 0.0)
        t = texture / 100
        strokes /= max(float(strokes.std()), 1e-6)
        # The paper's grain decides where the stick skips (fine specks of paper, not
        # long white gaps); the strokes show as lighter and darker bands of color.
        cover = _smoothstep(-1.6, 1.0, press * 1.4 - 0.4 + paper * (0.9 if crayon else 0.7) * t * 1.5)
        col = col * (1 + strokes[..., None] * (0.07 if crayon else 0.05) * t * 2)
        if not crayon:
            cover = _gauss(cover, 0.8)                      # pastel smudges
        paper_col = np.array([0.98, 0.97, 0.94], np.float32)
        return paper_col + (col - paper_col) * cover[..., None]
    return _rgb_image(fn)(pim)


INK_BACKGROUNDS = ["Image", "Soft colors", "White paper"]


def ink_outline(pim, thickness=2.0, detail=50, background="Image", ink="#000000"):
    """Ink lines along the edges of shapes, drawn over the image, over softened colors, or
    on white paper."""
    def fn(a):
        line = _ink(_luma(a), float(thickness), detail)[..., None]
        if background == "White paper":
            base = np.ones_like(a)
        elif background == "Soft colors":
            base = _smooth_colors(a, 50)
            base = 1 - (1 - base) * 0.8
        else:
            base = a
        return base + (_rgb01(ink) - base) * line
    return _rgb_image(fn)(pim)


CARTOON_STYLES = ["Cartoon", "Comic"]


def cartoon(pim, style="Cartoon", colors=8, smoothness=50, lines=2.0, detail=50):
    """Cartoon / comic look: flat areas of a few colors (`colors`, picked to suit the
    picture) with dark outlines. "Comic" adds printed dot shading in the shadows and
    bolder colors."""
    def fn(a):
        flat = _smooth_colors(a, smoothness)
        if style == "Comic":
            lum = _luma(flat)[..., None]
            flat = np.clip(lum + (flat - lum) * 1.35, 0, 1)
        flat = _nearest_color(flat, _kmeans_palette(flat, max(2, int(colors))))
        line = _ink(_luma(a), float(lines), detail)
        if style == "Comic":
            lum = _luma(flat)
            dots = _halftone(np.clip(lum * 1.8, 0, 1), max(4.0, float(lines) * 3))
            line = np.maximum(line, dots * 0.55 * (lum < 0.5))
        return flat * (1 - line[..., None])
    return _rgb_image(fn)(pim)


# Four colors per palette, from the darkest tone to the lightest.
POP_PALETTES = [
    ["#1b1464", "#ed1e79", "#fbb03b", "#fcee21"],
    ["#0b3d2e", "#00a99d", "#f7931e", "#ff99cc"],
    ["#2e0854", "#7f00ff", "#00e5ff", "#f9f871"],
    ["#5c0a0a", "#ff3b30", "#4cd964", "#ffe8a3"],
    ["#002147", "#ff6f00", "#ffd60a", "#e0f7fa"],
    ["#3d0c11", "#d4145a", "#29abe2", "#c6ff00"],
    ["#1a1a1a", "#ff0066", "#00ccff", "#ffff66"],
    ["#26215c", "#b5179e", "#4cc9f0", "#fff3b0"],
    ["#0d2b0d", "#ff5e00", "#9b5de5", "#fee440"],
]
POP_STYLES = ["Bold colors", "Comic dots"]
POP_GRIDS = ["1 × 1", "2 × 2", "3 × 3"]


def pop_art(pim, style="Bold colors", grid="2 × 2", levels=4):
    """Pop art. "Bold colors": the picture in a few flat tones of loud colors, repeated in
    a grid with a different palette in every copy (silkscreen-print style). "Comic dots":
    bright colors printed as big dots with black outlines (old comic-book style)."""
    n = int(grid[0])
    if n > 1:
        # Tile the picture (with its transparency) n × n times, filling the same size.
        rgba = pim.convert("RGBA")
        w, h = rgba.size
        tiled = Image.new("RGBA", (w, h))
        for j in range(n):
            for i in range(n):
                x0, x1 = w * i // n, w * (i + 1) // n
                y0, y1 = h * j // n, h * (j + 1) // n
                if x1 > x0 and y1 > y0:
                    tiled.paste(rgba.resize((x1 - x0, y1 - y0), Image.Resampling.LANCZOS), (x0, y0))
        pim = tiled
        tiles = [(w * i // n, w * (i + 1) // n, h * j // n, h * (j + 1) // n) for j in range(n) for i in range(n)]
    else:
        tiles = None

    def fn(a):
        cv2 = _cv()
        h, w = a.shape[:2]
        if style == "Comic dots":
            col = _smooth_colors(a, 40)
            lum = _luma(col)[..., None]
            col = np.clip((lum + (col - lum) * 1.8 - 0.5) * 1.3 + 0.5, 0, 1)
            col = np.round(col * 2) / 2                     # 3 levels per channel: print inks
            cell = max(5.0, min(w, h) / 90)
            out = np.empty_like(col)
            for ch, ang in zip(range(3), (15, 75, 45)):     # each ink on its own screen angle
                out[..., ch] = 1 - _halftone(col[..., ch], cell, ang)
            line = _ink(_luma(a), max(1.5, cell / 4), 55)
            return out * (1 - line[..., None])
        k = max(2, int(levels))
        lum = _luma(_gauss(a, 1.0))
        lum = np.clip((lum - 0.5) * 1.3 + 0.5, 0, 1)
        q = np.minimum((lum * k).astype(np.intp), k - 1)
        out = np.empty_like(a)
        for idx, (x0, x1, y0, y1) in enumerate(tiles or [(0, w, 0, h)]):
            pal = io._gradient(POP_PALETTES[idx % len(POP_PALETTES)], k)
            out[y0:y1, x0:x1] = pal[q[y0:y1, x0:x1]]
        return out
    return _rgb_image(fn)(pim)


def pointillism(pim, size=6, coverage=100, variation=30, background="#f6f1e7", seed=None):
    """Pointillism: the picture painted with round dots of color (`size` = dot diameter
    in px) on a paper `background`. `coverage` sets how close the dots are; `variation`
    shifts each dot's color a little, like separate dabs of paint."""
    def fn(a):
        cv2 = _cv()
        rng = np.random.default_rng(seed)
        h, w = a.shape[:2]
        r = max(1.0, float(size) / 2)
        # Dot centers: one per cell of a grid, at a random spot in the cell. The spacing
        # is a bit less than the radius at 100 % coverage, so dots overlap and the paper
        # only peeks through here and there.
        sp = max(1.0, 0.95 * r * 100 / max(10, coverage))
        gw, gh = int(w / sp) + 2, int(h / sp) + 2
        cx = (np.arange(gw, dtype=np.float32)[None, :] + rng.random((gh, gw), dtype=np.float32)) * sp
        cy = (np.arange(gh, dtype=np.float32)[:, None] + rng.random((gh, gw), dtype=np.float32)) * sp
        prio = rng.random((gh, gw), dtype=np.float32)        # which dot is on top
        # Dot colors: the (slightly blurred) picture at each center, more saturated,
        # plus a random shift per dot.
        soft = _gauss(a, r / 2)
        xi = np.clip(cx.astype(np.intp), 0, w - 1)
        yi = np.clip(cy.astype(np.intp), 0, h - 1)
        dc = soft[yi, xi]
        del soft
        lum = _luma(dc)[..., None]
        dc = lum + (dc - lum) * 1.4
        dc += rng.standard_normal(dc.shape, dtype=np.float32) * (variation / 100) * 0.12
        dc = np.clip(dc, 0, 1).reshape(-1, 3)
        bg = _rgb01(background)
        out = np.empty_like(a)
        # A dot reaches at most `reach` cells away from its own cell.
        reach = int(np.ceil(r / sp))
        xs = np.arange(w, dtype=np.float32)[None, :]
        cellx = (xs / sp).astype(np.intp)
        for y0 in range(0, h, 128):
            ys = np.arange(y0, min(h, y0 + 128), dtype=np.float32)[:, None]
            celly = (ys / sp).astype(np.intp)
            # For every pixel: the top dot covering it (highest priority) and how much
            # it covers the pixel (1-px soft edge, blended with the paper).
            best = np.full((len(ys), w), -1.0, np.float32)
            top = np.zeros((len(ys), w), np.intp)
            cov = np.zeros((len(ys), w), np.float32)
            # ...and the dot just under it, which shows at the top dot's soft edge
            best2 = np.full((len(ys), w), -1.0, np.float32)
            under = np.zeros((len(ys), w), np.intp)
            for oy in range(-reach, reach + 1):
                gy_ = np.clip(celly + oy, 0, gh - 1)
                for ox in range(-reach, reach + 1):
                    gx_ = np.clip(cellx + ox, 0, gw - 1)
                    idx = gy_ * gw + gx_
                    d = np.sqrt((xs - cx.ravel()[idx]) ** 2 + (ys - cy.ravel()[idx]) ** 2)
                    c = np.clip(r - d + 0.5, 0, 1)
                    pr = np.where(c > 0, prio.ravel()[idx], -1.0)
                    win = pr > best
                    # the old top dot drops one place; a dot that loses may be second
                    second = np.where(win, best, pr) > best2
                    best2[second] = np.where(win, best, pr)[second]
                    under[second] = np.where(win, top, idx)[second]
                    best[win] = pr[win]
                    top[win] = idx[win]
                    cov[win] = c[win]
            base = np.where((best2 >= 0)[..., None], dc[under], bg)
            out[y0:y0 + 128] = base + (dc[top] - base) * cov[..., None]
        return out
    return _rgb_image(fn)(pim)


# --------------------------------------------------------------------------- light and glow
# Light is added with "screen" (1 − (1 − a)(1 − b)): it brightens, never goes past white,
# and black light changes nothing. Positions (center X/Y) are % of the area being
# changed (the selection's bounding box, or the whole layer). Sizes are % of the area's
# shorter side, so an effect looks the same on a small and a big image.

def _screen(a, light):
    return 1 - (1 - a) * (1 - np.clip(light, 0, 1))


def _soft_blur(x, sigma):
    """Gaussian blur that stays fast for huge radii: blur a smaller copy, scale it back up.
    Fine for glows and light (smooth anyway); not for sharp detail."""
    cv2 = _cv()
    h, w = x.shape[:2]
    f = max(1.0, sigma / 4)
    if f <= 1.5:
        return _gauss(x, sigma)
    sw, sh = max(1, round(w / f)), max(1, round(h / f))
    small = cv2.resize(x, (sw, sh), interpolation=cv2.INTER_AREA)
    small = cv2.GaussianBlur(small, (0, 0), sigma / f, borderType=cv2.BORDER_REPLICATE)
    return cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)


def _work_size(w, h, long_side=1200):
    """Size of a smaller copy (long side ≤ long_side) for smooth layers like light."""
    f = max(1.0, max(w, h) / long_side)
    return max(1, round(w / f)), max(1, round(h / f)), f


def _upscale(x, w, h):
    return _cv().resize(x, (w, h), interpolation=_cv().INTER_CUBIC)


def lens_flare(pim, center_x=25, center_y=25, size=100, brightness=80, color="#ffd8a0"):
    """Camera lens flare from a bright light at (center X, center Y): a hot core with a
    glow and star rays, a faint rainbow halo, and a row of colored "ghost" discs on the
    line from the light through the middle of the picture. `color` tints the light."""
    def fn(a):
        h, w = a.shape[:2]
        sw, sh, f = _work_size(w, h, 1600)
        ys, xs = np.mgrid[0:sh, 0:sw].astype(np.float32)
        sx, sy = (sw - 1) * center_x / 100, (sh - 1) * center_y / 100
        unit = min(sw, sh) * size / 100                    # 1 unit = shorter side at 100 %
        dx, dy = xs - sx, ys - sy
        r = np.sqrt(dx * dx + dy * dy) / unit
        tint = _rgb01(color)
        light = np.zeros((sh, sw, 3), np.float32)
        # core + glow
        light += (np.exp(-(r / 0.03) ** 2) * 1.2 + np.exp(-r / 0.12) * 0.5)[..., None] * (0.5 + 0.5 * tint)
        light += (np.exp(-r / 0.35) * 0.18)[..., None] * tint
        # star rays (6 points) and a wide horizontal streak (like a wide-screen lens)
        ang = np.arctan2(dy, dx)
        rays = np.abs(np.cos(3 * ang)) ** 60 * np.exp(-r / 0.25) * 0.6
        streak = np.exp(-(dy / unit / 0.006) ** 2) * np.exp(-np.abs(dx) / unit / 0.9) * 0.5
        light += (rays + streak)[..., None] * (0.4 + 0.6 * tint)
        # rainbow halo: a thin ring, red outside, blue inside
        for ch, rad in zip(range(3), (0.47, 0.45, 0.43)):
            light[..., ch] += np.exp(-((r - rad) / 0.018) ** 2) * 0.12
        # ghosts: discs along the line light → center → beyond
        cx, cy = (sw - 1) / 2, (sh - 1) / 2
        ghosts = [(0.35, 0.05, "#7fdcff", 0.20), (0.6, 0.02, "#ffd27f", 0.30), (0.85, 0.09, "#9dff9d", 0.12),
                  (1.25, 0.04, "#ff9de2", 0.22), (1.5, 0.14, "#8fb3ff", 0.10), (1.8, 0.03, "#ffffff", 0.25),
                  (2.1, 0.07, "#ffb37f", 0.12)]
        for t, rad, col, alpha in ghosts:
            gx, gy = sx + (cx - sx) * t, sy + (cy - sy) * t
            d = np.sqrt((xs - gx) ** 2 + (ys - gy) ** 2) / unit
            disc = np.clip((rad - d) / (rad * 0.25), 0, 1) * (0.6 + 0.4 * np.clip(d / rad, 0, 1))  # brighter rim
            light += (disc * alpha)[..., None] * _rgb01(col)
        light = _upscale(light * (brightness / 80), w, h)
        return _screen(a, light)
    return _rgb_image(fn)(pim)


def god_rays(pim, center_x=50, center_y=10, length=60, threshold=70, intensity=70, color="#fff0c8"):
    """Sun rays / god rays: shafts of light streaming out from (center X, center Y), cast
    by the bright parts of the picture (brighter than `threshold` %) — like sun through
    trees, clouds or a window. `length` is how far the rays reach."""
    def fn(a):
        cv2 = _cv()
        h, w = a.shape[:2]
        sw, sh, f = _work_size(w, h, 1000)
        small = cv2.resize(a, (sw, sh), interpolation=cv2.INTER_AREA)
        t = threshold / 100
        lum = _luma(small)
        # the light source itself always shines, plus the bright areas
        sx, sy = (sw - 1) * center_x / 100, (sh - 1) * center_y / 100
        ys, xs = np.mgrid[0:sh, 0:sw].astype(np.float32)
        src = np.exp(-((xs - sx) ** 2 + (ys - sy) ** 2) / (0.03 * min(sw, sh)) ** 2)
        mask = np.maximum(_smoothstep(t - 0.08, t + 0.08, lum), src)
        # Rays: average of copies of the mask, each pulled a bit more towards the source
        # (a zoom blur centered on the source), with later copies weaker.
        n = 64
        rays = np.zeros_like(mask)
        total = 0.0
        for i in range(n):
            s = 1 - (length / 100) * i / n                  # sample nearer the source
            wgt = 0.97 ** i
            m = np.float32([[s, 0, sx * (1 - s)], [0, s, sy * (1 - s)]])
            rays += cv2.warpAffine(mask, m, (sw, sh), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                                   borderMode=cv2.BORDER_CONSTANT) * wgt
            total += wgt
        rays = _gauss(rays / total, 1.0)
        rays = np.clip(rays * 2.2, 0, 1) ** 1.3
        light = _upscale(rays, w, h)[..., None] * _rgb01(color) * (intensity / 70)
        return _screen(a, light)
    return _rgb_image(fn)(pim)


def glow_bloom(pim, radius=3.0, threshold=60, intensity=60):
    """Glow / bloom: the bright parts of the picture spill soft light around them, like a
    dreamy lens or a bright window in a dark room. `radius` is % of the shorter side;
    only areas brighter than `threshold` % glow."""
    def fn(a):
        h, w = a.shape[:2]
        t = threshold / 100
        lum = _luma(a)
        bright = a * (np.clip(lum - t, 0, None) / max(1e-3, 1 - t))[..., None]
        sigma = max(0.5, min(w, h) * radius / 100)
        # three sizes together: a tight glow near the light, a wide haze further out
        glow = (_soft_blur(bright, sigma * 0.4) + _soft_blur(bright, sigma) + _soft_blur(bright, sigma * 2.5)) / 3
        return _screen(a, glow * (intensity / 12))
    return _rgb_image(fn)(pim)


NEON_COLORS = ["Image colors", "One color"]


def neon_glow(pim, width=2.0, glow=2.0, darkness=80, mode="Image colors", color="#00f0ff"):
    """Neon: the outlines of shapes turn into glowing tubes of light on a darkened
    picture. `glow` is the halo size in % of the shorter side; "Image colors" makes each
    tube the (fully saturated) color of the picture under it."""
    def fn(a):
        cv2 = _cv()
        h, w = a.shape[:2]
        lum = _gauss(_luma(a), max(0.5, width / 2))
        gx = cv2.Sobel(lum, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(lum, cv2.CV_32F, 0, 1, ksize=3)
        edge = np.sqrt(gx * gx + gy * gy) / 4                  # 1 = a black→white step
        edge = _smoothstep(0.04, 0.16, edge)
        if mode == "One color":
            col = np.broadcast_to(_rgb01(color), a.shape)
        else:
            # the picture's colors at full saturation and brightness
            mx = np.maximum(a.max(-1, keepdims=True), 1e-3)
            mn = a.min(-1, keepdims=True)
            col = (a - mn) / np.maximum(mx - mn, 1e-3)
            col = np.where(mx - mn < 0.04, 1.0, col)            # grays → white tubes
            col = _gauss(col, 2.0)
        tube = edge[..., None] * col
        sigma = max(0.5, min(w, h) * glow / 100)
        halo = _soft_blur(tube, sigma) * 1.2 + _soft_blur(tube, sigma * 0.3) * 0.8
        core = edge[..., None] * 0.6                            # a white-hot center line
        base = a * (1 - darkness / 100)
        return _screen(base, tube + halo + core * edge[..., None])
    return _rgb_image(fn)(pim)


def spotlight(pim, center_x=50, center_y=45, size=40, softness=50, darkness=75, color="#fff2d8"):
    """A spotlight on (center X, center Y): a round pool of (tinted) light, and the rest
    of the picture dark. `size` is the spot's radius in % of the shorter side."""
    def fn(a):
        h, w = a.shape[:2]
        sw, sh, f = _work_size(w, h, 1600)
        ys, xs = np.mgrid[0:sh, 0:sw].astype(np.float32)
        sx, sy = (sw - 1) * center_x / 100, (sh - 1) * center_y / 100
        r = np.sqrt((xs - sx) ** 2 + (ys - sy) ** 2) / max(1.0, min(sw, sh) * size / 100)
        soft = max(0.02, softness / 100)
        spot = 1 - _smoothstep(1 - soft, 1 + soft * 0.5, r)
        spot = _upscale(spot, w, h)[..., None]
        ambient = 1 - darkness / 100
        tint = _rgb01(color) / max(float(_rgb01(color).max()), 1e-3)
        lit = a * (ambient + (1 - ambient) * spot) * (1 + (tint * 1.15 - 1) * spot)
        return lit
    return _rgb_image(fn)(pim)


GLARE_POINTS = ["4", "6", "8"]


def glare(pim, threshold=80, length=10, points="4", angle=45, intensity=60):
    """Glare / star filter: every bright highlight (above `threshold` %) shines with thin
    rays of light (4, 6 or 8 points), like a star filter on a camera or the sun on chrome.
    `length` is % of the shorter side."""
    def fn(a):
        cv2 = _cv()
        h, w = a.shape[:2]
        sw, sh, f = _work_size(w, h, 1600)
        small = cv2.resize(a, (sw, sh), interpolation=cv2.INTER_AREA)
        t = threshold / 100
        lum = _luma(small)
        hi = small * _smoothstep(min(t, 0.99), min(1.0, t + 0.1), lum)[..., None]
        # Stars come from small, sharp highlights; a big bright area (sky) gets only a
        # little, or it would turn into a wall of rays.
        L0 = max(3, int(min(sw, sh) * length / 100))
        peak = _smoothstep(0.0, 0.12, lum - _gauss(lum, max(2.0, L0 / 6)))
        hi *= (0.15 + 0.85 * peak)[..., None]
        n = int(points) // 2                                # each line gives 2 points
        L = max(3, int(min(sw, sh) * length / 100))
        size = 2 * L + 1
        rays = np.zeros_like(hi)
        for i in range(n):
            # a line through the center whose weight fades towards the ends
            k = np.zeros((size, size), np.float32)
            th = np.radians(angle + i * 180 / n)
            steps = np.linspace(-L, L, 4 * L + 1)
            px = np.clip(np.round(L + steps * np.cos(th)).astype(int), 0, size - 1)
            py = np.clip(np.round(L - steps * np.sin(th)).astype(int), 0, size - 1)
            np.add.at(k, (py, px), np.exp(-np.abs(steps) / (L / 4)))
            k /= k.sum()
            rays += cv2.filter2D(hi, -1, k * 8, borderType=cv2.BORDER_CONSTANT)
        rays += _gauss(hi, max(1.0, L / 20)) * 1.5           # a small glow at each highlight
        light = _upscale(rays, w, h) * (intensity / 60)
        return _screen(a, light)
    return _rgb_image(fn)(pim)


LEAK_STYLES = {
    "Warm": ["#ff5a1f", "#ffb347", "#ffe08a"],
    "Red": ["#ff1f3d", "#ff6a3d", "#ffb0a0"],
    "Golden": ["#ffb000", "#ffd966", "#fff0b0"],
    "Cool": ["#3da5ff", "#a46bff", "#7fffd4"],
    "Rainbow": ["#ff3b3b", "#ffd23b", "#3bff9d", "#3bb8ff", "#c13bff"],
}
LEAK_SIDES = ["Left", "Right", "Top", "Bottom", "Random"]


def light_leak(pim, style="Warm", side="Left", amount=60, size=50, seed=None):
    """Film light leak: soft blotches of warm (or other) light bleeding in from one edge,
    where light got into an old camera. Random layout from the seed."""
    def fn(a):
        rng = np.random.default_rng(seed)
        h, w = a.shape[:2]
        sw, sh, f = _work_size(w, h, 400)                    # the leak is very smooth
        ys, xs = np.mgrid[0:sh, 0:sw].astype(np.float32)
        ys /= max(1, sh - 1)
        xs /= max(1, sw - 1)
        sd = side if side != "Random" else LEAK_SIDES[int(rng.integers(0, 4))]
        cols = [_rgb01(c) for c in LEAK_STYLES[style]]
        light = np.zeros((sh, sw, 3), np.float32)
        sz = size / 100
        for i in range(5):
            along = rng.random()                               # where along the edge
            depth = rng.random() * 0.25 * sz                   # how far in from the edge
            if sd == "Left":
                bx, by = depth, along
            elif sd == "Right":
                bx, by = 1 - depth, along
            elif sd == "Top":
                bx, by = along, depth
            else:
                bx, by = along, 1 - depth
            rx, ry = (0.15 + rng.random() * 0.35) * sz, (0.2 + rng.random() * 0.5) * sz
            if sd in ("Top", "Bottom"):
                rx, ry = ry, rx
            blob = np.exp(-(((xs - bx) / rx) ** 2 + ((ys - by) / ry) ** 2))
            light += blob[..., None] * cols[i % len(cols)] * (0.5 + 0.5 * rng.random())
        # a gentle wash over the whole edge, plus a hot spot where the light came in
        edge_d = {"Left": xs, "Right": 1 - xs, "Top": ys, "Bottom": 1 - ys}[sd]
        light += np.exp(-edge_d / (0.15 * sz + 1e-3))[..., None] * cols[0] * 0.45
        light = _upscale(light * (amount / 60) * 0.8, w, h)
        return _screen(a, light)
    return _rgb_image(fn)(pim)


# --------------------------------------------------------------------------- distortion
# Distortions move pixels, so the transparency must move with them: these work on
# premultiplied RGBA (imageops._premultiplied: uint8 H×W×4) and sample it with
# cv2.remap. A "map" says, for every output pixel, where in the source to read from.
# Positions are % of the area, sizes % of its shorter side (like light and glow).

def _grid(w, h, center_x=50, center_y=50):
    """Pixel coordinates (xs, ys) and their offsets from the center (dx, dy), float32."""
    xs, ys = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    cx, cy = (w - 1) * center_x / 100, (h - 1) * center_y / 100
    return xs, ys, xs - cx, ys - cy, cx, cy


_BORDERS = {"reflect": 2, "replicate": 1, "transparent": 0}   # cv2.BORDER_* values


def _remap(a, mx, my, border="reflect"):
    cv2 = _cv()
    return cv2.remap(a, mx.astype(np.float32), my.astype(np.float32), cv2.INTER_LINEAR,
                     borderMode=_BORDERS[border], borderValue=(0, 0, 0, 0))


def _shade(a, light):
    """Multiply the colors (not alpha) of premultiplied RGBA by `light`; result clamped to
    0..alpha so it stays a valid premultiplied pixel."""
    out = a.astype(np.float32)
    out[..., :3] *= light[..., None]
    np.minimum(out[..., :3], out[..., 3:4], out=out[..., :3])
    return np.clip(out + 0.5, 0, 255).astype(np.uint8)


RIPPLE_STYLES = ["Ripples", "Waves"]


def ripple(pim, style="Ripples", amplitude=1.0, wavelength=6.0, center_x=50, center_y=50, angle=0, shading=30):
    """Water ripples: rings spreading from (center X, center Y) like a drop in a pond, or
    "Waves": parallel waves at `angle`. Amplitude and wavelength are % of the shorter
    side; `shading` lights the slopes of the waves."""
    def fn(a):
        h, w = a.shape[:2]
        xs, ys, dx, dy, cx, cy = _grid(w, h, center_x, center_y)
        unit = min(w, h) / 100
        amp, lam = amplitude * unit, max(1.0, wavelength * unit)
        if style == "Ripples":
            r = np.sqrt(dx * dx + dy * dy)
            ph = 2 * np.pi * r / lam
            fade = 1 / (1 + r / (lam * 8))                     # rings calm down far away
            off = np.sin(ph) * amp * fade
            r = np.maximum(r, 1e-3)
            mx, my = xs + dx / r * off, ys + dy / r * off
            slope = np.cos(ph) * fade
        else:
            t = np.radians(angle)
            u = xs * np.cos(t) + ys * np.sin(t)                 # along the wave direction
            ph = 2 * np.pi * u / lam
            # two waves of different lengths look more like water than one clean sine
            off = (np.sin(ph) + 0.4 * np.sin(ph * 2.3 + 1.7)) * amp / 1.4
            mx, my = xs + np.cos(t) * off, ys + np.sin(t) * off
            slope = (np.cos(ph) + 0.4 * 2.3 * np.cos(ph * 2.3 + 1.7)) / 2.5
        out = _remap(a, mx, my)
        if shading:
            out = _shade(out, 1 + slope * (shading / 100) * min(1.0, amp / lam * 6) * 0.6)
        return out
    return io._premultiplied(fn)(pim)


def twirl(pim, angle=180, radius=40, center_x=50, center_y=50):
    """Twirl: turn the picture around (center X, center Y), most at the center and not at
    all at the edge of the circle (`radius` % of the shorter side). Negative = clockwise."""
    def fn(a):
        h, w = a.shape[:2]
        xs, ys, dx, dy, cx, cy = _grid(w, h, center_x, center_y)
        R = max(1.0, min(w, h) * radius / 100)
        r = np.sqrt(dx * dx + dy * dy)
        k = np.clip(1 - r / R, 0, 1) ** 2                    # 1 at the center → 0 at the edge
        t = np.radians(angle) * k
        c, s_ = np.cos(t), np.sin(t)
        return _remap(a, cx + dx * c - dy * s_, cy + dx * s_ + dy * c)
    return io._premultiplied(fn)(pim)


def swirl(pim, strength=4.0, radius=30, center_x=50, center_y=50):
    """Swirl: a whirlpool that drags the whole picture into a spiral around the center;
    it turns fastest at the middle and fades out slowly (`radius` % of the shorter side
    sets how far). Negative strength turns the other way."""
    def fn(a):
        h, w = a.shape[:2]
        xs, ys, dx, dy, cx, cy = _grid(w, h, center_x, center_y)
        R = max(1.0, min(w, h) * radius / 100)
        r = np.sqrt(dx * dx + dy * dy)
        t = strength * np.exp(-r / R)                        # radians; never quite stops
        c, s_ = np.cos(t), np.sin(t)
        return _remap(a, cx + dx * c - dy * s_, cy + dx * s_ + dy * c)
    return io._premultiplied(fn)(pim)


STRETCH_DIRECTIONS = ["Down", "Up", "Right", "Left"]


def pixel_stretch(pim, direction="Down", position=50, length=100):
    """Pixel stretch (glitch art): one row (or column) at `position` % is smeared out
    towards the edge, `length` % of the way, as long streaks of its colors."""
    def fn(a):
        h, w = a.shape[:2]
        out = a.copy()
        if direction in ("Down", "Up"):
            p = min(h - 1, int((h - 1) * position / 100))
            if direction == "Down":
                end = p + int((h - p) * length / 100)
                out[p:end] = a[p]
            else:
                start = p - int(p * length / 100)
                out[start:p + 1] = a[p]
        else:
            p = min(w - 1, int((w - 1) * position / 100))
            if direction == "Right":
                end = p + int((w - p) * length / 100)
                out[:, p:end] = a[:, p:p + 1]
            else:
                start = p - int(p * length / 100)
                out[:, start:p + 1] = a[:, p:p + 1]
        return out
    return io._premultiplied(fn)(pim)


FISHEYE_SHAPES = ["Full frame", "Circle"]


def fisheye(pim, strength=60, shape="Full frame"):
    """Fish-eye lens: the middle is magnified and bulges out, the edges are squeezed.
    "Circle" crops to a round image, like a circular fish-eye lens."""
    def fn(a):
        h, w = a.shape[:2]
        xs, ys, dx, dy, cx, cy = _grid(w, h)
        circle = shape == "Circle"
        R = min(cx, cy) if circle else np.hypot(cx, cy)      # radius that maps to itself
        R = max(R, 1.0)
        rn = np.sqrt(dx * dx + dy * dy) / R
        # Equidistant fish-eye: an output radius stands for a view angle; the source
        # radius is that angle's tan, scaled so radius 1 stays at 1.
        th = np.radians(max(1.0, strength) * 0.8)            # up to 80° half view
        src = np.tan(np.minimum(rn, 1.5) * th) / np.tan(th)
        k = np.where(rn > 1e-6, src / np.maximum(rn, 1e-6), 1 / th * np.tan(th) ** -1 * th)
        k = np.where(rn > 1e-6, k, th / np.tan(th))
        out = _remap(a, cx + dx * k, cy + dy * k, "transparent" if circle else "reflect")
        if circle:
            edge = np.clip((1 - rn) * R + 0.5, 0, 1)          # 1-px soft rim
            out = (out.astype(np.float32) * edge[..., None] + 0.5).astype(np.uint8)
        return out
    return io._premultiplied(fn)(pim)


def bulge_pinch(pim, amount=50, radius=40, center_x=50, center_y=50):
    """Bulge (positive) swells the circle around the center like a magnifying glass;
    pinch (negative) squeezes it inwards. Outside the circle nothing moves."""
    def fn(a):
        h, w = a.shape[:2]
        xs, ys, dx, dy, cx, cy = _grid(w, h, center_x, center_y)
        R = max(1.0, min(w, h) * radius / 100)
        rn = np.sqrt(dx * dx + dy * dy) / R
        # source radius = rn^(1+e): e > 0 magnifies the middle, e < 0 shrinks it; at the
        # rim (rn = 1) it is 1 either way, so the edge of the circle doesn't jump.
        e = amount / 100 * (1.0 if amount > 0 else 0.6)
        k = np.where(rn < 1, np.power(np.maximum(rn, 1e-6), e), 1.0)
        return _remap(a, cx + dx * k, cy + dy * k)
    return io._premultiplied(fn)(pim)


CURL_CORNERS = ["Bottom right", "Bottom left", "Top right", "Top left"]


def page_curl(pim, corner="Bottom right", amount=30, radius=8, back="#f4f1ea"):
    """Page curl: a corner of the picture peels up and rolls over, showing the back of
    the page (`back` color). The uncovered area becomes transparent. `amount` is how far
    along the diagonal it is curled; `radius` (% of the shorter side) is the roll's size."""
    def fn(a):
        cv2 = _cv()
        h, w = a.shape[:2]
        xs, ys = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
        right, bottom = "right" in corner, "Bottom" in corner
        C = np.array([w - 1 if right else 0, h - 1 if bottom else 0], np.float32)
        d = np.array([w if right else -w, h if bottom else -h], np.float32)
        d /= np.linalg.norm(d)                                 # from the page towards the corner
        diag = float(np.hypot(w, h))
        R = max(1.0, min(w, h) * radius / 100)
        o = C - d * (amount / 100 * diag)                      # a point on the roll's axis
        # u: distance past the axis, towards the corner. The paper past the axis is
        # wrapped around a cylinder of radius R lying on the axis: paper at distance s
        # goes to angle s/R, seen from above at u = R sin(s/R); after half a turn it lies
        # flat again, upside down, going back over the page (u = πR − s).
        u = (xs - o[0]) * d[0] + (ys - o[1]) * d[1]

        def layer(s, valid):
            """Source pixels for paper distance `s` (where `valid`), as premultiplied RGBA."""
            mx = xs + d[0] * (s - u)
            my = ys + d[1] * (s - u)
            lay = _remap(a, mx, my, "transparent").astype(np.float32)
            lay *= valid[..., None]
            return lay

        def over(top, below):
            return top + below * (1 - top[..., 3:4] / 255)

        flat = a.astype(np.float32) * (u < 0)[..., None]
        uc = np.clip(u / R, -1, 1)
        on_cyl = (u >= 0) & (u <= R)
        phi_f = np.arcsin(uc)                                  # front of the roll: 0..π/2
        front = layer(R * phi_f, on_cyl)
        front[..., :3] *= (1 - 0.45 * (phi_f / (np.pi / 2)) ** 2)[..., None]   # turns away from the light
        phi_b = np.pi - phi_f                                  # back of the roll: π/2..π
        back_c = layer(R * phi_b, on_cyl)
        back_f = layer(np.pi * R - u, u < 0)                   # flap lying back over the page
        paper = _rgb01(back) * 255
        for lay, light in ((back_c, 0.7 + 0.3 * np.sin(phi_b)), (back_f, np.full_like(u, 0.97))):
            # The back of the page: paper color with a faint see-through of the picture.
            al = lay[..., 3:4] / 255
            gray = _luma(lay[..., :3] / np.maximum(al, 1e-3))[..., None]
            lay[..., :3] = (paper * 0.88 + gray * 0.12) * al * light[..., None]
        # The flap casts a soft shadow on the page under it.
        cover = (back_f[..., 3] + back_c[..., 3]) / 255
        shadow = _gauss(np.clip(cover, 0, 1), max(1.0, R * 0.5))
        flat[..., :3] *= (1 - 0.45 * shadow)[..., None]
        out = over(back_f, over(back_c, over(front, flat)))
        out[..., :3] = np.minimum(out[..., :3], out[..., 3:4])
        return np.clip(out + 0.5, 0, 255).astype(np.uint8)
    return io._premultiplied(fn)(pim)


MIRROR_MODES = ["Left → right", "Right → left", "Top → bottom", "Bottom → top", "Four-way", "Kaleidoscope"]


def mirror_warp(pim, mode="Left → right", position=50, segments=6, rotation=0):
    """Mirror: one half of the picture reflected onto the other at `position` %, both
    ways ("Four-way"), or a kaleidoscope of `segments` mirrored wedges around the center."""
    def fn(a):
        h, w = a.shape[:2]
        xs, ys, dx, dy, cx, cy = _grid(w, h, position, position)
        mx, my = xs, ys
        px, py = (w - 1) * position / 100, (h - 1) * position / 100
        if mode in ("Left → right", "Four-way"):
            mx = np.where(xs > px, 2 * px - xs, xs)
        elif mode == "Right → left":
            mx = np.where(xs < px, 2 * px - xs, xs)
        if mode in ("Top → bottom", "Four-way"):
            my = np.where(ys > py, 2 * py - ys, ys)
        elif mode == "Bottom → top":
            my = np.where(ys < py, 2 * py - ys, ys)
        if mode == "Kaleidoscope":
            cx, cy = (w - 1) / 2, (h - 1) / 2
            dx, dy = xs - cx, ys - cy
            r = np.sqrt(dx * dx + dy * dy)
            seg = 2 * np.pi / max(2, int(segments))
            rot = np.radians(rotation)
            t = np.mod(np.arctan2(dy, dx) - rot, seg)
            t = np.where(t > seg / 2, seg - t, t) + rot           # fold every wedge onto the first
            mx, my = cx + r * np.cos(t), cy + r * np.sin(t)
        return _remap(a, mx, my)
    return io._premultiplied(fn)(pim)


GLITCH_STYLES = ["Glitch", "Datamosh"]


def glitch(pim, style="Glitch", amount=50, block=32, shift=12, seed=None):
    """Digital glitch. "Glitch": slices of the picture slide sideways, the red and blue
    channels split apart (`shift` px), a few slices change color. "Datamosh": broken video
    compression — square blocks (`block` px) are dragged along as smears and some turn
    into flat or striped blocks."""
    def fn(a):
        rng = np.random.default_rng(seed)
        h, w = a.shape[:2]
        out = a.copy()
        k = amount / 100
        if style == "Glitch":
            for _ in range(int(4 + 40 * k)):
                y0 = int(rng.integers(0, h))
                hh = int(max(1, block * (0.1 + rng.random() * 2.5)))
                dx = int(rng.normal(0, w * 0.06 * k))
                out[y0:y0 + hh] = np.roll(out[y0:y0 + hh], dx, axis=1)
                if rng.random() < 0.25:                            # some slices change color
                    sl = out[y0:y0 + hh]
                    perm = rng.permutation(3)
                    sl[..., :3] = sl[..., :3][..., perm]
            if shift:
                s = int(shift)
                res = out.copy()
                res[..., 0] = np.roll(out[..., 0], s, axis=1)      # red right, blue left
                res[..., 2] = np.roll(out[..., 2], -s, axis=1)
                np.minimum(res[..., :3], res[..., 3:4], out=res[..., :3])
                out = res
            # faint scan lines
            out[::3, :, :3] = (out[::3, :, :3].astype(np.uint16) * 7 // 8).astype(np.uint8)
            return out
        # Datamosh: walk the blocks in reading order; a "moshed" block copies the block
        # its motion vector points at — from the result so far, so smears get longer.
        b = max(4, int(block))
        rows, cols = (h + b - 1) // b, (w + b - 1) // b
        mv = rng.normal(0, 1, (rows, 2))                          # one motion per block row
        mv = np.cumsum(mv, 0) * 0.3                               # neighbouring rows move alike
        for by in range(rows):
            vx, vy = int(np.clip(round(mv[by, 0]), -2, 2)) * b // 2, int(np.clip(round(mv[by, 1]), -1, 1)) * b // 2
            if vx == 0 and vy == 0:
                vx = b // 2
            hits = rng.random(cols) < k * 0.6
            kinds = rng.random(cols)
            y0 = by * b
            y1 = min(h, y0 + b)
            for bx in np.nonzero(hits)[0]:
                x0 = bx * b
                x1 = min(w, x0 + b)
                sy, sx = y0 - vy, x0 - vx
                if kinds[bx] < 0.75 and 0 <= sy and sy + (y1 - y0) <= h and 0 <= sx and sx + (x1 - x0) <= w:
                    out[y0:y1, x0:x1] = out[sy:sy + y1 - y0, sx:sx + x1 - x0]
                elif kinds[bx] < 0.9:
                    out[y0:y1, x0:x1] = out[y0:y1, x0:x1].reshape(-1, 4).mean(0).astype(np.uint8)   # flat block
                else:
                    out[y0:y1, x0:x1] = out[y0:y0 + 1, x0:x1]       # one row stretched down
        return out
    return io._premultiplied(fn)(pim)


# --------------------------------------------------------------------------- registry
# name: (function, parameter specs) — specs as in widgets.ParamSliders.
EFFECTS = {
    # Artistic / Painting
    "Oil Painting": (oil_painting, [("size", "Brush size", 1, 15, 6, 1), ("levels", "Levels", 4, 40, 20, 1),
                                    ("texture", "Texture %", 0, 100, 30, 1)]),
    "Watercolor": (watercolor, [("size", "Wash size", 2, 30, 6, 1), ("edges", "Dark edges %", 0, 100, 50, 1),
                                ("granulation", "Paper grain %", 0, 100, 40, 1)]),
    "Pencil Sketch": (pencil_sketch, [("size", "Line width", 1, 30, 6, 1), ("darkness", "Darkness", 0, 100, 50, 1),
                                      ("shading", "Shading %", 0, 100, 40, 1),
                                      ("style", "Style", "choice", SKETCH_STYLES, "Gray")]),
    "Charcoal Drawing": (charcoal, [("size", "Stroke size", 1, 30, 5, 1), ("darkness", "Darkness", 0, 100, 60, 1),
                                    ("smudge", "Smudge %", 0, 100, 40, 1), ("grain", "Paper grain %", 0, 100, 50, 1)]),
    "Pastel / Crayon": (pastel_crayon, [("style", "Style", "choice", PASTEL_STYLES, "Pastel"),
                                        ("size", "Stroke size", 1, 30, 6, 1), ("texture", "Texture %", 0, 100, 50, 1),
                                        ("angle", "Stroke angle °", -90, 90, 60, 1)]),
    "Ink Outline": (ink_outline, [("thickness", "Line width", 0.5, 10.0, 2.0, 0.5), ("detail", "Detail %", 0, 100, 50, 1),
                                  ("background", "Background", "choice", INK_BACKGROUNDS, "Image"),
                                  ("ink", "Ink", "color", "#000000")]),
    "Comic / Cartoon": (cartoon, [("style", "Style", "choice", CARTOON_STYLES, "Cartoon"),
                                  ("colors", "Colors", 2, 24, 8, 1), ("smoothness", "Smoothness %", 0, 100, 50, 1),
                                  ("lines", "Line width", 0.5, 10.0, 2.0, 0.5), ("detail", "Line detail %", 0, 100, 50, 1)]),
    "Pop Art": (pop_art, [("style", "Style", "choice", POP_STYLES, "Bold colors"),
                          ("grid", "Copies", "choice", POP_GRIDS, "2 × 2"), ("levels", "Tones", 2, 6, 4, 1)]),
    "Pointillism": (pointillism, [("size", "Dot size", 2, 40, 8, 1), ("coverage", "Coverage %", 50, 150, 100, 1),
                                  ("variation", "Color variation %", 0, 100, 30, 1),
                                  ("background", "Paper", "color", "#f6f1e7")]),
    # Light and Glow
    "Lens Flare": (lens_flare, [("center_x", "Light X %", 0, 100, 25, 1), ("center_y", "Light Y %", 0, 100, 25, 1),
                                ("size", "Size %", 10, 300, 100, 1), ("brightness", "Brightness %", 0, 200, 80, 1),
                                ("color", "Light color", "color", "#ffd8a0")]),
    "Sun Rays / God Rays": (god_rays, [("center_x", "Source X %", -50, 150, 50, 1), ("center_y", "Source Y %", -50, 150, 10, 1),
                                       ("length", "Length %", 5, 95, 60, 1), ("threshold", "Bright areas above %", 0, 100, 70, 1),
                                       ("intensity", "Intensity %", 0, 200, 70, 1), ("color", "Light color", "color", "#fff0c8")]),
    "Glow / Bloom": (glow_bloom, [("radius", "Radius %", 0.2, 20.0, 3.0, 0.1), ("threshold", "Threshold %", 0, 100, 50, 1),
                                  ("intensity", "Intensity %", 0, 200, 60, 1)]),
    "Neon Glow": (neon_glow, [("width", "Line width", 0.5, 10.0, 2.0, 0.5), ("glow", "Glow size %", 0.2, 10.0, 2.0, 0.1),
                              ("darkness", "Darken picture %", 0, 100, 80, 1),
                              ("mode", "Colors", "choice", NEON_COLORS, "Image colors"), ("color", "Color", "color", "#00f0ff")]),
    "Spotlight": (spotlight, [("center_x", "Center X %", 0, 100, 50, 1), ("center_y", "Center Y %", 0, 100, 45, 1),
                              ("size", "Size %", 5, 150, 40, 1), ("softness", "Softness %", 0, 100, 50, 1),
                              ("darkness", "Darkness %", 0, 100, 75, 1), ("color", "Light color", "color", "#fff2d8")]),
    "Glare Effect": (glare, [("threshold", "Highlights above %", 0, 100, 85, 1), ("length", "Ray length %", 1, 50, 10, 1),
                             ("points", "Points", "choice", GLARE_POINTS, "4"), ("angle", "Angle °", 0, 180, 45, 1),
                             ("intensity", "Intensity %", 0, 200, 60, 1)]),
    "Light Leak": (light_leak, [("style", "Colors", "choice", list(LEAK_STYLES), "Warm"),
                                ("side", "From", "choice", LEAK_SIDES, "Left"), ("amount", "Amount %", 0, 150, 60, 1),
                                ("size", "Size %", 10, 150, 50, 1)]),
    # Distortion
    "Ripple / Water Waves": (ripple, [("style", "Style", "choice", RIPPLE_STYLES, "Ripples"),
                                      ("amplitude", "Amplitude %", 0.1, 5.0, 1.0, 0.1),
                                      ("wavelength", "Wavelength %", 1.0, 50.0, 6.0, 0.5),
                                      ("center_x", "Center X %", 0, 100, 50, 1), ("center_y", "Center Y %", 0, 100, 50, 1),
                                      ("angle", "Wave angle °", -180, 180, 90, 1), ("shading", "Shading %", 0, 100, 30, 1)]),
    "Twirl": (twirl, [("angle", "Angle °", -720, 720, 180, 5), ("radius", "Radius %", 5, 150, 40, 1),
                      ("center_x", "Center X %", 0, 100, 50, 1), ("center_y", "Center Y %", 0, 100, 50, 1)]),
    "Swirl": (swirl, [("strength", "Strength", -15.0, 15.0, 4.0, 0.5), ("radius", "Radius %", 5, 150, 30, 1),
                      ("center_x", "Center X %", 0, 100, 50, 1), ("center_y", "Center Y %", 0, 100, 50, 1)]),
    "Pixel Stretch": (pixel_stretch, [("direction", "Direction", "choice", STRETCH_DIRECTIONS, "Down"),
                                      ("position", "Position %", 0, 100, 50, 1), ("length", "Length %", 1, 100, 100, 1)]),
    "Fish-eye": (fisheye, [("strength", "Strength %", 1, 100, 60, 1), ("shape", "Shape", "choice", FISHEYE_SHAPES, "Full frame")]),
    "Bulge / Pinch": (bulge_pinch, [("amount", "Pinch ↔ bulge", -100, 100, 50, 1), ("radius", "Radius %", 5, 150, 40, 1),
                                    ("center_x", "Center X %", 0, 100, 50, 1), ("center_y", "Center Y %", 0, 100, 50, 1)]),
    "Page Curl": (page_curl, [("corner", "Corner", "choice", CURL_CORNERS, "Bottom right"),
                              ("amount", "Amount %", 5, 90, 30, 1), ("radius", "Roll size %", 1, 30, 8, 1),
                              ("back", "Back of page", "color", "#f4f1ea")]),
    "Mirror Warp": (mirror_warp, [("mode", "Mirror", "choice", MIRROR_MODES, "Left → right"),
                                  ("position", "Mirror line %", 0, 100, 50, 1), ("segments", "Kaleidoscope pieces", 2, 24, 6, 1),
                                  ("rotation", "Kaleidoscope turn °", 0, 360, 0, 1)]),
    "Glitch / Datamosh": (glitch, [("style", "Style", "choice", GLITCH_STYLES, "Glitch"), ("amount", "Amount %", 0, 100, 50, 1),
                                   ("block", "Block size", 4, 128, 32, 1), ("shift", "Color split px", 0, 100, 12, 1)]),
    # Older effects (until their groups replace them)
    "Pixelate": (io.pixelate, [("block", "Block size", 2, 128, 8, 1)]),
    "Add Noise": (io.add_noise, [("amount", "Amount", 1, 128, 25, 1)]),
    "Vignette": (io.vignette, [("strength", "Strength", 0.1, 1.0, 0.6, 0.05)]),
}

# How the Effects panel and the Filters ▸ Effects menu group them; anything not listed
# goes to "Other" (see imageops.grouped).
EFFECT_GROUPS = {
    "Artistic / Painting": ["Oil Painting", "Watercolor", "Pencil Sketch", "Charcoal Drawing", "Pastel / Crayon",
                            "Ink Outline", "Comic / Cartoon", "Pop Art", "Pointillism"],
    "Light and Glow": ["Lens Flare", "Sun Rays / God Rays", "Glow / Bloom", "Neon Glow", "Spotlight", "Glare Effect",
                       "Light Leak"],
    "Distortion": ["Ripple / Water Waves", "Twirl", "Swirl", "Pixel Stretch", "Fish-eye", "Bulge / Pinch", "Page Curl",
                   "Mirror Warp", "Glitch / Datamosh"],
}
