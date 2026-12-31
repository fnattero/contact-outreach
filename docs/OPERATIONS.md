# Operación y recuperación

## 1. Señales operativas

PostgreSQL es la fuente de verdad. El dashboard deriva métricas desde campañas, enrollments,
Contactos, mensajes, decisiones y tareas; Redis no autoriza ni contabiliza envíos. Jobs expone
estado, intentos, heartbeat, próximo retry y error redactado para extracción, delivery, sync y
automatizaciones. Auditoría es append-only.

Las campañas nuevas descubren primero toda la audiencia y luego esperan aprobación. En el modo
predeterminado una confirmación congela audiencia, mensaje fijo, firma, PDFs, horario y actor; el
modo opcional por mensaje exige revisar cada destinatario antes de iniciar. `DRY_RUN` valida sin
Gmail y `LIVE` sólo entrega después de esa aprobación. La IA no participa del contacto inicial; sí
puede generar costo al analizar respuestas o preparar seguimientos de Contactos.

Los logs son JSON por stdout. `http.request_completed` incluye método, path sin query string,
status, duración y correlation ID. `storage.write_failed` identifica ENOSPC sin filename ni payload.
Los errores HTML muestran el correlation ID y no la excepción.

Health endpoints:

- `/api/v1/health/live/`: proceso Uvicorn vivo;
- `/api/v1/health/ready/`: Supervisor, PostgreSQL, Redis y storage disponibles;
- `/api/v1/health/degraded/`: estado seguro del Bucket y configuración local de Gmail,
  extractor, snapshot/cobertura Overture e IA. No llama proveedores remotos.

Frontend no posee credenciales S3. Todos los procesos supervisados del backend usan el mismo
storage adapter y Bucket privado; si un objeto no existe o cambia hash/tamaño, la preparación MIME
rechaza el set completo y el mensaje queda recuperable. MinIO representa ese contrato sólo en local.

En Compose, `PRIVATE_STORAGE_BACKEND` (en `.env`) elige dónde se guardan esos archivos: `s3`
(predeterminado) usa MinIO; `filesystem` los guarda en el volumen Docker `private_data`, montado en
`/app/private` del backend, y MinIO ni siquiera se levanta. Para eso MinIO vive en el profile
`storage-${PRIVATE_STORAGE_BACKEND}`, y el Makefile y los scripts siempre pasan `--profile
storage-s3`; quien use `docker compose` a mano debe agregar ese mismo flag, o con `s3` el backend
queda sin MinIO. MinIO dejó de publicar imágenes
y su edición comunitaria ya no se mantiene, así que `filesystem` evita depender de ella hasta
reemplazarla. Cambiar el valor no mueve los archivos existentes: hacer `make backup`, cambiar la
variable y `make restore` con ese backup, que los vuelve a cargar en el nuevo destino.

## 2. Backup

`make backup` (o `backend/scripts/backup.sh [directorio]`, por defecto `backups/`) corre con el
stack levantado y deja en `AAAA...Z/`:

- `database.dump`: `pg_dump --format=custom` hecho con `docker compose exec -T postgres`;
- `objects.tar` y `objects.manifest.tsv`: todos los objetos del Bucket privado (PDF y catálogos,
  en MinIO o en el volumen `private_data`) y su manifiesto `sha256 ⇥ tamaño ⇥ clave`, que el comando
  `manage.py private_objects export` genera al leer cada objeto;
- `manifest.txt` (fecha UTC, commit, cantidad de objetos) y `checksums.sha256` de los tres archivos.

Antes de copiar nada ejecuta `verify_restore`; la base se vuelca antes que los objetos, así un objeto
subido entre ambos pasos queda huérfano (inofensivo) y nunca al revés. Usa `umask 077`; un fallo
conserva el backup anterior y elimina sólo el temporal. Para un compose con más archivos (Hetzner)
exportar `COMPOSE='docker compose --project-directory . --file infra/docker-compose.yml --file
infra/docker-compose.hetzner.yml --profile storage-s3'` antes de ejecutar el script. La copia/versioning del Bucket
también puede configurarse fuera del container.

El dump contiene el catálogo Overture, sus manifests/licencias/atribución y ciphertext de
Integraciones, pero no `FIELD_ENCRYPTION_KEY`. Guardar esa raíz por
un canal cifrado separado. Un backup sin base, objetos y clave no es restaurable; quien obtiene
sólo el dump no debe poder descifrar API keys, client secret ni refresh token.

## 3. Restore

1. Recuperar `.env` y la misma `FIELD_ENCRYPTION_KEY`.
2. Establecer `SEND_KILL_SWITCH=true`.
3. Ejecutar `make restore BACKUP=RUTA_BACKUP` (o `scripts/restore.sh --confirm RUTA_BACKUP`, con el
   mismo `COMPOSE` del backup).
