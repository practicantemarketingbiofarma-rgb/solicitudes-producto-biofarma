"""Separate interface for procurement under the same private Streamlit login."""
from datetime import date,timedelta
from decimal import Decimal
from io import BytesIO
import hashlib
import streamlit as st
from openpyxl import Workbook
from openpyxl.styles import Font,PatternFill
from openpyxl.utils import get_column_letter
from db import BusinessError,today,ident
from stock import Stock
from reportes import local_time
from inventario_marketing import display,download,registry_label
from gestion_proveedores import (CURRENCIES,DOCUMENT_TYPES,amount_text,age,xml_metadata,timestamp_day,MAX_PDF,MAX_XML)

def opid(key):
    k="gi_op_"+key
    if k not in st.session_state:st.session_state[k]=ident()
    return st.session_state[k]

def saved(message,key=None):
    if key:st.session_state.pop("gi_op_"+key,None)
    st.session_state["gi_flash"]=message
    st.rerun()

def action(callback,message,key=None):
    try:r=callback()
    except BusinessError as e:st.error(str(e))
    except Exception:st.error("No se pudo confirmar la operación. Consulta el historial antes de volver a intentar.")
    else:saved(message(r) if callable(message) else message,key)

def order_status(o):
    states=[]
    if o["pending_receipt"]:states.append("Recepción pendiente")
    if o["unmatched_receipts"]:states.append("Recepción sin factura asociada")
    if o["pending_sap"]:states.append("Factura pendiente SAP")
    if not states:
        states.append("Documentado / SAP confirmado" if o["invoices"] else "Sin factura registrada")
    return " · ".join(states)

def invoice_status(i):
    return "Anulada internamente" if i["voided"] else ("Vinculada manualmente" if i["sap_doc"] else "Pendiente SAP")
def severity(days,warning,critical):
    return "🔴 Prioritaria" if days>critical else ("🟠 Vencida" if days>warning else "🟡 Pendiente")
def order_label(o):
    return f"{o['folio']} · {o['supplier_name']} · {o['title']}"
def invoice_label(i):
    return f"{i['folio']} · {i['supplier_name']} · {i['invoice_number']} · {i['currency']} {amount_text(i['amount_minor'])}"
def receipt_code(r):
    return Stock.internal_number(r["promo_number"]) if r["promo_number"] is not None else r["sap"]
def receipt_label(r):
    return f"{timestamp_day(r['created_at'])} · {receipt_code(r)} · {r['name']} · {r['qty']:,} pzas · {r['warehouse']} · {r['reference']}"
def invoice_rows(rows):
    return [{"Folio":i["folio"],"Expediente":i["order_folio"],"Proveedor":i["supplier_name"],"Serie / folio":i["invoice_number"],
             "UUID":i["uuid"] or "","Emisión":i["issue_date"],"Recepción factura":i["received_date"],"Moneda":i["currency"],
             "Importe":float(Decimal(i["amount_minor"])/100),"Responsable":i["responsible"],"PDF":"Sí" if i["has_pdf"] else "No",
             "XML":"Sí" if i["has_xml"] else "No","Recepciones asociadas":i["receipt_count"],"Estado":invoice_status(i),
             "Empresa SAP":i["sap_company"] or "","Tipo SAP":i["sap_type"] or "","Documento SAP":i["sap_doc"] or "",
             "Fecha SAP":i["sap_date"] or "","Confirmó":i["linked_by"] or "","Confirmación":local_time(i["linked_at"]) if i["linked_at"] else ""}
            for i in rows]
def order_rows(rows):
    return [{"Folio":o["folio"],"Proveedor":o["supplier_name"],"Concepto":o["title"],"Referencia OC":o["external_ref"],
             "Responsable":o["responsible"],"Entrega prevista":o["expected_date"] or "",
             "Piezas previstas":o["ordered"],"Piezas recibidas":o["received"],"Piezas pendientes":o["pending_receipt"],
             "Facturas":o["invoices"],"Recepciones sin factura":o["unmatched_receipts"],"Facturas pendientes SAP":o["pending_sap"],
             "Estado":order_status(o),"Registro":local_time(o["created_at"])} for o in rows]
