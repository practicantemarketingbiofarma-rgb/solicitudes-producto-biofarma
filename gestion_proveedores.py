"""Private purchase files and invoices. No write to SAP or inventory balances."""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import hashlib
import re
from uuid import UUID
from xml.etree import ElementTree
from db import BusinessError, role, clean, ident, now, today, TZ, count, date_value
from stock import Stock

MAX_PDF=8*1024*1024
MAX_XML=2*1024*1024
CURRENCIES=("MXN","USD","EUR","CAD")
DOCUMENT_TYPES=("Factura de proveedor","Nota de crédito de proveedor","Otro documento")
SCHEMA=(
"""CREATE TABLE IF NOT EXISTS gi_access (
 email TEXT PRIMARY KEY, enabled INTEGER NOT NULL CHECK(enabled IN(0,1)), actor TEXT NOT NULL, updated_at TEXT NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS gi_suppliers (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE, rfc TEXT NOT NULL,
 sap_code TEXT NOT NULL, email TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN(0,1)),
 created_at TEXT NOT NULL, actor TEXT NOT NULL)""",
"""CREATE UNIQUE INDEX IF NOT EXISTS gi_supplier_rfc ON gi_suppliers(rfc) WHERE rfc<>''""",
"""CREATE TABLE IF NOT EXISTS gi_orders (
 id TEXT PRIMARY KEY, folio TEXT NOT NULL UNIQUE, supplier_id TEXT NOT NULL REFERENCES gi_suppliers(id),
 title TEXT NOT NULL, external_ref TEXT NOT NULL, responsible TEXT NOT NULL, expected_date TEXT,
 note TEXT NOT NULL, created_at TEXT NOT NULL, actor TEXT NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS gi_order_items (
 order_id TEXT NOT NULL REFERENCES gi_orders(id), registry_number INTEGER NOT NULL REFERENCES mk_registry(number),
 sap TEXT NOT NULL, promo_code TEXT NOT NULL, name TEXT NOT NULL, qty INTEGER NOT NULL CHECK(qty>0),
 PRIMARY KEY(order_id,registry_number))""",
"""CREATE TABLE IF NOT EXISTS gi_receipts (
 movement_id TEXT PRIMARY KEY REFERENCES mk_movements(id), order_id TEXT NOT NULL REFERENCES gi_orders(id),
 registry_number INTEGER NOT NULL REFERENCES mk_registry(number), linked_at TEXT NOT NULL, actor TEXT NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS gi_invoices (
 id TEXT PRIMARY KEY, folio TEXT NOT NULL UNIQUE, order_id TEXT NOT NULL REFERENCES gi_orders(id),
 supplier_id TEXT NOT NULL REFERENCES gi_suppliers(id),
 invoice_number TEXT NOT NULL, invoice_key TEXT NOT NULL, uuid TEXT,
 issue_date TEXT NOT NULL, received_date TEXT NOT NULL,
 amount_minor BIGINT NOT NULL CHECK(amount_minor>=0), currency TEXT NOT NULL,
 note TEXT NOT NULL, created_at TEXT NOT NULL, actor TEXT NOT NULL,
 sap_company TEXT, sap_type TEXT, sap_doc TEXT, sap_date TEXT, sap_year INTEGER, linked_at TEXT, linked_by TEXT,
 voided INTEGER NOT NULL DEFAULT 0 CHECK(voided IN(0,1)))""",
"""CREATE UNIQUE INDEX IF NOT EXISTS gi_invoice_number ON gi_invoices(supplier_id,invoice_key) WHERE voided=0""",
"""CREATE UNIQUE INDEX IF NOT EXISTS gi_invoice_uuid ON gi_invoices(uuid) WHERE uuid IS NOT NULL AND voided=0""",
"""CREATE UNIQUE INDEX IF NOT EXISTS gi_invoice_sap ON gi_invoices(sap_company,sap_type,sap_doc,sap_year) WHERE sap_doc IS NOT NULL AND voided=0""",
"""CREATE TABLE IF NOT EXISTS gi_invoice_receipts (
 invoice_id TEXT NOT NULL REFERENCES gi_invoices(id), movement_id TEXT NOT NULL REFERENCES gi_receipts(movement_id),
 linked_at TEXT NOT NULL, actor TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN(0,1)),
 PRIMARY KEY(invoice_id,movement_id))""",
"""CREATE UNIQUE INDEX IF NOT EXISTS gi_receipt_billing ON gi_invoice_receipts(movement_id) WHERE active=1""",
"""CREATE TABLE IF NOT EXISTS gi_files (
 invoice_id TEXT NOT NULL REFERENCES gi_invoices(id), kind TEXT NOT NULL CHECK(kind IN('PDF','XML')),
 filename TEXT NOT NULL, sha256 TEXT NOT NULL, bytes_count INTEGER NOT NULL CHECK(bytes_count>0),
 payload {binary} NOT NULL, created_at TEXT NOT NULL, actor TEXT NOT NULL,
 PRIMARY KEY(invoice_id,kind))""",
"""CREATE INDEX IF NOT EXISTS gi_files_hash ON gi_files(sha256)""",
"""CREATE TABLE IF NOT EXISTS gi_events (
 id TEXT PRIMARY KEY, subject TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL,
 actor TEXT NOT NULL, actor_name TEXT NOT NULL, created_at TEXT NOT NULL)""",
)
def _id(value):
    if not isinstance(value,str) or not re.fullmatch(r"[a-f0-9]{32}",value):
        raise BusinessError("Identificador inválido.")
    return value

