"""Consultas y captura de inventario para las dos áreas."""
from datetime import datetime, timedelta
import hashlib
import streamlit as st
from db import today, TZ, BusinessError
from stock import Stock
from solicitudes_unificadas import PRODUCTS, warehouse_name
from reportes import local_time
from inventario_marketing import (display, download, display_codes, lot_label, inventory_summary,
    operation_id, batch_operation, operation, registry_label)
from inventory_operations import location_for

def location_label(loc):
    area,center,wh=loc
    return f"Marketing · {wh}" if area=="Marketing" else f"Productos · {warehouse_name(PRODUCTS,center,wh)}"

def _movement_line(source,stamp,action,reference,origin,dest,sap,promo,name,lot,expiry,quantity,before,after,to_before,to_after,user,note,folio="",destination_text=""):
    return {"_source":source,"_timestamp":stamp,"N.º movimiento":"","Fecha":local_time(stamp),"Movimiento":action,
        "Almacén de origen":location_label(origin) if origin else "No registrado / externo",
        "Almacén de destino":location_label(dest) if dest else destination_text or ("No aplica (arqueo)" if action=="Arqueo / conteo" else "No registrado / externo"),
        "Piezas / variación":quantity,"Artículo":name,"SAP":sap,"Código promocional":promo,"Lote":lot or "Sin lote","Caducidad":expiry,
        "Folio relacionado":folio,"Referencia":reference,
        "Saldo anterior (origen)":before,"Saldo posterior (origen)":after,
        "Saldo anterior (destino)":to_before,"Saldo posterior (destino)":to_after,"Responsable":user,"Observaciones":note}

def movement_data(ops,workflow,user,area_filter=None):
    stock=ops.stock
    data=[]
    for area in ("Marketing","Almacén"):
        if area_filter and area_filter!=area:continue
        for r in stock.history(user,area):
            loc=(area,r["center"],r["warehouse"]);codes=display_codes(r)
            entry=r["action"]=="Entrada"
            data.append(_movement_line(("stock",r["id"]),r["created_at"],"Arqueo / conteo" if r["action"]=="Conteo" else r["action"],
                r["reference"],None if entry else loc,loc if entry else None,codes["SAP"],codes["Código promocional"],
                r["name"],r["lot"],r["expiry"],r["delta"],
                None if entry else r["balance"]-r["delta"],None if entry else r["balance"],
                r["balance"]-r["delta"] if entry else None,r["balance"] if entry else None,r["actor_name"],
                " · ".join(x for x in [r["reason"],r["note"]] if x)))
    for r in ops.transfers(user):
        origin=(r["origin_area"],r["origin_center"],r["origin_warehouse"])
        dest=(r["destination_area"],r["destination_center"],r["destination_warehouse"])
        if area_filter and area_filter not in (origin[0],dest[0]):continue
        data.append(_movement_line(("transfer",r["id"]),r["created_at"],"Transferencia",r["reference"],origin,dest,
            r["sap"],r["promo_code"],r["name"],r["lot"],r["expiry"],r["qty"],r["origin_before"],r["origin_after"],
            r["destination_before"],r["destination_after"],r["actor_name"],r["note"],folio=r["folio"]))
    if area_filter!="Marketing" and workflow:
        for d in workflow.deliveries(user):
            if d["area"]!=PRODUCTS:continue
            data.append(_movement_line(("delivery",d["delivery_id"]),d["created_at"],"Salida por solicitud","",
                ("Almacén",d["center_label"],d["almacen"]),None,d["actual_sap"],"",d["producto"],d["lot"],d["expiry"],-d["qty"],
                None,None,None,None,d["actor_name"],"Salida registrada en folios; no modifica automáticamente el conteo. "+(d["note"] or ""),
                folio=d["folio"],destination_text=("Entrega a: "+d["destination"]) if d.get("destination") else "No registrado / externo"))
    numbers=ops.movement_numbers(user)
    for r in data:r["N.º movimiento"]=numbers[r["_source"]]
    return sorted(data,key=lambda r:(r["_timestamp"],r["N.º movimiento"]),reverse=True)

def group_movements(rows):
    """A transfer has one number and one row in the summary, with its complete lot detail."""
    groups={}
    for r in rows:groups.setdefault(r["N.º movimiento"],[]).append(r)
    return groups

