# LogRelay

API simples para receber e processar logs padronizados.

## Funcionalidades

- Recebimento de logs em lote
- Padronização de formato de logs
- Suporte a múltiplos serviços

## Instalação

### Sem Docker
```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

### Com Docker
```bash
docker-compose build
docker-compose up
```

A API estará disponível em `http://localhost:8000`

## Uso

### Sem Docker
```bash
uvicorn main:app --reload
```

### Com Docker
A API inicia automaticamente quando você executa `docker-compose up`

## Comunicação com o Agent (Docker)

Este projeto roda como um serviço chamado `web` em um container Docker. Se você tem um `agent` em outro projeto que precisa se comunicar com esta API:

```bash
docker network connect public web
docker network connect public agent
```

Isso conecta ambos os containers à mesma rede Docker chamada `public`, permitindo que um acesse o outro via hostname. Agora:
- Do agent, você acessa a API usando: `http://web:8000`
- A resolução de DNS funciona automaticamente dentro da rede Docker

## Endpoints

- `POST /` - Recebe logs em lote
- `GET /` - Verifica status da API

## Desempenho de ponta a ponta

O LogRelay faz parte de um pipeline de coleta de logs formado por duas ferramentas desenvolvidas por **Theo Panella**, ligadas a um RabbitMQ:

