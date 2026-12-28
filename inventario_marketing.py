"""Pantallas de inventario y caducidad para usuarios autenticados."""
from datetime import date, timedelta
import hashlib
from io import BytesIO
import pandas as pd
import streamlit as st
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from db import BusinessError, MOTIVOS, today, ident, warehouse_label
from reportes import local_time
from stock import expiry_status, Stock
from carga_marketing import parse_inventory, parse_products, product_key

def item_label(k,catalog):
    return f"{k[2]} · {catalog[k]['producto']} · {warehouse_label(*k[:2])}"

def registry_label(r):
    promo=r.get("promo_number")
    code=Stock.internal_number(promo) if promo is not None else (r["sap"] or "SAP pendiente")
    return f"{code} · {r['name']}"

def item_type(r):
    return "Promocional" if r.get("category",r["kind"]) in ("Promocional","Promocional con caducidad") else "Producto"

def display_codes(r):
    promo=r.get("promo_number")
    is_promo=item_type(r)=="Promocional"
    original=r["code"] if is_promo and not r["code"].startswith("__MKT__") else ""
    sap="" if is_promo else (r.get("registry_sap") or (r["code"] if r["kind"]=="Producto SAP" else ""))
    return {"Núm. promocional":promo,"Código promocional":Stock.internal_number(promo) if promo is not None else "",
            "SAP":sap,"Código original":original}

def lot_label(r):
    codes=display_codes(r)
    code=codes["Código promocional"] or codes["SAP"] or ("SAP pendiente" if item_type(r)=="Producto" else "Promocional sin clave")
    return f"{code} · {r['name']} · {r['lot'] or 'Sin lote'} · {r['quantity']} pzas"

def lot_rows(rows):
    result=[]
    for r in rows:
        days,status=expiry_status(r["expiry"])
        result.append({"Área":r["area"],"Almacén":r["warehouse"],"Centro":r["center"],
            "Tipo":item_type(r),**display_codes(r),"Producto / material":r["name"],
            "Lote":r["lot"] or "Sin lote","Caducidad":r["expiry"],"Días restantes":days,
            "Semáforo":status,"Piezas registradas":r["quantity"],
            "Último registro (MX)":local_time(r["updated_at"]),"Responsable":r["updated_by"]})
    return result

def history_rows(rows):
    return [{"Fecha (MX)":local_time(r["created_at"]),"Almacén":r["warehouse"],"Centro":r["center"],
             **display_codes(r),"Producto / material":r["name"],"Tipo":item_type(r),"Lote":r["lot"] or "Sin lote",
             "Caducidad":r["expiry"],"Movimiento":r["action"],"Variación":r["delta"],
             "Saldo posterior":r["balance"],"Motivo":r["reason"],"Referencia":r["reference"],
             "Observaciones":r["note"],"Responsable":r["actor_name"]} for r in rows]

def display(rows):
    if rows: st.dataframe(pd.DataFrame(rows),hide_index=True,use_container_width=True)
    else: st.info("No hay registros para este filtro.")

def download(rows,name,key):
    if not rows:return
    book=Workbook()
    sheet=book.active
    sheet.title="Registros"
    sheet.append(list(rows[0]))
    for r in rows:
        sheet.append(list(r.values()))
        for c in sheet[sheet.max_row]:
            if isinstance(c.value,str):c.data_type="s"
    for c in sheet[1]:
        c.font=Font(bold=True,color="FFFFFF")
        c.fill=PatternFill("solid",fgColor="163D52")
    for i,header in enumerate(rows[0],1):
        sheet.column_dimensions[get_column_letter(i)].width=min(55,max(14,len(header)+3,max(len(str(r[header] or "")) for r in rows)))
    sheet.freeze_panes="A2";sheet.auto_filter.ref=sheet.dimensions
    out=BytesIO();book.save(out)
    st.download_button("Descargar Excel",out.getvalue(),file_name=f"{name}_{today().isoformat()}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",key=key)

def refresh_message(message):
    st.session_state["flash"]=message
    st.rerun()

def operation_id(prefix):
    key=f"stock_op_{prefix}"
    if key not in st.session_state:st.session_state[key]=ident()
    return st.session_state[key]

