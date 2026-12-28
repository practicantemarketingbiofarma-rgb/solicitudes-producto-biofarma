import streamlit as st
import pandas as pd
from datetime import timedelta, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode, quote
import re
import hashlib
from db import (Database, BusinessError, MOTIVOS, PRIORIDADES, ESTADOS, TZ, today, ident, warehouse_label)
from auth import require_login, get_users
from catalogo import parse_catalog, conflicting_names
from reportes import local_time, excel_report
from stock import Stock
from solicitudes_unificadas import UnifiedRequests, PRODUCTS, MARKETING, AREA_NAMES, warehouse_name
from inventario_marketing import marketing_view, expiry_view, lot_label, inventory_summary
from inventory_operations import InventoryOperations
from inventarios_ui import inventory_view, movement_view
from user_directory import UserDirectory
from usuarios_ui import users_view, password_view
from gestion_proveedores import Procurement
from gestion_interna import render_management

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
try:
    directory=UserDirectory(db,users)
    directory.init()
    users=directory.login_users()
except Exception as e:
    st.error("No se pudo habilitar el directorio de usuarios. Contacta al administrador.")
    st.caption("Referencia de diagnóstico: "+safe_reference("USUARIOS",e))
    st.stop()
user=require_login(st,users,db)
if users[user["email"]].get("must_change"):
    password_view(directory,user,required=True)
    st.stop()
try:
    CATALOG=db.catalog(user)
except Exception:
    st.error("No se pudo consultar el catálogo. Contacta al administrador.")
    st.stop()
try:
    stock=Stock(db,config.get("marketing_warehouses",[]))
    workflow=UnifiedRequests(db,stock)
    workflow.init()
    inventory_ops=InventoryOperations(stock)
    inventory_ops.init()
except Exception as e:
    st.error("No se pudo habilitar el control de almacenes. Contacta al administrador.")
    st.caption("Referencia de diagnóstico: "+safe_reference("INVENTARIO",e))
    st.stop()
st.markdown("""<style>
.stApp {background:#F5F8FA}
[data-testid="stSidebar"] {background:#EDF3F6}
[data-testid="stMetric"] {background:white;border:1px solid #DBE5E9;border-radius:14px;padding:15px 18px}
[data-testid="stVerticalBlockBorderWrapper"] {border-radius:14px;background:white}
h1,h2,h3 {color:#163D52;}
</style>""",unsafe_allow_html=True)
if user["role"] in ("Marketing","Administrador"):
    system=st.sidebar.radio("Sistema",["Inventarios","Gestión interna de Marketing"],key="main_system_v9")
    if system=="Gestión interna de Marketing":
        try:
            procurement=Procurement(stock)
            procurement.init()
            render_management(procurement,user,users,config)
        except BusinessError as e:
            st.error(str(e))
        except Exception as e:
            st.error("No se pudo abrir Gestión interna. Contacta al administrador.")
            st.caption("Referencia de diagnóstico: "+safe_reference("GESTIÓN INTERNA",e))
        st.stop()
st.sidebar.title("Gestión y Trazabilidad de Inventarios de Marketing")
st.sidebar.caption("GESTIÓN Y TRAZABILIDAD")
st.sidebar.write("**"+user["name"]+"**")
st.sidebar.caption(user["role"])
sections=["Resumen"]
if user["role"] in ("Marketing","Administrador"): sections.append("Nueva solicitud")
if user["role"] in ("Almacén","Administrador"): sections.append("Surtir pedidos")
sections.extend(["Historial y reportes","Inventarios y movimientos","Almacén de productos","Almacén de Marketing"])
if user["role"]=="Administrador":sections.append("Usuarios")
sections.append("Mi cuenta")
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
      {"area_label":"Almacén general","almacen":"Subalmacén","center_label":"Centro","actual_sap":"SAP","internal_code":"Código promocional","producto":"Artículo","qty":"Solicitadas","delivered":"Surtidas","pending":"Pendientes"})
