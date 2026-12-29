"""
Férias AI — correção de cor neutra para planos de terra e de superfície (fora de água):
equilíbrio de brancos "grey world" robusto (sem céu nem realces), exposição, S-curve leve e vibrance.
Sem compensação de vermelho (isso é só para debaixo de água).
"""
from __future__ import annotations

import numpy as np

from classificar import mascara_ceu

LUZ_ALVO_TERRA = 0.45
GANHO_MIN, GANHO_MAX = 0.80, 1.25
CONTRASTE_TERRA = 0.15
VIBRANCE_TERRA = 0.15
_LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)


def params_terra(frames: list[np.ndarray]) -> dict:
    px = []
    for fr in frames:
        f = np.asarray(fr)[..., :3]
        f = f.astype(np.float32) / 255.0 if f.dtype == np.uint8 else np.clip(f.astype(np.float32), 0, 1)
        m = ~mascara_ceu(f) & (f.max(axis=2) <= 0.92)
        px.append(f[m] if m.sum() > 100 else f.reshape(-1, 3))
    if not px:
        return {"ganhos": (1.0, 1.0, 1.0), "exposicao": 1.0, "contraste": CONTRASTE_TERRA,
                "vibrance": VIBRANCE_TERRA}
    p = np.concatenate(px)
    y = p @ _LUMA
    lo, hi = np.percentile(y, [5, 95])
    sel = p[(y >= lo) & (y <= hi)]
    if len(sel) < 50:
        sel = p
    med = sel.mean(axis=0)
    g = float(med[1])
    ganhos = tuple(float(np.clip(g / max(v, 1e-4), GANHO_MIN, GANHO_MAX)) for v in med)
    ganhos = (ganhos[0], 1.0, ganhos[2])
    y2 = (p * np.array(ganhos, np.float32)) @ _LUMA
    mediana = float(np.median(y2))
    exposicao = float(np.clip(LUZ_ALVO_TERRA / max(mediana, 1e-3), 0.5, 2.0))
    return {"ganhos": ganhos, "exposicao": exposicao, "contraste": CONTRASTE_TERRA, "vibrance": VIBRANCE_TERRA}


def media_params_terra(lista: list[dict], pesos: list[float]) -> dict:
    w = np.array(pesos, np.float64) / float(np.sum(pesos))
    return {
        "ganhos": tuple(float(v) for v in np.sum([np.array(p["ganhos"]) * k for p, k in zip(lista, w)], axis=0)),
        "exposicao": float(sum(p["exposicao"] * k for p, k in zip(lista, w))),
        "contraste": float(sum(p["contraste"] * k for p, k in zip(lista, w))),
        "vibrance": float(sum(p["vibrance"] * k for p, k in zip(lista, w))),
    }


def aplicar_terra(rgb: np.ndarray, p: dict) -> np.ndarray:
    x = np.clip(rgb * np.array(p["ganhos"], np.float32) * p["exposicao"], 0.0, 1.0)
    c = p["contraste"]
    x = x - c * np.sin(2 * np.pi * x) / (2 * np.pi)               # S-curve: 0 e 1 fixos
    y = (x @ _LUMA)[..., None]
    mx, mn = x.max(axis=-1, keepdims=True), x.min(axis=-1, keepdims=True)
    sat = (mx - mn) / np.maximum(mx, 1e-4)
    x = y + (x - y) * (1 + p["vibrance"] * (1 - sat))
    return np.clip(x, 0.0, 1.0).astype(np.float32)


def tabela_terra(p: dict, size: int) -> np.ndarray:
    """Cubo (size^3, 3) no formato .cube (R mais rápido), como generate_cube_lut_table."""
    ax = np.linspace(0.0, 1.0, size, dtype=np.float32)
    b, g, r = np.meshgrid(ax, ax, ax, indexing="ij")
    grid = np.stack([r.ravel(), g.ravel(), b.ravel()], axis=1)
    return aplicar_terra(grid, p)
