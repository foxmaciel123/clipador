"""Legenda animada e gancho do topo, no formato ASS (queimados no video pelo ffmpeg/libass).

- 3 a 6 palavras por vez, quebrando na pausa e na pontuacao, sem estourar a largura;
- a palavra falada acende na cor da marca no inicio exato dela;
- a palavra-chave fica na cor da marca e maior enquanto o grupo dela esta na tela;
- o gancho do topo e um trecho literal da fala.
"""
import estilo as est

PAUSA_QUEBRA = 0.35

CABECALHO = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{estilos}
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _tempo(t):
    t = max(t, 0)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def _texto(palavra, maiusculas):
    t = palavra.strip().strip('"()[]').replace("{", "").replace("}", "").replace("\\", "")
    t = t.rstrip(",;:.") if not t.endswith("...") else t.rstrip(".")
    return t.upper() if maiusculas else t


def _agrupar(palavras, letras_max):
    grupos, atual, letras = [], [], 0
    for i, p in enumerate(palavras):
        if not p["t"]:
            continue
        if atual and (len(atual) >= 3 or letras + len(p["t"]) + 1 > letras_max):
            grupos.append(atual)
            atual, letras = [], 0
        atual.append(p)
        letras += len(p["t"]) + 1
        prox = palavras[i + 1] if i + 1 < len(palavras) else None
        fim_frase = p["w"].rstrip().endswith((".", "?", "!"))
        virgula = p["w"].rstrip().endswith((",", ";", ":")) and len(atual) >= 3
        if prox is None or fim_frase or virgula or prox["s"] - p["e"] > PAUSA_QUEBRA:
            grupos.append(atual)
            atual, letras = [], 0
    if atual:
        grupos.append(atual)
    return grupos


def gerar_ass(palavras, destino, e, layout="crop", chaves=(), gancho=None, duracao=None):
    """palavras: [{w, s, e}] com tempos relativos ao corte final; chaves: indices das palavras-chave."""
    e = est.normalizar(e)
    f = est.FONTES[e["fonte"]]
    destaque = est.cor_ass(e["cor"])
    branco, preto = "&H00FFFFFF", "&H00000000"

    if e["legenda"] == "caixa":
        borda, contorno, sombra, cor_borda = 3, 16, 0, "&H38101010"
    else:
        borda, contorno, sombra, cor_borda = 1, 9, 4, preto
    if layout == "split" or e["posicao"] == "meio":
        alinhamento, margem = 5, 0
    else:
        alinhamento, margem = 2, 430
    estilos = (f"Style: Corte,{f['familia']},{f['tamanho']},{branco},{branco},{cor_borda},&H80000000,"
               f"{f['negrito']},0,0,0,100,100,0,0,{borda},{contorno},{sombra},{alinhamento},50,50,{margem},1\n")

    # gancho: caixa na cor da marca, texto escuro ou claro conforme o contraste
    tamanho_gancho = int(f["tamanho"] * 0.72)
    texto_gancho = "&H00101010" if est.cor_clara(e["cor"]) else branco
    estilos += (f"Style: Gancho,{f['familia']},{tamanho_gancho},{texto_gancho},{texto_gancho},{destaque},&H00000000,"
                f"{f['negrito']},0,0,0,100,100,0,0,3,24,0,8,80,80,230,1\n")

    itens = [{"w": p["w"], "t": _texto(p["w"], e["maiusculas"]), "s": p["s"], "e": p["e"], "i": i}
             for i, p in enumerate(palavras)]
    chaves = set(chaves)
    linhas = [CABECALHO.format(estilos=estilos)]

    if gancho and e["gancho"] != "desligado":
        fim = (duracao or 3.8) if e["gancho"] == "todo" else min(3.8, duracao or 3.8)
        txt = gancho.replace("{", "").replace("}", "").replace("\\", "").replace("\n", " ").strip()
        txt = txt.upper() if e["maiusculas"] else txt
        linhas.append(f"Dialogue: 1,{_tempo(0.1)},{_tempo(fim)},Gancho,,0,0,0,,"
                      f"{{\\q0\\fad(160,220)}}{txt}\n")

    grupos = _agrupar(itens, f["letras"])
    for g, grupo in enumerate(grupos):
        fim_grupo = grupo[-1]["e"] + 0.12
        if g + 1 < len(grupos):
            prox_inicio = grupos[g + 1][0]["s"]
            if prox_inicio - grupo[-1]["e"] < 0.3:  # evita piscar entre grupos colados
                fim_grupo = prox_inicio
            fim_grupo = min(fim_grupo, prox_inicio)
        for k, ativa in enumerate(grupo):
            ini = ativa["s"]
            fim = grupo[k + 1]["s"] if k + 1 < len(grupo) else fim_grupo
            if fim - ini < 0.04:
                fim = ini + 0.04
            partes = []
            for p in grupo:
                chave = p["i"] in chaves
                tam = 128 if chave else 100
                if p is ativa:
                    tam += 14
                cor = destaque if chave else branco
                partes.append(f"{{\\c{cor}\\fscx{tam}\\fscy{tam}}}{p['t']}")
            linhas.append(f"Dialogue: 0,{_tempo(ini)},{_tempo(fim)},Corte,,0,0,0,,{' '.join(partes)}\n")

    with open(destino, "w", encoding="utf-8") as arq:
        arq.writelines(linhas)
