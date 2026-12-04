#!/usr/bin/env python3
"""Painel web do Clipador: login, envio do video, fila e galeria de cortes.

Rodar:  uvicorn painel:app --host 0.0.0.0 --port 8080

No primeiro acesso o painel pede e-mail e senha do administrador.
CLIPADOR_EMAIL_PADRAO (opcional) pre-preenche e trava o e-mail do primeiro acesso.
As chaves de IA sao coladas no proprio painel e ficam em <dados>/config.json.
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import queue
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import zipfile
from contextlib import asynccontextmanager

from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, AQUI)
import clipador  # noqa: E402
import estilo as est  # noqa: E402

clipador.carregar_env()

DADOS = os.environ.get("CLIPADOR_DADOS", os.path.join(AQUI, "dados"))
EMAIL_PADRAO = os.environ.get("CLIPADOR_EMAIL_PADRAO", "").strip().lower()
ARGS_EXTRA = shlex.split(os.environ.get("CLIPADOR_ARGS_EXTRA", ""))
COOKIE = "clipador_sessao"
COOKIE_SEGURO = os.environ.get("COOKIE_SEGURO", "") == "1"  # ligue quando estiver em HTTPS
DURACAO_SESSAO = 30 * 24 * 3600
EXTENSOES = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
DURACAO_MAX_LINK = 3 * 3600  # videos por link: ate 3 horas
CHAVES = ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
EMAIL_RE = re.compile(r"[^@\s|]+@[^@\s|]+\.[^@\s|]+")
JOB_RE = re.compile(r"[0-9a-f]{12}")

os.makedirs(DADOS, exist_ok=True)
CONFIG = os.path.join(DADOS, "config.json")
COOKIES = os.path.join(DADOS, "youtube_cookies.txt")
trava = threading.RLock()
fila = queue.Queue()
tentativas = {}  # ip -> [horarios de falha de login]


# ---------------- configuracao ----------------

def ler_config():
    if not os.path.exists(CONFIG):
        return {}
    with open(CONFIG, encoding="utf-8") as f:
        return json.load(f)


def gravar_config(cfg):
    fd = os.open(CONFIG + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    os.replace(CONFIG + ".tmp", CONFIG)


def segredo():
    with trava:
        cfg = ler_config()
        if not cfg.get("segredo"):
            cfg["segredo"] = secrets.token_hex(32)
            gravar_config(cfg)
        return bytes.fromhex(cfg["segredo"])


def hash_senha(senha, sal):
    return hashlib.pbkdf2_hmac("sha256", senha.encode(), bytes.fromhex(sal), 200_000).hex()


def admin():
    return ler_config().get("admin")


def ambiente_do_motor():
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    for nome, valor in ler_config().get("chaves", {}).items():
        if nome in CHAVES and valor:
            env[nome] = valor
    return env


# ---------------- sessao ----------------

def criar_token(email, versao):
    corpo = f"{email}|{int(time.time()) + DURACAO_SESSAO}|{versao}"
    assinatura = hmac.new(segredo(), corpo.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(corpo.encode()).decode().rstrip("=") + "." + assinatura


def email_do_token(token):
    try:
        parte, assinatura = token.rsplit(".", 1)
        corpo = base64.urlsafe_b64decode(parte + "=" * (-len(parte) % 4)).decode()
        email, expira, versao = corpo.split("|")
    except Exception:
        return None
    certo = hmac.new(segredo(), corpo.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(certo, assinatura):
        return None
    adm = admin()
    if not adm or email != adm["email"] or int(expira) < time.time() or int(versao) != adm.get("versao", 1):
        return None
    return email


def resposta_com_sessao(dados, adm):
    resp = JSONResponse(dados)
    resp.set_cookie(COOKIE, criar_token(adm["email"], adm.get("versao", 1)), max_age=DURACAO_SESSAO,
                    httponly=True, samesite="strict", secure=COOKIE_SEGURO, path="/")
    return resp


def exigir_cabecalho(request: Request):
    # o painel sempre manda este cabecalho; formularios de outros sites nao conseguem
    if request.headers.get("x-clipador") != "1":
        raise HTTPException(403, "Requisição recusada.")


def usuario(request: Request):
    email = email_do_token(request.cookies.get(COOKIE, ""))
    if not email:
        raise HTTPException(401, "Sua sessão expirou. Entre de novo.")
    if request.method != "GET":
        exigir_cabecalho(request)
    return email


def checar_tentativas(ip):
    agora = time.time()
    recentes = [t for t in tentativas.get(ip, []) if agora - t < 300]
    tentativas[ip] = recentes
    if len(recentes) >= 5:
        raise HTTPException(429, "Muitas tentativas erradas. Espere 5 minutos e tente de novo.")


# ---------------- trabalhos ----------------

def pasta_job(job_id):
    if not JOB_RE.fullmatch(job_id):
        raise HTTPException(404, "Vídeo não encontrado.")
    return os.path.join(DADOS, job_id)


def salvar_job(job):
    caminho = os.path.join(pasta_job(job["id"]), "job.json")
    with open(caminho + ".tmp", "w", encoding="utf-8") as f:
        json.dump(job, f, ensure_ascii=False)
    os.replace(caminho + ".tmp", caminho)


def ler_job_bruto(job_id):
    caminho = os.path.join(pasta_job(job_id), "job.json")
    if not os.path.exists(caminho):
        raise HTTPException(404, "Vídeo não encontrado.")
    with open(caminho, encoding="utf-8") as f:
        return json.load(f)


def progresso(job_id):
    """Le o log do motor e diz em que etapa o trabalho esta."""
    caminho = os.path.join(pasta_job(job_id), "log.txt")
    etapa, feitos, total = 0, 0, None
    if os.path.exists(caminho):
        with open(caminho, encoding="utf-8", errors="replace") as f:
            for linha in f:
                m = re.match(r"([123])/3 ", linha)
                if m:
                    etapa = int(m.group(1))
                m = re.match(r"\s+(\d+) cortes \(selecao", linha)
                if m:
                    total = int(m.group(1))
                if re.match(r"\s+corte_\d{2}\.mp4", linha):
                    feitos += 1
    return {"etapa": etapa or 1, "feitos": feitos, "total": total}


def progresso_download(job_id):
    caminho = os.path.join(pasta_job(job_id), "download.txt")
    pct = 0.0
    if os.path.exists(caminho):
        with open(caminho, encoding="utf-8", errors="replace") as f:
            for linha in f:
                m = re.search(r"BAIXANDO\s+([\d.]+)%", linha)
                if m:
                    pct = float(m.group(1))
    return {"etapa": 0, "pct": round(pct)}


def ler_job(job_id):
    job = ler_job_bruto(job_id)
    pasta = pasta_job(job_id)
    if job["status"] == "processando":
        job["progresso"] = progresso_download(job_id) if job.get("baixando") else progresso(job_id)
    resultado = os.path.join(pasta, "cortes", "cortes.json")
    if job["status"] == "pronto" and os.path.exists(resultado):
        with open(resultado, encoding="utf-8") as f:
            dados = json.load(f)
        job["cortes"] = dados["cortes"]
        job["selecao"] = dados.get("selecao")
    return job


def ids_de_jobs():
    return [n for n in os.listdir(DADOS) if JOB_RE.fullmatch(n) and os.path.exists(os.path.join(DADOS, n, "job.json"))]


def mensagem_de_erro(log):
    linhas = [l.strip() for l in log.splitlines() if l.strip()]
    if not linhas:
        return "O processamento parou sem mensagem."
    ultima = linhas[-1]
    if "Nenhum trecho" in log:
        return "Nenhum trecho do vídeo cabe na duração pedida. Diminua o mínimo ou aumente o máximo."
    if "transcricao voltou vazia" in log.lower():
        return "Não encontrei fala no áudio do vídeo."
    if "Transcricao falhou (401" in log or "IA falhou (401" in log:
        return "Uma chave de IA foi recusada. Confira as chaves em Configurações."
    return ultima[-300:]


def erro_download(texto):
    t = texto.lower()
    if "sign in to confirm" in t or "not a bot" in t:
        tem_proxy, tem_cookies = bool(ler_config().get("proxy")), os.path.exists(COOKIES)
        if tem_proxy or tem_cookies:
            usados = " e ".join(n for n, ok in (("o proxy", tem_proxy), ("os cookies", tem_cookies)) if ok)
            return (f"O YouTube bloqueou o download mesmo com {usados}. Troque o proxy, exporte os cookies "
                    "de novo ou envie o arquivo.")
        return ("O YouTube bloqueou o download a partir do servidor. Configure um proxy ou cookies em "
                "Configurações, ou envie o arquivo.")
    if "private video" in t:
        return "Esse vídeo é privado. Use um vídeo público ou não listado, ou envie o arquivo."
    if "members-only" in t or "join this channel" in t:
        return "Esse vídeo é só para membros do canal. Envie o arquivo."
    if "confirm your age" in t or "age-restricted" in t or "inappropriate for some users" in t:
        return "O YouTube pede confirmação de idade para esse vídeo. Envie o arquivo."
    if "does not pass filter" in t:
        return "Esse vídeo é uma transmissão ao vivo ou passa de 3 horas. Envie o arquivo de um trecho."
    if "larger than max-filesize" in t or "file is larger than max" in t:
        return "O vídeo passa de 6 GB. Envie o arquivo de um trecho."
    if "unsupported url" in t:
        return "Não consigo baixar vídeos desse site. Envie o arquivo."
    if "video unavailable" in t or "not available" in t or "http error 404" in t:
        return "Esse vídeo não está disponível."
    erros = [l.strip() for l in texto.splitlines() if l.strip().startswith("ERROR")]
    return (erros[-1] if erros else "O download falhou.")[-300:]


def baixar(job, pasta):
    """Baixa o video do link com o yt-dlp. Devolve o nome do arquivo ou levanta RuntimeError."""
    for velho in os.listdir(pasta):  # restos de tentativa anterior
        if velho.startswith("video."):
            os.remove(os.path.join(pasta, velho))
    cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist", "--newline", "--progress", "--color", "never",
           "-S", "res:1080,ext:mp4:m4a", "--merge-output-format", "mp4",
           "--match-filters", f"!is_live & duration <? {DURACAO_MAX_LINK}",
           "--max-filesize", "6G",
           "--progress-template", "download:BAIXANDO %(progress._percent_str)s",
           "--print", "after_move:TITULO %(title)s",
           "-o", os.path.join(pasta, "video.%(ext)s")]
    proxy = ler_config().get("proxy")
    if proxy:
        cmd += ["--proxy", proxy]
    if os.path.exists(COOKIES):  # o yt-dlp regrava o arquivo com os cookies renovados
        cmd += ["--cookies", COOKIES]
    deno = os.path.join(os.path.dirname(sys.executable), "deno")
    if os.path.exists(deno):  # o YouTube exige um motor JavaScript
        cmd += ["--js-runtimes", f"deno:{deno}"]
    cmd += ["--", job["link"]]
    log_caminho = os.path.join(pasta, "download.txt")
    with open(log_caminho, "w", encoding="utf-8") as log:
        try:
            r = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, text=True, timeout=2 * 3600,
                               env=ambiente_do_motor())
            codigo = r.returncode
        except subprocess.TimeoutExpired:
            codigo = -1
    with open(log_caminho, encoding="utf-8", errors="replace") as f:
        texto = f.read()
    # so o arquivo final (video.mp4); ignora partes como video.f137.mp4 e video.mp4.part
    arquivos = [n for n in os.listdir(pasta) if re.fullmatch(r"video\.(mp4|mkv|webm|mov|m4v|avi)", n)]
    if codigo == -1:
        raise RuntimeError("O download passou de 2 horas e foi interrompido.", texto)
    if codigo != 0 or not arquivos:
        raise RuntimeError(erro_download(texto), texto)
    titulo = None
    for linha in texto.splitlines():
        if linha.startswith("TITULO "):
            titulo = linha[7:].strip()
    return sorted(arquivos, key=lambda n: n != "video.mp4")[0], titulo


def trabalhador():
    while True:
        job_id = fila.get()
        try:
            job = ler_job_bruto(job_id)
            if job["status"] != "na fila":
                continue
            job["status"] = "processando"
            job["comecou"] = time.time()
            pasta = pasta_job(job_id)
            if job.get("link") and not (job.get("arquivo") and os.path.exists(os.path.join(pasta, job["arquivo"]))):
                job["baixando"] = True
                salvar_job(job)
                try:
                    arquivo, titulo = baixar(job, pasta)
                except RuntimeError as e:
                    job.pop("baixando", None)
                    job["status"] = "erro"
                    job["erro"] = e.args[0]
                    job["detalhe"] = (e.args[1] if len(e.args) > 1 else "")[-1500:]
                    job["terminou"] = time.time()
                    salvar_job(job)
                    continue
                job.pop("baixando", None)
                job["arquivo"] = arquivo
                if titulo:
                    job["nome"] = titulo
            salvar_job(job)
            p = job["parametros"]
            caminho_estilo = os.path.join(pasta, "estilo.json")
            with open(caminho_estilo, "w", encoding="utf-8") as f:
                json.dump(est.normalizar(job.get("estilo")), f, ensure_ascii=False)
            cmd = [sys.executable, "-u", os.path.join(AQUI, "clipador.py"), os.path.join(pasta, job["arquivo"]),
                   "--estilo", caminho_estilo,
                   "-n", str(p["quantidade"]), "--min", str(p["min"]), "--max", str(p["max"]),
                   "--enquadramento", p["enquadramento"], "--saida", os.path.join(pasta, "cortes"), *ARGS_EXTRA]
            with open(os.path.join(pasta, "log.txt"), "w", encoding="utf-8") as log:
                r = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, text=True, env=ambiente_do_motor())
            with open(os.path.join(pasta, "log.txt"), encoding="utf-8", errors="replace") as log:
                texto = log.read()
            job["status"] = "pronto" if r.returncode == 0 else "erro"
            if r.returncode != 0:
                job["erro"] = mensagem_de_erro(texto)
                job["detalhe"] = texto[-1500:]
            else:
                transcricao = os.path.join(pasta, "cortes", "transcricao.json")
                if os.path.exists(transcricao):
                    with open(transcricao, encoding="utf-8") as f:
                        job["duracao_video"] = json.load(f).get("duracao")
            job["terminou"] = time.time()
            salvar_job(job)
        except Exception as e:  # o trabalhador nao pode morrer
            print("erro no trabalhador:", e, flush=True)


@asynccontextmanager
async def ciclo(_app):
    # trabalhos interrompidos por reinicio voltam para a fila, na ordem de envio
    pendentes = []
    for job_id in ids_de_jobs():
        job = ler_job_bruto(job_id)
        if job["status"] in ("na fila", "processando"):
            job["status"] = "na fila"
            job.pop("baixando", None)
            salvar_job(job)
            pendentes.append(job)
    for job in sorted(pendentes, key=lambda j: j["criado"]):
        fila.put(job["id"])
    threading.Thread(target=trabalhador, daemon=True).start()
    yield


app = FastAPI(title="Clipador", lifespan=ciclo, docs_url=None, redoc_url=None, openapi_url=None)


# ---------------- paginas ----------------

@app.get("/", response_class=HTMLResponse)
def pagina():
    with open(os.path.join(AQUI, "painel.html"), encoding="utf-8") as f:
        return HTMLResponse(f.read(), headers={"Cache-Control": "no-store"})


@app.get("/estatico/{nome}")
def estatico(nome: str):
    if not re.fullmatch(r"[a-z0-9\-]+\.(woff2|svg|png)", nome):
        raise HTTPException(404)
    caminho = os.path.join(AQUI, "estatico", nome)
    if not os.path.exists(caminho):
        raise HTTPException(404)
    return FileResponse(caminho, headers={"Cache-Control": "public, max-age=604800"})


@app.get("/fontes/{nome}")
def fonte(nome: str):
    arquivos = {f["arquivo"] for f in est.FONTES.values()}
    if nome not in arquivos:
        raise HTTPException(404)
    return FileResponse(os.path.join(est.PASTA_FONTES, nome), headers={"Cache-Control": "public, max-age=604800"})


# ---------------- acesso ----------------

@app.get("/api/estado")
def estado(request: Request):
    adm = admin()
    email = email_do_token(request.cookies.get(COOKIE, ""))
    return {"configurado": bool(adm), "email": email,
            "email_padrao": EMAIL_PADRAO if not adm else None}


@app.post("/api/primeiro-acesso", dependencies=[Depends(exigir_cabecalho)])
def primeiro_acesso(email: str = Form(...), senha: str = Form(...)):
    email = email.strip().lower()
    with trava:
        if admin():
            raise HTTPException(403, "O acesso já foi criado. Entre com seu e-mail e senha.")
        if not EMAIL_RE.fullmatch(email):
            raise HTTPException(400, "Digite um e-mail válido.")
        if EMAIL_PADRAO and email != EMAIL_PADRAO:
            raise HTTPException(403, "Este painel só aceita o e-mail definido na instalação.")
        if len(senha) < 8:
            raise HTTPException(400, "A senha precisa ter pelo menos 8 caracteres.")
        cfg = ler_config()
        sal = secrets.token_hex(16)
        cfg["admin"] = {"email": email, "sal": sal, "hash": hash_senha(senha, sal), "versao": 1}
        gravar_config(cfg)
        adm = cfg["admin"]
    return resposta_com_sessao({"email": email}, adm)


@app.post("/api/entrar", dependencies=[Depends(exigir_cabecalho)])
def entrar(request: Request, email: str = Form(...), senha: str = Form(...)):
    ip = request.client.host if request.client else "?"
    checar_tentativas(ip)
    adm = admin()
    if not adm:
        raise HTTPException(409, "O painel ainda não tem acesso criado.")
    ok = hmac.compare_digest(email.strip().lower(), adm["email"]) and \
        hmac.compare_digest(hash_senha(senha, adm["sal"]), adm["hash"])
    if not ok:
        tentativas.setdefault(ip, []).append(time.time())
        time.sleep(0.6)
        raise HTTPException(401, "E-mail ou senha incorretos.")
    tentativas.pop(ip, None)
    return resposta_com_sessao({"email": adm["email"]}, adm)


@app.post("/api/sair")
def sair():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


@app.post("/api/senha")
def trocar_senha(atual: str = Form(...), nova: str = Form(...), _email: str = Depends(usuario)):
    with trava:
        cfg = ler_config()
        adm = cfg["admin"]
        if not hmac.compare_digest(hash_senha(atual, adm["sal"]), adm["hash"]):
            raise HTTPException(400, "A senha atual não confere.")
        if len(nova) < 8:
            raise HTTPException(400, "A nova senha precisa ter pelo menos 8 caracteres.")
        adm["sal"] = secrets.token_hex(16)
        adm["hash"] = hash_senha(nova, adm["sal"])
        adm["versao"] = adm.get("versao", 1) + 1  # derruba as outras sessoes
        gravar_config(cfg)
    return resposta_com_sessao({"ok": True}, adm)


# ---------------- chaves de IA ----------------

def situacao_chaves():
    salvas = ler_config().get("chaves", {})
    return {nome: bool(salvas.get(nome) or os.environ.get(nome)) for nome in CHAVES}


@app.get("/api/chaves", dependencies=[Depends(usuario)])
def ver_chaves():
    return situacao_chaves()


@app.post("/api/chaves", dependencies=[Depends(usuario)])
def salvar_chaves(GROQ_API_KEY: str = Form(""), OPENAI_API_KEY: str = Form(""), ANTHROPIC_API_KEY: str = Form("")):
    novas = {"GROQ_API_KEY": GROQ_API_KEY.strip(), "OPENAI_API_KEY": OPENAI_API_KEY.strip(),
             "ANTHROPIC_API_KEY": ANTHROPIC_API_KEY.strip()}
    nomes = {"GROQ_API_KEY": "Groq", "OPENAI_API_KEY": "OpenAI", "ANTHROPIC_API_KEY": "Anthropic"}
    with trava:
        cfg = ler_config()
        chaves = cfg.setdefault("chaves", {})
        for nome, valor in novas.items():
            if not valor:
                continue  # campo vazio mantem a chave atual
            if not re.fullmatch(r"[\x21-\x7e]{10,300}", valor):
                raise HTTPException(400, f"A chave da {nomes[nome]} parece incompleta. Copie de novo.")
            chaves[nome] = valor
        gravar_config(cfg)
    return situacao_chaves()


@app.delete("/api/chaves/{nome}", dependencies=[Depends(usuario)])
def remover_chave(nome: str):
    if nome not in CHAVES:
        raise HTTPException(404)
    with trava:
        cfg = ler_config()
        cfg.get("chaves", {}).pop(nome, None)
        gravar_config(cfg)
    return situacao_chaves()


# ---------------- perfis de marca ----------------

def lista_perfis():
    perfis = ler_config().get("perfis") or {}
    if not perfis:
        return [dict(est.normalizar({}), id="padrao")]
    return sorted((dict(est.normalizar(p), id=i) for i, p in perfis.items()), key=lambda p: p["nome"].lower())


def perfil_por_id(perfil_id):
    for p in lista_perfis():
        if p["id"] == perfil_id:
            return p
    return lista_perfis()[0]


@app.get("/api/perfis", dependencies=[Depends(usuario)])
def ver_perfis():
    return {"perfis": lista_perfis(), "padrao": est.PADRAO,
            "fontes": {nome: {"arquivo": f["arquivo"]} for nome, f in est.FONTES.items()},
            "opcoes": {k: list(v) for k, v in est.OPCOES.items()}}


@app.post("/api/perfis", dependencies=[Depends(usuario)])
def salvar_perfil(dados: dict = Body(...)):
    perfil_id = str(dados.get("id") or "")
    if not re.fullmatch(r"[a-z0-9]{1,24}", perfil_id):
        perfil_id = uuid.uuid4().hex[:10]
    perfil = est.normalizar(dados)
    with trava:
        cfg = ler_config()
        perfis = cfg.setdefault("perfis", {})
        if not perfis and perfil_id != "padrao":  # o perfil padrao continua na lista depois do primeiro perfil novo
            perfis["padrao"] = est.normalizar({})
        if perfil_id not in perfis and len(perfis) >= 100:
            raise HTTPException(400, "Limite de 100 perfis atingido.")
        perfis[perfil_id] = perfil
        gravar_config(cfg)
    return {"perfis": lista_perfis(), "salvo": perfil_id}


@app.delete("/api/perfis/{perfil_id}", dependencies=[Depends(usuario)])
def apagar_perfil(perfil_id: str):
    with trava:
        cfg = ler_config()
        (cfg.get("perfis") or {}).pop(perfil_id, None)
        gravar_config(cfg)
    return {"perfis": lista_perfis()}


# ---------------- downloads do YouTube ----------------

def situacao_downloads():
    return {"proxy": bool(ler_config().get("proxy")), "cookies": os.path.exists(COOKIES)}


@app.get("/api/downloads", dependencies=[Depends(usuario)])
def ver_downloads():
    return situacao_downloads()


@app.post("/api/downloads/proxy", dependencies=[Depends(usuario)])
def salvar_proxy(proxy: str = Form(...)):
    proxy = proxy.strip()
    if not re.fullmatch(r"(https?|socks5h?)://[^\s/]+(:\d{1,5})?/?", proxy, re.I):
        raise HTTPException(400, "Use o formato http://usuario:senha@endereco:porta (ou socks5://...).")
    with trava:
        cfg = ler_config()
        cfg["proxy"] = proxy
        gravar_config(cfg)
    return situacao_downloads()


@app.delete("/api/downloads/proxy", dependencies=[Depends(usuario)])
def remover_proxy():
    with trava:
        cfg = ler_config()
        cfg.pop("proxy", None)
        gravar_config(cfg)
    return situacao_downloads()


@app.post("/api/downloads/cookies", dependencies=[Depends(usuario)])
def salvar_cookies(arquivo: UploadFile = File(...)):
    conteudo = arquivo.file.read(2 * 1024 * 1024 + 1)
    if len(conteudo) > 2 * 1024 * 1024:
        raise HTTPException(400, "Esse arquivo é grande demais para um arquivo de cookies.")
    texto = conteudo.decode("utf-8", errors="replace")
    linhas = [l for l in texto.splitlines() if l.strip() and not l.startswith("#") or l.startswith("#HttpOnly_")]
    validas = [l for l in linhas if len(l.split("\t")) >= 7]
    if not validas:
        raise HTTPException(400, "Não reconheci o arquivo. Exporte os cookies no formato Netscape (cookies.txt).")
    if not any("youtube.com" in l.split("\t")[0] for l in validas):
        raise HTTPException(400, "O arquivo não tem cookies do youtube.com. Exporte com o YouTube aberto e logado.")
    fd = os.open(COOKIES + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        if not texto.startswith("# Netscape HTTP Cookie File"):
            f.write("# Netscape HTTP Cookie File\n")
        f.write(texto)
    os.replace(COOKIES + ".tmp", COOKIES)
    return situacao_downloads()


@app.delete("/api/downloads/cookies", dependencies=[Depends(usuario)])
def remover_cookies():
    if os.path.exists(COOKIES):
        os.remove(COOKIES)
    return situacao_downloads()


# ---------------- videos e cortes ----------------

def validar_parametros(quantidade, minimo, maximo, enquadramento):
    if enquadramento not in ("auto", "crop", "split", "fit"):
        raise HTTPException(400, "Enquadramento inválido.")
    if not 1 <= quantidade <= 20:
        raise HTTPException(400, "Escolha de 1 a 20 cortes.")
    if not 5 <= minimo < maximo <= 180:
        raise HTTPException(400, "A duração vai de 5 a 180 segundos, e o mínimo precisa ser menor que o máximo.")
    return {"quantidade": quantidade, "min": minimo, "max": maximo, "enquadramento": enquadramento}


def link_valido(link):
    """Aceita so http(s) para enderecos publicos: o servidor nao pode ser usado para abrir a rede interna."""
    link = link.strip()
    if len(link) > 2000:
        raise HTTPException(400, "Esse link é longo demais.")
    if not re.match(r"https?://", link, re.I):
        link = "https://" + link
    partes = urllib.parse.urlsplit(link)
    host = partes.hostname
    if partes.scheme.lower() not in ("http", "https") or not host or "." not in host:
        raise HTTPException(400, "Cole o link completo do vídeo, como https://youtube.com/watch?v=...")
    try:
        enderecos = {info[4][0] for info in socket.getaddrinfo(host, partes.port or 443)}
    except socket.gaierror:
        raise HTTPException(400, "Não encontrei esse site. Confira o link.")
    for endereco in enderecos:
        ip = ipaddress.ip_address(endereco.split("%")[0])
        if not ip.is_global:
            raise HTTPException(400, "Esse link aponta para um endereço interno e não pode ser usado.")
    return link


@app.post("/api/jobs/link", dependencies=[Depends(usuario)])
def criar_por_link(link: str = Form(...), quantidade: int = Form(5), minimo: float = Form(20),
                   maximo: float = Form(60), enquadramento: str = Form("auto"), perfil: str = Form("")):
    parametros = validar_parametros(quantidade, minimo, maximo, enquadramento)
    estilo_job = perfil_por_id(perfil)
    link = link_valido(link)
    job_id = uuid.uuid4().hex[:12]
    os.makedirs(pasta_job(job_id))
    job = {"id": job_id, "nome": link, "link": link, "arquivo": None, "status": "na fila",
           "criado": time.time(), "parametros": parametros, "estilo": estilo_job}
    salvar_job(job)
    fila.put(job_id)
    return job


@app.post("/api/jobs", dependencies=[Depends(usuario)])
def criar(video: UploadFile = File(...), quantidade: int = Form(5), minimo: float = Form(20),
          maximo: float = Form(60), enquadramento: str = Form("auto"), perfil: str = Form("")):
    ext = os.path.splitext(video.filename or "")[1].lower()
    if ext not in EXTENSOES:
        raise HTTPException(400, "Esse arquivo não é um vídeo aceito. Use MP4, MOV, MKV, WEBM, M4V ou AVI.")
    parametros = validar_parametros(quantidade, minimo, maximo, enquadramento)
    estilo_job = perfil_por_id(perfil)
    job_id = uuid.uuid4().hex[:12]
    pasta = pasta_job(job_id)
    os.makedirs(pasta)
    with open(os.path.join(pasta, "video" + ext), "wb") as destino:
        shutil.copyfileobj(video.file, destino, 1024 * 1024)
    job = {"id": job_id, "nome": os.path.basename(video.filename), "arquivo": "video" + ext,
           "status": "na fila", "criado": time.time(), "parametros": parametros, "estilo": estilo_job}
    salvar_job(job)
    fila.put(job_id)
    return job


@app.get("/api/jobs", dependencies=[Depends(usuario)])
def listar():
    jobs = []
    for job_id in ids_de_jobs():
        try:
            jobs.append(ler_job(job_id))
        except (HTTPException, ValueError, OSError):
            continue
    jobs.sort(key=lambda j: j["criado"])
    na_frente = 0
    for j in jobs:  # posicao na fila
        if j["status"] == "processando":
            na_frente += 1
        elif j["status"] == "na fila":
            j["na_frente"] = na_frente
            na_frente += 1
    return sorted(jobs, key=lambda j: -j["criado"])


@app.post("/api/jobs/{job_id}/refazer", dependencies=[Depends(usuario)])
def refazer(job_id: str, perfil: str = Form("")):
    """Gera os cortes de novo (com o mesmo perfil ou outro). Video e transcricao sao reaproveitados."""
    job = ler_job_bruto(job_id)
    if job["status"] not in ("erro", "pronto"):
        raise HTTPException(409, "Espere o processamento atual terminar para refazer.")
    if perfil:
        job["estilo"] = perfil_por_id(perfil)
    pasta = os.path.join(pasta_job(job_id), "cortes")
    if os.path.isdir(pasta):  # mantem a transcricao para nao pagar de novo
        for nome in os.listdir(pasta):
            if nome != "transcricao.json":
                os.remove(os.path.join(pasta, nome))
    zip_antigo = os.path.join(pasta_job(job_id), "cortes.zip")
    if os.path.exists(zip_antigo):
        os.remove(zip_antigo)
    for campo in ("erro", "detalhe", "terminou", "comecou"):
        job.pop(campo, None)
    job["status"] = "na fila"
    salvar_job(job)
    fila.put(job_id)
    return job


@app.delete("/api/jobs/{job_id}", dependencies=[Depends(usuario)])
def apagar(job_id: str):
    job = ler_job_bruto(job_id)
    if job["status"] in ("na fila", "processando"):
        raise HTTPException(409, "Espere o processamento terminar para apagar.")
    shutil.rmtree(pasta_job(job_id))
    return {"ok": True}


@app.get("/arquivos/{job_id}/{nome}", dependencies=[Depends(usuario)])
def arquivo(job_id: str, nome: str, baixar: int = 0):
    if not re.fullmatch(r"corte_\d{2}\.mp4", nome):
        raise HTTPException(404)
    caminho = os.path.join(pasta_job(job_id), "cortes", nome)
    if not os.path.exists(caminho):
        raise HTTPException(404)
    return FileResponse(caminho, media_type="video/mp4", filename=nome if baixar else None)


@app.get("/api/jobs/{job_id}/zip", dependencies=[Depends(usuario)])
def baixar_todos(job_id: str):
    job = ler_job_bruto(job_id)
    if job["status"] != "pronto":
        raise HTTPException(409, "Os cortes ainda não estão prontos.")
    pasta = os.path.join(pasta_job(job_id), "cortes")
    destino = os.path.join(pasta_job(job_id), "cortes.zip")
    if not os.path.exists(destino):
        with zipfile.ZipFile(destino + ".tmp", "w", zipfile.ZIP_STORED) as z:
            for nome in sorted(os.listdir(pasta)):
                if re.fullmatch(r"corte_\d{2}\.mp4", nome) or nome == "cortes.json":
                    z.write(os.path.join(pasta, nome), nome)
        os.replace(destino + ".tmp", destino)
    base = re.sub(r"[^\w\-]+", "_", os.path.splitext(job["nome"])[0]).strip("_") or "video"
    return FileResponse(destino, media_type="application/zip", filename=f"cortes_{base}.zip")