def operation(prefix,callback,message):
    # Same ID on a retry after a connection problem, new ID after a confirmed success.
    key=f"stock_op_{prefix}"
    try: balance=callback(operation_id(prefix))
    except BusinessError as exc:st.error(str(exc))
    except Exception:st.error("No se pudo confirmar el movimiento. Consulta la bitácora antes de reintentar.")
    else:
        st.session_state.pop(key,None)
        refresh_message(f"{message} Existencia registrada: {balance:,} piezas.")

def batch_operation(prefix,callback,format_message):
    key=f"stock_op_{prefix}"
    try: result=callback(operation_id(prefix))
    except (BusinessError,ValueError) as exc:st.error(str(exc))
    except Exception:st.error("No se pudo confirmar la operación. Revisa la bitácora antes de reintentar.")
    else:
        st.session_state.pop(key,None)
        refresh_message(format_message(result))

def import_view(stock,user):
    st.subheader("Cargar inventario privado de Marketing")
    st.caption("Carga el Excel desde aquí. Se lee Inventario General; no se importan las hojas históricas, costos ni imágenes.")
    st.warning("Solo se registran saldos iniciales confirmados de artículos sin caducidad. No se reemplazan ni suman existencias previamente registradas.")
    if not stock.warehouses:
        st.warning("Configura primero los almacenes de Marketing en Secrets.")
        return
    file=st.file_uploader("Archivo de inventario de materiales (.xlsx)",type=["xlsx"],key="mk_xlsx")
    if file is None:return
    raw=file.getvalue()
    try:rows=parse_inventory(raw,stock.warehouses)
    except ValueError as exc:st.error(str(exc));return
    ready=[r for r in rows if r["status"]=="Saldo inicial"]
    catalog_only=[r for r in rows if r["status"]=="Solo catálogo"]
    pending=[r for r in rows if r["status"]=="Revisar"]
    a,b,c=st.columns(3)
    a.metric("Saldos iniciales",len(ready));b.metric("Solo catálogo",len(catalog_only));c.metric("Por revisar",len(pending))
    def preview(items):
        return [{"Fila":r["row"],"Código interno":r["code"],"Descripción":r["name"],
            "Almacén (Excel)":r["warehouse_raw"],"Almacén asignado":r["warehouse"] or "Pendiente",
            "Saldo informado":r["quantity"],"Estado":r["status"],"Observaciones":r["reason"]} for r in items]
    display(preview(rows))
    eligible={r["row"]:r for r in ready+catalog_only}
    if pending:
        st.info("Las partidas por revisar no se cargan automáticamente. Comprueba si el artículo ya existe en el catálogo único, registra el SAP verificado si corresponde y captura los lotes y caducidades reales antes de ingresar el saldo.")
    if not eligible:return
    digest=hashlib.sha256(raw).hexdigest()
    selected=st.multiselect("Partidas a cargar",list(eligible),default=list(eligible),key="mk_import_sel_"+digest,
        format_func=lambda n:f"Fila {n} · {eligible[n]['code']} · {eligible[n]['name']} · {eligible[n]['warehouse'] or 'Sin almacén'} · {eligible[n]['status']}")
    if not selected:return
    prefix="import_"+digest+"_"+hashlib.sha256(str(sorted(selected)).encode()).hexdigest()
    opid=operation_id(prefix)
    with st.form("mk_import_"+opid):
        reference=st.text_input("Referencia del inventario o fecha del conteo validado",max_chars=300)
        confirm=st.checkbox("Confirmo que revisé códigos, saldos, almacenes y que las partidas seleccionadas son materiales sin caducidad.")
        ok=st.form_submit_button("Guardar carga inicial privada",type="primary")
    if ok:
        if not confirm:st.warning("Confirma la validación antes de cargar.")
        else:batch_operation(prefix,lambda op:stock.import_inventory(user,raw,selected,reference,op),
            lambda r:f"Carga guardada: {r['articulos_nuevos']} artículos nuevos, {r['saldos_iniciales']} saldos iniciales y {r['piezas']:,} piezas. {r['saldos_existentes_omitidos']} saldos existentes omitidos.")

def official_options(catalog):
    # One representative origin per exact code/description, never guess between presentations.
    options={}
    for k,v in sorted(catalog.items()):
        options.setdefault((k[2],v["producto"]),k)
    return {k:catalog[k] for k in options.values()}

