import streamlit as st
import pandas as pd
from datetime import timedelta, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode, quote
import re
from db import (Database, BusinessError, MOTIVOS, PRIORIDADES, ESTADOS, TZ, today, ident, warehouse_label)
from auth import require_login, get_users
from catalogo import parse_catalog, conflicting_names
from reportes import local_time, excel_report

st.set_page_config(page_title="Gestión y Trazabilidad de Inventarios de Marketing", page_icon="📦", layout="wide")
class SetupError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code=code

def connection_from_secrets(config):
    """Fields take precedence over the legacy URL and are encoded only locally."""
    fields=("database_host","database_user","database_password")
    if any(k in config for k in fields):
        host=str(config.get("database_host","")).strip()
        user=str(config.get("database_user","")).strip()
        password=config.get("database_password","")
        dbname=str(config.get("database_name","postgres")).strip()
        cert=str(config.get("database_sslrootcert","")).strip()
        port=config.get("database_port",5432)
        if not re.fullmatch(r"[A-Za-z0-9.-]+",host) or not user or not isinstance(password,str) or not password or not dbname or not cert:
            raise SetupError("DB-CAMPOS")
        if type(port) is not int or not 1<=port<=65535:raise SetupError("DB-CAMPOS")
        query=urlencode({"sslmode":"verify-full","sslrootcert":cert})
        return f"postgresql://{quote(user,safe='')}:{quote(password,safe='')}@{host}:{port}/{quote(dbname,safe='')}?{query}"
    url=str(config.get("database_url","")).strip()
    if not url:raise SetupError("DB-CAMPOS")
    return url

class StageError(RuntimeError):
    def __init__(self,stage,original):
        super().__init__(stage)
        self.stage=stage
        self.original=original

def normalize_connection(connection_url):
    """Resolve relative CA path from app.py; never print credentials."""
    if not connection_url.startswith(("postgresql://","postgres://")):
        if connection_url.startswith("sqlite:///"):return connection_url
        raise SetupError("DB-URI")
    try:
        parts=urlsplit(connection_url)
        if not parts.hostname or not parts.username or not parts.password or parts.fragment:
            raise SetupError("DB-URI")
        query=parse_qsl(parts.query,keep_blank_values=True)
    except (ValueError,TypeError) as exc:
        raise SetupError("DB-URI") from None
    normalized=[]
    for key,value in query:
        if key=="sslrootcert" and value!="system":
            ca=Path(value)
            if not ca.is_absolute():
                ca=Path(__file__).resolve().parent/ca
            if not ca.is_file():
                raise SetupError("DB-CERT-ARCHIVO")
            try:
                if b"-----BEGIN CERTIFICATE-----" not in ca.read_bytes():
                    raise SetupError("DB-CERT-FORMATO")
            except OSError:
                raise SetupError("DB-CERT-ARCHIVO") from None
            value=str(ca)
        normalized.append((key,value))
    return urlunsplit((parts.scheme,parts.netloc,parts.path,urlencode(normalized),parts.fragment))

def database_error_code(exc):
    # Only fixed diagnostic codes, never actual exception details or connection URLs.
    if isinstance(exc,SetupError):
        return exc.code
    if isinstance(exc,ImportError):
        return "DB-DEPENDENCIA"
    state=str(getattr(exc,"sqlstate","") or "")
    msg=str(exc).casefold()
    if ("tenant or user not found" in msg or "tenant/user" in msg or "role" in msg and "does not exist" in msg):
        return "DB-USUARIO"
    if state.startswith("28") or any(x in msg for x in ("password authentication failed","authentication failed","invalid password","wrong password","sasl authentication","password is required","no password supplied","scram","escram","sasl","password authentication","authentication error","password verification","invalid credentials","invalid authentication")):
        return "DB-AUTENTICACION"
    if any(x in msg for x in ("root certificate file","could not read certificate","could not load certificate","certificate file")):
        return "DB-CERT-ARCHIVO"
    if any(x in msg for x in ("certificate verify failed","certificate verification failed","certificate validation","certificate chain","server certificate","ssl error","tls error","ssl connection","certificate verify","certificate","ssl syscall","ssl is required","tls handshake")):
        return "DB-SSL"
    if state in ("42501","3F000") or any(x in msg for x in ("permission denied","no schema has been selected","schema does not exist","not authorized")):
        return "DB-PERMISOS"
    if any(x in msg for x in ("invalid uri","invalid percent","invalid connection option","invalid dsn","invalid integer value",'missing "="',"invalid port","connection string","invalid connection string","invalid sslmode")):
        return "DB-URI"
    if state.startswith("08") or any(x in msg for x in ("timeout","timed out","connection refused","network is unreachable","could not translate host","name or service not known","could not connect to server","connection failed","failed to connect","failed:","server closed the connection","could not receive data","could not send data","connection reset","shutdown","connection terminated","pooler is unavailable","econnrefused","etimedout","enotfound")):
        return "DB-RED"
    if state.startswith("42"):
        return "DB-ESQUEMA"
    return "DB-OTRO"

