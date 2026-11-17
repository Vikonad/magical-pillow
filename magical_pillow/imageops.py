"""Image processing helpers built on Pillow + numpy, working on QImages."""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from PIL import Image, ImageFilter, ImageOps
from PySide6.QtGui import QImage

WORK_FORMAT = QImage.Format.Format_ARGB32_Premultiplied


# --------------------------------------------------------------------------- conversion
def qimage_to_pil(img: QImage) -> Image.Image:
    img = img.convertToFormat(QImage.Format.Format_RGBA8888)
    w, h = img.width(), img.height()
    data = bytes(img.constBits())
    return Image.frombytes("RGBA", (w, h), data, "raw", "RGBA", img.bytesPerLine())


def pil_to_qimage(pim: Image.Image) -> QImage:
    pim = pim.convert("RGBA")
    data = pim.tobytes("raw", "RGBA")
    q = QImage(data, pim.width, pim.height, pim.width * 4, QImage.Format.Format_RGBA8888)
    return q.convertToFormat(WORK_FORMAT)  # convertToFormat detaches from `data`


def _split_alpha(pim: Image.Image, fill: bool = True):
    """Split into RGB and alpha. With `fill`, fully transparent pixels get the color of
    the nearest visible pixel (see `_fill_clear`). `_rgb_float` passes False: it runs
    pixel by pixel, so neighbours don't matter and the fill would only cost time."""
    rgba = pim.convert("RGBA")
    rgb, a = rgba.convert("RGB"), rgba.getchannel("A")
    if fill:
        rgb = _fill_clear(rgb, a)
    return rgb, a


def _fill_clear(rgb: Image.Image, a: Image.Image) -> Image.Image:
    """Give fully transparent pixels the color of the nearest visible pixel.

    Layers are premultiplied QImages, so a fully transparent pixel has no color: it
    arrives here as black. Effects that look at neighbours (blurs, edges, strokes) would
    pull that black into the shape's edge (dark fringe) or see a hard edge at the
    outline (bright line in Neon Glow, Pencil Sketch). Spreading the edge colors outwards
    first makes the edge look like the inside. Alpha is put back afterwards, so the
    filled pixels stay invisible. Images without transparent pixels are returned as-is.

    The colors come from pixels with alpha >= 128 (or the strongest alpha there is):
    pixels that are almost transparent have very coarse colors after un-premultiplying
    (alpha 1 allows only 0 or 255), and would otherwise spread noise.
    """
    av = np.asarray(a)
    clear = av == 0
    top = int(av.max())
    if top == 0 or not clear.any():
        return rgb
    cv2 = _cv()
    src = av >= min(128, top)
    # The nearest source pixel of a transparent pixel is always on the source area's
    # rim, so only rim pixels are labelled: far fewer labels, a much smaller table.
    rim = src & (cv2.erode(src.view(np.uint8), np.ones((3, 3), np.uint8),
                           borderType=cv2.BORDER_REPLICATE) == 0)
    # Labels: each rim pixel gets its own number (1, 2, … in reading order); every other
    # pixel gets the number of its nearest rim pixel.
    _, labels = cv2.distanceTransformWithLabels((~rim).view(np.uint8), cv2.DIST_L2, 5,
                                                labelType=cv2.DIST_LABEL_PIXEL)
    # Work on RGBA seen as one uint32 per pixel: one table lookup per pixel, not three.
    rgba = cv2.cvtColor(np.asarray(rgb), cv2.COLOR_RGB2RGBA)
    px = rgba.view(np.uint32)[..., 0]
    lut = np.zeros(int(rim.sum()) + 1, np.uint32)
    lut[labels[rim]] = px[rim]

    def strip(y0, y1):
        np.copyto(px[y0:y1], np.take(lut, labels[y0:y1]), where=clear[y0:y1])
    _in_strips(px.shape[0], strip)
    return Image.fromarray(cv2.cvtColor(rgba, cv2.COLOR_RGBA2RGB), "RGB")


def _rgb_only(fn):
    """Wrap an RGB->RGB operation so it keeps the alpha channel untouched."""
    def run(pim: Image.Image) -> Image.Image:
        rgb, a = _split_alpha(pim)
        out = fn(rgb).convert("RGB")
        out.putalpha(a)
        return out
    return run


def _spatial(filt):
    """Apply a spatial filter in premultiplied space so transparent edges don't darken."""
    def run(pim: Image.Image) -> Image.Image:
        pm = pim.convert("RGBA").convert("RGBa")
        return pm.filter(filt() if callable(filt) else filt).convert("RGBA")
    return run


# --------------------------------------------------------------------------- filters
def grayscale(pim):
    return _rgb_only(lambda im: ImageOps.grayscale(im).convert("RGB"))(pim)


def invert(pim):
    return _rgb_only(ImageOps.invert)(pim)


def sepia(pim):
    def fn(im):
        arr = np.asarray(im, dtype=np.float32)
        m = np.array([[0.393, 0.769, 0.189],
                      [0.349, 0.686, 0.168],
                      [0.272, 0.534, 0.131]], dtype=np.float32)
        out = np.clip(arr @ m.T, 0, 255).astype(np.uint8)
        return Image.fromarray(out, "RGB")
    return _rgb_only(fn)(pim)


def gaussian_blur(pim, radius=3.0):
    return _spatial(ImageFilter.GaussianBlur(radius))(pim)


def box_blur(pim, radius=3):
    return _spatial(ImageFilter.BoxBlur(radius))(pim)


def sharpen(pim, amount=200):
    """amount 100..400 %: 100 changes nothing; higher values push the image away from a
    slightly blurred copy of itself (like the old Colors panel's Sharpness slider)."""
    # result = soft + f·(image − soft), where soft is Pillow's SMOOTH (3×3: 1s around a 5,
    # /13). Written as one 3×3 kernel, because Pillow runs kernels without holding the GIL
    # (Image.blend holds it and stalled the UI for ~0.4 s on 4000×3000).
    f = amount / 100
    side = -(f - 1) / 13
    weights = [side] * 4 + [f - (f - 1) * 5 / 13] + [side] * 4
    return _spatial(ImageFilter.Kernel((3, 3), weights, scale=1))(pim)


def unsharp_mask(pim, radius=2.0, percent=150, threshold=3):
    """Classic unsharp mask: add back `percent` of (image − Gaussian blur of `radius`).
    Differences smaller than `threshold` (0..255) are left alone, so flat areas and fine
    noise don't get sharpened."""
    return _rgb_only(lambda im: im.filter(ImageFilter.UnsharpMask(radius, int(percent), int(threshold))))(pim)


def smooth(pim):
    return _spatial(ImageFilter.SMOOTH_MORE)(pim)


def find_edges(pim):
    return _rgb_only(lambda im: im.filter(ImageFilter.FIND_EDGES))(pim)


def emboss(pim):
    return _rgb_only(lambda im: im.filter(ImageFilter.EMBOSS))(pim)


def contour(pim):
    return _rgb_only(lambda im: im.filter(ImageFilter.CONTOUR))(pim)




def _stats_mask(alpha: np.ndarray) -> np.ndarray | None:
    """Which pixels whole-image statistics (histograms, percentiles) should look at.

    Fully transparent pixels can't be seen, and after `_fill_clear` they carry copies of
    the edge colors, so counting them would skew the statistics (a small cut-out on a big
    empty layer would be measured mostly by its outline colors). Like `_fill_clear`,
    only pixels with alpha >= 128 (or the strongest alpha there is) count: nearly
    transparent pixels have very coarse colors (alpha 1 allows only 0 or 255) that would
    land in the histogram's extremes. Returns None when every pixel counts.
    """
    top = int(alpha.max())
    if top == 0 or alpha.min() >= min(128, top):
        return None
    return alpha >= min(128, top)


def _with_stats_mask(fn):
    """Wrap fn(rgb_image, mask_image_or_None) as an RGB-only operation, where the mask
    (mode "L") marks the pixels its statistics should count (see `_stats_mask`)."""
    def run(pim: Image.Image) -> Image.Image:
        rgb, a = _split_alpha(pim)
        m = _stats_mask(np.asarray(a))
        out = fn(rgb, None if m is None else Image.fromarray(m.view(np.uint8) * 255, "L")).convert("RGB")
        out.putalpha(a)
        return out
    return run


def auto_contrast(pim):
    return _with_stats_mask(lambda im, mask: ImageOps.autocontrast(im, cutoff=1, mask=mask))(pim)


def equalize(pim):
    return _with_stats_mask(lambda im, mask: ImageOps.equalize(im, mask=mask))(pim)


