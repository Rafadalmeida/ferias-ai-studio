"""
Férias AI — momentos de "som forte" (vozes, risos, música ao vivo… e também rajadas de vento):
o som natural sobe claramente acima do fundo do clip. Serve para baixar a música por baixo.

Porque não "fala": a calibração com Menorca (15-12-2026) mostrou que nenhum detetor de fala
(o nosso, o webrtcvad e o Silero VAD) separa vozes do vento e da água no som das GoPro.
"""
from __future__ import annotations

import numpy as np
from scipy import ndimage, signal

SOM_ACIMA_FUNDO_DB = 8.0     # energia (80 Hz–8 kHz) acima do percentil 30 do clip
SOM_ATAQUE_S = 0.2
SOM_RELAX_S = 1.0
_FRAME_S = 0.02


def detetar_som_forte(audio: np.ndarray | None, sr: int, sps: int, n: int) -> np.ndarray:
    vazio = np.zeros(n, bool)
    if audio is None or n <= 0 or sr < 8000:
        return vazio
    x = np.asarray(audio, dtype=np.float64)
    if len(x) < sr // 2 or not np.isfinite(x).all() or np.max(np.abs(x)) < 1e-6:
        return vazio
    sos = signal.butter(2, [80, min(8000, sr / 2 - 100)], "bandpass", fs=sr, output="sos")
    xb = signal.sosfilt(sos, x)
    hop = int(sr * _FRAME_S)
    nf = len(xb) // hop
    if nf < 10:
        return vazio
    e_db = 10 * np.log10((xb[: nf * hop].reshape(nf, hop) ** 2).mean(axis=1) + 1e-12)
    e_db = ndimage.uniform_filter1d(e_db, 5)                      # 100 ms
    ativo = e_db > np.percentile(e_db, 30) + SOM_ACIMA_FUNDO_DB
    fps = 1 / _FRAME_S
    na = max(1, int(SOM_ATAQUE_S * fps))
    on = ndimage.uniform_filter1d(ativo.astype(float), na, origin=(na - 1) // 2) > 0.5
    nr = max(1, int(SOM_RELAX_S * fps))
    on = ndimage.maximum_filter1d(on.astype(np.uint8), nr, origin=-(nr // 2)).astype(bool)
    t = (np.arange(n) + 0.5) / sps
    r = on[np.clip((t / _FRAME_S).astype(int), 0, nf - 1)]
    r[t > nf * _FRAME_S] = False
    return r