def catalog_view(stock,user,catalog):
    st.subheader("Catálogo único de productos y promocionales")
    st.caption("Los productos conservan su SAP oficial. Únicamente los promocionales reciben una clave MKT consecutiva.")
    rows=stock.registry(user)
    pending=[r for r in rows if r["item_type"]=="Producto" and not r["sap"]]
    a,b=st.columns(2)
    a.metric("Artículos registrados",len(rows));b.metric("Productos pendientes de SAP",len(pending))
    mode=st.selectbox("Mostrar",["Con código confirmado","Todos (incluye pendientes)","Productos pendientes de SAP"],key="mk_catalog_filter_v6")
    query=st.text_input("Buscar por nombre, SAP o código promocional",key="mk_catalog_query").strip().casefold()
    def promo_code(r):
        return Stock.internal_number(r["promo_number"]) if r["promo_number"] is not None else ""
    table=[{"SAP":r["sap"] if r["item_type"]=="Producto" else "",
            "Código promocional":promo_code(r),"Nombre":r["name"],"Tipo":r["item_type"],
            "Lote / caducidad":"Sí" if r["requires_expiry"] else "No",
            "Estado":"SAP pendiente" if r["item_type"]=="Producto" and not r["sap"] else "Confirmado"}
           for r in rows if query in " ".join((promo_code(r),r["sap"],r["name"])).casefold()
           and (mode=="Todos (incluye pendientes)" or ((mode=="Productos pendientes de SAP")== (r["item_type"]=="Producto" and not r["sap"])))]
    display(table)
    download(table,"catalogo_marketing","mk_catalog_download")
    if user["role"]!="Administrador":return
    if pending:
        st.warning("Los nombres importados sin SAP no se habilitan para entradas, solicitudes ni surtido hasta vincular la clave oficial. Si ya registraste inventario de alguno, vincúlalo primero para conservar su historial y evitar duplicados.")
    action=st.radio("Administrar catálogo",["Agregar artículo","Agregar productos SAP","Vincular SAP pendiente","Cargar lista de nombres"],horizontal=True,key="mk_catalog_action_v6")
    choices={r["number"]:r for r in rows}
    official=official_options(catalog)
    def sap_label(k):return f"{k[2]} · {official[k]['producto']}"
    if action=="Agregar artículo":
        item_type_value=st.selectbox("Tipo",["Producto","Promocional"],key="mk_new_type")
        prefix="new_registry_v6_"+item_type_value
        opid=operation_id(prefix)
        with st.form("mk_new_registry_"+opid):
            name=st.text_input("Nombre del artículo *",max_chars=300)
            sap=st.text_input("Código SAP oficial *",max_chars=100) if item_type_value=="Producto" else ""
            requires=True if item_type_value=="Producto" else st.checkbox("El material requiere lote y caducidad")
            if item_type_value=="Promocional":st.caption("La clave del promocional se asigna automáticamente al guardar.")
            confirmed=st.checkbox("Confirmo el nombre, la presentación y el SAP oficial si corresponde.")
            ok=st.form_submit_button("Guardar nuevo artículo",type="primary")
        if ok:
            if not confirmed:st.warning("Confirma la validación del artículo.")
            else:batch_operation(prefix,lambda op:stock.register_item(user,name,item_type_value,requires,sap,op),
                lambda r:f"Artículo creado · Código {r['code']}.")
    elif action=="Agregar productos SAP":
        if not official:
            st.info("Primero carga el catálogo oficial en Almacén de productos.")
            return
        st.caption("Selecciona las claves SAP que quieres incorporar al inventario de Marketing. Se conservan los nombres y claves del catálogo oficial; no se cargan saldos. Vincula primero los productos pendientes con existencias.")
        selected=st.multiselect("Productos del catálogo oficial",list(official),format_func=sap_label,placeholder="Buscar SAP o nombre",key="mk_official_add",max_selections=500)
        if not selected:return
        prefix="official_"+hashlib.sha256(repr(sorted(selected)).encode()).hexdigest()
        opid=operation_id(prefix)
        with st.form("mk_add_official_"+opid):
            confirm=st.checkbox("Confirmo las presentaciones y que no estoy duplicando productos con inventario ya registrado.")
            ok=st.form_submit_button("Incorporar productos seleccionados",type="primary")
        if ok:
            if not confirm:st.warning("Confirma la selección.")
            else:batch_operation(prefix,lambda op:stock.add_sap_products(user,selected,op),
                lambda r:f"Catálogo guardado: {r['nuevos']} nuevos, {r['vinculados']} vinculados, {r['existentes']} existentes y {r['conflictos']} por revisar.")
    elif action=="Cargar lista de nombres":
        st.info("El Excel cronológico solo contiene nombres, por lo que sus productos quedarán pendientes de SAP. Si ya cargaste esa lista, no necesitas repetirla.")
        file=st.file_uploader("Excel cronológico (.xlsx)",type=["xlsx"],key="mk_products_xlsx")
        if file is None:return
        raw=file.getvalue()
        try:names=parse_products(raw)
        except ValueError as exc:st.error(str(exc));return
        existing={product_key(r["name"]) for r in rows}
        display([{"Producto":n,"Estado":"Revisar / ya registrado" if product_key(n) in existing else "Nuevo · SAP pendiente"} for n in names])
        digest=hashlib.sha256(raw).hexdigest()
        selected=st.multiselect("Productos de la lista",names,default=names,key="mk_product_sel_"+digest)
        if not selected:return
        prefix="product_import_"+digest+"_"+hashlib.sha256(repr(sorted(selected)).encode()).hexdigest()
        opid=operation_id(prefix)
        with st.form("mk_products_import_"+opid):
            confirm=st.checkbox("Revisé los nombres y presentaciones.")
            ok=st.form_submit_button("Cargar lista privada",type="primary")
        if ok:
            if not confirm:st.warning("Confirma la revisión de los nombres.")
            else:batch_operation(prefix,lambda op:stock.import_products(user,raw,selected,op),
                lambda r:f"Catálogo guardado: {r['nuevos']} nuevos · {r['existentes']} existentes · {r['conflictos']} por revisar.")
    else:
        pending={n:r for n,r in choices.items() if r["item_type"]=="Producto" and not r["sap"]}
        if not pending:st.info("No hay productos pendientes de SAP.");return
        selected=st.selectbox("Producto pendiente",list(pending),format_func=lambda n:pending[n]["name"],index=None,key="mk_assign_sap_v6")
        if selected is None:return
        key=st.selectbox("SAP del catálogo oficial",[None]+list(official),format_func=lambda k:"Capturar un SAP verificado manualmente" if k is None else sap_label(k),key="mk_select_official_"+str(selected))
        with st.form("mk_assign_sap_"+str(selected)):
            sap=key[2] if key is not None else st.text_input("Clave SAP oficial verificada",max_chars=100)
            if key is not None:st.caption(sap_label(key))
            confirmation=st.checkbox("Confirmo que el SAP corresponde exactamente al producto y su presentación.")
            ok=st.form_submit_button("Vincular SAP",type="primary")
        if ok:
            if not confirmation:st.warning("Confirma la clave SAP.")
            else:
                try:stock.assign_sap(user,selected,sap)
                except BusinessError as exc:st.error(str(exc))
                except Exception:st.error("No se pudo confirmar la asignación. Revisa el catálogo.")
                else:refresh_message("SAP vinculado sin cambiar las existencias ni las salidas anteriores.")

