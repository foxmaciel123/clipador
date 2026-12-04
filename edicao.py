"""Decisoes de edicao de cada corte: silencios cortados, palavras-chave, zoom e gancho.

Tudo trabalha com tempos relativos ao inicio do corte (segundos).
"""
import re
import unicodedata

PAUSA_MAX = 0.45      # pausa maior que isso e cortada
FOLGA = 0.12          # respiro mantido antes e depois da fala
ESPACO_CHAVE = 2.2    # distancia minima entre duas palavras-chave
ESPACO_ZOOM = 2.5     # distancia minima entre duas trocas de enquadramento

PARADAS = set("""a o as os um uma uns umas de do da dos das no na nos nas em ao aos à às e ou que se
pra pro pros pras para por com sem mas como mais muito muita já não sim é foi ser ter tem tá ta
eu tu ele ela nós vós eles elas você vocês me te lhe nos isso isto esse essa este esta aquele aquela
seu sua seus suas meu minha meus minhas nosso nossa então aí daí lá cá aqui ali né tipo assim
quando onde porque porquê pois também só bem vai vou vamos era está estou estão""".split())

ENFASE = set("""dinheiro vender venda vendas cliente clientes lucro faturar faturamento resultado resultados
grátis gratis simples rápido rapido milhão milhao milhões mil dobrar triplicar erro erros segredo medo
incrível incrivel absurdo promoção promocao desconto nunca sempre ninguém ninguem todo todos maior melhor
pior único unico primeiro verdade problema solução solucao método metodo estratégia estrategia""".split())


def sem_acento(t):
    return "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")


def limpo(palavra):
    return sem_acento(re.sub(r"[^\w]", "", palavra.lower()))


# ---------------- silencios ----------------

def intervalos_de_fala(palavras, duracao, cortar=True):
    """Trechos do corte que ficam. Sem corte de silencio, devolve o corte inteiro."""
    if not cortar or not palavras:
        return [(0.0, duracao)]
    trechos = []
    inicio = max(0.0, palavras[0]["s"] - FOLGA)
    fim_fala = palavras[0]["e"]
    for p in palavras[1:]:
        if p["s"] - fim_fala > PAUSA_MAX:
            fim = min(fim_fala + FOLGA, p["s"])
            trechos.append((inicio, fim))
            inicio = max(p["s"] - FOLGA, fim)
        fim_fala = max(fim_fala, p["e"])
    trechos.append((inicio, min(fim_fala + FOLGA + 0.2, duracao)))
    # alinha as bordas aos quadros (30 fps): video e audio cortam exatamente no mesmo ponto, sem dessincronizar
    alinhados = [(round(a * 30) / 30, round(b * 30) / 30) for a, b in trechos]
    return [(round(a, 4), round(b, 4)) for a, b in alinhados if b - a > 0.05]


def remapear(t, trechos):
    """Tempo no corte original -> tempo depois de tirar os silencios."""
    acumulado = 0.0
    for a, b in trechos:
        if t < a:
            return acumulado
        if t <= b:
            return acumulado + (t - a)
        acumulado += b - a
    return acumulado


def duracao_final(trechos):
    return sum(b - a for a, b in trechos)


def filtro_selecao(trechos):
    """Expressao do select/aselect do ffmpeg que mantem so os trechos de fala."""
    # intervalo meio aberto [a, b): cada trecho vira exatamente (b - a) * 30 quadros
    return "+".join(f"between(t,{a:.4f},{b - 0.001:.4f})" for a, b in trechos)


# ---------------- palavras-chave ----------------

def nota_palavra(texto):
    w = limpo(texto)
    if not w or w in PARADAS:
        return 0.0
    nota = 1.0
    if w in {sem_acento(x) for x in ENFASE}:
        nota += 3
    if re.search(r"\d", w):
        nota += 3
    if len(w) >= 6:
        nota += 1
    if texto.rstrip().endswith(("!", "?")):
        nota += 0.5
    return nota


def chaves_por_regra(palavras):
    """Sem IA: a palavra mais forte de cada trecho de 2 a 4 segundos."""
    escolhidas, janela = [], []
    inicio = palavras[0]["s"] if palavras else 0
    for i, p in enumerate(palavras):
        janela.append(i)
        fecha = p["s"] - inicio >= 3.0 or p["w"].rstrip().endswith((".", "!", "?")) or i == len(palavras) - 1
        if fecha and janela:
            melhor = max(janela, key=lambda k: nota_palavra(palavras[k]["w"]))
            if nota_palavra(palavras[melhor]["w"]) >= 2:
                escolhidas.append(melhor)
            janela = []
            inicio = palavras[i + 1]["s"] if i + 1 < len(palavras) else 0
    return escolhidas


