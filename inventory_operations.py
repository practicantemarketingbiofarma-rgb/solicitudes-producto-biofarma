"""Transferencias internas y arqueos, sobre los saldos registrados existentes."""
from db import BusinessError, ROLES, role, count, clean, ident, now, today
from stock import Stock
from carga_marketing import product_key

SCHEMA=(
"""CREATE TABLE IF NOT EXISTS mk_transfers (
 id TEXT PRIMARY KEY REFERENCES mk_batches(id), folio TEXT NOT NULL UNIQUE,
 origin_area TEXT NOT NULL, origin_center TEXT NOT NULL, origin_warehouse TEXT NOT NULL,
 destination_area TEXT NOT NULL, destination_center TEXT NOT NULL, destination_warehouse TEXT NOT NULL,
 reference TEXT NOT NULL, note TEXT NOT NULL, actor TEXT NOT NULL, actor_name TEXT NOT NULL,
 created_at TEXT NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS mk_transfer_lines (
 transfer_id TEXT NOT NULL REFERENCES mk_transfers(id), position INTEGER NOT NULL,
 origin_lot TEXT NOT NULL REFERENCES mk_lots(id), destination_lot TEXT NOT NULL REFERENCES mk_lots(id),
 sap TEXT NOT NULL, promo_code TEXT NOT NULL, name TEXT NOT NULL, lot TEXT NOT NULL, expiry TEXT NOT NULL,
 qty INTEGER NOT NULL CHECK(qty>0), origin_before INTEGER NOT NULL, origin_after INTEGER NOT NULL,
 destination_before INTEGER NOT NULL, destination_after INTEGER NOT NULL,
 PRIMARY KEY(transfer_id,position))""",
"""CREATE TABLE IF NOT EXISTS mk_movement_numbers (
 number BIGINT PRIMARY KEY CHECK(number>0),
 source_kind TEXT NOT NULL CHECK(source_kind IN ('stock','transfer','delivery')),
 source_id TEXT NOT NULL,
 UNIQUE(source_kind,source_id))""",
)
def location_for(row):
    return row["area"],row["center"],row["warehouse"]

