"""Underwater color analysis, restoration math, and 3D .cube LUT generation for GoPro 11 Black."""

from __future__ import annotations

from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Iterable
import numpy as np


LUT_SIZE = 33


@dataclass
class ClipColorStats:
    """Color and exposure statistics extracted from representative frames of a clip."""

    r_med: float
    g_med: float
    b_med: float
    r_p02: float
    g_p02: float
    b_p02: float
    r_p75: float
    g_p75: float
    b_p75: float
    r_p95: float
    g_p95: float
    b_p95: float
    luma_p05: float
    luma_p50: float
    luma_p95: float
    sat_med: float
    red_deficit: float
    blue_green_ratio: float
    cool_frac: float
    warm_frac: float
    flat_score: float
    water_type: str  # "blue", "cyan", "green", "surface"
    depth_tier: str  # "surface", "shallow", "medium", "deep"
    has_torch: bool
    is_surface: bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class GradeSettings:
    """User-tunable grading controls for a clip (0-100 scale for intuitive UI)."""

    enabled: bool = True
    profile: str = "auto"  # "auto", "natural", "flat", "vibrant"
    strength: float = 85.0  # 0..100
    red_recovery: float = 100.0  # 0..150
    keep_water_blue: float = 45.0  # 0..100
    dehaze: float = 65.0  # 0..100
    warmth: float = 0.0  # -50..+50
    contrast: float = 55.0  # 0..100
    vibrance: float = 55.0  # 0..100

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "GradeSettings":
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)


@dataclass
class ResolvedTransformParams:
    """Internal numeric parameters used to evaluate the 3D color transform."""

    enabled: bool
    strength: float
    black_floor: tuple[float, float, float]
    dehaze_strength: float
    alpha_red_comp: float
    green_weight: float
    keep_water_blue: float
    gains: tuple[float, float, float]
    warmth_shift: float
    contrast_amount: float
    vibrance_amount: float
    shadow_lift: float
    highlight_rolloff: float


