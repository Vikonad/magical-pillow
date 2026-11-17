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
    def paint(a8, q, r, n):
        """The two counting passes on one piece of the image (see fn)."""
        cv2 = _cv()
        k = (2 * r + 1, 2 * r + 1)
        # A window sum fits in 16 bits up to radius 7 (15² × 255); bigger needs floats.
        depth = cv2.CV_16U if r <= 7 else cv2.CV_32F
        # Pass 1: the most common level in each window (only counts: cheap).
        best = np.zeros(q.shape, np.float32 if depth == cv2.CV_32F else np.uint16)
        mode = np.zeros(q.shape, np.uint8)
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
        return total.astype(np.float32) / np.maximum(best, 1).astype(np.float32)[..., None]

    def fn(a8):
        cv2 = _cv()
        r = max(1, int(size))
        n = max(2, int(levels))
        lum = cv2.cvtColor(a8, cv2.COLOR_RGB2GRAY)
        q = (lum.astype(np.uint16) * n // 256).astype(np.uint8)
        # The passes run in strips on several threads (2n box filters over the whole
        # image were 3.5 s on 6000×4000). A window reaches r rows up and down, so each
        # strip is computed with r extra rows on both sides and only its own rows are
        # kept: exactly the same pixels as one big pass. At the image's top and bottom
        # the strip starts at the real edge, so BORDER_REFLECT sees the same rows too.
        h = a8.shape[0]
        out = np.empty(a8.shape, np.float32)

        def strip(y0, y1):
            t0, t1 = max(0, y0 - r), min(h, y1 + r)
            out[y0:y1] = paint(a8[t0:t1], q[t0:t1], r, n)[y0 - t0:y1 - t0]
        io._in_strips(h, strip)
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
        h, w = a.shape[:2]
        right, bottom = "right" in corner, "Bottom" in corner
        C = np.array([w - 1 if right else 0, h - 1 if bottom else 0], np.float32)
        d = np.array([w if right else -w, h if bottom else -h], np.float32)
        d /= np.linalg.norm(d)                                 # from the page towards the corner
        diag = float(np.hypot(w, h))
        R = max(1.0, min(w, h) * radius / 100)
        o = C - d * (amount / 100 * diag)                      # a point on the roll's axis
        sigma = max(1.0, R * 0.5)                              # the shadow's blur
        # u: distance past the axis, towards the corner. The paper past the axis is
        # wrapped around a cylinder of radius R lying on the axis: paper at distance s
        # goes to angle s/R, seen from above at u = R sin(s/R); after half a turn it lies
        # flat again, upside down, going back over the page (u = πR − s).
        # u = ux[x] + uy[y], the same float32 values as computing it per pixel.
        ux = (np.arange(w, dtype=np.float32) - o[0]) * d[0]
        uy = (np.arange(h, dtype=np.float32) - o[1]) * d[1]

        # Only the part of the picture the curl can reach changes: the roll and the flap
        # (u ≥ πR − longest paper past the axis) plus the reach of the flap's blurred
        # shadow. Everything else comes out exactly as it went in, so it is skipped.
        reach = min(0.0, np.pi * R - float(ux.max() + uy.max())) - (4 * sigma + 2)
        cols = np.nonzero(ux + uy.max() >= reach)[0]
        rows = np.nonzero(uy + ux.max() >= reach)[0]
        out = a.copy()
        if len(cols) == 0 or len(rows) == 0:
            return out
        x0, x1, y0, y1 = int(cols[0]), int(cols[-1]) + 1, int(rows[0]), int(rows[-1]) + 1
        alpha = np.ascontiguousarray(a[..., 3])

        def geometry(ya, yb):
            """Pixel coordinates, u and roll angles for box rows ya..yb (image rows)."""
            xs = np.broadcast_to(np.arange(x0, x1, dtype=np.float32), (yb - ya, x1 - x0))
            ys = np.broadcast_to(np.arange(ya, yb, dtype=np.float32)[:, None], (yb - ya, x1 - x0))
            u = ux[x0:x1][None, :] + uy[ya:yb][:, None]
            phi_f = np.arcsin(np.clip(u / R, -1, 1))           # front of the roll: 0..π/2
            return xs, ys, u, (u >= 0) & (u <= R), phi_f, np.pi - phi_f   # back: π/2..π

        def source(src, xs, ys, u, s, valid):
            """Pixels of `src` for paper distance `s` (where `valid`)."""
            lay = _remap(src, xs + d[0] * (s - u), ys + d[1] * (s - u), "transparent").astype(np.float32)
            lay *= valid[..., None] if lay.ndim == 3 else valid
            return lay

        # Pass 1: how much the flap and the back of the roll cover each pixel (alpha only).
        cover = np.empty((y1 - y0, x1 - x0), np.float32)

        def cover_part(ya, yb):
            ya, yb = ya + y0, yb + y0
            xs, ys, u, on_cyl, _phi_f, phi_b = geometry(ya, yb)
            back_c = source(alpha, xs, ys, u, R * phi_b, on_cyl)
            back_f = source(alpha, xs, ys, u, np.pi * R - u, u < 0)
            cover[ya - y0:yb - y0] = (back_f + back_c) / 255
        io._in_strips(y1 - y0, cover_part)
        # Pass 2: the flap casts a soft shadow on the page under it (needs the whole area).
        shadow = _soft_blur(np.clip(cover, 0, 1), sigma)
        paper = _rgb01(back) * 255

        def over(top, below):
            return top + below * (1 - top[..., 3:4] / 255)

        # Pass 3: the picture, in strips.
        def part(ya, yb):
            ya, yb = ya + y0, yb + y0
            xs, ys, u, on_cyl, phi_f, phi_b = geometry(ya, yb)
            flat = a[ya:yb, x0:x1].astype(np.float32) * (u < 0)[..., None]
            front = source(a, xs, ys, u, R * phi_f, on_cyl)
            front[..., :3] *= (1 - 0.45 * (phi_f / (np.pi / 2)) ** 2)[..., None]   # turns away from the light
            back_c = source(a, xs, ys, u, R * phi_b, on_cyl)
            back_f = source(a, xs, ys, u, np.pi * R - u, u < 0)   # flap lying back over the page
            for lay, light in ((back_c, 0.7 + 0.3 * np.sin(phi_b)), (back_f, np.full_like(u, 0.97))):
                # The back of the page: paper color with a faint see-through of the picture.
                al = lay[..., 3:4] / 255
                gray = _luma(lay[..., :3] / np.maximum(al, 1e-3))[..., None]
                lay[..., :3] = (paper * 0.88 + gray * 0.12) * al * light[..., None]
            flat[..., :3] *= (1 - 0.45 * shadow[ya - y0:yb - y0])[..., None]
            res = over(back_f, over(back_c, over(front, flat)))
            res[..., :3] = np.minimum(res[..., :3], res[..., 3:4])
            out[ya:yb, x0:x1] = np.clip(res + 0.5, 0, 255).astype(np.uint8)
        io._in_strips(y1 - y0, part)
        return out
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


# --------------------------------------------------------------------------- texture and pattern
# Surface textures (paper, canvas) are height maps lit from one side (`_relief`); patterns
# (dots, hatching, stitches) are drawn from each pixel's position in a repeating cell.
# Weather and cracks are drawn shape by shape (cv2.circle / cv2.line) from the seed.
# Sizes that should look the same on a small and a big image use `unit` = the shorter
# side / 1000 (so "size 10" is 1 % of the shorter side).

def _relief(height, light=135, strength=0.1):
    """Shading of a bumpy surface lit from `light` degrees (0 = from the right, 90 = from
    the top): 1 on flat parts, brighter on slopes that face the light, darker on the
    others. The slopes are scaled so their spread (std) is 1: `strength` is then simply
    how much the shading varies (0.1 = about ±10 %), whatever the height map's units."""
    cv2 = _cv()
    gx = cv2.Sobel(height, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(height, cv2.CV_32F, 0, 1, ksize=3)
    t = np.radians(light)
    # a slope rising away from the light faces it: brighter
    s = gx * np.float32(np.cos(t)) - gy * np.float32(np.sin(t))
    s /= max(float(np.sqrt((gx * gx + gy * gy).mean() / 2)), 1e-6)
    return 1 - strength * s


def _unit(w, h):
    return max(min(w, h), 1) / 1000


def _kernel_shape(radius, shape):
    """Normalized blur kernel shaped like the lens aperture (circle, hexagon, heart, star),
    drawn 4× larger and shrunk so its edge is smooth."""
    cv2 = _cv()
    r = max(1.0, float(radius))
    size = 2 * int(np.ceil(r)) + 1
    big = size * 4
    k = np.zeros((big, big), np.float32)
    c = big / 2
    R = r * 4
    if shape == "Circle":
        cv2.circle(k, (round(c * 16), round(c * 16)), round(R * 16), 1.0, -1, cv2.LINE_AA, shift=4)
    else:
        t = np.linspace(0, 2 * np.pi, 120, endpoint=False)
        if shape == "Hexagon":
            t = np.radians(np.arange(6) * 60 + 30)
            px, py = np.cos(t), np.sin(t)
        elif shape == "Star":
            t = np.radians(np.arange(10) * 36 - 90)
            rr = np.where(np.arange(10) % 2 == 0, 1.0, 0.45)
            px, py = rr * np.cos(t), rr * np.sin(t)
        else:                                                   # heart (classic curve), point down
            px = 16 * np.sin(t) ** 3 / 17
            py = -(13 * np.cos(t) - 5 * np.cos(2 * t) - 2 * np.cos(3 * t) - np.cos(4 * t)) / 17 + 0.1
        pts = np.stack([c + px * R, c + py * R], 1)
        cv2.fillPoly(k, [np.round(pts * 16).astype(np.int32)], 1.0, cv2.LINE_AA, shift=4)
    k = cv2.resize(k, (size, size), interpolation=cv2.INTER_AREA)
    return k / max(float(k.sum()), 1e-6)


HALFTONE_STYLES = ["Black ink", "CMYK", "Color dots"]


def halftone_dots(pim, style="Black ink", size=10, angle=45, paper="#ffffff"):
    """Halftone: the picture printed as dots, bigger where it's darker — like newspapers
    and old comics. "CMYK" prints cyan, magenta, yellow and black screens at four angles
    (the rosette pattern of color printing); "Color dots" uses the picture's own colors.
    `size` is the distance between dots in px."""
    def fn(a):
        pc = _rgb01(paper)
        cell = max(2.0, float(size))
        if style == "CMYK":
            cmy = 1 - a
            k = cmy.min(-1)
            cmy = (cmy - k[..., None]) / np.maximum(1 - k, 1e-3)[..., None]
            out = np.broadcast_to(pc, a.shape).copy()
            # (amount of ink, screen angle, which RGB channels the ink absorbs)
            for amt, ang, ch in ((cmy[..., 0], 15, [0]), (cmy[..., 1], 75, [1]), (cmy[..., 2], 0, [2]),
                                 (k, 45, [0, 1, 2])):
                cov = _halftone(1 - amt, cell, ang + angle - 45)
                for c in ch:
                    out[..., c] *= 1 - cov
            return out
        cov = _halftone(_luma(a), cell, angle)[..., None]
        if style == "Color dots":
            ink = _gauss(a, cell / 2) * 0.85
        else:
            ink = np.zeros(3, np.float32)
        return pc * (1 - cov) + ink * cov
    return _rgb_image(fn)(pim)


HATCH_STYLES = ["Ink", "Pencil"]
HATCH_BACKGROUNDS = ["White paper", "Image colors"]


def hatch_shading(pim, spacing=6, layers=3, angle=45, style="Ink", background="White paper", seed=None):
    """Hatching: shading drawn with parallel lines, like an engraving or a pen drawing.
    Light areas stay blank; darker areas get thicker lines, then a second set of lines
    across them (cross-hatching), then more. `spacing` is the gap between lines in px."""
    def fn(a):
        rng = np.random.default_rng(seed)
        h, w = a.shape[:2]
        sp = max(2.0, float(spacing))
        dark = 1 - _gauss(_luma(a), sp * 0.4)
        xs = np.arange(w, dtype=np.float32)[None, :]
        ys = np.arange(h, dtype=np.float32)[:, None]
        pencil = style == "Pencil"
        # lines wobble a little, like drawn by hand (more for pencil)
        wobble = _noise_field(rng, h, w, sp * 10) * sp * (0.25 if pencil else 0.08)
        ink = np.zeros((h, w), np.float32)
        for i, (turn, start) in enumerate(zip((0, 90, 45, -45), (0.15, 0.4, 0.6, 0.78))):
            if i >= layers:
                break
            t = np.radians(angle + turn)
            u = (xs * np.float32(np.cos(t)) + ys * np.float32(np.sin(t)) + wobble) / sp
            d = np.abs(u - np.round(u))                          # 0 on a line, 0.5 between lines
            amt = np.clip((dark - start) / (1 - start), 0, 1)
            half = 0.04 + 0.3 * amt                              # darker → thicker line
            soft = 0.8 if pencil else 0.5
            cov = np.clip((half - d) * sp / soft + 0.5, 0, 1) * _smoothstep(start, start + 0.08, dark)
            if pencil:
                cov *= np.clip(0.65 + 0.35 * _streaks(rng, h, w, sp * 3, angle + turn), 0, 1)
            np.maximum(ink, cov, out=ink)
        ink = ink[..., None]
        if background == "Image colors":
            base = 1 - (1 - _gauss(a, 1.0)) * 0.45                 # light washes of the colors
            line = a * 0.3
        else:
            base = np.full_like(a, 0.98)
            line = np.float32(0.25 if pencil else 0.05)
        return base * (1 - ink) + line * ink
    return _rgb_image(fn)(pim)


PAPER_TYPES = ["Fine grain", "Watercolor (rough)", "Handmade (fibers)", "Crumpled"]


def paper_texture(pim, paper="Fine grain", strength=50, scale=100, color="#f3ead6", tint=30, light=135, seed=None):
    """Lays the picture on paper: the bumps of the paper catch the light from one side
    (`light`, degrees). `tint` mixes in the paper's color (multiply), for an aged or
    colored paper. `scale` (%) makes the paper's grain bigger or smaller."""
    def fn(a):
        rng = np.random.default_rng(seed)
        h, w = a.shape[:2]
        s = max(0.3, scale / 100 * max(1.0, _unit(w, h) * 1.5))   # grain grows a little with the image
        nf = lambda size: _noise_field(rng, h, w, size * s) * size * s
        if paper == "Fine grain":
            hgt = 0.5 * nf(1.2) + 0.25 * nf(4) + 0.1 * nf(16)
            shade_tex = 0
        elif paper == "Watercolor (rough)":
            # cold-press paper: rounded pits and bumps of several sizes
            hgt = 0.35 * nf(3) + 0.3 * nf(8) + 0.12 * nf(24) + 0.3 * nf(1.2)
            shade_tex = 0
        elif paper == "Handmade (fibers)":
            hgt = 0.4 * nf(1.5) + 0.15 * nf(10)
            fib = np.zeros((h, w), np.float32)
            for _ in range(5):
                st = _streaks(rng, h, w, 25 * s, rng.uniform(0, 180))
                np.maximum(fib, _smoothstep(2.0, 3.2, st), out=fib)
            hgt += fib * 1.5 * s
            shade_tex = fib * 0.06                              # fibers are a bit lighter
        else:                                                   # crumpled: sharp creases
            big = 1 - np.abs(_noise_field(rng, h, w, 80 * s))
            mid = 1 - np.abs(_noise_field(rng, h, w, 30 * s))
            hgt = (big * 30 + mid * 10) * s + 0.4 * nf(1.5)
            shade_tex = 0
        shade = _relief(hgt, light, strength / 100 * (0.3 if paper == "Crumpled" else 0.2)) + shade_tex
        paper_col = 1 - tint / 100 * (1 - _rgb01(color))
        return a * paper_col * shade[..., None]
    return _rgb_image(fn)(pim)


def canvas_texture(pim, weave=4.0, strength=50, irregular=40, light=135, seed=None):
    """Painter's canvas: the picture on a woven fabric of threads going over and under each
    other, lit from one side. `weave` is the thread width in px; `irregular` (%) makes the
    threads uneven like real linen instead of a perfect grid."""
    def fn(a):
        rng = np.random.default_rng(seed)
        h, w = a.shape[:2]
        tw = max(1.5, float(weave))
        k = irregular / 100
        xs = np.arange(w, dtype=np.float32)[None, :] + _noise_field(rng, h, w, tw * 15) * tw * 0.35 * k
        ys = np.arange(h, dtype=np.float32)[:, None] + _noise_field(rng, h, w, tw * 15) * tw * 0.35 * k
        u, v = xs / tw, ys / tw
        iu, iv = np.floor(u), np.floor(v)
        fu, fv = u - iu, v - iv
        # plain weave: the vertical thread is on top where (column + row) is even
        over = (iu + iv) % 2 == 0
        warp = np.sin(np.pi * fu) * (0.55 + 0.45 * np.sin(np.pi * fv))
        weft = np.sin(np.pi * fv) * (0.55 + 0.45 * np.sin(np.pi * fu))
        hgt = np.where(over, warp, weft).astype(np.float32)
        # thicker and thinner bits along the threads (slubs) and fine fiber fuzz
        hgt *= 1 + 0.3 * k * _noise_field(rng, h, w, tw * 6)
        hgt += 0.12 * _noise_field(rng, h, w, 1.0)
        shade = _relief(hgt, light, strength / 100 * 0.3)
        # the gaps between threads are a little dark
        shade *= 1 - strength / 100 * 0.25 * (1 - _smoothstep(0.0, 0.35, hgt))
        return a * shade[..., None]
    return _rgb_image(fn)(pim)


EMBROIDERY_STYLES = ["Cross-stitch", "Satin stitch"]


def _nearest_index(a, palette):
    """Index of the closest palette color for every pixel (in strips, to save memory)."""
    out = np.empty(a.shape[:2], np.uint8)
    for y in range(0, a.shape[0], 256):
        s = a[y:y + 256]
        out[y:y + 256] = ((s[..., None, :] - palette) ** 2).sum(-1).argmin(-1)
    return out


def embroidery(pim, style="Cross-stitch", stitch=16, colors=12, fabric="#efe8d6"):
    """Embroidery: the picture sewn in a few thread colors. "Cross-stitch": one X per
    square of the fabric grid (`stitch` px), on Aida cloth with its holes. "Satin
    stitch": each color area filled with long, shiny parallel stitches, each area in
    its own direction, with a dark outline."""
    def fn(a):
        cv2 = _cv()
        h, w = a.shape[:2]
        s = max(3, int(stitch))
        if style == "Cross-stitch":
            gw, gh = (w + s - 1) // s, (h + s - 1) // s
            small = cv2.resize(a, (gw, gh), interpolation=cv2.INTER_AREA)
            pal = _kmeans_palette(small, colors)
            cells = _nearest_color(small, pal)
            col = np.repeat(np.repeat(cells, s, 0), s, 1)[:h, :w]
            fx = ((np.arange(w) % s + 0.5) / s).astype(np.float32)[None, :]
            fy = ((np.arange(h) % s + 0.5) / s).astype(np.float32)[:, None]
            # fabric: a woven look and a hole at each grid corner
            fab = _rgb01(fabric)
            weave = 0.96 + 0.04 * np.sin(fx * np.pi * 6) * np.sin(fy * np.pi * 6)
            corner = np.sqrt(np.minimum(fx, 1 - fx) ** 2 + np.minimum(fy, 1 - fy) ** 2)
            hole = 1 - 0.45 * (1 - _smoothstep(0.08, 0.16, corner))
            out = fab * (weave * hole)[..., None]
            half = 0.23                                         # thread half-width, in cells
            for i, (across, along) in enumerate(((np.abs(fx - fy), fx + fy), (np.abs(fx + fy - 1), fx - fy))):
                d = across / np.sqrt(2)
                cov = np.clip((half - d) * s + 0.5, 0, 1)
                cov *= _smoothstep(0.05, 0.14, corner)              # threads go into the holes
                prof = np.sqrt(np.clip(1 - d / half, 0, 1))         # round thread: light on top
                twist = 0.93 + 0.07 * np.sin((along * 2.5 - d * 6) * np.pi * 2)   # twisted strands
                shade = (0.7 + 0.4 * prof) * twist * (0.88 if i == 0 else 1.0)   # bottom thread darker
                thread = col * shade[..., None] + (0.15 * prof ** 6)[..., None]
                out = out * (1 - cov[..., None]) + thread * cov[..., None]
            return out
        # Satin stitch: color areas from a smoothed copy, cleaned up with a median filter
        # (worked out on a half-size copy: the bilateral smoothing is the slow part)
        hw_, hh_ = max(1, w // 2), max(1, h // 2)
        sm = _smooth_colors(cv2.resize(a, (hw_, hh_), interpolation=cv2.INTER_AREA), 60)
        pal = _kmeans_palette(sm, colors)
        lab = cv2.resize(_nearest_index(sm, pal), (w, h), interpolation=cv2.INTER_NEAREST)
        lab = cv2.medianBlur(lab, 5 if s < 12 else 7)
        angles = np.radians(np.float32(30) + np.arange(len(pal), dtype=np.float32) * 67)
        t = angles[lab]
        xs = np.arange(w, dtype=np.float32)[None, :]
        ys = np.arange(h, dtype=np.float32)[:, None]
        tw = max(1.5, s * 0.45)                                 # thread width
        u = (xs * np.cos(t) + ys * np.sin(t)) / tw
        row = np.floor(u)
        # each thread row is a run of stitches `stitch × 3` long, starting at a random spot
        off = np.modf(np.sin(row * 12.9898) * 43758.5453)[0]
        v = (-xs * np.sin(t) + ys * np.cos(t)) / (s * 3) + off
        fu, fv = u - row, v - np.floor(v)
        prof = np.sqrt(np.clip(np.sin(np.pi * fu), 0, 1))
        ends = _smoothstep(0, 0.06, fv) * _smoothstep(0, 0.06, 1 - fv)
        shade = 0.68 + 0.37 * prof * (0.75 + 0.25 * ends)
        out = pal[lab] * shade[..., None] + (0.22 * prof ** 8 * ends)[..., None]
        k = np.ones((3, 3), np.uint8)
        edge = (cv2.dilate(lab, k) != cv2.erode(lab, k)).astype(np.float32)
        edge = _gauss(edge, max(0.6, tw * 0.3))
        return out * (1 - 0.6 * np.clip(edge * 1.5, 0, 1))[..., None]
    return _rgb_image(fn)(pim)


def cracked_glass(pim, center_x=50, center_y=50, cracks=18, size=60, shift=4.0, lines=70, seed=None):
    """Broken glass in front of the picture: cracks run out from the point of impact
    (center X/Y), joined by rings like a spider web. Each piece of glass bends the picture
    a little differently (`shift`), and the cracks catch the light (`lines`). `size` is
    the radius of the broken area in % of the shorter side."""
    def fn(a):
        cv2 = _cv()
        rng = np.random.default_rng(seed)
        h, w = a.shape[:2]
        unit = _unit(w, h)
        cx, cy = (w - 1) * center_x / 100, (h - 1) * center_y / 100
        R = max(4.0, min(w, h) * size / 100)
        n = max(3, int(cracks))
        steps = 24
        step = R / steps
        # radial cracks: wobbly lines from the center, of random length
        rays = []
        for i in range(n):
            ang = 2 * np.pi * (i + rng.uniform(-0.35, 0.35)) / n
            reach = int(steps * rng.uniform(0.6, 1.6))
            dirs = ang + np.cumsum(rng.normal(0, 0.06, reach))
            px = cx + np.concatenate([[0], np.cumsum(np.cos(dirs) * step)])
            py = cy + np.concatenate([[0], np.cumsum(np.sin(dirs) * step)])
            rays.append(np.stack([px, py], 1))
        mask = np.zeros((h, w), np.uint8)
        lw = max(1, round(unit * 0.7))
        polys = list(rays)
        # rings between neighbouring cracks: closer together near the center
        ring = 1.5
        while ring < steps * 1.3:
            p_link = 0.9 - 0.5 * ring / steps
            for i in range(n):
                a1, a2 = rays[i], rays[(i + 1) % n]
                k1 = int(ring * rng.uniform(0.85, 1.15))
                k2 = int(ring * rng.uniform(0.85, 1.15))
                if k1 < len(a1) and k2 < len(a2) and rng.random() < p_link:
                    p1, p2 = a1[k1], a2[k2]
                    mid = (p1 + p2) / 2
                    mid += (np.array([cx, cy]) - mid) * rng.uniform(0.02, 0.12)   # rings sag inwards
                    polys.append(np.stack([p1, mid, p2]))
            ring *= 1.55
        # a few short splinters right at the impact
        for _ in range(n):
            ang = rng.uniform(0, 2 * np.pi)
            r0, r1 = rng.uniform(0, 0.5) * step, rng.uniform(0.6, 2.5) * step
            polys.append(np.array([[cx + np.cos(ang) * r0, cy + np.sin(ang) * r0],
                                   [cx + np.cos(ang) * r1, cy + np.sin(ang) * r1]]))
        cv2.polylines(mask, [np.round(p * 16).astype(np.int32) for p in polys], False, 255, lw, cv2.LINE_AA, shift=4)
        # pieces of glass = areas the cracks enclose; each one shifts the picture a bit
        count, labels = cv2.connectedComponents((mask < 128).astype(np.uint8), connectivity=4)
        sh = shift * unit * 2
        off = rng.normal(0, sh, (count, 2)).astype(np.float32)
        gain = (1 + rng.normal(0, 0.035, count)).astype(np.float32)
        off[0], gain[0] = 0, 1                                  # label 0: the cracks themselves
        biggest = np.bincount(labels.ravel()).argmax()
        off[biggest], gain[biggest] = 0, 1                      # the unbroken glass stays put
        xs, ys = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
        out = cv2.remap(a, xs + off[labels, 0], ys + off[labels, 1], cv2.INTER_LINEAR,
                        borderMode=cv2.BORDER_REFLECT) * gain[labels][..., None]
        # cracks: a bright edge with a dark shadow next to it, and a faint glow
        m = mask.astype(np.float32) / 255
        shadow = np.roll(m, (lw, lw), (0, 1))
        k = lines / 100
        out *= (1 - 0.5 * k * np.clip(shadow - m, 0, 1))[..., None]
        light = (m * 0.75 + _gauss(m, 2 * lw) * 0.3) * k
        return _screen(out, light[..., None])
    return _rgb_image(fn)(pim)


def snow(pim, amount=50, size=50, depth=50, wind=0, motion=0, haze=15, seed=None):
    """Falling snow: flakes in three layers — many small ones far away, bigger soft
    out-of-focus ones close to the camera (`depth` blurs them). `wind` tilts the fall
    (degrees) and `motion` streaks the flakes as with a slow shutter. `haze` adds a
    wintry white mist."""
    def fn(a):
        cv2 = _cv()
        rng = np.random.default_rng(seed)
        h, w = a.shape[:2]
        unit = _unit(w, h)
        mp = w * h / 1e6
        light = np.zeros((h, w), np.float32)
        # (flakes per megapixel at amount 50, radius × size, blur, brightness)
        for density, rad, blur, bright in ((900, 1.0, 0.25, 0.6), (250, 2.2, 0.5, 0.8), (40, 5.0, 1.0, 0.85)):
            layer = np.zeros((h, w), np.float32)
            n = int(density * mp * amount / 50)
            if n == 0:
                continue
            xs = rng.uniform(0, w, n)
            ys = rng.uniform(0, h, n)
            rs = rad * size / 50 * unit * rng.uniform(0.6, 1.4, n)
            vs = bright * rng.uniform(0.6, 1.0, n)
            for x, y, r, v in zip(xs, ys, rs, vs):
                cv2.circle(layer, (int(x * 16), int(y * 16)), max(1, int(r * 16)), float(v), -1, cv2.LINE_AA, shift=4)
            sig = (depth / 100) * blur * rad * size / 50 * unit * 1.5
            if sig > 0.3:
                layer = _gauss(layer, sig) * (1 + 0.4 * depth / 100 * blur)   # soft discs stay visible
            if motion > 0:
                ln = motion / 100 * min(w, h) * 0.03 * rad
                if ln >= 2:
                    layer = cv2.filter2D(layer, -1, _line_kernel(ln, 90 - wind), borderType=cv2.BORDER_REFLECT)
            light += layer
        base = a * (1 - haze / 100 * 0.5) + np.float32(0.92) * haze / 100 * 0.5
        return _screen(base, light[..., None])
    return _rgb_image(fn)(pim)


def rain(pim, amount=50, length=6, angle=10, brightness=50, darken=25, seed=None):
    """Rain: thin streaks of falling drops in three layers (far, middle, near), and a
    darker, cooler, wet-weather mood (`darken`). `angle` tilts the rain from vertical;
    `length` is the streak length in % of the shorter side."""
    def fn(a):
        cv2 = _cv()
        rng = np.random.default_rng(seed)
        h, w = a.shape[:2]
        unit = _unit(w, h)
        mp = w * h / 1e6
        t = np.radians(angle)
        light = np.zeros((h, w), np.float32)
        # (drops per megapixel at amount 50, length ×, line width ×, blur, brightness)
        for density, lmul, wid, blur, bright in ((1200, 0.5, 0.8, 0.5, 0.25), (350, 1.0, 1.2, 0.7, 0.4),
                                                 (60, 1.8, 2.5, 1.2, 0.5)):
            layer = np.zeros((h, w), np.float32)
            n = int(density * mp * amount / 50)
            if n == 0:
                continue
            ln = length / 100 * min(w, h) * lmul * rng.uniform(0.7, 1.3, n)
            x0 = rng.uniform(-0.2 * w, 1.2 * w, n)
            y0 = rng.uniform(-0.2 * h, h, n)
            x1, y1 = x0 + np.sin(t) * ln, y0 + np.cos(t) * ln
            vs = bright * rng.uniform(0.5, 1.0, n)
            th = max(1, round(wid * unit))
            for p0x, p0y, p1x, p1y, v in zip(x0, y0, x1, y1, vs):
                cv2.line(layer, (int(p0x * 16), int(p0y * 16)), (int(p1x * 16), int(p1y * 16)), float(v), th,
                         cv2.LINE_AA, shift=4)
            sig = blur * wid * unit
            if sig > 0.3:
                layer = _gauss(layer, sig)
            light += layer
        k = darken / 100
        base = a * (1 - 0.5 * k) * (1 + k * np.float32([-0.08, -0.02, 0.06]))   # darker and bluer
        return _screen(base, light[..., None] * np.float32([0.85, 0.9, 1.0]) * (brightness / 50))
    return _rgb_image(fn)(pim)


BOKEH_SHAPES = ["Circle", "Hexagon", "Heart", "Star"]


def bokeh_blur(pim, center_x=50, center_y=50, focus=25, transition=40, blur=2.0, highlights=50, shape="Circle"):
    """Bokeh background blur: the picture stays sharp in a round area around (center X,
    center Y) and melts into a soft, out-of-focus background; bright points turn into
    discs (or hexagons, hearts, stars) like a fast camera lens. `focus` and `blur` are in
    % of the shorter side; `transition` is how gradually the blur starts."""
    def fn(a):
        cv2 = _cv()
        h, w = a.shape[:2]
        r = max(1.0, min(w, h) * blur / 100)
        f = max(1.0, r / 14)                                    # blur a smaller copy if the blur is big
        sw, sh = max(1, round(w / f)), max(1, round(h / f))
        lin = a ** 2.2                                          # light adds up in linear light
        bright = _smoothstep(0.7, 1.0, _luma(a)) ** 2
        lin_b = lin * (1 + highlights / 100 * 6 * bright)[..., None]
        small = cv2.resize(lin_b, (sw, sh), interpolation=cv2.INTER_AREA)
        levels = []
        for frac in (0.4, 1.0):
            k = _kernel_shape(r * frac / f, shape)
            b = cv2.filter2D(small, -1, k, borderType=cv2.BORDER_REFLECT)
            levels.append(np.clip(_upscale(b, w, h), 0, None) ** (1 / 2.2))
        # 0 inside the focus area, 1 where the blur is full
        _, _, dx, dy, _, _ = _grid(w, h, center_x, center_y)
        d = np.sqrt(dx * dx + dy * dy) / max(1.0, min(w, h) * focus / 100)
        t = _smoothstep(1.0, 1.0 + 0.05 + transition / 100 * 2.5, d)[..., None]
        near = np.clip(t * 2, 0, 1)
        far = np.clip(t * 2 - 1, 0, 1)
        return (a * (1 - near) + levels[0] * near) * (1 - far) + levels[1] * far
    return _rgb_image(fn)(pim)


# --------------------------------------------------------------------------- color effects
# Recolorings. Most map each pixel's brightness (or hue) to new colors through a lookup
# table (imageops._gradient / _map_luma); hue work uses OpenCV's float HSV (H in 0..360).
# `amount` (%) mixes the result with the original.

def _mix(a, out, amount):
    k = amount / 100
    return a + (out - a) * k if k != 1 else out


def _hsv(a):
    return _cv().cvtColor(np.ascontiguousarray(a, np.float32), _cv().COLOR_RGB2HSV)


def _rgb_from_hsv(hsv):
    return _cv().cvtColor(np.ascontiguousarray(hsv, np.float32), _cv().COLOR_HSV2RGB)


def _stretch(x, low=0.5, high=99.5, mask=None):
    """Spread x so its darkest `low` % maps to 0 and brightest `high` % to 1 (auto levels,
    measured on a fixed sample so it is fast and always the same). With `mask` (see
    imageops._stats_mask), only those pixels are measured, so transparent areas don't count."""
    flat = x[mask] if mask is not None else x.ravel()
    if flat.size == 0:
        flat = x.ravel()
    sample = flat[:: max(1, flat.size // 200000)]
    lo, hi = np.percentile(sample, [low, high])
    return np.clip((x - lo) / max(float(hi - lo), 1e-3), 0, 1)


GRADIENT_MAPS = {
    "Sunset": ["#1a0b3d", "#7a1f5c", "#e0533d", "#ffb347", "#fff4c2"],
    "Ocean": ["#03111f", "#0b3d6b", "#1f8fa8", "#7fd6c8", "#f2fff9"],
    "Purple–gold": ["#160830", "#5b2a86", "#b55a8e", "#f2a541", "#fff3c4"],
    "Forest": ["#0b1a0e", "#1e4d2b", "#6b8f3a", "#c9c27a", "#f6f1d8"],
    "Fire": ["#000000", "#4a0505", "#b3200b", "#f27b0c", "#ffe066", "#ffffff"],
    "Cyberpunk": ["#0a0221", "#3d0b6b", "#e01a8a", "#18d6e8", "#e8fdff"],
    "Pastel": ["#5c5470", "#a28fc7", "#f2a7c3", "#ffd6a5", "#fdffe6"],
    "Custom": None,
}


def gradient_map(pim, gradient="Sunset", shadows="#1d2b53", midtones="#c05a3c", highlights="#fff1d6",
                 reverse="No", amount=100):
    """Gradient map: every pixel takes the color at its brightness along a gradient
    (darkest → first color, brightest → last). "Custom" uses the three colors below."""
    stops = GRADIENT_MAPS[gradient] or [shadows, midtones, highlights]
    lut = io._gradient(stops[::-1] if reverse == "Yes" else stops, 1024)
    return _rgb_image(lambda a: _mix(a, io._map_luma(a, lut), amount))(pim)


DUOTONE_PRESETS = {
    "Custom": None,
    "Blue & pink": ["#1a1a6e", "#ff6fae"],
    "Navy & gold": ["#0d1b3d", "#f4c542"],
    "Green & yellow": ["#0f3d2e", "#e8f55b"],
    "Red & cream": ["#7a0a14", "#fbeedd"],
    "Purple & orange": ["#2e0f52", "#ff9442"],
    "Teal, coral & cream": ["#0b3c49", "#ef6f5e", "#fbf1df"],
    "Plum, rose & gold": ["#2b0f2f", "#c85a7c", "#f6d58e"],
}
DUOTONE_MODES = ["Duotone", "Tritone"]


def duotone(pim, preset="Blue & pink", mode="Duotone", dark="#1a1a6e", middle="#c05a3c", light="#ff6fae",
            contrast=20, amount=100):
    """Duotone / tritone: the picture in two (or three) inks, like a two-color print or
    a poster. The darkest parts get the dark color, the lightest the light one. Presets
    pick the colors; "Custom" uses the colors below (`middle` only for Tritone)."""
    cols = DUOTONE_PRESETS[preset]
    if cols is None:
        cols = [dark, middle, light] if mode == "Tritone" else [dark, light]
    lut = io._gradient(cols, 1024)

    def fn(a, mask):
        lum = _stretch(_luma(a), 0.5, 99.5, mask)
        c = contrast / 100
        lum = lum + (_smoothstep(0, 1, lum) - lum) * c * 2 if c > 0 else lum
        lum = np.clip(lum, 0, 1)
        idx = (lum * (len(lut) - 1) + 0.5).astype(np.intp)
        return _mix(a, lut[idx], amount)
    return _rgb_image(fn, stats_mask=True)(pim)


INFRARED_STYLES = ["Black and white", "Aerochrome (red)", "Blue sky, golden leaves"]


def _foliage_sky(a):
    """How much each pixel looks like leaves (green) or sky (blue), 0..1. Real infrared
    photos depend on this: leaves reflect infrared strongly, clear sky very little."""
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    # by hue, not by amount: dark leaves in shade count as much as sunny ones
    green = (g - np.maximum(r * 0.9, b)) / np.maximum(g, 0.03)
    leaves = _smoothstep(0.02, 0.2, green) * _smoothstep(0.02, 0.08, g)
    sky = _smoothstep(0.02, 0.15, b - np.maximum(r, g * 0.95)) * _smoothstep(0.2, 0.5, b)
    return _gauss(leaves, 1.0), _gauss(sky, 1.5)


def infrared(pim, style="Black and white", foliage=70, glow=40, amount=100):
    """Infrared film look: leaves and grass glow white (or red, or gold) and blue sky turns
    dark — what an infrared camera sees. `glow` adds the soft halo infrared film has
    around bright areas."""
    def fn(a):
        h, w = a.shape[:2]
        leaves, sky = _foliage_sky(a)
        lum = _luma(a)
        f = foliage / 100
        base = lum * (1 - 0.6 * sky)
        lit = np.clip(0.62 + lum * 1.4, 0, 1)                  # leaves: bright, keeping their detail
        ir = base + (lit - base) * leaves * f
        if glow:
            ir = 1 - (1 - ir) * (1 - _soft_blur(ir, min(w, h) * 0.006) * glow / 100 * 0.6)
        if style == "Black and white":
            out = np.repeat(ir[..., None], 3, -1)
            out = _smoothstep(0, 1, out) * 0.4 + out * 0.6          # a bit of extra contrast
        elif style == "Aerochrome (red)":
            # color infrared film: infrared → red, red → green, green → blue
            out = np.stack([ir, a[..., 0], a[..., 1]], -1)
        else:
            # "720 nm with channel swap": warm cream leaves, deep blue sky, the rest muted
            out = np.repeat(lum[..., None], 3, -1) * np.float32([1.04, 1.0, 0.94])
            out = out + (ir[..., None] * _rgb01("#f7d999") - out) * (leaves * f)[..., None]
            out = out + ((0.25 + 0.6 * lum)[..., None] * _rgb01("#2f6fd6") - out) * sky[..., None]
        return _mix(a, out, amount)
    return _rgb_image(fn)(pim)


THERMAL_PALETTES = {
    "Iron": ["#000010", "#2b0a6b", "#8c1a8c", "#e0402a", "#ff9a1a", "#ffe066", "#ffffff"],
    "Rainbow": ["#000080", "#0050ff", "#00d4ff", "#00ff60", "#ffff00", "#ff6000", "#ff0000", "#ffffff"],
    "White hot": ["#000000", "#ffffff"],
    "Black hot": ["#ffffff", "#000000"],
    "Arctic": ["#03045e", "#0077b6", "#48cae4", "#ffd166", "#ff7b00", "#ffffff"],
    "Lava": ["#000000", "#3d0c02", "#9e1a00", "#ff5a00", "#ffd000", "#fffbe0"],
}
THERMAL_HEAT = ["Brightness", "Warm colors"]


def thermal(pim, palette="Iron", heat="Warm colors", softness=40, contrast=50, seed=None):
    """Thermal camera: "temperature" shown as false colors (hot = bright end of the
    palette). Real heat can't be seen in a photo, so it is guessed from brightness, or
    from brightness plus warm colors (skin, lights). `softness` blurs it like a
    low-resolution heat sensor; a little sensor noise is added."""
    lut = io._gradient(THERMAL_PALETTES[palette], 1024)

    def fn(a, mask):
        h, w = a.shape[:2]
        rng = np.random.default_rng(seed)
        t = _luma(a)
        if heat == "Warm colors":
            r, g, b = a[..., 0], a[..., 1], a[..., 2]
            t = t * 0.6 + np.clip(r - b, 0, 1) * 0.5 + np.clip(r - g, 0, 1) * 0.3
        sig = softness / 100 * min(w, h) * 0.006
        if sig > 0.3:
            t = _soft_blur(t, sig)
        t = _stretch(t, 1 + contrast / 25, 99.5 - contrast / 50, mask)
        t = np.clip(t + rng.standard_normal(t.shape, dtype=np.float32) * 0.012, 0, 1)
        return lut[(t * (len(lut) - 1) + 0.5).astype(np.intp)]
    return _rgb_image(fn, stats_mask=True)(pim)


NIGHT_SCOPES = ["None", "Circle", "Binoculars"]


def night_vision(pim, gain=40, noise=40, scope="Circle", scan_lines=30, seed=None):
    """Night vision goggles: the picture brightened a lot (`gain`) and shown in green
    phosphor, with grainy noise, glowing highlights, scan lines and an optional round
    scope or binocular frame."""
    lut = io._gradient(["#000400", "#06330a", "#1f9a26", "#7dff6a", "#e9ffe0"], 1024)

    def fn(a):
        cv2 = _cv()
        h, w = a.shape[:2]
        rng = np.random.default_rng(seed)
        unit = _unit(w, h)
        lum = _luma(a)
        lum = 1 - (1 - np.clip(lum, 0, 1)) ** (1 + gain / 40)          # lift the dark parts
        lum = _gauss(lum, max(0.5, unit * 1.2))                        # image tubes are soft
        lum = 1 - (1 - lum) * (1 - _soft_blur(np.clip(lum - 0.75, 0, 1) * 3, unit * 15) * 0.5)   # bloom
        grain = cv2.resize(rng.standard_normal((max(1, round(h / max(1, unit * 2))), max(1, round(w / max(1, unit * 2)))),
                                               dtype=np.float32), (w, h), interpolation=cv2.INTER_LINEAR)
        lum = lum + grain * noise / 100 * 0.12 * (0.4 + lum)
        if scan_lines:
            period = max(2.0, unit * 4)
            ys = np.arange(h, dtype=np.float32)[:, None]
            lum = lum * (1 - scan_lines / 100 * 0.25 * (0.5 + 0.5 * np.cos(ys * 2 * np.pi / period)))
        # dark at the edges, like the lens of the goggles
        _, _, dx, dy, _, _ = _grid(w, h)
        if scope == "None":
            r = np.sqrt((dx / (w / 2)) ** 2 + (dy / (h / 2)) ** 2)
            frame = 1 - 0.5 * _smoothstep(0.6, 1.5, r)
        else:
            R = min(w, h) * 0.48
            if scope == "Circle":
                r = np.sqrt(dx * dx + dy * dy) / R
            else:
                ox = min(w * 0.22, R * 0.75)
                r = np.minimum(np.sqrt((dx - ox) ** 2 + dy * dy), np.sqrt((dx + ox) ** 2 + dy * dy)) / R
            frame = (1 - _smoothstep(0.96, 1.0, r)) * (1 - 0.45 * _smoothstep(0.5, 1.0, r))
        lum = np.clip(lum * frame, 0, 1)
        return lut[(lum * (len(lut) - 1) + 0.5).astype(np.intp)]
    return _rgb_image(fn)(pim)


# (shadow, middle, highlight) colors of each toning
SEPIA_VARIANTS = {
    "Classic sepia": ["#1c120a", "#8f6640", "#f4e4c8"],
    "Warm brown": ["#200e04", "#9a5a2a", "#f7dcb4"],
    "Selenium (rose)": ["#1d0f14", "#7d5560", "#f0e2df"],
    "Gold toning": ["#18130a", "#8a7444", "#fbf0cf"],
    "Platinum": ["#16140f", "#787266", "#f2efe7"],
    "Cyanotype": ["#04193a", "#245c99", "#e8f1fa"],
    "Copper": ["#1c0a05", "#a3542c", "#fbe0c9"],
    "Green tea": ["#0e140a", "#5f6e42", "#eef0d8"],
}


def sepia_variants(pim, variant="Classic sepia", amount=100, fade=15, contrast=0):
    """Old-photo tonings: the picture in black and white, then toned like the chemical
    baths photographers used — sepia, selenium, gold, platinum, cyanotype (blueprint
    blue) and more. `fade` lifts the blacks like a faded print."""
    lut = io._gradient(SEPIA_VARIANTS[variant], 1024)

    def fn(a):
        lum = np.clip(_luma(a), 0, 1)
        c = contrast / 100
        lum = np.clip(lum + (_smoothstep(0, 1, lum) - lum) * c * 2, 0, 1) if c > 0 else 0.5 + (lum - 0.5) * (1 + c)
        lum = fade / 100 * 0.25 + lum * (1 - fade / 100 * 0.3)
        return _mix(a, lut[(np.clip(lum, 0, 1) * 1023 + 0.5).astype(np.intp)], amount)
    return _rgb_image(fn)(pim)


PSYCHEDELIC_STYLES = ["Rainbow bands", "Hue waves", "Acid"]


def psychedelic(pim, style="Rainbow bands", bands=3.0, shift=0, waves=8.0, amount=100):
    """Psychedelic colors, like a 60s poster. "Rainbow bands": brightness turns into
    repeating rainbow bands. "Hue waves": the colors flow in waves across the picture.
    "Acid": each color channel is folded over at a different point (solarized), then
    fully saturated."""
    def fn(a):
        h, w = a.shape[:2]
        hsv = _hsv(a)
        lum = _luma(a)
        if style == "Rainbow bands":
            hsv[..., 0] = (lum * bands * 360 + shift) % 360
            hsv[..., 1] = 0.85 + 0.15 * hsv[..., 1]
            hsv[..., 2] = 0.35 + 0.65 * _smoothstep(0, 0.8, hsv[..., 2])
            out = _rgb_from_hsv(hsv)
        elif style == "Hue waves":
            xs = np.arange(w, dtype=np.float32)[None, :] / max(w, h)
            ys = np.arange(h, dtype=np.float32)[:, None] / max(w, h)
            wave = np.sin((xs + 0.5 * np.sin(ys * waves * 2)) * waves * 2 * np.pi) \
                + np.sin((ys + 0.5 * np.sin(xs * waves * 1.6)) * waves * 2 * np.pi)
            hsv[..., 0] = (hsv[..., 0] + wave * 90 + lum * bands * 120 + shift) % 360
            hsv[..., 1] = np.clip(hsv[..., 1] * 1.6 + 0.35, 0, 1)
            out = _rgb_from_hsv(hsv)
        else:
            fold = np.float32([0.35, 0.5, 0.65])                        # where each channel folds
            ph = (a * bands + fold + shift / 360) % 1.0
            out = np.abs(ph * 2 - 1)                                    # a triangle wave: folds back
            hsv2 = _hsv(out)
            hsv2[..., 1] = np.clip(hsv2[..., 1] * 1.5 + 0.2, 0, 1)
            hsv2[..., 2] = np.clip(hsv2[..., 2] * 1.1, 0, 1)
            out = _rgb_from_hsv(hsv2)
        return _mix(a, out, amount)
    return _rgb_image(fn)(pim)


CYCLE_MODES = ["Across the picture", "Rings", "Brightness", "Spiral"]


def color_cycle(pim, mode="Across the picture", cycles=1.0, angle=0, offset=0, center_x=50, center_y=50,
                saturation=0):
    """Color shift cycling: the colors' hues are turned around the color wheel by a
    different amount in different places — across the picture (at `angle`), in rings or a
    spiral around a center, or by brightness. One cycle is one full turn of the wheel.
    Brightness is kept, so the picture stays readable."""
    def fn(a):
        h, w = a.shape[:2]
        _, _, dx, dy, _, _ = _grid(w, h, center_x, center_y)
        L = float(np.hypot(w, h))
        if mode == "Across the picture":
            t = np.radians(angle)
            pos = (dx * np.float32(np.cos(t)) - dy * np.float32(np.sin(t))) / L + 0.5
        elif mode == "Rings":
            pos = np.sqrt(dx * dx + dy * dy) / (L / 2)
        elif mode == "Spiral":
            pos = np.arctan2(dy, dx) / (2 * np.pi) + np.sqrt(dx * dx + dy * dy) / (L / 2)
        else:
            pos = _luma(a)
        hsv = _hsv(a)
        hsv[..., 0] = (hsv[..., 0] + pos * cycles * 360 + offset) % 360
        hsv[..., 1] = np.clip(hsv[..., 1] * (1 + saturation / 100), 0, 1)
        out = _rgb_from_hsv(hsv)
        # keep each pixel's brightness (hue turns change it: yellow is brighter than blue)
        out *= (_luma(a) / np.maximum(_luma(out), 1e-3))[..., None]
        return out
    return _rgb_image(fn)(pim)


# --------------------------------------------------------------------------- motion and blur
# These move pixels, so (like distortions) they work on premultiplied RGBA and move the
# transparency too. Even blurs use "doubling": average the picture with a copy moved by
# half the full move, then the result with a copy moved by a quarter, and so on — after
# n passes that is 2^n evenly spread copies for the price of n warps.

def _warp(x, m, w, h):
    cv2 = _cv()
    return cv2.warpAffine(x, m, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def _passes(move):
    """Doubling passes needed so neighbouring copies are < 1 px apart (2..10)."""
    return int(np.clip(np.ceil(np.log2(max(2.0, move))), 2, 10))


def _streak_light(f, highlights):
    """Brighten the highlights before a motion blur, so lights turn into bright streaks
    instead of fading into the blur (like a long exposure). f: float premultiplied RGBA."""
    if highlights <= 0:
        return f
    lum = _luma(f[..., :3]) / np.maximum(f[..., 3], 1)
    boost = 1 + highlights / 100 * 3 * _smoothstep(0.7, 1.0, lum)
    f = f.copy()
    f[..., :3] *= boost[..., None]
    return f


def _premul_float(fn):
    """Run fn(f: float32 premultiplied RGBA, 0..255) -> same; clipped so color ≤ alpha."""
    def run(a):
        out = fn(a.astype(np.float32))
        np.clip(out, 0, 255, out=out)
        np.minimum(out[..., :3], out[..., 3:4], out=out[..., :3])
        return (out + 0.5).astype(np.uint8)
    return io._premultiplied(run)


def _sharp_center(orig, out, w, h, center_x, center_y, clear):
    """Put the original back in a soft circle (`clear` % of the shorter side) around the
    center: the subject stays sharp, the blur grows outside it."""
    if clear <= 0:
        return out
    _, _, dx, dy, _, _ = _grid(w, h, center_x, center_y)
    r = np.sqrt(dx * dx + dy * dy) / max(1.0, min(w, h) * clear / 100)
    t = _smoothstep(0.6, 1.4, r)[..., None]
    return orig + (out - orig) * t


def zoom_blur(pim, amount=20, center_x=50, center_y=50, clear=0, highlights=30):
    """Zoom blur: streaks rushing out from (center X, center Y), as if the camera zoomed
    during the photo — a feeling of speed towards the subject. `clear` keeps a sharp
    circle around the center; `highlights` turns lights into bright streaks."""
    def fn(f):
        h, w = f.shape[:2]
        cx, cy = (w - 1) * center_x / 100, (h - 1) * center_y / 100
        S = 1 + amount / 100
        far = max(np.hypot(x - cx, y - cy) for x in (0, w - 1) for y in (0, h - 1))
        n = _passes(far * (S - 1))
        src = _streak_light(f, highlights)
        # start at the smallest zoom, S^-1/2, so the copies spread evenly around 1
        out = _warp(src, _cv().getRotationMatrix2D((cx, cy), 0, S ** -0.5), w, h)
        for k in range(1, n + 1):
            m = _cv().getRotationMatrix2D((cx, cy), 0, S ** (1 / 2 ** k))
            out = (out + _warp(out, m, w, h)) * 0.5
        return _sharp_center(f, out, w, h, center_x, center_y, clear)
    return _premul_float(fn)(pim)


def spin_blur(pim, angle=15, center_x=50, center_y=50, clear=0, highlights=30):
    """Spin blur: circular streaks around (center X, center Y), like a spinning wheel or
    a camera turned during the photo. `angle` is how far it turned, in degrees."""
    def fn(f):
        h, w = f.shape[:2]
        cx, cy = (w - 1) * center_x / 100, (h - 1) * center_y / 100
        far = max(np.hypot(x - cx, y - cy) for x in (0, w - 1) for y in (0, h - 1))
        n = _passes(far * np.radians(abs(angle)))
        src = _streak_light(f, highlights)
        out = _warp(src, _cv().getRotationMatrix2D((cx, cy), -angle / 2, 1), w, h)
        for k in range(1, n + 1):
            out = (out + _warp(out, _cv().getRotationMatrix2D((cx, cy), angle / 2 ** k, 1), w, h)) * 0.5
        return _sharp_center(f, out, w, h, center_x, center_y, clear)
    return _premul_float(fn)(pim)


MOTION_STYLES = ["Even", "Fading trail"]


def directional_blur(pim, distance=5.0, angle=0, style="Even", highlights=30):
    """Directional motion blur: everything smeared along one direction (`angle`), like a
    panning camera or a fast car. `distance` is % of the shorter side. "Fading trail"
    smears only backwards and fades out, so the leading edge stays clearer."""
    def fn(f):
        h, w = f.shape[:2]
        d = min(w, h) * distance / 100
        t = np.radians(angle)
        ux, uy = np.cos(t), -np.sin(t)                         # image y points down
        src = _streak_light(f, highlights)
        if style == "Even":
            n = _passes(d)
            out = _warp(src, np.float32([[1, 0, -ux * d / 2], [0, 1, -uy * d / 2]]), w, h)
            for k in range(1, n + 1):
                s = d / 2 ** k
                out = (out + _warp(out, np.float32([[1, 0, ux * s], [0, 1, uy * s]]), w, h)) * 0.5
            return out
        # Fading: each pixel averages the pixels behind it (against the motion), the far
        # ones weaker — one convolution with a one-sided line that fades out. The line
        # is drawn sample by sample, each spread over 4 pixels (bilinear), so it's smooth.
        cv2 = _cv()
        r = int(np.ceil(d)) + 1
        k = np.zeros((2 * r + 1, 2 * r + 1), np.float32)
        for s in np.linspace(0, d, max(2, int(d * 3))):
            x, y = r + ux * s, r + uy * s
            x0, y0 = int(np.floor(x)), int(np.floor(y))
            fx, fy = x - x0, y - y0
            wt = np.exp(-3 * s / max(d, 1e-3))
            k[y0, x0] += wt * (1 - fx) * (1 - fy)
            k[y0, x0 + 1] += wt * fx * (1 - fy)
            k[y0 + 1, x0] += wt * (1 - fx) * fy
            k[y0 + 1, x0 + 1] += wt * fx * fy
        return cv2.filter2D(src, -1, k / k.sum(), borderType=cv2.BORDER_REPLICATE)
    return _premul_float(fn)(pim)


TRAIL_BLENDS = ["Mix", "Lighten", "Darken", "Behind (cut-outs)"]


def trails(pim, copies=6, spacing=4.0, angle=180, fade=50, blend="Mix"):
    """Trails / echoes: fading copies of the picture follow behind it, like a fast
    movement caught by a strobe. `spacing` is % of the shorter side between copies;
    `angle` is where the trail goes. "Lighten" keeps bright subjects on a dark
    background, "Darken" the opposite; "Behind" puts the copies behind a cut-out
    subject on a transparent layer."""
    def fn(f):
        h, w = f.shape[:2]
        step = min(w, h) * spacing / 100
        t = np.radians(angle)
        ux, uy = np.cos(t), -np.sin(t)
        k = 1 - fade / 100 * 0.9                                # each copy is k times as strong
        out = f.copy()
        total = 1.0
        for i in range(1, int(copies) + 1):
            c = _warp(f, np.float32([[1, 0, ux * step * i], [0, 1, uy * step * i]]), w, h)
            wt = k ** i
            if blend == "Mix":
                out += c * wt
                total += wt
            elif blend == "Lighten":
                np.maximum(out, c * wt, out=out)
            elif blend == "Darken":
                faded = c.copy()
                faded[..., :3] += (faded[..., 3:4] - faded[..., :3]) * (1 - wt)   # fade towards white
                np.minimum(out, faded, out=out)
            else:                                               # the copy goes under what is there
                out += c * wt * (1 - out[..., 3:4] / 255)
        return out / total
    return _premul_float(fn)(pim)


SPEED_STYLES = ["Radial (focus lines)", "Parallel"]


def speed_lines(pim, style="Radial (focus lines)", count=120, center_x=50, center_y=50, clear=35, thickness=100,
                angle=0, color="#000000", blur=0, seed=None):
    """Manga / comic speed lines. "Radial": thin wedges pointing at the center, leaving a
    clear area (`clear`, % of the shorter side) around the subject — "focus lines".
    "Parallel": tapered streaks along `angle`, for something rushing past. `blur` also
    smears the picture (a zoom blur, or a blur along the lines)."""
    if blur > 0:
        if style.startswith("Radial"):
            pim = zoom_blur(pim, amount=blur / 2, center_x=center_x, center_y=center_y, clear=clear, highlights=0)
        else:
            pim = directional_blur(pim, distance=blur / 10, angle=angle, highlights=0)
    cv2 = _cv()
    rng = np.random.default_rng(seed)
    rgba = np.asarray(pim.convert("RGBA")).astype(np.float32)
    h, w = rgba.shape[:2]
    unit = _unit(w, h)
    polys = []
    if style.startswith("Radial"):
        cx, cy = (w - 1) * center_x / 100, (h - 1) * center_y / 100
        far = max(np.hypot(x - cx, y - cy) for x in (0, w - 1) for y in (0, h - 1)) * 1.05 + 2
        r0 = max(1.0, min(w, h) * clear / 100 / 2)
        for _ in range(max(1, int(count))):
            a = rng.uniform(0, 2 * np.pi)
            start = r0 * rng.uniform(0.9, 1.8)
            half = rng.uniform(0.15, 1.0) * 2.5 * unit * thickness / 100 / far   # wedge half-angle
            polys.append(np.array([(cx + np.cos(a) * start, cy + np.sin(a) * start),
                                   (cx + np.cos(a - half) * far, cy + np.sin(a - half) * far),
                                   (cx + np.cos(a + half) * far, cy + np.sin(a + half) * far)]))
    else:
        t = np.radians(angle)
        ux, uy = np.cos(t), -np.sin(t)
        L = float(np.hypot(w, h))
        for _ in range(max(1, int(count))):
            px, py = rng.uniform(0, w), rng.uniform(0, h)
            ln = L * rng.uniform(0.08, 0.45)
            half = rng.uniform(0.3, 1.0) * 1.2 * unit * thickness / 100
            ax, ay = px - ux * ln / 2, py - uy * ln / 2
            mx, my = ax + ux * ln / 3, ay + uy * ln / 3
            # a long thin diamond: pointed at both ends, widest a third of the way in
            polys.append(np.array([(ax, ay), (mx - uy * half, my + ux * half), (px + ux * ln / 2, py + uy * ln / 2),
                                   (mx + uy * half, my - ux * half)]))
    mask = np.zeros((h, w), np.uint8)
    cv2.fillPoly(mask, [np.round(p * 16).astype(np.int32) for p in polys], 255, cv2.LINE_AA, shift=4)
    cov = (mask.astype(np.float32) / 255)[..., None]
    rgba[..., :3] = rgba[..., :3] * (1 - cov) + _rgb01(color) * 255 * cov
    rgba[..., 3:] = np.maximum(rgba[..., 3:], cov * 255)       # lines show on transparent areas too
    return Image.fromarray((rgba + 0.5).astype(np.uint8), "RGBA")


# --------------------------------------------------------------------------- special stylization

ANAGLYPH_GLASSES = ["Red / cyan", "Red / cyan (gray)", "Green / magenta", "Amber / blue"]
ANAGLYPH_DEPTH = ["Flat", "Bottom is near", "Center is near", "Bright is near"]


def anaglyph(pim, glasses="Red / cyan", offset=1.0, depth="Bottom is near"):
    """3D anaglyph: two views of the picture, slightly apart, one in red and one in cyan
    (or other pairs) — seen through matching 3D glasses it pops out. A real 3D photo needs
    two cameras; here the depth is guessed (`depth`): flat, the bottom of the picture
    nearer (ground), the center nearer, or bright parts nearer. `offset` is % of the width."""
    def fn(a):
        cv2 = _cv()
        h, w = a.shape[:2]
        xs, ys, dx, dy, _, _ = _grid(w, h)
        if depth == "Flat":
            z = np.ones((h, w), np.float32)
        elif depth == "Bottom is near":
            z = ys / max(1, h - 1)
        elif depth == "Center is near":
            z = 1 - np.clip(np.sqrt((dx / (w / 2)) ** 2 + (dy / (h / 2)) ** 2) / np.sqrt(2), 0, 1)
        else:
            z = _gauss(_luma(a), max(1.0, min(w, h) / 200))
        # near things move apart more; the far plane (z = 0) stays put, the rest pops out
        s = w * offset / 100 / 2 * (z - (0 if depth == "Flat" else 0.3))
        s = s.astype(np.float32)                                # cv2.remap needs float32 maps
        left = cv2.remap(a, xs + s, ys, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        right = cv2.remap(a, xs - s, ys, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        out = np.empty_like(a)
        if glasses == "Red / cyan (gray)":
            out[..., 0] = _luma(left)
            out[..., 1] = out[..., 2] = _luma(right)
        elif glasses == "Red / cyan":
            out[..., 0], out[..., 1:] = left[..., 0], right[..., 1:]
        elif glasses == "Green / magenta":
            out[..., 1] = left[..., 1]
            out[..., 0], out[..., 2] = right[..., 0], right[..., 2]
        else:                                                   # amber (red + green) / blue
            out[..., :2], out[..., 2] = left[..., :2], right[..., 2]
        return out
    return _rgb_image(fn)(pim)


ABERRATION_STYLES = ["Lens (radial)", "Shift"]


def chromatic_aberration(pim, style="Lens (radial)", amount=30, angle=0, edge_blur=20, center_x=50, center_y=50):
    """Chromatic aberration: the red, green and blue light don't land in the same place,
    like a cheap or old lens — colored fringes along edges. "Lens": the fringes grow
    towards the edges of the picture (red outwards, blue inwards), with optional
    softness there. "Shift": the color channels slide apart along `angle`."""
    def fn(a):
        cv2 = _cv()
        h, w = a.shape[:2]
        out = np.empty_like(a)
        if style == "Shift":
            d = amount / 100 * min(w, h) * 0.01                  # 100 % = 1 % of the shorter side
            t = np.radians(angle)
            for ch, k in ((0, 1), (1, 0), (2, -1)):
                m = np.float32([[1, 0, np.cos(t) * d * k], [0, 1, -np.sin(t) * d * k]])
                out[..., ch] = _warp(np.ascontiguousarray(a[..., ch]), m, w, h)
            return out
        cx, cy = (w - 1) * center_x / 100, (h - 1) * center_y / 100
        far = max(np.hypot(x - cx, y - cy) for x in (0, w - 1) for y in (0, h - 1))
        sc = amount / 100 * 0.006 * min(w, h) / max(far, 1) * 1.5   # 100 % ≈ 1 % of the side at the corner
        for ch, k in ((0, 1), (1, 0), (2, -1)):
            m = cv2.getRotationMatrix2D((cx, cy), 0, 1 / (1 + sc * k))
            out[..., ch] = _warp(np.ascontiguousarray(a[..., ch]), m, w, h)
        if edge_blur:
            _, _, dx, dy, _, _ = _grid(w, h, center_x, center_y)
            t = _smoothstep(0.35, 1.0, np.sqrt(dx * dx + dy * dy) / max(far, 1))[..., None]
            soft = _soft_blur(out, edge_blur / 100 * min(w, h) * 0.004 + 0.5)
            out = out + (soft - out) * t
        return out
    return _rgb_image(fn)(pim)


VAPOR_PALETTES = {
    "Pink & cyan": ["#1b0b3a", "#7a1e8c", "#ff4fb3", "#7af0ff", "#fff1fb"],
    "Purple & teal": ["#120a2e", "#4b1d78", "#b13dc4", "#2fd6c5", "#eafff9"],
    "Sunset": ["#14082e", "#6a1b6e", "#ff3d7f", "#ff9e57", "#fff2c4"],
}


def vaporwave(pim, palette="Pink & cyan", amount=80, split=4, scan_lines=30, grid="Yes", horizon=62, glow=50):
    """Vaporwave / synthwave: neon pink, purple and cyan colors, red/blue split edges,
    scan lines like an old screen, and (optionally) a glowing perspective grid on the
    lower part of the picture, running to the horizon (`horizon`, % from the top)."""
    lut = io._gradient(VAPOR_PALETTES[palette], 1024)

    def fn(a):
        cv2 = _cv()
        h, w = a.shape[:2]
        unit = _unit(w, h)
        mapped = io._map_luma(a, lut)
        # keep a little of the picture's own colors, pushed towards the palette
        out = _mix(a, mapped * 0.75 + a * 0.25 * (mapped / np.maximum(_luma(mapped)[..., None], 0.05)), amount)
        out = np.clip(out, 0, 1)
        if split:
            s = split * unit
            out[..., 0] = _warp(np.ascontiguousarray(out[..., 0]), np.float32([[1, 0, s], [0, 1, 0]]), w, h)
            out[..., 2] = _warp(np.ascontiguousarray(out[..., 2]), np.float32([[1, 0, -s], [0, 1, 0]]), w, h)
        if grid == "Yes":
            hy = h * horizon / 100
            layer = np.zeros((h, w), np.float32)
            th = max(1, round(unit * 2))
            vx = w / 2
            # lines from the vanishing point to the bottom, evenly spaced along the bottom
            for i in range(-30, 31):
                x_bottom = vx + i * w / 12
                cv2.line(layer, (round(vx * 16), round(hy * 16)), (round(x_bottom * 16), round((h + 2) * 16)), 1.0, th,
                         cv2.LINE_AA, shift=4)
            # cross lines: closer together towards the horizon (perspective 1/z)
            for j in range(1, 16):
                y = hy + (h - hy) * (j / 15) ** 2.2
                cv2.line(layer, (0, round(y * 16)), (round(w * 16), round(y * 16)), 1.0, th, cv2.LINE_AA, shift=4)
            fade = _smoothstep(hy, hy + (h - hy) * 0.35, np.arange(h, dtype=np.float32))[:, None]
            layer *= fade
            neon = _rgb01("#ff4fd8")
            light = layer[..., None] * neon + _soft_blur(layer, unit * 6)[..., None] * neon * (glow / 100 * 2.5)
            # darken under the grid a little, so it reads like a floor
            out = out * (1 - 0.35 * fade[..., None])
            out = _screen(out, light)
        if scan_lines:
            period = max(2.0, unit * 4)
            ys = np.arange(h, dtype=np.float32)[:, None, None]
            out = out * (1 - scan_lines / 100 * 0.3 * (0.5 + 0.5 * np.cos(ys * 2 * np.pi / period)))
        return out
    return _rgb_image(fn)(pim)


RETRO_PALETTES = {
    "Handheld green (4)": ["#0f380f", "#306230", "#8bac0f", "#9bbc0f"],
    "Early PC (4)": ["#000000", "#55ffff", "#ff55ff", "#ffffff"],
    "Home computer (16)": ["#000000", "#ffffff", "#813338", "#75cec8", "#8e3c97", "#56ac4d", "#2e2c9b", "#edf171",
                           "#8e5029", "#553800", "#c46c71", "#4a4a4a", "#7b7b7b", "#a9ff9f", "#706deb", "#b2b2b2"],
    "Fantasy console (16)": ["#000000", "#1d2b53", "#7e2553", "#008751", "#ab5236", "#5f574f", "#c2c3c7", "#fff1e8",
                             "#ff004d", "#ffa300", "#ffec27", "#00e436", "#29adff", "#83769c", "#ff77a8", "#ffccaa"],
    "Picture's own colors": None,
}
RETRO_DITHER = ["None", "Ordered"]
_BAYER4 = (np.array([[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]], np.float32) + 0.5) / 16 - 0.5


def retro_pixels(pim, pixels=128, palette="Fantasy console (16)", colors=16, dither="Ordered"):
    """Retro 8-bit look: the picture rebuilt from big square pixels (`pixels` across the
    width) in a small palette, like an old game console or home computer. "Ordered"
    dithering mixes neighbouring palette colors in a checker pattern for in-between
    shades. Edges of transparent areas become hard pixel steps too."""
    cv2 = _cv()
    arr = np.asarray(pim.convert("RGBA").convert("RGBa"))
    h, w = arr.shape[:2]
    pw = int(np.clip(pixels, 1, w))
    block = w / pw
    ph = max(1, round(h / block))
    small = cv2.resize(arr, (pw, ph), interpolation=cv2.INTER_AREA).astype(np.float32)
    alpha = small[..., 3]
    rgb = small[..., :3] / np.maximum(alpha, 1)[..., None]     # un-premultiply
    rgb = np.clip(rgb, 0, 1)
    stops = RETRO_PALETTES[palette]
    if stops is None:
        pal = _kmeans_palette(rgb, int(colors))
    else:
        pal = np.array([_rgb01(c) for c in stops], np.float32)
    if dither == "Ordered":
        # spread ≈ the typical gap between palette colors
        gap = float(np.median(np.sort(np.sqrt(((pal[:, None] - pal[None]) ** 2).sum(-1)), 1)[:, 1]))
        b = np.tile(_BAYER4, (ph // 4 + 1, pw // 4 + 1))[:ph, :pw]
        rgb = rgb + b[..., None] * gap * 0.5
    q = _nearest_color(rgb, pal)
    out = np.empty((ph, pw, 4), np.uint8)
    out[..., :3] = np.clip(q * 255 + 0.5, 0, 255)
    out[..., 3] = np.where(alpha >= 0.5, 255, 0)
    big = cv2.resize(out, (w, h), interpolation=cv2.INTER_NEAREST)
    return Image.fromarray(big, "RGBA")


STENCIL_STYLES = ["Stencil (2 tones)", "Stencil (3 tones)", "Silhouette"]
STENCIL_PAPER = ["Color", "Transparent"]


def stencil(pim, style="Stencil (2 tones)", threshold=50, smoothness=30, ink="#111111", paper_color="#f2efe6",
            paper="Color"):
    """Stencil / silhouette. "Stencil": the picture cut into flat areas of ink (2 or 3
    tones), with smooth rounded shapes like a spray-paint stencil (`smoothness`).
    "Silhouette": the dark parts become solid ink in front of the picture's bright
    parts, like a figure against a sunset. Paper can be transparent (stencil only)."""
    def fn(a):
        h, w = a.shape[:2]
        sig = smoothness / 100 * min(w, h) * 0.006 + 0.5
        lum = _gauss(_luma(a), sig)
        t = threshold / 100
        edge = 0.015                                            # a thin soft edge (in brightness)
        ink_c, paper_c = _rgb01(ink), _rgb01(paper_color)
        if style == "Silhouette":
            m = 1 - _smoothstep(t - 0.02, t + 0.02, lum)
            bright = np.clip(a * 1.15 + 0.05, 0, 1)            # what is behind glows a little
            return bright * (1 - m[..., None]) + ink_c * m[..., None], None
        if style == "Stencil (3 tones)":
            t1, t2 = t * 0.6, min(0.98, t + (1 - t) * 0.4)
            m1 = 1 - _smoothstep(t1 - edge, t1 + edge, lum)
            m2 = 1 - _smoothstep(t2 - edge, t2 + edge, lum)
            col = ink_c * 0.55 + paper_c * 0.45                  # the middle tone
            out = paper_c * (1 - m2[..., None]) + col * (m2 - m1)[..., None] + ink_c * m1[..., None]
            return out, np.clip(m2, 0, 1)
        m = 1 - _smoothstep(t - edge, t + edge, lum)
        return paper_c * (1 - m[..., None]) + ink_c * m[..., None], m

    rgb, a = io._split_alpha(pim)
    out, cover = fn(np.asarray(rgb).astype(np.float32) / 255)
    im = Image.fromarray((np.clip(out, 0, 1) * 255 + 0.5).astype(np.uint8), "RGB")
    if paper == "Transparent" and cover is not None:
        a = Image.fromarray((np.asarray(a).astype(np.float32) * cover + 0.5).astype(np.uint8), "L")
    im.putalpha(a)
    return im


EXPOSURE_COPIES = ["Mirrored", "Upside down", "Same way"]
EXPOSURE_BLENDS = ["Screen", "Lighten", "In the dark areas", "Average"]


def double_exposure(pim, copy="Mirrored", scale=130, rotation=0, offset_x=0, offset_y=0, blend="Screen", amount=70):
    """Double exposure: a second shot on the same film over the first. The second
    picture is a copy of this one — mirrored, upside down or the same way, bigger or
    smaller (`scale` %), turned and moved. "Screen" and "Lighten" add the light of both
    shots like film; "In the dark areas" puts the copy only inside the dark parts of the
    picture (the classic portrait-filled-with-a-landscape look)."""
    def fn(a):
        cv2 = _cv()
        h, w = a.shape[:2]
        src = a[:, ::-1] if copy == "Mirrored" else a[::-1] if copy == "Upside down" else a
        cx, cy = (w - 1) / 2, (h - 1) / 2
        m = cv2.getRotationMatrix2D((cx, cy), rotation, scale / 100)
        m[0, 2] += offset_x / 100 * w
        m[1, 2] += offset_y / 100 * h
        b = cv2.warpAffine(np.ascontiguousarray(src), m, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
        k = amount / 100
        if blend == "Screen":
            out = _screen(a, b * k)
        elif blend == "Lighten":
            out = np.maximum(a, a + (b - a) * k)
        elif blend == "Average":
            out = a + (b - a) * k * 0.5
        else:
            dark = 1 - _smoothstep(0.15, 0.85, _gauss(_luma(a), max(1.0, min(w, h) / 300)))
            out = a + (_screen(a * 0.3, b) - a) * (dark * k)[..., None]
        return out
    return _rgb_image(fn)(pim)


def tilt_shift(pim, position=55, width=20, transition=25, angle=0, blur=1.5, saturation=30, contrast=20):
    """Tilt-shift miniature: a sharp band across the picture (`position` % from the top,
    `width` % of the height, turned by `angle`) with lens blur growing away from it, plus
    stronger colors and contrast — a real street then looks like a tiny model. Works best
    on photos taken from high up."""
    def fn(a):
        cv2 = _cv()
        h, w = a.shape[:2]
        r = max(1.0, min(w, h) * blur / 100)
        f = max(1.0, r / 14)
        sw, sh = max(1, round(w / f)), max(1, round(h / f))
        lin = a ** 2.2
        lin = lin * (1 + 1.5 * _smoothstep(0.75, 1.0, _luma(a)) ** 2)[..., None]   # small bright bokeh
        small = cv2.resize(lin, (sw, sh), interpolation=cv2.INTER_AREA)
        levels = []
        for frac in (0.4, 1.0):
            b = cv2.filter2D(small, -1, _kernel_shape(r * frac / f, "Circle"), borderType=cv2.BORDER_REFLECT)
            levels.append(np.clip(_upscale(b, w, h), 0, None) ** (1 / 2.2))
        # distance from the band's middle line, in % of the height
        _, _, dx, dy, _, _ = _grid(w, h, 50, position)
        t = np.radians(angle)
        d = np.abs(-dx * np.float32(np.sin(t)) + dy * np.float32(np.cos(t))) / max(1, h) * 100
        tt = _smoothstep(width / 2, width / 2 + 2 + transition, d)[..., None]
        near, far = np.clip(tt * 2, 0, 1), np.clip(tt * 2 - 1, 0, 1)
        out = (a * (1 - near) + levels[0] * near) * (1 - far) + levels[1] * far
        # toy-like colors: more saturation and an S-curve
        lum = _luma(out)[..., None]
        out = lum + (out - lum) * (1 + saturation / 100)
        out = np.clip(out, 0, 1)
        return out + (_smoothstep(0, 1, out) - out) * (contrast / 100)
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
    # Texture and Pattern
    "Halftone Dots": (halftone_dots, [("style", "Style", "choice", HALFTONE_STYLES, "Black ink"),
                                      ("size", "Dot spacing px", 3, 80, 10, 1), ("angle", "Angle °", 0, 90, 45, 1),
                                      ("paper", "Paper", "color", "#ffffff")]),
    "Hatch Shading": (hatch_shading, [("spacing", "Line spacing px", 2, 40, 6, 1), ("layers", "Line layers", 1, 4, 3, 1),
                                      ("angle", "Angle °", -90, 90, 45, 1), ("style", "Style", "choice", HATCH_STYLES, "Ink"),
                                      ("background", "Background", "choice", HATCH_BACKGROUNDS, "White paper")]),
    "Paper Texture Overlay": (paper_texture, [("paper", "Paper", "choice", PAPER_TYPES, "Fine grain"),
                                              ("strength", "Strength %", 0, 100, 50, 1), ("scale", "Grain size %", 25, 400, 100, 5),
                                              ("color", "Paper color", "color", "#f3ead6"), ("tint", "Paper tint %", 0, 100, 30, 1),
                                              ("light", "Light from °", 0, 360, 135, 5)]),
    "Canvas Texture": (canvas_texture, [("weave", "Thread width px", 1.5, 20.0, 4.0, 0.5),
                                        ("strength", "Strength %", 0, 100, 50, 1), ("irregular", "Unevenness %", 0, 100, 40, 1),
                                        ("light", "Light from °", 0, 360, 135, 5)]),
    "Embroidery Stitch": (embroidery, [("style", "Style", "choice", EMBROIDERY_STYLES, "Cross-stitch"),
                                       ("stitch", "Stitch size px", 3, 60, 16, 1), ("colors", "Thread colors", 2, 32, 12, 1),
                                       ("fabric", "Fabric", "color", "#efe8d6")]),
    "Cracked Glass": (cracked_glass, [("center_x", "Impact X %", 0, 100, 50, 1), ("center_y", "Impact Y %", 0, 100, 50, 1),
                                      ("cracks", "Cracks", 3, 60, 18, 1), ("size", "Size %", 5, 200, 60, 1),
                                      ("shift", "Bend", 0.0, 20.0, 4.0, 0.5), ("lines", "Crack brightness %", 0, 100, 70, 1)]),
    "Snow": (snow, [("amount", "Amount %", 1, 200, 50, 1), ("size", "Flake size %", 10, 300, 50, 5),
                    ("depth", "Depth blur %", 0, 100, 50, 1), ("wind", "Wind °", -60, 60, 0, 1),
                    ("motion", "Motion %", 0, 100, 0, 1), ("haze", "Haze %", 0, 100, 15, 1)]),
    "Rain": (rain, [("amount", "Amount %", 1, 200, 50, 1), ("length", "Streak length %", 1, 30, 6, 1),
                    ("angle", "Angle °", -60, 60, 10, 1), ("brightness", "Brightness %", 0, 200, 50, 1),
                    ("darken", "Rainy mood %", 0, 100, 25, 1)]),
    "Bokeh Background Blur": (bokeh_blur, [("center_x", "Focus X %", 0, 100, 50, 1), ("center_y", "Focus Y %", 0, 100, 50, 1),
                                           ("focus", "Sharp area %", 0, 150, 25, 1), ("transition", "Transition %", 0, 100, 40, 1),
                                           ("blur", "Blur %", 0.2, 10.0, 2.0, 0.1), ("highlights", "Bright discs %", 0, 100, 50, 1),
                                           ("shape", "Disc shape", "choice", BOKEH_SHAPES, "Circle")]),
    # Color Effects
    "Gradient Map Coloring": (gradient_map, [("gradient", "Gradient", "choice", list(GRADIENT_MAPS), "Sunset"),
                                             ("shadows", "Custom: dark", "color", "#1d2b53"),
                                             ("midtones", "Custom: middle", "color", "#c05a3c"),
                                             ("highlights", "Custom: light", "color", "#fff1d6"),
                                             ("reverse", "Reverse", "choice", ["No", "Yes"], "No"),
                                             ("amount", "Amount %", 0, 100, 100, 1)]),
    "Duotone / Tritone": (duotone, [("preset", "Colors", "choice", list(DUOTONE_PRESETS), "Blue & pink"),
                                    ("mode", "Custom: inks", "choice", DUOTONE_MODES, "Duotone"),
                                    ("dark", "Custom: dark", "color", "#1a1a6e"), ("middle", "Custom: middle", "color", "#c05a3c"),
                                    ("light", "Custom: light", "color", "#ff6fae"),
                                    ("contrast", "Contrast %", 0, 100, 20, 1), ("amount", "Amount %", 0, 100, 100, 1)]),
    "Infrared Simulation": (infrared, [("style", "Style", "choice", INFRARED_STYLES, "Black and white"),
                                       ("foliage", "Glowing leaves %", 0, 100, 70, 1), ("glow", "Halo %", 0, 100, 40, 1),
                                       ("amount", "Amount %", 0, 100, 100, 1)]),
    "Thermal Camera": (thermal, [("palette", "Palette", "choice", list(THERMAL_PALETTES), "Iron"),
                                 ("heat", "Heat from", "choice", THERMAL_HEAT, "Warm colors"),
                                 ("softness", "Softness %", 0, 100, 40, 1), ("contrast", "Contrast %", 0, 100, 50, 1)]),
    "Night Vision": (night_vision, [("gain", "Brightness gain %", 0, 100, 40, 1), ("noise", "Noise %", 0, 100, 40, 1),
                                    ("scope", "Frame", "choice", NIGHT_SCOPES, "Circle"),
                                    ("scan_lines", "Scan lines %", 0, 100, 30, 1)]),
    "Sepia Variants": (sepia_variants, [("variant", "Toning", "choice", list(SEPIA_VARIANTS), "Classic sepia"),
                                        ("amount", "Amount %", 0, 100, 100, 1), ("fade", "Fade %", 0, 100, 15, 1),
                                        ("contrast", "Contrast %", -50, 100, 0, 1)]),
    "Psychedelic Colors": (psychedelic, [("style", "Style", "choice", PSYCHEDELIC_STYLES, "Rainbow bands"),
                                         ("bands", "Bands", 0.5, 10.0, 3.0, 0.5), ("shift", "Hue shift °", 0, 360, 0, 5),
                                         ("waves", "Waves", 1.0, 30.0, 8.0, 0.5), ("amount", "Amount %", 0, 100, 100, 1)]),
    "Color Shift Cycling": (color_cycle, [("mode", "Shift by", "choice", CYCLE_MODES, "Across the picture"),
                                          ("cycles", "Cycles", -10.0, 10.0, 1.0, 0.1), ("angle", "Angle °", -180, 180, 0, 1),
                                          ("offset", "Start hue °", 0, 360, 0, 5),
                                          ("center_x", "Center X %", 0, 100, 50, 1), ("center_y", "Center Y %", 0, 100, 50, 1),
                                          ("saturation", "Saturation %", -100, 100, 0, 1)]),
    # Motion and Blur
    "Zoom Blur": (zoom_blur, [("amount", "Amount %", 1, 100, 20, 1), ("center_x", "Center X %", 0, 100, 50, 1),
                              ("center_y", "Center Y %", 0, 100, 50, 1), ("clear", "Sharp center %", 0, 100, 0, 1),
                              ("highlights", "Light streaks %", 0, 100, 30, 1)]),
    "Spin Blur": (spin_blur, [("angle", "Angle °", -90, 90, 15, 1), ("center_x", "Center X %", 0, 100, 50, 1),
                              ("center_y", "Center Y %", 0, 100, 50, 1), ("clear", "Sharp center %", 0, 100, 0, 1),
                              ("highlights", "Light streaks %", 0, 100, 30, 1)]),
    "Directional Motion Blur": (directional_blur, [("distance", "Distance %", 0.1, 30.0, 5.0, 0.1),
                                                   ("angle", "Angle °", -180, 180, 0, 1),
                                                   ("style", "Style", "choice", MOTION_STYLES, "Even"),
                                                   ("highlights", "Light streaks %", 0, 100, 30, 1)]),
    "Trails Effect": (trails, [("copies", "Copies", 1, 20, 6, 1), ("spacing", "Spacing %", 0.2, 20.0, 4.0, 0.1),
                               ("angle", "Trail direction °", -180, 180, 180, 1), ("fade", "Fade %", 0, 100, 50, 1),
                               ("blend", "Blend", "choice", TRAIL_BLENDS, "Mix")]),
    "Speed Lines": (speed_lines, [("style", "Style", "choice", SPEED_STYLES, "Radial (focus lines)"),
                                  ("count", "Lines", 10, 500, 120, 1), ("center_x", "Center X %", 0, 100, 50, 1),
                                  ("center_y", "Center Y %", 0, 100, 50, 1), ("clear", "Clear center %", 0, 150, 35, 1),
                                  ("thickness", "Thickness %", 10, 400, 100, 5), ("angle", "Parallel: angle °", -180, 180, 0, 1),
                                  ("color", "Color", "color", "#000000"), ("blur", "Blur picture %", 0, 100, 0, 1)]),
    # Special Stylization
    "3D Anaglyph": (anaglyph, [("glasses", "Glasses", "choice", ANAGLYPH_GLASSES, "Red / cyan"),
                               ("offset", "Offset %", 0.1, 5.0, 1.0, 0.1), ("depth", "Depth", "choice", ANAGLYPH_DEPTH, "Bottom is near")]),
    "Chromatic Aberration": (chromatic_aberration, [("style", "Style", "choice", ABERRATION_STYLES, "Lens (radial)"),
                                                    ("amount", "Amount %", 0, 300, 30, 1), ("angle", "Shift angle °", -180, 180, 0, 1),
                                                    ("edge_blur", "Soft edges %", 0, 100, 20, 1),
                                                    ("center_x", "Center X %", 0, 100, 50, 1), ("center_y", "Center Y %", 0, 100, 50, 1)]),
    "Vaporwave": (vaporwave, [("palette", "Colors", "choice", list(VAPOR_PALETTES), "Pink & cyan"),
                              ("amount", "Color amount %", 0, 100, 80, 1), ("split", "Color split", 0, 20, 4, 1),
                              ("scan_lines", "Scan lines %", 0, 100, 30, 1), ("grid", "Neon grid", "choice", ["Yes", "No"], "Yes"),
                              ("horizon", "Horizon %", 10, 95, 62, 1), ("glow", "Grid glow %", 0, 100, 50, 1)]),
    "Retro 8-bit Pixels": (retro_pixels, [("pixels", "Pixels across", 16, 640, 128, 1),
                                          ("palette", "Palette", "choice", list(RETRO_PALETTES), "Fantasy console (16)"),
                                          ("colors", "Own colors: count", 2, 64, 16, 1),
                                          ("dither", "Dithering", "choice", RETRO_DITHER, "Ordered")]),
    "Stencil / Silhouette": (stencil, [("style", "Style", "choice", STENCIL_STYLES, "Stencil (2 tones)"),
                                       ("threshold", "Threshold %", 1, 99, 50, 1), ("smoothness", "Smoothness %", 0, 100, 30, 1),
                                       ("ink", "Ink", "color", "#111111"), ("paper_color", "Paper", "color", "#f2efe6"),
                                       ("paper", "Paper is", "choice", STENCIL_PAPER, "Color")]),
    "Double Exposure": (double_exposure, [("copy", "Second shot", "choice", EXPOSURE_COPIES, "Mirrored"),
                                          ("scale", "Scale %", 25, 400, 130, 1), ("rotation", "Rotation °", -180, 180, 0, 1),
                                          ("offset_x", "Move X %", -100, 100, 0, 1), ("offset_y", "Move Y %", -100, 100, 0, 1),
                                          ("blend", "Blend", "choice", EXPOSURE_BLENDS, "Screen"),
                                          ("amount", "Amount %", 0, 100, 70, 1)]),
    "Tilt-Shift Miniature": (tilt_shift, [("position", "Sharp band at %", 0, 100, 55, 1), ("width", "Band width %", 0, 100, 20, 1),
                                          ("transition", "Transition %", 0, 100, 25, 1), ("angle", "Angle °", -90, 90, 0, 1),
                                          ("blur", "Blur %", 0.2, 10.0, 1.5, 0.1), ("saturation", "Saturation %", 0, 100, 30, 1),
                                          ("contrast", "Contrast %", 0, 100, 20, 1)]),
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
    "Texture and Pattern": ["Halftone Dots", "Hatch Shading", "Paper Texture Overlay", "Canvas Texture",
                            "Embroidery Stitch", "Cracked Glass", "Snow", "Rain", "Bokeh Background Blur"],
    "Color Effects": ["Gradient Map Coloring", "Duotone / Tritone", "Infrared Simulation", "Thermal Camera",
                      "Night Vision", "Sepia Variants", "Psychedelic Colors", "Color Shift Cycling"],
    "Motion and Blur": ["Zoom Blur", "Spin Blur", "Directional Motion Blur", "Trails Effect", "Speed Lines"],
    "Special Stylization": ["3D Anaglyph", "Chromatic Aberration", "Vaporwave", "Retro 8-bit Pixels",
                            "Stencil / Silhouette", "Double Exposure", "Tilt-Shift Miniature"],
}
