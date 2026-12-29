"""
Férias AI — Montagem automática de vídeos de férias (cópia adaptada do montar_timeline.py do
Mergulho AI Studio): lê os clips, tira as partes mortas e gera uma
timeline FCPXML para importar no DaVinci Resolve (File → Import → Timeline).

Entrada : pasta com os clips originais (MP4/MOV da GoPro). Se houver ficheiros .LRV (proxies da
          GoPro) com o mesmo número, a análise usa-os — é muito mais rápida.
Saída   : <saida>\\<nome>_filme.fcpxml                  -> importar no Resolve
          <saida>\\<nome>_filme_sem_dissolves.fcpxml     -> alternativa sem transições
          "4 - Montagem"\\<nome>_cor_Colar.txt                  -> colar na Console Lua (cor + luz)
          "4 - Montagem"\\<nome>_capitulos.txt                  -> capítulos do YouTube (provisórios)
          "4 - Montagem"\\<nome>_cenas.txt                      -> usado pelo Tratar_Som (troca de música)
          "4 - Montagem"\\<nome>_resumo.fcpxml (+ _resumo_musica.wav) -> vídeo curto de 2–3 min na batida
          "4 - Montagem"\\<nome>_relatorio.txt  e  <nome>_resultado.json (para o Férias AI Studio)
          LUTs em C:\\ProgramData\\Blackmagic Design\\DaVinci Resolve\\Support\\LUT\\FeriasAI\\

Uso:  python montar_ferias.py [pasta_dos_clips] [--saida=pasta]   (sem pasta: abre janela para escolher)
"""

from __future__ import annotations

import os
import re
import struct
import subprocess
import sys
import time
import traceback
from collections import Counter
from dataclasses import dataclass, field, fields
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import quoteattr

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ══ AJUSTES ══════════════════════════════════════════════════════════════════
# Análise
AMOSTRAS_POR_SEGUNDO   = 10     # frames analisados por segundo (movimento precisa de >= 8)
LIMIAR_ESCURO          = 0.07   # luminosidade média abaixo disto = escuro
VAZIO_PERCENTIL        = 12     # nitidez/contraste abaixo deste percentil do mergulho = vazio/turvo
ABANAO_LIMIAR          = 0.25   # trepidação (larguras de imagem/s, já sem o movimento suave) = abanão
VIRAGEM_LIMIAR         = 0.90   # pan mais rápido do que isto (larguras/s) = virar a câmara à pressa
ABANAO_MAX_PERCENTIL   = 85     # nunca marca como abanão mais do que ~15% do mergulho (proteção)
USAR_GIROSCOPIO        = True   # confirma abanões com o giroscópio da GoPro (se existir)
GIRO_PERCENTIL         = 60     # abanão só conta se o giroscópio estiver acima deste percentil do mergulho
# Cortes
MIN_MORTO_BORDA_S      = 2      # no início/fim de cada clip corta partes más a partir de X s
MIN_MORTO_MEIO_S       = 8      # a meio do clip só corta partes más com pelo menos X s
MARGEM_S               = 0.5    # folga de cada lado de um corte a meio (corte conservador)
MIN_TRECHO_S           = 3      # trechos bons mais curtos do que isto também saem
MAX_CORTE_CLIP         = 0.50   # nunca corta mais de 50% de um clip (escuro e bordas não contam)
DISSOLVE_S             = 0.5    # dissolve nos "saltos" dentro do mesmo clip (0 = sem dissolves)
CORTAR_SUPERFICIE      = False  # True = tira clips inteiros de superfície/barco
# Cor, luz e contraste
GERAR_LUTS             = True   # False = só monta a timeline, sem cor
SUAVIZAR_COR           = 0.5    # 0 = cada trecho isolado; 1 = muito igual aos vizinhos
CORRIGIR_LUZ           = True   # exposição/contraste/saturação por trecho
LUZ_ALVO               = 0.42   # luminosidade média desejada (0..1)
CONTRASTE_ALVO         = 0.80   # amplitude desejada entre sombras e altas luzes (0..1)
SATURACAO_ALVO         = 0.30
AGUA_CIANO_PARA_AZUL   = 0.5    # 0..1: puxa a água ciano/esverdeada para azul (curva de matiz)
AGUA_CIANO_PARA_AZUL_SUPERFICIE = 0.0   # idem nos planos de superfície (desligado por omissão)
# Resumo curto (vídeo de 2–3 min com cortes na batida da música)
FAZER_RESUMO           = True
RESUMO_S               = 240    # duração alvo do resumo (s)
RESUMO_PLANO_S         = 5.0    # duração típica de cada plano (ajustada à batida)
RESUMO_MUSICA          = ""     # "" = escolhe sozinho na pasta de música; ou nome de um ficheiro
# Destaques e capítulos
N_DESTAQUES_MAX        = 15
DESTAQUES_DISTANCIA_S  = 60
# Férias
BLOCO_INTERVALO_MIN    = 20     # intervalo (min) que abre um novo sub-bloco dentro do mesmo dia
JANELA_CLASSE_S        = 10     # classificação subaquático/superfície/terra por janelas de X s
ABANAO_TERRA_X         = 1.5    # em terra/superfície o limiar de abanão é X vezes maior (pessoas a andar e a falar)
REPETIDO_LIMIAR        = 0.12   # distância de histograma abaixo disto = plano repetido
DURACAO_FILME_MIN      = 30     # duração alvo do filme completo (min); 0 = sem limite
PARTIR_ACIMA_S         = 30     # para a seleção, trechos mais longos são partidos em pedaços...
PEDACO_S               = 20     # ...de cerca de X s (nos pontos de menor interesse)
# ═════════════════════════════════════════════════════════════════════════════

