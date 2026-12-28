"""Persistencia transaccional: PostgreSQL (producción) o SQLite explícito (local)."""
from contextlib import contextmanager
from datetime import datetime, date, timezone
from pathlib import Path
import sqlite3
import uuid
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Mexico_City")
MOTIVOS = (
    "Muestras promocionales", "Regalo por promoción", "Material para evento o congreso",
    "Envío a cliente o distribuidor", "Colaboración con creador de contenido",
    "Capacitación comercial", "Demostración de producto", "Fotografía o contenido digital",
    "Donación autorizada", "Otro (especificar)"
)
PRIORIDADES = ("Normal", "Alta", "Urgente")
ESTADOS = ("Pendiente", "Parcial", "Surtida", "Cancelada")
ROLES = ("Marketing", "Almacén", "Administrador")
def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
def today():
    return datetime.now(TZ).date()
def ident():
    return uuid.uuid4().hex
def warehouse_label(center, warehouse):
    return f"{warehouse} · Centro {center}"
SCHEMA = [
"""CREATE TABLE IF NOT EXISTS catalog (
 centro TEXT NOT NULL, almacen TEXT NOT NULL, sap TEXT NOT NULL, producto TEXT NOT NULL,
 PRIMARY KEY(centro,almacen,sap))""",
"""CREATE TABLE IF NOT EXISTS catalog_imports (
 id TEXT PRIMARY KEY, created_at TEXT NOT NULL, actor TEXT NOT NULL, actor_name TEXT NOT NULL,
 row_count INTEGER NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS login_attempts (
 bucket TEXT PRIMARY KEY, window_start BIGINT NOT NULL, attempts INTEGER NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS requests (
 id TEXT PRIMARY KEY, folio TEXT UNIQUE NOT NULL, created_at TEXT NOT NULL,
 requester TEXT NOT NULL, requester_name TEXT NOT NULL, reason TEXT NOT NULL,
 detail TEXT NOT NULL, destination TEXT NOT NULL, needed_date TEXT NOT NULL,
 priority TEXT NOT NULL, notes TEXT NOT NULL, status TEXT NOT NULL
 CHECK(status IN ('Pendiente','Parcial','Surtida','Cancelada')))""",
"""CREATE TABLE IF NOT EXISTS lines (
 id TEXT PRIMARY KEY, request_id TEXT NOT NULL REFERENCES requests(id),
 centro TEXT NOT NULL, almacen TEXT NOT NULL, sap TEXT NOT NULL, producto TEXT NOT NULL,
 qty INTEGER NOT NULL CHECK(qty>0), delivered INTEGER NOT NULL DEFAULT 0
 CHECK(delivered>=0 AND delivered<=qty), UNIQUE(request_id,centro,almacen,sap))""",
"""CREATE TABLE IF NOT EXISTS deliveries (
 id TEXT PRIMARY KEY, line_id TEXT NOT NULL REFERENCES lines(id), qty INTEGER NOT NULL CHECK(qty>0),
 lot TEXT NOT NULL, expiry TEXT NOT NULL, created_at TEXT NOT NULL,
 actor TEXT NOT NULL, actor_name TEXT NOT NULL, note TEXT NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS events (
 id TEXT PRIMARY KEY, request_id TEXT NOT NULL REFERENCES requests(id),
 created_at TEXT NOT NULL, actor TEXT NOT NULL, actor_name TEXT NOT NULL,
 action TEXT NOT NULL, detail TEXT NOT NULL)""",
"CREATE INDEX IF NOT EXISTS lines_request_idx ON lines(request_id)",
"CREATE INDEX IF NOT EXISTS deliveries_line_idx ON deliveries(line_id)",
"CREATE INDEX IF NOT EXISTS events_request_idx ON events(request_id)",
]
class BusinessError(ValueError):
    pass
def role(user,*allowed):
    if user.get("role") not in allowed:
        raise BusinessError("No tienes permisos para realizar esta acción.")
