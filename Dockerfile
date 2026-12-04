FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fontconfig curl ca-certificates \
    && mkdir -p /usr/share/fonts/truetype/poppins \
    && curl -fsSL -o /usr/share/fonts/truetype/poppins/Poppins-Bold.ttf \
       https://github.com/google/fonts/raw/main/ofl/poppins/Poppins-Bold.ttf \
    && fc-cache -f && apt-get purge -y curl && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV CLIPADOR_DADOS=/dados HF_HOME=/dados/.modelos
VOLUME /dados
EXPOSE 8080
CMD ["uvicorn", "painel:app", "--host", "0.0.0.0", "--port", "8080"]