def receipt_rows(data):
    return [{"Fecha":local_time(r["created_at"]),"SAP / Código promocional":receipt_code(r),"Artículo":r["name"],"Piezas":r["qty"],
             "Almacén":r["warehouse"],"Lote":r["lot"],"Caducidad":r["expiry"],"Referencia inventario":r["reference"],
             "Registró":r["actor_name"],"Factura asociada":"Sí" if r["invoice_id"] else "No"} for r in data]
def supplier_rows(rows):
    return [{"Proveedor":r["name"],"RFC":r["rfc"],"Código SAP proveedor":r["sap_code"],"Correo":r["email"],
             "Estado":"Activo" if r["active"] else "Inactivo"} for r in rows]

def alert_data(service,user,orders,invoices,warning,critical):
    rows=[]
    for i in invoices:
        if i["voided"] or i["sap_doc"]:continue
        days=age(i["received_date"])
        rows.append({"Prioridad":severity(days,warning,critical),"Tipo":"Factura pendiente de vincular SAP","Folio":i["folio"],
                     "Expediente":i["order_folio"],"Proveedor":i["supplier_name"],"Referencia":i["invoice_number"],"Responsable":i["responsible"],
                     "Desde":i["received_date"],"Días":days,"Moneda":i["currency"],"Importe":float(Decimal(i["amount_minor"])/100)})
    for o in orders:
        if o["unmatched_receipts"]:
            pending=[r for r in service.receipts(user,o["id"]) if not r["invoice_id"]]
            if pending:
                first=min(timestamp_day(r["created_at"]) for r in pending)
                days=age(first)
                rows.append({"Prioridad":"⚪ Sin factura asociada","Tipo":"Recepción sin factura asociada","Folio":o["folio"],
                             "Expediente":o["folio"],"Proveedor":o["supplier_name"],"Referencia":f"{len(pending)} recepciones","Responsable":o["responsible"],
                             "Desde":first,"Días":days,"Moneda":"","Importe":None})
        if o["pending_receipt"] and o["expected_date"] and o["expected_date"]<today().isoformat():
            days=age(o["expected_date"])
            rows.append({"Prioridad":severity(days,warning,critical),"Tipo":"Entrega atrasada","Folio":o["folio"],"Expediente":o["folio"],
                         "Proveedor":o["supplier_name"],"Referencia":f"{o['pending_receipt']} pzas pendientes","Responsable":o["responsible"],
                         "Desde":o["expected_date"],"Días":days,"Moneda":"","Importe":None})
    return sorted(rows,key=lambda r:(r["Tipo"]!="Factura pendiente de vincular SAP",-r["Días"],r["Folio"]))

def summary_view(service,user,orders,invoices,alerts,warning,critical):
    st.title("Gestión de proveedores y control de facturación")
    st.caption("Seguimiento de compras, recepciones y vinculación documental con SAP.")
    pending=[i for i in invoices if not i["sap_doc"]]
    ready=[i for i in invoices if i["sap_doc"]]
    a,b,c,d=st.columns(4)
    a.metric("Expedientes de compra",len(orders))
    b.metric("Facturas recibidas",len(invoices))
    c.metric("Pendientes de vincular SAP",len(pending))
    d.metric("Vinculadas manualmente",len(ready))
    e,f,g=st.columns(3)
    e.metric("Recepciones sin factura",sum(o["unmatched_receipts"] for o in orders))
    f.metric("Facturas prioritarias",sum(age(i["received_date"])>critical for i in pending))
    g.metric("Cumplimiento de vinculación",f"{len(ready)/len(invoices):.0%}" if invoices else "Sin facturas")
    st.subheader("Importe pendiente de vincular")
    by_cur={cur:sum(i["amount_minor"] for i in pending if i["currency"]==cur) for cur in {i["currency"] for i in pending}}
    if by_cur:
        cols=st.columns(min(4,len(by_cur)))
        for col,(currency,value) in zip(cols,sorted(by_cur.items())):col.metric(currency,amount_text(value))
    else:st.info("No hay importes pendientes registrados.")
    st.caption("Se muestran los importes por moneda, sin conversión ni suma entre monedas.")
    st.subheader("Alertas que requieren atención")
    display(alerts[:25])
    st.subheader("Compras recientes")
    display(order_rows(orders[:15]))

