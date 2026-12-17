from fastapi import FastAPI,  status, HTTPException, Depends, Security, Header, Request
from fastapi.security import APIKeyHeader, HTTPBasic, HTTPBasicCredentials, HTTPBearer, HTTPAuthorizationCredentials
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from pydantic import BaseModel
from dotenv import load_dotenv
from collections import defaultdict
import asyncio
import os
import hashlib
import hmac
import json
import aio_pika
import jwt
import secrets
import time

from app import usuarios

load_dotenv() 

if not all([os.getenv("SECRET_KEY"),os.getenv("JWT_SECRET"),os.getenv("RABBITMQ_SERVER"),os.getenv("RABBITMQ_USER"),os.getenv("RABBITMQ_PASSWORD"),os.getenv("RABBITMQ_PORT")]):
    print("=="*10)
    print("Impossivel subir a API, verifique SECRET_KEY, JWT_SECRET e as variaveis do RabbitMQ no .env")
    print("=="*10)
    raise SystemExit()

secret_key = os.getenv("SECRET_KEY")
api_assinatura_header = APIKeyHeader(name="Signature", auto_error=False)
time_stamp_received = APIKeyHeader(name="TimeStamp", auto_error=False)
basic_auth = HTTPBasic()
bearer_auth = HTTPBearer(auto_error=False)
# Chave só do servidor: diferente da SECRET_KEY, que os agentes também têm
jwt_secret = os.getenv("JWT_SECRET")
JWT_EXPIRA_MINUTOS = int(os.getenv("JWT_EXPIRA_MINUTOS", "60"))
# Fila FIFO em memória: o endpoint enfileira, o worker consome o mais antigo primeiro
fila: asyncio.Queue[list[dict]] = asyncio.Queue()
INTERVALO_RETRY = 5  # segundos entre tentativas quando o RabbitMQ falha
NUM_WORKERS = 1

@asynccontextmanager
async def lifespan(app: FastAPI):
    tarefa_worker = [asyncio.create_task(worker()) for _ in range(NUM_WORKERS)]
    try:
        yield
    finally:
        for task in tarefa_worker:
            task.cancel()

        await asyncio.gather(
            *tarefa_worker,
            return_exceptions=True
        )

app = FastAPI(lifespan=lifespan)

class log_recebido(BaseModel):
    batch: dict[int, list[str | dict[str, str | None]]]

class log_padronizado(BaseModel):
    TimeStamp_API : str
    raw_log: str
    servico: str
    nome_pattern: str
    campos: dict[str, str | None]

class RabbitmqParams():
    localhost = os.getenv("RABBITMQ_SERVER")
    user      = os.getenv("RABBITMQ_USER")
    passwd    = os.getenv("RABBITMQ_PASSWORD")
    port      = os.getenv("RABBITMQ_PORT")

"""
TimeStamp:    [Mon Dec 05 05:50:50 2032] 
Log:          [notice] workerEnv.init() ok /etc/httpd/conf/workers2.properties'
Serviço:      'Apache'
Nome_pattern: 'teste-2'
"""

# "def" (não async): o FastAPI roda numa thread, e o scrypt não trava o event loop
def verify_usuario(credenciais: HTTPBasicCredentials = Security(basic_auth)) -> str:
    if not usuarios.autenticar(credenciais.username, credenciais.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuário ou senha inválidos",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credenciais.username

async def verify_auth(request: Request, assinatura_header: str = Security(api_assinatura_header), time_stamp: str = Security(time_stamp_received)) -> None:
    try:
        if not time_stamp or abs(datetime.now(timezone.utc) - datetime.fromisoformat(time_stamp)).total_seconds() >= 300:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Requisição muito antiga",
            )
    except (ValueError, TypeError):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="TimeStamp inválido")

    if not assinatura_header:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Assinatura HMAC vazia",
        )
    
    corpo_bruto = await request.body()
    assinatura_esperada = hmac.new(secret_key.encode("utf-8"), (corpo_bruto + time_stamp.encode("utf8")), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(assinatura_esperada.encode(),assinatura_header.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, 
            detail="Assinatura HMAC inválida"
        )


def verify_token(credenciais: HTTPAuthorizationCredentials | None = Security(bearer_auth)) -> str:
    if credenciais is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token ausente",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token_invalido = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Token inválido ou expirado",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        claims = jwt.decode(
            credenciais.credentials, jwt_secret, algorithms=["HS256"],
            options={"require": ["sub", "jti", "iat", "exp"]},
        )
    except jwt.InvalidTokenError:
        raise token_invalido
    # Só vale se foi emitido por /token e não foi revogado
    if not usuarios.token_ativo(claims["jti"], claims["sub"]):
        raise token_invalido
    return claims["sub"]


async def integridade_batch(log: log_recebido):
    for campo in log.batch:
        if len(log.batch[campo]) != 4:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, 
                detail="Campos insuficientes"
            )
    return "ok"

