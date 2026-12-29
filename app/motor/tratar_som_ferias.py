"""
Férias AI — Tratamento de som (cópia adaptada do tratar_som.py do Mergulho AI Studio).

Com --classes=<nome>_classes.json (escrito pela montagem), o som muda de regime ao longo do filme:
  subaquático     : respiração do regulador atenuada, música MUSICA_ABAIXO_SUB_LU abaixo do natural
  terra/superfície: sem atenuação de respiração, música MUSICA_ABAIXO_TERRA_LU abaixo e ainda
                    DUCKING_DB mais baixa quando o som natural sobe (vozes, risos…)
Se a duração do áudio não bater com a montagem, avisa e trata tudo como subaquático (como antes).


Entrada : o ficheiro de som/vídeo mais recente na pasta "2 - Som"
          (.wav, .mov, .mp4, .m4a, .mp3 — exportado do Resolve com Linear PCM)
Música  : opcional — ficheiros .mp3/.wav/.flac em  "2 - Som\\musica"
Saída   : "2 - Som\\<nome>_relax.wav"  (WAV 24-bit, para importar no Resolve)

Cadeia de processamento:
  1. Corta graves de ruído/vibração (< 60 Hz)
  2. Suaviza a respiração do regulador: deteta as rajadas de bolhas/expiração
     acima do som de fundo e baixa-as até MAX_REDUCAO_RESPIRACAO_DB
  3. Suaviza agudos/chiado (high-shelf a partir de 5 kHz)
  3b. Compressor suave nas rajadas fortes (antes de subir o volume)
  4. Mistura música ambiente (escolhe as faixas mais calmas e troca nas mudanças de cena)
  5. Normaliza o volume (LUFS) e limita os picos

Uso:  python tratar_som.py [--sem-musica] [ficheiro.wav]
"""

from __future__ import annotations

import sys
import time
import traceback
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ══ AJUSTES (podes mudar estes valores) ══════════════════════════════════════
VOLUME_FINAL_LUFS          = -16.0  # volume global (-14 = volume "YouTube"; -18 = mais calmo)
PICO_MAXIMO_DB             = -1.5   # teto dos picos
CORTE_GRAVES_HZ            = 60     # corta ruído abaixo disto
SUAVIZAR_AGUDOS_DB         = -4.0   # redução dos agudos acima de 5 kHz (0 = desligado)
LIMIAR_RESPIRACAO_DB       = 5.0    # quanto acima do fundo conta como "rajada"
MAX_REDUCAO_RESPIRACAO_DB  = 9.0    # redução máxima de cada respiração (0 = desligado)
MUSICA_ABAIXO_DO_NATURAL_LU = 9.0   # música fica X LU abaixo do som natural
MUSICA_CROSSFADE_S         = 4.0    # transição entre músicas
MUSICA_MODO                = "calma"  # "calma" = escolhe as faixas mais calmas e coerentes; "todas" = todas por ordem
                                      #  (ficheiros começados por número, ex. "01_...", são sempre usados por essa ordem)
MUSICA_TROCAR_NAS_CENAS    = True   # muda de música numa mudança de cena (usa o *_cenas.txt da Montagem)
MUSICA_JANELA_CENA_S       = 45.0   # pode terminar uma música até X s mais cedo para coincidir com a cena
COMPRESSOR_RATIO           = 2.5    # comprime as rajadas fortes ANTES de subir o volume (1 = desligado)
COMPRESSOR_ACIMA_DB        = 6.0    # começa a comprimir X dB acima do nível típico do som natural
COMPRESSOR_MAX_DB          = 8.0    # redução máxima do compressor
FADE_INICIO_S, FADE_FIM_S  = 3.0, 8.0
# Férias: regimes de som
MUSICA_ABAIXO_SUB_LU       = 9.0    # música abaixo do natural nos trechos subaquáticos
MUSICA_ABAIXO_TERRA_LU     = 18.0   # música abaixo do natural em terra/superfície
DUCKING_DB                 = 6.0    # ainda mais baixa quando o som natural sobe (vozes, risos…)
DUCKING_ATAQUE_S           = 0.2
DUCKING_RELAX_S            = 1.0
TRANSICAO_REGIME_S         = 1.0
TOLERANCIA_DURACAO_S       = 1.0    # diferença máxima entre o áudio exportado e a montagem
# ═════════════════════════════════════════════════════════════════════════════