def providers_view(service,user):
    st.title("Proveedores")
    rows=service.suppliers(user)
    a,b=st.columns(2);a.metric("Proveedores activos",sum(r["active"] for r in rows));b.metric("Inactivos",sum(not r["active"] for r in rows))
    view=st.radio("Operación",["Consultar","Agregar proveedor","Editar proveedor"],horizontal=True,key="gi_provider_view")
    if view=="Consultar":
        search=st.text_input("Buscar proveedor, RFC o código SAP",key="gi_provider_search").casefold()
        filtered=[r for r in supplier_rows(rows) if search in " ".join(r.values()).casefold()]
        display(filtered);download(filtered,"proveedores","gi_providers_xls")
    elif view=="Agregar proveedor":
        operation=opid("provider")
        with st.form("gi_supplier_"+operation):
            name=st.text_input("Nombre o razón social *",max_chars=200)
            rfc=st.text_input("RFC (opcional)",max_chars=20)
            code=st.text_input("Código de proveedor SAP (si existe)",max_chars=100)
            email=st.text_input("Correo de contacto (opcional)",max_chars=254)
            ok=st.form_submit_button("Guardar proveedor",type="primary")
        if ok:action(lambda:service.add_supplier(user,operation,name,rfc,code,email),"Proveedor registrado.","provider")
    else:
        options={r["id"]:r for r in rows}
        selected=st.selectbox("Proveedor",list(options),index=None,format_func=lambda i:options[i]["name"],key="gi_edit_supplier") if options else None
        if not selected:return
        r=options[selected]
        with st.form("gi_edit_"+selected):
            name=st.text_input("Nombre o razón social",value=r["name"],max_chars=200)
            rfc=st.text_input("RFC",value=r["rfc"],max_chars=20)
            code=st.text_input("Código de proveedor SAP",value=r["sap_code"],max_chars=100)
            email=st.text_input("Correo de contacto",value=r["email"],max_chars=254)
            active=st.checkbox("Proveedor activo",value=bool(r["active"]),disabled=user["role"]!="Administrador")
            ok=st.form_submit_button("Guardar cambios")
        if ok:action(lambda:service.edit_supplier(user,selected,name,rfc,code,email,active),"Proveedor actualizado.")