def detail_view(r,area_filter=None):
    st.subheader(r["folio"])
    st.write(f"{STATUS_COLORS[r['status']]} **{r['status']}**")
    if area_filter:st.caption("Totales del folio completo · partidas del almacén seleccionado")
    a,b,c=st.columns(3)
    a.metric("Solicitadas",r["requested"]);b.metric("Surtidas",r["supplied"]);c.metric("Pendientes",0 if r["status"]=="Cancelada" else r["requested"]-r["supplied"])
    st.write("**Solicitante:**",r["requester_name"]," · **Objetivo:**",r["reason"])
    st.write("**Actividad:**",r["detail"]," · **Destino:**",r["destination"])
    st.write("**Fecha requerida:**",r["needed_date"]," · **Prioridad:**",r["priority"])
    if r["notes"]:st.write("**Observaciones:**",r["notes"])
    lines=[l for l in workflow.details(user,r["id"]) if not area_filter or l["area"]==area_filter];line_table(lines,r["status"]=="Cancelada")
    with st.expander("Salidas registradas",expanded=True):
        show_table([{**d,"created_at":local_time(d["created_at"])} for d in workflow.deliveries(user,r["id"]) if not area_filter or d["area"]==area_filter],
          {"area_label":"Almacén general","almacen":"Subalmacén","actual_sap":"SAP","internal_code":"Código promocional","producto":"Artículo","qty":"Piezas","lot":"Lote","expiry":"Caducidad","created_at":"Fecha salida","actor_name":"Surtió","note":"Observaciones"})
    with st.expander("Bitácora"):
        show_table([{**e,"created_at":local_time(e["created_at"])} for e in workflow.events(user,r["id"])],
           {"created_at":"Fecha","actor_name":"Usuario","action":"Acción","detail":"Detalle"})
    if r["status"]=="Pendiente":
        with st.expander("Cancelar solicitud"):
            with st.form("cancel_"+r["id"]):
                reason=st.text_input("Motivo de la cancelación",max_chars=300)
                if st.form_submit_button("Confirmar cancelación"):
                    try: workflow.cancel(user,r["id"],reason)
                    except BusinessError as e: st.error(str(e))
                    except Exception: st.error("No se pudo cancelar. Consulta el historial antes de reintentar.")
                    else:
                        st.session_state["flash"]="Solicitud cancelada. El folio permanece en el historial."
                        st.rerun()
    return lines

