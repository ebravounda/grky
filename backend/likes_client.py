"""
Cliente de la API de Likes Telecom.

Intenta llamar a la API real (https://api.likestelecom.com). Si la IP no está
autorizada (403 Forbidden) o la red falla, devuelve datos MOCK que replican
EXACTAMENTE el contrato de la API, para que la app funcione end-to-end mientras
Likes autoriza la IP de salida.
"""
import os
import time
import json
import logging
import threading
import requests

logger = logging.getLogger(__name__)

LIKES_API_URL = os.environ.get("LIKES_API_URL", "https://api.likestelecom.com")
LIKES_EMAIL = os.environ.get("LIKES_EMAIL", "")
LIKES_PASSWORD = os.environ.get("LIKES_PASSWORD", "")

_token_cache = {"token": None, "ts": 0}

# Mapa nombre en español (respuesta real de Likes) <-> código canónico usado por el CRM
SVA_NAME_TO_CODE = {
    "Roaming": "ROAMING",
    "Datos": "DATA",
    "Llamadas entrantes": "INBOUND_CALLS",
    "Llamadas salientes": "OUTBOUND_CALLS",
    "Llamadas salientes internacionales": "INTERNATIONAL_OUTBOUND_CALLS",
    "Servicios premium": "OUTBOUND_PREMIUM_CALLS",
    "SMSs Entrantes": "INBOUND_SMSS",
    "SMSs Salientes": "OUTBOUND_SMSS",
    "Llamada en espera": "CALL_WAITING",
    "Llamada visible": "VISIBLE_CALLER",
    "Buzón de Voz": "VOICEMAIL",
    "Buzón de voz": "VOICEMAIL",
    "Desvío incondicional": "FORWARD_UNCONDITIONAL",
    "Desvío si comunica": "FORWARD_BUSY",
    "Desvío si no hay cobertura": "FORWARD_NON_REACHABLE",
    "Desvío si no contesta": "FORWARD_NON_REPLY",
    "VoLTE": "VOLTE",
    "5G": "FIVE_G",
}


# Estado de conexión con la API real (para mostrar en el panel)
CONNECTION_STATE = {"live": False, "last_error": "IP no autorizada (403 Forbidden)"}


def get_token():
    if _token_cache["token"] and (time.time() - _token_cache["ts"] < 1800):
        return _token_cache["token"]
    try:
        r = requests.post(
            f"{LIKES_API_URL}/token",
            json={"email": LIKES_EMAIL, "password": LIKES_PASSWORD},
            timeout=8,
        )
        if r.status_code == 200:
            token = r.json().get("token")
            _token_cache.update({"token": token, "ts": time.time()})
            CONNECTION_STATE.update({"live": True, "last_error": None})
            return token
        CONNECTION_STATE.update({"live": False, "last_error": f"HTTP {r.status_code}: {r.text[:80]}"})
    except Exception as e:  # noqa
        CONNECTION_STATE.update({"live": False, "last_error": str(e)[:120]})
    return None


# API 2.4.0: límite por marca de 20 consultas en vivo / 10 s en /line/gb, /line/cdrs y /line/svas.
RATE_PATHS = {"/line/gb", "/line/cdrs", "/line/svas"}
RATE_MAX, RATE_WINDOW = 16, 10.0          # margen de seguridad bajo el límite de Likes (20/10 s)
_rate_lock = threading.Lock()
_rate_hits = []
_line_backoff = {}                         # (path, lineNumber) -> epoch hasta el que no se vuelve a pedir
_cdrs_cache = {}                           # lineNumber -> (epoch, data): Likes sirve CDRs de caché 12 h
CDRS_TTL = 12 * 3600
RATE_STATS = {"throttled": 0, "http429": 0, "http503": 0, "cacheHits": 0}


def _rate_wait():
    while True:
        with _rate_lock:
            now = time.time()
            while _rate_hits and now - _rate_hits[0] > RATE_WINDOW:
                _rate_hits.pop(0)
            if len(_rate_hits) < RATE_MAX:
                _rate_hits.append(now)
                return
            wait = RATE_WINDOW - (now - _rate_hits[0]) + 0.05
        RATE_STATS["throttled"] += 1
        time.sleep(max(wait, 0.05))