# Pasta de trabalho: passada pelo .bat ("2 - Som"); por omissão a pasta irmã "2 - Som"
_dirs = [a for a in sys.argv[1:] if not a.startswith("--") and Path(a).is_dir()]
AUDIO_DIR = Path(_dirs[0]).resolve() if _dirs else Path(__file__).resolve().parent.parent / "2 - Som"
MUSICA_DIR = AUDIO_DIR / "musica"
LOG_FILE = AUDIO_DIR / "registo_som.txt"
CENAS_DIR = None        # pasta com o *_cenas.txt (por omissão: pasta irmã "4 - Montagem")
INFO = {}               # resumo para o Férias AI Studio
FRAME_S = 0.01          # resolução de análise: 10 ms
BLOCO_S = 10.0          # processa em blocos de 10 s (ficheiros de horas sem esgotar memória)

_log_fh = None


def log(msg: str = "") -> None:
    global _log_fh
    print(msg, flush=True)
    try:
        if _log_fh is None:
            _log_fh = open(LOG_FILE, "w", encoding="utf-8")
        _log_fh.write(msg + "\n")
        _log_fh.flush()
    except Exception:
        pass


try:
    import numpy as np
    import soundfile as sf
    from scipy import signal
    from scipy.ndimage import percentile_filter, minimum_filter1d
except Exception as e:  # pragma: no cover
    log(f"ERRO: falta uma biblioteca ({e}).")
    log("Instala com:  python -m pip install numpy scipy soundfile")
    sys.exit(1)


# ── Filtros ─────────────────────────────────────────────────────────────────
def _shelf(fs, fc, gain_db, q=1 / np.sqrt(2)):
    A = 10 ** (gain_db / 40)
    w0 = 2 * np.pi * fc / fs
    cw, alpha = np.cos(w0), np.sin(w0) / (2 * q)
    sa = 2 * np.sqrt(A) * alpha
    b = [A * ((A + 1) + (A - 1) * cw + sa), -2 * A * ((A - 1) + (A + 1) * cw), A * ((A + 1) + (A - 1) * cw - sa)]
    a = [(A + 1) - (A - 1) * cw + sa, 2 * ((A - 1) - (A + 1) * cw), (A + 1) - (A - 1) * cw - sa]
    return signal.tf2sos(np.array(b) / a[0], np.array(a) / a[0])


def _highpass(fs, fc, q):
    w0 = 2 * np.pi * fc / fs
    cw, alpha = np.cos(w0), np.sin(w0) / (2 * q)
    b = [(1 + cw) / 2, -(1 + cw), (1 + cw) / 2]
    a = [1 + alpha, -2 * cw, 1 - alpha]
    return signal.tf2sos(np.array(b) / a[0], np.array(a) / a[0])


def k_weighting(fs):  # ITU-R BS.1770
    return np.vstack([_shelf(fs, 1500.0, 4.0), _highpass(fs, 38.0, 0.5)])


class Filtro:
    """sosfilt com estado entre blocos (multi-canal)."""

    def __init__(self, sos, canais):
        self.sos = sos
        self.zi = np.zeros((sos.shape[0], 2, canais))

    def __call__(self, x):
        y, self.zi = signal.sosfilt(self.sos, x, axis=0, zi=self.zi)
        return y


def lufs_de_frames(ms_frames: np.ndarray) -> float:
    """Loudness integrada (gated) a partir de energia K-weighted por frame de 100 ms."""
    if len(ms_frames) < 4:
        return -70.0
    blocos = np.convolve(ms_frames, np.ones(4) / 4, mode="valid")  # 400 ms, passo 100 ms
    L = -0.691 + 10 * np.log10(np.maximum(blocos, 1e-12))
    g = blocos[L > -70]
    if len(g) == 0:
        return -70.0
    rel = -0.691 + 10 * np.log10(g.mean()) - 10
    g2 = blocos[(L > -70) & (L > rel)]
    return float(-0.691 + 10 * np.log10(g2.mean())) if len(g2) else -70.0


def frames_para_amostras(curva: np.ndarray, inicio: int, n: int, hop: int) -> np.ndarray:
    pos = (np.arange(inicio, inicio + n) / hop) - 0.5
    return np.interp(pos, np.arange(len(curva)), curva).astype(np.float32)


