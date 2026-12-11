"""Usuários e tokens JWT emitidos, guardados em SQLite.

    python -m app.usuarios criar <nome>     cria um usuário (pede a senha no terminal)
    python -m app.usuarios revogar <nome>   revoga todos os tokens do usuário
                                            (a API em execução aceita o token por até
                                            CACHE_TOKEN_SEGUNDOS depois da revogação)
"""
import getpass
import hashlib
import hmac
import os
import secrets
import sqlite3
import sys
import threading
import time

DB_PATH = os.getenv("DB_PATH", "logrelay.db")

# Tokens já conferidos no banco ficam em memória por esse tempo: o POST / não consulta o
# SQLite a cada requisição. Uma revogação feita por outro processo (o CLI) leva até esse
# tempo para valer. 0 desliga o cache.
CACHE_TOKEN_SEGUNDOS = int(os.getenv("CACHE_TOKEN_SEGUNDOS", "60"))
_cache_tokens: dict[str, tuple[str, float]] = {}  # jti -> (usuario, válido no cache até)
_cache_lock = threading.Lock()

# scrypt: custo de ~16 MiB de memória por verificação, dificulta força bruta offline
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1

# Guarda só o jti (id do token), nunca o token: um vazamento do banco não entrega tokens válidos
_ESQUEMA = """
    CREATE TABLE IF NOT EXISTS usuarios (
        nome       TEXT PRIMARY KEY,
        senha_hash TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS tokens (
        jti        TEXT PRIMARY KEY,
        usuario    TEXT NOT NULL REFERENCES usuarios(nome) ON DELETE CASCADE,
        emitido_em INTEGER NOT NULL,
        expira_em  INTEGER NOT NULL,
        revogado   INTEGER NOT NULL DEFAULT 0
    );
    DROP TABLE IF EXISTS public_keys;
"""
_bancos_prontos: set[str] = set()


def _conectar() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    if DB_PATH not in _bancos_prontos:
        conn.executescript(_ESQUEMA)
        _bancos_prontos.add(DB_PATH)
    return conn


def _hash_senha(senha: str, salt: bytes) -> bytes:
    return hashlib.scrypt(senha.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P)


# Hash usado quando o usuário não existe, para a resposta levar o mesmo tempo
_SALT_FALSO = secrets.token_bytes(16)
_HASH_FALSO = _hash_senha(secrets.token_hex(16), _SALT_FALSO)


def criar_usuario(nome: str, senha: str) -> None:
    if not nome or not senha:
        raise ValueError("Nome e senha são obrigatórios")
    salt = secrets.token_bytes(16)
    senha_hash = f"scrypt${salt.hex()}${_hash_senha(senha, salt).hex()}"
    with _conectar() as conn:
        conn.execute("INSERT INTO usuarios (nome, senha_hash) VALUES (?, ?)", (nome, senha_hash))


def autenticar(nome: str, senha: str) -> bool:
    with _conectar() as conn:
        linha = conn.execute("SELECT senha_hash FROM usuarios WHERE nome = ?", (nome,)).fetchone()
    if linha is None:
        hmac.compare_digest(_hash_senha(senha, _SALT_FALSO), _HASH_FALSO)
        return False
    _, salt_hex, hash_hex = linha[0].split("$")
    return hmac.compare_digest(_hash_senha(senha, bytes.fromhex(salt_hex)), bytes.fromhex(hash_hex))


def _guarda_no_cache(jti: str, usuario: str, expira_em: float) -> None:
    if CACHE_TOKEN_SEGUNDOS <= 0:
        return
    agora = time.time()
    with _cache_lock:
        # Nunca além do vencimento do próprio token
        _cache_tokens[jti] = (usuario, min(agora + CACHE_TOKEN_SEGUNDOS, expira_em))
        if len(_cache_tokens) > 1000:
            for vencido in [j for j, (_, ate) in _cache_tokens.items() if ate <= agora]:
                del _cache_tokens[vencido]


def limpar_cache() -> None:
    with _cache_lock:
        _cache_tokens.clear()


def registrar_token(usuario: str, jti: str, emitido_em: int, expira_em: int) -> None:
    with _conectar() as conn:
        # Aproveita para apagar os tokens vencidos do usuário
        conn.execute("DELETE FROM tokens WHERE usuario = ? AND expira_em <= ?", (usuario, emitido_em))
        conn.execute(
            "INSERT INTO tokens (jti, usuario, emitido_em, expira_em) VALUES (?, ?, ?, ?)",
            (jti, usuario, emitido_em, expira_em),
        )
    _guarda_no_cache(jti, usuario, expira_em)


def token_ativo(jti: str, usuario: str) -> bool:
    """O token foi emitido para esse usuário, não venceu e não foi revogado."""
    agora = time.time()
    with _cache_lock:
        no_cache = _cache_tokens.get(jti)
    if no_cache and no_cache[0] == usuario and agora < no_cache[1]:
        return True

    with _conectar() as conn:
        linha = conn.execute(
            "SELECT expira_em FROM tokens WHERE jti = ? AND usuario = ? AND revogado = 0 AND expira_em > ?",
            (jti, usuario, int(agora)),
        ).fetchone()
    if linha is None:
        return False
    _guarda_no_cache(jti, usuario, linha[0])
    return True


def revogar_tokens(usuario: str) -> int:
    with _conectar() as conn:
        cursor = conn.execute("UPDATE tokens SET revogado = 1 WHERE usuario = ? AND revogado = 0", (usuario,))
    # Vale na hora para este processo; os outros (a API, se revogado pelo CLI) esperam o cache vencer
    with _cache_lock:
        for jti in [j for j, (u, _) in _cache_tokens.items() if u == usuario]:
            del _cache_tokens[jti]
    return cursor.rowcount


def _cli(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in ("criar", "revogar"):
        print(__doc__.strip())
        return 2
    comando, nome = argv

    if comando == "revogar":
        print(f"{revogar_tokens(nome)} token(s) de '{nome}' revogado(s)")
        return 0

    senha = getpass.getpass("Senha: ")
    if senha != getpass.getpass("Confirme a senha: "):
        print("As senhas não conferem")
        return 1
    try:
        criar_usuario(nome, senha)
    except sqlite3.IntegrityError:
        print(f"O usuário '{nome}' já existe")
        return 1
    except ValueError as erro:
        print(erro)
        return 1
    print(f"Usuário '{nome}' criado em {DB_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