def _retry_after(r, default=10):
    try:
        v = r.headers.get("Retry-After")
        if v:
            return int(float(v))
        return int((r.json() or {}).get("retryAfterSec") or default)
    except Exception:  # noqa
        return default


def _live_get(path, params=None):
    token = get_token()
    if not token:
        return None
    key = (path, (params or {}).get("lineNumber"))
    if path in RATE_PATHS and _line_backoff.get(key, 0) > time.time():
        return None
    for attempt in range(2):
        if path in RATE_PATHS:
            _rate_wait()
        try:
            r = requests.get(f"{LIKES_API_URL}{path}", params=params,
                             headers={"Authorization": f"Bearer {token}"}, timeout=15)
        except Exception as e:  # noqa
            logger.warning("Likes live GET %s failed: %s", path, e)
            return None
        if r.status_code == 200:
            return r.json()
        if r.status_code == 429:
            RATE_STATS["http429"] += 1
            ra = _retry_after(r, 10)
            if attempt == 0 and ra <= 20:
                time.sleep(ra)
                continue
            _line_backoff[key] = time.time() + ra
            logger.info("Likes 429 %s %s: reintento en %ss", path, key[1], ra)
            return None
        if r.status_code == 503:
            RATE_STATS["http503"] += 1
            _line_backoff[key] = time.time() + _retry_after(r, 600)
            logger.info("Likes 503 %s %s (consumo no disponible temporalmente)", path, key[1])
            return None
        logger.warning("Likes GET %s -> HTTP %s: %s", path, r.status_code, r.text[:200])
        return None
    return None


def _live_post(path, payload):
    """POST autenticado a la API real. Devuelve (data, error). data=None si no live/falla."""
    token = get_token()
    if not token:
        return None, "Likes no conectado (IP no autorizada / MOCK)"
    try:
        r = requests.post(f"{LIKES_API_URL}{path}", json=payload,
                          headers={"Authorization": f"Bearer {token}"}, timeout=20)
        if r.status_code in (200, 201):
            return (r.json() if r.text else {}), None
        logger.error("LIKES POST %s -> HTTP %s | REQUEST=%s | RESPONSE=%s",
                     path, r.status_code, json.dumps(payload, ensure_ascii=False), r.text[:800])
        return None, f"HTTP {r.status_code}: {r.text[:500]}"
    except Exception as e:  # noqa
        return None, str(e)[:200]


def _live_put(path, payload):
    token = get_token()
    if not token:
        return None, "Likes no conectado"
    try:
        r = requests.put(f"{LIKES_API_URL}{path}", json=payload,
                         headers={"Authorization": f"Bearer {token}"}, timeout=20)
        if r.status_code in (200, 201):
            return (r.json() if r.text else {}), None
        return None, f"HTTP {r.status_code}: {r.text[:200]}"
    except Exception as e:  # noqa
        return None, str(e)[:200]


def upload_file_to_url(upload_url, file_bytes, content_type):
    """Sube un fichero (bytes) a una URL S3 prefirmada (PUT). Devuelve (ok, error)."""
    try:
        r = requests.put(upload_url, data=file_bytes,
                         headers={"Content-Type": content_type}, timeout=30)
        if r.status_code in (200, 201, 204):
            return True, None
        return False, f"HTTP {r.status_code}: {r.text[:150]}"
    except Exception as e:  # noqa
        return False, str(e)[:200]


# ---- Escritura (alta real en Likes) ----
def create_customer(payload):
    """POST /customer → crea cliente y devuelve documentation[] con uploadURLs."""
    return _live_post("/customer", payload)


def create_order(payload):
    """POST /signupv2 → crea la orden/alta. Devuelve {orderId}."""
    return _live_post("/signupv2", payload)


def update_order_lines(order_id, payload):
    """PUT /draft-order-v2/lines → fija/actualiza las líneas de la orden (incluye formerOwner
    para el cambio de titular en portabilidad). Es el endpoint que usa el panel de Likes."""
    return _live_put(f"/draft-order-v2/lines?orderId={order_id}", payload)