4. El procedimiento verifica `checksums.sha256` y el kill switch antes de tocar nada; después
   detiene el backend, levanta PostgreSQL, Redis y MinIO (sólo con `s3`), restaura la base con `pg_restore
   --single-transaction`, reemplaza el contenido del Bucket con `private_objects import` (que
   compara cada objeto con el manifiesto), aplica migraciones bajo advisory lock, ejecuta
   `verify_restore --require-kill-switch` y recién entonces levanta el stack.
5. `verify_restore` rechaza migraciones pendientes, catálogos PDF ausentes/hash inválido, refresh
   tokens o credenciales de integración no descifrables, snapshots no `READY` usados por campañas
   activas, poco disco o live efectivo sin kill switch. Nunca imprime valores ni ciphertext. La
   procedencia de cada lugar se valida con la misma regla de licencias que usa el importador (en el
   esquema 2.x, la licencia declarada por cada fuente). Con dos provincias cargadas (461.000 lugares)
   tarda unos 30 segundos en un servidor modesto.
6. Revisar manualmente en **Zonas con datos** los hashes de cobertura, conteos, fuentes, licencias,
   notices y atribución restaurados; después revisar Gmail y health y completar el checklist live.

La restauración es destructiva sólo después de `--confirm`. Si falla después de detener el backend,
éste queda detenido: corregir la causa y repetir el restore con el mismo backup. Los backups con el
formato anterior (`catalogs/` en lugar de `objects.tar`) no se pueden restaurar con este script.
Probarla periódicamente sobre una instalación separada y conservar evidencia del resultado.

## 4. Disco lleno

Las cargas verifican `MIN_FREE_DISK_BYTES` antes de escribir y capturan ENOSPC. Un archivo parcial
se elimina y la UI informa que debe liberarse espacio. Ante alerta degradada:

1. mantener o activar el kill switch;
2. pausar campañas live;
3. no borrar catálogos referenciados ni datos de PostgreSQL manualmente;
4. liberar espacio en backups externos o ampliar capacidad del Bucket/plan;
5. verificar `/api/v1/health/degraded/` y ejecutar `python src/manage.py verify_restore`;
6. reanudar sólo después del preflight.

Si PostgreSQL reporta ENOSPC, detener workers/beat, recuperar espacio y seguir el procedimiento del
motor; no reencolar efectos Gmail hasta reconciliar estados `SENDING|RECONCILING`.

## 5. Proveedor no disponible y errores parciales

- Consulta Overture local o LLM transitoria: queda `RETRY_WAIT` con deadline persistido y backoff
  acotado. Beat la recupera tras reinicio con el mismo snapshot, cursor e idempotency key.
- Import Overture fallido: el pedido y la partición nueva quedan `FAILED` con el motivo visible en
  **Zonas con datos**, la cobertura anterior sigue disponible y sólo un nuevo pedido explícito
  (“Reintentar”) vuelve a cargar la provincia.
- Fallo permanente de extracción: la campaña queda pausada o en error con una acción concreta;
  nunca autoriza una audiencia incompleta silenciosamente.
- Web caída/rechazada: conserva procedencia y continúa únicamente con emails validados; nunca
  inventa hechos.
- Gmail auth/permanente: degrada conexión y pausa; timeout ambiguo pasa a reconciliación por
  Message-ID, nunca a reenvío ciego.
- Fallo final visible: Jobs ofrece retry sólo para efectos recuperables, con causa corregida y la
  misma fila/idempotencia. Campañas cerradas, Contactos/restricciones, emails inválidos, PDFs rotos,
  tareas humanas o confirmación Gmail bloquean la acción.

### IA sin cupo

Cuando el proveedor de IA responde "demasiadas solicitudes" o está caído un momento, las respuestas,
el filtro y la comunicación programada esperan su turno (INTEGRATIONS §4.7). Beat corre
`automation.drain_ai_queue` cada minuto. Señales: en Correos una respuesta muestra "Esperando a la
IA" y la hora en que pasa a una persona; en el detalle de campaña, cuántos negocios esperan el filtro;
en Jobs, filas `RETRY_WAIT` con próximo intento. El freno vive en Redis: borrarlo
(claves `*:ai-quota-gate:*`) sólo provoca un intento más, nunca saltea la fila ni un plazo. Los plazos se
cambian en Respuestas automáticas → Cómo escribe y en Audiencia → Filtro, sin deploy. Los planes que
renuevan su cupo diario de a poco dejan pasar algún pedido cada pocos minutos, así que la fila avanza sola.

Toda tarea Celery sin ruta explícita va a la cola `default` (`CELERY_TASK_DEFAULT_QUEUE`), que el
worker general consume; un test compara las rutas con las colas de `supervisord.conf`. Si un deploy
anterior dejó mensajes en la lista `celery` de Redis, nadie los va a consumir: después de un backup se
borra esa clave y los barridos de Beat reconstruyen el trabajo desde PostgreSQL.

### Filtro de audiencia

