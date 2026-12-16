#!/usr/bin/env python3
"""
Automated Apple Product Bezel downloader, processor, packager, and verifier
for StitchPics / imageJoin (`c/a/b/`).

Usage:
  BEZEL_ZIP_PASSWORD="..." python3 scripts/update_bezels.py \
      --repo-dir . \
      --preview-dir /tmp/bezel_previews

Runs cleanly on macOS (local or GitHub Actions `macos-latest`) using `hdiutil` and `zip`.
"""

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw

APPLE_RESOURCES_URL = "https://developer.apple.com/design/resources/"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)

# Only process portrait-capable devices supported by IJDeviceCaseManager's
# portrait-first rendering & 90-degree landscape rotation logic.
SUPPORTED_DMG_PREFIXES = (
    "Bezel-iPhone-",
    "Bezel-iPad-",
    "Bezel-Apple-Watch-",
)

# Official Apple finish color palette (used when finish name matches cleanly;
# falls back to automatic outer-chassis pixel sampling for unknown future finishes).
KNOWN_FINISH_COLORS: Dict[str, str] = {
    # Neutral / Titanium / Metals
    "black": "0x1d1d1f",
    "space black": "0x242426",
    "jet black": "0x141416",
    "black titanium": "0x2b2b2d",
    "midnight": "0x252b36",
    "night sky": "0x232a36",
    "space gray": "0x6e6e73",
    "slate": "0x464a50",
    "titanium slate": "0x464a50",
    "natural": "0xa6a198",
    "natural titanium": "0xa6a198",
    "titanium natural": "0xa6a198",
    "desert titanium": "0xc2a88f",
    "gold": "0xd9c2a3",
    "light gold": "0xe6dcc8",
    "titanium gold": "0xd4be9c",
    "rose gold": "0xd9b3a8",
    "starlight": "0xe8e2d8",
    "silver": "0xd8d9db",
    "white": "0xf0f1f3",
    "cloud white": "0xf2f2f0",
    "star white": "0xf0f1f3",
    "white titanium": "0xe6e5e1",
    # Colors
    "ultramarine": "0x7c93e6",
    "deep blue": "0x2c425e",
    "blue": "0x7ba7c9",
    "mist blue": "0xa9bfd4",
    "sky blue": "0xbcd4e6",
    "glacier": "0xc7d9e6",
    "teal": "0x6fa8a6",
    "sage": "0x9cb39a",
    "green": "0xa6c4a8",
    "pink": "0xebb3ca",
    "lavender": "0xcbc1de",
    "purple": "0xbeb3d4",
    "yellow": "0xf3e07d",
    "cosmic orange": "0xd96b2b",
    "orange": "0xd96b2b",
    "burgundy": "0x6e2b38",
    "red": "0xb92233",
}

# Curated Watch band priority (keeps <= 6 distinct case finishes so color dots
# fit cleanly inside YDDeviceCaseSelectView's topView without overflowing).
WATCH_MAX_COLORS = 6
WATCH_PREFERRED_BANDS = ("Sport Band", "Milanese Loop", "Magnetic Link", "Sport Loop")