def get_order_draft(order_id):
    """GET /draft-order-v2?orderId= → detalle de orden (documentation, status, products…)."""
    return _live_get("/draft-order-v2", {"orderId": order_id})


# ---- Lectura en vivo (espejo del panel de Likes) ----
def get_customer_orders(fiscal_id):
    live = _live_get("/orders", {"fiscalId": fiscal_id})
    return live if live is not None else []


def _normalize_sub_v2(sub):
    """v2: products solo trae líneas; sus opcionales van en optionalProducts. Se aplanan los
    opcionales (type=Optional) para mantener la forma de la v1 que usa el resto del CRM.
    promotionProducts e historicalProducts se quedan anidados en la línea (NO son líneas)."""
    flat = []
    for p in sub.get("products") or []:
        flat.append(p)
        for o in p.get("optionalProducts") or []:
            # siempre type=Optional: así el resto del CRM nunca lo confunde con una línea
            flat.append({**o, "type": "Optional", "optionalType": o.get("type"),
                         "lineNumber": o.get("lineNumber") or p.get("lineNumber"),
                         "parentLineNumber": p.get("lineNumber")})
    return {**sub, "products": flat, "apiVersion": "v2"}


def get_subscriptions(fiscal_id):
    """GET /subscriptions-v2 paginado (limit 100 + nextToken). Si la v2 no responde, usa la v1 (obsoleta)."""
    items, token, pages = [], None, 0
    while pages < 50:
        params = {"fiscalId": fiscal_id, "limit": 100}
        if token:
            params["nextToken"] = token
        page = _live_get("/subscriptions-v2", params)
        if page is None:
            break
        if isinstance(page, list):  # por si la API devolviera lista plana
            items.extend(page)
            token = None
        else:
            items.extend(page.get("items") or [])
            token = page.get("nextToken")
        pages += 1
        if not token:
            return [_normalize_sub_v2(s) for s in items]
    if pages and not token:
        return [_normalize_sub_v2(s) for s in items]
    logger.warning("subscriptions-v2 no disponible para %s; uso /subscriptions (obsoleto)", fiscal_id)
    live = _live_get("/subscriptions", {"fiscalId": fiscal_id})
    return live if live is not None else []


def get_line_info(line_number):
    return _live_get("/line", {"lineNumber": line_number, "withSims": "true",
                               "withBonuses": "true", "withSimsInfo": "true",
                               "withOwners": "true"})


def get_line_gb(line_number):
    """Respuesta 2.4.0: incluye fromCache, cachedAt y stale (dato de hasta 30 min)."""
    return _live_get("/line/gb", {"lineNumber": line_number})


def get_credit_limit(line_number):
    return _live_get("/line/credit-limit", {"lineNumber": line_number})


def get_line_svas(line_number):
    return _live_get("/line/svas", {"lineNumber": line_number})


def get_line_cdrs(line_number, year_month=None):
    """Likes cachea los CDRs 12 h para integraciones: se pide cada línea como mucho una vez cada 12 h.
    Fijo de fibra (type Fixed): llamadas del mes year_month (YYYY-MM; por defecto el mes en curso)."""
    ck = f"{line_number}|{year_month or ''}"
    hit = _cdrs_cache.get(ck)
    if hit and time.time() - hit[0] < CDRS_TTL:
        RATE_STATS["cacheHits"] += 1
        return hit[1]
    params = {"lineNumber": line_number}
    if year_month:
        params["yearMonth"] = year_month
    live = _live_get("/line/cdrs", params)
    if live is None:
        return hit[1] if hit else []
    if isinstance(live, dict):  # por si viene envuelto
        live = live.get("items") or live.get("cdrs") or []
    _cdrs_cache[ck] = (time.time(), live)
    return live


def get_portabilities():
    live = _live_get("/portabilities")
    return live if live is not None else []


def get_installations():
    live = _live_get("/installations")
    return live if live is not None else []


def get_customers():
    """GET /customers → lista TODOS los clientes reales de la marca en Likes."""
    live = _live_get("/customers")
    return live if live is not None else []