def safe_reference(stage,exc):
    code=database_error_code(exc)
    kind=type(exc).__name__
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}",kind):kind="Error"
    state=str(getattr(exc,"sqlstate","") or "")
    state=state if re.fullmatch(r"[A-Z0-9]{5}",state) else "N/A"
    return f"{code} | Fase: {stage} | Tipo: {kind} | SQLSTATE: {state}"

try:
    config=st.secrets
    users=get_users(config)
except Exception:
    st.title("Gestión y Trazabilidad de Inventarios de Marketing")
    st.info("Acceso interno pendiente de configurar. Revisa los bloques de usuarios en Secrets.")
    st.stop()
try:
    url=connection_from_secrets(config)
    allow_local=config.get("allow_local_db",False) is True
    expected_schema=str(config.get("database_schema","")).strip()
except Exception as exc:
    st.error("Falta configurar la conexión PostgreSQL.")
    st.caption("Referencia de diagnóstico: "+safe_reference("CONFIGURACIÓN",exc))
    st.stop()

@st.cache_resource(show_spinner=False)
def open_database(connection_url,local_allowed,expected_schema):
    try:
        database=Database(normalize_connection(connection_url),local_allowed)
    except Exception as exc:
        raise StageError("CONFIGURACIÓN",exc) from None
    if database.pg:
        try:
            with database.tx() as connection:
                current=database.run(connection,"SELECT current_schema() AS schema_name").fetchone()
                if expected_schema and current["schema_name"]!=expected_schema:
                    raise SetupError("DB-ESQUEMA-PRIVADO")
        except Exception as exc:
            raise StageError("CONEXIÓN",exc) from None
    try:
        database.init()
    except Exception as exc:
        raise StageError("CREACIÓN DE TABLAS",exc) from None
    return database
try:
    db=open_database(url,allow_local,expected_schema)
except Exception as exc:
    stage=exc.stage if isinstance(exc,StageError) else "INICIO"
    original=exc.original if isinstance(exc,StageError) else exc
    reference=safe_reference(stage,original)
    print("[BIOFARMA-DB] "+reference,flush=True)
    st.error("No se pudo abrir la base de datos. Revisa la conexión y configuración.")
    st.caption("Referencia de diagnóstico: "+reference)
    st.stop()
user=require_login(st,users,db)
try:
    CATALOG=db.catalog(user)
except Exception:
    st.error("No se pudo consultar el catálogo. Contacta al administrador.")
    st.stop()
st.markdown("""<style>
.stApp {background:#F5F8FA}
[data-testid="stSidebar"] {background:#EDF3F6}
[data-testid="stMetric"] {background:white;border:1px solid #DBE5E9;border-radius:14px;padding:15px 18px}
[data-testid="stVerticalBlockBorderWrapper"] {border-radius:14px;background:white}
h1,h2,h3 {color:#163D52;}
</style>""",unsafe_allow_html=True)
st.sidebar.title("Gestión y Trazabilidad de Inventarios de Marketing")
st.sidebar.caption("GESTIÓN Y TRAZABILIDAD")
st.sidebar.write("**"+user["name"]+"**")
st.sidebar.caption(user["role"])
sections=["Resumen"]
if user["role"] in ("Marketing","Administrador"): sections.append("Nueva solicitud")
if user["role"] in ("Almacén","Administrador"): sections.append("Surtir pedidos")
sections.extend(["Historial y reportes","Catálogo SAP","Almacenes de Marketing","Próximos a caducar"])
if user["role"]=="Administrador":sections.append("Cargar catálogo")
section=st.sidebar.radio("Sección",sections)
if st.sidebar.button("Cerrar sesión",use_container_width=True):
    for k in list(st.session_state): del st.session_state[k]
    st.rerun()