def fetch_apple_bezel_dmgs() -> List[str]:
    req = urllib.request.Request(APPLE_RESOURCES_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        html = resp.read().decode("utf-8", errors="ignore")
    sec = html.split('id="product-bezels"')[-1] if 'id="product-bezels"' in html else html
    sec = sec.split("</section>")[0]
    urls = re.findall(
        r'href="(https://devimages-cdn\.apple\.com/design/resources/download/Bezel[^"]+\.dmg)"',
        sec,
    )
    # Deduplicate preserving order & filter supported families
    seen = set()
    result = []
    for u in urls:
        fname = os.path.basename(u)
        if fname not in seen and any(fname.startswith(p) for p in SUPPORTED_DMG_PREFIXES):
            seen.add(fname)
            result.append(u)
    return result


def fetch_remote_content_length(url: str) -> int:
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return int(resp.headers.get("Content-Length", "0"))
    except Exception:
        return 0


def download_dmg(url: str, dest: Path) -> Path:
    if dest.exists() and dest.stat().st_size > 100_000:
        print(f"  [cache] Using existing {dest.name}")
        return dest
    print(f"  [download] {url} -> {dest.name}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".dmg.part")
    subprocess.run(
        ["curl", "-sSL", "-f", "-A", USER_AGENT, "-o", str(tmp), url],
        check=True,
    )
    tmp.replace(dest)
    return dest


def normalize_device_name(raw_model: str) -> str:
    """
    Produce a clean, URL-safe, <=18-char display name compatible with:
      1) IJDeviceCaseDownloadModel: `durl = name.replace(" ", "") + ".zip"`
         (must NOT contain quotes `"`, parentheses, or URL-unsafe chars!)
      2) YDDeviceCaseSelectView: 120pt-wide cells with 12pt font.
    """
    s = raw_model.strip()

    # iPad Pro (M5) 13" -> iPad Pro 13 M5
    m = re.match(r'^iPad\s+(Pro|Air)\s+\(([^)]+)\)\s+(\d+)"$', s)
    if m:
        return f"iPad {m.group(1)} {m.group(3)} {m.group(2)}"

    # iPad Air 11" (M4) -> iPad Air 11 M4
    m = re.match(r'^iPad\s+(Pro|Air)\s+(\d+)"\s+\(([^)]+)\)$', s)
    if m:
        return f"iPad {m.group(1)} {m.group(2)} {m.group(3)}"

    # iPad mini (A20 Pro) -> iPad mini A20
    m = re.match(r'^iPad\s+mini\s+\(([^)]+)\)$', s, re.IGNORECASE)
    if m:
        chip = m.group(1).replace(" Pro", "").strip()
        return f"iPad mini {chip}"

    # iPad (A16) -> iPad A16
    m = re.match(r'^iPad\s+\(([^)]+)\)$', s)
    if m:
        return f"iPad {m.group(1)}"

    # Apple Watch S11 46mm -> Watch S11 46mm
    m = re.match(r'^Apple\s+Watch\s+(S\d+)\s+(\d+mm)$', s)
    if m:
        return f"Watch {m.group(1)} {m.group(2)}"

    # AW Ultra 4 -> Watch Ultra 4
    m = re.match(r'^(?:AW|Apple\s+Watch)\s+(Ultra\s*\d*)$', s)
    if m:
        return f"Watch {m.group(1).strip()}"

    # Generic fallback sanitizer: strip quotes & parentheses
    s = s.replace('"', "").replace("(", "").replace(")", "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def discover_devices_in_mount(dmg_name: str, mount_dir: Path) -> Dict[str, List[Tuple[str, Path, int]]]:
    """
    Scan mounted Apple DMG's PNG/ directory and group portrait bezel PNGs by
    normalized device name.
    Returns: { device_name: [(color_name, png_path, priority), ...] }
    """
    png_root = mount_dir / "PNG"
    if not png_root.exists():
        png_root = mount_dir

    grouped: Dict[str, List[Tuple[str, Path, int]]] = {}
    png_files = sorted(
        p for p in png_root.rglob("*.png")
        if not any(part.startswith(".") for part in p.relative_to(mount_dir).parts)
    )

    is_watch = "Watch" in dmg_name

    for png in png_files:
        stem = png.stem

        if is_watch:
            # Pattern 1: "Apple Watch S11 - 46mm - Aluminum Jet Black + Sport Band Black"
            m = re.match(r"^(Apple Watch S\d+)\s*-\s*(\d+mm)\s*-\s*(.+?)\s*\+\s*(.+)$", stem)
            if m:
                device = normalize_device_name(f"{m.group(1)} {m.group(2)}")
                case_finish = m.group(3).strip()
                band_folder = png.parent.name
                prio = (
                    WATCH_PREFERRED_BANDS.index(band_folder)
                    if band_folder in WATCH_PREFERRED_BANDS
                    else 99
                )
                # Prefer neutral/black band when same case finish has multiple bands
                band_detail = m.group(4).strip().lower()
                sub_prio = prio * 10 + (0 if "black" in band_detail or "milanese" in band_detail else 1)
                grouped.setdefault(device, []).append((case_finish, png, sub_prio))
                continue

            # Pattern 2: "AW Ultra 4 - Black + Alpine Loop Burgundy"
            m = re.match(r"^((?:AW|Apple Watch)\s+Ultra\s*\d*)\s*-\s*(.+?)\s*\+\s*(.+)$", stem)
            if m:
                device = normalize_device_name(m.group(1))
                case_finish = f"{m.group(2).strip()} ({m.group(3).strip()})"
                grouped.setdefault(device, []).append((case_finish, png, 0))
                continue
            continue

        # iPhone Duo: only use Inner Open Portrait (symmetric 4 corners compatible with
        # uniform UIView.layer.cornerRadius; Outer Closed has square hinge corners on left
        # and deeply rounded corners on right, which cannot be masked with a single radius).
        m_duo = re.match(r"^(iPhone Duo)\s*-\s*(.+?)\s*-\s*Inner Open\s+Portrait$", stem)
        if m_duo:
            device = "iPhone Duo"
            color = m_duo.group(2).strip()
            grouped.setdefault(device, []).append((color, png, 0))
            continue

        # Standard iPhone / iPad portrait PNG:
        # "<Model> - <Color> - Portrait"
        m = re.match(r"^(.+?)\s*-\s*(.+?)\s*-\s*Portrait$", stem)
        if m:
            device = normalize_device_name(m.group(1))
            color = m.group(2).strip()
            grouped.setdefault(device, []).append((color, png, 0))
            continue

    # Deduplicate and cap Watch finishes cleanly
    if is_watch:
        curated: Dict[str, List[Tuple[str, Path, int]]] = {}
        for device, items in grouped.items():
            if "Ultra" in device:
                # Keep all Ultra variants up to WATCH_MAX_COLORS, alternating case finishes
                items_sorted = sorted(items, key=lambda x: (x[2], x[0]))
                curated[device] = items_sorted[:WATCH_MAX_COLORS]
            else:
                # Deduplicate by case_finish keeping highest-priority band
                best_by_finish: Dict[str, Tuple[str, Path, int]] = {}
                for finish, path, prio in sorted(items, key=lambda x: (x[2], x[1].name)):
                    if finish not in best_by_finish:
                        best_by_finish[finish] = (finish, path, prio)
                # Prefer a balanced set of distinct colors up to WATCH_MAX_COLORS
                chosen = list(best_by_finish.values())
                # Sort by dark -> light / distinct finishes nicely
                chosen.sort(key=lambda x: x[0])
                if len(chosen) > WATCH_MAX_COLORS:
                    # Keep key finishes: Jet Black, Space Gray, Silver, Rose Gold, Titanium Gold, Titanium Natural
                    priority_order = [
                        "Aluminum Jet Black",
                        "Aluminum Space Gray",
                        "Aluminum Silver",
                        "Aluminum Rose Gold",
                        "Titanium Gold",
                        "Titanium Natural",
                        "Titanium Slate",
                    ]
                    chosen.sort(
                        key=lambda x: priority_order.index(x[0]) if x[0] in priority_order else 99
                    )
                    chosen = chosen[:WATCH_MAX_COLORS]
                curated[device] = chosen
        return curated

    # Sort colors alphabetically for deterministic ordering
    for device in grouped:
        grouped[device].sort(key=lambda x: x[0])
    return grouped


def sample_bezel_color_hex(arr: np.ndarray, finish_name: str, screen_box: Tuple[int, int, int, int]) -> str:
    """
    Determine representative hex color for the color picker dot.
    Uses Apple's official finish palette when known, otherwise samples
    the outermost metallic frame pixels of the bezel.
    """
    clean_finish = finish_name.lower().strip()
    # Strip parenthetical band name for Watch Ultra
    base_finish = re.sub(r"\s*\([^)]*\)", "", clean_finish).strip()
    # Strip material prefix like "aluminum " if exact match not found
    no_mat = re.sub(r"^(aluminum|titanium|stainless steel)\s+", "", base_finish).strip()

    for key in (clean_finish, base_finish, no_mat):
        if key in KNOWN_FINISH_COLORS:
            return KNOWN_FINISH_COLORS[key]

    # Automatic outer-frame sampling fallback for future Apple colors
    h, w, _ = arr.shape
    lx, ty, rx, by = screen_box
    alpha = arr[:, :, 3]
    mid_y = (ty + by) // 2
    band = arr[max(0, mid_y - 120):min(h, mid_y + 120), :, :]
    band_a = band[:, :, 3]

    samples = []
    for row_idx in range(band.shape[0]):
        xs = np.where(band_a[row_idx] > 200)[0]
        if len(xs) < 12:
            continue
        # Sample outermost 2..10 pixels on left and right chassis edges
        left_x = xs[0]
        right_x = xs[-1]
        for dx in range(2, min(10, lx - left_x)):
            if band_a[row_idx, left_x + dx] > 220:
                samples.append(band[row_idx, left_x + dx, :3])
        for dx in range(2, min(10, right_x - rx)):
            if band_a[row_idx, right_x - dx] > 220:
                samples.append(band[row_idx, right_x - dx, :3])

    if not samples:
        return "0x555555"

    pts = np.array(samples, dtype=np.float32)
    # Exclude pure-black inner glass pixels if brighter metallic edge pixels exist
    lum = 0.299 * pts[:, 0] + 0.587 * pts[:, 1] + 0.114 * pts[:, 2]
    bright = pts[lum > 35]
    chosen = bright if len(bright) > len(pts) * 0.15 else pts
    med = np.median(chosen, axis=0).astype(int)
    return f"0x{med[0]:02x}{med[1]:02x}{med[2]:02x}"


def measure_bezel_geometry(arr: np.ndarray, device_name: str) -> dict:
    """
    Analyze an RGBA bezel PNG to compute:
      - crop_box (x0, y0, x1, y1) trimming excess outer transparent padding > 24px
      - screen size (w, h)
      - outerLeft, outerRight, outerTop, outerBottom (relative to cropped PNG)
      - toTop (best button-free / hinge-free horizontal row for vertical tiling)
      - cornerRaidus (safe iOS UI-point cornerRadius matching YDImageJoinController.m)
    """
    h, w, _ = arr.shape
    alpha = arr[:, :, 3]

    # 1. Outer non-transparent bounding box of the bezel
    ys, xs = np.where(alpha > 0)
    bx0, bx1 = int(xs.min()), int(xs.max())
    by0, by1 = int(ys.min()), int(ys.max())

    # 2. Inner screen cutout starting from image center
    cy, cx = h // 2, w // 2
    row_mid = alpha[cy, :]
    lx = cx
    while lx > 0 and row_mid[lx - 1] < 128:
        lx -= 1
    rx = cx
    while rx < w - 1 and row_mid[rx + 1] < 128:
        rx += 1

    # Probe vertical extent at left-quarter and right-quarter of screen
    # (avoids center Dynamic Island AND top-right punch hole!)
    screen_w = rx - lx + 1
    probe_xs = [
        lx + int(screen_w * 0.25),
        lx + int(screen_w * 0.35),
        lx + int(screen_w * 0.65),
        lx + int(screen_w * 0.75),
    ]
    tys, bys = [], []
    for px in probe_xs:
        col = alpha[:, px]
        ty = cy
        while ty > 0 and col[ty - 1] < 128:
            ty -= 1
        by = cy
        while by < h - 1 and col[by + 1] < 128:
            by += 1
        tys.append(ty)
        bys.append(by)

    ty = min(tys)
    by = max(bys)
    screen_h = by - ty + 1

    # 3. Trim excessive empty transparent whitespace outside bezel to a clean margin
    #    (keeps up to 24px transparent margin if present, never crops opaque pixels)
    pad = 24
    crop_x0 = max(0, bx0 - pad)
    crop_y0 = max(0, by0 - pad)
    crop_x1 = min(w - 1, bx1 + pad)
    crop_y1 = min(h - 1, by1 + pad)

    # Keep symmetry if original was symmetric and within bounds
    if (lx - bx0) == (bx1 - rx):
        pad_x = min(pad, bx0, w - 1 - bx1)
        crop_x0 = bx0 - pad_x
        crop_x1 = bx1 + pad_x
    if (ty - by0) == (by1 - by):
        pad_y = min(pad, by0, h - 1 - by1)
        crop_y0 = by0 - pad_y
        crop_y1 = by1 + pad_y

    outer_left = lx - crop_x0
    outer_right = crop_x1 - rx
    outer_top = ty - crop_y0
    outer_bottom = crop_y1 - by

    crop_w = crop_x1 - crop_x0 + 1
    crop_h = crop_y1 - crop_y0 + 1
    assert crop_w == screen_w + outer_left + outer_right
    assert crop_h == screen_h + outer_top + outer_bottom

    # 4. Find optimal `toTop` row (longest contiguous vertical band with constant
    #    outer bezel width and minimal row-to-row difference — avoids side buttons,
    #    Camera Control button, Digital Crown, and Duo hinge notch!)
    cropped = arr[crop_y0:crop_y1 + 1, crop_x0:crop_x1 + 1]
    c_alpha = cropped[:, :, 3]
    y_start = outer_top + int(screen_h * 0.18)
    y_end = outer_top + int(screen_h * 0.82)

    edges = []
    for y in range(y_start, y_end):
        opa = np.where(c_alpha[y] > 128)[0]
        if len(opa) >= 2:
            edges.append((y, int(opa[0]), int(opa[-1])))

    # Find mode (most common) left/right outer silhouette = clean chassis body
    edge_counts: Dict[Tuple[int, int], int] = {}
    for _, el, er in edges:
        # Bucket within +-1px for antialiasing
        key = (el, er)
        edge_counts[key] = edge_counts.get(key, 0) + 1

    if edge_counts:
        mode_l, mode_r = max(edge_counts.items(), key=lambda kv: kv[1])[0]
    else:
        mode_l, mode_r = 0, crop_w - 1

    # Also check row-to-row pixel stability along bezel strips
    clean_flags = []
    for y in range(y_start, y_end):
        opa = np.where(c_alpha[y] > 128)[0]
        if len(opa) < 2:
            clean_flags.append(False)
            continue
        el, er = int(opa[0]), int(opa[-1])
        width_ok = abs(el - mode_l) <= 1 and abs(er - mode_r) <= 1
        # Check difference from next row
        diff = float(np.mean(np.abs(cropped[y].astype(np.int16) - cropped[y + 1].astype(np.int16))))
        clean_flags.append(width_ok and diff < 1.5)

    # Find longest contiguous True run (preferring runs away from center hinge on Duo)
    best_run = (0, 0)
    cur_start = None
    for idx, ok in enumerate(clean_flags):
        if ok and cur_start is None:
            cur_start = idx
        elif not ok and cur_start is not None:
            if (idx - cur_start) > (best_run[1] - best_run[0]):
                best_run = (cur_start, idx)
            cur_start = None
    if cur_start is not None and (len(clean_flags) - cur_start) > (best_run[1] - best_run[0]):
        best_run = (cur_start, len(clean_flags))

    if best_run[1] > best_run[0]:
        to_top = y_start + (best_run[0] + best_run[1]) // 2
    else:
        to_top = crop_h // 2

    # 5. Compute mathematically optimal `cornerRaidus` (in iOS UI points at ~390pt width)
    #    using exact 2-way flood-fill audit:
    #      - exterior_leaks == 0 (screenshot never pokes out behind the thin outer bezel)
    #      - interior_gaps  == 0 (rounded mask never clips visible transparent screen area)
    rgb_mask = np.zeros((crop_h, crop_w, 3), dtype=np.uint8)
    rgb_mask[c_alpha < 128] = (255, 255, 255)
    flood_im = Image.fromarray(rgb_mask, mode="RGB")
    for pt in ((0, 0), (crop_w - 1, 0), (0, crop_h - 1), (crop_w - 1, crop_h - 1)):
        if flood_im.getpixel(pt) == (255, 255, 255):
            ImageDraw.floodfill(flood_im, pt, (128, 0, 0))
    flood_r = np.array(flood_im)[:, :, 0]
    ext_sub = (flood_r == 128)[outer_top:outer_top + screen_h, outer_left:outer_left + screen_w]
    intr_sub = (flood_r == 255)[outer_top:outer_top + screen_h, outer_left:outer_left + screen_w]

    valid_rs: List[int] = []
    best_fallback = (10**12, 0)
    for r in range(0, 91):
        cr_px = int(round((screen_w / 390.0) * r))
        scr_mask = Image.new("L", (screen_w, screen_h), 0)
        if cr_px > 0:
            ImageDraw.Draw(scr_mask).rounded_rectangle(
                [0, 0, screen_w - 1, screen_h - 1], radius=cr_px, fill=255
            )
        else:
            ImageDraw.Draw(scr_mask).rectangle([0, 0, screen_w - 1, screen_h - 1], fill=255)
        sm = np.array(scr_mask) > 0
        leaks = int(np.sum(sm & ext_sub))
        gaps = int(np.sum((~sm) & intr_sub))
        if leaks == 0 and gaps == 0:
            valid_rs.append(r)
        err = leaks * 2 + gaps
        if err < best_fallback[0]:
            best_fallback = (err, r)

    if valid_rs:
        # Pick midpoint of the zero-error interval so it remains zero-error across
        # all iPhone/iPad viewport widths (~320pt..430pt).
        corner_radius_pt = (min(valid_rs) + max(valid_rs)) // 2
        zero_error_range = (min(valid_rs), max(valid_rs))
    else:
        corner_radius_pt = best_fallback[1]
        zero_error_range = None

    return {
        "crop_box": (crop_x0, crop_y0, crop_x1 + 1, crop_y1 + 1),
        "screen_box_raw": (lx, ty, rx, by),
        "size": {"w": screen_w, "h": screen_h},
        "outerLeft": outer_left,
        "outerRight": outer_right,
        "outerTop": outer_top,
        "outerBottom": outer_bottom,
        "toTop": to_top,
        "cornerRaidus": corner_radius_pt,
        "zero_error_range": zero_error_range,
        "cropped_dims": (crop_w, crop_h),
    }


def sanitize_asset_filename(device_name: str, color_name: str) -> str:
    """Create a clean filename stem (without .png) for t1/<stem>.png."""
    raw = f"{device_name}_{color_name}"
    raw = re.sub(r"[^A-Za-z0-9]+", "_", raw).strip("_").lower()
    return raw


def render_preview(
    bezel_png: Path,
    cfg: dict,
    out_path: Path,
    stretch_factor: float = 1.0,
) -> None:
    """
    Simulate IJDeviceCaseManager.m + YDImageJoinController.m rendering
    with a bright grid test screenshot so corner alignment, margins, and
    long-screenshot vertical tiling can be verified visually.
    """
    bezel = Image.open(bezel_png).convert("RGBA")
    bw, bh = bezel.size
    sw, sh = cfg["size"]["w"], cfg["size"]["h"]
    ol, or_, ot, ob = cfg["outerLeft"], cfg["outerRight"], cfg["outerTop"], cfg["outerBottom"]
    to_top = cfg["toTop"]
    cr_pt = cfg.get("cornerRaidus", 0)

    target_sh = int(round(sh * stretch_factor))
    extra_h = max(0, target_sh - sh)

    # Simulate UIImageResizingModeTile at y = to_top
    if extra_h > 0:
        top_part = bezel.crop((0, 0, bw, to_top))
        strip = bezel.crop((0, to_top, bw, to_top + 1)).resize((bw, extra_h + 1), Image.NEAREST)
        bot_part = bezel.crop((0, to_top + 1, bw, bh))
        stretched = Image.new("RGBA", (bw, bh + extra_h), (0, 0, 0, 0))
        stretched.paste(top_part, (0, 0))
        stretched.paste(strip, (0, to_top))
        stretched.paste(bot_part, (0, to_top + extra_h + 1))
        bezel = stretched
        bw, bh = bezel.size

    # Create bright gradient + checkerboard screenshot to expose any corner leak or misalignment
    scr = Image.new("RGBA", (sw, target_sh), (40, 180, 255, 255))
    draw = ImageDraw.Draw(scr)
    # Bright neon border around screenshot edges so leaks outside bezel pop immediately!
    draw.rectangle([0, 0, sw - 1, target_sh - 1], fill=(52, 199, 89, 255), outline=(255, 59, 48, 255), width=max(6, sw // 120))
    # Draw diagonal stripes / grid
    step = max(40, sw // 10)
    for x in range(0, sw, step):
        draw.line([(x, 0), (x, target_sh)], fill=(255, 255, 255, 90), width=2)
    for y in range(0, target_sh, step):
        draw.line([(0, y), (sw, y)], fill=(255, 255, 255, 90), width=2)

    # Apply rounded corner mask matching YDImageJoinController.m:
    # cornerRadius_px = (sw / 390.0) * cr_pt
    if cr_pt > 0:
        cr_px = int(round((sw / 390.0) * cr_pt))
        mask = Image.new("L", (sw, target_sh), 0)
        mdraw = ImageDraw.Draw(mask)
        mdraw.rounded_rectangle([0, 0, sw - 1, target_sh - 1], radius=cr_px, fill=255)
        scr.putalpha(mask)

    # Composite on neutral light-gray backdrop so white/dark bezels & leaks are both clear
    pad = 40
    canvas = Image.new("RGBA", (bw + pad * 2, bh + pad * 2), (235, 238, 242, 255))
    canvas.alpha_composite(scr, (pad + ol, pad + ot))
    canvas.alpha_composite(bezel, (pad, pad))

    # Scale down for compact review image
    canvas.thumbnail((420, 900), Image.Resampling.LANCZOS)
    canvas.convert("RGB").save(out_path, quality=90)


def create_contact_sheet(preview_items: List[Tuple[str, Path, Path]], out_sheet: Path) -> None:
    """Combine normal + stretched previews into one review contact sheet."""
    if not preview_items:
        return
    cols = 4
    cell_w, cell_h = 340, 480
    rows = math.ceil(len(preview_items) / cols)
    sheet = Image.new("RGB", (cols * cell_w, rows * cell_h), (245, 246, 248))
    draw = ImageDraw.Draw(sheet)

    for idx, (label, norm_p, _) in enumerate(preview_items):
        r, c = divmod(idx, cols)
        x0, y0 = c * cell_w, r * cell_h
        im = Image.open(norm_p)
        im.thumbnail((cell_w - 24, cell_h - 56), Image.Resampling.LANCZOS)
        px = x0 + (cell_w - im.width) // 2
        py = y0 + 36 + (cell_h - 56 - im.height) // 2
        sheet.paste(im, (px, py))
        draw.text((x0 + 12, y0 + 10), label, fill=(20, 20, 24))
        draw.rectangle([x0, y0, x0 + cell_w - 1, y0 + cell_h - 1], outline=(210, 214, 220), width=1)

    sheet.save(out_sheet, quality=90)


def device_sort_key(name: str) -> Tuple[int, int, int, str]:
    """Sort new devices: newest iPhones first, then iPads, then Apple Watches."""
    # Family priority: 0=iPhone, 1=iPad, 2=Watch
    if name.startswith("iPhone"):
        fam = 0
        m = re.search(r"iPhone\s+(\d+)", name)
        gen = -int(m.group(1)) if m else (-18 if "Duo" in name else -17 if "Air" in name else 0)
        # Tier: Pro Max > Pro > Air/Duo > Plus > base
        if "Pro Max" in name:
            tier = 0
        elif "Pro" in name:
            tier = 1
        elif "Duo" in name and "Outer" not in name:
            tier = 2
        elif "Duo Outer" in name:
            tier = 3
        elif "Air" in name:
            tier = 2
        elif "Plus" in name:
            tier = 3
        else:
            tier = 4
        return (fam, gen, tier, name)
    if name.startswith("iPad"):
        fam = 1
        tier = 0 if "Pro 13" in name else 1 if "Pro 11" in name else 2 if "Air 13" in name else 3 if "Air 11" in name else 4 if "mini" in name else 5
        return (fam, 0, tier, name)
    if name.startswith("Watch"):
        fam = 2
        tier = 0 if "Ultra" in name else 1 if "46mm" in name else 2
        return (fam, 0, tier, name)
    return (3, 0, 0, name)


def build_device_zip(
    device_name: str,
    variants: List[Tuple[str, Path, int]],
    out_zip: Path,
    zip_password: str,
    preview_dir: Optional[Path] = None,
) -> dict:
    """Process all color PNGs for one device, build t1/device-config + encrypted zip."""
    ref_im = Image.open(variants[0][1]).convert("RGBA")
    ref_arr = np.array(ref_im)
    geom = measure_bezel_geometry(ref_arr, device_name)
    crop_box = geom["crop_box"]
    screen_box_raw = geom["screen_box_raw"]

    colors_cfg = []
    with tempfile.TemporaryDirectory(prefix="bezel_pkg_") as tmpdir:
        t1_dir = Path(tmpdir) / "t1"
        t1_dir.mkdir()

        first_cropped_png = None
        for color_name, src_png, _ in variants:
            im = Image.open(src_png).convert("RGBA")
            arr = np.array(im)
            if arr.shape[:2] != ref_arr.shape[:2]:
                # Fallback: re-measure if a color variant ever differs in canvas size
                print(f"  [warn] {device_name} ({color_name}) shape {arr.shape[:2]} != {ref_arr.shape[:2]}, resizing/skipping")
                continue

            hex_color = sample_bezel_color_hex(arr, color_name, screen_box_raw)
            stem = sanitize_asset_filename(device_name, color_name)
            cropped_im = im.crop(crop_box)
            dst_png = t1_dir / f"{stem}.png"
            cropped_im.save(dst_png, format="PNG", optimize=True, compress_level=9)
            if first_cropped_png is None:
                first_cropped_png = dst_png

            colors_cfg.append({"RGB": hex_color, "path": stem})

        device_config = {
            "name": device_name,
            "colors": colors_cfg,
            "size": geom["size"],
            "toTop": geom["toTop"],
            "outerLeft": geom["outerLeft"],
            "outerRight": geom["outerRight"],
            "outerTop": geom["outerTop"],
            "outerBottom": geom["outerBottom"],
            "cornerRaidus": geom["cornerRaidus"],
        }

        cfg_path = t1_dir / "device-config"
        cfg_path.write_text(
            json.dumps(device_config, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )

        # Render visual verification previews if requested
        preview_tuple = None
        if preview_dir and first_cropped_png:
            preview_dir.mkdir(parents=True, exist_ok=True)
            slug = device_name.replace(" ", "")
            norm_p = preview_dir / f"{slug}_normal.jpg"
            long_p = preview_dir / f"{slug}_long.jpg"
            render_preview(first_cropped_png, device_config, norm_p, stretch_factor=1.0)
            render_preview(first_cropped_png, device_config, long_p, stretch_factor=1.6)
            preview_tuple = (f"{device_name} ({len(colors_cfg)}c, r={geom['cornerRaidus']})", norm_p, long_p)

        # Package encrypted zip matching SSZipArchive format
        if out_zip.exists():
            out_zip.unlink()
        subprocess.run(
            ["zip", "-q", "-r", "-P", zip_password, str(out_zip.resolve()), "t1"],
            cwd=tmpdir,
            check=True,
        )

        # Self-verify decryption & JSON readability
        test_json = subprocess.check_output(
            ["unzip", "-p", "-P", zip_password, str(out_zip.resolve()), "t1/device-config"]
        )
        parsed = json.loads(test_json.decode("utf-8"))
        assert parsed["name"] == device_name

    return {
        "config": device_config,
        "zip_bytes": out_zip.stat().st_size,
        "geom": geom,
        "preview": preview_tuple,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto-update StitchPics/imageJoin device bezels from Apple Design Resources.")
    parser.add_argument("--repo-dir", default=".", help="Path to ppzqqq.github.io repo root")
    parser.add_argument("--local-dmg-dir", default="", help="Optional cache dir for Apple Bezel DMGs")
    parser.add_argument("--preview-dir", default="", help="Optional dir to write visual preview renders")
    parser.add_argument("--password", default=os.environ.get("BEZEL_ZIP_PASSWORD", ""), help="Zip password (or BEZEL_ZIP_PASSWORD env var)")
    parser.add_argument("--force", action="store_true", help="Rebuild even if device already exists in c.html")
    parser.add_argument("--dry-run", action="store_true", help="Only print discovered/missing devices without building")
    parser.add_argument("--summary-md", default="", help="Optional path to write a Markdown summary report (useful for GitHub PR body)")
    args = parser.parse_args()

    repo_dir = Path(args.repo_dir).resolve()
    assets_dir = repo_dir / "c" / "a" / "b"
    list_path = assets_dir / "c.html"
    if not list_path.exists():
        print(f"ERROR: {list_path} not found!", file=sys.stderr)
        return 1

    existing_list: List[str] = json.loads(list_path.read_text(encoding="utf-8"))
    existing_set = set(existing_list)
    print(f"Loaded {len(existing_list)} existing devices from {list_path}")

    dmg_urls = fetch_apple_bezel_dmgs()
    print(f"Found {len(dmg_urls)} supported Apple Bezel DMGs:")
    for u in dmg_urls:
        print(f"  - {os.path.basename(u)}")

    if not args.dry_run and not args.password:
        print("ERROR: Missing zip password. Set BEZEL_ZIP_PASSWORD env var or pass --password.", file=sys.stderr)
        return 1

    dmg_cache = Path(args.local_dmg_dir).resolve() if args.local_dmg_dir else Path(tempfile.mkdtemp(prefix="apple_dmgs_"))
    preview_dir = Path(args.preview_dir).resolve() if args.preview_dir else None

    manifest_path = repo_dir / "scripts" / "processed_dmgs.json"
    processed_manifest: Dict[str, dict] = {}
    if manifest_path.exists():
        try:
            processed_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            processed_manifest = {}

    added_results: List[Tuple[str, dict]] = []
    preview_items: List[Tuple[str, Path, Path]] = []

    with tempfile.TemporaryDirectory(prefix="apple_mnt_") as mnt_root:
        mnt_dir = Path(mnt_root) / "vol"
        mnt_dir.mkdir()

        for url in dmg_urls:
            dmg_fname = os.path.basename(url)
            remote_size = fetch_remote_content_length(url)
            prev_entry = processed_manifest.get(dmg_fname)
            if (
                not args.force
                and prev_entry
                and remote_size > 0
                and prev_entry.get("size") == remote_size
                and all(
                    (d in existing_set and (assets_dir / (d.replace(" ", "") + ".zip")).exists())
                    for d in prev_entry.get("devices", [])
                )
            ):
                print(f"  [up-to-date] Skipping {dmg_fname} (unchanged size={remote_size})")
                continue

            dmg_path = download_dmg(url, dmg_cache / dmg_fname)

            print(f"\nMounting {dmg_fname}...")
            subprocess.run(
                f'yes | hdiutil attach -nobrowse -readonly -mountpoint "{mnt_dir}" "{dmg_path}" >/dev/null 2>&1',
                shell=True,
                check=True,
            )
            discovered_names: List[str] = []
            try:
                devices = discover_devices_in_mount(dmg_fname, mnt_dir)
                for dev_name in sorted(devices.keys(), key=device_sort_key):
                    discovered_names.append(dev_name)
                    zip_name = dev_name.replace(" ", "") + ".zip"
                    out_zip = assets_dir / zip_name
                    already_exists = dev_name in existing_set and out_zip.exists()

                    if already_exists and not args.force:
                        print(f"  [skip] {dev_name} (already in c.html)")
                        continue

                    variants = devices[dev_name]
                    if args.dry_run:
                        print(f"  [would add] {dev_name} -> {zip_name} ({len(variants)} colors)")
                        continue

                    print(f"  [build] {dev_name} -> {zip_name} ({len(variants)} colors)...")
                    res = build_device_zip(dev_name, variants, out_zip, args.password, preview_dir)
                    cfg = res["config"]
                    kb = res["zip_bytes"] / 1024
                    zr = res["geom"].get("zero_error_range")
                    print(
                        f"          OK: {kb:.0f} KB | screen={cfg['size']['w']}x{cfg['size']['h']} "
                        f"| outer=({cfg['outerLeft']},{cfg['outerTop']},{cfg['outerRight']},{cfg['outerBottom']}) "
                        f"| toTop={cfg['toTop']} | cornerRaidus={cfg['cornerRaidus']} (zero-err={zr})"
                    )
                    added_results.append((dev_name, res))
                    if res["preview"]:
                        preview_items.append(res["preview"])
            finally:
                subprocess.run(
                    f'hdiutil detach "{mnt_dir}" -quiet || hdiutil detach "{mnt_dir}" -force -quiet',
                    shell=True,
                )

            if not args.dry_run:
                processed_manifest[dmg_fname] = {
                    "size": remote_size or dmg_path.stat().st_size,
                    "devices": discovered_names,
                }

    if args.dry_run:
        return 0

    if processed_manifest:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            json.dumps(processed_manifest, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    if not added_results:
        print("\nNo new devices to add. Everything is already up to date!")
        return 0

    # Sort newly added devices cleanly and prepend to c.html (without duplicating)
    new_names = sorted({name for name, _ in added_results}, key=device_sort_key)
    updated_list = [n for n in new_names if n not in existing_set] + [
        n for n in existing_list if n not in set(new_names) or n in existing_set
    ]
    # Ensure exact dedup preserving order
    final_list = []
    seen = set()
    for n in new_names + existing_list:
        if n not in seen:
            seen.add(n)
            final_list.append(n)

    list_path.write_text(json.dumps(final_list, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"\nUpdated {list_path}: +{len(new_names)} devices (total {len(final_list)})")

    if preview_dir and preview_items:
        sheet_path = preview_dir / "contact_sheet.jpg"
        create_contact_sheet(preview_items, sheet_path)
        print(f"Saved preview contact sheet: {sheet_path}")

    if args.summary_md:
        lines = [
            f"### Automated Device Bezel Update (+{len(new_names)} devices)\n",
            "| Device | Zip File | Size | Screen (px) | Outer (L/T/R/B) | toTop | cornerRaidus | Colors |",
            "| --- | --- | ---: | --- | --- | ---: | ---: | ---: |",
        ]
        res_map = {n: r for n, r in added_results}
        for n in new_names:
            r = res_map[n]
            c = r["config"]
            zf = n.replace(" ", "") + ".zip"
            lines.append(
                f"| {n} | `{zf}` | {r['zip_bytes']/1024:.0f} KB | "
                f"{c['size']['w']}×{c['size']['h']} | "
                f"{c['outerLeft']}/{c['outerTop']}/{c['outerRight']}/{c['outerBottom']} | "
                f"{c['toTop']} | {c['cornerRaidus']} | {len(c['colors'])} |"
            )
        Path(args.summary_md).write_text("\n".join(lines) + "\n", encoding="utf-8")

    return 0


if __name__ == "__main__":
    sys.exit(main())