def movement_summary(groups):
    summaries=[]
    for number,rows in groups.items():
        first=rows[0]
        summaries.append({k:first[k] for k in ("N.º movimiento","Fecha","Movimiento","Almacén de origen","Almacén de destino")}|{
            "Piezas / variación":sum(r["Piezas / variación"] for r in rows),
            "Artículo":first["Artículo"] if len(rows)==1 else f"{len(rows)} partidas / lotes",
            "Partidas":len(rows),"Folio relacionado":first["Folio relacionado"],"Referencia":first["Referencia"],"Responsable":first["Responsable"]})
    return summaries

def movement_view(ops,workflow,user,area_filter=None,only_counts=False):
    st.caption("Cada movimiento tiene un número permanente. Un traspaso aparece una sola vez, con su almacén de origen y destino.")
    key="inv_mov_v10_"+(area_filter or "all")+("_counts" if only_counts else "")
    data=movement_data(ops,workflow,user,area_filter)
    if only_counts:data=[r for r in data if r["Movimiento"]=="Arqueo / conteo"]
    a,b,c=st.columns([1,1,2])
    start=a.date_input("Desde",today()-timedelta(days=90),format="DD/MM/YYYY",key=key+"_start")
    end=b.date_input("Hasta",today(),format="DD/MM/YYYY",key=key+"_end")
    types=sorted({r["Movimiento"] for r in data})
    selected=c.multiselect("Tipo de movimiento",types,default=types,key=key+"_types")
    d,e=st.columns(2)
    origins=sorted({r["Almacén de origen"] for r in data})
    destinations=sorted({r["Almacén de destino"] for r in data})
    origin=d.selectbox("Filtrar origen",["Todos"]+origins,key=key+"_origin")
    dest=e.selectbox("Filtrar destino",["Todos"]+destinations,key=key+"_dest")
    search=st.text_input("Buscar número de movimiento, folio, SAP, artículo, lote o referencia",key=key+"_search").strip().casefold()
    if start>end:st.warning("La fecha inicial no puede ser posterior a la final.");return
    eligible=[r for r in data if r["Movimiento"] in selected and start<=datetime.fromisoformat(r["_timestamp"]).astimezone(TZ).date()<=end
              and (origin=="Todos" or r["Almacén de origen"]==origin)
              and (dest=="Todos" or r["Almacén de destino"]==dest)]
    groups=group_movements(eligible)
    if search:
        groups={num:rs for num,rs in groups.items() if any(search in " ".join(str(v) for k,v in r.items() if not k.startswith("_")).casefold() for r in rs)}
    rows=[{k:v for k,v in r.items() if not k.startswith("_")} for rs in groups.values() for r in rs]
    summary=movement_summary(groups)
    a,b,c=st.columns(3)
    a.metric("Movimientos",len(groups))
    b.metric("Traspasos",sum(r["Movimiento"]=="Transferencia" for r in summary))
    c.metric("Partidas / lotes",len(rows))
    display(summary)
    download(rows,"movimientos_inventario_detalle",key+"_download")
    if not groups:return
    selected_num=st.selectbox("Ver detalle de un movimiento",list(groups),index=None,
        format_func=lambda num:f"{num} · {groups[num][0]['Movimiento']} · {groups[num][0]['Almacén de origen']} → {groups[num][0]['Almacén de destino']}",key=key+"_detail")
    if selected_num:
        lot_details=groups[selected_num];first=lot_details[0]
        with st.container(border=True):
            st.subheader(selected_num+" · "+first["Movimiento"])
            x,y,z=st.columns([4,1,4])
            x.caption("Origen");x.write("**"+first["Almacén de origen"]+"**")
            if first["Movimiento"]=="Transferencia":y.markdown("### →")
            z.caption("Destino");z.write("**"+first["Almacén de destino"]+"**")
            st.caption(f"Fecha: {first['Fecha']} · Responsable: {first['Responsable']}")
            st.write("**Folio relacionado:** "+(first["Folio relacionado"] or "No aplica"))
            st.write("**Referencia:** "+(first["Referencia"] or "Sin referencia"))
            fields=["Artículo","SAP","Código promocional","Lote","Caducidad","Piezas / variación","Saldo anterior (origen)","Saldo posterior (origen)","Saldo anterior (destino)","Saldo posterior (destino)","Observaciones"]
            display([{k:r[k] for k in fields} for r in lot_details])