if not db.pg: st.sidebar.warning("SQLite local: no usar en Streamlit Cloud para registros reales.")
st.sidebar.caption("Horario: Ciudad de México")
if "flash" in st.session_state: st.success(st.session_state.pop("flash"))
STATUS_COLORS={"Pendiente":"🟡","Parcial":"🔵","Surtida":"🟢","Cancelada":"⚪"}
warehouse_options=sorted({k[:2] for k in CATALOG})
name_conflicts=conflicting_names(CATALOG)
def req_label(r):
    return f"{r['folio']} · {r['requester_name']} · {r['detail']} · {r['status']}"
def show_table(rows,columns=None):
    if rows:
        frame=pd.DataFrame(rows)
        if columns: frame=frame[list(columns)].rename(columns=columns)
        st.dataframe(frame,hide_index=True,use_container_width=True)
    else: st.info("No hay registros para mostrar.")
def request_table(rows):
    show_table([{**r,"created_at":local_time(r["created_at"]),"pending":0 if r["status"]=="Cancelada" else r["requested"]-r["supplied"]} for r in rows],
    {"folio":"Folio","created_at":"Registro","requester_name":"Solicitante","reason":"Objetivo","detail":"Actividad","needed_date":"Requerida","priority":"Prioridad","status":"Estado","requested":"Solicitadas","supplied":"Surtidas","pending":"Pendientes"})
def line_table(rows,cancelled=False):
    show_table([{**r,"pending":0 if cancelled else r["qty"]-r["delivered"]} for r in rows],
      {"centro":"Centro","almacen":"Almacén","sap":"SAP","producto":"Producto","qty":"Solicitadas","delivered":"Surtidas","pending":"Pendientes"})
def detail_view(r):
    st.subheader(r["folio"])
    st.write(f"{STATUS_COLORS[r['status']]} **{r['status']}**")
    a,b,c=st.columns(3)
    a.metric("Solicitadas",r["requested"]);b.metric("Surtidas",r["supplied"]);c.metric("Pendientes",0 if r["status"]=="Cancelada" else r["requested"]-r["supplied"])
    st.write("**Solicitante:**",r["requester_name"]," · **Objetivo:**",r["reason"])
    st.write("**Actividad:**",r["detail"]," · **Destino:**",r["destination"])
    st.write("**Fecha requerida:**",r["needed_date"]," · **Prioridad:**",r["priority"])
    if r["notes"]:st.write("**Observaciones:**",r["notes"])
    lines=db.details(user,r["id"]);line_table(lines,r["status"]=="Cancelada")
    with st.expander("Salidas registradas",expanded=True):
        show_table([{**d,"created_at":local_time(d["created_at"])} for d in db.deliveries(user,r["id"])],
          {"sap":"SAP","producto":"Producto","almacen":"Almacén","qty":"Piezas","lot":"Lote","expiry":"Caducidad","created_at":"Fecha salida","actor_name":"Surtió","note":"Observaciones"})
    with st.expander("Bitácora"):
        show_table([{**e,"created_at":local_time(e["created_at"])} for e in db.events(user,r["id"])],
           {"created_at":"Fecha","actor_name":"Usuario","action":"Acción","detail":"Detalle"})
    if r["status"]=="Pendiente":
        with st.expander("Cancelar solicitud"):
            with st.form("cancel_"+r["id"]):
                reason=st.text_input("Motivo de la cancelación",max_chars=300)
                if st.form_submit_button("Confirmar cancelación"):
                    try: db.cancel(user,r["id"],reason)
                    except BusinessError as e: st.error(str(e))
                    except Exception: st.error("No se pudo cancelar. Consulta el historial antes de reintentar.")
                    else:
                        st.session_state["flash"]="Solicitud cancelada. El folio permanece en el historial."
                        st.rerun()
    return lines

