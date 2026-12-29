"""
Férias AI Studio (cópia adaptada do Mergulho AI Studio) — aplicação única com interface para todo o fluxo:
Projeto → Montagem (cortes, cor, luz, resumo) → Resolve → Som → Publicar.

Arranque: "Abrir Ferias AI Studio.bat"  (abre uma janela de app do Edge ou o browser).
O servidor só escuta em 127.0.0.1 e fecha sozinho uns minutos depois de fechares a janela.
"""

from __future__ import annotations

import io
import json
import mimetypes
import os
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

APP = Path(__file__).resolve().parent
RAIZ = APP.parent
MOTOR = APP / "motor"
PROJETOS = RAIZ / "Projetos"
CONFIG_F = RAIZ / "config.json"
REGISTO = RAIZ / "registo_studio.txt"
sys.path.insert(0, str(MOTOR))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def registo(msg: str) -> None:
    try:
        with open(REGISTO, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


# ── Configuração ────────────────────────────────────────────────────────────
def config_padrao() -> dict:
    mus = RAIZ.parent / "2 - Som" / "musica"          # biblioteca de música do Mergulho AI, se existir
    drx = RAIZ.parent / "1 - Cor" / "MergulhoAI_modelo.drx"
    return {"pasta_musica": str(mus if mus.exists() else RAIZ / "Musica"),
            "modelo_drx": str(drx) if drx.exists() else str(RAIZ / "Modelo" / "FeriasAI_modelo.drx"),
            "ultima_pasta_clips": ""}


def ler_config() -> dict:
    c = config_padrao()
    try:
        c.update(json.loads(CONFIG_F.read_text(encoding="utf-8")))
    except Exception:
        pass
    return c


def gravar_config(c: dict) -> None:
    CONFIG_F.write_text(json.dumps(c, ensure_ascii=False, indent=1), encoding="utf-8")


# ── Trabalhos em segundo plano ──────────────────────────────────────────────
class Trabalho:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset("")

    def reset(self, tipo: str, projeto: str = ""):
        self.tipo, self.projeto = tipo, projeto
        self.ativo = False
        self.etapa = ""
        self.progresso = 0.0
        self.linhas: list[str] = []
        self.erro = None
        self.inicio = time.time()
        self.fim = None

    def estado(self) -> dict:
        return {"tipo": self.tipo, "projeto": self.projeto, "ativo": self.ativo, "etapa": self.etapa,
                "progresso": round(self.progresso, 1), "linhas": self.linhas[-250:], "erro": self.erro,
                "segundos": round((self.fim or time.time()) - self.inicio)}


JOB = Trabalho()
ULTIMO_PING = [time.time()]
PING_RECEBIDO = [False]

_padroes: dict[str, dict] = {}


def modulo(nome: str):
    """Importa o motor uma vez e guarda os AJUSTES originais para os repor em cada execução."""
    import importlib
    m = importlib.import_module(nome)
    if nome not in _padroes:
        _padroes[nome] = {k: getattr(m, k) for k in dir(m) if k.isupper() and not k.startswith("_")}
    for k, v in _padroes[nome].items():
        setattr(m, k, v)
    return m


AJUSTES_MONTAGEM = {"DURACAO_FILME_MIN": float, "AGUA_CIANO_PARA_AZUL_SUPERFICIE": float, "ABANAO_LIMIAR": float, "VIRAGEM_LIMIAR": float, "MIN_MORTO_MEIO_S": float,
                    "MAX_CORTE_CLIP": float, "DISSOLVE_S": float, "VAZIO_PERCENTIL": float,
                    "SUAVIZAR_COR": float, "CORRIGIR_LUZ": bool, "LUZ_ALVO": float, "CONTRASTE_ALVO": float,
                    "AGUA_CIANO_PARA_AZUL": float, "FAZER_RESUMO": bool, "RESUMO_S": float,
                    "RESUMO_MUSICA": str, "USAR_GIROSCOPIO": bool, "GERAR_LUTS": bool}
AJUSTES_SOM = {"VOLUME_FINAL_LUFS": float, "MUSICA_ABAIXO_SUB_LU": float, "MUSICA_ABAIXO_TERRA_LU": float,
               "DUCKING_DB": float, "MAX_REDUCAO_RESPIRACAO_DB": float,
               "COMPRESSOR_RATIO": float, "MUSICA_MODO": str, "MUSICA_TROCAR_NAS_CENAS": bool,
               "SUAVIZAR_AGUDOS_DB": float}


def aplicar(m, ajustes: dict, permitidos: dict):
    for k, v in (ajustes or {}).items():
        if k in permitidos:
            try:
                setattr(m, k, permitidos[k](v) if permitidos[k] is not bool else bool(v))
            except Exception:
                pass


def nome_seguro(s: str) -> str:
    return re.sub(r"[^\w\- ]+", "_", s).strip(" _") or "Ferias"


def correr_montagem(pasta: str, projeto: str, ajustes: dict):
    JOB.reset("montagem", projeto)
    JOB.ativo = True
    try:
        m = modulo("montar_ferias")
        cfg = ler_config()
        m.MUSICA_DIR = Path(cfg["pasta_musica"])
        drx = Path(cfg["modelo_drx"]) if cfg.get("modelo_drx") else None
        m.MODELO_DRX = drx if drx and drx.is_file() else Path("__sem_modelo__.drx")
        aplicar(m, ajustes, AJUSTES_MONTAGEM)
        saida = PROJETOS / projeto / "montagem"
        saida.mkdir(parents=True, exist_ok=True)
        (PROJETOS / projeto / "som").mkdir(exist_ok=True)
        dur_tot = {"t": 1.0, "feito": 0.0, "atual": 0.0}
        m._log_lines.clear()

        def hook(msg: str = ""):
            msg = str(msg)
            m._log_lines.append(msg)
            mm = re.search(r"\] (\d+) clips, ([\d.]+) min", msg)
            if mm:
                dur_tot["t"] = max(float(mm.group(2)), 0.01)
            mm = re.search(r"A analisar (\d+)/(\d+): .*\(([\d.]+) min\)", msg)
            if mm:
                dur_tot["feito"] += dur_tot["atual"]
                dur_tot["atual"] = float(mm.group(3))
                JOB.etapa = f"A analisar clip {mm.group(1)} de {mm.group(2)}"
                JOB.progresso = 3 + 67 * dur_tot["feito"] / dur_tot["t"]
            mm = re.match(r"\s+(\d+)% \.\.\.", msg)
            if mm:
                JOB.progresso = 3 + 67 * (dur_tot["feito"] + dur_tot["atual"] * int(mm.group(1)) / 100) / dur_tot["t"]
                return
            if "A gerar cor" in msg:
                JOB.etapa, JOB.progresso = "A calcular cor, luz e contraste por trecho", 72
            elif "resumo curto" in msg:
                JOB.etapa, JOB.progresso = "A montar o resumo na batida da música", 90
            elif "miniaturas" in msg:
                JOB.etapa, JOB.progresso = "A gerar miniaturas", 95
            JOB.linhas.append(msg)

        m.log = hook
        JOB.etapa = "A ler os clips"
        rc = m.main([pasta, f"--saida={saida}"])
        try:
            (saida / "registo_montagem.txt").write_text("\n".join(m._log_lines) + "\n", encoding="utf-8")
        except Exception:
            pass
        if rc != 0:
            JOB.erro = next((l for l in reversed(JOB.linhas) if "ERRO" in l), "A montagem falhou — vê o registo.")
        else:
            JOB.progresso, JOB.etapa = 100, "Montagem concluída"
            cfg["ultima_pasta_clips"] = pasta
            gravar_config(cfg)
    except Exception:
        JOB.erro = "Erro inesperado na montagem"
        JOB.linhas.append(traceback.format_exc())
        registo(traceback.format_exc())
    finally:
        JOB.ativo = False
        JOB.fim = time.time()


EXT_AUDIO = (".wav", ".flac", ".mov", ".mp4", ".m4a", ".mp3", ".aac", ".mxf")


def audio_do_projeto(projeto: str) -> Path | None:
    pasta = PROJETOS / projeto / "som"
    if not pasta.exists():
        return None
    c = [p for p in pasta.iterdir() if p.is_file() and p.suffix.lower() in EXT_AUDIO
         and not p.stem.endswith("_relax") and not p.stem.startswith("_temp_")]
    return max(c, key=lambda p: p.stat().st_mtime) if c else None


def ficheiro_classes(projeto: str, variante: str) -> Path | None:
    mont = PROJETOS / projeto / "montagem"
    suf = "_classes_sem_dissolves.json" if variante == "sem_dissolves" else "_classes.json"
    cands = sorted((p for p in mont.glob("*" + suf) if variante == "sem_dissolves" or "_sem_dissolves" not in p.name),
                   key=lambda p: p.stat().st_mtime, reverse=True) if mont.exists() else []
    return cands[0] if cands else None


def correr_som(projeto: str, ficheiro: str | None, ajustes: dict, sem_musica: bool, variante: str = "com_dissolves"):
    JOB.reset("som", projeto)
    JOB.ativo = True
    try:
        m = modulo("tratar_som_ferias")
        cfg = ler_config()
        pasta = PROJETOS / projeto / "som"
        pasta.mkdir(parents=True, exist_ok=True)
        m.AUDIO_DIR = pasta
        m.MUSICA_DIR = Path(cfg["pasta_musica"])
        m.LOG_FILE = pasta / "registo_som.txt"
        m.CENAS_DIR = PROJETOS / projeto / "montagem"
        m._log_fh = None
        m.INFO.clear()
        aplicar(m, ajustes, AJUSTES_SOM)
        orig_log = m.log

        def hook(msg: str = ""):
            orig_log(msg)
            msg = str(msg)
            if "A extrair o som" in msg:
                JOB.etapa, JOB.progresso = "A extrair o som do vídeo", 5
            elif "1/3" in msg:
                JOB.etapa, JOB.progresso = "A analisar respiração e bolhas", 15
            elif "A escolher música" in msg:
                JOB.etapa, JOB.progresso = "A escolher a música (análise de energia)", 35
            elif "2/3" in msg:
                JOB.etapa, JOB.progresso = "A medir o volume", 60
            elif "3/3" in msg:
                JOB.etapa, JOB.progresso = "A escrever o ficheiro final", 80
            JOB.linhas.append(msg)

        m.log = hook
        args = ([ficheiro] if ficheiro else []) + (["--sem-musica"] if sem_musica else [])
        cls = ficheiro_classes(projeto, variante)
        if cls:
            args.append(f"--classes={cls}")
        rc = m.main(args)
        m.log = orig_log
        if rc != 0:
            JOB.erro = next((l for l in reversed(JOB.linhas) if "ERRO" in l), "O tratamento de som falhou.")
        else:
            JOB.progresso, JOB.etapa = 100, "Som concluído"
    except Exception:
        JOB.erro = "Erro inesperado no som"
        JOB.linhas.append(traceback.format_exc())
        registo(traceback.format_exc())
    finally:
        try:
            if m._log_fh:
                m._log_fh.close()
                m._log_fh = None
        except Exception:
            pass
        JOB.ativo = False
        JOB.fim = time.time()


# ── Diálogos do Windows ─────────────────────────────────────────────────────
_tk_lock = threading.Lock()


def dialogo(tipo: str, inicial: str = "", titulo: str = "") -> str:
    with _tk_lock:
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            kw = {"title": titulo or "Férias AI Studio"}
            if inicial and Path(inicial).exists():
                kw["initialdir"] = inicial if Path(inicial).is_dir() else str(Path(inicial).parent)
            if tipo == "pasta":
                r = filedialog.askdirectory(**kw)
            else:
                r = filedialog.askopenfilename(filetypes=[("Áudio / vídeo", " ".join("*" + e for e in EXT_AUDIO)),
                                                          ("Todos", "*.*")], **kw)
            root.destroy()
            return r or ""
        except Exception:
            registo(traceback.format_exc())
            return ""


def abrir_no_explorador(p: Path):
    try:
        if os.name == "nt":
            if p.is_file():
                subprocess.Popen(["explorer", "/select,", str(p)])
            else:
                os.startfile(str(p))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(p)])
    except Exception:
        registo(traceback.format_exc())


