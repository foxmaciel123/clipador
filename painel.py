#!/usr/bin/env python3
"""Painel web do Clipador: envia o video, acompanha a fila e baixa os cortes.

Rodar:  uvicorn painel:app --host 0.0.0.0 --port 8080
Exige PAINEL_SENHA definido (usuario padrao: pixelpro).
"""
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

if not SENHA:
    sys.exit("Defina PAINEL_SENHA no .env antes de subir o painel.")

os.makedirs(DADOS, exist_ok=True)
app = FastAPI(title="Clipador")
seguranca = HTTPBasic()
fila = queue.Queue()


def autenticar(cred: HTTPBasicCredentials = Depends(seguranca)):
    ok = secrets.compare_digest(cred.username.encode(), USUARIO.encode()) and \
        secrets.compare_digest(cred.password.encode(), SENHA.encode())
    if not ok:
        raise HTTPException(401, "Acesso negado", headers={"WWW-Authenticate": "Basic"})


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
                r = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, text=True)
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
        try:
            job = ler_job(job_id)
        except HTTPException:
            continue
        if job["status"] in ("na fila", "processando"):
            fila.put(job_id)
    threading.Thread(target=trabalhador, daemon=True).start()


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(autenticar)])
def pagina():
    with open(os.path.join(AQUI, "painel.html"), encoding="utf-8") as f:
        return f.read()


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
