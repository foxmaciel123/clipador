"""Transcricao com tempo por palavra.

Dois caminhos:
  - API (Groq ou OpenAI): rapido, pago por minuto de audio.
  - local (faster-whisper): gratuito, roda na CPU/GPU do servidor.

Saida padrao: {"duracao": float, "palavras": [{"w": str, "s": float, "e": float}]}
"""
import json
import os
import subprocess
import tempfile

BLOCO_SEG = 20 * 60  # a API aceita ate 25 MB por arquivo; 20 min em 48 kbps fica bem abaixo

APIS = {
    "groq": {
        "base": "https://api.groq.com/openai/v1",
        "chave": "GROQ_API_KEY",
        "modelo": "whisper-large-v3-turbo",
    },
    "openai": {
        "base": "https://api.openai.com/v1",
        "chave": "OPENAI_API_KEY",
        "modelo": "whisper-1",
    },
}


def duracao_midia(caminho):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", caminho],
        capture_output=True, text=True, check=True)
    return float(r.stdout.strip())


def _extrair_audio(video, destino, inicio=None, duracao=None):
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if inicio is not None:
        cmd += ["-ss", f"{inicio:.3f}"]
    cmd += ["-i", video]
    if duracao is not None:
        cmd += ["-t", f"{duracao:.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", destino]
    subprocess.run(cmd, check=True)


def _via_api(video, backend, idioma):
    import requests

    cfg = APIS[backend]
    chave = os.environ.get(cfg["chave"])
    if not chave:
        raise RuntimeError(f"Defina {cfg['chave']} no arquivo .env para usar a transcricao via {backend}.")
    modelo = os.environ.get("WHISPER_MODELO_API", cfg["modelo"])
    total = duracao_midia(video)
    palavras = []
    with tempfile.TemporaryDirectory() as tmp:
        inicio = 0.0
        while inicio < total:
            trecho = min(BLOCO_SEG, total - inicio)
            audio = os.path.join(tmp, f"bloco_{int(inicio)}.mp3")
            _extrair_audio(video, audio, inicio, trecho)
            with open(audio, "rb") as f:
                resp = requests.post(
                    cfg["base"] + "/audio/transcriptions",
                    headers={"Authorization": f"Bearer {chave}"},
                    files={"file": (os.path.basename(audio), f, "audio/mpeg")},
                    data=[("model", modelo), ("response_format", "verbose_json"),
                          ("timestamp_granularities[]", "word"), ("language", idioma)],
                    timeout=600)
            if resp.status_code != 200:
                raise RuntimeError(f"Transcricao falhou ({resp.status_code}): {resp.text[:300]}")
            for p in resp.json().get("words", []):
                palavras.append({"w": p["word"].strip(),
                                 "s": round(p["start"] + inicio, 3),
                                 "e": round(p["end"] + inicio, 3)})
            inicio += trecho
    return {"duracao": total, "palavras": palavras}


def _via_local(video, idioma):
    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        raise RuntimeError("Instale o faster-whisper: pip install faster-whisper") from e

    tamanho = os.environ.get("WHISPER_MODELO_LOCAL", "small")
    modelo = WhisperModel(tamanho, device="auto", compute_type="int8")
    # o audio e lido pelo ffmpeg e entregue pronto ao modelo: assim o faster-whisper
    # nao usa a biblioteca PyAV, que mudou de interface nas versoes novas
    audio = _audio_em_memoria(video)
    if audio.size == 0:
        raise RuntimeError("O video nao tem trilha de audio.")
    segmentos, _info = modelo.transcribe(audio, language=idioma, word_timestamps=True, vad_filter=True)
    palavras = []
    for seg in segmentos:
        for p in seg.words or []:
            palavras.append({"w": p.word.strip(), "s": round(p.start, 3), "e": round(p.end, 3)})
    return {"duracao": duracao_midia(video), "palavras": palavras}


def _audio_em_memoria(video):
    """Audio mono 16 kHz em float32, do jeito que o Whisper espera."""
    import numpy as np

    r = subprocess.run(["ffmpeg", "-v", "error", "-i", video, "-vn", "-ac", "1", "-ar", "16000",
                        "-f", "s16le", "-"], capture_output=True)
    if r.returncode != 0:
        raise RuntimeError("Nao consegui ler o audio do video: " + r.stderr.decode(errors="replace")[-300:])
    return np.frombuffer(r.stdout, np.int16).astype(np.float32) / 32768.0


def transcrever(video, backend="auto", idioma="pt", cache=None):
    """Transcreve o video. Com `cache`, reaproveita a transcricao ja salva."""
    if cache and os.path.exists(cache):
        with open(cache, encoding="utf-8") as f:
            return json.load(f)
    if backend == "auto":
        if os.environ.get("GROQ_API_KEY"):
            backend = "groq"
        elif os.environ.get("OPENAI_API_KEY"):
            backend = "openai"
        else:
            backend = "local"
    resultado = _via_local(video, idioma) if backend == "local" else _via_api(video, backend, idioma)
    if not resultado["palavras"]:
        raise RuntimeError("A transcricao voltou vazia. O video tem fala audivel?")
    if cache:
        with open(cache, "w", encoding="utf-8") as f:
            json.dump(resultado, f, ensure_ascii=False)
    return resultado