def purchases_view(service,user,orders,users):
    st.title("Compras y recepciones")
    view=st.radio("Operación",["Expedientes","Nuevo expediente"],horizontal=True,key="gi_order_view")
    allowed=service.responsible_users(user,users)
    if view=="Nuevo expediente":
        st.caption("Registra una compra prevista o una compra que ya recibiste. No crea documentos en SAP ni modifica existencias.")
        suppliers={r["id"]:r for r in service.suppliers(user) if r["active"]}
        catalog={r["number"]:r for r in service.catalog(user)}
        if not suppliers:st.info("Primero registra el proveedor.");return
        if not catalog:st.info("El catálogo de Marketing no tiene artículos con código válido.");return
        supplier=st.selectbox("Proveedor",list(suppliers),index=None,format_func=lambda k:suppliers[k]["name"],key="gi_new_order_supplier")
        selected=st.multiselect("Productos y promocionales del catálogo de Marketing",list(catalog),format_func=lambda n:registry_label(catalog[n]),
                                max_selections=100,key="gi_order_items")
        operation=opid("order")
        if not supplier or not selected:return
        with st.form("gi_order_"+operation):
            title=st.text_input("Proyecto, campaña o concepto *",max_chars=250)
            ext=st.text_input("Número de orden de compra / referencia (opcional)",max_chars=150)
            responsible=st.selectbox("Responsable",list(allowed),index=list(allowed).index(user["email"]),format_func=lambda k:allowed[k]["name"]+" · "+k)
            expected=st.date_input("Fecha prevista de entrega (opcional)",value=None,format="DD/MM/YYYY")
            items=[]
            for n in selected:
                a,b=st.columns([3,1]);a.write(registry_label(catalog[n]))
                qty=b.number_input("Piezas previstas",min_value=1,max_value=1000000,value=1,step=1,key="gi_order_qty_"+operation+str(n))
                items.append((n,qty))
            note=st.text_area("Observaciones",max_chars=1000)
            ok=st.form_submit_button("Crear expediente",type="primary")
        if ok:action(lambda:service.create_order(user,operation,supplier,title,ext,responsible,expected,note,items,users),
                     lambda folio:f"Expediente {folio} creado.","order")
        return
    search=st.text_input("Buscar folio, proveedor, referencia o proyecto",key="gi_order_search").casefold()
    filtered=[o for o in orders if search in " ".join(str(o[k]) for k in ("folio","supplier_name","title","external_ref","responsible")).casefold()]
    display(order_rows(filtered))
    options={o["id"]:o for o in filtered}
    oid=st.selectbox("Abrir expediente",list(options),index=None,format_func=lambda k:order_label(options[k]),key="gi_open_order") if options else None
    if not oid:return
    o=options[oid]
    st.subheader(o["folio"]);st.write(o["title"]);st.caption(order_status(o))
    items=service.items(user,oid)
    display([{"SAP":r["sap"],"Código promocional":r["promo_code"],"Artículo":r["name"],"Previstas":r["qty"],"Recibidas":r["received"],
              "Pendientes":max(0,r["qty"]-r["received"]),"Excedente":max(0,r["received"]-r["qty"])} for r in items])
    st.subheader("Recepciones del inventario vinculadas")
    receipts=service.receipts(user,oid)
    display(receipt_rows(receipts))
    with st.expander("Vincular recepción existente",expanded=True):
        st.caption("Selecciona la entrada física previamente registrada en el almacén de Marketing. No genera otra entrada.")
        nrs={r["registry_number"] for r in items}
        available={r["movement_id"]:r for r in service.receipts(user) if r["registry_number"] in nrs}
        chosen=st.multiselect("Entradas disponibles",list(available),format_func=lambda k:receipt_label(available[k]),max_selections=100,
                             key="gi_link_receipts_"+oid)
        confirm=st.checkbox("Confirmo que las recepciones corresponden a este proveedor y compra.",key="gi_link_confirm_"+oid)
        if st.button("Vincular recepciones",disabled=not chosen or not confirm,key="gi_link_receipts_button_"+oid,type="primary"):
            action(lambda:service.link_receipts(user,oid,chosen),"Recepciones vinculadas correctamente.")
        if not available:st.info("No hay entradas sin vincular para estos artículos. Registra la recepción en inventarios si aún falta.")
    if user["role"]=="Administrador":
        with st.expander("Corregir una recepción vinculada"):
            correct={r["movement_id"]:r for r in receipts if not r["invoice_id"]}
            mid=st.selectbox("Recepción",list(correct),index=None,format_func=lambda k:receipt_label(correct[k]),key="gi_unlink_"+oid) if correct else None
            if mid:
                with st.form("gi_unlink_r_"+mid):
                    reason=st.text_input("Motivo *",max_chars=300)
                    ok=st.form_submit_button("Desvincular recepción")
                if ok:action(lambda:service.unlink_receipt(user,oid,mid,reason),"Recepción desvinculada del expediente; inventario intacto.")
    with st.expander("Reasignar responsable"):
        with st.form("gi_assign_"+oid):
            resp=st.selectbox("Responsable",list(allowed),index=list(allowed).index(o["responsible"]) if o["responsible"] in allowed else 0,format_func=lambda k:allowed[k]["name"]+" · "+k)
            ok=st.form_submit_button("Guardar responsable")
        if ok:action(lambda:service.set_responsible(user,oid,resp,users),"Responsable actualizado.")
    st.subheader("Facturas del expediente")
    display(invoice_rows(service.invoices(user,oid)))