# ── Informação ──────────────────────────────────────────────────────────────
def listar_clips(pasta: str) -> dict:
    m = modulo("montar_ferias")
    p = Path(pasta)
    if not p.is_dir():
        return {"erro": "Pasta inválida"}
    clips = m.listar_clips(p)
    lrv = sum(1 for c in clips if c.analise != c.path)
    return {"pasta": str(p), "nome": nome_seguro(p.name if p.name.lower() not in ("dcim", "100gopro") else p.parent.name),
            "clips": [{"nome": c.path.name, "dur": c.dur, "res": f"{c.largura}x{c.altura}", "fps": round(c.fps, 2),
                       "lrv": c.analise != c.path, "giro": c.idx_gpmd is not None, "criado": c.criado[:16].replace("T", " "),
                       "vertical": c.vertical, "dia": c.dia}
                      for c in clips],
            "total": sum(c.dur for c in clips if not c.vertical), "lrv": lrv,
            "verticais": sum(1 for c in clips if c.vertical),
            "dias": len({c.dia for c in clips if not c.vertical}), "blocos": len({c.bloco for c in clips})}


def info_projeto(nome: str) -> dict:
    base = PROJETOS / nome
    out: dict = {"nome": nome, "existe": base.exists()}
    rj = next(iter(sorted((base / "montagem").glob("*_resultado.json"), key=lambda p: p.stat().st_mtime,
                          reverse=True)), None) if (base / "montagem").exists() else None
    if rj:
        try:
            out["montagem"] = json.loads(rj.read_text(encoding="utf-8"))
        except Exception:
            pass
    som = base / "som"
    if som.exists():
        sj = sorted(som.glob("*_relax.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        if sj:
            try:
                out["som"] = json.loads(sj[0].read_text(encoding="utf-8"))
            except Exception:
                pass
        a = audio_do_projeto(nome)
        out["audio_entrada"] = a.name if a else None
    out["pasta_som"] = str(som)
    out["pasta_montagem"] = str(base / "montagem")
    return out


def listar_projetos() -> list:
    if not PROJETOS.exists():
        return []
    res = []
    for d in sorted(PROJETOS.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not d.is_dir():
            continue
        rj = list((d / "montagem").glob("*_resultado.json")) if (d / "montagem").exists() else []
        info = {"nome": d.name, "montado": bool(rj), "som": bool(list((d / "som").glob("*_relax.wav")))
                if (d / "som").exists() else False}
        if rj:
            try:
                j = json.loads(rj[0].read_text(encoding="utf-8"))
                info.update({"dur_final": j.get("dur_final"), "dur_original": j.get("dur_original"),
                             "gerado": j.get("gerado"), "capa": (j.get("miniaturas") or {}).get("destaques", [{}])[0].get("ficheiro")
                             if (j.get("miniaturas") or {}).get("destaques") else None,
                             "pasta_minis": (j.get("miniaturas") or {}).get("pasta")})
            except Exception:
                pass
        res.append(info)
    return res


def lista_musicas() -> list:
    p = Path(ler_config()["pasta_musica"])
    if not p.exists():
        return []
    return sorted(f.name for f in p.iterdir() if f.suffix.lower() in (".mp3", ".wav", ".flac", ".ogg", ".m4a"))


# ── Servidor HTTP ───────────────────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):
    server_version = "FeriasAIStudio/1.0"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _corpo(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            return {}

    def _ficheiro(self, p: Path):
        if not p.exists() or not p.is_file():
            self.send_error(404)
            return
        tipo = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        if p.suffix.lower() in (".txt", ".fcpxml", ".json", ".html"):
            tipo += "; charset=utf-8"
        dados = p.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(dados)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(dados)

    def do_GET(self):
        u = urlparse(self.path)
        caminho = unquote(u.path)
        ULTIMO_PING[0] = time.time()
        if caminho in ("/", "/index.html"):
            return self._ficheiro(APP / "interface.html")
        if caminho == "/api/estado":
            cfg = ler_config()
            return self._json({"config": cfg, "projetos": listar_projetos(), "job": JOB.estado(),
                               "musicas": lista_musicas(), "modelo_existe": bool(cfg.get("modelo_drx")) and Path(cfg["modelo_drx"]).is_file(),
                               "raiz": str(RAIZ)})
        if caminho == "/api/job":
            return self._json(JOB.estado())
        if caminho == "/api/ping":
            PING_RECEBIDO[0] = True
            return self._json({"ok": True})
        m = re.match(r"^/api/projeto/([^/]+)$", caminho)
        if m:
            return self._json(info_projeto(m.group(1)))
        m = re.match(r"^/f/([^/]+)/(montagem|som)/(.+)$", caminho)
        if m:
            base = (PROJETOS / m.group(1) / m.group(2)).resolve()
            alvo = (base / m.group(3)).resolve()
            if base not in alvo.parents:
                return self.send_error(403)
            return self._ficheiro(alvo)
        self.send_error(404)

    def do_POST(self):
        caminho = unquote(urlparse(self.path).path)
        d = self._corpo()
        ULTIMO_PING[0] = time.time()
        try:
            if caminho == "/api/escolher":
                cfg = ler_config()
                ini = d.get("inicial") or cfg.get("ultima_pasta_clips") or str(Path.home())
                return self._json({"caminho": dialogo(d.get("tipo", "pasta"), ini, d.get("titulo", ""))})
            if caminho == "/api/clips":
                return self._json(listar_clips(d.get("pasta", "")))
            if caminho == "/api/montar":
                if JOB.ativo:
                    return self._json({"erro": "Já há um trabalho a correr."}, 409)
                projeto = nome_seguro(d.get("projeto") or Path(d.get("pasta", "")).name)
                threading.Thread(target=correr_montagem, args=(d["pasta"], projeto, d.get("ajustes", {})),
                                 daemon=True).start()
                return self._json({"ok": True, "projeto": projeto})
            if caminho == "/api/som":
                if JOB.ativo:
                    return self._json({"erro": "Já há um trabalho a correr."}, 409)
                projeto = nome_seguro(d["projeto"])
                fich = d.get("ficheiro") or None
                if not fich and not audio_do_projeto(projeto):
                    return self._json({"erro": "Ainda não há som exportado na pasta do projeto."}, 400)
                threading.Thread(target=correr_som, args=(projeto, fich, d.get("ajustes", {}),
                                                          bool(d.get("sem_musica")),
                                                          d.get("variante", "com_dissolves")), daemon=True).start()
                return self._json({"ok": True})
            if caminho == "/api/texto":
                projeto = nome_seguro(d["projeto"])
                p = (PROJETOS / projeto / d.get("sub", "montagem") / d["ficheiro"]).resolve()
                if (PROJETOS / projeto).resolve() not in p.parents or not p.exists():
                    return self._json({"erro": "não encontrado"}, 404)
                return self._json({"texto": p.read_text(encoding="utf-8", errors="replace"), "caminho": str(p)})
            if caminho == "/api/abrir":
                projeto = nome_seguro(d.get("projeto", ""))
                p = PROJETOS / projeto / d.get("sub", "") if projeto else RAIZ
                if d.get("ficheiro"):
                    p = p / d["ficheiro"]
                if d.get("caminho"):
                    p = Path(d["caminho"])
                abrir_no_explorador(p)
                return self._json({"ok": True})
            if caminho == "/api/config":
                cfg = ler_config()
                for k in ("pasta_musica", "modelo_drx"):
                    if d.get(k):
                        cfg[k] = d[k]
                gravar_config(cfg)
                return self._json({"ok": True, "config": cfg, "musicas": lista_musicas()})
            if caminho == "/api/sair":
                threading.Thread(target=lambda: (time.sleep(0.5), os._exit(0)), daemon=True).start()
                return self._json({"ok": True})
        except Exception as e:
            registo(traceback.format_exc())
            return self._json({"erro": str(e)}, 500)
        self.send_error(404)


def porta_livre(pref: int = 8766) -> int:   # 8765 fica para o Mergulho AI Studio
    for p in range(pref, pref + 30):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    return 0


def abrir_janela(url: str):
    if "--sem-janela" in sys.argv or os.environ.get("FERIAS_SEM_JANELA") == "1":
        return
    try:
        (RAIZ / "endereco.txt").write_text(url, encoding="utf-8")
    except Exception:
        pass
    if os.name == "nt":
        candidatos = [Path(os.environ.get(v, "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
                      for v in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA") if os.environ.get(v)]
        for edge in candidatos:
            if edge.exists():
                try:
                    subprocess.Popen([str(edge), f"--app={url}", "--window-size=1400,900"])
                    registo(f"Janela aberta com {edge}")
                    return
                except Exception:
                    registo(traceback.format_exc())
        try:                                            # Edge registado no Windows (App Paths)
            subprocess.Popen(f'cmd /c start "" msedge --app={url}', shell=True)
            registo("Janela aberta com 'start msedge'")
            return
        except Exception:
            registo(traceback.format_exc())
    try:
        webbrowser.open(url)
        registo("Aberto no browser predefinido")
    except Exception:
        registo(traceback.format_exc())


def vigia():
    """Fecha o servidor quando a janela está fechada há 3 minutos e não há trabalho a correr."""
    while True:
        time.sleep(20)
        if not JOB.ativo and time.time() - ULTIMO_PING[0] > (600 if not PING_RECEBIDO[0] else 180) and "--sem-janela" not in sys.argv:
            os._exit(0)


def main():
    PROJETOS.mkdir(exist_ok=True)
    porta = porta_livre()
    srv = ThreadingHTTPServer(("127.0.0.1", porta), Handler)
    url = f"http://127.0.0.1:{porta}/"
    registo(f"Studio a correr em {url}")
    print(f"Férias AI Studio: {url}")
    threading.Thread(target=vigia, daemon=True).start()
    threading.Timer(0.6, abrir_janela, args=(url,)).start()
    srv.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        registo(traceback.format_exc())
        raise