# ---- Escritura de gestión de línea (sincroniza acciones con Likes) ----
def set_line_svas(line_number, updates):
    """updates: lista de {code, status}. Trae los SVAs reales, cambia el status de los pedidos
    y hace PUT en el formato REAL de Likes ({spanishName, status, parm2, type})."""
    current = get_line_svas(line_number)
    if not isinstance(current, list) or not current:
        return None, "no_svas"
    want = {u.get("code"): bool(u.get("status")) for u in updates if u.get("code")}
    changed = []
    for s in current:
        code = SVA_NAME_TO_CODE.get(s.get("spanishName"))
        if code and code in want:
            s["status"] = want[code]
            changed.append(s)
    if not changed:
        return None, "sva_not_found"
    return _live_put("/line/svas", {"lineNumber": line_number, "svas": changed})


def block_line_remote(line_number, block=True):
    """PUT /line/block → bloquea (BLOCK) o desbloquea (UNBLOCK) la línea en Likes."""
    return _live_put("/line/block", {"lineNumber": line_number,
                                     "action": "BLOCK" if block else "UNBLOCK"})


def set_credit_limit_remote(line_number, limit):
    """PUT /line/credit-limit → fija el límite de gasto de la línea en Likes."""
    return _live_put("/line/credit-limit", {"lineNumber": line_number,
                                            "creditLimit": str(limit),
                                            "unblock": True, "toBeBlocked": True,
                                            "automaticReactivation": True})


def change_sim_remote(line_number, icc=None, esim=False, esim_email=None, reason="Others"):
    """POST /line/changeSim → cambia/regenera la SIM de la línea en Likes."""
    body = {"lineNumber": line_number, "reason": reason, "eSim": bool(esim)}
    if esim:
        if esim_email:
            body["eSimEmail"] = esim_email
    elif icc:
        body["icc"] = icc
    return _live_post("/line/changeSim", body)


def set_spn_remote(line_number, spn):
    """PUT /line/spn → cambia el Service Provider Name de la línea en Likes."""
    return _live_put("/line/spn", {"lineNumber": line_number, "spn": spn})


def change_titular_remote(subscription_ids, actual_fiscal, new_fiscal, execute_now=True):
    """POST /changeTitular → cambia el titular de las suscripciones en Likes."""
    return _live_post("/changeTitular", {
        "subscriptionIds": list(subscription_ids), "actualFiscalId": actual_fiscal,
        "newFiscalId": new_fiscal, "executeNow": execute_now})


def change_product_remote(subscription_id, fiscal_id, product_id, family, line_number=None, execute_now=True):
    """POST /changeProduct → cambia la tarifa/producto de una suscripción en Likes."""
    body = {"subscriptionId": subscription_id, "fiscalId": fiscal_id,
            "productId": product_id, "family": family, "executeNow": execute_now}
    if line_number:
        body["lineNumber"] = line_number
    return _live_post("/changeProduct", body)


def add_optional_remote(subscription_id, fiscal_id, product_id, family, line_number=None):
    """POST /addOptionalProduct → añade un producto opcional a la suscripción en Likes."""
    body = {"subscriptionId": subscription_id, "fiscalId": fiscal_id,
            "productId": product_id, "family": family}
    if line_number:
        body["lineNumber"] = line_number
    return _live_post("/addOptionalProduct", body)


def terminate_optional_remote(subscription_id, fiscal_id, product_id, family, line_number=None):
    """POST /terminateOptionalProduct → da de baja un opcional de la suscripción en Likes."""
    body = {"subscriptionId": subscription_id, "fiscalId": fiscal_id,
            "productId": product_id, "family": family}
    if line_number:
        body["lineNumber"] = line_number
    return _live_post("/terminateOptionalProduct", body)


def download_document(url):
    """Descarga un documento desde una downloadURL prefirmada (S3). Devuelve bytes o None."""
    try:
        r = requests.get(url, timeout=30)
        if r.status_code == 200:
            return r.content
        logger.warning("download_document HTTP %s", r.status_code)
    except Exception as e:  # noqa
        logger.warning("download_document error: %s", e)
    return None