def capture_invoice(service,user,orders):
    if not orders:st.info("Primero crea un expediente de compra.");return
    omap={o["id"]:o for o in orders}
    oid=st.selectbox("Expediente de compra",list(omap),index=None,format_func=lambda k:order_label(omap[k]),key="gi_new_invoice_order")
    if not oid:return
    operation=opid("invoice")
    a,b=st.columns(2)
    pdf=a.file_uploader("Factura PDF (hasta 8 MiB)",type=["pdf"],key="gi_invoice_pdf_"+operation)
    xml=b.file_uploader("XML (hasta 2 MiB; opcional si adjuntas PDF)",type=["xml"],key="gi_invoice_xml_"+operation)
    raw_pdf=pdf.getvalue() if pdf is not None else None;raw_xml=xml.getvalue() if xml is not None else None
    if raw_pdf is not None and len(raw_pdf)>MAX_PDF:st.error("El PDF excede 8 MiB.");return
    meta=None
    if raw_xml is not None:
        try:meta=xml_metadata(raw_xml)
        except BusinessError as e:st.error(str(e));return
        if meta["issue_date"]>today():st.error("La fecha de emisión del XML es posterior a hoy.");return
        st.info(f"Datos leídos del XML: {meta['number']} · RFC emisor {meta['rfc']} · {meta['currency']} {amount_text(meta['amount_minor'])}. Confirma los datos; no es una validación fiscal.")
    receipt_opts={r["movement_id"]:r for r in service.receipts(user,oid) if not r["invoice_id"]}
    suffix=hashlib.sha256((meta["uuid"] if meta else "manual").encode()).hexdigest()[:12]
    with st.form("gi_invoice_"+operation+suffix+oid):
        a,b=st.columns(2)
        number=a.text_input("Serie / folio de factura o UUID *",value=meta["number"] if meta else "",max_chars=200)
        uuid=b.text_input("UUID fiscal (opcional sin XML)",value=meta["uuid"] if meta else "",max_chars=36)
        issue=a.date_input("Fecha de emisión",value=meta["issue_date"] if meta else today(),max_value=today(),format="DD/MM/YYYY")
        received=b.date_input("Fecha en que recibiste la factura",value=today(),max_value=today(),format="DD/MM/YYYY")
        currency=a.selectbox("Moneda",CURRENCIES,index=CURRENCIES.index(meta["currency"]) if meta else 0)
        amount=b.text_input("Importe total * (sin comas)",value=f"{Decimal(meta['amount_minor'])/100:.2f}" if meta else "",max_chars=30)
        ids=st.multiselect("Recepciones que ampara esta factura (opcional)",list(receipt_opts),format_func=lambda k:receipt_label(receipt_opts[k]),max_selections=100)
        note=st.text_area("Observaciones",max_chars=1000)
        confirm=st.checkbox("Confirmo los datos del proveedor, la factura y los documentos adjuntos.")
        ok=st.form_submit_button("Guardar factura privada",type="primary")
    if ok:
        if not confirm:st.warning("Confirma los datos.")
        else:action(lambda:service.add_invoice(user,operation,oid,number,uuid,issue,received,amount,currency,raw_pdf,raw_xml,ids,note),
                    lambda folio:f"Factura {folio} guardada. Alerta pendiente de vincular SAP.","invoice")

def sap_form(service,user,i,config):
    st.subheader("Confirmación de vinculación SAP")
    st.caption("Registra el documento que ya existe en SAP. Este paso no crea, contabiliza, consulta ni valida archivos en SAP HANA.")
    with st.form("gi_sap_"+i["id"]):
        company=st.text_input("Empresa / sociedad SAP *",value=str(config.get("gestion_sap_company","")),max_chars=150)
        doctype=st.selectbox("Tipo de documento",DOCUMENT_TYPES)
        doc=st.text_input("Número de documento SAP *",max_chars=100)
        d=st.date_input("Fecha del documento SAP",value=today(),max_value=today(),format="DD/MM/YYYY")
        confirmed=st.checkbox("Verifiqué el documento en SAP y corresponde a esta factura de proveedor.")
        ok=st.form_submit_button("Confirmar vinculación",type="primary")
    if ok:
        if not confirmed:st.warning("Confirma la verificación manual en SAP.")
        else:action(lambda:service.link_sap(user,i["id"],company,doctype,doc,d),"Vinculación SAP registrada manualmente. La alerta queda resuelta.")
