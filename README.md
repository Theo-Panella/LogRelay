<div align="center">

# ⚡ LogRelay

Recebe logs em lote, autentica e entrega no RabbitMQ.

# 100 mil logs/s

**sustentados, com um único processo e um único worker**

| 30 milhões de logs em 5 minutos | 0 logs perdidos |
|:---:|:---:|

<sub>Teste de capacidade sustentada, batches de 1.000. Picos curtos chegam a 186 mil logs/s. <a href="#desempenho">Como foi medido</a></sub>

[![último commit](https://img.shields.io/github/last-commit/Theo-Panella/LogRelay/dev?label=%C3%BAltimo%20commit)](https://github.com/Theo-Panella/LogRelay/commits/dev)
[![testes](https://img.shields.io/github/actions/workflow/status/Theo-Panella/LogRelay/pytest.yaml?branch=dev&label=testes)](https://github.com/Theo-Panella/LogRelay/actions)
[![linguagem](https://img.shields.io/github/languages/top/Theo-Panella/LogRelay)](https://github.com/Theo-Panella/LogRelay)

[Como rodar](#como-rodar) · [API](#api) · [Desempenho](#desempenho) · [Segurança](#segurança)

</div>

```mermaid
flowchart LR
    A["Seu agente"] -- "batch + JWT + HMAC" --> B["LogRelay"] -- AMQP --> C["RabbitMQ"]
```

O agente pode ser o [MiniMim](https://github.com/Theo-Panella/MiniMim), que envia batches de até 1.000 linhas, ou [qualquer cliente HTTP](#enviando-logs-sem-o-minimim). A API responde na hora e publica em segundo plano, uma mensagem por serviço.

## Como rodar

### Configuração

Crie um `.env` na raiz:

```env
SECRET_KEY=chave-compartilhada-com-o-agente
JWT_SECRET=chave-so-do-servidor
RABBITMQ_SERVER=host-do-rabbitmq
RABBITMQ_PORT=5672
RABBITMQ_USER=usuario
RABBITMQ_PASSWORD=senha
```

A API não sobe se alguma dessas variáveis estiver faltando. A `JWT_SECRET` assina os tokens e fica **só no servidor**: não a compartilhe com os agentes nem reaproveite a `SECRET_KEY`. Gere uma com `python -c "import secrets; print(secrets.token_hex(32))"`.

Opcionais:

- `JWT_EXPIRA_MINUTOS`: validade de cada token (padrão: `60`)
- `CACHE_TOKEN_SEGUNDOS`: por quanto tempo um token já conferido fica em memória (padrão: `60`; `0` desliga)
- `DB_PATH`: onde fica o banco SQLite de usuários e tokens (padrão: `logrelay.db` na pasta em que a API roda)

No RabbitMQ, cada serviço precisa de um exchange `ex_<servico>` (direct) ligado à sua fila pela routing key `<servico>_key`, em minúsculas (ex.: `ex_apache`, `apache_key`). O LogRelay não cria os exchanges.

### Com Docker

```bash
docker compose up --build
```

Para o agente e o RabbitMQ alcançarem a API, os três containers precisam estar na mesma rede:

```bash
docker network create shared-net
docker network connect shared-net web
docker network connect shared-net <container-do-agente>
docker network connect shared-net <container-do-rabbitmq>
```

Refaça o `connect` sempre que um container for recriado. No agente, a API fica em `http://web:8000`.

### Sem Docker

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
fastapi run app/main.py
```

A API fica em `http://localhost:8000`.

> Rode com **um processo** (sem `--workers` nem `--reload`). A fila fica na memória do processo: com vários processos a ordem dos batches se perde, e cada reinício descarta o que ainda não foi publicado.

## API

| Rota | O que faz |
|---|---|
| `POST /` | Recebe um batch de logs |
| `POST /token` | Troca usuário e senha por um token JWT |
| `GET /` | Status da API |

Corpo do `POST`: cada item do batch tem a linha original, o serviço, o nome da regra e os campos extraídos da linha (um objeto, vazio se a regra não extrai nada).

```json
{"batch": {"0": ["[Sun Dec 04 06:43:34 2005] [notice] workerEnv.init() ok", "Apache", "teste-2", {"level": "notice"}]}}
```

Headers obrigatórios:

- `Authorization`: `Bearer <token>`, com um token obtido em `POST /token`
- `TimeStamp`: data e hora do envio em ISO 8601 **com fuso horário**
- `Signature`: HMAC-SHA256 em hexadecimal, calculado com a `SECRET_KEY` sobre `corpo_bruto + TimeStamp`

A API responde `401` se a autenticação falhar (inclusive `TimeStamp` a 5 minutos ou mais do relógio do servidor) e `400` se algum item não tiver os 4 campos. Veja [teste.py](teste.py) para um cliente de exemplo.

### Usuários e tokens

Crie os usuários pela linha de comando (a senha é pedida no terminal e guardada como hash scrypt):

```bash
python -m app.usuarios criar theo
```

O `POST /token` autentica com **HTTP Basic** (usuário e senha) e devolve um JWT:

```bash
curl -X POST -u theo:senha http://localhost:8000/token
```

```json
{"access_token": "eyJhbGciOi...", "token_type": "bearer", "expires_in": 3600}
```

Responde `401` se o usuário ou a senha estiverem errados. O agente reaproveita o mesmo token em todos os envios até ele vencer, e então pede outro.

O banco guarda o id (`jti`), o dono e a validade de cada token emitido, não o token em si. Um token só é aceito se estiver no banco, e dá para revogar todos os tokens de um usuário:

```bash
python -m app.usuarios revogar theo
```

Para não consultar o banco a cada envio, a API guarda em memória os tokens já conferidos. Por isso, depois de uma revogação, o token ainda é aceito por até `CACHE_TOKEN_SEGUNDOS` (60 s por padrão). Para cortar o acesso na hora, reinicie a API ou rode com `CACHE_TOKEN_SEGUNDOS=0`.

## Enviando logs sem o MiniMim

Qualquer agente que fale HTTP pode enviar logs. A cada batch:

0. **Peça um token** em `POST /token`, uma vez, e guarde-o até vencer.
1. **Monte o corpo** em JSON. As chaves do `batch` são livres (ex.: `"0"`, `"1"`), e cada valor é uma lista com exatamente 4 itens, nesta ordem: linha original, serviço e nome da regra (textos) e os campos extraídos (um objeto, `{}` se não houver).
2. **Gere o `TimeStamp`** do momento do envio, com fuso horário (ex.: `2026-12-03T14:15:02.120391+00:00`).
3. **Assine** com HMAC-SHA256 os bytes do corpo seguidos dos bytes do `TimeStamp`, usando a `SECRET_KEY`.
4. **Envie** um `POST /` com os headers `Content-Type: application/json`, `Authorization: Bearer <token>`, `TimeStamp` e `Signature`.

A assinatura vale para os **bytes exatos** enviados. Serialize o JSON uma única vez, assine esse resultado e envie o mesmo: se a biblioteca HTTP serializar de novo, um espaço diferente já causa `401`.

### Exemplo em Python

```python
import hashlib
import hmac
import json
from datetime import datetime, timezone

import requests

URL = "http://localhost:8000"
SECRET_KEY = "a-mesma-chave-do-.env-do-LogRelay"
USUARIO, SENHA = "theo", "senha-do-usuario"

sessao = requests.Session()  # reaproveita a conexão entre os batches
token = None


def novo_token():
    resposta = sessao.post(f"{URL}/token", auth=(USUARIO, SENHA), timeout=5)
    resposta.raise_for_status()
    return resposta.json()["access_token"]


def enviar(logs):
    """logs: lista de tuplas (linha, servico, nome_da_regra, campos)"""
    global token
    corpo = json.dumps({"batch": {str(i): list(log) for i, log in enumerate(logs)}}).encode("utf-8")
    for _ in range(2):
        token = token or novo_token()
        timestamp = datetime.now(timezone.utc).isoformat()
        assinatura = hmac.new(SECRET_KEY.encode("utf-8"), corpo + timestamp.encode("utf-8"), hashlib.sha256).hexdigest()
        resposta = sessao.post(
            URL,
            data=corpo,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
                "TimeStamp": timestamp,
                "Signature": assinatura,
            },
            timeout=5,
        )
        if resposta.status_code == 401 and resposta.json()["detail"] == "Token inválido ou expirado":
            token = None  # venceu ou foi revogado: pede outro e tenta de novo
            continue
        break
    resposta.raise_for_status()
    return resposta.json()


enviar([("[Sun Dec 04 06:43:34 2005] [notice] workerEnv.init() ok", "Apache", "exemplo", {"level": "notice"})])
```

### Respostas

| Status | Significado | O que o agente deve fazer |
|---|---|---|
| `200` | Batch enfileirado. O corpo devolve a lista de logs padronizados | Seguir para o próximo |
| `400` | Algum item não tem os 4 campos | Corrigir o batch; reenviar igual não adianta |
| `401` com `Token inválido ou expirado` | O token venceu ou foi revogado | Pedir outro em `POST /token` e reenviar |
| `401` com outro motivo | Token ausente, ou `TimeStamp` ou `Signature` ausente, inválido ou vencido | Conferir o token, a chave e o relógio |
| `422` | Corpo fora do formato esperado | Corrigir o JSON |
| Erro de conexão, timeout ou `5xx` | A entrega não foi confirmada | Guardar o batch e reenviar depois, com `TimeStamp` e `Signature` novos |

### Boas práticas

- **Serviço:** só envie serviços que tenham o exchange `ex_<servico>` no RabbitMQ. A API aceita um serviço desconhecido com `200`, mas a publicação falha repetidamente e trava os batches seguintes.
- **Tamanho:** o MiniMim usa batches de até 1.000 logs. Enviar um log por requisição funciona, mas desperdiça desempenho. Batches maiores rendem mais, mas um reenvio duplica mais logs de uma vez.
- **Ordem:** para os batches chegarem em ordem, envie um de cada vez.
- **Duplicatas:** um reenvio pode duplicar logs. Se isso importar, inclua na linha um identificador que o consumidor consiga comparar.

## Mensagens no RabbitMQ

O worker publica **uma mensagem por serviço em cada batch**: uma lista JSON com os logs daquele serviço, na ordem de chegada. Um batch com 60 logs Apache e 40 OpenSSH vira duas mensagens.

```json
[
  {"TimeStamp_API": "2026-12-03T14:15:02.120391+00:00", "raw_log": "...", "servico": "Apache", "nome_pattern": "teste-2", "campos": {"level": "notice"}}
]
```

Se o envio falhar, o worker tenta o batch inteiro de novo a cada 5 s, então o consumidor pode receber logs duplicados.

**Quando um log pode se perder:** a API responde `200` antes de publicar, então batches ainda na fila se perdem se o processo cair. As mensagens também não são marcadas como persistentes, e se perdem se o RabbitMQ reiniciar.

## Desempenho

### Capacidade sustentada

10 geradores em paralelo, com taxa fixa, em batches mistos de 1.000 logs (60% Apache, 40% OpenSSH).

| Medida | 100 mil logs/s por 5 min |
|---|---|
| Logs entregues | **30.000.000 de 30.000.000**, sem perda, repetição ou troca de ordem por gerador |
| Requisições | 30.000 com `200`, nenhum erro |
| Ida e volta do POST | mediana 3 ms, p99 31 ms |
| API até o RabbitMQ, por janela de 30 s | mediana 4 a 5 ms, p95 8 a 19 ms, pior caso 537 ms |
| CPU da API | 47% de um núcleo, em média |
| Memória | API entre 189 e 209 MiB; RabbitMQ até 453 MiB |

**150 mil logs/s não se sustentam.** A API acompanhou nos primeiros 30 s; depois a fila em memória começou a crescer, a publicação caiu, a espera por batch chegou a ~20 s e a memória da API subiu até 1,46 GB, quando o teste foi interrompido (~62 s). Os batches aceitos até ali foram entregues, mas teriam se perdido se o processo caísse. A causa da queda ainda não foi confirmada.

### Carga real com o MiniMim

23.452 logs Apache (aceitos de ~78 mil linhas), em batches de 1.000 (24 batches). Rodada mediana de cinco, comparada com a medição anterior, em batches de 100:

| Medida | Batches de 100 | Batches de 1.000 (atual) |
|---|---|---|
| Throughput do agente | ~7.700 logs/s | **~30.300 logs/s** |
| Throughput do worker | ~8.200 logs/s | **~38.200 logs/s** |
| Tempo total, do início do `minicli -l` ao último log no RabbitMQ | 3,03 s (2,70 a 3,48 s) | **0,76 s** (0,72 a 0,99 s) |
| Ida e volta do POST (mediana) | 1,8 ms | 5,0 ms |
| Batch do envio pelo agente até o RabbitMQ (mediana) | 2,8 ms | 7,6 ms |
| Pior batch nas cinco rodadas | 84 ms | 340 ms |

O tempo total continua sendo o tempo do agente: o LogRelay não acumula fila, e o último log chega ao RabbitMQ antes de o `minicli -l` terminar. Nas cinco rodadas, todos os logs chegaram, em ordem. Como cada rodada dura menos de 1 s, a variação pesa no resultado.

### Pico em rajadas curtas

Medido sem o MiniMim, com um gerador de carga: 300 mil logs em batches mistos (60% Apache, 40% OpenSSH), 8 conexões em paralelo, 3 rodadas por tamanho.

| | Batches de 100 | Batches de 1.000 |
|---|---|---|
| Throughput do worker | 37.600 a 79.700 logs/s | **117.800 a 185.800 logs/s** |
| Tempo até o último log no RabbitMQ | 3,8 a 8,0 s | 1,7 a 2,8 s |
| CPU do processo da API | 3,3 a 7,3 s | 1,5 a 2,7 s |

A variação entre rodadas é grande, e o consumidor que mede a chegada roda no mesmo container da API, disputando CPU. Mesmo a pior rodada com batches de 1.000 ficou cerca de 4 vezes acima do ritmo do MiniMim.

O ganho vem de fazer menos requisições e publicar menos mensagens. Em um teste anterior (100 mil logs em batches de 100), passar de uma mensagem por log para uma por serviço levou o worker de ~6–7 mil para ~70–77 mil logs/s. Mais workers ou processos (testados com 4×1 e 4×4, na versão de uma mensagem por log) não aceleraram a entrega e tiraram os logs de ordem.

### Como foi medido

Os três containers no mesmo Docker (Python 3.14, RabbitMQ 4.4.1), API em `fastapi run` com um processo e um worker, MiniMim usando `requests.Session`. Um script cronometrou os POSTs no agente, e um consumidor temporário ligado aos exchanges registrou a chegada de cada log. No teste sustentado, o consumidor rodou em um container separado e as filas `apache` e `openssh` foram esvaziadas a cada 2 s; sem consumo, a memória do RabbitMQ cresceria.

## Segurança

A API fala **HTTP puro**. Para uso fora de uma rede confiável, coloque um proxy com HTTPS na frente.

O JWT identifica o usuário que enviou, e o HMAC garante que o corpo e o `TimeStamp` vieram de quem conhece a `SECRET_KEY` e não foram alterados. Eles **não** garantem:

- **Confidencialidade:** o conteúdo, a senha enviada ao `POST /token` e o próprio token são legíveis na rede sem TLS. Quem capturar um token pode usá-lo até ele vencer ou ser revogado.
- **Separação entre agentes no HMAC:** todos usam a mesma `SECRET_KEY`; a identidade vem só do token.
- **Proteção contra força bruta:** o `POST /token` não limita as tentativas de senha.
- **Proteção contra replay:** uma requisição capturada pode ser reenviada dentro da janela de 5 minutos.
- **Integridade do resto da requisição:** método, caminho e demais headers não são assinados.

Os relógios do cliente e do servidor precisam estar sincronizados (NTP).

## TODO
- [ ] Bloquear replay dentro da janela de 5 minutos (guardar as assinaturas já usadas até expirarem e recusar as repetidas)
- [x] Usar HMAC como verificador de autenticidade
- [x] Implementar JWT (usuários com senha, `POST /token` e tokens revogáveis)
- [ ] Limitar as tentativas de senha no `POST /token`
- [x] Corrigir HMAC no teste.py: importar `hmac` e assinar bytes (`secret_key.encode()` e `json.dumps(payload).encode()`)
- [x] Corrigir HMAC no main.py: calcular a assinatura sobre o corpo bruto (`await request.body()`) com a chave em bytes
- [x] Ler o header `Signature` via `Security(api_assinatura_header)` em vez de comparar com o objeto `APIKeyHeader`
- [x] Falhar na inicialização se `SECRET_KEY` não estiver definida (`load_dotenv()` antes da verificação)
- [x] Adicionar `TimeStamp_API` ao modelo `log_padronizado` (hoje é descartado pelo `response_model`)
- [x] Validar o formato do batch (4 campos) para evitar `IndexError`
- [x] Parar de enviar a chave no header `Authorization` quando o HMAC estiver funcionando
- [x] Remover os `print` que exibiam a assinatura esperada no log
- [x] Importar `json` no main.py e serializar o payload antes do `basic_publish`
- [x] Não engolir exceções no `recebe_log` (responder `502` em vez de retornar `None`)
- [x] Fechar a conexão com o RabbitMQ depois de publicar
- [x] Publicar um log por mensagem (antes a lista acumulada era reenviada a cada iteração)
- [x] Usar a mesma capitalização na exchange e na routing key (`ex_apache` / `apache`)
- [x] Renomear as variáveis do RabbitMQ no `.env` com prefixo (`RABBITMQ_SERVER`, `RABBITMQ_PORT`, `RABBITMQ_USER`, `RABBITMQ_PASSWORD`); `USER` conflita com a variável do sistema e `SERVER-PORT` tem hífen
- [x] Falhar na inicialização se alguma variável do RabbitMQ não estiver definida (igual à `SECRET_KEY`)
- [ ] Validar o `servico` contra uma lista de serviços permitidos na `integridade_batch`, para recusar o batch inteiro com `400` antes de publicar qualquer coisa
- [x] Abrir uma única conexão com o RabbitMQ (o worker mantém uma conexão e um canal reaproveitados)
- [ ] Remover a instância desnecessária `params = RabbitmqParams()` (usar os atributos da classe ou montar a URL uma vez)
- [x] Trocar o `pika` bloqueante por `aio-pika` (ou rodar o envio em thread) para não travar o event loop
- [x] Publicar no RabbitMQ por um worker com fila FIFO, publicando o batch inteiro de uma vez
- [x] Publicar uma mensagem por serviço em cada batch (lista JSON) em vez de uma mensagem por log
- [ ] Ajustar os consumidores das filas `apache` e `openssh` para ler uma lista de logs por mensagem
- [ ] Limitar o tamanho da fila em memória (`asyncio.Queue(maxsize=...)`) e responder `503` quando encher; hoje ela cresce sem limite se o RabbitMQ cair ou se a entrada superar a saída, e os batches enfileirados se perdem se a API reiniciar
- [x] Documentar no README a configuração do RabbitMQ: variáveis do `.env`, exchanges/bindings esperados e como conectar o container `web` à rede do RabbitMQ
