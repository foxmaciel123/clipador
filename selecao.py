"""Escolha dos melhores momentos a partir da transcricao.

Com chave de IA (Anthropic, OpenAI ou Groq) um modelo le a transcricao e
aponta os trechos. Sem chave, cai numa pontuacao por regras (mais fraca,
serve para testar o fluxo).
"""
import json
import os
import re
import sys

PAUSA_FRASE = 0.8  # silencio que encerra uma frase mesmo sem pontuacao
MAX_PALAVRAS_FRASE = 40

GANCHOS = [
    "o segredo", "ninguem", "ninguém", "a verdade", "o erro", "o maior", "nunca", "sempre",
    "voce sabia", "você sabia", "por que", "como", "pare de", "cuidado", "atencao", "atenção",
    "imagina", "olha so", "olha só", "o problema", "a diferenca", "a diferença", "presta atencao",
    "presta atenção", "vou te", "sabe o que", "se voce", "se você", "a maioria", "todo mundo",
]
ENFASE = [
    "dinheiro", "vender", "venda", "vendas", "cliente", "clientes", "lucro", "faturar", "resultado",
    "gratis", "grátis", "simples", "rapido", "rápido", "milhao", "milhão", "mil", "dobrar", "erro",
    "segredo", "medo", "incrivel", "incrível", "absurdo", "promocao", "promoção", "desconto",
]

PROMPT = """Voce e um editor de cortes virais para Reels, TikTok e Shorts, em portugues do Brasil.

Abaixo esta a transcricao de um video longo, dividida em frases numeradas com o tempo (em segundos) de inicio e fim.

Escolha os {n} melhores trechos para virar cortes. Regras:
- Cada corte e uma sequencia continua de frases, com duracao entre {dmin} e {dmax} segundos.
- A primeira frase precisa prender nos 3 primeiros segundos (pergunta, afirmacao forte, promessa, numero).
- O corte precisa fazer sentido sozinho, sem depender do que veio antes, e terminar com a ideia fechada.
- Nao comece no meio de um raciocinio nem com "e", "mas", "entao" soltos.
- Os cortes nao podem se sobrepor.
- De nota de 0 a 100 para o potencial de retencao e compartilhamento.

Responda SOMENTE com JSON valido, neste formato:
[{{"frase_inicio": 12, "frase_fim": 19, "titulo": "titulo curto do corte", "nota": 87, "motivo": "por que funciona", "legenda_post": "texto para a legenda da publicacao com 3 hashtags"}}]

TRANSCRICAO:
{transcricao}
"""


def montar_frases(palavras):
    frases, atual = [], []
    for i, p in enumerate(palavras):
        atual.append(p)
        prox = palavras[i + 1] if i + 1 < len(palavras) else None
        fim_pontuacao = p["w"].rstrip('"\')').endswith((".", "?", "!"))
        pausa = prox is not None and prox["s"] - p["e"] > PAUSA_FRASE
        if prox is None or fim_pontuacao or pausa or len(atual) >= MAX_PALAVRAS_FRASE:
            frases.append({
                "i": len(frases),
                "s": atual[0]["s"],
                "e": atual[-1]["e"],
                "texto": " ".join(x["w"] for x in atual),
            })
            atual = []
    return frases


# ---------- IA ----------

def _chamar_ia(prompt):
    import requests

    if os.environ.get("ANTHROPIC_API_KEY"):
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"],
                     "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": os.environ.get("IA_MODELO", "claude-sonnet-5-5"), "max_tokens": 4000,
                  "messages": [{"role": "user", "content": prompt}]},
            timeout=300)
        if r.status_code != 200:
            raise RuntimeError(f"IA falhou ({r.status_code}): {r.text[:300]}")
        return "".join(b.get("text", "") for b in r.json()["content"])

    for chave, base, modelo in (
        ("OPENAI_API_KEY", "https://api.openai.com/v1", "gpt-4o"),
        ("GROQ_API_KEY", "https://api.groq.com/openai/v1", "llama-3.3-70b-versatile"),
    ):
        if os.environ.get(chave):
            r = requests.post(
                base + "/chat/completions",
                headers={"Authorization": f"Bearer {os.environ[chave]}"},
                json={"model": os.environ.get("IA_MODELO", modelo), "temperature": 0.3,
                      "messages": [{"role": "user", "content": prompt}]},
                timeout=300)
            if r.status_code != 200:
                raise RuntimeError(f"IA falhou ({r.status_code}): {r.text[:300]}")
            return r.json()["choices"][0]["message"]["content"]
    return None