def date_input(label,key):
    return st.date_input(label,value=None,min_value=date(1900,1,1),
        max_value=today()+timedelta(days=365*30),format="DD/MM/YYYY",key=key)

def marketing_view(stock,user,catalog,inventory_ops=None,workflow=None):
    st.title("Almacén de Marketing")
    st.caption("Control de productos y materiales promocionales por ubicación, lote y movimiento.")
    lots=sorted(stock.lots(user,"Marketing"),key=lambda r:(r.get("registry_number") or 2147483647,r["warehouse"],r["lot"]))
    locations=sorted(set(stock.warehouses)|{r["warehouse"] for r in lots})
    if not stock.warehouses:
        st.warning("Falta configurar los almacenes de Marketing. Pide al administrador habilitarlos en Secrets.")
    if locations:
        cols=st.columns(min(4,len(locations)))
        for i,location in enumerate(locations):
            qty=sum(r["quantity"] for r in lots if r["warehouse"]==location)
            cols[i%len(cols)].metric(location,f"{qty:,}",help="Piezas físicas registradas, incluidas las bloqueadas por caducidad.")
    options=["Existencias","Catálogo único","Próximos a caducar","Bitácora"]
    if user["role"] in ("Marketing","Administrador"):
        options+=["Registrar entrada"]
    if user["role"]=="Administrador":options+=["Cargar Excel privado"]
    tab=st.radio("Operación",options,horizontal=True,key="mk_tab_v5")
    if tab=="Existencias":
        a,b,c=st.columns([1,1,2])
        location=a.selectbox("Almacén",["Todos"]+locations,key="mk_filter")
        kind=b.selectbox("Tipo",["Todos","Producto","Promocional"],key="mk_kind_filter_v4")
        search=c.text_input("Buscar código, producto o lote",key="mk_search").strip().casefold()
        include_zero=st.checkbox("Incluir lotes sin existencias",key="mk_zero")
        filtered=[r for r in lots if (location=="Todos" or r["warehouse"]==location)
            and (kind=="Todos" or item_type(r)==kind) and (include_zero or r["quantity"]>0)
            and search in " ".join((r["code"],r["name"],r["lot"],display_codes(r)["Código promocional"],display_codes(r)["SAP"])).casefold()]
        rows=lot_rows(filtered)
        display(rows)
        download(rows,"existencias_marketing","mk_inventory_download")
        st.caption("Para solicitar promocionales o productos, usa Nueva solicitud y selecciona Almacén de Marketing. Las salidas se descuentan al surtir el folio. Los lotes vencidos o que vencen hoy quedan bloqueados.")
    elif tab=="Próximos a caducar":
        expiry_view(stock,user,catalog,area_filter="Marketing")
    elif tab=="Bitácora":
        if inventory_ops:
            from inventarios_ui import movement_view
            movement_view(inventory_ops,workflow,user,"Marketing")
        else:
            wh=st.selectbox("Almacén",["Todos"]+locations,key="mk_history_wh")
            rows=history_rows([r for r in stock.history(user) if wh=="Todos" or r["warehouse"]==wh])
            display(rows)
            download(rows,"movimientos_marketing","mk_history_download")
    elif tab=="Cargar Excel privado":
        import_view(stock,user)
    elif tab=="Catálogo único":
        catalog_view(stock,user,catalog)
    elif tab=="Registrar entrada":
        if not stock.warehouses:return
        st.subheader("Recepción física de varios artículos")
        st.info("Selecciona productos y promocionales de la misma lista. Registra únicamente piezas físicamente recibidas en el almacén seleccionado. Si vienen de una solicitud surtida, captura su folio.")
        warehouse=st.selectbox("Almacén de destino",stock.warehouses,key="mk_receive_wh")
        items_by_number={r["number"]:r for r in stock.registry(user) if r["promo_number"] is not None or r["sap"]}
        if not items_by_number:
            st.info("Solicita al administrador cargar la lista de productos y promocionales en el catálogo único.")
            return
        selected=st.multiselect("Productos y promocionales",list(items_by_number),
            format_func=lambda n:registry_label(items_by_number[n]),placeholder="Buscar por nombre, SAP o código promocional",
            key="mk_entry_catalog_multi",max_selections=100)
        if not selected:return
        st.caption("Una partida por artículo y lote. Si hay más lotes del mismo producto, registra otra entrada.")
        prefix=f"receive_catalog_{warehouse}_"+hashlib.sha256(repr(selected).encode()).hexdigest()
        opid=operation_id(prefix)
        with st.form("mk_receive_catalog_"+opid):
            items=[]
            for i,n in enumerate(selected):
                r=items_by_number[n]
                st.text(registry_label(r)); required=bool(r["requires_expiry"])
                a,b,c=st.columns([1,1,1])
                lot=a.text_input("Lote *" if required else "Lote (si aplica)",max_chars=100,key=f"mk_lot_{opid}_{i}")
                with b:
                    expiry=date_input("Caducidad *" if required else "Caducidad (si aplica)",f"mk_expiry_{opid}_{i}")
                qty=c.number_input("Piezas recibidas",min_value=1,max_value=1000000,value=1,step=1,key=f"mk_qty_{opid}_{i}")
                items.append((n,lot,expiry,qty))
            reference=st.text_input("Folio de origen, recepción o conteo inicial *",max_chars=300)
            note=st.text_area("Observaciones",max_chars=1000)
            confirm=st.checkbox("Confirmo recepción física y los lotes, caducidades y cantidades indicados.")
            ok=st.form_submit_button("Guardar entrada múltiple",type="primary")
        if ok:
            if not confirm:st.warning("Confirma la recepción física.")
            else:batch_operation(prefix,lambda op:stock.receive_registered_batch(user,warehouse,items,reference,note,op),
                lambda r:f"Entrada registrada: {r['partidas']} partidas, {r['piezas']:,} piezas.")