def transfer_view(ops,user,catalog):
    stock=ops.stock
    st.subheader("Transferencia entre almacenes")
    st.caption("Registra un traslado físico confirmado entre dos ubicaciones. No lo registres otra vez como entrada o salida ni como surtido de una solicitud.")
    options=ops.locations(user,catalog)
    if user["role"]=="Marketing":options=[l for l in options if l[0]=="Marketing"]
    if len(options)<2:st.info("Se necesitan dos ubicaciones activas.");return
    a,b=st.columns(2)
    origin=a.selectbox("Almacén de origen",options,index=None,format_func=location_label,key="transfer_origin")
    if origin is None:return
    dest=b.selectbox("Almacén de destino",[l for l in options if l!=origin],index=None,format_func=location_label,key="transfer_dest_"+str(origin))
    if dest is None:return
    lots={r["id"]:r for r in stock.lots(user,origin[0]) if location_for(r)==origin and r["quantity"]>0
          and (not r["expiry"] or r["expiry"]>today().isoformat())
          and (dest[0]!="Almacén" or bool(display_codes(r)["SAP"]))}
    if not lots:st.info("No existen lotes vigentes registrados con saldo en el origen.");return
    if "Almacén" in (origin[0],dest[0]):
        st.info("Se requieren conteos actualizados y el mismo SAP/presentación en el destino. Para cruzar a Marketing, el producto debe estar vinculado en su catálogo.")
    selected=st.multiselect("Artículos y lotes",list(lots),format_func=lambda k:lot_label(lots[k]),max_selections=100,
                            key="transfer_lots_"+hashlib.sha256(repr((origin,dest)).encode()).hexdigest())
    if not selected:return
    prefix="transfer_"+hashlib.sha256(repr((origin,dest,selected)).encode()).hexdigest()
    opid=operation_id(prefix)
    with st.form("transfer_form_"+opid):
        items=[]
        for lid in selected:
            row=lots[lid]
            x,y=st.columns([3,1])
            x.write(lot_label(row))
            x.caption("Caducidad: "+(row["expiry"] or "No aplica"))
            qty=y.number_input("Piezas a transferir",min_value=1,max_value=min(1000000,row["quantity"]),value=1,step=1,key=opid+lid)
            items.append((lid,qty))
        ref=st.text_input("Referencia del traslado *",max_chars=300)
        note=st.text_area("Observaciones",max_chars=1000)
        confirm=st.checkbox("Confirmo traslado y recepción física, saldo del origen, lote, caducidad y liberación correspondiente.")
        submitted=st.form_submit_button("Registrar transferencia",type="primary")
    if submitted:
        if not confirm:st.warning("Confirma el traslado físico y la recepción.")
        else:batch_operation(prefix,lambda op:ops.transfer(user,origin,dest,items,ref,note,op),
            lambda r:f"{r['movement_number']} · Transferencia {r['folio']} registrada: {r['partidas']} partidas y {r['piezas']:,} piezas.")

def recount_view(ops,user,catalog,workflow):
    st.subheader("Arqueo / conteo físico")
    st.caption("Ajusta la existencia registrada al total comprobado físicamente. La diferencia queda en la bitácora; no es una transferencia.")
    options=ops.locations(user,catalog)
    if user["role"]=="Marketing":options=[l for l in options if l[0]=="Marketing"]
    loc=st.selectbox("Almacén",options,index=None,format_func=location_label,key="recount_loc") if options else None
    if loc:
        rows={r["id"]:r for r in ops.stock.lots(user,loc[0]) if location_for(r)==loc}
        if not rows:
            st.info("No existen lotes registrados. Captura el primer conteo de productos en Almacén de productos → Próximos a caducar, o la primera recepción en Marketing.")
        else:
            lid=st.selectbox("Artículo y lote",list(rows),format_func=lambda k:lot_label(rows[k]),index=None,key="recount_lot_"+str(loc))
            if lid:
                row=rows[lid]
                prefix="recount_"+lid;opid=operation_id(prefix)
                st.metric("Saldo registrado",row["quantity"])
                with st.form("recount_form_"+opid):
                    qty=st.number_input("Total de piezas físicamente contadas",min_value=0,max_value=1000000,value=min(1000000,row["quantity"]),step=1)
                    ref=st.text_input("Referencia del arqueo *",max_chars=300)
                    note=st.text_area("Observaciones / motivo de diferencia",max_chars=1000)
                    confirm=st.checkbox("Confirmo que es el saldo físico TOTAL de este lote, no la diferencia.")
                    ok=st.form_submit_button("Guardar arqueo",type="primary")
                if ok:
                    if not confirm:st.warning("Confirma el conteo físico.")
                    else:operation(prefix,lambda op:ops.recount(user,lid,qty,ref,note,op),"Arqueo registrado.")
    with st.expander("Historial de arqueos"):
        movement_view(ops,workflow,user,only_counts=True)

