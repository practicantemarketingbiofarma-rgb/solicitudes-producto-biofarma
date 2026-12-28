"""Inventario privado de Marketing y conteos informados por Almacén.
No altera el catálogo, las solicitudes ni las salidas anteriores.
"""
from datetime import date
import hashlib
import json
from carga_marketing import product_key
from db import BusinessError, ROLES, MOTIVOS, role, clean, count, date_value, now, today, ident

INTERNAL_CATEGORIES=("Promocional", "Promocional con caducidad", "Farmacéutico", "Suplemento", "Otro producto con caducidad")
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
    """CREATE TABLE IF NOT EXISTS mk_material_controls (
        code TEXT PRIMARY KEY REFERENCES mk_materials(code), category TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS mk_batches (
        id TEXT PRIMARY KEY, action TEXT NOT NULL, actor TEXT NOT NULL,
        digest TEXT NOT NULL, result TEXT NOT NULL, created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS mk_registry (
        number INTEGER PRIMARY KEY CHECK(number>0), kind TEXT NOT NULL,
        code TEXT NOT NULL, name TEXT NOT NULL, name_key TEXT NOT NULL,
        sap TEXT NOT NULL, created_at TEXT NOT NULL, actor TEXT NOT NULL,
        UNIQUE(kind,code,name)
    )""",
    """CREATE TABLE IF NOT EXISTS mk_promo_codes (
        registry_number INTEGER PRIMARY KEY REFERENCES mk_registry(number),
        number INTEGER UNIQUE NOT NULL CHECK(number>0)
    )""",
    """CREATE TABLE IF NOT EXISTS mk_promo_sequence (
        id INTEGER PRIMARY KEY CHECK(id=1), last_number INTEGER NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS mk_registry_name_idx ON mk_registry(name_key)",
    "CREATE INDEX IF NOT EXISTS mk_registry_sap_idx ON mk_registry(sap)",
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
            self._registry_lock(c)
            for sql in SCHEMA: self.db.run(c,sql)
            self._sync_registry(c)
    def _registry_lock(self,c):
        # All new sequence numbers are allocated inside a serialized write transaction.
        if self.db.pg:self.db.run(c,"SELECT pg_advisory_xact_lock(719042825)")
    def _next_number(self,c):
        return int(self.db.run(c,"SELECT COALESCE(MAX(number),0)+1 AS n FROM mk_registry").fetchone()["n"])
    def _append_registry(self,c,kind,code,name,sap,actor,number=None):
        n=self._next_number(c) if number is None else number
        self.db.run(c,"INSERT INTO mk_registry VALUES (?,?,?,?,?,?,?,?)",
                    (n,kind,code,name,product_key(name),sap,now(),actor))
        return n
    def _sync_registry(self,c):
        # Keep earlier materials and product balances visible, without re-keying movements.
        for r in self.db.run(c,"""SELECT m.code,m.name,m.actor FROM mk_materials m
             LEFT JOIN mk_registry g ON g.kind='Promocional' AND g.code=m.code AND g.name=m.name
             WHERE g.number IS NULL ORDER BY m.created_at,m.code""").fetchall():
            self._append_registry(c,"Promocional",r["code"],r["name"],"",r["actor"])
        for r in self.db.run(c,"""SELECT DISTINCT l.code,l.name FROM mk_lots l
             LEFT JOIN mk_registry g ON g.kind='Producto SAP' AND g.code=l.code AND g.name=l.name
             WHERE l.area='Marketing' AND l.kind='Producto SAP' AND g.number IS NULL ORDER BY l.code,l.name""").fetchall():
            self._append_registry(c,"Producto SAP",r["code"],r["name"],r["code"],"migracion")
        self._sync_promo_codes(c)
    def _sync_promo_codes(self,c):
        state=self.db.run(c,"SELECT last_number FROM mk_promo_sequence WHERE id=1").fetchone()
        rows=self.db.run(c,"""SELECT g.number FROM mk_registry g
            LEFT JOIN mk_material_controls t ON g.kind='Promocional' AND t.code=g.code
            LEFT JOIN mk_promo_codes p ON p.registry_number=g.number
            WHERE g.kind='Promocional' AND COALESCE(t.category,'Promocional') IN ('Promocional','Promocional con caducidad')
            AND p.registry_number IS NULL ORDER BY g.number""").fetchall()
        if state is None:
            # Preserve promotional labels already used by the previous release.
            last=0
            for r in rows:
                self.db.run(c,"INSERT INTO mk_promo_codes VALUES (?,?)",(r["number"],r["number"]))
                last=max(last,r["number"])
            self.db.run(c,"INSERT INTO mk_promo_sequence VALUES (1,?)",(last,))
        else:
            last=state["last_number"]
            for r in rows:
                last+=1
                self.db.run(c,"INSERT INTO mk_promo_codes VALUES (?,?)",(r["number"],last))
            self.db.run(c,"UPDATE mk_promo_sequence SET last_number=? WHERE id=1",(last,))
    def registry(self,user):
        role(user,*ROLES)
        return self.db.read("""SELECT g.*, CASE WHEN g.kind='Producto SAP' THEN 'Producto'
            WHEN COALESCE(t.category,'Promocional') IN ('Promocional','Promocional con caducidad') THEN 'Promocional'
            ELSE 'Producto' END AS item_type,
            CASE WHEN g.kind='Producto SAP' OR COALESCE(t.category,'Promocional')<>'Promocional'
            THEN 1 ELSE 0 END AS requires_expiry,p.number AS promo_number
            FROM mk_registry g LEFT JOIN mk_material_controls t ON g.kind='Promocional' AND t.code=g.code
            LEFT JOIN mk_promo_codes p ON p.registry_number=g.number
            ORDER BY g.number""")
    @staticmethod
    def internal_number(n):
        return f"MKT-{n:06d}"
    @staticmethod
    def _sap(sap):
        import re
        sap=clean(sap,"código SAP",100,False)
        if sap and not re.fullmatch(r"[A-Za-z0-9._/-]+",sap):
            raise BusinessError("El SAP debe ser una clave verificada, sin espacios.")
        return sap
    def _sap_available(self,c,sap,except_number=None):
        if not sap:return
        r=self.db.run(c,"SELECT number FROM mk_registry WHERE UPPER(sap)=? AND number<>?",
                      (sap.upper(),except_number or -1)).fetchone()
        if r is not None:raise BusinessError("Ese código SAP ya está asignado a otro artículo.")
    def _new_item(self,c,user,name,item_type,requires_expiry,sap):
        name=clean(name,"nombre del artículo",300)
        if item_type not in ("Producto","Promocional"):raise BusinessError("Selecciona el tipo de artículo.")
        if type(requires_expiry) is not bool:raise BusinessError("Confirma si el material requiere caducidad.")
        if self.db.run(c,"SELECT number FROM mk_registry WHERE name_key=?",(product_key(name),)).fetchone():
            raise BusinessError("Ya existe un artículo con ese nombre. Revisa la lista antes de darlo de alta.")
        self._sap_available(c,sap)
        category="Otro producto con caducidad" if item_type=="Producto" else (
            "Promocional con caducidad" if requires_expiry else "Promocional")
        n=self._next_number(c)
        # Preserve the stable storage key even if an official SAP is assigned later.
        code="__MKT__"+ident()
        self.db.run(c,"INSERT INTO mk_materials VALUES (?,?,?,?)",(code,name,now(),user["email"]))
        self.db.run(c,"INSERT INTO mk_material_controls VALUES (?,?)",(code,category))
        return self._append_registry(c,"Promocional",code,name,sap,user["email"],n)
    def register_item(self,user,name,item_type,requires_expiry,sap,operation):
        role(user,"Administrador")
        sap=self._sap(sap)
        if item_type=="Producto" and not sap:raise BusinessError("Los productos deben tener su código SAP oficial.")
        if item_type=="Promocional" and sap:raise BusinessError("Los promocionales reciben su código propio automáticamente.")
        def apply(c):
            self._registry_lock(c);self._sync_registry(c)
            n=self._new_item(c,user,name,item_type,requires_expiry,sap)
            self._sync_promo_codes(c)
            row=self.db.run(c,"SELECT number FROM mk_promo_codes WHERE registry_number=?",(n,)).fetchone()
            return {"number":n,"code":self.internal_number(row["number"]) if row else sap}
        return self._batch(user,operation,"Alta de artículo",[name,item_type,requires_expiry,sap],apply)
    def assign_sap(self,user,number,sap):
        role(user,"Administrador")
        sap=self._sap(sap)
        if not sap:raise BusinessError("Captura un código SAP verificado.")
        with self.db.tx(True) as c:
            self._registry_lock(c)
            r=self.db.run(c,"""SELECT g.sap,p.number AS promo_number FROM mk_registry g
                LEFT JOIN mk_promo_codes p ON p.registry_number=g.number WHERE g.number=?""",(number,)).fetchone()
            if r is None:raise BusinessError("Artículo no encontrado.")
            if r["promo_number"] is not None:raise BusinessError("Esta clave corresponde a un promocional, no a un producto SAP.")
            if r["sap"] and r["sap"]!=sap:raise BusinessError("El artículo ya tiene un SAP asignado. Contacta al administrador de datos para corregirlo.")
            self._sap_available(c,sap,number)
            self.db.run(c,"UPDATE mk_registry SET sap=? WHERE number=?",(sap,number))
    def add_sap_products(self,user,keys,operation):
        role(user,"Administrador")
        if not keys or len(keys)>500:raise BusinessError("Selecciona de 1 a 500 productos del catálogo SAP.")
        keys=[tuple(k) for k in keys]
        if any(len(k)!=3 or any(not isinstance(x,str) for x in k) for k in keys):
            raise BusinessError("Selección SAP inválida.")
        def apply(c):
            self._registry_lock(c);self._sync_registry(c)
            if self.db.pg:self.db.run(c,"SELECT pg_advisory_xact_lock_shared(719042823)")
            added=linked=existing=conflicts=0
            selections=[self._source_item(c,k) for k in keys]
            if len({r["sap"].upper() for r in selections})!=len(selections):
                raise BusinessError("Selecciona solo una descripción por código SAP.")
            for r in selections:
                sap=self._sap(r["sap"])
                if self.db.run(c,"SELECT number FROM mk_registry WHERE UPPER(sap)=?",(sap.upper(),)).fetchone():
                    existing+=1;continue
                rows=self.db.run(c,"""SELECT g.number,g.sap,p.number AS promo_number FROM mk_registry g
                    LEFT JOIN mk_promo_codes p ON p.registry_number=g.number WHERE g.name_key=?""",(product_key(r["producto"]),)).fetchall()
                if rows:
                    if len(rows)==1 and rows[0]["promo_number"] is None and not rows[0]["sap"]:
                        self.db.run(c,"UPDATE mk_registry SET sap=? WHERE number=?",(sap,rows[0]["number"]))
                        linked+=1
                    else:conflicts+=1
                    continue
                self._new_item(c,user,r["producto"],"Producto",True,sap)
                added+=1
            return {"nuevos":added,"vinculados":linked,"existentes":existing,"conflictos":conflicts}
        return self._batch(user,operation,"Incorporar catálogo SAP",keys,apply)
    def import_products(self,user,raw,selected,operation):
        from carga_marketing import parse_products
        role(user,"Administrador")
        names=parse_products(raw)
        selected=set(selected)
        if not selected or not selected.issubset(set(names)):raise BusinessError("Selecciona nombres válidos del Excel.")
        names=[n for n in names if n in selected]
        def apply(c):
            self._registry_lock(c);self._sync_registry(c)
            new=existing=conflicts=0
            for name in names:
                rows=self.db.run(c,"""SELECT g.kind,COALESCE(t.category,'Promocional') AS category FROM mk_registry g
                    LEFT JOIN mk_material_controls t ON g.kind='Promocional' AND t.code=g.code WHERE g.name_key=?""",(product_key(name),)).fetchall()
                if rows:
                    if len(rows)==1 and (rows[0]["kind"]=="Producto SAP" or rows[0]["category"] not in ("Promocional","Promocional con caducidad")):
                        existing+=1
                    else:conflicts+=1
                    continue
                self._new_item(c,user,name,"Producto",True,"")
                new+=1
            return {"nuevos":new,"existentes":existing,"conflictos":conflicts}
        return self._batch(user,operation,"Carga catálogo productos",names,apply)
    def receive_registered_batch(self,user,warehouse,items,reference,note,operation):
        role(user,"Marketing","Administrador")
        self._warehouse(warehouse)
        if not 1<=len(items)<=100 or len({x[0] for x in items})!=len(items):
            raise BusinessError("Selecciona entre 1 y 100 artículos distintos por entrada.")
        def apply(c):
            for i,(n,lot,expiry,qty) in enumerate(items):
                r=self.db.run(c,"""SELECT g.*,p.number AS promo_number FROM mk_registry g
                    LEFT JOIN mk_promo_codes p ON p.registry_number=g.number WHERE g.number=?""",(n,)).fetchone()
                if r is None:raise BusinessError("El artículo ya no está disponible.")
                if r["promo_number"] is None and not r["sap"]:
                    raise BusinessError("Vincula el SAP oficial del producto antes de registrar existencias.")
                line=self._line_id(operation,i)
                if r["kind"]=="Promocional":
                    self._receive(c,user,warehouse,"Promocional",r["code"],lot,expiry,qty,reference,note,line)
                else:
                    # Imported only from already recorded SAP lots, not an unverified SAP name.
                    lot,expiry=self._lot_fields(lot,expiry,True)
                    row=self._find_or_add(c,"Marketing","",warehouse,r["kind"],r["code"],r["name"],lot,expiry,user)
                    self._change(c,row,user,"Entrada",count(qty),"Recepción confirmada",
                        clean(reference,"referencia",300),clean(note,"observaciones",1000,False),line)
            return {"partidas":len(items),"piezas":sum(x[3] for x in items)}
        return self._batch(user,operation,"Entrada catálogo único",[warehouse,items,reference,note],apply)
    def materials(self,user):
        role(user,*ROLES)
        return self.db.read("""SELECT m.code,m.name,COALESCE(t.category,'Promocional') AS category
            FROM mk_materials m LEFT JOIN mk_material_controls t ON t.code=m.code ORDER BY m.name,m.code""")
    def register_material(self,user,code,name,category="Promocional"):
        role(user,"Marketing","Administrador")
        code=clean(code,"código interno",100).upper()
        name=clean(name,"nombre",300)
        if category not in INTERNAL_CATEGORIES:raise BusinessError("Selecciona la clasificación del artículo.")
        with self.db.tx(True) as c:
            cur=self.db.run(c,"INSERT INTO mk_materials VALUES (?,?,?,?) ON CONFLICT(code) DO NOTHING",
                            (code,name,now(),user["email"]))
            if cur.rowcount!=1: raise BusinessError("Ese código ya está registrado. Selecciónalo en el catálogo de artículos internos.")
            self.db.run(c,"INSERT INTO mk_material_controls VALUES (?,?)",(code,category))
    def lots(self,user,area=None):
        role(user,*ROLES)
        sql="""SELECT l.*,CASE WHEN l.kind='Producto SAP' THEN 'Producto SAP'
                ELSE COALESCE(t.category,'Promocional') END AS category,
                g.number AS registry_number, COALESCE(g.sap,CASE WHEN l.kind='Producto SAP' THEN l.code ELSE '' END) AS registry_sap,
                p.number AS promo_number
                FROM mk_lots l LEFT JOIN mk_material_controls t ON l.kind='Promocional' AND t.code=l.code
                LEFT JOIN mk_registry g ON l.area='Marketing' AND g.kind=l.kind AND g.code=l.code AND g.name=l.name
                LEFT JOIN mk_promo_codes p ON p.registry_number=g.number"""
        return self.db.read(sql+(" WHERE l.area=?" if area else "")+" ORDER BY l.warehouse,l.name,l.lot", (area,) if area else ())
    def history(self,user,area="Marketing"):
        role(user,*ROLES)
        return self.db.read("""SELECT m.*,l.warehouse,l.center,l.code,l.name,l.kind,l.lot,l.expiry,
             CASE WHEN l.kind='Producto SAP' THEN 'Producto SAP' ELSE COALESCE(t.category,'Promocional') END AS category,
             g.number AS registry_number, COALESCE(g.sap,CASE WHEN l.kind='Producto SAP' THEN l.code ELSE '' END) AS registry_sap,
                p.number AS promo_number
             FROM mk_movements m JOIN mk_lots l ON m.lot_id=l.id
             LEFT JOIN mk_material_controls t ON l.kind='Promocional' AND t.code=l.code
             LEFT JOIN mk_registry g ON l.area='Marketing' AND g.kind=l.kind AND g.code=l.code AND g.name=l.name
             LEFT JOIN mk_promo_codes p ON p.registry_number=g.number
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
    def _material(self,c,code):
        r=self.db.run(c,"SELECT code,name FROM mk_materials WHERE code=?"+(" FOR UPDATE" if self.db.pg else ""),(code,)).fetchone()
        if r is None:raise BusinessError("Selecciona un artículo interno registrado.")
        t=self.db.run(c,"SELECT category FROM mk_material_controls WHERE code=?",(code,)).fetchone()
        return dict(r),t["category"] if t else "Promocional"
    def _receive(self,c,user,warehouse,kind,item,lot,expiry,qty,reference,note,operation):
        role(user,"Marketing","Administrador")
        self._warehouse(warehouse)
        qty=count(qty)
        reference=clean(reference,"referencia o folio de origen",300)
        note=clean(note,"observaciones",1000,False)
        if kind=="Producto SAP":
            r=self._source_item(c,item);code,name=r["sap"],r["producto"]
            requires_expiry=True
        elif kind=="Promocional":
            r,category=self._material(c,item);code,name=r["code"],r["name"]
            requires_expiry=category!="Promocional"
        else:raise BusinessError("Tipo de artículo inválido.")
        lot,expiry=self._lot_fields(lot,expiry,requires_expiry)
        row=self._find_or_add(c,"Marketing","",warehouse,kind,code,name,lot,expiry,user)
        return self._change(c,row,user,"Entrada",qty,"Recepción confirmada",reference,note,operation)
    def receive(self,user,warehouse,kind,item,lot,expiry,qty,reference,note,operation):
        with self.db.tx(True) as c:
            return self._receive(c,user,warehouse,kind,item,lot,expiry,qty,reference,note,operation)
    def _withdraw(self,c,user,lot_id,qty,reason,reference,note,operation):
        role(user,"Marketing","Administrador")
        qty=count(qty)
        if reason not in MOTIVOS:raise BusinessError("Selecciona un objetivo válido.")
        reference=clean(reference,"destinatario o campaña",300)
        note=clean(note,"observaciones",1000,reason=="Otro (especificar)")
        r=self.db.run(c,"SELECT * FROM mk_lots WHERE id=? AND area='Marketing'"
                          +(" FOR UPDATE" if self.db.pg else ""),(lot_id,)).fetchone()
        if r is None:raise BusinessError("Lote no disponible.")
        self._warehouse(r["warehouse"])
        if r["kind"]=="Producto SAP" and not r["expiry"]:
            raise BusinessError("El producto necesita una caducidad válida.")
        if r["kind"]=="Promocional":
            t=self.db.run(c,"SELECT category FROM mk_material_controls WHERE code=?",(r["code"],)).fetchone()
            if t and t["category"]!="Promocional" and not r["expiry"]:
                raise BusinessError("El artículo necesita una caducidad válida antes de su salida.")
        return self._change(c,dict(r),user,"Salida",qty,reason,reference,note,operation)
    def withdraw(self,user,lot_id,qty,reason,reference,note,operation):
        with self.db.tx(True) as c:
            return self._withdraw(c,user,lot_id,qty,reason,reference,note,operation)
    @staticmethod
    def _line_id(batch_id,n):
        return hashlib.sha256(f"{batch_id}:{n}".encode()).hexdigest()[:32]
    def _batch(self,user,operation,action,payload,callback):
        if not isinstance(operation,str) or len(operation)!=32 or any(ch not in "0123456789abcdef" for ch in operation):
            raise BusinessError("Identificador de operación inválido.")
        digest=hashlib.sha256(json.dumps(payload,ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()
        with self.db.tx(True) as c:
            cur=self.db.run(c,"INSERT INTO mk_batches VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
                (operation,action,user["email"],digest,"",now()))
            if cur.rowcount!=1:
                previous=self.db.run(c,"SELECT * FROM mk_batches WHERE id=?",(operation,)).fetchone()
                if previous["digest"]!=digest or previous["actor"]!=user["email"] or previous["action"]!=action:
                    raise BusinessError("Esta operación ya se guardó con otros datos. Revisa la bitácora.")
                return json.loads(previous["result"])
            result=callback(c)
            self.db.run(c,"UPDATE mk_batches SET result=? WHERE id=?",(json.dumps(result),operation))
            return result
    def receive_batch(self,user,warehouse,items,reference,note,operation):
        role(user,"Marketing","Administrador")
        self._warehouse(warehouse)
        if not 1<=len(items)<=100:raise BusinessError("Selecciona entre 1 y 100 partidas por entrada.")
        def apply(c):
            for i,(kind,item,lot,expiry,qty) in enumerate(items):
                self._receive(c,user,warehouse,kind,item,lot,expiry,qty,reference,note,self._line_id(operation,i))
            return {"partidas":len(items),"piezas":sum(x[4] for x in items)}
        return self._batch(user,operation,"Entrada múltiple",[warehouse,items,reference,note],apply)
    def withdraw_batch(self,user,warehouse,items,reason,reference,note,operation):
        role(user,"Marketing","Administrador")
        self._warehouse(warehouse)
        if not 1<=len(items)<=100 or len({x[0] for x in items})!=len(items):
            raise BusinessError("Selecciona entre 1 y 100 lotes distintos por salida.")
        def apply(c):
            for i,(lid,qty) in enumerate(items):
                r=self.db.run(c,"SELECT warehouse FROM mk_lots WHERE id=? AND area='Marketing'",(lid,)).fetchone()
                if r is None or r["warehouse"]!=warehouse:raise BusinessError("Todas las partidas deben pertenecer al almacén seleccionado.")
                self._withdraw(c,user,lid,qty,reason,reference,note,self._line_id(operation,i))
            return {"partidas":len(items),"piezas":sum(x[1] for x in items)}
        return self._batch(user,operation,"Salida múltiple",[warehouse,items,reason,reference,note],apply)
    def import_inventory(self,user,raw,selected,reference,operation):
        """Carga inicial, nunca suma o reemplaza un saldo preexistente."""
        from carga_marketing import parse_inventory
        role(user,"Administrador")
        reference=clean(reference,"referencia del inventario validado",300)
        if not selected:raise BusinessError("Selecciona las filas que deseas cargar.")
        rows=[r for r in parse_inventory(raw,self.warehouses) if r["row"] in selected]
        if len(rows)!=len(set(selected)) or any(r["status"] not in ("Saldo inicial","Solo catálogo") for r in rows):
            raise BusinessError("La selección contiene filas que requieren revisión.")
        def apply(c):
            self._registry_lock(c)
            self._sync_registry(c)
            added=initial=skipped=pieces=0
            for r in sorted(rows,key=lambda x:(x["code"],x["warehouse"],x["row"])):
                prior=self.db.run(c,"SELECT code FROM mk_registry WHERE name_key=?",(product_key(r["name"]),)).fetchall()
                if any(x["code"].startswith("__MKT__") for x in prior):
                    if not self.db.run(c,"SELECT code FROM mk_materials WHERE code=?",(r["code"],)).fetchone():
                        raise BusinessError(f"Fila {r['row']}: ya existe un artículo manual con ese nombre. Excluye esta fila y revisa el código para evitar duplicados.")
                cur=self.db.run(c,"INSERT INTO mk_materials VALUES (?,?,?,?) ON CONFLICT(code) DO NOTHING",
                    (r["code"],r["name"],now(),user["email"]))
                if cur.rowcount==1:
                    self.db.run(c,"INSERT INTO mk_material_controls VALUES (?,?)",(r["code"],"Promocional"))
                    added+=1
                material,category=self._material(c,r["code"])
                if material["name"].casefold()!=r["name"].casefold() or category!="Promocional":
                    raise BusinessError(f"Fila {r['row']}: código existente con otra descripción o clasificación. Revisa antes de importar.")
                if r["status"]!="Saldo inicial":continue
                if self.db.run(c,"SELECT id FROM mk_lots WHERE area='Marketing' AND warehouse=? AND kind='Promocional' AND code=?",
                    (r["warehouse"],r["code"])).fetchone() is not None:
                    skipped+=1;continue
                row=self._find_or_add(c,"Marketing","",r["warehouse"],"Promocional",r["code"],material["name"],"","",user)
                self._change(c,row,user,"Conteo",r["quantity"],"Carga inicial validada",reference,f"Inventario General · fila {r['row']}",self._line_id(operation,r["row"]))
                initial+=1;pieces+=r["quantity"]
            self._sync_registry(c)
            return {"articulos_nuevos":added,"saldos_iniciales":initial,"saldos_existentes_omitidos":skipped,"piezas":pieces}
        return self._batch(user,operation,"Carga inicial privada",[rows,reference],apply)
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
