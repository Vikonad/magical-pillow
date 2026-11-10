"""Image processing helpers built on Pillow + numpy, working on QImages."""
from __future__ import annotations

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


def _split_alpha(pim: Image.Image):
    rgba = pim.convert("RGBA")
    return rgba.convert("RGB"), rgba.getchannel("A")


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


def unsharp_mask(pim, radius=2, percent=150, threshold=3):
    return _rgb_only(lambda im: im.filter(ImageFilter.UnsharpMask(radius, percent, threshold)))(pim)


def smooth(pim):
    return _spatial(ImageFilter.SMOOTH_MORE)(pim)


def find_edges(pim):
    return _rgb_only(lambda im: im.filter(ImageFilter.FIND_EDGES))(pim)


def emboss(pim):
    return _rgb_only(lambda im: im.filter(ImageFilter.EMBOSS))(pim)


def contour(pim):
    return _rgb_only(lambda im: im.filter(ImageFilter.CONTOUR))(pim)


def median(pim, size=3):
    return _rgb_only(lambda im: im.filter(ImageFilter.MedianFilter(size)))(pim)


def auto_contrast(pim):
    return _rgb_only(lambda im: ImageOps.autocontrast(im, cutoff=1))(pim)


def equalize(pim):
    return _rgb_only(ImageOps.equalize)(pim)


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


def posterize(pim, bits=3):
    return _rgb_only(lambda im: ImageOps.posterize(im, int(bits)))(pim)


def solarize(pim, threshold=128):
    return _rgb_only(lambda im: ImageOps.solarize(im, int(threshold)))(pim)


# --------------------------------------------------------------------------- basic adjustments
# These work on float RGB in 0..1 with numpy. `_rgb_float` runs them in strips of rows, so
# a 12-megapixel image never needs more than a few small float copies at once, and keeps
# the alpha channel untouched.
_LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)   # Rec. 709 weights
_STRIP = 256


def _rgb_float(fn):
    """Wrap fn(rgb: float32 array H×W×3 in 0..1) -> array; result is clipped and rounded."""
    def run(pim):
        rgb, a = _split_alpha(pim)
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


# Registry used by menus and panels: name -> (callable, parameter spec)
# parameter spec: list of (key, label, min, max, default, step) — float when step < 1.
FILTERS = {
    "Grayscale": (grayscale, []),
    "Invert": (invert, []),
    "Sepia": (sepia, []),
    "Gaussian Blur": (gaussian_blur, [("radius", "Radius", 0.5, 50, 3, 0.5)]),
    "Box Blur": (box_blur, [("radius", "Radius", 1, 50, 3, 1)]),
    "Sharpen": (sharpen, [("amount", "Amount %", 100, 400, 200, 10)]),
    "Unsharp Mask": (unsharp_mask, [("radius", "Radius", 1, 20, 2, 1),
                                    ("percent", "Amount %", 10, 500, 150, 10)]),
    "Smooth": (smooth, []),
    "Median (Denoise)": (median, [("size", "Size", 3, 9, 3, 2)]),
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
# Every name in FILTERS / EFFECTS should appear in at least one group; anything left out
# still shows up, in an "Other" group at the end.
# A name may be in more than one group (Quick Adjustments repeats a few common ones).
FILTER_GROUPS = {
    "Quick Adjustments": ["Auto Contrast", "Equalize", "Grayscale", "Invert", "Sepia"],
    "Basic Adjustments": ["Brightness", "Contrast", "Saturation", "Hue Shift", "Gamma Correction",
                          "Color Balance", "Exposure Correction", "White Balance Correction",
                          "Highlights Adjustment", "Temperature"],
    "Color and Tone": ["Grayscale", "Sepia", "Invert"],
    "Blur and Sharpen": ["Gaussian Blur", "Box Blur", "Smooth", "Median (Denoise)", "Sharpen", "Unsharp Mask"],
    "Edges and Texture": ["Find Edges", "Contour", "Emboss"],
}

EFFECTS = {
    "Pixelate": (pixelate, [("block", "Block size", 2, 128, 8, 1)]),
    "Add Noise": (add_noise, [("amount", "Amount", 1, 128, 25, 1)]),
    "Vignette": (vignette, [("strength", "Strength", 0.1, 1.0, 0.6, 0.05)]),
    "Posterize": (posterize, [("bits", "Bits", 1, 8, 3, 1)]),
    "Solarize": (solarize, [("threshold", "Threshold", 0, 255, 128, 1)]),
}

EFFECT_GROUPS = {
    "Stylize": ["Pixelate", "Posterize", "Solarize"],
    "Light and Noise": ["Vignette", "Add Noise"],
}


def grouped(registry: dict, groups: dict) -> dict:
    """{group name: [operation names]} covering every operation in `registry`, in order."""
    out = {g: [n for n in names if n in registry] for g, names in groups.items()}
    listed = {n for names in out.values() for n in names}
    rest = [n for n in registry if n not in listed]
    if rest:
        out["Other"] = rest
    return {g: names for g, names in out.items() if names}