class InventoryOperations:
    def __init__(self,stock):
        self.stock=stock
        self.db=stock.db
    def init(self):
        with self.db.tx(True) as c:
            if self.db.pg:self.db.run(c,"SELECT pg_advisory_xact_lock(719042827)")
            for sql in SCHEMA:self.db.run(c,sql)
            self._sync_movement_numbers(c)
    def _sync_movement_numbers(self,c):
        """Allocate stable numbers for each actual operation, not each transfer line."""
        # Calls are serialized by the same advisory lock as the inventory schema.
        # Existing movement IDs, folios and balances remain untouched.
        self.db.run(c,"""WITH sources AS (
            SELECT 'stock' AS kind,id AS source_id,created_at AS stamp FROM mk_movements
            UNION ALL SELECT 'transfer',id,created_at FROM mk_transfers
            UNION ALL SELECT 'delivery',d.id,d.created_at FROM deliveries d
                LEFT JOIN mk_request_sources m ON m.line_id=d.line_id WHERE m.line_id IS NULL
        ), missing AS (
            SELECT s.kind,s.source_id,s.stamp FROM sources s
            LEFT JOIN mk_movement_numbers n ON n.source_kind=s.kind AND n.source_id=s.source_id
            WHERE n.number IS NULL
        ), base AS (SELECT COALESCE(MAX(number),0) AS n FROM mk_movement_numbers)
        INSERT INTO mk_movement_numbers(number,source_kind,source_id)
        SELECT base.n+ROW_NUMBER() OVER(ORDER BY missing.stamp,missing.kind,missing.source_id),
            missing.kind,missing.source_id FROM missing CROSS JOIN base""")
    def movement_numbers(self,user):
        role(user,*ROLES)
        with self.db.tx(True) as c:
            if self.db.pg:self.db.run(c,"SELECT pg_advisory_xact_lock(719042827)")
            self._sync_movement_numbers(c)
            return {(r["source_kind"],r["source_id"]):f"MOV-{r['number']:06d}" for r in self.db.run(c,
                "SELECT number,source_kind,source_id FROM mk_movement_numbers").fetchall()}
    def locations(self,user,catalog):
        role(user,*ROLES)
        return sorted({("Marketing","",w) for w in self.stock.warehouses}|
                      {("Almacén",k[0],k[1]) for k in catalog})
    @staticmethod
    def _permissions(user,origin,destination=None):
        role(user,*ROLES)
        if user["role"]=="Marketing" and (origin[0]!="Marketing" or (destination and destination[0]!="Marketing")):
            raise BusinessError("Los movimientos del almacén de productos requieren perfil Almacén o Administrador.")
    def _validate_location(self,c,loc):
        if not isinstance(loc,(tuple,list)) or len(loc)!=3 or any(not isinstance(v,str) for v in loc):
            raise BusinessError("Ubicación inválida.")
        area,center,wh=loc
        if area=="Marketing":
            if center:raise BusinessError("Centro de Marketing inválido.")
            self.stock._warehouse(wh)
        elif area=="Almacén":
            if not self.db.run(c,"SELECT 1 FROM catalog WHERE centro=? AND almacen=? LIMIT 1",(center,wh)).fetchone():
                raise BusinessError("El subalmacén de productos no está activo en el catálogo.")
        else:raise BusinessError("Área inválida.")
    def _registry(self,c,row):
        return self.db.run(c,"""SELECT g.*,p.number AS promo_number FROM mk_registry g
            LEFT JOIN mk_promo_codes p ON p.registry_number=g.number
            WHERE g.kind=? AND g.code=? AND g.name=?""",(row["kind"],row["code"],row["name"])).fetchone()
    def _destination_item(self,c,row,dest):
        """Same storage key within Marketing; official SAP only across areas."""
        if row["area"]=="Marketing":
            r=self._registry(c,row)
            if not r:raise BusinessError("El artículo no está vinculado al catálogo de Marketing.")
            sap=r["sap"] if r["promo_number"] is None else ""
            promo=Stock.internal_number(r["promo_number"]) if r["promo_number"] is not None else ""
            if not (sap or promo):raise BusinessError("El artículo requiere vincular su SAP oficial.")
        else:
            source=self.stock._source_item(c,(row["center"],row["warehouse"],row["code"]))
            if source["producto"]!=row["name"]:raise BusinessError("La descripción del producto de origen cambió; valida el catálogo.")
            sap=row["code"];promo=""
        if dest[0]=="Almacén":
            if not sap:raise BusinessError("Un promocional no puede ingresar al almacén de productos sin SAP oficial.")
            target=self.stock._source_item(c,(dest[1],dest[2],sap))
            if product_key(target["producto"])!=product_key(row["name"]):
                raise BusinessError("La descripción del destino difiere de la del origen. Valida SAP y presentación con Almacén.")
            return ("Producto SAP",sap,target["producto"],sap,"")
        if row["area"]=="Marketing":
            return (row["kind"],row["code"],row["name"],sap,promo)
        matches=self.db.run(c,"""SELECT g.* FROM mk_registry g LEFT JOIN mk_promo_codes p ON p.registry_number=g.number
            WHERE g.sap=? AND p.registry_number IS NULL""",(sap,)).fetchall()
        exact=[r for r in matches if product_key(r["name"])==product_key(row["name"])]
        if len(exact)!=1 or len(matches)!=1:
            raise BusinessError("Vincula este SAP y su descripción en el catálogo de Marketing antes de transferirlo.")
        r=exact[0]
        return (r["kind"],r["code"],r["name"],sap,"")
    def transfer(self,user,origin,destination,items,reference,note,operation):
        if not isinstance(origin,(list,tuple)) or not isinstance(destination,(list,tuple)) or len(origin)!=3 or len(destination)!=3:
            raise BusinessError("Selecciona origen y destino.")
        origin,destination=tuple(origin),tuple(destination)
        self._permissions(user,origin,destination)
        if origin==destination:raise BusinessError("Elige un destino diferente al origen.")
        reference=clean(reference,"referencia del traslado",300)
        note=clean(note,"observaciones",1000,False)
        if not items or len(items)>100:raise BusinessError("Selecciona entre 1 y 100 lotes.")
        validated={}
        for lot_id,qty in items:
            if not isinstance(lot_id,str) or len(lot_id)!=32:raise BusinessError("Lote inválido.")
            if lot_id in validated:raise BusinessError("No repitas el mismo lote en el traslado.")
            validated[lot_id]=count(qty)
        def apply(c):
            if self.db.pg:
                self.db.run(c,"SELECT pg_advisory_xact_lock(719042827)")
                self.db.run(c,"SELECT pg_advisory_xact_lock_shared(719042823)")
            self._validate_location(c,origin);self._validate_location(c,destination)
            folio=f"TRA-{today().year}-{operation[:12].upper()}"
            stamp=now()
            self.db.run(c,"INSERT INTO mk_transfers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (operation,folio,*origin,*destination,reference,note,user["email"],user["name"],stamp))
            for pos,(lot_id,qty) in enumerate(sorted(validated.items())):
                row=self.db.run(c,"SELECT * FROM mk_lots WHERE id=?"+(" FOR UPDATE" if self.db.pg else ""),(lot_id,)).fetchone()
                if not row or location_for(row)!=origin:raise BusinessError("Un lote no pertenece al almacén de origen.")
                row=dict(row)
                if row["quantity"]<qty:raise BusinessError("Existencia insuficiente en uno de los lotes; no se registró el traslado.")
                # No movement of expired stock through the ordinary usable inventory workflow.
                if row["expiry"] and row["expiry"]<=today().isoformat():raise BusinessError("Lote vencido o que vence hoy: solicita revisión de Calidad.")
                kind,code,name,sap,promo=self._destination_item(c,row,destination)
                if sap and (not row["lot"] or not row["expiry"]):raise BusinessError("El producto requiere lote y caducidad.")
                if row["area"]=="Marketing" and row["kind"]=="Promocional":
                    category=self.db.run(c,"SELECT category FROM mk_material_controls WHERE code=?",(row["code"],)).fetchone()
                    if category and category["category"]!="Promocional" and (not row["lot"] or not row["expiry"]):
                        raise BusinessError("El artículo requiere lote y caducidad.")
                target=self.stock._find_or_add(c,*destination,kind,code,name,row["lot"],row["expiry"],user)
                before=row["quantity"];after=before-qty
                dest_before=target["quantity"];dest_after=dest_before+qty
                if dest_after>2147483647:raise BusinessError("La cantidad supera el límite de inventario.")
                self.db.run(c,"UPDATE mk_lots SET quantity=?,updated_at=?,updated_by=? WHERE id=?",(after,stamp,user["name"],row["id"]))
                self.db.run(c,"UPDATE mk_lots SET quantity=?,updated_at=?,updated_by=? WHERE id=?",(dest_after,stamp,user["name"],target["id"]))
                self.db.run(c,"INSERT INTO mk_transfer_lines VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (operation,pos,row["id"],target["id"],sap,promo,row["name"],row["lot"],row["expiry"],qty,before,after,dest_before,dest_after))
            return {"folio":folio,"partidas":len(validated),"piezas":sum(validated.values())}
        result=self.stock._batch(user,operation,"Transferencia",[origin,destination,sorted(validated.items()),reference,note],apply)
        return {**result,"movement_number":self.movement_numbers(user)[("transfer",operation)]}
    def recount(self,user,lot_id,qty,reference,note,operation):
        role(user,*ROLES)
        if type(qty) is not int or not 0<=qty<=1000000:raise BusinessError("Captura un saldo físico entero entre 0 y 1,000,000.")
        reference=clean(reference,"referencia del arqueo",300);note=clean(note,"observaciones",1000,False)
        with self.db.tx(True) as c:
            row=self.db.run(c,"SELECT * FROM mk_lots WHERE id=?"+(" FOR UPDATE" if self.db.pg else ""),(lot_id,)).fetchone()
            if not row:raise BusinessError("Lote no disponible.")
            loc=location_for(row)
            self._permissions(user,loc)
            self._validate_location(c,loc)
            return self.stock._change(c,dict(row),user,"Conteo",qty,"Arqueo / conteo físico",reference,note,operation)
    def transfers(self,user):
        role(user,*ROLES)
        return self.db.read("""SELECT t.*,l.position,l.sap,l.promo_code,l.name,l.lot,l.expiry,l.qty,l.origin_before,
            l.origin_after,l.destination_before,l.destination_after FROM mk_transfers t JOIN mk_transfer_lines l
            ON l.transfer_id=t.id ORDER BY t.created_at DESC,t.id,l.position""")