def invoice_detail(service,user,i,config,only_sap=False):
    st.subheader(i["folio"]+" · "+invoice_status(i))
    st.write(f"**Proveedor:** {i['supplier_name']}  ·  **Factura:** {i['invoice_number']}  ·  **Importe:** {i['currency']} {amount_text(i['amount_minor'])}")
    st.caption(f"Expediente: {i['order_folio']} · Responsable: {i['responsible']} · Recibida: {i['received_date']}")
    if i["uuid"]:st.text("UUID: "+i["uuid"])
    if i["note"]:st.write(i["note"])
    if i["sap_doc"]:st.success(f"Documento SAP confirmado: {i['sap_company']} · {i['sap_type']} · {i['sap_doc']} · {i['sap_date']}")
    if not only_sap:
        st.subheader("Descargar documentos")
        for file in service.files(user,i["id"]):
            fname,raw=service.file_bytes(user,i["id"],file["kind"])
            st.download_button(f"Descargar {file['kind']} · {file['bytes_count']/1024:,.0f} KiB",raw,file_name=fname,
                mime="application/pdf" if file["kind"]=="PDF" else "application/xml",key="gi_dl_"+i["id"]+file["kind"])
    if i["voided"]:st.warning("Registro anulado internamente; conservado para auditoría.");return
    if not only_sap:
        linked=[r for r in service.receipts(user,i["order_id"]) if r["invoice_id"]==i["id"]]
        st.subheader("Recepciones amparadas")
        display(receipt_rows(linked))
        with st.expander("Asociar otras recepciones de este expediente"):
            available={r["movement_id"]:r for r in service.receipts(user,i["order_id"]) if not r["invoice_id"]}
            ids=st.multiselect("Recepciones sin factura asociada",list(available),format_func=lambda k:receipt_label(available[k]),
                               max_selections=100,key="gi_inv_match_"+i["id"])
            if st.button("Asociar a factura",disabled=not ids,key="gi_inv_match_btn_"+i["id"]):
                action(lambda:service.match_receipts(user,i["id"],ids),"Recepciones asociadas.")
        for kind,present in (("PDF",i["has_pdf"]),("XML",i["has_xml"])):
            if not present:
                with st.expander("Agregar "+kind+" complementario"):
                    up=st.file_uploader(kind,type=[kind.lower()],key="gi_missing_"+i["id"]+kind)
                    if st.button("Guardar "+kind,disabled=up is None,key="gi_missing_btn_"+i["id"]+kind):
                        action(lambda:service.add_attachment(user,i["id"],kind,up.getvalue()),"Documento complementario guardado.")
    if not i["sap_doc"]:sap_form(service,user,i,config)
    if user["role"]=="Administrador" and not only_sap:
        with st.expander("Corrección administrativa"):
            with st.form("gi_correct_"+i["id"]):
                reason=st.text_input("Motivo de corrección *",max_chars=300)
                if i["sap_doc"]:ok=st.form_submit_button("Reabrir vinculación SAP")
                else:ok=st.form_submit_button("Anular registro interno (conservar historial)")
            if ok:
                if i["sap_doc"]:action(lambda:service.reopen_sap(user,i["id"],reason),"Se reabrió la vinculación. No se modificó SAP.")
                else:action(lambda:service.void_invoice(user,i["id"],reason),"Factura anulada en el control interno. No se modificó SAP.")
