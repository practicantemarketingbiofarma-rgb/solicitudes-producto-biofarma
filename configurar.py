"""Genera configuración local o bloque de usuarios para Secrets. Ejecutar en tu equipo."""
import argparse
import getpass
import json
from pathlib import Path
from auth import hash_password
from db import ROLES

def quote(value):
    return json.dumps(value,ensure_ascii=False)
def user_block():
    email=input("Correo corporativo: ").strip().lower()
    if "@" not in email: raise SystemExit("Correo inválido.")
    name=input("Nombre: ").strip()
    if not name:raise SystemExit("Nombre obligatorio.")
    print("Roles: 1 Marketing, 2 Almacén, 3 Administrador")
    selection=input("Selecciona 1, 2 o 3: ").strip()
    if selection not in ("1","2","3"):raise SystemExit("Rol inválido.")
    role=ROLES[int(selection)-1]
    password=getpass.getpass("Contraseña exclusiva para esta app (mínimo 18 caracteres): ")
    if len(password)<18 or len(password)>256:raise SystemExit("Longitud inválida.")
    if getpass.getpass("Repite contraseña: ")!=password:raise SystemExit("Las contraseñas no coinciden.")
    return "\n".join(["[[users]]",f"email = {quote(email)}",f"name = {quote(name)}",f"role = {quote(role)}",f"password_hash = {quote(hash_password(password))}"])
if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--usuario",action="store_true",help="Solo generar bloque para Secrets")
    args=parser.parse_args()
    if args.usuario:
        print("\nAgrega este bloque a Secrets; no publiques el hash:\n"+user_block())
    else:
        p=Path(".streamlit/secrets.toml")
        if p.exists():raise SystemExit("Secrets ya existe. No se sobrescribirá. Usa --usuario para añadir una cuenta.")
        rows=[]
        while True:
            rows.append(user_block())
            if input("¿Agregar otra cuenta? (s/n): ").strip().lower()!="s":break
        p.parent.mkdir(exist_ok=True)
        # Exclusivo para el equipo local.
        with p.open("x",encoding="utf-8") as f:
            f.write('database_url = "sqlite:///data/solicitudes.db"\nallow_local_db = true\n\n'+"\n\n".join(rows)+"\n")
        try:p.chmod(0o600)
        except OSError:pass
        print("Configuración local creada. Ejecuta: streamlit run app.py")
