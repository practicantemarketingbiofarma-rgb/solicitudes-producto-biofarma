"""Pantallas de inventario y caducidad para usuarios autenticados."""
from datetime import date, timedelta
from io import BytesIO
import pandas as pd
import streamlit as st
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from db import BusinessError, MOTIVOS, today, ident, warehouse_label
from reportes import local_time
from stock import expiry_status

def item_label(k,catalog):
    return f"{k[2]} · {catalog[k]['producto']} · {warehouse_label(*k[:2])}"

def lot_label(r):
    return f"{r['code']} · {r['name']} · {r['lot'] or 'Sin lote'} · {r['quantity']} pzas"

def lot_rows(rows):
    result=[]
    for r in rows:
        days,status=expiry_status(r["expiry"])
        result.append({"Área":r["area"],"Almacén":r["warehouse"],"Centro":r["center"],
            "Tipo":r["kind"],"Código":r["code"],"Producto / material":r["name"],
            "Lote":r["lot"] or "Sin lote","Caducidad":r["expiry"],"Días restantes":days,
            "Semáforo":status,"Piezas registradas":r["quantity"],
            "Último registro (MX)":local_time(r["updated_at"]),"Responsable":r["updated_by"]})
    return result

def history_rows(rows):
    return [{"Fecha (MX)":local_time(r["created_at"]),"Almacén":r["warehouse"],"Centro":r["center"],
             "Código":r["code"],"Producto / material":r["name"],"Lote":r["lot"] or "Sin lote",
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

def date_input(label,key):
    return st.date_input(label,value=None,min_value=date(1900,1,1),
        max_value=today()+timedelta(days=365*30),format="DD/MM/YYYY",key=key)

def marketing_view(stock,user,catalog):
    st.title("Almacenes de Marketing")
    st.caption("Control de productos y materiales promocionales por ubicación, lote y movimiento.")
    lots=stock.lots(user,"Marketing")
    locations=sorted(set(stock.warehouses)|{r["warehouse"] for r in lots})
    if not stock.warehouses:
        st.warning("Falta configurar los almacenes de Marketing. Pide al administrador habilitarlos en Secrets.")
    if locations:
        cols=st.columns(min(4,len(locations)))
        for i,location in enumerate(locations):
            qty=sum(r["quantity"] for r in lots if r["warehouse"]==location)
            cols[i%len(cols)].metric(location,f"{qty:,}",help="Piezas físicas registradas, incluidas las bloqueadas por caducidad.")
    options=["Existencias","Bitácora"]
    if user["role"] in ("Marketing","Administrador"):
        options+=["Registrar entrada","Registrar salida","Catálogo de promocionales"]
    tab=st.radio("Operación",options,horizontal=True,key="mk_tab")
    if tab=="Existencias":
        a,b,c=st.columns([1,1,2])
        location=a.selectbox("Almacén",["Todos"]+locations,key="mk_filter")
        kind=b.selectbox("Tipo",["Todos","Producto SAP","Promocional"],key="mk_kind_filter")
        search=c.text_input("Buscar código, producto o lote",key="mk_search").strip().casefold()
        include_zero=st.checkbox("Incluir lotes sin existencias",key="mk_zero")
        filtered=[r for r in lots if (location=="Todos" or r["warehouse"]==location)
            and (kind=="Todos" or r["kind"]==kind) and (include_zero or r["quantity"]>0)
            and search in " ".join((r["code"],r["name"],r["lot"])).casefold()]
        rows=lot_rows(filtered)
        display(rows)
        download(rows,"existencias_marketing","mk_inventory_download")
        st.caption("Las piezas vencidas o que vencen hoy se conservan visibles para control, pero no pueden registrarse como salida para Marketing.")
    elif tab=="Bitácora":
        wh=st.selectbox("Almacén",["Todos"]+locations,key="mk_history_wh")
        rows=history_rows([r for r in stock.history(user) if wh=="Todos" or r["warehouse"]==wh])
        display(rows)
        download(rows,"movimientos_marketing","mk_history_download")
    elif tab=="Catálogo de promocionales":
        st.subheader("Materiales con código interno")
        st.caption("Registra una sola vez cada material que no tenga una clave SAP; luego selecciónalo de la lista.")
        display([{"Código interno":r["code"],"Nombre":r["name"]} for r in stock.materials(user)])
        with st.form("mk_new_material",clear_on_submit=True):
            code=st.text_input("Código interno",max_chars=100)
            name=st.text_input("Nombre del promocional",max_chars=300)
            ok=st.form_submit_button("Registrar material",type="primary")
        if ok:
            try:stock.register_material(user,code,name)
            except BusinessError as exc:st.error(str(exc))
            except Exception:st.error("No se pudo confirmar el registro. Revisa el catálogo.")
            else:refresh_message("Promocional registrado.")
    elif tab=="Registrar entrada":
        if not stock.warehouses:return
        st.subheader("Recepción física de material")
        st.info("Registra únicamente piezas ya recibidas. Si proceden de una solicitud surtida, captura su folio; no se suman automáticamente.")
        warehouse=st.selectbox("Almacén de destino",stock.warehouses,key="mk_receive_wh")
        kind=st.radio("Tipo de artículo",["Producto SAP","Promocional"],horizontal=True,key="mk_entry_kind")
        if kind=="Producto SAP":
            item=st.selectbox("Código SAP / producto",sorted(catalog,key=lambda k:(catalog[k]["producto"],k)),
                format_func=lambda k:item_label(k,catalog),index=None,placeholder="Seleccionar producto",key="mk_entry_sap")
        else:
            materials={r["code"]:r["name"] for r in stock.materials(user)}
            if not materials:
                st.info("Primero registra el artículo en Catálogo de promocionales.")
                return
            item=st.selectbox("Código interno / promocional",list(materials),format_func=lambda k:f"{k} · {materials[k]}",
                index=None,placeholder="Seleccionar material",key="mk_entry_material")
        if item is None:return
        prefix=f"receive_{warehouse}_{kind}_{item}"
        opid=operation_id(prefix)
        with st.form("mk_receive_"+opid):
            a,b=st.columns(2)
            lot=a.text_input("Lote (obligatorio si tiene caducidad)",max_chars=100)
            expiry=date_input("Caducidad (obligatoria para producto SAP)","mk_expiry_"+opid)
            qty=b.number_input("Piezas recibidas",min_value=1,max_value=1000000,value=1,step=1)
            reference=st.text_input("Folio de origen, recepción o conteo inicial *",max_chars=300)
            note=st.text_area("Observaciones",max_chars=1000)
            confirm=st.checkbox("Confirmo que las piezas ya se recibieron físicamente en este almacén.")
            ok=st.form_submit_button("Guardar entrada",type="primary")
        if ok:
            if not confirm: st.warning("Confirma la recepción física.")
            else: operation(prefix,lambda op:stock.receive(user,warehouse,kind,item,lot,expiry,qty,reference,note,op),"Entrada registrada.")
    elif tab=="Registrar salida":
        st.subheader("Salida de promocionales o productos")
        allowed=[r for r in lots if r["warehouse"] in stock.warehouses and r["quantity"]>0
            and (not r["expiry"] or r["expiry"]>today().isoformat())]
        if not allowed:
            st.info("No hay lotes registrados con piezas y caducidad vigente para retirar.")
            return
        wh=st.selectbox("Almacén de origen",sorted({r["warehouse"] for r in allowed}),key="mk_out_wh")
        scope=sorted([r for r in allowed if r["warehouse"]==wh],key=lambda r:(r["expiry"] or "9999-12-31",r["name"]))
        choices={r["id"]:r for r in scope}
        lid=st.selectbox("Producto y lote",list(choices),format_func=lambda k:lot_label(choices[k]),index=None,key="mk_out_lot")
        if lid is None:return
        row=choices[lid];days,status=expiry_status(row["expiry"])
        st.caption(f"Caducidad: {row['expiry'] or 'No aplica'} · {status}")
        st.warning("Antes de utilizar productos con caducidad, confirma su vigencia, condiciones y liberación con Almacén/Calidad según el procedimiento interno.")
        prefix="withdraw_"+lid
        opid=operation_id(prefix)
        with st.form("mk_out_"+opid):
            qty=st.number_input("Piezas entregadas",min_value=1,max_value=min(row["quantity"],1000000),value=1,step=1)
            reason=st.selectbox("Objetivo de salida",MOTIVOS,index=None)
            reference=st.text_input("Campaña / destinatario *",max_chars=300)
            note=st.text_area("Observaciones (especificar si seleccionas Otro)",max_chars=1000)
            confirm=st.checkbox("Confirmo la entrega física y las autorizaciones que correspondan.")
            ok=st.form_submit_button("Guardar salida",type="primary")
        if ok:
            if not confirm:st.warning("Confirma la entrega y autorización.")
            else:operation(prefix,lambda op:stock.withdraw(user,lid,qty,reason,reference,note,op),"Salida registrada.")

def expiry_view(stock,user,catalog):
    st.title("Productos próximos a caducar")
    st.caption("Consulta las piezas registradas por lote y almacén, ordenadas por fecha de caducidad.")
    st.info("Las existencias de Almacén de origen son conteos informados, no inventario SAP en tiempo real ni reservas. Confirma el saldo y la liberación con Almacén/Calidad antes de solicitar o utilizar producto.")
    tabs=["Consultar caducidades"]
    if user["role"] in ("Almacén","Administrador"):
        tabs+=["Registrar / actualizar conteo de Almacén","Bitácora de conteos"]
    tab=st.radio("Operación",tabs,horizontal=True,key="exp_tab")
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
    all_rows=[r for r in stock.lots(user) if r["expiry"] and r["quantity"]>0]
    c1,c2,c3,c4=st.columns(4)
    days_by_id={r["id"]:expiry_status(r["expiry"])[0] for r in all_rows}
    c1.metric("🔴 Vencido / hoy",sum(r["quantity"] for r in all_rows if days_by_id[r["id"]]<=0))
    c2.metric("🟠 1–30 días",sum(r["quantity"] for r in all_rows if 0<days_by_id[r["id"]]<=30))
    c3.metric("🟡 31–90 días",sum(r["quantity"] for r in all_rows if 30<days_by_id[r["id"]]<=90))
    c4.metric("🟢 Más de 90 días",sum(r["quantity"] for r in all_rows if days_by_id[r["id"]]>90))
    a,b,c=st.columns([1,1,1])
    area=a.selectbox("Área",["Todas","Almacén","Marketing"],key="exp_area")
    subset=[r for r in all_rows if area=="Todas" or r["area"]==area]
    locations=sorted({(r["area"],r["center"],r["warehouse"]) for r in subset})
    location=b.selectbox("Almacén",[None]+locations,format_func=lambda k:"Todos" if k is None else
        f"{k[0]} · {k[2]}"+(f" · Centro {k[1]}" if k[1] else ""),key="exp_wh")
    horizon=c.selectbox("Periodo",["Próximos 90 días","Próximos 30 días","Próximos 60 días","Próximos 180 días","Todos los vigentes","Vencidos / vencen hoy"],
        key="exp_horizon")
    search=st.text_input("Buscar SAP, producto o lote",key="exp_search").strip().casefold()
    limits={"Próximos 90 días":90,"Próximos 30 días":30,"Próximos 60 días":60,"Próximos 180 días":180}
    def matches(r):
        days=days_by_id[r["id"]]
        if location and (r["area"],r["center"],r["warehouse"])!=location:return False
        if search not in " ".join((r["code"],r["name"],r["lot"])).casefold():return False
        if horizon=="Vencidos / vencen hoy":return days<=0
        if horizon=="Todos los vigentes":return days>0
        return 0<days<=limits[horizon]
    rows=lot_rows(sorted([r for r in subset if matches(r)],key=lambda r:r["expiry"]))
    if not all_rows:
        st.info("Aún no hay existencias con caducidad registradas. Almacén debe capturar los lotes y su saldo; Marketing puede registrar sus recepciones.")
    else:display(rows)
    download(rows,"productos_caducidad","exp_download")
    st.caption("Para aprovechar un lote del almacén de origen, crea una solicitud en «Nueva solicitud» e indica el lote sugerido en observaciones. No se reserva ni se garantiza ese lote hasta que Almacén confirme el surtido.")
