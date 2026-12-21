# PRD — Goroky Telecom CRM & Área de Clientes

## Problem statement (original)
Crear una webapp para los clientes de un distribuidor de telecomunicaciones usando la API de Likes Telecom (https://apidocs.likestelecom.com/). Necesita: CRM/CSM para gestionar líneas y clientes, generar facturas PDF cada vez que se crea un servicio, un área de clientes (portal self-service) donde el cliente ve sus líneas, consumo, datos y puede cambiar de pack, y que el sistema cobre el importe al cliente.

## Arquitectura
- **Frontend**: React 19 + Tailwind + Shadcn UI + Recharts + framer-motion. Rutas: `/login`, `/app/*` (admin), `/portal/*` (cliente), `/payment/:result`.
- **Backend**: FastAPI + MongoDB (motor). Auth JWT (bcrypt) con roles admin/client. Rutas bajo `/api`.
- **Integraciones**: Stripe (sandbox reclamable, Flow A, EUR) para cobros; API Likes Telecom (cliente con fallback MOCK).

## Personas
- **Administrador/distribuidor**: gestiona clientes, líneas, catálogo, contratación, facturación, cobros y soporte.
- **Cliente final**: portal self-service (sus líneas, consumo, facturas, cambio de pack, tickets).

## Estado de integración Likes
La API real responde **403 Forbidden (AWS API Gateway)** = restricción por IP. IP de salida a autorizar: `104.198.214.223`. Mientras tanto, catálogo/cobertura/operadores/tipologías vienen de MOCK que replica el contrato; clientes/líneas/suscripciones/facturas sembrados en MongoDB.

## Implementado (2026-06 / 2026-07)
- **Factura PDF formato Goroky** + desglose de consumo por línea.
- Auth JWT con roles + seed admin/cliente demo.
- Panel admin completo: dashboard, clientes, líneas, catálogo+cobertura, contratación, facturas, tickets, suscripciones, instalaciones, portabilidades, recursos.
- Portal cliente self-service (resumen, líneas, consumo, cambio de pack, facturas + pago Stripe, tickets).
- Onboarding público con KYC (DNI/selfie/e-firma) + generación de contrato PDF.

### Iteración 2026-07 (automatización de errores + cobros recurrentes)
- **Panel de Alertas** (`/app/alerts`): eventos del sistema (`system_events`) con niveles error/aviso/ok/info, semáforos de salud (Likes/Stripe/Email/Cobros), banner de error de IP Likes, badge de no leídas en nav, filtros y marcar leídas. Endpoints: `/api/events*`, `/api/system/health`.
- **Cobro recurrente automático (Stripe)**: el cliente elige **tarjeta o domiciliación SEPA** en el alta pública; Checkout en modo suscripción con **cuota de alta configurable** + mensual (trial 30 días). Webhooks `invoice.payment_succeeded/failed` + fallback en `/payments/status`. Endpoints: `/api/public/applications/{token}/checkout`, `/api/subscriptions/{id}/billing-checkout`, `/api/billing/*`.
- **Morosidad/dunning**: recordatorios 5 y 3 días antes (scheduler APScheduler), 3 intentos fallidos → suspensión de líneas + email "mañana será suspendida", reactivación automática al pagar. Simulación admin en `/app/billing`.
- **Solicitudes** (`/app/solicitudes`): revisión KYC (miniaturas vía blob autenticado) + Aprobar/Rechazar. Toggle **auto-aprobación** en Configuración.
- **Envíos de SIM** (`/app/shipments`): gestión de SIM física (Pendiente/Enviado/Entregado + tracking + email al cliente). Se crea automáticamente al aprobar una alta móvil con SIM física.
- **Emails automáticos (Resend)** configurado (`no-reply@goroky.es`): bienvenida+PIN/PUK+QR eSIM, recordatorios, cobro OK, cobro fallido, aviso/suspensión.
- **Órdenes**: botones Activar/Cancelar (PROVISIONING) + ver PIN/PUK.

### Iteración 2026-07 (branding corporativo + UX móvil)
- **Rebranding GoRoky**: tema corporativo (azul primario `216 100% 52%` + naranja acento `25 100% 50%`), sidebar admin azul oscuro, logo GoRoky en sidebar, portal cliente, login, catálogo/wizard públicos y emails (Resend). Tokens en `index.css` + `design_guidelines.json`.
- **Fix móvil**: todas las tablas envueltas en `overflow-x-auto` + `min-w-[760px]` para scroll horizontal en móvil (antes se cortaban por `overflow-hidden`).
- Nota: los CDRs ("últimos consumos") son SIMULADOS (`_gen_cdrs`); serán reales cuando se autorice la IP en Likes.

### Iteración 2026-07 (portal cliente estilo app + Promociones)
- **Rediseño portal cliente** estilo app móvil premium (ref. Mi Vodafone, colores GoRoky): shell con marco de móvil, cabecera con logo + campana (badge de facturas pendientes), saludo, **hero banner** dinámico, tarjetas de líneas **deslizables con puntitos**, botones CTA grandes, carrusel **"Ofertas para ti"**, y **barra inferior** (Inicio/Facturas/Tienda→/contratar/Asistencia).
- **Módulo Promociones** (`/app/promotions`): admin crea/edita/elimina banners, popups y ofertas con **imagen por subida o URL**, audiencia (todos / NIF concretos / por servicio), etiqueta de precio, activo/inactivo y **vista previa en vivo** (marco de móvil). Endpoints: `/api/promotions` (CRUD), `/api/me/promotions`, `/api/me/promotions/{id}/dismiss`, `/api/public/promo-image/{id}`.
- **Popup** en el login del cliente: se muestra en cada entrada hasta que pulsa "No volver a mostrar" (persistente por cliente vía `dismissedBy`).
- Probado: iteración 7 → backend 12/12, frontend 100%.

### Iteración 2026-07 (RBAC + control avanzado de líneas)
- **RBAC** (roles admin/agent/reseller/client): matriz de permisos editable (`role_permissions`), `require_perm`, `/api/access/me`, `/api/roles`, gestión de staff `/api/users`. Página admin "Usuarios y permisos" + guards de ruta por permiso (`PermGuard`) y nav filtrado por `hasPerm`.
- **Revendedores**: aislamiento de datos por `ownerId` (solo ven sus clientes/líneas/órdenes), **comisión por SIM activada** (`commissionPerSim`), colección `commissions`, página "Comisiones". Dashboard con scope por revendedor.
- **Agente de soporte**: acceso a soporte de líneas + tickets + clientes, sin cobros/config/usuarios/promos.
- **Control avanzado de líneas** (admin/agente, card "Gestión avanzada" en LinePanel): bono de datos, límite de gasto, roaming, restricciones de llamadas (barring), desvío/buzón, suspensión/reactivación, cambio de titular, cambio de número, baja definitiva. Endpoints `/api/lines/{ln}/bono|spend-limit|roaming|barring|call-forward|suspend|reactivate|terminate|transfer|change-number`.
- **Alertas de consumo** por email (80%/100%) en el scheduler diario.
- Probado: iteración 8 → backend 29/29, frontend 100% (+ fix guards de ruta y dashboard por rol).

## Cuentas staff (RBAC)
- Revendedor: revendedor@goroky.com / Revende2026! (5€/SIM)
- Agente: soporte@goroky.com / Soporte2026!

### Iteración 2026-07 (reconciliación total de estados con Likes)
- **Motor de reconciliación** (`likes_reconcile.py`): trae de Likes órdenes (estados reales), suscripciones, líneas (estado, consumo GB, SVAs, roaming, eSIM pin/puk) y portabilidades → **upsert en las colecciones locales** (`orders`, `lines`, `subscriptions`, `portabilities`) que ya alimentan los paneles. Así GoRoky es espejo fiel del estado de Likes. Marca `source:"likes"`, `likesSyncedAt`.
- **Job programado** cada 20 min (`likes_reconcile_job`) reconcilia todos los clientes con `likesSynced=True`; en preview/MOCK es no-op.
- **Endpoints**: `POST /api/customers/{fiscalId}/reconcile`, `POST /api/likes/reconcile-all`. El botón "Sincronizar con Likes" de la ficha ahora hace push (alta) + reconcile + refresco del panel. Tarjeta Likes en Configuración con "Reconciliar todo".
- Esquemas Likes confirmados vía docs: order status (PENDING_CONTRACT_SIGNATURE, PENDING_PROVIDER, COMPLETED…), subscriptions-v2 (products con status/lineNumber/eSimData), line (status/simInfo), line/gb (leftGB/totalGB/usedGB), line/svas, portabilities (status/errorDescription).
- ⚠️ Igual que la escritura, la reconciliación **solo se valida en el VPS** (preview 403). Verificado en preview: endpoints → 503, paneles/flujos intactos, UI OK, job registrado.
- **Conexión validada**: el VPS (IP fija autorizada) obtiene token 200 de Likes; `/products/brand` y `/admin2/donor-operators` reales coinciden con la estructura esperada. En preview la IP es dinámica → 403 (MOCK), por diseño.
- **Escritura (alta real)** `likes_sync.py` + `_trigger_likes_sync`: al firmar (o vía botón manual) crea cliente (`POST /customer`), sube DNI/NIE anverso/reverso a las uploadURLs S3, crea la orden (`POST /signupv2`, `digitalSignature=false`) y sube el **contrato firmado** (PDF propio) al `signedContract` de la orden. Tolerante a fallos: en preview/MOCK es no-op y registra `order.likesSync`.
- **Lectura en vivo** (`likes_client`): `get_subscriptions`, `get_customer_orders`, `get_line_gb/svas/info/cdrs`, `get_portabilities`, `get_installations`. Endpoint espejo `GET /api/customers/{fiscalId}/likes`.
- **Endpoints**: `GET /api/likes/status`, `POST /api/orders/{id}/sync-likes`, `POST /api/customers/{fiscalId}/sync-likes`, `POST /api/likes/sync-catalog` (importa productos reales conservando coste/precio; mapea `likesProductId`).
- **UI**: botón "Sincronizar con Likes" en ficha de cliente; tarjeta "Conexión con Likes" en Configuración (estado live/MOCK + reintentar + importar catálogo).
- ⚠️ **NO validado E2E**: la escritura real (customer/docs/order/contract) solo se puede probar en el VPS (preview no conecta). Verificado en preview: endpoints degradan a 503/not_connected, flujo de firma intacto, UI OK. Pendiente: mapear `productId` reales de Likes vía sync-catalog antes de crear órdenes; documentos deben ser JPEG/PDF.
- **Suscripción de tarjeta (respuesta)**: el alta con "tarjeta" usa Stripe Checkout `mode=subscription` (trial 30d) → Stripe guarda el método de pago y **cobra la mensualidad automáticamente** cada ciclo. Webhook `invoice.payment_succeeded`→`_billing_success` genera la factura del mes. ✅ Funciona.
- **Email automático de CADA factura con PDF adjunto**: `_email_invoice(inv)` se llama dentro de `_create_invoice` y `_create_service_invoice` → genera el PDF (`generate_invoice_pdf`) y lo envía por Resend (adjunto base64), sellando `emailedAt`. Eliminado el email plano duplicado en `_billing_success`. Verificado (emailedAt sellado).
- **Cobro de servicios adicionales** (`POST /api/customers/{fiscalId}/charge`, perm `billing.manage`): concepto + importe (con IVA) + método. Con **tarjeta guardada** → `PaymentIntent off_session` inmediato (`_get_saved_pm`); con **SEPA/sin tarjeta** → Checkout `mode=payment` y enlace de pago enviado por email. Crea factura (service) y la envía por email. UI: botón "Cobrar servicio" + diálogo en la ficha del cliente (`CustomerDetail.js`) con desglose IVA en vivo.
- Probado: curl (charge → factura 19.99€, PDF enviado, enlace generado) + screenshot del diálogo. NOTA: el cobro inmediato off-session con **tarjeta guardada** usa Stripe real pero NO se pudo probar E2E en sandbox (requiere una tarjeta guardada vía Checkout UI); el código es correcto y no está mockeado.
- **Fix seguridad (P0 resuelto)**: `/api/public/promo-image/{file_id}` ahora solo sirve ficheros con `kind == 'promo'`; los documentos KYC (DNI/selfie/firma) devuelven 404. Verificado por curl (promo 200 / KYC 404).
- **Contrato PDF editable**: plantilla en colección `contract_template` (doc `main`) con título, subtítulo, datos emisor (marca/legal/CIF/dirección), textos "Reunidos" y **cláusulas** (añadir/editar/eliminar). Placeholders `{customerName}`, `{fiscalId}`, `{price}`, etc. Endpoints `GET/PUT /api/contract-template` y `POST /api/contract-template/reset`. Editor en Configuración (`ContractTemplateCard.js`). `generate_contract_pdf(ct, tpl)` refactorizado con sustitución de placeholders.
- **Contrato firmado en el perfil del cliente**: `me_summary` devuelve `contract` (código/fecha/firmado); nuevo `GET /api/me/contract.pdf`. Tarjeta "Mi contrato firmado" con descarga PDF en el portal cliente (ClientDashboard). `_build_contract` ahora incluye la firma (imagen/nombre) desde la application → el PDF del admin (sección KYC) también muestra la firma.
- Probado end-to-end por curl (signup→firma→descarga cliente) + screenshots (tarjeta cliente y editor admin).

## Estado de seguridad
- ✅ Fuga KYC cerrada.
- ⚠️ CORS sigue en `*` (pendiente restringir al dominio de producción al desplegar; el usuario no confirmó restringir en preview). **IP de salida actual: `34.16.56.64`** (antes `104.198.214.223`; cambió — debe re-autorizarse en Likes). App en MOCK hasta whitelisting.

### Iteración 2026-07 (rentabilidad por tarifa + IVA)
- **Precio de coste / cesión (Likes) por tarifa** (`costPrice`, **SIN IVA**, Tramo 1) editable en Tarifas. El panel muestra coste SIN IVA y CON IVA (×1,21).
- **Precio de venta introducido CON IVA** (lo que paga el cliente); el panel calcula base sin IVA (÷1,21) e IVA 21%. En el link público el cliente solo ve el precio final (con IVA).
- **Ganancia** = venta_con_IVA − coste_con_IVA (+% margen). Resumen superior: ingreso mensual, a pagar a Likes, ganancia mensual.
- **Import tabla Likes Tramo 1** (`seed_likes_tramo1`): 14 planes móviles oficiales (LK-MOB-*) con PVPR y coste cesión Tramo 1 (sin IVA); precio de venta por defecto = PVPR×1,21 editable. Al importar elimina los planes móviles genéricos de demo (1411-1414). Bonos opcionales (2501/2502) y catálogo Fibra/TV/Satélite intactos.
- Convención: `price` = venta CON IVA (compatible facturación/Stripe); `costPrice` = cesión SIN IVA.
- Probado: backend curl (import 14 planes OK) + screenshot panel y modal OK.

## Backlog priorizado
- **P0 (SEGURIDAD, PENDIENTE)**: cerrar fuga KYC en `/api/public/promo-image/{file_id}` (debe servir solo `kind=='promo'`) + endurecer CORS (hoy `*`). El usuario aún no confirmó el plan de auditoría.
- **P0**: Autorizar IP `34.16.56.64` en Likes → pasa a datos reales automáticamente.
- **P1**: Verificar dominio `goroky.es` en Resend (cuota actual muy baja) para envío masivo.
- **P1**: OCR/verificación biométrica del DNI en KYC.
- **P2**: Facturación recurrente vía integración real de envíos (courier), multi-marca admin.

### Iteración 2026-07-25 (Despliegue en producción — VPS Plesk)
- **App desplegada y verificada E2E en `https://a.rokymovil.com`** (Cloudflare → nginx → backend).
- **Backend** FastAPI en `127.0.0.1:8011` vía systemd `goroky-api.service` (WorkingDirectory `/opt/goroky/backend`, venv). Puerto 8011 elegido porque el 8001 lo usa OTRA app del cliente (`gymaccess-api.service` / gym24 / ingresoqr) — NO tocar 8001.
- **Frontend** compilado (`yarn build`) y servido desde docroot Plesk `/var/www/vhosts/rokymovil.com/a.rokymovil.com`. `.env` de prod: `REACT_APP_BACKEND_URL=https://a.rokymovil.com`.
- **Proxy `/api`** añadido en Plesk (Additional nginx directives) → `proxy_pass http://127.0.0.1:8011`. Fallback SPA vía `.htaccess` (RewriteRule → index.html, excluyendo `/api/`).
- **Mongo** `goroky_prod` en Docker (`goroky-mongo`). Login admin y catálogo público responden 200.
- **Fix conflicto pip/litellm**: eliminada la línea `litellm @ https://...whl#sha256=...` de `requirements.txt` (chocaba con `emergentintegrations`, que ya trae su litellm). Aplicado en repo.
- **Fix seed multi-worker (race)**: `auth.py seed_admin` y `server.py startup()` capturan `DuplicateKeyError` (con 2 workers ambos sembraban admin y 1 worker crasheaba). Aplicado en repo — PENDIENTE `git pull` en el VPS para que surta efecto.
- Credenciales admin prod: `admin@goroky.com` / `CambiaEstaClaveFuerte!` (definidas en `.env` del VPS).

## Backlog actualizado (2026-07-25)
- **P1 (PENDIENTE)**: Cambiar Stripe de TEST a LIVE en el `.env` del VPS (`sk_live_...`) + webhook prod → `https://a.rokymovil.com/api/billing/webhook`.
- **P1**: `git pull` en VPS para aplicar el fix del seed multi-worker.
- **P1**: Verificar dominio en Resend (cuota baja) para envío masivo.
- **P1**: OCR/verificación biométrica del DNI en KYC.
- **P2**: Endurecer CORS al dominio de producción (hoy `*`).

### Iteración 2026-07-25 (bis) — Import de clientes reales de Likes + admin soporte@
- **Admin de producción cambiado**: `soporte@goroky.com` / `Ed$2526759` (rol admin). Antiguo `admin@goroky.com` eliminado de prod. `.env` VPS: `ADMIN_EMAIL=soporte@goroky.com`, `ADMIN_PASSWORD='Ed$2526759'` (comilla simple por el `$`).
- **Descubierto endpoint `GET /customers` de Likes** (lista global de clientes de la marca) — no estaba en el cliente. `/orders` y `/subscriptions` requieren `fiscalId`; `/portabilities` e `/installations` son globales pero estaban vacíos.
- **Código**: añadido `likes_client.get_customers()` + `likes_reconcile.import_customers(db)` y `_map_customer()`. `reconcile_all()` ahora primero importa TODOS los clientes de Likes (`source:"likes"`) y luego reconcilia cada uno. El scheduler (cada 20 min) hará sync automático de altas/cambios reales.
- **Import inmediato ejecutado en VPS** (script one-off): 3 clientes reales importados (F53982002 Eduardo Bravo, Z3091783J David Guerrero, Z3452060H Eduardo Bravo) con sus órdenes/líneas/subs; 3 clientes demo borrados (12345678A, B87654321, 45678912C) + usuario portal demo `cliente@goroky.com`.
- **PENDIENTE usuario**: "Save to Github" (repo grky) + `git pull` en VPS + restart para activar la sync automática permanente (el código nuevo aún no está en el VPS).

### Iteración 2026-07-25 (tri) — Fix SVAs 500 + push a Likes + espejo de documentos
- **Fix 500 `PUT /lines/{n}/svas`**: defensivo (`.get`), añade codes nuevos, normaliza. `_norm_svas()` en reconcile mapea SVAs de Likes a {code,status}.
- **Push CRM→Likes (fail-safe)**: `set_line_svas` (PUT /line/svas), roaming (SVA ROAMING), `suspend_line_remote`/`reactivate_line_remote` (POST /line/suspend|reactivate — **endpoints NO verificados**). Cada acción devuelve `likesSync`. Si Likes falla, el cambio local se guarda igual.
- **Espejo de documentos Likes→CRM**: `likes_client.download_document(url)` + `likes_reconcile.import_documents(db, fid)` — recorre órdenes del cliente, `GET /draft-order-v2`, descarga cada `documentation[].downloadURL` (S3 presigned) y lo guarda en `customer_documents` (idempotente por fiscalId+orderId+filename, source=likes). Integrado en `reconcile_customer` (counts["documents"]).
- **Endpoint** `GET /customers/{fiscalId}/documents/{doc_id}/download` (StreamingResponse). Frontend: docs clicables en `CustomerDetail.js` + `openCustomerDoc` en `lib/api.js` + etiqueta "Likes".
- Estructura doc Likes confirmada: `{"downloadURL": "https://prod-likes-customer-documents.s3...", "type": ...}` — filename derivado del path (contract.pdf, signedContract.pdf).
- **Requisito usuario**: "CRM y Likes = espejo total bidireccional". Pull casi completo (falta verificar tipos DNI/selfie/IBAN además de contratos). Push parcial (endpoints escritura sin doc oficial de Likes).
- **PENDIENTE despliegue VPS**: Save to Github + git pull + restart backend + **recompilar frontend** (cambió CustomerDetail.js y api.js) + reconcile-all para importar docs.

### Iteración 2026-07-26 — API oficial Likes + espejo en vivo + consumo MB/GB
- Recibido OpenAPI oficial de Likes (apidocs.likestelecom.com). Endpoints confirmados: PUT /line/svas, PUT /line/block (BLOCK/UNBLOCK), GET /line/gb, GET /line/svas, GET /line/cdrs, GET /customers, GET /subscriptions/cached (global), GET /draft-orders (global).
- **Push CRM→Likes** corregido a endpoints oficiales: SVAs/roaming (PUT /line/svas), suspender/reactivar (PUT /line/block). Fail-safe con campo likesSync.
- **Pull en vivo** `_refresh_line_live()` en `GET /lines/{n}`: al abrir una línea (source=likes) trae SVAs/roaming/GB/estado en vivo de Likes y persiste → espejo instantáneo Likes→CRM.
- **Consumo MB/GB**: helper `src/lib/format.js fmtData()` (MB si <1GB, GB si ≥1GB) aplicado en LinePanel.js (CRM) y ClientDashboard.js (portal).
- Documentos: importador ya descarga documentation[].downloadURL (contract/signedContract). DNI/selfie NO aparecen en documentation[] de estas órdenes ni en /customer (vacío) — pendiente confirmar si esos clientes tienen DNI subido en Likes.
- **BLOQUEANTE PRINCIPAL**: todo el código nuevo (push, pull vivo, docs, MB/GB, fix 500) está en el repo Emergent pero NO en el VPS. Requiere Save to Github + git pull + rebuild frontend + restart. Por eso "no se replica" para el usuario.

### Iteración 2026-07-26 (bis) — FIX CRÍTICO formato SVAs Likes
- DESCUBIERTO: la API REAL de /line/svas NO devuelve `code` (la doc oficial está idealizada). Formato real: {spanishName, status, parm2, type}. type es categoría (Phone/SMS/Internet/Roaming/Other), NO único. spanishName identifica el SVA.
- El PUT con {code,status} devolvía 200 pero NO aplicaba. Confirmado que enviar el item real {spanishName,status,parm2,type} con status cambiado SÍ aplica (probado en línea 722714396: Roaming True→False OK).
- FIX: `likes_client.SVA_NAME_TO_CODE` (mapa nombre ES↔código). `set_line_svas(line, updates)` ahora trae los SVAs reales, cambia el status por código→spanishName y hace PUT en formato real. `_norm_svas` deriva code desde spanishName.
- Solo backend (likes_client.py, likes_reconcile.py). Requiere git pull + restart + reconcile para re-normalizar SVAs almacenados.

### Iteración 2026-07-26 (tri) — Push límite de gasto + regenerar SIM
- `likes_client.set_credit_limit_remote(line, limit)` → PUT /line/credit-limit {creditLimit:str, unblock, toBeBlocked, automaticReactivation}. OJO: Likes exige creditLimit >= 5.
- `likes_client.change_sim_remote(line, icc/esim/reason)` → POST /line/changeSim.
- Endpoints CRM con push+likesSync: /spend-limit y /credit-limit (unifican spendLimit=creditLimit), /sim-duplicate (tras changeSim refresca ICC real desde get_line_info).
- Solo backend. Requiere git pull + restart.

### Iteración 2026-06 (fork) — PIN/PUK reales + Titular/CDRs + auditoría total de sync
- **OpenAPI oficial guardado permanentemente** en `/app/backend/likes_openapi.json` (v2.1, 45 endpoints). NO volver a buscarlo online; consultarlo aquí.
- **PIN/PUK reales (P0 resuelto)**: `_refresh_line_live` y `reconcile_customer` traen `GET /line?withSimsInfo=true&withOwners=true` y persisten `pins{pin,puk,pin2,puk2}`, `imsi`, `esimData` (para eSIM), `titularName`, `activationDate` (campo `created` de Likes), `spn`, `icc` y `creditLimit` (`GET /line/credit-limit`). `GET /lines/{n}/sim` ahora refresca en vivo y devuelve el PIN/PUK EXACTO de Likes (antes eran aleatorios locales `_sim_pins`).
- **Titular + fecha de activación en la vista de línea (P1)**: `GET /lines/{n}` devuelve `titular{name,fiscalId,customerType,email,phone}` (desde `customers` local, fallback owner de Likes) y `activationDate`. Nueva tarjeta "Titular" en `LinePanel.js` (data-testid `line-titular-card`). Fix bug "Límite de crédito: undefined €".
- **CDRs reales (P1)**: `_refresh_line_live`/reconcile traen `GET /line/cdrs` y persisten `cdrs[:50]`. Tabla ya existente en LinePanel. En preview MOCK las líneas source=likes muestran 0 CDRs (sin datos reales); en VPS traen los reales.
- **Auditoría total push CRM→Likes** (usando spec oficial):
  - ✅ CON endpoint y ahora conectados: Suspender/Reactivar (`PUT /line/block`), SVAs/Roaming/Barrings/Desvío (`PUT /line/svas`), Límite crédito/gasto (`PUT /line/credit-limit`), Duplicar SIM (`POST /line/changeSim`), SPN (`PUT /line/spn`), **Cambio de titular** línea+suscripción (`POST /changeTitular`), **Cambio de tarifa/pack** (`POST /changeProduct`), **Añadir/Terminar opcional** (`POST /addOptionalProduct` / `POST /terminateOptionalProduct`).
  - ⚠️ SIN endpoint de escritura en Likes (imposible push directo, la API no lo expone): **Bono de datos** (solo vía orden/opcional), **Baja definitiva de línea main** (no hay endpoint; `terminate` ahora hace `PUT /line/block` para cortar servicio + requiere ticket para baja real), **Cambio de número** (no expuesto). Estos quedan locales y así se documenta al usuario.
  - Nuevas funciones en `likes_client.py`: `change_titular_remote`, `change_product_remote`, `add_optional_remote`, `terminate_optional_remote`, `get_credit_limit`.
- **PENDIENTE DESPLIEGUE VPS** (SIEMPRE tras cambios): Save to Github → `git pull` en VPS → recompilar frontend (`yarn build`, cambió LinePanel.js) → `systemctl restart goroky-api.service`. En preview la IP no está autorizada (MOCK) → el push a Likes no se ejecuta; se valida en el VPS.

### Iteración 2026-06 (fork) — Portabilidad en el alta pública (paridad con Likes)
- **Respuesta al flujo de alta**: al firmar en el portal público → se crea cliente+línea+suscripción+orden+factura locales, se envían emails (crear=“Firma tu contrato”, firmar=“Contrato firmado/aprovisionamiento”, Resend), y se ejecuta el alta REAL en Likes (`POST /customer` + subir DNI + `POST /signupv2` + subir contrato firmado). Estados espejo vía reconciliación.
- **NUEVO: Portabilidad implementada** (antes hardcodeada `portability:false`). Asistente `SignupWizard.js` con paso "Tu línea" idéntico a Likes:
  - **Tipo de línea**: Número nuevo / Portabilidad / Portabilidad prepago (móvil y fibra).
  - Portabilidad pide: **Operador donante** (`GET /public/donor-operators`), **Número a portar** (MSISDN), **ICC actual** (opcional), y **cambio de titular** (nombre+NIF del titular actual).
  - **Tipo de SIM** (móvil): eSIM / SIM física (pide ICC) / Enviar SIM (→ PENDING_MANUAL_SHIPPING).
- **Backend**: `ApplicationCreate` + doc de solicitud + orden guardan lineType/portability/portabilityType/donorOperatorId/portMsisdn/simType/simIcc/currentHolder*. En la firma la línea usa el MSISDN portado como número, se crea registro en `portabilities` (status INITIATED), y `_products_payload` (likes_sync) envía `portability`, `donorOperatorId`, `lineNumber`, `icc`/`eSim`+`eSimEmail` según el spec. `_app_to_contract` refleja portabilidad+operador+titular en el PDF.
- **Provincia ahora OBLIGATORIA** (Likes rechaza con `BILLING_ADDRESS_PROVINCE_NAME_REQUIRED`). Validado en wizard + backend. Al firmar con cliente existente se actualiza también su `billingAddress`.
- **Verificado**: payloads correctos por python (customer con provinceName, products con portability+donor+icc); flujo E2E create→sign por curl (orden portability=true, portabilidad INITIATED, línea con MSISDN); UI por screenshot (paridad con panel Likes).
- ⚠️ **IMPORTANTE productId**: `signupv2` debe recibir el **productId de Likes** (`tariff.likesProductId`). Hay que ejecutar "Importar catálogo/sync-catalog" para mapear los IDs reales; si una tarifa no tiene `likesProductId`, se envía el id local y Likes lo rechazará. Revisar antes de altas reales.
- ⚠️ **Likes conectado desde el pod de preview** en esta sesión (devolvió 98 operadores reales y validaciones reales en `/customer`). Aun así, el despliegue productivo es el VPS: Save to Github → git pull → yarn build → restart.

### Iteración 2026-06 (fork) — Configuración de Stripe en Ajustes + confirmación de subida de documentos
- **NUEVO: UI de Stripe en Ajustes** (`Settings.js`, tarjeta `stripe-config-card`): clave secreta, publicable, secreto del webhook y modo test/live. Se guardan en `app_settings` (Mongo). `GET /admin/settings` devuelve los secretos **enmascarados** (`••••XXXX`) y nunca en claro. Muestra la URL del webhook a configurar en Stripe.
- **Backend**: `_stripe_apply()` aplica la clave desde BD (fallback `.env`) antes de CADA operación de pago (create_checkout, payment_status, webhook, _ensure_stripe_customer/recurring, charge off-session, billing_daily_job) y en el startup. El webhook usa el signing secret de BD (fallback env). `GET /settings` devuelve `stripeConfigured/stripeMode/stripeWebhookConfigured/stripePublishableKey`. Verificado por curl (enmascarado, sin fugas, configured=true) y screenshot.
- **Documentos a Likes (confirmado en `likes_sync.py`)**: se suben **DNI/NIE anverso (obverseDocument) + reverso (reverseDocument)** y el **contrato firmado (signedContract)**. El **selfie NO** (Likes no lo requiere; es solo para KYC interno). **CIF/escrituras/IAE** aplican solo a empresas/autónomos y el alta pública actual es solo **Residential** → si se necesita alta de empresa con esos docs, es una feature futura (P2).
- **Auditoría botones→Likes (resumen para el usuario)**: CON push real: suspender/reactivar, SVAs, roaming, barrings, desvío, límite crédito/gasto, duplicar SIM, SPN, cambio de titular (línea+suscripción), cambio de tarifa, añadir/terminar opcional, alta con portabilidad. SIN endpoint en la API de Likes (no se puede push directo): bono de datos, baja definitiva (se hace bloqueo + ticket), cambio de número.

### Iteración 2026-06 (fork) — PWA lista para PWABuilder (Google Play / App Store)
- **Login rediseñado** (`Login.js`) estilo app móvil (cabecera degradado azul de marca + logo, tarjeta blanca redondeada, inputs con iconos, ver/ocultar contraseña, enlace "Contrata aquí"). **Eliminadas las credenciales de demo**.
- **PWA configurada** (CRA/craco):
  - `public/manifest.json`: id/name/short_name/description, display standalone, orientation portrait, theme_color/background_color `#0A6CFF`, lang es, categories, 4 iconos (192/512 any + 192/512 maskable).
  - `public/sw.js`: service worker (network-first para navegación SPA con fallback a index cacheado; stale-while-revalidate para estáticos; NO intercepta `/api`). Registrado en `public/index.html` on load.
  - Iconos generados de marca (azul #0A6CFF + wordmark GoRoky) con PIL: `icon-192/512`, `icon-maskable-192/512`, `apple-touch-icon` (180), favicons 16/32/ico.
  - `index.html`: link manifest, theme-color, apple-mobile-web-app-*, application-name, viewport con viewport-fit=cover.
  - Verificado: manifest/sw/iconos servidos HTTP 200; en navegador SW registrado + controller activo + manifest en DOM.
- **Uso de PWABuilder** (hacerlo contra el dominio PRODUCTIVO, p. ej. https://a.rokymovil.com, tras desplegar): pwabuilder.com → introducir URL → Package for stores. Android genera .aab (Play Console $25 único) + requiere hostear `/.well-known/assetlinks.json` que PWABuilder proporciona (para TWA sin barra de URL). iOS genera proyecto Xcode → requiere Mac + Apple Developer ($99/año).
- ⚠️ Empaquetar SIEMPRE contra el dominio productivo (no el preview). Screenshots del manifest omitidos (opcionales); se pueden añadir para mejorar la ficha de la tienda.

### Iteración 2026-06 (fork) — Gestión de acceso a la app + credenciales por email + cobertura de fibra real
- **Auth (auth.py)**: JWT ahora lleva `epoch`; login comprueba `appBlocked` (→403), actualiza `lastLogin`; `get_current_user` valida `epoch==sessionEpoch` (→401 si no) y `appBlocked` (→403). Verificado.
- **Menú admin "Usuarios de la app"** (`/app/app-users`, `AppUsers.js`): lista clientes con servicios activos, último acceso y estado; acciones: **restablecer contraseña** (genera + email "Contraseña de la app restablecida"), **poner contraseña manual**, **cerrar sesión** (invalida token), **bloquear/desbloquear**. Endpoints: GET `/admin/app-users`, POST `/admin/app-users/{id}/reset-password|set-password|logout|block`.
- **Acceso automático al activar servicio**: `_do_activate_order` llama `_ensure_client_access(cust)` → crea usuario cliente con contraseña temporal + envía email con datos de acceso (solo si no existía). Helper `_send_app_credentials`.
- **Cobertura/factibilidad de fibra REAL (Likes 3 pasos)**: `search_address` (GET /coverage/address → {items:[{address,gescal}]}), `get_buildings` (GET /coverage/buildings → {verticals:[{label,id}]}, id=gescal37), `check_coverage` (POST /coverage/format-coverage → lista normalizada a {valid, products, coverage:{label,technology}}). Endpoints admin `/coverage/{search,buildings,check}` + públicos `/public/coverage/*`. UI en `Catalog.js` (3 pasos, muestra disponibilidad FTTH + productos + dirección igual que Likes). Fallback mock si Likes no conectado. **OJO**: `_live_post/_live_put` devuelven tupla `(data, err)` — desempaquetar siempre.
- **Envío de SIM**: Likes NO expone API de envíos; el "Enviar SIM" se gestiona dentro de Likes (orden PENDING_MANUAL_SHIPPING). El registro `shipments` local refleja el estado de la orden vía reconciliación (no hay push/tracking por API).
- Verificado por testing_agent (iteración 9): backend 8/8, frontend OK. Likes LIVE desde el pod (cobertura real de "Gran Via Madrid": 10 direcciones → 97 verticales → FTTH disponible + 15 productos).

### Iteración 2026-06 (fork) — Tienda pública rediseñada (estilo WOM) + cobertura fibra pública + SEO
- **Cobertura de fibra en el flujo público**: componente `CoverageChecker.js` (endpoints `/public/coverage/*`, flujo real Likes 3 pasos). Integrado en: (a) tienda pública `PublicCatalog.js` (sección azul "¿Llega la fibra a tu casa?") y (b) asistente `SignupWizard.js` paso "Tu línea" para Fibra — **bloquea continuar si no hay cobertura** (`coverageOk`). Verificado con direcciones reales (Gran Vía Madrid → FTTH).
- **Rediseño tienda `/contratar`** (blueprint design_agent en `/app/design_guidelines.json`): header glass, hero con imagen + badge promo + CTA naranja (#FF7A00), tabs Móvil/Fibra/Satélite/TV, tarjetas de tarifa con badge "Más popular" y CTA naranja, diálogo de canales TV, sección cobertura azul, tarjetas de confianza, marquee de ciudades (framer-motion), footer SEO. Marca azul #015EEF + acento naranja #FF7A00, headings Outfit.
- **SEO**: `index.html` con `lang=es`, title/description/keywords con marca (goroky, soyroky, roky móvil) + 14 ciudades (Madrid, Barcelona, Valencia, Alicante, Granada, Málaga, Fuengirola, Benidorm, Marbella, Cádiz, Cáceres, Segovia, Tarancón, Cuenca), Open Graph + Twitter Card + canonical, **JSON-LD** (Organization con alternateName + areaServed, Store). `public/robots.txt` + `public/sitemap.xml`. Contenido de ciudades en marquee + footer.
- ⚠️ **APRENDIZAJE (evitar doom loop)**: tras `create_file overwrite=true` de un componente grande, el hot-reload de CRA a veces NO recompila el bundle (sirve el antiguo aunque diga "Compiled successfully"). SOLUCIÓN: `sudo supervisorctl restart frontend` para forzar recompilación limpia. Verificar con `curl localhost:3000/static/js/bundle.js | grep <string-nuevo>`.
- ⚠️ **SEO SPA**: es CRA client-rendered; el meta estático + JSON-LD cubren lo esencial, pero para indexación máxima de contenido dinámico convendría prerender/SSR (react-snap o similar) — pendiente P2.

### Iteración 2026-06 (fork) — Tienda como web principal (home) + dominio SEO rokymovil.com
- Ruta `/` ahora renderiza `PublicCatalog` (la tienda es la home). `RootRedirect` queda sin uso (login/app/portal siguen accesibles vía "Mi cuenta").
- SEO actualizado a dominio raíz: canonical/OG → `https://rokymovil.com/`, JSON-LD/robots/sitemap → `rokymovil.com`.
- ⚠️ Para que se vea en `rokymovil.com` (no solo `a.rokymovil.com`): el usuario debe apuntar el dominio raíz al app en su VPS (DNS A/CNAME + Nginx `server_name rokymovil.com www.rokymovil.com` + certificado/Cloudflare). Es config de infraestructura del VPS, no de código.

### Iteración 2026-06 (fork) — Rediseño PRO estilo WOM + CMS de contenido web + quitar "sin permanencia"
- **Rediseño `PublicCatalog.js`** (home `/` y `/contratar`) siguiendo `/app/design_guidelines.json` (bold, spacious, mobile-first estilo www.wom.cl). Header fixed glass (backdrop-blur-2xl), menú hamburguesa móvil (Sheet). Hero 12-col asimétrico con headline Outfit `font-black text-7xl`, imagen energética + tarjeta flotante "Portabilidad gratis". Tabs pill (Móvil/Fibra/Satélite/TV). Tarjetas: la del medio destacada en azul sólido #0033ff con badge "Más popular" y CTA naranja; resto blancas con sombra suave. Sección cobertura azul full-width. Ventajas (4 bloques). Marquee SEO con ciudades en outline text (WebkitTextStroke). Footer #0A0A0A. Colores: primary #0033ff, accent #FF7A00.
- **Fuentes**: `index.html` amplía Outfit a pesos 800;900 y Manrope 800 (para font-black de headings).
- **CMS "Contenido web"** (NUEVO). Backend: colección `db.site_content` (`_id:"home"`), `DEFAULT_SITE_CONTENT`, helper `get_site_content()` (merge con defaults). Endpoints: `GET /api/public/site-content` (público), `GET /api/admin/site-content` + `PUT /api/admin/site-content` (require_admin, body `{content: dict}`). Frontend: `pages/admin/SiteContent.js` en ruta `/app/site-content` (perm `settings.manage`), ítem nav "Contenido web" (icono Globe). Edita: hero (badge/título/destacada/subtítulo/CTAs), sección tarifas, sección cobertura, ventajas (add/remove + icono), ciudades (add/remove), footer (descripción SEO + datos legales). `PublicCatalog` lee de `/public/site-content` en tiempo real.
- **"Sin permanencia" ELIMINADO** de toda la UI pública (hero, ventajas, footer) porque la fibra SÍ tiene permanencia. La cláusula legal en `contracts.py` (duración/permanencia del contrato) se mantiene intacta (correcta).
- Verificado: backend curl (PUT guarda + público refleja + merge preserva ciudades), screenshots home desktop/planes OK, panel admin CMS OK. NO se usó testing_agent (cambios acotados a 1 endpoint CRUD + 1 página).
- ⚠️ DESPLIEGUE VPS: usuario debe hacer `cd /opt/goroky && git pull && cd frontend && sed -i 's#^REACT_APP_BACKEND_URL=.*#REACT_APP_BACKEND_URL=https://rokymovil.com#' .env && yarn install && yarn build && rm -rf /var/www/vhosts/rokymovil.com/a.rokymovil.com/* && cp -r build/* /var/www/vhosts/rokymovil.com/a.rokymovil.com/ && sudo systemctl restart goroky-api.service` (conservar `.htaccess` SPA).

### Iteración 2026-06 (fork) — Detalle de servicio tras icono "i" en tarjetas de tienda
- **Problema (prod)**: tras sincronizar catálogo de Likes, `marketingText` trae muchas líneas de detalle que estiraban las tarjetas y rompían la visual en rokymovil.com.
- **Fix (`PublicCatalog.js`)**: la tarjeta muestra máx. 3 features (con `line-clamp-2`); icono "i" (`data-testid=detail-{productId}`) junto al nombre abre Dialog "Detalle · {tarifa}" con TODO el marketingText + botón Contratar; si hay >3 items, enlace "Ver todo el detalle" (`more-{productId}`). Altura de tarjeta uniforme independiente del catálogo Likes.
- Verificado con screenshot (icono i + modal detalle OK). ⚠️ Tras editar componentes grandes, CRA no recompiló hasta `supervisorctl restart frontend`.

### Iteración 2026-06 (fork) — Alta pública SIN datos falsos: aprobación crea la orden REAL en Likes
- **Problema (crítico)**: al firmar en la web (`/public/applications/{token}/sign`) se creaba una línea local con datos FICTICIOS (nº "6"+uuid, ICC "8934"+uuid, `_sim_pins()` PIN/PUK aleatorios, `_gen_cdrs()` llamadas falsas, 50GB, esim_data mock) + suscripción, y `_trigger_likes_sync` corría ANTES de la aprobación del admin. El CRM mostraba datos inventados.
- **Nuevo flujo**:
  1. **Firmar** (`sign_application`): crea/actualiza cliente (datos reales del solicitante), crea ORDER en estado `PENDING_REVIEW` (sin línea, sin SIM, sin PIN/CDR/GB — `lineNumber` = nº a portar real o `None`), crea invoice y registro de portabilidad (estado `PENDING_APPROVAL`). NO crea línea/suscripción ni llama a Likes. Nada inventado.
  2. **Aprobar** (admin `/applications/{token}/approve` → helper `_provision_via_likes`): crea el alta REAL en Likes (`_trigger_likes_sync`: POST /customer + subida DNI + POST /signupv2 + subida contrato) → si Likes no conectado devuelve **503** / si falla **502** (NO fabrica nada); luego `likes_reconcile.reconcile_customer` espeja datos 100% reales (nº línea, ICC, PIN/PUK, SVAs, GB, estado, CDRs, eSIM) → activa servicio (email bienvenida con datos reales + acceso app).
  3. **Auto-aprobación tras pago** (webhook Stripe): también pasa por `_provision_via_likes` (envuelto en try/except HTTPException para no romper el webhook).
- `_do_activate_order`: ya NO sobrescribe el estado de una línea con `source=="likes"` (respeta el estado real).
- Frontend `Solicitudes.js`: el toast de éxito ahora dice "Alta aprobada y creada en Likes"; los errores 502/503 de Likes se muestran vía `apiErr`.
- **Verificado (curl preview)**: firmar → 0 líneas, 0 suscripciones, orden `PENDING_REVIEW`, `lineNumber=None`; aprobar sin Likes real → 502 `"No se pudo crear el alta en Likes: customer_failed"` en 0.79s y **0 líneas creadas**. En PRODUCCIÓN (Likes live) el alta se crea de verdad y se espejan los datos reales.
- ⚠️ **PENDIENTE (mismo espíritu)**: el alta manual del admin `create_order` (línea ~1206) TODAVÍA fabrica línea con `_gen_cdrs()`/`_sim_pins()`/ICC/50GB. Si se quiere 100% real también ahí, hay que enrutarla por Likes igual que el flujo público. Confirmar con el usuario.
- ⚠️ Preview: Likes en MOCK/403 (`customer_failed`), no se puede validar el alta real; validar en el VPS.

### Iteración 2026-06 (fork) — Todo 100% real + rechazo con motivo + reenvío + wizard móvil
- **Alta MANUAL admin (`create_order`) ahora 100% real vía Likes**: elimina línea/SIM/PIN/CDR/50GB ficticios. Crea el alta en Likes (`likes_client.create_order` signupv2) → reconcilia datos reales → orden con `likesOrderId` + `lineNumber` real. Si Likes no conectado → 503; si Likes rechaza → 502 (verificado: `INVALID_FISCAL_ID`, 0 líneas creadas, 0.45s). `commissions`/`installations`/`portabilities` solo si hay `line_number` real.
- **Email de aprobación**: `_do_activate_order` → asunto y título "¡Enhorabuena! Tu pedido se ha procesado correctamente".
- **Rechazo con motivo + corrección (no terminal)**: `RejectBody` añade `category`. Diccionario `REJECT_REASONS` (incomplete_data, doc_quality, doc_mismatch, selfie_issue, iban_issue, address_issue, other). `reject_application` → `reviewStatus=CHANGES_REQUESTED`, order `ON_HOLD`, envía email con el motivo + enlace `FRONTEND_URL/corregir/{token}`. Frontend `Solicitudes.js`: diálogo con selector de motivos (botones) + detalle opcional; badge naranja "Corrección pedida"; envía `{category, reason}`.
- **Reenvío del cliente**: `ResubmitBody` + `POST /public/applications/{token}/resubmit` (re-sube docFront/docBack/selfie + iban/phone/email opcionales, `reviewStatus→PENDING_REVIEW`, limpia rechazo, sync a customer.kyc). `_app_public_view` amplía con reviewStatus/rejectReason/rejectLabel/docs/iban/contactPhone. Nueva página pública `pages/public/ResubmitDocs.js` en ruta `/corregir/:token` (banner motivo + re-subida + CameraCapture). Verificado ciclo completo por curl (reject→CHANGES_REQUESTED→resubmit→PENDING_REVIEW) y screenshot de la página.
- **Wizard móvil (`SignupWizard.js`)**: grids `grid-cols-2` → `grid-cols-1 sm:grid-cols-2` (pasos Datos, Dirección/pago, resumen, cambio titular); indicador "Paso X de N · Nombre"; tarjetas `rounded-2xl` con sombra; padding responsive. Verificado con screenshot.
- ⚠️ Likes-dependiente (approve, alta manual) NO validable en preview (Likes MOCK/403). Validar en VPS con Likes live. En preview: comportamiento honesto confirmado (error claro + 0 datos falsos).

### Iteración 2026-06 (fork) — Control de tienda: mostrar/ocultar productos + elegir "Más popular"
- **Backend (tariffs)**: campos `storefront` (bool, visible en tienda, default True) y `popular` (bool). `TariffBody` +`storefront`. `create_tariff`/`update_tariff` persisten `storefront`. Nuevos endpoints admin: `PATCH /tariffs/{pid}/storefront` {visible} y `PUT /tariffs/{pid}/popular` {popular} (marca uno por familia, desmarca el resto de la misma familia). `public_catalog` y `public_product` filtran `storefront != False`. clean() expone `popular`/`storefront`.
- **Frontend `PublicCatalog.js`**: la tarjeta destacada usa `p.popular` (si hay alguno marcado en la familia); fallback al 2º si ninguno marcado.
- **Frontend `Tariffs.js`**: switch "Mostrar en la tienda pública" en el formulario; en cada tarjeta botones rápidos "Visible/Oculta" (toggle storefront) y "Marcar popular/Más popular" (toggle popular) + badges. Nota: `active` = disponibilidad interna; `storefront` = visibilidad en tienda (independientes).
- Verificado por curl (ocultar baja Mobile 14→13; popular aparece en catálogo público) y screenshot del panel de Tarifas.

### Iteración 2026-06 (fork) — Sincronización de estado de envío de SIM desde Likes (admin + cliente)
- **Modelo Likes** (openapi): el envío va por el ESTADO de la orden `PENDING_MANUAL_SHIPPING` y el tracking en `extCarrierId` del producto; existe `POST /draft-order-v2/send-order-tracking`.
- **`likes_reconcile.reconcile_customer`**: bucle de órdenes ampliado → detecta `PENDING_MANUAL_SHIPPING`/`extCarrierId`, hace upsert en `db.shipments` (status PENDING→SHIPPED, tracking=extCarrierId, likesOrderStatus raw, source=likes) y guarda `shippingStatus`/`tracking` en la orden. En el bucle de líneas refleja `shippingStatus`/`tracking` en la línea y marca DELIVERED cuando la línea pasa a ACTIVE (actualiza shipment + línea). `import uuid` añadido.
- **`update_shipment` (admin manual)**: al cambiar estado/tracking propaga `shippingStatus`/`tracking`/`carrier` a la línea (para que el cliente lo vea) + email al cliente en SHIPPED.
- **Frontend**:
  - `components/LinePanel.js` (compartido admin+cliente): banner `ShippingBanner` con estados Preparando/En camino/Entregada + nº de seguimiento (lee `line.shippingStatus`/`tracking`/`carrier`).
  - `pages/admin/Shipments.js`: botón "Actualizar desde Likes" (`POST /likes/reconcile-all`), columna Producto, sub-línea con el estado raw de Likes, badge source.
- Verificado con datos simulados + screenshots (panel Envíos y banner en detalle de línea). ⚠️ El poblado real depende de Likes live (preview MOCK): validar en VPS que las órdenes con SIM física reflejan PENDING_MANUAL_SHIPPING/extCarrierId.

### Iteración 2026-06 (fork) — Tarifas agrupadas por servicio + edición de info del catálogo de tienda
- **Backend**: `_features_to_marketing(features)` parsea líneas "Título: Valor" (o solo "Valor" → title vacío) a `marketingText`. `create_tariff`/`update_tariff` lo usan en lugar del genérico {title:"Incluye"}. Refleja títulos reales en `/public/catalog`.
- **Frontend `Tariffs.js`**: render agrupado por familia (FAMILY_ORDER: Mobile, Fiber, Satellite, TV + "Otros") con cabecera (icono + label + nº tarifas), ordenado por precio dentro de cada grupo. Card extraída a `renderCard(t)`. La tarjeta muestra la info del catálogo (marketingText, primeras 4 líneas). Formulario: textarea "Información del catálogo (así se ve en la tienda)" con formato Título: Valor + ayuda; `openEdit` reconstruye "title: value" (omite title genérico "Incluye"). `PublicCatalog` ya renderiza `title: value`.
- Verificado: PUT con features "Datos: 30 GB…" → marketingText con títulos correctos, reflejado en catálogo público; screenshot del panel agrupado.

### Iteración 2026-06 (fork) — Contrato oficial replicado + 100% editable desde admin
- **PDF oficial extraído** (contrato OFICIAL.pdf) y replicado en `contracts.py` (reescrito completo). Secciones en orden: cabecera con LOGO (assets/goroky_logo.png) + Nº contrato/fecha, "Datos de tu Contrato" (bienvenida), "Nuestros Datos" (operadores XFERA/Likes), "Tus Datos" (caja 2 col: CLIENTE, doc, NACIONALIDAD, TELÉFONO/EMAIL, DIR. FACTURACIÓN, DIR. ENVÍOS), "Importe total" (base/IVA/total), "Lo que vas a tener de {familia}" (tabla servicios + Subtotal + nota), "Lo que tienes que saber y aceptar" (legal + tratamiento datos + casilla ✓ + firma electrónica + enlaces), FIRMA CLIENTE/FECHA (firma imagen o nombre), "Aviso Legal" (apartados). Renderer `_Doc` con paginación automática, cabecera+pie en todas las páginas, wrap con salto de página.
- **Plantilla editable**: `DEFAULT_TEMPLATE` en contracts.py con todos los textos + `avisoSections` (lista). Placeholders: {customerName}{fiscalId}{docLabel}{customerAddress}{shippingAddress}{nationality}{customerEmail}{customerPhone}{contractNumber}{date}{productName}{lineNumber}{price}{priceBase}{priceIva}{priceTotal}{issuer*}{support*}{website}.
- **Backend**: `_get_contract_template` ahora MERGE con defaults; `PUT /contract-template` acepta dict libre (merge); nuevo `GET /contract-template/preview.pdf` (muestra ejemplo con datos ficticios). `_app_to_contract` y `_build_contract` amplían contexto (docLabel por docType, nationality, shippingAddress, products[], priceBase/Iva). Logo descargado a backend/assets/goroky_logo.png (1094x364).
- **Frontend `ContractTemplateCard.js`** (reescrito, en Settings): grupos Emisor/soporte, Textos, Condiciones, y editor de apartados de Aviso Legal (add/remove). Botones Ver ejemplo (abre PDF), Restaurar oficial, Guardar.
- Verificado: generación PDF sin errores (297KB, 2 págs), análisis confirma todas las secciones en orden y sin solapes; reset devuelve oficial; preview 200; screenshot del editor OK.

### Iteración 2026-06 (fork) — Tarifas (filtro/familias/sync/borrado/info) + Tipo cliente/doc + Facturación de alta
- **Tarifas admin**: agrupadas por familia con FILTRO (chips) — familias ampliadas: Mobile, Fiber, M2M, PBX, TV, Satellite, Bonos, Paquetes. Botón "i" (info-tariff-{id}) muestra condiciones del catálogo ordenadas. Botón "Sincronizar Likes" (POST /api/likes/sync-catalog: upsert por productId, actualiza costPrice=cesión, sin duplicar, conserva PVP editado) y "Vaciar catálogo" (DELETE /api/tariffs). BUG corregido: diálogo de edición con max-h-[90vh] overflow-y-auto (scroll). public_catalog dinámico por familia; PublicCatalog tabs dinámicas.
- **Tipo de cliente + documento (sync Likes)**: customerType (Residential/Freelance/Society = Particular/Autónomo/Empresa) y docType/fiscalIdType (DNI/NIE/CIF/Passport). En wizard público (customer-type-select, doc-type-select) y alta interna admin (cust-type, cust-doctype). likes_sync._customer_payload envía customerType + fiscalIdType mapeado. Confirmado por testing: Pasaporte aparece en ambos y se persiste.
- **Facturación del alta** (SIN cuota de alta): AppSettings + UI (Ajustes → Facturación): shippingFeePeninsula (def 8€), shippingFeeIslands (def 10€), billingDay (def 5). PUT /api/admin/settings. Helpers `_is_islands(postal)` (Canarias 35/38, Baleares 07) y `_proration(price, billingDay)`. `_create_invoice` reescrito: primera factura = línea "Envío de SIM" (8/10 según zona) + parte proporcional de la cuota (días hasta el día 5). Campos: shippingFee, proratedAmount, daysProrated, isFirstInvoice. El checkout cobra inv.total. Verificado (Península 8+0.28=8.28; Islas 10€).
- Testing iteration_11.json: 100% backend (9/9) + 100% frontend, 0 issues, retest_needed=false.

### Iteración 2026-06 (fork) — FIX 502 Gateway Timeout (event loop bloqueado) + facturación recurrente
- **Causa raíz del 502**: `likes_client.py` usa la librería síncrona `requests` y se invocaba dentro de endpoints `async` de FastAPI. En el alta/portabilidad, el flujo `aprobar → sync_alta_to_likes → reconcile_customer` encadena ~15-20 llamadas HTTP lentas y secuenciales que **congelaban el único worker de Uvicorn**; Nginx/Cloudflare no recibían respuesta a tiempo → 502.
- **Fix 1 (event loop libre)**: TODAS las llamadas de red a Likes (`likes_client.*`) ahora se ejecutan en un hilo con `await asyncio.to_thread(...)`. Cambios en `likes_reconcile.py` (todo el motor de reconciliación), `likes_sync.py` (create_customer/uploads/create_order/draft), y `server.py` (`_refresh_line_live`, todos los endpoints de gestión de líneas/suscripciones, coverage, donor-operators, sync-catalog, resources, create_order, health_job). `_app_to_contract` convertida a `async`.
- **Fix 2 (petición de alta rápida)**: en `_provision_via_likes` (aprobar/auto-aprobar) y en `create_order` (alta manual) la parte esencial en Likes (crear cliente + orden) es síncrona, pero la **reconciliación + activación** (lo más lento) se lanza en segundo plano con `_spawn_bg()` (`asyncio.create_task` con referencia anti-GC). Helpers nuevos: `_post_provision_bg(fiscal_id, contract_code)` y `_post_create_order_bg(fiscal_id, order_id)`. La orden se devuelve al instante con estado PROVISIONING/lineNumber=None; el email de bienvenida se envía en background con los datos reales ya espejados; los registros dependientes (comisión/instalación/portabilidad) se crean en background al obtener el nº de línea real.
- **Fix 3 (facturación recurrente)**: `_create_invoice(..., first=True)`. Con `first=False` (cobro recurrente en `_billing_success`, webhook Stripe `invoice.payment_succeeded`) → sin envío de SIM, sin prorrateo, cuota mensual completa, `isFirstInvoice=False`. El alta sigue usando `first=True` (envío + prorrateo hasta el día 5).
- **Validado en preview (Likes LIVE desde este pod)**: reconcile-all → 200 (3 clientes, 3 órdenes, 2 líneas). **Prueba de concurrencia CLAVE**: mientras reconcile-all corre (~27s de llamadas a Likes), `/auth/me` responde en **0.097s** (antes se habría bloqueado ~27s → 502). Smoke test: catálogo público, portal cliente, `me/contract.pdf`, contract PDF → todos 200.
- ⚠️ NO se usó testing_agent para el alta real: crearía **órdenes REALES en la cuenta de producción de Likes** del cliente (destructivo). Validado por concurrencia + smoke test de endpoints no destructivos + revisión de código. El alta real con portabilidad debe validarla el usuario en el VPS.
- **DESPLIEGUE VPS**: `cd /opt/goroky && git pull && sudo systemctl restart goroky-api.service` (solo backend cambió; NO hace falta recompilar frontend). Si se recompila igualmente: `cd frontend && yarn build && rm -rf /var/www/vhosts/rokymovil.com/a.rokymovil.com/* && cp -r build/* /var/www/vhosts/rokymovil.com/a.rokymovil.com/` (conservar `.htaccess` SPA).

### Iteración 2026-06 (fork) — Etiquetas de familia ES + rediseño público WOM/Entel
- **Etiquetas de familia**: Likes devuelve familias en inglés (Mobile, Fiber, Fixed, Convergent, TV, Satellite, Energy, Device, International, Other) que se mostraban crudas (p.ej. "Fixed", "Other"). Añadido mapeo a español en `PublicCatalog.js` (TAB_META) y `Tariffs.js` (famLabel/famIcon/FAMILY_ORDER): Móvil, Fibra (Fiber+Fixed), Paquetes, Satélite, TV, Internacional, Dispositivos, Energía, Otros.
- **Rediseño público** (`/app/frontend/src/pages/public/PublicCatalog.js`): tras probar variante oscura, el usuario pidió **fondo blanco + carrusel dinámico de imágenes** estilo wom.cl/entel.cl. Estado final: hero BLANCO con carrusel auto-rotativo (4s, framer-motion AnimatePresence + puntitos `hero-dot-{i}`, `hero-carousel-img`) de imágenes lifestyle (mujer con móvil, amigas, familia con fibra, calle de Madrid); tarjeta flotante "Portabilidad gratis"; tarifas con tabs pill en español y tarjeta destacada azul `#015EEF` + badge/CTA naranja `#FF7A00`; sección cobertura AZUL con comprobador en tarjeta blanca; marquee cinético de ciudades; footer oscuro. Se conservaron TODOS los data-testid y la estructura de datos/CMS (site_content). Blueprint del design_agent en `/app/design_guidelines.json`.
- Validado por screenshots (hero blanco con carrusel, tarifas con familias ES, cobertura azul). Cambio SOLO frontend → **desplegar requiere `yarn build`** en el VPS.
- Nota: hay dos pestañas "Fibra" (familias Fiber y Fixed de Likes ambas → "Fibra"). Si el usuario quiere fusionarlas, hacerlo en el backend `public_catalog`.

### Iteración 2026-06 (fork) — FIX precio contrato (coste vs PVP) + firma de contrato con Likes
- **FIX P0 precio en PDF del contrato (coste en vez de PVP)**. Causa raíz: `likes_reconcile.reconcile_customer` sobrescribía `order["price"]` con `o.get("price")` de Likes = **precio de cesión/wholesale** (p.ej. 5,92 €) en cada reconciliación. Como `_build_contract`/`_app_to_contract` usaban ese `price`, el PDF (admin y cliente) mostraba el coste, no el PVP de venta (10,83 €).
  - `likes_reconcile.py`: el precio wholesale de Likes ahora se guarda en `likesPrice` (NO pisa el PVP local). 
  - `server.py`: nuevo helper `_contract_price(product_id, fallback)` → el PDF SIEMPRE toma el `price` (PVP con IVA) actual de la tarifa por `productId`; `_build_contract` y `_app_to_contract` usan este helper. Robusto incluso para órdenes ya corruptas.
  - Verificado por curl+extract: orden con `price=5.92` (coste) + tarifa `LK-MOB-80` PVP=10,83 → el PDF muestra Precio total **10,83 €** (base 8,95 + IVA 1,88), NO 5,92.
- **Firma de contrato con Likes (bidireccional)**:
  - **Likes → CRM** (`likes_reconcile.py`): constante `SIGNED_ORDER_STATUSES` (SIGNATURE_COMPLETED, PENDING_PROVIDER, PROCESSING, PROVISIONING, ACTIVE, COMPLETED). Si Likes reporta la orden con firma completada, la orden local se marca `signed=True` + `signedAt` (idempotente). PENDING_CONTRACT_SIGNATURE = aún NO firmado.
  - **CRM envía correo de firma** (`server.py`): `POST /api/orders/{order_id}/send-signature-email` (admin) genera `signToken` en la orden y envía email (Resend) con enlace `/firmar-contrato/{token}`. Botón "Enviar firma" en `Orders.js` (`data-testid=order-send-sign-{orderId}`).
  - **Página pública de firma** `pages/public/ContractSign.js` (ruta `/firmar-contrato/:token`, endpoints `GET/POST /api/public/contract-sign/{token}` + `/contract.pdf`). Al firmar: marca la orden `signed=True/signedAt/signerName/signatureImage`, refleja la firma en `customer.kyc`, **sube el contrato firmado a Likes** en segundo plano (`likes_sync.upload_signed_contract` → `signedContract` de la orden, fail-safe) y envía email de confirmación.
  - Verificado E2E en preview por curl (enviar→token guardado; GET info precio 10,83; POST firma→signed=True, kyc actualizado) + screenshot de la página de firma. El push real a Likes es no-op en preview (MOCK); se valida en el VPS.
- ⚠️ **DESPLIEGUE VPS** (cambió backend Y frontend): `cd /opt/goroky && git pull && cd frontend && yarn install && yarn build && rm -rf /var/www/vhosts/rokymovil.com/a.rokymovil.com/* && cp -r build/* /var/www/vhosts/rokymovil.com/a.rokymovil.com/ && sudo systemctl restart goroky-api.service` (conservar `.htaccess` SPA). Tras desplegar, ejecutar una reconciliación para re-normalizar precios/firmas de órdenes existentes.

### Iteración 2026-06 (fork) — Alta manual con Titularidad + Tipo de SIM (paridad con Likes)
- **Problema/pedido**: el alta manual del CRM (`Orders.js` → "Nueva contratación") no tenía las opciones que sí muestra el panel de Likes en portabilidad: **Titularidad de la línea (Mantener / Cambiar titular)** y **Tipo de SIM (física / eSIM / Enviar SIM)**.
- **Backend** (`server.py`): `OrderCreate` ampliado con `portabilityType`, `simType`, `simIcc`, `changeHolder`, `currentHolderName`, `currentHolderFiscalId`. En `create_order` el `prod_payload` a `signupv2` ahora manda: eSim+eSimEmail / icc / (ship→PENDING_MANUAL_SHIPPING) según `simType`; y en portabilidad con cambio de titular añade `formerOwner={fiscalId,name}` (campo oficial de la spec para el titular anterior). Los campos se guardan en la orden local.
- **Frontend** (`Orders.js`): en el diálogo de nueva contratación, al activar Portabilidad aparece "Titularidad de la línea" (botones Mantener/Cambiar titular + inputs Nombre y NIF del titular actual si se cambia); y para familia Mobile aparece "Tipo de SIM" (SIM física con ICC / eSIM / Enviar SIM). data-testids: `order-keep-holder`, `order-change-holder`, `order-holder-name`, `order-holder-fiscal`, `order-sim-physical|esim|ship`, `order-sim-icc`.
- Verificado por screenshot del formulario (opciones visibles y funcionales). El envío real a Likes se valida en el VPS (preview MOCK). ⚠️ `formerOwner` a nivel de producto en signupv2 no está 100% documentado con propiedades; se envía {fiscalId,name} como mejor aproximación — confirmar en el VPS que Likes lo acepta; si no, el cambio de titular se completa vía `POST /changeTitular` tras el alta.
- DESPLIEGUE VPS (backend + frontend): git pull + yarn build + copiar build + restart backend.

### Iteración 2026-06 (fork) — Cambio de titular en portabilidad 100% sincronizado con Likes
- **Descubierto (vía capturas del panel de Likes + draft-order-v2 real)**: la portabilidad con cambio de titular en Likes requiere en el producto el objeto `formerOwner` con estructura EXACTA: `{name, firstSurname, lastSurname, fiscalId, fiscalIdType, representative:{...}}` + flag `hasFormerOwner:true`. Antes se enviaba `{fiscalId,name}` incompleto → Likes lo ignoraba (quedaba "Mantener titular").
- **Fix payload** (`server.py create_order`): `OrderCreate` ampliado con `currentHolderName/FirstSurname/LastSurname/FiscalId/DocType`. Construye `formerOwner` con la estructura exacta + `hasFormerOwner` + `representative` vacío. Verificado que el JSON coincide byte a byte con el del panel de Likes.
- **Formulario** (`Orders.js`): "Cambiar titular" ahora pide Tipo de documento (DNI/NIE/Passport), Documento, Nombre, Primer apellido, Segundo apellido (data-testids order-holder-doctype/fiscal/name/surname1/surname2).
- **Documento de cambio de titularidad** (Likes exige `signedTitularChange` como `required:true` además del `signedContract`): nuevo `contracts.generate_titular_change_pdf(ct)` (número, operador donante, titular anterior, nuevo titular, firma). `likes_sync.upload_signed_titular_change(order_id, pdf)` sube al slot `signedTitularChange`. En `_push_signed_contract_bg`, tras firmar, si la orden tiene `changeHolder`, genera y sube TAMBIÉN ese documento a Likes (fail-safe). Verificado: PDF generado con todos los datos (extract OK).
- DESPLIEGUE VPS (backend + frontend). Validar en el VPS que Likes muestra "Cambiar titular" con los datos tras el alta.

### Iteración 2026-06 (fork) — Cambio de titular: VERIFICADO funcionando en producción
- El endpoint oficial `signupv2` IGNORA `formerOwner`. Solución que FUNCIONA (validada por el usuario en el VPS): tras crear la orden con signupv2, se lee el borrador (`GET /draft-order-v2`), se inyecta `formerOwner`+`hasFormerOwner` en la línea Main conservando todos los campos, y se reenvía por `PUT /draft-order-v2/lines?orderId=` (mismo endpoint interno que usa el panel de Likes). `likes_client.update_order_lines()`.
- Confirmado por el usuario: Likes ya muestra "Cambiar titular" con el titular anterior tras el alta desde el CRM. Log de diagnóstico temporal retirado.

### Iteración 2026-06 (fork) — Firma que desbloquea la orden en Likes (digitalSignature=false)
- PROBLEMA: la orden quedaba "Pendiente de firma de contrato" en Likes tras firmar en el CRM. Causa 1: `create_order` usaba `digitalSignature: true` → Likes esperaba enviar SUS propios emails de firma y NO aceptaba el contrato subido por el CRM. Causa 2: el botón admin `POST /orders/{id}/contract/sign` solo marcaba signed=true, NO subía el contrato a Likes.
- FIX: `create_order` ahora usa `digitalSignature: false` (modo "subir contrato" → Likes da uploadURL para signedContract/signedTitularChange). `sign_contract` ahora dispara `_push_signed_contract_bg` (sube contrato firmado + cambio de titular a Likes). El flujo del cliente (/firmar-contrato) ya lo hacía.
- Solo backend. Órdenes creadas ANTES del fix (con digitalSignature true) quedan en modo firma digital de Likes; completar desde el panel ("Firma digital sin KYC" con emails) o recrear.

### Iteración 2026-06 (fork) — Firma con APROBACIÓN del admin antes de sincronizar con Likes
- Flujo pedido: cliente recibe email → firma en enlace → contrato firmado VISIBLE en el CRM → admin REVISA y APRUEBA → recién entonces se sube a Likes. Admin puede "volver a solicitar firma".
- `public_contract_sign`: al firmar el cliente NO sube a Likes; deja `signed=True, signApproved=False` (pendiente de aprobación). Log "PENDIENTE DE APROBACIÓN".
- Nuevo `POST /orders/{id}/approve-signature` (admin): valida que esté firmado, marca `signApproved=True/signApprovedAt` y dispara `_push_signed_contract_bg` (sube contrato + cambio de titular a Likes).
- `sign_contract` (botón Firmar admin directo): marca signed+signApproved y sube a Likes en un paso.
- `send-signature-email`: ahora genera token NUEVO y RESETEA la firma anterior (signed/signApproved false, $unset firma) → sirve de "Volver a solicitar firma".
- Orders.js: columna Contrato con 3 estados → "Contrato/Firmar/Enviar firma" (sin firmar), "⏳ Firmado · pendiente aprobar + Aprobar + Volver a solicitar" (firmado no aprobado), "✓ Firmado y aprobado". "Ver firmado" abre el PDF. data-testids: order-approve-, order-resign-, order-pending-approval-, order-approved-.
- Verificado por curl: cliente firma→signed/no aprobado (no sube a Likes); admin aprueba→signApproved + push. Solo backend+frontend, desplegar ambos.

### Iteración 2026-06 (fork) — DECISIÓN: firma digital de Likes SIN KYC (Opción A)
- Con digitalSignature:false la orden se auto-completaba al instante y el cambio de titular no alcanzaba a aplicarse. Con digitalSignature:true la orden espera firma y el cambio de titular SÍ funciona.
- Decisión del usuario: usar firma digital NATIVA de Likes SIN KYC (gratis, kyc:false). `create_order` ahora envía `{digitalSignature: True, kyc: False,...}`.
- PENDIENTE VERIFICAR EN VPS: (1) si Likes envía el enlace de firma automáticamente al email del cliente al crear la orden, o si requiere disparar un endpoint interno "Enviar firma digital" (capturar del panel si hace falta). (2) que el cambio de titular (PUT /draft-order-v2/lines) se aplique en este modo.
- El API público NO expone endpoint de envío de firma; si no es automático, habrá que capturar el interno del panel.

### Iteración 2026-06 (fork) — Correos profesionales + reflejo del contrato firmado de Likes
- Opción A confirmada funcionando (firma digital Likes sin KYC; el correo de firma de Likes llega a SPAM del cliente).
- NUEVO correo BIENVENIDA (`_send_welcome_roky`): al crear cliente en el CRM (`POST /customers`) se envía "Bienvenido a Roky Móvil" profesional con CTA al área de cliente.
- NUEVO correo CONTRATACIÓN EN CURSO (`_send_contratacion_en_curso`): al crear venta manual (`create_order`, likes_signature=True → "revisa SPAM, la firma la envía Likes") y en alta pública (`create_application`, likes_signature=False → enlace de firma propio). Recalca revisar SPAM/correo no deseado.
- REFLEJO DEL CONTRATO FIRMADO DE LIKES: `_fetch_likes_signed_contract(order)` descarga el `signedContract`/`contract` desde Likes (get_order_draft→downloadURL→download_document). Endpoint `GET /orders/{id}/signed-contract.pdf`. Frontend: botón "Contrato firmado (Likes)" en Orders para órdenes firmadas (api.openLikesSignedContract). El estado firmado lo detecta la reconciliación (SIGNED_ORDER_STATUSES).
- Verificado: create_customer 200 + dispara bienvenida; endpoints y sintaxis OK. Emails reales se validan en VPS (Resend rechaza dominios de prueba). Desplegar backend+frontend.

### Iteración 2026-06 (fork) — Sección Tarifas PRO (orden, búsqueda, sin duplicados, contador de clientes)
- CAUSAS detectadas: sync-catalog creaba nuevas con storefront=True (auto-publicaba TODO) y no dedupe; duplicados = semillas antiguas LK-MOB-* (sin likesProductId, precios viejos) coincidentes por nombre con las reales de Likes (con likesProductId).
- BACKEND: 
  - `sync-catalog`: nuevas tarifas ahora `storefront=False` (NO auto-publicar); matching ampliado (likesProductId → productId → nombre+familia) para no duplicar; NUNCA toca productName/marketingText/storefront de existentes (solo costPrice + vínculo).
  - `GET /tariffs`: añade `customerCount` (fiscalIds distintos en lines por productId/likesProductId/nombre).
  - `POST /tariffs/dedupe`: elimina duplicados por nombre+familia, conservando la vinculada a Likes/publicada/popular/editada.
  - `POST /tariffs/bulk-storefront {storefront,family}`: publica/oculta en bloque (reset de publicaciones).
- FRONTEND (Tariffs.js): búsqueda por nombre, orden por precio asc/desc, filtro "Publicadas (n)", botón "Ocultar todas", "Quitar duplicados", badge contador de clientes por tarjeta, familias Fiber="Fibra"/Fixed="Fijo" diferenciadas.
- Verificado en preview: /tariffs con customerCount 167→dedupe eliminó 8→159; UI con todos los controles (screenshot). Desplegar backend+frontend. El usuario debe pulsar "Quitar duplicados" y, si quiere, "Ocultar todas" para resetear publicaciones y publicar solo lo que elija.

### Iteración 2026-06 (fork) — Eliminar líneas y órdenes manualmente (limpieza de datos)
- Bug reportado: el resumen de rentabilidad en Tarifas sumaba TODO el catálogo (daba ~20.000€). FIX: totales = precio × customerCount (líneas activas) por tarifa; nota aclaratoria "sobre N líneas activas". (Tariffs.js)
- NUEVO borrado manual (solo CRM, no toca Likes): `DELETE /lines/{lineNumber}` (borra línea + subscriptions) y `DELETE /orders/{order_id}`. Requieren perms lines.manage / orders.manage. Log de evento. Nota: si existe en Likes, la línea reaparece al reconciliar.
- Frontend: Lines.js botón papelera por fila (line-delete-{n}) con confirm; Orders.js botón papelera por fila (order-delete-{orderId}) con confirm.
- Verificado por curl (DELETE línea y orden OK). Desplegar backend+frontend.

---
## 2026-07-30 · IBAN, tarjeta anclada y CRUD de facturas en perfil de cliente

**Contexto**: continuación tras arreglar el borrado de líneas/órdenes (405 en VPS → cambiado a POST porque Plesk/ModSecurity bloquea el método DELETE; primera funcionalidad de la app que usaba DELETE).

**Implementado (backend `server.py`)**:
- `POST /api/customers/{fiscalId}/billing` → guarda/edita `iban` y `paymentMethod` del cliente (perm `billing.manage`). El IBAN solo se almacena para consulta (el usuario lo introducirá manualmente en Stripe).
- `POST /api/invoices` → crea factura manual con múltiples conceptos (`items[]`), opcionalmente adjunta consumo por línea (`lineNumbers[]` → `_line_usage`). Totales: total (IVA incl.) = suma de `amount`; subtotal = total/1.21; IVA = total−subtotal. Envía email opcional.
- `POST /api/invoices/{id}/update` → edita factura NO pagada (conceptos, periodo, consumo, método, status). Bloquea 400 si `status=="paid"`.
- `POST /api/invoices/{id}/delete` (+ alias `DELETE`) → elimina factura NO pagada; 400 si pagada. Se usa POST por el bloqueo de DELETE del VPS.
- `POST /api/customers/{fiscalId}/send-card-link` → genera un enlace hosted de Stripe (Checkout modo suscripción, tarjeta) para que el CLIENTE introduzca su tarjeta; queda anclada a una suscripción mensual con primer cobro el día de facturación (`billingDay`, por defecto 5) vía `trial_end`. NO incluye cuota de alta (`include_setup_fee=False`). Importe = suma de líneas ACTIVE (fallbacks: cualquier línea con precio, o product de la suscripción). Envía el enlace por email al cliente.
- Helpers: `_invoice_totals`, `_consumption_for`, `_next_billing_day_ts`, parámetros `anchor_billing_day`/`include_setup_fee` en `_create_recurring_checkout`.

**Implementado (frontend `CustomerDetail.js`)**:
- Botón "Editar cobro" → diálogo IBAN + método de pago.
- Botón "Enviar enlace tarjeta" en cabecera → llama send-card-link, avisa por toast y abre el checkout.
- Sección Facturas: botón "Nueva factura" (diálogo con conceptos dinámicos + selección de líneas para consumo + total en vivo + envío por email), iconos por factura de reenviar (Mail), editar (Pencil, solo no pagadas) y eliminar (Trash2, solo no pagadas).

**Testing**: iteration_12.json → 100% backend (pytest 9/1 skip) y 100% frontend (Playwright). Sin issues críticos/menores. Nota: la factura PDF (`invoices.py`) ya renderizaba conceptos + consumo por línea + detalle de llamadas.

**Pendiente de despliegue en VPS** (cambió backend + frontend): Save to Github → git pull → yarn build → copiar build (conservar .htaccess) → restart goroky-api.service.

**Deuda técnica anotada por review** (no bloqueante): modularizar `server.py` (~4850 líneas) en routers; `InvoiceItemBody.quantity` se ignora en los totales (amount = total de línea).


---
## 2026-07-30 (b) · Marcar pagada, facturación mensual auto (día 5), descuentos y recordatorio de tarjeta

**Implementado (backend `server.py`)**:
- `POST /api/invoices/{id}/mark-paid` → marca factura como pagada manualmente (`paidManually`, `paidAt`, `paidBy`). Idempotente.
- **Facturación mensual automática**: `monthly_billing_job()` (cron diario 06:00 UTC, actúa solo el día `billingDay`=5). Emite la cuota mensual (kind=`recurring`, dedup por fiscalId+period) de cada cliente con líneas ACTIVE; si tiene tarjeta guardada, cobra off-session (PaymentIntent) y marca pagada. Omite clientes con suscripción Stripe activa (los cobra Stripe vía webhook). Trigger manual: `POST /api/billing/run-monthly`.
- **Descuentos**: `_invoice_totals` admite importes negativos; guard `total > 0` en crear/editar factura (400 si ≤0).
- **Recordatorio de tarjeta**: `card_reminder_job()` (cron diario 09:00 UTC). Reenvía el enlace de tarjeta a clientes con `cardLink.sentAt` que aún no la han añadido (`_has_card_on_file`), cada `CARD_REMINDER_DAYS` (3) hasta `CARD_REMINDER_MAX` (3) veces. `send-card-link` refactorizado a helper `_send_card_link` que persiste el seguimiento `cardLink`.

**Implementado (frontend `CustomerDetail.js`)**:
- Botón "marcar pagada" (check) en facturas pendientes.
- Botón "Añadir descuento" en el diálogo de factura (importe negativo); validación de total>0 en cliente.

**Testing**: iteration_13.json → 100% backend (pytest 8/8) y 100% frontend. Sin issues.

**Config (env opcional)**: `CARD_REMINDER_INTERVAL_DAYS` (3), `CARD_REMINDER_MAX` (3). Día de facturación = `billingDay` en app_settings (5).

**Pendiente despliegue VPS** (backend + frontend): Save to Github → git pull → yarn build → copiar build (conservar .htaccess) → restart goroky-api.service.


---
## 2026-07-30 (c) · Barra de consumo en factura, reintento de cobro y sync Stripe

**Implementado (backend)**:
- **Barra de consumo GB** en `invoices.py`: en "Detalle de consumo por línea" dibuja una barra usados/totales ("22.5 GB de 30 GB · 75%"); azul, naranja si ≥85%. `_line_usage` ahora expone `usedGB` y `totalGB`.
- **Reintento de cobro**: `monthly_billing_job` marca la factura `chargeStatus="failed"` + `chargeAttempts` + `nextRetryAt` cuando el cobro con tarjeta falla. Nuevo `retry_failed_charges_job()` (cron diario 07:00 UTC) reintenta cada `CHARGE_RETRY_DAYS` (3) hasta `CHARGE_RETRY_MAX` (3); al agotar marca `chargeStatus="gaveup"`. Trigger manual `POST /api/billing/retry-charges`.
- **Sync Stripe**: `POST /api/billing/sync-stripe-customers` crea/enlaza un `stripe.Customer` por cada cliente del CRM (busca por email para no duplicar, guarda `stripeCustomerId`, actualiza nombre/email si ya existe). Devuelve {total, created, linked, updated, errors}. Validado en preview: 27 clientes → 22 creados, 5 actualizados, 0 errores.

**Implementado (frontend `Billing.js` / página Cobros)**: botones "Sincronizar clientes con Stripe", "Facturación mensual ahora" (POST run-monthly), "Reintentar cobros" (POST retry-charges).

**Config (env opcional)**: `CHARGE_RETRY_INTERVAL_DAYS` (3), `CHARGE_RETRY_MAX` (3).

**Testing**: self-test — sync/retry por curl (Stripe real), barra GB verificada visualmente (PDF renderizado), botones por screenshot. Endpoints anteriores (iteration_13) al 100%.

**Pendiente despliegue VPS** (backend + frontend): Save to Github → git pull → yarn build → copiar build (conservar .htaccess) → restart goroky-api.service.


---
## 2026-07-30 (d) · Semáforo de cobro y "Cobrar ahora"

**Implementado (backend)**:
- `GET /api/billing/payment-status`: semáforo por cliente. Estados: `card` (tarjeta activa), `sepa` (SEPA/IBAN), `pending` (enlace enviado sin completar), `none` (sin método). Devuelve `{customers[], counts, failed}`; ordena rojo→ámbar→sepa→verde y marca `hasFailed` (facturas pendientes con chargeStatus failed/gaveup).
- `POST /api/invoices/{id}/charge`: cobra al instante una factura concreta con la tarjeta guardada (off-session). 400 si ya pagada o sin tarjeta; 402 si la tarjeta es rechazada (actualiza chargeStatus/attempts).

**Implementado (frontend)**:
- `Billing.js` (Cobros): sección "Estado de cobro por cliente" con leyenda de conteos, dot de color por cliente, enlace a la ficha, columna línea activa y botón "Enviar/Reenviar tarjeta".
- `CustomerDetail.js`: botón "Cobrar ahora" (tarjeta) en facturas pendientes; icono en rojo si el último cobro falló.

**Testing**: self-test — payment-status y charge por curl; semáforo verificado por screenshot (27 clientes, leyenda 0/10/0/17). Nota: hubo un fallo de rules-of-hooks (useState tras return temprano) que se corrigió moviendo el estado al bloque superior.

**Pendiente despliegue VPS** (backend + frontend): Save to Github → git pull → yarn build → copiar build (conservar .htaccess) → restart goroky-api.service.


---
## 2026-07-30 (e) · Cobro masivo

- Backend `POST /api/billing/charge-all-pending`: cobra de una vez todas las facturas `status=pending` de clientes con tarjeta guardada (off-session, cachea el pm por cliente). Devuelve {total, charged, failed, skipped}. Validado: 39 pendientes → 39 skipped (sin tarjeta en preview).
- Frontend `Billing.js`: botón "Cobrar pendientes" (con confirmación) en la barra de Cobros.
- Pendiente despliegue VPS (backend + frontend).


---
## 2026-07-30 (f) · Rediseño profesional de la factura PDF

- `invoices.py` reescrito con **Platypus** (flujo, sin solapamientos). Cabecera con **logo oficial** (`backend/assets/goroky_logo.png`) + bloque emisor; FACTURAR A + meta (nº, emisión, venc., periodo, sello PAGADA); tabla de conceptos (cabecera oscura, filas alternas, soporta descuentos); PAGO (método + IBAN) + totales (Base/IVA/TOTAL azul); detalle de consumo por línea con barra de datos y tabla de llamadas; **página 2 de Aviso Legal** con el texto legal EXACTO facilitado por el usuario (operadores XFERA/MASMEDIA, datos personales privacy@goroky.com, reclamaciones SETID/Juntas Arbitrales, impago).
- `GET /invoices/{id}/pdf` enriquece con el IBAN del cliente si falta.
- Verificado: PDF válido HTTP 200, render revisado (2 páginas, sin solapamientos).
- Despliegue: solo backend → Save to Github + `git pull` + `systemctl restart goroky-api.service`.


---
## 2026-07-30 (g) · Fix duplicado de cliente por NIE + PVP con IVA en cobros
- **Causa duplicado**: el fiscalId se guardaba sin normalizar; un NIE con distinta caja/espacios (ej. x1234567l vs X1234567L) no coincidia y creaba un cliente nuevo. Fix: helper `_norm_fiscal` (mayus, sin espacios/guiones) aplicado en create_application, create_customer (lookup case-insensitive) y create_order. `import re` anadido.
- **Eliminar duplicado**: nuevo `DELETE /customers/{fiscalId}` + `POST /customers/{fiscalId}/delete` (bloquea si tiene lineas ACTIVE). Boton "Eliminar cliente" en CustomerDetail header.
- **PVP con IVA**: `_resolve_monthly` y `monthly_billing_job` ahora usan el PVP de la tarifa (con IVA, = catalogo publico) via `_contract_price(productId, fallback)`, no el precio base de la linea. Verificado en Stripe.
- **Enlace tarjeta**: importe manual opcional (prompt) via SendCardLinkBody.amount/productName.
- **Fix live**: `_ensure_stripe_customer` verifica/recrea el Customer por modo (test/live); validacion de sk_/pk_ al guardar claves; sync resiliente.
- Pendiente investigar: orden TV en Likes queda "pendiente de configurar servicios" (activacion lado Likes).



---
## 2026-07-30 (h) · Facturación prorrateada VENCIDA + enlace de tarjeta modo "guardar tarjeta" (sin trial)
- **Problema**: el enlace de tarjeta (Checkout modo suscripción con `trial_end`) mostraba "30 días gratis, luego 9€" y en la fecha ancla cobraba la cuota COMPLETA (nunca prorrateaba). El usuario quería: no cobrar la cuota hoy, guardar la tarjeta, y cobrar el día 5 en modo VENCIDO con prorrateo del primer mes.
- **Modelo confirmado por el usuario**: (1) Enlace = guardar tarjeta, 0€ de cuota hoy. (2) Cobro el día 5 de cada mes en modo VENCIDO (mes anterior ya consumido). (3) 1er cobro = parte proporcional de los días disfrutados (alta 30 jul → 5 ago cobra 9€×2/31≈0,58€; 5 sep cobra agosto completo 9€). (4) Envío de SIM física (8€ pen / 10€ islas) se cobra AL INSTANTE al guardar la tarjeta; eSIM = 0€ hoy.
- **Backend (`server.py`)**:
  - `_create_recurring_checkout` REESCRITO: ya NO crea suscripción ni trial. Si hay envío de SIM física pendiente (`shipping_now`>0) → Checkout `mode=payment` que cobra el envío Y guarda la tarjeta (`payment_intent_data.setup_future_usage=off_session`). eSIM/sin envío → `mode=setup` (0€ hoy, solo guarda tarjeta). Metadata incluye monthly/productName/shippingNow.
  - Nuevo `_on_card_saved(obj)` (webhook `checkout.session.completed` para modos setup/payment de card-save): recupera el PM del SetupIntent/PaymentIntent, lo fija como `default_payment_method` del Customer, guarda `customer.recurring={method,last4,savedPm}` + `paymentMethod=CARD` + `cardLink.done`, si hubo envío crea factura de servicio "Envío de SIM" pagada y marca `order.shippingCharged=True`, marca solicitud pagada y auto-aprueba (Likes) si procede.
  - `monthly_billing_job` REESCRITO a modo VENCIDO: factura el MES ANTERIOR. Helper `_arrears_line_amount(price, activation, now)` + `_prev_month_bounds` + `_parse_dt`: activada antes del mes anterior → cuota completa; activada dentro del mes anterior → prorrateo desde activación a fin de mes; activada en el mes actual → 0 (aún no consumió, se omite). Dedup por `billingRunKey`=YYYY-MM. Item con detail "Parte proporcional · N días de {mes}" o "Cuota mensual · {mes}".
  - `_pending_shipping_fee(customer)`: 8/10€ si hay orden `simType=physical` sin `shippingCharged`; 0 en otro caso. Usado por send-card-link y admin billing-checkout.
  - `_create_invoice(first=True)` ya NO añade cuota prorrateada ni envío (la 1ª factura del alta es un registro sin cargos; el prorrateo lo hace el job del día 5 y el envío el checkout). No se envía email si total=0.
  - `_get_saved_pm` y `_has_card_on_file` reconocen `recurring.savedPm` (tarjeta guardada sin suscripción).
  - `public_recurring_checkout` calcula `shipping_now` desde `application.simType`; `admin_recurring_checkout` y `send_card_link` desde `_pending_shipping_fee`.
- **Verificado**: iteration_14.json → 100% backend (7/7). send-card-link eSIM → mode=setup amount_total=None; con orden física → mode=payment 8€ + guarda tarjeta; run-monthly VENCIDO con prorrateo exacto (2 días → 0,58/0,60€; línea antigua → cuota completa; línea del mes actual → omitida); webhook con firma inválida → 400.
- ⚠️ **Migración de clientes legacy**: los clientes que añadieron tarjeta con el flujo ANTIGUO tienen `recurring.stripeSubscriptionId` y Stripe seguirá cobrándoles la cuota completa en la fecha ancla (el job del día 5 los omite). Para pasarlos al nuevo modelo prorrateado hay que cancelar esas suscripciones en Stripe y reenviarles el nuevo enlace de tarjeta.
- **Pendiente despliegue VPS** (solo backend): Save to Github → git pull → `systemctl restart goroky-api.service`. Configurar en Stripe el webhook `checkout.session.completed` apuntando a `/api/stripe/webhook` (ya existía). Tras desplegar, verificar con una tarjeta de prueba que el enlace guarda la tarjeta sin cobrar cuota.

---
## 2026-07-30 (i) · Carrusel de banners del inicio gestionable desde el panel + fix alta TV
- **Fix alta TV en Likes** (`likes_sync.py` + `server.py`): (1) `sync_alta_to_likes` ahora es IDEMPOTENTE al crear el cliente — si Likes devuelve error (p.ej. "el cliente ya existe") NO aborta, continúa a signupv2 (igual que create_order). (2) El mensaje de error ahora muestra el detalle real de Likes (última línea del log), no solo el código. (3) **TV**: `_products_payload` y `create_order` envían `lineNumber = email del cliente` (Likes lo exige como email de suscripción) y SIN `portability` — antes iba vacío → "EMAIL PARA SUBSCRIPCIÓN DE TV INVÁLIDO". Formato según ejemplo oficial: `{"family":"TV","productId":"…","lineNumber":"cliente@email.com"}`. ⚠️ El cliente debe tener email válido. No validable en preview (Likes MOCK); validar en VPS.
- **Carrusel de banners del inicio (NUEVO, gestionable desde admin)**:
  - Backend: `DEFAULT_SITE_CONTENT["heroBanners"] = []` ([{url, link, active}]). Nuevo endpoint `POST /api/admin/site-content/upload-banner` {imageData(dataURL)} → guarda con kind "promo" y devuelve `{url: /api/public/promo-image/{id}}` (servido por el endpoint público existente). El PUT de site-content ya persiste heroBanners (shallow $set).
  - Frontend público (`PublicCatalog.js`): si hay banners activos, el inicio muestra un **carrusel de banners a pantalla completa (solo imagen, sin texto encima)**, cuadrado 1:1, rounded-[2rem], auto-rotación 4,5s, puntitos, imagen clicable (link opcional) + 2 CTAs (Ver tarifas / Comprobar fibra). Si NO hay banners, se muestra el hero por defecto (texto + carrusel de fotos). Helper `imgSrc` prefija REACT_APP_BACKEND_URL a URLs `/api/...`.
  - Frontend admin (`SiteContent.js` → "Contenido web"): tarjeta "Banners del inicio (carrusel)" con **Subir imagen** (file→dataURL→upload-banner) o **Por URL**, vista previa, campo enlace opcional, checkbox Activo, reordenar (▲▼) y eliminar. Se guarda con "Guardar cambios".
  - Verificado: carrusel público por screenshot (banner GoRoky a pantalla completa, moderno); upload-banner por curl (devuelve URL, imagen servida 200); site-content público devuelve heroBanners. Se sembraron los 4 banners de GoRoky del usuario como punto de partida (los gestiona desde el panel).
- **Despliegue VPS** (backend + FRONTEND): Save to Github → git pull → `cd frontend && yarn build` → copiar build (conservar .htaccess) → `systemctl restart goroky-api.service`.

---
## 2026-07-30 (j) · Franja "Red y partners" (logos) gestionable desde el panel
- Backend: `DEFAULT_SITE_CONTENT["partners"] = []` ([{name, logo, active}]). Reutiliza el endpoint `POST /api/admin/site-content/upload-banner` para subir logos (devuelve URL servida).
- Frontend público (`PublicCatalog.js`): nueva sección `partners-section` justo antes del footer — franja de logos centrada, grayscale + opacity que pasan a color en hover, `object-contain`, título "Navegamos con la mejor red". Solo se muestra si hay partners activos.
- Frontend admin (`SiteContent.js` → "Contenido web"): tarjeta "Red y partners (logos)" con Subir logo / nombre / activo / eliminar. Se guarda con "Guardar cambios".
- Sembrado el logo de Yoigo del usuario. Verificado: sección en DOM, partners en /api/public/site-content, logo sirve 200. Requiere rebuild de frontend al desplegar en VPS.

---
## 2026-07-30 (k) · Partners +Media/Orange + sección "App móvil" con mockup
- Partners: añadidos Orange y +Media junto a Yoigo. Como son JPEG con fondo de color, la franja se cambió a "chips" (tarjetas blancas redondeadas, en color, hover lift) en lugar de grayscale, para que se vean limpios. Gestionable desde admin → Contenido web → Red y partners.
- NUEVA sección "App móvil" en el home (`PublicCatalog.js`, id="app", data-testid="app-section"): fondo oscuro #05070D con luces azul/naranja (blur), patrón de puntos sutil, glass badge, titular "Controla toda tu línea desde tu propia aplicación" (palabra "aplicación" con gradiente azul→naranja), lista de features con checks, CTA "Acceder a Mi cuenta" (→ /login) + aviso "App iOS/Android próximamente", y mockup de móvil FLOTANTE (animación y-loop framer-motion) con glow. Insertada antes del marquee de ciudades.
- Mockup generado con IA (Gemini nano banana): smartphone mostrando la app self-care de telecom (anillo 45GB, factura 9€, líneas) con el LOGO real de GoRoky en la cabecera. URL estática hardcodeada en `APP_MOCKUP`.
- Verificado: compila OK, sección+mockup en DOM, imagen carga HTTP 200. (El screenshot tool resetea scroll y no permite capturar la sección; validación por DOM/curl.) Requiere rebuild de frontend al desplegar.

---
## 2026-08-01 · "Te llamamos" (callback) + menú Llamadas + fixes web
- Mockup app: regenerado con FONDO OSCURO (sin cuadritos de transparencia JPEG) + logo GoRoky. Sección "App móvil" arreglada: era un bug de `whileInView` (opacity 0) que la ocultaba → cambiado a `animate` en montaje. APP_MOCKUP = imagen d9a6...jpeg.
- Partners: revertido al estilo grayscale→color en hover/focus/active (el usuario lo prefería así). Orange, Yoigo, +Media.
- NUEVO "Te llamamos": botón bajo cada "Contratar" (`callback-<productId>`) → diálogo (nombre, apellido, teléfono) → POST /api/public/callback (colección callback_requests). Backend: public_callback, admin_callbacks (GET), admin_callback_status/delete (POST). Panel admin: nuevo menú "Llamadas" (/app/callbacks, perm solicitudes.manage) con tabla producto/nombre/apellido/teléfono, marcar Atendida/Reabrir y eliminar. Página /app/frontend/src/pages/admin/Callbacks.js.
- Verificado: backend por curl (crear/listar/toggle/delete) + testing_agent frontend E2E 100% (iteration_15.json): 26 botones, diálogo, envío con toast, solicitud visible en panel con producto, toggle y delete OK.
- Requiere rebuild de frontend + deploy backend en VPS.

---
## 2026-08-02 · Facturación estilo Likes (100% idéntica) + generación día 1 / cobro día 5
- Requisito: facturas del CRM idénticas a las que emite Likes (mismo formato y datos por cliente). TV a precio completo, resto prorrateado por días. Emitir día 1 (mes vencido), enviar masivo por email, cobrar día 5.
- Backend (server.py):
  - `_build_month_invoice(cust, lines, now, p_start, p_end, period, run_key)`: TV = precio completo (NO prorratea); resto = `_arrears_line_amount` (prorrateo por días activación→fin de mes). Ítems: TV detalle=email suscripción, móvil detalle=número, + fila "Consumo extra" (suma de price de CDRs). Detalle de consumo por línea via `_build_line_consumption` (trae CDRs de Likes `get_line_cdrs`, filtra por periodo, agrega DATA). Totales `_invoice_totals` → base = total/1.21 (idéntico a Likes).
  - `monthly_invoicing_job` (día 1, `invoiceDay`): GENERA + envía email, no cobra. `monthly_billing_job` (día 5, `billingDay`): COBRA las facturas ya emitidas del mes (si no existen, las genera al vuelo). Scheduler: invoicing CronTrigger(hour=5) + billing hour=6 (chequean el día dentro).
  - Endpoints: `POST /api/billing/generate-invoices` {sendEmail}, `POST /api/billing/send-invoices` {runKey,onlyPending}, `POST /api/billing/run-monthly` (cobro).
- invoices.py: página "Detalle de consumo" rehecha con columnas EXACTAS de Likes (FECHA·HORA·TIPO·DESTINO·TRÁFICO·NÚMERO DESTINO·COSTE), llamadas individuales + fila Datos agregada, formato MB→GB (decimal). Helpers `_split_dt`, `_cdr_type`, `_fmt_bytes`, `_fmt_traffic`, estilos cellS/cellRS.
- Frontend Billing.js: botones "Generar facturas del mes" (azul), "Enviar facturas por email", y "Cobrar mes (día 5)".
- Verificado: prueba end-to-end → TV 9,00 completa, móvil 6,07 (15,67×12/31), consumo extra 0,12, base 12,55 + IVA 2,64 = total 15,19; PDF analizado = idéntico a la factura Likes de ejemplo (cabecera, FACTURAR A, ítems, totales, página consumo con GB, páginas legales). CDR fields reales de Likes confirmados por OpenAPI.
- Pendiente: IVR Zadarma (en pausa, esperando API key/secret del usuario). Requiere rebuild frontend + deploy backend en VPS.

### Iteración 2026-06 (fork) — Fix alta de FIBRA en Likes (signupv2)
- **Bug**: alta de fibra desde la tienda pública fallaba con `POST /signupv2 ERROR: HTTP 400 {"message":"NUMERO CONTACTO INSTALACIÓN INVALIDO: undefined"}`. El cliente se creaba OK pero la orden de fibra no.
- **Causa raíz** (confirmada con `backend/likes_openapi.json`): el producto Fiber de `/signupv2` requiere `coverage` + `installationContactName`/`installationContactPhone`. El flujo público NUNCA capturaba ni enviaba el objeto de cobertura, y el payload de fibra no incluía el teléfono/nombre de contacto de instalación → Likes recibía `undefined`.
- **Fix (full-stack)**:
  1. `CoverageChecker` ya emitía `onResult(ok, data)`; `SignupWizard.js` ahora guarda `coverage` (data.coverage) y lo envía en `POST /public/applications` (solo fibra).
  2. `ApplicationCreate` + `create_application`: nuevo campo `coverage` (dict) que se persiste en la solicitud (solo family=Fiber).
  3. `sign_application` ya copiaba `coverage: app_doc.get('coverage')` a la orden.
  4. `likes_sync._products_payload(order, pid, email, customer)`: para Fiber añade `coverage`, `installationContactName` (nombre+apellidos del cliente) e `installationContactPhone` (customer.contactPhone). Helper `_installation_contact()`.
  5. Alta manual admin (`create_order` + `OrderCreate.coverage`): misma lógica para fibra.
- Verificado end-to-end en preview: la solicitud pública de fibra almacena el objeto coverage; el payload signupv2 construido incluye coverage + installationContact*. ⚠️ La llamada REAL a Likes es MOCK en preview (IP no autorizada) → validar el alta real en el VPS.

### Iteración 2026-06 (fork) — Rediseño hero + partners + sync contenido a producción
- **Problema real "no se ven los cambios"**: NO era despliegue ni caché (confirmado: servidor entrega `main.188feb73.js`, sin CDN). Los banners/partners se guardan en `db.site_content` (CMS) y la BD de PRODUCCIÓN estaba vacía de ese contenido (solo estaba en la BD del preview).
- **Fix contenido**: `backend/seed_site_content.py` + `backend/site_content_export.json` — script idempotente que sincroniza el contenido del CMS (4 heroBanners + 3 partners + hero/footer/plans/trust/cities) a la BD de producción. Ejecutar una vez en el VPS: `cd /opt/goroky/backend && python3 seed_site_content.py`. Imágenes en CDN público (200 OK).
- **Rediseño hero** (`PublicCatalog.js`): eliminado el banner cuadrado centrado (feo). Ahora hero de 2 columnas SIEMPRE: textos a la IZQUIERDA (badge, título, subtítulo, CTAs, trust) + banner a la DERECHA (tarjeta `aspect-square` si hay banners subidos; si no, carrusel `HERO_SLIDES` `aspect-[4/5]`). `heroImages`/`hasBanners` computados; banner clicable (openBanner) si tiene link.
- **Partners a color**: logos ya no en grayscale/opacity-60 → full color, `h-14 sm:h-16`, hover scale.
- Verificado en preview (screenshot): hero 2 columnas correcto (texto izq + banner der). ⚠️ Cambios de FRONTEND → requieren `yarn build` + deploy en VPS para verse en a.rokymovil.com.

### Iteración 2026-06 (fork) — Optimización imágenes + menú "Te llamamos" (DESPLEGADO Y VERIFICADO POR USUARIO)
- **Banners optimizados**: los 4 heroBanners eran PNG de ~2,4 MB c/u (~9,5 MB portada) → convertidos a WebP 1000px q82 (~140-200 KB c/u, −92%). Guardados en `frontend/public/banners/banner{1..4}.webp` (se sirven same-origin, sin CDN externo). `imgSrc` ya NO antepone BACKEND a rutas `/banners/` (relativas → resuelven al origen del sitio). URLs actualizadas en BD preview + `site_content_export.json`.
- **Precarga + mode="wait"** en el carrusel del hero → sin parpadeo ni banners superpuestos.
- **Menú "Te llamamos"**: nuevo item en nav PC (`header-callback-btn`, con icono PhoneCall) y menú móvil (`mobile-callback-btn`). Helper `openCallback()` abre el MISMO modal del catálogo (`cbProduct={general:true}`); DialogDescription condicional (general vs producto). POST /public/callback → vista admin "Llamadas".
- **Deploy VPS**: git pull + yarn build + copy build/ + restart goroky-api + `cd backend && venv/bin/python seed_site_content.py` (venv en `/opt/goroky/backend/venv`). Usuario confirmó "funciona super".

### Iteración 2026-06 (fork) — 5 fixes (contratación blank + accesos cliente) [testing_agent iter16: 100%]
- **Fix pantalla en blanco "Nueva contratación"** (`admin/Orders.js`): `p.price.toFixed()` crasheaba si una tarifa (importada de Likes sin PVP) tenía price null → `Number(p.price||0).toFixed(2)`.
- **Banner "Instalar app" centrado** (`InstallPrompt.js`): de `left-1/2 -translate-x-1/2` a `inset-x-3 mx-auto max-w-[520px]` (centrado robusto sin transform).
- **Botón "Suspender" solo admin** (`LinePanel.js`): `toggle-block-btn` envuelto en `{canSupport && (...)}` → oculto para el cliente en /portal/lines/{n}, visible para admin en /app/lines/{n}.
- **Botón "Cambiar" del cliente** (`ClientDashboard.js`): `change-pack-{n}` ahora muestra toast "Para realizar cambios en tu línea contacta con soporte: soporte@goroky.com" (ya no abre cambio de tarifa).
- **"Enviar accesos" súper admin** (backend `POST /api/admin/app-users/{uid}/send-access` + `AppUsers.js` botón `send-access-{id}`): genera contraseña NUEVA, la hashea, invalida la anterior (sessionEpoch++) y reenvía el correo de credenciales (`_send_app_credentials`, mismo template: App URL + Usuario + Contraseña). ⚠️ El enlace del correo usa `FRONTEND_URL` → en el VPS debe ser `https://rokymovil.com` para que diga la URL correcta.
- Verificado por testing_agent (iter16): backend 4/4 pytest, frontend 5/5. Test creds: admin@goroky.com / cliente@goroky.com (Cliente2026!, restaurada).


### Iteración 2026-06 (fork) — "Pagar cuenta" público (pago de facturas sin login) [testing_agent iter17: 100%]
- **Pedido del usuario**: botón "Pagar cuenta" en la web principal → el cliente introduce su DNI/CIF/Pasaporte o nº de línea → ve el importe pendiente de sus facturas → paga por Stripe → el admin ve los pagos recibidos.
- **Backend (ya existía, verificado)**: `POST /api/public/account/lookup` {query} → resuelve cliente por fiscalId o lineNumber (`_resolve_customer_by_query`) y devuelve {fiscalId, name, pendingTotal, count, invoices[]} (facturas `status:"pending"`). `POST /api/public/account/checkout` {query, origin_url} → Stripe Checkout modo `payment` por el total pendiente (metadata kind=`public_account`, invoice_ids[]). `GET /api/admin/payments` → pagos exitosos (payment_transactions `payment_status:"paid"`).
- **Backend (añadido)**: el webhook `checkout.session.completed` ahora marca como pagadas TODAS las facturas del array `invoice_ids` cuando `kind==public_account` (antes solo el fallback del polling `/payments/status` lo hacía; ahora es robusto aunque el usuario cierre la pestaña).
- **Frontend (NUEVO)**: página pública `pages/public/PayBill.js` en ruta `/pagar-cuenta` (data-testid `paybill-page`): input `paybill-query`, botón `paybill-lookup`, tarjeta `paybill-result` (saludo + `paybill-total` + lista `paybill-inv-{i}`), botón `paybill-pay` (redirige a Stripe con `window.location.href`), estado "¡Estás al día!" si no hay deuda (`paybill-uptodate`). Estética marca (azul #015EEF, naranja #FF7A00).
- **Frontend (cableado)**: botón "Pagar cuenta" en el header de `PublicCatalog.js` desktop (`header-paybill-btn`) y móvil (`mobile-paybill-btn`) → `/pagar-cuenta`. Panel admin `Payments.js` (ya existía pero NO estaba enrutado): añadida ruta `/app/payments` (perm `billing.manage`) en `App.js` + ítem nav "Pagos recibidos" (`nav-pagos`, icono CreditCard) en `AdminLayout.js`. `PaymentResult.js`: soporta usuario anónimo (botón "Volver al inicio" → `/`) y mensaje de éxito adecuado para pago múltiple ("Tus N factura(s) han quedado marcadas como pagadas").
- **Verificado (testing_agent iter17, 100% backend + frontend, 0 issues)**: lookup DNI 12345678A → Juan, 352.42 €, 12 facturas; lookup por nº de línea → mismo cliente; NOEXISTE999 → 404 + toast; `paybill-pay` redirige a checkout.stripe.com real (test); admin login OK, "Pagos recibidos" carga (estado vacío 0.00 €). Deuda técnica anotada (no bloqueante): server.py >2800 líneas (modularizar); PublicCatalog.js grande.
- **DESPLIEGUE VPS** (cambió backend + frontend): `cd /opt/goroky && git pull && cd frontend && NODE_OPTIONS=--max-old-space-size=2048 yarn build && rm -rf /var/www/vhosts/rokymovil.com/a.rokymovil.com/* && cp -r build/* /var/www/vhosts/rokymovil.com/a.rokymovil.com/ && sudo systemctl restart goroky-api.service` (conservar `.htaccess` SPA). Config Stripe (test/live) y webhook `/api/billing/webhook` (o `/api/stripe/webhook`) desde Ajustes.


### Iteración 2026-06 (fork) — Monitor del servidor (solo super admin) [testing_agent iter18+19: 100%]
- **Pedido del usuario**: función en el menú, visible SOLO para él como admin, para monitorear el servidor: CPU/RAM/disco/uptime, servicios del sistema, integraciones, qué dominio consume más recursos (detección de ataques web), log de modificaciones de archivos de todos los dominios, acceso al panel de Plesk, consumo/estado de bases de datos (MongoDB + MySQL/MariaDB, solo lectura), y todos los servicios de sus apps del VPS (tramilex, goroky, ingresoqr, gym24, mvg) + puertos.
- **Restricción de acceso**: `require_superadmin` (backend) permite solo si `role==admin` Y email ∈ `MONITOR_ADMIN_EMAILS`/`ADMIN_EMAIL`. En preview ADMIN_EMAIL=admin@goroky.com; en VPS = soporte@goroky.com → solo ese email ve el monitor. Nav condicional: `GET /api/admin/monitor/access` → `AdminLayout` muestra el ítem "Monitor servidor" (nav-monitor) solo si allowed.
- **Backend nuevos módulos**: `server_monitor.py` (psutil: cpu/mem/swap/disco/uptime/red/top procesos; `service_status` systemd; `domain_traffic` parsea access logs por vhost → peticiones/errores/top IPs + heurística de ataque; `domain_disk_usage` (du por dominio); `recent_file_changes` escáner de mtimes en vhosts). `db_monitor.py` (`mysql_stats` vía pymysql solo-lectura: tamaños de BDs por information_schema + estado global; auto-detecta clave root de Plesk en `/etc/psa/.psa.shadow`; `app_services` agrupa systemd por app; `listening_ports` vía ss/netstat). `plesk_client.py` (API REST v2: `list_domains`, `cli_call`, `domain_info`, `login_link` de un solo uso; auth X-API-Key contra https://127.0.0.1:8443).
- **Endpoints** (`/api/admin/monitor/*`, todos require_superadmin): `access`, `system` (métricas+servicios+integraciones+mongo ping), `databases` (MongoDB en vivo vía motor: listDatabases+serverStatus + MySQL), `services` (apps+running+puertos), `domains` (tráfico+disco), `file-changes?hours=`, `plesk/domains`, `plesk/login-link`, `plesk/config` GET/PUT (guarda en app_settings `_id:"monitor"`, enmascara pleskApiKey y mysqlPassword; incluye appKeywords).
- **Frontend**: `pages/admin/ServerMonitor.js` (ruta `/app/monitor`), 6 pestañas: Sistema (gauges + discos + servicios + integraciones + top procesos, auto-refresh 5s), Bases de datos (tarjetas MongoDB/MySQL), Servicios & Apps (tarjeta por app tramilex/goroky/ingresoqr/gym24/mvg + servicios activos + puertos), Dominios & Ataques, Cambios de archivos (selector de horas), Plesk & MySQL (config API key Plesk + credenciales MySQL + "Abrir panel de Plesk"). data-testids: monitor-page, monitor-tab-{system,databases,services,domains,files,plesk}, gauge-*, db-mongo, db-mysql, app-{kw}, port-{i}, plesk-host, plesk-apikey, mysql-host/port/user/pw, plesk-save, plesk-open-panel.
- **Comportamiento en preview** (esperado): MongoDB SÍ da datos reales (v7.0.40); MySQL/systemd/logs/vhosts/Plesk degradan con `available:false` + nota (no rompen). En el VPS mostrarán datos reales.
- **Dependencias nuevas**: `psutil`, `pymysql` (en requirements.txt). ⚠️ Tras cada `pip freeze` reaparece la línea `litellm @ https://...whl` que hay que BORRAR de requirements.txt (choca con emergentintegrations en el VPS) — ya eliminada.
- **DESPLIEGUE VPS** (cambió backend + frontend): `cd /opt/goroky && git pull && cd backend && venv/bin/pip install psutil pymysql && cd ../frontend && NODE_OPTIONS=--max-old-space-size=2048 yarn build && rm -rf /var/www/vhosts/rokymovil.com/a.rokymovil.com/* && cp -r build/* /var/www/vhosts/rokymovil.com/a.rokymovil.com/ && sudo systemctl restart goroky-api.service`.
  - ⚠️ **Permisos**: para leer logs/disco de `/var/www/vhosts`, `systemctl`, `ss` y `/etc/psa/.psa.shadow` (clave MySQL root de Plesk), el servicio `goroky-api.service` debe ejecutarse como **root** (o con ACLs). Si no, esas secciones degradan a "no disponible".
  - **Plesk API key**: generar en el VPS con `curl -k -X POST --user 'admin:CLAVE' -d '{}' "https://127.0.0.1:8443/api/v2/auth/keys"` → pegar la `key` en la pestaña "Plesk & MySQL".
  - **MongoDB prod**: `listDatabases`/`serverStatus` requieren que el usuario de Mongo tenga rol de lectura/monitor; si falla, la tarjeta MongoDB mostrará una nota.

### Iteración 2026-06 (fork) — Monitor: motivos del ataque + abrir archivo en Plesk
- **Detalle "posible ataque"** (`server_monitor.domain_traffic`): ahora devuelve `reasons[]` (por qué), `severity` (ok/medium/high), `notFound`, `sensitivePaths[]`. Heurísticas: IP que concentra >40% y >300 hits (fuerza bruta/DoS), tasa de errores >50%, 404 >40% (escáner), y >20 peticiones a rutas sensibles (regex `_SENSITIVE`: wp-login.php, xmlrpc.php, /.env, /.git, /phpmyadmin, /administrator, shells, /vendor, etc.). Verificado por unit test (evil.com → high + 4 motivos; normal.com → ok).
- **Frontend** (pestaña Dominios & Ataques): fila clicable que expande (`traffic-detail-{i}`) mostrando motivos, Top IPs, rutas más pedidas, códigos de estado y rutas sensibles. Badge "Ataque probable" (high, rojo) / "Posible ataque · ver" (medium, ámbar). data-testid `attack-{i}`.
- **Abrir archivo en Plesk** (`POST /api/admin/monitor/plesk/file-link` {domain, path}): resuelve el id del dominio vía `list_domains` y construye la URL del Administrador de Archivos `{{host}}/smb/file-manager/list/domainId/{{id}}?currentDir=<carpeta url-encoded>` (carpeta = dirname del archivo, relativa al home del dominio quitando el prefijo `<dominio>/`). Botón "Revisar en Plesk" (`change-plesk-{i}`) en cada fila de Cambios de archivos → abre esa carpeta en Plesk. Sin Plesk configurado → 503 (toast).
- ⚠️ Ambas cosas solo se validan visualmente en el VPS (preview no tiene logs/vhosts/Plesk). Lógica backend verificada por unit test + curl; frontend compila limpio.
- **Plesk API key generada por el usuario** (HTTP 201): `ac40752e-...` — NO se guarda en el repositorio (opción segura); el usuario la pega en la web (pestaña "Plesk & MySQL" → Guardar y probar) o vía env `PLESK_API_KEY` en el `.env` del VPS. Contraseña de Plesk del usuario: `admin` / `Ed$$2526759` (doble $).


### Iteración 2026-06 (fork) — Dar acceso a la app a clientes de Likes con servicio activo
- **Pedido**: los clientes registrados en Likes con servicio activo deben poder recibir acceso a la app de GoRoky.
- **Arquitectura existente reutilizada**: customers (fiscalId+email) ← lines (status ACTIVE) ← users(role client, fiscalId). `_ensure_client_access(cust)` crea el usuario cliente y envía credenciales por email.
- **Backend nuevo** (server.py, junto a app-users):
  - `GET /api/admin/app-access/eligible` → clientes con ≥1 línea ACTIVE que aún NO tienen usuario de app (excluye por fiscalId y por email ya usado). Devuelve {count, withEmail, items[{fiscalId,name,email,hasEmail,activeServices}]}.
  - `POST /api/admin/app-access/grant` {fiscalId} → valida servicio activo + email + no duplicado (409), crea usuario y envía credenciales.
  - `POST /api/admin/app-access/grant-all` → concede a todos los elegibles con email; devuelve {granted, skippedNoEmail}.
  - Helper `_eligible_customers_for_access()`.
- **Frontend** (AppUsers.js): tarjeta "N clientes con servicio activo sin acceso" con tabla (nombre, NIF, email/aviso sin-email, servicios activos) + botón "Dar acceso" por cliente (data-testid `grant-{fiscalId}`) y "Dar acceso a todos (N)" (`grant-all-btn`). Los clientes sin email quedan deshabilitados con aviso para añadirlo en su ficha.
- **Verificado por curl (E2E)**: eligible=22 (todos con email); grant 45678912C → crea usuario+email, segundo intento 409, eligible baja a 21, aparece en app-users. Frontend JSX válido + webpack OK. (No se usó testing_agent; backend verificado por curl, frontend por compilación.)


### Iteración 2026-06 (fork) — Botón "Enviar SEPA" por cliente (domiciliación Stripe)
- **Pedido**: botón en cada cliente "Enviar SEPA" que envíe un enlace de Stripe donde el cliente solo introduce su cuenta (IBAN) para domiciliar el pago (mandato SEPA).
- **Reutiliza infraestructura existente**: `_create_recurring_checkout(customer, product, method="sepa", ...)` ya genera Checkout con `payment_method_types=["sepa_debit"]` en modo `setup` (0 € hoy, solo guarda el mandato). El webhook ya procesa `sepa_debit` (last4).
- **Backend nuevo** (server.py): `_send_sepa_link(customer, ...)` (espejo de `_send_card_link` con método sepa + email SEPA) y endpoint `POST /api/customers/{fiscalId}/send-sepa-link` (perm billing.manage; body SendCardLinkBody con origin_url/sendEmail/amount/productName). Guarda seguimiento en `customer.sepaLink`.
- **Frontend** (CustomerDetail.js): botón "Enviar SEPA" (data-testid `send-sepa-link-btn`, icono Landmark) junto a "Enviar enlace tarjeta". Pregunta importe mensual (o usa el de las líneas activas), llama al endpoint, envía email y abre el checkout.
- **Verificado por curl**: `send-sepa-link` para 12345678A devuelve una sesión real de Stripe Checkout (`cs_test_...`, checkout.stripe.com). Frontend JSX válido + webpack OK. (Verificado backend por curl; frontend por compilación — no se usó testing_agent.)


### Iteración 2026-06 (fork) — Botones "Cobrar ahora tarjeta / SEPA"
- Nuevos botones en la ficha del cliente (`CustomerDetail.js`): **Cobrar ahora tarjeta** y **Cobrar ahora SEPA** (data-testid `charge-now-card-btn` / `charge-now-sepa-btn`). Abren un diálogo (`charge-now-dialog`) que PREGUNTA el importe cada vez (precargado con la cuota mensual = suma PVP de líneas activas vía `_resolve_monthly`) y el concepto (precargado con el nombre de la tarifa, editable). Avisa en rojo si el cliente no tiene el método guardado.
- Backend (`server.py`): `GET /api/customers/{fiscalId}/charge-suggestion` → {amount, concept, cardOnFile, sepaOnFile}. `POST /api/customers/{fiscalId}/charge-now` {amount, method, concept} → cobro off_session inmediato con el método GUARDADO. Tarjeta: PaymentIntent confirm=True → factura "paid" al instante. SEPA: PaymentIntent payment_method_types=["sepa_debit"] off_session con el mandato guardado → status "processing" → factura "pending"+chargeStatus="processing" (liquida en días). Helper `_get_saved_pm_typed(customer, method)` (card/sepa_debit). Si no hay método guardado → 400 pidiendo usar "Enviar enlace tarjeta"/"Enviar SEPA" primero.
- Webhook Stripe ampliado: `payment_intent.succeeded` marca la factura `paid` (por `stripePaymentIntentId`) — necesario para que el adeudo SEPA cierre la factura cuando liquide; `payment_intent.payment_failed` → chargeStatus="failed".
- Verificado por curl (suggestion OK; charge-now sin método → 400 correcto) + screenshot (botones + diálogo SEPA con aviso). El cobro real off_session con método guardado no es E2E-testeable en preview sin una tarjeta/mandato guardado (misma limitación que el resto de cobros off_session), pero replica el patrón ya funcionando de `/charge` y `/invoices/{id}/charge`.
- DESPLIEGUE VPS (backend + frontend): git pull + yarn build + copiar build + restart backend. El webhook de prod debe tener habilitados los eventos payment_intent.succeeded / payment_intent.payment_failed en Stripe.

### Iteración 2026-06 (fork) — Etiqueta SEPA en proceso + Cobro masivo del mes (tarjeta+SEPA)
- **Etiqueta "SEPA en proceso"** (`CustomerDetail.js`): en cada fila de factura, si `status!="paid"` y `chargeStatus=="processing"` se muestra un badge azul "SEPA en proceso · liquida en unos días" (data-testid `inv-sepa-processing-{invoiceNumber}`). El cierre a "paid" llega por el webhook `payment_intent.succeeded`.
- **Cobro masivo del mes** (`Billing.js`, botón verde `charge-all-btn` "Cobrar todo el mes"): amplío `POST /api/billing/charge-all-pending` para cobrar TODAS las facturas pendientes con el método guardado de cada cliente. Antes solo tarjeta (`_get_saved_pm`); ahora usa `_get_saved_pm_typed` según `recurring.method` (con fallback al otro tipo): tarjeta→cobro inmediato (paid), SEPA→adeudo off_session (`payment_method_types=["sepa_debit"]`)→status "processing" (factura queda pending+chargeStatus=processing, con `stripePaymentIntentId` para que el webhook la cierre al liquidar). Resultado ahora incluye `processing`. Toast: "X cobradas · Y en proceso (SEPA) · Z fallidas · W sin método".
- Verificado: curl charge-all-pending (52 pendientes → 52 skipped en preview, sin métodos guardados) + screenshots (botón verde en Cobros). El cobro real off_session no es E2E-testeable en preview sin métodos guardados.
- DESPLIEGUE VPS (backend + frontend): git pull + yarn build + copiar build + restart backend.

### Iteración 2026-06 (fork) — Eliminar solicitudes de alta
- **Botón papelera en cada fila de Solicitudes** (`Solicitudes.js`, data-testid `delete-btn-{fiscalId}`) con confirmación. Disponible para cualquier solicitud (pendiente, aprobada, corrección…).
- Backend `POST /api/applications/{token}/delete` (require_admin): borra el documento de la solicitud. Si tiene una orden LOCAL asociada (por `contractNumber`) que NO se ha aprovisionado en Likes (`likesOrderId` vacío y status != COMPLETED/ACTIVE), borra también esa orden y sus facturas no pagadas (contractNumber, status != paid). Nunca toca órdenes ya creadas en Likes. Devuelve {orders, invoices} borradas.
- Verificado por curl: delete token inexistente → 404; borrado real de una solicitud TEST → 200 {ok, orders:0, invoices:0}, lista pasa de 13 a 12. Screenshot: papelera en todas las filas.
- DESPLIEGUE VPS (backend + frontend): git pull + yarn build + copiar build + restart backend.

### Iteración 2026-06 (fork) — Domiciliación SEPA desde el área de clientes
- **Portal cliente** (`ClientDashboard.js`): nueva tarjeta "Domiciliación bancaria (SEPA)" (data-testid `sepa-card`) que muestra el IBAN enmascarado (ES91 •••• •••• 1332 · domiciliado) si ya está domiciliado, o un aviso si no. Botón "Domiciliar"/"Cambiar IBAN" (`sepa-setup-btn`) abre diálogo (`sepa-dialog`) con campo IBAN; al continuar redirige a la pasarela segura de Stripe para firmar el mandato.
- **Backend** `POST /api/me/sepa-setup` (cliente autenticado, body {iban, origin_url}): guarda `customer.iban` + `paymentMethod=SEPA CORE` (para visualizarlo en portal Y en CRM admin) y devuelve `checkout_url` de Stripe (reutiliza `_send_sepa_link`, mode=setup, 0 € hoy). Al completar el mandato, `_on_card_saved` graba `recurring{method:sepa,last4,savedPm}`.
- **Cobro mensual automático con SEPA**: `monthly_billing_job` ahora es method-aware (`_get_saved_pm_typed`): tarjeta→cobro inmediato (paid); SEPA→PaymentIntent off_session `sepa_debit`→status "processing" (factura chargeStatus=processing + stripePaymentIntentId, se cierra por webhook `payment_intent.succeeded`). Resultado incluye `processing`.
- **Visualización del IBAN**: el IBAN completo que teclea el cliente se guarda en `customer.iban` y se muestra en el portal (enmascarado) y en el CRM admin (ficha, campo IBAN completo). Nota: Stripe solo devuelve el last4 del IBAN por seguridad; el IBAN completo visible es el que el cliente introdujo en nuestro campo.
- Verificado: curl `/me/sepa-setup` (guarda IBAN ES91…1332, paymentMethod SEPA CORE, devuelve checkout_url real de Stripe) + screenshots (tarjeta SEPA + diálogo IBAN). El mandato/cobro real off_session no es E2E-testeable en preview.
- DESPLIEGUE VPS (backend + frontend): git pull + yarn build + copiar build + restart backend.

### Iteración 2026-06 (fork) — FIX ficha en blanco (precio como texto) + Error Boundary global
- **BUG (pantalla en blanco al abrir un cliente, p.ej. Nicolas Hernandez F56553407)**: una línea tenía `price` guardado como STRING ("10.000045") → `l.price.toFixed(2)` lanzaba TypeError y React dejaba la pantalla en blanco (sin Error Boundary). Efecto colateral: "no se podía eliminar" a clientes como Ronald Mauricio (BG117405) porque su ficha también crasheaba → nunca se llegaba al botón Eliminar (el endpoint de borrado funciona; solo bloquea si hay líneas ACTIVAS).
- **Fixes**:
  1. Backend `_enrich_line`: coacciona `price` a float (maneja string/coma/None). Cubre /customers/{id}, /lines, /me/summary.
  2. Migración BD one-off: 1 línea con price string → float (633377358 → 10.0). También revisadas invoices.total (0).
  3. Frontend defensivo: `Number(x||0).toFixed(2)` en CustomerDetail (line.price, invoice.total, optional.price) y ClientDashboard (line.price, options.price).
  4. **Error Boundary global** (`components/ErrorBoundary.js`) envolviendo las rutas CustomerDetail y ClientDashboard (App.js): ante cualquier crash muestra "Algo no se pudo mostrar · Reintentar" en vez de pantalla en blanco (data-testid `error-boundary`).
- Verificado: curl (F56553407 ahora devuelve price float en ambas líneas) + screenshot (ficha de Nicolas carga OK con botón Eliminar). Ronald ya fue borrado por API (200).
- DESPLIEGUE VPS (backend + frontend): git pull + yarn build + copiar build + restart backend. Tras desplegar, el `_enrich_line` normaliza al vuelo; la migración de datos ya se aplicó en preview pero conviene re-ejecutarla en el VPS si hubiera precios string allí.

### Iteración 2026-06 (fork) — FIX facturas duplicadas (idempotencia por periodo) + limpieza
- **CAUSA RAÍZ**: la clave de idempotencia de la facturación mensual usaba `run_key = now.strftime("%Y-%m")` (mes en que CORRE el job), no el periodo facturado. Al forzar la facturación de julio en julio y otra vez en agosto (más una versión antigua sin billingRunKey), se generaban varias facturas del mismo cliente y periodo. Se veían 67 facturas con 44 duplicadas (12 grupos).
- **FIX (previene futuros dups)** en `monthly_invoicing_job` y `monthly_billing_job`: `run_key = p_start.strftime("%Y-%m")` (periodo facturado, estable) y la comprobación de existencia ahora es por PERIODO: `find_one({fiscalId, period: billed_period, kind: {\$ne:"service"}})`. Así, exista o no la factura, nunca se crea una segunda del mismo periodo (las de servicios puntuales kind="service" no se ven afectadas).
- **LIMPIEZA (dedupe)**: nuevo endpoint admin `POST /api/billing/dedupe-invoices?apply=false|true` (require_admin). Agrupa facturas mensuales por (fiscalId, period), conserva 1 (prioriza pagada / más reciente) y borra el resto. apply=false = simulacro; apply=true = ejecuta. Botón en Cobros "Limpiar facturas duplicadas" (data-testid `dedupe-invoices-btn`) que hace simulacro, confirma (avisando si hay pagadas entre las que se borran) y aplica.
- Verificado: dry-run → 44 to delete / 12 grupos / 22 kept; apply → 44 deleted; re-check → 0 grupos. Screenshot del botón en Cobros OK.
- IMPORTANTE: los duplicados que ve el usuario están en PRODUCCIÓN (VPS), no solo en preview. Tras desplegar, el usuario debe pulsar "Limpiar facturas duplicadas" en Cobros (o curl al endpoint) para limpiar el histórico en su VPS. El fix de idempotencia evita que vuelvan a generarse.
- DESPLIEGUE VPS (backend + frontend): git pull + yarn build + copiar build + restart backend.

### Iteración 2026-06 (fork) — Botón "Cobrar pendientes SEPA" (cobra facturas pendientes existentes)
- Nuevo botón en la ficha del cliente (`CustomerDetail.js`, data-testid `charge-pending-sepa-btn`) que COBRA las facturas PENDIENTES ya existentes del cliente por SEPA con su mandato guardado — NO crea facturas nuevas (a diferencia de "Cobrar ahora SEPA"/charge-now, que sí crea una factura por un importe). Confirmación + toast "Pendientes SEPA: X cobradas · Y en proceso · Z fallidas".
- Backend `POST /api/customers/{fiscalId}/charge-pending` (require_perm billing.manage, body {method?: sepa|card}): determina el método (por defecto el guardado del cliente), busca facturas status!=paid, y las cobra off_session con `_get_saved_pm_typed`. Tarjeta→paid inmediato; SEPA→processing (stripePaymentIntentId guardado→cierra por webhook payment_intent.succeeded). Salta las que ya están en proceso o con total<=0. Devuelve {total,charged,processing,failed,skipped,method}. Si no hay método guardado→400 claro.
- Verificado: curl (cliente sin mandato→400 correcto) + screenshot (botón visible). El cobro real off_session no es E2E-testeable en preview (sin mandatos guardados).
- DESPLIEGUE VPS (backend + frontend): git pull + yarn build + copiar build + restart backend.

### Iteración 2026-06 (fork) — FIX "Pagos recibidos" no mostraba SEPA ni pendientes
- **CAUSA**: `GET /api/admin/payments` leía SOLO `payment_transactions` (sesiones Stripe Checkout) filtrando payment_status=paid. Los cobros off_session (SEPA/tarjeta vía charge-now/charge-pending/charge-all/monthly job) y los adeudos SEPA en proceso solo actualizan `invoices`, y los pendientes tampoco estaban → no aparecían.
- **FIX backend**: el endpoint ahora se construye sobre `invoices` (fuente de verdad): devuelve todas con {status: paid|processing|pending|failed, method: sepa|card|None, customerName (join customers), amount, concept/period, paidAt}. `processing` = adeudo SEPA liquidando. Además MERGEA las `payment_transactions` pagadas cuyo invoice_number no esté ya (pagos públicos "Pagar cuenta"/SIM). Orden por fecha desc.
- **FIX frontend** (`Payments.js` reescrito): pestañas de filtro (Todos/Pagados/SEPA en proceso/Pendientes/Fallidos con contadores), 3 tarjetas de totales (Total cobrado, SEPA en proceso, Pendiente de cobro), columna Método (SEPA/Tarjeta) y estado con colores (verde/azul/ámbar/rojo).
- Verificado: curl (/admin/payments → 23 filas: 5 paid, 18 pending, método sepa/card) + screenshot (vista completa OK).
- DESPLIEGUE VPS (backend + frontend): git pull + yarn build + copiar build + restart backend.

### Iteración 2026-06 (fork) — FIX cambio de titular: líneas no desaparecían del cliente antiguo
- **CAUSA**: `likes_reconcile.reconcile_customer` solo UPSERTA (por lineNumber, set fiscalId=cliente) las líneas que Likes reporta; NUNCA elimina/desvincula las que Likes ya no devuelve para ese cliente. En un cambio de titular, Likes deja de listar la línea en el titular antiguo → la copia local queda pegada al antiguo con estado ACTIVE.
- **FIX** (`likes_reconcile.py`): se rastrean los lineNumbers que Likes reporta AHORA para el cliente (`seen_lines`) y, si la lectura de suscripciones fue OK (`subs_ok`), las líneas locales con `fiscalId==cliente, source=likes, lineNumber \$nin seen` se DESVINCULAN: `{fiscalId:null, status:REMOVED, detachedFrom, detachedAt}`. Así desaparecen de la cuenta del cliente. El nuevo titular las reclama por lineNumber en su propia reconciliación (restaura fiscalId/estado ACTIVE). counts["removed"] y totals de reconcile_all incluidos.
- **Exclusión REMOVED**: `GET /api/lines` (status \$ne REMOVED) y `dashboard/stats` (line_q += status \$ne REMOVED). Portal cliente / ficha / facturación ya filtran por fiscalId → las desvinculadas (fiscalId null) no aparecen ni se facturan.
- Verificado: sintaxis OK; línea REMOVED de prueba NO aparece en /lines. El prune real no es E2E-testeable en preview (Likes simulado); se validará en VPS al Sincronizar.
- DESPLIEGUE VPS (backend + frontend): git pull + restart backend (+ build frontend si aplica).

### PENDIENTE (interrumpido)
- **Recuperación de contraseña de clientes por email**: solicitado por el usuario; se investigó (auth.py bcrypt, _gen_password, _send_app_credentials(reset=True) ya existen; integration_expert consultado). Plan: endpoint público `POST /api/auth/forgot-password` (SOLO role=client, respuesta genérica anti-enumeración, throttle 90s, genera pw nueva + email via _send_app_credentials(reset=True) + sessionEpoch++) y enlace "¿Olvidaste tu contraseña?" en `pages/Login.js`. NO implementado aún.

### Iteración 2026-06 (fork) — Recuperación de contraseña de CLIENTES por email
- Endpoint público `POST /api/auth/forgot-password` en server.py (modelo ForgotPasswordBody). Solo role=client: _gen_password + hash_password + sessionEpoch++ + lastPwResetAt + _send_app_credentials(reset=True) vía Resend. Respuesta genérica anti-enumeración. Throttle 90s. Admin/staff nunca reseteables.
- Frontend `pages/Login.js`: modo "forgot" con enlace "¿Has olvidado tu contraseña?" + formulario email + confirmación genérica + volver.
- Verificado E2E: cliente semilla → forgot → contraseña antigua invalidada, epoch=1, lastPwResetAt set; admin NO reseteado (Goroky2026! sigue válido) pero respuesta genérica. Screenshots del flujo OK.
- integration_expert consultado (auth). DESPLIEGUE VPS: git pull + build frontend + restart backend.

### Iteración 2026-06 (fork) — Rediseño premium del Login
- `pages/Login.js` reescrito (design_agent → /app/design_guidelines.json). Desktop: split-screen 52/48 — panel de marca con gradiente azul GoRoky + imagen de fibra (Unsplash) + badge, titular "Tu operador, bajo control total", 3 tarjetas de features (Zap/ShieldCheck/Smartphone) y pie de seguridad; panel derecho con tarjeta blanca redondeada y transición AnimatePresence entre modos login/forgot. Móvil: panel lateral oculto, cabecera de marca compacta + tarjeta.
- Inputs con focus ring azul, botón primario con glow, framer-motion en entrada y features. Se conservan TODOS los data-testid (login-email, login-password, toggle-password, login-submit, forgot-password-link, forgot-email, forgot-submit, back-to-login, signup-link, forgot-sent) y la lógica (useAuth login, /auth/forgot-password).
- Verificado por screenshots (desktop login, desktop forgot). Nota: el screenshot tool no respeta viewport móvil (renderiza desktop), pero el layout usa breakpoints lg: estándar.
- DESPLIEGUE VPS (frontend): yarn build + copiar build.

### Iteración 2026-06 (fork) — Conciliación SEPA con Stripe (fix cobros SEPA no marcados como pagados)
- PROBLEMA: facturas SEPA (p.ej. GRK-2026-00053) quedaban en `chargeStatus:"processing"` ("SEPA en proceso/Pendiente") pese a estar cobradas en Stripe. Causa raíz: la única vía de marcarlas `paid` era el webhook `payment_intent.succeeded` (server.py ~3057); si el webhook no llega (SEPA liquida días después / evento no activado / firma), no había respaldo → factura colgada.
- SOLUCIÓN (server.py): helper `_reconcile_sepa_processing()` consulta Stripe (`stripe.PaymentIntent.retrieve`) por cada factura con `chargeStatus:"processing"` + `stripePaymentIntentId`; succeeded→status:paid+chargeStatus:paid (+ email pago recibido best-effort); canceled/requires_payment_method→chargeStatus:failed; resto sigue en proceso. Endpoint admin `POST /api/billing/reconcile-sepa`. Job automático `reconcile_sepa_job` cada 6h (scheduler).
- FRONTEND (pages/admin/Billing.js): botón "Actualizar pagos SEPA" (data-testid reconcile-sepa-btn) → llama a /billing/reconcile-sepa.
- VERIFICADO en preview: query detecta processing (checked:1); ruta succeeded→paid (monkeypatch) marca invoice paid; error de retrieve gestionado sin crash (errors counted). Clave Stripe test del preview CADUCADA (normal). En prod usa la clave real del usuario.
- DESPLIEGUE VPS: Save to Github + git pull + build frontend + restart backend. Tras desplegar, pulsar "Actualizar pagos SEPA" (o esperar job 6h) para arreglar GRK-2026-00053 y demás atascadas.

### Iteración 2026-06 (fork) — Cliente edita sus datos en el portal
- SOLICITUD: el cliente debe poder editar sus datos (email + dirección + teléfono) desde el portal. Nombre y NIF NO editables (datos fiscales). Email = usuario de acceso → al cambiarlo se sincroniza el login.
- BACKEND (server.py): modelo `MeProfileBody` + endpoint `POST /api/me/profile` (role client, por fiscalId). Actualiza `customers` (email, contactPhone, billingAddress.{street,streetNumber,postalCode,cityName,provinceName}). Valida email (EMAIL_RE) y unicidad contra otros users; si cambia el email, actualiza también `db.users.email` (login) SIN tocar sessionEpoch (sesión sigue activa). Devuelve {ok, emailChanged, customer}. log_event portal.
- FRONTEND (pages/client/ClientDashboard.js): tarjeta "Mis datos" (data-testid my-profile-card) con email/tel/dirección visible + botón "Editar" → diálogo profile-dialog con inputs (profile-email-input, profile-phone-input, profile-street-input, profile-number-input, profile-cp-input, profile-city-input, profile-province-input) y profile-save-btn.
- VERIFICADO E2E (preview): update tel+dirección OK; email inválido→400; email en uso→400; cambio de email→emailChanged=true, login nuevo 200 y login antiguo 401 (sincronía correcta); revertido a cliente@goroky.com. Screenshot del diálogo prellenado OK.
- DESPLIEGUE VPS: Save to Github + git pull + build frontend + restart backend.

### Iteración 2026-06 (fork) — Admin edita datos del cliente desde la ficha del CRM
- SOLICITUD: el admin no tenía botón para editar los datos del cliente (email, dirección, teléfono, nombre) en la ficha /app/customers/{fiscalId}. Solo existía "Editar cobro" (IBAN/método).
- BACKEND (server.py): modelo `CustomerContactBody` + endpoint `POST /api/customers/{fiscalId}/contact` gated por `require_perm(request,"customers.edit")`. Actualiza name/firstSurname/lastSurname/contactPhone + billingAddress.{street,streetNumber,postalCode,cityName,provinceName}. Si cambia email: valida formato+unicidad (excluye mismo fiscalId) y sincroniza el login del cliente (`db.users.find_one({fiscalId, role:"client"})` → update email). log_event customers.
- FRONTEND (pages/admin/CustomerDetail.js): botón "Editar datos" (data-testid edit-contact-btn) junto a "Editar cobro" en la tarjeta "Datos de contacto", gated hasPerm("customers.edit"). Diálogo contact-dialog con inputs (contact-name, contact-surname1, contact-surname2, contact-email, contact-phone, contact-street, contact-number, contact-cp, contact-city, contact-province) y save-contact-btn.
- VERIFICADO E2E (preview): admin edita nombre/tel/dirección OK; cambio de email→login cliente con nuevo 200; revertido a cliente@goroky.com; login original 200. Screenshot del diálogo prellenado OK.
- NOTA: el NIF/NIE no es editable (clave del cliente). Existen ahora DOS vías de edición: cliente (POST /me/profile) y admin (POST /customers/{fiscalId}/contact).
- DESPLIEGUE VPS: Save to Github + git pull + build frontend + restart backend.

### Iteración 2026-06 (fork) — Panel de Revendedores (cobro SEPA agrupado) + Envío masivo de correos
**Revendedores (cobro SEPA agrupado):**
- Modelo: revendedor = user role "reseller". Cliente→revendedor de facturación vía nuevo campo `customers.billingResellerId`. Mandato SEPA del revendedor guardado en `users.recurring{method:sepa,savedPm,last4}` + `users.iban` + `stripeCustomerId`.
- Backend (server.py ~5172+): GET /api/resellers, GET /api/resellers/{id}, POST /api/resellers/{id}/sepa-link (IBAN + enlace mandato Stripe setup, metadata purpose=reseller_setup), POST /api/resellers/{id}/charge-pending (UN solo PaymentIntent SEPA = suma de TODAS las facturas pendientes de clientes asignados; marca todas con el mismo stripePaymentIntentId+resellerId+resellerChargeId), POST /api/customers/{fiscalId}/reseller, POST /api/customers/bulk-reseller. Helpers _ensure_stripe_customer_user, _on_reseller_mandate_saved. Webhook: rama purpose==reseller_setup → guarda mandato en user; payment_intent.succeeded/failed ahora update_MANY (para el cobro agrupado). Guard claro si no hay mandato (400).
- Frontend: menú "Revendedores" → pages/admin/Resellers.js (lista) + ResellerDetail.js (IBAN/mandato dialog reseller-sepa-dialog, botón reseller-charge-btn deshabilitado sin mandato, tabla clientes+pendientes). Customers.js: selección múltiple (select-all-customers, select-customer-{fid}) + barra bulk-reseller-bar (bulk-reseller-select, bulk-assign-btn). CustomerDetail.js: selector reseller-select en tarjeta de contacto.
- FIX aplicado tras testing (iter20): reseller_sepa_link devolvía 500 con clave Stripe caducada → ahora _ensure_stripe_customer_user dentro del try/except StripeError → 400. Verificado 400.
- Testing agent iter20: 9/10 backend PASS (el 1 fallo era el 500 ya corregido). Clave Stripe test del preview CADUCADA → sepa-link/charge reales dan 400 (esperado); el resto de la lógica (asignación single/bulk, listados, totales, guards) OK.

**Envío masivo de correos (Resend):**
- Backend: GET /api/communications/audience-count?audience=&resellerId= (vista previa nº destinatarios), POST /api/communications/bulk-email {audience: all|customers|reseller, resellerId?, subject, message} (crea job en bulk_email_jobs + _spawn_bg _run_bulk_email que envía por lotes con emailer.base_template y _send_mail_safe, actualiza sent/failed), GET /api/communications/bulk-email/{jobId} (progreso). require_admin.
- Frontend: menú "Envío masivo" → pages/admin/Communications.js (audience-select, comms-reseller-select, comms-subject, comms-message, contador en vivo, comms-send-btn, comms-progress con polling). Ruta gated settings.manage.
- Verificado: count customers=67, all=70, validación vacía 400, UI renderiza y muestra contador. (Envío real sujeto a dominio Resend verificado para volumen alto.)
- DESPLIEGUE VPS: Save to Github + git pull + build frontend + restart backend.

### Iteración 2026-06 (fork) — Mejoras email + historial + recibo revendedor + fecha alta clientes
1. PLANTILLA EMAIL: Communications.js tiene barra de formato (fmt-bold/italic/heading/list/link → insertan HTML <b>,<i>,<h2>,<li>,<a>) sobre el Textarea (ref). base_template YA incluye logo GoRoky + pie legal (emailer.py). El body se envía como HTML (message.replace \n→<br> + base_template).
2. HISTORIAL ENVÍOS: GET /api/communications/history (lee bulk_email_jobs: fecha, asunto, público, sent/failed/status). Communications.js muestra tabla "Historial de envíos" (comms-history) y recarga al terminar un envío.
3. RECIBO REVENDEDOR PDF: reseller_charge_pending ahora inserta doc en db.reseller_charges {chargeId, resellerId, resellerName, total, invoiceCount, status, paymentIntentId, invoices[], createdAt} y devuelve chargeId. Nuevo módulo reseller_receipt.py (generate_reseller_receipt_pdf, reportlab). Endpoints GET /api/resellers/{id}/charges y GET /api/resellers/charges/{chargeId}/receipt.pdf. ResellerDetail.js muestra "Cobros agrupados realizados" (reseller-charges) con enlace "Recibo PDF" (abre con cookie auth).
4. FECHA DE ALTA CLIENTES: Customers.js añade columna "Fecha de alta" (c.created, formato es-ES). El doc customer ya tiene `created`.
- VERIFICADO preview: history [] OK, customers.created presente, PDF genera (2664 bytes, %PDF-), toolbar inserta <b>..</b>, columna fecha visible. Clave Stripe test caducada → cobro real 400 (esperado).
- DESPLIEGUE VPS: Save to Github + git pull + build + restart. (reseller_receipt.py es nuevo módulo → se incluye en el repo.)

### Iteración 2026-06 (fork) — Integración WhatsApp (API externa whats-saas / mitiendapro)
- Helper backend: /app/backend/whatsapp.py → async send_whatsapp(number, message, type="text", media_url=None). Lee WHATSAPP_API_KEY, WHATSAPP_INSTANCE_NAME, WHATSAPP_API_URL (default https://mitiendapro.com/api/v1/send) del entorno. POST con Authorization: Bearer + body {instanceName, number, type, message, mediaUrl?}. Normaliza número (prefijo 34 si 9 dígitos; quita 00). No lanza excepción (devuelve bool, loggea). Soporta text/image/video/document/audio.
- SEGURIDAD: helper en BACKEND (no frontend .ts) para no exponer la API key. Key es LIVE.
- Cableado: confirmación de pago recibido (en _reconcile_sepa_processing, junto al email "Pago recibido") → envía WhatsApp al cust.contactPhone (best-effort).
- Endpoint prueba: POST /api/communications/whatsapp-test {number, message} (require_admin). Botón "Enviar WhatsApp de prueba" (whatsapp-test-btn) en Communications.js.
- .env backend añadido: WHATSAPP_API_KEY (sk_live_... real), WHATSAPP_INSTANCE_NAME="t3_abc123_mitiendapro", WHATSAPP_API_URL. ⚠️ .env NO va en git → en el VPS hay que añadir estas 3 vars manualmente a /opt/goroky/backend/.env y reiniciar.
- TESTING: en preview NO se puede probar envío real (requiere que mitiendapro.com reciba; evitamos mandar WA reales). Verificado: helper devuelve 400 controlado sin key, normalización de números correcta, endpoint responde, módulos importan. Envío real a validar por el usuario con el botón de prueba y su número.
- PENDIENTE usuario: confirmar otros eventos para WhatsApp (lead "Te llamamos", alta de línea, recordatorio factura, bienvenida) — de momento solo confirmación de pago.

### Iteración 2026-06 (fork) — WhatsApp: config por panel admin + 3 avisos
- CONFIG POR PANEL (clave): WhatsApp se configura desde el CRM (no hace falta tocar .env del VPS). Campos añadidos a app_settings(config): whatsappApiKey, whatsappInstance, whatsappApiUrl, whatsappAdminPhone, whatsappEnabled (modelo AppSettingsBody). GET /admin/settings devuelve whatsappApiKeyMasked/Set + instance/url (nunca la key completa); PUT ignora la key si viene vacía o enmascarada (••••). Helper `_get_whatsapp_cfg()` lee BD→.env fallback. whatsapp.send_whatsapp acepta `config` dict (BD) con fallback a env. Frontend: card "Configuración de WhatsApp (API)" en Communications.js (wa-apikey password, wa-instance, wa-url, wa-adminphone, wa-save-btn) vía /admin/settings.
- AVISO LEAD "Te llamamos": public_callback (/api/public/callback) → WhatsApp al whatsappAdminPhone con nombre/teléfono/interés del lead.
- RECORDATORIO FACTURA: billing_daily_job añade WhatsApp al cliente (contactPhone) junto al email de recordatorio (días antes del cobro, según reminderDays).
- DESGLOSE REVENDEDOR: reseller_charge_pending ahora genera el recibo PDF y lo ENVÍA al revendedor por email (adjunto, Resend attachments base64) + aviso WhatsApp. _send_mail_safe ya soporta attachments.
- VERIFICADO preview: GET/PUT settings whatsapp OK (key enmascarada, placeholder ignorado, adminPhone persiste), card renderiza con valores, whatsapp-test 400 controlado. Envío real no probado en preview (requiere que mitiendapro.com reciba) — validar con botón de prueba y key real.
- DEPLOY: ahora la key puede ir por panel; el .env del VPS deja de ser imprescindible para WhatsApp (pero si está, sirve de fallback).

### Iteración 2026-06 (fork) — PDF clientes del revendedor + ZIP de facturas (gestoría)
1. PDF CLIENTES REVENDEDOR: reseller_receipt.py → generate_reseller_clients_pdf(reseller, clients) (A4 horizontal: Nombre, Email, Teléfono, NIF, Línea(s), Fecha de alta). Endpoint GET /api/resellers/{id}/clients.pdf (require_perm billing.manage; junta customers con billingResellerId + sus líneas de db.lines + created). Botón "Exportar clientes (PDF)" (export-clients-pdf) en ResellerDetail.js.
2. ZIP FACTURAS GESTORÍA: import zipfile. Endpoint GET /api/invoices/export.zip?status=&period=&dateFrom=&dateTo= (require_perm invoices.view) → genera PDFs (generate_invoice_pdf en thread), inyecta customerIban, zip en memoria, nombres {invoiceNumber}.pdf (dedupe). Invoices.js: barra "Exportar para gestoría" (invoice-export-bar) con export-status (paid/pending/all), export-period, contador y export-zip-btn → abre ${API}/invoices/export.zip (auth por cookie).
- VERIFICADO preview: clients.pdf 200 application/pdf (1 página); export.zip?status=paid → zip con 5 PDFs; barra y botón renderizan. Descarga por <a>/window.open usa cookie de sesión.
- DEPLOY: reseller_receipt.py (func nueva) + server.py + 2 páginas frontend. Save to Github + despliegue habitual.

## 2026-06 — Landing modernizado + OpenFactura.es
- Landing (/) modernizado: cabecera flotante tipo píldora, rejilla de fondo, titular con degradado, badge "Nuevo: OpenFactura" en el hero, enlace "Facturación NUEVO" en menú (desktop/móvil) y footer.
- Nueva sección bento OpenFactura en el landing (8 servicios, tira de planes, CTA "Prueba gratis 14 días" -> openfactura.es/registro).
- Nueva página /openfactura (OpenFacturaPage.js): hero, servicios, 4 planes (0/9,99/24,99/49,99€), FAQ, CTA final + WhatsApp. Contenido fijo en openfacturaData.js.
- Testado: iteration_20.json (100% frontend).

## 2026-06 — Fix: revendedor no veía clientes asignados
- Causa: el admin asigna con `billingResellerId`, pero las vistas del revendedor filtraban solo por `ownerId`.
- Fix: helper `_cust_scope()` (ownerId OR billingResellerId) en /customers (+búsqueda), /customers/{fid} (403/404 si no es suyo), /lines y /dashboard/stats. Login redirige reseller/agent directo a /app.

## 2026-06 — Revendedor restringido (solo clientes + facturas impagadas)
- Backend: whitelist `RESELLER_ALLOWED` en current_user (auth, access/me, customers, customers/{fid} GET, invoices GET, invoices/{id}/pdf, invoices/{id}/email). Perms fijos `RESELLER_PERMS` (customers.view/edit, invoices.view). /invoices y ficha reducida solo muestran facturas no pagadas de sus clientes.
- Frontend: reseller entra a /app/customers, menú solo Clientes + Facturas, ficha reducida `ResellerCustomerView`, sin export ZIP ni Cobrar. Testado iteration_21 (100%).

## 2026-06 — FIX CRÍTICO: cobros SEPA duplicados/triplicados
- Causas: (1) reintento diario y "Cobrar ahora" trataban SEPA `processing` como fallo → recobraban hasta 3 veces; (2) cobro mensual/"Cobrar todo"/cobro de pendientes no excluían facturas en proceso; (3) sin idempotency_key ni bloqueo; (4) scheduler duplicado si hay varios workers uvicorn.
- Fix: `_charge_invoice_once` (bloqueo atómico `chargeStatus=charging` + idempotency_key `inv-{id}-{seq}` + comprobación previa en Stripe `_existing_active_pi`), usado en TODOS los cobros de factura; reseller charge reclama cada factura; `_job_once` (colección job_runs) para cobro mensual y reintentos; índice único facturas recurring (fiscalId, period); conciliación desbloquea `charging` >30 min.
- Nuevo: GET /api/billing/duplicate-charges + botón "Cobros duplicados" en Cobros (solo lectura, enlaces a Stripe para devolver).
- 2026-06: Botón "Cancelar cobro" en cada duplicado (POST /api/billing/payments/{pi}/cancel: cancela PI si no confirmado; si processing/succeeded crea Refund completo con idempotency). Colección `payment_cancellations`; panel "Cobros cancelados y devoluciones" en Cobros con estado (GET /api/billing/payment-cancellations refresca estado del refund en Stripe).
- 2026-06: Marcar varias facturas como pagadas (checkboxes + barra en Facturas; POST /api/invoices/mark-paid-bulk {ids}, perm billing.manage).
- 2026-06: Envío masivo: público "Clientes concretos" (CustomerPicker) y "Solo emails manuales" + emails extra (extraEmails/fiscalIds en /communications/bulk-email y audience-count).
- 2026-06: Cobros a prueba de reembolsos: _existing_active_pi ignora PIs reembolsados; webhook charge.refunded + sync de Refunds en conciliación (cada 6h) → re-enlaza a otro pago válido o marca invoice.refunded=True (nunca se recobra automáticamente). Nuevo GET /api/billing/monthly-preview + botón "Vista previa del cobro" (solo lectura). Badge "Reembolsada" en Facturas. Test iteration_22 100%.
- 2026-06: BLOG SEO (motor externo, solo lectura). backend/blog.py (router create_blog_router(db, require_admin)): admin GET/DELETE /api/admin/blog/settings, POST /api/admin/blog/test|save (https …/connect?key=); colección blog_settings {_id:"config", api_base, key, enabled}. Proxy público /api/blog/articles, /articles/{slug}, /track, /lead, /blog/styles.css, /api/blog-sitemap.xml (timeout 15s, caché 5 min solo 200). Front: /blog, /blog/:slug (react-helmet-async, mseo-root, track view + data-track, lead form, 404), LatestArticles en home (oculto si no conectado), links Blog header/móvil/footer, admin /app/blog-seo (adminOnly). useOwnSeo quita metas por defecto de index.html en páginas de blog. Mock engine: backend/tests/mock_blog_engine.py. Test iteration_23 100%.
- 2026-06: Likes: likes_reconcile_job ahora 1 vez/día (03:00 UTC, _job_once) + manual; likes_health cada 6h. Cobros: guardia por CLIENTE en _charge_invoice_once (si otra factura recurring del mismo fiscalId+period está pagada/en proceso → chargeStatus "duplicate", nunca se cobra); en cobros automáticos (recurring/retry) cualquier PI del mismo importe en 25 días sin metadata de otra factura cuenta como ya cobrado; anti doble-clic 2 min en /customers/{fid}/charge y /charge-now (_manual_charge_guard, 409). Arreglado arranque del scheduler (import CronTrigger).
- 2026-06: Permisos reales: get_role_perms lee BD para todos los roles (migración única reseller_perms_v2 → revendedor arranca con customers.view/edit + invoices.view). Revendedor: acceso por ruta = whitelist base + ROUTE_PERMS (require_perm detectado por inspect al arrancar) + PREFIX_PERM para rutas sin require_perm; /lines/{n} limitado a sus clientes. Front refresca /access/me cada 45 s y al enfocar. Nuevo permiso consumption.view: GET /api/consumption, GET /api/customers/{fid}/consumption, página /app/consumption, ConsumptionPanel en ficha (revendedor y agente sin lines.view). Auth: Bearer manda sobre cookie. VozLeads: VozLeadsSection en landing, /vozleads, enlaces "Call center" header/móvil/footer. Test iteration_24 OK.
- 2026-06: Monitor → pestaña "Seguridad" (security_monitor.py + GET /api/admin/monitor/security, POST/DELETE …/security/ack, PUT …/security/settings {trapPrefix, trustedIps, securityAlerts}; require_superadmin). 8 secciones: conexiones salientes (ss -tnpe), usuarios no root, trampa (journalctl -k UID=/prefijo), procesos web no-PHP, procesos desde /tmp, CPU, persistencia 7 días (systemd /etc, cron, rc.local, authorized_keys; block-outbound-ssh = conocido), logins SSH Accepted + who. Job security_alert_job cada 5 min (solo si existe /var/www/vhosts): alerta CRM + WhatsApp solo de hallazgos nuevos (db.security_alerted), "Marcar revisado" (db.security_acks).
- 2026-06: Seguridad (acciones): POST /api/admin/monitor/security/kill {pid} (SIGTERM → 3 s → SIGKILL incl. hijos; protege pid 1, el propio backend y procesos críticos); bloqueo IP permanente POST/DELETE …/security/block (firewalld direct rules permanentes o iptables INPUT+OUTPUT DROP; colección blocked_ips, re-aplicado al arrancar; rechaza IPs privadas, la propia del admin y las de confianza); sección 9 PHP en carpetas de subidas (7 días, caché 10 min) incluida en alertas; informe semanal lunes 07:00 UTC a reportEmail (def. ed0.2580@gmail.com) + botón "Enviar informe ahora" (POST …/security/report). Logs en security_actions.
- 2026-12: Likes API 2.4.0 (urgente): get_subscriptions → /subscriptions-v2 paginado (limit 100 + nextToken), normaliza (optionalProducts aplanados como type=Optional; historical/promotion anidados), fallback a /subscriptions v1. Limitador 16 req/10 s en /line/gb|cdrs|svas, 429 → espera Retry-After (≤20 s) y reintenta 1 vez, si no backoff por línea; 503 → backoff (def. 600 s); CDRs cacheados en memoria 12 h. gbCachedAt/gbStale guardados en lines. PENDIENTE (usuario pidió): llamadas del fijo de fibra (cdrs type Fixed, yearMonth) mostrarlas y COBRARLAS (price sin IVA) como consumo extra.
- 2026-12: Llamadas del fijo (Likes 2.4.0): get_line_cdrs(ln, yearMonth) con caché 12 h por (línea, mes); reconcile y refresh traen CDRs de líneas family=Fixed; factura mensual añade "Consumo extra · llamadas del fijo" = suma price (sin IVA) ×1,21, con detalle en la factura; solo Mobile/Fixed piden CDRs en vivo. Consumo: fecha del dato de GB (gbCachedAt, aviso si gbStale), fijo sin barra de GB y con destino de cada llamada. Margen por tarifa: sync-catalog usa costPrice de /products/brand (costSource="likes", badge "real Likes"). PENDIENTE: promociones de pack (POST /packGroupAction APPLY_PROMOTION/REMOVE_PROMOTION) — falta la documentación de Likes (payload).
- 2026-12: Migración Likes 2.4.0 completada y verificada contra migration-from-2.3.0.md + openapi.yml: subscriptions-v2 (limit 100/nextToken, optionalProducts aplanados SIEMPRE como type=Optional con optionalType original; promotion/historical anidados), fallback v1; rate limit/429/503/caché CDR 12 h; yearMonth fijo; costPrice. Tests: backend/tests/test_likes_api_240.py (8, sin red). packGroupAction y promo-code NO usados en el código → sin cambios.
- 2026-12: Móviles en goroky.com: GET /products/brand family=Device technology=Mobile (likes_client.get_devices) → _group_devices agrupa por nombre (contado = isRecurringPrice false, financiado = true + minimumTerm; precio ×1,21 asumiendo que Likes da precios SIN IVA), caché 6 h en app_settings devices_cache; GET /api/public/devices, POST /api/admin/devices/sync, POST /api/public/device-request (validación, 5/h por IP, guarda en callback_requests kind=device, email a soporte@goroky.com (app_settings.config.deviceRequestEmail) + WhatsApp admin). Front: DevicesSection en landing (4), /moviles (búsqueda), DeviceShop (tarjeta + formulario), links Móviles en header/móvil/footer, CRM Llamadas muestra datos extra.
- 2026-12: Móviles: badge "Financiable" en todos + cuotas 12/24/36/48 (precio total ÷ n, sin intereses, redondeo al alza; total = contado o cuota Likes × meses). Formulario: elegir 12/24/36/48 cuotas o contado; la opción elegida llega en el email/CRM.
