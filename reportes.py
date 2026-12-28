from io import BytesIO
from datetime import datetime
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter
from db import TZ

def local_time(s):
    if not s:return ""
    return datetime.fromisoformat(s).astimezone(TZ).strftime("%Y-%m-%d %H:%M")
def excel_report(db,user,requests):
    wb=Workbook();wb.remove(wb.active)
    cols=["Folio","Fecha solicitud (MX)","Solicitante","Objetivo","Actividad","Destino","Fecha requerida","Prioridad","Estado","Solicitadas","Surtidas","Pendientes","Observaciones"]
    header=[];lines=[];deliveries=[];events=[]
    for r in requests:
        header.append([r["folio"],local_time(r["created_at"]),r["requester_name"],r["reason"],r["detail"],r["destination"],r["needed_date"],r["priority"],r["status"],r["requested"],r["supplied"],0 if r["status"]=="Cancelada" else r["requested"]-r["supplied"],r["notes"]])
        for l in db.details(user,r["id"]):
            lines.append([r["folio"],l.get("center_label",l["centro"]),l["almacen"],l.get("actual_sap",l["sap"]),l["producto"],l["qty"],l["delivered"],0 if r["status"]=="Cancelada" else l["qty"]-l["delivered"],r["status"],l.get("area_label","Almacén de productos"),l.get("internal_code","")])
        for d in db.deliveries(user,r["id"]):
            deliveries.append([d["folio"],d.get("center_label",d["centro"]),d["almacen"],d.get("actual_sap",d["sap"]),d["producto"],d["qty"],d["lot"],d["expiry"],local_time(d["created_at"]),d["actor_name"],d["note"],d.get("area_label","Almacén de productos"),d.get("internal_code","")])
        for e in db.events(user,r["id"]):
            events.append([r["folio"],local_time(e["created_at"]),e["actor_name"],e["action"],e["detail"]])
    def sheet(name,headers,rows):
        s=wb.create_sheet(name);s.append(headers)
        for row in rows:
            s.append(row)
            # Datos de usuarios siempre como texto literal, nunca fórmulas.
            for c in s[s.max_row]:
                if isinstance(c.value,str):c.data_type="s"
        for c in s[1]:
            c.font=Font(bold=True,color="FFFFFF");c.fill=PatternFill("solid",fgColor="143C52")
        s.freeze_panes="A2";s.auto_filter.ref=s.dimensions
        for column in s.columns:
            maxlen=max(len(str(c.value or "")) for c in column)
            s.column_dimensions[get_column_letter(column[0].column)].width=min(60,max(14,maxlen+3))
        for row in s.iter_rows(min_row=2):
            for c in row: c.alignment=Alignment(vertical="center",wrap_text=True)
    sheet("Solicitudes",cols,header)
    sheet("Partidas",["Folio","Centro","Almacén","SAP","Producto","Solicitadas","Surtidas","Pendientes","Estado","Almacén general","Código promocional"],lines)
    sheet("Salidas",["Folio","Centro","Almacén","SAP","Producto","Piezas","Lote","Caducidad","Fecha salida (MX)","Surtió","Observaciones","Almacén general","Código promocional"],deliveries)
    sheet("Bitácora",["Folio","Fecha (MX)","Usuario","Acción","Detalle"],events)
    out=BytesIO();wb.save(out);return out.getvalue()