# --------------------------------------------------------------------------
# Catálogo de productos (mock que replica GET /products/brand)
# --------------------------------------------------------------------------
MOCK_PRODUCTS = [
    {"productId": "1411", "productName": "Móvil 25GB", "family": "Mobile", "type": "Main",
     "price": 9.99, "isRecurringPrice": True, "marketingText": [{"title": "Datos", "value": "25 GB"}, {"title": "Llamadas", "value": "Ilimitadas"}]},
    {"productId": "1412", "productName": "Móvil 50GB", "family": "Mobile", "type": "Main",
     "price": 12.99, "isRecurringPrice": True, "marketingText": [{"title": "Datos", "value": "50 GB"}, {"title": "Llamadas", "value": "Ilimitadas"}]},
    {"productId": "1413", "productName": "Móvil 100GB", "family": "Mobile", "type": "Main",
     "price": 15.99, "isRecurringPrice": True, "marketingText": [{"title": "Datos", "value": "100 GB"}, {"title": "Llamadas", "value": "Ilimitadas"}]},
    {"productId": "1414", "productName": "Móvil Ilimitado", "family": "Mobile", "type": "Main",
     "price": 19.99, "isRecurringPrice": True, "marketingText": [{"title": "Datos", "value": "Ilimitados"}, {"title": "5G", "value": "Incluido"}]},
    {"productId": "1520", "productName": "Fibra 300Mb", "family": "Fiber", "type": "Main",
     "price": 24.99, "isRecurringPrice": True, "marketingText": [{"title": "Velocidad", "value": "300 Mb"}, {"title": "Instalación", "value": "Gratis"}]},
    {"productId": "1521", "productName": "Fibra 600Mb", "family": "Fiber", "type": "Main",
     "price": 29.99, "isRecurringPrice": True, "marketingText": [{"title": "Velocidad", "value": "600 Mb"}, {"title": "Router WiFi 6", "value": "Incluido"}]},
    {"productId": "1522", "productName": "Fibra 1Gb + 2 Móviles", "family": "Fiber", "type": "Main",
     "price": 44.99, "isRecurringPrice": True, "marketingText": [{"title": "Velocidad", "value": "1 Gb"}, {"title": "Móviles", "value": "2x 25GB"}]},
    {"productId": "2010", "productName": "TV Total", "family": "TV", "type": "Main",
     "price": 14.99, "isRecurringPrice": True, "marketingText": [{"title": "Canales", "value": "80+"}, {"title": "Deportes", "value": "Incluido"}],
     "channels": ["La 1", "La 2", "Antena 3", "Cuatro", "Telecinco", "laSexta", "24h", "Teledeporte",
                  "Movistar Deportes", "Eurosport 1", "Eurosport 2", "DAZN 1", "AXN", "TNT", "FOX",
                  "SYFY", "Comedy Central", "National Geographic", "Discovery Channel", "History",
                  "Nickelodeon", "Disney Channel", "Cartoon Network", "CNN", "Euronews", "MTV"]},
    {"productId": "2011", "productName": "TV Cine & Series", "family": "TV", "type": "Main",
     "price": 19.99, "isRecurringPrice": True, "marketingText": [{"title": "Canales", "value": "120+"}, {"title": "Cine", "value": "Estrenos"}],
     "channels": ["La 1", "Antena 3", "Telecinco", "laSexta", "Cuatro", "AXN", "AXN White", "TNT",
                  "FOX", "FOX Life", "COSMO", "SYFY", "Calle 13", "TCM", "Hollywood", "Movistar Estrenos",
                  "Movistar Series", "Movistar Cine Español", "Sundance TV", "AMC", "Disney Channel",
                  "Nickelodeon", "Baby TV", "National Geographic", "Odisea", "Historia"]},
    {"productId": "2012", "productName": "TV Deportes", "family": "TV", "type": "Main",
     "price": 24.99, "isRecurringPrice": True, "marketingText": [{"title": "Canales", "value": "Todo el fútbol"}, {"title": "F1 / MotoGP", "value": "Incluido"}],
     "channels": ["Movistar LaLiga", "Movistar Liga de Campeones", "DAZN 1", "DAZN 2", "DAZN LaLiga",
                  "Movistar Deportes", "Eurosport 1", "Eurosport 2", "Teledeporte", "GOL",
                  "Movistar Golf", "Movistar Vamos", "#Vamos", "Real Madrid TV", "Barça TV"]},
    {"productId": "3010", "productName": "Satélite Básico", "family": "Satellite", "type": "Main",
     "price": 17.99, "isRecurringPrice": True, "marketingText": [{"title": "Cobertura", "value": "Nacional vía satélite"}, {"title": "Instalación", "value": "Antena incluida"}],
     "channels": ["La 1", "La 2", "Antena 3", "Cuatro", "Telecinco", "laSexta", "24h", "Canal Sur",
                  "TV3", "Aragón TV", "Movistar Deportes", "Eurosport", "National Geographic", "Discovery"]},
    {"productId": "3011", "productName": "Satélite + Fibra 300Mb", "family": "Satellite", "type": "Main",
     "price": 39.99, "isRecurringPrice": True, "marketingText": [{"title": "Fibra", "value": "300 Mb"}, {"title": "TV satélite", "value": "80+ canales"}],
     "channels": ["La 1", "Antena 3", "Telecinco", "laSexta", "Cuatro", "DAZN 1", "Eurosport 1",
                  "AXN", "TNT", "FOX", "National Geographic", "Discovery", "Disney Channel", "Nickelodeon"]},
    {"productId": "2501", "productName": "Llamadas Internacionales", "family": "Mobile", "type": "Optional",
     "price": 5.00, "isRecurringPrice": True, "marketingText": [{"title": "Destinos", "value": "50 países"}]},
    {"productId": "2502", "productName": "Bono 10GB Extra", "family": "Mobile", "type": "Optional",
     "price": 4.00, "isRecurringPrice": True, "marketingText": [{"title": "Datos extra", "value": "10 GB"}]},
]