# --------------------------------------------------------------------------- effects
def pixelate(pim, block=8):
    block = max(1, int(block))
    w, h = pim.size
    small = pim.convert("RGBA").convert("RGBa").resize(
        (max(1, w // block), max(1, h // block)), Image.Resampling.BOX)
    return small.resize((w, h), Image.Resampling.NEAREST).convert("RGBA")


def add_noise(pim, amount=25, seed=None):
    # `seed` makes the noise repeatable: the undo history re-runs effects and must get the
    # same pixels again (MainWindow.run_pil_op picks a seed for every application).
    def fn(im):
        arr = np.asarray(im, dtype=np.int16)
        noise = np.random.default_rng(seed).integers(-amount, amount + 1, arr.shape[:2] + (1,), dtype=np.int16)
        return Image.fromarray(np.clip(arr + noise, 0, 255).astype(np.uint8), "RGB")
    return _rgb_only(fn)(pim)


def vignette(pim, strength=0.6):
    def fn(im):
        w, h = im.size
        y, x = np.ogrid[0:h, 0:w]
        cx, cy = (w - 1) / 2, (h - 1) / 2
        d = np.sqrt(((x - cx) / max(cx, 1)) ** 2 + ((y - cy) / max(cy, 1)) ** 2) / np.sqrt(2)
        mask = np.clip(1.0 - strength * d ** 2 * 1.6, 0, 1)[..., None]
        arr = np.asarray(im, dtype=np.float32) * mask
        return Image.fromarray(arr.astype(np.uint8), "RGB")
    return _rgb_only(fn)(pim)


# --------------------------------------------------------------------------- basic adjustments
# These work on float RGB in 0..1 with numpy. `_rgb_float` runs them in strips of rows, so
# a 12-megapixel image never needs more than a few small float copies at once, and keeps
# the alpha channel untouched.
_LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)   # Rec. 709 weights
_STRIP = 256


def _rgb_float(fn):
    """Wrap fn(rgb: float32 array H×W×3 in 0..1) -> array; result is clipped and rounded."""
    def run(pim):
        rgb, a = _split_alpha(pim, fill=False)
        src = np.asarray(rgb)
        out = np.empty_like(src)
        for y in range(0, src.shape[0], _STRIP):
            strip = src[y:y + _STRIP].astype(np.float32) / 255
            out[y:y + _STRIP] = (np.clip(fn(strip), 0, 1) * 255 + 0.5).astype(np.uint8)
        im = Image.fromarray(out, "RGB")
        im.putalpha(a)
        return im
    return run


def _luma(arr):
    return arr @ _LUMA


def _smoothstep(e0, e1, x):
    t = np.clip((x - e0) / (e1 - e0), 0, 1)
    return t * t * (3 - 2 * t)


def brightness(pim, amount=0):
    """amount -100..100 %: scales the colors (black stays black)."""
    f = 1 + amount / 100
    return _rgb_float(lambda a: a * f)(pim)


def contrast(pim, amount=0):
    """amount -100..100 %: pushes colors away from (or towards) middle gray."""
    f = 1 + amount / 100
    return _rgb_float(lambda a: (a - 0.5) * f + 0.5)(pim)


def saturation(pim, amount=0):
    """amount -100..100 %: -100 is grayscale, +100 doubles the color."""
    f = 1 + amount / 100

    def fn(a):
        lum = _luma(a)[..., None]
        return lum + (a - lum) * f
    return _rgb_float(fn)(pim)


def hue_shift(pim, degrees=0):
    """Rotate all hues around the color wheel, keeping brightness (the CSS hue-rotate matrix)."""
    t = np.radians(degrees)
    c, s = np.cos(t), np.sin(t)
    m = np.array([
        [0.213 + c * 0.787 - s * 0.213, 0.715 - c * 0.715 - s * 0.715, 0.072 - c * 0.072 + s * 0.928],
        [0.213 - c * 0.213 + s * 0.143, 0.715 + c * 0.285 + s * 0.140, 0.072 - c * 0.072 - s * 0.283],
        [0.213 - c * 0.213 - s * 0.787, 0.715 - c * 0.715 + s * 0.715, 0.072 + c * 0.928 + s * 0.072],
    ], dtype=np.float32)
    return _rgb_float(lambda a: a @ m.T)(pim)


def gamma_correction(pim, gamma=1.0):
    """gamma > 1 brightens the midtones, < 1 darkens them; black and white stay put."""
    inv = 1 / gamma
    return _rgb_float(lambda a: np.power(a, inv))(pim)


def color_balance(pim, shadows_r=0, shadows_g=0, shadows_b=0, midtones_r=0, midtones_g=0, midtones_b=0,
                  highlights_r=0, highlights_g=0, highlights_b=0):
    """Push red/green/blue up or down (-100..100) separately in dark, middle and bright areas.

    Like most editors' Color Balance with "preserve luminosity": the brightness of every
    pixel is kept, only its color moves.
    """
    shifts = np.array([[shadows_r, shadows_g, shadows_b],
                       [midtones_r, midtones_g, midtones_b],
                       [highlights_r, highlights_g, highlights_b]], dtype=np.float32) / 100 * 0.3

    def fn(a):
        lum = _luma(a)
        w_s, w_h = (1 - lum) ** 2, lum ** 2                 # how much each tone range applies
        w_m = 1 - w_s - w_h
        out = a + w_s[..., None] * shifts[0] + w_m[..., None] * shifts[1] + w_h[..., None] * shifts[2]
        return out + (lum - _luma(out))[..., None]           # keep the original brightness
    return _rgb_float(fn)(pim)


def _to_linear(a):
    return np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)


def _to_srgb(a):
    a = np.clip(a, 0, 1)
    return np.where(a <= 0.0031308, a * 12.92, 1.055 * a ** (1 / 2.4) - 0.055)


def exposure(pim, stops=0.0):
    """Like changing a camera's exposure: +1 stop doubles the light (in linear light)."""
    f = 2.0 ** stops
    return _rgb_float(lambda a: _to_srgb(_to_linear(a) * f))(pim)


def _temperature_gains(temperature: float, tint: float = 0.0) -> np.ndarray:
    """Per-channel multipliers: temperature -100 (cool/blue) .. 100 (warm/yellow), tint
    -100 (green) .. 100 (magenta). Scaled so overall brightness stays the same."""
    k, t = temperature / 100, tint / 100
    g = np.array([1 + 0.2 * k, 1 - 0.2 * t, 1 - 0.2 * k], dtype=np.float32)
    return g / float(g @ _LUMA)


def temperature(pim, amount=0):
    gains = _temperature_gains(amount)
    return _rgb_float(lambda a: a * gains)(pim)


def white_balance(pim, auto=100, temperature=0, tint=0):
    """Remove a color cast. `auto` (0..100 %) uses the "gray world" idea: on average a
    photo should be neutral gray, so each channel is scaled until their averages match.
    `temperature` and `tint` then adjust by hand (0 auto = fully manual)."""
    rgba = np.asarray(pim.convert("RGBA"))
    gains = np.ones(3, dtype=np.float32)
    if auto:
        visible = rgba[..., 3] > 0                      # ignore transparent pixels
        if visible.any():
            means = rgba[..., :3][visible].mean(axis=0, dtype=np.float64)
            if means.min() > 0:
                full = np.clip(means.mean() / means, 0.25, 4.0)   # don't explode on one-color images
                gains = (1 + (full - 1) * auto / 100).astype(np.float32)
    gains = gains * _temperature_gains(temperature, tint)
    return _rgb_float(lambda a: a * gains)(pim)


def highlights(pim, amount=0):
    """amount -100 (recover / darken bright areas) .. 100 (brighten them). Dark areas are
    left alone; the effect fades in from the midtones up."""
    s = amount / 100

    def fn(a):
        lum = _luma(a)
        m = _smoothstep(0.45, 1.0, lum)
        room = (1 - lum) if s > 0 else lum                  # brighten towards white, darken towards gray
        return a + (s * m * 0.5 * room)[..., None]
    return _rgb_float(fn)(pim)


# --------------------------------------------------------------------------- blurs (OpenCV)
# OpenCV runs these in C++ on several cores and releases the GIL, so they don't stall the
# UI from a worker thread. It is imported on first use to keep app start-up fast.
def _cv():
    import cv2
    return cv2


def _premultiplied(fn):
    """Run fn(arr: uint8 H×W×4 premultiplied RGBA) -> array of the same shape.

    Blurs mix neighbouring pixels; doing that on premultiplied pixels stops transparent
    areas (whose color is meaningless) from bleeding dark fringes into the edges.
    """
    def run(pim):
        arr = np.asarray(pim.convert("RGBA").convert("RGBa"))
        out = np.ascontiguousarray(fn(np.ascontiguousarray(arr)))
        return Image.fromarray(out, "RGBa").convert("RGBA")
    return run


STRIP_ROWS = 128   # height of the strips _in_strips works on


def _in_strips(h: int, fn):
    """Call fn(y0, y1) for every strip of STRIP_ROWS rows of an image `h` rows high, on
    several threads at once.

    For slow OpenCV work on big images: OpenCV lets go of Python's lock, so the strips
    really run in parallel, and a strip's buffers fit in the CPU cache. The strips are
    always the same size, so the result never depends on how many CPUs there are (the
    history replay needs exactly the same pixels every time).
    """
    starts = range(0, h, STRIP_ROWS)
    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as pool:
        list(pool.map(lambda y0: fn(y0, min(h, y0 + STRIP_ROWS)), starts))


def _filter2d_strips(src: np.ndarray, k: np.ndarray) -> np.ndarray:
    """cv2.filter2D(src, -1, k, borderType=BORDER_REPLICATE) for a square, odd-sized
    kernel, done in strips (see _in_strips). Each strip gets the rows above and below it
    that the kernel reaches; at the image's top and bottom those repeat the edge row,
    like BORDER_REPLICATE."""
    cv2 = _cv()
    h = src.shape[0]
    r = k.shape[0] // 2
    out = np.empty_like(src)

    def part(y0, y1):
        p0, p1 = max(0, y0 - r), min(h, y1 + r)
        piece = src[p0:p1]
        top, bottom = r - (y0 - p0), r - (p1 - y1)
        if top or bottom:
            piece = cv2.copyMakeBorder(piece, top, bottom, 0, 0, cv2.BORDER_REPLICATE)
        res = cv2.filter2D(piece, -1, k, borderType=cv2.BORDER_REPLICATE)
        out[y0:y1] = res[r:r + (y1 - y0)]
    _in_strips(h, part)
    return out


def _convolve(kernel):
    """Premultiplied convolution with a float kernel that sums to 1 (OpenCV switches to
    an FFT for big kernels by itself). Pixels past the edge repeat the edge pixel."""
    k = (kernel / kernel.sum()).astype(np.float32)
    return _premultiplied(lambda a: _cv().filter2D(a, -1, k, borderType=_cv().BORDER_REPLICATE))


def median_blur(pim, size=5):
    """Each pixel becomes the median of its size×size neighbourhood: removes specks and
    noise while keeping edges sharper than a Gaussian blur."""
    size = int(size) | 1                                  # must be odd
    return _rgb_only(lambda im: Image.fromarray(_cv().medianBlur(np.asarray(im), size), "RGB"))(pim)


def bilateral_blur(pim, radius=5, edges=50):
    """Blur that keeps edges: neighbours only count if their color is close (within about
    `edges`, 1..150). Good for smoothing skin or noise without losing outlines."""
    d = 2 * int(radius) + 1

    def fn(im):
        return Image.fromarray(_cv().bilateralFilter(np.asarray(im), d, float(edges), radius / 2 + 0.5), "RGB")
    return _rgb_only(fn)(pim)


def motion_blur(pim, distance=20, angle=0):
    """Smear along a straight line, like a moving camera: `distance` in pixels, `angle` in
    degrees (0 = horizontal, 90 = vertical)."""
    n = max(1, int(distance))
    size = n + 2 + (n + 1) % 2                            # odd, with room for anti-aliasing
    k = np.zeros((size * 4, size * 4), np.float32)        # drawn 4× larger, then shrunk: smooth line
    c = size * 2
    t = np.radians(angle)
    dx, dy = np.cos(t) * n * 2, -np.sin(t) * n * 2        # minus: image y points down
    _cv().line(k, (round((c - dx) * 16), round((c - dy) * 16)), (round((c + dx) * 16), round((c + dy) * 16)),
               1.0, thickness=4, lineType=_cv().LINE_AA, shift=4)
    k = _cv().resize(k, (size, size), interpolation=_cv().INTER_AREA)
    return _convolve(k)(pim)


def lens_blur(pim, radius=10, highlights=40):
    """Out-of-focus blur with a round aperture: bright spots become discs ("bokeh") instead
    of soft smudges. `highlights` (0..100 %) makes the bright parts bloom like a real lens:
    the blur is done on a brightened copy, then brought back."""
    r = max(1, int(radius))
    size = 2 * r + 1
    k = np.zeros((size * 4, size * 4), np.float32)
    _cv().circle(k, (size * 2 * 16, size * 2 * 16), r * 4 * 16, 1.0, -1, _cv().LINE_AA, shift=4)
    k = _cv().resize(k, (size, size), interpolation=_cv().INTER_AREA)
    k = (k / k.sum()).astype(np.float32)
    g = 1 + 2 * highlights / 100                          # 1 = plain; up to 3 = strong bloom

    # 0..255 -> (v/255)**g as a table: much faster than raising every pixel to a power.
    curve = ((np.arange(256, dtype=np.float32) / 255) ** g).astype(np.float32)
    plain = np.arange(256, dtype=np.float32) / 255

    def fn(a):
        cv2 = _cv()
        # Color is curved by g (premultiplied, so it fades with alpha); the alpha channel
        # must stay a plain blur, so it goes through the same blur without the curve.
        f = np.empty(a.shape, np.float32)
        f[..., :3] = curve[a[..., :3]]
        f[..., 3] = plain[a[..., 3]]
        out = _filter2d_strips(f, k)
        np.clip(out, 0, 1, out=out)
        rgb = cv2.pow(np.ascontiguousarray(out[..., :3]), 1 / g)
        # Color can't exceed alpha in premultiplied form.
        out[..., :3] = np.minimum(rgb, out[..., 3:4])
        return (out * 255 + 0.5).astype(np.uint8)
    return _premultiplied(fn)(pim)


RADIAL_TYPES = ["Zoom", "Spin"]


def radial_blur(pim, kind="Zoom", amount=20, center_x=50, center_y=50):
    """Zoom: streaks pointing away from a center, like zooming during the exposure. Spin:
    circular streaks around it. `amount` is % zoom or degrees of spin; the center is in %
    of the area's width/height."""
    def fn(a):
        cv2 = _cv()
        h, w = a.shape[:2]
        cx, cy = (w - 1) * center_x / 100, (h - 1) * center_y / 100
        # How far the farthest corner moves decides the number of samples (enough that
        # the copies blend into smooth streaks; capped to keep it fast).
        far = max(np.hypot(x - cx, y - cy) for x in (0, w - 1) for y in (0, h - 1))
        move = far * amount / 100 if kind == "Zoom" else far * np.radians(amount)
        n = int(np.clip(move / 1.5, 2, 96))
        mats = []
        for i in range(n):
            t = i / (n - 1)
            if kind == "Zoom":
                mats.append(cv2.getRotationMatrix2D((cx, cy), 0, 1 + amount / 100 * t))
            else:
                mats.append(cv2.getRotationMatrix2D((cx, cy), amount * (t - 0.5), 1))
        # warpAffine maps output pixels back to the source with the inverse matrix; with
        # that one, a strip starting at row y0 is just a shift of its last column.
        invs = [cv2.invertAffineTransform(m) for m in mats]
        out = np.empty_like(a)

        def part(y0, y1):
            # The average of the n moved copies, for rows y0..y1. Summed as integers
            # (exact: at most 96 × 255 fits in uint16), rounded half up.
            acc = np.zeros((y1 - y0, w, 4), np.uint16)
            for inv in invs:
                ms = inv.copy()
                ms[:, 2] += inv[:, 1] * y0    # output row 0 of the strip is image row y0
                cv2.add(acc, cv2.warpAffine(a, ms, (w, y1 - y0), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                                            borderMode=cv2.BORDER_REPLICATE), dst=acc, dtype=cv2.CV_16U)
            out[y0:y1] = (2 * acc.astype(np.uint32) + n) // (2 * n)
        _in_strips(h, part)
        return out
    return _premultiplied(fn)(pim)


# --------------------------------------------------------------------------- sharpening
def _premul_rgb(fn):
    """Run fn(rgb: float32 H×W×3 premultiplied, 0..1) -> rgb on the whole image.

    For sharpening: working on premultiplied color means transparent pixels (color 0)
    don't create dark halos around shapes. The result is clamped to 0..alpha (a
    premultiplied color can't be brighter than its alpha) and alpha itself is kept.
    """
    def run(pim):
        arr = np.asarray(pim.convert("RGBA").convert("RGBa"))
        rgb = arr[..., :3].astype(np.float32) / 255
        alpha = arr[..., 3:4].astype(np.float32) / 255
        out = np.clip(fn(rgb), 0, alpha)
        res = np.empty_like(arr)
        res[..., :3] = (out * 255 + 0.5).astype(np.uint8)
        res[..., 3] = arr[..., 3]
        return Image.fromarray(res, "RGBa").convert("RGBA")
    return run


def _gauss(a, sigma):
    cv2 = _cv()
    return cv2.GaussianBlur(a, (0, 0), float(sigma), borderType=cv2.BORDER_REPLICATE)


HIGH_PASS_OUTPUTS = ["Sharpened image", "High-pass layer"]


def high_pass(pim, radius=3.0, amount=100, output="Sharpened image"):
    """Keep only the detail finer than `radius`: image − blurred image.

    "High-pass layer" shows that detail on middle gray (like the classic High Pass filter,
    to use as an Overlay layer). "Sharpened image" does that overlay straight away;
    `amount` scales the detail.
    """
    k = amount / 100

    def fn(a):
        detail = (a - _gauss(a, radius)) * k
        if output == "High-pass layer":
            return 0.5 + detail
        hp = np.clip(0.5 + detail, 0, 1)                   # Overlay blend of the layer on the image
        return np.where(a < 0.5, 2 * a * hp, 1 - 2 * (1 - a) * (1 - hp))
    return _premul_rgb(fn)(pim)


def laplacian_sharpen(pim, amount=50, neighbours="4"):
    """Subtract the Laplacian (how much a pixel differs from its neighbours): edges get
    crisper. `neighbours` "4" uses up/down/left/right, "8" also the diagonals (stronger)."""
    if neighbours == "8":
        lap = np.array([[1, 1, 1], [1, -8, 1], [1, 1, 1]], np.float32)
    else:
        lap = np.array([[0, 1, 0], [1, -4, 1], [0, 1, 0]], np.float32)
    k = np.zeros((3, 3), np.float32)
    k[1, 1] = 1
    k -= lap * amount / 100                               # image − amount·Laplacian, as one kernel

    def fn(a):
        cv2 = _cv()
        return cv2.filter2D(a, -1, k, borderType=cv2.BORDER_REPLICATE)
    return _premul_rgb(fn)(pim)


def clarity(pim, amount=40, radius=30):
    """Local contrast in the midtones: boosts large soft details (radius 5..100 px) the
    way "Clarity" sliders do in photo editors. Shadows and highlights are protected;
    negative amounts soften instead."""
    k = amount / 100

    def fn(a):
        lum = _luma(a)
        detail = lum - _gauss(lum, radius)
        mid = 1 - (2 * lum - 1) ** 2                      # 1 in the midtones, 0 at black/white
        return a + (k * detail * mid)[..., None]
    return _premul_rgb(fn)(pim)


# --------------------------------------------------------------------------- edge detection
# All of these look at brightness only and give a grayscale edge map. Strength 100 % is
# scaled so a full black→white step gives a full-strength (white) edge.
EDGE_DIRECTIONS = ["All", "Vertical only", "Horizontal only"]
EDGE_LOOKS = ["White on black", "Black on white"]

# name: (x kernel, normalization). The y kernel is the transpose. Normalization = the
# response to a 0→1 step, so dividing by it puts a full step at 1.
_GRADIENT_KERNELS = {
    "sobel": (np.array([[-1, 0, 1], [-2, 0, 2], [-1, 0, 1]], np.float32), 4.0),
    "scharr": (np.array([[-3, 0, 3], [-10, 0, 10], [-3, 0, 3]], np.float32), 16.0),
    "prewitt": (np.array([[-1, 0, 1], [-1, 0, 1], [-1, 0, 1]], np.float32), 3.0),
}


def _gray_spatial(fn):
    """Run fn(lum: float32 H×W in 0..1) -> gray H×W on the whole image; alpha is kept."""
    def run(pim):
        rgb, a = _split_alpha(pim)
        lum = _luma(np.asarray(rgb).astype(np.float32) / 255)
        g = np.clip(fn(lum), 0, 1)
        out = np.repeat((g * 255 + 0.5).astype(np.uint8)[..., None], 3, axis=-1)
        im = Image.fromarray(out, "RGB")
        im.putalpha(a)
        return im
    return run


def _look(mag, strength, look):
    g = np.clip(mag * strength / 100, 0, 1)
    return 1 - g if look == "Black on white" else g


def _filter(a, k):
    cv2 = _cv()
    return cv2.filter2D(a, -1, k, borderType=cv2.BORDER_REPLICATE)


def _gradient_edges(name):
    kx, norm = _GRADIENT_KERNELS[name]

    def edges(pim, direction="All", strength=100, look="White on black"):
        def fn(lum):
            gx = _filter(lum, kx) if direction != "Horizontal only" else 0
            gy = _filter(lum, kx.T) if direction != "Vertical only" else 0
            return _look(np.sqrt(gx * gx + gy * gy) / norm, strength, look)
        return _gray_spatial(fn)(pim)
    edges.__name__ = f"{name}_edges"
    edges.__qualname__ = edges.__name__   # so a helper process could find it by name
    return edges


sobel_edges = _gradient_edges("sobel")
scharr_edges = _gradient_edges("scharr")
prewitt_edges = _gradient_edges("prewitt")


ROBERTS_DIRECTIONS = ["All", "Lines along ↘", "Lines along ↙"]


def roberts_edges(pim, direction="All", strength=100, look="White on black"):
    """Roberts cross: 2×2 diagonal differences. The thinnest, most noise-sensitive edges.
    Its two kernels are diagonal, so the direction choice is per diagonal (vertical and
    horizontal sides show up in both)."""
    k1 = np.array([[1, 0], [0, -1]], np.float32)          # differences along ↘: finds lines along ↙
    k2 = np.array([[0, 1], [-1, 0]], np.float32)          # differences along ↙: finds lines along ↘

    def fn(lum):
        g1 = _filter(lum, k1) if direction != "Lines along ↘" else 0
        g2 = _filter(lum, k2) if direction != "Lines along ↙" else 0
        return _look(np.sqrt(g1 * g1 + g2 * g2), strength, look)
    return _gray_spatial(fn)(pim)


def canny_edges(pim, low=50, high=150, blur=1.0, look="White on black"):
    """Canny: thin (1 px), connected outlines. Edges stronger than `high` are kept, and
    weaker ones down to `low` only where they continue a strong edge. `blur` (Gaussian σ,
    0 = none) first, so noise doesn't make edges."""
    def fn(lum):
        cv2 = _cv()
        g = (lum * 255 + 0.5).astype(np.uint8)
        if blur > 0:
            g = cv2.GaussianBlur(g, (0, 0), float(blur), borderType=cv2.BORDER_REPLICATE)
        e = cv2.Canny(g, float(min(low, high)), float(max(low, high)), L2gradient=True)
        return _look(e.astype(np.float32) / 255, 100, look)
    return _gray_spatial(fn)(pim)


def log_edges(pim, sigma=2.0, strength=100, look="White on black"):
    """Laplacian of Gaussian: blur by `sigma`, then the Laplacian. Larger sigma finds
    bigger, softer edges and ignores fine detail and noise."""
    # sigma² makes the response independent of scale; 4.13 ≈ √(2πe) puts a full step at 1.
    scale = 4.13 * sigma * sigma

    def fn(lum):
        cv2 = _cv()
        b = cv2.GaussianBlur(lum, (0, 0), float(sigma), borderType=cv2.BORDER_REPLICATE)
        lap = cv2.Laplacian(b, cv2.CV_32F, ksize=1, borderType=cv2.BORDER_REPLICATE)
        return _look(np.abs(lap) * scale, strength, look)
    return _gray_spatial(fn)(pim)


SKETCH_COLORS = ["Gray", "Colored"]


def sketch_edges(pim, width=8, darkness=2.0, color="Gray"):
    """Pencil-sketch look: dark lines on white. Classic "color dodge" trick: divide the
    image by a blurred negative of itself; flat areas go white, edges stay dark.
    `width` is the blur size (thicker, softer lines), `darkness` deepens the lines.
    "Colored" tints the sketch with the picture's own colors."""
    def run(pim):
        cv2 = _cv()
        rgb, a = _split_alpha(pim)
        src = np.asarray(rgb).astype(np.float32) / 255
        lum = _luma(src)
        blur = cv2.GaussianBlur(1 - lum, (0, 0), float(width), borderType=cv2.BORDER_REPLICATE)
        sk = np.clip(lum / np.maximum(1 - blur, 1e-4), 0, 1) ** darkness
        if color == "Colored":
            out = sk[..., None] * (0.45 + 0.55 * src)      # lighter version of the colors
        else:
            out = np.repeat(sk[..., None], 3, axis=-1)
        im = Image.fromarray((np.clip(out, 0, 1) * 255 + 0.5).astype(np.uint8), "RGB")
        im.putalpha(a)
        return im
    return run(pim)


# --------------------------------------------------------------------------- noise
# The random ones take `seed` (filled in by run_pil_op / the panel) so the same noise comes
# back every time: the preview, the applied result and every undo replay all match.
NOISE_COLORS = ["Color", "Monochrome"]


def _noise_rgb(fn, stats_mask: bool = False):
    """Run fn(rgb: float32 H×W×3 in 0..1) -> rgb on the whole image (not in strips: the
    noise must come from one random sequence); result clipped and rounded, alpha kept.
    With `stats_mask`, fn is called as fn(rgb, mask): `_stats_mask` of the alpha (or
    None), for effects that measure the whole image."""
    def run(pim):
        rgb, a = _split_alpha(pim)
        arr = np.asarray(rgb).astype(np.float32) / 255
        out = fn(arr, _stats_mask(np.asarray(a))) if stats_mask else fn(arr)
        im = Image.fromarray((np.clip(out, 0, 1) * 255 + 0.5).astype(np.uint8), "RGB")
        im.putalpha(a)
        return im
    return run


def _normal(rng, shape, mono):
    """Standard normal noise; one value per pixel (copied to R, G, B) if mono."""
    if mono:
        return np.repeat(rng.standard_normal(shape[:2], dtype=np.float32)[..., None], 3, axis=-1)
    return rng.standard_normal(shape, dtype=np.float32)


def gaussian_noise(pim, amount=20, color="Color", seed=None):
    """Add random noise with a bell-curve spread; `amount` is its standard deviation in
    0..255 levels."""
    def fn(a):
        rng = np.random.default_rng(seed)
        return a + _normal(rng, a.shape, color == "Monochrome") * (amount / 255)
    return _noise_rgb(fn)(pim)


def salt_and_pepper(pim, amount=5, salt=50, color="Monochrome", seed=None):
    """Set `amount` % of the pixels to pure white (salt) or black (pepper); `salt` is the
    share of white ones. "Color" hits each channel separately (colored specks)."""
    def fn(a):
        rng = np.random.default_rng(seed)
        shape = a.shape[:2] + ((1,) if color == "Monochrome" else (3,))
        r = rng.random(shape, dtype=np.float32)
        p = amount / 100
        out = a.copy()
        hit_salt, hit_pepper = r < p * salt / 100, (r >= p * salt / 100) & (r < p)
        out[np.broadcast_to(hit_salt, a.shape)] = 1
        out[np.broadcast_to(hit_pepper, a.shape)] = 0
        return out
    return _noise_rgb(fn)(pim)


def speckle_noise(pim, amount=20, color="Color", seed=None):
    """Multiplicative noise: each pixel is scaled by (1 + noise), so bright areas get
    grainier and black stays black (like radar or ultrasound speckle). `amount` = % spread."""
    def fn(a):
        rng = np.random.default_rng(seed)
        return a * (1 + _normal(rng, a.shape, color == "Monochrome") * (amount / 100))
    return _noise_rgb(fn)(pim)


def remove_noise(pim, strength=6, color_strength=10):
    """OpenCV's non-local means denoising: each pixel is averaged with pixels whose
    *surroundings* look alike, so texture and edges survive better than with a blur.
    `strength` for brightness noise, `color_strength` for color blotches (0 = leave)."""
    def fn(im):
        cv2 = _cv()
        bgr = np.ascontiguousarray(np.asarray(im)[..., ::-1])
        out = cv2.fastNlMeansDenoisingColored(bgr, None, float(strength), float(color_strength), 7, 21)
        return Image.fromarray(np.ascontiguousarray(out[..., ::-1]), "RGB")
    return _rgb_only(fn)(pim)


def film_grain(pim, amount=25, size=1.5, color="Monochrome", seed=None):
    """Film-like grain: soft clumps of noise (`size` in px) that are strongest in the
    midtones and fade out in deep shadows and bright highlights."""
    def fn(a):
        cv2 = _cv()
        rng = np.random.default_rng(seed)
        h, w = a.shape[:2]
        sh, sw = max(1, round(h / size)), max(1, round(w / size))
        chans = 1 if color == "Monochrome" else 3
        small = rng.standard_normal((sh, sw, chans), dtype=np.float32)
        grain = cv2.resize(small, (w, h), interpolation=cv2.INTER_CUBIC).reshape(h, w, chans)
        grain /= max(float(grain.std()), 1e-6)            # same strength at every size
        if chans == 3:                                     # color grain: mostly brightness, a little hue
            grain = 0.7 * grain.mean(axis=-1, keepdims=True) + 0.3 * grain
        lum = _luma(a)[..., None]
        mid = 4 * lum * (1 - lum)                          # 1 at middle gray, 0 at black/white
        return a + grain * mid * (amount / 100) * 0.25
    return _noise_rgb(fn)(pim)


# --------------------------------------------------------------------------- morphology
MORPH_SHAPES = ["Circle", "Square", "Cross"]
FOREGROUNDS = ["Bright", "Dark"]


def _kernel(size, shape):
    cv2 = _cv()
    kind = {"Circle": cv2.MORPH_ELLIPSE, "Square": cv2.MORPH_RECT, "Cross": cv2.MORPH_CROSS}[shape]
    d = 2 * int(size) + 1
    return cv2.getStructuringElement(kind, (d, d))


def _morph(op_name):
    """Erosion / dilation / opening / closing on premultiplied RGBA.

    Premultiplied, all four channels together: on a layer with transparency, erosion
    shrinks a shape and dilation grows it (alpha takes part), and the premultiplied rule
    (color ≤ alpha) still holds because min/max keep it per channel.
    """
    def op(pim, size=2, shape="Circle"):
        def fn(a):
            cv2 = _cv()
            k = _kernel(size, shape)
            if op_name == "erode":
                return cv2.erode(a, k)
            if op_name == "dilate":
                return cv2.dilate(a, k)
            kind = cv2.MORPH_OPEN if op_name == "open" else cv2.MORPH_CLOSE
            return cv2.morphologyEx(a, kind, k)
        return _premultiplied(fn)(pim)
    op.__name__ = op.__qualname__ = f"morph_{op_name}"   # picklable by name
    return op


morph_erode = _morph("erode")
morph_dilate = _morph("dilate")
morph_open = _morph("open")
morph_close = _morph("close")


# Neighbour offsets P2..P9 (clockwise from north) in a flattened image of width w.
def _ring_offsets(w):
    return np.array([-w, -w + 1, 1, w + 1, w, w - 1, -1, -w - 1], np.intp)


def _zs_tables():
    """For each of the 256 neighbourhoods (bit i = neighbour P(i+2) is set): may the
    center pixel be removed in Zhang–Suen sub-step 0 / 1?"""
    t = np.zeros((2, 256), bool)
    for code in range(256):
        p = [(code >> i) & 1 for i in range(8)]           # P2..P9
        b = sum(p)
        a = sum(1 for i in range(8) if p[i] == 0 and p[(i + 1) % 8] == 1)
        p2, p4, p6, p8 = p[0], p[2], p[4], p[6]
        ok = 2 <= b <= 6 and a == 1
        t[0, code] = ok and p2 * p4 * p6 == 0 and p4 * p6 * p8 == 0
        t[1, code] = ok and p2 * p4 * p8 == 0 and p2 * p6 * p8 == 0
    return t


_ZS = _zs_tables()
_BITS = (1 << np.arange(8)).astype(np.uint8)


def _zhang_suen(mask):
    """Zhang–Suen thinning: peel border pixels off in two alternating sub-steps until
    nothing changes, never breaking a shape apart. Gives connected 1-pixel lines.

    Speed: each pixel's 8 neighbours are packed into one byte and looked up in a
    256-entry table (`_ZS`). While many pixels are being removed, a pass is a few
    whole-image array operations. Once only a few go per pass (the long tail of a big
    blob: ~radius passes), it switches to a list of pixels to check, so it never scans the
    whole image hundreds of times. A pixel's fate only changes when a neighbour is
    removed, so a pixel is checked in both sub-step kinds after its last change and then
    dropped from the list ("age" 0 → 1 → gone); the list stays as small as the part of
    the image that is still changing. Same result as the textbook version.
    """
    cv2 = _cv()
    img = np.pad(mask.astype(np.uint8), 1)
    h, w = img.shape
    f = img.ravel()                                       # a view: writes go to img
    off = _ring_offsets(w)
    shifts = [(-1, 0), (-1, 1), (0, 1), (1, 1), (1, 0), (1, -1), (0, -1), (-1, -1)]   # P2..P9 as (dy, dx)
    cand = age = None                                     # None = whole-image mode
    idle, step = 0, 0
    while idle < 2:                                       # two quiet sub-steps in a row: done
        if cand is None:
            code = np.zeros((h - 2, w - 2), np.uint8)
            for bit, (dy, dx) in zip(_BITS, shifts):
                code |= img[1 + dy:h - 1 + dy, 1 + dx:w - 1 + dx] * bit
            rem_mask = np.zeros_like(img, bool)
            rem_mask[1:-1, 1:-1] = (img[1:-1, 1:-1] == 1) & _ZS[step][code]
            rem = np.flatnonzero(rem_mask)
            if rem.size < f.size // 400:                  # few left: switch to the list
                f[rem] = 0                                # apply this pass first, then list the border
                border = img.astype(bool) & ~cv2.erode(img, np.ones((3, 3), np.uint8)).astype(bool)
                cand = np.flatnonzero(border)
                age = np.zeros(cand.size, np.uint8)
                rem = np.empty(0, np.intp)                # already applied
                if rem_mask.any():
                    idle = 0
                    step = 1 - step
                    continue
        else:
            code = (f[cand[:, None] + off] * _BITS).sum(axis=1).astype(np.uint8)
            hit = _ZS[step][code]
            rem = cand[hit]
            # Survivors: keep the ones checked only once since their last change.
            keep = ~hit & (age == 0)
            cand, age = cand[keep], age[keep] + 1
        if rem.size:
            f[rem] = 0
            if cand is not None:
                # Neighbours of removed pixels changed: check them again (age 0).
                near = (rem[:, None] + off).ravel()
                near = near[f[near] == 1]
                idx = np.concatenate([cand, near])
                ages = np.concatenate([age, np.zeros(near.size, np.uint8)])
                order = np.lexsort((ages, idx))           # by index, lowest age first
                idx, ages = idx[order], ages[order]
                first = np.r_[True, idx[1:] != idx[:-1]] if idx.size else np.zeros(0, bool)
                cand, age = idx[first], ages[first]
            idle = 0
        else:
            idle += 1
        step = 1 - step
    return img[1:-1, 1:-1].astype(bool)


def _binary(fn):
    """Threshold brightness into a shape mask (`foreground` Bright or Dark), run
    fn(mask: bool H×W) -> bool H×W, and draw the result in `look`; alpha kept."""
    def op(pim, threshold=128, foreground="Bright", look="White on black"):
        rgb, a = _split_alpha(pim)
        lum = _luma(np.asarray(rgb).astype(np.float32) / 255) * 255
        mask = lum >= threshold if foreground == "Bright" else lum < threshold
        g = np.where(fn(mask), 255, 0).astype(np.uint8)
        if look == "Black on white":
            g = 255 - g
        im = Image.fromarray(np.repeat(g[..., None], 3, axis=-1), "RGB")
        im.putalpha(a)
        return im
    return op


skeletonize = _binary(_zhang_suen)
skeletonize.__name__ = skeletonize.__qualname__ = "skeletonize"
skeletonize.__doc__ = """Skeletonization: threshold the image into shapes (Bright or Dark ones) and thin them
to connected 1-pixel center lines (Zhang–Suen). A disk becomes a dot, a bar its center line."""


def edge_thinning(pim, threshold=20, strength=100, look="White on black"):
    """Thin the image's edges to 1 pixel: compute edge strength (Sobel) and keep it only
    where it is the strongest across the edge (non-maximum suppression, the thinning
    step inside Canny). Unlike Canny it keeps the strength (gray lines) and has no
    linking step. Edges weaker than `threshold` (0..255) are dropped."""
    def fn(lum):
        cv2 = _cv()
        gx = cv2.Sobel(lum, cv2.CV_32F, 1, 0, ksize=3, borderType=cv2.BORDER_REPLICATE) / 4
        gy = cv2.Sobel(lum, cv2.CV_32F, 0, 1, ksize=3, borderType=cv2.BORDER_REPLICATE) / 4
        mag = np.sqrt(gx * gx + gy * gy)
        # Gradient direction rounded to 0°, 45°, 90°, 135°: compare with the two
        # neighbours across the edge.
        ang = (np.degrees(np.arctan2(gy, gx)) + 180) % 180
        sector = ((ang + 22.5) // 45).astype(np.uint8) % 4
        p = np.pad(mag, 1, mode="edge")
        hh, ww = mag.shape
        nb = lambda dy, dx: p[1 + dy:1 + dy + hh, 1 + dx:1 + dx + ww]
        pairs = [((0, -1), (0, 1)), ((-1, -1), (1, 1)), ((-1, 0), (1, 0)), ((-1, 1), (1, -1))]
        keep = np.zeros(mag.shape, bool)
        for k, (n1, n2) in enumerate(pairs):
            a1, a2 = nb(*n1), nb(*n2)
            keep |= (sector == k) & (mag >= a1) & (mag > a2)   # > on one side: plateaus give one pixel
        thin = np.where(keep & (mag * 255 >= threshold), mag, 0)
        return _look(thin, strength, look)
    return _gray_spatial(fn)(pim)


# --------------------------------------------------------------------------- artistic looks
# Every look is data: tone curves per channel, saturation, split toning and fade. One
# function (`_apply_look`) applies any look; Amount mixes the result with the original.
#
#   curves:     {"rgb"|"r"|"g"|"b": [(in, out), …]} in 0..1 (rgb applies to all three first)
#   saturation: 1 = unchanged, 0 = gray
#   shadows / highlights: "#rrggbb" tint and its strength 0..1 (split toning)
#   fade:       0..1, lifts the blacks (milky, faded print)

def _curve_lut(points, n=1024):
    """Smooth curve through (in, out) points as an n-entry table: straight lines between
    the points, then a light smoothing so there are no corners; ends kept exact."""
    pts = sorted(points)
    if pts[0][0] > 0:
        pts.insert(0, (0.0, pts[0][1] if pts[0][0] < 0.05 else 0.0))
    if pts[-1][0] < 1:
        pts.append((1.0, pts[-1][1] if pts[-1][0] > 0.95 else 1.0))
    x = np.linspace(0, 1, n)
    y = np.interp(x, [p[0] for p in pts], [p[1] for p in pts])
    k = np.exp(-np.linspace(-2, 2, 41) ** 2)
    k /= k.sum()
    pad = len(k) // 2
    sm = np.convolve(np.pad(y, pad, mode="edge"), k, mode="valid")
    sm[0], sm[-1] = y[0], y[-1]
    return sm.astype(np.float32)


def _apply_look(look, amount):
    t = amount / 100
    # The curves only depend on the input level, and the input is 8-bit, so the whole
    # curve chain ("rgb" then "r"/"g"/"b") is worked out once for the 256 levels: a
    # 256×3 table. Looking pixels up in it is much faster than np.interp per pixel
    # (2–4 s → well under 1 s on 4000×3000).
    x = np.linspace(0, 1, 1024, dtype=np.float32)
    levels = np.linspace(0, 1, 256, dtype=np.float32)
    curves = look.get("curves", {})
    base = np.interp(levels, x, _curve_lut(curves["rgb"])) if "rgb" in curves else levels
    table = np.stack([np.interp(base, x, _curve_lut(curves[c])) if c in curves else base for c in "rgb"],
                     axis=1).astype(np.float32)          # table[level, channel]
    has_curves = bool(curves)
    sat = look.get("saturation", 1.0)
    tints = [(_rgb01(c) - 0.5, s) for c, s in (look.get("shadows", ("#808080", 0)), look.get("highlights", ("#808080", 0)))]
    fade = look.get("fade", 0.0)
    chan = np.arange(3)

    def fn(a):
        out = a
        if has_curves:
            idx = (a * 255 + 0.5).astype(np.intp)          # a came from 8-bit values: exact
            out = table[idx, chan]
        if sat != 1.0:
            lum = _luma(out)[..., None]
            out = lum + (out - lum) * sat
        if tints[0][1] or tints[1][1]:
            lum = np.clip(_luma(out), 0, 1)[..., None]
            out = out + tints[0][0] * tints[0][1] * (1 - lum) ** 2 + tints[1][0] * tints[1][1] * lum ** 2
        if fade:
            out = fade * 0.25 + out * (1 - fade * 0.25)   # blacks lift to at most 25 % gray
        return a + (out - a) * t
    return _rgb_float(fn)


_S_CURVE = [(0, 0), (0.25, 0.2), (0.5, 0.5), (0.75, 0.8), (1, 1)]

LOOKS = {
    "Vintage": {"curves": {"rgb": [(0, 0.06), (0.25, 0.27), (0.75, 0.74), (1, 0.94)], "b": [(0, 0.12), (1, 0.86)]},
                "saturation": 0.75, "shadows": ("#4a6a50", 0.25), "highlights": ("#ffd890", 0.35)},
    "Warm": {"curves": {"r": [(0, 0), (0.5, 0.55), (1, 1)], "b": [(0, 0), (0.5, 0.44), (1, 0.96)]},
             "saturation": 1.08, "highlights": ("#ffc070", 0.3)},
    "Cold": {"curves": {"r": [(0, 0), (0.5, 0.45), (1, 0.97)], "b": [(0, 0.03), (0.5, 0.56), (1, 1)]},
             "saturation": 0.9, "shadows": ("#305a9a", 0.35)},
    "Teal-orange": {"curves": {"rgb": _S_CURVE}, "saturation": 1.1,
                    "shadows": ("#00a0a8", 0.55), "highlights": ("#ff9a40", 0.45)},
    "Cross-processing": {"curves": {"r": [(0, 0), (0.25, 0.15), (0.5, 0.52), (0.75, 0.88), (1, 1)],
                                    "g": [(0, 0), (0.25, 0.2), (0.5, 0.55), (0.75, 0.85), (1, 1)],
                                    "b": [(0, 0.2), (0.5, 0.45), (1, 0.75)]},
                         "saturation": 1.2, "highlights": ("#f0ff90", 0.25)},
}

# "Photo Looks": presets in the spirit of social-media photo filters (own names).
PHOTO_LOOKS = {
    "Bright & Airy": {"curves": {"rgb": [(0, 0.05), (0.5, 0.6), (1, 1)]}, "saturation": 0.9,
                      "highlights": ("#fff4e6", 0.3), "fade": 0.2},
    "Golden Hour": {"curves": {"rgb": [(0, 0), (0.5, 0.53), (1, 1)], "r": [(0, 0), (0.5, 0.56), (1, 1)],
                               "b": [(0, 0), (0.5, 0.42), (1, 0.9)]},
                    "saturation": 1.15, "highlights": ("#ffb050", 0.4), "shadows": ("#8a5030", 0.2)},
    "Faded Film": {"curves": {"rgb": [(0, 0.1), (0.3, 0.32), (0.7, 0.7), (1, 0.92)]}, "saturation": 0.7,
                   "shadows": ("#3a5070", 0.25), "highlights": ("#f5e0b0", 0.2), "fade": 0.3},
    "Moody": {"curves": {"rgb": [(0, 0), (0.3, 0.22), (0.7, 0.68), (1, 0.92)]}, "saturation": 0.75,
              "shadows": ("#1a3a4a", 0.45), "highlights": ("#d0c0a0", 0.15)},
    "Pastel": {"curves": {"rgb": [(0, 0.15), (0.5, 0.62), (1, 1)]}, "saturation": 0.65,
               "shadows": ("#a080c0", 0.25), "highlights": ("#ffd0e0", 0.3), "fade": 0.25},
    "Classic B&W": {"curves": {"rgb": _S_CURVE}, "saturation": 0.0},
}


def vintage_tone(pim, amount=70, fade=30):
    """Old-print look: faded blacks, softer colors, yellowed highlights, greenish shadows."""
    return _apply_look(dict(LOOKS["Vintage"], fade=fade / 100), amount)(pim)


def warm_tone(pim, amount=60):
    """Warmer, golden colors (more red/orange, less blue), warm highlights."""
    return _apply_look(LOOKS["Warm"], amount)(pim)


def cold_tone(pim, amount=60):
    """Cooler colors (more blue/cyan, less red), slightly muted, blue shadows."""
    return _apply_look(LOOKS["Cold"], amount)(pim)


def photo_look(pim, look="Golden Hour", amount=80):
    """One of the PHOTO_LOOKS presets, mixed with the original by `amount`."""
    return _apply_look(PHOTO_LOOKS[look], amount)(pim)


def teal_orange(pim, amount=60):
    """Film-poster grading: teal shadows, orange highlights and skin, a bit more contrast."""
    return _apply_look(LOOKS["Teal-orange"], amount)(pim)


def cross_process(pim, amount=70):
    """Cross-processed film: contrasty reds and greens, flat lifted blues, yellow-green cast."""
    return _apply_look(LOOKS["Cross-processing"], amount)(pim)


# --------------------------------------------------------------------------- color and tone
def _rgb01(hex_color: str) -> np.ndarray:
    """"#rrggbb" -> float32 [r, g, b] in 0..1."""
    h = hex_color.lstrip("#")
    return np.array([int(h[i:i + 2], 16) for i in (0, 2, 4)], dtype=np.float32) / 255


def _gradient(stops: list[str], n: int = 256) -> np.ndarray:
    """n×3 lookup table that runs evenly through the given colors."""
    cols = np.array([_rgb01(c) for c in stops])
    x = np.linspace(0, 1, len(stops))
    t = np.linspace(0, 1, n)
    return np.stack([np.interp(t, x, cols[:, i]) for i in range(3)], axis=1).astype(np.float32)


def _map_luma(a, lut):
    """Replace each pixel by lut[its brightness]."""
    idx = np.clip(_luma(a) * (len(lut) - 1) + 0.5, 0, len(lut) - 1).astype(np.intp)
    return lut[idx]


def _hue(a):
    """Hue in degrees (0..360) and saturation (0..1) of float RGB, like HSV."""
    mx, mn = a.max(axis=-1), a.min(axis=-1)
    d = mx - mn
    safe = np.where(d == 0, 1, d)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    h = np.where(mx == r, (g - b) / safe % 6, np.where(mx == g, (b - r) / safe + 2, (r - g) / safe + 4)) * 60
    sat = np.where(mx == 0, 0, d / np.where(mx == 0, 1, mx))
    return np.where(d == 0, 0, h), sat


def sepia_tone(pim, tone="#a0703c", amount=100):
    """Black-and-white photo toned with a color: black → `tone` → white, so shadows and
    highlights stay neutral (gentler than the classic Sepia matrix). Amount mixes with
    the original."""
    lut = _gradient(["#000000", tone, "#ffffff"])
    k = amount / 100
    return _rgb_float(lambda a: a + (_map_luma(a, lut) - a) * k)(pim)


def multitone(pim, shadows="#1d2b53", midtones="#c05a3c", highlights="#fff1d6", amount=100):
    """Map the brightness of each pixel to a gradient through three colors (tritone)."""
    lut = _gradient([shadows, midtones, highlights])
    k = amount / 100
    return _rgb_float(lambda a: a + (_map_luma(a, lut) - a) * k)(pim)


def posterize(pim, levels=4):
    """Only `levels` brightness steps per channel (2 = pure on/off colors)."""
    n = int(levels) - 1
    return _rgb_float(lambda a: np.floor(a * n + 0.5) / n)(pim)


def solarize(pim, threshold=128):
    """Invert every channel value above `threshold` (like overexposing a film print)."""
    return _rgb_only(lambda im: ImageOps.solarize(im, int(threshold)))(pim)


def threshold(pim, level=128):
    """Black where the pixel is darker than `level` (0..255), white elsewhere."""
    t = level / 255
    return _rgb_float(lambda a: np.repeat((_luma(a) >= t)[..., None], 3, axis=-1).astype(np.float32))(pim)


DITHER_METHODS = ["Floyd–Steinberg", "Ordered (Bayer)"]

# 8×8 Bayer matrix: thresholds spread so neighbouring pixels differ as much as possible.
_BAYER8 = (np.array([[0, 32, 8, 40, 2, 34, 10, 42], [48, 16, 56, 24, 50, 18, 58, 26],
                     [12, 44, 4, 36, 14, 46, 6, 38], [60, 28, 52, 20, 62, 30, 54, 22],
                     [3, 35, 11, 43, 1, 33, 9, 41], [51, 19, 59, 27, 49, 17, 57, 25],
                     [15, 47, 7, 39, 13, 45, 5, 37], [63, 31, 55, 23, 61, 29, 53, 21]],
                    dtype=np.float32) + 0.5) / 64 - 0.5


def dithering(pim, method="Floyd–Steinberg", levels=2, gray="Color"):
    """Reduce to `levels` steps per channel (or gray levels), using a dither pattern so
    the in-between shades are still suggested.

    Floyd–Steinberg spreads each pixel's rounding error to its neighbours (Pillow's
    quantize, in C, run per channel). Ordered adds a fixed 8×8 Bayer pattern before
    rounding: regular cross-hatch look.
    """
    n = int(levels)
    rgb, a = _split_alpha(pim)
    if gray == "Grayscale":
        rgb = rgb.convert("L").convert("RGB")
    if method == "Ordered (Bayer)":
        src = np.asarray(rgb).astype(np.float32) / 255
        h, w = src.shape[:2]
        tile = np.tile(_BAYER8, (h // 8 + 1, w // 8 + 1))[:h, :w, None]
        out = np.clip(np.floor(src * (n - 1) + 0.5 + tile), 0, n - 1) / (n - 1)
        im = Image.fromarray((out * 255 + 0.5).astype(np.uint8), "RGB")
    else:
        # Each channel is dithered on its own against a palette of n gray levels, so any
        # number of levels works (one palette of n³ colors would be capped at 256 colors).
        steps = [round(i * 255 / (n - 1)) for i in range(n)]
        pal = Image.new("P", (1, 1))
        flat = [v for s in steps for v in (s, s, s)]
        pal.putpalette(flat + flat[-3:] * (256 - n))
        chans = [ch.convert("RGB").quantize(palette=pal, dither=Image.Dither.FLOYDSTEINBERG).convert("L")
                 for ch in (rgb.split()[:1] if gray == "Grayscale" else rgb.split())]
        im = Image.merge("RGB", chans * 3 if gray == "Grayscale" else chans)
    im.putalpha(a)
    return im


def colorize(pim, color="#d08040", amount=100):
    """Turn the image into shades of one color: black → color → white by brightness."""
    c = _rgb01(color)
    k = amount / 100

    def fn(a):
        lum = _luma(a)[..., None]
        tinted = np.where(lum < 0.5, 2 * lum * c, c + (2 * lum - 1) * (1 - c))
        return a + (tinted - a) * k
    return _rgb_float(fn)(pim)


def color_replacement(pim, source="#d03030", target="#3070d0", tolerance=25, softness=20):
    """Change pixels close to `source` into `target`. The difference between the two
    colors is added, so shading and texture inside the area are kept. `tolerance` (% of
    the largest possible color distance) is how close counts; `softness` fades the edge."""
    src, dst = _rgb01(source), _rgb01(target)
    t, soft = tolerance / 100, max(softness / 100, 1e-6)

    def fn(a):
        dist = np.sqrt(((a - src) ** 2).sum(axis=-1) / 3)
        mask = 1 - _smoothstep(t, t + soft, dist)
        return a + mask[..., None] * (dst - src)
    return _rgb_float(fn)(pim)


def color_isolation(pim, color="#d03030", hue_range=30, softness=15):
    """Keep colors whose hue is within `hue_range` degrees of `color`; everything else
    becomes gray. Nearly gray pixels count as "other" (they have no real hue)."""
    hue0 = float(_hue(_rgb01(color)[None, None])[0][0, 0])
    soft = max(softness, 1e-6)

    def fn(a):
        h, sat = _hue(a)
        d = np.abs((h - hue0 + 180) % 360 - 180)           # distance around the color wheel
        keep = (1 - _smoothstep(hue_range, hue_range + soft, d)) * _smoothstep(0.08, 0.2, sat)
        lum = _luma(a)[..., None]
        return lum + (a - lum) * keep[..., None]
    return _rgb_float(fn)(pim)


COLOR_MAPS = {
    "Heat": ["#000000", "#5a0000", "#c81e00", "#ff8c00", "#ffe650", "#ffffff"],
    "Rainbow": ["#30008c", "#0050ff", "#00c8c8", "#00c800", "#ffe600", "#ff0000"],
    "Viridis": ["#440154", "#3b528b", "#21918c", "#5ec962", "#fde725"],
    "Ice": ["#000000", "#001a4d", "#0050b4", "#00b4dc", "#c8f5ff", "#ffffff"],
    "Night vision": ["#000000", "#003c00", "#00a000", "#78ff78", "#e6ffe6"],
}


def false_color(pim, palette="Heat", reverse="No"):
    """Show brightness as colors from a map (dark → first color, bright → last)."""
    stops = COLOR_MAPS[palette]
    lut = _gradient(stops[::-1] if reverse == "Yes" else stops)
    return _rgb_float(lambda a: _map_luma(a, lut))(pim)


def flood_fill(img: QImage, x: int, y: int, color, tolerance: int) -> QImage:
    """Contiguous fill from (x, y) on an RGBA image."""
    arr = np.array(qimage_to_pil(img))  # h, w, 4
    target = arr[y, x].astype(np.int16)
    diff = np.abs(arr.astype(np.int16) - target).max(axis=2)
    similar = diff <= tolerance
    # Label connected regions (4-connectivity) via an iterative scanline fill.
    h, w = similar.shape
    mask = np.zeros_like(similar)
    stack = [(x, y)]
    while stack:
        sx, sy = stack.pop()
        row = similar[sy] & ~mask[sy]
        if not row[sx]:
            continue
        left = np.flatnonzero(~row[:sx])
        lx = int(left[-1]) + 1 if left.size else 0
        right = np.flatnonzero(~row[sx + 1:])
        rx = sx + int(right[0]) if right.size else w - 1
        mask[sy, lx:rx + 1] = True
        for ny in (sy - 1, sy + 1):
            if 0 <= ny < h:
                row_ok = similar[ny, lx:rx + 1] & ~mask[ny, lx:rx + 1]
                if row_ok.any():
                    # push one seed per contiguous run
                    idx = np.flatnonzero(row_ok)
                    starts = idx[np.r_[True, np.diff(idx) > 1]]
                    stack.extend((lx + int(i), ny) for i in starts)
    arr[mask] = (color.red(), color.green(), color.blue(), color.alpha())
    return pil_to_qimage(Image.fromarray(arr, "RGBA"))


_EDGE_SPECS = [("direction", "Edges", "choice", EDGE_DIRECTIONS, "All"), ("strength", "Strength %", 10, 500, 100, 5),
               ("look", "Look", "choice", EDGE_LOOKS, "White on black")]

_MORPH_SPECS = [("size", "Size", 1, 50, 2, 1), ("shape", "Shape", "choice", MORPH_SHAPES, "Circle")]
_BINARY_SPECS = [("threshold", "Threshold", 0, 255, 128, 1), ("foreground", "Shape is", "choice", FOREGROUNDS, "Bright"),
                 ("look", "Look", "choice", EDGE_LOOKS, "White on black")]

# Registry used by menus and panels: name -> (callable, parameter spec)
# parameter spec: list of (key, label, min, max, default, step) — float when step < 1.
FILTERS = {
    "Grayscale": (grayscale, []),
    "Invert Colors": (invert, []),
    "Sepia": (sepia, []),
    # Color and Tone
    "Sepia Tone": (sepia_tone, [("tone", "Tone", "color", "#a0703c"), ("amount", "Amount %", 0, 100, 100, 1)]),
    "Multitone": (multitone, [("shadows", "Shadows", "color", "#1d2b53"), ("midtones", "Midtones", "color", "#c05a3c"),
                              ("highlights", "Highlights", "color", "#fff1d6"), ("amount", "Amount %", 0, 100, 100, 1)]),
    "Solarize": (solarize, [("threshold", "Threshold", 0, 255, 128, 1)]),
    "Posterize": (posterize, [("levels", "Levels", 2, 32, 4, 1)]),
    "Threshold": (threshold, [("level", "Level", 0, 255, 128, 1)]),
    "Dithering": (dithering, [("method", "Method", "choice", DITHER_METHODS, "Floyd–Steinberg"),
                              ("gray", "Colors", "choice", ["Color", "Grayscale"], "Color"),
                              ("levels", "Levels", 2, 16, 2, 1)]),
    "Colorize": (colorize, [("color", "Color", "color", "#d08040"), ("amount", "Amount %", 0, 100, 100, 1)]),
    "Color Replacement": (color_replacement, [("source", "Replace", "color", "#d03030"),
                                              ("target", "With", "color", "#3070d0"),
                                              ("tolerance", "Tolerance %", 0, 100, 25, 1),
                                              ("softness", "Softness %", 0, 100, 20, 1)]),
    "Color Isolation": (color_isolation, [("color", "Keep color", "color", "#d03030"),
                                          ("hue_range", "Hue range °", 0, 180, 30, 1),
                                          ("softness", "Softness °", 0, 90, 15, 1)]),
    "False Color Mapping": (false_color, [("palette", "Map", "choice", list(COLOR_MAPS), "Heat"),
                                          ("reverse", "Reverse", "choice", ["No", "Yes"], "No")]),
    "Gaussian Blur": (gaussian_blur, [("radius", "Radius", 0.5, 50, 3, 0.5)]),
    "Box Blur": (box_blur, [("radius", "Radius", 1, 50, 3, 1)]),
    "Sharpen": (sharpen, [("amount", "Amount %", 100, 400, 200, 10)]),
    "Unsharp Mask": (unsharp_mask, [("radius", "Radius", 0.5, 50, 2.0, 0.5),
                                    ("percent", "Amount %", 10, 500, 150, 10),
                                    ("threshold", "Threshold", 0, 255, 3, 1)]),
    "High Pass": (high_pass, [("radius", "Radius", 0.5, 100, 3.0, 0.5), ("amount", "Amount %", 0, 300, 100, 5),
                              ("output", "Output", "choice", HIGH_PASS_OUTPUTS, "Sharpened image")]),
    "Laplacian Sharpening": (laplacian_sharpen, [("amount", "Amount %", 0, 300, 50, 5),
                                                 ("neighbours", "Neighbours", "choice", ["4", "8"], "4")]),
    "Clarity Boost": (clarity, [("amount", "Amount", -100, 100, 40, 1), ("radius", "Radius", 5, 100, 30, 1)]),
    # Edge Detections
    "Sobel": (sobel_edges, _EDGE_SPECS),
    "Scharr": (scharr_edges, _EDGE_SPECS),
    "Canny": (canny_edges, [("low", "Low threshold", 0, 255, 50, 1), ("high", "High threshold", 0, 255, 150, 1),
                            ("blur", "Blur before", 0.0, 5.0, 1.0, 0.1),
                            ("look", "Look", "choice", EDGE_LOOKS, "White on black")]),
    "Prewitt": (prewitt_edges, _EDGE_SPECS),
    "Roberts": (roberts_edges, [("direction", "Edges", "choice", ROBERTS_DIRECTIONS, "All")] + _EDGE_SPECS[1:]),
    "Laplacian of Gaussian": (log_edges, [("sigma", "Size (σ)", 0.5, 10.0, 2.0, 0.1),
                                          ("strength", "Strength %", 10, 500, 100, 5),
                                          ("look", "Look", "choice", EDGE_LOOKS, "White on black")]),
    "Sketch Edges": (sketch_edges, [("width", "Line width", 1, 50, 8, 1), ("darkness", "Darkness", 0.5, 5.0, 2.0, 0.1),
                                    ("color", "Color", "choice", SKETCH_COLORS, "Gray")]),
    # Noise Filters
    "Gaussian Noise": (gaussian_noise, [("amount", "Amount", 1, 100, 20, 1),
                                        ("color", "Noise", "choice", NOISE_COLORS, "Color")]),
    "Salt-and-Pepper Noise": (salt_and_pepper, [("amount", "Amount %", 0.1, 50.0, 5.0, 0.1),
                                                ("salt", "Salt (white) %", 0, 100, 50, 1),
                                                ("color", "Noise", "choice", NOISE_COLORS, "Monochrome")]),
    "Speckle Noise": (speckle_noise, [("amount", "Amount %", 1, 100, 20, 1),
                                      ("color", "Noise", "choice", NOISE_COLORS, "Color")]),
    "Remove Noise": (remove_noise, [("strength", "Strength", 1, 30, 6, 1),
                                    ("color_strength", "Color strength", 0, 30, 10, 1)]),
    "Grain Simulation": (film_grain, [("amount", "Amount", 1, 100, 25, 1), ("size", "Grain size", 1.0, 5.0, 1.5, 0.1),
                                      ("color", "Grain", "choice", NOISE_COLORS, "Monochrome")]),
    # Morphological Filters
    "Erosion": (morph_erode, _MORPH_SPECS),
    "Dilation": (morph_dilate, _MORPH_SPECS),
    "Opening": (morph_open, _MORPH_SPECS),
    "Closing": (morph_close, _MORPH_SPECS),
    "Edge Thinning": (edge_thinning, [("threshold", "Threshold", 0, 255, 20, 1), ("strength", "Strength %", 10, 500, 100, 5),
                                      ("look", "Look", "choice", EDGE_LOOKS, "White on black")]),
    "Skeletonization": (skeletonize, _BINARY_SPECS),
    # Artistic Color Filters
    "Vintage Tone": (vintage_tone, [("amount", "Amount %", 0, 100, 70, 1), ("fade", "Fade %", 0, 100, 30, 1)]),
    "Warm Tone": (warm_tone, [("amount", "Amount %", 0, 100, 60, 1)]),
    "Cold Tone": (cold_tone, [("amount", "Amount %", 0, 100, 60, 1)]),
    "Photo Looks": (photo_look, [("look", "Look", "choice", list(PHOTO_LOOKS), "Golden Hour"),
                                 ("amount", "Amount %", 0, 100, 80, 1)]),
    "Cinematic Teal-Orange": (teal_orange, [("amount", "Amount %", 0, 100, 60, 1)]),
    "Cross-Processing": (cross_process, [("amount", "Amount %", 0, 100, 70, 1)]),
    "Smooth": (smooth, []),
    "Median Blur": (median_blur, [("size", "Size", 3, 31, 5, 2)]),
    "Bilateral Blur": (bilateral_blur, [("radius", "Radius", 1, 15, 5, 1), ("edges", "Edge keeping", 1, 150, 50, 1)]),
    "Motion Blur": (motion_blur, [("distance", "Distance", 1, 200, 20, 1), ("angle", "Angle °", -180, 180, 0, 1)]),
    "Lens Blur": (lens_blur, [("radius", "Radius", 1, 100, 10, 1), ("highlights", "Highlights %", 0, 100, 40, 1)]),
    "Radial Blur": (radial_blur, [("kind", "Type", "choice", RADIAL_TYPES, "Zoom"),
                                  ("amount", "Amount", 1, 100, 20, 1),
                                  ("center_x", "Center X %", 0, 100, 50, 1),
                                  ("center_y", "Center Y %", 0, 100, 50, 1)]),
    "Find Edges": (find_edges, []),
    "Emboss": (emboss, []),
    "Contour": (contour, []),
    "Auto Contrast": (auto_contrast, []),
    "Equalize": (equalize, []),
    # Basic Adjustments
    "Brightness": (brightness, [("amount", "Amount %", -100, 100, 0, 1)]),
    "Contrast": (contrast, [("amount", "Amount %", -100, 100, 0, 1)]),
    "Saturation": (saturation, [("amount", "Amount %", -100, 100, 0, 1)]),
    "Hue Shift": (hue_shift, [("degrees", "Degrees", -180, 180, 0, 1)]),
    "Gamma Correction": (gamma_correction, [("gamma", "Gamma", 0.1, 5.0, 1.0, 0.05)]),
    "Color Balance": (color_balance, [
        ("shadows_r", "Shadows red", -100, 100, 0, 1), ("shadows_g", "Shadows green", -100, 100, 0, 1),
        ("shadows_b", "Shadows blue", -100, 100, 0, 1), ("midtones_r", "Midtones red", -100, 100, 0, 1),
        ("midtones_g", "Midtones green", -100, 100, 0, 1), ("midtones_b", "Midtones blue", -100, 100, 0, 1),
        ("highlights_r", "Highlights red", -100, 100, 0, 1), ("highlights_g", "Highlights green", -100, 100, 0, 1),
        ("highlights_b", "Highlights blue", -100, 100, 0, 1)]),
    "Exposure Correction": (exposure, [("stops", "Stops", -5.0, 5.0, 0.0, 0.1)]),
    "White Balance Correction": (white_balance, [("auto", "Auto %", 0, 100, 100, 1),
                                                  ("temperature", "Temperature", -100, 100, 0, 1),
                                                  ("tint", "Tint", -100, 100, 0, 1)]),
    "Highlights Adjustment": (highlights, [("amount", "Amount", -100, 100, 0, 1)]),
    "Temperature": (temperature, [("amount", "Cool ↔ warm", -100, 100, 0, 1)]),
}

# How the Filters / Effects panels and the Filters menu group the operations above.
# Every name in FILTERS should appear in at least one group; anything left out
# still shows up, in an "Other" group at the end.
# A name may be in more than one group (Quick Adjustments repeats a few common ones).
FILTER_GROUPS = {
    "Quick Adjustments": ["Auto Contrast", "Equalize", "Grayscale", "Invert Colors", "Sepia"],
    "Basic Adjustments": ["Brightness", "Contrast", "Saturation", "Hue Shift", "Gamma Correction",
                          "Color Balance", "Exposure Correction", "White Balance Correction",
                          "Highlights Adjustment", "Temperature"],
    "Color and Tone": ["Grayscale", "Sepia", "Sepia Tone", "Multitone", "Invert Colors", "Solarize",
                       "Posterize", "Threshold", "Dithering", "Colorize", "Color Replacement",
                       "Color Isolation", "False Color Mapping"],
    "Blurs": ["Gaussian Blur", "Median Blur", "Bilateral Blur", "Motion Blur", "Lens Blur", "Radial Blur",
              "Box Blur"],
    "Sharpening": ["Sharpen", "Unsharp Mask", "High Pass", "Laplacian Sharpening", "Clarity Boost"],
    "Edge Detections": ["Sobel", "Scharr", "Canny", "Prewitt", "Roberts", "Laplacian of Gaussian", "Sketch Edges"],
    "Noise Filters": ["Gaussian Noise", "Salt-and-Pepper Noise", "Speckle Noise", "Remove Noise", "Grain Simulation"],
    "Morphological Filters": ["Erosion", "Dilation", "Opening", "Closing", "Edge Thinning", "Skeletonization"],
    "Artistic Color Filters": ["Vintage Tone", "Warm Tone", "Cold Tone", "Photo Looks", "Cinematic Teal-Orange",
                               "Cross-Processing"],
}

def grouped(registry: dict, groups: dict) -> dict:
    """{group name: [operation names]} covering every operation in `registry`, in order."""
    out = {g: [n for n in names if n in registry] for g, names in groups.items()}
    listed = {n for names in out.values() for n in names}
    rest = [n for n in registry if n not in listed]
    if rest:
        out["Other"] = rest
    return {g: names for g, names in out.items() if names}