if section=="Resumen":
    st.title("Control de solicitudes")
    st.caption("Seguimiento desde la solicitud de Marketing hasta la salida de Almacén.")
    rows=db.requests(user)
    cols=st.columns(4)
    for col,status in zip(cols,ESTADOS):
        col.metric(f"{STATUS_COLORS[status]} {status}",sum(r["status"]==status for r in rows))
    pending=[r for r in rows if r["status"] in ("Pendiente","Parcial")]
    a,b=st.columns(2)
    a.metric("Piezas por surtir",sum(r["requested"]-r["supplied"] for r in pending))
    b.metric("Solicitudes abiertas vencidas",sum(r["needed_date"]<today().isoformat() for r in pending))
    st.subheader("Pedidos recientes")
    request_table(rows[:25])

elif section=="Nueva solicitud":
    st.title("Nueva solicitud de producto")
    st.caption("Selecciona el almacén y los productos. El código SAP y el nombre se asignan desde el catálogo.")
    if not CATALOG:
        st.warning("El catálogo todavía no está cargado. Pide al administrador importarlo.")
        st.stop()
    ss=st.session_state
    if "draft_id" not in ss: ss["draft_id"]=ident()
    if "draft_items" not in ss: ss["draft_items"]={}
    draft=ss["draft_id"]
    obsolete=set(ss["draft_items"])-set(CATALOG)
    if obsolete:
        for k in obsolete:del ss["draft_items"][k]
        st.warning("Se actualizaron los productos disponibles; se retiraron partidas que ya no pertenecen al catálogo. Revisa antes de registrar.")
    with st.container(border=True):
        st.subheader("1. Productos solicitados")
        st.caption("Agrega todas las partidas antes de completar los datos de la solicitud.")
        col1,col2,col3=st.columns([1,3,1])
        wh=col1.selectbox("Almacén de origen",warehouse_options,format_func=lambda x:warehouse_label(*x))
        available=sorted([k for k in CATALOG if k[:2]==wh],key=lambda k:CATALOG[k]["producto"])
        p=col2.selectbox("Código SAP / producto",available,format_func=lambda k:f"{k[2]} · {CATALOG[k]['producto']}",key="prod_"+str(wh),index=None,placeholder="Buscar por código o nombre")
        if p is not None and p[2] in name_conflicts:
            st.warning("Este SAP tiene nombres distintos según almacén. Confirma que seleccionaste la presentación correcta.")
        qty=col3.number_input("Piezas",min_value=1,max_value=1000000,step=1,value=1,key="piece_"+draft)
        if st.button("Agregar al pedido",type="secondary"):
            if p is None: st.warning("Selecciona un producto.")
            elif ss["draft_items"].get(p,0)+qty>1000000:st.warning("La cantidad supera el máximo.")
            else: ss["draft_items"][p]=ss["draft_items"].get(p,0)+qty
        items=ss["draft_items"]
        if items:
            show_table([{"Centro":k[0],"Almacén":k[1],"SAP":k[2],"Producto":CATALOG[k]["producto"],"Piezas":n} for k,n in items.items()])
            remove=st.selectbox("Quitar una partida",list(items),format_func=lambda k:f"{k[1]} · {k[2]} · {CATALOG[k]['producto']}",index=None)
            if st.button("Quitar seleccionado",disabled=remove is None):
                del items[remove]; st.rerun()
            st.caption(f"{len(items)} partidas · {sum(items.values()):,} piezas")
        else:st.info("Agrega uno o más productos al pedido.")
    with st.container(border=True):
        st.subheader("2. Datos de la solicitud")
        with st.form("new_"+draft):
            a,b=st.columns(2)
            reason=a.selectbox("Objetivo",MOTIVOS,index=None,placeholder="Selecciona un objetivo")
            detail=b.text_input("Campaña, actividad o justificación *",max_chars=300)
            dest=a.text_input("Destinatario, área o lugar de entrega *",max_chars=300)
            needed=b.date_input("Fecha requerida *",value=today(),min_value=today(),max_value=today()+timedelta(days=730),format="DD/MM/YYYY")
            priority=a.selectbox("Prioridad",PRIORIDADES)
            notes=st.text_area("Observaciones (opcional)",max_chars=1000)
            ok=st.form_submit_button("Registrar solicitud",type="primary")
        if ok:
            try:
                folio=db.create(user,draft,reason,detail,dest,needed,priority,notes,list(items.items()))
            except BusinessError as e:st.error(str(e))
            except Exception:st.error("No se pudo confirmar el registro. Reintenta sin cambiar el pedido o revisa el historial.")
            else:
                ss["flash"]=f"Solicitud registrada: {folio}. Almacén ya puede consultarla."
                ss.pop("draft_id",None);ss.pop("draft_items",None);st.rerun()