# ── Música ──────────────────────────────────────────────────────────────────
def analisar_faixa(f: Path) -> dict | None:
    """Duração e 'energia' de uma faixa (ritmo/ataques, brilho, percussão) — independente do volume."""
    try:
        x, sr = sf.read(str(f), dtype="float32", always_2d=True)
    except Exception as e:
        log(f"  aviso: não consegui ler {f.name} ({e}) — converte-o para WAV")
        return None
    dur = len(x) / sr
    m = x.mean(axis=1)
    from math import gcd
    gg = gcd(int(sr), 11025)
    m = signal.resample_poly(m, 11025 // gg, int(sr) // gg).astype(np.float32)
    _, _, Z = signal.stft(m, fs=11025, nperseg=1024, noverlap=512)
    mag = np.abs(Z) + 1e-6
    energia = mag.sum(axis=0)
    ok = energia > np.percentile(energia, 20)                      # ignora silêncios
    lm = np.log(mag)
    fluxo = np.maximum(0, np.diff(lm, axis=1)).mean(axis=0)[ok[1:]]
    freqs = np.linspace(0, 11025 / 2, mag.shape[0])
    centroide = ((mag * freqs[:, None]).sum(0) / energia)[ok]
    return {"dur": dur, "fluxo": float(fluxo.mean()), "perc": float(fluxo.std() / (fluxo.mean() + 1e-9)),
            "brilho": float(np.median(centroide))}


def escolher_musicas(fich: list[Path], dur_necessaria: float, modo: str | None = None) -> list[tuple[Path, float]]:
    """modo "calma" (mergulho) = as mais calmas; "media" (férias em terra) = energia entre os percentis 30 e 75."""
    modo = modo or MUSICA_MODO
    import json
    cache_f = MUSICA_DIR / "_analise_musica.json"
    try:
        cache = json.loads(cache_f.read_text(encoding="utf-8"))
    except Exception:
        cache = {}
    info = {}
    for f in fich:
        chave = f"{f.name}|{f.stat().st_size}|{int(f.stat().st_mtime)}"
        if chave not in cache:
            a = analisar_faixa(f)
            if a is None:
                continue
            cache[chave] = a
        info[f] = cache[chave]
    try:
        cache_f.write_text(json.dumps(cache, indent=0), encoding="utf-8")
    except Exception:
        pass
    fich = [f for f in fich if f in info and info[f]["dur"] > 3 * MUSICA_CROSSFADE_S]
    if not fich:
        return []
    numeradas = [f for f in fich if f.name[:1].isdigit()]
    if numeradas:
        log(f"  música: ordem manual ({len(numeradas)} faixas numeradas)")
        return [(f, 0.0) for f in sorted(numeradas)]
    if modo not in ("calma", "media") or len(fich) < 3:
        return [(f, 0.0) for f in fich]
    # energia = soma de z-scores (mais ataques, mais brilho, mais percussão = mais energia)
    M = np.array([[info[f]["fluxo"], info[f]["brilho"], info[f]["perc"]] for f in fich])
    Z = (M - M.mean(0)) / (M.std(0) + 1e-9)
    energ = Z @ np.array([1.0, 0.7, 0.6])
    if modo == "media":
        lo, hi = np.percentile(energ, [30, 75])
        meio = np.median(energ)
        dentro = [i for i in np.argsort(np.abs(energ - meio)) if lo <= energ[i] <= hi]
        fora = [i for i in np.argsort(np.abs(energ - meio)) if i not in dentro]
        escolhidas, tot = [], 0.0
        for i in dentro + fora:
            if tot >= dur_necessaria * 1.15 and escolhidas:
                break
            if i in fora and tot >= dur_necessaria * 0.6:
                break
            escolhidas.append(int(i))
            tot += info[fich[i]]["dur"]
        rest, seq = escolhidas[1:], [escolhidas[0]]
        while rest:
            j = min(rest, key=lambda k: np.linalg.norm(Z[k] - Z[seq[-1]]))
            seq.append(j)
            rest.remove(j)
        return [(fich[i], float(energ[i])) for i in seq]
    ordem = list(np.argsort(energ))
    escolhidas, tot = [], 0.0
    for i in ordem:
        if tot >= dur_necessaria * 1.15 and len(escolhidas) >= 1:
            break
        if energ[i] > np.percentile(energ, 70) and tot >= dur_necessaria * 0.6:
            break                                  # não usar as mais agitadas se já há quase o suficiente
        escolhidas.append(i)
        tot += info[fich[i]]["dur"]
    # ordem: cadeia de vizinhos mais parecidos, a partir da mais calma -> transições suaves
    rest, seq = escolhidas[1:], [escolhidas[0]]
    while rest:
        j = min(rest, key=lambda k: np.linalg.norm(Z[k] - Z[seq[-1]]))
        seq.append(j)
        rest.remove(j)
    return [(fich[i], float(energ[i])) for i in seq]


def ler_cenas(total_s: float) -> list[float]:
    pasta = Path(CENAS_DIR) if CENAS_DIR else AUDIO_DIR.parent / "4 - Montagem"
    if not MUSICA_TROCAR_NAS_CENAS or not pasta.exists():
        return []
    for f in sorted(pasta.glob("*_cenas.txt"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            linhas = f.read_text(encoding="utf-8").splitlines()
            m = [l for l in linhas if "duracao=" in l]
            dur = float(m[0].split("duracao=")[1]) if m else None
            if dur is None or abs(dur - total_s) > max(3.0, 0.01 * total_s):
                continue
            cenas = [float(l) for l in linhas if l.strip() and not l.startswith("#")]
            log(f"  música: troca nas cenas de {f.name} ({len(cenas)} mudanças de cena)")
            INFO["cenas"] = len(cenas)
            return cenas
        except Exception:
            continue
    return []


class Musica:
    """Lista de faixas com crossfades; troca de faixa nas mudanças de cena; carrega as faixas só quando precisa."""

    def __init__(self, ficheiros, fs, canais, total, cenas=None, modo=None):
        self.fs, self.canais, self.xf = fs, canais, int(MUSICA_CROSSFADE_S * fs)
        escolhidas = escolher_musicas(ficheiros, total / fs, modo)
        if not escolhidas:
            raise ValueError("nenhuma música utilizável")
        self.cache: dict = {}
        durs = {}
        for f, _ in escolhidas:
            try:
                durs[f] = int(sf.info(str(f)).duration * fs)
            except Exception:
                durs[f] = None
        cen = sorted(int(c * fs) for c in (cenas or []))
        self.agenda = []          # (ficheiro, inicio, fim) em amostras da timeline
        t, k = 0, 0
        while t < total and k < 500:
            f, en = escolhidas[k % len(escolhidas)]
            L = durs.get(f) or 0
            if L <= 3 * self.xf:
                k += 1
                if k > 3 * len(escolhidas):
                    break
                continue
            fim = t + L
            janela = [b for b in cen if fim - MUSICA_JANELA_CENA_S * fs <= b + self.xf // 2 <= fim
                      and b - t > 60 * fs]
            if janela:
                fim = janela[-1] + self.xf // 2
            self.agenda.append((f, t, fim))
            INFO.setdefault("musicas", []).append({"nome": f.name, "ini": t / fs, "fim": fim / fs,
                                                    "energia": en, "cena": bool(janela)})
            if k < len(escolhidas):
                log(f"  música: {f.name} ({L / fs / 60:.1f} min" + (f", energia {en:+.1f}" if en else "") +
                    (", termina numa mudança de cena" if janela else "") + ")")
            t = fim - self.xf
            k += 1
        if not self.agenda:
            raise ValueError("nenhuma música utilizável")

    def _faixa(self, f):
        if f not in self.cache:
            x, sr = sf.read(str(f), dtype="float32", always_2d=True)
            if sr != self.fs:
                from math import gcd
                gg = gcd(int(sr), int(self.fs))
                x = signal.resample_poly(x, self.fs // gg, sr // gg, axis=0).astype(np.float32)
            c = self.canais
            x = x[:, :c] if x.shape[1] >= c else np.repeat(x[:, :1], c, axis=1)
            x *= np.float32(10 ** ((-23 - medir_lufs_array(x, self.fs)) / 20))     # todas niveladas a -23 LUFS
            self.cache[f] = x
        return self.cache[f]

    def get(self, a, n):
        out = np.zeros((n, self.canais), dtype=np.float32)
        usados = set()
        for i, (f, ini, fim) in enumerate(self.agenda):
            if fim <= a or ini >= a + n:
                continue
            x = self._faixa(f)
            usados.add(f)
            s0, s1 = max(a, ini), min(a + n, fim)
            idx = np.arange(s0, s1)
            src = idx - ini
            ok = src < len(x)
            seg = np.zeros((len(idx), self.canais), dtype=np.float32)
            seg[ok] = x[src[ok]]
            env = np.ones(len(idx), dtype=np.float32)
            if i > 0:
                env = np.minimum(env, np.clip((idx - ini) / self.xf, 0, 1))
            if i < len(self.agenda) - 1:
                env = np.minimum(env, np.clip((fim - idx) / self.xf, 0, 1))
            out[s0 - a: s1 - a] += seg * env[:, None]
        for f in list(self.cache):            # liberta memória das faixas que já acabaram
            if f not in usados and all(fim <= a or ini > a + n for ff, ini, fim in self.agenda if ff == f):
                del self.cache[f]
        return out


def medir_lufs_array(x, fs):
    y = signal.sosfilt(k_weighting(fs), x, axis=0)
    hop = int(0.1 * fs)
    n = len(y) // hop
    ms = (y[: n * hop] ** 2).reshape(n, hop, -1).mean(axis=1).sum(axis=1)
    return lufs_de_frames(ms)


# ── Processamento ───────────────────────────────────────────────────────────
EXT_ENTRADA = (".wav", ".flac", ".mov", ".mp4", ".m4a", ".mp3", ".aac", ".mxf")


def ler_classes(caminho: Path) -> dict | None:
    import json
    try:
        d = json.loads(Path(caminho).read_text(encoding="utf-8"))
        if not d.get("intervalos") or "duracao" not in d:
            return None
        return d
    except Exception:
        return None


def _rampa_limitada(alvo: np.ndarray, desce: float, sobe: float) -> np.ndarray:
    """Segue o alvo, mas sem descer mais do que `desce` nem subir mais do que `sobe` por frame."""
    out = np.empty_like(alvo)
    v = float(alvo[0]) if len(alvo) else 0.0
    for i, a in enumerate(alvo):
        v = max(a, v - desce) if a < v else min(a, v + sobe)
        out[i] = v
    return out


def curvas_regime(classes: dict, n_frames: int, frame_s: float) -> tuple[np.ndarray, np.ndarray]:
    """Ganho da música (dB, relativo ao som natural) e respiração ligada/desligada, por frame."""
    t = (np.arange(n_frames) + 0.5) * frame_s
    base = np.full(n_frames, -MUSICA_ABAIXO_SUB_LU, dtype=np.float64)
    resp = np.ones(n_frames, dtype=bool)
    duck = np.zeros(n_frames, dtype=np.float64)
    for iv in classes.get("intervalos", []):
        m = (t >= iv["ini"]) & (t < iv["fim"])
        if iv["classe"] != "subaquatico":
            base[m] = -MUSICA_ABAIXO_TERRA_LU
            resp[m] = False
            for a, b in iv.get("som_forte", iv.get("fala", [])):
                duck[(t >= a) & (t < b)] = -DUCKING_DB
    k = max(1, int(round(TRANSICAO_REGIME_S / frame_s)))
    base = np.convolve(np.pad(base, (k // 2, k - 1 - k // 2), mode="edge"), np.ones(k) / k, mode="valid")
    duck = _rampa_limitada(duck, DUCKING_DB * frame_s / DUCKING_ATAQUE_S, DUCKING_DB * frame_s / DUCKING_RELAX_S)
    return base + duck, resp


def escolher_entrada(args):
    for a in args:
        if not a.startswith("--") and Path(a).is_file():
            return Path(a)
    cands = [p for p in AUDIO_DIR.iterdir()
             if p.is_file() and p.suffix.lower() in EXT_ENTRADA
             and not p.stem.endswith("_relax") and not p.stem.startswith("_temp_")]
    if not cands:
        return None
    return max(cands, key=lambda p: p.stat().st_mtime)


def converter_para_wav(origem: Path) -> Path:
    """Extrai o som de .mov/.mp4/.m4a/.mp3 para WAV temporário (usa o ffmpeg do pacote imageio-ffmpeg)."""
    import subprocess
    try:
        import imageio_ffmpeg
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        raise RuntimeError("Para ler .mov/.mp4/.mp3 instala:  python -m pip install imageio-ffmpeg")
    destino = origem.with_name(f"_temp_{origem.stem}.wav")
    log(f"[Som] A extrair o som de {origem.name}...")
    r = subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(origem), "-vn",
                        "-acodec", "pcm_s24le", "-ar", "48000", str(destino)],
                       capture_output=True, text=True)
    if r.returncode != 0 or not destino.exists():
        raise RuntimeError(f"ffmpeg falhou: {r.stderr.strip()[-500:]}")
    return destino


def main(args):
    t0 = time.time()
    original = escolher_entrada(args)
    if original is None or not original.exists():
        log(f"ERRO: não encontrei nenhum ficheiro de som/vídeo em {AUDIO_DIR}")
        log("Exporta primeiro o som da timeline do Resolve para essa pasta (ver README).")
        return 1
    saida = original.with_name(original.stem + "_relax.wav")
    temp = None
    if original.suffix.lower() in (".wav", ".flac"):
        try:
            sf.info(str(original))
            entrada = original
        except Exception:
            entrada = temp = converter_para_wav(original)
    else:
        entrada = temp = converter_para_wav(original)
    try:
        return _processar_ficheiro(entrada, saida, args, t0)
    finally:
        if temp is not None:
            try:
                temp.unlink()
            except Exception:
                pass


def _processar_ficheiro(entrada: Path, saida: Path, args, t0) -> int:

    info = sf.info(str(entrada))
    fs, canais, total = info.samplerate, info.channels, info.frames
    hop = int(round(FRAME_S * fs))
    bloco = int(BLOCO_S * fs) // hop * hop
    nframes = int(np.ceil(total / hop))
    log(f"[Som] Entrada : {saida.stem[:-6]}  ({total / fs / 60:.1f} min, {fs} Hz, {canais} canais)")

    classes = None
    arg_cls = next((a.split("=", 1)[1].strip('"') for a in args if a.startswith("--classes=")), None)
    if arg_cls:
        classes = ler_classes(Path(arg_cls))
        if classes is not None and abs(classes["duracao"] - total / fs) > TOLERANCIA_DURACAO_S:
            log(f"AVISO: o áudio exportado não bate com a montagem ({total / fs:.1f} s vs {classes['duracao']:.1f} s) "
                f"— som tratado sem ducking nem regimes.")
            INFO["aviso"] = "duracao"
            # férias: na dúvida, proteger as vozes (sem atenuação de respiração, música discreta)
            classes = {"duracao": total / fs, "intervalos": [{"ini": 0.0, "fim": total / fs + 1,
                                                              "classe": "terra", "som_forte": []}], "_fallback": True}
    INFO["regimes"] = classes is not None and not classes.get("_fallback")
    if classes is not None:
        curva_mus, resp_on = curvas_regime(classes, nframes, hop / fs)
        log(f"[Som] Regimes por classe: {len(classes['intervalos'])} trechos "
            f"({100 * (~resp_on).mean():.0f}% do tempo em terra/superfície)")
    else:
        curva_mus = np.full(nframes, -MUSICA_ABAIXO_SUB_LU, dtype=np.float32)
        resp_on = np.ones(nframes, dtype=bool)

    sos_hp = _highpass(fs, CORTE_GRAVES_HZ, 0.707)
    sos_band = signal.butter(2, [400, 5000], btype="bandpass", fs=fs, output="sos")
    sos_hs = _shelf(fs, 5000.0, SUAVIZAR_AGUDOS_DB) if SUAVIZAR_AGUDOS_DB else None
    sos_k = k_weighting(fs)

    # ── Passo 1: análise da respiração (energia na banda 400–5000 Hz) ───────
    log("[Som] 1/3 A analisar respiração...")
    fb = Filtro(sos_band, canais)
    fl = Filtro(sos_hp, canais)
    banda_db = np.empty(nframes, dtype=np.float32)
    largo_db = np.empty(nframes, dtype=np.float32)
    k = 0
    for x in sf.blocks(str(entrada), blocksize=bloco, dtype="float32", always_2d=True):
        n = int(np.ceil(len(x) / hop))
        pad = np.zeros((n * hop - len(x), canais), dtype=np.float32)
        for filtro, destino in ((fb, banda_db), (fl, largo_db)):
            y = filtro(x)
            e = (np.concatenate([y, pad]) ** 2).reshape(n, hop, canais).mean(axis=(1, 2))
            destino[k:k + n] = 10 * np.log10(e + 1e-12)
        k += n

    # Fundo = percentil 30 numa janela de ~10 s (calculado em frames de 100 ms)
    g = 10
    m = len(banda_db) // g
    coarse = banda_db[: m * g].reshape(m, g).mean(axis=1) if m else banda_db[:1]
    fundo_c = percentile_filter(coarse, 30, size=101, mode="nearest")
    fundo = np.interp(np.arange(nframes) / g, np.arange(len(fundo_c)), fundo_c)
    excesso = banda_db - (fundo + LIMIAR_RESPIRACAO_DB)
    reducao = np.clip(excesso * 0.75, 0, MAX_REDUCAO_RESPIRACAO_DB) * resp_on[: len(excesso)]
    # suavizar: ataque ~20 ms, libertação ~300 ms
    att, rel = np.exp(-1 / 2.0), np.exp(-1 / 30.0)
    r = np.empty_like(reducao)
    s = 0.0
    for i, v in enumerate(reducao):
        s = att * s + (1 - att) * v if v > s else rel * s + (1 - rel) * v
        r[i] = s
    ativo = r > 1.0
    log(f"      respiração atenuada em {100 * ativo.mean():.0f}% do tempo "
        f"(média {r[ativo].mean() if ativo.any() else 0:.1f} dB, máx {r.max():.1f} dB)")

    # Compressor suave sobre o som já sem respiração (nível RMS ~50 ms)
    if COMPRESSOR_RATIO > 1:
        nivel = 10 * np.log10(np.convolve(10 ** ((largo_db - r) / 10), np.ones(5) / 5, mode="same") + 1e-12)
        audivel = nivel[nivel > -70]
        limiar = (np.median(audivel) if len(audivel) else -40) + COMPRESSOR_ACIMA_DB
        alvo = np.minimum(np.maximum(0, nivel - limiar) * (1 - 1 / COMPRESSOR_RATIO), COMPRESSOR_MAX_DB)
        att_c, rel_c = np.exp(-1 / 1.0), np.exp(-1 / 25.0)      # ataque 10 ms, libertação 250 ms
        comp = np.empty_like(alvo)
        s = 0.0
        for i, v in enumerate(alvo):
            s = att_c * s + (1 - att_c) * v if v > s else rel_c * s + (1 - rel_c) * v
            comp[i] = s
        ac = comp > 1.0
        log(f"      compressor ativo em {100 * ac.mean():.0f}% do tempo (máx {comp.max():.1f} dB)")
        r = r + comp
    ganho_resp = (10 ** (-r / 20)).astype(np.float32)

    # ── Música ───────────────────────────────────────────────────────────────
    musica = None
    if "--sem-musica" not in args and MUSICA_DIR.exists():
        fich = sorted(p for p in MUSICA_DIR.iterdir() if p.suffix.lower() in (".mp3", ".wav", ".flac", ".ogg"))
        if fich:
            try:
                log("[Som] A escolher música...")
                modo = "media" if classes is not None and (~resp_on).mean() > 0.5 else None
                musica = Musica(fich, fs, canais, total, ler_cenas(total / fs), modo)
            except Exception as e:
                log(f"  aviso: música ignorada ({e})")
    if musica is None:
        log("[Som] Sem música (só som natural).")

    def processar(medir_natural: bool, ganho_musica: float, ganho_final: np.ndarray | None, escrever=None):
        """ganho_musica = ganho de referência (música ao nível do natural); a curva por regime vai por cima."""
        fhp, fhs = Filtro(sos_hp, canais), Filtro(sos_hs, canais) if sos_hs is not None else None
        fk_nat, fk_mix = Filtro(sos_k, canais), Filtro(sos_k, canais)
        hop100 = int(0.1 * fs)
        ms_nat, ms_mix, picos = [], [], np.zeros(nframes, dtype=np.float32)
        pos = 0
        fade_in, fade_out = int(FADE_INICIO_S * fs), int(FADE_FIM_S * fs)
        for x in sf.blocks(str(entrada), blocksize=bloco, dtype="float32", always_2d=True):
            n = len(x)
            y = fhp(x)
            if fhs is not None:
                y = fhs(y)
            y = y * frames_para_amostras(ganho_resp, pos, n, hop)[:, None]
            if medir_natural:
                kk = fk_nat(y)
                nb = n // hop100
                ms_nat.extend((kk[: nb * hop100] ** 2).reshape(nb, hop100, -1).mean(axis=1).sum(axis=1))
            if musica is not None and ganho_musica > 0:
                mu = musica.get(pos, n) * (np.float32(ganho_musica) * frames_para_amostras(curva_lin, pos, n, hop))[:, None]
                idx = np.arange(pos, pos + n)
                env = np.minimum(1, np.minimum(idx / max(fade_in, 1), (total - idx) / max(fade_out, 1)))
                y = y + mu * env[:, None].astype(np.float32)
            kk = fk_mix(y)
            nb = n // hop100
            ms_mix.extend((kk[: nb * hop100] ** 2).reshape(nb, hop100, -1).mean(axis=1).sum(axis=1))
            nf = int(np.ceil(n / hop))
            pad = np.zeros((nf * hop - n, canais), dtype=np.float32)
            picos[pos // hop: pos // hop + nf] = np.abs(np.concatenate([y, pad])).reshape(nf, hop, canais).max(axis=(1, 2))
            if escrever is not None:
                escrever.write(np.clip(y * frames_para_amostras(ganho_final, pos, n, hop)[:, None], -1, 1))
            pos += n
        return np.array(ms_nat), np.array(ms_mix), picos

    curva_lin = (10 ** (curva_mus / 20)).astype(np.float32)

    # ── Passo 2: medir volume ───────────────────────────────────────────────
    log("[Som] 2/3 A medir volume...")
    ms_nat, _, _ = processar(True, 0.0, None)
    lufs_nat = lufs_de_frames(ms_nat)
    g_mus = 0.0
    if musica is not None:
        # música nivelada a -23 LUFS -> pôr X LU abaixo do natural
        g_mus = 10 ** ((lufs_nat - (-23)) / 20)          # nível do natural; a curva baixa X LU por regime
    _, ms_mix, picos = processar(False, g_mus, None)
    lufs_mix = lufs_de_frames(ms_mix)
    log(f"      som natural tratado: {lufs_nat:.1f} LUFS | mistura: {lufs_mix:.1f} LUFS")

    # ganho final + limitador (olha 50 ms à frente, liberta em ~200 ms)
    g_total = 10 ** ((VOLUME_FINAL_LUFS - lufs_mix) / 20)
    teto = 10 ** (PICO_MAXIMO_DB / 20)
    lim = np.minimum(1.0, teto / np.maximum(picos * g_total, 1e-9))
    lim = minimum_filter1d(lim, size=11, mode="nearest")
    rel = np.exp(-1 / 20.0)
    out = np.empty_like(lim)
    s = 1.0
    for i, v in enumerate(lim):
        s = v if v < s else rel * s + (1 - rel) * v
        out[i] = s
    out = np.minimum(out, lim)
    ganho_final = (g_total * out).astype(np.float32)
    log(f"      ganho aplicado {20 * np.log10(g_total):+.1f} dB; limitador ativo em {100 * (out < 0.99).mean():.1f}% do tempo")

    # ── Passo 3: escrever ───────────────────────────────────────────────────
    log("[Som] 3/3 A escrever ficheiro final...")
    with sf.SoundFile(str(saida), "w", samplerate=fs, channels=canais, subtype="PCM_24") as w:
        processar(False, g_mus, ganho_final, escrever=w)

    INFO.update({"entrada": entrada.name, "saida": saida.name, "dur": total / fs, "lufs_natural": lufs_nat,
                 "lufs_final": VOLUME_FINAL_LUFS, "ganho_db": float(20 * np.log10(g_total)),
                 "limitador_pct": float(100 * (out < 0.99).mean()), "respiracao_pct": float(100 * ativo.mean()),
                 "segundos": time.time() - t0})
    try:
        import json
        saida.with_suffix(".json").write_text(json.dumps(INFO, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass
    log(f"[Som] Concluído em {time.time() - t0:.0f} s -> {saida}")
    log("      Importa este ficheiro no Resolve (ver README, secção Som).")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:
        log("ERRO:\n" + traceback.format_exc())
        sys.exit(1)
