"""Legenda animada palavra por palavra, no formato ASS (queimada no video pelo ffmpeg)."""

MAX_PALAVRAS = 3
MAX_LETRAS = 16
PAUSA_QUEBRA = 0.6

CABECALHO = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Corte,{fonte},{tamanho},&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,7,3,{alinhamento},60,60,{margem},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _tempo(t):
    t = max(t, 0)
    h = int(t // 3600)
    m = int(t % 3600 // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _limpar(palavra):
    return palavra.strip().strip('.,;:"()[]').upper().replace("{", "").replace("}", "")


def _agrupar(palavras):
    grupos, atual, letras = [], [], 0
    for i, p in enumerate(palavras):
        texto = _limpar(p["w"])
        if not texto:
            continue
        if atual and (len(atual) >= MAX_PALAVRAS or letras + len(texto) > MAX_LETRAS):
            grupos.append(atual)
            atual, letras = [], 0
        atual.append({"t": texto, "s": p["s"], "e": p["e"]})
        letras += len(texto)
        prox = palavras[i + 1] if i + 1 < len(palavras) else None
        fim_frase = p["w"].rstrip().endswith((".", "?", "!", ","))
        if prox is None or fim_frase or prox["s"] - p["e"] > PAUSA_QUEBRA:
            grupos.append(atual)
            atual, letras = [], 0
    if atual:
        grupos.append(atual)
    return grupos


def gerar_ass(palavras, inicio_corte, destino, layout="crop", fonte="Poppins", destaque="&H0000F6FF&"):
    """Escreve o .ass com tempos relativos ao inicio do corte.

    destaque: cor da palavra falada, em BGR (padrao: amarelo).
    """
    if layout == "split":  # legenda na emenda entre os dois quadros
        alinhamento, margem = 5, 0
    else:
        alinhamento, margem = 2, 430
    linhas = [CABECALHO.format(fonte=fonte, tamanho=92, alinhamento=alinhamento, margem=margem)]
    for grupo in _agrupar(palavras):
        for i, ativa in enumerate(grupo):
            ini = ativa["s"] - inicio_corte
            fim = (grupo[i + 1]["s"] if i + 1 < len(grupo) else ativa["e"] + 0.12) - inicio_corte
            if fim - ini < 0.05:
                fim = ini + 0.05
            partes = []
            for j, p in enumerate(grupo):
                if j == i:
                    partes.append("{\\c" + destaque + "\\fscx108\\fscy108}" + p["t"] + "{\\c&HFFFFFF&\\fscx100\\fscy100}")
                else:
                    partes.append(p["t"])
            linhas.append(f"Dialogue: 0,{_tempo(ini)},{_tempo(fim)},Corte,,0,0,0,,{' '.join(partes)}\n")
    with open(destino, "w", encoding="utf-8") as f:
        f.writelines(linhas)