@app.post("/",response_model=list[log_padronizado], dependencies=[Depends(verify_auth), Depends(verify_token)])
async def recebe_log(log: log_recebido, ib: str = Depends(integridade_batch)):
    resultado = []
    timestamp_atual = datetime.now(timezone.utc).isoformat()
    for post_batch in log.batch:
        padronizado = {
            "TimeStamp_API": timestamp_atual,
            "raw_log": log.batch[post_batch][0],
            "servico": log.batch[post_batch][1],
            "nome_pattern": log.batch[post_batch][2],
            "campos" : log.batch[post_batch][3]
        }
        resultado.append(padronizado)
    fila.put_nowait(resultado)  # o batch inteiro vira um item da fila
    return resultado


async def worker():
    params = RabbitmqParams()
    url_params = f"amqp://{params.user}:{params.passwd}@{params.localhost}:{params.port}/"
    connection = None
    channel = None
    exchanges: dict[str, aio_pika.abc.AbstractExchange] = {}  # cache: 1 consulta ao RabbitMQ por serviço
    try:
        while True:
            lote = await fila.get()  # bloqueia até ter item; retorna o batch mais antigo
            while True:
                try:
                    if connection is None or connection.is_closed:
                        connection = await aio_pika.connect_robust(url_params)
                        channel = None
                    if channel is None or channel.is_closed:
                        channel = await connection.channel()
                        exchanges.clear()  # exchanges pertencem ao canal antigo
                    await envia_lote(channel, exchanges, lote)
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    # Reenvia o batch inteiro: o que já tinha sido confirmado chega duplicado (at-least-once)
                    print(f"Erro ao enviar para o RabbitMQ: {error!r} - nova tentativa em {INTERVALO_RETRY}s "
                          f"({fila.qsize()} batches aguardando)")
                    exchanges.clear()
                    await asyncio.sleep(INTERVALO_RETRY)
            fila.task_done()
    finally:
        if connection is not None and not connection.is_closed:
            await connection.close()


async def envia_lote(channel: aio_pika.abc.AbstractChannel,
                     exchanges: dict[str, aio_pika.abc.AbstractExchange],
                     lote: list[dict]):
    # Agrupa o batch por serviço: uma mensagem (lista JSON) por serviço, na ordem em que os logs vieram
    por_servico: dict[str, list[dict]] = defaultdict(list)
    for payload in lote:
        por_servico[payload["servico"].lower()].append(payload)

    publicacoes = []
    for servico, logs in por_servico.items():
        if servico not in exchanges:
            exchanges[servico] = await channel.get_exchange(f"ex_{servico}")
        message = aio_pika.Message(body=json.dumps(logs).encode("utf-8"), content_type="application/json")
        publicacoes.append(exchanges[servico].publish(message, routing_key=f"{servico}_key"))
    await asyncio.gather(*publicacoes)

@app.post("/token")
def emite_token(usuario: str = Depends(verify_usuario)):
    agora = int(time.time())
    expira = agora + JWT_EXPIRA_MINUTOS * 60
    jti = secrets.token_hex(16)
    token = jwt.encode({"sub": usuario, "jti": jti, "iat": agora, "exp": expira}, jwt_secret, algorithm="HS256")
    usuarios.registrar_token(usuario, jti, agora, expira)
    return {"access_token": token, "token_type": "bearer", "expires_in": expira - agora}

@app.get("/")
def ler_log():
    return {"status":"online", "nome":"LogRelay"}