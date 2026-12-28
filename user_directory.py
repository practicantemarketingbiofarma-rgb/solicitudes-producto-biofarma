"""Cuentas individuales en esquema privado; las cuentas iniciales de Secrets son protegidas."""
import re
from db import BusinessError, ROLES, role, clean, ident, now
from auth import hash_password, verify_password

SCHEMA=(
"""CREATE TABLE IF NOT EXISTS app_users (
 email TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL
 CHECK(role IN ('Marketing','Almacén','Administrador')),
 password_hash TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN (0,1)),
 must_change INTEGER NOT NULL CHECK(must_change IN (0,1)),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, session_version TEXT NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS app_user_events (
 id TEXT PRIMARY KEY, target_email TEXT NOT NULL, actor TEXT NOT NULL,
 actor_name TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL)""",
)

def email_key(email):
    email=clean(email,"correo corporativo",254).lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",email):
        raise BusinessError("Captura un correo válido.")
    return email

def strong(password,confirmation):
    if not isinstance(password,str) or not 12<=len(password)<=256:
        raise BusinessError("Utiliza una contraseña de al menos 12 caracteres, distinta de la de otros servicios.")
    if password!=confirmation:raise BusinessError("Las contraseñas no coinciden.")
    if len(set(password))<6:raise BusinessError("Elige una contraseña menos repetitiva.")
    return password

class UserDirectory:
    def __init__(self,db,seed):
        self.db=db
        self.seed=seed
    def init(self):
        with self.db.tx(True) as c:
            if self.db.pg:
                schema=self.db.run(c,"SELECT current_schema() AS s").fetchone()["s"]
                if not schema or schema in ("public","information_schema") or schema.startswith("pg_"):
                    raise BusinessError("Las cuentas requieren esquema privado.")
                self.db.run(c,"SELECT pg_advisory_xact_lock(719042828)")
            for sql in SCHEMA:self.db.run(c,sql)
    def login_users(self):
        # Existing configuration always wins if an email is present in Secrets.
        result={r["email"]:{k:r[k] for k in ("email","name","role","password_hash","must_change","session_version")}
                for r in self.db.read("SELECT * FROM app_users WHERE active=1")}
        result.update(self.seed)
        return result
    def _admin(self,c,actor):
        role(actor,"Administrador")
        seed=self.seed.get(actor["email"])
        if seed:
            if seed["role"]!="Administrador":raise BusinessError("No tienes permisos de administración.")
        else:
            r=self.db.run(c,"SELECT role,active,must_change FROM app_users WHERE email=?",(actor["email"],)).fetchone()
            if not r or r["role"]!="Administrador" or not r["active"] or r["must_change"]:
                raise BusinessError("La cuenta no tiene permisos de administración vigentes.")
    def _event(self,c,user,target,action,detail):
        self.db.run(c,"INSERT INTO app_user_events VALUES (?,?,?,?,?,?,?)",
            (ident(),target,user["email"],user["name"],action,detail,now()))
    def _managed(self,c,email):
        if email in self.seed:raise BusinessError("Esta cuenta está protegida en Secrets. No se modifica desde la aplicación.")
        return self.db.run(c,"SELECT * FROM app_users WHERE email=?"+(" FOR UPDATE" if self.db.pg else ""),(email,)).fetchone()
    def create(self,actor,email,name,profile,password,confirmation):
        role(actor,"Administrador")
        email=email_key(email);name=clean(name,"nombre",200)
        if profile not in ROLES:raise BusinessError("Selecciona un perfil válido.")
        if email in self.seed:raise BusinessError("El correo ya existe en la configuración inicial.")
        encoded=hash_password(strong(password,confirmation))
        with self.db.tx(True) as c:
            self._admin(c,actor)
            t=now()
            cur=self.db.run(c,"INSERT INTO app_users VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(email) DO NOTHING",
                (email,name,profile,encoded,1,1,t,t,ident()))
            if cur.rowcount!=1:raise BusinessError("Ya existe una cuenta con ese correo.")
            self._event(c,actor,email,"Alta de usuario",profile)
    def edit(self,actor,email,name,profile,active):
        role(actor,"Administrador")
        email=email_key(email);name=clean(name,"nombre",200)
        if profile not in ROLES or type(active) is not bool:raise BusinessError("Perfil o estado inválido.")
        if email==actor["email"]:raise BusinessError("No puedes cambiar tu propio perfil o estado.")
        with self.db.tx(True) as c:
            self._admin(c,actor)
            current=self._managed(c,email)
            if not current:raise BusinessError("Cuenta no encontrada.")
            self.db.run(c,"UPDATE app_users SET name=?,role=?,active=?,updated_at=?,session_version=? WHERE email=?",
                (name,profile,int(active),now(),ident(),email))
            self._event(c,actor,email,"Actualización de usuario",f"Perfil: {profile}; estado: {'Activo' if active else 'Inactivo'}")
    def reset(self,actor,email,password,confirmation):
        role(actor,"Administrador")
        email=email_key(email)
        if email==actor["email"]:raise BusinessError("Usa Mi cuenta para cambiar tu contraseña.")
        encoded=hash_password(strong(password,confirmation))
        with self.db.tx(True) as c:
            self._admin(c,actor)
            if not self._managed(c,email):raise BusinessError("Cuenta no encontrada.")
            self.db.run(c,"UPDATE app_users SET password_hash=?,must_change=1,updated_at=?,session_version=? WHERE email=?",
                (encoded,now(),ident(),email))
            self._event(c,actor,email,"Restablecimiento de contraseña","Cambio obligatorio en el próximo ingreso")
    def change_own(self,actor,current_password,password,confirmation):
        role(actor,*ROLES)
        email=actor["email"]
        if email in self.seed:raise BusinessError("Esta cuenta se configura en Secrets.")
        password=strong(password,confirmation)
        if password==current_password:raise BusinessError("La nueva contraseña debe ser diferente.")
        encoded=hash_password(password)
        with self.db.tx(True) as c:
            current=self._managed(c,email)
            if not current or not current["active"] or not verify_password(current_password,current["password_hash"]):
                raise BusinessError("La contraseña actual no es correcta o la cuenta no está activa.")
            self.db.run(c,"UPDATE app_users SET password_hash=?,must_change=0,updated_at=?,session_version=? WHERE email=?",(encoded,now(),ident(),email))
            self._event(c,actor,email,"Cambio de contraseña","Contraseña personal actualizada")
    def entries(self,actor):
        with self.db.tx() as c:
            self._admin(c,actor)
            data=[dict(r) for r in self.db.run(c,"SELECT email,name,role,active,must_change,created_at,updated_at FROM app_users ORDER BY email").fetchall() if r["email"] not in self.seed]
        return [{**r,"source":"Aplicación"} for r in data]+[
            {"email":r["email"],"name":r["name"],"role":r["role"],"active":1,"must_change":0,
             "created_at":"","updated_at":"","source":"Secrets (protegida)"} for r in self.seed.values()]
    def events(self,actor):
        with self.db.tx() as c:
            self._admin(c,actor)
            return [dict(r) for r in self.db.run(c,"SELECT * FROM app_user_events ORDER BY created_at DESC,id DESC").fetchall()]
