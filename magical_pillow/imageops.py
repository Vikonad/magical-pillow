"""Image processing helpers built on Pillow + numpy, working on QImages."""
from __future__ import annotations

import numpy as np
from PIL import Image, ImageEnhance, ImageFilter, ImageOps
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


def sharpen(pim):
    return _spatial(ImageFilter.SHARPEN)(pim)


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


# --------------------------------------------------------------------------- adjustments
def adjust(pim, brightness=1.0, contrast=1.0, saturation=1.0, sharpness=1.0, hue=0):
    def fn(im):
        if brightness != 1.0:
            im = ImageEnhance.Brightness(im).enhance(brightness)
        if contrast != 1.0:
            im = ImageEnhance.Contrast(im).enhance(contrast)
        if saturation != 1.0:
            im = ImageEnhance.Color(im).enhance(saturation)
        if sharpness != 1.0:
            im = ImageEnhance.Sharpness(im).enhance(sharpness)
        if hue:
            hsv = np.array(im.convert("HSV"))
            hsv[..., 0] = (hsv[..., 0].astype(np.int16) + int(hue * 255 / 360)) % 256
            im = Image.fromarray(hsv, "HSV").convert("RGB")
        return im
    return _rgb_only(fn)(pim)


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
    "Sharpen": (sharpen, []),
    "Unsharp Mask": (unsharp_mask, [("radius", "Radius", 1, 20, 2, 1),
                                    ("percent", "Amount %", 10, 500, 150, 10)]),
    "Smooth": (smooth, []),
    "Median (Denoise)": (median, [("size", "Size", 3, 9, 3, 2)]),
    "Find Edges": (find_edges, []),
    "Emboss": (emboss, []),
    "Contour": (contour, []),
    "Auto Contrast": (auto_contrast, []),
    "Equalize": (equalize, []),
}

# How the Filters / Effects panels and the Filters menu group the operations above.
# Every name in FILTERS / EFFECTS should appear in exactly one group; anything left out
# still shows up, in an "Other" group at the end.
FILTER_GROUPS = {
    "Color and Tone": ["Grayscale", "Sepia", "Invert", "Auto Contrast", "Equalize"],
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
