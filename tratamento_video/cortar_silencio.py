#!/usr/bin/env python3
"""Detecta pausas (silencio) em gravacoes de aula, ajuda a revisar e corta o video.

Fluxo:
  0. calibrar  -> (opcional, uma vez por curso) mostra quais regioes da tela sao ignoradas
                  na analise (cameras dos alunos, miniaturas de participantes...) e salva
                  essa escolha para todos os videos da pasta.
  1. detectar  -> gera "<video>.cortes.txt" ao lado do video, com cada pausa marcada como
                  CORTAR (silencio com a tela parada) ou REVISAR (silencio com o conteudo
                  mudando: demonstracao de software, simulacao, escrita na mesa digitalizadora).
  2. revisar   -> abre cada pausa REVISAR no player (mpv, VLC, MPlayer, ffplay...) e pergunta
                  o que fazer. Tambem da para editar o .cortes.txt a mao.
  3. cortar    -> gera o video sem os trechos CORTAR no lugar do original, que vai (com a lista
                  de cortes) para <pasta>/orig/. Se o video ja e H.264/AAC, corta sem reconverter
                  (mesma qualidade); senao (WebM etc.) converte para H.264/AAC/MP4 numa passada
                  so pelo arquivo. Se a conferencia do resultado falhar, tenta sozinho um plano B.

Cada execucao grava um log em logs/log_AAAA-MM-DD_HH-MM-SS.txt (ao lado deste script) com o
que apareceu na tela, as respostas dadas, os comandos do ffmpeg, avisos e tempos.

Exemplos:
  python cortar_silencio.py calibrar "aula 07.mp4"
  python cortar_silencio.py detectar "aula 07.mp4"
  python cortar_silencio.py revisar "aula 07.mp4" --player vlc
  python cortar_silencio.py cortar "aula 07.mp4" --saida ../Telegram_topic_manager/input/turma_2026

So usa a biblioteca padrao do Python e os programas ffmpeg/ffprobe (nao precisa do venv).
"""

import argparse
import collections
import glob
import hashlib
import json
import logging
import math
import os
import platform
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

try:
    import resource  # Linux/macOS: pico de memoria dos processos filhos (ffmpeg)
except ImportError:  # pragma: no cover
    resource = None

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "Telegram_topic_manager"))
import video_tools  # noqa: E402  (mesmos parametros de conversao do ttm.py)


EXTENSOES = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi"}
SUFIXO_CORTES = ".cortes.txt"
PASTA_ORIGINAIS = "orig"                   # originais depois do corte
ARQUIVO_CONFIG = ".cortar_silencio.json"   # mascara da tela, por pasta (curso)
ARQUIVO_PREVIA = "mascara_tela.png"
PASTA_LOGS = Path(__file__).resolve().parent / "logs"
MAX_LOGS = 100           # logs mais antigos que isso sao apagados

# ----- Deteccao de silencio
JANELA = 0.25            # s: resolucao da medicao de volume
MINIMO = 10.0            # s: pausa minima para entrar na lista
# s: ruido curto (clique, mouse, batida na mesa) entre duas pausas e ignorado. Valores maiores
# passam a engolir palavras curtas ("ok", "sim") de quem responde a uma pergunta.
JUNTAR = 0.5
MARGEM = 0.5             # s: mantidos antes e depois de cada pausa, para nao cortar o fim da fala
SILENCIO_DIGITAL = -100  # dB: abaixo disso e silencio absoluto (supressao de ruido do app de reuniao)
ABAIXO_DA_FALA = 20      # dB: limiar automatico = nivel tipico da fala - 20 dB...
ACIMA_DO_RUIDO = 6       # dB: ...mas pelo menos 6 dB acima do ruido de fundo

# ----- Atividade de tela (grade de 16 x 9 celulas)
GRADE = (16, 9)
AMOSTRA_TELA = 2.0       # s entre quadros comparados
DIFERENCA_PIXEL = 24     # diferenca de brilho (0-255) para o pixel contar como alterado
CELULA_ATIVA = 0.01      # fracao dos pixels da celula alterados para ela contar como "mudou"
# Mascara automatica: celulas que mudam o tempo todo (cameras, miniaturas de participantes).
# Amostra JANELAS_MASCARA trechos espalhados pela aula e usa a MEDIANA da atividade por trecho:
# camera mexe em todo trecho (mediana 13-66% numa aula real); slide e demonstracao mudam em
# rajadas (mediana 0%), entao nao entram na mascara mesmo com muita troca de slide.
CRONICA = 0.10
JANELAS_MASCARA = 24
JANELAS_MINIMAS = 8      # video curto demais para estimar: sem mascara automatica
DURACAO_JANELA_MASCARA = 30.0
# Classificacao da pausa, olhando so fora da mascara:
TELA_PARADA = 10.0       # % maximo das amostras com alguma mudanca (troca de slide e relogio cabem)
MOVIMENTO_MIN = 0.10     # % do quadro mudando em 2 s para contar como movimento (cursor e icone nao)
MASCARA_MAXIMA = 0.70    # ignorando mais que isso da tela, a analise nao e confiavel

ACOES = ("CORTAR", "MANTER", "REVISAR")

# ----- Corte com conversao
# Taxas de quadros de saida que dividem 48000: assim 1 quadro = numero inteiro de amostras de
# audio, e video e audio sao cortados exatamente nos mesmos instantes (sem deriva).
TAXAS_SAIDA = (10, 12, 15, 20, 24, 25, 30, 40, 48, 50, 60)
TAXA_AUDIO = 48000

# ----- Diagnostico do arquivo
SALTO_PARA_TRAS = 1.0    # s: timestamp que volta mais que isso e defeito (B-frames voltam menos)
BURACO_AUDIO = 2.0       # s sem pacotes de audio no meio da gravacao
DIFERENCA_FIM = 2.0      # s entre o fim do video e o fim do audio

# ----- Players: (nome, executavel, id flatpak). A ordem e a de preferencia.
PLAYERS = [
    ("mpv", "mpv", "io.mpv.Mpv"),
    ("vlc", "vlc", "org.videolan.VLC"),
    ("mplayer", "mplayer", None),
    ("ffplay", "ffplay", None),
]


# ===== Log =====

log = logging.getLogger("cortar_silencio")
ESTADO_LOG = {"arquivo": None, "problemas": 0}


class _ContaProblemas(logging.Handler):
    def emit(self, registro):
        if registro.levelno >= logging.WARNING:
            ESTADO_LOG["problemas"] += 1


class _Espelho:
    """Copia para o log o que aparece na tela. Barras de progresso (\\r) entram so com o estado final."""

    def __init__(self, original):
        self.original = original
        self.pendente = ""

    def write(self, texto):
        self.original.write(texto)
        self.pendente += texto
        while "\n" in self.pendente:
            linha, self.pendente = self.pendente.split("\n", 1)
            linha = linha.rsplit("\r", 1)[-1].rstrip()
            if linha.strip():
                log.info("tela | %s", linha)
        if "\r" in self.pendente:
            self.pendente = self.pendente.rsplit("\r", 1)[-1]
        return len(texto)

    def flush(self):
        self.original.flush()

    def __getattr__(self, nome):
        # fileno, isatty, encoding...: o input() continua usando o terminal de verdade.
        return getattr(self.original, nome)


def iniciar_log():
    """Cria logs/log_AAAA-MM-DD_HH-MM-SS.txt. Sem permissao de escrita, segue sem log."""
    try:
        PASTA_LOGS.mkdir(parents=True, exist_ok=True)
        carimbo = time.strftime("%Y-%m-%d_%H-%M-%S")
        caminho = PASTA_LOGS / f"log_{carimbo}.txt"
        extra = 2
        while caminho.exists():
            caminho = PASTA_LOGS / f"log_{carimbo}_{extra}.txt"
            extra += 1
        arquivo = logging.FileHandler(caminho, encoding="utf-8")
    except OSError as erro:
        print(f"[aviso] log desativado: nao foi possivel escrever em {PASTA_LOGS} ({erro})")
        return None
    arquivo.setFormatter(
        logging.Formatter("%(asctime)s.%(msecs)03d %(levelname)-7s [%(name)s] %(message)s", "%H:%M:%S")
    )
    raiz = logging.getLogger()
    raiz.setLevel(logging.DEBUG)
    raiz.addHandler(arquivo)
    raiz.addHandler(_ContaProblemas())
    ESTADO_LOG["arquivo"] = caminho
    sys.stdout = _Espelho(sys.stdout)
    antigos = sorted(PASTA_LOGS.glob("log_*.txt"), key=lambda item: item.stat().st_mtime)
    for antigo in antigos[:-MAX_LOGS]:
        try:
            antigo.unlink()
        except OSError:
            pass
    return caminho