MOCK_DONOR_OPERATORS = [
    {"Code": "001", "Name": "MOVISTAR"}, {"Code": "003", "Name": "VODAFONE"},
    {"Code": "004", "Name": "ORANGE"}, {"Code": "005", "Name": "YOIGO"},
    {"Code": "075", "Name": "DIGI SPAIN TELECOM"}, {"Code": "084", "Name": "LYCAMOBILE"},
    {"Code": "064", "Name": "SIMYO"}, {"Code": "290", "Name": "PEPEPHONE 3.0"},
]

MOCK_TICKET_TYPOLOGIES = [
    "Otro", "Móvil :: Portabilidad", "Móvil :: Cambios de tarifas",
    "Móvil :: Reemplazo de SIM", "Móvil :: Bloqueo/Desbloqueo de línea",
    "Fibra :: Incidencia fibra cortes y/o lentitud", "Fibra :: Consulta cobertura",
    "Fibra :: Configuración de servicios", "Fibra :: Cambio de domicilio",
    "Facturación :: Revisión de facturas", "Facturación :: Abono",
    "eSIM internacionales :: Fallo activación eSIM",
]

DEFAULT_SVAS = [
    {"code": "ROAMING", "status": True, "spanishName": "Roaming"},
    {"code": "DATA", "status": True, "spanishName": "Datos"},
    {"code": "OUTBOUND_CALLS", "status": True, "spanishName": "Llamadas salientes"},
    {"code": "INTERNATIONAL_OUTBOUND_CALLS", "status": False, "spanishName": "Llamadas salientes internacionales"},
    {"code": "INBOUND_CALLS", "status": True, "spanishName": "Llamadas entrantes"},
    {"code": "OUTBOUND_SMSS", "status": True, "spanishName": "SMSs Salientes"},
    {"code": "VOICEMAIL", "status": True, "spanishName": "Buzón de Voz"},
    {"code": "CALL_WAITING", "status": False, "spanishName": "Llamada en espera"},
]


def get_products(family=None):
    live = _live_get("/products/brand", {"family": family} if family else None)
    data = live if live is not None else MOCK_PRODUCTS
    if family:
        data = [p for p in data if p.get("family") == family]
    return data


def get_donor_operators():
    live = _live_get("/admin2/donor-operators")
    if live is not None:
        return live.get("donorOperators", [])
    return MOCK_DONOR_OPERATORS


def get_ticket_typologies():
    live = _live_get("/ticket/typologys")
    if live is not None:
        return live.get("values", [])
    return MOCK_TICKET_TYPOLOGIES


