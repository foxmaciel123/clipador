# Clipador - motor de cortes (v1)

Entra um video longo, saem cortes verticais 1080x1920 com legenda animada
palavra por palavra, mais um `cortes.json` com titulo, nota e legenda do post.

## Subir o painel (Docker)

    docker compose up -d --build

Abra http://IP-DO-SERVIDOR:8080. No primeiro acesso o painel pede o e-mail e a
senha do administrador. Com `CLIPADOR_EMAIL_PADRAO` definido, o e-mail ja vem
preenchido e so ele e aceito. As chaves de IA sao coladas em Configuracoes.

Esqueceu a senha? Apague a chave "admin" de `<dados>/config.json` no servidor e
o painel volta a pedir o primeiro acesso.
Envie o video, acompanhe a fila e baixe os cortes. Um video por vez.

## Instalar sem Docker (linha de comando)

Precisa de Python 3.10+ e ffmpeg (com libass) no servidor.

    pip install -r requirements.txt
    cp .env.example .env    # e preencha as chaves

Fonte da legenda: Poppins (instale no sistema ou troque com `--fonte`).

## Usar

    python clipador.py video.mp4
    python clipador.py podcast.mp4 -n 8 --min 25 --max 75
    python clipador.py live.mp4 --enquadramento fit

| Opcao | O que faz |
|---|---|
| `-n` | quantidade de cortes (padrao 5) |
| `--min` / `--max` | duracao de cada corte em segundos (padrao 20 a 60) |
| `--enquadramento` | `auto`, `crop` (1 pessoa), `split` (2 pessoas), `fit` (quadro inteiro, fundo desfocado) |
| `--whisper` | `auto`, `groq`, `openai` ou `local` |
| `--sem-ia` | escolhe os momentos por regras, sem chamar IA |
| `--sem-legenda` | nao queima a legenda |
| `--transcricao arq.json` | reaproveita uma transcricao pronta |

A transcricao fica salva na pasta de saida; rodar de novo no mesmo video nao
paga a transcricao outra vez.

## Videos por link

No painel, a aba "Link" aceita YouTube, Instagram, TikTok, Vimeo e outros sites
suportados pelo yt-dlp (videos publicos ou nao listados, ate 3 horas). O yt-dlp
e atualizado a cada inicio do container, porque o YouTube muda com frequencia.
O YouTube costuma bloquear downloads vindos de servidores. Em Configuracoes da
para cadastrar um proxy residencial (mais confiavel, pago) e/ou cookies de uma
conta secundaria do YouTube (gratis, nem sempre basta). Sem isso, envie o arquivo. Links para enderecos internos da rede sao recusados.

## Pacote visual e perfis de marca

Cada cliente pode ter um perfil (Configuracoes > Perfis de marca): cor de destaque,
fonte, legenda com contorno ou caixa escura, posicao, titulo-gancho, zoom e corte
de silencio. Regras aplicadas em todo corte:

- legenda de 3 a 6 palavras, quebrando na pausa; a palavra falada acende na cor da marca;
- uma palavra-chave por frase fica maior e na cor da marca (escolhida pela IA ou por regra);
- zoom lento contínuo e zoom nas palavras-chave, a cada 2 a 4 s, mirando no rosto;
- titulo-gancho no topo, sempre um trecho literal da fala;
- pausas acima de 0,45 s sao cortadas, com audio e video alinhados ao quadro.

Fontes em `fontes/` (todas com licenca OFL).

## Como funciona

1. `transcricao.py` - extrai o audio e transcreve com tempo por palavra.
2. `selecao.py` - a IA le a transcricao e devolve os trechos com gancho, com nota de 0 a 100.
3. `enquadramento.py` - detecta rostos no trecho e escolhe o layout 9:16.
4. `legendas.py` - gera a legenda animada.
5. `clipador.py` - junta tudo e renderiza com o ffmpeg.

## Limites desta versao

- O recorte e fixo por corte (posicao mediana do rosto); nao acompanha quem anda pelo quadro.
- No podcast o layout mostra os dois empilhados; ainda nao alterna para quem esta falando.
- O detector de rosto e o Haar do OpenCV: funciona com rosto de frente, falha de perfil.
