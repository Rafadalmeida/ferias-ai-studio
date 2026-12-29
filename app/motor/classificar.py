"""
Férias AI — classificação de cada janela de um clip em "subaquatico", "superficie" ou "terra".

A classe vem do que a imagem mostra (não da atividade): snorkeling com a câmara debaixo de água
é "subaquatico"; câmara fora de água com água em cena (praia, barco, piscina) é "superficie".
O áudio só confirma: debaixo de água o som é abafado (quase sem energia acima de 4 kHz).
"""
from __future__ import annotations

import numpy as np

from mergulho_ai.color_engine import analyze_frames

# ══ LIMIARES (calibrados com Menorca, 15-12-2026: 59 janelas, subaquático vs resto 96,6%) ══════
# Subaquático: muitos píxeis "frios" (G ou B > 1,18 × R) E falta de vermelho (red_deficit) ou
# a parte de cima também fria. O som e o "céu" NÃO entram: em Menorca o vento em terra também
# corta os agudos e a água clara vista por dentro parece céu.
LIM_FRIO = 0.22          # cool_frac mínimo para subaquático
LIM_RED_DEFICIT = 1.05   # max(G,B)/R mediano
LIM_TOPO_FRIO = 0.80     # fração fria no terço superior (alternativa ao red_deficit)
LIM_AGUDOS = 0.04        # (só informativo no relatório)
LIM_AGUA_SUP = 0.20      # fração de água a partir da qual um plano fora de água é "superfície"
LIM_LINHA = 0.50         # força da linha de água (praia/horizonte) para "superfície"
CEU_SAT_MAX = 0.60       # céu: saturação baixa/média...
CEU_LUZ_MIN = 0.45       # ...e claro
# ══════════════════════════════════════════════════════════════════════════════════════════════

CLASSES = ("subaquatico", "superficie", "terra")


def _f01(frame: np.ndarray) -> np.ndarray:
    a = np.asarray(frame)[..., :3]
    return a.astype(np.float32) / 255.0 if a.dtype == np.uint8 else np.clip(a.astype(np.float32), 0, 1)


def _mascara_agua(f: np.ndarray) -> np.ndarray:
    R, G, B = f[..., 0], f[..., 1], f[..., 2]
    gb = np.maximum(G, B)
    return (R < 0.6 * gb) & (gb > 0.12)


def mascara_ceu(frame: np.ndarray) -> np.ndarray:
    """Píxeis de céu (só no terço superior): azulados, claros e pouco saturados."""
    f = _f01(frame)
    R, G, B = f[..., 0], f[..., 1], f[..., 2]
    mx, mn = f.max(axis=2), f.min(axis=2)
    sat = (mx - mn) / np.maximum(mx, 1e-4)
    luz = 0.2126 * R + 0.7152 * G + 0.0722 * B
    m = (B > R) & (B > 0.45) & (sat < CEU_SAT_MAX) & (luz > CEU_LUZ_MIN)
    m[f.shape[0] // 3:] = False
    return m


def sinais_imagem(frame: np.ndarray) -> dict:
    f = _f01(frame)
    h = f.shape[0]
    ceu = float(mascara_ceu(f)[: max(1, h // 3)].mean())
    agua_m = _mascara_agua(f)
    agua = float(agua_m.mean())
    faixas = np.array_split(agua_m, 12, axis=0)
    fr = np.array([x.mean() for x in faixas])
    linha = float(np.max(np.abs(np.diff(fr)))) if len(fr) > 1 else 0.0
    return {"ceu": ceu, "agua": agua, "linha_agua": linha}


def abafado(audio: np.ndarray | None, sr: int) -> float | None:
    """Energia acima de 4 kHz sobre a energia total (None sem áudio utilizável)."""
    if audio is None or len(audio) < sr // 4 or sr <= 8000:
        return None
    x = np.asarray(audio, dtype=np.float64)
    if not np.isfinite(x).all() or np.max(np.abs(x)) < 1e-6:
        return None
    n = 1 << int(np.log2(min(len(x), sr)))
    nseg = len(x) // n
    spec = np.zeros(n // 2 + 1)
    jan = np.hanning(n)
    for k in range(nseg):
        spec += np.abs(np.fft.rfft(x[k * n:(k + 1) * n] * jan)) ** 2
    freqs = np.fft.rfftfreq(n, 1 / sr)
    tot = spec[freqs > 60].sum()
    return float(spec[freqs > 4000].sum() / tot) if tot > 0 else None


def _topo_frio(frames: list[np.ndarray]) -> float:
    v = []
    for fr in frames:
        f = _f01(fr)
        t = f[: max(1, f.shape[0] // 3)]
        frio = np.maximum(t[..., 1], t[..., 2]) > t[..., 0] * 1.18
        ciano = t[..., 1] >= 0.9 * t[..., 2]          # superfície vista por baixo é ciano/verde; céu é azul
        v.append(float((frio & ciano).mean()))
    return float(np.mean(v)) if v else 0.0


def classificar_janela(frames: list[np.ndarray], audio: np.ndarray | None, sr: int) -> tuple[str, str]:
    if not frames:
        return "terra", "sem imagem"
    sin = [sinais_imagem(f) for f in frames]
    agua = float(np.mean([s["agua"] for s in sin]))
    ceu = float(np.mean([s["ceu"] for s in sin]))
    linha = float(np.mean([s["linha_agua"] for s in sin]))
    stats = analyze_frames(frames)
    ag = abafado(audio, sr)
    som = "sem som" if ag is None else ("som abafado" if ag < LIM_AGUDOS else "som de ar livre")
    topo = _topo_frio(frames)
    razao = f"frio {stats.cool_frac:.0%}, falta de vermelho {stats.red_deficit:.2f}, topo frio {topo:.0%}, {som}"
    if stats.cool_frac >= LIM_FRIO and (stats.red_deficit >= LIM_RED_DEFICIT or topo >= LIM_TOPO_FRIO):
        return "subaquatico", razao
    razao += f", água {agua:.0%}"
    if agua > LIM_AGUA_SUP or linha > LIM_LINHA:
        return "superficie", razao + (f", linha de água {linha:.2f}" if linha > LIM_LINHA else "")
    return "terra", razao


def suavizar(classes: list[str], dur_janela_s: float, min_s: float = 3.0) -> list[str]:
    """Corridas mais curtas do que min_s herdam a classe da corrida vizinha mais longa."""
    out = list(classes)
    if len(out) < 2:
        return out
    minimo = max(1, int(np.ceil(min_s / max(dur_janela_s, 1e-6))))
    while True:
        corr, i = [], 0
        while i < len(out):
            j = i
            while j < len(out) and out[j] == out[i]:
                j += 1
            corr.append([i, j])
            i = j
        curtas = [k for k, (a, b) in enumerate(corr) if b - a < minimo and len(corr) > 1]
        if not curtas:
            return out
        k = min(curtas, key=lambda k: corr[k][1] - corr[k][0])
        viz = [v for v in (k - 1, k + 1) if 0 <= v < len(corr)]
        v = max(viz, key=lambda v: corr[v][1] - corr[v][0])
        a, b = corr[k]
        out[a:b] = [out[corr[v][0]]] * (b - a)