def expiry_view(stock,user,catalog,area_filter=None):
    st.subheader("Productos próximos a caducar")
    st.caption("Consulta las piezas registradas por lote y almacén, ordenadas por fecha de caducidad.")
    if area_filter=="Marketing":
        st.info("Saldos registrados de Marketing. Antes de disponer de productos con caducidad, confirma vigencia y liberación de Calidad.")
    else:
        st.info("Saldos de Almacén de origen informados por conteo, no inventario SAP en tiempo real. Confirma saldo y liberación con Almacén/Calidad.")
    tabs=["Consultar caducidades"]
    if area_filter!="Marketing" and user["role"] in ("Almacén","Administrador"):
        tabs+=["Registrar / actualizar conteo de Almacén","Bitácora de conteos"]
    suffix=area_filter or "general"
    tab=st.radio("Caducidades",tabs,horizontal=True,key="exp_tab_"+suffix)
    if tab=="Registrar / actualizar conteo de Almacén":
        if not catalog:
            st.warning("Primero carga el catálogo SAP privado.")
            return
        st.subheader("Captura de existencias por lote")
        st.caption("Registra el total comprobado en el lote, no la diferencia. Si ya no quedan piezas, captura cero.")
        wh=st.selectbox("Almacén de origen",sorted({k[:2] for k in catalog}),format_func=lambda k:warehouse_label(*k),key="exp_count_wh")
        item=st.selectbox("SAP / producto",sorted([k for k in catalog if k[:2]==wh],key=lambda k:(catalog[k]["producto"],k)),
            format_func=lambda k:f"{k[2]} · {catalog[k]['producto']}",index=None,key="exp_count_prod")
        if item is None:return
        rows=[r for r in stock.lots(user,"Almacén") if (r["center"],r["warehouse"],r["code"])==item]
        existing={r["id"]:r for r in rows}
        selection=st.selectbox("Lote registrado",["nuevo"]+list(existing),format_func=lambda k:"Capturar lote nuevo" if k=="nuevo" else lot_label(existing[k]),
                               key="exp_count_existing_"+str(item))
        current=existing.get(selection)
        prefix="count_"+str(item)+selection
        opid=operation_id(prefix)
        with st.form("exp_count_form_"+opid):
            if current:
                lot=current["lot"];expiry=date.fromisoformat(current["expiry"])
                st.write(f"Lote: {lot} · Caducidad: {expiry.isoformat()}")
            else:
                lot=st.text_input("Lote *",max_chars=100)
                expiry=date_input("Fecha de caducidad *","exp_count_expiry_"+opid)
            qty=st.number_input("Existencia física total del lote",min_value=0,max_value=1000000,
                                value=min(current["quantity"],1000000) if current else 0,step=1)
            reference=st.text_input("Referencia del conteo o reporte *",max_chars=300)
            note=st.text_area("Observaciones",max_chars=1000)
            confirm=st.checkbox("Confirmo que esta cantidad corresponde al saldo comprobado del lote.")
            ok=st.form_submit_button("Guardar conteo",type="primary")
        if ok:
            if not confirm:st.warning("Confirma el conteo.")
            else:operation(prefix,lambda op:stock.record_count(user,item,lot,expiry,qty,reference,note,op),"Conteo guardado.")
        return
    if tab=="Bitácora de conteos":
        rows=history_rows(stock.history(user,"Almacén"))
        display(rows);download(rows,"conteos_almacen","count_history_download")
        return
    all_rows=[r for r in stock.lots(user,area_filter) if r["expiry"] and r["quantity"]>0]
    c1,c2,c3,c4=st.columns(4)
    days_by_id={r["id"]:expiry_status(r["expiry"])[0] for r in all_rows}
    c1.metric("🔴 Vencido / hoy",sum(r["quantity"] for r in all_rows if days_by_id[r["id"]]<=0))
    c2.metric("🟠 1–30 días",sum(r["quantity"] for r in all_rows if 0<days_by_id[r["id"]]<=30))
    c3.metric("🟡 31–90 días",sum(r["quantity"] for r in all_rows if 30<days_by_id[r["id"]]<=90))
    c4.metric("🟢 Más de 90 días",sum(r["quantity"] for r in all_rows if days_by_id[r["id"]]>90))
    a,b,c=st.columns([1,1,1])
    if area_filter:
        a.caption("Almacén de Marketing" if area_filter=="Marketing" else "Almacén de productos")
        area=area_filter
    else:area=a.selectbox("Área",["Todas","Almacén","Marketing"],key="exp_area")
    subset=[r for r in all_rows if area=="Todas" or r["area"]==area]
    locations=sorted({(r["area"],r["center"],r["warehouse"]) for r in subset})
    location=b.selectbox("Almacén",[None]+locations,format_func=lambda k:"Todos" if k is None else
        f"{k[0]} · {k[2]}"+(f" · Centro {k[1]}" if k[1] else ""),key="exp_wh_"+suffix)
    horizon=c.selectbox("Periodo",["Próximos 90 días","Próximos 30 días","Próximos 60 días","Próximos 180 días","Todos los vigentes","Vencidos / vencen hoy"],
        key="exp_horizon_"+suffix)
    search=st.text_input("Buscar SAP, producto o lote",key="exp_search_"+suffix).strip().casefold()
    limits={"Próximos 90 días":90,"Próximos 30 días":30,"Próximos 60 días":60,"Próximos 180 días":180}
    def matches(r):
        days=days_by_id[r["id"]]
        if location and (r["area"],r["center"],r["warehouse"])!=location:return False
        if search not in " ".join((r["code"],r["name"],r["lot"],display_codes(r)["Código promocional"],display_codes(r)["SAP"])).casefold():return False
        if horizon=="Vencidos / vencen hoy":return days<=0
        if horizon=="Todos los vigentes":return days>0
        return 0<days<=limits[horizon]
    rows=lot_rows(sorted([r for r in subset if matches(r)],key=lambda r:r["expiry"]))
    if not all_rows:
        st.info("Aún no hay existencias con caducidad registradas. Almacén debe capturar los lotes y su saldo; Marketing puede registrar sus recepciones.")
    else:display(rows)
    download(rows,"productos_caducidad","exp_download_"+suffix)
    st.caption("Para aprovechar un lote del almacén de origen, crea una solicitud en «Nueva solicitud» e indica el lote sugerido en observaciones. No se reserva ni se garantiza ese lote hasta que Almacén confirme el surtido.")