elif section=="Surtir pedidos":
    st.title("Surtido de pedidos")
    st.caption("Cada salida se registra por producto y lote. Si un producto tiene varios lotes, registra cada uno por separado.")
    all_rows=[r for r in db.requests(user) if r["status"] in ("Pendiente","Parcial")]
    historical_wh=sorted({(l["centro"],l["almacen"]) for r in all_rows for l in db.details(user,r["id"]) if l["delivered"]<l["qty"]})
    wh=st.selectbox("Filtrar almacén", [None]+historical_wh,format_func=lambda w:"Todos" if w is None else warehouse_label(*w))
    if wh:
        all_rows=[r for r in all_rows if any((l["centro"],l["almacen"])==wh and l["delivered"]<l["qty"] for l in db.details(user,r["id"]))]
    if not all_rows: st.info("No hay pedidos pendientes para este filtro.")
    else:
        selected=st.selectbox("Solicitud pendiente",all_rows,format_func=req_label,index=None,placeholder="Selecciona un folio")
        if selected:
            lines=detail_view(selected)
            lines=[l for l in lines if l["delivered"]<l["qty"] and (wh is None or (l["centro"],l["almacen"])==wh)]
            if lines:
                st.subheader("Registrar salida")
                line=st.selectbox("Partida a surtir",lines,format_func=lambda l:f"{l['almacen']} · {l['sap']} · {l['producto']} ({l['qty']-l['delivered']} pendientes)",index=None)
                if line:
                    pending=line["qty"]-line["delivered"]
                    key="dispatch_"+line["id"]
                    if key not in st.session_state:st.session_state[key]=ident()
                    with st.form("form_"+st.session_state[key]):
                        a,b,c=st.columns(3)
                        qty=a.number_input("Piezas a surtir",min_value=1,max_value=int(pending),value=int(pending),step=1)
                        lot=b.text_input("Lote *",max_chars=100)
                        expiry=c.date_input("Caducidad *",value=None,min_value=today()+timedelta(days=1),max_value=today()+timedelta(days=365*30),format="DD/MM/YYYY")
                        note=st.text_input("Observaciones (opcional)",max_chars=500)
                        ok=st.form_submit_button("Confirmar salida",type="primary")
                    if ok:
                        try: status=db.deliver(user,line["id"],qty,lot,expiry,note,st.session_state[key])
                        except BusinessError as e:st.error(str(e))
                        except Exception:st.error("No se pudo confirmar la salida. Consulta la bitácora antes de reintentar.")
                        else:
                            st.session_state.pop(key,None)
                            st.session_state["flash"]=f"Salida de {qty} piezas registrada. Estado: {status}."
                            st.rerun()