def check_coverage(gescal37=None, session_id=None, address=None):
    """Consulta cobertura real (POST /coverage/format-coverage). Fallback a mock."""
    if gescal37:
        payload = {"gescal37": gescal37}
        if session_id:
            payload["sessionId"] = session_id
        live, _err = _live_post("/coverage/format-coverage", payload)
        if live is not None:
            return live
    return {
        "valid": True,
        "products": [{"productId": "1520"}, {"productId": "1521"}, {"productId": "1522"}],
        "coverage": {
            "province": "MADRID", "city": "MADRID", "street": address or "Calle Gran Vía",
            "streetType": "CALLE", "streetNumber": "1", "postalCode": "28013",
            "technology": "FTTH", "label": f"{address or 'CALLE GRAN VIA 1'}, 28013 MADRID",
            "isNEBA": True,
        },
    }


def search_address(label):
    """Búsqueda de direcciones real (GET /coverage/address?label=). Fallback a mock."""
    live = _live_get("/coverage/address", {"label": label or ""})
    if live is not None:
        return live
    base = label or "Calle Mayor"
    return {"sessionId": "mock-session", "items": [
        {"label": f"{base} 1, 28013 Madrid", "gescal": "28079000000100001"},
        {"label": f"{base} 15, 28013 Madrid", "gescal": "28079000000100015"},
        {"label": f"{base} 42, 28013 Madrid", "gescal": "28079000000100042"},
    ]}


def get_buildings(gescal, session_id=None):
    """Portales/verticales de una dirección (GET /coverage/buildings). Fallback a mock."""
    params = {"gescal": gescal}
    if session_id:
        params["sessionId"] = session_id
    live = _live_get("/coverage/buildings", params)
    if live is not None:
        return live
    return {"sessionId": session_id or "mock-session",
            "verticals": [{"gescal37": (gescal or "").ljust(37, "0")[:37], "label": "Portal único"}]}


def esim_data(icc):
    """Datos de activación eSIM (mock, replica eSimData de la API)."""
    ac = f"19-{icc[-6:]}-1UGD0B"
    return {
        "icc": icc, "pin": "3736", "puk": "08792901",
        "smdpAddress": "rsp.truphone.com", "activationCode": ac,
        "qrUrl": f"https://quickchart.io/qr?size=300&text=LPA:1$rsp.truphone.com${ac}",
        "qrDownloadUrl": f"https://quickchart.io/qr?size=600&text=LPA:1$rsp.truphone.com${ac}",
    }


MOCK_RESOURCES = [
    {"title": "Facturación Mayorista", "folders": [
        {"title": "2026-06", "path": "299/facturacion/2026/06", "documents": ["202606_299_LT-FAC-2026-2406_factura_mayorista.csv"]},
        {"title": "2026-05", "path": "299/facturacion/2026/05", "documents": ["202605_299_LT-FAC-2026-2211_factura_mayorista.csv"]},
    ]},
    {"title": "Comisiones", "folders": [
        {"title": "2026-06", "path": "299/comisiones/2026/06", "documents": ["comisiones_junio_2026.xlsx"]},
        {"title": "2026-05", "path": "299/comisiones/2026/05", "documents": ["comisiones_mayo_2026.xlsx"]},
    ]},
    {"title": "CDRs", "folders": [
        {"title": "2026-06", "path": "299/cdrs/2026/06", "documents": ["cdrs_monthly.csv", "cdrs_20260601.csv"]},
    ]},
    {"title": "Albaranes", "folders": [
        {"title": "2026-06", "path": "299/albaranes/2026/06", "documents": ["albaran_20260610.pdf"]},
    ]},
    {"title": "Stock logístico", "folders": [
        {"title": "Pedidos de Compra", "path": "299/logisticStock/PO", "documents": ["PO_20260605.pdf"]},
    ]},
]


def get_brand_resources():
    live = _live_get("/getBrandResources")
    return live if live is not None else MOCK_RESOURCES


def get_devices():
    """Terminales móviles del catálogo de la marca (GET /products/brand family=Device technology=Mobile)."""
    live = _live_get("/products/brand", {"family": "Device", "technology": "Mobile"})
    return live if isinstance(live, list) else None