- **[MiniMim](https://github.com/Theo-Panella/MiniMim)**: agente de coleta. O **[MiniMim](https://github.com/Theo-Panella/MiniMim)** lê os arquivos de log, classifica cada linha com as regras regex do `filter.yaml`, junta as linhas aceitas em batches de até 100 logs, assina cada batch com HMAC e envia para o LogRelay.
- **[LogRelay](https://github.com/Theo-Panella/LogRelay)** (este projeto): valida a assinatura e o formato do batch, padroniza cada log, coloca o batch numa fila FIFO em memória e responde na hora. Um worker assíncrono pega o batch mais antigo e publica cada log no exchange `ex_<servico>` do RabbitMQ.
- **RabbitMQ**: roteia cada log para a fila do seu serviço (`ex_apache` → `apache`, `ex_openssh` → `openssh`).

```
MiniMim (minicli -l) ──POST batch + HMAC──▶ LogRelay ──fila FIFO──▶ worker ──AMQP──▶ RabbitMQ ex_<servico> ──▶ fila <servico>
```

### Resultado

Carga inicial com **[MiniMim](https://github.com/Theo-Panella/MiniMim)** sobre os logs de amostra Apache do MiniMim: 40 arquivos, ~78 mil linhas, das quais **23.452** são aceitas pelos filtros, em **235 batches**.

| Etapa | Tempo |
|---|---|
| **throughput** do agente (MiniMim → LogRelay) | ~6.700 logs/s |
| **throughput** do worker (LogRelay → RabbitMQ) | ~5.700 logs/s |
| Tempo total (início do `minicli -l` até a última mensagem chegar no RabbitMQ) | **4,24 s** |
| Agente termina de ler, filtrar e enviar tudo | 3,58 s |
| Chegada de um batch na API (agente envia → API recebe) | mediana 1,3 ms, p95 3,2 ms |
| Ida e volta do POST (envio → resposta da API) | mediana 2,1 ms, p95 4,6 ms |
| Batch completo no RabbitMQ (agente envia → última mensagem do batch chega) | mediana 0,5 s, máx 0,8 s |

Todos os batches tiveram resposta `200`, as 23.452 mensagens chegaram ao RabbitMQ e a ordem dos batches foi preservada.

### Como as peças chegaram nesse resultado

- **O MiniMim agrupa em batches de 100.** Assim são 235 requisições em vez de 23 mil, e cada POST leva só ~2 ms.
- **O LogRelay responde antes de publicar.** O endpoint só valida e enfileira o batch; quem fala com o RabbitMQ é o worker, em segundo plano. Por isso a chegada na API fica na casa de 1 ms e o agente não espera o RabbitMQ.
- **O worker publica o batch inteiro de uma vez.** As 100 publicações são disparadas juntas e as confirmações do RabbitMQ (*publisher confirms*) são esperadas em conjunto, com uma única conexão e um único canal reaproveitados. O exchange de cada serviço é consultado uma vez e guardado. Antes dessas mudanças, o worker publicava uma mensagem por vez e consultava o exchange a cada log: o tempo total era **9,20 s**, e o worker publicava ~2.600 logs/s.
- **O roteamento é feito log a log.** Um batch pode misturar serviços (ex.: Apache e OpenSSH); cada log vai para o exchange do próprio serviço.

Se o RabbitMQ falhar no meio de um batch, o worker reenvia o batch inteiro: nenhuma mensagem se perde, mas algumas podem chegar duplicadas (*at-least-once*).

### Como foi medido

- Ambiente: os três containers (`minimim-agent-1`, `web` e o RabbitMQ 4.4.1) no mesmo Docker, com o mesmo relógio, rodando Python 3.14 e a API em `fastapi dev`.
- No agente, um script temporário rodou o `minicli -l` sem alterar o código e registrou a hora de envio e de resposta de cada POST.
- No RabbitMQ, uma fila temporária ligada ao `ex_apache` recebeu uma cópia de cada mensagem, e um consumidor registrou a hora de chegada. A fila foi apagada no fim.
- Os tempos foram cruzados pelo `TimeStamp_API`, que é o mesmo para todos os logs de um batch.
- Para repetir a medição, zere o ponteiro de leitura do agente com `minicli -c` antes do `minicli -l`.

## Segurança

### Autenticação das requisições

O `POST /` exige dois headers:

- `TimeStamp`: data e hora do envio em ISO 8601 **com fuso horário** (ex.: `datetime.now(timezone.utc).isoformat()`)
- `Signature`: HMAC-SHA256, em hexadecimal, calculado com a `SECRET_KEY` sobre `corpo_bruto + TimeStamp` (ambos em UTF-8)

A requisição é recusada com `401` se algum header faltar, se o `TimeStamp` for inválido ou não tiver fuso horário, se ele estiver a 5 minutos ou mais do relógio do servidor (para trás ou para frente), ou se a assinatura não bater. Veja `teste.py` para um exemplo de cliente.

### TLS

A API fala **HTTP puro**, sem TLS. Criptografar o tráfego é responsabilidade de quem faz o deploy: coloque a API atrás de um proxy reverso com HTTPS (nginx, Caddy, Traefik etc.) ou rode o uvicorn com `--ssl-keyfile` e `--ssl-certfile`. Sem TLS, qualquer um na rede consegue ler os logs enviados.

### Limites do HMAC

O HMAC garante que a requisição veio de alguém que conhece a `SECRET_KEY` e que o corpo e o `TimeStamp` não foram alterados. Ele **não** garante:

- **Confidencialidade:** o corpo continua legível na rede. Para isso, use TLS.
- **Identificação de cada cliente:** todos os clientes usam a mesma chave. Não dá para saber qual deles enviou a requisição, nem revogar o acesso de um só. Se a chave vazar, ela precisa ser trocada em todos.
- **Proteção contra replay:** uma requisição capturada pode ser reenviada até a janela de 5 minutos expirar (ver TODO).
- **Proteção do resto da requisição:** só o corpo e o `TimeStamp` entram na assinatura. Método, caminho e os demais headers não são assinados.

Os relógios do cliente e do servidor também precisam estar sincronizados (NTP). Uma diferença de 5 minutos ou mais faz todas as requisições serem recusadas.

## TODO
- [ ] Bloquear replay dentro da janela de 5 minutos (guardar as assinaturas já usadas até expirarem e recusar as repetidas)
- [x] Usar HMAC como verificador de autenticidade
- [ ] Implementar JWT
- [x] Corrigir HMAC no teste.py: importar `hmac` e assinar bytes (`secret_key.encode()` e `json.dumps(payload).encode()`)
- [x] Corrigir HMAC no main.py: calcular a assinatura sobre o corpo bruto (`await request.body()`) com a chave em bytes
- [x] Ler o header `Signature` via `Security(api_assinatura_header)` em vez de comparar com o objeto `APIKeyHeader`
- [x] Falhar na inicialização se `SECRET_KEY` não estiver definida (`load_dotenv()` antes da verificação)
- [x] Adicionar `TimeStamp_API` ao modelo `log_padronizado` (hoje é descartado pelo `response_model`)
- [x] Validar o formato do batch (3 campos) para evitar `IndexError`
- [x] Parar de enviar a chave no header `Authorization` quando o HMAC estiver funcionando
- [x] Remover os `print` que exibiam a assinatura esperada no log
- [x] Importar `json` no main.py e serializar o payload antes do `basic_publish`
- [x] Não engolir exceções no `recebe_log` (responder `502` em vez de retornar `None`)
- [x] Fechar a conexão com o RabbitMQ depois de publicar
- [x] Publicar um log por mensagem (antes a lista acumulada era reenviada a cada iteração)
- [x] Usar a mesma capitalização na exchange e na routing key (`ex_apache` / `apache`)
- [ ] Renomear as variáveis do RabbitMQ no `.env` com prefixo (`RABBITMQ_HOST`, `RABBITMQ_PORT`, `RABBITMQ_USER`, `RABBITMQ_PASSWORD`); `USER` conflita com a variável do sistema e `SERVER-PORT` tem hífen
- [ ] Falhar na inicialização se alguma variável do RabbitMQ não estiver definida (igual à `SECRET_KEY`)
- [ ] Validar o `servico` contra uma lista de serviços permitidos na `integridade_batch`, para recusar o batch inteiro com `400` antes de publicar qualquer coisa
- [x] Abrir uma única conexão com o RabbitMQ (o worker mantém uma conexão e um canal reaproveitados)
- [ ] Remover a instância desnecessária `params = RabbitmqParams()` (usar os atributos da classe ou montar a URL uma vez)
- [x] Trocar o `pika` bloqueante por `aio-pika` (ou rodar o envio em thread) para não travar o event loop
- [x] Publicar no RabbitMQ por um worker com fila FIFO, publicando o batch inteiro de uma vez
- [ ] Limitar o tamanho da fila em memória (`asyncio.Queue(maxsize=...)`) e responder `503` quando encher; hoje ela cresce sem limite se o RabbitMQ cair, e os batches enfileirados se perdem se a API reiniciar
- [ ] Documentar no README a configuração do RabbitMQ: variáveis do `.env`, exchanges/bindings esperados e como conectar o container `web` à rede do RabbitMQ
