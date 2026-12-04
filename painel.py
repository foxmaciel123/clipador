#!/usr/bin/env python3
"""Painel web do Clipador: envia o video, acompanha a fila e baixa os cortes.

Rodar:  uvicorn painel:app --host 0.0.0.0 --port 8080
No primeiro acesso o painel pede para criar a senha (usuario: pixelpro).
As chaves de IA sao coladas no proprio painel e ficam em dados/config.json.
"""
import hashlib
import json
import os
import queue
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, AQUI)
import clipador  # noqa: E402

clipador.carregar_env()

DADOS = os.environ.get("CLIPADOR_DADOS", os.path.join(AQUI, "dados"))
USUARIO = os.environ.get("PAINEL_USUARIO", "pixelpro")
SENHA = os.environ.get("PAINEL_SENHA", "")
ARGS_EXTRA = shlex.split(os.environ.get("CLIPADOR_ARGS_EXTRA", ""))
EXTENSOES = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}

CHAVES = ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")

os.makedirs(DADOS, exist_ok=True)
CONFIG = os.path.join(DADOS, "config.json")
app = FastAPI(title="Clipador")
seguranca = HTTPBasic(auto_error=False)
fila = queue.Queue()
trava_config = threading.Lock()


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


def hash_senha(senha, sal):
    return hashlib.pbkdf2_hmac("sha256", senha.encode(), bytes.fromhex(sal), 200_000).hex()


def configurado():
    return bool(SENHA or ler_config().get("senha_hash"))


def senha_confere(senha):
    if SENHA:
        return secrets.compare_digest(senha.encode(), SENHA.encode())
    cfg = ler_config()
    if not cfg.get("senha_hash"):
        return False
    return secrets.compare_digest(hash_senha(senha, cfg["sal"]), cfg["senha_hash"])


def autenticar(cred: HTTPBasicCredentials = Depends(seguranca)):
    ok = cred is not None and configurado() and \
        secrets.compare_digest(cred.username.encode(), USUARIO.encode()) and senha_confere(cred.password)
    if not ok:
        raise HTTPException(401, "Acesso negado", headers={"WWW-Authenticate": "Basic"})


def ambiente_do_motor():
    env = dict(os.environ)
    for nome, valor in ler_config().get("chaves", {}).items():
        if nome in CHAVES and valor:
            env[nome] = valor
    return env


PAGINA_INICIAL = """<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Clipador - primeiro acesso</title>
<style>body{margin:0;background:#0e0f13;color:#eceef4;font:16px/1.5 system-ui,sans-serif;display:grid;place-items:center;min-height:100vh}
form{background:#181a21;border:1px solid #2a2d38;border-radius:14px;padding:26px;width:min(92vw,400px)}
h1{font-size:22px;margin:0 0 6px}p{color:#9499a8;margin:0 0 16px;font-size:14px}
input{width:100%;padding:11px;border-radius:9px;border:1px solid #2a2d38;background:#0f1116;color:#eceef4;font:inherit;margin-bottom:10px;box-sizing:border-box}
button{width:100%;padding:12px;border:0;border-radius:9px;background:#ffd60a;color:#111;font:inherit;font-weight:700;cursor:pointer}
#m{color:#ff6b6b;min-height:20px;font-size:14px;margin-top:8px}</style></head><body>
<form id="f"><h1>Primeiro acesso</h1><p>Crie a senha do painel. O usuario sera <b>pixelpro</b>.</p>
<input name="senha" type="password" placeholder="Senha (minimo 8 caracteres)" minlength="8" required autocomplete="new-password">
<input name="repetir" type="password" placeholder="Repita a senha" minlength="8" required autocomplete="new-password">
<button>Criar senha</button><div id="m"></div></form>
<script>document.getElementById('f').addEventListener('submit',async e=>{e.preventDefault();const d=new FormData(e.target),m=document.getElementById('m');
if(d.get('senha')!==d.get('repetir')){m.textContent='As senhas nao sao iguais.';return}
const r=await fetch('/api/configurar',{method:'POST',body:d});if(r.ok)location.reload();else m.textContent=(await r.json()).detail||'Falhou.'});</script>
</body></html>"""