def espacar(indices, palavras, minimo=ESPACO_CHAVE):
    """Mantem as palavras-chave a pelo menos `minimo` segundos uma da outra."""
    saida, ultimo = [], -99.0
    for i in sorted(set(indices)):
        if 0 <= i < len(palavras) and nota_palavra(palavras[i]["w"]) > 0 and palavras[i]["s"] - ultimo >= minimo:
            saida.append(i)
            ultimo = palavras[i]["s"]
    return saida


# ---------------- gancho ----------------

def gancho_valido(texto, palavras, maximo=9):
    """O gancho so pode usar palavras faladas no corte (a tela so mostra o que foi falado)."""
    faladas = {limpo(p["w"]) for p in palavras}
    termos = [limpo(t) for t in texto.split()]
    termos = [t for t in termos if t]
    return 2 <= len(termos) <= maximo and all(t in faladas for t in termos)


def gancho_por_regra(palavras, maximo=9):
    """Sem IA: a primeira frase do corte; se passar de `maximo` palavras, corta sem terminar em palavra solta."""
    frase = []
    for p in palavras:
        frase.append(p["w"])
        if p["w"].rstrip().endswith((".", "!", "?")):
            break
    if len(frase) <= maximo:
        return " ".join(frase).strip(" ,;:")
    frase = frase[:7]
    while len(frase) > 3 and limpo(frase[-1]) in PARADAS:  # nao termina em "o", "de", "para"...
        frase.pop()
    return " ".join(frase).strip(" ,;:.") + "..."


# ---------------- zoom ----------------

NIVEIS = {"dinamico": (1.15, 0.035), "leve": (1.07, 0.02), "desligado": (1.0, 0.0)}


def expressao_zoom(trocas, duracao, modo, layout):
    """Fator de zoom em funcao de t: empurrao lento em cada plano e zoom nas palavras-chave, alternando."""
    salto, empurrao = NIVEIS.get(modo, NIVEIS["dinamico"])
    if modo == "desligado":
        return None
    if layout == "split":      # dois rostos empilhados: zoom forte cortaria as pessoas
        salto = 1.0
    elif layout == "fit":      # quadro inteiro do produto: zoom contido
        salto = min(salto, 1.08)
    limites = [0.0]
    for t in sorted(trocas):
        if t - limites[-1] >= ESPACO_ZOOM and duracao - t >= 1.2:
            limites.append(t)
    limites.append(duracao + 1)
    partes = []
    for k in range(len(limites) - 1):
        a, b = limites[k], limites[k + 1]
        base = salto if k % 2 == 1 else 1.0
        dur = max(b - a, 0.5)
        partes.append((a, b, f"{base:.4f}+{empurrao:.4f}*min((t-{a:.3f})/{dur:.3f},1)"))
    expr = partes[-1][2]
    for a, b, e in reversed(partes[:-1]):
        expr = f"if(lt(t,{b:.3f}),{e},{expr})"
    return expr


def filtro_zoom(expr, ancora_x=0.5, ancora_y=0.5, largura=1080, altura=1920):
    """Cadeia scale+crop que aplica o zoom variando quadro a quadro, mirando na ancora (rosto)."""
    ax, ay = min(max(ancora_x, 0.0), 1.0), min(max(ancora_y, 0.0), 1.0)
    return (f"scale=w='2*trunc({largura}*({expr})/2)':h='2*trunc({altura}*({expr})/2)':eval=frame:flags=bicubic,"
            f"crop={largura}:{altura}:'(iw-{largura})*{ax:.3f}':'(ih-{altura})*{ay:.3f}'")


def filtro_audio(trechos):
    """Audio cortado com precisao de amostra (atrim + concat), com micro fades para nao estalar nas emendas."""
    n = len(trechos)
    if n == 1:
        a, b = trechos[0]
        return f"[0:a]atrim={a:.4f}:{b:.4f},asetpts=PTS-STARTPTS[a]"
    partes = [f"[0:a]asplit={n}" + "".join(f"[x{i}]" for i in range(n))]
    for i, (a, b) in enumerate(trechos):
        d = b - a
        partes.append(f"[x{i}]atrim={a:.4f}:{b:.4f},asetpts=PTS-STARTPTS,"
                      f"afade=t=in:d=0.012,afade=t=out:st={max(d - 0.012, 0):.4f}:d=0.012[y{i}]")
    partes.append("".join(f"[y{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[a]")
    return ";".join(partes)