def invoices_view(service,user,orders,config):
    st.title("Facturas de proveedores")
    view=st.radio("Operación",["Consultar y descargar","Registrar factura","Vincular SAP"],horizontal=True,key="gi_invoice_view")
    if view=="Registrar factura":capture_invoice(service,user,orders);return
    records=service.invoices(user,include_void=view=="Consultar y descargar")
    if view=="Vincular SAP":records=[i for i in records if not i["sap_doc"] and not i["voided"]]
    else:
        status=st.multiselect("Estado",["Pendiente SAP","Vinculada manualmente","Anulada internamente"],default=["Pendiente SAP","Vinculada manualmente"],key="gi_invoice_filter")
        records=[i for i in records if invoice_status(i) in status]
    search=st.text_input("Buscar proveedor, factura, folio o documento SAP",key="gi_invoice_search_"+view).casefold()
    records=[i for i in records if search in " ".join(str(i[k] or "") for k in ("folio","order_folio","supplier_name","invoice_number","uuid","sap_doc","responsible")).casefold()]
    display(invoice_rows(records));download(invoice_rows(records),"facturas_proveedores","gi_invoice_download_"+view)
    by_id={i["id"]:i for i in records}
    chosen=st.selectbox("Abrir factura",list(by_id),index=None,format_func=lambda k:invoice_label(by_id[k]),key="gi_invoice_selected_"+view) if by_id else None
    if chosen:invoice_detail(service,user,by_id[chosen],config,only_sap=view=="Vincular SAP")

def alerts_view(user,alerts,warning,critical):
    st.title("Alertas pendientes")
    st.caption(f"Amarillo: hasta {warning} días · Naranja: más de {warning} días · Rojo: más de {critical} días. Las alertas se recalculan al abrir la aplicación.")
    own=st.checkbox("Solo mis pendientes",value=False,key="gi_alert_own")
    filtered=[r for r in alerts if not own or r["Responsable"]==user["email"]]
    filters=st.multiselect("Tipo",sorted({r["Tipo"] for r in filtered}),default=sorted({r["Tipo"] for r in filtered}),key="gi_alert_types")
    rows=[r for r in filtered if r["Tipo"] in filters]
    display(rows);download(rows,"alertas_proveedores","gi_alerts_download")
    with st.expander("Preparar recordatorio para enviar por correo"):
        responsables=sorted({r["Responsable"] for r in rows})
        recipient=st.selectbox("Responsable",responsables,index=None,key="gi_reminder") if responsables else None
        if recipient:
            pending=[r for r in rows if r["Responsable"]==recipient]
            message="Hola,\n\nTe comparto los pendientes de compras y facturación:\n\n"+"\n".join(
                f"- {r['Folio']} | {r['Proveedor']} | {r['Tipo']} | {r['Días']} día(s)" for r in pending)+"\n\nPor favor, revisa Gestión interna y actualiza el seguimiento. Gracias."
            st.text_input("Destinatario",value=recipient,disabled=True)
            st.text_area("Recordatorio para copiar",value=message,height=200,key="gi_reminder_text_"+hashlib.sha256(recipient.encode()).hexdigest()[:12])
            st.caption("No se envía automáticamente. Copia el mensaje y envíalo por el canal interno autorizado.")

def workbook_bytes(sheets):
    wb=Workbook();wb.remove(wb.active)
    for name,rows in sheets.items():
        ws=wb.create_sheet(name[:31])
        if not rows:ws.append(["Sin registros"]);continue
        headers=list(rows[0])
        ws.append(headers)
        for row in rows:
            ws.append([row.get(k) for k in headers])
            for cell in ws[ws.max_row]:
                if isinstance(cell.value,str):cell.data_type="s"
        for cell in ws[1]:cell.font=Font(bold=True,color="FFFFFF");cell.fill=PatternFill("solid",fgColor="163D52")
        ws.freeze_panes="A2";ws.auto_filter.ref=ws.dimensions
        for col in ws.columns:
            ws.column_dimensions[get_column_letter(col[0].column)].width=min(55,max(13,max(len(str(c.value or "")) for c in col)+2))
    out=BytesIO();wb.save(out);return out.getvalue()
