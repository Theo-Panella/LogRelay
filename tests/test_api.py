import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from fastapi.testclient import TestClient

from app import main, usuarios

SECRET_KEY = main.secret_key

PAYLOAD = {
    "batch": {
        "0": ["[notice] workerEnv.init() ok", "Apache", "teste-2", {"level": "notice"}],
        "1": ["[error] mod_jk child in error state", "Nginx", "teste-3", {}],
    }
}


@pytest.fixture(autouse=True)
def fila(monkeypatch):
    """Cada teste recebe uma fila vazia."""
    nova = asyncio.Queue()
    monkeypatch.setattr(main, "fila", nova)
    return nova


@pytest.fixture(autouse=True)
def banco(monkeypatch, tmp_path):
    """Cada teste usa um banco SQLite novo, com o usuário 'theo'."""
    monkeypatch.setattr(usuarios, "DB_PATH", str(tmp_path / "teste.db"))
    usuarios.limpar_cache()
    usuarios.criar_usuario("theo", "senha-certa")


@pytest.fixture
def client():
    # Sem "with": o lifespan não roda, então o worker não tenta conectar no RabbitMQ
    return TestClient(main.app)


def pedir_token(client, usuario="theo", senha="senha-certa"):
    return client.post("/token", auth=(usuario, senha))


@pytest.fixture
def token(client):
    return pedir_token(client).json()["access_token"]


def agora(delta_segundos=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_segundos)).isoformat()


def assinar(corpo: bytes, time_stamp: str, chave: str = SECRET_KEY) -> str:
    return hmac.new(chave.encode(), corpo + time_stamp.encode(), hashlib.sha256).hexdigest()


def enviar(client, payload=PAYLOAD, time_stamp=None, chave=SECRET_KEY, token=None):
    corpo = json.dumps(payload).encode()
    time_stamp = time_stamp or agora()
    headers = {
        "Content-Type": "application/json",
        "TimeStamp": time_stamp,
        "Signature": assinar(corpo, time_stamp, chave),
    }
    if token is None:
        token = pedir_token(client).json()["access_token"]
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return client.post("/", content=corpo, headers=headers)


# --- GET / ---

def test_status_online(client):
    response = client.get("/")
    assert response.status_code == 200
    assert response.json() == {"status": "online", "nome": "LogRelay"}


# --- POST / : caminho feliz ---

def test_post_valido_padroniza_e_enfileira(client, fila):
    response = enviar(client)

    assert response.status_code == 200
    logs = response.json()
    assert [(l["raw_log"], l["servico"], l["nome_pattern"], l["campos"]) for l in logs] == [
        tuple(v) for v in PAYLOAD["batch"].values()
    ]
    assert all(datetime.fromisoformat(l["TimeStamp_API"]).tzinfo for l in logs)
    assert fila.qsize() == 1  # o batch inteiro é um único item
    assert fila.get_nowait() == logs


def test_batch_vazio(client):
    response = enviar(client, {"batch": {}})
    assert response.status_code == 200
    assert response.json() == []


# --- POST / : autenticação ---

def test_sem_headers(client, fila):
    response = client.post("/", json=PAYLOAD)
    assert response.status_code == 401
    assert fila.empty()


def test_sem_assinatura(client):
    response = client.post("/", json=PAYLOAD, headers={"TimeStamp": agora()})
    assert response.status_code == 401
    assert response.json()["detail"] == "Assinatura HMAC vazia"


@pytest.mark.parametrize("delta", [-301, 301], ids=["passado", "futuro"])
def test_timestamp_fora_da_janela(client, delta):
    response = enviar(client, time_stamp=agora(delta))
    assert response.status_code == 401
    assert response.json()["detail"] == "Requisição muito antiga"


@pytest.mark.parametrize(
    "time_stamp",
    ["ontem", datetime.now().isoformat()],
    ids=["texto", "sem_fuso"],
)
def test_timestamp_invalido(client, time_stamp):
    response = enviar(client, time_stamp=time_stamp)
    assert response.status_code == 401
    assert response.json()["detail"] == "TimeStamp inválido"


def test_chave_errada(client, fila):
    response = enviar(client, chave="chave-errada")
    assert response.status_code == 401
    assert response.json()["detail"] == "Assinatura HMAC inválida"
    assert fila.empty()


def test_corpo_adulterado(client):
    time_stamp = agora()
    headers = {
        "TimeStamp": time_stamp,
        "Signature": assinar(json.dumps(PAYLOAD).encode(), time_stamp),
    }
    response = client.post("/", json={"batch": {}}, headers=headers)
    assert response.status_code == 401

def test_assinatura_nao_ascii(client):
    headers = {"TimeStamp": agora(), "Signature": "ção".encode("latin-1")}
    response = client.post("/", json=PAYLOAD, headers=headers)
    assert response.status_code == 401