def active_products(ops,user,catalog):
    lots=ops.stock.lots(user)
    registry=ops.stock.registry(user)
    grouped={}
    for (center,wh,sap),x in catalog.items():grouped.setdefault((sap,x["producto"]),[]).append((center,wh))
    a,b=st.columns(2);a.metric("SAP activos en catálogo de productos",len({k[0] for k in grouped}));b.metric("Artículos registrados en Marketing",len(registry))
    area=st.radio("Catálogo",["Almacén de productos","Almacén de Marketing"],horizontal=True,key="inv_active_catalog")
    search=st.text_input("Buscar código o nombre",key="inv_active_search").strip().casefold()
    if area=="Almacén de productos":
        rows=[]
        for (sap,name),locs in sorted(grouped.items()):
            matching=[r for r in lots if r["area"]=="Almacén" and r["code"]==sap and r["name"]==name and (r["center"],r["warehouse"]) in locs]
            rows.append({"SAP":sap,"Producto":name,"Almacenes activos":", ".join(warehouse_name(PRODUCTS,*k) for k in sorted(locs)),
                         "Piezas registradas":sum(r["quantity"] for r in matching) if matching else None,"Estado":"Activo"})
        st.caption("Activo significa que pertenece al catálogo SAP vigente; no garantiza existencia.")
    else:
        rows=[]
        for r in registry:
            matching=[x for x in lots if x["area"]=="Marketing" and x["registry_number"]==r["number"] and x["warehouse"] in ops.stock.warehouses]
            rows.append({"SAP":r["sap"] if r["promo_number"] is None else "","Código promocional":Stock.internal_number(r["promo_number"]) if r["promo_number"] is not None else "",
                         "Artículo":r["name"],"Tipo":r["item_type"],"Piezas registradas":sum(x["quantity"] for x in matching) if matching else None,
                         "Estado":"Registrado" if r["sap"] or r["promo_number"] is not None else "Pendiente SAP"})
        st.caption("Marketing incluye productos y promocionales registrados; los productos sin SAP vinculado no están habilitados para solicitar.")
    rows=[r for r in rows if not search or search in " ".join(str(v) for v in r.values()).casefold()]
    display(rows);download(rows,"productos_activos","inv_active_products_download")

def active_warehouses(ops,user,catalog):
    locations=ops.locations(user,catalog);lots=ops.stock.lots(user)
    a,b=st.columns(2);a.metric("Almacenes activos de productos",sum(k[0]=="Almacén" for k in locations));b.metric("Almacenes activos de Marketing",sum(k[0]=="Marketing" for k in locations))
    rows=[]
    for loc in locations:
        matched=[r for r in lots if location_for(r)==loc]
        rows.append({"Almacén":location_label(loc),"Estado":"Activo","Lotes con registro":len(matched),
                     "Piezas registradas":sum(r["quantity"] for r in matched) if matched else None,
                     "Último registro":local_time(max(r["updated_at"] for r in matched)) if matched else "Sin registro"})
    display(rows);download(rows,"almacenes_activos","inv_active_warehouses_download")
    st.caption("Las ubicaciones de productos proceden del catálogo SAP; Marketing conserva las ubicaciones habilitadas en Secrets. Los registros históricos se mantienen aunque una ubicación deje de estar activa.")

def inventory_view(ops,workflow,user,catalog):
    st.title("Inventarios y movimientos")
    selected=st.radio("Consulta / operación",["Resumen de existencias","Productos activos","Almacenes activos","Movimientos","Transferencias","Arqueos"],
        horizontal=True,key="inventory_operation_v8")
    if selected=="Resumen de existencias":inventory_summary(ops.stock,user,catalog)
    elif selected=="Productos activos":active_products(ops,user,catalog)
    elif selected=="Almacenes activos":active_warehouses(ops,user,catalog)
    elif selected=="Movimientos":movement_view(ops,workflow,user)
    elif selected=="Transferencias":transfer_view(ops,user,catalog)
    else:recount_view(ops,user,catalog,workflow)
