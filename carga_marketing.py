"""Lectura de inventario general. No importa hojas históricas ni presume lotes."""
from collections import defaultdict
from io import BytesIO
import re
import unicodedata
from zipfile import ZipFile
from openpyxl import load_workbook

def norm(v):
    return " ".join("".join(x for x in unicodedata.normalize("NFKD",str(v or "")) if not unicodedata.combining(x)).upper().split())

def label(v):
    return " ".join(str(v or "").split())

def warehouse_mapping(warehouses):
    mapping=defaultdict(set)
    for w in warehouses:
        mapping[norm(w)].add(w)
        short=re.sub(r"\s*\([^()]+\)\s*$","",norm(w))
        mapping[short].add(w)
    return {k:next(iter(v)) for k,v in mapping.items() if len(v)==1}

def parse_inventory(raw,warehouses):
    if not isinstance(raw,bytes) or not raw or len(raw)>15*1024*1024:
        raise ValueError("Selecciona un Excel .xlsx de hasta 15 MB.")
    try:
        with ZipFile(BytesIO(raw)) as z:
            if len(z.infolist())>3000 or sum(f.file_size for f in z.infolist())>100*1024*1024:
                raise ValueError("El Excel excede el tamaño admitido.")
        book=load_workbook(BytesIO(raw),read_only=True,data_only=True,keep_links=False)
    except Exception:
        raise ValueError("No se pudo leer un archivo Excel .xlsx válido.") from None
    try:
        names=[n for n in book.sheetnames if norm(n)=="INVENTARIO GENERAL"]
        if len(names)!=1:raise ValueError("El archivo debe contener una hoja llamada Inventario General.")
        sheet=book[names[0]]
        if not sheet.max_row or sheet.max_row>10000:raise ValueError("La hoja excede el límite de 10,000 filas.")
        mapping=warehouse_mapping(warehouses)
        rows=[];section=None;header=False
        for idx,values in enumerate(sheet.iter_rows(min_col=1,max_col=9,values_only=True),1):
            code,_,_,_,_,name,_,qty,loc=values
            c=label(code).upper();n=label(name);title=norm(code)
            if title.startswith("MATERIALES PROMOCIONALES") or title=="MATERIALES":
                section="Promocionales";header=False;continue
            if title.startswith("PRODUCTO DISPONIBLE"):
                section="Producto para regalo/venta";header=True;continue
            if norm(name)=="DESCRIPCION" and norm(qty) in ("EXIST.","EXIST","EXISTENCIA") and norm(loc)=="ALMACEN" and title in ("CODIGO","CATALOGACION"):
                header=True;continue
            if not n:continue
            if not header or not section:continue
            location=mapping.get(norm(loc),"")
            if type(qty) in (int,float) and 0<=qty<=1000000 and int(qty)==qty: quantity=int(qty)
            else:quantity=None
            status="Saldo inicial";reason="Validar saldo y que el material no requiere caducidad."
            if not c or len(c)>100 or not any(x.isalnum() for x in c) or len(n)>300:
                status="Revisar";reason="Código interno o descripción inválidos."
            elif section!="Promocionales":
                status="Revisar";reason="Producto para regalo/venta: valida SAP, clasificación, lote y fecha de caducidad."
            elif re.search(r"\b(GEL|SANITIZANTE|ANTIBACTERIAL|CAJA DE LANZAMIENTO)\b",norm(n)):
                status="Revisar";reason="Verifica contenido y si requiere lote/caducidad antes de ingresar existencias."
            elif quantity is None or not location:
                status="Solo catálogo";reason="Sin saldo numérico válido o almacén reconocido. No se cargan piezas."
            rows.append(dict(row=idx,code=c,name=n,warehouse=location,warehouse_raw=label(loc),quantity=quantity,
                             section=section,status=status,reason=reason))
        if not rows:raise ValueError("No se encontraron partidas en el formato de Inventario General.")
        by_code=defaultdict(set);by_lot=defaultdict(list)
        for r in rows:
            by_code[r["code"]].add(norm(r["name"]))
            if r["status"]=="Saldo inicial":by_lot[(r["code"],r["warehouse"])].append(r["row"])
        for r in rows:
            if len(by_code[r["code"]])>1:
                r.update(status="Revisar",reason="El mismo código tiene descripciones diferentes; corrige el Excel.")
            elif len(by_lot[(r["code"],r["warehouse"])])>1:
                r.update(status="Revisar",reason="Código y almacén duplicados; consolida y valida el saldo antes de importar.")
        return rows
    finally:
        book.close()

def product_key(name):
    return " ".join(unicodedata.normalize("NFKC",str(name)).casefold().split())

def parse_products(raw):
    """Catálogo de nombres del cronológico; ignora ubicaciones, lotes y cantidades."""
    if not isinstance(raw,bytes) or not raw or len(raw)>15*1024*1024:
        raise ValueError("Selecciona un Excel .xlsx de hasta 15 MB.")
    try:
        with ZipFile(BytesIO(raw)) as z:
            if len(z.infolist())>3000 or sum(f.file_size for f in z.infolist())>100*1024*1024:
                raise ValueError("Archivo demasiado grande.")
        book=load_workbook(BytesIO(raw),read_only=True,data_only=True,keep_links=False)
    except Exception:
        raise ValueError("No se pudo leer el Excel de productos.") from None
    try:
        sheets=[n for n in book.sheetnames if norm(n)=="INVENTARIO CRONOLOGICO"]
        if len(sheets)!=1:raise ValueError("El Excel debe contener la hoja Inventario cronológico.")
        sheet=book[sheets[0]]
        if not sheet.max_row or sheet.max_row>10000:raise ValueError("Máximo 10,000 filas.")
        names={}
        col=None
        for i,row in enumerate(sheet.iter_rows(min_col=1,max_col=min(sheet.max_column or 20,50),values_only=True),1):
            if col is None:
                matches=[j for j,v in enumerate(row) if norm(v)=="PRODUCTO"]
                if len(matches)==1:col=matches[0]
                if i>=20 and col is None:raise ValueError("No se encontró la columna Producto.")
                continue
            value=row[col]
            if value is None:continue
            if not isinstance(value,str):raise ValueError(f"Fila {i}: nombre de producto inválido.")
            name=label(value)
            if not name:continue
            if len(name)>300:raise ValueError(f"Fila {i}: descripción demasiado larga.")
            names.setdefault(product_key(name),name)
        if col is None or not names:raise ValueError("No se encontraron productos.")
        return sorted(names.values(),key=lambda v:(product_key(v),v))
    finally:book.close()