# --- POST / : validação do corpo ---

@pytest.mark.parametrize("campos", [["a", "b"], ["a", "b", "c"], ["a", "b", "c", {}, "e"]], ids=["2", "3", "5"])
def test_quantidade_de_campos_errada(client, fila, campos):
    response = enviar(client, {"batch": {"0": campos}})
    assert response.status_code == 400
    assert response.json()["detail"] == "Campos insuficientes"
    assert fila.empty()


@pytest.mark.parametrize(
    "payload",
    [{}, {"batch": []}, {"batch": {"0": "texto"}}, {"batch": {"0": [1, 2, 3]}}],
    ids=["sem_batch", "batch_lista", "log_texto", "campos_numericos"],
)
def test_formato_invalido(client, fila, payload):
    response = enviar(client, payload)
    assert response.status_code == 422
    assert fila.empty()


# --- Envio para o RabbitMQ ---

def log(servico, texto):
    return {"TimeStamp_API": agora(), "raw_log": texto, "servico": servico, "nome_pattern": "p"}


def test_envia_lote_agrupa_por_servico():
    exchange = AsyncMock()
    channel = AsyncMock()
    channel.get_exchange.return_value = exchange
    lote = [log("Apache", "1"), log("Nginx", "2"), log("apache", "3")]

    asyncio.run(main.envia_lote(channel, {}, lote))

    assert [c.args[0] for c in channel.get_exchange.call_args_list] == ["ex_apache", "ex_nginx"]
    publicados = {
        c.kwargs["routing_key"]: [l["raw_log"] for l in json.loads(c.args[0].body)]
        for c in exchange.publish.call_args_list
    }
    assert publicados == {"apache_key": ["1", "3"], "nginx_key": ["2"]}


def test_envia_lote_usa_cache_de_exchange():
    exchange = AsyncMock()
    channel = AsyncMock()

    asyncio.run(main.envia_lote(channel, {"apache": exchange}, [log("Apache", "1")]))

    channel.get_exchange.assert_not_called()
    exchange.publish.assert_awaited_once()


def test_worker_tenta_de_novo_apos_falha(monkeypatch, fila):
    connection = MagicMock(is_closed=False)
    connection.channel = AsyncMock(return_value=MagicMock(is_closed=False))
    connection.close = AsyncMock()
    monkeypatch.setattr(main.aio_pika, "connect_robust", AsyncMock(return_value=connection))
    envia = AsyncMock(side_effect=[RuntimeError("falhou"), None])
    monkeypatch.setattr(main, "envia_lote", envia)
    monkeypatch.setattr(main, "INTERVALO_RETRY", 0)
    lote = [log("Apache", "1")]

    async def cenario():
        fila.put_nowait(lote)
        tarefa = asyncio.create_task(main.worker())
        await asyncio.wait_for(fila.join(), timeout=2)
        tarefa.cancel()
        await asyncio.gather(tarefa, return_exceptions=True)

    asyncio.run(cenario())

    assert envia.await_count == 2
    assert all(c.args[2] == lote for c in envia.await_args_list)
    connection.close.assert_awaited_once()



# --- POST /token ---

def test_token_emitido_e_registrado(client):
    response = pedir_token(client)

    assert response.status_code == 200
    corpo = response.json()
    assert corpo["token_type"] == "bearer"
    assert corpo["expires_in"] == main.JWT_EXPIRA_MINUTOS * 60
    claims = jwt.decode(corpo["access_token"], main.jwt_secret, algorithms=["HS256"])
    assert claims["sub"] == "theo"
    assert usuarios.token_ativo(claims["jti"], "theo")


@pytest.mark.parametrize(
    "usuario,senha", [("theo", "senha-errada"), ("ninguem", "senha-certa")], ids=["senha_errada", "usuario_inexistente"]
)
def test_token_credenciais_invalidas(client, usuario, senha):
    response = pedir_token(client, usuario, senha)
    assert response.status_code == 401
    assert response.json()["detail"] == "Usuário ou senha inválidos"
    assert response.headers["WWW-Authenticate"] == "Basic"


def test_token_sem_credenciais(client):
    assert client.post("/token").status_code == 401


def test_banco_nao_guarda_o_token(client, token):
    with sqlite3.connect(usuarios.DB_PATH) as conn:
        linhas = conn.execute("SELECT * FROM tokens").fetchall()
        senha_hash = conn.execute("SELECT senha_hash FROM usuarios").fetchone()[0]
    assert len(linhas) == 1
    assert token not in str(linhas)
    assert senha_hash.startswith("scrypt$") and "senha-certa" not in senha_hash


# --- POST / : token JWT ---

