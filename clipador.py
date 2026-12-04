#!/usr/bin/env python3
"""Motor de cortes: video longo -> cortes verticais 9:16 com legenda animada.

Uso:
    python clipador.py video.mp4
    python clipador.py podcast.mp4 -n 8 --min 25 --max 75 --saida cortes_podcast
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, AQUI)

import edicao  # noqa: E402
import enquadramento  # noqa: E402
import estilo as est  # noqa: E402
import legendas  # noqa: E402
import selecao  # noqa: E402
import transcricao  # noqa: E402

FOLGA_INICIO = 0.15
FOLGA_FIM = 0.35


def carregar_env():
    caminho = os.path.join(AQUI, ".env")
    if not os.path.exists(caminho):
        return
    with open(caminho, encoding="utf-8") as f:
        for linha in f:
            linha = linha.strip()
            if linha and not linha.startswith("#") and "=" in linha:
                k, v = linha.split("=", 1)
                if v.strip():
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def tem_audio(video):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                        "-of", "csv=p=0", video], capture_output=True, text=True)
    return bool(r.stdout.strip())


def preparar(corte, palavras, e):
    """Trecho do corte, palavras em tempo relativo e o novo relogio depois de cortar os silencios."""
    ini = max(corte["s"] - FOLGA_INICIO, 0)
    fim = corte["e"] + FOLGA_FIM
    dur = fim - ini
    do_corte = [{"w": p["w"], "s": p["s"] - ini, "e": p["e"] - ini} for p in palavras
                if p["s"] >= corte["s"] - 0.01 and p["e"] <= corte["e"] + 0.01]
    trechos = edicao.intervalos_de_fala(do_corte, dur, cortar=e["cortar_silencio"])
    finais = [{"w": p["w"], "s": edicao.remapear(p["s"], trechos), "e": edicao.remapear(p["e"], trechos)}
              for p in do_corte]
    return {"ini": ini, "fim": fim, "dur": dur, "trechos": trechos,
            "dur_final": edicao.duracao_final(trechos), "finais": finais}


def enriquecer(prep, sem_ia):
    """Gancho e palavras-chave do corte (IA ou regras). Roda em paralelo com a renderizacao."""
    finais = prep["finais"]
    gancho, chaves = (None, None) if sem_ia else selecao.enriquecer(finais)
    if not gancho or not edicao.gancho_valido(gancho, finais):
        gancho = edicao.gancho_por_regra(finais)
    chaves = edicao.espacar(chaves if chaves is not None else edicao.chaves_por_regra(finais), finais)
    return gancho, chaves


def renderizar(video, prep, edicao_futura, pasta, indice, args, e, audio=True):
    ini, dur, trechos = prep["ini"], prep["dur"], prep["trechos"]
    dur_final, finais = prep["dur_final"], prep["finais"]
    plano = enquadramento.analisar(video, ini, prep["fim"], args.enquadramento)
    gancho, chaves = edicao_futura.result()  # a IA ja respondeu enquanto o rosto era analisado

    # 3. filtro de video: corte de silencio, enquadramento, zoom, legenda
    expr = edicao.expressao_zoom([finais[i]["s"] for i in chaves], dur_final, e["zoom"], plano["layout"])
    zoom = edicao.filtro_zoom(expr, *enquadramento.ancora(plano)) if expr else None
    # rosto unico: o zoom amplia direto o recorte original (uma ampliacao so, mais leve e mais nitida)
    junto = zoom and plano["layout"] == "crop"
    filtro = enquadramento.montar_filtro(plano, escala=zoom if junto else None)
    prefixo = "[0:v]fps=30"
    if e["cortar_silencio"] and trechos != [(0.0, round(round(dur * 30) / 30, 4))]:
        prefixo += f",select='{edicao.filtro_selecao(trechos)}',setpts=N/(30*TB)"
    filtro = filtro.replace("[0:v]", prefixo + "[base];[base]", 1)
    corpo = filtro[:-len("[v]")]
    if zoom and not junto:
        corpo += "," + zoom

    nome = f"corte_{indice:02d}"
    if args.sem_legenda:
        filtro = corpo + "[v]"
    else:
        legendas.gerar_ass(finais, os.path.join(pasta, nome + ".ass"), e, layout=plano["layout"],
                           chaves=chaves, gancho=gancho, duracao=dur_final)
        filtro = corpo + f"[semleg];[semleg]ass={nome}.ass:fontsdir={est.PASTA_FONTES}[v]"

    mapa_audio = []
    if audio:
        if e["cortar_silencio"] and trechos != [(0.0, round(round(dur * 30) / 30, 4))]:
            filtro += ";" + edicao.filtro_audio(trechos)
        else:
            filtro += ";[0:a]anull[a]"
        mapa_audio = ["-map", "[a]", "-c:a", "aac", "-b:a", "128k"]

    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{ini:.3f}", "-i", os.path.abspath(video),
           "-t", f"{dur:.3f}", "-filter_complex", filtro, "-map", "[v]", *mapa_audio,
           "-c:v", "libx264", "-preset", args.preset, "-crf", "20", "-pix_fmt", "yuv420p", "-r", "30",
           "-movflags", "+faststart", nome + ".mp4"]
    subprocess.run(cmd, check=True, cwd=pasta)  # cwd na pasta: o filtro ass usa caminho relativo
    if not args.sem_legenda and not args.manter_ass:
        os.remove(os.path.join(pasta, nome + ".ass"))
    extras = {"gancho": gancho, "palavras_chave": [finais[i]["w"] for i in chaves],
              "duracao_final": round(dur_final, 1), "silencio_cortado": round(dur - dur_final, 1)}
    return nome + ".mp4", plano, extras


def main():
    ap = argparse.ArgumentParser(description="Gera cortes verticais legendados a partir de um video longo.")
    ap.add_argument("video")
    ap.add_argument("-n", "--quantidade", type=int, default=5, help="numero de cortes (padrao 5)")
    ap.add_argument("--min", type=float, default=20, help="duracao minima em segundos")
    ap.add_argument("--max", type=float, default=60, help="duracao maxima em segundos")
    ap.add_argument("--saida", default=None, help="pasta de saida (padrao: cortes_<nome do video>)")
    ap.add_argument("--enquadramento", choices=["auto", "crop", "split", "fit"], default="auto")
    ap.add_argument("--whisper", choices=["auto", "groq", "openai", "local"], default="auto")
    ap.add_argument("--idioma", default="pt")
    ap.add_argument("--transcricao", default=None, help="usar um JSON de transcricao ja pronto")
    ap.add_argument("--sem-ia", action="store_true", help="escolher os momentos por regras, sem IA")
    ap.add_argument("--sem-legenda", action="store_true")
    ap.add_argument("--manter-ass", action="store_true", help="guardar os arquivos .ass das legendas")
    ap.add_argument("--estilo", default=None, help="arquivo JSON do perfil de marca (cor, fonte, legenda, zoom...)")
    ap.add_argument("--preset", default="veryfast", help="preset do x264 (veryfast, fast, medium)")
    args = ap.parse_args()

    carregar_env()
    if not os.path.exists(args.video):
        sys.exit(f"Video nao encontrado: {args.video}")
    base = re.sub(r"[^\w\-]+", "_", os.path.splitext(os.path.basename(args.video))[0])
    pasta = args.saida or f"cortes_{base}"
    os.makedirs(pasta, exist_ok=True)
    t0 = time.time()

    print("1/3 Transcrevendo...")
    cache = args.transcricao or os.path.join(pasta, "transcricao.json")
    trans = transcricao.transcrever(args.video, backend=args.whisper, idioma=args.idioma, cache=cache)
    palavras = trans["palavras"]
    print(f"    {len(palavras)} palavras")

    print("2/3 Escolhendo os melhores momentos...")
    cortes, origem = selecao.selecionar(palavras, n=args.quantidade, dmin=args.min, dmax=args.max,
                                        usar_ia=not args.sem_ia)
    if not cortes:
        sys.exit("Nenhum trecho dentro da duracao pedida. Ajuste --min e --max.")
    print(f"    {len(cortes)} cortes (selecao por {origem})")

    print("3/3 Renderizando...")
    e = est.carregar(args.estilo)
    audio = tem_audio(args.video)
    relatorio = []
    preps = [preparar(c, palavras, e) for c in cortes]
    # gancho e palavras-chave de todos os cortes pedidos a IA de uma vez, enquanto o primeiro renderiza
    pool = ThreadPoolExecutor(max_workers=4)
    futuras = [pool.submit(enriquecer, p, args.sem_ia) for p in preps]
    for i, (c, prep, futura) in enumerate(zip(cortes, preps, futuras), 1):
        arquivo, plano, extras = renderizar(args.video, prep, futura, pasta, i, args, e, audio)
        relatorio.append({
            "arquivo": arquivo, "titulo": c["titulo"], "nota": c["nota"],
            "inicio": round(c["s"], 2), "fim": round(c["e"], 2), "duracao": extras["duracao_final"],
            "layout": plano["layout"], "motivo": c["motivo"], "legenda_post": c["legenda_post"],
            "gancho": extras["gancho"], "palavras_chave": extras["palavras_chave"],
            "silencio_cortado": extras["silencio_cortado"],
        })
        sys.stdout.write(f"    {arquivo}  nota {c['nota']:.0f}  {extras['duracao_final']:.0f}s  [{plano['layout']}]  {c['titulo']}\n")
        sys.stdout.flush()
    pool.shutdown()

    with open(os.path.join(pasta, "cortes.json"), "w", encoding="utf-8") as f:
        json.dump({"video": os.path.basename(args.video), "selecao": origem, "estilo": e, "cortes": relatorio},
                  f, ensure_ascii=False, indent=2)
    print(f"Pronto em {time.time() - t0:.0f}s. Cortes em: {pasta}/")


if __name__ == "__main__":
    main()
