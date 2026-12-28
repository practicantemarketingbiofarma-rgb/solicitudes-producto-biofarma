"""Autenticación individual; secretos en el servidor, nunca en GitHub."""
import hashlib
import hmac
import re
import secrets
import time
from db import ROLES

ITERATIONS=600000
def hash_password(password):
    salt=secrets.token_hex(16)
    digest=hashlib.pbkdf2_hmac("sha256",password.encode(),bytes.fromhex(salt),ITERATIONS).hex()
    return f"pbkdf2_sha256${ITERATIONS}${salt}${digest}"
def verify_password(password, encoded):
    try:
        if not isinstance(password,str) or len(password)>256: return False
        algo,n,salt,digest=encoded.split("$")
        if algo!="pbkdf2_sha256" or int(n)!=ITERATIONS or len(salt)!=32 or len(digest)!=64: return False
        actual=hashlib.pbkdf2_hmac("sha256",password.encode(),bytes.fromhex(salt),int(n)).hex()
        return hmac.compare_digest(actual,digest)
    except (ValueError,TypeError,AttributeError): return False
def get_users(config):
    users={}
    for raw in config.get("users",[]):
        u=dict(raw)
        email=str(u.get("email","")).strip().lower()
        expected=rf"pbkdf2_sha256\$600000\$[0-9a-f]{{32}}\$[0-9a-f]{{64}}"
        if not email or "@" not in email or email in users or u.get("role") not in ROLES or not str(u.get("name","")).strip() or not re.fullmatch(expected,str(u.get("password_hash",""))):
            raise ValueError("Verifica los usuarios y hashes en Secrets.")
        users[email]={"email":email,"name":str(u["name"]).strip(),"role":u["role"],"password_hash":u["password_hash"]}
    if not users: raise ValueError("No hay usuarios configurados.")
    return users
def authenticate(email,password,users):
    user=users.get(email.strip().lower())
    dummy="pbkdf2_sha256$600000$"+"0"*32+"$"+"0"*64
    valid=verify_password(password,user["password_hash"] if user else dummy)
    if user and valid: return {k:user[k] for k in ("email","name","role")}
    return None
def auth_revision(user):
    return user["password_hash"]+":"+user["session_version"] if user.get("session_version") else user["password_hash"]
def require_login(st,users,db):
    session=st.session_state
    user=session.get("user")
    if user and (time.time()-session.get("last_activity",0)<3600) and user["email"] in users:
        current=users[user["email"]]
        if (user["name"],user["role"],session.get("auth_version"))==(current["name"],current["role"],auth_revision(current)):
            session["last_activity"]=time.time()
            return user
    if user:
        for k in list(session): del session[k]
    st.title("Solicitudes de producto")
    st.caption("Marketing · Almacén | Acceso interno")
    if "flash" in session:st.success(session.pop("flash"))
    with st.form("login",clear_on_submit=True):
        email=st.text_input("Correo corporativo",max_chars=254)
        password=st.text_input("Contraseña",type="password",max_chars=256)
        submitted=st.form_submit_button("Ingresar",type="primary")
    if submitted:
        normalized=email.strip().lower()
        bucket=("account:"+hashlib.sha256(normalized.encode()).hexdigest()) if normalized in users else "unknown"
        try:
            admitted=db.admit_login_attempt(bucket,int(time.time()))
        except Exception:
            st.error("Ingreso temporalmente no disponible. Contacta al administrador.")
            st.stop()
        if time.time()<session.get("retry_at",0) or not admitted:
            st.error("Espera unos minutos antes de volver a intentar.")
        else:
            person=authenticate(email,password,users)
            if person:
                try:
                    db.reset_login_attempts(bucket)
                except Exception:
                    st.error("Ingreso temporalmente no disponible.")
                    st.stop()
                for k in list(session): del session[k]
                session["user"]=person
                session["auth_version"]=auth_revision(users[person["email"]])
                session["last_activity"]=time.time()
                st.rerun()
            else:
                session["attempts"]=session.get("attempts",0)+1
                session["retry_at"]=time.time()+min(60,2**min(session["attempts"],6))
                st.error("Correo o contraseña incorrectos.")
    st.stop()