def norm(value):
    return " ".join(value.strip().upper().split())

def amount_minor(value):
    try:
        d=Decimal(str(value).strip())
        if not d.is_finite() or d<0 or d>Decimal("10000000000") or d!=d.quantize(Decimal(".01")):
            raise ValueError
        return int(d*100)
    except (InvalidOperation,ValueError,TypeError):
        raise BusinessError("Captura un importe válido, sin separador de miles y con máximo dos decimales.") from None

def amount_text(value):
    return f"{Decimal(value)/100:,.2f}"

def uuid_key(value):
    if not value:return None
    try:
        return str(UUID(str(value).strip())).upper()
    except (ValueError,TypeError,AttributeError):
        raise BusinessError("El UUID fiscal no tiene el formato esperado.") from None

def xml_metadata(raw):
    """Read basic CFDI fields locally; never verifies stamp, signature, SAT status or tax validity."""
    if not isinstance(raw,bytes) or not raw or len(raw)>MAX_XML:raise BusinessError("XML vacío o mayor a 2 MiB.")
    # Reject alternate encodings / declarations that can mask entity definitions.
    if b"\x00" in raw or re.search(br"<!\s*(?:DOCTYPE|ENTITY)",raw,re.I):raise BusinessError("XML no permitido.")
    try:
        body=raw.decode("utf-8-sig")
        root=ElementTree.fromstring(body)
    except (UnicodeError,ElementTree.ParseError,ValueError):
        raise BusinessError("No se pudo leer el XML como UTF-8.") from None
    def local(tag):
        return tag.rsplit("}",1)[-1]
    if local(root.tag)!="Comprobante" or root.tag.split("}")[0] not in ("{http://www.sat.gob.mx/cfd/3","{http://www.sat.gob.mx/cfd/4"):
        raise BusinessError("El XML no tiene la estructura esperada de un comprobante CFDI.")
    emisor=next((e for e in root if local(e.tag)=="Emisor"),None)
    stamp=next((e for e in root.iter() if local(e.tag)=="TimbreFiscalDigital"),None)
    rfc=(emisor.attrib.get("Rfc","") if emisor is not None else "").strip().upper()
    fiscal=uuid_key(stamp.attrib.get("UUID","")) if stamp is not None else None
    if not fiscal or not rfc:raise BusinessError("El XML no contiene RFC emisor y UUID fiscal.")
    try: issue=date.fromisoformat(root.attrib["Fecha"][:10])
    except (KeyError,ValueError):raise BusinessError("Fecha del XML no reconocida.") from None
    cur=root.attrib.get("Moneda","").upper()
    if cur not in CURRENCIES:raise BusinessError("Moneda del XML no soportada en este módulo.")
    total=amount_minor(root.attrib.get("Total",""))
    number=" ".join(x for x in [root.attrib.get("Serie","").strip(), root.attrib.get("Folio","").strip()] if x) or fiscal
    return {"uuid":fiscal,"rfc":rfc,"issue_date":issue,"currency":cur,"amount_minor":total,"number":number}

def file_info(kind,raw):
    if kind=="PDF":
        if not isinstance(raw,bytes) or len(raw)<8 or len(raw)>MAX_PDF or not raw.startswith(b"%PDF-"):
            raise BusinessError("El PDF debe tener formato PDF y ser menor o igual a 8 MiB.")
        meta=None
    elif kind=="XML":
        meta=xml_metadata(raw)
    else:raise BusinessError("Solo se admiten PDF y XML.")
    return {"kind":kind,"raw":raw,"sha256":hashlib.sha256(raw).hexdigest(),"size":len(raw),"meta":meta}

def age(start,at=None):
    return max(0,((at or today())-date.fromisoformat(str(start)[:10])).days)

def timestamp_day(value):
    return datetime.fromisoformat(value).astimezone(TZ).date().isoformat()