if section=="Resumen":
    st.title("Resumen")
    view=st.radio("Vista",["Solicitudes y pedidos recientes","Existencias por almacén"],horizontal=True,key="summary_view_v7")
    if view=="Existencias por almacén":
        inventory_summary(stock,user,CATALOG)
    else:
        st.subheader("Control de solicitudes")
        st.caption("Seguimiento desde la solicitud de Marketing hasta la salida de Almacén.")
        rows=workflow.requests(user)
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
    st.title("Nueva solicitud")
    st.caption("Agrega productos y promocionales de ambos almacenes generales en un solo folio.")
    ss=st.session_state
    if "draft_id_v7" not in ss:ss["draft_id_v7"]=ident()
    if "draft_items_v7" not in ss:
        ss["draft_items_v7"]={}
        # Old unsent carts are not automatically resubmitted: avoid duplicate or changed origins.
        previous=ss.get("draft_items_v5",ss.get("draft_items",{}))
        if previous:
            st.warning("La selección anterior del borrador debe volver a capturarse con el nuevo selector. Los folios registrados se conservan.")
        ss.pop("draft_items_v5",None);ss.pop("draft_id_v5",None)
        ss.pop("draft_items",None);ss.pop("draft_id",None)
    draft=ss["draft_id_v7"]
    items=ss["draft_items_v7"]
    try:
        all_options=workflow.request_options(user,CATALOG)
        registry={str(r["number"]):r for r in stock.registry(user)}
    except Exception:
        st.error("No se pudo consultar el catálogo y los saldos de Marketing. Revisa la conexión.")
        st.stop()
    def meta(key):
        r=all_options.get(key)
        if r:return r
        if key[0]==MARKETING and key[1] in registry:
            item=registry[key[1]]
            promo=Stock.internal_number(item["promo_number"]) if item["promo_number"] is not None else ""
            return {"name":item["name"],"code":promo or item["sap"] or "SAP pendiente","sap":item["sap"] if not promo else "",
                    "promo_code":promo,"available":0}
        return {"name":key[2] or "Artículo no disponible","code":key[1],"sap":key[1] if key[0]==PRODUCTS else "",
                "promo_code":"","available":0 if key[0]==MARKETING else None}
    def option_label(key):
        r=meta(key)
        label=f"{r['code']} · {r['name']}"
        if key[0]==MARKETING:label+=f" · {r['available'] or 0:,} pzas"
        return label
    with st.container(border=True):
        st.subheader("1. Artículos solicitados")
        area=st.radio("Almacén general",[PRODUCTS,MARKETING],format_func=lambda x:AREA_NAMES[x],horizontal=True,key="new_area_v7")
        available=sorted([k for k in all_options if k[0]==area],
            key=lambda k:(all_options[k]["name"].casefold(),all_options[k]["code"]))
        if area==MARKETING:
            st.caption("Saldo utilizable total de las ubicaciones de Marketing. La solicitud no reserva piezas; se valida el saldo al surtir.")
        else:
            st.caption("El subalmacén se identifica a partir del SAP y la descripción del producto. Almacén confirma el origen si existe en varias ubicaciones.")
        if not available:
            st.info("No hay artículos disponibles para solicitar en este almacén general.")
        else:
            selected=st.multiselect("Selecciona artículos",available,format_func=option_label,
                placeholder="Buscar por nombre o código",max_selections=100,key="new_articles_v7_"+area)
            quantities={}
            for k in selected:
                x,y=st.columns([3,1])
                x.text(option_label(k))
                quantities[k]=y.number_input("Piezas",min_value=1,max_value=1000000,value=1,step=1,
                    key="new_qty_v7_"+draft+hashlib.sha256(repr(k).encode()).hexdigest())
            if st.button("Agregar selección al pedido",type="secondary",disabled=not selected):
                proposed=dict(items)
                for k,n in quantities.items():proposed[k]=proposed.get(k,0)+n
                if len(proposed)>100 or any(n>1000000 for n in proposed.values()):
                    st.warning("Máximo 100 partidas y 1,000,000 piezas por partida.")
                elif any(k[0]==MARKETING and n>all_options.get(k,{}).get("available",0) for k,n in proposed.items()):
                    st.warning("La cantidad supera la existencia registrada de un artículo de Marketing. Ajusta las piezas.")
                else:
                    items.clear();items.update(proposed)
                    st.success("Artículos agregados al pedido.")
        if items:
            rows=[]
            for k,n in items.items():
                r=meta(k)
                rows.append({"Almacén general":AREA_NAMES[k[0]],"SAP":r["sap"],"Código promocional":r.get("promo_code",""),
                    "Artículo":r["name"],"Piezas":n,"Saldo registrado":str(r["available"]) if k[0]==MARKETING else "Consultar existencias"})
            show_table(rows)
            invalid=[k for k,n in items.items() if k not in all_options or (k[0]==MARKETING and n>all_options[k]["available"])]
            if invalid:st.warning("Hay partidas que ya no están disponibles o cuyo saldo cambió. Retíralas y vuelve a seleccionarlas antes de registrar.")
            remove=st.selectbox("Quitar una partida",list(items),format_func=lambda k:f"{AREA_NAMES[k[0]]} · {option_label(k)}",index=None,key="remove_v7")
            if st.button("Quitar seleccionado",disabled=remove is None):
                del items[remove];st.rerun()
            if st.button("Vaciar borrador",key="clear_order_v7"):
                items.clear();ss["draft_id_v7"]=ident();st.rerun()
            st.caption(f"{len(items)} partidas · {sum(items.values()):,} piezas")
        else:st.info("Agrega uno o más artículos al pedido.")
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
                folio=workflow.create_auto(user,draft,reason,detail,dest,needed,priority,notes,list(items.items()))
            except BusinessError as e:st.error(str(e))
            except Exception:st.error("No se pudo confirmar el registro. Reintenta sin cambiar el pedido o revisa el historial.")
            else:
                ss["flash"]=f"Solicitud registrada: {folio}. Almacén ya puede consultarla."
                ss.pop("draft_id_v7",None);ss.pop("draft_items_v7",None);st.rerun()

