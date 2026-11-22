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
- **Canvas**: the base of every project, always the bottom row in Layers. It sets the image size
  and has a fill color (transparent by default) and a visible border. Double-click it to change them
- **Layers**: add, delete, duplicate, reorder, rename, hide, opacity, merge down, flatten. Layers can
  be bigger than the canvas: pixels outside it are kept, just not shown, so shrinking the canvas
  loses nothing; move layers with the Move tool (V, arrow keys nudge)
- **Text layers**: the Text tool puts each text on its own layer. Select it in Layers to change
  its text, font, size and colors in the Text panel. It stays text when moved, rotated, flipped
  or resized; painting on it asks to convert it to pixels first (Layer → Convert Text to Pixels)
- **Tools**: brush, eraser, line, rectangle, ellipse, fill bucket, color picker, text, rectangle select, move, pan
- Full pen control: width, opacity, dash styles / custom dash pattern, caps, joins, miter limit
- **Filters** (65), in groups, each with its own settings, Reset and an optional live preview.
  They run in the background, so the window stays smooth, and apply only to the selection
  if there is one:
  - *Quick Adjustments*: auto contrast, equalize, grayscale, invert, sepia
  - *Basic Adjustments*: brightness, contrast, saturation, hue, gamma, color balance,
    exposure, white balance (auto and manual), highlights, temperature
  - *Color and Tone*: sepia tone, multitone, solarize, posterize, threshold, dithering,
    colorize, color replacement, color isolation, false color
  - *Blurs*: Gaussian, median, bilateral, motion, lens (bokeh), radial (zoom/spin), box
  - *Sharpening*: sharpen, unsharp mask, high pass, Laplacian, clarity
  - *Edge Detections*: Sobel, Scharr, Canny, Prewitt, Roberts, Laplacian of Gaussian, sketch
  - *Noise*: Gaussian, salt-and-pepper, speckle, noise removal, film grain
  - *Morphological*: erosion, dilation, opening, closing, edge thinning, skeletonization
  - *Artistic Color*: vintage, warm, cold, photo looks, cinematic teal-orange,
    cross-processing
  - *Other*: smooth, find edges, emboss, contour
- **Effects**, in groups:
  - *Artistic / Painting*: oil painting, watercolor, pencil sketch, charcoal, pastel /
    crayon, ink outline, comic / cartoon, pop art, pointillism
  - *Light and Glow*: lens flare, sun rays, glow / bloom, neon glow, spotlight, glare,
    light leak
  - *Distortion*: ripples / water waves, twirl, swirl, pixel stretch, fish-eye, bulge /
    pinch, page curl, mirror / kaleidoscope, glitch / datamosh
  - *Texture and Pattern*: halftone dots (black, CMYK, color), hatch shading, paper
    texture, canvas texture, embroidery (cross-stitch, satin stitch), cracked glass, snow,
    rain, bokeh background blur
  - *Color Effects*: gradient map, duotone / tritone, infrared, thermal camera, night
    vision, sepia variants (selenium, gold, platinum, cyanotype…), psychedelic colors,
    color shift cycling
  - *Motion and Blur*: zoom blur, spin blur, directional motion blur, trails, speed lines
  - *Special Stylization*: 3D anaglyph, chromatic aberration, vaporwave, retro 8-bit
    pixels, stencil / silhouette, double exposure, tilt-shift miniature
  - *Other*: pixelate, add noise, vignette
- **Transformations**: rotate, flip, resize image, canvas size, crop to selection (all in Canvas Properties too)
- Clipboard: cut / copy / copy merged / paste as new layer
- **Branches**: keep variations of a design in one project file, e.g. an Instagram post plus
  a reel cover and a YouTube thumbnail made from it, each with its own size, layers and history
- **Unlimited undo/redo** with a History panel. The history remembers what you did (stroke
  points, filter settings…) instead of copies of the image, so it uses very little memory.
  It is saved in the project file too, so you can still undo after opening it again
  (optional, Edit → Preferences)
- **Histogram & image stats**
- Save as `.mpillow` (zip of PNG layers, all branches), in the background, so you can keep
  working; export to PNG, JPEG, WebP, BMP, TIFF
- Light and dark look, following the system setting
- **Autosave and crash recovery**: changed projects are copied to a recovery folder every
  few minutes; after a crash, the next start offers to restore them, with their undo
  history. How often (or not at all) is set in Edit → Preferences
- Unexpected errors are logged and shown with a "Copy error report" button
- Warns when an open file is changed or deleted by another program

Not implemented yet: Animations, AI tools.

## Shortcuts

| Key | Action | Key | Action |
|---|---|---|---|
| B | Brush | G | Fill |
| E | Eraser | I | Color picker |
| L | Line | T | Text |
| R | Rectangle | M | Select |
| O | Ellipse | H | Pan |
| V | Move layer (arrows nudge, Shift ×10) | `[` / `]` | Brush size |
| X | Swap pen/fill colors | | |
| Space + drag / middle mouse | Pan | Ctrl + wheel | Zoom |
| Shift (while drawing) | Constrain angle / square | Esc | Cancel stroke / deselect |

Press **F1** in the app for the full list.

## Documentation

See **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** for how the code works.
