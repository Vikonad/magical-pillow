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
}