AQUI = Path(__file__).resolve().parent
sys.path.insert(0, str(AQUI))
SAIDA_PADRAO = AQUI.parent / "4 - Montagem"
MODELO_DRX = AQUI.parent / "1 - Cor" / "MergulhoAI_modelo.drx"
MUSICA_DIR = AQUI.parent / "2 - Som" / "musica"
LUT_DIR = Path(os.environ.get("MERGULHO_LUT_DIR",
               r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\LUT\FeriasAI"))
EXT_VIDEO = (".mp4", ".mov", ".m4v", ".mkv", ".mxf", ".avi")
W, H = 320, 180          # análise geral
WM, HM = 160, 90         # análise de movimento
FX_DISSOLVE_UID = "FxPlug:4731E73A-8DAC-4113-9A30-AE85B1761265"   # Cross Dissolve (Final Cut)

_log_lines: list[str] = []


def log(msg: str = "") -> None:
    print(msg, flush=True)
    _log_lines.append(msg)


try:
    import numpy as np
    from scipy import ndimage
    import imageio_ffmpeg
except Exception as e:
    log(f"ERRO: falta uma biblioteca ({e}).  Instala com:  python -m pip install numpy scipy pillow imageio-ffmpeg")
    sys.exit(1)

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


# ── Utilitários ─────────────────────────────────────────────────────────────
def tc(seg: float) -> str:
    s = int(seg)
    h, m, s = s // 3600, (s // 60) % 60, s % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fps_racional(fps: float) -> Fraction:
    for base in (24, 30, 48, 60, 120, 240):
        if abs(fps - base * 1000 / 1001) < 0.01:
            return Fraction(base * 1000, 1001)
    return Fraction(round(fps), 1)


def t_fcp(frames: int, fps: Fraction) -> str:
    """Nº de frames -> tempo FCPXML (N*1001/30000s como o Final Cut exporta)."""
    if not frames:
        return "0s"
    if fps.denominator == 1001:
        return f"{frames * 1001}/{fps.numerator}s"
    return f"{frames * 100}/{int(fps) * 100}s"


def chave_gopro(p: Path):
    m = re.match(r"^G[HXOP]?(\d{2})(\d{4})$", p.stem.upper())
    if m:
        return (int(m.group(2)), int(m.group(1)))
    m = re.match(r"^GOPR(\d{4})$", p.stem.upper())
    return (int(m.group(1)), 0) if m else None


def data_iso(s: str):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def inicio_do_clip(criado: str, criado_local: str, path: Path, gopro: bool) -> datetime:
    """Hora local (sem fuso) em que o clip começou.
    - telemóvel Apple: com.apple.quicktime.creationdate traz a hora local com o fuso -> usa essa;
    - GoPro: o creation_time é a hora local da câmara (apesar do "Z") -> usa tal como está;
    - outras câmaras/telemóveis: o creation_time é UTC -> converte para a hora local deste computador;
    - sem data válida: data de modificação do ficheiro."""
    if criado_local:
        for f in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"):
            try:
                return datetime.strptime(criado_local, f).replace(tzinfo=None)
            except ValueError:
                pass
    t = data_iso(criado) if criado else None
    if t is not None:
        if gopro or t.tzinfo is None:
            return t.replace(tzinfo=None)
        return t.astimezone().replace(tzinfo=None)
    return datetime.fromtimestamp(path.stat().st_mtime)


def dia_do_clip(criado: str, path: Path) -> str:
    return inicio_do_clip(criado, "", path, True).strftime("%Y-%m-%d")


@dataclass
class Trecho:
    a: float
    b: float
    lut: str | None = None
    cdl: tuple | None = None        # (slope, offset, power, sat)
    params: object = None
    info: str = ""
    luz: str = ""
    classe: str = "terra"
    razao: str = ""


@dataclass
class Clip:
    path: Path
    analise: Path
    fps: float
    fpsr: Fraction
    largura: int
    altura: int
    dur: float
    tc_ini: int
    audio_rate: int
    audio_canais: int
    criado: str
    idx_gpmd: int | None
    feats: np.ndarray | None = None
    giro: np.ndarray | None = None      # trepidação do giroscópio por amostra
    trechos: list[Trecho] = field(default_factory=list)
    cortes: list[tuple] = field(default_factory=list)
    superficie: bool = False
    grupo: int = 0
    score: np.ndarray | None = None
    vertical: bool = False
    dia: str = ""
    bloco: int = 0
    excluido: str = ""
    mini: list = field(default_factory=list)          # 1 frame pequeno por segundo (para classificar)
    classes: list[str] = field(default_factory=list)  # classe por janela de JANELA_CLASSE_S
    razoes: list[str] = field(default_factory=list)
    audio16: np.ndarray | None = None                  # áudio mono 16 kHz (temporário)
    som_forte: np.ndarray | None = None                # som natural bem acima do fundo, por amostra de análise
    hist: np.ndarray | None = None                     # histograma RGB (48 bins) por segundo, para repetidos
    inicio: datetime | None = None                     # hora local de início


def sondar(path: Path) -> dict:
    r = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    txt = r.stderr
    d = {}
    m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", txt)
    d["dur"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0.0
    mv = re.search(r"Stream #.*?Video:.*", txt)
    if mv:
        linha = mv.group(0)
        ms = re.search(r",\s*(\d{2,5})x(\d{2,5})", linha)
        d["w"], d["h"] = (int(ms.group(1)), int(ms.group(2))) if ms else (1920, 1080)
        mf = re.search(r"([\d.]+)\s*fps", linha) or re.search(r"([\d.]+)\s*tbr", linha)
        d["fps"] = float(mf.group(1)) if mf else 30.0
    else:
        d["w"] = None
    ma = re.search(r"Stream #.*?Audio:.*?(\d+)\s*Hz,\s*(mono|stereo|[\d.]+\s*channels|5\.1|7\.1)", txt)
    if ma:
        canais = {"mono": 1, "stereo": 2, "5.1": 6, "7.1": 8}.get(ma.group(2))
        if canais is None:
            canais = int(float(re.match(r"[\d.]+", ma.group(2)).group(0)))
        d["arate"], d["achan"] = int(ma.group(1)), canais
    else:
        d["arate"], d["achan"] = 0, 0
    mt = re.search(r"timecode\s*:\s*(\d+):(\d+):(\d+)[:;.](\d+)", txt)
    d["tc"] = tuple(int(x) for x in mt.groups()) if mt else None
    mr = re.search(r"rotation of (-?[\d.]+) degrees", txt) or re.search(r"\brotate\s*:\s*(-?\d+)", txt)
    d["rot"] = int(round(float(mr.group(1)))) % 360 if mr else 0
    mc = re.search(r"creation_time\s*:\s*(\S+)", txt)
    d["criado"] = mc.group(1) if mc else ""
    ml = re.search(r"com\.apple\.quicktime\.creationdate\s*:\s*(\S+)", txt)
    d["criado_local"] = ml.group(1) if ml else ""
    mg = re.search(r"Stream #\d+:(\d+)[^\n]*Data:[^\n]*gpmd", txt)
    d["gpmd"] = int(mg.group(1)) if mg else None
    return d


def listar_clips(pasta: Path) -> list[Clip]:
    ficheiros = [p for p in pasta.iterdir() if p.is_file() and p.suffix.lower() in EXT_VIDEO]
    lrvs = {p.stem.upper(): p for p in pasta.iterdir() if p.is_file() and p.suffix.lower() == ".lrv"}
    clips = []
    for p in ficheiros:
        d = sondar(p)
        if not d.get("w") or d["dur"] < 1:
            log(f"  aviso: {p.name} ignorado (sem vídeo legível)")
            continue
        fpsr = fps_racional(d["fps"])
        fps_nom = round(float(fpsr))
        tc_ini = 0
        if d["tc"]:
            hh, mm, ss, ff = d["tc"]
            tc_ini = ((hh * 60 + mm) * 60 + ss) * fps_nom + ff
        stem = p.stem.upper()
        lrv = lrvs.get("GL" + stem[2:]) if stem.startswith("G") else None
        rot = d.get("rot", 0)
        vertical = (d["h"] > d["w"]) != (rot in (90, 270))
        c = Clip(p, lrv or p, float(fpsr), fpsr, d["w"], d["h"], d["dur"], tc_ini,
                 d["arate"], d["achan"], d["criado"], d["gpmd"])
        c.vertical = vertical
        gopro = d["gpmd"] is not None or chave_gopro(p) is not None
        c.inicio = inicio_do_clip(c.criado, d.get("criado_local", ""), p, gopro)
        c.dia = c.inicio.strftime("%Y-%m-%d")
        clips.append(c)

    def chave(c):
        return (c.inicio, chave_gopro(c.path) or (10**9, 0), c.path.name.lower())

    clips.sort(key=chave)
    # sub-blocos: muda o dia ou intervalo > BLOCO_INTERVALO_MIN entre clips
    from datetime import timedelta
    b, fim_ant, dia_ant = 0, None, None
    for c in clips:
        t = chave(c)[0]
        if fim_ant is not None and (c.dia != dia_ant or (t - fim_ant).total_seconds() > BLOCO_INTERVALO_MIN * 60):
            b += 1
        c.bloco = c.grupo = b
        fim_ant, dia_ant = t + timedelta(seconds=c.dur), c.dia
    return clips


# ── Giroscópio da GoPro (telemetria GPMF) ───────────────────────────────────
def _klv(buf: bytes, ini: int, fim: int, out: list, pilha: tuple = ()):
    """Percorre KLV do GPMF; junta (pilha, chave, tipo, tamanho, repetições, dados)."""
    i = ini
    while i + 8 <= fim:
        chave = buf[i:i + 4]
        tipo, tam = buf[i + 4], buf[i + 5]
        rep = int.from_bytes(buf[i + 6:i + 8], "big")
        n = tam * rep
        d0 = i + 8
        if d0 + n > fim:
            break
        if tipo == 0:
            _klv(buf, d0, d0 + n, out, pilha + (chave,))
        else:
            out.append((pilha, chave, chr(tipo), tam, rep, buf[d0:d0 + n]))
        i = d0 + ((n + 3) & ~3)


def _valores(tipo: str, tam: int, rep: int, dados: bytes) -> np.ndarray:
    fmt = {"s": ">i2", "S": ">u2", "l": ">i4", "L": ">u4", "f": ">f4", "b": ">i1", "B": ">u1", "d": ">f8"}.get(tipo)
    if fmt is None:
        return np.zeros((0,))
    a = np.frombuffer(dados, dtype=fmt).astype(np.float64)
    por = tam // np.dtype(fmt).itemsize
    return a.reshape(rep, por) if por > 1 else a.reshape(rep, 1)


def ler_giroscopio(clip: Clip) -> tuple[np.ndarray, float] | None:
    """Devolve (velocidade angular Nx3 em rad/s, amostras por segundo) ou None."""
    if clip.idx_gpmd is None:
        return None
    r = subprocess.run([FFMPEG, "-v", "error", "-i", str(clip.path), "-map", f"0:{clip.idx_gpmd}",
                        "-c", "copy", "-f", "data", "-"], capture_output=True)
    buf = r.stdout
    if len(buf) < 16:
        return None
    itens: list = []
    _klv(buf, 0, len(buf), itens)
    blocos, escala = [], None
    for pilha, chave, tipo, tam, rep, dados in itens:
        if chave == b"SCAL":
            escala = _valores(tipo, tam, rep, dados).ravel()
        elif chave == b"GYRO":
            v = _valores(tipo, tam, rep, dados)
            if v.shape[1] >= 3:
                s = escala if escala is not None and len(escala) else np.array([1.0])
                s = s[:3] if len(s) >= 3 else np.repeat(s[:1], 3)
                blocos.append(v[:, :3] / np.where(s == 0, 1, s))
        elif chave == b"STRM":
            escala = None
    if not blocos:
        return None
    g = np.vstack(blocos)
    return g, len(g) / max(clip.dur, 1e-3)


def trepidacao_giro(clip: Clip, n_amostras: int) -> np.ndarray | None:
    try:
        r = ler_giroscopio(clip)
    except Exception:
        return None
    if r is None:
        return None
    g, sr = r
    if sr < 20 or len(g) < 40:
        return None
    lento = ndimage.uniform_filter1d(g, max(3, int(0.5 * sr)), axis=0)
    hf = np.linalg.norm(g - lento, axis=1)
    rms = np.sqrt(ndimage.uniform_filter1d(hf ** 2, max(3, int(1.0 * sr))))
    t_g = np.arange(len(rms)) / sr
    t_a = np.arange(n_amostras) / AMOSTRAS_POR_SEGUNDO
    return np.interp(t_a, t_g, rms)


# ── Análise de imagem ───────────────────────────────────────────────────────
def shift_subpixel(a: np.ndarray, b: np.ndarray):
    """Deslocação global entre frames (correlação de fase) com precisão subpixel e confiança."""
    fa, fb = np.fft.rfft2(a - a.mean()), np.fft.rfft2(b - b.mean())
    r = fa * np.conj(fb)
    r /= np.abs(r) + 1e-9
    c = np.fft.irfft2(r, s=a.shape)
    y, x = np.unravel_index(np.argmax(c), c.shape)
    pico = float(c[y, x])

    def sub(cm, cp, c0):
        den = cm - 2 * c0 + cp
        return 0.0 if abs(den) < 1e-12 else 0.5 * (cm - cp) / den

    hy, wx = a.shape
    dy = y + sub(c[(y - 1) % hy, x], c[(y + 1) % hy, x], pico)
    dx = x + sub(c[y, (x - 1) % wx], c[y, (x + 1) % wx], pico)
    if dy > hy / 2:
        dy -= hy
    if dx > wx / 2:
        dx -= wx
    return dx, dy, pico


def analisar(clip: Clip):
    """Métricas por amostra: Y, contraste, nitidez, cor, vx, vy (larg/s), confiança, azul."""
    cmd = [FFMPEG, "-v", "error", "-hwaccel", "auto", "-i", str(clip.analise), "-an", "-sn", "-dn",
           "-vf", f"fps={AMOSTRAS_POR_SEGUNDO},scale={W}:{H}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=W * H * 3 * 8)
    feats, prev = [], None
    clip.mini = []
    n_esp = max(int(clip.dur * AMOSTRAS_POR_SEGUNDO), 1)
    janela = np.outer(np.hanning(HM), np.hanning(WM))
    t_ult = time.time()
    while True:
        buf = p.stdout.read(W * H * 3)
        if len(buf) < W * H * 3:
            break
        f = np.frombuffer(buf, np.uint8).reshape(H, W, 3).astype(np.float32) / 255.0
        R, G, B = f[..., 0], f[..., 1], f[..., 2]
        Y = 0.2126 * R + 0.7152 * G + 0.0722 * B
        rg, yb = R - G, 0.5 * (R + G) - B
        cor = np.sqrt(rg.std() ** 2 + yb.std() ** 2) + 0.3 * np.sqrt(rg.mean() ** 2 + yb.mean() ** 2)
        nitidez = float(ndimage.laplace(Y).var())
        small = Y.reshape(HM, 2, WM, 2).mean(axis=(1, 3)) * janela
        if prev is not None:
            dx, dy, conf = shift_subpixel(prev, small)
            vx, vy = dx / WM * AMOSTRAS_POR_SEGUNDO, dy / WM * AMOSTRAS_POR_SEGUNDO
        else:
            vx, vy, conf = 0.0, 0.0, 1.0
        if len(feats) % AMOSTRAS_POR_SEGUNDO == 0:
            clip.mini.append((f[::2, ::2] * 255).astype(np.uint8))
        feats.append((float(Y.mean()), float(Y.std()), nitidez, float(cor), vx, vy, conf,
                      float(B.mean() - R.mean())))
        prev = small
        if time.time() - t_ult > 5:
            t_ult = time.time()
            log(f"      {min(100, 100 * len(feats) / n_esp):.0f}% ...")
    p.wait()
    clip.feats = np.array(feats, dtype=np.float64).reshape(-1, 8)


def classificar_clip(clip: Clip) -> None:
    """Classe por janela de JANELA_CLASSE_S (a partir dos frames guardados na análise e do áudio)."""
    from classificar import classificar_janela, suavizar
    sr = 16000
    clip.audio16 = None
    if clip.audio_canais:
        try:
            a = ler_audio_mono(clip.analise, sr=sr)
            clip.audio16 = a if len(a) > sr // 2 else None
        except Exception:
            clip.audio16 = None
    n = max(1, int(np.ceil(clip.dur / JANELA_CLASSE_S)))
    classes, razoes = [], []
    for k in range(n):
        fr = clip.mini[k * JANELA_CLASSE_S:(k + 1) * JANELA_CLASSE_S]
        fr = fr[:: max(1, len(fr) // 5)] if fr else clip.mini[-1:]
        au = None
        if clip.audio16 is not None:
            au = clip.audio16[int(k * JANELA_CLASSE_S * sr): int((k + 1) * JANELA_CLASSE_S * sr)]
        cl, rz = classificar_janela(fr, au, sr)
        classes.append(cl)
        razoes.append(rz)
    clip.classes = suavizar(classes, JANELA_CLASSE_S, 3.0)
    clip.razoes = razoes
    clip.hist = np.array([histograma_frame(f) for f in clip.mini], np.float32).reshape(-1, 48)
    clip.mini = []                                     # liberta memória (3 h de material = ~0,5 GB)


def histograma_frame(frame: np.ndarray) -> np.ndarray:
    px = np.asarray(frame).reshape(-1, 3).astype(np.int32) // 16
    h = np.concatenate([np.bincount(px[:, k], minlength=16) for k in range(3)]).astype(np.float32)
    return h / max(float(h.sum()), 1.0)


def classe_em(clip: Clip, t: float) -> str:
    if not clip.classes:
        return "terra"
    return clip.classes[min(len(clip.classes) - 1, max(0, int(t // JANELA_CLASSE_S)))]


def classe_do_trecho(clip: Clip, a: float, b: float) -> tuple[str, str]:
    """Classe maioritária (por tempo) no intervalo [a, b) e a razão da janela mais representativa."""
    if not clip.classes:
        return "terra", ""
    peso: Counter = Counter()
    melhor: dict = {}
    for k, cl in enumerate(clip.classes):
        ini, fim = k * JANELA_CLASSE_S, (k + 1) * JANELA_CLASSE_S
        sob = min(b, fim) - max(a, ini)
        if sob > 0:
            peso[cl] += sob
            if sob > melhor.get(cl, (0, ""))[0]:
                melhor[cl] = (sob, clip.razoes[k] if k < len(clip.razoes) else "")
    if not peso:
        cl = classe_em(clip, a)
        return cl, ""
    cl = peso.most_common(1)[0][0]
    return cl, melhor[cl][1]


def partir_por_classe(clip: Clip) -> None:
    """Parte os trechos nas mudanças de classe (para um plano que sai da água não levar a cor
    subaquática); pedaços mais curtos do que MIN_TRECHO_S juntam-se ao vizinho."""
    novos = []
    for tr in clip.trechos:
        if not clip.classes:
            tr.classe, tr.razao = "terra", ""
            novos.append(tr)
            continue
        pecas = []
        t = tr.a
        while t < tr.b - 1e-9:
            k = min(len(clip.classes) - 1, int(t // JANELA_CLASSE_S))
            fim = tr.b if k == len(clip.classes) - 1 else min(tr.b, (k + 1) * JANELA_CLASSE_S)
            cl = clip.classes[k]
            rz = clip.razoes[k] if k < len(clip.razoes) else ""
            if pecas and pecas[-1][2] == cl:
                pecas[-1][1] = fim
            else:
                pecas.append([t, fim, cl, rz])
            t = fim
        while len(pecas) > 1:
            i = min(range(len(pecas)), key=lambda j: pecas[j][1] - pecas[j][0])
            if pecas[i][1] - pecas[i][0] >= MIN_TRECHO_S:
                break
            v = i + 1 if i == 0 else i - 1 if i == len(pecas) - 1 else \
                (i - 1 if pecas[i - 1][1] - pecas[i - 1][0] >= pecas[i + 1][1] - pecas[i + 1][0] else i + 1)
            pecas[v][0], pecas[v][1] = min(pecas[v][0], pecas[i][0]), max(pecas[v][1], pecas[i][1])
            del pecas[i]
            j = 0
            while j < len(pecas) - 1:                     # junta vizinhos que ficaram com a mesma classe
                if pecas[j][2] == pecas[j + 1][2]:
                    pecas[j][1] = pecas[j + 1][1]
                    del pecas[j + 1]
                else:
                    j += 1
        for a, b, cl, rz in pecas:
            novos.append(Trecho(a, b, classe=cl, razao=rz))
    clip.trechos = novos


def movimento(F: np.ndarray):
    """Separa movimento suave (pan) de trepidação. Devolve (trepidação, velocidade do pan) em larg/s."""
    vx, vy, conf = F[:, 4].copy(), F[:, 5].copy(), F[:, 6]
    mau = conf < 0.06                                  # imagem sem textura: não confiar
    if mau.all():
        z = np.zeros(len(F))
        return z, z
    idx = np.arange(len(F))
    if mau.any():
        vx[mau] = np.interp(idx[mau], idx[~mau], vx[~mau])
        vy[mau] = np.interp(idx[mau], idx[~mau], vy[~mau])
    sps = AMOSTRAS_POR_SEGUNDO
    sx = ndimage.gaussian_filter1d(vx, 0.4 * sps)
    sy = ndimage.gaussian_filter1d(vy, 0.4 * sps)
    resid2 = (vx - sx) ** 2 + (vy - sy) ** 2
    trep = np.sqrt(np.maximum(ndimage.uniform_filter1d(resid2, sps), 0))
    pan = ndimage.uniform_filter1d(np.hypot(sx, sy), sps)
    return trep, pan


def segmentos(mask: np.ndarray, min_len: int, gap: int):
    seg, i, n = [], 0, len(mask)
    while i < n:
        if mask[i]:
            j = i
            while j < n and mask[j]:
                j += 1
            seg.append([i, j])
            i = j
        else:
            i += 1
    out = []
    for s in seg:
        if out and s[0] - out[-1][1] < gap:
            out[-1][1] = s[1]
        else:
            out.append(s)
    return [(a, b) for a, b in out if b - a >= min_len]


def rank(x):
    return np.argsort(np.argsort(x)) / max(len(x) - 1, 1)


def decidir_cortes(c: Clip, p_nit: float, p_con: float, p_giro: float | None, lim_abanao: float):
    """Preenche c.cortes [(ini, fim, motivo, obrigatorio)] e c.trechos."""
    F, sps = c.feats, AMOSTRAS_POR_SEGUNDO
    if F is None or len(F) < 2 * sps:
        c.trechos = [Trecho(0.0, c.dur)]
        return np.zeros(0, bool)
    Y, con, nit = F[:, 0], F[:, 1], F[:, 2]
    trep, pan = movimento(F)
    escuro = Y < LIMIAR_ESCURO
    vazio = (nit < p_nit) & (con < p_con)
    abanao = trep > lim_abanao
    if c.classes:
        terra = np.array([classe_em(c, i / sps) != "subaquatico" for i in range(len(F))])
        abanao &= ~terra | (trep > ABANAO_TERRA_X * lim_abanao)
    if c.giro is not None and p_giro is not None:
        abanao &= c.giro > p_giro                    # imagem diz abanão E o giroscópio confirma
    viragem = pan > VIRAGEM_LIMIAR
    morto = ndimage.median_filter((escuro | vazio | abanao | viragem).astype(np.uint8), 5).astype(bool)
    n = len(F)
    cand = []
    for a, b in segmentos(morto, int(min(MIN_MORTO_BORDA_S, MIN_MORTO_MEIO_S) * sps), int(2 * sps)):
        borda = a == 0 or b >= n
        dur = (b - a) / sps
        if not borda and dur < MIN_MORTO_MEIO_S:
            continue
        ta = 0.0 if a == 0 else a / sps + (0 if borda else MARGEM_S)
        tb = c.dur if b >= n else b / sps - (0 if borda else MARGEM_S)
        if tb - ta < 1:
            continue
        motivos = [m for m, k in (("escuro", escuro), ("vazio/turvo", vazio), ("abanão", abanao),
                                  ("viragem rápida", viragem)) if k[a:b].mean() > 0.3] or ["pouco interesse"]
        obrig = borda or escuro[a:b].mean() > 0.5
        sev = float((escuro[a:b] * 3 + vazio[a:b] * 2 + abanao[a:b] * 2 + viragem[a:b]).mean())
        cand.append((ta, tb, ", ".join(motivos), obrig, sev))
    # limite de segurança: cortes opcionais até MAX_CORTE_CLIP do clip, os mais graves primeiro
    total_opc, cortes = 0.0, [x for x in cand if x[3]]
    for x in sorted((x for x in cand if not x[3]), key=lambda x: -x[4]):
        if total_opc + (x[1] - x[0]) <= MAX_CORTE_CLIP * c.dur:
            cortes.append(x)
            total_opc += x[1] - x[0]
    cortes.sort()
    manter, cur = [], 0.0
    for ta, tb, *_ in cortes:
        if ta - cur >= MIN_TRECHO_S:
            manter.append(Trecho(cur, ta))
        cur = max(cur, tb)
    if c.dur - cur >= MIN_TRECHO_S:
        manter.append(Trecho(cur, c.dur))
    c.cortes = [(a, b, m) for a, b, m, *_ in cortes]
    c.trechos = manter
    return morto


def _histograma(c: Clip, a: float, b: float) -> np.ndarray | None:
    if c.hist is None or not len(c.hist):
        return None
    h = c.hist[int(a): max(int(a) + 1, int(b))]
    if not len(h):
        return None
    h = h.sum(axis=0).astype(np.float64)
    return h / max(h.sum(), 1e-12)


def _media_score(c: Clip, tr: Trecho) -> float:
    if c.score is None or not len(c.score):
        return 0.0
    sps = AMOSTRAS_POR_SEGUNDO
    seg = c.score[int(tr.a * sps): max(int(tr.a * sps) + 1, int(tr.b * sps))]
    return float(seg.mean()) if len(seg) else 0.0


def marcar_repetidos(clips: list[Clip]) -> int:
    """Trechos seguidos do mesmo bloco muito parecidos (histograma RGB) e de duração semelhante:
    fica o de maior interesse; o outro sai com o motivo "repetido"."""
    seq = [(c, tr) for c in clips for tr in c.trechos]
    removidos = set()
    for (c1, t1), (c2, t2) in zip(seq, seq[1:]):
        if c1.bloco != c2.bloco or id(t1) in removidos or id(t2) in removidos:
            continue
        d1, d2 = t1.b - t1.a, t2.b - t2.a
        if abs(d1 - d2) >= 0.5 * max(d1, d2):
            continue
        h1, h2 = _histograma(c1, t1.a, t1.b), _histograma(c2, t2.a, t2.b)
        if h1 is None or h2 is None:
            continue
        dist = float(np.sqrt(max(0.0, 1 - np.sum(np.sqrt(h1 * h2)))))   # Bhattacharyya
        if dist >= REPETIDO_LIMIAR:
            continue
        pior = (c1, t1) if _media_score(c1, t1) < _media_score(c2, t2) else (c2, t2)
        removidos.add(id(pior[1]))
    n = 0
    for c in clips:
        for tr in [t for t in c.trechos if id(t) in removidos]:
            c.trechos.remove(tr)
            c.cortes.append((tr.a, tr.b, "repetido"))
            n += 1
    return n


def partir_trecho(c: Clip, tr: Trecho) -> list[Trecho]:
    """Parte um trecho longo em pedaços de ~PEDACO_S, cortando nos mínimos de interesse."""
    d = tr.b - tr.a
    if d <= PARTIR_ACIMA_S:
        return [tr]
    n = max(2, int(round(d / PEDACO_S)))
    sps = AMOSTRAS_POR_SEGUNDO
    cortes = [tr.a]
    for k in range(1, n):
        alvo = tr.a + d * k / n
        t = alvo
        if c.score is not None and len(c.score):
            i0, i1 = int((alvo - 3) * sps), int((alvo + 3) * sps)
            i0, i1 = max(i0, int((cortes[-1] + 5) * sps)), min(i1, len(c.score))
            if i1 > i0:
                t = (i0 + int(np.argmin(c.score[i0:i1]))) / sps
        cortes.append(t)
    cortes.append(tr.b)
    return [Trecho(a, b, classe=tr.classe, razao=tr.razao) for a, b in zip(cortes, cortes[1:]) if b - a > 0.5]


def aplicar_selecao(clips: list[Clip], alvo_s: float) -> float:
    """Aplica a seleção por duração; devolve os segundos retirados."""
    from selecao import Item, selecionar
    sps = AMOSTRAS_POR_SEGUNDO
    pedacos, itens = {}, []
    for ci, c in enumerate(clips):
        trep = pan = None
        if c.feats is not None and len(c.feats) >= 2:
            trep, pan = movimento(c.feats)
        for ti, tr in enumerate(c.trechos):
            parado = False
            if pan is not None and tr.b - tr.a > 60:
                seg = pan[int(tr.a * sps): int(tr.b * sps)]
                parado = bool(len(seg) and np.median(seg) < 0.03 and np.std(seg) < 0.01)
            for pi, pc in enumerate(partir_trecho(c, tr)):
                k = (ci, ti, pi)
                pedacos[k] = (c, pc)
                a, b = int(pc.a * sps), max(int(pc.a * sps) + 1, int(pc.b * sps))
                sc = float(c.score[a:b].mean()) if c.score is not None and len(c.score[a:b]) else 0.0
                fl = 0.0          # sem bónus de fala: não há detetor fiável (calibração Menorca)
                itens.append(Item(k, c.dia, pc.classe, pc.b - pc.a, sc, fl, parado))
    ficam = set(selecionar(itens, alvo_s))
    retirado = 0.0
    novos: dict[int, list[Trecho]] = {id(c): [] for c in clips}
    for k, (c, pc) in pedacos.items():
        if k in ficam:
            lst = novos[id(c)]
            if lst and abs(lst[-1].b - pc.a) < 1e-6 and lst[-1].classe == pc.classe:
                lst[-1].b = pc.b                       # volta a juntar pedaços seguidos
            else:
                lst.append(pc)
        else:
            c.cortes.append((pc.a, pc.b, "seleção (duração)"))
            retirado += pc.b - pc.a
    for c in clips:
        c.trechos = novos[id(c)]
        c.cortes.sort(key=lambda x: x[0])
    return retirado


# ── Cor, luz e contraste ────────────────────────────────────────────────────
def frames_em(path: Path, tempos: list[float]) -> list:
    out = []
    for t in tempos:
        cmd = [FFMPEG, "-v", "error", "-ss", f"{max(0.0, t):.2f}", "-i", str(path), "-frames:v", "1",
               "-vf", "scale=640:-2", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
        r = subprocess.run(cmd, capture_output=True)
        h = len(r.stdout) // (640 * 3)
        if h > 0:
            out.append(np.frombuffer(r.stdout[: 640 * h * 3], np.uint8).reshape(h, 640, 3))
    return out


def media_params(lista, pesos):
    """Média ponderada de ResolvedTransformParams (todos os campos são números ou tuplos)."""
    base = lista[0]
    novo = {}
    tot = sum(pesos)
    for f in fields(base):
        v0 = getattr(base, f.name)
        if isinstance(v0, bool):
            novo[f.name] = v0
        elif isinstance(v0, tuple):
            novo[f.name] = tuple(sum(w * getattr(p, f.name)[k] for p, w in zip(lista, pesos)) / tot
                                 for k in range(len(v0)))
        elif isinstance(v0, (int, float)):
            novo[f.name] = type(v0)(sum(w * getattr(p, f.name) for p, w in zip(lista, pesos)) / tot)
        else:
            novo[f.name] = v0
    return type(base)(**novo)


def calcular_cdl(frames_graduados: list) -> tuple:
    """Exposição/contraste/saturação para levar o trecho aos alvos (suave e limitado)."""
    px = np.concatenate([f.reshape(-1, 3)[::7] for f in frames_graduados]).astype(np.float32) / 255.0
    Yv = px @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    med = float(np.median(Yv))
    p02, p98 = float(np.percentile(Yv, 2)), float(np.percentile(Yv, 98))
    mx, mn = px.max(1), px.min(1)
    sat = float(np.median((mx - mn) / (mx + 1e-4)))
    e = float(np.clip((LUZ_ALVO / max(med, 1e-3)) ** 0.6, 2 ** -0.6, 2 ** 0.8))
    amp = max((p98 - p02) * e, 1e-3)
    k = float(np.clip((CONTRASTE_ALVO / amp) ** 0.5, 0.92, 1.25))
    s = float(np.clip((SATURACAO_ALVO / max(sat, 1e-3)) ** 0.5, 0.85, 1.25))
    piv = LUZ_ALVO
    slope = e * k
    offset = piv * (1 - k)
    return (slope, offset, 1.0, s), f"luz x{e:.2f}, contraste x{k:.2f}, sat x{s:.2f}"


def aplicar_cdl(rgb: np.ndarray, cdl: tuple) -> np.ndarray:
    slope, offset, power, sat = cdl
    y = np.clip(rgb * slope + offset, 0, 1) ** power
    luma = y @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    return np.clip(luma[:, None] + (y - luma[:, None]) * sat, 0, 1)


def ciano_para_azul(rgb: np.ndarray, forca: float) -> np.ndarray:
    """Curva de matiz: tons ciano/verde-água (≈150–200°) rodam para azul e perdem um pouco de verde."""
    if forca <= 0:
        return rgb
    x = np.clip(rgb.astype(np.float32), 0, 1)
    mx, mn = x.max(1), x.min(1)
    d = mx - mn + 1e-6
    r, g, b = x[:, 0], x[:, 1], x[:, 2]
    h = np.where(mx == r, ((g - b) / d) % 6, np.where(mx == g, (b - r) / d + 2, (r - g) / d + 4)) * 60.0
    s = d / (mx + 1e-6)
    peso = np.clip(1 - np.abs(h - 178) / 32, 0, 1) * np.clip(s * 3, 0, 1)        # só cores ciano saturadas
    h2 = h + forca * 14.0 * peso
    s2 = s * (1 - forca * 0.12 * peso)
    v = mx
    c = v * s2
    hh = (h2 % 360) / 60.0
    xx = c * (1 - np.abs(hh % 2 - 1))
    z = np.zeros_like(hh)
    i = np.floor(hh).astype(int) % 6
    rr = np.choose(i, [c, xx, z, z, xx, c])
    gg = np.choose(i, [xx, c, c, xx, z, z])
    bb = np.choose(i, [z, z, xx, c, c, xx])
    m = v - c
    out = np.stack([rr + m, gg + m, bb + m], 1)
    return np.where(peso[:, None] > 0, out, x)


def escrever_cube(path: Path, tabela: np.ndarray, titulo: str, size: int):
    linhas = [f'TITLE "{titulo}"', f"LUT_3D_SIZE {size}", "DOMAIN_MIN 0.0 0.0 0.0", "DOMAIN_MAX 1.0 1.0 1.0", ""]
    corpo = "\n".join(f"{r[0]:.6f} {r[1]:.6f} {r[2]:.6f}" for r in tabela)
    path.write_text("\n".join(linhas) + corpo + "\n", encoding="utf-8")


def gerar_cor(clips: list[Clip], nome: str, modo_no2: bool) -> int:
    """Uma LUT por trecho: subaquático pelo motor de mergulho; terra/superfície pela cor neutra."""
    from mergulho_ai.color_engine import (analyze_frames, default_settings_for_stats, resolve_transform_params,
                                          generate_cube_lut_table, apply_lut_to_image, LUT_SIZE)
    from cor_terra import params_terra, media_params_terra, tabela_terra
    LUT_DIR.mkdir(parents=True, exist_ok=True)
    for old in LUT_DIR.glob(f"monta_{nome}_*.cube"):
        try:
            old.unlink()
        except Exception:
            pass
    # 1) parâmetros de cor por trecho, por família ("sub" = motor de mergulho, "terra" = cor neutra)
    seq = []          # (clip, trecho, frames, familia)
    for c in clips:
        for tr in c.trechos:
            d = tr.b - tr.a
            n = int(np.clip(d / 8, 3, 8))
            fr = frames_em(c.path, [tr.a + d * (k + 0.5) / n for k in range(n)])
            if not fr:
                continue
            fam = "terra"
            if tr.classe == "subaquatico":
                stats = analyze_frames(fr)
                st = default_settings_for_stats(stats)
                tr.info = f"{stats.water_type}/{stats.depth_tier}"
                if not stats.is_surface and st.enabled:
                    tr.params = resolve_transform_params(stats, st, fr)
                    fam = "sub"
            if fam == "terra":
                tr.params = params_terra(fr)
                tr.info = "cor neutra"
            seq.append((c, tr, fr, fam))
        c.superficie = bool(c.trechos) and all(t.classe == "superficie" for t in c.trechos)

    def vizinhos(lista, i, alcance):
        c = lista[i][0]
        for j, w in alcance:
            if 0 <= j < len(lista) and lista[j][0].bloco == c.bloco:
                yield j, w

    # 2) suavizar entre vizinhos do mesmo bloco e da mesma família
    for fam in ("sub", "terra"):
        sub = [x for x in seq if x[3] == fam]
        if SUAVIZAR_COR <= 0 or len(sub) < 2:
            continue
        orig = [t.params for _, t, _, _ in sub]
        media = media_params if fam == "sub" else media_params_terra
        for i, (c, tr, _, _) in enumerate(sub):
            lst, pes = [orig[i]], [1.0]
            for j, w in vizinhos(sub, i, ((i - 1, SUAVIZAR_COR), (i + 1, SUAVIZAR_COR),
                                          (i - 2, SUAVIZAR_COR / 2), (i + 2, SUAVIZAR_COR / 2))):
                lst.append(orig[j])
                pes.append(w)
            tr.params = media(lst, pes)
    # 3) tabelas + luz/contraste a partir do resultado da LUT
    tabelas = []
    for c, tr, fr, fam in seq:
        if fam == "sub":
            tab = generate_cube_lut_table(tr.params, size=LUT_SIZE)
            if AGUA_CIANO_PARA_AZUL > 0:
                tab = ciano_para_azul(tab, AGUA_CIANO_PARA_AZUL).astype(np.float32)
        else:
            tab = tabela_terra(tr.params, LUT_SIZE)
            if tr.classe == "superficie" and AGUA_CIANO_PARA_AZUL_SUPERFICIE > 0:
                tab = ciano_para_azul(tab, AGUA_CIANO_PARA_AZUL_SUPERFICIE).astype(np.float32)
        tabelas.append(tab)
        if CORRIGIR_LUZ:
            tr.cdl, tr.luz = calcular_cdl([apply_lut_to_image(f, tab, LUT_SIZE) for f in fr])
    if CORRIGIR_LUZ and SUAVIZAR_COR > 0:
        for fam in ("sub", "terra"):
            sub = [x for x in seq if x[3] == fam]
            orig = [t.cdl for _, t, _, _ in sub]
            for i, (c, tr, _, _) in enumerate(sub):
                acc, tot = np.array(orig[i]) * 1.0, 1.0
                for j, w in vizinhos(sub, i, ((i - 1, SUAVIZAR_COR), (i + 1, SUAVIZAR_COR))):
                    acc += np.array(orig[j]) * w
                    tot += w
                tr.cdl = tuple(float(v) for v in acc / tot)
    # 4) escrever LUTs
    for k, ((c, tr, _, _), tab) in enumerate(zip(seq, tabelas), 1):
        if CORRIGIR_LUZ and tr.cdl and not modo_no2:
            tab = aplicar_cdl(tab.astype(np.float32), tr.cdl)       # luz "cozida" na LUT
        nome_lut = f"monta_{nome}_{re.sub(r'[^A-Za-z0-9_-]+', '_', c.path.stem)}_t{k:03d}.cube"
        escrever_cube(LUT_DIR / nome_lut, tab, f"FeriasAI {c.path.stem} t{k}", LUT_SIZE)
        tr.lut = f"FeriasAI/{nome_lut}"
    return len(seq)


# ── FCPXML ──────────────────────────────────────────────────────────────────
def url_ficheiro(p: Path) -> str:
    s = str(p.resolve()).replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", s):
        s = "/" + s
    return "file://" + quote(s, safe="/:")


def fps_timeline(pecas: list) -> Fraction:
    return Counter((c.fpsr, c.largura, c.altura) for c, *_ in pecas).most_common(1)[0][0][0]


def posicoes_timeline(pecas: list, dissolve_s: float, tl_fps: Fraction | None = None) -> list[float]:
    """Início (s) de cada peça na timeline, com o mesmo arredondamento a frames do escrever_fcpxml.
    Os dissolves ficam centrados no corte e sobrepõem-se às peças: não mudam as posições."""
    tl_fps = tl_fps or fps_timeline(pecas)
    out, pos, acum = [], 0, 0.0
    for c, a_s, b_s, k in pecas:
        acum += b_s - a_s
        out.append(pos / float(tl_fps))
        pos = max(pos, int(round(acum * float(tl_fps))))
    return out


def escrever_classes(destino: Path, pecas: list, posicoes: list[float], dur_total: float, variante: str) -> None:
    """Mapa de classes e de "som forte" na timeline, para o tratamento de som (tratar_som_ferias.py)."""
    import json
    sps = AMOSTRAS_POR_SEGUNDO
    iv = []
    for i, (c, a_s, b_s, k) in enumerate(pecas):
        ini = posicoes[i]
        fim = posicoes[i + 1] if i + 1 < len(pecas) else dur_total
        if fim <= ini:
            continue
        tr = c.trechos[k - 1] if 0 < k <= len(c.trechos) else None
        classe = tr.classe if tr else classe_do_trecho(c, a_s, b_s)[0]
        falas = []
        if c.som_forte is not None and len(c.som_forte):
            seg = c.som_forte[int(a_s * sps): int(b_s * sps)]
            j = 0
            while j < len(seg):
                if seg[j]:
                    j2 = j
                    while j2 < len(seg) and seg[j2]:
                        j2 += 1
                    fa = ini + (int(a_s * sps) + j) / sps - a_s
                    fb = ini + (int(a_s * sps) + j2) / sps - a_s
                    fa, fb = max(ini, fa), min(fim, fb)
                    if fb > fa:
                        falas.append([round(fa, 3), round(fb, 3)])
                    j = j2
                else:
                    j += 1
        if iv and iv[-1]["classe"] == classe:
            iv[-1]["fim"] = fim
            iv[-1]["som_forte"] += falas
        else:
            iv.append({"ini": ini, "fim": fim, "classe": classe, "som_forte": falas})
    if iv:
        iv[0]["ini"] = 0.0
        iv[-1]["fim"] = dur_total
    destino.write_text(json.dumps({"variante": variante, "duracao": dur_total, "intervalos": iv},
                                  ensure_ascii=False, indent=1), encoding="utf-8")


def escrever_fcpxml(destino: Path, titulo: str, pecas: list, destaques, dissolve_s: float,
                    musica: tuple | None = None):
    """pecas = [(clip, ini_s, fim_s, n)] por ordem; musica = (ficheiro_wav, duracao_s) opcional (faixa A2)."""
    usados = [c for c, *_ in pecas]
    comum = Counter((c.fpsr, c.largura, c.altura) for c in usados).most_common(1)[0][0]
    tl_fps, tl_w, tl_h = comum
    formatos, recursos = {}, []

    def formato(fpsr, w, h):
        k = (fpsr, w, h)
        if k not in formatos:
            fid = f"r{len(formatos) + 1}"
            formatos[k] = fid
            nomef = f"FFVideoFormat{h}p{float(fpsr):.2f}".replace(".", "")
            recursos.append(f'    <format id="{fid}" name="{nomef}" frameDuration="{t_fcp(1, fpsr)}" '
                            f'width="{w}" height="{h}"/>')
        return formatos[k]

    tl_fid = formato(tl_fps, tl_w, tl_h)
    asset_ids = {}
    for c in usados:
        if c.path in asset_ids:
            continue
        fid = formato(c.fpsr, c.largura, c.altura)
        aid = f"a{len(asset_ids) + 1}"
        asset_ids[c.path] = aid
        n_fr = int(round(c.dur * float(c.fpsr)))
        audio = (f' hasAudio="1" audioSources="1" audioChannels="{c.audio_canais}" audioRate="{c.audio_rate}"'
                 if c.audio_rate else ' hasAudio="0"')
        recursos.append(
            f'    <asset id="{aid}" name={quoteattr(c.path.stem)} start="{t_fcp(c.tc_ini, c.fpsr)}" '
            f'duration="{t_fcp(n_fr, c.fpsr)}" hasVideo="1" format="{fid}"{audio}>\n'
            f'      <media-rep kind="original-media" src={quoteattr(url_ficheiro(c.path))}/>\n'
            f'    </asset>')
    fx_id = None
    if dissolve_s > 0:
        fx_id = "fx1"
        recursos.append(f'    <effect id="{fx_id}" name="Cross Dissolve" uid="{FX_DISSOLVE_UID}"/>')
    mus_id = None
    if musica:
        mus_id = "m1"
        n_mus = int(round(musica[1] * float(tl_fps)))
        recursos.append(
            f'    <asset id="{mus_id}" name={quoteattr(Path(musica[0]).stem)} start="0s" '
            f'duration="{t_fcp(n_mus, tl_fps)}" hasVideo="0" hasAudio="1" audioSources="1" audioChannels="2" '
            f'audioRate="48000">\n'
            f'      <media-rep kind="original-media" src={quoteattr(url_ficheiro(Path(musica[0])))}/>\n'
            f'    </asset>')

    spine, pos, ant = [], 0, None   # ant = (clip, fim_do_trecho_em_s)
    d_fr = int(round(dissolve_s * float(tl_fps)))
    inicios = [int(round(x * float(tl_fps))) for x in posicoes_timeline(pecas, dissolve_s, tl_fps)]
    acum = 0.0
    for i, (c, a_s, b_s, k) in enumerate(pecas):
        acum += b_s - a_s
        fim_tl = inicios[i + 1] if i + 1 < len(pecas) else int(round(acum * float(tl_fps)))
        dur_tl = fim_tl - pos
        if dur_tl <= 0:
            continue
        ini_src = c.tc_ini + int(round(a_s * float(c.fpsr)))
        if fx_id and ant and ant[0] is c and d_fr >= 2 and a_s - ant[1] >= dissolve_s and dur_tl > 2 * d_fr:
            spine.append(f'      <transition name="Cross Dissolve" offset="{t_fcp(pos - d_fr // 2, tl_fps)}" '
                         f'duration="{t_fcp(d_fr, tl_fps)}">\n'
                         f'        <filter-video ref="{fx_id}" name="Cross Dissolve"/>\n'
                         f'      </transition>')
        filhos = []
        for cd, td in destaques:
            if cd is c and a_s <= td < b_s:
                mt = c.tc_ini + int(round(td * float(c.fpsr)))
                filhos.append(f'        <marker start="{t_fcp(mt, c.fpsr)}" duration="{t_fcp(1, c.fpsr)}" '
                              f'value="Destaque"/>')
        if mus_id and pos == 0:
            filhos.append(f'        <asset-clip ref="{mus_id}" lane="-1" name="Musica" offset="{t_fcp(ini_src, c.fpsr)}" '
                          f'start="0s" duration="{t_fcp(n_mus, tl_fps)}"/>')
        corpo = ("\n" + "\n".join(filhos) + "\n      ") if filhos else ""
        spine.append(
            f'      <asset-clip ref="{asset_ids[c.path]}" name={quoteattr(f"{c.path.stem} ({k})")} '
            f'offset="{t_fcp(pos, tl_fps)}" start="{t_fcp(ini_src, c.fpsr)}" '
            f'duration="{t_fcp(dur_tl, tl_fps)}" format="{formatos[(c.fpsr, c.largura, c.altura)]}" '
            f'tcFormat="NDF">{corpo}</asset-clip>')
        pos = fim_tl
        ant = (c, b_s)

    xml = "\n".join([
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<!DOCTYPE fcpxml>',
        '<fcpxml version="1.9">',
        '  <resources>', *recursos, '  </resources>',
        '  <library>',
        f'    <event name={quoteattr("Férias AI")}>',
        f'      <project name={quoteattr(titulo)}>',
        f'        <sequence format="{tl_fid}" duration="{t_fcp(pos, tl_fps)}" tcStart="0s" tcFormat="NDF" '
        f'audioLayout="stereo" audioRate="48k">',
        '          <spine>',
        *["    " + x.replace("\n", "\n    ") for x in spine],
        '          </spine>',
        '        </sequence>',
        '      </project>',
        '    </event>',
        '  </library>',
        '</fcpxml>', ''])
    destino.write_text(xml, encoding="utf-8")
    return pos / float(tl_fps), tl_fps, (tl_w, tl_h)


def pecas_montagem(clips: list[Clip]) -> list:
    return [(c, tr.a, tr.b, k + 1) for c in clips for k, tr in enumerate(c.trechos)]


# ── Lua: cor (LUT no nó 1) + luz (CDL no nó 2 se houver modelo) ─────────────
def escrever_lua_cor(destino: Path, clips: list[Clip], modelo: Path | None):
    q = lambda s: '"' + s.replace("\\", "\\\\").replace('"', "'") + '"'
    ent = []
    for c in clips:
        lst = []
        for tr in c.trechos:
            if not tr.lut:
                continue
            off = int(round(tr.a * c.fps))
            cdl = tr.cdl if (modelo and tr.cdl) else None
            cd = (f',{q(" ".join(f"{cdl[0]:.4f}" for _ in range(3)))},{q(" ".join(f"{cdl[1]:.4f}" for _ in range(3)))},'
                  f'{q("1 1 1")},{q(f"{cdl[3]:.4f}")}') if cdl else ""
            lst.append(f"{{{off},{q(tr.lut)}{cd}}}")
        if lst:
            ent.append(f"[{q(c.path.name)}]={{{','.join(lst)}}}")
    drx = q(str(modelo)) if modelo else "nil"
    lua = (
        "(function() local proj = resolve:GetProjectManager():GetCurrentProject(); "
        "if not proj then print('FeriasAI ERRO: nenhum projeto aberto'); return end; "
        "local tl = proj:GetCurrentTimeline(); if not tl then print('FeriasAI ERRO: nenhuma timeline ativa'); return end; "
        "local T = {" + ",".join(ent) + "}; local DRX = " + drx + "; "
        "resolve:OpenPage('color'); proj:RefreshLUTList(); local ok_n, sk_n, luz_n = 0, 0, 0; "
        "for t = 1, tl:GetTrackCount('video') do for _, it in ipairs(tl:GetItemListInTrack('video', t) or {}) do "
        "local mpi = it:GetMediaPoolItem(); local fn = mpi and mpi:GetClipProperty('File Name'); "
        "if type(fn) == 'table' then fn = fn['File Name'] end; local lst = fn and T[fn]; "
        "if lst then local off = 0; pcall(function() off = it:GetLeftOffset() or 0 end); "
        "local best, bd = nil, 1e18; for _, e in ipairs(lst) do local d = math.abs(e[1] - off); "
        "if d < bd then best, bd = e, d end end; "
        "local orig = nil; for _, n in ipairs(it:GetVersionNameList(0) or {}) do "
        "if n ~= 'FeriasAI_Auto' then orig = n; break end end; if orig then it:LoadVersionByName(orig, 0) end; "
        "it:DeleteVersionByName('FeriasAI_Auto', 0); it:AddVersion('FeriasAI_Auto', 0); "
        "it:LoadVersionByName('FeriasAI_Auto', 0); local g = it:GetNodeGraph(); "
        "if DRX and best[3] then local okd = false; "
        "pcall(function() okd = g:ApplyGradeFromDRX(DRX, 0) end); "
        "if not okd then pcall(function() okd = tl:ApplyGradeFromDRX(DRX, 0, it) end) end; g = it:GetNodeGraph() end; "
        "if g and g:SetLUT(1, best[2]) then pcall(function() g:SetNodeLabel(1, 'FeriasAI cor') end); ok_n = ok_n + 1; "
        "if best[3] and g:GetNumNodes() >= 2 then local okc = false; pcall(function() okc = it:SetCDL({NodeIndex = '2', "
        "Slope = best[3], Offset = best[4], Power = best[5], Saturation = best[6]}) end); "
        "if okc then luz_n = luz_n + 1; pcall(function() g:SetNodeLabel(2, 'FeriasAI luz') end) end end "
        "else if orig then it:LoadVersionByName(orig, 0) end; it:DeleteVersionByName('FeriasAI_Auto', 0); "
        "sk_n = sk_n + 1; print(' ' .. it:GetName() .. ': falhou SetLUT ' .. best[2]) end "
        "else sk_n = sk_n + 1 end end end; "
        "print('FeriasAI COR: ' .. ok_n .. ' trechos corrigidos, ' .. sk_n .. ' sem correcao' .. "
        "(DRX and (', luz no no 2 em ' .. luz_n) or ', luz incluida na LUT') .. ' (versao local FeriasAI_Auto).'); end)()")
    destino.write_text(lua, encoding="utf-8")


# ── Capítulos e cenas ───────────────────────────────────────────────────────
_MESES = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]
CENA_CLASSE_MIN_S = 20.0


def _nome_dia(n: int, dia: str) -> str:
    try:
        d = datetime.strptime(dia, "%Y-%m-%d")
        return f"Dia {n} — {d.day} {_MESES[d.month - 1]}"
    except Exception:
        return f"Dia {n}"


def capitulos_e_cenas(clips: list[Clip], posicoes: dict) -> tuple[list[str], list[float]]:
    """Capítulos: um por dia (com um só dia, um por sub-bloco). Cenas: inícios de sub-bloco e mudanças
    de classe que durem mais de CENA_CLASSE_MIN_S."""
    seq = [(c, tr, posicoes[id(tr)]) for c in clips for tr in c.trechos if id(tr) in posicoes]
    if not seq:
        return [], []
    dias = list(dict.fromkeys(c.dia for c, _, _ in seq))
    caps = []
    if len(dias) >= 3:
        vistos = set()
        for c, tr, p in seq:
            if c.dia not in vistos:
                vistos.add(c.dia)
                caps.append(f"{tc(p)} {_nome_dia(len(vistos), c.dia)}")
    else:                                   # poucos dias: um capítulo por parte (sub-bloco)
        blocos, partes = [], {}
        for c, tr, p in seq:
            if c.bloco not in blocos:
                blocos.append(c.bloco)
                n_dia = dias.index(c.dia) + 1
                partes[c.dia] = partes.get(c.dia, 0) + 1
                if len(dias) > 1 and partes[c.dia] == 1:
                    caps.append(f"{tc(p)} {_nome_dia(n_dia, c.dia)}")
                else:
                    caps.append(f"{tc(p)} Dia {n_dia} — parte {partes[c.dia]}")
    if len(caps) < 3:
        caps = []
    # corridas de classe (na ordem da timeline)
    corridas = []                       # [ini, fim, classe]
    for c, tr, p in seq:
        if corridas and corridas[-1][2] == tr.classe and abs(corridas[-1][1] - p) < 1e-6:
            corridas[-1][1] = p + tr.b - tr.a
        else:
            corridas.append([p, p + tr.b - tr.a, tr.classe])
    cenas = set()
    for (i0, f0, c0), (i1, f1, c1) in zip(corridas, corridas[1:]):
        if c1 != c0 and f1 - i1 > CENA_CLASSE_MIN_S:
            cenas.add(round(i1, 2))
    for (c0, _, _), (c1, _, p1) in zip(seq, seq[1:]):
        if c1.bloco != c0.bloco:
            cenas.add(round(p1, 2))
    return caps, sorted(cenas)


# ── Resumo curto com cortes na batida ───────────────────────────────────────
def ler_audio_mono(path: Path, sr: int = 11025, ini: float = 0.0, dur: float | None = None) -> np.ndarray:
    cmd = [FFMPEG, "-v", "error", "-ss", f"{ini:.3f}", "-i", str(path)]
    if dur:
        cmd += ["-t", f"{dur:.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"]
    r = subprocess.run(cmd, capture_output=True)
    return np.frombuffer(r.stdout, dtype=np.float32)


def batida(path: Path) -> dict | None:
    """Tempo (BPM), primeira batida e clareza do ritmo de uma música."""
    sr, hop = 11025, 256
    x = ler_audio_mono(path, sr)
    if len(x) < sr * 20:
        return None
    n = (len(x) - 1024) // hop
    idx = np.arange(1024)[None, :] + hop * np.arange(n)[:, None]
    mag = np.abs(np.fft.rfft(x[idx] * np.hanning(1024), axis=1)) + 1e-6
    onset = np.maximum(0, np.diff(np.log(mag), axis=0)).mean(1)
    onset = onset - ndimage.uniform_filter1d(onset, 43)
    onset = np.maximum(onset, 0)
    fps_o = sr / hop
    ac = np.correlate(onset[: int(90 * fps_o)], onset[: int(90 * fps_o)], "full")[len(onset[: int(90 * fps_o)]) - 1:]
    lags = np.arange(len(ac))
    bpm = 60 * fps_o / np.maximum(lags, 1)
    ok = (bpm >= 60) & (bpm <= 160)
    peso = np.exp(-0.5 * (np.log2(np.maximum(bpm, 1) / 100) / 0.6) ** 2)       # preferir ~100 BPM
    cand = np.where(ok, ac * peso, -np.inf)
    lag = int(np.argmax(cand))
    clareza = float(ac[lag] / (ac[0] + 1e-9))
    periodo = lag / fps_o
    # fase: deslocamento que maximiza a energia nas batidas nos primeiros 30 s
    janela = onset[: int(30 * fps_o)]
    fases = [janela[f::lag].sum() for f in range(lag)]
    b0 = int(np.argmax(fases)) / fps_o
    return {"bpm": 60 / periodo, "periodo": periodo, "b0": b0, "clareza": clareza, "dur": len(x) / sr}


def escolher_musica_resumo() -> tuple[Path, dict] | None:
    if not MUSICA_DIR.exists():
        return None
    fich = sorted(p for p in MUSICA_DIR.iterdir() if p.suffix.lower() in (".mp3", ".wav", ".flac", ".ogg", ".m4a"))
    if RESUMO_MUSICA:
        fich = [p for p in fich if p.name.lower() == RESUMO_MUSICA.lower()] or fich
    melhor = None
    for f in fich[:60]:
        try:
            b = batida(f)
        except Exception:
            b = None
        if not b or b["dur"] < RESUMO_S * 0.6:
            continue
        nota = b["clareza"] + (0.5 if b["dur"] >= RESUMO_S + 10 else 0) + (5 if RESUMO_MUSICA else 0)
        if melhor is None or nota > melhor[2]:
            melhor = (f, b, nota)
    return (melhor[0], melhor[1]) if melhor else None


def fazer_resumo(clips: list[Clip], saida: Path, nome: str) -> dict | None:
    sps = AMOSTRAS_POR_SEGUNDO
    mus = escolher_musica_resumo()
    if mus:
        f_mus, b = mus
        n_bat = max(2, int(round(RESUMO_PLANO_S / b["periodo"] / 2)) * 2)        # nº par de batidas por plano
        plano = n_bat * b["periodo"]
        dur_mus = b["dur"] - b["b0"]
        alvo = min(RESUMO_S, dur_mus - 1)
    else:
        f_mus, b, plano, alvo = None, None, RESUMO_PLANO_S, RESUMO_S
    n_planos = max(3, int(alvo // plano))
    # candidatos: picos de interesse dentro dos trechos mantidos
    grupos: dict = {}
    for c in clips:
        if c.score is None:
            continue
        for tr in c.trechos:
            if tr.b - tr.a < plano + 0.5:
                continue
            i0, i1 = int((tr.a + plano / 2) * sps), int((tr.b - plano / 2) * sps)
            for i in range(i0, i1, max(1, sps // 2)):
                if i >= len(c.score):
                    continue
                grupos.setdefault((c.dia, tr.classe), []).append((float(c.score[i]), c, i / sps))
    for g in grupos.values():
        g.sort(key=lambda x: -x[0])
    # round-robin por (dia, classe): em cada volta, o melhor de cada grupo ainda com candidatos
    ordem_g = sorted(grupos, key=lambda k: -grupos[k][0][0])
    escolhidos, pos_g = [], {k: 0 for k in grupos}
    while len(escolhidos) < n_planos and any(pos_g[k] < len(grupos[k]) for k in ordem_g):
        for k in ordem_g:
            if len(escolhidos) >= n_planos:
                break
            lst = grupos[k]
            while pos_g[k] < len(lst):
                sc, c, t = lst[pos_g[k]]
                pos_g[k] += 1
                if sc <= 0:
                    pos_g[k] = len(lst)
                    break
                if any(cc is c and abs(tt - t) < max(12.0, 2 * plano) for _, cc, tt in escolhidos):
                    continue
                escolhidos.append((sc, c, t))
                break
    if len(escolhidos) < 3:
        return None
    ordem = {id(c): i for i, c in enumerate(clips)}
    escolhidos.sort(key=lambda x: (ordem[id(x[1])], x[2]))                  # ordem cronológica
    pecas = [(c, t - plano / 2, t + plano / 2, k + 1) for k, (_, c, t) in enumerate(escolhidos)]
    dur = plano * len(pecas)
    musica = None
    if f_mus:
        wav = saida / f"{nome}_resumo_musica.wav"
        fade = min(4.0, dur / 4)
        subprocess.run([FFMPEG, "-v", "error", "-y", "-ss", f"{b['b0']:.3f}", "-i", str(f_mus), "-t", f"{dur:.3f}",
                        "-af", f"afade=t=in:d=0.3,afade=t=out:st={dur - fade:.3f}:d={fade:.3f}",
                        "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(wav)], capture_output=True)
        if wav.exists():
            musica = (wav, dur)
    destino = saida / f"{nome}_resumo.fcpxml"
    escrever_fcpxml(destino, nome + " - Resumo", pecas, [], 0, musica)
    return {"ficheiro": destino.name, "dur": dur, "planos": len(pecas), "plano_s": plano,
            "musica": f_mus.name if f_mus else None, "bpm": round(b["bpm"]) if b else None,
            "musica_wav": musica[0].name if musica else None}


def miniaturas(clips: list[Clip], destaques, saida: Path, nome: str) -> dict:
    pasta = saida / f"{nome}_miniaturas"
    pasta.mkdir(exist_ok=True)
    for old in pasta.glob("*.jpg"):
        try:
            old.unlink()
        except Exception:
            pass
    res = {"clips": {}, "destaques": []}
    for c in clips:
        t = (c.trechos[0].a + c.trechos[0].b) / 2 if c.trechos else c.dur / 2
        f = pasta / f"clip_{c.path.stem}.jpg"
        subprocess.run([FFMPEG, "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(c.analise), "-frames:v", "1",
                        "-vf", "scale=320:-2", "-q:v", "4", str(f)], capture_output=True)
        if f.exists():
            res["clips"][c.path.name] = f.name
    for k, (c, t) in enumerate(destaques, 1):
        f = pasta / f"destaque_{k:02d}.jpg"
        subprocess.run([FFMPEG, "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(c.path), "-frames:v", "1",
                        "-vf", "scale=1280:-2", "-q:v", "2", str(f)], capture_output=True)
        if f.exists():
            res["destaques"].append({"ficheiro": f.name, "clip": c.path.name, "t": round(t, 1)})
    res["pasta"] = pasta.name
    return res


# ── Principal ───────────────────────────────────────────────────────────────
def escolher_pasta() -> str:
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        log("[Montagem] Escolhe a pasta dos clips na janela que abriu...")
        p = filedialog.askdirectory(title="Férias AI — pasta com os clips das férias")
        root.destroy()
        if p:
            return p
    except Exception:
        pass
    try:
        return input("Arrasta a pasta dos clips para aqui e carrega Enter: ").strip().strip('"').rstrip("\\/")
    except Exception:
        return ""


def main(args) -> int:
    t0 = time.time()
    saida = SAIDA_PADRAO
    for a in args:
        if a.startswith("--saida="):
            saida = Path(a.split("=", 1)[1].strip('"')).resolve()
    args = [a.strip().strip('"').rstrip("\\/") for a in args if a.strip().strip('"') and not a.startswith("--")]
    pasta_txt = args[0] if args and Path(args[0]).is_dir() else escolher_pasta()
    if not pasta_txt or not Path(pasta_txt).is_dir():
        log(f"ERRO: pasta dos clips inválida: {pasta_txt!r}")
        return 1
    pasta = Path(pasta_txt).resolve()
    saida.mkdir(parents=True, exist_ok=True)
    nome = re.sub(r"[^\w\-]+", "_", pasta.name).strip("_") or "Ferias"

    log(f"[Montagem] Clips em: {pasta}")
    clips = listar_clips(pasta)
    if not clips:
        log("ERRO: não encontrei clips de vídeo nessa pasta.")
        return 1
    todos_clips = clips
    for c in todos_clips:
        if c.vertical:
            c.excluido = "vertical"
            log(f"  {c.path.name}: vertical — excluído da montagem")
    clips = [c for c in todos_clips if not c.excluido]
    if not clips:
        log("ERRO: todos os clips são verticais ou ilegíveis.")
        return 1
    log(f"[Montagem] {len(clips)} clips, {sum(c.dur for c in clips) / 60:.1f} min no total, "
        f"{len({c.grupo for c in clips})} bloco(s)")

    # 1. Análise
    n_giro = 0
    for i, c in enumerate(clips, 1):
        fonte = " (via .LRV)" if c.analise != c.path else ""
        log(f"[Montagem] A analisar {i}/{len(clips)}: {c.path.name}{fonte} ({c.dur / 60:.1f} min)")
        analisar(c)
        classificar_clip(c)
        from som_forte import detetar_som_forte
        c.som_forte = detetar_som_forte(c.audio16, 16000, AMOSTRAS_POR_SEGUNDO, 0 if c.feats is None else len(c.feats))
        c.audio16 = None
        if USAR_GIROSCOPIO and c.feats is not None and len(c.feats):
            c.giro = trepidacao_giro(c, len(c.feats))
            n_giro += c.giro is not None
    log(f"[Montagem] Giroscópio lido em {n_giro} de {len(clips)} clips")

    validos = [c.feats for c in clips if c.feats is not None and len(c.feats)]
    if not validos or sum(len(v) for v in validos) < 10:
        log("ERRO: não consegui ler frames dos clips.")
        return 1
    todos = np.vstack(validos)
    claros = todos[todos[:, 0] >= LIMIAR_ESCURO]
    claros = claros if len(claros) >= 10 else todos
    p_nit = np.percentile(claros[:, 2], VAZIO_PERCENTIL)
    p_con = np.percentile(claros[:, 1], VAZIO_PERCENTIL + 8)
    treps = np.concatenate([movimento(c.feats)[0] for c in clips if c.feats is not None and len(c.feats) >= 2])
    lim_abanao = max(ABANAO_LIMIAR, float(np.percentile(treps, ABANAO_MAX_PERCENTIL)))
    giros = [c.giro for c in clips if c.giro is not None]
    p_giro = float(np.percentile(np.concatenate(giros), GIRO_PERCENTIL)) if giros else None

    # 2. Cortes + candidatos a destaque
    sps = AMOSTRAS_POR_SEGUNDO
    cand_dest = []
    for c in clips:
        morto = decidir_cortes(c, p_nit, p_con, p_giro, lim_abanao)
        partir_por_classe(c)
        F = c.feats
        if F is None or len(F) < 2 * sps:
            continue
        trep, _ = movimento(F)
        score = 0.4 * rank(F[:, 3]) + 0.3 * rank(F[:, 2]) + 0.2 * rank(-trep) + 0.1 * rank(F[:, 1])
        score = ndimage.uniform_filter1d(score, max(1, int(3 * sps)))
        score[morto] = 0
        c.score = score
        for i in range(0, len(score), max(1, sps // 2)):
            t = i / sps
            if score[i] > 0 and any(tr.a + 2 <= t < tr.b - 2 for tr in c.trechos):
                cand_dest.append((float(score[i]), c, t))

    n_rep = marcar_repetidos(clips)
    if n_rep:
        log(f"[Montagem] {n_rep} plano(s) repetido(s) retirado(s)")

    retirado_selecao = 0.0
    if DURACAO_FILME_MIN and DURACAO_FILME_MIN > 0:
        retirado_selecao = aplicar_selecao(clips, DURACAO_FILME_MIN * 60)
        if retirado_selecao:
            log(f"[Montagem] Seleção para {DURACAO_FILME_MIN:g} min: {retirado_selecao / 60:.1f} min ficaram de fora")

    # 3. Cor + luz
    modelo = MODELO_DRX if MODELO_DRX.exists() else None
    n_lut = 0
    if GERAR_LUTS:
        log("[Montagem] A gerar cor e luz por trecho" + (" (luz no nó 2 com o modelo DRX)" if modelo else "") + "...")
        try:
            n_lut = gerar_cor(clips, nome, modelo is not None)
        except Exception:
            log("aviso: erro no motor de cor — sigo sem LUTs.\n" + traceback.format_exc())
        if CORTAR_SUPERFICIE:
            for c in clips:
                if c.superficie:
                    c.trechos = []

    if not any(c.trechos for c in clips):
        log("ERRO: depois dos cortes não sobrou nada — alivia os AJUSTES (ex.: VAZIO_PERCENTIL mais baixo).")
        return 1

    # 4. Destaques
    cand_dest.sort(key=lambda x: -x[0])
    tl_pos, acc = {}, 0.0
    for c in clips:
        for tr in c.trechos:
            tl_pos[id(tr)] = acc
            acc += tr.b - tr.a

    def pos_tl(c, t):
        for tr in c.trechos:
            if tr.a <= t < tr.b:
                return tl_pos[id(tr)] + t - tr.a
        return None

    n_dest = int(min(N_DESTAQUES_MAX, max(3, acc / 240)))
    destaques, usados = [], []
    for s, c, t in cand_dest:
        if len(destaques) >= n_dest:
            break
        pt = pos_tl(c, t)
        if pt is not None and all(abs(pt - u) >= DESTAQUES_DISTANCIA_S for u in usados):
            destaques.append((c, t))
            usados.append(pt)

    # 5. Saídas
    fcpxml = saida / f"{nome}_filme.fcpxml"
    dur_final, tl_fps, (tl_w, tl_h) = escrever_fcpxml(fcpxml, nome + " - Montagem", pecas_montagem(clips), destaques, DISSOLVE_S)
    alt = saida / f"{nome}_filme_sem_dissolves.fcpxml"
    if DISSOLVE_S > 0:
        escrever_fcpxml(alt, nome + " - Montagem", pecas_montagem(clips), destaques, 0)
    elif alt.exists():
        alt.unlink()
    pecas = pecas_montagem(clips)
    posic = posicoes_timeline(pecas, DISSOLVE_S, tl_fps)
    escrever_classes(saida / f"{nome}_classes.json", pecas, posic, dur_final, "com_dissolves")
    escrever_classes(saida / f"{nome}_classes_sem_dissolves.json", pecas, posicoes_timeline(pecas, 0, tl_fps),
                     dur_final, "sem_dissolves")
    tl_pos = {id(c.trechos[k - 1]): p for (c, _, _, k), p in zip(pecas, posic)}
    lua_cor = saida / f"{nome}_cor_Colar.txt"
    if n_lut:
        escrever_lua_cor(lua_cor, clips, modelo)
    elif lua_cor.exists():
        lua_cor.unlink()
    caps, cenas = capitulos_e_cenas(clips, tl_pos)
    (saida / f"{nome}_capitulos.txt").write_text(
        ("\n".join(caps) if caps else "(vídeo curto demais para capítulos do YouTube)") + "\n", encoding="utf-8")
    (saida / f"{nome}_cenas.txt").write_text(
        f"# Férias AI — mudanças de cena (segundos na timeline). duracao={dur_final:.2f}\n"
        + "\n".join(f"{x:.2f}" for x in cenas) + "\n", encoding="utf-8")

    resumo = None
    if FAZER_RESUMO:
        log("[Montagem] A preparar o resumo curto (cortes na batida)...")
        try:
            resumo = fazer_resumo(clips, saida, nome)
        except Exception:
            log("aviso: resumo falhou\n" + traceback.format_exc())
    log("[Montagem] A gerar miniaturas...")
    try:
        minis = miniaturas(clips, destaques, saida, nome)
    except Exception:
        minis = {"clips": {}, "destaques": []}

    dur_orig = sum(c.dur for c in clips)  # só o material que entrou (verticais à parte)
    rel = [f"Relatório Férias AI — Montagem de {pasta.name}",
           f"Gerado: {datetime.now():%Y-%m-%d %H:%M}",
           f"Original: {tc(dur_orig)}  ->  Montagem: {tc(dur_final)}  ({100 * (1 - dur_final / dur_orig):.0f}% cortado)",
           f"Timeline: {tl_w}x{tl_h} @ {float(tl_fps):.3f} fps | giroscópio: {n_giro}/{len(clips)} clips | "
           f"luz: {'nó 2 (modelo DRX)' if modelo else 'incluída na LUT'}",
           f"Limiar de abanão usado: {lim_abanao:.2f} (ajuste {ABANAO_LIMIAR}; trepidação mediana do mergulho {np.median(treps):.2f})", ""]
    motivos = Counter()
    for c in todos_clips:
        if c.excluido:
            rel.append(f"{c.path.name}  {tc(c.dur)} -> 00:00  [excluído — {c.excluido}]")
            continue
        mantido = sum(tr.b - tr.a for tr in c.trechos)
        rel.append(f"{c.path.name}  {tc(c.dur)} -> {tc(mantido)}  [{len(c.trechos)} trecho(s)"
                   f"{', superfície' if c.superficie else ''}]")
        for ta, tb, mot in c.cortes:
            rel.append(f"    cortado {tc(ta)}–{tc(tb)}  ({mot})")
            for m in mot.split(", "):
                motivos[m] += tb - ta
        for tr in c.trechos:
            rel.append(f"    trecho {tc(tr.a)}–{tc(tr.b)}: {tr.classe} ({tr.razao})"
                       f"{'; ' + tr.info if tr.info else ''}{'; ' + tr.luz if tr.luz else ''}")
        if not c.trechos:
            rel.append("    clip inteiro fora da montagem")
    qual = [(m, v) for m, v in motivos.most_common() if m != "seleção (duração)"]
    rel += ["", "Cortes de qualidade: " + (", ".join(f"{m} {v / 60:.1f} min" for m, v in qual) or "nenhum")]
    rel += [f"Fora pela seleção (duração alvo {DURACAO_FILME_MIN:g} min): {retirado_selecao / 60:.1f} min"
            if DURACAO_FILME_MIN else "Fora pela seleção: nada (sem limite de duração)"]
    rel += [f"Destaques marcados: {len(destaques)}", "", "Capítulos (um por dia; com um só dia, um por parte):"]
    rel += ["  " + x for x in caps] or ["  (nenhum)"]
    if resumo:
        rel += ["", f"Resumo: {resumo['ficheiro']} — {tc(resumo['dur'])}, {resumo['planos']} planos de "
                    f"{resumo['plano_s']:.1f} s" + (f", música {resumo['musica']} ({resumo['bpm']} BPM)" if resumo['musica'] else "")]
    (saida / f"{nome}_relatorio.txt").write_text("\n".join(rel) + "\n", encoding="utf-8")

    # resumo para a interface (Férias AI Studio)
    import json
    resultado = {
        "nome": nome, "pasta_clips": str(pasta), "gerado": f"{datetime.now():%Y-%m-%d %H:%M}",
        "dur_original": dur_orig, "dur_final": dur_final, "fps": float(tl_fps), "resolucao": [tl_w, tl_h],
        "giroscopio": n_giro, "limiar_abanao": lim_abanao, "luz_no2": bool(modelo),
        "motivos": {m: round(v, 1) for m, v in motivos.items()},
        "ficheiros": {"filme": fcpxml.name, "filme_sem_dissolves": alt.name if DISSOLVE_S > 0 else None,
                      "cor": lua_cor.name if n_lut else None, "capitulos": f"{nome}_capitulos.txt",
                      "relatorio": f"{nome}_relatorio.txt"},
        "capitulos": caps, "resumo": resumo, "miniaturas": minis,
        "clips": [{"nome": c.path.name, "dur": c.dur, "superficie": c.superficie, "giro": c.giro is not None,
                   "excluido": c.excluido, "dia": c.dia, "bloco": c.bloco,
                   "trechos": [{"a": tr.a, "b": tr.b, "info": tr.info, "luz": tr.luz, "classe": tr.classe,
                                "razao": tr.razao} for tr in c.trechos],
                   "cortes": [{"a": a, "b": b, "motivo": m} for a, b, m in c.cortes]} for c in todos_clips],
        "destaques": [{"clip": c.path.name, "t": t} for c, t in destaques],
    }
    (saida / f"{nome}_resultado.json").write_text(json.dumps(resultado, ensure_ascii=False, indent=1), encoding="utf-8")

    log("")
    log("\n".join(rel))
    log("")
    log(f"[Montagem] Concluído em {time.time() - t0:.0f} s.")
    log(f"  1) Resolve: File → Import → Timeline… → {fcpxml.name}"
        + (f"  (se der erro: {alt.name})" if DISSOLVE_S > 0 else ""))
    if n_lut:
        log(f"  2) Cola {lua_cor.name} na Console Lua para aplicar cor e luz ({n_lut} trechos).")
    return 0


if __name__ == "__main__":
    _saida_log = SAIDA_PADRAO
    try:
        for _a in sys.argv[1:]:
            if _a.startswith("--saida="):
                _saida_log = Path(_a.split("=", 1)[1].strip('"'))
        rc = main(sys.argv[1:])
    except Exception:
        log("ERRO:\n" + traceback.format_exc())
        rc = 1
    try:
        _saida_log.mkdir(parents=True, exist_ok=True)
        (_saida_log / "registo_montagem.txt").write_text("\n".join(_log_lines) + "\n", encoding="utf-8")
    except Exception:
        pass
    sys.exit(rc)
