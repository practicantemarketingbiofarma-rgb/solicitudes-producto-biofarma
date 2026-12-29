"""Solicitudes únicas para dos almacenes generales; extensión no destructiva."""
from db import (BusinessError, MOTIVOS, PRIORIDADES, ROLES,
                role, clean, count, date_value, today, now, ident)
from stock import Stock

PRODUCTS="Productos"
MARKETING="Marketing"
AREA_NAMES={PRODUCTS:"Almacén de productos",MARKETING:"Almacén de Marketing"}
MARKETING_CENTER="__MKT_SOLICITUD__"
AUTO_PRODUCT_CENTER="__AUTO_PRODUCT__"
AUTO_LOCATION="Por confirmar al surtir"

def warehouse_name(area,center,warehouse):
    if area==MARKETING:return warehouse
    aliases={"102":"Costco","DIG":"Digital","TER":"Tercería"}
    label=f"{aliases[warehouse]} ({warehouse})" if warehouse in aliases else warehouse
    return f"{label} · Centro {center}" if center else label

def valid_marketing_lot(r):
    return (r["quantity"]>0 and (
        (bool(r["expiry"]) and bool(r["lot"]) and r["expiry"]>today().isoformat())
        or (not r["expiry"] and r.get("category",r["kind"])=="Promocional")))

def _valid_id(value):
    if not isinstance(value,str) or len(value)!=32 or any(x not in "0123456789abcdef" for x in value):
        raise BusinessError("Identificador de operación inválido.")
    return value