def clean(value,label,maxlen=300,required=True):
    if not isinstance(value,str):
        raise BusinessError(f"{label}: valor inválido.")
    value=value.strip()
    if required and not value: raise BusinessError(f"Completa {label}.")
    if len(value)>maxlen: raise BusinessError(f"{label}: máximo {maxlen} caracteres.")
    return value
def count(value):
    if type(value) is not int or not 1<=value<=1000000:
        raise BusinessError("La cantidad debe ser un número entero positivo (máximo 1,000,000).")
    return value
def date_value(value,label):
    if type(value) is not date: raise BusinessError(f"Selecciona {label} en el calendario.")
    return value
class Database:
    def __init__(self, url, allow_local=False):
        self.pg=url.startswith(("postgresql://","postgres://"))
        self.url=url
        if not self.pg:
            if not allow_local or not url.startswith("sqlite:///"):
                raise RuntimeError("Configura PostgreSQL o habilita explícitamente SQLite local.")
            self.path=Path(url.removeprefix("sqlite:///")).expanduser().resolve()
            self.path.parent.mkdir(parents=True, exist_ok=True)
    @contextmanager
    def tx(self,write=False):
        if self.pg:
            import psycopg
            from psycopg.rows import dict_row
            conn=psycopg.connect(self.url,row_factory=dict_row,connect_timeout=10,sslmode="verify-full")
        else:
            conn=sqlite3.connect(self.path,timeout=15)
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
        try:
            if write and not self.pg: conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback(); raise
        finally:
            conn.close()
    def run(self,conn,sql,args=()):
        return conn.execute(sql.replace("?","%s") if self.pg else sql,args)
    def init(self):
        with self.tx(True) as c:
            if self.pg:
                self.run(c,"SELECT pg_advisory_xact_lock(719042822)")
            for sql in SCHEMA: self.run(c,sql)
    def read(self,sql,args=()):
        with self.tx() as c: return [dict(r) for r in self.run(c,sql,args).fetchall()]
    def catalog(self,user):
        role(user,*ROLES)
        rows=self.read("SELECT centro,almacen,sap,producto FROM catalog")
        return {(r["centro"],r["almacen"],r["sap"]):r for r in rows}
    def import_catalog(self,user,raw):
        role(user,"Administrador")
        from catalogo import parse_catalog
        data=parse_catalog(raw)
        with self.tx(True) as c:
            if self.pg:
                self.run(c,"SELECT pg_advisory_xact_lock(719042823)")
            self.run(c,"DELETE FROM catalog")
            for key,r in data.items():
                self.run(c,"INSERT INTO catalog VALUES (?,?,?,?)",(*key,r["producto"]))
            self.run(c,"INSERT INTO catalog_imports VALUES (?,?,?,?,?)",
                     (ident(),now(),user["email"],user["name"],len(data)))
        return len(data)
    def catalog_imports(self,user):
        role(user,"Administrador")
        return self.read("SELECT created_at,actor_name,row_count FROM catalog_imports ORDER BY created_at DESC")
    def admit_login_attempt(self,bucket,at,limit=8,window=300):
        # Persistente y atómico por cuenta: no se reinicia al abrir otra pestaña.
        # Los correos desconocidos comparten un contador; no se acumula PII arbitraria.
        with self.tx(True) as c:
            cur=self.run(c,"""INSERT INTO login_attempts(bucket,window_start,attempts)
                 VALUES (?, ?, 1)
                 ON CONFLICT(bucket) DO UPDATE SET
                   attempts=CASE WHEN login_attempts.window_start<=? THEN 1 ELSE login_attempts.attempts+1 END,
                   window_start=CASE WHEN login_attempts.window_start<=? THEN ? ELSE login_attempts.window_start END
                 WHERE login_attempts.window_start<=? OR login_attempts.attempts<?
                 """,(bucket,at,at-window,at-window,at,at-window,limit))
            return cur.rowcount==1
    def reset_login_attempts(self,bucket):
        with self.tx(True) as c:
            self.run(c,"DELETE FROM login_attempts WHERE bucket=?",(bucket,))
    def _event(self,c,rid,user,action,detail):
        self.run(c,"INSERT INTO events VALUES (?,?,?,?,?,?,?)",
                 (ident(),rid,now(),user["email"],user["name"],action,detail))
    def _request(self,c,rid):
        r=self.run(c,"SELECT * FROM requests WHERE id=?"+(" FOR UPDATE" if self.pg else ""), (rid,)).fetchone()
        if r is None: raise BusinessError("La solicitud no existe.")
        return dict(r)
    def create(self,user,draft_id,reason,detail,destination,needed_date,priority,notes,items):
        role(user,"Marketing","Administrador")
        if reason not in MOTIVOS or priority not in PRIORIDADES: raise BusinessError("Selecciona un objetivo y prioridad válidos.")
        detail=clean(detail,"campaña / actividad",300)
        destination=clean(destination,"destino / responsable",300)
        notes=clean(notes,"observaciones",1000,False)
        d=date_value(needed_date,"fecha requerida")
        if d<today(): raise BusinessError("La fecha requerida no puede estar en el pasado.")
        if not items: raise BusinessError("Agrega al menos un producto.")
        if len(items)>100: raise BusinessError("Máximo 100 partidas por solicitud.")
        validated={}
        for key,qty in items:
            key=tuple(key)
            if len(key)!=3 or any(not isinstance(v,str) for v in key): raise BusinessError("Partida inválida.")
            validated[key]=count(validated.get(key,0)+count(qty))
        if not isinstance(draft_id,str) or len(draft_id)!=32 or any(x not in "0123456789abcdef" for x in draft_id):
            raise BusinessError("Identificador de solicitud inválido.")
        folio=f"SOL-{today().year}-{draft_id[:12].upper()}"
        with self.tx(True) as c:
            cur=self.run(c,"INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
              (draft_id,folio,now(),user["email"],user["name"],reason,detail,destination,d.isoformat(),priority,notes,"Pendiente"))
            if cur.rowcount==0:
                existing=self._request(c,draft_id)
                if existing["requester"]!=user["email"]: raise BusinessError("Solicitud no disponible.")
                return existing["folio"]
            if self.pg:
                self.run(c,"SELECT pg_advisory_xact_lock_shared(719042823)")
            for key,qty in validated.items():
                p=self.run(c,"SELECT producto FROM catalog WHERE centro=? AND almacen=? AND sap=?",key).fetchone()
                if p is None: raise BusinessError("Un producto ya no pertenece al catálogo. Revisa el pedido.")
                self.run(c,"INSERT INTO lines VALUES (?,?,?,?,?,?,?,?)",
                         (ident(),draft_id,*key,p["producto"],qty,0))
            self._event(c,draft_id,user,"Solicitud registrada",f"{len(validated)} partidas; {sum(validated.values())} piezas")
        return folio
    def deliver(self,user,line_id,qty,lot,expiry,note,delivery_id):
        role(user,"Almacén","Administrador")
        qty=count(qty); lot=clean(lot,"lote",100); note=clean(note,"observaciones",500,False)
        expiry=date_value(expiry,"fecha de caducidad")
        if expiry<=today(): raise BusinessError("No se permite surtir producto vencido o que caduca hoy.")
        with self.tx(True) as c:
            line=self.run(c,"SELECT * FROM lines WHERE id=?",(line_id,)).fetchone()
            if line is None: raise BusinessError("La partida no existe.")
            if line["centro"]=="__MKT_SOLICITUD__" or line["centro"].startswith("__AUTO_PRODUCT__"):
                raise BusinessError("Esta partida requiere el módulo de surtido con el origen confirmado.")
            r=self._request(c,line["request_id"])
            existing=self.run(c,"SELECT line_id,actor FROM deliveries WHERE id=?",(delivery_id,)).fetchone()
            if existing:
                if existing["line_id"]!=line_id or existing["actor"]!=user["email"]: raise BusinessError("Operación no disponible.")
                return r["status"]
            if r["status"] not in ("Pendiente","Parcial"): raise BusinessError("La solicitud ya está cerrada.")
            cur=self.run(c,"UPDATE lines SET delivered=delivered+? WHERE id=? AND delivered+?<=qty",(qty,line_id,qty))
            if cur.rowcount!=1: raise BusinessError("La cantidad supera las piezas pendientes. Actualiza y revisa el saldo.")
            self.run(c,"INSERT INTO deliveries VALUES (?,?,?,?,?,?,?,?,?)",
                     (delivery_id,line_id,qty,lot,expiry.isoformat(),now(),user["email"],user["name"],note))
            rem=self.run(c,"SELECT SUM(qty-delivered) AS remaining FROM lines WHERE request_id=?",(r["id"],)).fetchone()["remaining"]
            status="Surtida" if rem==0 else "Parcial"
            self.run(c,"UPDATE requests SET status=? WHERE id=?",(status,r["id"]))
            self._event(c,r["id"],user,"Salida registrada",f"{line['sap']} / {line['almacen']}: {qty} pzas; lote {lot}; caducidad {expiry.isoformat()}; {status}")
            return status
    def cancel(self,user,rid,reason):
        role(user,"Marketing","Almacén","Administrador")
        reason=clean(reason,"motivo de cancelación",300)
        with self.tx(True) as c:
            r=self._request(c,rid)
            if user["role"]=="Marketing" and r["requester"]!=user["email"]: raise BusinessError("Solo puedes cancelar tus propias solicitudes.")
            if r["status"]!="Pendiente": raise BusinessError("Solo se cancelan solicitudes sin salidas registradas.")
            self.run(c,"UPDATE requests SET status='Cancelada' WHERE id=?",(rid,))
            self._event(c,rid,user,"Solicitud cancelada",reason)
    def requests(self,user):
        sql="""SELECT r.*, COALESCE(SUM(l.qty),0) AS requested, COALESCE(SUM(l.delivered),0) AS supplied
               FROM requests r LEFT JOIN lines l ON l.request_id=r.id"""
        args=()
        if user["role"]=="Marketing": sql+=" WHERE r.requester=?";args=(user["email"],)
        return self.read(sql+" GROUP BY r.id ORDER BY r.created_at DESC,r.folio DESC",args)
    def details(self,user,rid):
        where="r.id=?"; args=[rid]
        if user["role"]=="Marketing": where+=" AND r.requester=?";args.append(user["email"])
        return self.read("SELECT l.* FROM lines l JOIN requests r ON l.request_id=r.id WHERE "+where+" ORDER BY l.almacen,l.producto",args)
    def deliveries(self,user,rid=None):
        cond=[];args=[]
        if user["role"]=="Marketing": cond.append("r.requester=?");args.append(user["email"])
        if rid: cond.append("r.id=?");args.append(rid)
        return self.read("""SELECT r.folio,r.reason,r.detail,r.requester_name,l.centro,l.almacen,l.sap,l.producto,
                    d.qty,d.lot,d.expiry,d.created_at,d.actor_name,d.note
                    FROM deliveries d JOIN lines l ON l.id=d.line_id JOIN requests r ON r.id=l.request_id"""
                    +(" WHERE "+" AND ".join(cond) if cond else "")+" ORDER BY d.created_at DESC",args)
    def events(self,user,rid):
        clause="r.id=?";args=[rid]
        if user["role"]=="Marketing":clause+=" AND r.requester=?";args.append(user["email"])
        return self.read("SELECT e.created_at,e.actor_name,e.action,e.detail FROM events e JOIN requests r ON r.id=e.request_id WHERE "+clause+" ORDER BY e.created_at DESC,e.id DESC",args)
