"""Validación CSV; no contiene datos de empresa."""
import csv
import io
from collections import defaultdict

FIELDS=("centro","almacen","sap","producto")
MAX_BYTES=2_000_000
MAX_ROWS=10000
def parse_catalog(raw):
    if not isinstance(raw,bytes) or not raw or len(raw)>MAX_BYTES:
        raise ValueError("Selecciona un CSV de hasta 2 MB.")
    try:
        reader=csv.DictReader(io.StringIO(raw.decode("utf-8-sig"),newline=""))
        if tuple(reader.fieldnames or ())!=FIELDS:
            raise ValueError("Encabezados requeridos: centro, almacen, sap, producto (en ese orden).")
        result={}
        for i,r in enumerate(reader,start=2):
            if i>MAX_ROWS+1:
                raise ValueError("Máximo 10,000 productos.")
            if set(r)!=set(FIELDS) or any(v is None for v in r.values()):
                raise ValueError(f"Fila {i}: número de columnas incorrecto.")
            row={k:v.strip() for k,v in r.items()}
            if not all(row.values()) or any(len(row[k])>100 for k in FIELDS[:3]) or len(row["producto"])>500:
                raise ValueError(f"Fila {i}: faltan datos o hay valores demasiado largos.")
            if any(any(ord(c)<32 for c in v) for v in row.values()):
                raise ValueError(f"Fila {i}: caracteres de control no permitidos.")
            key=tuple(row[k] for k in FIELDS[:3])
            if key in result:
                raise ValueError(f"Fila {i}: combinación centro/almacén/SAP duplicada.")
            result[key]=row
        if not result: raise ValueError("El archivo no contiene productos.")
        return result
    except UnicodeError:
        raise ValueError("Guarda el catálogo como CSV UTF-8.") from None
    except csv.Error:
        raise ValueError("El archivo CSV no tiene formato válido.") from None

def conflicting_names(catalog):
    by_sap=defaultdict(set)
    for k,r in catalog.items():
        by_sap[k[2]].add(r["producto"])
    return {s for s,n in by_sap.items() if len(n)>1}