def pasta_job(job_id):
    if not re.fullmatch(r"[0-9a-f]{12}", job_id):
        raise HTTPException(404)
    return os.path.join(DADOS, job_id)


def ler_job(job_id):
    caminho = os.path.join(pasta_job(job_id), "job.json")
    if not os.path.exists(caminho):
        raise HTTPException(404)
    with open(caminho, encoding="utf-8") as f:
        job = json.load(f)
    resultado = os.path.join(pasta_job(job_id), "cortes", "cortes.json")
    if job["status"] == "pronto" and os.path.exists(resultado):
        with open(resultado, encoding="utf-8") as f:
            job["cortes"] = json.load(f)["cortes"]
    return job


def salvar_job(job):
    caminho = os.path.join(pasta_job(job["id"]), "job.json")
    with open(caminho + ".tmp", "w", encoding="utf-8") as f:
        json.dump(job, f, ensure_ascii=False)
    os.replace(caminho + ".tmp", caminho)


def trabalhador():
    while True:
        job_id = fila.get()
        try:
            job = ler_job(job_id)
            job.pop("cortes", None)
            job["status"] = "processando"
            salvar_job(job)
            pasta = pasta_job(job_id)
            p = job["parametros"]
            cmd = [sys.executable, os.path.join(AQUI, "clipador.py"), os.path.join(pasta, job["arquivo"]),
                   "-n", str(p["quantidade"]), "--min", str(p["min"]), "--max", str(p["max"]),
                   "--enquadramento", p["enquadramento"], "--saida", os.path.join(pasta, "cortes"), *ARGS_EXTRA]
            with open(os.path.join(pasta, "log.txt"), "w", encoding="utf-8") as log:
                r = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, text=True, env=ambiente_do_motor())
            job["status"] = "pronto" if r.returncode == 0 else "erro"
            if r.returncode != 0:
                with open(os.path.join(pasta, "log.txt"), encoding="utf-8") as log:
                    job["erro"] = log.read()[-600:]
            job["terminou"] = time.time()
            salvar_job(job)
        except Exception as e:  # o trabalhador nao pode morrer
            print("erro no trabalhador:", e)


@app.on_event("startup")
def iniciar():
    # trabalhos interrompidos por reinicio voltam para a fila
    for job_id in sorted(os.listdir(DADOS)):
        if not re.fullmatch(r"[0-9a-f]{12}", job_id):
            continue
        try:
            job = ler_job(job_id)
        except HTTPException:
            continue
        if job["status"] in ("na fila", "processando"):
            fila.put(job_id)
    threading.Thread(target=trabalhador, daemon=True).start()


@app.get("/", response_class=HTMLResponse)
def pagina(cred: HTTPBasicCredentials = Depends(seguranca)):
    if not configurado():
        return PAGINA_INICIAL
    autenticar(cred)
    with open(os.path.join(AQUI, "painel.html"), encoding="utf-8") as f:
        return f.read()


@app.post("/api/configurar")
def configurar(senha: str = Form(...)):
    with trava_config:
        if configurado():
            raise HTTPException(403, "O painel ja tem senha.")
        if len(senha) < 8:
            raise HTTPException(400, "A senha precisa de pelo menos 8 caracteres.")
        cfg = ler_config()
        cfg["sal"] = secrets.token_hex(16)
        cfg["senha_hash"] = hash_senha(senha, cfg["sal"])
        gravar_config(cfg)
    return {"ok": True}


@app.get("/api/chaves", dependencies=[Depends(autenticar)])
def ver_chaves():
    salvas = ler_config().get("chaves", {})
    return {nome: bool(salvas.get(nome) or os.environ.get(nome)) for nome in CHAVES}