def reports_view(service,user,orders,alerts):
    st.title("Historial y reportes")
    invoices=service.invoices(user,include_void=True)
    st.caption("El Excel contiene datos documentales; no incorpora los PDF ni XML.")
    audit=[{"Fecha":local_time(r["created_at"]),"Folio / entidad":r["subject"],"Acción":r["action"],"Detalle":r["detail"],"Responsable":r["actor_name"]} for r in service.events(user)]
    receipts=[]
    for o in orders:
        receipts.extend([{"Expediente":o["folio"],**r} for r in receipt_rows(service.receipts(user,o["id"]))])
    sheets={"Proveedores":supplier_rows(service.suppliers(user)),"Compras":order_rows(orders),"Recepciones":receipts,
            "Facturas":invoice_rows(invoices),"Alertas":alerts,"Bitácora":audit}
    st.download_button("Descargar informe completo en Excel",workbook_bytes(sheets),file_name=f"gestion_proveedores_{today().isoformat()}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",key="gi_report_all",type="primary")
    st.subheader("Bitácora de operaciones")
    search=st.text_input("Buscar folio, acción o responsable",key="gi_audit_search").casefold()
    display([r for r in audit if search in " ".join(str(v) for v in r.values()).casefold()])
    store=service.storage(user);st.caption(f"Almacenamiento documental: {store['files']} archivos · {store['total']/1024**2:.2f} MiB. Revisa el espacio disponible de la base de datos antes de crecer el archivo histórico.")

def access_view(service,user,users):
    st.title("Accesos al módulo")
    st.caption("Los administradores conservan acceso. Habilita expresamente al personal de Marketing que puede consultar compras y descargar facturas; no se duplican usuarios.")
    grants={r["email"]:bool(r["enabled"]) for r in service.grants(user)}
    marketing={k:r for k,r in users.items() if r["role"]=="Marketing"}
    display([{"Nombre":r["name"],"Correo":k,"Acceso a Gestión interna":"Habilitado" if grants.get(k) else "No habilitado"} for k,r in marketing.items()])
    email=st.selectbox("Usuario existente de Marketing",list(marketing),index=None,format_func=lambda k:marketing[k]["name"]+" · "+k,key="gi_access_user") if marketing else None
    if email:
        with st.form("gi_grant_"+email):
            enabled=st.checkbox("Permitir consultar y operar este módulo",value=grants.get(email,False))
            ok=st.form_submit_button("Guardar permiso",type="primary")
        if ok:action(lambda:service.set_grant(user,email,enabled,users),"Acceso actualizado.")

def render_management(service,user,users,config):
    st.sidebar.title("Gestión interna de Marketing")
    st.sidebar.write("**"+user["name"]+"**");st.sidebar.caption(user["role"])
    if st.sidebar.button("Cerrar sesión",use_container_width=True,key="gi_logout"):
        for key in list(st.session_state):del st.session_state[key]
        st.rerun()
    if not service.allowed(user):
        st.title("Gestión interna de Marketing")
        st.info("Tu administrador debe habilitar tu acceso a este módulo. Puedes regresar a Inventarios desde el selector Sistema.")
        return
    if "gi_flash" in st.session_state:st.success(st.session_state.pop("gi_flash"))
    warning=config.get("gestion_alert_warning_days",3);critical=config.get("gestion_alert_critical_days",7)
    if type(warning) is not int or type(critical) is not int or not 0<=warning<critical<=365:warning,critical=3,7
    orders=service.orders(user);invoices=service.invoices(user)
    alerts=alert_data(service,user,orders,invoices,warning,critical)
    pending=sum(not i["sap_doc"] for i in invoices)
    own=sum(r["Tipo"]=="Factura pendiente de vincular SAP" and r["Responsable"]==user["email"] for r in alerts)
    if pending:st.sidebar.warning(f"{pending} facturas pendientes SAP · {own} a tu cargo")
    else:st.sidebar.caption("Sin facturas pendientes de vincular")
    sections=["Resumen","Proveedores","Compras y recepciones","Facturas de proveedores","Alertas pendientes","Historial y reportes"]
    if user["role"]=="Administrador":sections.append("Accesos")
    section=st.sidebar.radio("Sección",sections,key="gi_section")
    if section=="Resumen":summary_view(service,user,orders,invoices,alerts,warning,critical)
    elif section=="Proveedores":providers_view(service,user)
    elif section=="Compras y recepciones":purchases_view(service,user,orders,users)
    elif section=="Facturas de proveedores":invoices_view(service,user,orders,config)
    elif section=="Alertas pendientes":alerts_view(user,alerts,warning,critical)
    elif section=="Historial y reportes":reports_view(service,user,orders,alerts)
    else:access_view(service,user,users)
