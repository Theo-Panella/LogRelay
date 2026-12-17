import hashlib
import hmac
import json
import os
from datetime import datetime, timezone

import requests
from dotenv import load_dotenv

load_dotenv()
secret_key = os.getenv("SECRET_KEY")
URL = "http://localhost:8000"
USUARIO, SENHA = "theo", "teste123"

#["Dec 10 07:28:10 LabSZ sshd[24249]: Failed password for root from 112.95.230.3 port 57138 ssh2", "OpenSSH", "FailedPassword", {"ts": "Dec 10 07:28:10", "host": "LabSZ", "pid": "24249", "user": "root", "ip": "112.95.230.3", "port": "57138"}]

payload = {
    "batch" : { 
        "0": ["Dec 10 07:28:10 LabSZ sshd[24249]: Failed password for root from 112.95.230.3 port 57138 ssh2", "OpenSSH", "FailedPassword", {"level": "notice"}], 
        "1": ["Dec 10 07:28:10 LabSZ sshd[24249]: Failed password for root from 112.95.230.3 port 57138 ssh2", "OpenSSH", "FailedPassword", {"ts": "Dec 10 07:28:10", "host": "LabSZ", "pid": "24249", "user": "root", "ip": "112.95.230.3", "port": "57138"}], 
        "2": ["[Sun Dec 04 06:43:34 2003] [notice] workerEnv.init() ok /etc/httpd/conf/workers2.properties", "Apache", "teste-2", {"level": "notice"}], 
        "3": ["[Sun Dec 04 06:45:50 2004] [notice] workerEnv.init() ok /etc/httpd/conf/workers2.properties", "Apache", "teste-2", {"level": "notice"}], 
        "4": ["[Sun Dec 04 06:45:50 2005] [notice] workerEnv.init() ok /etc/httpd/conf/workers2.properties", "Apache", "teste-2", {"level": "notice"}], 
        "5": ["[Sun Dec 04 06:46:30 2006] [notice] workerEnv.init() ok /etc/httpd/conf/workers2.properties", "Apache", "teste-2", {"level": "notice"}], 
        "6": ["[Sun Dec 04 06:46:30 2007] [notice] workerEnv.init() ok /etc/httpd/conf/workers2.properties", "Apache", "teste-2", {"level": "notice"}]
    }
}

# 1. Usuário e senha (Basic) trocados por um JWT; ele vale por JWT_EXPIRA_MINUTOS
resposta_token = requests.post(f"{URL}/token", auth=(USUARIO, SENHA))
print("token:", resposta_token.status_code)
resposta_token.raise_for_status()
token = resposta_token.json()["access_token"]

# 2. Envio dos logs: Bearer JWT + HMAC (corpo + TimeStamp) com a SECRET_KEY
corpo = json.dumps(payload).encode("utf-8")
time_stamp = datetime.now(timezone.utc).isoformat()
assinatura = hmac.new(secret_key.encode("utf-8"), corpo + time_stamp.encode("utf-8"), hashlib.sha256).hexdigest()

headers = {
    "Content-Type": "application/json",
    "Authorization": f"Bearer {token}",
    "TimeStamp": time_stamp,
    "Signature": assinatura,
}

response = requests.post(f"{URL}/", data=corpo, headers=headers)
print("logs:", response.status_code)
if response.status_code != 200:
    print(response.json().get("detail"))