def test_post_sem_token(client, fila):
    response = enviar(client, token="")
    assert response.status_code == 401
    assert response.json()["detail"] == "Token ausente"
    assert fila.empty()


def test_post_com_basic_no_lugar_do_token(client, fila):
    corpo = json.dumps(PAYLOAD).encode()
    time_stamp = agora()
    headers = {"TimeStamp": time_stamp, "Signature": assinar(corpo, time_stamp)}
    response = client.post("/", content=corpo, headers=headers, auth=("theo", "senha-certa"))
    assert response.status_code == 401
    assert fila.empty()


def forjar(claims, chave=None):
    base = {"sub": "theo", "jti": "x" * 32, "iat": int(time.time()), "exp": int(time.time()) + 60}
    return jwt.encode({**base, **claims}, chave or main.jwt_secret, algorithm="HS256")


@pytest.mark.parametrize(
    "token_ruim",
    [
        "nao-e-um-jwt",
        lambda t: forjar(jwt.decode(t, main.jwt_secret, algorithms=["HS256"]), chave="outra-chave-com-pelo-menos-32-bytes!"),
        lambda t: forjar({}),  # assinado certo, mas nunca emitido por /token
        lambda t: forjar({"jti": jwt.decode(t, main.jwt_secret, algorithms=["HS256"])["jti"], "sub": "outro"}),
        lambda t: jwt.encode({**jwt.decode(t, main.jwt_secret, algorithms=["HS256"]), "alg": "none"}, None, algorithm="none"),
    ],
    ids=["lixo", "chave_errada", "jti_desconhecido", "usuario_trocado", "alg_none"],
)
def test_post_token_invalido(client, fila, token, token_ruim):
    if callable(token_ruim):
        token_ruim = token_ruim(token)
    response = enviar(client, token=token_ruim)
    assert response.status_code == 401
    assert response.json()["detail"] == "Token inválido ou expirado"
    assert fila.empty()


def test_post_token_expirado(client, fila, monkeypatch):
    monkeypatch.setattr(main, "JWT_EXPIRA_MINUTOS", 0)
    token = pedir_token(client).json()["access_token"]
    response = enviar(client, token=token)
    assert response.status_code == 401
    assert fila.empty()


def test_post_token_revogado(client, fila, token):
    assert enviar(client, token=token).status_code == 200
    assert usuarios.revogar_tokens("theo") == 1

    response = enviar(client, token=token)
    assert response.status_code == 401
    assert fila.qsize() == 1  # só o primeiro envio entrou


def test_post_exige_hmac_mesmo_com_token(client, fila, token):
    response = enviar(client, chave="chave-errada", token=token)
    assert response.status_code == 401
    assert response.json()["detail"] == "Assinatura HMAC inválida"
    assert fila.empty()


# --- Cache de tokens ---

def contar_consultas(monkeypatch):
    """Conta as idas ao banco a partir deste ponto."""
    chamadas = []
    original = usuarios._conectar
    monkeypatch.setattr(usuarios, "_conectar", lambda: chamadas.append(1) or original())
    return chamadas


def revogar_por_outro_processo():
    """Como o CLI: muda o banco sem mexer no cache da API."""
    with sqlite3.connect(usuarios.DB_PATH) as conn:
        conn.execute("UPDATE tokens SET revogado = 1")


def test_post_com_token_em_cache_nao_consulta_o_banco(client, token, monkeypatch):
    consultas = contar_consultas(monkeypatch)

    for _ in range(3):
        assert enviar(client, token=token).status_code == 200

    assert consultas == []


def test_token_fora_do_cache_consulta_o_banco_uma_vez(client, token, monkeypatch):
    usuarios.limpar_cache()  # como depois de reiniciar a API
    consultas = contar_consultas(monkeypatch)

    enviar(client, token=token)
    enviar(client, token=token)

    assert len(consultas) == 1


def test_revogacao_externa_vale_quando_o_cache_vence(client, token, monkeypatch):
    revogar_por_outro_processo()
    assert enviar(client, token=token).status_code == 200  # ainda no cache

    futuro = time.time() + usuarios.CACHE_TOKEN_SEGUNDOS + 1
    monkeypatch.setattr(usuarios.time, "time", lambda: futuro)
    assert enviar(client, token=token).status_code == 401


def test_cache_desligado_revoga_na_hora(client, monkeypatch):
    monkeypatch.setattr(usuarios, "CACHE_TOKEN_SEGUNDOS", 0)
    token = pedir_token(client).json()["access_token"]
    revogar_por_outro_processo()

    assert enviar(client, token=token).status_code == 401


def test_cache_nao_passa_do_vencimento_do_token(client):
    usuarios.registrar_token("theo", "curto", int(time.time()), int(time.time()) + 5)
    assert usuarios._cache_tokens["curto"][1] <= time.time() + 5