class UnifiedRequests:
    def __init__(self,db,stock):
        self.db=db
        self.stock=stock
    def init(self):
        self.stock.init()
        with self.db.tx(True) as c:
            if self.db.pg:self.db.run(c,"SELECT pg_advisory_xact_lock(719042826)")
            self.db.run(c,"""CREATE TABLE IF NOT EXISTS mk_request_sources (
                line_id TEXT PRIMARY KEY REFERENCES lines(id),
                registry_number INTEGER NOT NULL REFERENCES mk_registry(number),
                sap_at_request TEXT NOT NULL
            )""")
            self.db.run(c,"""CREATE TABLE IF NOT EXISTS mk_request_routes (
                line_id TEXT NOT NULL REFERENCES lines(id), centro TEXT NOT NULL, almacen TEXT NOT NULL,
                PRIMARY KEY(line_id,centro,almacen)
            )""")
            self.db.run(c,"""CREATE TABLE IF NOT EXISTS mk_delivery_origins (
                delivery_id TEXT PRIMARY KEY REFERENCES deliveries(id), centro TEXT NOT NULL, almacen TEXT NOT NULL
            )""")
    def requests(self,user):
        role(user,*ROLES)
        return self.db.requests(user)
    def events(self,user,rid):
        role(user,*ROLES)
        return self.db.events(user,rid)
    def cancel(self,user,rid,reason):
        return self.db.cancel(user,rid,reason)
    def marketing_options(self,user):
        """Only lots with usable registered stock, not unconfirmed catalogue entries."""
        role(user,*ROLES)
        by_number={r["number"]:r for r in self.stock.registry(user)}
        options={}
        for lot in self.stock.lots(user,MARKETING):
            number=lot.get("registry_number")
            if number not in by_number or lot["warehouse"] not in self.stock.warehouses or not valid_marketing_lot(lot):
                continue
            key=(MARKETING,"",lot["warehouse"],str(number))
            if key not in options:
                r=by_number[number]
                if r["promo_number"] is None and not r["sap"]:continue
                promo=Stock.internal_number(r["promo_number"]) if r["promo_number"] is not None else ""
                sap=r["sap"] if not promo else ""
                options[key]={"name":r["name"],"code":promo or sap,"sap":sap,"promo_code":promo,
                              "available":0,"registry_number":number}
            options[key]["available"]+=lot["quantity"]
        return options
    def _available(self,c,warehouse,r):
        # Pending requests are intentionally not reservations. Revalidated at dispatch.
        rows=self.db.run(c,"""SELECT l.*, CASE WHEN l.kind='Producto SAP' THEN 'Producto SAP'
            ELSE COALESCE(t.category,'Promocional') END AS category FROM mk_lots l
            LEFT JOIN mk_material_controls t ON l.kind='Promocional' AND l.code=t.code
            WHERE l.area='Marketing' AND l.warehouse=? AND l.kind=? AND l.code=? AND l.name=?""",
            (warehouse,r["kind"],r["code"],r["name"])).fetchall()
        return sum(x["quantity"] for x in rows if valid_marketing_lot(dict(x)))
    def create(self,user,draft_id,reason,detail,destination,needed_date,priority,notes,items):
        role(user,"Marketing","Administrador")
        _valid_id(draft_id)
        if reason not in MOTIVOS or priority not in PRIORIDADES:raise BusinessError("Selecciona un objetivo y prioridad válidos.")
        detail=clean(detail,"campaña / actividad",300)
        destination=clean(destination,"destino / responsable",300)
        notes=clean(notes,"observaciones",1000,False)
        d=date_value(needed_date,"fecha requerida")
        if d<today():raise BusinessError("La fecha requerida no puede estar en el pasado.")
        if not items or len(items)>100:raise BusinessError("Agrega entre 1 y 100 partidas.")
        validated={}
        for key,qty in items:
            key=tuple(key)
            if len(key)!=4 or any(not isinstance(v,str) for v in key) or key[0] not in (PRODUCTS,MARKETING):
                raise BusinessError("Partida inválida.")
            if key[0]==MARKETING:
                self.stock._warehouse(key[2])
                if key[1] or not key[3].isdigit() or len(key[3])>10 or int(key[3])<1 or str(int(key[3]))!=key[3]:
                    raise BusinessError("Artículo de Marketing inválido.")
            elif key[1]==MARKETING_CENTER:
                raise BusinessError("Centro reservado para solicitudes de Marketing.")
            validated[key]=count(validated.get(key,0)+count(qty))
        folio=f"SOL-{today().year}-{draft_id[:12].upper()}"
        with self.db.tx(True) as c:
            cur=self.db.run(c,"INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
              (draft_id,folio,now(),user["email"],user["name"],reason,detail,destination,d.isoformat(),priority,notes,"Pendiente"))
            if cur.rowcount==0:
                old=self.db._request(c,draft_id)
                if old["requester"]!=user["email"]:raise BusinessError("Solicitud no disponible.")
                previous=self.db.run(c,"""SELECT l.centro,l.almacen,l.sap,l.qty,m.registry_number
                    FROM lines l LEFT JOIN mk_request_sources m ON l.id=m.line_id WHERE l.request_id=?""",(draft_id,)).fetchall()
                keys={(MARKETING,"",r["almacen"],str(r["registry_number"])) if r["registry_number"] is not None
                      else (PRODUCTS,r["centro"],r["almacen"],r["sap"]):r["qty"] for r in previous}
                if keys!=validated or any(old[k]!=v for k,v in (("reason",reason),("detail",detail),("destination",destination),
                    ("needed_date",d.isoformat()),("priority",priority),("notes",notes))):
                    raise BusinessError("Este folio ya se registró con otros datos; revisa el historial antes de continuar.")
                return old["folio"]
            if self.db.pg:
                self.db.run(c,"SELECT pg_advisory_xact_lock_shared(719042823)")
            for (area,center,warehouse,code),qty in validated.items():
                line_id=ident()
                if area==PRODUCTS:
                    p=self.db.run(c,"SELECT producto FROM catalog WHERE centro=? AND almacen=? AND sap=?",(center,warehouse,code)).fetchone()
                    if p is None:raise BusinessError("Un producto ya no pertenece al catálogo. Revisa el pedido.")
                    self.db.run(c,"INSERT INTO lines VALUES (?,?,?,?,?,?,?,?)",
                                (line_id,draft_id,center,warehouse,code,p["producto"],qty,0))
                else:
                    r=self.db.run(c,"""SELECT g.*,p.number AS promo_number FROM mk_registry g
                        LEFT JOIN mk_promo_codes p ON p.registry_number=g.number WHERE g.number=?""",(int(code),)).fetchone()
                    if r is None:raise BusinessError("Artículo de Marketing no encontrado.")
                    if r["promo_number"] is None and not r["sap"]:
                        raise BusinessError("Vincula el SAP oficial del producto antes de solicitarlo.")
                    if self._available(c,warehouse,r)<qty:
                        raise BusinessError(f"Existencia utilizable insuficiente en Marketing para {r['name']}. Revisa la cantidad.")
                    self.db.run(c,"INSERT INTO lines VALUES (?,?,?,?,?,?,?,?)",
                                (line_id,draft_id,MARKETING_CENTER,warehouse,Stock.internal_number(r["number"]),r["name"],qty,0))
                    self.db.run(c,"INSERT INTO mk_request_sources VALUES (?,?,?)",(line_id,r["number"],r["sap"] if r["promo_number"] is None else ""))
            self.db._event(c,draft_id,user,"Solicitud registrada",f"{len(validated)} partidas; {sum(validated.values())} piezas")
        return folio
    def request_options(self,user,catalog):
        """One selection per exact SAP + description, never a warehouse selector."""
        role(user,*ROLES)
        choices={}
        for k,v in catalog.items():
            key=(PRODUCTS,k[2],v["producto"])
            choices.setdefault(key,{"name":v["producto"],"code":k[2],"sap":k[2],"promo_code":"","available":None,
                                   "origins":[]})["origins"].append(k[:2])
        for (_,_,warehouse,number),row in self.marketing_options(user).items():
            key=(MARKETING,number,"")
            if key not in choices:
                choices[key]={**row,"available":0,"origins":[]}
            choices[key]["available"]+=row["available"]
            choices[key]["origins"].append(("",warehouse))
        return choices
    def create_auto(self,user,draft_id,reason,detail,destination,needed_date,priority,notes,items):
        role(user,"Marketing","Administrador")
        _valid_id(draft_id)
        if reason not in MOTIVOS or priority not in PRIORIDADES:raise BusinessError("Selecciona un objetivo y prioridad válidos.")
        detail=clean(detail,"campaña / actividad",300);destination=clean(destination,"destino / responsable",300)
        notes=clean(notes,"observaciones",1000,False)
        d=date_value(needed_date,"fecha requerida")
        if d<today():raise BusinessError("La fecha requerida no puede estar en el pasado.")
        if not items or len(items)>100:raise BusinessError("Agrega entre 1 y 100 partidas.")
        validated={}
        for key,qty in items:
            key=tuple(key)
            if len(key)!=3 or any(not isinstance(v,str) for v in key) or key[0] not in (PRODUCTS,MARKETING):
                raise BusinessError("Partida inválida.")
            if key[0]==PRODUCTS:
                clean(key[1],"SAP",100);clean(key[2],"producto",300)
            elif key[2] or not key[1].isdigit() or len(key[1])>10 or int(key[1])<1 or str(int(key[1]))!=key[1]:
                raise BusinessError("Artículo de Marketing inválido.")
            validated[key]=count(validated.get(key,0)+count(qty))
        folio=f"SOL-{today().year}-{draft_id[:12].upper()}"
        with self.db.tx(True) as c:
            cur=self.db.run(c,"INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
                (draft_id,folio,now(),user["email"],user["name"],reason,detail,destination,d.isoformat(),priority,notes,"Pendiente"))
            if cur.rowcount==0:
                old=self.db._request(c,draft_id)
                if old["requester"]!=user["email"]:raise BusinessError("Solicitud no disponible.")
                previous=self.db.run(c,"""SELECT l.sap,l.producto,l.qty,m.registry_number
                    FROM lines l LEFT JOIN mk_request_sources m ON l.id=m.line_id WHERE l.request_id=?""",(draft_id,)).fetchall()
                keys={(MARKETING,str(r["registry_number"]),"") if r["registry_number"] is not None else
                    (PRODUCTS,r["sap"],r["producto"]):r["qty"] for r in previous}
                if keys!=validated or any(old[k]!=v for k,v in (("reason",reason),("detail",detail),("destination",destination),
                    ("needed_date",d.isoformat()),("priority",priority),("notes",notes))):
                    raise BusinessError("Este folio ya se registró con otros datos; revisa el historial.")
                return old["folio"]
            if self.db.pg:self.db.run(c,"SELECT pg_advisory_xact_lock_shared(719042823)")
            for (area,code,name),qty in validated.items():
                line_id=ident()
                if area==PRODUCTS:
                    routes=[(r["centro"],r["almacen"]) for r in self.db.run(c,
                        "SELECT centro,almacen FROM catalog WHERE sap=? AND producto=? ORDER BY centro,almacen",(code,name)).fetchall()]
                    if not routes:raise BusinessError("El producto ya no pertenece al catálogo. Revisa el pedido.")
                    self.db.run(c,"INSERT INTO lines VALUES (?,?,?,?,?,?,?,?)",
                        (line_id,draft_id,AUTO_PRODUCT_CENTER+line_id,AUTO_LOCATION,code,name,qty,0))
                else:
                    r=self.db.run(c,"""SELECT g.*,p.number AS promo_number FROM mk_registry g
                        LEFT JOIN mk_promo_codes p ON p.registry_number=g.number WHERE g.number=?""",(int(code),)).fetchone()
                    if r is None or (r["promo_number"] is None and not r["sap"]):
                        raise BusinessError("Vincula el SAP oficial del producto antes de solicitarlo.")
                    routes=[("",w) for w in self.stock.warehouses]
                    if sum(self._available(c,w,r) for _,w in routes)<qty:
                        raise BusinessError(f"Existencia utilizable insuficiente para {r['name']}. Revisa la cantidad.")
                    self.db.run(c,"INSERT INTO lines VALUES (?,?,?,?,?,?,?,?)",
                        (line_id,draft_id,MARKETING_CENTER,AUTO_LOCATION,Stock.internal_number(r["number"]),r["name"],qty,0))
                    self.db.run(c,"INSERT INTO mk_request_sources VALUES (?,?,?)",(line_id,r["number"],r["sap"] if r["promo_number"] is None else ""))
                for center,wh in routes:
                    self.db.run(c,"INSERT INTO mk_request_routes VALUES (?,?,?)",(line_id,center,wh))
            self.db._event(c,draft_id,user,"Solicitud registrada",f"{len(validated)} partidas; {sum(validated.values())} piezas; origen determinado al surtir según catálogo")
        return folio
    def product_origins(self,user,line):
        role(user,"Almacén","Administrador")
        if line.get("area")!=PRODUCTS:return []
        if not line.get("route_count"):
            return [(line["center_label"],line["almacen"])]
        return [(r["centro"],r["almacen"]) for r in self.db.read("""SELECT a.centro,a.almacen
            FROM mk_request_routes a JOIN lines l ON l.id=a.line_id JOIN catalog c
            ON c.centro=a.centro AND c.almacen=a.almacen AND c.sap=l.sap AND c.producto=l.producto
            WHERE a.line_id=? ORDER BY a.centro,a.almacen""",(line["id"],))]
    @staticmethod
    def _decorate(row):
        r=dict(row)
        is_marketing=r.get("registry_number") is not None
        r["area"]=MARKETING if is_marketing else PRODUCTS
        r["area_label"]=AREA_NAMES[r["area"]]
        r["center_label"]="" if is_marketing else r["centro"]
        if r.get("route_count"):
            r["almacen"]=r.get("single_warehouse") if r["route_count"]==1 else AUTO_LOCATION
            r["center_label"]=r.get("single_center") if r["route_count"]==1 and not is_marketing else ""
        promo=r.get("promo_number")
        r["actual_sap"]=(r.get("sap_at_request") or r.get("current_sap") or "") if is_marketing and promo is None else (r["sap"] if not is_marketing else "")
        r["internal_code"]=Stock.internal_number(promo) if is_marketing and promo is not None else ""
        r["article_code"]=r["internal_code"] or r["actual_sap"] or "SAP pendiente"
        return r
    def details(self,user,rid):
        role(user,*ROLES)
        where="r.id=?";args=[rid]
        if user["role"]=="Marketing":where+=" AND r.requester=?";args.append(user["email"])
        return [self._decorate(x) for x in self.db.read("""SELECT l.*,m.registry_number,m.sap_at_request,g.sap AS current_sap,p.number AS promo_number,
            (SELECT COUNT(*) FROM mk_request_routes a WHERE a.line_id=l.id) AS route_count,
            (SELECT MIN(centro) FROM mk_request_routes a WHERE a.line_id=l.id) AS single_center,
            (SELECT MIN(almacen) FROM mk_request_routes a WHERE a.line_id=l.id) AS single_warehouse
            FROM lines l JOIN requests r ON l.request_id=r.id LEFT JOIN mk_request_sources m ON m.line_id=l.id
            LEFT JOIN mk_registry g ON g.number=m.registry_number LEFT JOIN mk_promo_codes p ON p.registry_number=g.number
            WHERE """+where+" ORDER BY l.almacen,l.producto",args)]
    def deliveries(self,user,rid=None):
        role(user,*ROLES)
        cond=[];args=[]
        if user["role"]=="Marketing":cond.append("r.requester=?");args.append(user["email"])
        if rid:cond.append("r.id=?");args.append(rid)
        return [self._decorate(x) for x in self.db.read("""SELECT d.id AS delivery_id,r.folio,r.reason,r.detail,r.requester_name,r.destination,COALESCE(o.centro,l.centro) AS centro,COALESCE(o.almacen,l.almacen) AS almacen,l.sap,l.producto,
                     m.registry_number,m.sap_at_request,g.sap AS current_sap,p.number AS promo_number,d.qty,d.lot,d.expiry,d.created_at,d.actor_name,d.note
                     FROM deliveries d JOIN lines l ON l.id=d.line_id JOIN requests r ON r.id=l.request_id
                     LEFT JOIN mk_request_sources m ON m.line_id=l.id
                     LEFT JOIN mk_registry g ON g.number=m.registry_number LEFT JOIN mk_promo_codes p ON p.registry_number=g.number
                     LEFT JOIN mk_delivery_origins o ON o.delivery_id=d.id"""
                     +(" WHERE "+" AND ".join(cond) if cond else "")+" ORDER BY d.created_at DESC",args)]
    def eligible_lots(self,user,line):
        role(user,"Almacén","Administrador")
        if line.get("area")!=MARKETING or not (line.get("actual_sap") or line.get("internal_code")):return []
        routes=self.db.read("SELECT almacen FROM mk_request_routes WHERE line_id=?",(line["id"],))
        warehouses={r["almacen"] for r in routes} if routes else {line["almacen"]}
        return sorted([r for r in self.stock.lots(user,MARKETING)
            if r["warehouse"] in warehouses and r["warehouse"] in self.stock.warehouses and r["registry_number"]==line["registry_number"] and valid_marketing_lot(r)],
            key=lambda r:(r["expiry"] or "9999-12-31",r["warehouse"],r["lot"]))
    def deliver_product(self,user,line_id,qty,lot,expiry,note,delivery_id,origin=None):
        role(user,"Almacén","Administrador")
        if self.db.read("SELECT line_id FROM mk_request_sources WHERE line_id=?",(line_id,)):
            raise BusinessError("Surtir esta partida desde un lote registrado de Marketing.")
        if not self.db.read("SELECT line_id FROM mk_request_routes WHERE line_id=?",(line_id,)):
            return self.db.deliver(user,line_id,qty,lot,expiry,note,delivery_id)
        _valid_id(delivery_id);qty=count(qty);lot=clean(lot,"lote",100);note=clean(note,"observaciones",500,False)
        expiry=date_value(expiry,"fecha de caducidad")
        if not isinstance(origin,(tuple,list)) or len(origin)!=2:raise BusinessError("Confirma el subalmacén de origen.")
        if expiry<=today():raise BusinessError("No se permite surtir producto vencido o que caduca hoy.")
        center,wh=origin
        with self.db.tx(True) as c:
            line=self.db.run(c,"SELECT * FROM lines WHERE id=?",(line_id,)).fetchone()
            if line is None:raise BusinessError("La partida no existe.")
            order=self.db._request(c,line["request_id"])
            existing=self.db.run(c,"""SELECT d.line_id,d.actor,d.qty,d.lot,d.expiry,d.note,o.centro,o.almacen
                FROM deliveries d LEFT JOIN mk_delivery_origins o ON o.delivery_id=d.id WHERE d.id=?""",(delivery_id,)).fetchone()
            if existing:
                if any(existing[k]!=v for k,v in (("line_id",line_id),("actor",user["email"]),("qty",qty),("lot",lot),
                    ("expiry",expiry.isoformat()),("note",note),("centro",center),("almacen",wh))):
                    raise BusinessError("Operación ya confirmada con otros datos; revisa el historial.")
                return order["status"]
            if order["status"] not in ("Pendiente","Parcial"):raise BusinessError("La solicitud ya está cerrada.")
            if self.db.pg:self.db.run(c,"SELECT pg_advisory_xact_lock_shared(719042823)")
            allowed=self.db.run(c,"""SELECT a.line_id FROM mk_request_routes a JOIN catalog g
                ON g.centro=a.centro AND g.almacen=a.almacen AND g.sap=? AND g.producto=?
                WHERE a.line_id=? AND a.centro=? AND a.almacen=?""",(line["sap"],line["producto"],line_id,center,wh)).fetchone()
            if not allowed:raise BusinessError("El subalmacén no corresponde al producto solicitado o cambió el catálogo.")
            cur=self.db.run(c,"UPDATE lines SET delivered=delivered+? WHERE id=? AND delivered+?<=qty",(qty,line_id,qty))
            if cur.rowcount!=1:raise BusinessError("Cantidad superior a la pendiente de surtir.")
            self.db.run(c,"INSERT INTO deliveries VALUES (?,?,?,?,?,?,?,?,?)",
                (delivery_id,line_id,qty,lot,expiry.isoformat(),now(),user["email"],user["name"],note))
            self.db.run(c,"INSERT INTO mk_delivery_origins VALUES (?,?,?)",(delivery_id,center,wh))
            rem=self.db.run(c,"SELECT SUM(qty-delivered) AS remaining FROM lines WHERE request_id=?",(order["id"],)).fetchone()["remaining"]
            status="Surtida" if rem==0 else "Parcial"
            self.db.run(c,"UPDATE requests SET status=? WHERE id=?",(status,order["id"]))
            self.db._event(c,order["id"],user,"Salida registrada",f"{line['sap']} / {warehouse_name(PRODUCTS,center,wh)}: {qty} pzas; lote {lot}; caducidad {expiry.isoformat()}; {status}")
            return status
    def deliver_marketing(self,user,line_id,stock_lot_id,qty,note,delivery_id):
        role(user,"Almacén","Administrador")
        _valid_id(delivery_id)
        qty=count(qty);note=clean(note,"observaciones",500,False)
        with self.db.tx(True) as c:
            line=self.db.run(c,"""SELECT l.*,m.registry_number FROM lines l JOIN mk_request_sources m ON l.id=m.line_id
                                  WHERE l.id=?""",(line_id,)).fetchone()
            if line is None:raise BusinessError("Partida de Marketing no encontrada.")
            order=self.db._request(c,line["request_id"])
            existing=self.db.run(c,"SELECT line_id,qty,actor,note FROM deliveries WHERE id=?",(delivery_id,)).fetchone()
            if existing:
                mov=self.db.run(c,"SELECT lot_id FROM mk_movements WHERE id=?",(delivery_id,)).fetchone()
                if (existing["line_id"]!=line_id or existing["actor"]!=user["email"] or existing["qty"]!=qty
                    or existing["note"]!=note or not mov or mov["lot_id"]!=stock_lot_id):
                    raise BusinessError("Operación ya confirmada con otros datos; revisa el historial.")
                return order["status"]
            if order["status"] not in ("Pendiente","Parcial"):
                raise BusinessError("La solicitud ya está cerrada.")
            reg=self.db.run(c,"""SELECT g.kind,g.code,g.name,g.sap,p.number AS promo_number FROM mk_registry g
                LEFT JOIN mk_promo_codes p ON p.registry_number=g.number WHERE g.number=?""",(line["registry_number"],)).fetchone()
            if reg is None:raise BusinessError("Artículo no disponible.")
            if reg["promo_number"] is None and not reg["sap"]:
                raise BusinessError("Vincula el SAP oficial del producto antes de surtirlo.")
            row=self.db.run(c,"""SELECT * FROM mk_lots WHERE id=? AND area='Marketing' AND kind=? AND code=? AND name=?"""
                +(" FOR UPDATE" if self.db.pg else ""),(stock_lot_id,reg["kind"],reg["code"],reg["name"])).fetchone()
            if row is None:raise BusinessError("El lote no pertenece al artículo solicitado.")
            routes=self.db.run(c,"SELECT almacen FROM mk_request_routes WHERE line_id=?",(line_id,)).fetchall()
            allowed={r["almacen"] for r in routes} if routes else {line["almacen"]}
            if row["warehouse"] not in allowed:raise BusinessError("El lote no pertenece a una ubicación permitida para esta solicitud.")
            self.stock._warehouse(row["warehouse"])
            category=self.db.run(c,"SELECT category FROM mk_material_controls WHERE code=?",(row["code"],)).fetchone()
            data=dict(row);data["category"]="Producto SAP" if row["kind"]=="Producto SAP" else (category["category"] if category else "Promocional")
            if not valid_marketing_lot(data) or qty>row["quantity"]:
                raise BusinessError("El lote no tiene suficientes piezas utilizables o está vencido.")
            cur=self.db.run(c,"UPDATE lines SET delivered=delivered+? WHERE id=? AND delivered+?<=qty",(qty,line_id,qty))
            if cur.rowcount!=1:raise BusinessError("Cantidad superior a la pendiente de surtir.")
            # Both the stock withdrawal and fulfilment commit together, never twice.
            self.stock._change(c,data,user,"Salida",qty,order["reason"],order["folio"],note,delivery_id)
            self.db.run(c,"INSERT INTO deliveries VALUES (?,?,?,?,?,?,?,?,?)",
                (delivery_id,line_id,qty,row["lot"],row["expiry"],now(),user["email"],user["name"],note))
            self.db.run(c,"INSERT INTO mk_delivery_origins VALUES (?,?,?)",(delivery_id,"",row["warehouse"]))
            rem=self.db.run(c,"SELECT SUM(qty-delivered) AS remaining FROM lines WHERE request_id=?",(order["id"],)).fetchone()["remaining"]
            status="Surtida" if rem==0 else "Parcial"
            self.db.run(c,"UPDATE requests SET status=? WHERE id=?",(status,order["id"]))
            self.db._event(c,order["id"],user,"Salida registrada",f"{Stock.internal_number(reg['promo_number']) if reg['promo_number'] is not None else reg['sap']} / Marketing / {row['warehouse']}: {qty} pzas; lote {row['lot'] or 'No aplica'}; caducidad {row['expiry'] or 'No aplica'}; {status}")
            return status