def tem_ia():
    return any(os.environ.get(k) for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY"))


def _extrair_json(texto):
    m = re.search(r"\[.*\]", texto, re.S)
    if not m:
        raise ValueError("A IA nao devolveu uma lista JSON.")
    return json.loads(m.group(0))


def _blocos(frases, max_palavras=12000):
    bloco, conta = [], 0
    for f in frases:
        n = len(f["texto"].split())
        if bloco and conta + n > max_palavras:
            yield bloco
            bloco, conta = [], 0
        bloco.append(f)
        conta += n
    if bloco:
        yield bloco


def _selecionar_ia(frases, n, dmin, dmax):
    blocos = list(_blocos(frases))
    candidatos = []
    for bloco in blocos:
        pedir = max(2, round(n * 1.6 / len(blocos)))  # pede a mais; parte cai na validacao
        linhas = "\n".join(f"[{f['i']}] ({f['s']:.1f}-{f['e']:.1f}) {f['texto']}" for f in bloco)
        resposta = _chamar_ia(PROMPT.format(n=pedir, dmin=dmin, dmax=dmax, transcricao=linhas))
        for c in _extrair_json(resposta):
            try:
                a, b = int(c["frase_inicio"]), int(c["frase_fim"])
            except (KeyError, TypeError, ValueError):
                continue
            if not (0 <= a <= b < len(frases)):
                continue
            candidatos.append({
                "s": frases[a]["s"], "e": frases[b]["e"],
                "titulo": str(c.get("titulo", "")).strip() or frases[a]["texto"][:60],
                "nota": float(c.get("nota", 50)),
                "motivo": str(c.get("motivo", "")),
                "legenda_post": str(c.get("legenda_post", "")),
            })
    return candidatos


# ---------- regras (sem IA) ----------

def _sem_acento_minusculo(t):
    return t.lower()


def _nota_regras(janela, dmin, dmax):
    primeira = _sem_acento_minusculo(janela[0]["texto"])
    texto = _sem_acento_minusculo(" ".join(f["texto"] for f in janela))
    dur = janela[-1]["e"] - janela[0]["s"]
    nota = 40.0
    if "?" in janela[0]["texto"]:
        nota += 14
    if any(primeira.startswith(g) or f" {g}" in f" {primeira[:60]}" for g in GANCHOS):
        nota += 12
    if re.search(r"\d", primeira):
        nota += 6
    nota += min(15, 3 * sum(texto.count(p) for p in ENFASE))
    nota += min(6, 2 * texto.count("!"))
    palavras_seg = len(texto.split()) / max(dur, 1)
    nota += min(8, max(0, (palavras_seg - 1.8) * 6))  # fala mais densa segura mais
    if janela[-1]["texto"].rstrip().endswith((".", "!", "?")):
        nota += 5
    if primeira.split()[:1] and primeira.split()[0].strip(",.") in ("e", "mas", "entao", "então", "ai", "aí", "porque"):
        nota -= 12
    alvo = (dmin + dmax) / 2
    nota -= abs(dur - alvo) / alvo * 6
    return max(0.0, min(100.0, nota))


def _selecionar_regras(frases, dmin, dmax):
    candidatos = []
    for a in range(len(frases)):
        for b in range(a, len(frases)):
            dur = frases[b]["e"] - frases[a]["s"]
            if dur > dmax:
                break
            if dur < dmin:
                continue
            janela = frases[a:b + 1]
            candidatos.append({
                "s": frases[a]["s"], "e": frases[b]["e"],
                "titulo": frases[a]["texto"][:70].rstrip(" ,.;:"),
                "nota": round(_nota_regras(janela, dmin, dmax), 1),
                "motivo": "pontuacao por regras (sem IA)",
                "legenda_post": "",
            })
    return candidatos


# ---------- comum ----------

def selecionar(palavras, n=5, dmin=20, dmax=60, usar_ia=True):
    frases = montar_frases(palavras)
    origem = "regras"
    candidatos = []
    if usar_ia and tem_ia():
        try:
            candidatos = _selecionar_ia(frases, n, dmin, dmax)
            origem = "ia"
        except Exception as e:  # rede, JSON invalido etc.: segue com as regras
            print(f"  aviso: selecao por IA falhou ({e}); usando regras.")
    if not candidatos:
        candidatos = _selecionar_regras(frases, dmin, dmax)
        origem = "regras"

    tolerancia = 3.0
    escolhidos = []
    for c in sorted(candidatos, key=lambda x: -x["nota"]):
        dur = c["e"] - c["s"]
        if dur < dmin - tolerancia or dur > dmax + tolerancia:
            continue
        if any(c["s"] < o["e"] and o["s"] < c["e"] for o in escolhidos):
            continue
        escolhidos.append(c)
        if len(escolhidos) == n:
            break
    return escolhidos, origem


PROMPT_EDICAO = """Você edita cortes verticais para Reels e TikTok em português do Brasil.

Abaixo estão as palavras faladas num corte, numeradas, com o segundo em que cada uma começa.

Responda SOMENTE com JSON válido, neste formato:
{{"gancho": "trecho copiado da fala", "palavras_chave": [3, 17, 25]}}

Regras:
- gancho: um trecho copiado literalmente da fala, de 3 a 7 palavras seguidas, o mais forte do corte (promessa, dor, número, revelação). Não invente palavras, não troque a ordem, não resuma.
- palavras_chave: os números das palavras de maior impacto (números, valores, benefícios, dores, nomes próprios, verbos fortes). Uma por frase, no máximo uma a cada 2 a 4 segundos. Nunca artigo, preposição, pronome ou conectivo.

PALAVRAS:
{palavras}
"""


def enriquecer(palavras):
    """IA escolhe o gancho (trecho literal da fala) e as palavras-chave do corte. Devolve (None, None) sem IA."""
    if not tem_ia() or not palavras:
        return None, None
    linhas = "\n".join(f"[{i}] ({p['s']:.1f}s) {p['w']}" for i, p in enumerate(palavras))
    try:
        resposta = _chamar_ia(PROMPT_EDICAO.format(palavras=linhas))
        m = re.search(r"\{.*\}", resposta or "", re.S)
        dados = json.loads(m.group(0)) if m else {}
    except Exception as e:  # rede, JSON invalido etc.: segue com as regras
        sys.stdout.write(f"  aviso: edicao por IA falhou ({e}); usando regras.\n")  # uma escrita so: roda em paralelo
        sys.stdout.flush()
        return None, None
    gancho = str(dados.get("gancho", "")).strip() or None
    chaves = []
    for i in dados.get("palavras_chave", []) or []:
        try:
            chaves.append(int(i))
        except (TypeError, ValueError):
            continue
    return gancho, chaves
