"""Inventario privado de Marketing y conteos informados por Almacén.
No altera el catálogo, las solicitudes ni las salidas anteriores.
"""
from datetime import date
from db import BusinessError, ROLES, MOTIVOS, role, clean, count, date_value, now, today, ident

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS mk_materials (
        code TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL,
        actor TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS mk_lots (
        id TEXT PRIMARY KEY, area TEXT NOT NULL CHECK(area IN ('Marketing','Almacén')),
        center TEXT NOT NULL, warehouse TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('Producto SAP','Promocional')),
        code TEXT NOT NULL, name TEXT NOT NULL, lot TEXT NOT NULL,
        expiry TEXT NOT NULL, quantity INTEGER NOT NULL CHECK(quantity>=0),
        updated_at TEXT NOT NULL, updated_by TEXT NOT NULL,
        UNIQUE(area,center,warehouse,kind,code,lot)
    )""",
    """CREATE TABLE IF NOT EXISTS mk_movements (
        id TEXT PRIMARY KEY, lot_id TEXT NOT NULL REFERENCES mk_lots(id),
        action TEXT NOT NULL CHECK(action IN ('Entrada','Salida','Conteo')),
        delta INTEGER NOT NULL, balance INTEGER NOT NULL CHECK(balance>=0),
        reason TEXT NOT NULL, reference TEXT NOT NULL, note TEXT NOT NULL,
        actor TEXT NOT NULL, actor_name TEXT NOT NULL, created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS mk_movements_lot_idx ON mk_movements(lot_id)",
    "CREATE INDEX IF NOT EXISTS mk_lots_expiry_idx ON mk_lots(expiry)"
)

def configured_warehouses(value):
    if not isinstance(value,(list,tuple)): return ()
    labels = tuple(dict.fromkeys(x.strip() for x in value if isinstance(x,str) and 0<len(x.strip())<=120))
    return labels

def expiry_status(expiry, at=None):
    if not expiry: return None,"Sin caducidad"
    days=(date.fromisoformat(expiry)-(at or today())).days
    if days<=0: return days,"🔴 Vencido / vence hoy"
    if days<=30: return days,"🟠 1–30 días"
    if days<=90: return days,"🟡 31–90 días"
    return days,"🟢 Más de 90 días"

