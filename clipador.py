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

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, AQUI)

import enquadramento  # noqa: E402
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


def renderizar(video, corte, palavras, pasta, indice, args):
    ini = max(corte["s"] - FOLGA_INICIO, 0)
    fim = corte["e"] + FOLGA_FIM
    plano = enquadramento.analisar(video, ini, fim, args.enquadramento)
    filtro = enquadramento.montar_filtro(plano)

    nome = f"corte_{indice:02d}"
    if not args.sem_legenda:
        do_corte = [p for p in palavras if p["s"] >= corte["s"] - 0.01 and p["e"] <= corte["e"] + 0.01]
        legendas.gerar_ass(do_corte, ini, os.path.join(pasta, nome + ".ass"),
                           layout=plano["layout"], fonte=args.fonte)
        filtro = filtro[:-len("[v]")] + f"[semleg];[semleg]ass={nome}.ass[v]"

    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{ini:.3f}", "-i", os.path.abspath(video),
           "-t", f"{fim - ini:.3f}", "-filter_complex", filtro, "-map", "[v]", "-map", "0:a:0?",
           "-c:v", "libx264", "-preset", args.preset, "-crf", "20", "-pix_fmt", "yuv420p", "-r", "30",
           "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", nome + ".mp4"]
    subprocess.run(cmd, check=True, cwd=pasta)  # cwd na pasta: o filtro ass usa caminho relativo
    if not args.sem_legenda and not args.manter_ass:
        os.remove(os.path.join(pasta, nome + ".ass"))
    return nome + ".mp4", plano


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
    ap.add_argument("--fonte", default="Poppins", help="fonte da legenda instalada no sistema")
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
    relatorio = []
    for i, c in enumerate(cortes, 1):
        arquivo, plano = renderizar(args.video, c, palavras, pasta, i, args)
        relatorio.append({
            "arquivo": arquivo, "titulo": c["titulo"], "nota": c["nota"],
            "inicio": round(c["s"], 2), "fim": round(c["e"], 2), "duracao": round(c["e"] - c["s"], 1),
            "layout": plano["layout"], "motivo": c["motivo"], "legenda_post": c["legenda_post"],
        })
        print(f"    {arquivo}  nota {c['nota']:.0f}  {c['e'] - c['s']:.0f}s  [{plano['layout']}]  {c['titulo']}")

    with open(os.path.join(pasta, "cortes.json"), "w", encoding="utf-8") as f:
        json.dump({"video": os.path.basename(args.video), "selecao": origem, "cortes": relatorio},
                  f, ensure_ascii=False, indent=2)
    print(f"Pronto em {time.time() - t0:.0f}s. Cortes em: {pasta}/")


if __name__ == "__main__":
    main()