def _smoothstep(edge0: float, edge1: float, x: np.ndarray | float) -> np.ndarray | float:
    t = np.clip((x - edge0) / max(edge1 - edge0, 1e-6), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _soft_clamp_low(x: np.ndarray, floor: float = 0.0, knee: float = 0.04) -> np.ndarray:
    """Smoothly roll values near zero without harsh negative clipping."""
    shifted = x - floor
    return floor + 0.5 * (shifted + np.sqrt(shifted * shifted + knee * knee) - knee)


def _srgb_to_linear(rgb: np.ndarray) -> np.ndarray:
    rgb = np.clip(rgb, 0.0, 1.0)
    return np.where(rgb <= 0.04045, rgb / 12.92, ((rgb + 0.055) / 1.055) ** 2.4)


def _linear_to_srgb(lin: np.ndarray) -> np.ndarray:
    lin = np.clip(lin, 0.0, 1.0)
    return np.where(lin <= 0.0031308, lin * 12.92, 1.055 * (lin ** (1.0 / 2.4)) - 0.055)


def _sample_pixels(frames: Iterable[np.ndarray], max_pixels_per_frame: int = 40000) -> np.ndarray:
    """Collect normalized float32 [0, 1] RGB pixels from one or more frames."""
    chunks: list[np.ndarray] = []
    for frame in frames:
        arr = np.asarray(frame)
        if arr.ndim != 3 or arr.shape[2] < 3:
            continue
        rgb = arr[:, :, :3]
        if rgb.dtype == np.uint8:
            rgb_f = rgb.astype(np.float32) / 255.0
        elif rgb.dtype == np.uint16:
            rgb_f = rgb.astype(np.float32) / 65535.0
        else:
            rgb_f = np.clip(rgb.astype(np.float32), 0.0, 1.0)

        flat = rgb_f.reshape(-1, 3)
        if flat.shape[0] > max_pixels_per_frame:
            step = max(1, flat.shape[0] // max_pixels_per_frame)
            flat = flat[::step]
        chunks.append(flat)

    if not chunks:
        return np.array([[0.5, 0.5, 0.5]], dtype=np.float32)
    return np.concatenate(chunks, axis=0)


def analyze_frames(frames: Iterable[np.ndarray]) -> ClipColorStats:
    """Analyze representative RGB frames from a clip to diagnose depth, water tint, haze, and profile."""
    pixels = _sample_pixels(frames)

    luma = 0.2126 * pixels[:, 0] + 0.7152 * pixels[:, 1] + 0.0722 * pixels[:, 2]
    # Exclude pure black letterbox/lens-cap frames if valid pixels exist
    valid_mask = (luma > 0.015) & (np.min(pixels, axis=1) < 0.985)
    valid = pixels[valid_mask] if np.count_nonzero(valid_mask) > 200 else pixels
    valid_luma = 0.2126 * valid[:, 0] + 0.7152 * valid[:, 1] + 0.0722 * valid[:, 2]

    p02 = np.percentile(valid, 2, axis=0)
    p50 = np.percentile(valid, 50, axis=0)
    p75 = np.percentile(valid, 75, axis=0)
    p95 = np.percentile(valid, 95, axis=0)
    lp05, lp50, lp95 = np.percentile(valid_luma, [5, 50, 95])

    r_med, g_med, b_med = float(p50[0]), float(p50[1]), float(p50[2])
    gb_max = max(g_med, b_med)
    red_deficit = float(gb_max / max(r_med, 0.015))
    blue_green_ratio = float(b_med / max(g_med, 0.015))

    max_ch = np.max(valid, axis=1)
    min_ch = np.min(valid, axis=1)
    sat = (max_ch - min_ch) / np.maximum(max_ch, 1e-4)
    sat_med = float(np.median(sat))

    cool_pixels = (np.maximum(valid[:, 1], valid[:, 2]) > valid[:, 0] * 1.18) & (valid_luma > 0.06)
    cool_frac = float(np.mean(cool_pixels))

    warm_pixels = (valid[:, 0] > 0.82 * np.maximum(valid[:, 1], valid[:, 2])) & (valid[:, 0] > 0.22)
    warm_frac = float(np.mean(warm_pixels))

    deep_cool_frac = float(np.mean((np.maximum(valid[:, 1], valid[:, 2]) > valid[:, 0] * 1.75) & (valid_luma > 0.08)))
    has_torch = bool(warm_frac > 0.05 and deep_cool_frac > 0.35)

    # Detect GoPro Flat profile: compressed luma spread, lifted shadows, lower saturation
    luma_spread = float(lp95 - lp05)
    flat_luma_term = float(_smoothstep(0.65, 0.42, luma_spread))
    flat_shadow_term = float(_smoothstep(0.05, 0.14, float(lp05)))
    flat_sat_term = float(_smoothstep(0.45, 0.22, sat_med))
    flat_score = float(np.clip(0.45 * flat_luma_term + 0.30 * flat_shadow_term + 0.25 * flat_sat_term, 0.0, 1.0))

    # Detect above-water / surface clip (balanced channels or warm foreground without strong underwater cast)
    p75_gb = max(float(p75[1]), float(p75[2]))
    p75_red_ratio = float(p75[0]) / max(p75_gb, 0.02)
    is_surface = bool(
        (red_deficit < 1.24 and p75_red_ratio > 0.76 and cool_frac < 0.48)
        or (warm_frac > 0.45 and red_deficit < 1.35)
    )

    if is_surface:
        depth_tier = "surface"
        water_type = "surface"
    else:
        if red_deficit < 1.85:
            depth_tier = "shallow"
        elif red_deficit < 3.4:
            depth_tier = "medium"
        else:
            depth_tier = "deep"

        if blue_green_ratio > 1.08:
            water_type = "blue"
        elif blue_green_ratio < 0.94:
            water_type = "green"
        else:
            water_type = "cyan"

    return ClipColorStats(
        r_med=r_med,
        g_med=g_med,
        b_med=b_med,
        r_p02=float(p02[0]),
        g_p02=float(p02[1]),
        b_p02=float(p02[2]),
        r_p75=float(p75[0]),
        g_p75=float(p75[1]),
        b_p75=float(p75[2]),
        r_p95=float(p95[0]),
        g_p95=float(p95[1]),
        b_p95=float(p95[2]),
        luma_p05=float(lp05),
        luma_p50=float(lp50),
        luma_p95=float(lp95),
        sat_med=sat_med,
        red_deficit=red_deficit,
        blue_green_ratio=blue_green_ratio,
        cool_frac=cool_frac,
        warm_frac=warm_frac,
        flat_score=flat_score,
        water_type=water_type,
        depth_tier=depth_tier,
        has_torch=has_torch,
        is_surface=is_surface,
    )


def default_settings_for_stats(stats: ClipColorStats) -> GradeSettings:
    """Choose sensible initial GradeSettings based on clip diagnosis."""
    if stats.is_surface:
        return GradeSettings(
            enabled=False,
            profile="auto",
            strength=0.0,
            red_recovery=100.0,
            keep_water_blue=45.0,
            dehaze=30.0,
            warmth=0.0,
            contrast=50.0,
            vibrance=50.0,
        )

    if stats.depth_tier == "shallow":
        return GradeSettings(
            enabled=True,
            profile="auto",
            strength=78.0,
            red_recovery=85.0,
            keep_water_blue=50.0,
            dehaze=55.0,
            warmth=2.0,
            contrast=52.0,
            vibrance=55.0,
        )
    if stats.depth_tier == "medium":
        return GradeSettings(
            enabled=True,
            profile="auto",
            strength=86.0,
            red_recovery=100.0,
            keep_water_blue=45.0,
            dehaze=68.0,
            warmth=4.0,
            contrast=58.0,
            vibrance=58.0,
        )
    # deep
    return GradeSettings(
        enabled=True,
        profile="auto",
        strength=90.0,
        red_recovery=110.0,
        keep_water_blue=40.0,
        dehaze=74.0,
        warmth=5.0,
        contrast=62.0,
        vibrance=60.0,
    )


def _apply_red_compensation(
    rgb: np.ndarray,
    alpha_red_comp: float,
    green_weight: float,
    keep_water_blue: float,
) -> np.ndarray:
    """Apply highlight-safe, shadow-safe, water-preserving red channel compensation."""
    r = rgb[:, 0]
    g = rgb[:, 1]
    b = rgb[:, 2]

    ref = green_weight * g + (1.0 - green_weight) * b
    deficit = np.maximum(0.0, ref - r)

    # Protect deep shadows from red chroma noise
    gb_max = np.maximum(g, b)
    shadow_mask = _smoothstep(0.015, 0.14, gb_max)

    # Protect bright whites/bubbles/sunbeams from turning salmon/pink
    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
    min_gb = np.minimum(g, b)
    hi_mask = (1.0 - 0.80 * _smoothstep(0.68, 0.95, min_gb)) * (1.0 - 0.75 * _smoothstep(0.80, 0.98, luma))

    # Preserve open ocean blue background while restoring reefs/skin/sand
    if keep_water_blue > 0.0:
        pure_blue = np.clip((b - g) / np.maximum(b, 0.06), 0.0, 1.0) * np.clip(
            (b - r) / np.maximum(b, 0.06), 0.0, 1.0
        )
        water_mask = 1.0 - 0.55 * keep_water_blue * (pure_blue ** 0.85)
    else:
        water_mask = 1.0

    r_comp = r + alpha_red_comp * deficit * shadow_mask * hi_mask * water_mask
    out = rgb.copy()
    out[:, 0] = np.clip(r_comp, 0.0, 1.25)
    return out


def resolve_transform_params(
    stats: ClipColorStats,
    settings: GradeSettings,
    frames: Iterable[np.ndarray] | None = None,
) -> ResolvedTransformParams:
    """Compute calibrated numeric transform parameters from clip statistics and user settings."""
    if not settings.enabled or settings.strength <= 0.0:
        return ResolvedTransformParams(
            enabled=False,
            strength=0.0,
            black_floor=(0.0, 0.0, 0.0),
            dehaze_strength=0.0,
            alpha_red_comp=0.0,
            green_weight=0.85,
            keep_water_blue=0.0,
            gains=(1.0, 1.0, 1.0),
            warmth_shift=0.0,
            contrast_amount=0.0,
            vibrance_amount=0.0,
            shadow_lift=0.0,
            highlight_rolloff=0.0,
        )

    strength = float(np.clip(settings.strength / 100.0, 0.0, 1.0))
    red_scale = float(np.clip(settings.red_recovery / 100.0, 0.0, 1.5))
    keep_blue = float(np.clip(settings.keep_water_blue / 100.0, 0.0, 1.0))
    dehaze_user = float(np.clip(settings.dehaze / 100.0, 0.0, 1.0))
    warmth_shift = float(np.clip(settings.warmth / 50.0, -1.0, 1.0)) * 0.09
    contrast_user = float(np.clip(settings.contrast / 100.0, 0.0, 1.0))
    vibrance_user = float(np.clip(settings.vibrance / 100.0, 0.0, 1.0))

    # Determine GoPro Flat boost factor
    if settings.profile == "flat":
        flat_factor = 1.0
    elif settings.profile == "natural":
        flat_factor = 0.15
    elif settings.profile == "vibrant":
        flat_factor = 0.0
    else:
        flat_factor = stats.flat_score

    # Veiling-light black point removal (remove excess cyan/blue shadow haze more aggressively than red)
    min_p02 = min(stats.r_p02, stats.g_p02, stats.b_p02)
    target_shadow = 0.018 if flat_factor > 0.5 else 0.015
    excess_r = max(0.0, stats.r_p02 - target_shadow)
    excess_g = max(0.0, stats.g_p02 - target_shadow)
    excess_b = max(0.0, stats.b_p02 - target_shadow)

    # Cap floor subtraction so we don't over-darken low-light shots
    max_sub = 0.14 * dehaze_user
    # Subtract slightly more of the G/B haze cast relative to R
    floor_r = min(excess_r * 0.55 * dehaze_user, max_sub * 0.65)
    floor_g = min(excess_g * 0.78 * dehaze_user, max_sub)
    floor_b = min(excess_b * 0.82 * dehaze_user, max_sub)
    black_floor = (float(floor_r), float(floor_g), float(floor_b))

    # Red-channel compensation strength scaled by red deficit
    raw_alpha = float(_smoothstep(1.15, 4.2, stats.red_deficit)) * 0.88
    if stats.has_torch:
        # Reduce synthesis when a dive torch already provides localized red light
        raw_alpha *= 0.62
    if stats.is_surface:
        raw_alpha *= 0.15
    alpha_red_comp = float(np.clip(raw_alpha * red_scale, 0.0, 1.15))

    # In green water, rely slightly more on G than B for red reconstruction
    green_weight = 0.92 if stats.water_type == "green" else 0.83

    # Estimate post-dehaze, post-compensation channel balance on sample pixels (or stats)
    if frames is not None:
        sample = _sample_pixels(frames, max_pixels_per_frame=15000)
    else:
        sample = np.array(
            [
                [stats.r_p02, stats.g_p02, stats.b_p02],
                [stats.r_med, stats.g_med, stats.b_med],
                [stats.r_p75, stats.g_p75, stats.b_p75],
            ],
            dtype=np.float32,
        )

    work = _soft_clamp_low(sample - np.array(black_floor, dtype=np.float32), floor=0.0, knee=0.035)
    work = np.clip(work, 0.0, 1.0)
    work = _apply_red_compensation(work, alpha_red_comp, green_weight, keep_blue)

    # Focus white-balance estimation on midtones, downweighting pure deep-blue open water if keep_blue > 0
    w_luma = 0.2126 * work[:, 0] + 0.7152 * work[:, 1] + 0.0722 * work[:, 2]
    mid_mask = (w_luma > 0.06) & (w_luma < 0.88)
    mid = work[mid_mask] if np.count_nonzero(mid_mask) > 100 else work

    if keep_blue > 0.0 and mid.shape[0] > 50:
        pure_blue = np.clip((mid[:, 2] - mid[:, 1]) / np.maximum(mid[:, 2], 0.06), 0.0, 1.0)
        weights = 1.0 - 0.60 * keep_blue * pure_blue
        weights = np.maximum(weights, 0.15)
        weights /= np.sum(weights)
        mean_rgb = np.sum(mid * weights[:, None], axis=0)
    else:
        mean_rgb = np.mean(mid, axis=0)

    mean_rgb = np.maximum(mean_rgb, 0.03)
    target_gray = float(0.25 * mean_rgb[0] + 0.45 * mean_rgb[1] + 0.30 * mean_rgb[2])

    raw_gains = target_gray / mean_rgb
    # Keep a tiny bit of authentic cool ocean tint when keep_blue is high
    raw_gains[2] *= 1.0 + 0.06 * keep_blue
    raw_gains[0] *= 1.0 - 0.03 * keep_blue

    # Smoothly damp extreme gains so white balance stays natural & noise-free
    damped_gains = 1.0 + 0.78 * (raw_gains - 1.0)
    damped_gains = np.array(
        [
            np.clip(damped_gains[0], 0.85, 1.95),
            np.clip(damped_gains[1], 0.78, 1.22),
            np.clip(damped_gains[2], 0.68, 1.16),
        ],
        dtype=np.float32,
    )
    # Preserve perceptual midtone luminance
    gain_luma = float(0.2126 * damped_gains[0] + 0.7152 * damped_gains[1] + 0.0722 * damped_gains[2])
    damped_gains /= max(gain_luma, 0.2)

    # Contrast & vibrance boosted smoothly for Flat footage
    contrast_amount = float(np.clip((contrast_user * 0.55) + 0.22 * flat_factor, 0.0, 0.80))
    vibrance_amount = float(np.clip((vibrance_user * 0.52) + 0.25 * flat_factor, 0.0, 0.80))

    # Mild exposure lift if underwater shot is very dark (deep water)
    shadow_lift = float(_smoothstep(0.32, 0.14, stats.luma_p50)) * 0.08

    return ResolvedTransformParams(
        enabled=True,
        strength=strength,
        black_floor=black_floor,
        dehaze_strength=dehaze_user,
        alpha_red_comp=alpha_red_comp,
        green_weight=green_weight,
        keep_water_blue=keep_blue,
        gains=(float(damped_gains[0]), float(damped_gains[1]), float(damped_gains[2])),
        warmth_shift=warmth_shift,
        contrast_amount=contrast_amount,
        vibrance_amount=vibrance_amount,
        shadow_lift=shadow_lift,
        highlight_rolloff=0.18,
    )


def evaluate_transform(rgb_flat: np.ndarray, params: ResolvedTransformParams) -> np.ndarray:
    """Apply the underwater restoration transform to an (N, 3) float32 array in [0, 1]."""
    orig = np.clip(rgb_flat.astype(np.float32), 0.0, 1.0)
    if not params.enabled or params.strength <= 0.0:
        return orig

    # 1. Soft veiling-haze subtraction
    floor = np.array(params.black_floor, dtype=np.float32)
    x = _soft_clamp_low(orig - floor, floor=0.0, knee=0.032)
    # Re-normalize top end gently so bright highlights don't dim from floor subtraction
    denom = np.maximum(1.0 - floor * 0.65, 0.75)
    x = np.clip(x / denom, 0.0, 1.0)

    # 2. Red-channel compensation
    if params.alpha_red_comp > 0.0:
        x = _apply_red_compensation(
            x,
            alpha_red_comp=params.alpha_red_comp,
            green_weight=params.green_weight,
            keep_water_blue=params.keep_water_blue,
        )

    # 3. White-balance channel gains + warmth shift
    gains = np.array(params.gains, dtype=np.float32)
    if params.warmth_shift != 0.0:
        gains = gains * np.array(
            [1.0 + params.warmth_shift, 1.0 + 0.15 * params.warmth_shift, 1.0 - params.warmth_shift],
            dtype=np.float32,
        )
    x = x * gains[None, :]

    # 4. Filmic highlight roll-off above 0.78 (prevents pink/cyan clipped highlights)
    over = np.maximum(0.0, x - 0.78)
    x = np.where(x > 0.78, 0.78 + over / (1.0 + 2.4 * over), x)
    x = np.clip(x, 0.0, 1.0)

    # 5. Gentle midtone lift for deep dark footage
    if params.shadow_lift > 0.0:
        x = x + params.shadow_lift * x * (1.0 - x) * (1.0 - 0.5 * x)
        x = np.clip(x, 0.0, 1.0)

    # 6. Luma-preserving S-curve contrast (preserves natural color ratios)
    if params.contrast_amount > 0.0:
        luma = 0.2126 * x[:, 0] + 0.7152 * x[:, 1] + 0.0722 * x[:, 2]
        # Smooth cubic S-curve around 0.48
        pivot = 0.48
        k = 1.0 + 1.15 * params.contrast_amount
        s_luma = np.where(
            luma < pivot,
            pivot * ((luma / pivot) ** k),
            1.0 - (1.0 - pivot) * (((1.0 - luma) / (1.0 - pivot)) ** k),
        )
        ratio = s_luma / np.maximum(luma, 1e-4)
        # Dampen extreme dark ratio boost to keep noise low
        ratio = np.where(luma < 0.04, 1.0 + (ratio - 1.0) * (luma / 0.04), ratio)
        x = np.clip(x * ratio[:, None], 0.0, 1.0)

    # 7. Vibrance (boosts muted colors more than already vivid colors, gentle on skin/coral highlights)
    if params.vibrance_amount > 0.0:
        luma = 0.2126 * x[:, 0] + 0.7152 * x[:, 1] + 0.0722 * x[:, 2]
        max_c = np.max(x, axis=1)
        min_c = np.min(x, axis=1)
        sat = (max_c - min_c) / np.maximum(max_c, 1e-4)
        # Less boost where already saturated or near-white/black
        luma_gate = _smoothstep(0.03, 0.14, luma) * (1.0 - 0.65 * _smoothstep(0.75, 0.96, luma))
        sat_boost = 1.0 + params.vibrance_amount * (1.0 - sat) * luma_gate
        x = np.clip(luma[:, None] + (x - luma[:, None]) * sat_boost[:, None], 0.0, 1.0)

    # 8. Blend with original according to strength
    out = (1.0 - params.strength) * orig + params.strength * x
    return np.clip(out, 0.0, 1.0)


def generate_cube_lut_table(params: ResolvedTransformParams, size: int = LUT_SIZE) -> np.ndarray:
    """Generate a (size^3, 3) float32 3D LUT in standard .cube R-fastest order."""
    axis = np.linspace(0.0, 1.0, size, dtype=np.float32)
    # In .cube format: R varies fastest, then G, then B (outer loop B, middle G, inner R)
    b, g, r = np.meshgrid(axis, axis, axis, indexing="ij")
    grid = np.stack([r.ravel(), g.ravel(), b.ravel()], axis=1)
    return evaluate_transform(grid, params)


def write_cube_lut(
    output_path: str | Path,
    params: ResolvedTransformParams,
    title: str = "MergulhoAI_Underwater",
    size: int = LUT_SIZE,
) -> Path:
    """Write a 3D .cube LUT compatible with DaVinci Resolve."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    table = generate_cube_lut_table(params, size=size)

    safe_title = "".join(ch if ch.isalnum() or ch in ("_", "-", " ") else "_" for ch in title).strip() or "MergulhoAI"
    lines = [
        f'TITLE "{safe_title}"',
        f"LUT_3D_SIZE {size}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
        "",
    ]
    body = "\n".join(f"{row[0]:.6f} {row[1]:.6f} {row[2]:.6f}" for row in table)
    path.write_text("\n".join(lines) + body + "\n", encoding="utf-8")
    return path


def apply_lut_to_image(image: np.ndarray, lut_table: np.ndarray, size: int = LUT_SIZE) -> np.ndarray:
    """Apply a (size^3, 3) .cube LUT table to an RGB uint8 image using trilinear interpolation."""
    img = np.asarray(image)
    h, w, c = img.shape
    rgb = img[:, :, :3].astype(np.float32) / 255.0
    rgb = np.clip(rgb, 0.0, 1.0)

    scale = float(size - 1)
    coords = rgb.reshape(-1, 3) * scale
    r = coords[:, 0]
    g = coords[:, 1]
    b = coords[:, 2]

    r0 = np.clip(np.floor(r).astype(np.int32), 0, size - 2)
    g0 = np.clip(np.floor(g).astype(np.int32), 0, size - 2)
    b0 = np.clip(np.floor(b).astype(np.int32), 0, size - 2)

    dr = (r - r0)[:, None]
    dg = (g - g0)[:, None]
    db = (b - b0)[:, None]

    s2 = size * size

    def idx(ri: np.ndarray, gi: np.ndarray, bi: np.ndarray) -> np.ndarray:
        return bi * s2 + gi * size + ri

    c000 = lut_table[idx(r0, g0, b0)]
    c100 = lut_table[idx(r0 + 1, g0, b0)]
    c010 = lut_table[idx(r0, g0 + 1, b0)]
    c110 = lut_table[idx(r0 + 1, g0 + 1, b0)]
    c001 = lut_table[idx(r0, g0, b0 + 1)]
    c101 = lut_table[idx(r0 + 1, g0, b0 + 1)]
    c011 = lut_table[idx(r0, g0 + 1, b0 + 1)]
    c111 = lut_table[idx(r0 + 1, g0 + 1, b0 + 1)]

    c00 = c000 * (1.0 - dr) + c100 * dr
    c10 = c010 * (1.0 - dr) + c110 * dr
    c01 = c001 * (1.0 - dr) + c101 * dr
    c11 = c011 * (1.0 - dr) + c111 * dr

    c0 = c00 * (1.0 - dg) + c10 * dg
    c1 = c01 * (1.0 - dg) + c11 * dg

    out = c0 * (1.0 - db) + c1 * db
    out_u8 = np.clip(np.round(out * 255.0), 0, 255).astype(np.uint8).reshape(h, w, 3)
    if c == 4:
        return np.concatenate([out_u8, img[:, :, 3:4]], axis=2)
    return out_u8


def preview_grade_image(
    image: np.ndarray,
    stats: ClipColorStats,
    settings: GradeSettings,
    sample_frames: Iterable[np.ndarray] | None = None,
) -> tuple[np.ndarray, ResolvedTransformParams, np.ndarray]:
    """Compute LUT and apply it via trilinear interpolation so preview matches Resolve 1:1."""
    frames = sample_frames if sample_frames is not None else [image]
    params = resolve_transform_params(stats, settings, frames=frames)
    lut_table = generate_cube_lut_table(params, size=LUT_SIZE)
    graded = apply_lut_to_image(image, lut_table, size=LUT_SIZE)
    return graded, params, lut_table
