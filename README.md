# Solicitudes de producto | Biofarma — código sin datos internos

Aplicación independiente para solicitudes de Marketing, surtido de Almacén, salidas por lote y caducidad, bitácora y exportación Excel. No requiere tokens de Meta ni conexión a SAP. El repositorio público contiene exclusivamente código/configuración no secreta y pruebas con datos ficticios.

## Importante: archivos separados

- El paquete de código se puede extraer y subir a GitHub si la empresa lo autoriza.
- El CSV privado de catálogo se entrega separadamente. NO DEBE subirse a GitHub, ni colgarse en una URL pública, ni incluirse en commits. Se carga una vez dentro de la app, únicamente por un Administrador. El catálogo permanece en PostgreSQL, no en el repositorio.
- No subir inventarios, pedidos, reportes, archivos de Secrets, bases de datos, contraseñas, hashes ni cadenas de conexión. La interfaz web de GitHub puede ignorar .gitignore si se suben archivos manualmente: revisar la lista antes del commit.
- No publicar el ZIP anterior que ya contenía un catálogo. Si alguna vez se publicaron datos internos, quitarlos de la última versión no los elimina del historial de Git: avisar a TI para tratar la exposición.
- No modificar Monitor Biofarma.

## Paso 1 — GitHub

Crea el repositorio solicitudes-producto-biofarma (Public para el código, si está autorizado). README off, No .gitignore, No license. Extrae SOLO el ZIP público en una carpeta vacía. Sube sus archivos y carpetas, no el ZIP ni el CSV privado. app.py debe quedar en la raíz. Si el navegador omite los archivos ocultos, crea .gitignore y .streamlit/config.toml manualmente con el contenido incluido.

## Paso 2 — base de datos y alojamiento

Solicita a TI una base PostgreSQL exclusiva/persistente y una cuenta de servicio con acceso limitado a ella, permiso de crear tablas del sistema, TLS con verificación de servidor, credenciales únicas, copias de seguridad y restricción de redes. No uses un usuario administrador de la plataforma ni una clave administrativa pública. Si el proveedor requiere un certificado CA, TI debe configurar la raíz de confianza compatible con libpq. El código fuerza sslmode=verify-full. La URL de conexión es un secreto.

Una aplicación desplegada a partir de un repositorio público en Streamlit Community Cloud es pública a nivel de la plataforma, aunque este código muestre una pantalla de acceso. Community Cloud limita las aplicaciones privadas a una por workspace; la autenticación OIDC integrada también cuenta como app privada. No se garantiza seguridad equivalente a un servicio privado, compatibilidad con políticas o derecho a operar datos internos en un alojamiento público. Consultar TI y condiciones del servicio antes de conectar datos reales. Recomendación para solicitudes reales: alojamiento privado corporativo, control de acceso y MFA corporativo. Si solo quieres probar un despliegue público, hazlo con una base separada y datos ficticios hasta obtener autorización.

Si utilizas Community Cloud para una prueba autorizada: Create app -> repositorio -> main -> app.py. Nombre de subdominio sin .streamlit.app. Python 3.12. La aplicación se detiene con mensaje de configuración cuando faltan Secrets; no muestra datos. Si la plataforma impide el despliegue, elige alojamiento privado aprobado; no cambies el acceso de Monitor Biofarma para liberar un espacio.

## Paso 3 — Secrets (jamás en GitHub)

Abre localmente generador-usuarios.html con Chrome/Edge. Crea al menos una cuenta Administrador. El generador no envía información a Internet: elige una contraseña exclusiva y aleatoria, guárdala de forma segura y copia el bloque TOML resultante en Secrets. Repite por persona para Marketing y Almacén. Alternativa local: python configurar.py --usuario.

En Community Cloud, Advanced settings -> Secrets (o Settings -> Secrets después de desplegar). Completa primero la cabecera y después añade los bloques generados. Ejemplo de FORMATO, no de credenciales reales:

```toml
database_url = "postgresql://USUARIO:CONTRASEÑA@HOST:5432/BASE?sslmode=verify-full"
allow_local_db = false

[[users]]
email = "admin@example.invalid"
name = "Administrador de ejemplo"
role = "Administrador"
password_hash = "REEMPLAZAR_POR_BLOQUE_REAL_GENERADO"
```

No reutilices contraseñas de otros sistemas. No compartas hashes o credenciales en chats. El usuario introduce su contraseña, NO el hash. Acceso por rol, hashes PBKDF2-SHA256 con sal aleatoria (600,000 iteraciones), máximo 8 intentos por cuenta en 5 minutos persistido en BD, espera creciente por sesión y expiración por inactividad de una hora. La limitación no reemplaza MFA, protección de red ni revisión de seguridad; un adversario podría causar bloqueo temporal de una cuenta. Los errores no muestran trazas al usuario. No hay credenciales predeterminadas; revocar o cambiar usuario mediante Secrets y reiniciar la app. El administrador debe controlar acceso al repo y a Streamlit: los colaboradores con escritura pueden cambiar código y acceder a configuración.

## Paso 4 — catálogo privado

1. Inicia sesión con Administrador.
2. En el menú izquierdo selecciona Cargar catálogo.
3. Selecciona el CSV privado desde tu computadora. No subirlo a GitHub.
4. Verifica la vista previa y el número de combinaciones; confirma Guardar catálogo privado.
5. La aplicación registra responsable, hora y cantidad en la bitácora de cargas. Si se detectan códigos con variantes de descripción, valida con Almacén.
6. Si actualizas el catálogo, el nuevo archivo reemplaza todas las partidas activas atómicamente. Las solicitudes existentes y sus salidas conservan nombre, SAP, centro y almacén originales.

El formato del CSV (UTF-8) es centro,almacen,sap,producto. Límite 2 MB / 10,000 filas. Los códigos se tratan como texto. Se rechazan duplicados de centro-almacén-SAP, vacíos y filas malformadas. No incluye existencias, lotes o precios. No representa una reserva de inventario.

## Operación

- Marketing: Nueva solicitud -> almacén, producto, piezas, agregar partidas -> objetivo, campaña, destinatario, fecha requerida, prioridad. Registra folio.
- Almacén: Surtir pedidos -> folio, partida -> piezas, lote y fecha de caducidad. Registra cada lote por separado. Permite salidas parciales y no permite exceder pendiente.
- Historial y reportes: filtra por fechas, estado, folio; consulta salidas y descarga Excel con fecha y hora (solicitudes, partidas, salidas y bitácora).
- Marketing solo ve sus pedidos; Almacén ve todos y surte; Administrador también administra catálogo. Sin aprobación independiente ni confirmación de recepción en esta versión.
- No se permite surtir producto vencido o que caduque hoy. Validar el mínimo de caducidad exigido con Calidad. No sustituye las autorizaciones y registros oficiales de SAP.

## Prueba local (sin nube)

Python 3.12 recomendado. Instala con python -m pip install -r requirements.txt. Ejecuta python configurar.py para crear Secrets locales y elegir cuentas. Ejecuta streamlit run app.py. SQLite se habilita únicamente para una prueba local explícita. NO usar SQLite en Community Cloud para registros reales. La base local no se guarda en GitHub. Usa datos ficticios en pruebas. Ejecuta python -m unittest discover -s tests -v. La interfaz desplegada, la conexión PostgreSQL real y el cumplimiento de políticas corporativas requieren validación antes de operación.

## Documentación oficial
- https://docs.streamlit.io/deploy/streamlit-community-cloud/share-your-app
- https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/secrets-management
- https://docs.streamlit.io/develop/api-reference/user/st.user
