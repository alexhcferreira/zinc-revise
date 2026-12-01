r"""Reinicia o servidor do ZincRevise para carregar código novo, sem precisar de administrador.

Uso (na raiz do projeto):  .venv\Scripts\python scripts\reiniciar.py

Cria um login temporário direto no banco, chama /api/sistema/reiniciar e apaga o login.
O servidor volta sozinho em alguns segundos (scripts/iniciar.ps1 ou a tarefa de 5 em 5 minutos).
"""
import hashlib
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import db  # noqa: E402

URL = "http://127.0.0.1:3001"
token = secrets.token_urlsafe(32)
h = hashlib.sha256(token.encode()).hexdigest()
db.get_conn().execute("INSERT INTO login_sessao(token_hash, criado_em) VALUES(?, ?)", (h, db.agora()))
try:
    req = urllib.request.Request(URL + "/api/sistema/reiniciar", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json", "Cookie": "zinc_sessao=" + token})
    print(urllib.request.urlopen(req, timeout=10).read().decode())
finally:
    db.get_conn().execute("DELETE FROM login_sessao WHERE token_hash = ?", (h,))
for i in range(60):
    time.sleep(2)
    try:
        urllib.request.urlopen(URL + "/", timeout=2)
        print(f"Servidor de volta em ~{(i + 1) * 2} s.")
        break
    except (urllib.error.URLError, OSError):
        pass
else:
    print("O servidor ainda não voltou; a tarefa agendada o sobe em até 5 minutos.")
