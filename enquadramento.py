"""Decide como transformar o trecho em 9:16 e monta o filtro do ffmpeg.

Layouts:
  vertical - o video ja e vertical: so ajusta o tamanho.
  crop     - uma pessoa falando: recorte centralizado no rosto.
  split    - duas pessoas (podcast): um recorte de cada, empilhados.
  fit      - sem rosto dominante (live de loja, produto): quadro inteiro
             sobre fundo desfocado, sem cortar nada.
"""
import json
import os
import statistics
import subprocess

LARG, ALT = 1080, 1920


def info_video(caminho):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height:stream_side_data=rotation", "-of", "json", caminho],
        capture_output=True, text=True, check=True)
    s = json.loads(r.stdout)["streams"][0]
    w, h = int(s["width"]), int(s["height"])
    rot = 0
    for sd in s.get("side_data_list", []):
        rot = abs(int(sd.get("rotation", 0)))
    if rot in (90, 270):  # gravado no celular em pe
        w, h = h, w
    return w, h


def _par(v):
    v = int(round(v))
    return v - (v % 2)


def _quadros_amostra(video, inicio, fim, w, h, max_amostras, so_chave):
    """Quadros do trecho, ja pequenos e em cinza, direto do ffmpeg.

    so_chave: decodifica so os quadros-chave (rapido em qualquer codec, inclusive AV1 a 60 fps).
    Sem isso decodifica o trecho inteiro e pega quadros espacados.
    """
    import numpy as np

    larg = min(640, w - w % 2)
    alt = max(2, int(round(h * larg / w / 2)) * 2)
    tam = larg * alt
    dur = fim - inicio
    passo = max(dur / max_amostras, 0.5)
    espaco = f"(isnan(prev_selected_t)+gte(t-prev_selected_t,{passo:.3f}))"
    seletor = f"eq(pict_type,I)*{espaco}" if so_chave else espaco
    cmd = ["ffmpeg", "-v", "error", *(["-skip_frame", "nokey"] if so_chave else []),
           "-ss", f"{inicio:.3f}", "-i", video, "-t", f"{dur:.3f}", "-an", "-sn", "-dn",
           "-vf", f"select='{seletor}',scale={larg}:{alt},format=gray",
           "-fps_mode", "passthrough", "-frames:v", str(max_amostras + 2), "-f", "rawvideo", "-"]
    r = subprocess.run(cmd, capture_output=True, timeout=900)
    dados = r.stdout
    return [np.frombuffer(dados, np.uint8, count=tam, offset=i * tam).reshape(alt, larg)
            for i in range(len(dados) // tam)], larg / w


def _detectar_rostos(video, inicio, fim, max_amostras=24):
    import cv2

    xml = os.path.join(os.path.dirname(os.path.abspath(__file__)), "modelos", "haarcascade_frontalface_default.xml")
    if not os.path.exists(xml):
        xml = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
    cascata = cv2.CascadeClassifier(xml)
    if cascata.empty():
        raise RuntimeError("Detector de rosto nao encontrado (modelos/haarcascade_frontalface_default.xml).")
    w, h = info_video(video)  # o ffmpeg ja entrega o quadro girado (celular em pe)
    quadros, escala = _quadros_amostra(video, inicio, fim, w, h, max_amostras, so_chave=True)
    if len(quadros) < 4:  # quadros-chave raros demais: decodifica o trecho
        quadros, escala = _quadros_amostra(video, inicio, fim, w, h, max_amostras, so_chave=False)
    if not quadros:
        raise RuntimeError("nao consegui ler quadros do video")
    amostras = []
    for cinza in quadros:
        minimo = int(cinza.shape[0] * 0.07)
        achados = cascata.detectMultiScale(cinza, scaleFactor=1.1, minNeighbors=6, minSize=(minimo, minimo))
        amostras.append([{"cx": (x + fw / 2) / escala, "cy": (y + fh / 2) / escala, "tam": fw / escala}
                         for (x, y, fw, fh) in achados])
    return amostras


def analisar(video, inicio, fim, modo="auto"):
    """Devolve o layout escolhido e os parametros de recorte."""
    w, h = info_video(video)
    if modo == "auto" and w / h <= 0.62:
        return {"layout": "vertical", "w": w, "h": h}
    if modo == "fit":
        return {"layout": "fit", "w": w, "h": h}

    try:
        amostras = _detectar_rostos(video, inicio, fim)
    except Exception as erro:  # sem detector de rosto: quadro inteiro, sem derrubar o processamento
        print(f"  aviso: deteccao de rosto falhou ({erro}); usando quadro inteiro.", flush=True)
        return {"layout": "fit", "w": w, "h": h}
    com_rosto = [a for a in amostras if a]
    taxa = len(com_rosto) / max(len(amostras), 1)

    if modo == "auto" and taxa < 0.4:
        return {"layout": "fit", "w": w, "h": h, "taxa_rosto": round(taxa, 2)}
    if not com_rosto:  # modo forcado sem rosto nenhum: centraliza
        return {"layout": "crop", "w": w, "h": h, "cx": w / 2, "taxa_rosto": 0.0}

    # duas pessoas: dois rostos bem separados na maior parte das amostras
    duplas = []
    for a in com_rosto:
        if len(a) >= 2:
            dois = sorted(sorted(a, key=lambda r: -r["tam"])[:2], key=lambda r: r["cx"])
            if dois[1]["cx"] - dois[0]["cx"] > 0.28 * w:
                duplas.append(dois)
    eh_dupla = len(duplas) >= 0.5 * len(com_rosto)

    if modo == "split" or (modo == "auto" and eh_dupla):
        if duplas:
            esq = {k: statistics.median(d[0][k] for d in duplas) for k in ("cx", "cy")}
            dire = {k: statistics.median(d[1][k] for d in duplas) for k in ("cx", "cy")}
        else:  # forcado, mas so achou um rosto: divide o quadro ao meio
            esq, dire = {"cx": w * 0.25, "cy": h / 2}, {"cx": w * 0.75, "cy": h / 2}
        return {"layout": "split", "w": w, "h": h, "esq": esq, "dir": dire, "taxa_rosto": round(taxa, 2)}

    principais = [max(a, key=lambda r: r["tam"]) for a in com_rosto]
    cx = statistics.median(r["cx"] for r in principais)
    cy = statistics.median(r["cy"] for r in principais)
    return {"layout": "crop", "w": w, "h": h, "cx": cx, "cy": cy, "taxa_rosto": round(taxa, 2)}


def _recorte(w, h, proporcao, cx, cy):
    """Maior recorte com a proporcao pedida, centrado em (cx, cy), dentro do quadro."""
    cw, ch = h * proporcao, h
    if cw > w:
        cw, ch = w, w / proporcao
    cw, ch = _par(cw), _par(ch)
    x = _par(min(max(cx - cw / 2, 0), w - cw))
    y = _par(min(max(cy - ch / 2, 0), h - ch))
    return cw, ch, x, y


def montar_filtro(plano, escala=None):
    """Cadeia de filtros que leva [0:v] ate 1080x1920 (rotulo de saida [v]).

    escala: no layout crop, troca a ampliacao fixa por outra (o zoom quadro a quadro ja em 1080x1920).
    """
    w, h, layout = plano["w"], plano["h"], plano["layout"]
    if layout == "vertical":
        return (f"[0:v]scale={LARG}:{ALT}:force_original_aspect_ratio=decrease,"
                f"pad={LARG}:{ALT}:(ow-iw)/2:(oh-ih)/2,setsar=1[v]")
    if layout == "crop":
        cw, ch, x, y = _recorte(w, h, LARG / ALT, plano["cx"], h / 2)
        return f"[0:v]crop={cw}:{ch}:{x}:{y},{escala or f'scale={LARG}:{ALT}'},setsar=1[v]"
    if layout == "split":
        meio = ALT // 2
        partes = []
        for nome, lado in (("a", plano["esq"]), ("b", plano["dir"])):
            cw, ch, x, y = _recorte(w, h, LARG / meio, lado["cx"], lado["cy"])
            partes.append(f"[{nome}0]crop={cw}:{ch}:{x}:{y},scale={LARG}:{meio}[{nome}1]")
        return f"[0:v]split[a0][b0];{partes[0]};{partes[1]};[a1][b1]vstack,setsar=1[v]"
    # fit
    return (f"[0:v]split[f0][b0];"
            f"[b0]scale={LARG}:{ALT}:force_original_aspect_ratio=increase,crop={LARG}:{ALT},"
            f"gblur=sigma=28,eq=brightness=-0.08[b1];"
            f"[f0]scale={LARG}:-2[f1];"
            f"[b1][f1]overlay=(W-w)/2:(H-h)/2,setsar=1[v]")


def ancora(plano):
    """Ponto (0 a 1) do quadro final para onde o zoom mira: o rosto no recorte de uma pessoa, o centro no resto."""
    if plano["layout"] != "crop" or "cy" not in plano:
        return 0.5, 0.42
    w, h = plano["w"], plano["h"]
    cw, ch, x, y = _recorte(w, h, LARG / ALT, plano["cx"], h / 2)
    ax = (plano["cx"] - x) / cw
    ay = (plano["cy"] - y) / ch
    return min(max(ax, 0.2), 0.8), min(max(ay, 0.15), 0.7)
