import tempfile
import unittest
from pathlib import Path
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from openpyxl import load_workbook
from db import Database, BusinessError, ident, today
from auth import hash_password, verify_password, get_users, authenticate
from reportes import excel_report

M={"email":"m@local.test","name":"Marketing", "role":"Marketing"}
M2={"email":"m2@local.test","name":"Marketing 2","role":"Marketing"}
A={"email":"a@local.test","name":"Almacén","role":"Almacén"}
ADMIN={"email":"admin@local.test","name":"Administrador de prueba","role":"Administrador"}
KEY=("C-PRUEBA","A-PRUEBA","00001")
SAMPLE=b"centro,almacen,sap,producto\nC-PRUEBA,A-PRUEBA,00001,Producto ficticio A\nC-PRUEBA,B-PRUEBA,00001,Producto ficticio B\n"
class Workflow(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.db=Database("sqlite:///"+str(Path(self.temp.name)/"test.db"),True)
        self.db.init()
        self.db.import_catalog(ADMIN,SAMPLE)
    def tearDown(self):self.temp.cleanup()
    def create(self,qty=10,request_id=None,user=M):
        draft=request_id or ident()
        self.db.create(user,draft,"Muestras promocionales","=1+1","Evento",today(),"Normal","",[(KEY,qty)])
        return draft,self.db.details(user,draft)[0]["id"]
    def deliver(self,line,n=4,lot="00001",expiry=None,did=None,user=A):
        return self.db.deliver(user,line,n,lot,expiry or today()+timedelta(days=30),"",did or ident())
    def test_catalog(self):
        data=self.db.catalog(M)
        self.assertEqual(len(data),2)
        self.assertEqual(data[KEY]["sap"],"00001")
        self.assertEqual(len({k[2] for k in data}),1)
    def test_catalog_permissions_and_preservation(self):
        rid,line=self.create()
        with self.assertRaises(BusinessError):self.db.import_catalog(M,SAMPLE)
        with self.assertRaises(ValueError):self.db.import_catalog(ADMIN,b"bad")
        self.assertEqual(len(self.db.catalog(M)),2)
        with self.assertRaises(ValueError):self.db.import_catalog(ADMIN,SAMPLE+b"C-PRUEBA,A-PRUEBA,00001,Duplicado\n")
        replacement=b"centro,almacen,sap,producto\nZ,TEST,004,Producto nuevo ficticio\n"
        self.db.import_catalog(ADMIN,replacement)
        self.assertEqual(len(self.db.catalog(M)),1)
        self.assertEqual(self.db.details(M,rid)[0]["producto"],"Producto ficticio A")
        self.assertEqual(len(self.db.catalog_imports(ADMIN)),2)
        with self.assertRaises(BusinessError):self.create()
        self.assertEqual(len(self.db.requests(M)),1)
        self.assertEqual(self.deliver(line,10),"Surtida")
    def test_rate_limit(self):
        def attempt(_):
            return self.db.admit_login_attempt("test",1000)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(attempt,range(12)))
        self.assertEqual(sum(results),8)
        self.assertFalse(self.db.admit_login_attempt("test",1299))
        self.assertTrue(self.db.admit_login_attempt("test",1300))
        self.db.reset_login_attempts("test")
        self.assertTrue(self.db.admit_login_attempt("test",1301))
    def test_lots_partial_complete(self):
        rid,line=self.create()
        self.assertEqual(self.deliver(line),"Parcial")
        self.assertEqual(self.deliver(line,6,lot="00002"),"Surtida")
        self.assertEqual(len(self.db.deliveries(M,rid)),2)
        self.assertEqual(len(self.db.events(M,rid)),3)
        with self.assertRaises(BusinessError):self.deliver(line,1)
    def test_validation_permissions(self):
        rid,line=self.create()
        for qty,lot,expiry in [(11,"L",today()+timedelta(days=1)),(0,"L",today()+timedelta(days=1)),(1," ",today()+timedelta(days=1)),(1,"L",today()),(1,"L",today()-timedelta(days=1))]:
            with self.assertRaises(BusinessError):self.deliver(line,qty,lot,expiry)
        with self.assertRaises(BusinessError):self.deliver(line,1,user=M)
        with self.assertRaises(BusinessError):self.create(user=A)
        self.assertEqual(self.db.requests(M2),[])
        self.assertEqual(self.db.details(M2,rid),[])
        self.assertEqual(self.db.deliveries(M2,rid),[])
        with self.assertRaises(BusinessError):self.db.cancel(M2,rid,"No")
        self.assertEqual(self.db.details(M,rid)[0]["delivered"],0)
    def test_cancel(self):
        rid,line=self.create();self.db.cancel(M,rid,"Evento suspendido")
        self.assertEqual(self.db.requests(M)[0]["status"],"Cancelada")
        with self.assertRaises(BusinessError):self.deliver(line,1)
        rid,line=self.create();self.deliver(line,1)
        with self.assertRaises(BusinessError):self.db.cancel(M,rid,"No")
    def test_duplicate_submission(self):
        rid,line=self.create()
        self.create(request_id=rid)
        self.assertEqual(len(self.db.requests(M)),1)
        did=ident();self.deliver(line,4,did=did);self.deliver(line,4,did=did)
        self.assertEqual(self.db.details(M,rid)[0]["delivered"],4)
    def test_concurrent(self):
        rid,line=self.create()
        def call(_):
            try:self.deliver(line,7);return True
            except BusinessError:return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(call,range(2)))
        self.assertEqual(sum(results),1)
        self.assertEqual(self.db.details(M,rid)[0]["delivered"],7)
    def test_excel(self):
        rid,line=self.create();self.deliver(line,lot="00001")
        raw=excel_report(self.db,M,self.db.requests(M))
        w=load_workbook(BytesIO(raw))
        self.assertEqual(w.sheetnames,["Solicitudes","Partidas","Salidas","Bitácora"])
        self.assertEqual(w["Salidas"]["G2"].value,"00001")
        self.assertEqual(w["Solicitudes"]["E2"].data_type,"s")
        self.assertEqual(w["Solicitudes"]["E2"].value,"=1+1")
    def test_auth(self):
        h=hash_password("password-long-123")
        self.assertTrue(verify_password("password-long-123",h))
        self.assertFalse(verify_password("wrong",h))
        users=get_users({"users":[{**M,"password_hash":h}]})
        self.assertEqual(authenticate(" M@local.test ","password-long-123",users),M)
        self.assertIsNone(authenticate("M@local.test","wrong",users))
if __name__=="__main__":unittest.main()
