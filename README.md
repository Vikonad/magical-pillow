# Magical Pillow

Yet another image editing software, written in Python with **PySide6** (Qt), **Pillow**, numpy
and OpenCV (`opencv-python-headless`: the headless build has no Qt of its own, which would
clash with PySide6).

## Running

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

python main.py                 # welcome screen
python main.py photo.png       # open files directly (images or .mpillow projects)
```

Requires Python 3.10+.

## Features

- Projects with presets for **Display**, **Printing** (paper size + DPI) and **Photography** (megapixels)
- **Layers**: add, delete, duplicate, reorder, rename, hide, opacity, merge down, flatten
- **Tools**: brush, eraser, line, rectangle, ellipse, fill bucket, color picker, text, rectangle select, pan
- Full pen control: width, opacity, dash styles / custom dash pattern, caps, joins, miter limit
- **Filters** (basic adjustments like brightness, gamma, color balance, exposure and white
  balance; color and tone filters like multitone, dithering, colorize, color replacement,
  color isolation and false color; Gaussian, median, bilateral, motion, lens, radial and
  box blur; sharpen, unsharp mask, high pass, Laplacian sharpening and clarity; Sobel,
  Scharr, Canny, Prewitt, Roberts, Laplacian of Gaussian and sketch edges; Gaussian,
  salt-and-pepper and speckle noise, noise removal and film grain; erosion, dilation,
  opening, closing, edge thinning and skeletonization; …)
  and **effects** (pixelate,
  noise, vignette), sorted
  into groups, with sliders, reset and an optional live preview. They run in the
  background, so the window stays smooth, and apply only to the selection if there is one
- **Transformations**: rotate, flip, resize image, canvas size, crop to selection
- Clipboard: cut / copy / copy merged / paste as new layer
- **Branches**: keep variations of a design in one project file, e.g. an Instagram post plus
  a reel cover and a YouTube thumbnail made from it, each with its own size, layers and history
- **Unlimited undo/redo** with a History panel. The history remembers what you did (stroke
  points, filter settings…) instead of copies of the image, so it uses very little memory
- **Histogram & image stats**
- Save as `.mpillow` (zip of PNG layers, all branches); export to PNG, JPEG, WebP, BMP, TIFF

Not implemented yet: Animations, AI tools.

## Shortcuts

| Key | Action | Key | Action |
|---|---|---|---|
| B | Brush | G | Fill |
| E | Eraser | I | Color picker |
| L | Line | T | Text |
| R | Rectangle | M | Select |
| O | Ellipse | H | Pan |
| `[` / `]` | Brush size | X | Swap pen/fill colors |
| Space + drag / middle mouse | Pan | Ctrl + wheel | Zoom |
| Shift (while drawing) | Constrain angle / square | Esc | Cancel stroke / deselect |

Press **F1** in the app for the full list.

## Documentation

See **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** for how the code works.