def _versao_git(pasta):
    if not shutil.which("git"):
        return "-"
    try:
        resultado = subprocess.run(["git", "-C", str(pasta), "describe", "--always", "--dirty"],
                                   capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return "-"
    return resultado.stdout.strip() or "-"


def _memoria():
    try:
        dados = dict(
            linha.split(":", 1) for linha in Path("/proc/meminfo").read_text().splitlines() if ":" in linha
        )
        total = int(dados["MemTotal"].split()[0]) / 1024 ** 2
        livre = int(dados["MemAvailable"].split()[0]) / 1024 ** 2
        return f"{total:.1f} GB, {livre:.1f} GB disponiveis"
    except (OSError, KeyError, ValueError):
        return "?"


def registrar_ambiente(args):
    script = Path(__file__).resolve()
    try:
        assinatura = hashlib.sha1(script.read_bytes()).hexdigest()[:10]
    except OSError:
        assinatura = "?"
    log.info("===== cortar_silencio.py %s =====", args.comando)
    log.info("comando: %s", shlex.join(sys.argv))
    log.info("pasta atual: %s", Path.cwd())
    log.info("opcoes: %s", {chave: valor for chave, valor in vars(args).items() if chave != "func"})
    log.info("script: %s (sha1 %s, git %s)", script, assinatura, _versao_git(script.parent))
    log.info("python %s | %s | %s CPUs | memoria %s",
             platform.python_version(), platform.platform(), os.cpu_count(), _memoria())
    for programa in ("ffmpeg", "ffprobe"):
        caminho = shutil.which(programa)
        versao = "nao encontrado"
        if caminho:
            resultado = subprocess.run([caminho, "-version"], capture_output=True, text=True, errors="replace")
            versao = (resultado.stdout.splitlines() or ["?"])[0]
        log.info("%s: %s (%s)", programa, caminho, versao)
    if os.environ.get("CORTAR_SILENCIO_PLAYER"):
        log.info("CORTAR_SILENCIO_PLAYER=%s", os.environ["CORTAR_SILENCIO_PLAYER"])


def rodar(comando, binario=False):
    """subprocess.run que registra no log o comando, o tempo e (se falhar) o erro."""
    comando = [str(parte) for parte in comando]
    inicio = time.monotonic()
    if binario:
        resultado = subprocess.run(comando, capture_output=True)
        erro = resultado.stderr.decode("utf-8", "replace")
    else:
        resultado = subprocess.run(comando, capture_output=True, text=True, errors="replace")
        erro = resultado.stderr
    decorrido = time.monotonic() - inicio
    if resultado.returncode == 0:
        log.debug("[%.1fs] %s", decorrido, shlex.join(comando))
    else:
        log.warning("[%.1fs, codigo %s] %s", decorrido, resultado.returncode, shlex.join(comando))
        if erro.strip():
            log.warning("  stderr: %s", erro.strip()[-1500:])
    return resultado


def pico_memoria_filhos():
    """Maior uso de memoria entre os processos filhos ja encerrados, em MB."""
    if resource is None:
        return 0.0
    return resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024


# ===== Utilidades =====

def checar_ffmpeg():
    if not video_tools.available():
        sys.exit("ffmpeg/ffprobe nao encontrados. Instale o ffmpeg (ex.: sudo pacman -S ffmpeg).")


def fmt_tempo(segundos):
    ms = int(round(max(segundos, 0) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h}:{m:02d}:{s:02d}.{ms:03d}"


def fmt_duracao(segundos):
    total = int(round(segundos))
    h, resto = divmod(total, 3600)
    m, s = divmod(resto, 60)
    if h:
        return f"{h}h{m:02d}min"
    if m:
        return f"{m}min{s:02d}s"
    return f"{s}s"


def ler_tempo(texto):
    """Aceita 1:02:03.5, 02:03, 123.4 ou 123,4."""
    texto = texto.strip().replace(",", ".")
    partes = texto.split(":")
    if not 1 <= len(partes) <= 3:
        raise ValueError(f"tempo invalido: {texto!r}")
    total = 0.0
    for parte in partes:
        total = total * 60 + float(parte)
    if total < 0:
        raise ValueError(f"tempo negativo: {texto!r}")
    return total


def perguntar(texto, padrao=""):
    resposta = input(texto).strip()
    log.info("pergunta: %r -> resposta: %r%s", texto.strip(), resposta, "" if resposta else f" (padrao {padrao!r})")
    return resposta or padrao


def sim_nao(texto, padrao=False):
    sufixo = " [S/n]: " if padrao else " [s/N]: "
    resposta = input(texto + sufixo).strip().lower()
    escolha = padrao if not resposta else resposta in {"s", "sim", "y", "yes"}
    log.info("pergunta: %r -> resposta: %r (%s)", texto.strip(), resposta, "sim" if escolha else "nao")
    return escolha


def arquivo_cortes(video):
    return video.with_name(video.name + SUFIXO_CORTES)


def video_de(caminho):
    """Aceita o video ou o .cortes.txt e devolve (video, arquivo de cortes)."""
    caminho = Path(caminho)
    if caminho.name.endswith(SUFIXO_CORTES):
        return caminho.with_name(caminho.name[: -len(SUFIXO_CORTES)]), caminho
    return caminho, arquivo_cortes(caminho)


def chave_natural(nome):
    return [int(parte) if parte.isdigit() else parte.casefold() for parte in re.split(r"(\d+)", nome)]


def coletar_videos(argumentos):
    videos = []
    for argumento in argumentos or ["."]:
        caminho = Path(argumento)
        if caminho.is_dir():
            videos += [
                filho for filho in caminho.iterdir()
                if filho.is_file() and filho.suffix.lower() in EXTENSOES and not filho.name.startswith(".")
            ]
        elif caminho.is_file() and caminho.suffix.lower() in EXTENSOES:
            videos.append(caminho)
        else:
            print(f"Ignorando (nao e um video suportado): {argumento}")
    return sorted(set(videos), key=lambda item: chave_natural(item.name))


def faixas_audio(video):
    resultado = rodar(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=index,codec_name,channels:stream_tags=language,title", "-of", "json", video],
    )
    if resultado.returncode != 0:
        raise RuntimeError(resultado.stderr.strip() or "ffprobe falhou")
    return json.loads(resultado.stdout).get("streams", [])


def ler_video(video):
    info = video_tools.probe(video)
    if info is None or not info.duration:
        raise RuntimeError("nao foi possivel ler o video (ou a duracao)")
    log.info("video %s: %s | container %s | %s", video.name, video_tools.summary_line(info),
             ",".join(sorted(info.format_names)), fmt_tempo(info.duration))
    return info


# ===== Diagnostico do arquivo =====

@dataclass
class Diagnostico:
    tamanhos: list = field(default_factory=list)   # (tempo, largura, altura) a cada mudanca de tamanho
    faixas: dict = field(default_factory=dict)      # rotulo -> estatisticas dos pacotes da faixa
    alertas: list = field(default_factory=list)

    @property
    def muda_tamanho(self):
        return len(self.tamanhos) > 1

    @property
    def video_fora_de_ordem(self):
        return any(faixa["para_tras"] for faixa in self.faixas.values() if faixa["tipo"] == "video")

    def fim_util(self):
        """Fim do trecho que tem video E audio (o menor dos fins das faixas)."""
        fins = [faixa["fim"] + faixa["passo"] for faixa in self.faixas.values()
                if faixa["n"] and faixa["tipo"] in ("video", "audio")]
        return min(fins) if fins else None


def _campos(linha):
    return dict(item.partition("=")[::2] for item in linha.strip().split("|") if "=" in item)


def _numero(texto):
    try:
        return float(texto)
    except (TypeError, ValueError):
        return None


def diagnosticar(video):
    """Le o arquivo sem decodificar (so os keyframes) atras do que costuma quebrar um corte:
    resolucao que muda no meio (troca de janela/tela compartilhada), timestamps que voltam,
    buracos no audio e video/audio terminando em tempos diferentes."""
    inicio = time.monotonic()
    diag = Diagnostico()
    print("  diagnostico do arquivo (resolucao e timestamps)...", flush=True)

    resultado = rodar(["ffprobe", "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
                       "-show_entries", "frame=pts_time,best_effort_timestamp_time,width,height",
                       "-of", "compact=p=0", video])
    for linha in resultado.stdout.splitlines():
        campos = _campos(linha)
        try:
            largura, altura = int(campos["width"]), int(campos["height"])
        except (KeyError, ValueError):
            continue
        tempo = _numero(campos.get("pts_time"))
        if tempo is None:
            tempo = _numero(campos.get("best_effort_timestamp_time")) or 0.0
        if not diag.tamanhos or diag.tamanhos[-1][1:] != (largura, altura):
            diag.tamanhos.append((tempo, largura, altura))

    tipos = {}
    for linha in rodar(["ffprobe", "-v", "error", "-show_entries", "stream=index,codec_type",
                        "-of", "compact=p=0", video]).stdout.splitlines():
        campos = _campos(linha)
        if campos.get("index", "").isdigit():
            tipos[campos["index"]] = campos.get("codec_type", "?")
    contagem_tipos = collections.Counter(tipos.values())

    def rotulo(indice):
        tipo = tipos.get(indice, "?")
        return tipo if contagem_tipos[tipo] == 1 else f"{tipo} #{indice}"

    estatisticas = {}
    with tempfile.TemporaryFile() as erros:
        processo = subprocess.Popen(
            ["ffprobe", "-v", "error", "-show_entries", "packet=stream_index,pts_time,dts_time,duration_time",
             "-of", "compact=p=0", str(video)],
            stdout=subprocess.PIPE, stderr=erros, text=True, errors="replace",
        )
        for linha in processo.stdout:
            campos = _campos(linha)
            indice = campos.get("stream_index")
            tempo = _numero(campos.get("dts_time"))
            if tempo is None:
                tempo = _numero(campos.get("pts_time"))
            if indice is None or tempo is None:
                continue
            faixa = estatisticas.get(indice)
            if faixa is None:
                faixa = estatisticas[indice] = {
                    "tipo": tipos.get(indice, "?"), "n": 0, "inicio": tempo, "fim": tempo, "ultimo": None,
                    "passo": 0.0, "para_tras": 0, "maior_recuo": 0.0, "recuo_em": 0.0,
                    "maior_buraco": 0.0, "buraco_em": 0.0,
                }
            faixa["n"] += 1
            faixa["passo"] = _numero(campos.get("duration_time")) or faixa["passo"]
            anterior = faixa["ultimo"]
            if anterior is not None:
                diferenca = tempo - anterior
                if diferenca < -SALTO_PARA_TRAS:
                    faixa["para_tras"] += 1
                    if -diferenca > faixa["maior_recuo"]:
                        faixa["maior_recuo"], faixa["recuo_em"] = -diferenca, anterior
                elif diferenca > faixa["maior_buraco"]:
                    faixa["maior_buraco"], faixa["buraco_em"] = diferenca, anterior
            faixa["ultimo"] = tempo
            faixa["inicio"] = min(faixa["inicio"], tempo)
            faixa["fim"] = max(faixa["fim"], tempo)
        processo.wait()
        erros.seek(0)
        mensagens = erros.read().decode("utf-8", "replace").strip()
    if mensagens:
        log.warning("ffprobe (pacotes) avisou: %s", mensagens[-1500:])
    diag.faixas = {rotulo(indice): faixa for indice, faixa in sorted(estatisticas.items())}

    if diag.muda_tamanho:
        trocas = ", ".join(f"{fmt_tempo(tempo)} {largura}x{altura}" for tempo, largura, altura in diag.tamanhos[1:4])
        mais = " ..." if len(diag.tamanhos) > 4 else ""
        diag.alertas.append(
            f"a resolucao muda {len(diag.tamanhos) - 1}x durante a gravacao (comeca em "
            f"{diag.tamanhos[0][1]}x{diag.tamanhos[0][2]}; depois {trocas}{mais}). "
            "O corte usa um tamanho fixo, com faixas pretas onde precisar."
        )
    for nome, faixa in diag.faixas.items():
        if faixa["para_tras"]:
            diag.alertas.append(
                f"{nome}: o tempo volta para tras {faixa['para_tras']}x (maior recuo "
                f"{faixa['maior_recuo']:.1f} s em {fmt_tempo(faixa['recuo_em'])})"
            )
        if faixa["tipo"] == "audio" and faixa["maior_buraco"] > BURACO_AUDIO:
            diag.alertas.append(
                f"{nome}: {faixa['maior_buraco']:.1f} s sem audio a partir de {fmt_tempo(faixa['buraco_em'])} "
                "(o corte preenche com silencio)"
            )
    fins = {nome: faixa["fim"] for nome, faixa in diag.faixas.items() if faixa["tipo"] in ("video", "audio")}
    if len(fins) > 1 and max(fins.values()) - min(fins.values()) > DIFERENCA_FIM:
        descricao = ", ".join(f"{nome} {fmt_tempo(fim)}" for nome, fim in fins.items())
        diag.alertas.append(f"as faixas terminam em tempos diferentes ({descricao}); o corte vai ate a menor")

    log.info("diagnostico em %.1f s: tamanhos %s", time.monotonic() - inicio,
             [(fmt_tempo(tempo), f"{largura}x{altura}") for tempo, largura, altura in diag.tamanhos[:20]])
    for nome, faixa in diag.faixas.items():
        log.info("  faixa %s: %d pacotes, %s a %s, recuos %d (maior %.2f s), maior intervalo %.2f s em %s",
                 nome, faixa["n"], fmt_tempo(faixa["inicio"]), fmt_tempo(faixa["fim"]), faixa["para_tras"],
                 faixa["maior_recuo"], faixa["maior_buraco"], fmt_tempo(faixa["buraco_em"]))
    for alerta in diag.alertas:
        log.warning("diagnostico: %s", alerta)
        print(f"  [diagnostico] {alerta}")
    return diag


# ===== 1. Volume e silencio =====

def medir_volume(video, faixa):
    """Nivel RMS (dB) a cada JANELA segundos de uma faixa de audio."""
    amostras = int(8000 * JANELA)
    filtro = (
        f"aformat=channel_layouts=mono,aresample=8000,asetnsamples=n={amostras}:p=0,"
        "astats=metadata=1:reset=1:measure_overall=RMS_level:measure_perchannel=none,"
        "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=-"
    )
    comando = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(video),
               "-map", f"0:a:{faixa}", "-vn", "-sn", "-dn", "-af", filtro, "-f", "null", "-"]
    log.debug("medindo volume: %s", shlex.join(comando))
    inicio = time.monotonic()
    processo = subprocess.Popen(comando, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
    niveis = []
    tempo = None
    for linha in processo.stdout:
        if linha.startswith("frame:"):
            achado = re.search(r"pts_time:(-?[\d.]+)", linha)
            tempo = float(achado.group(1)) if achado else None
        elif "RMS_level=" in linha and tempo is not None:
            valor = linha.split("=", 1)[1].strip()
            # Silencio digital vem como -inf.
            niveis.append((tempo, -120.0 if "inf" in valor else max(float(valor), -120.0)))
    erro = processo.stderr.read()
    processo.wait()
    log.info("volume da faixa %d: %d medidas (ate %s) em %.0f s, codigo %s", faixa + 1, len(niveis),
             fmt_tempo(niveis[-1][0]) if niveis else "-", time.monotonic() - inicio, processo.returncode)
    if processo.returncode != 0:
        log.error("  stderr: %s", erro.strip()[-1500:])
        raise RuntimeError(erro.strip()[-300:] or "ffmpeg falhou ao medir o volume")
    if erro.strip():
        log.warning("  ffmpeg avisou ao medir o volume: %s", erro.strip()[-1500:])
    return niveis


def otsu(valores):
    """Limiar que melhor separa dois grupos (fala x fundo) num histograma de 1 dB."""
    menor, maior = int(math.floor(min(valores))), int(math.ceil(max(valores)))
    histograma = [0] * (maior - menor + 1)
    for valor in valores:
        histograma[int(valor) - menor] += 1
    total = len(valores)
    soma_total = sum((indice + menor) * qtd for indice, qtd in enumerate(histograma))
    peso = soma = 0
    melhor = (-1.0, menor)
    for indice, qtd in enumerate(histograma):
        peso += qtd
        soma += (indice + menor) * qtd
        if peso in (0, total):
            continue
        media_baixa = soma / peso
        media_alta = (soma_total - soma) / (total - peso)
        variancia = peso * (total - peso) * (media_baixa - media_alta) ** 2
        if variancia > melhor[0]:
            melhor = (variancia, indice + menor)
    return melhor[1]


@dataclass
class Limiar:
    ruido: float
    fala: float
    valor: float
    digital: float          # % do audio em silencio absoluto
    automatico: bool


def calcular_limiar(niveis, fixo=None):
    """Limiar pela fala, nao pelo silencio.

    Apps de reuniao com supressao de ruido zeram o audio (-120 dB) nas pausas; um limiar
    "ruido + X" ficaria em -100 dB e qualquer ruido quebraria as pausas. Por isso: separa
    fala e fundo (Otsu, sem o silencio digital), pega o nivel tipico da fala e fica
    ABAIXO_DA_FALA dB abaixo dele, pelo menos ACIMA_DO_RUIDO dB acima do fundo.
    """
    valores = [nivel for _, nivel in niveis]
    digital = sum(1 for valor in valores if valor <= SILENCIO_DIGITAL) * 100 / len(valores)
    audiveis = [valor for valor in valores if valor > SILENCIO_DIGITAL] or [-120.0]
    corte = otsu(audiveis) if len(set(audiveis)) > 1 else audiveis[0]
    fala = sorted(valor for valor in audiveis if valor >= corte)
    fundo = sorted(valor for valor in audiveis if valor < corte)
    nivel_fala = fala[len(fala) // 2] if fala else -20.0
    nivel_fundo = fundo[len(fundo) // 5] if fundo else -120.0
    if fixo is not None:
        return Limiar(nivel_fundo, nivel_fala, fixo, digital, False)
    valor = max(nivel_fala - ABAIXO_DA_FALA, nivel_fundo + ACIMA_DO_RUIDO)
    return Limiar(nivel_fundo, nivel_fala, valor, digital, True)


def trechos_silenciosos(mascara, duracao):
    """Converte a mascara por janela em intervalos (inicio, fim)."""
    trechos = []
    inicio = None
    for indice, silencioso in enumerate(mascara):
        tempo = indice * JANELA
        if silencioso and inicio is None:
            inicio = tempo
        elif not silencioso and inicio is not None:
            trechos.append([inicio, tempo])
            inicio = None
    if inicio is not None:
        trechos.append([inicio, duracao])
    return trechos


def juntar_trechos(trechos, intervalo_maximo):
    """Une pausas separadas por um ruido curto (o problema das linhas 8 e 9 do .txt antigo)."""
    unidos = []
    contagem = []
    for inicio, fim in trechos:
        if unidos and inicio - unidos[-1][1] <= intervalo_maximo:
            unidos[-1][1] = fim
            contagem[-1] += 1
        else:
            unidos.append([inicio, fim])
            contagem.append(1)
    return unidos, contagem


# ===== 2. Tela: grade de atividade e mascara =====

def _celulas():
    return GRADE[0] * GRADE[1]


def _ler_grades(dados):
    tamanho = _celulas() * 2
    return [
        [valor / 65535 for valor in struct.unpack(f"<{_celulas()}H", dados[i:i + tamanho])]
        for i in range(0, len(dados) - tamanho + 1, tamanho)
    ]


def _binarizar_para_grade():
    largura, altura = GRADE
    return (
        f"lut=c0='if(gt(val,{DIFERENCA_PIXEL}),255,0)',format=gray16le,"
        f"scale={largura}:{altura}:flags=area"
    )


def amostrar_grade(video, inicio, duracao):
    """Para cada par de quadros (a cada AMOSTRA_TELA s): fracao alterada de cada celula."""
    if duracao < AMOSTRA_TELA * 2:
        return []
    filtro = (
        f"fps=1/{AMOSTRA_TELA},scale=640:360,format=gray,tblend=all_mode=difference,"
        + _binarizar_para_grade()
    )
    resultado = rodar(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
         "-ss", f"{inicio:.3f}", "-t", f"{duracao:.3f}", "-i", video,
         "-map", "0:v:0", "-an", "-sn", "-vf", filtro, "-f", "rawvideo", "-pix_fmt", "gray16le", "-"],
        binario=True,
    )
    return _ler_grades(resultado.stdout) if resultado.returncode == 0 else []


def dilatar(celulas):
    """Inclui as celulas vizinhas (bordas das cameras)."""
    largura, altura = GRADE
    resultado = set(celulas)
    for celula in celulas:
        x, y = celula % largura, celula // largura
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                if 0 <= x + dx < largura and 0 <= y + dy < altura:
                    resultado.add((y + dy) * largura + x + dx)
    return resultado


def estimar_mascara(video, duracao):
    """Celulas que mudam a aula inteira (cameras): amostra trechos espalhados pela aula."""
    janelas = min(JANELAS_MASCARA, int(duracao // (DURACAO_JANELA_MASCARA * 2)))
    if janelas < JANELAS_MINIMAS:
        # Com poucos trechos, uma demonstracao longa pareceria "camera" e seria ignorada.
        print(f"  video curto ({fmt_duracao(duracao)}): sem mascara automatica")
        return set()
    passo = duracao / janelas
    taxas = [[] for _ in range(_celulas())]
    for numero in range(janelas):
        print(f"\r  mascara da tela: {numero + 1}/{janelas}", end="", flush=True)
        inicio = numero * passo + max(passo - DURACAO_JANELA_MASCARA, 0) / 2
        grades = amostrar_grade(video, inicio, min(DURACAO_JANELA_MASCARA, duracao - inicio))
        if not grades:
            continue
        for celula in range(_celulas()):
            ativas = sum(1 for grade in grades if grade[celula] > CELULA_ATIVA)
            taxas[celula].append(ativas / len(grades))
    print()
    if not taxas[0]:
        return set()
    cronicas = {
        celula for celula, valores in enumerate(taxas)
        if valores and sorted(valores)[(len(valores) - 1) // 2] >= CRONICA
    }
    return dilatar(cronicas)


def celulas_do_retangulo(texto):
    """'x,y,largura,altura' em % da tela -> celulas cujo centro esta dentro."""
    try:
        x, y, largura, altura = (float(parte) for parte in texto.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(f"use x,y,largura,altura em % (ex.: 65,5,35,60): {texto!r}")
    colunas, linhas = GRADE
    celulas = set()
    for linha in range(linhas):
        for coluna in range(colunas):
            cx, cy = (coluna + 0.5) * 100 / colunas, (linha + 0.5) * 100 / linhas
            if x <= cx <= x + largura and y <= cy <= y + altura:
                celulas.add(linha * colunas + coluna)
    return celulas


def montar_mascara_manual(ignorar, analisar):
    mascara = set()
    for texto in ignorar or []:
        mascara |= celulas_do_retangulo(texto)
    if analisar:
        dentro = set()
        for texto in analisar:
            dentro |= celulas_do_retangulo(texto)
        mascara |= set(range(_celulas())) - dentro
    return mascara


def carregar_config(pasta):
    caminho = pasta / ARQUIVO_CONFIG
    try:
        dados = json.loads(caminho.read_text(encoding="utf-8"))
        if list(dados.get("grade", [])) != list(GRADE):
            print(f"  [aviso] {caminho.name} usa outra grade; ignorado (rode 'calibrar' de novo).")
            return None
        return set(dados.get("ignorar", []))
    except (OSError, ValueError):
        return None


def salvar_config(pasta, mascara, origem):
    dados = {
        "grade": list(GRADE),
        "ignorar": sorted(mascara),
        "origem": origem,
        "salvo_em": time.strftime("%Y-%m-%d %H:%M"),
    }
    (pasta / ARQUIVO_CONFIG).write_text(json.dumps(dados, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def nome_regiao(celulas):
    """Descreve onde fica um conjunto de celulas: 'centro', 'sup. dir.'..."""
    if not celulas:
        return ""
    colunas, linhas = GRADE
    cx = sum(celula % colunas for celula in celulas) / len(celulas) / (colunas - 1)
    cy = sum(celula // colunas for celula in celulas) / len(celulas) / (linhas - 1)
    vertical = "sup." if cy < 0.34 else ("inf." if cy > 0.66 else "")
    horizontal = "esq." if cx < 0.34 else ("dir." if cx > 0.66 else "")
    return " ".join(parte for parte in (vertical, horizontal) if parte) or "centro"


@dataclass
class Tela:
    atividade: float        # % das amostras com alguma mudanca fora da mascara
    movimento: float        # % das amostras com mudanca grande (>= MOVIMENTO_MIN do quadro)
    onde: str

    @property
    def categoria(self):
        # Demonstracao, terminal e vista de galeria das cameras dao "mov": numa aula real os
        # numeros se sobrepoem, entao quem decide e a revisao (o 'f' do revisar mostra fotos).
        if self.atividade <= TELA_PARADA:
            return "parada"
        if self.movimento > TELA_PARADA:
            return "mov"
        return "pequena"

    def rotulo(self):
        categoria = self.categoria
        if categoria == "parada":
            return "parada"
        valor = self.atividade if categoria == "pequena" else self.movimento
        return f"{categoria}:{valor:.0f}%"


def analisar_tela(video, inicio, fim, mascara):
    """Compara quadros a cada AMOSTRA_TELA s. Um evento isolado (trocar o slide, o relogio
    mudar o minuto) e uma amostra so; escrita, demonstracao e cameras mudam em muitas."""
    livres = [celula for celula in range(_celulas()) if celula not in mascara]
    if not livres:
        return None
    amostras = amostrar_grade(video, inicio, fim - inicio)
    if not amostras:
        return None
    total = _celulas()
    ativas = com_movimento = 0
    contagem = [0] * total
    for grade in amostras:
        mudaram = [celula for celula in livres if grade[celula] > CELULA_ATIVA]
        if mudaram:
            ativas += 1
            for celula in mudaram:
                contagem[celula] += 1
        if sum(grade[celula] for celula in livres) / total * 100 > MOVIMENTO_MIN:
            com_movimento += 1
    onde = nome_regiao({celula for celula in livres if contagem[celula] >= max(2, ativas * 0.3)})
    quantidade = len(amostras)
    return Tela(ativas * 100 / quantidade, com_movimento * 100 / quantidade, onde)


def gerar_previa(video, mascara, momento, destino):
    """Quadro do video com a grade e as celulas ignoradas em vermelho."""
    colunas, linhas = GRADE
    caixas = "".join(
        f",drawbox=x=iw*{celula % colunas}/{colunas}:y=ih*{celula // colunas}/{linhas}"
        f":w=iw/{colunas}+1:h=ih/{linhas}+1:color=red@0.45:t=fill"
        for celula in sorted(mascara)
    )
    filtro = f"scale=1280:-2{caixas},drawgrid=w=iw/{colunas}:h=ih/{linhas}:t=1:c=white@0.7"
    resultado = rodar(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{momento:.3f}",
         "-i", video, "-frames:v", "1", "-vf", filtro, destino],
    )
    if resultado.returncode != 0:
        raise RuntimeError(resultado.stderr.strip()[-300:] or "ffmpeg falhou ao gerar a previa")


def abrir_arquivo(caminho):
    for programa in ("xdg-open", "gio"):
        if shutil.which(programa):
            comando = [programa, str(caminho)] if programa == "xdg-open" else [programa, "open", str(caminho)]
            subprocess.Popen(comando, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    return False


# ===== Lista de cortes =====

@dataclass
class Trecho:
    acao: str
    inicio: float
    fim: float
    tela: str = "?"         # parada | mov:NN% | mudou | ? (nao analisada)
    nota: str = ""

    @property
    def duracao(self):
        return self.fim - self.inicio


LEGENDA = [
    "CORTAR  = o trecho sai do video",
    "MANTER  = o trecho fica",
    "REVISAR = ainda nao decidido (no corte, conta como MANTER)",
    "TELA (fora das areas ignoradas; NN% = parte do tempo):",
    "  parada      = nada mudou (uma troca de slide ou o relogio nao contam)",
    "  pequena:NN% = mudancas pequenas e frequentes: escrita na mesa, cursor, icone piscando",
    "  mov:NN%     = mudancas grandes: demonstracao, terminal, simulacao, rolagem ou cameras em galeria",
    "  ?           = nao analisada",
    "Pode trocar a acao, apagar linhas ou ajustar INICIO/FIM (h:mm:ss.mmm). O resto e informacao.",
    "Os tempos ja incluem a margem: e exatamente o que sera removido.",
]


def escrever_cortes(caminho, video, duracao, cabecalho, trechos):
    linhas = [
        "# cortar_silencio.py - lista de cortes",
        f"# video: {video.name}",
        f"# duracao: {fmt_tempo(duracao)}",
        *[f"# {linha}" for linha in cabecalho],
        "#",
        *[f"# {linha}" for linha in LEGENDA],
        "#",
        f"#{'ACAO':<8} {'INICIO':<12} {'FIM':<12} {'DURACAO':>9}  {'TELA':<9} NOTA",
    ]
    for trecho in trechos:
        linhas.append(
            f"{trecho.acao:<8}  {fmt_tempo(trecho.inicio):<12} {fmt_tempo(trecho.fim):<12} "
            f"{fmt_duracao(trecho.duracao):>9}  {trecho.tela:<9} {trecho.nota}".rstrip()
        )
    temporario = caminho.with_name(caminho.name + ".tmp")
    temporario.write_text("\n".join(linhas) + "\n", encoding="utf-8")
    os.replace(temporario, caminho)


def ler_cortes(caminho, duracao):
    """Le o .cortes.txt (editado ou nao). Retorna (cabecalho, trechos ordenados)."""
    cabecalho = []
    trechos = []
    for numero, linha in enumerate(caminho.read_text(encoding="utf-8").splitlines(), start=1):
        if not linha.strip():
            continue
        if linha.startswith("#"):
            cabecalho.append(linha)
            continue
        partes = linha.split(maxsplit=5)
        if len(partes) < 3:
            raise ValueError(f"linha {numero}: esperado 'ACAO INICIO FIM': {linha!r}")
        acao = partes[0].upper()
        if acao not in ACOES:
            raise ValueError(f"linha {numero}: acao {partes[0]!r} (use {', '.join(ACOES)})")
        inicio, fim = ler_tempo(partes[1]), ler_tempo(partes[2])
        if fim <= inicio:
            raise ValueError(f"linha {numero}: FIM antes do INICIO")
        if duracao and inicio >= duracao:
            raise ValueError(f"linha {numero}: INICIO depois do fim do video ({fmt_tempo(duracao)})")
        tela = partes[4] if len(partes) > 4 else "?"
        nota = partes[5] if len(partes) > 5 else ""
        # Formato da versao anterior: "parada 0%" / "mudando 100%".
        if tela in ("parada", "mudando"):
            achado = re.match(r"(\d+)%\s*(.*)", nota)
            if achado:
                tela = "parada" if tela == "parada" else f"mov:{achado.group(1)}%"
                nota = achado.group(2)
        trechos.append(Trecho(acao, inicio, min(fim, duracao) if duracao else fim, tela, nota.strip()))
    trechos.sort(key=lambda trecho: trecho.inicio)
    return cabecalho, trechos


def regravar(caminho, video, duracao, cabecalho_original, trechos):
    """Regrava a lista mantendo as informacoes da deteccao que estavam no cabecalho."""
    fixas = ["cortar_silencio.py", "video:", "duracao:", "ACAO"] + [linha.split()[0] for linha in LEGENDA]
    fixas += ["parada", "pequena", "mov:", "?"]
    cabecalho = []
    for linha in cabecalho_original:
        texto = linha.lstrip("#").strip()
        if texto and not any(texto.startswith(prefixo) for prefixo in fixas):
            cabecalho.append(texto)
    escrever_cortes(caminho, video, duracao, cabecalho, trechos)


# ===== Comando: calibrar =====

def calibrar(args):
    checar_ffmpeg()
    video = Path(args.video)
    info = ler_video(video)
    pasta = video.parent
    manual = montar_mascara_manual(args.ignorar, args.analisar)
    if args.mostrar:
        mascara = carregar_config(pasta)
        if mascara is None:
            sys.exit(f"Nenhuma mascara salva em {pasta / ARQUIVO_CONFIG}.")
    else:
        mascara = set(manual)
        if not args.sem_auto:
            print("Procurando as regioes que mudam a aula inteira (cameras, participantes)...")
            mascara |= estimar_mascara(video, info.duration)
    momento = ler_tempo(args.momento) if args.momento else info.duration / 2
    previa = pasta / ARQUIVO_PREVIA
    gerar_previa(video, mascara, momento, previa)
    fracao = len(mascara) / _celulas()
    print(f"\nPrevia: {previa}")
    print(f"Em vermelho: {len(mascara)} de {_celulas()} celulas ({fracao:.0%} da tela) ignoradas na analise.")
    if abrir_arquivo(previa):
        print("(a imagem foi aberta no visualizador padrao)")
    if fracao > MASCARA_MAXIMA:
        print(f"[aviso] Mais de {MASCARA_MAXIMA:.0%} da tela ignorada: a analise da tela vai ser pouco util.")
    print(
        "\nPara ajustar, rode de novo com --ignorar x,y,largura,altura (em % da tela; pode repetir)\n"
        "ou --analisar x,y,largura,altura para olhar SO a area do conteudo (ex.: o slide)."
    )
    if args.mostrar:
        return
    if sim_nao(f"Salvar esta mascara para os videos de {pasta.name or pasta}/?", padrao=True):
        origem = "manual" if args.sem_auto else ("automatica + manual" if manual else "automatica")
        salvar_config(pasta, mascara, origem)
        print(f"Salvo em {pasta / ARQUIVO_CONFIG}. O 'detectar' vai usa-la nos videos desta pasta.")


# ===== Comando: detectar =====

def detectar(args):
    checar_ffmpeg()
    if args.sem_tela:
        args.tela = "nao"
    videos = coletar_videos(args.videos)
    if not videos:
        print("Nenhum video encontrado.")
        return
    for video in videos:
        print(f"\n=== {video.name}")
        try:
            detectar_video(video, args)
        except (RuntimeError, ValueError) as erro:
            print(f"  [erro] {erro}")


def detectar_video(video, args):
    destino = arquivo_cortes(video)
    if destino.exists() and not args.forcar:
        if not sim_nao(f"  {destino.name} ja existe (talvez com suas decisoes). Sobrescrever?"):
            print("  Mantido.")
            return

    info = ler_video(video)
    duracao = info.duration
    faixas = faixas_audio(video)
    if not faixas:
        raise RuntimeError("o video nao tem audio")
    diag = diagnosticar(video)
    if args.faixa is not None:
        if not 1 <= args.faixa <= len(faixas):
            raise RuntimeError(f"--faixa {args.faixa}: o video tem {len(faixas)} faixa(s) de audio")
        escolhidas = [args.faixa - 1]
    else:
        escolhidas = list(range(len(faixas)))
    print(f"  {fmt_duracao(duracao)}, {len(faixas)} faixa(s) de audio")

    # Silencio = todas as faixas escolhidas abaixo do limiar delas ao mesmo tempo
    # (ex.: microfone em silencio, mas o som do software da demonstracao tocando nao e pausa).
    janelas = math.ceil(duracao / JANELA)
    mascara_audio = None
    cabecalho = [f"arquivo: {alerta}" for alerta in diag.alertas]
    for faixa in escolhidas:
        print(f"  medindo o volume da faixa {faixa + 1}...", flush=True)
        niveis = medir_volume(video, faixa)
        if not niveis:
            raise RuntimeError(f"faixa {faixa + 1} sem audio decodificavel")
        janelas = max(janelas, int(niveis[-1][0] / JANELA) + 1)
        limiar = calcular_limiar(niveis, args.limiar)
        tipo = "automatico" if limiar.automatico else "fixo"
        resumo = (
            f"audio faixa {faixa + 1}: fala {limiar.fala:.1f} dB | fundo {limiar.ruido:.1f} dB | "
            f"silencio absoluto {limiar.digital:.0f}% | limiar {limiar.valor:.1f} dB ({tipo})"
        )
        print(f"  {resumo}")
        cabecalho.append(resumo)
        if limiar.fala - limiar.ruido < 12:
            aviso = (
                f"AVISO faixa {faixa + 1}: fala e fundo a menos de 12 dB um do outro; "
                "a deteccao pode errar (use --limiar)"
            )
            print(f"  {aviso}")
            cabecalho.append(aviso)
        silencio = [False] * janelas
        for tempo, nivel in niveis:
            indice = int(round(tempo / JANELA))
            if 0 <= indice < janelas:
                silencio[indice] = nivel < limiar.valor
        mascara_audio = silencio if mascara_audio is None else [a and b for a, b in zip(mascara_audio, silencio)]

    brutos = trechos_silenciosos(mascara_audio, duracao)
    unidos, contagem = juntar_trechos(brutos, args.juntar)
    cabecalho.append(
        f"parametros: minimo {args.minimo:g} s | juntar pausas separadas por ate {args.juntar:g} s | "
        f"margem {args.margem:g} s"
    )

    trechos = []
    for (inicio, fim), partes in zip(unidos, contagem):
        if fim - inicio < args.minimo:
            continue
        nota = []
        no_inicio = inicio <= JANELA
        no_fim = fim >= duracao - JANELA
        # A margem preserva o fim/comeco da fala; nas pontas da gravacao corta tudo.
        corte_inicio = 0.0 if no_inicio else inicio + args.margem
        corte_fim = duracao if no_fim else fim - args.margem
        if corte_fim - corte_inicio < 1:
            continue
        if no_inicio:
            nota.append("inicio da gravacao")
        if no_fim:
            nota.append("fim da gravacao")
        if partes > 1:
            nota.append(f"juntou {partes} pausas")
        trechos.append(Trecho("REVISAR", corte_inicio, corte_fim, "?", "; ".join(nota)))

    if trechos and args.tela != "nao":
        analisar_pausas(video, duracao, trechos, args, cabecalho)
    elif trechos:
        cabecalho.append("tela: nao analisada (--tela nao); todas as pausas ficam REVISAR")

    if not trechos:
        print(f"  Nenhuma pausa de {args.minimo:g} s ou mais.")
    escrever_cortes(destino, video, duracao, cabecalho, trechos)
    for trecho in trechos:
        log.info("pausa %s - %s (%s): %s, tela %s %s", fmt_tempo(trecho.inicio), fmt_tempo(trecho.fim),
                 fmt_duracao(trecho.duracao), trecho.acao, trecho.tela, trecho.nota)
    cortar_total = sum(trecho.duracao for trecho in trechos if trecho.acao == "CORTAR")
    revisar_lista = [trecho for trecho in trechos if trecho.acao == "REVISAR"]
    print(
        f"  {len(trechos)} pausa(s): {len(trechos) - len(revisar_lista)} para CORTAR ({fmt_duracao(cortar_total)}), "
        f"{len(revisar_lista)} para REVISAR ({fmt_duracao(sum(t.duracao for t in revisar_lista))})"
    )
    print(f"  Lista salva em: {destino}")


def analisar_pausas(video, duracao, trechos, args, cabecalho):
    manual = montar_mascara_manual(args.ignorar, args.analisar)
    salva = None if manual else carregar_config(video.parent)
    if manual:
        mascara, origem = manual, "--ignorar/--analisar"
    elif salva is not None:
        mascara, origem = salva, f"{ARQUIVO_CONFIG} (calibrar)"
    else:
        mascara, origem = estimar_mascara(video, duracao), "automatica (confira com 'calibrar')"
    fracao = len(mascara) / _celulas()
    regiao = f" ({nome_regiao(mascara)})" if mascara else ""
    cabecalho.append(f"tela: ignorando {fracao:.0%} da tela{regiao}, mascara {origem}")
    print(f"  {cabecalho[-1]}")

    modo = args.tela
    if modo == "auto" and fracao > MASCARA_MAXIMA:
        aviso = f"tela: mais de {MASCARA_MAXIMA:.0%} ignorada; nada e marcado CORTAR automaticamente"
        print(f"  [aviso] {aviso}")
        cabecalho.append(aviso)
        modo = "dica"
    if modo == "dica":
        cabecalho.append("tela: modo dica (a analise so informa; todas as pausas ficam REVISAR)")

    print(f"  analisando a tela em {len(trechos)} pausa(s)...", flush=True)
    for numero, trecho in enumerate(trechos, start=1):
        print(f"\r  tela: {numero}/{len(trechos)}", end="", flush=True)
        tela = analisar_tela(video, trecho.inicio, trecho.fim, mascara)
        if tela is None:
            log.warning("tela nao analisada em %s - %s (sem quadros lidos)", fmt_tempo(trecho.inicio), fmt_tempo(trecho.fim))
            continue
        log.debug("tela %s - %s: atividade %.0f%%, movimento %.0f%%, onde %r",
                  fmt_tempo(trecho.inicio), fmt_tempo(trecho.fim), tela.atividade, tela.movimento, tela.onde)
        trecho.tela = tela.rotulo()
        if tela.categoria != "parada" and tela.onde:
            trecho.nota = "; ".join(parte for parte in (trecho.nota, f"mudou: {tela.onde}") if parte)
        if modo == "auto" and tela.categoria == "parada":
            trecho.acao = "CORTAR"
    print()


# ===== Comando: revisar =====

def _flatpak_instalado(app_id):
    if not app_id or not shutil.which("flatpak"):
        return False
    resultado = subprocess.run(["flatpak", "info", app_id], capture_output=True)
    return resultado.returncode == 0


def encontrar_player(preferido=None):
    """Retorna (nome, prefixo do comando) do primeiro player disponivel, ou ('sistema', None)."""
    preferido = preferido or os.environ.get("CORTAR_SILENCIO_PLAYER")
    candidatos = [item for item in PLAYERS if not preferido or item[0] == preferido]
    for nome, executavel, flatpak in candidatos:
        if shutil.which(executavel):
            log.info("player: %s (%s)", nome, shutil.which(executavel))
            return nome, [executavel]
        if _flatpak_instalado(flatpak):
            log.info("player: %s (flatpak %s)", nome, flatpak)
            return nome, ["flatpak", "run", flatpak]
    log.info("player: nenhum de %s encontrado; usando o padrao do sistema", [item[0] for item in candidatos])
    if preferido and preferido != "sistema":
        print(f"[aviso] player '{preferido}' nao encontrado; usando o player padrao do sistema.")
    return "sistema", None


def comando_player(nome, prefixo, video, comeco, fim, titulo):
    duracao = max(fim - comeco, 1)
    if nome == "mpv":
        return prefixo + [f"--start={comeco:.3f}", f"--end={fim:.3f}", "--force-window=yes",
                          f"--title={titulo}", "--osd-level=3", str(video)]
    if nome == "vlc":
        return prefixo + [f"--start-time={comeco:.3f}", f"--stop-time={fim:.3f}", "--play-and-exit",
                          f"--meta-title={titulo}", str(video)]
    if nome == "mplayer":
        return prefixo + ["-ss", f"{comeco:.3f}", "-endpos", f"{duracao:.3f}", str(video)]
    if nome == "ffplay":
        return prefixo + ["-hide_banner", "-loglevel", "error", "-ss", f"{comeco:.3f}",
                          "-t", f"{duracao:.3f}", "-autoexit", "-window_title", titulo, str(video)]
    raise ValueError(nome)


def tocar(player, video, inicio, fim, contexto):
    nome, prefixo = player
    comeco = max(inicio - contexto, 0)
    if nome == "sistema":
        # Player sem controle de tempo pela linha de comando: abre e mostra para onde ir.
        print(f"  Abrindo no player padrao. Avance ate {fmt_tempo(comeco)} (a pausa vai ate {fmt_tempo(fim)}).")
        if not abrir_arquivo(video):
            print("  [aviso] nao foi possivel abrir um player; confira os tempos manualmente.")
        perguntar("  Enter quando terminar de assistir... ")
        return
    titulo = f"{video.name}  {fmt_tempo(inicio)} - {fmt_tempo(fim)}"
    comando = comando_player(nome, prefixo, video, comeco, fim + contexto, titulo)
    log.info("abrindo o player: %s", shlex.join(str(parte) for parte in comando))
    inicio_player = time.monotonic()
    try:
        resultado = subprocess.run(comando, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, text=True, errors="replace")
    except OSError as erro:
        log.error("player nao abriu: %s", erro)
        print(f"  [erro] nao foi possivel abrir o {nome}: {erro}")
        return
    log.info("player fechado apos %.0f s (codigo %s)", time.monotonic() - inicio_player, resultado.returncode)
    if resultado.returncode != 0 and resultado.stderr.strip():
        log.warning("  player avisou: %s", resultado.stderr.strip()[-800:])


def fotos_da_pausa(video, inicio, fim, destino, quantidade=6):
    """Junta `quantidade` quadros espalhados pela pausa numa imagem (3 x 2)."""
    passo = (fim - inicio) / quantidade
    entradas = []
    for numero in range(quantidade):
        entradas += ["-ss", f"{inicio + passo * (numero + 0.5):.3f}", "-i", str(video)]
    rotulos = "".join(
        f"[{numero}:v:0]scale=640:360:force_original_aspect_ratio=decrease,pad=640:360:(ow-iw)/2:(oh-ih)/2,"
        f"setsar=1[f{numero}];" for numero in range(quantidade)
    )
    juntos = "".join(f"[f{numero}]" for numero in range(quantidade))
    layout = "0_0|w0_0|w0+w1_0|0_h0|w0_h0|w0+w1_h0"
    resultado = rodar(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *entradas,
         "-filter_complex", f"{rotulos}{juntos}xstack=inputs={quantidade}:layout={layout}[o]",
         "-map", "[o]", "-frames:v", "1", "-q:v", "4", destino],
    )
    if resultado.returncode != 0:
        raise RuntimeError(resultado.stderr.strip()[-300:] or "ffmpeg falhou")


def revisar(args):
    video, lista = video_de(args.alvo)
    if not lista.exists():
        sys.exit(f"Lista de cortes nao encontrada: {lista}. Rode 'detectar' antes.")
    info = video_tools.probe(video) if video.exists() else None
    duracao = info.duration if info else 0
    cabecalho, trechos = ler_cortes(lista, duracao)
    player = encontrar_player(args.player)

    pendentes = [t for t in trechos if args.todos or t.acao == "REVISAR"]
    if not pendentes:
        print("Nada para revisar. (Use --todos para passar por todas as pausas.)")
        return
    print(f"{len(pendentes)} pausa(s) para revisar em {video.name}.")
    if player[0] == "sistema":
        print("Nenhum player com controle de tempo (mpv, vlc, mplayer, ffplay): o video abre no player padrao.")
    else:
        origem = " (flatpak)" if player[1][0] == "flatpak" else ""
        print(f"Player: {player[0]}{origem}. Ele abre {args.contexto:g} s antes da pausa; feche-o para responder.")

    em_lote = {}  # categoria da tela -> acao escolhida com C/M maiusculo
    for numero, trecho in enumerate(pendentes, start=1):
        categoria = trecho.tela.split(":")[0]
        if categoria in em_lote:
            trecho.acao = em_lote[categoria]
            log.info("decisao em lote: %s - %s (tela %s) -> %s",
                     fmt_tempo(trecho.inicio), fmt_tempo(trecho.fim), trecho.tela, trecho.acao)
            print(f"[{numero}/{len(pendentes)}] {fmt_tempo(trecho.inicio)} ({fmt_duracao(trecho.duracao)}, "
                  f"tela {trecho.tela}): {trecho.acao} (em lote)")
            regravar(lista, video, duracao, cabecalho, trechos)
            continue
        while True:
            print(
                f"\n[{numero}/{len(pendentes)}] {trecho.acao}  {fmt_tempo(trecho.inicio)} - {fmt_tempo(trecho.fim)}"
                f"  ({fmt_duracao(trecho.duracao)}; tela {trecho.tela}){'  ' + trecho.nota if trecho.nota else ''}"
            )
            resposta = perguntar(
                "(v)er, (f)otos, (c)ortar, (m)anter, (a)justar, (p)ular, (s)air | C/M = esta e as "
                f"proximas com tela '{categoria}' [v]: ", "v",
            )[:1]
            if resposta in ("C", "M"):
                em_lote[categoria] = "CORTAR" if resposta == "C" else "MANTER"
                resposta = resposta.lower()
            resposta = resposta.lower()
            if resposta == "v":
                tocar(player, video, trecho.inicio, trecho.fim, args.contexto)
                continue
            if resposta == "f":
                imagem = video.with_name(".fotos_pausa.jpg")
                try:
                    fotos_da_pausa(video, trecho.inicio, trecho.fim, imagem)
                    if not abrir_arquivo(imagem):
                        print(f"  Imagem salva em {imagem}")
                except RuntimeError as erro:
                    print(f"  [erro] {erro}")
                continue
            if resposta == "c":
                trecho.acao = "CORTAR"
            elif resposta == "m":
                trecho.acao = "MANTER"
            elif resposta == "a":
                try:
                    novo_inicio = perguntar(f"  inicio [{fmt_tempo(trecho.inicio)}]: ")
                    novo_fim = perguntar(f"  fim    [{fmt_tempo(trecho.fim)}]: ")
                    inicio = ler_tempo(novo_inicio) if novo_inicio else trecho.inicio
                    fim = ler_tempo(novo_fim) if novo_fim else trecho.fim
                    if fim <= inicio:
                        raise ValueError("fim antes do inicio")
                    log.info("ajuste: %s - %s -> %s - %s", fmt_tempo(trecho.inicio), fmt_tempo(trecho.fim),
                             fmt_tempo(inicio), fmt_tempo(fim))
                    trecho.inicio, trecho.fim = inicio, fim
                except ValueError as erro:
                    print(f"  [erro] {erro}")
                continue
            elif resposta == "s":
                regravar(lista, video, duracao, cabecalho, trechos)
                print(f"Salvo em {lista}.")
                return
            elif resposta != "p":
                continue
            log.info("decisao: %s - %s (tela %s) -> %s", fmt_tempo(trecho.inicio), fmt_tempo(trecho.fim),
                     trecho.tela, trecho.acao if resposta != "p" else f"pulada ({trecho.acao})")
            # Salva a cada decisao: sair no meio nao perde o que ja foi revisado.
            regravar(lista, video, duracao, cabecalho, trechos)
            break
    video.with_name(".fotos_pausa.jpg").unlink(missing_ok=True)
    print(f"\nRevisao concluida. Salvo em {lista}.")


# ===== Comando: cortar =====

def trechos_mantidos(cortes, duracao):
    """Complemento dos trechos CORTAR (unidos se encostarem)."""
    mantidos = []
    posicao = 0.0
    for inicio, fim in cortes:
        if inicio > posicao:
            mantidos.append((posicao, inicio))
        posicao = max(posicao, fim)
    if posicao < duracao:
        mantidos.append((posicao, duracao))
    # Pedacos minusculos entre dois cortes so viram um "piscar" no video.
    return [(inicio, fim) for inicio, fim in mantidos if fim - inicio >= 0.5]


def escolher_modo(relatorio, pedido, diag):
    """'copia' (sem perda) quando o video ja serve para o Telegram; 'converter' quando precisa."""
    motivos = relatorio.problems + relatorio.suggestions
    precisa = relatorio.reencode_video or relatorio.reencode_audio
    if pedido in ("converter", "normalizar"):
        return pedido, f"pedido com --modo {pedido}"
    if pedido == "copia":
        if precisa or diag.muda_tamanho:
            print("[aviso] --modo copia num video que precisaria de conversao: "
                  "o resultado pode nao tocar bem no Telegram.")
        return "copia", "pedido com --modo copia"
    if precisa:
        return "converter", "; ".join(motivos) or "formato nao compativel"
    if diag.muda_tamanho:
        return "converter", "a resolucao muda durante o video (copiar sem reconverter geraria um MP4 instavel)"
    if diag.video_fora_de_ordem:
        return "converter", "os timestamps do video voltam no tempo"
    return "copia", "ja e H.264 + AAC, adequado para o Telegram"


def keyframes_video(video):
    resultado = rodar(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", video],
    )
    tempos = []
    for linha in resultado.stdout.splitlines():
        partes = linha.strip().split(",")
        if len(partes) >= 2 and partes[1].startswith("K") and partes[0] not in ("", "N/A"):
            tempos.append(float(partes[0]))
    return sorted(tempos)


def planejar_copia(mantidos, keyframes):
    """Sem reconverter, cada trecho mantido so pode comecar num keyframe: recua o inicio ate o
    keyframe anterior (o que sobra e silencio da pausa, nunca fala). Se o keyframe cair dentro
    do trecho anterior, os dois trechos viram um so (aquela pausa fica inteira)."""
    import bisect

    plano = []
    perdidos = 0
    for inicio, fim in mantidos:
        posicao = bisect.bisect_right(keyframes, inicio + 0.001) - 1
        chave = keyframes[posicao] if posicao >= 0 else 0.0
        if plano and chave <= plano[-1][1]:
            plano[-1] = (plano[-1][0], fim)
            perdidos += 1
        else:
            plano.append((chave, fim))
    return plano, perdidos


def _rodar(comando, erro):
    resultado = rodar(comando)
    if resultado.returncode != 0:
        raise RuntimeError(f"{erro}: {resultado.stderr.strip()[-300:]}")


def cortar_copiando(video, plano, faixa, destino):
    """Corta com -c copy: mesma qualidade e tamanho proporcional ao original."""
    partes = []
    lista = destino.with_name(destino.name + ".partes.txt")
    log.info("corte por copia de %s em %d trecho(s): %s", video.name, len(plano),
             [(fmt_tempo(inicio), fmt_tempo(fim)) for inicio, fim in plano])
    try:
        for numero, (inicio, fim) in enumerate(plano, start=1):
            print(f"\r  copiando trecho {numero}/{len(plano)}", end="", flush=True)
            parte = destino.with_name(destino.name + f".parte{numero:03d}.mp4")
            partes.append(parte)
            busca = ["-ss", f"{inicio + 0.001:.3f}"] if inicio > 0 else []
            _rodar(
                ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *busca, "-i", video,
                 "-t", f"{fim - inicio:.3f}", "-map", "0:v:0", "-map", f"0:a:{faixa}?", "-c", "copy",
                 "-avoid_negative_ts", "make_zero", "-f", "mp4", parte],
                "ffmpeg falhou ao copiar um trecho",
            )
        print()
        lista.write_text(
            "".join("file '" + str(parte.resolve()).replace("'", "'\\''") + "'\n" for parte in partes),
            encoding="utf-8",
        )
        print("  juntando os trechos...", flush=True)
        _rodar(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
             "-i", lista, "-map", "0", "-c", "copy", "-map_metadata", "-1",
             "-movflags", "+faststart", "-f", "mp4", destino],
            "ffmpeg falhou ao juntar os trechos",
        )
    finally:
        for parte in partes:
            parte.unlink(missing_ok=True)
        lista.unlink(missing_ok=True)


def duracoes_faixas(video):
    resultado = rodar(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration", "-of", "csv=p=0", video],
    )
    duracoes = {}
    for linha in resultado.stdout.splitlines():
        tipo, _, valor = linha.partition(",")
        if tipo in ("video", "audio") and tipo not in duracoes:
            try:
                duracoes[tipo] = float(valor)
            except ValueError:
                pass
    return duracoes


def executar_ffmpeg(comando, duracao, rotulo):
    """Roda o ffmpeg com barra de progresso. Guarda no log o comando, o progresso a cada minuto,
    os avisos do ffmpeg (agrupados) e o pico de memoria. Devolve o tempo de saida atingido."""
    comando = [str(parte) for parte in comando]
    comando[1:1] = ["-progress", "pipe:1", "-nostats", "-loglevel", "warning"]
    log.info("ffmpeg [%s], %s esperados: %s", rotulo, fmt_tempo(duracao), shlex.join(comando))
    contagem = collections.Counter()
    exemplos = {}
    ultimas = collections.deque(maxlen=20)
    processo = subprocess.Popen(comando, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, errors="replace")

    def drenar_erros():
        # Em thread: com muitos avisos o ffmpeg travaria esperando alguem ler o stderr.
        for linha in processo.stderr:
            linha = linha.rstrip()
            if not linha:
                continue
            ultimas.append(linha)
            chave = re.sub(r"0x[0-9a-f]+|-?\d+(\.\d+)?", "#", linha)
            contagem[chave] += 1
            exemplos.setdefault(chave, linha)

    leitor = threading.Thread(target=drenar_erros, daemon=True)
    leitor.start()
    inicio = time.monotonic()
    proximo_registro = inicio + 60
    feito = 0.0
    try:
        for linha in processo.stdout:
            chave, _, valor = linha.strip().partition("=")
            if chave != "out_time_us" or not valor.isdigit():
                continue
            feito = int(valor) / 1e6
            decorrido = time.monotonic() - inicio
            if duracao:
                velocidade = feito / decorrido if decorrido else 0
                resta = (duracao - feito) / velocidade if velocidade else 0
                print(f"\r  {rotulo}: {min(feito * 100 / duracao, 100):5.1f}%  ({velocidade:.1f}x, "
                      f"faltam ~{video_tools.format_duration(resta)})  ", end="", flush=True)
            if time.monotonic() >= proximo_registro:
                log.debug("  progresso [%s]: %s de %s em %.0f s", rotulo, fmt_tempo(feito), fmt_tempo(duracao), decorrido)
                proximo_registro += 60
        processo.wait()
    except BaseException:
        # Ctrl+C ou erro: nao deixa o ffmpeg rodando.
        processo.kill()
        processo.wait()
        log.warning("ffmpeg [%s] interrompido com %s de saida", rotulo, fmt_tempo(feito))
        raise
    finally:
        print()
        leitor.join(timeout=5)
    nivel = logging.INFO if processo.returncode == 0 else logging.ERROR
    log.log(nivel, "ffmpeg [%s] terminou: codigo %s, %s de saida em %.0f s; pico de memoria dos filhos %.0f MB",
            rotulo, processo.returncode, fmt_tempo(feito), time.monotonic() - inicio, pico_memoria_filhos())
    for chave, quantidade in contagem.most_common(25):
        log.warning("  ffmpeg avisou %dx: %s", quantidade, exemplos[chave])
    if processo.returncode != 0:
        raise RuntimeError(f"ffmpeg falhou (codigo {processo.returncode}): "
                           f"{ultimas[-1] if ultimas else 'sem mensagem'}")
    if duracao and feito < duracao * 0.98 - 1:
        log.error("ffmpeg [%s] terminou sem erro, mas so produziu %s de %s", rotulo, fmt_tempo(feito), fmt_tempo(duracao))
    return feito


def parametros_de_corte(info, diag):
    """Taxa de quadros e tamanho fixos do resultado convertido."""
    taxa = float(video_tools.output_fps(info))
    taxa = min(TAXAS_SAIDA, key=lambda candidata: (abs(candidata - taxa), -candidata))
    largura, altura = info.width, info.height
    if diag.muda_tamanho:
        # O maior tamanho que aparece: o resto ganha faixas pretas em vez de ser esticado.
        _, maior_l, maior_a = max(diag.tamanhos, key=lambda item: item[1] * item[2])
        if (info.width < info.height) != (maior_l < maior_a):  # video com marca de rotacao
            maior_l, maior_a = maior_a, maior_l
        largura, altura = maior_l, maior_a
    curto = min(largura, altura)
    if curto > video_tools.MAX_SHORT_SIDE:
        fator = video_tools.MAX_SHORT_SIDE / curto
        largura, altura = round(largura * fator), round(altura * fator)
    return taxa, (largura // 2 * 2, altura // 2 * 2)


def quadros_mantidos(mantidos, taxa):
    """Trechos mantidos em numero de quadros [a, b) na grade da taxa de saida."""
    quadros = []
    for inicio, fim in mantidos:
        a, b = round(inicio * taxa), round(fim * taxa)
        if b > a:
            quadros.append((a, b))
    return quadros


def filtros_de_corte(taxa, tamanho, desentrelacar, quadros=None):
    """Grafo linear (sem split): memoria constante em qualquer duracao.

    - fps com start_time=0: grade de quadros fixa a partir do inicio do arquivo;
    - scale+pad com eval=frame: tamanho fixo mesmo se a resolucao mudar no meio;
    - aresample async: preenche buracos do audio e alinha o inicio em 0;
    - asetnsamples = 1 quadro de video: video e audio selecionados nos mesmos instantes."""
    largura, altura = tamanho
    video = f"[0:v:0]{'yadif,' if desentrelacar else ''}fps={taxa}:start_time=0"
    audio = f"aresample={TAXA_AUDIO}:async=1:first_pts=0"
    if quadros:
        meio = 0.5 / taxa
        selecao = "+".join(f"gte(t,{a / taxa - meio:.6f})*lt(t,{b / taxa - meio:.6f})" for a, b in quadros)
        video += f",select='{selecao}',setpts=N/({taxa}*TB)"
        audio += f",asetnsamples=n={TAXA_AUDIO // taxa}:p=0,aselect='{selecao}',asetpts=N/SR/TB"
    video += (f",scale={largura}:{altura}:force_original_aspect_ratio=decrease:force_divisible_by=2:eval=frame"
              f",pad={largura}:{altura}:(ow-iw)/2:(oh-ih)/2:eval=frame,setsar=1,format=yuv420p[v]")
    return video, audio


def comando_conversao(video, info, roteiro, taxa, faixa, destino, chaves):
    comando = [
        "ffmpeg", "-hide_banner", "-nostdin", "-y",
        # Sem isto, uma troca de resolucao reinicia os filtros e o ffmpeg termina "sem erro"
        # no meio do video (foi o que cortou a aula em 40% do tamanho).
        "-reinit_filter", "0",
        "-i", video, "-/filter_complex", roteiro, "-map", "[v]",
        "-c:v", "libx264", "-preset", video_tools.X264_PRESET, "-crf", str(video_tools.X264_CRF),
        "-profile:v", "high", "-pix_fmt", "yuv420p", "-fps_mode", "cfr", "-r", str(taxa),
        "-force_key_frames", chaves,
    ]
    if info.audio_streams:
        comando += ["-map", "[a]", "-c:a", "aac", "-b:a", video_tools.AAC_BITRATE,
                    "-ac", str(min(info.channels or 2, 2))]
    return comando + ["-map_metadata", "0", "-movflags", "+faststart", "-f", "mp4", destino]


def _escrever_roteiro(roteiro, info, faixa, video_f, audio_f):
    grafo = video_f + (f";\n[0:a:{faixa}]{audio_f}[a]" if info.audio_streams else "")
    roteiro.write_text(grafo, encoding="utf-8")
    log.debug("grafo de filtros (%s):\n%s", roteiro.name, grafo)


def cortar_convertendo(video, info, relatorio, quadros, taxa, tamanho, faixa, destino):
    """Reconverte so os trechos mantidos, numa passada pelo arquivo inteiro."""
    roteiro = destino.with_name(destino.name + ".filtro.txt")
    video_f, audio_f = filtros_de_corte(taxa, tamanho, "yadif" in relatorio.video_filters, quadros)
    _escrever_roteiro(roteiro, info, faixa, video_f, audio_f)
    chaves = f"expr:gte(t,n_forced*{video_tools.KEYFRAME_SECONDS})"
    final = sum(b - a for a, b in quadros) / taxa
    try:
        executar_ffmpeg(comando_conversao(video, info, roteiro, taxa, faixa, destino, chaves), final, "convertendo")
    finally:
        roteiro.unlink(missing_ok=True)


def cortar_normalizando(video, info, relatorio, quadros, taxa, tamanho, faixa, destino, duracao):
    """Plano B: converte o video inteiro (como uma conversao previa feita a mao), com keyframes
    exatamente no inicio de cada trecho mantido, e depois corta sem perda nesses keyframes."""
    normal = destino.with_name(destino.name + ".normalizado.mp4")
    roteiro = destino.with_name(destino.name + ".filtro.txt")
    video_f, audio_f = filtros_de_corte(taxa, tamanho, "yadif" in relatorio.video_filters)
    _escrever_roteiro(roteiro, info, faixa, video_f, audio_f)
    marcas = "".join(f"+eq(n,{a})" for a, _ in quadros if a > 0)
    chaves = f"expr:gte(t,n_forced*{video_tools.KEYFRAME_SECONDS}){marcas}"
    try:
        executar_ffmpeg(comando_conversao(video, info, roteiro, taxa, faixa, normal, chaves), duracao,
                        "plano B: convertendo tudo")
        conferir_resultado(normal, duracao, max(2.0, duracao * 0.002))
        print("  cortando sem perda nos keyframes marcados...", flush=True)
        # Termina meio quadro antes de b: o -t do ffmpeg incluiria o quadro b (ja e do corte).
        cortar_copiando(normal, [(a / taxa, (b - 0.5) / taxa) for a, b in quadros], 0, destino)
    finally:
        roteiro.unlink(missing_ok=True)
        normal.unlink(missing_ok=True)


def conferir_resultado(caminho, esperado, folga):
    """Duracao total e sincronia (video e audio com a mesma duracao)."""
    resultado = video_tools.probe(caminho)
    if resultado is None:
        raise RuntimeError("o resultado nao pode ser lido")
    faixas = duracoes_faixas(caminho)
    log.info("conferencia de %s: duracao %s (esperada %s, folga %.1f s); faixas %s", caminho.name,
             fmt_tempo(resultado.duration), fmt_tempo(esperado), folga,
             {tipo: fmt_tempo(valor) for tipo, valor in faixas.items()})
    if abs(resultado.duration - esperado) > folga:
        raise RuntimeError(
            f"duracao do resultado ({fmt_tempo(resultado.duration)}) nao bate com a esperada ({fmt_tempo(esperado)})"
        )
    if "video" in faixas and "audio" in faixas and abs(faixas["video"] - faixas["audio"]) > folga:
        raise RuntimeError(
            f"video ({fmt_tempo(faixas['video'])}) e audio ({fmt_tempo(faixas['audio'])}) com duracoes diferentes"
        )


def limpar_temporarios(pasta, video):
    """Apaga sobras de cortes interrompidos (ffmpeg morto, falta de energia, Ctrl+C...)."""
    padroes = [f".{video.stem}.cortando", f"..{video.stem}.cortando"]  # o 2o: nome da versao anterior
    for padrao in padroes:
        for sobra in pasta.glob(glob.escape(padrao) + "*"):
            if sobra.is_file():
                tamanho = sobra.stat().st_size
                sobra.unlink(missing_ok=True)
                log.info("temporario removido: %s (%.0f MB)", sobra.name, tamanho / 1024 ** 2)


def conferir_espaco(pasta, necessario, automatico):
    livre = shutil.disk_usage(pasta).free
    log.info("espaco livre em %s: %.1f GB; estimativa necessaria %.1f GB", pasta, livre / 1024 ** 3,
             necessario / 1024 ** 3)
    if livre >= necessario:
        return True
    print(f"[aviso] so ha {livre / 1024 ** 3:.1f} GB livres em {pasta}; o corte pode precisar de "
          f"~{necessario / 1024 ** 3:.1f} GB (resultado + temporarios).")
    return automatico or sim_nao("Continuar mesmo assim?")


def guardar_original(video, lista):
    """Move o original e a lista de cortes para <pasta>/orig/."""
    pasta = video.parent / PASTA_ORIGINAIS
    pasta.mkdir(exist_ok=True)
    destino = pasta / video.name
    contador = 1
    while destino.exists() or arquivo_cortes(destino).exists():
        destino = pasta / f"{video.stem}_{contador}{video.suffix}"
        contador += 1
    shutil.move(str(video), str(destino))
    if lista.exists():
        shutil.move(str(lista), str(arquivo_cortes(destino)))
    log.info("original movido para %s", destino)
    return destino


def cortar(args):
    checar_ffmpeg()
    video, lista = video_de(args.alvo)
    if not video.exists():
        sys.exit(f"Video nao encontrado: {video}")
    if not lista.exists():
        sys.exit(f"Lista de cortes nao encontrada: {lista}. Rode 'detectar' antes.")
    video_tools.configure(crf=args.crf, preset=args.preset)

    relatorio = video_tools.analyze(video, 10 ** 15)
    info = relatorio.info
    if info is None:
        sys.exit("Nao foi possivel ler o video.")
    duracao = info.duration
    log.info("video %s: %s; analise: %s", video.name, video_tools.summary_line(info),
             video_tools.describe(relatorio) or "nada a corrigir")
    _, trechos = ler_cortes(lista, duracao)

    revisar_restantes = [t for t in trechos if t.acao == "REVISAR"]
    if revisar_restantes:
        print(f"{len(revisar_restantes)} pausa(s) ainda estao como REVISAR e vao ficar no video.")
        if not args.sim and not sim_nao("Continuar mesmo assim?"):
            print(f"Use: python {Path(__file__).name} revisar \"{video}\"")
            return

    cortes = sorted((t.inicio, min(t.fim, duracao)) for t in trechos if t.acao == "CORTAR")
    if not cortes:
        print("Nenhum trecho marcado como CORTAR. Nada a fazer.")
        return
    diag = diagnosticar(video)
    fim_util = diag.fim_util()
    limite = min(duracao, fim_util) if fim_util else duracao
    if limite < duracao - 0.5:
        log.info("corte limitado a %s (fim comum de video e audio; duracao total %s)",
                 fmt_tempo(limite), fmt_tempo(duracao))
    mantidos = trechos_mantidos(cortes, limite)
    exato = sum(fim - inicio for inicio, fim in mantidos)
    faixa = (args.faixa - 1) if args.faixa else 0
    log.info("cortes: %s", [(fmt_tempo(inicio), fmt_tempo(fim)) for inicio, fim in cortes])
    log.info("mantidos: %s (total %s)", [(fmt_tempo(inicio), fmt_tempo(fim)) for inicio, fim in mantidos],
             fmt_tempo(exato))

    modo, motivo = escolher_modo(relatorio, args.modo, diag)
    taxa, tamanho = parametros_de_corte(info, diag)
    quadros = quadros_mantidos(mantidos, taxa)
    log.info("modo %s (%s); saida convertida: %dx%d a %d fps", modo, motivo, *tamanho, taxa)
    plano = None
    if modo == "copia":
        plano, perdidos = planejar_copia(mantidos, keyframes_video(video))
        final = sum(fim - inicio for inicio, fim in plano)
    else:
        final = sum(b - a for a, b in quadros) / taxa

    saida_dir = Path(args.saida) if args.saida else video.parent
    saida = saida_dir / f"{video.stem}.mp4"
    print(f"\n{video.name}: {fmt_duracao(duracao)} -> {fmt_duracao(final)} "
          f"({len(cortes)} corte(s), {fmt_duracao(duracao - final)} removidos)")
    if modo == "copia":
        print(f"Modo copia ({motivo}): sem reconverter, mesma qualidade, leva poucos segundos.")
        sobra = final - exato
        if sobra > 0.5:
            print(f"  Os cortes caem em keyframes: ficam {fmt_duracao(sobra)} a mais de pausa no total "
                  "(nunca fala). Para corte exato: --modo converter.")
        if perdidos:
            print(f"  [aviso] {perdidos} pausa(s) curtas demais para cortar sem reconverter ficam inteiras.")
    elif modo == "converter":
        print(f"Modo converter ({motivo}): H.264 preset {video_tools.X264_PRESET}, "
              f"CRF {video_tools.X264_CRF}, AAC, {tamanho[0]}x{tamanho[1]} a {taxa} fps.")
        print("  Uma passada pelo arquivo inteiro: nos trechos removidos o video so e lido, "
              "e o progresso pode parar por alguns instantes.")
    else:
        print(f"Modo normalizar ({motivo}): converte o video inteiro e corta sem perda depois (mais demorado).")
    print(f"Editado:  {saida}")
    print(f"Original: vai para {video.parent / PASTA_ORIGINAIS}/ junto com a lista de cortes.")
    if saida.exists() and saida.resolve() != video.resolve() and not args.sim:
        if not sim_nao(f"{saida} ja existe e nao e o original. Substituir?"):
            return
    if not args.sim and not sim_nao("Gerar o video editado agora?", padrao=True):
        return

    saida_dir.mkdir(parents=True, exist_ok=True)
    proporcao = final / duracao if duracao else 1
    necessario = info.size * proporcao * (2.2 if modo == "copia" else 1.5)
    if modo != "copia":
        necessario += info.size * 1.5  # se o plano B for preciso: o video inteiro convertido
    if not conferir_espaco(saida_dir, necessario, args.sim):
        return
    limpar_temporarios(saida_dir, video)
    temporario = saida_dir / f".{video.stem}.cortando.mp4"
    try:
        if modo == "copia":
            try:
                cortar_copiando(video, plano, faixa, temporario)
                conferir_resultado(temporario, final, max(1.0, 0.3 * len(plano)))
            except RuntimeError as erro:
                log.error("corte por copia falhou: %s", erro)
                print(f"  [aviso] o corte sem reconverter falhou ({erro}).")
                print("  Fazendo pelo modo converter.")
                modo, final = "converter", sum(b - a for a, b in quadros) / taxa
                limpar_temporarios(saida_dir, video)
        if modo == "converter":
            try:
                cortar_convertendo(video, info, relatorio, quadros, taxa, tamanho, faixa, temporario)
                conferir_resultado(temporario, final, max(2.0, final * 0.002))
            except RuntimeError as erro:
                log.error("conversao direta falhou: %s", erro)
                print(f"  [aviso] a conversao direta falhou: {erro}")
                print("  Plano B: converter o video inteiro numa passada e cortar sem perda depois "
                      "(mais demorado, mas e o caminho mais simples para o ffmpeg).")
                limpar_temporarios(saida_dir, video)
                modo = "normalizar"
        if modo == "normalizar":
            total = round(limite * taxa) / taxa
            cortar_normalizando(video, info, relatorio, quadros, taxa, tamanho, faixa, temporario, total)
            conferir_resultado(temporario, final, max(2.0, final * 0.002) + 0.05 * len(quadros))
        # Tudo certo: original para orig/ e o editado no lugar (ou em --saida).
        guardado = guardar_original(video, lista)
        os.replace(temporario, saida)
        log.info("editado salvo em %s", saida)
    except RuntimeError as erro:
        log.error("corte nao concluido: %s", erro)
        sys.exit(f"[erro] {erro}. O original nao foi alterado.")
    finally:
        limpar_temporarios(saida_dir, video)

    tamanho_saida = saida.stat().st_size
    original = guardado.stat().st_size
    print(f"[ok] {saida} ({fmt_duracao(final)}, {tamanho_saida / 1024 ** 2:.0f} MB; "
          f"original {original / 1024 ** 2:.0f} MB)")
    print(f"     Original e lista de cortes em {guardado.parent}/")
    if modo != "copia" and tamanho_saida > original * final / duracao * 1.1:
        print("  [aviso] a conversao ficou maior que o original (proporcionalmente).")
    if tamanho_saida > 2000 * 1024 ** 2:
        print("Acima de 2000 MB: o ttm.py vai dividir em partes (PART1, PART2...) na hora de enviar.")


# ===== Linha de comando =====

def main():
    parser = argparse.ArgumentParser(
        description="Detecta pausas em gravacoes de aula, ajuda a revisar e corta o video.",
        epilog="Fluxo: [calibrar] -> detectar -> revisar (ou editar o .cortes.txt) -> cortar",
    )
    comandos = parser.add_subparsers(dest="comando", required=True)
    retangulo = "x,y,largura,altura em %% da tela (pode repetir)"

    p = comandos.add_parser("calibrar", help="Mostra e salva as regioes da tela ignoradas (cameras...).")
    p.add_argument("video", help="Um video representativo do curso.")
    p.add_argument("--ignorar", action="append", metavar="RET", help=f"Ignora tambem esta area: {retangulo}.")
    p.add_argument("--analisar", action="append", metavar="RET",
                   help=f"Analisa SO esta area (ex.: o slide): {retangulo}.")
    p.add_argument("--sem-auto", action="store_true", help="Nao detecta as areas automaticamente.")
    p.add_argument("--momento", help="Instante do quadro da previa (padrao: meio do video).")
    p.add_argument("--mostrar", action="store_true", help="So mostra a mascara ja salva na pasta.")
    p.set_defaults(func=calibrar)

    p = comandos.add_parser("detectar", help="Gera a lista de pausas (<video>.cortes.txt).")
    p.add_argument("videos", nargs="*", help="Videos ou pastas (padrao: pasta atual).")
    p.add_argument("--minimo", type=float, default=MINIMO, help=f"Pausa minima em segundos (padrao {MINIMO:g}).")
    p.add_argument("--juntar", type=float, default=JUNTAR,
                   help=f"Une pausas separadas por ruido de ate N s (padrao {JUNTAR:g}).")
    p.add_argument("--margem", type=float, default=MARGEM,
                   help=f"Segundos mantidos antes/depois de cada pausa (padrao {MARGEM:g}).")
    p.add_argument("--limiar", type=float, default=None,
                   help="Limiar fixo em dB (ex.: -35). Padrao: automatico pelo nivel da fala.")
    p.add_argument("--faixa", type=int, default=None,
                   help="Usa so esta faixa de audio (1, 2...). Padrao: silencio em todas.")
    p.add_argument("--tela", choices=["auto", "dica", "nao"], default="auto",
                   help="auto: tela parada vira CORTAR; dica: so informa (tudo REVISAR); nao: nao analisa.")
    p.add_argument("--sem-tela", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--ignorar", action="append", metavar="RET",
                   help=f"Ignora esta area nesta execucao (no lugar da mascara salva): {retangulo}.")
    p.add_argument("--analisar", action="append", metavar="RET", help=f"Analisa SO esta area: {retangulo}.")
    p.add_argument("--forcar", action="store_true", help="Sobrescreve listas existentes sem perguntar.")
    p.set_defaults(func=detectar)

    p = comandos.add_parser("revisar", help="Assiste as pausas REVISAR e decide cortar ou manter.")
    p.add_argument("alvo", help="Video ou o .cortes.txt dele.")
    p.add_argument("--todos", action="store_true", help="Passa por todas as pausas, nao so as REVISAR.")
    p.add_argument("--player", choices=[item[0] for item in PLAYERS] + ["sistema"],
                   help="Player (padrao: o primeiro disponivel entre mpv, vlc, mplayer, ffplay; "
                        "'sistema' = player padrao, sem pular para o tempo).")
    p.add_argument("--contexto", type=float, default=3.0, help="Segundos antes/depois mostrados (padrao 3).")
    p.set_defaults(func=revisar)

    p = comandos.add_parser("cortar", help="Gera o video sem os trechos CORTAR.")
    p.add_argument("alvo", help="Video ou o .cortes.txt dele.")
    p.add_argument("--saida", help="Pasta do editado (padrao: o lugar do original, que vai para orig/).")
    p.add_argument("--modo", choices=["auto", "copia", "converter", "normalizar"], default="auto",
                   help="auto: corta sem reconverter se o video ja for H.264/AAC, senao converte; "
                        "copia: sempre sem reconverter (corte no keyframe); converter: sempre reconverte "
                        "(corte exato, uma passada); normalizar: converte o video inteiro e depois corta "
                        "sem perda (o plano B automatico, mais demorado).")
    p.add_argument("--faixa", type=int, default=None, help="Faixa de audio do resultado (padrao 1).")
    p.add_argument("--crf", type=int, default=video_tools.X264_CRF, choices=range(15, 36), metavar="N",
                   help=f"Qualidade H.264 no modo converter (padrao {video_tools.X264_CRF}).")
    p.add_argument("--preset", default=video_tools.X264_PRESET, choices=video_tools.X264_PRESETS,
                   help=f"Velocidade H.264 no modo converter (padrao {video_tools.X264_PRESET}).")
    p.add_argument("--sim", action="store_true", help="Nao pede confirmacao (gera e substitui um editado que ja exista).")
    p.set_defaults(func=cortar)

    args = parser.parse_args()
    caminho_log = iniciar_log()
    inicio = time.monotonic()
    codigo = 0
    try:
        registrar_ambiente(args)
        args.func(args)
    except (KeyboardInterrupt, EOFError):
        # Ctrl+C ou Ctrl+D: o que ja foi decidido no revisar esta salvo.
        log.warning("interrompido pelo usuario (Ctrl+C/Ctrl+D)")
        print("\nInterrompido.")
        codigo = 130
    except SystemExit as saida:
        if isinstance(saida.code, str):
            log.error("encerrado: %s", saida.code)
            print(saida.code, file=sys.stderr)
            codigo = 1
        else:
            codigo = saida.code or 0
    except Exception:  # erro inesperado: vai inteiro para o log
        log.exception("erro inesperado")
        print("\n[erro inesperado] o script parou; os detalhes estao no log.", file=sys.stderr)
        codigo = 1
    finally:
        log.info("fim: codigo %s em %.0f s; avisos/erros registrados: %d",
                 codigo, time.monotonic() - inicio, ESTADO_LOG["problemas"])
        logging.shutdown()
    if caminho_log and (codigo or ESTADO_LOG["problemas"]):
        print(f"Log desta execucao (para diagnostico): {caminho_log}", file=sys.stderr)
    sys.exit(codigo)


if __name__ == "__main__":
    main()