@app.post("/api/chaves", dependencies=[Depends(autenticar)])
def salvar_chaves(GROQ_API_KEY: str = Form(""), OPENAI_API_KEY: str = Form(""), ANTHROPIC_API_KEY: str = Form("")):
    novas = {"GROQ_API_KEY": GROQ_API_KEY.strip(), "OPENAI_API_KEY": OPENAI_API_KEY.strip(),
             "ANTHROPIC_API_KEY": ANTHROPIC_API_KEY.strip()}
    with trava_config:
        cfg = ler_config()
        chaves = cfg.setdefault("chaves", {})
        for nome, valor in novas.items():
            if not valor:
                continue  # campo vazio: mantem a chave atual
            if not re.fullmatch(r"[\x21-\x7e]{10,300}", valor):
                raise HTTPException(400, f"{nome} parece invalida.")
            chaves[nome] = valor
        gravar_config(cfg)
    return ver_chaves()


@app.delete("/api/chaves/{nome}", dependencies=[Depends(autenticar)])
def remover_chave(nome: str):
    if nome not in CHAVES:
        raise HTTPException(404)
    with trava_config:
        cfg = ler_config()
        cfg.get("chaves", {}).pop(nome, None)
        gravar_config(cfg)
    return ver_chaves()


@app.post("/api/jobs", dependencies=[Depends(autenticar)])
def criar(video: UploadFile = File(...), quantidade: int = Form(5), minimo: float = Form(20),
          maximo: float = Form(60), enquadramento: str = Form("auto")):
    ext = os.path.splitext(video.filename or "")[1].lower()
    if ext not in EXTENSOES:
        raise HTTPException(400, "Envie um video (mp4, mov, mkv, webm, m4v ou avi).")
    if enquadramento not in ("auto", "crop", "split", "fit"):
        raise HTTPException(400, "Enquadramento invalido.")
    if not (1 <= quantidade <= 20 and 5 <= minimo < maximo <= 180):
        raise HTTPException(400, "Confira quantidade (1 a 20) e duracao (5 a 180 s).")
    job_id = uuid.uuid4().hex[:12]
    pasta = pasta_job(job_id)
    os.makedirs(pasta)
    with open(os.path.join(pasta, "video" + ext), "wb") as destino:
        shutil.copyfileobj(video.file, destino, 1024 * 1024)
    job = {"id": job_id, "nome": os.path.basename(video.filename), "arquivo": "video" + ext,
           "status": "na fila", "criado": time.time(),
           "parametros": {"quantidade": quantidade, "min": minimo, "max": maximo, "enquadramento": enquadramento}}
    salvar_job(job)
    fila.put(job_id)
    return job


@app.get("/api/jobs", dependencies=[Depends(autenticar)])
def listar():
    jobs = []
    for job_id in os.listdir(DADOS):
        if not re.fullmatch(r"[0-9a-f]{12}", job_id):
            continue
        try:
            jobs.append(ler_job(job_id))
        except HTTPException:
            continue
    return sorted(jobs, key=lambda j: -j["criado"])


@app.delete("/api/jobs/{job_id}", dependencies=[Depends(autenticar)])
def apagar(job_id: str):
    job = ler_job(job_id)
    if job["status"] in ("na fila", "processando"):
        raise HTTPException(409, "Espere o processamento terminar.")
    shutil.rmtree(pasta_job(job_id))
    return {"ok": True}


@app.get("/arquivos/{job_id}/{nome}", dependencies=[Depends(autenticar)])
def arquivo(job_id: str, nome: str, baixar: int = 0):
    if not re.fullmatch(r"corte_\d{2}\.mp4", nome):
        raise HTTPException(404)
    caminho = os.path.join(pasta_job(job_id), "cortes", nome)
    if not os.path.exists(caminho):
        raise HTTPException(404)
    return FileResponse(caminho, media_type="video/mp4", filename=nome if baixar else None)