def inventory_summary(stock,user,catalog):
    """Read-only inventory dashboard. Missing counts are not assumed to be zero."""
    from solicitudes_unificadas import valid_marketing_lot, PRODUCTS, warehouse_name
    st.caption("Consulta las existencias registradas por almacén, independientemente de las solicitudes.")
    marketing=stock.lots(user,"Marketing")
    products=stock.lots(user,"Almacén")
    st.subheader("Almacén de Marketing")
    st.caption("Entradas y salidas registradas de productos y promocionales.")
    def requestable(r):
        return (r["warehouse"] in stock.warehouses and r.get("registry_number") is not None
                and (r.get("promo_number") is not None or bool(r.get("registry_sap")))
                and valid_marketing_lot(r))
    locations=sorted(set(stock.warehouses)|{r["warehouse"] for r in marketing})
    a,b,c=st.columns(3)
    a.metric("Piezas registradas",f"{sum(r['quantity'] for r in marketing):,}" if marketing else "Sin registro")
    b.metric("Piezas disponibles para solicitar",f"{sum(r['quantity'] for r in marketing if requestable(r)):,}" if marketing else "Sin registro")
    c.metric("Subalmacenes",len(stock.warehouses))
    rows=[]
    for wh in locations:
        lots=[r for r in marketing if r["warehouse"]==wh]
        rows.append({"Subalmacén":wh,"Piezas registradas":sum(r["quantity"] for r in lots) if lots else None,
                     "Piezas disponibles para solicitar":sum(r["quantity"] for r in lots if requestable(r)) if lots else None,
                     "Artículos con saldo":len({r["registry_number"] for r in lots if r["quantity"]>0}) if lots else None,
                     "Último registro":local_time(max(r["updated_at"] for r in lots)) if lots else "Sin registro"})
    display(rows)
    with st.expander("Consultar existencias de Marketing por artículo y lote"):
        rows=lot_rows(marketing)
        display(rows);download(rows,"existencias_marketing","summary_mkt_download")

    st.divider()
    st.subheader("Almacén de productos")
    st.caption("Existencias informadas por conteos y transferencias registradas de Almacén; no representan una consulta SAP en tiempo real. Actualiza los conteos después de las salidas de solicitudes y confirma el saldo antes del surtido.")
    a,b,c=st.columns(3)
    known={(r["center"],r["warehouse"],r["code"],r["name"]) for r in products}
    active={(k[0],k[1],k[2],v["producto"]) for k,v in catalog.items()}
    a.metric("Piezas registradas",f"{sum(r['quantity'] for r in products):,}" if products else "Sin conteos")
    b.metric("Partidas con registro",f"{len(active & known):,} / {len(active):,}")
    c.metric("Subalmacenes con registro",len({(r["center"],r["warehouse"]) for r in products}))
    rows=[]
    for center,wh in sorted({k[:2] for k in catalog}|{(r["center"],r["warehouse"]) for r in products}):
        lots=[r for r in products if (r["center"],r["warehouse"])==(center,wh)]
        location_active={k for k in active if k[:2]==(center,wh)}
        rows.append({"Subalmacén":warehouse_name(PRODUCTS,center,wh),"Piezas registradas":sum(r["quantity"] for r in lots) if lots else None,
                     "Partidas activas":len(location_active),"Partidas con registro":len(location_active&known),
                     "Último registro":local_time(max(r["updated_at"] for r in lots)) if lots else "Sin conteos"})
    display(rows)
    with st.expander("Consultar existencias de productos por SAP y lote"):
        rows=lot_rows(products)
        display(rows);download(rows,"existencias_productos","summary_products_download")

    st.subheader("Productos próximos a caducar")
    st.caption("Solo lotes con piezas registradas. Verifica vigencia, saldo y liberación de Calidad antes de solicitar o disponer del producto.")
    dated=[r for r in products if r["quantity"]>0 and r["expiry"]]
    future=[(expiry_status(r["expiry"])[0],r) for r in dated]
    cols=st.columns(4)
    for col,title,lo,hi in zip(cols,["🔴 Vencidos / hoy","🟠 1–30 días","🟡 31–90 días","🟢 Más de 90 días"],[-10000000,1,31,91],[0,30,90,10000000]):
        col.metric(title,f"{sum(r['quantity'] for d,r in future if lo<=d<=hi):,}" if products else "Sin conteos")
    period=st.selectbox("Periodo de caducidad",["Próximos 90 días","Próximos 30 días","Próximos 60 días","Próximos 180 días","Vencidos / vencen hoy"],key="summary_exp_period")
    horizon={"Próximos 30 días":30,"Próximos 60 días":60,"Próximos 90 días":90,"Próximos 180 días":180}
    wh=st.selectbox("Subalmacén de productos",[None]+sorted({(r["center"],r["warehouse"]) for r in products}),
                    format_func=lambda k:"Todos" if k is None else warehouse_name(PRODUCTS,*k),key="summary_exp_wh")
    selected=[r for d,r in future if (not wh or (r["center"],r["warehouse"])==wh) and
              (d<=0 if period=="Vencidos / vencen hoy" else 0<d<=horizon[period])]
    rows=lot_rows(sorted(selected,key=lambda r:r["expiry"]))
    if not products:st.info("Para mostrar existencias y próximas caducidades, Almacén debe registrar sus conteos desde «Almacén de productos → Próximos a caducar».")
    else:
        display(rows);download(rows,"caducidades_productos","summary_exp_download")