class Procurement:
    def __init__(self,stock):
        self.stock=stock;self.db=stock.db
    def init(self):
        with self.db.tx(True) as c:
            if self.db.pg:
                schema=self.db.run(c,"SELECT current_schema() AS s").fetchone()["s"]
                if not schema or schema in ("public","information_schema") or schema.startswith("pg_"):
                    raise BusinessError("La gestión de proveedores necesita esquema privado.")
                self.db.run(c,"SELECT pg_advisory_xact_lock(719042829)")
            for stmt in SCHEMA:self.db.run(c,stmt.format(binary="BYTEA" if self.db.pg else "BLOB"))
    def _lock(self,c):
        if self.db.pg:self.db.run(c,"SELECT pg_advisory_xact_lock(719042829)")
    def allowed(self,user):
        if user["role"]=="Administrador":return True
        if user["role"]!="Marketing":return False
        return bool(self.db.read("SELECT email FROM gi_access WHERE email=? AND enabled=1",(user["email"],)))
    def _permit(self,user,c=None):
        role(user,"Administrador","Marketing")
        if user["role"]=="Administrador":return
        rows=self.db.run(c,"SELECT email FROM gi_access WHERE email=? AND enabled=1",(user["email"],)).fetchone() if c is not None else self.db.read("SELECT email FROM gi_access WHERE email=? AND enabled=1",(user["email"],))
        if not rows:raise BusinessError("Tu administrador debe habilitar el módulo de Gestión interna para tu usuario.")
    def _event(self,c,user,subject,action,detail):
        self.db.run(c,"INSERT INTO gi_events VALUES (?,?,?,?,?,?,?)",(ident(),subject,action,detail,user["email"],user["name"],now()))
    def grants(self,user):
        role(user,"Administrador")
        return self.db.read("SELECT * FROM gi_access ORDER BY email")
    def set_grant(self,user,email,enabled,active_users):
        role(user,"Administrador")
        if email not in active_users or active_users[email]["role"]!="Marketing" or type(enabled) is not bool:
            raise BusinessError("Selecciona un usuario activo de Marketing.")
        with self.db.tx(True) as c:
            self._lock(c)
            self.db.run(c,"""INSERT INTO gi_access VALUES (?,?,?,?)
                ON CONFLICT(email) DO UPDATE SET enabled=excluded.enabled,actor=excluded.actor,updated_at=excluded.updated_at""",(email,int(enabled),user["email"],now()))
            self._event(c,user,email,"Acceso a Gestión interna","Habilitado" if enabled else "Revocado")
    def responsible_users(self,user,active_users):
        self._permit(user)
        enabled={r["email"] for r in self.db.read("SELECT email FROM gi_access WHERE enabled=1")}
        return {k:{"email":k,"name":r["name"],"role":r["role"]} for k,r in active_users.items()
                if r["role"]=="Administrador" or (r["role"]=="Marketing" and k in enabled)}
    def suppliers(self,user):
        self._permit(user)
        return self.db.read("SELECT * FROM gi_suppliers ORDER BY name")
    def add_supplier(self,user,supplier_id,name,rfc,sap_code,email):
        self._permit(user);_id(supplier_id)
        name=clean(name,"proveedor",200);rfc=norm(clean(rfc,"RFC",20,False))
        sap_code=clean(sap_code,"código de proveedor SAP",100,False);email=clean(email,"correo de contacto",254,False)
        if email and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",email):raise BusinessError("Correo de contacto inválido.")
        with self.db.tx(True) as c:
            self._lock(c);self._permit(user,c)
            prior=self.db.run(c,"SELECT * FROM gi_suppliers WHERE id=?",(supplier_id,)).fetchone()
            if prior:
                if (prior["name"],prior["rfc"],prior["sap_code"],prior["email"])!=(name,rfc,sap_code,email):raise BusinessError("La operación ya se guardó con otros datos.")
                return supplier_id
            if self.db.run(c,"SELECT id FROM gi_suppliers WHERE name_key=? OR (rfc<>'' AND rfc=?)",(norm(name),rfc)).fetchone():
                raise BusinessError("El proveedor o RFC ya está registrado.")
            self.db.run(c,"INSERT INTO gi_suppliers VALUES (?,?,?,?,?,?,?,?,?)",
                (supplier_id,name,norm(name),rfc,sap_code,email,1,now(),user["email"]))
            self._event(c,user,supplier_id,"Alta de proveedor",name)
        return supplier_id
    def edit_supplier(self,user,supplier_id,name,rfc,sap_code,email,active):
        self._permit(user);_id(supplier_id)
        name=clean(name,"proveedor",200);rfc=norm(clean(rfc,"RFC",20,False));sap_code=clean(sap_code,"código SAP",100,False)
        email=clean(email,"correo electrónico",254,False)
        if email and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",email):raise BusinessError("Correo inválido.")
        if type(active) is not bool:raise BusinessError("Estado inválido.")
        # Only admin may deactivate/reactivate; access to document history never removed.
        with self.db.tx(True) as c:
            self._lock(c);self._permit(user,c)
            old=self.db.run(c,"SELECT * FROM gi_suppliers WHERE id=?",(supplier_id,)).fetchone()
            if not old:raise BusinessError("Proveedor no encontrado.")
            if bool(old["active"])!=active and user["role"]!="Administrador":raise BusinessError("Solo Administrador puede cambiar el estado.")
            if self.db.run(c,"SELECT id FROM gi_suppliers WHERE id<>? AND (name_key=? OR (rfc<>'' AND rfc=?))",(supplier_id,norm(name),rfc)).fetchone():
                raise BusinessError("Ya existe otro proveedor con ese nombre o RFC.")
            if old["rfc"]!=rfc and self.db.run(c,"SELECT id FROM gi_invoices WHERE supplier_id=? LIMIT 1",(supplier_id,)).fetchone():
                raise BusinessError("El proveedor tiene facturas registradas; conserva su identidad fiscal y consulta al administrador.")
            self.db.run(c,"UPDATE gi_suppliers SET name=?,name_key=?,rfc=?,sap_code=?,email=?,active=? WHERE id=?",
                (name,norm(name),rfc,sap_code,email,int(active),supplier_id))
            self._event(c,user,supplier_id,"Edición de proveedor","Datos de contacto y catálogo actualizados")
    def orders(self,user):
        self._permit(user)
        return self.db.read("""SELECT o.*,s.name AS supplier_name,
            COALESCE((SELECT SUM(x.qty) FROM gi_order_items x WHERE x.order_id=o.id),0) AS ordered,
            COALESCE((SELECT SUM(m.delta) FROM gi_receipts r JOIN mk_movements m ON m.id=r.movement_id WHERE r.order_id=o.id),0) AS received,
            COALESCE((SELECT SUM(CASE WHEN x.qty>COALESCE((SELECT SUM(m.delta) FROM gi_receipts r JOIN mk_movements m ON m.id=r.movement_id WHERE r.order_id=x.order_id AND r.registry_number=x.registry_number),0)
              THEN x.qty-COALESCE((SELECT SUM(m.delta) FROM gi_receipts r JOIN mk_movements m ON m.id=r.movement_id WHERE r.order_id=x.order_id AND r.registry_number=x.registry_number),0) ELSE 0 END)
              FROM gi_order_items x WHERE x.order_id=o.id),0) AS pending_receipt,
            (SELECT COUNT(*) FROM gi_receipts r WHERE r.order_id=o.id AND NOT EXISTS(SELECT 1 FROM gi_invoice_receipts ir WHERE ir.movement_id=r.movement_id AND ir.active=1)) AS unmatched_receipts,
            (SELECT COUNT(*) FROM gi_invoices i WHERE i.order_id=o.id AND i.voided=0) AS invoices,
            (SELECT COUNT(*) FROM gi_invoices i WHERE i.order_id=o.id AND i.voided=0 AND i.sap_doc IS NULL) AS pending_sap
            FROM gi_orders o JOIN gi_suppliers s ON s.id=o.supplier_id ORDER BY o.created_at DESC,o.id""")
    def items(self,user,order_id):
        self._permit(user)
        return self.db.read("""SELECT x.*,COALESCE((SELECT SUM(m.delta) FROM gi_receipts r JOIN mk_movements m ON m.id=r.movement_id
            WHERE r.order_id=x.order_id AND r.registry_number=x.registry_number),0) AS received
            FROM gi_order_items x WHERE x.order_id=? ORDER BY x.name""",(order_id,))
    def catalog(self,user):
        self._permit(user)
        return [r for r in self.stock.registry(user) if r["promo_number"] is not None or r["sap"]]
    def create_order(self,user,order_id,supplier,title,external_ref,responsible,expected,note,items,active_users):
        self._permit(user);_id(order_id);_id(supplier)
        title=clean(title,"concepto / proyecto",250);external_ref=clean(external_ref,"referencia OC",150,False);note=clean(note,"observaciones",1000,False)
        if responsible not in self.responsible_users(user,active_users):raise BusinessError("Selecciona un responsable autorizado.")
        expected=date_value(expected,"fecha de entrega").isoformat() if expected is not None else None
        if not 1<=len(items)<=100:raise BusinessError("Selecciona entre 1 y 100 artículos.")
        qtys={}
        for n,qty in items:
            if type(n) is not int or n<1 or n in qtys:raise BusinessError("Artículo inválido o repetido.")
            qtys[n]=count(qty)
        folio=f"CMP-{today().year}-{order_id[:12].upper()}"
        with self.db.tx(True) as c:
            self._lock(c);self._permit(user,c)
            old=self.db.run(c,"SELECT * FROM gi_orders WHERE id=?",(order_id,)).fetchone()
            if old:
                prev={r["registry_number"]:r["qty"] for r in self.db.run(c,"SELECT registry_number,qty FROM gi_order_items WHERE order_id=?",(order_id,)).fetchall()}
                if old["actor"]!=user["email"] or prev!=qtys or (old["supplier_id"],old["title"],old["external_ref"],old["responsible"],old["expected_date"],old["note"])!=(supplier,title,external_ref,responsible,expected,note):
                    raise BusinessError("El expediente ya se guardó con otros datos.")
                return old["folio"]
            if not self.db.run(c,"SELECT id FROM gi_suppliers WHERE id=? AND active=1",(supplier,)).fetchone():raise BusinessError("Selecciona un proveedor activo.")
            self.db.run(c,"INSERT INTO gi_orders VALUES (?,?,?,?,?,?,?,?,?,?)",(order_id,folio,supplier,title,external_ref,responsible,expected,note,now(),user["email"]))
            for n,qty in qtys.items():
                g=self.db.run(c,"""SELECT g.name,g.sap,p.number AS promo_number FROM mk_registry g
                    LEFT JOIN mk_promo_codes p ON p.registry_number=g.number WHERE g.number=?""",(n,)).fetchone()
                if not g or not (g["sap"] or g["promo_number"] is not None):raise BusinessError("El artículo necesita código SAP o promocional válido.")
                promo=Stock.internal_number(g["promo_number"]) if g["promo_number"] is not None else ""
                self.db.run(c,"INSERT INTO gi_order_items VALUES (?,?,?,?,?,?)",(order_id,n,g["sap"] if not promo else "",promo,g["name"],qty))
            self._event(c,user,folio,"Expediente de compra creado",title)
        return folio
    def set_responsible(self,user,order_id,responsible,active_users):
        self._permit(user)
        if responsible not in self.responsible_users(user,active_users):raise BusinessError("Responsable no autorizado.")
        with self.db.tx(True) as c:
            self._lock(c);self._permit(user,c)
            order=self._order(c,order_id)
            self.db.run(c,"UPDATE gi_orders SET responsible=? WHERE id=?",(responsible,order_id))
            self._event(c,user,order["folio"],"Responsable reasignado",responsible)
    def _order(self,c,oid):
        row=self.db.run(c,"SELECT * FROM gi_orders WHERE id=?",(oid,)).fetchone()
        if not row:raise BusinessError("Expediente no encontrado.")
        return row
    def _receipt_query(self):
        return """SELECT m.id AS movement_id,m.delta AS qty,m.reference,m.created_at,m.actor_name,
            l.warehouse,l.lot,l.expiry,l.name,g.number AS registry_number,g.sap,p.number AS promo_number,
            r.order_id,ir.invoice_id
            FROM mk_movements m JOIN mk_lots l ON l.id=m.lot_id
            JOIN mk_registry g ON g.kind=l.kind AND g.code=l.code AND g.name=l.name
            LEFT JOIN mk_promo_codes p ON p.registry_number=g.number
            LEFT JOIN gi_receipts r ON r.movement_id=m.id
            LEFT JOIN gi_invoice_receipts ir ON ir.movement_id=m.id AND ir.active=1
            WHERE m.action='Entrada' AND m.delta>0 AND l.area='Marketing'"""
    def receipts(self,user,order_id=None):
        self._permit(user)
        sql=self._receipt_query()
        if order_id is None:sql+=" AND r.order_id IS NULL";args=()
        else:sql+=" AND r.order_id=?";args=(order_id,)
        return self.db.read(sql+" ORDER BY m.created_at DESC,m.id",args)
    def link_receipts(self,user,order_id,movement_ids):
        self._permit(user)
        if not 1<=len(movement_ids)<=100 or len(set(movement_ids))!=len(movement_ids):raise BusinessError("Selecciona de 1 a 100 recepciones distintas.")
        with self.db.tx(True) as c:
            self._lock(c);self._permit(user,c)
            order=self._order(c,order_id)
            permitted={r["registry_number"] for r in self.db.run(c,"SELECT registry_number FROM gi_order_items WHERE order_id=?",(order_id,)).fetchall()}
            added=0
            for mid in movement_ids:
                _id(mid)
                r=self.db.run(c,self._receipt_query()+" AND m.id=?",(mid,)).fetchone()
                if not r or r["registry_number"] not in permitted:raise BusinessError("Una recepción no corresponde al artículo del expediente.")
                if r["order_id"]==order_id:continue
                if r["order_id"]:raise BusinessError("Una recepción ya está vinculada a otro expediente.")
                self.db.run(c,"INSERT INTO gi_receipts VALUES (?,?,?,?,?)",(mid,order_id,r["registry_number"],now(),user["email"]))
                added+=1
            if added:self._event(c,user,order["folio"],"Recepciones vinculadas",f"{added} partidas del inventario; no se modificaron existencias")
    def unlink_receipt(self,user,order_id,mid,reason):
        role(user,"Administrador")
        reason=clean(reason,"motivo de desvinculación",300)
        with self.db.tx(True) as c:
            self._lock(c)
            order=self._order(c,order_id)
            if self.db.run(c,"SELECT movement_id FROM gi_invoice_receipts WHERE movement_id=?",(mid,)).fetchone():
                raise BusinessError("La recepción forma parte del historial de una factura; no se puede separar.")
            cur=self.db.run(c,"DELETE FROM gi_receipts WHERE movement_id=? AND order_id=?",(mid,order_id))
            if cur.rowcount!=1:raise BusinessError("Recepción no encontrada en el expediente.")
            self._event(c,user,order["folio"],"Recepción desvinculada",mid+" · "+reason)
    def invoices(self,user,order_id=None,include_void=False):
        self._permit(user)
        query="""SELECT i.*,o.folio AS order_folio,o.title,o.responsible,s.name AS supplier_name,
        (SELECT COUNT(*) FROM gi_files f WHERE f.invoice_id=i.id AND f.kind='PDF') AS has_pdf,
        (SELECT COUNT(*) FROM gi_files f WHERE f.invoice_id=i.id AND f.kind='XML') AS has_xml,
        (SELECT COUNT(*) FROM gi_invoice_receipts r WHERE r.invoice_id=i.id AND r.active=1) AS receipt_count
        FROM gi_invoices i JOIN gi_orders o ON o.id=i.order_id JOIN gi_suppliers s ON s.id=i.supplier_id WHERE 1=1"""
        args=[]
        if not include_void:query+=" AND i.voided=0"
        if order_id:query+=" AND i.order_id=?";args.append(order_id)
        return self.db.read(query+" ORDER BY i.created_at DESC,i.id",args)
    def _invoice(self,c,iid):
        r=self.db.run(c,"SELECT * FROM gi_invoices WHERE id=?",(iid,)).fetchone()
        if not r:raise BusinessError("Factura no encontrada.")
        return r
    def _xml_match(self,meta,supplier,issue,cur,minor,uuid):
        if not meta:return uuid
        if supplier["rfc"] and meta["rfc"]!=supplier["rfc"]:raise BusinessError("El RFC emisor del XML no coincide con el proveedor.")
        if (meta["issue_date"],meta["currency"],meta["amount_minor"])!=(issue,cur,minor):
            raise BusinessError("Fecha, moneda o importe no coinciden con el XML.")
        if uuid and meta["uuid"]!=uuid:raise BusinessError("El UUID no coincide con el XML.")
        return meta["uuid"]
    def _duplicate(self,c,supplier,key,uuid,exclude=""):
        if self.db.run(c,"SELECT id FROM gi_invoices WHERE id<>? AND voided=0 AND ((supplier_id=? AND invoice_key=?) OR (uuid IS NOT NULL AND uuid=?))",(exclude,supplier,key,uuid)).fetchone():
            raise BusinessError("Ya existe una factura activa con esa referencia o UUID.")
    def _put_file(self,c,user,iid,folio,info):
        if self.db.run(c,"SELECT f.invoice_id FROM gi_files f JOIN gi_invoices i ON i.id=f.invoice_id WHERE f.sha256=? AND i.voided=0 AND f.invoice_id<>?",(info["sha256"],iid)).fetchone():
            raise BusinessError("Ese archivo ya está vinculado a otra factura activa.")
        self.db.run(c,"INSERT INTO gi_files VALUES (?,?,?,?,?,?,?,?)",(iid,info["kind"],folio+"."+info["kind"].lower(),info["sha256"],info["size"],info["raw"],now(),user["email"]))
    def _match_receipts(self,c,user,invoice,ids):
        if len(ids)>100 or len(set(ids))!=len(ids):raise BusinessError("Selecciona hasta 100 recepciones distintas.")
        added=0
        for mid in ids:
            _id(mid)
            r=self.db.run(c,"SELECT order_id FROM gi_receipts WHERE movement_id=?",(mid,)).fetchone()
            if not r or r["order_id"]!=invoice["order_id"]:raise BusinessError("Una recepción no pertenece al expediente de esta factura.")
            existing=self.db.run(c,"SELECT invoice_id FROM gi_invoice_receipts WHERE movement_id=? AND active=1",(mid,)).fetchone()
            if existing:
                if existing["invoice_id"]==invoice["id"]:continue
                raise BusinessError("Una recepción ya está asociada a otra factura.")
            self.db.run(c,"INSERT INTO gi_invoice_receipts VALUES (?,?,?,?,?) ON CONFLICT(invoice_id,movement_id) DO UPDATE SET active=1,linked_at=excluded.linked_at,actor=excluded.actor",
                (invoice["id"],mid,now(),user["email"],1))
            added+=1
        return added
    def add_invoice(self,user,iid,order_id,number,uuid,issue,received,amount,currency,pdf,xml,receipt_ids,note):
        self._permit(user);_id(iid);_id(order_id)
        number=clean(number,"factura (serie/folio o UUID)",200);key=norm(number);uuid=uuid_key(uuid)
        issue=date_value(issue,"fecha de emisión");received=date_value(received,"fecha de recepción")
        if issue>received or received>today():raise BusinessError("Verifica que emisión ≤ recepción ≤ hoy.")
        minor=amount_minor(amount)
        if currency not in CURRENCIES:raise BusinessError("Moneda no soportada.")
        note=clean(note,"observaciones",1000,False)
        docs=[file_info(k,raw) for k,raw in (("PDF",pdf),("XML",xml)) if raw is not None]
        if not docs:raise BusinessError("Adjunta al menos un PDF o XML de la factura.")
        with self.db.tx(True) as c:
            self._lock(c);self._permit(user,c)
            order=self._order(c,order_id)
            supplier=self.db.run(c,"SELECT * FROM gi_suppliers WHERE id=?",(order["supplier_id"],)).fetchone()
            for f in docs:uuid=self._xml_match(f["meta"],supplier,issue,currency,minor,uuid)
            old=self.db.run(c,"SELECT * FROM gi_invoices WHERE id=?",(iid,)).fetchone()
            if old:
                prev={r["kind"]:r["sha256"] for r in self.db.run(c,"SELECT kind,sha256 FROM gi_files WHERE invoice_id=?",(iid,)).fetchall()}
                prior_ids={r["movement_id"] for r in self.db.run(c,"SELECT movement_id FROM gi_invoice_receipts WHERE invoice_id=? AND active=1",(iid,)).fetchall()}
                if old["actor"]!=user["email"] or old["voided"] or prev!={f["kind"]:f["sha256"] for f in docs} or prior_ids!=set(receipt_ids) or (old["order_id"],old["invoice_number"],old["uuid"],old["issue_date"],old["received_date"],old["amount_minor"],old["currency"],old["note"])!=(order_id,number,uuid,issue.isoformat(),received.isoformat(),minor,currency,note):
                    raise BusinessError("La factura ya se guardó con otros datos; revisa el historial.")
                return old["folio"]
            self._duplicate(c,supplier["id"],key,uuid)
            folio=f"FAC-{today().year}-{iid[:12].upper()}"
            self.db.run(c,"""INSERT INTO gi_invoices(id,folio,order_id,supplier_id,invoice_number,invoice_key,uuid,issue_date,received_date,amount_minor,currency,note,created_at,actor)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",(iid,folio,order_id,supplier["id"],number,key,uuid,issue.isoformat(),received.isoformat(),minor,currency,note,now(),user["email"]))
            for f in docs:self._put_file(c,user,iid,folio,f)
            self._match_receipts(c,user,{"id":iid,"order_id":order_id},receipt_ids)
            self._event(c,user,folio,"Factura recibida",f"{currency} {amount_text(minor)}; pendiente de documento SAP")
        return folio
    def add_attachment(self,user,iid,kind,raw):
        self._permit(user);info=file_info(kind,raw)
        with self.db.tx(True) as c:
            self._lock(c);self._permit(user,c)
            inv=self._invoice(c,iid)
            if inv["voided"]:raise BusinessError("Factura anulada en el control interno.")
            prior=self.db.run(c,"SELECT sha256 FROM gi_files WHERE invoice_id=? AND kind=?",(iid,kind)).fetchone()
            if prior:
                if prior["sha256"]==info["sha256"]:return
                raise BusinessError("Ya existe un archivo de ese tipo. No se reemplazan documentos originales.")
            supplier=self.db.run(c,"SELECT * FROM gi_suppliers WHERE id=?",(inv["supplier_id"],)).fetchone()
            uuid=self._xml_match(info["meta"],supplier,date.fromisoformat(inv["issue_date"]),inv["currency"],inv["amount_minor"],inv["uuid"])
            self._duplicate(c,inv["supplier_id"],inv["invoice_key"],uuid,iid)
            self._put_file(c,user,iid,inv["folio"],info)
            if uuid:self.db.run(c,"UPDATE gi_invoices SET uuid=? WHERE id=?",(uuid,iid))
            self._event(c,user,inv["folio"],"Archivo complementario",kind)
    def match_receipts(self,user,iid,ids):
        self._permit(user)
        with self.db.tx(True) as c:
            self._lock(c);self._permit(user,c)
            inv=self._invoice(c,iid)
            if inv["voided"]:raise BusinessError("Factura anulada.")
            n=self._match_receipts(c,user,inv,ids)
            if n:self._event(c,user,inv["folio"],"Recepciones asociadas a factura",str(n))
    def files(self,user,iid):
        self._permit(user)
        return self.db.read("SELECT kind,filename,bytes_count,created_at FROM gi_files WHERE invoice_id=? ORDER BY kind",(iid,))
    def file_bytes(self,user,iid,kind):
        self._permit(user)
        data=self.db.read("SELECT filename,payload FROM gi_files WHERE invoice_id=? AND kind=?",(iid,kind))
        if not data:raise BusinessError("Archivo no encontrado.")
        return data[0]["filename"],bytes(data[0]["payload"])
    def storage(self,user):
        self._permit(user)
        return self.db.read("SELECT COALESCE(SUM(bytes_count),0) AS total,COUNT(*) AS files FROM gi_files")[0]
    def link_sap(self,user,iid,company,doc_type,doc,date_doc):
        self._permit(user)
        company=norm(clean(company,"empresa / sociedad SAP",150));doc=norm(clean(doc,"número de documento SAP",100))
        if doc_type not in DOCUMENT_TYPES:raise BusinessError("Tipo de documento inválido.")
        day=date_value(date_doc,"fecha del documento SAP")
        if day>today():raise BusinessError("Fecha SAP posterior a hoy.")
        with self.db.tx(True) as c:
            self._lock(c);self._permit(user,c)
            inv=self._invoice(c,iid)
            if inv["voided"]:raise BusinessError("Factura anulada.")
            if inv["sap_doc"]:
                if (inv["sap_company"],inv["sap_type"],inv["sap_doc"],inv["sap_date"])==(company,doc_type,doc,day.isoformat()):return
                raise BusinessError("El documento ya se vinculó. Un administrador debe reabrirlo para corregir.")
            if self.db.run(c,"SELECT id FROM gi_invoices WHERE voided=0 AND sap_company=? AND sap_type=? AND sap_doc=? AND sap_year=?",(company,doc_type,doc,day.year)).fetchone():
                raise BusinessError("El número de documento SAP ya está vinculado a otra factura.")
            self.db.run(c,"UPDATE gi_invoices SET sap_company=?,sap_type=?,sap_doc=?,sap_date=?,sap_year=?,linked_at=?,linked_by=? WHERE id=?",
                (company,doc_type,doc,day.isoformat(),day.year,now(),user["email"],iid))
            self._event(c,user,inv["folio"],"Vinculación SAP confirmada manualmente",f"{company} · {doc_type} · {doc}")
    def reopen_sap(self,user,iid,reason):
        role(user,"Administrador");reason=clean(reason,"motivo",300)
        with self.db.tx(True) as c:
            self._lock(c)
            inv=self._invoice(c,iid)
            if inv["voided"] or not inv["sap_doc"]:raise BusinessError("Factura sin vinculación activa.")
            self._event(c,user,inv["folio"],"Vinculación reabierta",f"{inv['sap_company']} · {inv['sap_doc']} | {reason}")
            self.db.run(c,"UPDATE gi_invoices SET sap_company=NULL,sap_type=NULL,sap_doc=NULL,sap_date=NULL,sap_year=NULL,linked_at=NULL,linked_by=NULL WHERE id=?",(iid,))
    def void_invoice(self,user,iid,reason):
        role(user,"Administrador");reason=clean(reason,"motivo de anulación interna",300)
        with self.db.tx(True) as c:
            self._lock(c)
            inv=self._invoice(c,iid)
            if inv["voided"]:return
            if inv["sap_doc"]:raise BusinessError("Revisa y reabre la vinculación SAP antes de anular el registro interno.")
            self.db.run(c,"UPDATE gi_invoices SET voided=1 WHERE id=?",(iid,))
            self.db.run(c,"UPDATE gi_invoice_receipts SET active=0 WHERE invoice_id=?",(iid,))
            self._event(c,user,inv["folio"],"Factura anulada en el control interno",reason)
    def events(self,user):
        self._permit(user)
        return self.db.read("SELECT * FROM gi_events ORDER BY created_at DESC,id DESC")