elif section=="Surtir pedidos":
    st.title("Surtido de pedidos")
    st.caption("Cada salida queda vinculada al folio, artículo, lote y almacén real.")
    area=st.radio("Almacén responsable",[PRODUCTS,MARKETING],format_func=lambda k:AREA_NAMES[k],horizontal=True,key="dispatch_area_v7")
    st.subheader(AREA_NAMES[area])
    all_rows=[r for r in workflow.requests(user) if r["status"] in ("Pendiente","Parcial")]
    pending_by_order={r["id"]:[l for l in workflow.details(user,r["id"]) if l["delivered"]<l["qty"] and l["area"]==area] for r in all_rows}
    all_rows=[r for r in all_rows if pending_by_order[r["id"]]]
    a,b=st.columns(2)
    a.metric("Folios pendientes",len(all_rows))
    b.metric("Piezas pendientes",sum(l["qty"]-l["delivered"] for lines in pending_by_order.values() for l in lines))
    if not all_rows:st.info("No hay pedidos pendientes en este almacén.")
    else:
        by_id={r["id"]:r for r in all_rows}
        rid=st.selectbox("Solicitud pendiente",list(by_id),format_func=lambda k:req_label(by_id[k]),index=None,placeholder="Selecciona un folio",key="dispatch_request_v7_"+area)
        if rid:
            selected=by_id[rid]
            lines=[l for l in detail_view(selected,area) if l["delivered"]<l["qty"]]
            if lines:
                st.subheader("Registrar salida")
                line=st.selectbox("Partida a surtir",lines,format_func=lambda l:f"{l['article_code']} · {l['producto']} ({l['qty']-l['delivered']} pendientes)",index=None)
                if line:
                    pending=line["qty"]-line["delivered"]
                    if line["area"]==MARKETING:
                        lots=workflow.eligible_lots(user,line)
                        if not lots:
                            st.warning("Ya no hay lotes utilizables con saldo en las ubicaciones habilitadas. La partida queda pendiente.")
                            st.stop()
                        options={r["id"]:r for r in lots}
                        chosen=st.selectbox("Lote registrado en Marketing",list(options),format_func=lambda k:f"{options[k]['warehouse']} · {lot_label(options[k])}",index=0 if len(options)==1 else None,key="dispatch_lot_v7_"+line["id"])
                        if chosen is None:st.stop()
                        lot=options[chosen]
                        st.caption(f"Subalmacén: {lot['warehouse']} · Lote: {lot['lot'] or 'No aplica'} · Caducidad: {lot['expiry'] or 'No aplica'} · saldo: {lot['quantity']:,} piezas")
                        st.info("Confirma la entrega física y la liberación de los productos con caducidad. Al guardar se descontará el saldo de este lote.")
                        key="dispatch_v5_"+line["id"]+"_"+chosen
                        if key not in st.session_state:st.session_state[key]=ident()
                        with st.form("form_"+st.session_state[key]):
                            qty=st.number_input("Piezas a surtir",min_value=1,max_value=min(int(pending),lot["quantity"]),value=min(int(pending),lot["quantity"]),step=1)
                            note=st.text_input("Observaciones (opcional)",max_chars=500)
                            confirm=st.checkbox("Confirmo entrega física y autorizaciones correspondientes.")
                            ok=st.form_submit_button("Confirmar salida",type="primary")
                        if ok:
                            if not confirm:st.warning("Confirma la entrega física.")
                            else:
                                try:status=workflow.deliver_marketing(user,line["id"],chosen,qty,note,st.session_state[key])
                                except BusinessError as e:st.error(str(e))
                                except Exception:st.error("No se pudo confirmar la salida. Consulta la bitácora antes de reintentar.")
                                else:
                                    st.session_state.pop(key,None)
                                    st.session_state["flash"]=f"Salida de {qty} piezas descontada de Marketing. Estado: {status}."
                                    st.rerun()
                    else:
                        origins=workflow.product_origins(user,line)
                        if not origins:
                            st.warning("El producto ya no tiene una ubicación válida para este folio. Revisa el catálogo antes de surtir.")
                            st.stop()
                        if len(origins)==1:
                            origin=origins[0]
                            st.info("Subalmacén asignado automáticamente: "+warehouse_name(PRODUCTS,*origin))
                        else:
                            st.caption("Este producto pertenece a varias ubicaciones. Confirma el origen físico de esta salida.")
                            origin=st.selectbox("Subalmacén de surtido",origins,format_func=lambda k:warehouse_name(PRODUCTS,*k),index=None,key="dispatch_origin_"+line["id"])
                            if origin is None:st.stop()
                        key="dispatch_v7_"+line["id"]+"_"+hashlib.sha256(repr(origin).encode()).hexdigest()
                        if key not in st.session_state:st.session_state[key]=ident()
                        with st.form("form_"+st.session_state[key]):
                            a,b,c=st.columns(3)
                            qty=a.number_input("Piezas a surtir",min_value=1,max_value=int(pending),value=int(pending),step=1)
                            lot=b.text_input("Lote *",max_chars=100)
                            expiry=c.date_input("Caducidad *",value=None,min_value=today()+timedelta(days=1),max_value=today()+timedelta(days=365*30),format="DD/MM/YYYY")
                            note=st.text_input("Observaciones (opcional)",max_chars=500)
                            ok=st.form_submit_button("Confirmar salida",type="primary")
                        if ok:
                            try:status=workflow.deliver_product(user,line["id"],qty,lot,expiry,note,st.session_state[key],origin=origin)
                            except BusinessError as e:st.error(str(e))
                            except Exception:st.error("No se pudo confirmar la salida. Consulta la bitácora antes de reintentar.")
                            else:
                                st.session_state.pop(key,None)
                                st.session_state["flash"]=f"Salida de {qty} piezas registrada. Estado: {status}."
                                st.rerun()

