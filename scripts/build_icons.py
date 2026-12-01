"""
Offline asset generator for SnipTalk desktop icon assets.

Reads the approved 1024x1024 RGB icon artwork, removes the dark charcoal outer
background with supersampled alpha masking and edge-color decontamination, and
exports both a 256x256 transparent PNG and a 7-size Windows .ico container.

Build-time utility only (requires Pillow and numpy); never imported at runtime.
"""

import argparse
import os
import numpy as np
from PIL import Image, ImageDraw

DEFAULT_SOURCE = (
    r"C:\Users\hp\.gemini\antigravity-cli\brain"
    r"\749ba680-96d9-4509-a495-9ea68615e19b"
    r"\sniptalk_icon_v1_1795789122777.jpg"
)
ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)
CROP_BOX = (102, 102, 922, 922)  # Centered 820x820 tile inside 1024x1024 artwork
SUPERSAMPLE = 4
MASK_INSET_PX = 4
CORNER_RADIUS_1X = 160
DILATION_PASSES = 10
TILE_FILL_RATIO = 0.875  # Leaves ~6.25% transparent padding on each side


def _dilate_interior_rgb(rgb: np.ndarray, solid_mask: np.ndarray, passes: int) -> np.ndarray:
    """
    Extends interior tile RGB colors outward across transparent boundary pixels
    so LANCZOS downsampling never bleeds background charcoal into edge alpha.
    """
    out = rgb.astype(np.float32).copy()
    filled = solid_mask.copy()
    h, w = filled.shape

    for _ in range(passes):
        target = ~filled
        if not np.any(target):
            break

        accum = np.zeros((h, w, 3), dtype=np.float32)
        counts = np.zeros((h, w), dtype=np.float32)

        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if dy == 0 and dx == 0:
                    continue
                src_y0 = max(0, -dy)
                src_y1 = h - max(0, dy)
                dst_y0 = max(0, dy)
                dst_y1 = h - max(0, -dy)

                src_x0 = max(0, -dx)
                src_x1 = w - max(0, dx)
                dst_x0 = max(0, dx)
                dst_x1 = w - max(0, -dx)

                nbr_filled = filled[src_y0:src_y1, src_x0:src_x1]
                accum[dst_y0:dst_y1, dst_x0:dst_x1][nbr_filled] += out[src_y0:src_y1, src_x0:src_x1][nbr_filled]
                counts[dst_y0:dst_y1, dst_x0:dst_x1] += nbr_filled.astype(np.float32)

        fillable = target & (counts > 0)
        if not np.any(fillable):
            break
        out[fillable] = accum[fillable] / counts[fillable, None]
        filled |= fillable

    return np.clip(np.round(out), 0, 255).astype(np.uint8)


def build_master_tile_rgba(source_path: str) -> Image.Image:
    """Extracts the 820x820 tile with anti-aliased squircle alpha and zero-halo RGB."""
    src = Image.open(source_path).convert("RGB")
    tile_rgb = np.array(src.crop(CROP_BOX), dtype=np.uint8)
    tw, th = tile_rgb.shape[1], tile_rgb.shape[0]

    hi_w, hi_h = tw * SUPERSAMPLE, th * SUPERSAMPLE
    hi_mask = Image.new("L", (hi_w, hi_h), 0)
    draw = ImageDraw.Draw(hi_mask)
    inset = MASK_INSET_PX * SUPERSAMPLE
    draw.rounded_rectangle(
        [inset, inset, hi_w - 1 - inset, hi_h - 1 - inset],
        radius=CORNER_RADIUS_1X * SUPERSAMPLE,
        fill=255,
    )
    alpha_img = hi_mask.resize((tw, th), Image.Resampling.LANCZOS)
    alpha_arr = np.array(alpha_img, dtype=np.uint8)

    solid_mask = alpha_arr >= 250
    clean_rgb = _dilate_interior_rgb(tile_rgb, solid_mask, DILATION_PASSES)
    rgba = np.dstack([clean_rgb, alpha_arr])
    return Image.fromarray(rgba, mode="RGBA")


def render_padded_frame(master_rgba: Image.Image, size: int) -> Image.Image:
    """Renders a single size directly from the 820x820 master with optical padding."""
    tile_size = round(size * TILE_FILL_RATIO)
    pad = (size - tile_size) // 2
    resized_tile = master_rgba.resize((tile_size, tile_size), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.paste(resized_tile, (pad, pad), resized_tile)
    return canvas


def build_icons(source_path: str, output_dir: str) -> tuple[str, str]:
    """Generates assets/sniptalk.png and multi-resolution assets/sniptalk.ico."""
    os.makedirs(output_dir, exist_ok=True)
    master_rgba = build_master_tile_rgba(source_path)

    frames_by_size = {size: render_padded_frame(master_rgba, size) for size in ICON_SIZES}

    png_path = os.path.join(output_dir, "sniptalk.png")
    frames_by_size[256].save(png_path, format="PNG")

    ico_path = os.path.join(output_dir, "sniptalk.ico")
    primary = frames_by_size[256]
    extra_frames = [frames_by_size[s] for s in ICON_SIZES if s != 256]
    primary.save(ico_path, format="ICO", append_images=extra_frames)
    return png_path, ico_path


def main() -> None:
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parser = argparse.ArgumentParser(description="Build SnipTalk PNG and ICO assets.")
    parser.add_argument("--source", default=DEFAULT_SOURCE, help="Path to source 1024x1024 icon.")
    parser.add_argument(
        "--output-dir",
        default=os.path.join(repo_root, "assets"),
        help="Destination directory for sniptalk.png and sniptalk.ico.",
    )
    args = parser.parse_args()
    png_path, ico_path = build_icons(args.source, args.output_dir)
    print(f"Generated {png_path} and {ico_path}")


if __name__ == "__main__":
    main()