elif section=="Historial y reportes":
    st.title("Historial y reportes")
    st.caption("Consulta folios, cantidades, salidas por lote y registro de responsables.")
    rows=db.requests(user)
    a,b,c=st.columns([1,1,2])
    start=a.date_input("Desde",value=today()-timedelta(days=90),format="DD/MM/YYYY")
    end=b.date_input("Hasta",value=today(),format="DD/MM/YYYY")
    statuses=c.multiselect("Estados",ESTADOS,default=list(ESTADOS))
    search=st.text_input("Buscar folio, solicitante o actividad")
    if start>end:st.warning("La fecha inicial no puede ser posterior a la final.");st.stop()
    rows=[r for r in rows if start<=datetime.fromisoformat(r["created_at"]).astimezone(TZ).date()<=end and r["status"] in statuses and (not search or search.casefold() in " ".join([r["folio"],r["requester_name"],r["detail"],r["reason"]]).casefold())]
    request_table(rows)
    timestamp=datetime.now(TZ).strftime("%Y-%m-%d_%H%M")
    if rows:
        st.download_button("Descargar informe Excel",data=excel_report(db,user,rows),file_name=f"solicitudes_biofarma_{timestamp}.xlsx",mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        chosen=st.selectbox("Ver detalle de un folio",rows,format_func=req_label,index=None)
        if chosen:detail_view(chosen)
    st.caption("El filtro de fechas corresponde al registro de la solicitud. El Excel incluye todas las salidas de los folios seleccionados.")
elif section in ("Almacenes de Marketing","Próximos a caducar"):
    try:
        from stock import Stock
        from inventario_marketing import marketing_view, expiry_view
        stock=Stock(db,config.get("marketing_warehouses",[]))
        stock.init()
        if section=="Almacenes de Marketing":
            marketing_view(stock,user,CATALOG)
        else:
            expiry_view(stock,user,CATALOG)
    except BusinessError as e:
        st.error(str(e))
    except Exception as e:
        st.error("No se pudo abrir este módulo. Contacta al administrador.")
        st.caption("Referencia de diagnóstico: "+safe_reference("INVENTARIO",e))
elif section=="Cargar catálogo":
    st.title("Cargar catálogo privado")
    st.caption("El catálogo se guarda en la base de datos. No se publica en GitHub.")
    st.warning("La carga sustituye el catálogo disponible para nuevas solicitudes. Las solicitudes y salidas ya registradas conservan sus datos.")
    st.metric("Partidas activas",len(CATALOG))
    file=st.file_uploader("Selecciona el CSV del catálogo",type=["csv"])
    if file is not None:
        try:
            data=parse_catalog(file.getvalue())
        except ValueError as e:
            st.error(str(e))
        else:
            st.success(f"Archivo válido: {len(data)} combinaciones; {len({k[2] for k in data})} códigos SAP.")
            differences=conflicting_names(data)
            if differences:
                st.warning("Hay códigos con distintas descripciones según almacén; valida con Almacén: "+", ".join(sorted(differences)))
            show_table(list(data.values())[:20],{"centro":"Centro","almacen":"Almacén","sap":"SAP","producto":"Producto"})
            confirm=st.checkbox("Confirmo que el archivo está validado y deseo sustituir el catálogo.")
            if st.button("Guardar catálogo privado",type="primary",disabled=not confirm):
                try:
                    n=db.import_catalog(user,file.getvalue())
                except Exception:
                    st.error("No se pudo guardar el catálogo. Consulta con el administrador.")
                else:
                    st.session_state["flash"]=f"Catálogo guardado: {n} combinaciones."
                    st.rerun()
    st.subheader("Historial de cargas")
    show_table([{**r,"created_at":local_time(r["created_at"])} for r in db.catalog_imports(user)],
        {"created_at":"Fecha","actor_name":"Responsable","row_count":"Partidas"})
else:
    st.title("Catálogo de productos SAP")
    st.caption("Catálogo privado de productos. Consulta los lotes registrados en Próximos a caducar y Almacenes de Marketing.")
    if name_conflicts:
        st.info("Códigos con nombres distintos según almacén: "+", ".join(sorted(name_conflicts))+". Valida la presentación con Almacén.")
    wh=st.selectbox("Almacén",[None]+warehouse_options,format_func=lambda w:"Todos" if w is None else warehouse_label(*w))
    q=st.text_input("Buscar SAP o producto")
    rows=[v for k,v in CATALOG.items() if (wh is None or k[:2]==wh) and (not q or q.casefold() in (k[2]+" "+v["producto"]).casefold())]
    st.metric("Productos por almacén",len(rows))
    show_table(rows,{"centro":"Centro","almacen":"Almacén","sap":"SAP","producto":"Producto"})