class Stock:
    def __init__(self, db, marketing_warehouses):
        self.db=db
        self.warehouses=configured_warehouses(marketing_warehouses)
    def init(self):
        with self.db.tx(True) as c:
            if self.db.pg:
                schema=self.db.run(c,"SELECT current_schema() AS s").fetchone()["s"]
                if not schema or schema in ("public","information_schema") or schema.startswith("pg_"):
                    raise BusinessError("El inventario necesita un esquema privado.")
                self.db.run(c,"SELECT pg_advisory_xact_lock(719042824)")
            for sql in SCHEMA: self.db.run(c,sql)
    def materials(self,user):
        role(user,*ROLES)
        return self.db.read("SELECT code,name FROM mk_materials ORDER BY name,code")
    def register_material(self,user,code,name):
        role(user,"Marketing","Administrador")
        code=clean(code,"código interno",100).upper()
        name=clean(name,"nombre",300)
        with self.db.tx(True) as c:
            cur=self.db.run(c,"INSERT INTO mk_materials VALUES (?,?,?,?) ON CONFLICT(code) DO NOTHING",
                            (code,name,now(),user["email"]))
            if cur.rowcount!=1: raise BusinessError("Ese código ya está registrado. Selecciónalo en el catálogo de promocionales.")
    def lots(self,user,area=None):
        role(user,*ROLES)
        sql="SELECT * FROM mk_lots"
        return self.db.read(sql+(" WHERE area=?" if area else "")+" ORDER BY warehouse,name,lot", (area,) if area else ())
    def history(self,user,area="Marketing"):
        role(user,*ROLES)
        return self.db.read("""SELECT m.*,l.warehouse,l.center,l.code,l.name,l.kind,l.lot,l.expiry
             FROM mk_movements m JOIN mk_lots l ON m.lot_id=l.id
             WHERE l.area=? ORDER BY m.created_at DESC,m.id DESC""",(area,))
    def _source_item(self,c,key):
        if not isinstance(key,(tuple,list)) or len(key)!=3: raise BusinessError("Selecciona un producto SAP.")
        r=self.db.run(c,"SELECT * FROM catalog WHERE centro=? AND almacen=? AND sap=?",tuple(key)).fetchone()
        if r is None: raise BusinessError("El producto ya no está en el catálogo; vuelve a seleccionarlo.")
        return dict(r)
    def _lot_fields(self,lot,expiry,product):
        lot=clean(lot,"lote",100,product or expiry is not None)
        if product and expiry is None: raise BusinessError("Selecciona la caducidad del producto.")
        return lot,date_value(expiry,"caducidad").isoformat() if expiry is not None else ""
    def _warehouse(self,warehouse):
        if warehouse not in self.warehouses: raise BusinessError("Selecciona un almacén de Marketing habilitado.")
    def _find_or_add(self,c,area,center,warehouse,kind,code,name,lot,expiry,user):
        key=(area,center,warehouse,kind,code,lot)
        self.db.run(c,"""INSERT INTO mk_lots(id,area,center,warehouse,kind,code,name,lot,expiry,quantity,updated_at,updated_by)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(area,center,warehouse,kind,code,lot) DO NOTHING""",
            (ident(),*key[:5],name,lot,expiry,0,now(),user["name"]))
        row=self.db.run(c,"""SELECT * FROM mk_lots WHERE area=? AND center=? AND warehouse=? AND kind=? AND code=? AND lot=?"""
            +(" FOR UPDATE" if self.db.pg else ""),key).fetchone()
        if row["expiry"]!=expiry or row["name"]!=name:
            raise BusinessError("Ya existe ese código y lote con otra caducidad o descripción. Verifica el registro con un administrador.")
        return dict(row)
    def _change(self,c,row,user,action,quantity,reason,reference,note,operation):
        if not isinstance(operation,str) or len(operation)!=32 or any(ch not in "0123456789abcdef" for ch in operation):
            raise BusinessError("Identificador de movimiento inválido.")
        prior=self.db.run(c,"SELECT * FROM mk_movements WHERE id=?",(operation,)).fetchone()
        if prior is not None:
            same_quantity=(prior["balance"]==quantity if action=="Conteo" else
                           prior["delta"]==(-quantity if action=="Salida" else quantity))
            if (prior["lot_id"]!=row["id"] or prior["actor"]!=user["email"] or prior["action"]!=action
                or not same_quantity or prior["reason"]!=reason or prior["reference"]!=reference or prior["note"]!=note):
                raise BusinessError("Este registro ya fue confirmado con otros datos. Consulta la bitácora antes de continuar.")
            return prior["balance"]
        old=row["quantity"]
        if action=="Salida":
            if row["expiry"] and row["expiry"]<=today().isoformat():
                raise BusinessError("Lote vencido o que vence hoy: no se permite su salida para Marketing.")
            new=old-quantity
        elif action=="Entrada": new=old+quantity
        else: new=quantity
        if new<0: raise BusinessError("La cantidad solicitada supera la existencia registrada.")
        if new>2147483647: raise BusinessError("Existencia fuera del límite permitido.")
        self.db.run(c,"UPDATE mk_lots SET quantity=?,updated_at=?,updated_by=? WHERE id=?",
                    (new,now(),user["name"],row["id"]))
        self.db.run(c,"INSERT INTO mk_movements VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (operation,row["id"],action,new-old,new,reason,reference,note,user["email"],user["name"],now()))
        return new
    def receive(self,user,warehouse,kind,item,lot,expiry,qty,reference,note,operation):
        role(user,"Marketing","Administrador")
        self._warehouse(warehouse)
        qty=count(qty)
        reference=clean(reference,"referencia o folio de origen",300)
        note=clean(note,"observaciones",1000,False)
        if kind not in ("Producto SAP","Promocional"):raise BusinessError("Tipo de artículo inválido.")
        lot,expiry=self._lot_fields(lot,expiry,kind=="Producto SAP")
        with self.db.tx(True) as c:
            if kind=="Producto SAP":
                r=self._source_item(c,item); code,name=r["sap"],r["producto"]
            else:
                r=self.db.run(c,"SELECT code,name FROM mk_materials WHERE code=?",(item,)).fetchone()
                if r is None: raise BusinessError("Selecciona un promocional registrado.")
                code,name=r["code"],r["name"]
            row=self._find_or_add(c,"Marketing","",warehouse,kind,code,name,lot,expiry,user)
            return self._change(c,row,user,"Entrada",qty,"Recepción confirmada",reference,note,operation)
    def withdraw(self,user,lot_id,qty,reason,reference,note,operation):
        role(user,"Marketing","Administrador")
        qty=count(qty)
        if reason not in MOTIVOS:raise BusinessError("Selecciona un objetivo válido.")
        reference=clean(reference,"destinatario o campaña",300)
        note=clean(note,"observaciones",1000,reason=="Otro (especificar)")
        with self.db.tx(True) as c:
            r=self.db.run(c,"SELECT * FROM mk_lots WHERE id=? AND area='Marketing'"
                          +(" FOR UPDATE" if self.db.pg else ""),(lot_id,)).fetchone()
            if r is None:raise BusinessError("Lote no disponible.")
            self._warehouse(r["warehouse"])
            return self._change(c,dict(r),user,"Salida",qty,reason,reference,note,operation)
    def record_count(self,user,key,lot,expiry,qty,reference,note,operation):
        role(user,"Almacén","Administrador")
        if type(qty) is not int or not 0<=qty<=1000000:raise BusinessError("La existencia debe ser un entero entre 0 y 1,000,000.")
        lot,expiry=self._lot_fields(lot,expiry,True)
        reference=clean(reference,"referencia del conteo",300)
        note=clean(note,"observaciones",1000,False)
        with self.db.tx(True) as c:
            r=self._source_item(c,key)
            row=self._find_or_add(c,"Almacén",r["centro"],r["almacen"],"Producto SAP",r["sap"],r["producto"],lot,expiry,user)
            return self._change(c,row,user,"Conteo",qty,"Conteo informado por Almacén",reference,note,operation)