elif section=="Historial y reportes":
    st.title("Historial y reportes")
    st.caption("Consulta folios, cantidades, salidas por lote y registro de responsables.")
    rows=workflow.requests(user)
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
        st.download_button("Descargar informe Excel",data=excel_report(workflow,user,rows),file_name=f"solicitudes_biofarma_{timestamp}.xlsx",mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        chosen=st.selectbox("Ver detalle de un folio",rows,format_func=req_label,index=None)
        if chosen:detail_view(chosen)
    st.caption("El filtro de fechas corresponde al registro de la solicitud. El Excel incluye todas las salidas de los folios seleccionados.")
elif section=="Inventarios y movimientos":
    inventory_view(inventory_ops,workflow,user,CATALOG)
elif section=="Usuarios":
    users_view(directory,user)
elif section=="Mi cuenta":
    password_view(directory,user)
elif section=="Almacén de Marketing":
    marketing_view(stock,user,CATALOG,inventory_ops,workflow)
elif section=="Almacén de productos":
    st.title("Almacén de productos")
    st.caption("Productos del catálogo SAP organizados por centro y subalmacén.")
    options=["Catálogo SAP","Próximos a caducar","Movimientos"]
    if user["role"]=="Administrador":options.append("Cargar catálogo")
    operation=st.radio("Operación",options,horizontal=True,key="products_operation")
    if operation=="Próximos a caducar":
        expiry_view(stock,user,CATALOG,area_filter="Almacén")
    elif operation=="Movimientos":
        movement_view(inventory_ops,workflow,user,"Almacén")
    elif operation=="Cargar catálogo":
        st.subheader("Cargar catálogo privado")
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
        st.subheader("Catálogo de productos SAP")
        st.caption("Catálogo privado por subalmacén de productos. Consulta los lotes en Próximos a caducar.")
        if name_conflicts:
            st.info("Códigos con nombres distintos según almacén: "+", ".join(sorted(name_conflicts))+". Valida la presentación con Almacén.")
        wh=st.selectbox("Almacén",[None]+warehouse_options,format_func=lambda w:"Todos" if w is None else warehouse_label(*w))
        q=st.text_input("Buscar SAP o producto")
        rows=[v for k,v in CATALOG.items() if (wh is None or k[:2]==wh) and (not q or q.casefold() in (k[2]+" "+v["producto"]).casefold())]
        st.metric("Productos por almacén",len(rows))
        show_table(rows,{"centro":"Centro","almacen":"Almacén","sap":"SAP","producto":"Producto"})