Si el proveedor de IA falla, el filtro conserva los prospectos y deja una fila de veredicto con
`status=ERROR`; en la lista de audiencia esos negocios aparecen sin evaluación. Si sólo está sin
cupo, esperan como `WAITING` hasta el plazo configurado y recién entonces quedan `ERROR`. Para detenerlo al
instante basta poner el modo en Desactivado en Ajustes → Filtro de audiencia: no requiere deploy.
Cada prospecto evaluado usa del orden de mil tokens; el modelo del filtro puede ser más económico
que el de las respuestas (Integraciones).

## 6. Reinicios

Los mensajes Celery son señales. Las tareas vuelven a leer estado y los barridos reconstruyen runs,
pipeline, mensajes preparados, decisiones automáticas, seguimientos, notificaciones,
reconciliaciones y sync desde PostgreSQL. Después de un reinicio del backend unificado:

1. comprobar readiness;
2. revisar Jobs `RUNNING|RETRY_WAIT|FAILED`;
3. revisar campañas pausadas/errores parciales;
4. confirmar que no haya `SENDING` vencido fuera de reconciliación;
5. comprobar health Supervisor y ejecutar el smoke de general y maintenance.

## 7. Sincronización y retención Overture

Beat comprueba diariamente metadata del catálogo STAC oficial y persiste el resultado, incluido el
release más nuevo que la app puede leer; no descarga lugares. Después de desplegar una versión que
cambia esa regla, conviene correr el chequeo a mano en vez de esperar al día siguiente:
`python src/manage.py shell -c "from apps.overture.tasks import discover_releases_task as t; t.delay()"`.

El operador revisa espacio disponible, abre **Avanzado → Zonas con datos** y pide cargar una
provincia o todas las que faltan. Los pedidos se cargan de a una, en orden, en `maintenance` con
concurrencia uno; no aceptan URL, credencial ni bucket enviado por el navegador. Si el worker se
reinicia a mitad de una carga, a los pocos minutos esa provincia aparece como fallida con el motivo
y se puede reintentar.

Durante el import, revisar release, provincia, progreso por lotes, cantidad transmitida/aceptada,
errores de validación y límite de 500.000 lugares. `FAILED` nunca reemplaza una partición READY.
Antes de descubrir una campaña, confirmar que todas sus provincias estén READY dentro del mismo
release, con hashes, fuentes, licencias, atribución y conteos. Se conserva toda cobertura fijada por
una campaña; la limpieza sólo elimina particiones históricas sin referencias.

Una edición de zona produce un hash nuevo. Las campañas ya iniciadas conservan su geometría; las
nuevas fallan el preflight hasta tener una partición READY que cubra esa provincia y geometría.

## 8. Cutover desde el proveedor retirado

1. Activar `SEND_KILL_SWITCH=true` y hacer un backup verificado de PostgreSQL/catálogos.
2. Revocar la clave del proveedor retirado; quitarla de `.env`, del gestor de secretos y de copias
   operativas, junto con todas sus variables históricas. Borrarla localmente sin revocarla no
   invalida la credencial.
3. Desplegar y ejecutar las migraciones forward. Borradores pasan a Overture; runs no terminados
   quedan terminales con motivo auditado `provider_retired`; resultados, costos y auditoría
   históricos completados permanecen sólo lectura.
4. Confirmar/subir límites GeoJSON y sincronizar la última versión Overture desde el dashboard.
5. Revisar cobertura/hashes, conteos, contactos, fuentes, licencias, notices, atribución y health.
6. Ejecutar una campaña pequeña `REVIEW_ONLY` e inspeccionar todos los emails antes de ampliar uso.

## 9. Pedido de borrado de datos

Un admin abre el Contacto (o el negocio en la lista de negocios encontrados) y usa “Eliminar datos de
este negocio”. Si responde que hay un correo saliendo, esperar unos minutos y repetir. Después:

1. borrar a mano en Gmail los hilos con ese negocio: la app sólo tiene permiso de lectura;
2. tener en cuenta que los backups anteriores conservan los datos hasta que se reemplacen; no se
   editan backups;
3. responder al negocio que sus datos se eliminaron y que sólo se conserva su dirección para no
   volver a escribirle.

## 10. Verificación antes de habilitar envío real

Antes de pasar `SEND_MODE` a `live` o de habilitar respuestas automáticas, correr y revisar:

```bash
make check
make test-e2e
make security-check
git diff --check
rg -n --hidden -g '!.git/**' -g '!.env' '(BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY|AIza[0-9A-Za-z_-]{20,}|gh[pousr]_[0-9A-Za-z]{20,}|sk-[0-9A-Za-z]{20,})' .
rg -n 'FR-[0-9]+|DM-[0-9]+|SEC|OPS|QA' docs/
```

Revisar además `git status --short`, `.env.example`, los logs y el backup cifrado. Los placeholders de
documentación no son credenciales. Con todos los kill switches activos, ejecutar un backup y un
restore completos y confirmar que `verify_restore` descifra los secretos.
