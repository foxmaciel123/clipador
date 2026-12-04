"""Estilo visual dos cortes (o perfil de marca de cada cliente).

Regras de edicao adaptadas do material de referencia:
- a cor de destaque vai so na palavra-chave e na palavra falada, nunca no texto inteiro;
- algo muda a cada 2 a 4 s, sempre na palavra falada (zoom e destaque);
- a tela so mostra o que foi falado (o gancho do topo e um trecho literal da fala).
"""
import json
import os

PASTA_FONTES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fontes")

# familia: nome que o libass procura dentro de fontes/; tamanho em px a 1080x1920;
# letras: quantas letras cabem numa linha de legenda sem estourar a largura
FONTES = {
    "Poppins": {"arquivo": "Poppins-Bold.ttf", "familia": "Poppins", "negrito": -1, "tamanho": 118, "letras": 12},
    "Anton": {"arquivo": "Anton-Regular.ttf", "familia": "Anton", "negrito": 0, "tamanho": 146, "letras": 17},
    "Archivo Black": {"arquivo": "ArchivoBlack-Regular.ttf", "familia": "Archivo Black", "negrito": 0, "tamanho": 108, "letras": 11},
    "Inter": {"arquivo": "Inter-ExtraBold.otf", "familia": "Inter ExtraBold", "negrito": 0, "tamanho": 116, "letras": 12},
    "Kanit": {"arquivo": "Kanit-ExtraBold.ttf", "familia": "Kanit ExtraBold", "negrito": 0, "tamanho": 120, "letras": 12},
    "Bebas Neue": {"arquivo": "BebasNeue-Regular.ttf", "familia": "Bebas Neue", "negrito": 0, "tamanho": 156, "letras": 18},
}

OPCOES = {
    "legenda": ("contorno", "caixa"),
    "posicao": ("baixo", "meio"),
    "gancho": ("inicio", "todo", "desligado"),
    "zoom": ("dinamico", "leve", "desligado"),
}

PADRAO = {
    "nome": "Padrão",
    "cor": "#FFD60A",
    "fonte": "Poppins",
    "legenda": "contorno",
    "posicao": "baixo",
    "maiusculas": True,
    "gancho": "todo",
    "zoom": "dinamico",
    "cortar_silencio": True,
}


def normalizar(dados):
    """Completa e valida um estilo vindo do painel ou de um arquivo."""
    e = dict(PADRAO)
    for chave, valor in (dados or {}).items():
        if chave in PADRAO:
            e[chave] = valor
    cor = str(e["cor"]).strip()
    if not (len(cor) == 7 and cor.startswith("#") and all(c in "0123456789abcdefABCDEF" for c in cor[1:])):
        cor = PADRAO["cor"]
    e["cor"] = cor.upper()
    if e["fonte"] not in FONTES:
        e["fonte"] = PADRAO["fonte"]
    for chave, validos in OPCOES.items():
        if e[chave] not in validos:
            e[chave] = PADRAO[chave]
    e["maiusculas"] = bool(e["maiusculas"])
    e["cortar_silencio"] = bool(e["cortar_silencio"])
    e["nome"] = str(e["nome"]).strip()[:60] or PADRAO["nome"]
    return e


def carregar(caminho):
    if caminho and os.path.exists(caminho):
        with open(caminho, encoding="utf-8") as f:
            return normalizar(json.load(f))
    return normalizar({})


def cor_ass(hex_cor, alfa=0):
    """#RRGGBB -> &HAABBGGRR (formato de cor do ASS; alfa 0 = opaco)."""
    r, g, b = hex_cor[1:3], hex_cor[3:5], hex_cor[5:7]
    return f"&H{alfa:02X}{b}{g}{r}".upper()


def cor_clara(hex_cor):
    r, g, b = (int(hex_cor[i:i + 2], 16) for i in (1, 3, 5))
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) > 150
