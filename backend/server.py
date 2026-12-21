from fastapi import FastAPI, APIRouter, HTTPException, Request, Response, Depends
from fastapi.responses import StreamingResponse
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import DuplicateKeyError
import os
import io
import re
from html import escape as html_escape
from blog import create_blog_router
import asyncio
import logging
import uuid
import secrets as _secrets
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Optional, List
from pydantic import BaseModel, Field

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

import stripe
import likes_client
import likes_sync
import likes_reconcile
import emailer
import base64
import plesk_client
import server_monitor
import security_monitor
import db_monitor
from auth import create_auth_router, get_current_user, seed_admin, hash_password, verify_password
from invoices import generate_invoice_pdf
from reseller_receipt import generate_reseller_receipt_pdf, generate_reseller_clients_pdf
from whatsapp import send_whatsapp
import zipfile
from contracts import generate_contract_pdf, DEFAULT_TEMPLATE as DEFAULT_CONTRACT_TEMPLATE

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

mongo_url = os.environ["MONGO_URL"]
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ["DB_NAME"]]

stripe.api_key = os.environ.get("STRIPE_SECRET_KEY") or "sk_test_emergent"

app = FastAPI(title="Goroky Telecom CRM")
api = APIRouter(prefix="/api")


# ------------------------- helpers -------------------------
def now_iso():
    return datetime.now(timezone.utc).isoformat()


def _norm_fiscal(v):
    """Normaliza NIF/NIE/CIF: mayúsculas y sin espacios, para evitar clientes duplicados."""
    return (v or "").strip().upper().replace(" ", "").replace("-", "")



RESELLER_ALLOWED = [
    ("*", re.compile(r"^/api/auth/")),
    ("GET", re.compile(r"^/api/access/me$")),
    ("*", re.compile(r"^/api/customers/?$")),
    ("GET", re.compile(r"^/api/customers/[^/]+$")),
    ("GET", re.compile(r"^/api/invoices/?$")),
    ("GET", re.compile(r"^/api/invoices/[^/]+/pdf$")),
    ("POST", re.compile(r"^/api/invoices/[^/]+/email$")),
]


# Rutas sin require_perm explícito: se abren al revendedor solo si tiene el permiso de esa sección.
PREFIX_PERM = [("/api/lines", "lines.view"), ("/api/dashboard", "dashboard.view"), ("/api/events", "alerts.view"),
               ("/api/alerts", "alerts.view"), ("/api/commissions", "commissions.view"), ("/api/catalog", "catalog.view"),
               ("/api/coverage", "catalog.view"), ("/api/orders", "orders.manage"), ("/api/tickets", "tickets.manage"),
               ("/api/solicitudes", "solicitudes.manage"), ("/api/callbacks", "solicitudes.manage"),
               ("/api/resources", "resources.view"), ("/api/tariffs", "tariffs.manage")]
ROUTE_PERMS = []  # [(methods, path_regex, perms)] en el orden de FastAPI; se rellena al arrancar


def _build_route_perms():
    import inspect
    from fastapi.routing import APIRoute
    rx = re.compile(r'require_perm\(\s*request\s*,\s*"([a-z_.]+)"')
    ROUTE_PERMS.clear()
    for r in app.routes:
        if isinstance(r, APIRoute):
            try:
                perms = set(rx.findall(inspect.getsource(r.endpoint)))
            except (OSError, TypeError):
                perms = set()
            ROUTE_PERMS.append((r.methods, r.path_regex, perms))


def _reseller_route_ok(path, method, perms):
    if any((m == "*" or m == method) and rx.match(path) for m, rx in RESELLER_ALLOWED):
        return True
    for methods, rx, rp in ROUTE_PERMS:
        if method in methods and rx.match(path):
            if rp:
                return bool(rp & perms)
            break
    return any(path.startswith(pre) and perm in perms for pre, perm in PREFIX_PERM)


async def current_user(request: Request) -> dict:
    user = await get_current_user(request, db)
    if user.get("role") == "reseller":
        path, method = request.url.path, request.method
        perms = await get_role_perms("reseller")
        if not _reseller_route_ok(path, method, perms):
            raise HTTPException(status_code=403, detail="No tienes permiso para esta acción")
    return user


async def require_admin(request: Request) -> dict:
    user = await get_current_user(request, db)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Solo administradores")
    return user


def _superadmin_emails():
    raw = os.environ.get("MONITOR_ADMIN_EMAILS") or os.environ.get("ADMIN_EMAIL") or ""
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


async def require_superadmin(request: Request) -> dict:
    """Solo el super administrador (email en ADMIN_EMAIL/MONITOR_ADMIN_EMAILS) accede al monitor."""
    user = await get_current_user(request, db)
    allowed = _superadmin_emails()
    if user.get("role") != "admin" or (allowed and (user.get("email") or "").lower() not in allowed):
        raise HTTPException(status_code=403, detail="Acceso restringido al administrador principal")
    return user


def clean(doc: dict) -> dict:
    if not doc:
        return doc
    doc = dict(doc)
    doc["id"] = str(doc.pop("_id")) if "_id" in doc else doc.get("id")
    doc.pop("password_hash", None)
    return doc


SPANISH_MONTHS = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
                  "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


def _period_label(dt):
    return f"{SPANISH_MONTHS[dt.month - 1]} {dt.year}"


def _line_usage(line: dict) -> dict:
    """Agrega el consumo de una línea a partir de sus CDRs."""
    cdrs = line.get("cdrs", []) or []
    voice = [c for c in cdrs if c.get("type") == "VOICE"]
    sms = [c for c in cdrs if c.get("type") == "SMS"]
    minutes = round(sum(c.get("duration", 0) for c in voice) / 60)
    return {
        "lineNumber": line.get("lineNumber"),
        "productName": line.get("productName"),
        "nationalMinutes": minutes,
        "sms": len(sms),
        "dataGB": line.get("usedGB", 0),
        "usedGB": line.get("usedGB", 0),
        "totalGB": line.get("totalGB", 0),
        "calls": [{"number": c.get("calledNumber"), "date": c.get("date"), "duration": c.get("duration", 0),
                   "destination": c.get("destination"), "country": c.get("destinationCountry")} for c in voice],
        "family": line.get("family"),
        "gbCachedAt": line.get("gbCachedAt") or line.get("likesSyncedAt"),
        "gbStale": bool(line.get("gbStale")),
    }


def _enrich_line(line: dict) -> dict:
    # Normaliza el precio a número (algunas líneas guardaron el precio como texto → rompía el frontend)
    p = line.get("price")
    if isinstance(p, str):
        try:
            line["price"] = round(float(p.replace(",", ".")), 2)
        except (ValueError, TypeError):
            line["price"] = 0.0
    if line.get("family") == "Mobile":
        u = _line_usage(line)
        line["nationalMinutes"] = u["nationalMinutes"]
        line["smsUsed"] = u["sms"]
    return line


async def _refresh_line_live(line: dict) -> dict:
    """Trae de Likes en vivo SVAs/roaming/consumo/estado de la línea y lo persiste (espejo instantáneo)."""
    if line.get("source") != "likes" or not await asyncio.to_thread(likes_client.get_token):
        return line
    ln = line.get("lineNumber")
    upd = {}
    try:
        svas = await asyncio.to_thread(likes_client.get_line_svas, ln)
        if isinstance(svas, list) and svas:
            svas = likes_reconcile._norm_svas(svas)
            upd["svas"] = svas
            roaming = next((x for x in svas if x.get("code") == "ROAMING"), None)
            if roaming is not None:
                upd["roaming"] = bool(roaming.get("status"))
        if line.get("family") == "Mobile":
            gb = await asyncio.to_thread(likes_client.get_line_gb, ln)
            if gb:
                upd.update({"totalGB": gb.get("totalGB"), "usedGB": gb.get("usedGB"),
                            "leftGB": gb.get("leftGB"), "lastDailyGB": gb.get("lastDailyGB"),
                                         "gbCachedAt": gb.get("cachedAt"), "gbStale": bool(gb.get("stale"))})
            cl = await asyncio.to_thread(likes_client.get_credit_limit, ln)
            if cl and cl.get("creditLimit") is not None:
                upd["creditLimit"] = cl.get("creditLimit")
        info = await asyncio.to_thread(likes_client.get_line_info, ln)
        if info:
            if info.get("status"):
                upd["status"] = info["status"]
            if info.get("icc"):
                upd["icc"] = info["icc"]
            if info.get("spn"):
                upd["spn"] = info["spn"]
            if info.get("created"):
                upd["activationDate"] = info["created"]
            owner = info.get("owner") or {}
            if owner.get("name"):
                upd["titularName"] = owner.get("name")
            si = info.get("simInfo") or {}
            if si:
                # PIN/PUK REALES de Likes (espejo exacto)
                upd["pins"] = {"pin": si.get("pin"), "puk": si.get("puk"),
                               "pin2": si.get("pin2"), "puk2": si.get("puk2")}
                if si.get("imsi"):
                    upd["imsi"] = si["imsi"]
                if info.get("eSim") and si.get("activationCode"):
                    upd["esimData"] = {k: si.get(k) for k in
                                       ("icc", "pin", "puk", "smdpAddress", "activationCode",
                                        "qrUrl", "qrDownloadUrl") if si.get(k) is not None}
            if line.get("family") in ("Mobile", "Fixed"):
                cdrs = await asyncio.to_thread(likes_client.get_line_cdrs, ln)
                if isinstance(cdrs, list):
                    upd["cdrs"] = cdrs[:300] if line.get("family") == "Fixed" else cdrs[:50]
    except Exception as e:  # noqa
        logger.warning("refresh line live %s: %s", ln, e)
    if upd:
        upd["likesSyncedAt"] = now_iso()
        await db.lines.update_one({"lineNumber": ln}, {"$set": upd})
        line.update(upd)
    return line


async def reseller_fids(user: dict) -> list:
    uid = str(user["_id"])
    docs = await db.customers.find({"$or": [{"ownerId": uid}, {"billingResellerId": uid}]}, {"fiscalId": 1}).to_list(5000)
    return [d["fiscalId"] for d in docs]


async def assert_invoice_access(user: dict, inv: dict):
    if user.get("role") == "client" and inv["fiscalId"] != user.get("fiscalId"):
        raise HTTPException(status_code=403, detail="No autorizado")
    if user.get("role") == "reseller" and (inv.get("status") == "paid" or inv["fiscalId"] not in await reseller_fids(user)):
        raise HTTPException(status_code=403, detail="No autorizado")


CHARGE_LOCKED = ["processing", "paid", "charging", "duplicate"]


async def _claim_invoice(inv_id):
    """Bloqueo atómico: solo un proceso puede cobrar la factura; nunca si ya está en proceso/pagada."""
    from pymongo import ReturnDocument
    return await db.invoices.find_one_and_update(
        {"_id": inv_id, "status": {"$ne": "paid"}, "chargeStatus": {"$nin": CHARGE_LOCKED}, "refunded": {"$ne": True}},
        {"$set": {"chargeStatus": "charging", "chargingAt": now_iso()}, "$inc": {"chargeSeq": 1}},
        return_document=ReturnDocument.AFTER)


async def _charge_invoice_once(inv, cid, pm, pm_types, description, metadata, extra_set=None):
    """Cobra una factura UNA sola vez (bloqueo + idempotency_key de Stripe).
    Devuelve 'locked' | 'paid' | 'processing' | 'failed'. Lanza la excepción de Stripe si falla."""
    if inv.get("kind") == "recurring" and inv.get("period"):
        sib = await db.invoices.find_one({"_id": {"$ne": inv["_id"]}, "fiscalId": inv["fiscalId"], "period": inv["period"],
                                          "kind": "recurring", "$or": [{"status": "paid"}, {"chargeStatus": {"$in": ["paid", "processing", "charging"]}}]})
        if sib:
            await db.invoices.update_one({"_id": inv["_id"], "status": {"$ne": "paid"}}, {"$set": {
                "chargeStatus": "duplicate", "duplicateOf": sib.get("invoiceNumber"),
                "chargeError": f"Duplicada de {sib.get('invoiceNumber')} (ya cobrada/en proceso)"}})
            await log_event("billing", "warning", f"Cobro evitado: {inv.get('invoiceNumber')} es duplicada de {sib.get('invoiceNumber')}",
                            {"fiscalId": inv.get("fiscalId")})
            return "locked"
    claimed = await _claim_invoice(inv["_id"])
    if not claimed:
        return "locked"
    extra = dict(extra_set or {})
    prev = await _existing_active_pi(inv, cid, loose=bool(metadata.get("kind") in ("recurring", "recurring_retry")))
    if prev:
        st = "paid" if prev.status == "succeeded" else "processing"
        upd = {"status": "paid", "chargeStatus": "paid"} if st == "paid" else {"chargeStatus": "processing"}
        await db.invoices.update_one({"_id": inv["_id"]}, {"$set": {**upd, "stripePaymentIntentId": prev.id}})
        await log_event("billing", "warning", f"Cobro evitado: la factura {inv.get('invoiceNumber')} ya tenía un cobro en Stripe ({prev.id})",
                        {"fiscalId": inv.get("fiscalId")})
        return st
    try:
        pi = await asyncio.to_thread(lambda: stripe.PaymentIntent.create(
            amount=int(round(float(inv["total"]) * 100)), currency="eur", customer=cid,
            payment_method=pm, off_session=True, confirm=True, payment_method_types=pm_types,
            description=description, metadata={**metadata, "invoiceId": str(inv["_id"]),
                                                "invoiceNumber": inv.get("invoiceNumber") or ""},
            idempotency_key=f"inv-{inv['_id']}-{claimed.get('chargeSeq', 1)}"))
    except Exception as e:
        await db.invoices.update_one({"_id": inv["_id"]}, {"$set": {
            **extra, "chargeStatus": "failed", "chargeError": str(e)[:150]}})
        raise
    if pi.status == "succeeded":
        st = "paid"
        upd = {"status": "paid", "chargeStatus": "paid"}
    elif pi.status in ("processing", "requires_action"):
        st = "processing"
        upd = {"chargeStatus": "processing"}
    else:
        st = "failed"
        upd = {"chargeStatus": "failed", "chargeError": f"estado {pi.status}"}
    await db.invoices.update_one({"_id": inv["_id"]}, {"$set": {**extra, **upd, "stripePaymentIntentId": pi.id}})
    return st


async def _existing_active_pi(inv, cid, exclude_pi=None, loose=False):
    """Busca en Stripe (últimos 45 días) un cobro activo o cobrado de ESTA factura, para no repetirlo."""
    since = int((datetime.now(timezone.utc) - timedelta(days=45)).timestamp())
    since_loose = int((datetime.now(timezone.utc) - timedelta(days=25)).timestamp())
    amount = int(round(float(inv.get("total") or 0) * 100))
    period, number = inv.get("period") or "", inv.get("invoiceNumber") or ""
    try:
        res = await asyncio.to_thread(lambda: list(stripe.PaymentIntent.list(
            customer=cid, created={"gte": since}, limit=100, expand=["data.latest_charge"]).auto_paging_iter()))
    except Exception as e:  # noqa
        logger.warning("existing pi check %s: %s", number, e)
        return None
    for p in res:
        if p.status not in ("succeeded", "processing", "requires_action") or p.amount != amount:
            continue
        if exclude_pi and p.id == exclude_pi:
            continue
        ch = p.latest_charge if p.latest_charge and not isinstance(p.latest_charge, str) else None
        if ch and int(getattr(ch, "amount_refunded", 0) or 0) >= p.amount:
            continue
        md = dict(p.metadata or {})
        if (md.get("invoiceId") == str(inv["_id"]) or (number and md.get("invoiceNumber") == number)
                or (period and (md.get("period") == period or period in (p.description or "")))):
            return p
        # Cobros automáticos: cualquier cobro del mismo importe en los últimos 25 días que no sea
        # claramente de OTRA factura cuenta como ya cobrado (mejor no cobrar que cobrar dos veces).
        if loose and getattr(p, "created", 0) >= since_loose and not (md.get("invoiceId") or md.get("invoiceNumber")):
            return p
    return None


async def _manual_charge_guard(fiscal_id, amount):
    """Evita el doble clic: mismo cliente + mismo importe solo una vez cada 2 minutos."""
    slot = int(datetime.now(timezone.utc).timestamp() // 120)
    if not await _job_once("manual_charge", f"{fiscal_id}:{int(round(float(amount) * 100))}:{slot}"):
        raise HTTPException(status_code=409, detail="Ya se ha lanzado este mismo cobro hace un momento. Espera 2 minutos antes de repetirlo.")


async def _pm_types_of(pm):
    try:
        pm_obj = await asyncio.to_thread(stripe.PaymentMethod.retrieve, pm)
        return ["sepa_debit"] if getattr(pm_obj, "type", "card") == "sepa_debit" else ["card"]
    except Exception:  # noqa
        return ["card"]


async def _job_once(name: str, key: str) -> bool:
    """Evita que un job se ejecute varias veces (p.ej. varios workers de uvicorn)."""
    try:
        await db.job_runs.insert_one({"_id": f"{name}:{key}", "at": now_iso()})
        return True
    except DuplicateKeyError:
        return False


async def scope_fiscal(user: dict, fiscalId: Optional[str]) -> Optional[str]:
    """Clients can only access their own fiscalId."""
    if user.get("role") == "client":
        return user.get("fiscalId")
    return fiscalId


# ------------------------- billing config -------------------------
BILLING_REMINDER_DAYS = [int(x) for x in os.environ.get("BILLING_REMINDER_DAYS", "5,3").split(",") if x.strip()]
BILLING_MAX_FAILED = int(os.environ.get("BILLING_MAX_FAILED_ATTEMPTS", "3"))
CARD_REMINDER_DAYS = int(os.environ.get("CARD_REMINDER_INTERVAL_DAYS", "3"))
CARD_REMINDER_MAX = int(os.environ.get("CARD_REMINDER_MAX", "3"))
CHARGE_RETRY_DAYS = int(os.environ.get("CHARGE_RETRY_INTERVAL_DAYS", "3"))
CHARGE_RETRY_MAX = int(os.environ.get("CHARGE_RETRY_MAX", "3"))


async def log_event(source: str, level: str, message: str, meta: dict = None):
    """Registra un evento del sistema (para el panel de Alertas del CRM)."""
    try:
        await db.system_events.insert_one({
            "source": source, "level": level, "message": message,
            "meta": meta or {}, "read": False, "created_at": now_iso()})
    except Exception as e:  # noqa
        logger.warning("log_event failed: %s", e)


async def _send_mail_safe(source: str, to: str, subject: str, html: str, attachments=None):
    """Envía email y registra un evento si falla (sin romper el flujo)."""
    if not to:
        return False
    # evitar ruido con direcciones de prueba / seed
    test_domains = ("example.com", "email.com", "test.com")
    if any(to.lower().endswith("@" + d) for d in test_domains):
        return False
    if not emailer.is_configured():
        await log_event("email", "warning", f"Email NO enviado (Resend sin configurar): {subject}", {"to": to})
        return False
    try:
        await emailer.send_email(to, subject, html, attachments=attachments)
        return True
    except Exception as e:  # noqa
        await log_event("email", "error", f"Error al enviar email «{subject}»: {str(e)[:120]}", {"to": to})
        return False


# ------------------------- email templates -------------------------
def _mail_payment_reminder(name, amount, days, period):
    return emailer.base_template(
        f"Recordatorio de pago · {period}",
        f"Hola {name},<br><br>Te recordamos que en <b>{days} día(s)</b> se cargará en tu cuenta "
        f"la cuota de <b>{amount:.2f} €</b> correspondiente al periodo <b>{period}</b> mediante "
        "domiciliación SEPA.<br><br>Asegúrate de disponer de saldo suficiente. "
        "No necesitas hacer nada, el cobro es automático.<br><br>Gracias por confiar en GoRoky.")


def _mail_payment_success(name, amount, invoice_number, period):
    return emailer.base_template(
        "Pago recibido correctamente",
        f"Hola {name},<br><br>Hemos recibido el pago de <b>{amount:.2f} €</b> correspondiente al periodo "
        f"<b>{period}</b>.<br><br>Tu factura <b>{invoice_number}</b> ya está disponible en tu área de clientes.<br><br>"
        "Gracias por confiar en GoRoky. 🎉")


def _mail_payment_failed(name, amount, attempt, max_attempts):
    return emailer.base_template(
        "No hemos podido cobrar tu cuota",
        f"Hola {name},<br><br>No hemos podido cobrar la cuota de <b>{amount:.2f} €</b> mediante domiciliación SEPA "
        f"(intento <b>{attempt}</b> de {max_attempts}).<br><br>Por favor, revisa que tu cuenta bancaria tenga saldo. "
        "Volveremos a intentar el cobro automáticamente.<br><br>Si el problema persiste, contacta con soporte.")


def _mail_suspension_warning(name, amount):
    return emailer.base_template(
        "⚠️ Mañana tu línea será suspendida",
        f"Hola {name},<br><br><b>Mañana tu línea será suspendida si no se recibe el pago</b> de "
        f"<b>{amount:.2f} €</b>.<br><br>Han fallado varios intentos de cobro por domiciliación SEPA. "
        "Regulariza el pago hoy para evitar la suspensión del servicio.<br><br>"
        "Si ya has realizado el pago, ignora este mensaje.")


def _mail_suspended(name, amount):
    return emailer.base_template(
        "Tu línea ha sido suspendida por impago",
        f"Hola {name},<br><br>Lamentamos informarte de que tus líneas han sido <b>suspendidas</b> tras varios "
        f"intentos fallidos de cobro de <b>{amount:.2f} €</b>.<br><br>Para reactivar tu servicio, regulariza el "
        "pago pendiente. En cuanto recibamos el cobro, tus líneas se reactivarán automáticamente.<br><br>"
        "Contacta con soporte si necesitas ayuda.")


# ------------------------- models -------------------------
class CustomerCreate(BaseModel):
    fiscalId: str
    customerType: str = "Residential"   # Residential | Freelance | Society
    fiscalIdType: str = "DNI"            # DNI | NIE | CIF | Passport
    name: str
    firstSurname: Optional[str] = ""
    lastSurname: Optional[str] = ""
    email: str
    contactPhone: str
    iban: Optional[str] = ""
    paymentMethod: Optional[str] = "NO"
    street: Optional[str] = ""
    streetNumber: Optional[str] = ""
    postalCode: Optional[str] = ""
    cityName: Optional[str] = ""
    provinceName: Optional[str] = ""
    createPortalAccess: bool = False
    portalPassword: Optional[str] = None


class OrderCreate(BaseModel):
    fiscalId: str
    productId: str
    portability: bool = False
    portabilityType: Optional[str] = None       # "postpaid" | "prepaid"
    donorOperatorId: Optional[str] = None
    lineNumber: Optional[str] = None
    simType: str = "esim"                        # "esim" | "physical" | "ship"
    simIcc: Optional[str] = None                 # ICC si SIM física
    changeHolder: bool = False                   # el número está a nombre de otra persona
    currentHolderName: Optional[str] = None      # nombre del titular actual (portabilidad)
    currentHolderFirstSurname: Optional[str] = None
    currentHolderLastSurname: Optional[str] = None
    currentHolderFiscalId: Optional[str] = None
    currentHolderDocType: Optional[str] = "DNI"  # DNI | NIE | Passport
    coverage: Optional[dict] = None              # objeto de cobertura de fibra (Likes)
    charge: bool = True


class TariffChange(BaseModel):
    subscriptionId: str
    newProductId: str


class SvaUpdate(BaseModel):
    svas: List[dict]


class TicketCreate(BaseModel):
    category: str
    typology: str
    description: str = ""
    fiscalIds: Optional[List[str]] = None
    lineNumbers: Optional[List[str]] = None


class CheckoutRequest(BaseModel):
    invoiceId: str
    origin_url: str


class TariffBody(BaseModel):
    productId: Optional[str] = None
    productName: str
    family: str = "Mobile"
    type: str = "Main"
    price: float                       # precio de VENTA final CON IVA (21%)
    costPrice: Optional[float] = 0     # precio de COSTE / cesión (Likes) SIN IVA (Tramo 1)
    features: Optional[List[str]] = None
    active: bool = True
    storefront: Optional[bool] = True  # visible en la tienda pública


class CoverageRequest(BaseModel):
    address: str


class EmailTest(BaseModel):
    email: str


class SpnUpdate(BaseModel):
    spn: str


class CreditLimitBody(BaseModel):
    creditLimit: float


class ChangeTitular(BaseModel):
    subscriptionId: str
    newFiscalId: str


class OptionalProductBody(BaseModel):
    subscriptionId: str
    productId: str


class CancelBody(BaseModel):
    reason: str


class AddressSearch(BaseModel):
    label: str


class DocUpload(BaseModel):
    type: str
    filename: str
    contentBase64: str


class ApplicationCreate(BaseModel):
    productId: str
    customerType: str = "Residential"   # Residential | Freelance | Society
    docType: str = "DNI"                 # DNI | NIE | CIF | Passport
    fiscalId: str
    name: str
    firstSurname: Optional[str] = ""
    lastSurname: Optional[str] = ""
    dob: Optional[str] = ""
    address: str
    city: str
    postalCode: str
    province: Optional[str] = ""
    iban: Optional[str] = ""
    bank: Optional[str] = ""
    contactPhone: str
    email: str
    acceptedTerms: bool = False
    docFront: Optional[str] = None
    docBack: Optional[str] = None
    selfie: Optional[str] = None
    paymentMethod: str = "sepa"  # "sepa" | "card"
    simType: str = "esim"        # "esim" | "physical" | "ship"
    simIcc: Optional[str] = None             # ICC de la SIM física (si simType=physical)
    # Portabilidad (móvil / fijo)
    lineType: str = "new"        # "new" | "portability" | "portability_prepaid"
    donorOperatorId: Optional[str] = None   # código operador donante (Likes)
    portMsisdn: Optional[str] = None         # número a portar
    portIcc: Optional[str] = None            # ICC de la SIM actual (opcional)
    currentHolderName: Optional[str] = None  # titular actual del número
    currentHolderFiscalId: Optional[str] = None
    changeHolder: bool = False               # el número está a nombre de otra persona
    coverage: Optional[dict] = None          # objeto de cobertura de fibra (flujo Likes)


class SignBody(BaseModel):
    signatureType: str = "draw"
    signerName: Optional[str] = ""
    signatureImage: Optional[str] = None


class RecurringCheckoutBody(BaseModel):
    method: str = "sepa"  # "sepa" | "card"
    origin_url: str


class ServiceChargeBody(BaseModel):
    concept: str
    amount: float                       # importe total CON IVA a cobrar
    method: Optional[str] = None        # "card" | "sepa" (por defecto: el guardado del cliente)
    origin_url: Optional[str] = None    # necesario para link de pago (SEPA / sin tarjeta guardada)


class ChargeNowBody(BaseModel):
    amount: float                       # importe total CON IVA a cobrar
    method: str = "card"                # "card" | "sepa" (método ya guardado del cliente)
    concept: Optional[str] = None       # si se omite, se usa el nombre de la tarifa/servicio


class MeSepaSetupBody(BaseModel):
    iban: Optional[str] = None          # IBAN que introduce el cliente (para visualizarlo en su cuenta)
    origin_url: Optional[str] = None


class MeProfileBody(BaseModel):
    email: Optional[str] = None
    contactPhone: Optional[str] = None
    street: Optional[str] = None
    streetNumber: Optional[str] = None
    postalCode: Optional[str] = None
    cityName: Optional[str] = None
    provinceName: Optional[str] = None


class ChargePendingBody(BaseModel):
    method: Optional[str] = None        # "sepa" | "card"; por defecto usa el método guardado del cliente


class ForgotPasswordBody(BaseModel):
    email: str


class CustomerBillingBody(BaseModel):
    iban: Optional[str] = None
    paymentMethod: Optional[str] = None  # "NO" | "SEPA CORE" | "CARD"


class CustomerContactBody(BaseModel):
    name: Optional[str] = None
    firstSurname: Optional[str] = None
    lastSurname: Optional[str] = None
    email: Optional[str] = None
    contactPhone: Optional[str] = None
    street: Optional[str] = None
    streetNumber: Optional[str] = None
    postalCode: Optional[str] = None
    cityName: Optional[str] = None
    provinceName: Optional[str] = None


class BulkEmailBody(BaseModel):
    audience: str = "customers"  # all | customers | reseller | selected | none
    resellerId: Optional[str] = None
    fiscalIds: Optional[List[str]] = []
    extraEmails: Optional[List[str]] = []
    subject: str
    message: str


class ResellerSepaBody(BaseModel):
    iban: Optional[str] = None
    origin_url: Optional[str] = None


class AssignResellerBody(BaseModel):
    resellerId: Optional[str] = None


class BulkResellerBody(BaseModel):
    fiscalIds: List[str] = []
    resellerId: Optional[str] = None


class InvoiceItemBody(BaseModel):
    description: str
    detail: Optional[str] = ""
    quantity: int = 1
    amount: float                        # importe total (CON IVA) de la línea


class InvoiceCreateBody(BaseModel):
    fiscalId: str
    items: List[InvoiceItemBody]
    lineNumbers: Optional[List[str]] = None   # incluir consumo (llamadas/GB) de estas líneas
    period: Optional[str] = None
    status: str = "pending"                   # "pending" | "paid"
    sendEmail: bool = True


class InvoiceUpdateBody(BaseModel):
    items: Optional[List[InvoiceItemBody]] = None
    lineNumbers: Optional[List[str]] = None
    period: Optional[str] = None
    paymentMethod: Optional[str] = None
    status: Optional[str] = None
    sendEmail: bool = False


class SendCardLinkBody(BaseModel):
    origin_url: str
    sendEmail: bool = True
    amount: Optional[float] = None       # importe mensual a cobrar (si se omite, se calcula de las líneas)
    productName: Optional[str] = None    # nombre del concepto a mostrar en Stripe


class AppSettingsBody(BaseModel):
    autoApprove: Optional[bool] = None
    setupFee: Optional[float] = None
    shippingFeePeninsula: Optional[float] = None
    shippingFeeIslands: Optional[float] = None
    billingDay: Optional[int] = None
    reminderDays: Optional[List[int]] = None
    maxFailed: Optional[int] = None
    stripeSecretKey: Optional[str] = None
    stripePublishableKey: Optional[str] = None
    stripeWebhookSecret: Optional[str] = None
    stripeMode: Optional[str] = None  # "test" | "live"
    whatsappApiKey: Optional[str] = None
    whatsappInstance: Optional[str] = None
    whatsappApiUrl: Optional[str] = None
    whatsappAdminPhone: Optional[str] = None
    whatsappEnabled: Optional[bool] = None


class RejectBody(BaseModel):
    reason: Optional[str] = ""
    category: Optional[str] = ""


class ResubmitBody(BaseModel):
    docFront: Optional[str] = None
    docBack: Optional[str] = None
    selfie: Optional[str] = None
    iban: Optional[str] = None
    contactPhone: Optional[str] = None
    email: Optional[str] = None


class SimulateBody(BaseModel):
    outcome: str = "failed"  # "failed" | "success"


class ShipmentUpdate(BaseModel):
    status: Optional[str] = None       # PENDING | SHIPPED | DELIVERED
    carrier: Optional[str] = None
    tracking: Optional[str] = None


class PromotionBody(BaseModel):
    title: str
    subtitle: Optional[str] = ""
    imageUrl: Optional[str] = ""
    imageData: Optional[str] = None     # data URL para subir imagen
    ctaText: Optional[str] = "Ver más"
    ctaLink: Optional[str] = ""
    placement: str = "banner"           # banner | popup | offer
    audience: str = "all"               # all | specific | service
    audienceFiscalIds: Optional[List[str]] = []
    audienceService: Optional[str] = ""  # Mobile | Fiber | Satellite | TV
    priceBadge: Optional[str] = ""
    active: bool = True


# ------------------------- catalog / utility -------------------------
@api.get("/products")
async def products(family: Optional[str] = None, request: Request = None):
    await current_user(request)
    q = {"active": True}
    if family:
        q["family"] = family
    items = await db.tariffs.find(q).sort("price", 1).to_list(500)
    return [clean(t) for t in items]


async def _get_tariff(product_id):
    return await db.tariffs.find_one({"productId": product_id})


@api.get("/tariffs")
async def list_tariffs(request: Request):
    await require_admin(request)
    items = await db.tariffs.find().sort("family", 1).to_list(1000)
    # Contar clientes (fiscalId distintos) por tarifa a partir de las líneas activas
    lines = await db.lines.find({}, {"fiscalId": 1, "productId": 1, "productName": 1}).to_list(50000)
    from collections import defaultdict
    by_pid, by_name = defaultdict(set), defaultdict(set)
    for l in lines:
        fid = l.get("fiscalId")
        if not fid:
            continue
        if l.get("productId"):
            by_pid[str(l["productId"])].add(fid)
        if l.get("productName"):
            by_name[(l["productName"] or "").strip().lower()].add(fid)
    out = []
    for t in items:
        c = set()
        for key in (t.get("productId"), t.get("likesProductId")):
            if key and str(key) in by_pid:
                c |= by_pid[str(key)]
        nm = (t.get("productName") or "").strip().lower()
        if nm in by_name:
            c |= by_name[nm]
        t["customerCount"] = len(c)
        out.append(clean(t))
    return out


@api.post("/tariffs/dedupe")
async def dedupe_tariffs(request: Request):
    """Elimina tarifas duplicadas por nombre+familia. Prioriza conservar la vinculada a Likes
    (con likesProductId) y elimina las semillas huérfanas antiguas; entre varias, conserva la
    publicada/popular/editada."""
    await require_perm(request, "tariffs.manage")
    items = await db.tariffs.find().to_list(2000)
    groups = {}
    for t in items:
        key = ((t.get("productName") or "").strip().lower(), t.get("family"))
        groups.setdefault(key, []).append(t)

    def score(t):
        s = 0
        if t.get("likesProductId"):
            s += 16   # preferir SIEMPRE la vinculada a Likes (la real y sincronizable)
        if t.get("storefront") is True:
            s += 8
        if t.get("popular"):
            s += 4
        if (t.get("marketingText") or []):
            s += 2
        return s

    removed = 0
    for key, grp in groups.items():
        if not key[0] or len(grp) < 2:
            continue
        grp.sort(key=lambda t: (score(t), str(t.get("created") or "")), reverse=True)
        keep = grp[0]
        for dup in grp[1:]:
            if dup.get("storefront") is True and keep.get("storefront") is not True:
                await db.tariffs.update_one({"_id": keep["_id"]}, {"$set": {"storefront": True}})
            await db.tariffs.delete_one({"_id": dup["_id"]})
            removed += 1
    await log_event("tariffs", "success", f"Duplicados eliminados: {removed}")
    return {"removed": removed}


@api.post("/tariffs/bulk-storefront")
async def bulk_storefront(request: Request):
    """Publica u oculta en bloque (todas o por familia). Útil para resetear publicaciones."""
    await require_perm(request, "tariffs.manage")
    body = await request.json()
    publish = bool(body.get("storefront"))
    fam = body.get("family")
    q = {} if not fam or fam == "all" else {"family": fam}
    r = await db.tariffs.update_many(q, {"$set": {"storefront": publish}})
    await log_event("tariffs", "info", f"{'Publicadas' if publish else 'Ocultadas'} {r.modified_count} tarifas{'' if not fam or fam=='all' else ' · '+fam}")
    return {"updated": r.modified_count}


def _features_to_marketing(features):
    """Convierte líneas 'Título: Valor' (o solo 'Valor') en marketingText tal como se ve en la tienda."""
    out = []
    for f in (features or []):
        f = (f or "").strip()
        if not f:
            continue
        if ":" in f:
            t, v = f.split(":", 1)
            out.append({"title": t.strip(), "value": v.strip()})
        else:
            out.append({"title": "", "value": f})
    return out


@api.post("/tariffs")
async def create_tariff(body: TariffBody, request: Request):
    await require_admin(request)
    pid = body.productId or str(uuid.uuid4().int)[:4]
    if await db.tariffs.find_one({"productId": pid}):
        raise HTTPException(status_code=400, detail="Ya existe una tarifa con ese ID")
    doc = {"productId": pid, "productName": body.productName, "family": body.family,
           "type": body.type, "price": body.price, "costPrice": round(body.costPrice or 0, 2),
           "isRecurringPrice": True,
           "marketingText": _features_to_marketing(body.features),
           "active": body.active, "storefront": body.storefront is not False, "popular": False,
           "created": now_iso()}
    await db.tariffs.insert_one(doc)
    return clean(doc)


@api.put("/tariffs/{product_id}")
async def update_tariff(product_id: str, body: TariffBody, request: Request):
    await require_admin(request)
    existing = await db.tariffs.find_one({"productId": product_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Tarifa no encontrada")
    upd = {"productName": body.productName, "family": body.family, "type": body.type,
           "price": body.price, "costPrice": round(body.costPrice or 0, 2), "active": body.active,
           "storefront": body.storefront is not False,
           "marketingText": _features_to_marketing(body.features)}
    await db.tariffs.update_one({"productId": product_id}, {"$set": upd})
    return clean(await db.tariffs.find_one({"productId": product_id}))


@api.patch("/tariffs/{product_id}/storefront")
async def set_tariff_storefront(product_id: str, body: dict, request: Request):
    """Mostrar/ocultar una tarifa en la tienda pública."""
    await require_admin(request)
    visible = bool(body.get("visible", True))
    r = await db.tariffs.update_one({"productId": product_id}, {"$set": {"storefront": visible}})
    if not r.matched_count:
        raise HTTPException(status_code=404, detail="Tarifa no encontrada")
    return {"ok": True, "storefront": visible}


@api.put("/tariffs/{product_id}/popular")
async def set_tariff_popular(product_id: str, body: dict, request: Request):
    """Marca (o desmarca) la tarifa como «Más popular» dentro de su familia (solo una por familia)."""
    await require_admin(request)
    t = await db.tariffs.find_one({"productId": product_id})
    if not t:
        raise HTTPException(status_code=404, detail="Tarifa no encontrada")
    make_popular = bool(body.get("popular", True))
    # desmarcar el resto de la misma familia
    await db.tariffs.update_many({"family": t.get("family")}, {"$set": {"popular": False}})
    if make_popular:
        await db.tariffs.update_one({"productId": product_id}, {"$set": {"popular": True}})
    return {"ok": True, "popular": make_popular}


@api.delete("/tariffs/{product_id}")
async def delete_tariff(product_id: str, request: Request):
    await require_admin(request)
    res = await db.tariffs.delete_one({"productId": product_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Tarifa no encontrada")
    return {"ok": True}


@api.get("/donor-operators")
async def donor_operators(request: Request):
    await current_user(request)
    return await asyncio.to_thread(likes_client.get_donor_operators)


@api.get("/public/donor-operators")
async def public_donor_operators():
    """Operadores donantes para el asistente de alta público (portabilidad)."""
    return await asyncio.to_thread(likes_client.get_donor_operators)


class CallbackBody(BaseModel):
    productId: Optional[str] = None
    productName: Optional[str] = None
    name: str
    surname: Optional[str] = ""
    phone: str


@api.post("/public/callback")
async def public_callback(body: CallbackBody):
    """Solicitud pública de «Te llamamos» desde el catálogo."""
    if not body.name.strip() or not body.phone.strip():
        raise HTTPException(status_code=400, detail="Nombre y teléfono son obligatorios")
    doc = {
        "productId": body.productId, "productName": (body.productName or "—"),
        "name": body.name.strip(), "surname": (body.surname or "").strip(),
        "phone": body.phone.strip(), "status": "pending", "createdAt": now_iso(),
    }
    res = await db.callback_requests.insert_one(doc)
    await log_event("callback", "info",
                    f"Solicitud de llamada · {doc['name']} {doc['surname']} · {doc['productName']} · {doc['phone']}")
    # aviso instantáneo al admin por WhatsApp para llamar cuanto antes
    try:
        cfg = await _get_whatsapp_cfg()
        if cfg.get("admin_phone"):
            _spawn_bg(send_whatsapp(cfg["admin_phone"],
                f"📞 Nuevo lead «Te llamamos»\n"
                f"Cliente: {doc['name']} {doc['surname']}\n"
                f"Teléfono: {doc['phone']}\n"
                f"Interés: {doc['productName']}\n"
                f"¡Llámale cuanto antes!", config=cfg))
    except Exception:  # noqa
        pass
    return {"ok": True, "id": str(res.inserted_id)}


DEVICE_TTL = 6 * 3600


def _group_devices(raw):
    groups = {}
    for p in raw or []:
        if p.get("family") != "Device" or p.get("isIncludedProduct"):
            continue
        name = (p.get("productName") or "").strip()
        if not name:
            continue
        g = groups.setdefault(name.lower(), {"name": name, "productIds": [], "imageUrl": None, "images": [],
                                             "specs": [], "cashPrice": None, "monthlyPrice": None, "months": 0,
                                             "outOfStock": True, "subfamily": p.get("subfamily")})
        g["productIds"].append(str(p.get("productId")))
        g["imageUrl"] = g["imageUrl"] or p.get("imageUrl")
        for c in p.get("carouselUrls") or []:
            if c.get("normal") and c["normal"] not in g["images"]:
                g["images"].append(c["normal"])
        if not g["specs"]:
            g["specs"] = [{"title": m.get("title"), "value": m.get("value")} for m in (p.get("marketingText") or [])][:8]
        price = p.get("price")
        if price is not None:
            pvp = round(float(price) * 1.21, 2)  # Likes da precios sin IVA
            if p.get("isRecurringPrice"):
                g["monthlyPrice"] = pvp if g["monthlyPrice"] is None else min(g["monthlyPrice"], pvp)
                g["months"] = max(g["months"], int(p.get("minimumTerm") or 0))
            else:
                g["cashPrice"] = pvp if g["cashPrice"] is None else min(g["cashPrice"], pvp)
        if not p.get("outOfStock"):
            g["outOfStock"] = False
    out = []
    for g in groups.values():
        g["id"] = re.sub(r"[^a-z0-9]+", "-", g["name"].lower()).strip("-")
        out.append(g)
    out.sort(key=lambda g: (g["outOfStock"], -(g["cashPrice"] or g["monthlyPrice"] or 0)))
    return out


async def _devices(force=False):
    cache = await db.app_settings.find_one({"_id": "devices_cache"}) or {}
    fresh = cache.get("at") and (datetime.now(timezone.utc) - datetime.fromisoformat(cache["at"])).total_seconds() < DEVICE_TTL
    if force or not fresh:
        raw = await asyncio.to_thread(likes_client.get_devices)
        if raw is not None:
            cache = {"items": _group_devices(raw), "at": now_iso()}
            await db.app_settings.update_one({"_id": "devices_cache"}, {"$set": cache}, upsert=True)
    return cache.get("items") or [], cache.get("at")


@api.get("/public/devices")
async def public_devices():
    items, at = await _devices()
    hidden = set((await db.app_settings.find_one({"_id": "config"}) or {}).get("devicesHidden") or [])
    return {"items": [d for d in items if d["id"] not in hidden], "updatedAt": at}


@api.post("/admin/devices/sync")
async def admin_devices_sync(request: Request):
    await require_admin(request)
    items, at = await _devices(force=True)
    return {"count": len(items), "updatedAt": at}


class DeviceRequestBody(BaseModel):
    deviceId: str
    deviceName: str
    payment: Optional[str] = "contado"
    variant: Optional[str] = ""
    name: str
    surname: Optional[str] = ""
    phone: str
    email: str
    dni: Optional[str] = ""
    province: Optional[str] = ""
    comment: Optional[str] = ""
    privacyAccepted: bool = False


@api.post("/public/device-request")
async def public_device_request(body: DeviceRequestBody, request: Request):
    """Solicitud de compra de un terminal desde goroky.com → CRM (Llamadas) + email a soporte."""
    if not body.privacyAccepted:
        raise HTTPException(status_code=400, detail="Debes aceptar la política de privacidad")
    if not body.name.strip() or not re.match(r"^[6-9]\d{8}$", re.sub(r"\D", "", body.phone)) or not EMAIL_RX.match(body.email.strip()):
        raise HTTPException(status_code=400, detail="Revisa nombre, teléfono (9 dígitos) y email")
    ip = _client_ip(request)
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    if await db.callback_requests.count_documents({"ip": ip, "kind": "device", "createdAt": {"$gte": since}}) >= 5:
        raise HTTPException(status_code=429, detail="Demasiadas solicitudes. Inténtalo más tarde o llámanos.")
    items, _ = await _devices()
    dev = next((d for d in items if d["id"] == body.deviceId), None)
    price = ""
    if dev:
        price = " · ".join(filter(None, [f"{dev['cashPrice']:.2f} € contado" if dev.get("cashPrice") else "",
                                         f"{dev['monthlyPrice']:.2f} €/mes" if dev.get("monthlyPrice") else ""]))
    f = lambda v: (v or "").strip()[:300]  # noqa
    doc = {"kind": "device", "productId": ",".join(dev["productIds"]) if dev else body.deviceId,
           "productName": f"Móvil: {f(body.deviceName)}", "deviceName": f(body.deviceName), "payment": f(body.payment),
           "variant": f(body.variant), "price": price, "name": f(body.name), "surname": f(body.surname),
           "phone": re.sub(r"\D", "", body.phone), "email": f(body.email).lower(), "dni": f(body.dni).upper(),
           "province": f(body.province), "comment": f(body.comment)[:1000], "status": "pending",
           "ip": ip, "createdAt": now_iso()}
    res = await db.callback_requests.insert_one(doc)
    await log_event("callback", "info", f"Solicitud de compra · {doc['deviceName']} · {doc['name']} {doc['surname']} · {doc['phone']}")
    rows = [("Equipo", doc["deviceName"]), ("Precio web", price or "—"), ("Forma de pago", doc["payment"]),
            ("Color / capacidad", doc["variant"] or "—"), ("Nombre", f"{doc['name']} {doc['surname']}"),
            ("Teléfono", doc["phone"]), ("Email", doc["email"]), ("DNI/NIE", doc["dni"] or "—"),
            ("Provincia", doc["province"] or "—"), ("Comentario", doc["comment"] or "—")]
    html = emailer.base_template("Nueva solicitud de compra de móvil", "<p>Ha llegado una solicitud de compra desde goroky.com:</p>"
        "<table width='100%' style='font-size:14px;border-collapse:collapse'>" + "".join(
            f"<tr><td style='padding:6px 8px;border-bottom:1px solid #eee;color:#6b7280;width:38%'>{k}</td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #eee'><b>{html_escape(str(v))}</b></td></tr>" for k, v in rows)
        + "</table><p style='font-size:12px;color:#6b7280'>También está guardada en el CRM → Llamadas.</p>")
    to = (await db.app_settings.find_one({"_id": "config"}) or {}).get("deviceRequestEmail") or "soporte@goroky.com"
    _spawn_bg(emailer.send_email(to, f"📱 Solicitud de compra: {doc['deviceName']} · {doc['name']} {doc['surname']}", html))
    try:
        cfg = await _get_whatsapp_cfg()
        if cfg.get("admin_phone"):
            _spawn_bg(send_whatsapp(cfg["admin_phone"], f"📱 Solicitud de compra de móvil\n{doc['deviceName']} ({doc['payment']})\n"
                                    f"{doc['name']} {doc['surname']} · {doc['phone']}\n{doc['email']}", config=cfg))
    except Exception:  # noqa
        pass
    return {"ok": True, "id": str(res.inserted_id)}


@api.get("/admin/callbacks")
async def admin_callbacks(request: Request):
    await require_admin(request)
    docs = await db.callback_requests.find().sort("createdAt", -1).to_list(2000)
    return [{"id": str(d["_id"]), "productId": d.get("productId"), "productName": d.get("productName"),
             "name": d.get("name"), "surname": d.get("surname"), "phone": d.get("phone"),
             "status": d.get("status", "pending"), "createdAt": d.get("createdAt"), "kind": d.get("kind"),
             "email": d.get("email"), "dni": d.get("dni"), "province": d.get("province"), "payment": d.get("payment"),
             "variant": d.get("variant"), "price": d.get("price"), "comment": d.get("comment")} for d in docs]


@api.post("/admin/callbacks/{cid}/status")
async def admin_callback_status(cid: str, request: Request):
    from bson import ObjectId
    await require_admin(request)
    d = await db.callback_requests.find_one({"_id": ObjectId(cid)})
    if not d:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada")
    new_status = "pending" if d.get("status") == "done" else "done"
    await db.callback_requests.update_one({"_id": ObjectId(cid)}, {"$set": {"status": new_status}})
    return {"ok": True, "status": new_status}


@api.post("/admin/callbacks/{cid}/delete")
async def admin_callback_delete(cid: str, request: Request):
    from bson import ObjectId
    await require_admin(request)
    await db.callback_requests.delete_one({"_id": ObjectId(cid)})
    return {"ok": True}



@api.get("/ticket-typologies")
async def ticket_typologies(request: Request):
    await current_user(request)
    return await asyncio.to_thread(likes_client.get_ticket_typologies)


@api.post("/coverage")
async def coverage(body: CoverageRequest, request: Request):
    await current_user(request)
    return await asyncio.to_thread(likes_client.check_coverage, address=body.address)


# ------------------------- cobertura de fibra (flujo real Likes) -------------------------
class CoverageCheckBody(BaseModel):
    gescal37: str
    sessionId: Optional[str] = None


async def _coverage_search(label):
    return await asyncio.to_thread(likes_client.search_address, label)


async def _coverage_buildings(gescal, session_id):
    return await asyncio.to_thread(likes_client.get_buildings, gescal, session_id)


async def _coverage_check(gescal37, session_id):
    res = await asyncio.to_thread(likes_client.check_coverage, gescal37=gescal37, session_id=session_id)
    # Likes devuelve una lista de opciones (FTTH/NEBA...); normalizamos a un objeto
    if isinstance(res, list):
        options = res
        chosen = next((o for o in res if o.get("valid")), (res[0] if res else {}))
    else:
        options = [res] if res else []
        chosen = res or {}
    cov = chosen.get("coverage") or {}
    if not cov.get("label"):
        parts = [cov.get("streetType", ""), cov.get("street", ""), cov.get("streetNumber", "")]
        addr = " ".join(p for p in parts if p).strip()
        loc = " ".join(p for p in [cov.get("postalCode", ""), cov.get("city", "")] if p).strip()
        cov["label"] = ", ".join(p for p in [addr, loc] if p)
    return {"valid": bool(chosen.get("valid")), "products": chosen.get("products") or [],
            "coverage": cov, "options": options}


@api.get("/coverage/search")
async def coverage_search(label: str, request: Request):
    await current_user(request)
    return await _coverage_search(label)


@api.get("/coverage/buildings")
async def coverage_buildings(gescal: str, request: Request, sessionId: str = None):
    await current_user(request)
    return await _coverage_buildings(gescal, sessionId)


@api.post("/coverage/check")
async def coverage_check(body: CoverageCheckBody, request: Request):
    await current_user(request)
    return await _coverage_check(body.gescal37, body.sessionId)


@api.get("/public/coverage/search")
async def public_coverage_search(label: str):
    return await _coverage_search(label)


@api.get("/public/coverage/buildings")
async def public_coverage_buildings(gescal: str, sessionId: str = None):
    return await _coverage_buildings(gescal, sessionId)


@api.post("/public/coverage/check")
async def public_coverage_check(body: CoverageCheckBody):
    return await _coverage_check(body.gescal37, body.sessionId)


# ------------------------- acceso de clientes a la app -------------------------
class SetPwBody(BaseModel):
    password: str


class BlockBody(BaseModel):
    blocked: bool


def _gen_password(n: int = 10):
    import secrets as _s
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
    return "".join(_s.choice(alphabet) for _ in range(n))


async def _send_welcome_roky(email, name, login_url=None):
    """Correo profesional de bienvenida al crear el cliente en el CRM."""
    if not email:
        return
    app_url = os.environ.get("FRONTEND_URL", "").rstrip("/")
    login_url = login_url or (f"{app_url}/login" if app_url else "")
    cta = (f"<a href='{login_url}' style='background:#0033ff;color:#fff;padding:11px 20px;border-radius:24px;"
           f"text-decoration:none;display:inline-block;font-weight:600'>Acceder a mi área de cliente</a>"
           if login_url else "")
    body = (
        f"Hola {name or ''},<br><br>"
        "¡Te damos la bienvenida a <b>Roky Móvil</b>! Gracias por confiar en nosotros.<br><br>"
        "Desde tu <b>Área de Cliente</b> podrás gestionar todo tu servicio de forma cómoda y segura:<br>"
        "• Consultar tu consumo de datos, llamadas y SMS.<br>"
        "• Ver y descargar tus facturas.<br>"
        "• Revisar el estado de tus líneas y contratos.<br>"
        "• Gestionar tus datos y solicitudes.<br><br>"
        f"{cta}<br><br>"
        "Si tienes cualquier duda, nuestro equipo está encantado de ayudarte.<br><br>"
        "Un saludo,<br><b>El equipo de Roky Móvil</b>")
    await _send_mail_safe("email", email, "Bienvenido a Roky Móvil", emailer.base_template("Bienvenido a Roky Móvil", body))


async def _send_contratacion_en_curso(email, name, product_name, likes_signature=True):
    """Correo 'contratación en curso' al crear la venta (manual en CRM o sitio público)."""
    if not email:
        return
    firma_txt = (
        "Te hemos enviado a este mismo correo la <b>solicitud de firma de tu contrato</b>. "
        "<b>Muy importante:</b> revisa también tu carpeta de <b>SPAM o Correo no deseado</b>, "
        "ya que el correo de firma puede llegar allí. Ábrelo y firma tu contrato para completar el alta."
        if likes_signature else
        "Te hemos enviado a este mismo correo el <b>enlace para firmar tu contrato</b>. "
        "Revisa también tu carpeta de <b>SPAM o Correo no deseado</b> por si acaso.")
    body = (
        f"Hola {name or ''},<br><br>"
        f"Tu contratación de <b>{product_name or 'tu servicio'}</b> está <b>en curso</b>. "
        "Estamos procesando tu alta.<br><br>"
        f"{firma_txt}<br><br>"
        "En cuanto tu contrato esté firmado, activaremos tu línea y te avisaremos por correo.<br><br>"
        "Gracias por elegir Roky Móvil.<br><br>"
        "Un saludo,<br><b>El equipo de Roky Móvil</b>")
    await _send_mail_safe("email", email, "Tu contratación está en curso · Roky Móvil",
                          emailer.base_template("Contratación en curso", body))


async def _fetch_likes_signed_contract(order):
    """Descarga el contrato firmado (o generado) desde Likes. Devuelve (bytes, filename) o (None, None)."""
    oid = order.get("likesOrderId") or order.get("orderId")
    if not oid:
        return None, None
    draft = await asyncio.to_thread(likes_client.get_order_draft, oid)
    docs = (draft or {}).get("documentation", []) or []
    for wanted in ("signedContract", "contract"):
        for d in docs:
            if d.get("type") == wanted and d.get("downloadURL"):
                data = await asyncio.to_thread(likes_client.download_document, d["downloadURL"])
                if data:
                    return data, f"{order.get('contractNumber', 'contrato')}-{wanted}.pdf"
    return None, None



async def _send_app_credentials(email, name, password, reset=False):
    if not email:
        return
    app_url = os.environ.get("FRONTEND_URL", "").rstrip("/")
    login_url = f"{app_url}/login" if app_url else "la app de GoRoky"
    title = "Contraseña de la app restablecida" if reset else "Ya tienes acceso a la app de GoRoky"
    intro = ("Hemos restablecido la contraseña de acceso a tu app. Estos son tus nuevos datos de acceso:"
             if reset else
             "¡Bienvenido! Ya puedes acceder a la app de GoRoky para gestionar tus servicios, "
             "ver tu consumo y descargar tus facturas. Estos son tus datos de acceso:")
    body = (f"Hola {name or ''},<br><br>{intro}<br><br>"
            "<b>Tus datos de acceso a la app:</b><br>"
            f"• App: <a href='{login_url}'>{login_url}</a><br>"
            f"• Usuario: <b>{email}</b><br>"
            f"• Contraseña: <b>{password}</b><br><br>"
            "Por tu seguridad, te recomendamos cambiar la contraseña tras el primer acceso.")
    await _send_mail_safe("email", email, f"{title} · GoRoky", emailer.base_template(title, body))


@api.post("/auth/forgot-password")
async def forgot_password(body: ForgotPasswordBody):
    """Recuperación de contraseña SOLO para clientes: genera una nueva contraseña, la guarda
    y se la envía por email. Respuesta genérica siempre (evita filtrar qué emails existen)."""
    generic = {"ok": True,
               "message": "Si el email corresponde a una cuenta de cliente, recibirás tu nueva contraseña en unos minutos."}
    email = (body.email or "").lower().strip()
    if not email:
        return generic
    user = await db.users.find_one({"email": email})
    # Solo clientes (nunca admins/staff) y sin acceso bloqueado
    if not user or user.get("role") != "client" or user.get("appBlocked"):
        return generic
    # Throttle: como máximo una recuperación cada 90 segundos
    last = user.get("lastPwResetAt")
    if last:
        try:
            if (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() < 90:
                return generic
        except Exception:  # noqa
            pass
    pw = _gen_password()
    await db.users.update_one({"_id": user["_id"]},
        {"$set": {"password_hash": hash_password(pw), "lastPwResetAt": now_iso()},
         "$inc": {"sessionEpoch": 1}})
    await _send_app_credentials(user["email"], user.get("name"), pw, reset=True)
    await log_event("system", "info", f"Cliente solicitó recuperar contraseña · {email}")
    return generic


async def _ensure_client_access(cust):
    """Crea el usuario de app del cliente (si no existe) y le envía sus credenciales."""
    if not cust or not cust.get("email"):
        return
    email = cust["email"].lower()
    if await db.users.find_one({"email": email}):
        return
    pw = _gen_password()
    name = f"{cust.get('name', '')} {cust.get('firstSurname', '')}".strip()
    await db.users.insert_one({
        "email": email, "password_hash": hash_password(pw), "name": name,
        "role": "client", "fiscalId": cust.get("fiscalId"),
        "appBlocked": False, "sessionEpoch": 0, "created_at": now_iso()})
    await _send_app_credentials(email, name, pw, reset=False)
    await log_event("system", "info", f"Acceso a la app creado para {email}")


@api.get("/admin/app-users")
async def admin_app_users(request: Request):
    await require_admin(request)
    users = await db.users.find({"role": "client"}).to_list(3000)
    out = []
    for u in users:
        fid = u.get("fiscalId")
        active = await db.lines.count_documents({"fiscalId": fid, "status": "ACTIVE"}) if fid else 0
        total = await db.lines.count_documents({"fiscalId": fid}) if fid else 0
        out.append({"id": str(u["_id"]), "email": u["email"], "name": u.get("name"),
                    "fiscalId": fid, "lastLogin": u.get("lastLogin"),
                    "appBlocked": bool(u.get("appBlocked")), "activeServices": active,
                    "totalServices": total, "createdAt": u.get("created_at")})
    out.sort(key=lambda x: (x.get("lastLogin") or ""), reverse=True)
    return out


@api.post("/admin/app-users/{uid}/send-access")
async def admin_send_access(uid: str, request: Request):
    """Genera una contraseña NUEVA y envía al cliente el correo con sus accesos a la app."""
    await require_admin(request)
    u = await db.users.find_one({"_id": _OID(uid), "role": "client"})
    if not u:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    if not u.get("email"):
        raise HTTPException(status_code=400, detail="El usuario no tiene email")
    pw = _gen_password()
    await db.users.update_one({"_id": u["_id"]},
                              {"$set": {"password_hash": hash_password(pw)}, "$inc": {"sessionEpoch": 1}})
    await _send_app_credentials(u["email"], u.get("name"), pw, reset=False)
    await log_event("system", "info", f"Accesos enviados al cliente · {u['email']}")
    return {"ok": True, "emailed": True}


@api.post("/admin/app-users/{uid}/reset-password")
async def admin_reset_app_pw(uid: str, request: Request):
    await require_admin(request)
    u = await db.users.find_one({"_id": _OID(uid), "role": "client"})
    if not u:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    pw = _gen_password()
    await db.users.update_one({"_id": u["_id"]},
                              {"$set": {"password_hash": hash_password(pw)}, "$inc": {"sessionEpoch": 1}})
    await _send_app_credentials(u["email"], u.get("name"), pw, reset=True)
    await log_event("system", "info", f"Contraseña de app restablecida · {u['email']}")
    return {"ok": True, "emailed": bool(u.get("email"))}


@api.post("/admin/app-users/{uid}/set-password")
async def admin_set_app_pw(uid: str, body: SetPwBody, request: Request):
    await require_admin(request)
    if len((body.password or "").strip()) < 6:
        raise HTTPException(status_code=400, detail="La contraseña debe tener al menos 6 caracteres")
    u = await db.users.find_one({"_id": _OID(uid), "role": "client"})
    if not u:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    await db.users.update_one({"_id": u["_id"]},
                              {"$set": {"password_hash": hash_password(body.password.strip())}, "$inc": {"sessionEpoch": 1}})
    await log_event("system", "info", f"Contraseña de app cambiada manualmente · {u['email']}")
    return {"ok": True}


@api.post("/admin/app-users/{uid}/logout")
async def admin_logout_app_user(uid: str, request: Request):
    await require_admin(request)
    r = await db.users.update_one({"_id": _OID(uid), "role": "client"}, {"$inc": {"sessionEpoch": 1}})
    if not r.matched_count:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    return {"ok": True}


@api.post("/admin/app-users/{uid}/block")
async def admin_block_app_user(uid: str, body: BlockBody, request: Request):
    await require_admin(request)
    op = {"$set": {"appBlocked": bool(body.blocked)}}
    if body.blocked:
        op["$inc"] = {"sessionEpoch": 1}
    r = await db.users.update_one({"_id": _OID(uid), "role": "client"}, op)
    if not r.matched_count:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    await log_event("system", "warning" if body.blocked else "info",
                    f"Acceso a la app {'bloqueado' if body.blocked else 'desbloqueado'} · usuario {uid}")
    return {"ok": True, "appBlocked": bool(body.blocked)}


# ------------------------- dar acceso a clientes de Likes con servicio activo -------------------------
async def _eligible_customers_for_access():
    """Clientes con ≥1 línea ACTIVE que aún NO tienen usuario de app."""
    active_fids = await db.lines.distinct("fiscalId", {"status": "ACTIVE"})
    if not active_fids:
        return []
    existing = await db.users.find({"role": "client"}, {"fiscalId": 1, "email": 1}).to_list(100000)
    taken_fids = {u.get("fiscalId") for u in existing if u.get("fiscalId")}
    taken_emails = {(u.get("email") or "").lower() for u in existing if u.get("email")}
    out = []
    for fid in active_fids:
        if not fid or fid in taken_fids:
            continue
        cust = await db.customers.find_one({"fiscalId": fid})
        if not cust:
            continue
        email = (cust.get("email") or "").lower()
        if email and email in taken_emails:
            continue
        active = await db.lines.count_documents({"fiscalId": fid, "status": "ACTIVE"})
        name = f"{cust.get('name', '')} {cust.get('firstSurname', '')}".strip() or cust.get("name") or "—"
        out.append({"fiscalId": fid, "name": name, "email": cust.get("email") or "",
                    "hasEmail": bool(email), "activeServices": active})
    out.sort(key=lambda x: (not x["hasEmail"], -x["activeServices"]))
    return out


@api.get("/admin/app-access/eligible")
async def admin_app_access_eligible(request: Request):
    await require_admin(request)
    items = await _eligible_customers_for_access()
    return {"count": len(items), "withEmail": sum(1 for i in items if i["hasEmail"]), "items": items}


@api.post("/admin/app-access/grant")
async def admin_app_access_grant(body: dict, request: Request):
    """Da acceso a la app a UN cliente (con servicio activo): crea usuario y envía credenciales."""
    await require_admin(request)
    fid = (body or {}).get("fiscalId")
    if not fid:
        raise HTTPException(status_code=400, detail="fiscalId requerido")
    cust = await db.customers.find_one({"fiscalId": fid})
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    if not cust.get("email"):
        raise HTTPException(status_code=400, detail="El cliente no tiene email; añádelo primero en su ficha")
    active = await db.lines.count_documents({"fiscalId": fid, "status": "ACTIVE"})
    if active == 0:
        raise HTTPException(status_code=400, detail="El cliente no tiene servicios activos")
    if await db.users.find_one({"$or": [{"fiscalId": fid, "role": "client"}, {"email": cust["email"].lower()}]}):
        raise HTTPException(status_code=409, detail="Este cliente ya tiene acceso a la app")
    await _ensure_client_access(cust)
    return {"ok": True, "emailed": True, "email": cust["email"]}


@api.post("/admin/app-access/grant-all")
async def admin_app_access_grant_all(request: Request):
    """Da acceso a la app a TODOS los clientes con servicio activo que aún no lo tienen (y tienen email)."""
    await require_admin(request)
    items = await _eligible_customers_for_access()
    granted = 0
    skipped_no_email = 0
    for it in items:
        if not it["hasEmail"]:
            skipped_no_email += 1
            continue
        cust = await db.customers.find_one({"fiscalId": it["fiscalId"]})
        if cust:
            await _ensure_client_access(cust)
            granted += 1
    await log_event("system", "info", f"Accesos a la app concedidos en masa · {granted} cliente(s)")
    return {"ok": True, "granted": granted, "skippedNoEmail": skipped_no_email}


# ------------------------- dashboard -------------------------
@api.get("/dashboard/stats")
async def dashboard_stats(request: Request):
    user = await require_perm(request, "dashboard.view")
    is_reseller = user.get("role") == "reseller"
    if is_reseller:
        owned = await db.customers.find(_cust_scope(user)).to_list(3000)
        fids = [c["fiscalId"] for c in owned]
        cust_q = _cust_scope(user)
        line_q = {"fiscalId": {"$in": fids}}
        order_q = {"ownerId": str(user["_id"])}
    else:
        cust_q, line_q, order_q = {}, {}, {}
    line_q = {**line_q, "status": {"$ne": "REMOVED"}}  # excluye líneas desvinculadas
    customers = await db.customers.count_documents(cust_q)
    active_lines = await db.lines.count_documents({**line_q, "status": "ACTIVE"})
    total_lines = await db.lines.count_documents(line_q)
    open_tickets = await db.tickets.count_documents({"status": {"$ne": "CLOSED"}}) if not is_reseller else 0
    recent_orders = await db.orders.find(order_q).sort("created", -1).to_list(6)
    if is_reseller:
        comms = await db.commissions.find({"resellerId": str(user["_id"])}).to_list(5000)
        revenue = round(sum(c.get("amount", 0) for c in comms), 2)
        pending_inv = 0
    else:
        paid = await db.invoices.find({"status": "paid"}).to_list(1000)
        revenue = round(sum(i["total"] for i in paid), 2)
        pending_inv = await db.invoices.count_documents({"status": "pending"})
    lines = await db.lines.find(line_q).to_list(2000)
    by_family = {}
    for l in lines:
        by_family[l["family"]] = by_family.get(l["family"], 0) + 1
    return {
        "customers": customers,
        "activeLines": active_lines,
        "totalLines": total_lines,
        "openTickets": open_tickets,
        "revenue": revenue,
        "revenueLabel": "Comisiones" if is_reseller else "Ingresos",
        "pendingInvoices": pending_inv,
        "recentOrders": [clean(o) for o in recent_orders],
        "linesByFamily": [{"name": k, "value": v} for k, v in by_family.items()],
        "connection": {"live": likes_client.CONNECTION_STATE["live"],
                       "error": likes_client.CONNECTION_STATE["last_error"]},
    }


# ------------------------- customers -------------------------
@api.get("/customers")
async def list_customers(request: Request, q: Optional[str] = None):
    user = await require_perm(request, "customers.view")
    query = dict(_cust_scope(user))
    if q:
        search = {"$or": [{"name": {"$regex": q, "$options": "i"}},
                          {"fiscalId": {"$regex": q, "$options": "i"}},
                          {"email": {"$regex": q, "$options": "i"}}]}
        query = {"$and": [query, search]} if query else search
    customers = await db.customers.find(query).sort("created", -1).to_list(500)
    out = []
    for c in customers:
        c = clean(c)
        c["linesCount"] = await db.lines.count_documents({"fiscalId": c["fiscalId"]})
        out.append(c)
    return out


@api.post("/customers")
async def create_customer(body: CustomerCreate, request: Request):
    user = await require_perm(request, "customers.edit")
    body.fiscalId = _norm_fiscal(body.fiscalId)
    if await db.customers.find_one({"fiscalId": {"$regex": f"^{re.escape(body.fiscalId)}$", "$options": "i"}}):
        raise HTTPException(status_code=400, detail="Ya existe un cliente con ese NIF/NIE")
    doc = {
        "fiscalId": body.fiscalId, "customerType": body.customerType, "fiscalIdType": body.fiscalIdType, "name": body.name,
        "firstSurname": body.firstSurname, "lastSurname": body.lastSurname,
        "email": body.email.lower(), "contactPhone": body.contactPhone,
        "iban": body.iban, "paymentMethod": body.paymentMethod,
        "billingAddress": {"street": body.street, "streetNumber": body.streetNumber,
                           "postalCode": body.postalCode, "cityName": body.cityName,
                           "provinceName": body.provinceName},
        "ownerId": str(user["_id"]) if user.get("role") == "reseller" else None,
        "created": now_iso(),
    }
    await db.customers.insert_one(doc)
    # portal access
    if body.createPortalAccess and body.portalPassword:
        if not await db.users.find_one({"email": body.email.lower()}):
            await db.users.insert_one({
                "email": body.email.lower(), "password_hash": hash_password(body.portalPassword),
                "name": f"{body.name} {body.firstSurname}".strip(), "role": "client",
                "fiscalId": body.fiscalId, "created_at": now_iso()})
    # Correo de bienvenida profesional al área de cliente
    _spawn_bg(_send_welcome_roky(body.email.lower(), f"{body.name} {body.firstSurname}".strip()))
    return clean(doc)


@api.get("/customers/{fiscalId}")
async def get_customer(fiscalId: str, request: Request):
    user = await current_user(request)
    fid = await scope_fiscal(user, fiscalId)
    if user.get("role") == "client" and fid != fiscalId:
        raise HTTPException(status_code=403, detail="No autorizado")
    cust = await db.customers.find_one({"fiscalId": fiscalId, **_cust_scope(user)})
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    if user.get("role") == "reseller":
        keys = ["fiscalId", "customerType", "name", "firstSurname", "lastSurname", "email", "contactPhone",
                "street", "streetNumber", "postalCode", "cityName", "provinceName", "created"]
        c = clean(cust)
        invs = await db.invoices.find({"fiscalId": fiscalId, "status": {"$ne": "paid"}}).sort("date", -1).to_list(200)
        return {"customer": {k: c.get(k) for k in keys if c.get(k) is not None}, "invoices": [clean(i) for i in invs], "reduced": True}
    lines = await db.lines.find({"fiscalId": fiscalId}).to_list(200)
    subs = await db.subscriptions.find({"fiscalId": fiscalId}).to_list(200)
    invs = await db.invoices.find({"fiscalId": fiscalId}).sort("date", -1).to_list(200)
    return {"customer": clean(cust), "lines": [clean(_enrich_line(l)) for l in lines],
            "subscriptions": [clean(s) for s in subs], "invoices": [clean(i) for i in invs]}


@api.post("/customers/{fiscalId}/billing")
async def update_customer_billing(fiscalId: str, body: CustomerBillingBody, request: Request):
    """Actualiza los datos de cobro del cliente (IBAN, método de pago) desde el perfil del CRM."""
    await require_perm(request, "billing.manage")
    cust = await db.customers.find_one({"fiscalId": fiscalId})
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    updates = {}
    if body.iban is not None:
        updates["iban"] = body.iban.replace(" ", "").upper().strip()
    if body.paymentMethod is not None:
        updates["paymentMethod"] = body.paymentMethod
    if updates:
        await db.customers.update_one({"fiscalId": fiscalId}, {"$set": updates})
        await log_event("billing", "info", f"Datos de cobro actualizados · {fiscalId}", {"fiscalId": fiscalId})
    cust = await db.customers.find_one({"fiscalId": fiscalId})
    return clean(cust)


@api.post("/customers/{fiscalId}/contact")
async def update_customer_contact(fiscalId: str, body: CustomerContactBody, request: Request):
    """Actualiza desde el CRM los datos de contacto del cliente: nombre, apellidos, email,
    teléfono y dirección. Si cambia el email (que es su usuario de acceso al portal), se
    sincroniza también su login de cliente. El NIF/NIE no es editable (es la clave del cliente)."""
    await require_perm(request, "customers.edit")
    cust = await db.customers.find_one({"fiscalId": fiscalId})
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")

    updates = {}
    for f in ["name", "firstSurname", "lastSurname"]:
        v = getattr(body, f)
        if v is not None:
            updates[f] = v.strip()
    if body.contactPhone is not None:
        updates["contactPhone"] = body.contactPhone.strip()
    addr = dict(cust.get("billingAddress") or {})
    addr_changed = False
    for f in ["street", "streetNumber", "postalCode", "cityName", "provinceName"]:
        v = getattr(body, f)
        if v is not None:
            addr[f] = v.strip()
            addr_changed = True
    if addr_changed:
        updates["billingAddress"] = addr

    new_email = None
    if body.email is not None:
        new_email = body.email.strip().lower()
        if not EMAIL_RE.match(new_email):
            raise HTTPException(status_code=400, detail="El email no es válido")
        if new_email != (cust.get("email") or "").lower():
            clash = await db.users.find_one({"email": new_email, "fiscalId": {"$ne": fiscalId}})
            if clash:
                raise HTTPException(status_code=400, detail="Ese email ya está en uso por otra cuenta")
            updates["email"] = new_email
        else:
            new_email = None

    if updates:
        await db.customers.update_one({"fiscalId": fiscalId}, {"$set": updates})
        await log_event("customers", "info", f"Datos de contacto actualizados · {fiscalId}", {"fiscalId": fiscalId})
    if new_email:
        u = await db.users.find_one({"fiscalId": fiscalId, "role": "client"})
        if u:
            await db.users.update_one({"_id": u["_id"]}, {"$set": {"email": new_email}})
            await log_event("customers", "info",
                            f"Email de acceso del cliente actualizado · {fiscalId} · {new_email}",
                            {"fiscalId": fiscalId})
    cust = await db.customers.find_one({"fiscalId": fiscalId})
    return clean(cust)


@api.delete("/customers/{fiscalId}")
@api.post("/customers/{fiscalId}/delete")
async def delete_customer(fiscalId: str, request: Request):
    """Elimina un cliente del CRM (p.ej. un duplicado). Bloqueado si tiene líneas activas,
    para no borrar por error el cliente real. Usa coincidencia EXACTA del NIF/NIE."""
    await require_perm(request, "customers.edit")
    cust = await db.customers.find_one({"fiscalId": fiscalId})
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    active = await db.lines.count_documents({"fiscalId": fiscalId, "status": "ACTIVE"})
    if active > 0:
        raise HTTPException(status_code=400,
            detail=f"El cliente tiene {active} línea(s) activa(s). No se puede eliminar (parece el cliente real, no el duplicado).")
    await db.customers.delete_one({"fiscalId": fiscalId})
    # limpiar registros locales asociados a ese NIF exacto
    await db.lines.delete_many({"fiscalId": fiscalId})
    await db.applications.delete_many({"fiscalId": fiscalId})
    await db.invoices.delete_many({"fiscalId": fiscalId, "status": {"$ne": "paid"}})
    await db.users.delete_many({"fiscalId": fiscalId, "role": "client"})
    await log_event("customers", "info", f"Cliente eliminado del CRM · {fiscalId}", {"fiscalId": fiscalId})
    return {"ok": True, "deleted": fiscalId}





# ------------------------- lines -------------------------
@api.get("/lines")
async def list_lines(request: Request):
    user = await require_perm(request, "lines.view")
    query = {"status": {"$ne": "REMOVED"}}  # oculta líneas desvinculadas (cambio de titular / baja)
    if user.get("role") == "reseller":
        owned = await db.customers.find(_cust_scope(user)).to_list(2000)
        query["fiscalId"] = {"$in": [c["fiscalId"] for c in owned]}
    lines = await db.lines.find(query).sort("created", -1).to_list(1000)
    return [clean(l) for l in lines]


@api.get("/lines/{lineNumber}")
async def get_line(lineNumber: str, request: Request):
    user = await current_user(request)
    line = await db.lines.find_one({"lineNumber": lineNumber})
    if not line:
        raise HTTPException(status_code=404, detail="Línea no encontrada")
    if user.get("role") == "client" and line["fiscalId"] != user.get("fiscalId"):
        raise HTTPException(status_code=403, detail="No autorizado")
    if user.get("role") == "reseller" and line.get("fiscalId") not in await reseller_fids(user):
        raise HTTPException(status_code=403, detail="No autorizado")
    line = await _refresh_line_live(line)
    line = _enrich_line(line)
    cust = await db.customers.find_one({"fiscalId": line.get("fiscalId")})
    if cust:
        full_name = " ".join(filter(None, [cust.get("name"), cust.get("firstSurname"),
                                            cust.get("lastSurname")])).strip()
        line["titular"] = {
            "name": full_name or line.get("titularName"),
            "fiscalId": cust.get("fiscalId"), "customerType": cust.get("customerType"),
            "email": cust.get("email"), "phone": cust.get("contactPhone"),
        }
    elif line.get("titularName"):
        line["titular"] = {"name": line.get("titularName"), "fiscalId": line.get("fiscalId")}
    line["activationDate"] = line.get("activationDate") or line.get("created")
    return clean(line)


@api.delete("/lines/{lineNumber}")
@api.post("/lines/{lineNumber}/delete")
async def delete_line(lineNumber: str, request: Request):
    """Elimina una línea SOLO del CRM (no toca Likes). Útil para limpiar datos manuales/de prueba.
    Nota: si la línea existe en Likes, volverá a aparecer en la próxima reconciliación."""
    await require_perm(request, "lines.manage")
    line = await db.lines.find_one({"lineNumber": lineNumber})
    if not line:
        raise HTTPException(status_code=404, detail="Línea no encontrada")
    await db.lines.delete_one({"lineNumber": lineNumber})
    await db.subscriptions.delete_many({"lineNumber": lineNumber})
    await log_event("lines", "info", f"Línea {lineNumber} eliminada del CRM (limpieza manual)")
    return {"ok": True, "deleted": lineNumber}



@api.post("/lines/{lineNumber}/toggle-block")
async def toggle_block(lineNumber: str, request: Request):
    user = await current_user(request)
    line = await db.lines.find_one({"lineNumber": lineNumber})
    if not line:
        raise HTTPException(status_code=404, detail="Línea no encontrada")
    if user.get("role") == "client" and line["fiscalId"] != user.get("fiscalId"):
        raise HTTPException(status_code=403, detail="No autorizado")
    new_status = "SUSPENDED" if line["status"] == "ACTIVE" else "ACTIVE"
    await db.lines.update_one({"lineNumber": lineNumber}, {"$set": {"status": new_status}})
    likes_sync = None
    if await asyncio.to_thread(likes_client.get_token):
        _d, err = await asyncio.to_thread(likes_client.block_line_remote, lineNumber, block=(new_status == "SUSPENDED"))
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes toggle-block %s: %s", lineNumber, err)
    return {"lineNumber": lineNumber, "status": new_status, "likesSync": likes_sync}


@api.put("/lines/{lineNumber}/svas")
async def update_svas(lineNumber: str, body: SvaUpdate, request: Request):
    user = await current_user(request)
    line = await db.lines.find_one({"lineNumber": lineNumber})
    if not line:
        raise HTTPException(status_code=404, detail="Línea no encontrada")
    if user.get("role") == "client" and line.get("fiscalId") != user.get("fiscalId"):
        raise HTTPException(status_code=403, detail="No autorizado")
    svas = line.get("svas") or []
    updates = {s.get("code"): s.get("status") for s in body.svas if s.get("code") is not None}
    seen = set()
    for s in svas:
        c = s.get("code")
        seen.add(c)
        if c in updates:
            s["status"] = bool(updates[c])
    for code, status in updates.items():
        if code not in seen:
            svas.append({"code": code, "status": bool(status)})
    await db.lines.update_one({"lineNumber": lineNumber}, {"$set": {"svas": svas}})
    # Sincronizar con Likes (fail-safe: si falla, el cambio local queda igual)
    likes_sync = None
    if updates and await asyncio.to_thread(likes_client.get_token):
        payload = [{"code": c, "status": bool(st)} for c, st in updates.items()]
        _data, err = await asyncio.to_thread(likes_client.set_line_svas, lineNumber, payload)
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes set_line_svas %s: %s", lineNumber, err)
    return {"success": True, "svas": svas, "likesSync": likes_sync}


# ------------------------- gestión avanzada de líneas (admin/agente) -------------------------
async def _get_line_admin(lineNumber, request, perm="lines.support"):
    await require_perm(request, perm)
    line = await db.lines.find_one({"lineNumber": lineNumber})
    if not line:
        raise HTTPException(status_code=404, detail="Línea no encontrada")
    return line


@api.post("/lines/{lineNumber}/bono")
async def add_bono(lineNumber: str, body: dict, request: Request):
    line = await _get_line_admin(lineNumber, request)
    gb = float(body.get("gb", 0))
    if gb <= 0:
        raise HTTPException(status_code=400, detail="Indica los GB del bono")
    new_total = (line.get("totalGB") or 0) + gb
    bonos = line.get("bonos", [])
    bonos.append({"gb": gb, "date": now_iso()})
    await db.lines.update_one({"lineNumber": lineNumber}, {"$set": {"totalGB": new_total, "bonos": bonos}})
    await log_event("order", "success", f"Bono de {gb:.0f}GB añadido a la línea {lineNumber}")
    return {"lineNumber": lineNumber, "totalGB": new_total}


@api.put("/lines/{lineNumber}/spend-limit")
async def set_spend_limit(lineNumber: str, body: dict, request: Request):
    await _get_line_admin(lineNumber, request)
    limit = float(body.get("limit", 0))
    auto_cut = bool(body.get("autoCut", False))
    await db.lines.update_one({"lineNumber": lineNumber},
                              {"$set": {"spendLimit": limit, "autoCut": auto_cut, "creditLimit": limit}})
    likes_sync = None
    if await asyncio.to_thread(likes_client.get_token):
        _d, err = await asyncio.to_thread(likes_client.set_credit_limit_remote, lineNumber, limit)
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes credit-limit %s: %s", lineNumber, err)
    return {"lineNumber": lineNumber, "spendLimit": limit, "autoCut": auto_cut, "likesSync": likes_sync}


@api.put("/lines/{lineNumber}/roaming")
async def set_roaming(lineNumber: str, body: dict, request: Request):
    await _get_line_admin(lineNumber, request)
    enabled = bool(body.get("enabled", False))
    await db.lines.update_one({"lineNumber": lineNumber}, {"$set": {"roaming": enabled}})
    likes_sync = None
    if await asyncio.to_thread(likes_client.get_token):
        _d, err = await asyncio.to_thread(likes_client.set_line_svas, lineNumber, [{"code": "ROAMING", "status": enabled}])
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes roaming %s: %s", lineNumber, err)
    await log_event("order", "info", f"Roaming {'activado' if enabled else 'desactivado'} · línea {lineNumber}")
    return {"lineNumber": lineNumber, "roaming": enabled, "likesSync": likes_sync}


@api.put("/lines/{lineNumber}/barring")
async def set_barring(lineNumber: str, body: dict, request: Request):
    await _get_line_admin(lineNumber, request)
    barrings = {"premium": bool(body.get("premium", False)),
                "international": bool(body.get("international", False)),
                "dataRoaming": bool(body.get("dataRoaming", False)),
                "voicemail": bool(body.get("voicemail", False))}
    await db.lines.update_one({"lineNumber": lineNumber}, {"$set": {"barrings": barrings}})
    # Un "barring" activo = desactivar el SVA correspondiente en Likes
    likes_sync = None
    if await asyncio.to_thread(likes_client.get_token):
        svas = [{"code": "OUTBOUND_PREMIUM_CALLS", "status": not barrings["premium"]},
                {"code": "INTERNATIONAL_OUTBOUND_CALLS", "status": not barrings["international"]},
                {"code": "ROAMING", "status": not barrings["dataRoaming"]},
                {"code": "VOICEMAIL", "status": not barrings["voicemail"]}]
        _d, err = await asyncio.to_thread(likes_client.set_line_svas, lineNumber, svas)
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes barring %s: %s", lineNumber, err)
    return {"lineNumber": lineNumber, "barrings": barrings, "likesSync": likes_sync}


@api.put("/lines/{lineNumber}/call-forward")
async def set_call_forward(lineNumber: str, body: dict, request: Request):
    await _get_line_admin(lineNumber, request)
    cf = {"enabled": bool(body.get("enabled", False)), "number": body.get("number", ""),
          "voicemail": bool(body.get("voicemail", False))}
    await db.lines.update_one({"lineNumber": lineNumber}, {"$set": {"callForward": cf}})
    likes_sync = None
    if await asyncio.to_thread(likes_client.get_token):
        svas = [{"code": "FORWARD_UNCONDITIONAL", "status": cf["enabled"]},
                {"code": "VOICEMAIL", "status": cf["voicemail"]}]
        _d, err = await asyncio.to_thread(likes_client.set_line_svas, lineNumber, svas)
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes call-forward %s: %s", lineNumber, err)
    return {"lineNumber": lineNumber, "callForward": cf, "likesSync": likes_sync}


@api.post("/lines/{lineNumber}/suspend")
async def suspend_line(lineNumber: str, body: dict, request: Request):
    await _get_line_admin(lineNumber, request)
    reason = body.get("reason", "temporal")
    await db.lines.update_one({"lineNumber": lineNumber},
                              {"$set": {"status": "SUSPENDED", "suspendReason": reason}})
    likes_sync = None
    if await asyncio.to_thread(likes_client.get_token):
        _d, err = await asyncio.to_thread(likes_client.block_line_remote, lineNumber, block=True)
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes block %s: %s", lineNumber, err)
    await log_event("order", "warning", f"Línea {lineNumber} suspendida ({reason})")
    return {"lineNumber": lineNumber, "status": "SUSPENDED", "likesSync": likes_sync}


@api.post("/lines/{lineNumber}/reactivate")
async def reactivate_line(lineNumber: str, request: Request):
    await _get_line_admin(lineNumber, request)
    await db.lines.update_one({"lineNumber": lineNumber},
                              {"$set": {"status": "ACTIVE"}, "$unset": {"suspendReason": ""}})
    likes_sync = None
    if await asyncio.to_thread(likes_client.get_token):
        _d, err = await asyncio.to_thread(likes_client.block_line_remote, lineNumber, block=False)
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes unblock %s: %s", lineNumber, err)
    await log_event("order", "success", f"Línea {lineNumber} reactivada")
    return {"lineNumber": lineNumber, "status": "ACTIVE", "likesSync": likes_sync}


@api.post("/lines/{lineNumber}/terminate")
async def terminate_line(lineNumber: str, body: dict, request: Request):
    line = await _get_line_admin(lineNumber, request)
    likes_sync = None
    # Likes no expone baja definitiva de línea main: bloqueamos en Likes para cortar servicio.
    if await asyncio.to_thread(likes_client.get_token):
        _d, err = await asyncio.to_thread(likes_client.block_line_remote, lineNumber, block=True)
        likes_sync = {"synced": err is None, "error": err,
                      "note": "Baja definitiva requiere ticket en Likes; línea bloqueada."}
        if err:
            logger.warning("Likes terminate/block %s: %s", lineNumber, err)
    await db.lines.update_one({"lineNumber": lineNumber},
                              {"$set": {"status": "TERMINATED", "terminateReason": body.get("reason", ""),
                                        "terminatedAt": now_iso()}})
    await log_event("order", "warning", f"Baja de línea {lineNumber}")
    return {"lineNumber": lineNumber, "status": "TERMINATED", "likesSync": likes_sync}


@api.post("/lines/{lineNumber}/transfer")
async def transfer_line(lineNumber: str, body: dict, request: Request):
    line = await _get_line_admin(lineNumber, request)
    new_fiscal = body.get("newFiscalId", "").strip()
    dest = await db.customers.find_one({"fiscalId": new_fiscal})
    if not dest:
        raise HTTPException(status_code=404, detail="El nuevo titular no existe como cliente")
    actual_fiscal = line.get("fiscalId")
    subs = await db.subscriptions.find({"products.lineNumber": lineNumber}).to_list(50)
    sub_ids = [s.get("subscriptionId") for s in subs if s.get("subscriptionId")]
    likes_sync = None
    if await asyncio.to_thread(likes_client.get_token) and sub_ids:
        _d, err = await asyncio.to_thread(likes_client.change_titular_remote, sub_ids, actual_fiscal, new_fiscal)
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes changeTitular %s: %s", lineNumber, err)
    await db.lines.update_one({"lineNumber": lineNumber}, {"$set": {"fiscalId": new_fiscal}})
    await db.subscriptions.update_many({"products.lineNumber": lineNumber}, {"$set": {"fiscalId": new_fiscal}})
    await log_event("order", "info", f"Cambio de titular línea {lineNumber} → {new_fiscal}")
    return {"lineNumber": lineNumber, "fiscalId": new_fiscal, "likesSync": likes_sync}


@api.post("/lines/{lineNumber}/change-number")
async def change_number(lineNumber: str, request: Request):
    line = await _get_line_admin(lineNumber, request)
    is_mobile = line.get("family") == "Mobile"
    new_number = ("6" if is_mobile else "9") + str(uuid.uuid4().int)[:8]
    await db.lines.update_one({"lineNumber": lineNumber}, {"$set": {"lineNumber": new_number}})
    await db.subscriptions.update_many({"products.lineNumber": lineNumber},
                                       {"$set": {"products.$[e].lineNumber": new_number}},
                                       array_filters=[{"e.lineNumber": lineNumber}])
    await log_event("order", "info", f"Cambio de número {lineNumber} → {new_number}")
    return {"oldNumber": lineNumber, "lineNumber": new_number}


# ------------------------- subscriptions -------------------------
@api.get("/subscriptions")
async def list_subscriptions(request: Request, fiscalId: Optional[str] = None):
    user = await current_user(request)
    fid = await scope_fiscal(user, fiscalId)
    query = {"fiscalId": fid} if fid else {}
    subs = await db.subscriptions.find(query).to_list(500)
    return [clean(s) for s in subs]


@api.post("/subscriptions/change-tariff")
async def change_tariff(body: TariffChange, request: Request):
    user = await current_user(request)
    sub = await db.subscriptions.find_one({"subscriptionId": body.subscriptionId})
    if not sub:
        raise HTTPException(status_code=404, detail="Suscripción no encontrada")
    if user.get("role") == "client" and sub["fiscalId"] != user.get("fiscalId"):
        raise HTTPException(status_code=403, detail="No autorizado")
    prod = await _get_tariff(body.newProductId)
    if not prod:
        raise HTTPException(status_code=400, detail="Producto no válido")
    products = sub.get("products", [])
    if products:
        products[0].update({"productId": prod["productId"], "productName": prod["productName"],
                            "price": prod["price"], "finalPrice": round(prod["price"] * 1.21, 2)})
    await db.subscriptions.update_one({"subscriptionId": body.subscriptionId},
                                      {"$set": {"products": products, "pendingChange": False}})
    # actualizar línea asociada
    ln = products[0].get("lineNumber") if products else None
    if ln:
        await db.lines.update_one({"lineNumber": ln},
                                  {"$set": {"productId": prod["productId"], "productName": prod["productName"],
                                            "price": prod["price"]}})
    likes_sync = None
    if await asyncio.to_thread(likes_client.get_token):
        likes_pid = prod.get("likesProductId") or prod["productId"]
        _d, err = await asyncio.to_thread(
            likes_client.change_product_remote,
            body.subscriptionId, sub.get("fiscalId"), likes_pid,
            sub.get("family") or prod.get("family"), line_number=ln)
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes changeProduct %s: %s", body.subscriptionId, err)
    return {"success": True, "productName": prod["productName"], "likesSync": likes_sync}


# ------------------------- orders / service creation -------------------------
async def _next_invoice_number():
    counter = await db.counters.find_one_and_update(
        {"_id": "invoice"}, {"$inc": {"seq": 1}}, upsert=True, return_document=True)
    seq = counter["seq"] if counter and "seq" in counter else 1
    return f"GRK-{datetime.now().year}-{seq:05d}"


async def _next_contract_number():
    counter = await db.counters.find_one_and_update(
        {"_id": "contract"}, {"$inc": {"seq": 1}}, upsert=True, return_document=True)
    seq = counter["seq"] if counter and "seq" in counter else 1
    return f"CTR-{datetime.now().year}-{seq:05d}"


def _is_islands(postal_code):
    """Canarias (35xxx, 38xxx) y Baleares (07xxx) tienen tarifa de envío distinta."""
    p = (postal_code or "").strip()
    return p[:2] in ("35", "38", "07")


def _proration(monthly_price, billing_day=5):
    """Parte proporcional de la cuota según los días que quedan hasta la próxima facturación (día {billing_day})."""
    import calendar
    today = datetime.now(timezone.utc)
    dim = calendar.monthrange(today.year, today.month)[1]
    billing_day = max(1, min(28, int(billing_day or 5)))
    if today.day < billing_day:
        next_bill = today.replace(day=billing_day)
    else:
        y = today.year + (1 if today.month == 12 else 0)
        m = 1 if today.month == 12 else today.month + 1
        next_bill = today.replace(year=y, month=m, day=billing_day)
    days_left = max(1, (next_bill.date() - today.date()).days)
    prorated = round(float(monthly_price or 0) * days_left / dim, 2)
    return prorated, days_left


def _prev_month_bounds(now):
    """Devuelve (primer_dia, ultimo_dia) del MES ANTERIOR a `now` (fechas date)."""
    first_of_this = now.replace(day=1)
    last_prev = (first_of_this - timedelta(days=1)).date()
    first_prev = last_prev.replace(day=1)
    return first_prev, last_prev


def _parse_dt(value):
    """Parsea una fecha ISO (o devuelve None) de forma tolerante."""
    if not value:
        return None
    try:
        s = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        return dt.date() if hasattr(dt, "date") else dt
    except Exception:
        return None


def _arrears_line_amount(price, activation_value, now):
    """Importe VENCIDO de una línea para el cobro del día de facturación (cobra el mes anterior ya consumido).
    - Activada antes del mes anterior → cuota completa.
    - Activada durante el mes anterior → prorrateo desde la activación hasta fin del mes anterior.
    - Activada después del mes anterior (aún no consumió ese mes) → 0 (no se factura todavía).
    Devuelve (importe, dias, tipo)."""
    import calendar
    price = float(price or 0)
    p_start, p_end = _prev_month_bounds(now)
    dim = calendar.monthrange(p_start.year, p_start.month)[1]
    act = _parse_dt(activation_value)
    if act is None or act < p_start:
        return round(price, 2), dim, "full"
    if act > p_end:
        return 0.0, 0, "future"
    # Prorrateo EXACTO de Likes: días desde la activación hasta fin de mes (INCLUSIVE)
    # ÷ días reales del mes. Ej: alta día 25 de agosto (31d) → 7 días → precio × 7/31.
    dias = dim - act.day + 1
    amount = price * dias / dim
    return round(amount, 2), dias, ("full" if dias >= dim else "prorated")




async def _create_invoice(customer, product, status="pending", first=True):
    number = await _next_invoice_number()
    ba = customer.get("billingAddress", {}) or {}
    address = f"{ba.get('street', '')} {ba.get('streetNumber', '')}, {ba.get('postalCode', '')} {ba.get('cityName', '')} ({ba.get('provinceName', '')})".strip()
    settings = await get_app_settings()
    billing_day = int(settings.get("billingDay", 5) or 5)
    mobile_lines = await db.lines.find({"fiscalId": customer["fiscalId"], "family": "Mobile"}).to_list(50)
    consumption = [_line_usage(l) for l in mobile_lines]
    now = datetime.now(timezone.utc)
    items = []
    if first:
        # PRIMERA factura del alta: registro del alta SIN cargos. El envío de SIM física se
        # cobra al guardar la tarjeta (checkout) y la cuota mensual VENCIDA se cobra el día
        # {billing_day} desde el job (el 1er cobro prorratea los días ya consumidos).
        shipping = 0.0
        prorated, days_left = 0.0, 0
    else:
        # Facturación RECURRENTE (mensual): cuota completa, sin envío ni prorrateo.
        shipping = 0.0
        prorated = round(float(product["price"] or 0), 2)
        days_left = 0
        items.append({"description": product["productName"],
                      "detail": f"Cuota mensual · {_period_label(now)}",
                      "quantity": 1, "amount": round(float(product["price"] or 0), 2)})
    total = round(sum(i["amount"] for i in items), 2)
    subtotal = round(total / 1.21, 2)
    tax = round(total - subtotal, 2)
    inv = {
        "invoiceNumber": number, "fiscalId": customer["fiscalId"],
        "customerName": f"{customer['name']} {customer.get('firstSurname', '')}".strip().upper(),
        "customerEmail": customer.get("email"), "customerAddress": address,
        "items": items, "subtotal": subtotal, "tax": tax, "total": total,
        "shippingFee": round(shipping, 2), "proratedAmount": prorated, "daysProrated": days_left,
        "isFirstInvoice": first, "billingDay": billing_day,
        "status": status, "date": now.isoformat(),
        "period": _period_label(now), "dueDate": (now + timedelta(days=30)).isoformat(),
        "paymentMethod": customer.get("paymentMethod", "NO"),
        "consumption": consumption,
    }
    res = await db.invoices.insert_one(inv)
    inv["_id"] = res.inserted_id
    if total > 0:
        await _email_invoice(inv)
    return inv


def _mail_invoice_body(inv):
    paid = inv.get("status") == "paid"
    name = (inv.get("customerName") or "").title()
    if paid:
        title = f"Tu factura {inv['invoiceNumber']} (pagada)"
        intro = (f"Hola {name},<br><br>Adjuntamos tu factura <b>{inv['invoiceNumber']}</b> "
                 f"por importe de <b>{inv['total']:.2f} €</b> (periodo {inv.get('period','')}), "
                 "que ha sido <b>abonada correctamente</b>. Gracias por confiar en GoRoky.")
    else:
        title = f"Nueva factura {inv['invoiceNumber']}"
        intro = (f"Hola {name},<br><br>Se ha emitido tu factura <b>{inv['invoiceNumber']}</b> "
                 f"por importe de <b>{inv['total']:.2f} €</b> (periodo {inv.get('period','')}). "
                 "La tienes adjunta en este email y disponible en tu área de clientes.")
    return emailer.base_template(title, intro)


async def _email_invoice(inv):
    """Envía la factura al cliente por email con el PDF adjunto (en toda creación de factura)."""
    to = inv.get("customerEmail")
    if not to:
        return False
    try:
        pdf_bytes = generate_invoice_pdf(inv)
        attachment = {"filename": f"{inv['invoiceNumber']}.pdf",
                      "content": base64.b64encode(pdf_bytes).decode("utf-8")}
    except Exception as e:  # noqa
        await log_event("email", "error", f"No se pudo generar el PDF de {inv.get('invoiceNumber')}: {str(e)[:100]}")
        attachment = None
    subject = (f"Factura {inv['invoiceNumber']} pagada · GoRoky" if inv.get("status") == "paid"
               else f"Nueva factura {inv['invoiceNumber']} · GoRoky")
    ok = await _send_mail_safe("email", to, subject, _mail_invoice_body(inv),
                               attachments=[attachment] if attachment else None)
    if ok:
        await db.invoices.update_one({"_id": inv["_id"]}, {"$set": {"emailedAt": now_iso()}})
    return ok


_bg_tasks = set()


def _spawn_bg(coro):
    """Lanza una corrutina en segundo plano manteniendo la referencia (evita que el GC la cancele)."""
    t = asyncio.create_task(coro)
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)
    return t


async def _post_create_order_bg(fiscal_id, order_id):
    """Tras crear el alta en Likes: reconcilia los datos reales y crea los registros dependientes
    (comisión, instalación, portabilidad). Se ejecuta fuera de la petición HTTP."""
    try:
        await likes_reconcile.reconcile_customer(db, fiscal_id)
    except Exception as e:  # noqa
        logger.warning("reconcile create_order bg %s: %s", fiscal_id, e)
    order = await db.orders.find_one({"orderId": order_id})
    if not order:
        return
    likes_pid = order.get("likesProductId") or order.get("productId")
    line = await db.lines.find_one(
        {"fiscalId": fiscal_id, "productId": {"$in": [likes_pid, order.get("productId")]}, "source": "likes"},
        sort=[("likesSyncedAt", -1)])
    if not line:
        line = await db.lines.find_one({"fiscalId": fiscal_id, "source": "likes"}, sort=[("likesSyncedAt", -1)])
    line_number = (line or {}).get("lineNumber")
    if not line_number:
        return
    await db.orders.update_one({"orderId": order_id},
                               {"$set": {"lineNumber": line_number,
                                         "status": (line or {}).get("status") or "PROVISIONING"}})
    customer = await db.customers.find_one({"fiscalId": fiscal_id}) or {}
    cust_name = order.get("customerName")
    owner_id = order.get("ownerId")
    if owner_id:
        owner = await db.users.find_one({"_id": _OID(owner_id)})
        if owner and owner.get("role") == "reseller" and (owner.get("commissionPerSim") or 0) > 0:
            if not await db.commissions.find_one({"lineNumber": line_number, "resellerId": owner_id}):
                await db.commissions.insert_one({
                    "commissionId": str(uuid.uuid4().int)[:10], "resellerId": owner_id,
                    "resellerName": owner.get("name"), "lineNumber": line_number,
                    "customerName": cust_name, "amount": owner["commissionPerSim"],
                    "created": now_iso()})
    if order.get("family") in ("Fiber", "TV"):
        if not await db.installations.find_one({"lineNumber": line_number}):
            await db.installations.insert_one({
                "installationId": str(uuid.uuid4().int)[:12], "fiscalId": fiscal_id,
                "customerName": cust_name, "lineNumber": line_number,
                "productName": order.get("productName"), "status": "PENDING_APPOINTMENT",
                "address": (customer.get("billingAddress") or {}).get("street", ""),
                "appointment": None, "created": now_iso()})
    if order.get("portability"):
        if not await db.portabilities.find_one({"lineNumber": line_number, "type": "IN"}):
            await db.portabilities.insert_one({
                "portabilityId": str(uuid.uuid4().int)[:12], "fiscalId": fiscal_id,
                "customerName": cust_name, "lineNumber": line_number,
                "type": "IN", "donorOperatorId": order.get("donorOperatorId"),
                "status": "IN_PROGRESS", "created": now_iso()})
    await log_event("order", "success",
                    f"Datos reconciliados · orden {order_id} · línea {line_number}",
                    {"orderId": order_id})


@api.get("/orders")
async def list_orders(request: Request):
    user = await require_perm(request, "orders.manage")
    orders = await db.orders.find(dict(_scope(user))).sort("created", -1).to_list(500)
    return [clean(o) for o in orders]


@api.delete("/orders/{order_id}")
@api.post("/orders/{order_id}/delete")
async def delete_order(order_id: str, request: Request):
    """Elimina una orden SOLO del CRM (no toca Likes). Para limpiar altas manuales/de prueba
    que no están en Likes y así no falsear el contador de clientes."""
    await require_perm(request, "orders.manage")
    order = await db.orders.find_one({"orderId": order_id})
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    await db.orders.delete_one({"orderId": order_id})
    await log_event("order", "info", f"Orden {order.get('contractNumber') or order_id} eliminada del CRM (limpieza manual)")
    return {"ok": True, "deleted": order_id}



@api.post("/orders")
async def create_order(body: OrderCreate, request: Request):
    user = await require_perm(request, "orders.manage")
    is_reseller = user.get("role") == "reseller"
    body.fiscalId = _norm_fiscal(body.fiscalId)
    customer = await db.customers.find_one({"fiscalId": body.fiscalId})
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    product = await _get_tariff(body.productId)
    if not product:
        raise HTTPException(status_code=400, detail="Producto no válido")

    if not await asyncio.to_thread(likes_client.get_token):
        raise HTTPException(status_code=503,
            detail="Likes no está conectado. No se pueden crear altas con datos reales sin conexión con Likes.")

    is_mobile = product["family"] == "Mobile"
    likes_pid = product.get("likesProductId") or product["productId"]
    # 0) Asegurar que el cliente existe en Likes: /signupv2 exige un fiscalId ya dado de alta.
    #    Idempotente: si el cliente ya existe, Likes devuelve error y continuamos igualmente.
    cust_payload = likes_sync._customer_payload(customer, {})
    _cd, cust_err = await asyncio.to_thread(likes_client.create_customer, cust_payload)
    if cust_err:
        logger.warning("create_customer en alta manual (%s) devolvió: %s (puede que ya exista; se continúa)",
                       body.fiscalId, cust_err)
    else:
        logger.info("Cliente creado en Likes para alta manual: %s", body.fiscalId)
    # 1) Crear el alta REAL en Likes (signupv2). Nada de datos ficticios.
    prod_payload = {"family": product["family"], "productId": likes_pid, "portability": bool(body.portability)}
    if product["family"] == "TV":
        # TV: Likes exige lineNumber = email de suscripción del cliente; no lleva portability.
        prod_payload = {"family": "TV", "productId": likes_pid, "lineNumber": customer.get("email") or ""}
    if product["family"] == "Fiber":
        # Fibra: Likes exige `coverage` y el contacto de instalación (nombre + teléfono).
        if body.coverage:
            prod_payload["coverage"] = body.coverage
        _in, _ip = likes_sync._installation_contact(customer)
        if _in:
            prod_payload["installationContactName"] = _in
        if _ip:
            prod_payload["installationContactPhone"] = _ip
    if is_mobile:
        if body.simType == "esim":
            prod_payload["eSim"] = True
            if customer.get("email"):
                prod_payload["eSimEmail"] = customer["email"]
        elif body.simType == "physical" and body.simIcc:
            prod_payload["icc"] = body.simIcc
        # "ship" (Enviar SIM): se omite icc/eSim → Likes deja la línea en PENDING_MANUAL_SHIPPING
    if body.portability:
        prod_payload["donorOperatorId"] = body.donorOperatorId
        if body.lineNumber:
            prod_payload["lineNumber"] = body.lineNumber
        # Cambio de titular: enviar los datos del titular anterior del número portado
        # (estructura exacta que espera Likes, confirmada vía draft-order-v2)
        if body.changeHolder and body.currentHolderFiscalId:
            prod_payload["formerOwner"] = {
                "name": body.currentHolderName or "",
                "firstSurname": body.currentHolderFirstSurname or "",
                "lastSurname": body.currentHolderLastSurname or "",
                "fiscalId": body.currentHolderFiscalId,
                "fiscalIdType": body.currentHolderDocType or "DNI",
                "representative": {"name": "", "firstSurname": "", "fiscalId": "", "fiscalIdType": ""},
            }
            prod_payload["hasFormerOwner"] = True
    odata, oerr = await asyncio.to_thread(
        likes_client.create_order,
        {"digitalSignature": True, "kyc": False, "fiscalId": body.fiscalId, "products": [prod_payload]})
    if oerr:
        logger.error("Likes rechazó el alta (portabilidad=%s, donor=%s, producto=%s, familia=%s): %s",
                     body.portability, body.donorOperatorId, likes_pid, product["family"], oerr)
        raise HTTPException(status_code=400, detail=f"Likes no pudo crear el alta: {oerr}")
    likes_order_id = (odata or {}).get("orderId")

    # 1b) CAMBIO DE TITULAR: signupv2 NO aplica formerOwner. Replicamos el paso del panel de Likes:
    #     leemos el borrador de la orden, inyectamos formerOwner+hasFormerOwner en la línea Main
    #     (conservando TODOS los campos existentes) y lo reenviamos por PUT /draft-order-v2/lines.
    if body.changeHolder and body.currentHolderFiscalId and likes_order_id:
        try:
            draft = await asyncio.to_thread(likes_client.get_order_draft, likes_order_id)
            prods = (draft or {}).get("products") or []
            if prods:
                former = {
                    "name": body.currentHolderName or "",
                    "firstSurname": body.currentHolderFirstSurname or "",
                    "lastSurname": body.currentHolderLastSurname or "",
                    "fiscalId": body.currentHolderFiscalId,
                    "fiscalIdType": body.currentHolderDocType or "DNI",
                    "representative": {"name": "", "firstSurname": "", "fiscalId": "", "fiscalIdType": ""},
                }
                for p in prods:
                    if p.get("type") == "Main" or p is prods[0]:
                        p["formerOwner"] = former
                        p["hasFormerOwner"] = True
                put_body = {
                    "orderId": likes_order_id,
                    "channel": draft.get("channel"),
                    "brandId": draft.get("brandId"),
                    "price": draft.get("price"),
                    "products": prods,
                }
                _r, perr = await asyncio.to_thread(likes_client.update_order_lines, likes_order_id, put_body)
                if perr:
                    logger.error("Cambio de titular NO aplicado en Likes (orden %s): %s", likes_order_id, perr)
                    await log_event("order", "error",
                                    f"Cambio de titular no aplicado en Likes ({likes_order_id}): {perr}",
                                    {"orderId": likes_order_id})
                else:
                    logger.info("Cambio de titular aplicado en Likes para orden %s", likes_order_id)
                    await log_event("order", "success",
                                    f"Cambio de titular aplicado en Likes · titular anterior {body.currentHolderFiscalId}",
                                    {"orderId": likes_order_id})
        except Exception as e:  # noqa
            logger.warning("Cambio de titular (orden %s) falló: %s", likes_order_id, e)

    # 2) Crear factura + orden inmediatamente (estado PROVISIONING). El espejo de los datos
    #    reales (nº de línea, ICC, PIN/PUK, GB…) se ejecuta en segundo plano para no superar
    #    el timeout del proxy en altas largas con muchas llamadas a Likes.
    invoice = await _create_invoice(customer, product, status="pending")
    contract_number = await _next_contract_number()

    order_id = likes_order_id or str(uuid.uuid4())
    order = {
        "orderId": order_id, "likesOrderId": likes_order_id, "fiscalId": body.fiscalId,
        "customerName": f"{customer['name']} {customer.get('firstSurname', '')}".strip(),
        "status": "PROVISIONING", "channel": "WD", "price": product["price"],
        "productName": product["productName"], "family": product["family"], "productId": product["productId"],
        "likesProductId": likes_pid,
        "lineNumber": None, "portability": body.portability,
        "portabilityType": body.portabilityType,
        "donorOperatorId": body.donorOperatorId,
        "simType": body.simType, "simIcc": body.simIcc,
        "changeHolder": body.changeHolder,
        "currentHolderName": body.currentHolderName,
        "currentHolderFirstSurname": body.currentHolderFirstSurname,
        "currentHolderLastSurname": body.currentHolderLastSurname,
        "currentHolderFiscalId": body.currentHolderFiscalId,
        "currentHolderDocType": body.currentHolderDocType,
        "invoiceNumber": invoice["invoiceNumber"], "invoiceId": str(invoice["_id"]),
        "contractNumber": contract_number, "signed": False, "source": "likes",
        "ownerId": str(user["_id"]) if is_reseller else None,
        "created": now_iso(),
    }
    await db.orders.insert_one(order)

    await log_event("order", "success",
                    f"Alta creada en Likes · {order['customerName']} · {product['productName']} · Likes {likes_order_id} · reconciliando datos…",
                    {"orderId": order_id, "channel": "WD"})
    _spawn_bg(_post_create_order_bg(body.fiscalId, order_id))
    # Correo "contratación en curso" (Likes envía la firma digital al email del cliente → revisar SPAM)
    _spawn_bg(_send_contratacion_en_curso(customer.get("email"), order["customerName"],
                                          product["productName"], likes_signature=True))

    return {"order": clean(order), "invoiceId": str(invoice["_id"]),
            "invoiceNumber": invoice["invoiceNumber"], "contractNumber": contract_number,
            "likesOrderId": likes_order_id, "lineNumber": None}


async def _contract_price(product_id, fallback):
    """Precio del contrato = SIEMPRE el PVP de venta actual de la tarifa (no el coste/cesión de Likes)."""
    if product_id:
        t = await db.tariffs.find_one({"productId": product_id})
        if t and t.get("price") is not None:
            return t["price"]
    return fallback or 0


async def _build_contract(order):
    customer = await db.customers.find_one({"fiscalId": order["fiscalId"]})
    ba = (customer.get("billingAddress", {}) if customer else {}) or {}
    address = f"{ba.get('street', '')} {ba.get('streetNumber', '')}, {ba.get('postalCode', '')} {ba.get('cityName', '')} ({ba.get('provinceName', '')})".strip()
    donor = None
    if order.get("donorOperatorId"):
        donor = next((d["Name"] for d in (await asyncio.to_thread(likes_client.get_donor_operators)) if d.get("Code") == order["donorOperatorId"]), order["donorOperatorId"])
    # Precio de venta (PVP) actual del catálogo, nunca el coste/cesión de Likes
    price = await _contract_price(order.get("productId"), order.get("price", 0))
    # Firma: de la propia orden (firma iniciada desde el CRM) o de la solicitud asociada
    sig_img = order.get("signatureImage")
    signer = order.get("signerName")
    app_doc = await db.applications.find_one({"contractCode": order.get("contractNumber")})
    if app_doc:
        sig_img = sig_img or app_doc.get("signatureImage")
        signer = signer or app_doc.get("signerName")
    if signer is None and customer:
        signer = (customer.get("kyc") or {}).get("signerName")
    return {
        "contractNumber": order.get("contractNumber", order["orderId"]),
        "date": order.get("signedAt") or order.get("created"), "customerName": order.get("customerName"),
        "fiscalId": order["fiscalId"], "customerAddress": address,
        "customerEmail": customer.get("email") if customer else "",
        "customerPhone": customer.get("contactPhone") if customer else "",
        "productName": order.get("productName"), "family": order.get("family"),
        "lineNumber": order.get("lineNumber"), "price": price,
        "portability": order.get("portability", False), "donorOperator": donor,
        "signed": order.get("signed", False),
        "signerName": signer, "signatureImage": sig_img,
        "docLabel": {"DNI": "DNI", "NIE": "NIE", "PASSPORT": "PASAPORTE", "RED_CARD": "DOCUMENTO"}.get((app_doc or {}).get("docType"), "NIF/CIF"),
        "nationality": (app_doc or {}).get("nationality", "España"),
        "shippingAddress": (app_doc or {}).get("shippingAddress") or address,
        "products": [{"number": order.get("lineNumber", ""), "name": order.get("productName", ""),
                      "permanence": order.get("permanence", ""), "price": price}],
    }


# ------------------------- plantilla de contrato (editable) -------------------------
class ClauseItem(BaseModel):
    title: str = ""
    body: str = ""


class ContractTemplateBody(BaseModel):
    title: str
    subtitle: str = ""
    issuerBrand: str
    issuerLegal: str
    issuerCif: str
    issuerAddr: str
    reunidosOperator: str
    reunidosClient: str
    clauses: List[ClauseItem]


async def _get_contract_template():
    doc = await db.contract_template.find_one({"_id": "main"})
    merged = dict(DEFAULT_CONTRACT_TEMPLATE)
    if doc:
        doc.pop("_id", None)
        merged.update(doc)
    return merged


async def _trigger_likes_sync(contract_code):
    """Sincroniza un alta (por su nº de contrato) con Likes: cliente + DNI + orden + contrato."""
    order = await db.orders.find_one({"contractNumber": contract_code})
    if not order:
        return {"synced": False, "reason": "order_not_found"}
    app_doc = await db.applications.find_one({"contractCode": contract_code})
    customer = await db.customers.find_one({"fiscalId": order["fiscalId"]})
    if not customer:
        return {"synced": False, "reason": "customer_not_found"}
    tariff = await db.tariffs.find_one({"productId": order.get("productId")})
    likes_product_id = (tariff or {}).get("likesProductId") or order.get("productId")
    # Generar el contrato firmado (PDF) con la plantilla editable
    tpl = await _get_contract_template()
    try:
        ct = await _app_to_contract(app_doc) if app_doc else await _build_contract(order)
        contract_pdf = generate_contract_pdf(ct, tpl)
    except Exception:  # noqa
        contract_pdf = None
    result = await likes_sync.sync_alta_to_likes(db, app_doc or {}, customer, order, contract_pdf, likes_product_id)
    await db.orders.update_one({"orderId": order["orderId"]}, {"$set": {
        "likesSync": {"synced": result.get("synced"), "likesOrderId": result.get("likesOrderId"),
                      "log": result.get("log", []), "at": now_iso(), "reason": result.get("reason")}}})
    if result.get("likesOrderId"):
        await db.customers.update_one({"fiscalId": customer["fiscalId"]},
                                      {"$set": {"likesOrderId": result["likesOrderId"], "likesSynced": True}})
    if result.get("synced"):
        msg = f"Sync Likes alta {contract_code}: OK"
    else:
        # Mostrar el detalle real de Likes (última línea del log suele traer el error de la API)
        detail = (result.get("log") or [""])[-1] if result.get("log") else ""
        msg = f"Sync Likes alta {contract_code}: {result.get('reason')}" + (f" · {detail}" if detail else "")
    await log_event("likes", "success" if result.get("synced") else "warning", msg,
                    {"fiscalId": order["fiscalId"]})
    return result


@api.post("/customers/{fiscalId}/sync-customer-likes")
async def sync_customer_only_likes(fiscalId: str, request: Request):
    """Crea/actualiza SOLO el cliente en Likes (POST /customer), sin servicio asociado.
    Sube la documentación (DNI/NIE/Pasaporte) si está disponible. Sirve para espejar clientes
    y para diagnosticar documentos que Likes rechaza (p.ej. pasaporte)."""
    await require_perm(request, "orders.manage")
    customer = await db.customers.find_one({"fiscalId": fiscalId})
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    if not await asyncio.to_thread(likes_client.get_token):
        raise HTTPException(status_code=503, detail="Likes no está conectado (IP no autorizada / preview)")
    log = []
    cust_payload = likes_sync._customer_payload(customer, {})
    data, err = await asyncio.to_thread(likes_client.create_customer, cust_payload)
    if err:
        logger.error("sync-customer-likes %s: %s", fiscalId, err)
        exists = "EXIST" in err.upper()
        log.append(f"POST /customer -> {err}")
        return {"synced": exists, "customerExists": exists, "error": err, "log": log}
    log.append(f"POST /customer OK · fiscalId {fiscalId} (Likes infiere el tipo de documento)")
    documentation = (data or {}).get("documentation", [])
    file_ids = (customer.get("kyc") or {}).get("fileIds") or {}
    doc_map = {"obverseDocument": file_ids.get("front"), "reverseDocument": file_ids.get("back")}
    uploaded = 0
    for doc in documentation:
        dtype = doc.get("type")
        upload_url = doc.get("uploadURL")
        fid = doc_map.get(dtype)
        if not upload_url or not fid:
            log.append(f"Documento {dtype}: sin fichero en GoRoky (no subido)")
            continue
        content, ctype = await likes_sync._file_bytes(db, fid)
        if not content:
            log.append(f"Documento {dtype}: fichero no encontrado")
            continue
        ok, uerr = await asyncio.to_thread(likes_client.upload_file_to_url, upload_url, content, ctype or "image/jpeg")
        log.append(f"Documento {dtype}: {'subido' if ok else 'ERROR ' + str(uerr)}")
        if ok:
            uploaded += 1
    return {"synced": True, "documentsUploaded": uploaded, "documentationRequired": len(documentation), "log": log}


@api.post("/customers/{fiscalId}/sync-likes")
async def sync_customer_likes(fiscalId: str, request: Request):
    await require_perm(request, "orders.manage")
    order = await db.orders.find_one({"fiscalId": fiscalId, "contractNumber": {"$exists": True}},
                                     sort=[("created", -1)])
    if not order:
        raise HTTPException(status_code=404, detail="El cliente no tiene ningún alta con contrato")
    result = await _trigger_likes_sync(order["contractNumber"])
    if not result.get("synced") and result.get("reason") == "not_connected":
        raise HTTPException(status_code=503, detail="Likes no está conectado (IP no autorizada / entorno preview)")
    return result


@api.get("/likes/status")
async def likes_status(request: Request):
    await current_user(request)
    await asyncio.to_thread(likes_client.get_token)  # refresca estado
    return {"live": likes_client.CONNECTION_STATE.get("live"),
            "lastError": likes_client.CONNECTION_STATE.get("last_error")}


@api.post("/customers/{fiscalId}/reconcile")
async def reconcile_customer_ep(fiscalId: str, request: Request):
    """Trae de Likes el estado real del cliente (órdenes, líneas, consumos, SVAs, portabilidades)."""
    await require_perm(request, "customers.view")
    result = await likes_reconcile.reconcile_customer(db, fiscalId)
    if not result.get("reconciled") and result.get("reason") == "not_connected":
        raise HTTPException(status_code=503, detail="Likes no está conectado (IP no autorizada / preview)")
    return result


@api.post("/likes/reconcile-all")
async def reconcile_all_ep(request: Request):
    await require_perm(request, "orders.manage")
    result = await likes_reconcile.reconcile_all(db)
    if not result.get("reconciled") and result.get("reason") == "not_connected":
        raise HTTPException(status_code=503, detail="Likes no está conectado (IP no autorizada / preview)")
    return result


@api.post("/orders/{order_id}/sync-likes")
async def sync_order_likes(order_id: str, request: Request):
    await require_perm(request, "orders.manage")
    order = await db.orders.find_one({"orderId": order_id})
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    if not order.get("contractNumber"):
        raise HTTPException(status_code=400, detail="La orden no tiene contrato asociado")
    result = await _trigger_likes_sync(order["contractNumber"])
    if not result.get("synced") and result.get("reason") == "not_connected":
        raise HTTPException(status_code=503, detail="Likes no está conectado (IP no autorizada / entorno preview)")
    return result


@api.get("/customers/{fiscalId}/likes")
async def customer_likes_mirror(fiscalId: str, request: Request):
    """Vista espejo en vivo desde Likes: órdenes, suscripciones y portabilidades del cliente."""
    await require_perm(request, "customers.view")
    if not await asyncio.to_thread(likes_client.get_token):
        return {"live": False, "orders": [], "subscriptions": [], "portabilities": []}
    subs = await asyncio.to_thread(likes_client.get_subscriptions, fiscalId)
    orders = await asyncio.to_thread(likes_client.get_customer_orders, fiscalId)
    ports = [p for p in (await asyncio.to_thread(likes_client.get_portabilities)) if p.get("fiscalId") == fiscalId]
    return {"live": True, "orders": orders, "subscriptions": subs, "portabilities": ports}


@api.post("/likes/sync-catalog")
async def sync_catalog_from_likes(request: Request):
    """Trae los productos reales de Likes y los upserta en tarifas, conservando coste/precio editados."""
    await require_perm(request, "tariffs.manage")
    if not await asyncio.to_thread(likes_client.get_token):
        raise HTTPException(status_code=503, detail="Likes no conectado (IP no autorizada / preview)")
    real = await asyncio.to_thread(likes_client.get_products)
    n, created, updated = 0, 0, 0
    for p in real:
        pid = p.get("productId")
        if not pid:
            continue
        # Buscar existente por likesProductId, luego por productId, y por último por nombre+familia
        existing = (await db.tariffs.find_one({"likesProductId": pid})
                    or await db.tariffs.find_one({"productId": pid})
                    or await db.tariffs.find_one({"productName": p.get("productName"), "family": p.get("family")}))
        base = {"likesProductId": pid, "productName": p.get("productName"),
                "family": p.get("family"), "type": p.get("type", "Main"),
                "pvpr": p.get("price"), "imageUrl": p.get("imageUrl")}
        # API 2.4.0: costPrice = cesión real a la marca (lo que paga a Likes, € sin impuestos)
        real_cost = p.get("costPrice")
        cost = real_cost if real_cost is not None else (p.get("price") or 0)
        base.update({"costSource": "likes" if real_cost is not None else "pvpr", "costSyncedAt": now_iso()})
        if existing:
            # Conserva TODO lo editado (nombre, PVP, condiciones, publicación). Solo actualiza el coste
            # de cesión y el vínculo con Likes. NO tocar marketingText ni storefront ni productName.
            base["costPrice"] = cost
            base.pop("productName", None)
            await db.tariffs.update_one({"_id": existing["_id"]}, {"$set": base})
            updated += 1
        else:
            # Nueva tarifa: NO se publica automáticamente (el admin decide qué publicar)
            base.update({"productId": pid, "price": round((p.get("price") or 0) * 1.21, 2),
                         "costPrice": cost, "active": True,
                         "marketingText": p.get("marketingText", []),
                         "storefront": False, "popular": False, "created": now_iso()})
            await db.tariffs.insert_one(base)
            created += 1
        n += 1
    await log_event("likes", "success", f"Catálogo sincronizado desde Likes: {created} nuevas (ocultas), {updated} actualizadas (sin tocar tus ediciones)")
    return {"synced": n, "created": created, "updated": updated}


@api.delete("/tariffs")
async def delete_all_tariffs(request: Request):
    """Elimina TODAS las tarifas del catálogo (admin). Útil para re-sincronizar desde cero con Likes."""
    await require_perm(request, "tariffs.manage")
    r = await db.tariffs.delete_many({})
    await log_event("tariffs", "warning", f"Catálogo eliminado por completo: {r.deleted_count} tarifas")
    return {"deleted": r.deleted_count}


@api.get("/contract-template")
async def get_contract_template(request: Request):
    await require_admin(request)
    return await _get_contract_template()


@api.get("/contract-template/preview.pdf")
async def preview_contract_pdf(request: Request):
    await require_admin(request)
    tpl = await _get_contract_template()
    sample = {
        "contractNumber": "EJEMPLO-0000-0000", "date": now_iso(),
        "customerName": "NOMBRE APELLIDOS", "fiscalId": "00000000X", "docLabel": "DNI",
        "customerAddress": "Calle Ejemplo 1, 28001 Madrid (Madrid)", "nationality": "España",
        "shippingAddress": "Calle Ejemplo 1, 28001 Madrid (Madrid)",
        "customerEmail": "cliente@ejemplo.com", "customerPhone": "600000000",
        "productName": "80 GB Acumulables + Ilimitadas", "family": "Mobile",
        "lineNumber": "600123456", "price": 11.95, "portability": False, "signed": True,
        "signerName": "Nombre Apellidos",
        "products": [{"number": "600123456", "name": "80 GB Acumulables + Ilimitadas", "permanence": "", "price": 11.95}],
    }
    pdf = generate_contract_pdf(sample, tpl)
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "inline; filename=contrato-ejemplo.pdf"})


@api.put("/contract-template")
async def put_contract_template(body: dict, request: Request):
    await require_admin(request)
    body.pop("_id", None)
    await db.contract_template.update_one({"_id": "main"}, {"$set": body}, upsert=True)
    return await _get_contract_template()


@api.post("/contract-template/reset")
async def reset_contract_template(request: Request):
    await require_admin(request)
    await db.contract_template.delete_one({"_id": "main"})
    return dict(DEFAULT_CONTRACT_TEMPLATE)


@api.get("/orders/{order_id}/contract/pdf")
async def order_contract_pdf(order_id: str, request: Request):
    user = await current_user(request)
    order = await db.orders.find_one({"orderId": order_id})
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    if user.get("role") == "client" and order["fiscalId"] != user.get("fiscalId"):
        raise HTTPException(status_code=403, detail="No autorizado")
    ct = await _build_contract(order)
    tpl = await _get_contract_template()
    pdf_bytes = generate_contract_pdf(ct, tpl)
    return StreamingResponse(io.BytesIO(pdf_bytes), media_type="application/pdf",
                             headers={"Content-Disposition": f"inline; filename={ct['contractNumber']}.pdf"})


@api.get("/orders/{order_id}/signed-contract.pdf")
async def order_signed_contract_likes(order_id: str, request: Request):
    """Obtiene el contrato REALMENTE firmado en Likes (firma digital) y lo refleja en Roky."""
    user = await current_user(request)
    order = await db.orders.find_one({"orderId": order_id})
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    if user.get("role") == "client" and order["fiscalId"] != user.get("fiscalId"):
        raise HTTPException(status_code=403, detail="No autorizado")
    data, fname = await _fetch_likes_signed_contract(order)
    if not data:
        raise HTTPException(status_code=404, detail="Aún no hay contrato firmado disponible en Likes para esta orden")
    return StreamingResponse(io.BytesIO(data), media_type="application/pdf",
                             headers={"Content-Disposition": f"inline; filename={fname}"})



@api.post("/orders/{order_id}/contract/sign")
async def sign_contract(order_id: str, request: Request):
    """Firma directa por el admin (marca firmado + aprobado y sincroniza con Likes)."""
    await require_admin(request)
    order = await db.orders.find_one({"orderId": order_id})
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    await db.orders.update_one({"orderId": order_id}, {"$set": {
        "signed": True, "signApproved": True, "signedAt": now_iso()}})
    # Subir el contrato firmado (y el cambio de titular si aplica) a Likes para desbloquear la orden
    _spawn_bg(_push_signed_contract_bg(order_id))
    return {"ok": True}


@api.post("/orders/{order_id}/approve-signature")
async def approve_signature(order_id: str, request: Request):
    """El admin APRUEBA la firma del cliente → recién entonces se sincroniza con Likes."""
    await require_admin(request)
    order = await db.orders.find_one({"orderId": order_id})
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    if not order.get("signed"):
        raise HTTPException(status_code=400, detail="El cliente aún no ha firmado este contrato")
    await db.orders.update_one({"orderId": order_id}, {"$set": {
        "signApproved": True, "signApprovedAt": now_iso()}})
    _spawn_bg(_push_signed_contract_bg(order_id))
    await log_event("order", "success",
                    f"Firma APROBADA por el admin · contrato {order.get('contractNumber')} → sincronizando con Likes",
                    {"orderId": order_id})
    return {"ok": True}


async def _order_signed_pdf_bytes(order):
    """Genera el PDF del contrato (con firma si existe) para una orden."""
    ct = await _build_contract(order)
    tpl = await _get_contract_template()
    return generate_contract_pdf(ct, tpl)


async def _order_titular_change_pdf_bytes(order):
    """Genera el PDF de cambio de titularidad (con firma) para una orden con cambio de titular."""
    ct = await _build_contract(order)
    ct["formerOwnerName"] = " ".join(filter(None, [
        order.get("currentHolderName"), order.get("currentHolderFirstSurname"),
        order.get("currentHolderLastSurname")])).strip() or "—"
    ct["formerOwnerFiscalId"] = order.get("currentHolderFiscalId") or "—"
    ct["formerOwnerDocType"] = order.get("currentHolderDocType") or "DNI"
    tpl = await _get_contract_template()
    from contracts import generate_titular_change_pdf
    return generate_titular_change_pdf(ct, tpl)


async def _push_signed_contract_bg(order_id):
    """Sube en segundo plano el contrato firmado a Likes (fail-safe). Si hay cambio de titular,
    también genera y sube el documento de cambio de titularidad firmado (signedTitularChange)."""
    try:
        order = await db.orders.find_one({"orderId": order_id})
        if not order:
            return
        pdf = await _order_signed_pdf_bytes(order)
        res = await likes_sync.upload_signed_contract(order.get("likesOrderId"), pdf)
        await log_event("order", "success" if res.get("uploaded") else "info",
                        f"Firma contrato {order.get('contractNumber')} → Likes: "
                        f"{'subido' if res.get('uploaded') else res.get('reason', 'no subido')}",
                        {"orderId": order_id})
        # Cambio de titular: subir también el documento de cambio de titularidad firmado
        if order.get("changeHolder") and order.get("currentHolderFiscalId"):
            tc_pdf = await _order_titular_change_pdf_bytes(order)
            tc_res = await likes_sync.upload_signed_titular_change(order.get("likesOrderId"), tc_pdf)
            await log_event("order", "success" if tc_res.get("uploaded") else "info",
                            f"Cambio de titular {order.get('contractNumber')} → Likes: "
                            f"{'subido' if tc_res.get('uploaded') else tc_res.get('reason', 'no subido')}",
                            {"orderId": order_id})
    except Exception as e:  # noqa
        logger.warning("push signed contract %s: %s", order_id, e)


@api.post("/orders/{order_id}/send-signature-email")
async def send_signature_email(order_id: str, request: Request):
    """El CRM envía al cliente el enlace para firmar. Si se reenvía (volver a solicitar firma),
    invalida la firma anterior y genera un enlace nuevo."""
    await require_admin(request)
    order = await db.orders.find_one({"orderId": order_id})
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    customer = await db.customers.find_one({"fiscalId": order["fiscalId"]})
    email = (customer or {}).get("email")
    if not email:
        raise HTTPException(status_code=400, detail="El cliente no tiene email para enviarle la firma")
    if not emailer.is_configured():
        raise HTTPException(status_code=503, detail="El servicio de email no está configurado")
    # Nuevo token en cada solicitud + reseteo de la firma anterior (no aprobada aún)
    token = _secrets.token_urlsafe(24)
    await db.orders.update_one({"orderId": order_id}, {"$set": {
        "signToken": token, "signed": False, "signApproved": False},
        "$unset": {"signatureImage": "", "signatureId": "", "signerName": "", "signedAt": ""}})
    link = f"{os.environ.get('FRONTEND_URL', '').rstrip('/')}/firmar-contrato/{token}"
    name = order.get("customerName") or "cliente"
    html = emailer.base_template(
        "Firma tu contrato",
        f"Hola {name},<br><br>Para completar tu alta de <b>{order.get('productName', '')}</b> necesitamos tu firma. "
        f"Firma tu contrato (código <b>{order.get('contractNumber', '')}</b>) de forma segura desde aquí:<br><br>"
        f"<a href='{link}' style='background:#0033ff;color:#fff;padding:10px 18px;border-radius:20px;text-decoration:none'>Firmar contrato</a>"
        f"<br><br>Si el botón no funciona, copia este enlace en tu navegador:<br>{link}")
    try:
        await emailer.send_email(email, "Firma tu contrato - Goroky Telecom", html)
    except Exception as e:  # noqa
        logger.warning("send_signature_email %s: %s", order_id, e)
        raise HTTPException(status_code=502, detail=f"No se pudo enviar el correo: {e}")
    await log_event("order", "info", f"Correo de firma enviado a {email} · contrato {order.get('contractNumber')}", {"orderId": order_id})
    return {"ok": True, "to": email}


@api.get("/public/contract-sign/{token}")
async def public_contract_sign_info(token: str):
    order = await db.orders.find_one({"signToken": token})
    if not order:
        raise HTTPException(status_code=404, detail="Enlace no válido o expirado")
    price = await _contract_price(order.get("productId"), order.get("price", 0))
    return {"contractCode": order.get("contractNumber"), "productName": order.get("productName"),
            "price": price, "customerName": order.get("customerName"),
            "signed": bool(order.get("signed"))}


@api.get("/public/contract-sign/{token}/contract.pdf")
async def public_contract_sign_pdf(token: str):
    order = await db.orders.find_one({"signToken": token})
    if not order:
        raise HTTPException(status_code=404, detail="Enlace no válido")
    pdf_bytes = await _order_signed_pdf_bytes(order)
    return StreamingResponse(io.BytesIO(pdf_bytes), media_type="application/pdf",
                             headers={"Content-Disposition": f"inline; filename={order.get('contractNumber', 'contrato')}.pdf"})


@api.post("/public/contract-sign/{token}")
async def public_contract_sign(token: str, body: SignBody):
    order = await db.orders.find_one({"signToken": token})
    if not order:
        raise HTTPException(status_code=404, detail="Enlace no válido o expirado")
    if order.get("signed"):
        return {"ok": True, "already": True, "contractCode": order.get("contractNumber")}
    if not body.signerName and not body.signatureImage:
        raise HTTPException(status_code=400, detail="Debes firmar o escribir tu nombre")
    sig_id = await _save_file("signature", body.signatureImage, order["fiscalId"]) if body.signatureImage else None
    signer = body.signerName or order.get("customerName")
    await db.orders.update_one({"orderId": order["orderId"]}, {"$set": {
        "signed": True, "signApproved": False, "signedAt": now_iso(), "signerName": signer,
        "signatureId": sig_id, "signatureImage": body.signatureImage,
        "signatureType": body.signatureType}})
    # Reflejar la firma en la ficha/KYC del cliente (para que aparezca en el PDF del admin)
    await db.customers.update_one({"fiscalId": order["fiscalId"]}, {"$set": {
        "kyc.signerName": signer, "kyc.signatureId": sig_id,
        "kyc.signedAt": now_iso(), "kyc.contractCode": order.get("contractNumber")}})
    # NO se sube a Likes todavía: el admin debe revisar y APROBAR la firma en el CRM.
    await log_event("order", "info",
                    f"Contrato {order.get('contractNumber')} firmado por el cliente · PENDIENTE DE APROBACIÓN del admin",
                    {"orderId": order["orderId"]})
    # Email de confirmación al cliente
    if emailer.is_configured():
        try:
            customer = await db.customers.find_one({"fiscalId": order["fiscalId"]})
            if customer and customer.get("email"):
                html = emailer.base_template(
                    "Contrato firmado",
                    f"Hola {order.get('customerName', '')},<br><br>Hemos recibido correctamente la firma de tu contrato "
                    f"<b>{order.get('contractNumber', '')}</b> de <b>{order.get('productName', '')}</b>.<br><br>"
                    f"Gracias por confiar en Goroky Telecom.")
                await emailer.send_email(customer["email"], "Contrato firmado - Goroky Telecom", html)
        except Exception:
            pass
    await log_event("order", "success", f"Contrato {order.get('contractNumber')} firmado por el cliente", {"orderId": order["orderId"]})
    return {"ok": True, "contractCode": order.get("contractNumber")}




@api.post("/orders/{order_id}/activate")
async def activate_order(order_id: str, request: Request):
    await require_admin(request)
    order = await db.orders.find_one({"orderId": order_id})
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    await db.orders.update_one({"orderId": order_id}, {"$set": {"status": "COMPLETED", "activatedAt": now_iso()}})
    line = await db.lines.find_one({"lineNumber": order.get("lineNumber")})
    if line:
        await db.lines.update_one({"lineNumber": order["lineNumber"]}, {"$set": {"status": "ACTIVE"}})
    if emailer.is_configured():
        cust = await db.customers.find_one({"fiscalId": order["fiscalId"]})
        to = cust.get("email") if cust else None
        pins = (line or {}).get("pins") or {}
        if to:
            try:
                html = emailer.base_template("¡Bienvenido a GoRoky! Tu línea ya está activada",
                    f"Hola {order.get('customerName', '')},<br><br>¡Tu línea ya está <b>activada</b>! "
                    f"Ya puedes disfrutar de <b>{order.get('productName', '')}</b>.<br><br>"
                    "<b>Datos de tu línea:</b><br>"
                    f"• Número: <b>{order.get('lineNumber', '')}</b><br>"
                    f"• PIN: <b>{pins.get('pin', '—')}</b> · PUK: <b>{pins.get('puk', '—')}</b><br>"
                    f"• PIN2: {pins.get('pin2', '—')} · PUK2: {pins.get('puk2', '—')}<br>"
                    f"• ICC (SIM): {(line or {}).get('icc', '—')}<br><br>"
                    "Gracias por confiar en GoRoky. Estamos encantados de tenerte con nosotros. 🎉")
                await emailer.send_email(to, "¡Bienvenido a GoRoky! Tu línea está activada", html)
            except Exception:
                pass
    return {"ok": True, "status": "COMPLETED"}


@api.post("/orders/{order_id}/cancel")
async def cancel_order(order_id: str, request: Request):
    await require_admin(request)
    order = await db.orders.find_one({"orderId": order_id})
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    await db.orders.update_one({"orderId": order_id}, {"$set": {"status": "CANCELLED", "cancelledAt": now_iso()}})
    if order.get("lineNumber"):
        await db.lines.update_one({"lineNumber": order["lineNumber"]}, {"$set": {"status": "SUSPENDED"}})
    return {"ok": True, "status": "CANCELLED"}


@api.get("/me/orders")
async def my_orders(request: Request):
    user = await current_user(request)
    fid = user.get("fiscalId")
    if not fid:
        return []
    orders = await db.orders.find({"fiscalId": fid}).sort("created", -1).to_list(200)
    return [clean(o) for o in orders]


def _sim_pins():
    import random
    return {"pin": f"{random.randint(0,9999):04d}", "puk": f"{random.randint(0,99999999):08d}",
            "pin2": f"{random.randint(0,9999):04d}", "puk2": f"{random.randint(0,99999999):08d}"}


def _gen_cdrs():
    import random
    now = datetime.now(timezone.utc)
    out = []
    for _ in range(random.randint(10, 18)):
        r = random.random()
        day = random.randint(1, max(1, now.day))
        date = now.replace(day=day, hour=random.randint(8, 21), minute=random.randint(0, 59), second=0, microsecond=0)
        number = "6" + str(random.randint(10000000, 99999999))
        if r < 0.55:
            out.append({"type": "VOICE", "destination": "Llamada nacional", "calledNumber": number,
                        "duration": random.randint(20, 1500), "date": date.isoformat(), "price": 0.0, "bytes": 0})
        elif r < 0.8:
            out.append({"type": "SMS", "destination": "SMS nacional", "calledNumber": number,
                        "duration": 0, "date": date.isoformat(), "price": 0.0, "bytes": 0})
        else:
            out.append({"type": "DATA", "destination": "Datos", "calledNumber": None,
                        "duration": 0, "date": date.isoformat(), "price": 0.0, "bytes": random.randint(1000000, 900000000)})
    out.sort(key=lambda c: c["date"], reverse=True)
    return out


# ------------------------- invoices -------------------------
@api.get("/invoices")
async def list_invoices(request: Request, fiscalId: Optional[str] = None):
    user = await current_user(request)
    fid = await scope_fiscal(user, fiscalId)
    query = {"fiscalId": fid} if fid else {}
    if user.get("role") == "reseller":
        fids = await reseller_fids(user)
        if fid and fid not in fids:
            raise HTTPException(status_code=403, detail="No autorizado")
        query = {"fiscalId": fid or {"$in": fids}, "status": {"$ne": "paid"}}
    invs = await db.invoices.find(query).sort("date", -1).to_list(500)
    return [clean(i) for i in invs]


@api.get("/invoices/export.zip")
async def export_invoices_zip(request: Request, status: Optional[str] = None,
                             period: Optional[str] = None, dateFrom: Optional[str] = None,
                             dateTo: Optional[str] = None):
    """Descarga en un ZIP los PDFs de las facturas (p.ej. todas las PAGADAS) para la gestoría."""
    await require_perm(request, "invoices.view")
    query = {}
    if status and status != "all":
        query["status"] = status
    if period:
        query["period"] = period
    invs = await db.invoices.find(query).sort("date", 1).to_list(100000)
    if dateFrom or dateTo:
        def _in_range(i):
            d = (i.get("date") or "")[:10]
            if dateFrom and d < dateFrom:
                return False
            if dateTo and d > dateTo:
                return False
            return True
        invs = [i for i in invs if _in_range(i)]
    if not invs:
        raise HTTPException(status_code=404, detail="No hay facturas para los filtros elegidos.")
    iban_cache, used = {}, {}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for inv in invs:
            if not inv.get("customerIban"):
                fid = inv.get("fiscalId")
                if fid not in iban_cache:
                    cust = await db.customers.find_one({"fiscalId": fid})
                    iban_cache[fid] = (cust or {}).get("iban")
                if iban_cache.get(fid):
                    inv["customerIban"] = iban_cache[fid]
            try:
                pdf = await asyncio.to_thread(generate_invoice_pdf, inv)
            except Exception as e:  # noqa
                logger.warning("zip pdf %s failed: %s", inv.get("invoiceNumber"), e)
                continue
            name = f"{inv.get('invoiceNumber') or str(inv.get('_id'))}.pdf"
            if name in used:
                used[name] += 1
                name = f"{name[:-4]}_{used[name]}.pdf"
            else:
                used[name] = 0
            zf.writestr(name, pdf)
    buf.seek(0)
    tag = status or "todas"
    suffix = ("-" + period.replace(" ", "_")) if period else ""
    fname = f"facturas-{tag}{suffix}.zip"
    await log_event("billing", "info", f"Exportación ZIP de {len(invs)} facturas ({tag})")
    return StreamingResponse(buf, media_type="application/zip",
                             headers={"Content-Disposition": f"attachment; filename={fname}"})


@api.get("/invoices/{invoice_id}/pdf")
async def invoice_pdf(invoice_id: str, request: Request):
    from bson import ObjectId
    user = await current_user(request)
    try:
        inv = await db.invoices.find_one({"_id": ObjectId(invoice_id)})
    except Exception:
        inv = None
    if not inv:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    await assert_invoice_access(user, inv)
    if not inv.get("customerIban"):
        cust = await db.customers.find_one({"fiscalId": inv["fiscalId"]})
        if cust and cust.get("iban"):
            inv["customerIban"] = cust["iban"]
    pdf_bytes = generate_invoice_pdf(inv)
    return StreamingResponse(io.BytesIO(pdf_bytes), media_type="application/pdf",
                             headers={"Content-Disposition": f"inline; filename={inv['invoiceNumber']}.pdf"})


# ------------------------- tickets -------------------------
@api.get("/tickets")
async def list_tickets(request: Request, fiscalId: Optional[str] = None):
    user = await current_user(request)
    if user.get("role") == "client":
        fid = user.get("fiscalId")
        query = {"fiscalIds": fid}
    else:
        query = {"fiscalIds": fiscalId} if fiscalId else {}
    tickets = await db.tickets.find(query).sort("created", -1).to_list(500)
    return [clean(t) for t in tickets]


@api.post("/tickets")
async def create_ticket(body: TicketCreate, request: Request):
    user = await current_user(request)
    fiscal_ids = body.fiscalIds or []
    if user.get("role") == "client" and user.get("fiscalId"):
        fiscal_ids = [user["fiscalId"]]
    ticket = {
        "ticketId": str(uuid.uuid4().int)[:16], "category": body.category, "typology": body.typology,
        "description": body.description, "fiscalIds": fiscal_ids,
        "lineNumbers": body.lineNumbers or [], "status": "OPEN",
        "createdBy": user["email"], "created": now_iso(),
    }
    await db.tickets.insert_one(ticket)
    return clean(ticket)


# ------------------------- client portal summary -------------------------
@api.get("/me/summary")
async def me_summary(request: Request):
    user = await current_user(request)
    fid = user.get("fiscalId")
    if not fid:
        raise HTTPException(status_code=400, detail="Cuenta sin cliente asociado")
    cust = await db.customers.find_one({"fiscalId": fid})
    lines = await db.lines.find({"fiscalId": fid}).to_list(100)
    subs = await db.subscriptions.find({"fiscalId": fid}).to_list(100)
    invs = await db.invoices.find({"fiscalId": fid}).sort("date", -1).to_list(100)
    tickets = await db.tickets.find({"fiscalIds": fid}).sort("created", -1).to_list(100)
    monthly = round(sum(l.get("price", 0) for l in lines), 2)
    pending = sum(1 for i in invs if i["status"] == "pending")
    # contrato firmado disponible para el cliente
    contract = None
    appc = await db.applications.find_one({"fiscalId": fid, "status": "COMPLETED"}, sort=[("signedAt", -1)])
    if appc:
        contract = {"code": appc.get("contractCode"), "signedAt": appc.get("signedAt"), "signed": True}
    else:
        order = await db.orders.find_one({"fiscalId": fid, "contractNumber": {"$exists": True}}, sort=[("created", -1)])
        if order:
            contract = {"code": order.get("contractNumber"), "signedAt": order.get("signedAt"),
                        "signed": bool(order.get("signed"))}
    return {"customer": clean(cust) if cust else None,
            "lines": [clean(_enrich_line(l)) for l in lines], "subscriptions": [clean(s) for s in subs],
            "invoices": [clean(i) for i in invs], "tickets": [clean(t) for t in tickets],
            "monthlyTotal": monthly, "pendingInvoices": pending, "contract": contract}


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@api.post("/me/profile")
async def me_update_profile(body: MeProfileBody, request: Request):
    """El propio CLIENTE edita sus datos de contacto desde el portal: email (que también es
    su usuario de acceso), teléfono y dirección. El nombre y el NIF NO son editables (datos
    fiscales del contrato)."""
    user = await current_user(request)
    fid = user.get("fiscalId")
    if not fid:
        raise HTTPException(status_code=400, detail="Cuenta sin cliente asociado")
    cust = await db.customers.find_one({"fiscalId": fid})
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")

    updates = {}
    addr = dict(cust.get("billingAddress") or {})
    addr_changed = False
    for f in ["street", "streetNumber", "postalCode", "cityName", "provinceName"]:
        v = getattr(body, f)
        if v is not None:
            addr[f] = v.strip()
            addr_changed = True
    if addr_changed:
        updates["billingAddress"] = addr
    if body.contactPhone is not None:
        updates["contactPhone"] = body.contactPhone.strip()

    new_email = None
    if body.email is not None:
        new_email = body.email.strip().lower()
        if not EMAIL_RE.match(new_email):
            raise HTTPException(status_code=400, detail="El email no es válido")
        if new_email != (cust.get("email") or "").lower():
            clash = await db.users.find_one({"email": new_email, "_id": {"$ne": user["_id"]}})
            if clash:
                raise HTTPException(status_code=400, detail="Ese email ya está en uso por otra cuenta")
            updates["email"] = new_email
        else:
            new_email = None

    if updates:
        await db.customers.update_one({"fiscalId": fid}, {"$set": updates})
    if new_email:
        await db.users.update_one({"_id": user["_id"]}, {"$set": {"email": new_email}})
        await log_event("portal", "info",
                        f"Cliente actualizó su email de acceso · {fid} · {new_email}",
                        {"fiscalId": fid})
    elif updates:
        await log_event("portal", "info",
                        f"Cliente actualizó sus datos de contacto · {fid}", {"fiscalId": fid})

    cust = await db.customers.find_one({"fiscalId": fid})
    return {"ok": True, "emailChanged": bool(new_email), "customer": clean(cust)}


@api.post("/me/sepa-setup")
async def me_sepa_setup(body: MeSepaSetupBody, request: Request):
    """El CLIENTE domicilia su pago por SEPA desde su área: guarda el IBAN (para visualizarlo)
    y devuelve el enlace seguro de Stripe donde firma el mandato. Al completarlo, queda
    domiciliado y el sistema le adeuda la cuota mensual automáticamente."""
    user = await current_user(request)
    fid = user.get("fiscalId")
    if not fid:
        raise HTTPException(status_code=400, detail="Cuenta sin cliente asociado")
    cust = await db.customers.find_one({"fiscalId": fid})
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    if body.iban:
        iban = body.iban.replace(" ", "").upper().strip()
        await db.customers.update_one({"fiscalId": fid},
            {"$set": {"iban": iban, "paymentMethod": "SEPA CORE"}})
        cust["iban"] = iban
    await _stripe_apply()
    origin = body.origin_url or os.environ.get("FRONTEND_URL", "")
    try:
        res = await _send_sepa_link(cust, origin, send_email=False)
    except HTTPException:
        raise
    except stripe.error.StripeError as e:  # noqa
        msg = getattr(e, "user_message", None) or str(e)
        raise HTTPException(status_code=400, detail=f"Stripe: {msg}")
    except Exception as e:  # noqa
        raise HTTPException(status_code=400, detail=f"No se pudo iniciar la domiciliación: {str(e)[:120]}")
    return {"checkout_url": res["checkout_url"]}


@api.get("/me/contract.pdf")
async def my_contract_pdf(request: Request):
    user = await current_user(request)
    fid = user.get("fiscalId")
    if not fid:
        raise HTTPException(status_code=400, detail="Cuenta sin cliente asociado")
    tpl = await _get_contract_template()
    appc = await db.applications.find_one({"fiscalId": fid, "status": "COMPLETED"}, sort=[("signedAt", -1)])
    if appc:
        ct = await _app_to_contract(appc)
        code = appc.get("contractCode", "contrato")
    else:
        order = await db.orders.find_one({"fiscalId": fid, "contractNumber": {"$exists": True}}, sort=[("created", -1)])
        if not order:
            raise HTTPException(status_code=404, detail="No tienes ningún contrato disponible todavía")
        ct = await _build_contract(order)
        code = order.get("contractNumber", "contrato")
    pdf_bytes = generate_contract_pdf(ct, tpl)
    return StreamingResponse(io.BytesIO(pdf_bytes), media_type="application/pdf",
                             headers={"Content-Disposition": f"inline; filename={code}.pdf"})


# ------------------------- payments (Stripe) -------------------------
@api.post("/payments/checkout")
async def create_checkout(body: CheckoutRequest, request: Request):
    from bson import ObjectId
    user = await current_user(request)
    try:
        inv = await db.invoices.find_one({"_id": ObjectId(body.invoiceId)})
    except Exception:
        inv = None
    if not inv:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if user.get("role") == "client" and inv["fiscalId"] != user.get("fiscalId"):
        raise HTTPException(status_code=403, detail="No autorizado")
    await _stripe_apply()
    amount = int(round(inv["total"] * 100))
    session = stripe.checkout.Session.create(
        line_items=[{
            "price_data": {"currency": "eur", "unit_amount": amount,
                           "product_data": {"name": f"Factura {inv['invoiceNumber']}"}},
            "quantity": 1,
        }],
        mode="payment",
        success_url=f"{body.origin_url}/payment/success?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{body.origin_url}/payment/cancel",
        metadata={"invoice_id": str(inv["_id"]), "invoice_number": inv["invoiceNumber"]},
    )
    await db.payment_transactions.insert_one({
        "session_id": session.id, "invoice_id": str(inv["_id"]),
        "invoice_number": inv["invoiceNumber"], "amount": inv["total"], "currency": "eur",
        "status": "initiated", "payment_status": "pending",
        "created_at": now_iso(), "updated_at": now_iso(),
    })
    return {"checkout_url": session.url, "session_id": session.id}


class AccountLookup(BaseModel):
    query: str
    origin_url: Optional[str] = None


async def _resolve_customer_by_query(q: str):
    q = (q or "").strip()
    if not q:
        return None
    customer = await db.customers.find_one({"fiscalId": _norm_fiscal(q)})
    if not customer:
        line = await db.lines.find_one({"lineNumber": q})
        if line:
            customer = await db.customers.find_one({"fiscalId": line.get("fiscalId")})
    return customer


async def _pending_invoices(fiscal_id):
    invs = await db.invoices.find({"fiscalId": fiscal_id, "status": "pending"}).to_list(300)
    total = round(sum(float(i.get("total") or 0) for i in invs), 2)
    return invs, total


@api.post("/public/account/lookup")
async def public_account_lookup(body: AccountLookup):
    customer = await _resolve_customer_by_query(body.query)
    if not customer:
        raise HTTPException(status_code=404, detail="No encontramos ninguna cuenta con esos datos. Revisa tu DNI/CIF o número de línea.")
    invs, total = await _pending_invoices(customer["fiscalId"])
    items = [{"invoiceNumber": i.get("invoiceNumber"),
              "total": round(float(i.get("total") or 0), 2),
              "date": (i.get("date") or i.get("issueDate") or i.get("created") or "")[:10]}
             for i in invs]
    first = (customer.get("name") or "").split(" ")[0]
    return {"fiscalId": customer["fiscalId"], "name": first,
            "pendingTotal": total, "count": len(invs), "invoices": items}


@api.post("/public/account/checkout")
async def public_account_checkout(body: AccountLookup):
    customer = await _resolve_customer_by_query(body.query)
    if not customer:
        raise HTTPException(status_code=404, detail="No encontramos ninguna cuenta con esos datos.")
    invs, total = await _pending_invoices(customer["fiscalId"])
    if not invs or total <= 0:
        raise HTTPException(status_code=400, detail="No tienes facturas pendientes de pago. ¡Estás al día!")
    origin = (body.origin_url or os.environ.get("FRONTEND_URL", "")).rstrip("/")
    await _stripe_apply()
    session = stripe.checkout.Session.create(
        line_items=[{
            "price_data": {"currency": "eur", "unit_amount": int(round(total * 100)),
                           "product_data": {"name": f"Pago de facturas GoRoky · {customer.get('name', '')}".strip()}},
            "quantity": 1,
        }],
        mode="payment",
        success_url=f"{origin}/payment/success?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{origin}/payment/cancel",
        metadata={"fiscalId": customer["fiscalId"], "kind": "public_account"},
    )
    await db.payment_transactions.insert_one({
        "session_id": session.id, "kind": "public_account",
        "fiscalId": customer["fiscalId"], "customerName": customer.get("name"),
        "invoice_ids": [str(i["_id"]) for i in invs],
        "invoice_number": f"{len(invs)} factura(s)",
        "amount": total, "currency": "eur",
        "status": "initiated", "payment_status": "pending",
        "created_at": now_iso(), "updated_at": now_iso()})
    return {"checkout_url": session.url, "session_id": session.id}


@api.get("/admin/payments")
async def admin_payments(request: Request):
    await require_admin(request)
    custs = {c["fiscalId"]: c for c in await db.customers.find().to_list(50000)}

    def _method_of(inv, c):
        if inv.get("chargeStatus") == "processing":
            return "sepa"
        rec = (c.get("recurring") or {})
        if rec.get("method") == "sepa" or c.get("paymentMethod") == "SEPA CORE":
            return "sepa"
        if rec.get("method") == "card" or rec.get("last4"):
            return "card"
        return None

    def _status_of(inv):
        if inv.get("status") == "paid":
            return "paid"
        cs = inv.get("chargeStatus")
        if cs == "processing":
            return "processing"
        if cs == "failed":
            return "failed"
        return "pending"

    invs = await db.invoices.find().sort("date", -1).to_list(20000)
    out, seen = [], set()
    for i in invs:
        c = custs.get(i.get("fiscalId")) or {}
        num = i.get("invoiceNumber")
        seen.add(num)
        out.append({
            "id": str(i["_id"]), "invoiceNumber": num,
            "customerName": c.get("name") or i.get("customerName") or "—",
            "fiscalId": i.get("fiscalId"),
            "amount": round(float(i.get("total") or 0), 2), "currency": "eur",
            "kind": i.get("kind", "invoice"), "method": _method_of(i, c),
            "status": _status_of(i), "concept": i.get("concept") or i.get("period") or "Cuota",
            "paidAt": i.get("date"),
        })
    # transacciones de Stripe (pagos públicos "Pagar cuenta", SIM, etc.) sin factura asociada
    txns = await db.payment_transactions.find({"payment_status": "paid"}).sort("updated_at", -1).to_list(2000)
    for t in txns:
        if t.get("invoice_number") in seen:
            continue
        out.append({
            "id": str(t["_id"]), "invoiceNumber": t.get("invoice_number"),
            "customerName": t.get("customerName") or "—", "fiscalId": t.get("fiscalId"),
            "amount": round(float(t.get("amount") or 0), 2), "currency": t.get("currency", "eur"),
            "kind": t.get("kind", "invoice"), "method": "card",
            "status": "paid", "concept": t.get("concept") or t.get("kind") or "Pago",
            "paidAt": t.get("updated_at") or t.get("created_at"),
        })
    out.sort(key=lambda x: str(x.get("paidAt") or ""), reverse=True)
    return out


@api.get("/payments/status/{session_id}")
async def payment_status(session_id: str):
    from bson import ObjectId
    record = await db.payment_transactions.find_one({"session_id": session_id})
    if not record:
        raise HTTPException(status_code=404, detail="Transacción no encontrada")
    if record.get("payment_status") != "paid":
        try:
            await _stripe_apply()
            s = stripe.checkout.Session.retrieve(session_id)
            if s.payment_status == "paid" or s.status == "complete":
                await db.payment_transactions.update_one(
                    {"session_id": session_id, "payment_status": {"$ne": "paid"}},
                    {"$set": {"status": "completed", "payment_status": "paid", "updated_at": now_iso()}})
                if record.get("kind") == "subscription":
                    # fallback: configurar cobro recurrente sin esperar al webhook
                    already = await db.subscriptions.find_one(
                        {"billing.stripeSubscriptionId": s.get("subscription")}) if s.get("subscription") else None
                    if not already:
                        await _on_subscription_checkout(dict(s))
                elif record.get("kind") == "public_account" and record.get("invoice_ids"):
                    for iid in record["invoice_ids"]:
                        try:
                            await db.invoices.update_one({"_id": ObjectId(iid)}, {"$set": {"status": "paid"}})
                        except Exception:  # noqa
                            pass
                elif record.get("invoice_id"):
                    await db.invoices.update_one({"_id": ObjectId(record["invoice_id"])},
                                                 {"$set": {"status": "paid"}})
                record = await db.payment_transactions.find_one({"session_id": session_id})
        except Exception as e:  # noqa
            logger.warning("stripe status error: %s", e)
    return {"session_id": record["session_id"], "status": record["status"],
            "payment_status": record["payment_status"], "invoice_number": record.get("invoice_number")}


@app.post("/api/stripe/webhook")
async def stripe_webhook(request: Request):
    from bson import ObjectId
    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")
    cfg = await _stripe_apply()
    secret = (cfg.get("stripeWebhookSecret") or "").strip() or os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    try:
        event = stripe.Webhook.construct_event(payload, sig, secret)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid signature")
    obj, t = event["data"]["object"], event["type"]
    if t == "checkout.session.completed":
        mode = obj.get("mode")
        meta = obj.get("metadata", {}) or {}
        purpose = meta.get("purpose")
        if purpose == "reseller_setup":
            await _on_reseller_mandate_saved(obj)
        elif mode == "subscription":
            await _on_subscription_checkout(obj)  # legacy (suscripciones antiguas)
        elif mode == "setup" or purpose in ("card_setup", "onboarding", "admin_billing") or meta.get("monthly"):
            await _on_card_saved(obj)
        else:
            await db.payment_transactions.update_one(
                {"session_id": obj["id"], "payment_status": {"$ne": "paid"}},
                {"$set": {"status": "completed", "payment_status": obj.get("payment_status", "paid"),
                          "updated_at": now_iso()}})
            inv_id = obj.get("metadata", {}).get("invoice_id")
            if inv_id:
                await db.invoices.update_one({"_id": ObjectId(inv_id)}, {"$set": {"status": "paid"}})
            if obj.get("metadata", {}).get("kind") == "public_account":
                rec = await db.payment_transactions.find_one({"session_id": obj["id"]})
                for iid in (rec or {}).get("invoice_ids", []):
                    try:
                        await db.invoices.update_one({"_id": ObjectId(iid)}, {"$set": {"status": "paid"}})
                    except Exception:  # noqa
                        pass
    elif t == "invoice.payment_succeeded":
        sub_id = obj.get("subscription")
        if sub_id and obj.get("billing_reason") == "subscription_cycle":
            sub = await db.subscriptions.find_one({"billing.stripeSubscriptionId": sub_id})
            if sub:
                await _billing_success(sub)
    elif t == "invoice.payment_failed":
        sub_id = obj.get("subscription")
        if sub_id:
            sub = await db.subscriptions.find_one({"billing.stripeSubscriptionId": sub_id})
            if sub:
                await _billing_failed(sub)
    elif t == "payment_intent.succeeded":
        # cobro inmediato/SEPA que liquida más tarde → marcar la(s) factura(s) pagada(s).
        # update_many porque un cobro agrupado de revendedor usa un único PaymentIntent para varias facturas.
        await db.invoices.update_many(
            {"stripePaymentIntentId": obj["id"], "status": {"$ne": "paid"}},
            {"$set": {"status": "paid", "chargeStatus": "paid"}})
    elif t == "charge.refunded":
        await _on_charge_refunded(obj)
    elif t == "payment_intent.payment_failed":
        err = (obj.get("last_payment_error") or {}).get("message") or ""
        await db.invoices.update_many(
            {"stripePaymentIntentId": obj["id"], "status": {"$ne": "paid"}},
            {"$set": {"chargeStatus": "failed", "chargeError": err[:150]}})
    return {"status": "ok"}


# ------------------------- app settings (DB) -------------------------
async def get_app_settings():
    s = await db.app_settings.find_one({"_id": "config"})
    if not s:
        s = {"_id": "config", "autoApprove": False, "setupFee": 0.0,
             "shippingFeePeninsula": 8.0, "shippingFeeIslands": 10.0, "billingDay": 5,
             "reminderDays": BILLING_REMINDER_DAYS, "maxFailed": BILLING_MAX_FAILED,
             "created": now_iso()}
        await db.app_settings.insert_one(s)
    s.setdefault("shippingFeePeninsula", 8.0)
    s.setdefault("shippingFeeIslands", 10.0)
    s.setdefault("billingDay", 5)
    return s


async def _get_whatsapp_cfg():
    """Config de WhatsApp: primero la BD (panel admin), luego .env como fallback."""
    s = await get_app_settings()
    return {
        "api_key": (s.get("whatsappApiKey") or "").strip() or os.environ.get("WHATSAPP_API_KEY"),
        "instance": (s.get("whatsappInstance") or "").strip() or os.environ.get("WHATSAPP_INSTANCE_NAME"),
        "url": (s.get("whatsappApiUrl") or "").strip() or os.environ.get("WHATSAPP_API_URL"),
        "admin_phone": (s.get("whatsappAdminPhone") or "").strip(),
        "enabled": s.get("whatsappEnabled", True),
    }


async def _stripe_apply():
    """Aplica la clave de Stripe desde la BD (o .env como fallback) antes de cada operación."""
    s = await get_app_settings()
    key = (s.get("stripeSecretKey") or "").strip() or os.environ.get("STRIPE_SECRET_KEY") or "sk_test_emergent"
    stripe.api_key = key
    return s


def _mask_secret(v):
    if not v:
        return ""
    return "••••" + v[-4:] if len(v) > 4 else "••••"


@api.get("/admin/settings")
async def admin_settings_get(request: Request):
    await require_admin(request)
    s = await get_app_settings()
    s.pop("_id", None)
    # No exponer secretos completos
    s["stripeSecretKeyMasked"] = _mask_secret(s.get("stripeSecretKey"))
    s["stripeWebhookSecretMasked"] = _mask_secret(s.get("stripeWebhookSecret"))
    s["stripeSecretKeySet"] = bool(s.get("stripeSecretKey"))
    s["stripeWebhookSecretSet"] = bool(s.get("stripeWebhookSecret"))
    s.pop("stripeSecretKey", None)
    s.pop("stripeWebhookSecret", None)
    # WhatsApp: nunca exponer la key completa
    s["whatsappApiKeyMasked"] = _mask_secret(s.get("whatsappApiKey") or os.environ.get("WHATSAPP_API_KEY"))
    s["whatsappApiKeySet"] = bool(s.get("whatsappApiKey") or os.environ.get("WHATSAPP_API_KEY"))
    s.setdefault("whatsappInstance", os.environ.get("WHATSAPP_INSTANCE_NAME", ""))
    s.setdefault("whatsappApiUrl", os.environ.get("WHATSAPP_API_URL", "https://mitiendapro.com/api/v1/send"))
    s.pop("whatsappApiKey", None)
    return s


@api.put("/admin/settings")
async def admin_settings_put(body: AppSettingsBody, request: Request):
    await require_admin(request)
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    # No sobrescribir secretos con cadena vacía o el placeholder enmascarado
    for k in ("stripeSecretKey", "stripeWebhookSecret", "whatsappApiKey"):
        if k in updates and (not str(updates[k]).strip() or str(updates[k]).startswith("••••")):
            updates.pop(k)
    # Validar que las claves van en su campo correcto
    sk = str(updates.get("stripeSecretKey", "")).strip()
    if sk and not (sk.startswith("sk_") or sk.startswith("rk_")):
        raise HTTPException(status_code=400,
            detail="La clave secreta debe empezar por 'sk_live_' o 'sk_test_'. Parece que has pegado la clave PUBLICABLE (pk_...) en el campo de clave secreta.")
    pk = str(updates.get("stripePublishableKey", "")).strip()
    if pk and not pk.startswith("pk_"):
        raise HTTPException(status_code=400,
            detail="La clave publicable debe empezar por 'pk_'. Parece que has pegado la clave SECRETA (sk_...) en el campo de clave publicable.")
    if updates:
        await db.app_settings.update_one({"_id": "config"}, {"$set": updates}, upsert=True)
    if "stripeSecretKey" in updates:
        await _stripe_apply()
    s = await get_app_settings()
    s.pop("_id", None)
    s.pop("stripeSecretKey", None)
    s.pop("stripeWebhookSecret", None)
    s.pop("whatsappApiKey", None)
    await log_event("system", "info", f"Configuración actualizada: {', '.join(updates.keys())}")
    return s


# ------------------------- system events / alerts -------------------------
@api.get("/events")
async def list_events(request: Request, source: Optional[str] = None,
                      level: Optional[str] = None, unread: Optional[bool] = None):
    await require_admin(request)
    q = {}
    if source:
        q["source"] = source
    if level:
        q["level"] = level
    if unread:
        q["read"] = False
    events = await db.system_events.find(q).sort("created_at", -1).to_list(300)
    unread_count = await db.system_events.count_documents({"read": False})
    return {"events": [clean(e) for e in events], "unreadCount": unread_count}


@api.get("/events/unread-count")
async def events_unread(request: Request):
    await require_admin(request)
    return {"unreadCount": await db.system_events.count_documents({"read": False})}


@api.post("/events/{event_id}/read")
async def mark_event_read(event_id: str, request: Request):
    from bson import ObjectId
    await require_admin(request)
    await db.system_events.update_one({"_id": ObjectId(event_id)}, {"$set": {"read": True}})
    return {"ok": True}


@api.post("/events/read-all")
async def mark_all_read(request: Request):
    await require_admin(request)
    await db.system_events.update_many({"read": False}, {"$set": {"read": True}})
    return {"ok": True}


@api.get("/system/health")
async def system_health(request: Request):
    await require_admin(request)
    active_subs = await db.subscriptions.count_documents({"billing.enabled": True})
    failing = await db.subscriptions.count_documents({"billing.status": "past_due"})
    errors = await db.system_events.count_documents({"level": "error", "read": False})
    return {
        "likes": {"live": likes_client.CONNECTION_STATE["live"],
                  "error": likes_client.CONNECTION_STATE["last_error"],
                  "outboundIpHint": os.environ.get("OUTBOUND_IP_HINT", "")},
        "stripe": {"ok": True, "mode": os.environ.get("STRIPE_MODE", "test")},
        "email": {"configured": emailer.is_configured(), "sender": os.environ.get("SENDER_EMAIL", "")},
        "billing": {"activeSubscriptions": active_subs, "pastDue": failing},
        "unreadErrors": errors,
    }


# ------------------------- Monitor del servidor (solo super admin) -------------------------
async def _monitor_cfg():
    doc = await db.app_settings.find_one({"_id": "monitor"}) or {}
    return doc


class SecuritySettingsBody(BaseModel):
    reportEmail: Optional[str] = ""
    trapPrefix: Optional[str] = ""
    trustedIps: Optional[List[str]] = []
    securityAlerts: Optional[bool] = True


class SecurityKillBody(BaseModel):
    pid: int


class SecurityIpBody(BaseModel):
    ip: str
    reason: Optional[str] = ""


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return (fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "")) or ""


@api.post("/admin/monitor/security/kill")
async def monitor_security_kill(body: SecurityKillBody, request: Request):
    user = await require_superadmin(request)
    res = await asyncio.to_thread(security_monitor.kill_process, body.pid)
    await db.security_actions.insert_one({"type": "kill", "target": str(body.pid), "result": res,
                                          "by": user.get("email"), "at": now_iso()})
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error"))
    await log_event("security", "warning", f"Proceso detenido desde el monitor: {res['name']} (pid {res['pid']}, {res['user']}) por {user.get('email')}")
    return res


@api.get("/admin/monitor/security/blocked")
async def monitor_security_blocked(request: Request):
    await require_superadmin(request)
    docs = await db.blocked_ips.find().sort("at", -1).to_list(1000)
    return [{**{k: v for k, v in d.items() if k != "_id"}, "_id": str(d["_id"])} for d in docs]


@api.post("/admin/monitor/security/block")
async def monitor_security_block(body: SecurityIpBody, request: Request):
    import ipaddress
    user = await require_superadmin(request)
    try:
        ip = str(ipaddress.ip_address(body.ip.strip()))
    except ValueError:
        raise HTTPException(status_code=400, detail="IP no válida")
    obj = ipaddress.ip_address(ip)
    cfg = await _monitor_cfg()
    if obj.is_private or obj.is_loopback or obj.is_link_local or obj.is_unspecified:
        raise HTTPException(status_code=400, detail="No se bloquean IPs privadas o locales del propio servidor")
    if ip == _client_ip(request) or ip in (cfg.get("trustedIps") or []):
        raise HTTPException(status_code=400, detail="Es tu propia IP o una IP de confianza: no se bloquea para no dejarte fuera")
    try:
        engine = await asyncio.to_thread(security_monitor.block_ip, ip)
    except Exception as e:  # noqa
        raise HTTPException(status_code=500, detail=f"No se pudo bloquear en el firewall: {str(e)[:150]}")
    await db.blocked_ips.update_one({"_id": ip}, {"$set": {"ip": ip, "reason": (body.reason or "")[:200], "engine": engine,
                                                          "by": user.get("email"), "at": now_iso()}}, upsert=True)
    await db.security_actions.insert_one({"type": "block", "target": ip, "by": user.get("email"), "at": now_iso()})
    await log_event("security", "warning", f"IP bloqueada en el firewall ({engine}): {ip} · {body.reason or ''}")
    return {"ok": True, "ip": ip, "engine": engine}


@api.delete("/admin/monitor/security/block/{ip}")
async def monitor_security_unblock(ip: str, request: Request):
    user = await require_superadmin(request)
    if not await db.blocked_ips.find_one({"_id": ip}):
        raise HTTPException(status_code=404, detail="Esa IP no está en la lista de bloqueadas")
    await asyncio.to_thread(security_monitor.unblock_ip, ip)
    await db.blocked_ips.delete_one({"_id": ip})
    await db.security_actions.insert_one({"type": "unblock", "target": ip, "by": user.get("email"), "at": now_iso()})
    return {"ok": True}


async def _reapply_blocked_ips():
    """iptables no persiste tras reinicio: re-aplica la lista guardada al arrancar."""
    if not os.path.isdir(os.environ.get("VHOSTS_PATH", "/var/www/vhosts")):
        return
    for b in await db.blocked_ips.find().to_list(1000):
        try:
            await asyncio.to_thread(security_monitor.block_ip, b["_id"])
        except Exception as e:  # noqa
            logger.warning("reapply block %s: %s", b["_id"], e)


async def _security_report_html():
    cfg, data, acked = await _security_snapshot()
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    alerts = await db.security_alerted.find({"at": {"$gte": since}}).sort("at", -1).to_list(200)
    actions = await db.security_actions.find({"at": {"$gte": since}}).sort("at", -1).to_list(200)
    blocked = await db.blocked_ips.find().to_list(1000)
    m = await asyncio.to_thread(server_monitor.system_metrics)
    sec = [("Conexiones salientes sospechosas", [c for c in data["outbound"] if c["suspicious"] and c["fp"] not in acked]),
           ("Trampa (intentos bloqueados 24 h)", data["trap"]), ("Procesos web no-PHP", data["webProcs"]),
           ("Procesos desde /tmp", data["tmpProcs"]), ("CPU alta desconocida", [c for c in data["cpu"] if c["suspicious"]]),
           ("Persistencia (no conocida)", [f for f in data["persistence"] if not f["known"] and f["fp"] not in acked]),
           ("Logins", [x for x in data["logins"] if x["fp"] not in acked]), ("PHP en carpetas de subidas", data["phpUploads"])]
    def badge(n):
        return f"<b style='color:{'#dc2626' if n else '#059669'}'>{n if n else 'OK'}</b>"
    rows = "".join(f"<tr><td style='padding:6px 0;border-bottom:1px solid #eee'>{t}</td><td style='text-align:right;border-bottom:1px solid #eee'>{badge(len(r))}</td></tr>" for t, r in sec)
    al = "".join(f"<li style='margin:3px 0'>{a['at'][:16].replace('T', ' ')} · {a['msg'][:200]}</li>" for a in alerts[:40]) or "<li>Ninguna alerta nueva esta semana.</li>"
    ac = "".join(f"<li>{a['at'][:16].replace('T', ' ')} · {a['type']} {a['target']} ({a.get('by')})</li>" for a in actions[:40]) or "<li>Ninguna.</li>"
    bl = ", ".join(b["_id"] for b in blocked) or "ninguna"
    cpu = m.get("cpu", {}).get("percent") if isinstance(m.get("cpu"), dict) else m.get("cpu_percent")
    mem = m.get("memory", {}).get("percent") if isinstance(m.get("memory"), dict) else ""
    body = (f"<p>Resumen de seguridad de los últimos 7 días del servidor GoRoky.</p>"
            f"<p><b>Estado actual:</b> CPU {cpu}% · RAM {mem}% · {len(alerts)} alerta(s) nuevas en la semana.</p>"
            f"<table width='100%' style='font-size:13px;border-collapse:collapse'>{rows}</table>"
            f"<h3 style='font-size:15px;margin-top:20px'>Alertas de la semana</h3><ul style='font-size:12px;padding-left:18px'>{al}</ul>"
            f"<h3 style='font-size:15px'>Acciones realizadas</h3><ul style='font-size:12px;padding-left:18px'>{ac}</ul>"
            f"<p style='font-size:12px'><b>IPs bloqueadas:</b> {bl}</p>"
            f"<p style='font-size:12px;color:#6b7280'>Detalle en tiempo real: CRM → Monitor del servidor → Seguridad.</p>")
    return emailer.base_template("Informe semanal de seguridad", body), len(alerts)


async def _send_security_report():
    cfg = await _monitor_cfg()
    to = (cfg.get("reportEmail") or "ed0.2580@gmail.com").strip()
    html, n = await _security_report_html()
    await emailer.send_email(to, f"Informe semanal de seguridad · GoRoky · {n} alerta(s)", html)
    return to


async def security_weekly_report_job():
    if not os.path.isdir(os.environ.get("VHOSTS_PATH", "/var/www/vhosts")):
        return
    if not await _job_once("security_report", datetime.now(timezone.utc).strftime("%Y-%W")):
        return
    try:
        await _send_security_report()
    except Exception as e:  # noqa
        logger.warning("security report: %s", e)


@api.post("/admin/monitor/security/report")
async def monitor_security_report_now(request: Request):
    await require_superadmin(request)
    try:
        to = await _send_security_report()
    except Exception as e:  # noqa
        raise HTTPException(status_code=400, detail=f"No se pudo enviar: {str(e)[:150]}")
    return {"ok": True, "to": to}


class SecurityAckBody(BaseModel):
    fp: str
    label: Optional[str] = ""


async def _security_snapshot():
    cfg = await _monitor_cfg()
    data = await asyncio.to_thread(security_monitor.collect, cfg)
    acked = {a["_id"] for a in await db.security_acks.find({}, {"_id": 1}).to_list(5000)}
    return cfg, data, acked


@api.get("/admin/monitor/security")
async def monitor_security(request: Request):
    await require_superadmin(request)
    cfg, data, acked = await _security_snapshot()
    for key in ("outbound", "nonRoot", "trap", "webProcs", "tmpProcs", "cpu", "persistence", "logins", "phpUploads"):
        for r in data[key]:
            r["acked"] = r["fp"] in acked
    data["myIp"] = _client_ip(request)
    data["blockedIps"] = [b["_id"] for b in await db.blocked_ips.find({}, {"_id": 1}).to_list(1000)]
    data["settings"] = {"trapPrefix": cfg.get("trapPrefix", ""), "trustedIps": cfg.get("trustedIps", []),
                        "reportEmail": cfg.get("reportEmail") or "ed0.2580@gmail.com",
                        "securityAlerts": cfg.get("securityAlerts", True)}
    data["openFindings"] = len(security_monitor.findings(data, acked))
    return data


@api.post("/admin/monitor/security/ack")
async def monitor_security_ack(body: SecurityAckBody, request: Request):
    user = await require_superadmin(request)
    await db.security_acks.update_one({"_id": body.fp}, {"$set": {"label": (body.label or "")[:300], "by": user.get("email"), "at": now_iso()}}, upsert=True)
    return {"ok": True}


@api.delete("/admin/monitor/security/ack/{fp}")
async def monitor_security_unack(fp: str, request: Request):
    await require_superadmin(request)
    await db.security_acks.delete_one({"_id": fp})
    return {"ok": True}


@api.put("/admin/monitor/security/settings")
async def monitor_security_settings(body: SecuritySettingsBody, request: Request):
    await require_superadmin(request)
    ips = [i.strip() for i in (body.trustedIps or []) if i.strip()][:50]
    await db.app_settings.update_one({"_id": "monitor"}, {"$set": {
        "trapPrefix": (body.trapPrefix or "").strip()[:60], "trustedIps": ips, "securityAlerts": bool(body.securityAlerts),
        "reportEmail": (body.reportEmail or "").strip()[:120] or "ed0.2580@gmail.com"}}, upsert=True)
    return {"ok": True}


async def security_alert_job():
    """Cada 5 min: avisa (CRM + WhatsApp) solo de hallazgos NUEVOS. Solo en el VPS con Plesk."""
    if not os.path.isdir(os.environ.get("VHOSTS_PATH", "/var/www/vhosts")):
        return
    now = datetime.now(timezone.utc)
    if not await _job_once("security_alert", now.strftime("%Y-%m-%d %H:") + str(now.minute // 5)):
        return
    cfg, data, acked = await _security_snapshot()
    if not cfg.get("securityAlerts", True):
        return
    new = []
    for key, msg in security_monitor.findings(data, acked):
        try:
            await db.security_alerted.insert_one({"_id": key, "msg": msg, "at": now_iso()})
            new.append(msg)
        except DuplicateKeyError:
            continue
    if not new:
        return
    for msg in new[:20]:
        await log_event("security", "critical", msg, {})
    wa = await _get_whatsapp_cfg()
    if wa and wa.get("admin_phone"):
        text = "🚨 *Alerta de seguridad · servidor GoRoky*\n\n" + "\n".join(f"• {m[:180]}" for m in new[:6])
        if len(new) > 6:
            text += f"\n… y {len(new) - 6} más."
        text += "\n\nRevísalo en CRM → Monitor del servidor → Seguridad."
        _spawn_bg(send_whatsapp(wa["admin_phone"], text))


@api.get("/admin/monitor/access")
async def monitor_access(request: Request):
    """Indica si el usuario actual puede ver el monitor (para mostrar/ocultar el menú)."""
    user = await current_user(request)
    allowed = _superadmin_emails()
    ok = user.get("role") == "admin" and (not allowed or (user.get("email") or "").lower() in allowed)
    return {"allowed": bool(ok)}


@api.get("/admin/monitor/system")
async def monitor_system(request: Request):
    await require_superadmin(request)
    metrics = await asyncio.to_thread(server_monitor.system_metrics)
    services = await asyncio.to_thread(server_monitor.service_status)
    # estado de MongoDB
    mongo_ok = True
    try:
        await db.command("ping")
    except Exception:  # noqa
        mongo_ok = False
    integrations = {
        "likes": {"live": likes_client.CONNECTION_STATE.get("live"),
                  "error": likes_client.CONNECTION_STATE.get("last_error")},
        "stripe": {"mode": os.environ.get("STRIPE_MODE", "test")},
        "email": {"configured": emailer.is_configured(), "sender": os.environ.get("SENDER_EMAIL", "")},
        "mongo": {"ok": mongo_ok},
    }
    cfg = await _monitor_cfg()
    return {"metrics": metrics, "services": services, "integrations": integrations,
            "pleskConfigured": plesk_client.configured(cfg)}


@api.get("/admin/monitor/domains")
async def monitor_domains(request: Request):
    """Consumo por dominio: tráfico/peticiones (logs) + uso de disco. Detecta ataques con firmas precisas."""
    await require_superadmin(request)
    cfg = await _monitor_cfg()
    kw = {
        "window_minutes": int(cfg.get("attackWindowMinutes") or 60),
        "flood_rpm": int(cfg.get("attackFloodRpm") or 120),
        "auth_threshold": int(cfg.get("attackAuthThreshold") or 30),
        "scan_threshold": int(cfg.get("attackScanThreshold") or 25),
        "inject_threshold": int(cfg.get("attackInjectThreshold") or 5),
        "whitelist": cfg.get("attackWhitelistIps") or [],
    }
    traffic = await asyncio.to_thread(lambda: server_monitor.domain_traffic(**kw))
    disk = await asyncio.to_thread(server_monitor.domain_disk_usage)
    return {"traffic": traffic, "disk": disk, "thresholds": kw}


@api.get("/admin/monitor/file-changes")
async def monitor_file_changes(request: Request, hours: int = 24):
    await require_superadmin(request)
    hours = max(1, min(hours, 720))
    data = await asyncio.to_thread(server_monitor.recent_file_changes, hours)
    return data


def _app_keywords(cfg):
    kw = cfg.get("appKeywords") if isinstance(cfg, dict) else None
    if isinstance(kw, list) and kw:
        return [str(k) for k in kw]
    return ["tramilex", "goroky", "ingresoqr", "gym24", "mvg"]


@api.get("/admin/monitor/services")
async def monitor_services(request: Request):
    """Servicios systemd agrupados por app + servicios activos + puertos a la escucha."""
    await require_superadmin(request)
    cfg = await _monitor_cfg()
    apps = await asyncio.to_thread(db_monitor.app_services, _app_keywords(cfg))
    ports = await asyncio.to_thread(db_monitor.listening_ports)
    return {"apps": apps, "ports": ports, "keywords": _app_keywords(cfg)}


@api.get("/admin/monitor/databases")
async def monitor_databases(request: Request):
    """Estado y consumo de las bases de datos (MongoDB en vivo + MySQL/MariaDB). Solo lectura."""
    await require_superadmin(request)
    # MongoDB (motor, async, seguro)
    mongo = {"available": False, "note": "No disponible"}
    try:
        info = await client.admin.command("listDatabases")
        dbs = sorted([{"name": d["name"], "bytes": int(d.get("sizeOnDisk", 0) or 0),
                       "human": server_monitor._fmt_bytes(d.get("sizeOnDisk", 0) or 0)}
                      for d in info.get("databases", [])],
                     key=lambda x: x["bytes"], reverse=True)
        ss = await client.admin.command("serverStatus")
        conns = ss.get("connections", {}) or {}
        opc = ss.get("opcounters", {}) or {}
        mem = ss.get("mem", {}) or {}
        mongo = {
            "available": True,
            "version": ss.get("version"),
            "uptime": int(ss.get("uptime", 0) or 0),
            "totalBytes": int(info.get("totalSize", 0) or 0),
            "totalHuman": server_monitor._fmt_bytes(info.get("totalSize", 0) or 0),
            "databases": dbs,
            "connections": {"current": conns.get("current"), "available": conns.get("available"),
                            "active": conns.get("active")},
            "opcounters": opc,
            "memResidentMB": mem.get("resident"),
        }
    except Exception as e:  # noqa
        mongo = {"available": False, "note": f"MongoDB: {str(e)[:140]}"}
    cfg = await _monitor_cfg()
    mysql = await asyncio.to_thread(db_monitor.mysql_stats, cfg)
    return {"mongo": mongo, "mysql": mysql}


@api.get("/admin/monitor/plesk/domains")
async def monitor_plesk_domains(request: Request):
    await require_superadmin(request)
    cfg = await _monitor_cfg()
    data, err = await asyncio.to_thread(plesk_client.list_domains, cfg)
    if err:
        raise HTTPException(status_code=503, detail=f"Plesk: {err}")
    return {"domains": data}


@api.post("/admin/monitor/plesk/login-link")
async def monitor_plesk_login(request: Request):
    """Genera un enlace de un solo uso para entrar al panel de Plesk."""
    await require_superadmin(request)
    cfg = await _monitor_cfg()
    data, err = await asyncio.to_thread(plesk_client.login_link, cfg)
    if err:
        raise HTTPException(status_code=503, detail=f"Plesk: {err}")
    stdout = ""
    if isinstance(data, dict):
        stdout = (data.get("stdout") or data.get("output") or "").strip()
    links = re.findall(r"https?://\S+", stdout)
    host = (cfg.get("pleskHost") or os.environ.get("PLESK_HOST") or "").rstrip("/")
    return {"links": links, "raw": stdout, "panelUrl": host}


class FileLinkBody(BaseModel):
    domain: str
    path: str


@api.post("/admin/monitor/plesk/file-link")
async def monitor_plesk_file_link(body: FileLinkBody, request: Request):
    """Genera el enlace al Administrador de Archivos de Plesk en la carpeta del archivo modificado."""
    await require_superadmin(request)
    from urllib.parse import quote
    cfg = await _monitor_cfg()
    host = (cfg.get("pleskHost") or os.environ.get("PLESK_HOST") or "https://127.0.0.1:8443").rstrip("/")
    data, err = await asyncio.to_thread(plesk_client.list_domains, cfg)
    if err:
        raise HTTPException(status_code=503, detail=f"Plesk: {err}")
    dom = body.domain.strip().lower()
    did = None
    for d in (data or []):
        if str(d.get("name", "")).lower() == dom or str(d.get("ascii_name", "")).lower() == dom:
            did = d.get("id")
            break
    # path viene como "<dominio>/httpdocs/.../fichero" → relativo al home = quitar "<dominio>/"
    rel = body.path
    if rel.startswith(body.domain + "/"):
        rel = rel[len(body.domain) + 1:]
    folder = "/" + os.path.dirname(rel).strip("/")
    cur = quote(folder, safe="")
    if did:
        url = f"{host}/smb/file-manager/list/domainId/{did}?currentDir={cur}"
    else:
        url = f"{host}/smb/file-manager/list/?currentDir={cur}"
    return {"url": url, "domainId": did, "folder": folder}


class MonitorPleskConfig(BaseModel):
    pleskHost: Optional[str] = None
    pleskApiKey: Optional[str] = None
    mysqlHost: Optional[str] = None
    mysqlUser: Optional[str] = None
    mysqlPassword: Optional[str] = None
    mysqlPort: Optional[int] = None
    appKeywords: Optional[List[str]] = None


def _mask(v):
    if not v:
        return ""
    return f"••••{v[-4:]}" if len(v) > 4 else "••••"


@api.get("/admin/monitor/plesk/config")
async def get_monitor_plesk_config(request: Request):
    await require_superadmin(request)
    cfg = await _monitor_cfg()
    key = cfg.get("pleskApiKey") or os.environ.get("PLESK_API_KEY") or ""
    mysql_pw = cfg.get("mysqlPassword") or os.environ.get("MYSQL_PASSWORD") or ""
    return {"pleskHost": cfg.get("pleskHost") or os.environ.get("PLESK_HOST") or "https://127.0.0.1:8443",
            "pleskApiKeyMasked": _mask(key), "configured": bool(key),
            "mysqlHost": cfg.get("mysqlHost") or os.environ.get("MYSQL_HOST") or "127.0.0.1",
            "mysqlUser": cfg.get("mysqlUser") or os.environ.get("MYSQL_USER") or "admin",
            "mysqlPort": cfg.get("mysqlPort") or 3306,
            "mysqlPasswordMasked": _mask(mysql_pw), "mysqlConfigured": bool(mysql_pw),
            "appKeywords": _app_keywords(cfg)}


@api.put("/admin/monitor/plesk/config")
async def set_monitor_plesk_config(body: MonitorPleskConfig, request: Request):
    await require_superadmin(request)
    upd = {}
    if body.pleskHost is not None:
        upd["pleskHost"] = body.pleskHost.strip().rstrip("/")
    if body.pleskApiKey is not None and body.pleskApiKey.strip() and "••••" not in body.pleskApiKey:
        upd["pleskApiKey"] = body.pleskApiKey.strip()
    if body.mysqlHost is not None:
        upd["mysqlHost"] = body.mysqlHost.strip()
    if body.mysqlUser is not None:
        upd["mysqlUser"] = body.mysqlUser.strip()
    if body.mysqlPort is not None:
        upd["mysqlPort"] = int(body.mysqlPort)
    if body.mysqlPassword is not None and body.mysqlPassword.strip() and "••••" not in body.mysqlPassword:
        upd["mysqlPassword"] = body.mysqlPassword.strip()
    if body.appKeywords is not None:
        upd["appKeywords"] = [k.strip() for k in body.appKeywords if k.strip()]
    if upd:
        await db.app_settings.update_one({"_id": "monitor"}, {"$set": upd}, upsert=True)
    cfg = await _monitor_cfg()
    test = await asyncio.to_thread(plesk_client.test_connection, cfg)
    return {"ok": True, "test": test}


# ------------------------- Solicitudes (application review) -------------------------
@api.get("/applications")
async def list_applications(request: Request, status: Optional[str] = None):
    await require_admin(request)
    q = {}
    if status:
        q["reviewStatus"] = status
    apps = await db.applications.find(q).sort("createdAt", -1).to_list(500)
    return [{"token": a["token"], "contractCode": a.get("contractCode"),
             "name": f"{a.get('name','')} {a.get('firstSurname','')}".strip(),
             "fiscalId": a.get("fiscalId"), "email": a.get("email"),
             "productName": a.get("productName"), "family": a.get("family"),
             "price": a.get("price"), "status": a.get("status"),
             "reviewStatus": a.get("reviewStatus", "PENDING_REVIEW"),
             "paymentStatus": a.get("paymentStatus", "pending"),
             "paymentMethod": a.get("paymentMethod", "sepa"),
             "simType": a.get("simType", "esim"),
             "lineNumber": a.get("lineNumber"), "createdAt": a.get("createdAt")}
            for a in apps]


@api.get("/applications/{token}/detail")
async def application_detail(token: str, request: Request):
    await require_admin(request)
    a = await db.applications.find_one({"token": token})
    if not a:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada")
    return clean(a)


async def _do_activate_order(order):
    """Activa la línea de una orden, envía email de bienvenida (+QR eSIM) y gestiona envío de SIM física."""
    await db.orders.update_one({"orderId": order["orderId"]},
                               {"$set": {"status": "COMPLETED", "activatedAt": now_iso()}})
    line = await db.lines.find_one({"lineNumber": order.get("lineNumber")}) if order.get("lineNumber") else None
    # No sobrescribir el estado real de una línea espejada de Likes.
    if line and line.get("source") != "likes":
        await db.lines.update_one({"lineNumber": line["lineNumber"]},
                                  {"$set": {"status": "ACTIVE"}})
    cust = await db.customers.find_one({"fiscalId": order["fiscalId"]})
    to = cust.get("email") if cust else None
    pins = (line or {}).get("pins") or {}
    body = (f"Hola {order.get('customerName', '')},<br><br>¡<b>Enhorabuena! Tu pedido se ha procesado correctamente</b> "
            f"y tu línea ya está <b>activada</b>. Ya puedes disfrutar de <b>{order.get('productName', '')}</b>.<br><br>"
            "<b>Datos de tu línea:</b><br>"
            f"• Número: <b>{order.get('lineNumber', '')}</b><br>"
            f"• PIN: <b>{pins.get('pin', '—')}</b> · PUK: <b>{pins.get('puk', '—')}</b><br>"
            f"• PIN2: {pins.get('pin2', '—')} · PUK2: {pins.get('puk2', '—')}<br>"
            f"• ICC (SIM): {(line or {}).get('icc', '—')}<br>")
    if line and line.get("eSim") and line.get("esimData"):
        e = line["esimData"]
        body += ("<br><b>Instalación de tu eSIM:</b><br>"
                 f"Escanea este QR desde tu móvil:<br><br>"
                 f"<img src='{e.get('qrUrl')}' alt='QR eSIM' width='200' height='200' /><br>"
                 f"Código de activación: <b>{e.get('activationCode')}</b><br>"
                 f"SM-DP+: {e.get('smdpAddress')}<br>")
    body += "<br>Gracias por confiar en GoRoky. 🎉"
    await _send_mail_safe("email", to, "¡Enhorabuena! Tu pedido se ha procesado correctamente · GoRoky",
                          emailer.base_template("¡Enhorabuena! Tu pedido se ha procesado correctamente", body))
    # crear acceso a la app + enviar credenciales (si aún no tiene usuario)
    if cust:
        await _ensure_client_access(cust)
    await log_event("order", "success",
                    f"Línea {order.get('lineNumber')} activada · {order.get('customerName')}",
                    {"orderId": order["orderId"]})
    # SIM física → crear envío
    if line and line.get("family") == "Mobile" and not line.get("eSim"):
        exists = await db.shipments.find_one({"lineNumber": line["lineNumber"]})
        if not exists:
            await db.shipments.insert_one({
                "shipmentId": str(uuid.uuid4().int)[:10], "fiscalId": order["fiscalId"],
                "customerName": order.get("customerName"), "lineNumber": line["lineNumber"],
                "address": (cust.get("billingAddress") or {}).get("street", "") if cust else "",
                "status": "PENDING", "carrier": None, "tracking": None, "created": now_iso()})
            await log_event("order", "info",
                            f"Envío de SIM física pendiente · línea {line['lineNumber']}")
    # comisión de revendedor por SIM activada
    owner_id = order.get("ownerId")
    if owner_id:
        owner = await db.users.find_one({"_id": _OID(owner_id)})
        if owner and owner.get("role") == "reseller" and (owner.get("commissionPerSim") or 0) > 0:
            await db.commissions.insert_one({
                "commissionId": str(uuid.uuid4().int)[:10], "resellerId": owner_id,
                "resellerName": owner.get("name"), "lineNumber": order.get("lineNumber"),
                "customerName": order.get("customerName"), "amount": owner["commissionPerSim"],
                "created": now_iso()})
            await log_event("order", "success",
                            f"Comisión {owner['commissionPerSim']:.2f}€ para {owner.get('name')} · línea {order.get('lineNumber')}")


async def _post_provision_bg(fiscal_id, contract_code):
    """Espeja los datos reales de Likes y activa el servicio (email bienvenida + acceso app).
    Se ejecuta fuera de la petición HTTP para no superar el timeout del proxy."""
    try:
        await likes_reconcile.reconcile_customer(db, fiscal_id)
    except Exception as e:  # noqa
        logger.warning("reconcile tras aprobar bg %s: %s", fiscal_id, e)
    order = await db.orders.find_one({"contractNumber": contract_code})
    if order:
        try:
            await _do_activate_order(order)
        except Exception as e:  # noqa
            logger.warning("activate bg %s: %s", contract_code, e)


async def _provision_via_likes(a):
    """Aprueba un alta: crea la orden REAL en Likes (cliente + docs + signupv2 + contrato),
    espeja los datos 100% reales (nº línea, ICC, PIN/PUK, SVAs, GB, estado, CDRs) y activa el
    servicio. Lanza HTTPException si Likes no está disponible (no se fabrican datos)."""
    order = await db.orders.find_one({"contractNumber": a.get("contractCode")})
    if not order:
        raise HTTPException(status_code=400, detail="La solicitud aún no tiene orden (contrato sin firmar)")
    # 1) Crear el alta real en Likes
    result = await _trigger_likes_sync(a["contractCode"])
    if not result.get("synced"):
        reason = result.get("reason")
        if reason == "not_connected":
            raise HTTPException(status_code=503,
                detail="Likes no está conectado (IP no autorizada). El alta se crea en Likes al aprobar; no se puede aprobar sin conexión con Likes.")
        detail = (result.get("log") or [""])[-1] if result.get("log") else ""
        logger.error("Likes rechazó el alta al aprobar (contrato=%s): %s · %s", a.get("contractCode"), reason, detail)
        raise HTTPException(status_code=400,
            detail=f"Likes no pudo crear el alta: {detail or reason or 'error desconocido'}")
    # 2) Reconciliación de datos reales + activación del servicio EN SEGUNDO PLANO
    #    (evita superar el timeout del proxy en altas largas con muchas llamadas a Likes).
    #    El email de bienvenida se envía con los datos reales ya espejados.
    _spawn_bg(_post_provision_bg(a["fiscalId"], a.get("contractCode")))
    order = await db.orders.find_one({"contractNumber": a.get("contractCode")})
    return result, order


@api.post("/applications/{token}/approve")
async def approve_application(token: str, request: Request):
    await require_admin(request)
    a = await db.applications.find_one({"token": token})
    if not a:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada")
    result, order = await _provision_via_likes(a)
    await db.applications.update_one({"token": token},
        {"$set": {"reviewStatus": "APPROVED", "approvedAt": now_iso(),
                  "likesOrderId": result.get("likesOrderId")}})
    await log_event("order", "success",
                    f"Alta aprobada y creada en Likes · {a.get('name')} ({a.get('fiscalId')}) · Likes orderId {result.get('likesOrderId')}")
    return {"ok": True, "reviewStatus": "APPROVED", "likesOrderId": result.get("likesOrderId")}


REJECT_REASONS = {
    "incomplete_data": "Datos incompletos",
    "doc_quality": "Foto del DNI/Pasaporte con mala resolución o ilegible",
    "doc_mismatch": "Los datos no coinciden con el documento",
    "selfie_issue": "Selfie de verificación no válida",
    "iban_issue": "IBAN / datos bancarios incorrectos",
    "address_issue": "Dirección incorrecta o incompleta",
    "other": "Otro motivo",
}


@api.post("/applications/{token}/reject")
async def reject_application(token: str, body: RejectBody, request: Request):
    await require_admin(request)
    a = await db.applications.find_one({"token": token})
    if not a:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada")
    label = REJECT_REASONS.get(body.category or "", "")
    reason_full = " · ".join([x for x in [label, (body.reason or "").strip()] if x]) or "Documentación incompleta"
    # Se devuelve al cliente para corrección (no es un rechazo terminal): puede reenviar sus datos.
    await db.applications.update_one({"token": token},
        {"$set": {"reviewStatus": "CHANGES_REQUESTED", "rejectReason": body.reason or "",
                  "rejectCategory": body.category or "", "rejectLabel": label, "rejectedAt": now_iso()}})
    order = await db.orders.find_one({"contractNumber": a.get("contractCode")})
    if order:
        await db.orders.update_one({"orderId": order["orderId"]}, {"$set": {"status": "ON_HOLD"}})
    link = f"{os.environ.get('FRONTEND_URL', '').rstrip('/')}/corregir/{token}"
    await _send_mail_safe("email", a.get("email"), "Necesitamos que revises tu solicitud · GoRoky",
        emailer.base_template("Necesitamos que corrijas algunos datos",
            f"Hola {a.get('name','')},<br><br>Para poder completar tu alta necesitamos que revises tu solicitud.<br><br>"
            f"<b>Motivo:</b> {reason_full}<br><br>"
            "Por favor, vuelve a subir tu documentación y reenvía tu solicitud desde este enlace:<br><br>"
            f"<a href='{link}' style='background:#0033ff;color:#fff;padding:11px 20px;border-radius:22px;text-decoration:none;font-weight:bold'>Corregir mi solicitud</a>"
            "<br><br>En cuanto la reenvíes, la revisaremos de nuevo lo antes posible."))
    await log_event("order", "warning",
                    f"Solicitud devuelta al cliente para corrección · {a.get('name')} ({a.get('fiscalId')}): {reason_full}")
    return {"ok": True, "reviewStatus": "CHANGES_REQUESTED"}


@api.post("/applications/{token}/delete")
async def delete_application(token: str, request: Request):
    """Elimina una solicitud de alta del CRM. Si tiene una orden local aún NO aprovisionada
    en Likes (sin likesOrderId y no activada), también la borra junto a su factura pendiente."""
    await require_admin(request)
    a = await db.applications.find_one({"token": token})
    if not a:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada")
    removed = {"orders": 0, "invoices": 0}
    code = a.get("contractCode")
    if code:
        order = await db.orders.find_one({"contractNumber": code})
        if order and not order.get("likesOrderId") and order.get("status") not in ("COMPLETED", "ACTIVE"):
            inv = await db.invoices.delete_many(
                {"contractNumber": code, "status": {"$ne": "paid"}})
            removed["invoices"] = inv.deleted_count
            await db.orders.delete_one({"orderId": order["orderId"]})
            removed["orders"] = 1
    await db.applications.delete_one({"token": token})
    await log_event("order", "info",
                    f"Solicitud eliminada · {a.get('name')} ({a.get('fiscalId')})"
                    + (f" · orden y {removed['invoices']} factura(s) locales borradas" if removed["orders"] else ""))
    return {"ok": True, **removed}



# ------------------------- recurring billing (card / SEPA) -------------------------
async def _ensure_stripe_customer(customer):
    """Devuelve el Customer de Stripe para el cliente EN EL MODO ACTUAL (test/live).
    Si el ID guardado no existe en el modo actual (p.ej. se creó en test y ahora estamos
    en live), crea uno nuevo. Guarda el ID por modo para no mezclar test y live."""
    await _stripe_apply()
    key = stripe.api_key or ""
    mode = "live" if key.startswith("sk_live") else "test"
    field = f"stripeCustomerId_{mode}"
    # ID candidato: el del modo actual, o el legacy (que históricamente fue test)
    cid = customer.get(field) or (customer.get("stripeCustomerId") if mode == "test" else None)
    if cid:
        try:
            c = stripe.Customer.retrieve(cid)
            if not getattr(c, "deleted", False):
                return cid
        except Exception:
            pass  # no existe en este modo → se recrea abajo
    sc = stripe.Customer.create(
        name=f"{customer.get('name','')} {customer.get('firstSurname','')}".strip(),
        email=customer.get("email"),
        metadata={"fiscalId": customer["fiscalId"]})
    await db.customers.update_one({"fiscalId": customer["fiscalId"]},
                                 {"$set": {field: sc.id, "stripeCustomerId": sc.id}})
    customer[field] = sc.id
    customer["stripeCustomerId"] = sc.id
    return sc.id


def _next_billing_day_ts(billing_day=5):
    """Epoch del próximo día {billing_day} del mes (para anclar el primer cobro de Stripe)."""
    today = datetime.now(timezone.utc)
    billing_day = max(1, min(28, int(billing_day or 5)))
    if today.day < billing_day:
        nb = today.replace(day=billing_day, hour=6, minute=0, second=0, microsecond=0)
    else:
        y = today.year + (1 if today.month == 12 else 0)
        m = 1 if today.month == 12 else today.month + 1
        nb = today.replace(year=y, month=m, day=billing_day, hour=6, minute=0, second=0, microsecond=0)
    # Stripe exige que el trial_end esté al menos ~48h en el futuro
    if (nb - today).total_seconds() < 60 * 60 * 49:
        nb = nb + timedelta(days=30)
    return int(nb.timestamp())


async def _pending_shipping_fee(customer):
    """8/10 € si el cliente tiene una orden de SIM física con envío aún NO cobrado; 0 en otro caso."""
    order = await db.orders.find_one({"fiscalId": customer["fiscalId"], "simType": "physical",
                                      "shippingCharged": {"$ne": True}})
    if not order:
        return 0.0
    settings = await get_app_settings()
    ba = customer.get("billingAddress", {}) or {}
    islands = _is_islands(ba.get("postalCode", ""))
    return round(float(settings.get("shippingFeeIslands", 10) if islands
                       else settings.get("shippingFeePeninsula", 8)), 2)


async def _create_recurring_checkout(customer, product, method, origin_url, meta, shipping_now=0.0, **_legacy):
    """Guarda la tarjeta del cliente SIN cobrar la cuota mensual hoy.
    - Si hay envío de SIM física pendiente (`shipping_now` > 0) → Checkout `mode=payment`
      que cobra el envío en el momento Y guarda la tarjeta (setup_future_usage=off_session).
    - eSIM / sin envío → Checkout `mode=setup` (0 € hoy, solo guarda la tarjeta).
    La cuota mensual se cobra VENCIDA el día de facturación (job `monthly_billing_job`)."""
    cid = await _ensure_stripe_customer(customer)
    monthly = round(float(product.get("price") or 0), 2)
    shipping_now = round(float(shipping_now or 0), 2)
    pm_types = ["sepa_debit"] if method == "sepa" else ["card"]
    meta = {**meta, "monthly": f"{monthly:.2f}",
            "productName": product.get("productName", "Cuota mensual"),
            "shippingNow": f"{shipping_now:.2f}", "method": method}
    common = dict(
        customer=cid,
        payment_method_types=pm_types,
        success_url=f"{origin_url}/payment/success?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{origin_url}/payment/cancel",
        metadata=meta,
    )
    if shipping_now > 0:
        session = stripe.checkout.Session.create(
            mode="payment",
            line_items=[{"price_data": {"currency": "eur",
                                        "product_data": {"name": "Envío de SIM"},
                                        "unit_amount": int(round(shipping_now * 100))},
                         "quantity": 1}],
            payment_intent_data={"setup_future_usage": "off_session",
                                 "description": "Envío de SIM", "metadata": meta},
            **common,
        )
    else:
        session = stripe.checkout.Session.create(mode="setup", **common)
    await db.payment_transactions.insert_one({
        "session_id": session.id, "fiscalId": customer["fiscalId"],
        "kind": "card_setup", "method": method, "amount": shipping_now, "monthly": monthly,
        "currency": "eur", "status": "initiated", "payment_status": "pending",
        "meta": meta, "created_at": now_iso(), "updated_at": now_iso()})
    return session


@api.post("/public/applications/{token}/checkout")
async def public_recurring_checkout(token: str, body: RecurringCheckoutBody):
    a = await db.applications.find_one({"token": token})
    if not a:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada")
    customer = await db.customers.find_one({"fiscalId": a["fiscalId"]})
    if not customer:
        raise HTTPException(status_code=400, detail="Firma el contrato antes de pagar")
    product = await _get_tariff(a["productId"])
    meta = {"fiscalId": a["fiscalId"], "applicationToken": token,
            "contractCode": a.get("contractCode", ""), "purpose": "onboarding"}
    # Envío de SIM física → se cobra en el momento; eSIM/enviar → 0 € hoy
    shipping_now = 0.0
    if (a.get("simType") or "esim") == "physical":
        settings = await get_app_settings()
        ba = customer.get("billingAddress", {}) or {}
        islands = _is_islands(ba.get("postalCode", ""))
        shipping_now = round(float(settings.get("shippingFeeIslands", 10) if islands
                                   else settings.get("shippingFeePeninsula", 8)), 2)
    session = await _create_recurring_checkout(customer, product, body.method or a.get("paymentMethod", "sepa"),
                                               body.origin_url, meta, shipping_now=shipping_now)
    return {"checkout_url": session.url, "session_id": session.id}


@api.post("/subscriptions/{subscriptionId}/billing-checkout")
async def admin_recurring_checkout(subscriptionId: str, body: RecurringCheckoutBody, request: Request):
    await require_admin(request)
    sub = await db.subscriptions.find_one({"subscriptionId": subscriptionId})
    if not sub:
        raise HTTPException(status_code=404, detail="Suscripción no encontrada")
    customer = await db.customers.find_one({"fiscalId": sub["fiscalId"]})
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    prod = sub["products"][0]
    product = {"productName": prod["productName"], "price": prod["price"]}
    meta = {"fiscalId": sub["fiscalId"], "subscriptionId": subscriptionId, "purpose": "admin_billing"}
    shipping_now = await _pending_shipping_fee(customer)
    session = await _create_recurring_checkout(customer, product, body.method, body.origin_url, meta,
                                               shipping_now=shipping_now)
    return {"checkout_url": session.url, "session_id": session.id}


@api.post("/customers/{fiscalId}/send-card-link")
async def send_card_link(fiscalId: str, body: SendCardLinkBody, request: Request):
    """Genera un enlace seguro de Stripe para que el CLIENTE introduzca su tarjeta.
    La tarjeta queda anclada a una suscripción mensual (cobro el día de facturación configurado)."""
    await require_perm(request, "billing.manage")
    customer = await db.customers.find_one({"fiscalId": fiscalId})
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    try:
        return await _send_card_link(customer, body.origin_url, send_email=body.sendEmail,
                                     amount=body.amount, product_name=body.productName)
    except HTTPException:
        raise
    except stripe.error.StripeError as e:  # noqa
        msg = getattr(e, "user_message", None) or str(e)
        await log_event("stripe", "error", f"send-card-link Stripe error · {fiscalId}: {msg[:150]}", {"fiscalId": fiscalId})
        raise HTTPException(status_code=400, detail=f"Stripe: {msg}")
    except Exception as e:  # noqa
        await log_event("stripe", "error", f"send-card-link error · {fiscalId}: {str(e)[:150]}", {"fiscalId": fiscalId})
        raise HTTPException(status_code=400, detail=f"No se pudo generar el enlace: {str(e)[:150]}")


def _has_card_on_file(customer):
    """True si el cliente ya tiene tarjeta domiciliada (no hace falta recordarle)."""
    rec = customer.get("recurring") or {}
    return (rec.get("method") == "card" and bool(rec.get("stripeSubscriptionId") or rec.get("savedPm"))) \
        or customer.get("paymentMethod") == "CARD"


async def _resolve_monthly(fiscalId):
    """Importe mensual y nombre de tarifa a domiciliar. Usa SIEMPRE el PVP de venta CON IVA
    del catálogo (tarifa), no el precio base/cesión guardado en la línea."""
    active_lines = await db.lines.find({"fiscalId": fiscalId, "status": "ACTIVE"}).to_list(100)
    monthly = 0.0
    for l in active_lines:
        pvp = await _contract_price(l.get("productId"), l.get("price") or 0)
        monthly += float(pvp or 0)
    monthly = round(monthly, 2)
    prod_name = active_lines[0].get("productName") if active_lines else "Cuota mensual"
    sub = await db.subscriptions.find_one({"fiscalId": fiscalId}, sort=[("created", -1)])
    if monthly <= 0:
        any_line = await db.lines.find_one({"fiscalId": fiscalId, "price": {"$gt": 0}}, sort=[("created", -1)])
        if any_line:
            monthly = round(float(await _contract_price(any_line.get("productId"), any_line.get("price") or 0)), 2)
            prod_name = any_line.get("productName") or prod_name
    if monthly <= 0 and sub and sub.get("products"):
        p0 = sub["products"][0]
        monthly = round(float(p0.get("price") or p0.get("finalBrandPrice") or p0.get("finalPrice")
                              or p0.get("productBrandPrice") or 0), 2)
        prod_name = p0.get("productName") or prod_name
    return monthly, prod_name, sub


async def _send_card_link(customer, origin_url, send_email=True, is_reminder=False, amount=None, product_name=None):
    """Crea el enlace de tarjeta, lo envía por email y registra el seguimiento (para recordatorios)."""
    fiscalId = customer["fiscalId"]
    await _stripe_apply()
    monthly, prod_name, sub = await _resolve_monthly(fiscalId)
    # Overrides manuales del admin (importe / nombre a cobrar)
    if amount is not None and float(amount) > 0:
        monthly = round(float(amount), 2)
    if product_name:
        prod_name = product_name
    if monthly <= 0:
        raise HTTPException(status_code=400,
            detail="El cliente no tiene una tarifa con importe para domiciliar. Indica el importe o asigna una línea/suscripción primero.")
    meta = {"fiscalId": fiscalId, "purpose": "card_setup"}
    if sub:
        meta["subscriptionId"] = sub["subscriptionId"]
    product = {"productName": prod_name, "price": monthly}
    shipping_now = await _pending_shipping_fee(customer)
    session = await _create_recurring_checkout(customer, product, "card", origin_url, meta,
                                               shipping_now=shipping_now)
    settings = await get_app_settings()
    billing_day = int(settings.get("billingDay", 5) or 5)
    emailed = False
    if send_email and customer.get("email"):
        name = (customer.get("name") or "").title()
        recordatorio = ("<b>Recordatorio:</b> aún no hemos recibido los datos de tu tarjeta.<br><br>" if is_reminder else "")
        envio_txt = (f"Hoy solo se cobrarán <b>{shipping_now:.2f} €</b> por el envío de tu SIM; "
                     if shipping_now > 0 else "Hoy <b>no se te cobrará nada</b>; solo guardamos tu tarjeta de forma segura. ")
        html = emailer.base_template(
            "Añade tu tarjeta de pago",
            f"Hola {name},<br><br>{recordatorio}Para activar el pago con tarjeta de tu servicio "
            f"<b>{product['productName']}</b> ({float(product['price']):.2f} €/mes), añade tu tarjeta "
            "de forma segura en el siguiente enlace. El pago se procesa directamente por Stripe; "
            "nosotros no almacenamos los datos de tu tarjeta.<br><br>"
            f"{envio_txt}<br><br>"
            f'<a href="{session.url}" style="display:inline-block;background:#0033ff;color:#fff;'
            'padding:12px 22px;border-radius:9999px;text-decoration:none;font-weight:600">Añadir mi tarjeta</a>'
            f"<br><br>La cuota mensual se cobrará el día <b>{billing_day}</b> de cada mes (el primer cobro será "
            "la parte proporcional de los días ya disfrutados). Si tienes cualquier duda, responde a este correo.")
        emailed = await _send_mail_safe("email", customer["email"], "Añade tu tarjeta de pago · GoRoky", html)
    # seguimiento para el recordatorio automático
    reminders = (customer.get("cardLink") or {}).get("remindersSent", 0)
    await db.customers.update_one({"fiscalId": fiscalId}, {"$set": {"cardLink": {
        "sentAt": now_iso(), "lastSessionId": session.id, "emailed": emailed,
        "remindersSent": reminders + (1 if is_reminder else 0), "monthly": monthly}}})
    await log_event("stripe", "info",
                    f"Enlace de tarjeta {'(recordatorio) ' if is_reminder else ''}generado · {fiscalId}",
                    {"fiscalId": fiscalId})
    return {"checkout_url": session.url, "session_id": session.id, "emailed": emailed,
            "email": customer.get("email")}


async def _send_sepa_link(customer, origin_url, send_email=True, is_reminder=False, amount=None, product_name=None):
    """Crea el enlace de Stripe para domiciliación SEPA (el cliente solo introduce su IBAN)
    y lo envía por email. Reutiliza el mismo flujo que la tarjeta pero con método 'sepa'."""
    fiscalId = customer["fiscalId"]
    await _stripe_apply()
    monthly, prod_name, sub = await _resolve_monthly(fiscalId)
    if amount is not None and float(amount) > 0:
        monthly = round(float(amount), 2)
    if product_name:
        prod_name = product_name
    if monthly <= 0:
        raise HTTPException(status_code=400,
            detail="El cliente no tiene una tarifa con importe para domiciliar. Indica el importe o asigna una línea/suscripción primero.")
    meta = {"fiscalId": fiscalId, "purpose": "card_setup"}
    if sub:
        meta["subscriptionId"] = sub["subscriptionId"]
    product = {"productName": prod_name, "price": monthly}
    shipping_now = await _pending_shipping_fee(customer)
    session = await _create_recurring_checkout(customer, product, "sepa", origin_url, meta,
                                               shipping_now=shipping_now)
    settings = await get_app_settings()
    billing_day = int(settings.get("billingDay", 5) or 5)
    emailed = False
    if send_email and customer.get("email"):
        name = (customer.get("name") or "").title()
        recordatorio = ("<b>Recordatorio:</b> aún no hemos recibido tus datos bancarios.<br><br>" if is_reminder else "")
        html = emailer.base_template(
            "Domicilia tu pago (SEPA)",
            f"Hola {name},<br><br>{recordatorio}Para domiciliar el pago de tu servicio "
            f"<b>{product['productName']}</b> ({float(product['price']):.2f} €/mes), solo tienes que introducir "
            "el <b>número de cuenta (IBAN)</b> y autorizar el mandato SEPA en el siguiente enlace seguro. "
            "El proceso lo gestiona Stripe; nosotros no almacenamos tus datos bancarios.<br><br>"
            f'<a href="{session.url}" style="display:inline-block;background:#0033ff;color:#fff;'
            'padding:12px 22px;border-radius:9999px;text-decoration:none;font-weight:600">Domiciliar mi pago</a>'
            f"<br><br>La cuota mensual se cargará en tu cuenta el día <b>{billing_day}</b> de cada mes. "
            "Si tienes cualquier duda, responde a este correo.")
        emailed = await _send_mail_safe("email", customer["email"], "Domicilia tu pago (SEPA) · GoRoky", html)
    reminders = (customer.get("sepaLink") or {}).get("remindersSent", 0)
    await db.customers.update_one({"fiscalId": fiscalId}, {"$set": {"sepaLink": {
        "sentAt": now_iso(), "lastSessionId": session.id, "emailed": emailed,
        "remindersSent": reminders + (1 if is_reminder else 0), "monthly": monthly}}})
    await log_event("stripe", "info", f"Enlace SEPA generado · {fiscalId}", {"fiscalId": fiscalId})
    return {"checkout_url": session.url, "session_id": session.id, "emailed": emailed,
            "email": customer.get("email")}


@api.post("/customers/{fiscalId}/send-sepa-link")
async def send_sepa_link(fiscalId: str, body: SendCardLinkBody, request: Request):
    """Envía al cliente el enlace de Stripe para domiciliación SEPA (solo introduce su IBAN)."""
    await require_perm(request, "billing.manage")
    customer = await db.customers.find_one({"fiscalId": fiscalId})
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    try:
        return await _send_sepa_link(customer, body.origin_url, send_email=body.sendEmail,
                                     amount=body.amount, product_name=body.productName)
    except HTTPException:
        raise
    except stripe.error.StripeError as e:  # noqa
        msg = getattr(e, "user_message", None) or str(e)
        await log_event("stripe", "error", f"send-sepa-link Stripe error · {fiscalId}: {msg[:150]}", {"fiscalId": fiscalId})
        raise HTTPException(status_code=400, detail=f"Stripe: {msg}")
    except Exception as e:  # noqa
        await log_event("stripe", "error", f"send-sepa-link error · {fiscalId}: {str(e)[:150]}", {"fiscalId": fiscalId})
        raise HTTPException(status_code=400, detail=f"No se pudo generar el enlace: {str(e)[:150]}")


async def _get_saved_pm(customer):
    """Devuelve el payment_method de tarjeta guardado del cliente (para cobros off-session)."""
    cid = customer.get("stripeCustomerId")
    rec = customer.get("recurring") or {}
    if rec.get("savedPm") and cid:
        return cid, rec["savedPm"]
    if rec.get("stripeSubscriptionId"):
        try:
            ss = stripe.Subscription.retrieve(rec["stripeSubscriptionId"])
            pm = getattr(ss, "default_payment_method", None)
            if pm:
                return cid, pm
        except Exception as e:  # noqa
            logger.warning("get_saved_pm sub failed: %s", e)
    if cid:
        try:
            pms = stripe.PaymentMethod.list(customer=cid, type="card")
            if pms and pms.data:
                return cid, pms.data[0].id
        except Exception as e:  # noqa
            logger.warning("get_saved_pm list failed: %s", e)
    return cid, None


async def _create_service_invoice(customer, concept, amount, status):
    number = await _next_invoice_number()
    ba = customer.get("billingAddress", {}) or {}
    address = f"{ba.get('street', '')} {ba.get('streetNumber', '')}, {ba.get('postalCode', '')} {ba.get('cityName', '')} ({ba.get('provinceName', '')})".strip()
    subtotal = round(amount / 1.21, 2)
    tax = round(amount - subtotal, 2)
    now = datetime.now(timezone.utc)
    inv = {
        "invoiceNumber": number, "fiscalId": customer["fiscalId"],
        "customerName": f"{customer['name']} {customer.get('firstSurname', '')}".strip().upper(),
        "customerEmail": customer.get("email"), "customerAddress": address,
        "items": [{"description": concept, "detail": "Servicio adicional", "quantity": 1, "amount": amount}],
        "subtotal": subtotal, "tax": tax, "total": amount,
        "status": status, "date": now.isoformat(), "period": _period_label(now),
        "dueDate": (now + timedelta(days=15)).isoformat(),
        "paymentMethod": customer.get("paymentMethod", "NO"), "consumption": [], "kind": "service",
    }
    res = await db.invoices.insert_one(inv)
    inv["_id"] = res.inserted_id
    await _email_invoice(inv)
    return inv


@api.post("/customers/{fiscalId}/charge")
async def charge_service(fiscalId: str, body: ServiceChargeBody, request: Request):
    """Cobra un servicio adicional. Con tarjeta guardada: cobro inmediato off-session.
    Con SEPA / sin tarjeta: genera un enlace de pago (Checkout) para el cliente."""
    await require_perm(request, "billing.manage")
    customer = await db.customers.find_one({"fiscalId": fiscalId})
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    if body.amount <= 0:
        raise HTTPException(status_code=400, detail="El importe debe ser mayor que 0")
    await _manual_charge_guard(fiscalId, body.amount)
    await _stripe_apply()
    method = body.method or (customer.get("recurring") or {}).get("method") or "card"

    # 1) Tarjeta guardada → cobro inmediato off-session
    if method == "card":
        cid, pm = await _get_saved_pm(customer)
        if cid and pm:
            try:
                pi = stripe.PaymentIntent.create(
                    amount=int(round(body.amount * 100)), currency="eur", customer=cid,
                    payment_method=pm, off_session=True, confirm=True,
                    description=f"Servicio adicional · {body.concept}",
                    metadata={"fiscalId": fiscalId, "concept": body.concept, "kind": "service"})
                if pi.status == "succeeded":
                    inv = await _create_service_invoice(customer, body.concept, body.amount, "paid")
                    await log_event("stripe", "success",
                                    f"Cobro de servicio adicional · {body.concept} · {body.amount:.2f} € · {fiscalId}",
                                    {"fiscalId": fiscalId})
                    return {"status": "paid", "invoiceId": str(inv["_id"]), "invoiceNumber": inv["invoiceNumber"]}
                raise HTTPException(status_code=402, detail=f"El pago quedó en estado {pi.status}")
            except stripe.error.CardError as e:  # noqa
                await log_event("stripe", "error", f"Tarjeta rechazada en cobro adicional · {fiscalId}: {str(e)[:100]}")
                raise HTTPException(status_code=402, detail=f"Tarjeta rechazada: {e.user_message or str(e)}")
            except HTTPException:
                raise
            except Exception as e:  # noqa
                await log_event("stripe", "error", f"Error en cobro adicional · {fiscalId}: {str(e)[:120]}")
                raise HTTPException(status_code=400, detail=f"No se pudo cobrar: {str(e)[:120]}")

    # 2) SEPA o sin tarjeta guardada → enlace de pago (Checkout mode=payment)
    inv = await _create_service_invoice(customer, body.concept, body.amount, "pending")
    origin = body.origin_url or os.environ.get("FRONTEND_URL", "")
    cid = await _ensure_stripe_customer(customer)
    pm_types = ["sepa_debit"] if method == "sepa" else ["card"]
    session = stripe.checkout.Session.create(
        mode="payment", customer=cid, payment_method_types=pm_types,
        line_items=[{"price_data": {"currency": "eur", "unit_amount": int(round(body.amount * 100)),
                                    "product_data": {"name": body.concept}}, "quantity": 1}],
        success_url=f"{origin}/payment/success?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{origin}/payment/cancel",
        metadata={"invoice_id": str(inv["_id"]), "invoice_number": inv["invoiceNumber"],
                  "fiscalId": fiscalId, "kind": "service"})
    await db.payment_transactions.insert_one({
        "session_id": session.id, "invoice_id": str(inv["_id"]), "invoice_number": inv["invoiceNumber"],
        "fiscalId": fiscalId, "amount": body.amount, "currency": "eur", "kind": "service",
        "status": "initiated", "payment_status": "pending", "created_at": now_iso(), "updated_at": now_iso()})
    # avisar al cliente con el enlace de pago
    await _send_mail_safe("email", customer.get("email"), f"Pago pendiente · {body.concept} · GoRoky",
        emailer.base_template("Tienes un pago pendiente",
            f"Hola {customer.get('name','')},<br><br>Se ha emitido una factura de <b>{body.amount:.2f} €</b> "
            f"por <b>{body.concept}</b>. Puedes pagarla de forma segura aquí:<br><br>"
            f"<a href='{session.url}' style='background:#0033ff;color:#fff;padding:10px 18px;border-radius:20px;text-decoration:none'>Pagar ahora</a>"))
    return {"status": "pending", "invoiceId": str(inv["_id"]), "invoiceNumber": inv["invoiceNumber"],
            "checkout_url": session.url}


async def _get_saved_pm_typed(customer, method):
    """Devuelve (customer_id, payment_method) del método GUARDADO del tipo pedido
    ('card' o 'sepa'), para ejecutar cobros off-session inmediatos."""
    cid = customer.get("stripeCustomerId")
    if not cid:
        return None, None
    want_sepa = (method == "sepa")
    ptype = "sepa_debit" if want_sepa else "card"
    rec = customer.get("recurring") or {}
    if rec.get("savedPm") and ((rec.get("method") == "sepa") == want_sepa):
        return cid, rec["savedPm"]
    try:
        pms = stripe.PaymentMethod.list(customer=cid, type=ptype)
        if pms and pms.data:
            return cid, pms.data[0].id
    except Exception as e:  # noqa
        logger.warning("get_saved_pm_typed failed: %s", e)
    return cid, None


@api.get("/customers/{fiscalId}/charge-suggestion")
async def charge_suggestion(fiscalId: str, request: Request):
    """Importe mensual sugerido + concepto + qué métodos tiene guardados el cliente."""
    await require_perm(request, "billing.manage")
    customer = await db.customers.find_one({"fiscalId": fiscalId})
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    await _stripe_apply()
    monthly, prod_name, _ = await _resolve_monthly(fiscalId)
    _, card_pm = await _get_saved_pm_typed(customer, "card")
    _, sepa_pm = await _get_saved_pm_typed(customer, "sepa")
    return {"amount": monthly, "concept": prod_name or "Cuota mensual",
            "cardOnFile": bool(card_pm), "sepaOnFile": bool(sepa_pm)}


@api.post("/customers/{fiscalId}/charge-now")
async def charge_now(fiscalId: str, body: ChargeNowBody, request: Request):
    """Cobra AL INSTANTE el importe indicado con el método ya guardado del cliente.
    Tarjeta → cobro inmediato (factura pagada). SEPA → adeudo con el mandato guardado
    (liquida en unos días; la factura queda 'en proceso' hasta que Stripe confirme)."""
    await require_perm(request, "billing.manage")
    customer = await db.customers.find_one({"fiscalId": fiscalId})
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    if body.amount <= 0:
        raise HTTPException(status_code=400, detail="El importe debe ser mayor que 0")
    method = "sepa" if body.method == "sepa" else "card"
    await _manual_charge_guard(fiscalId, body.amount)
    await _stripe_apply()
    _, prod_name, _ = await _resolve_monthly(fiscalId)
    concept = (body.concept or "").strip() or prod_name or "Cuota mensual"
    cid, pm = await _get_saved_pm_typed(customer, method)
    if not (cid and pm):
        if method == "sepa":
            raise HTTPException(status_code=400,
                detail="El cliente no tiene un mandato SEPA (IBAN) guardado. Usa \"Enviar SEPA\" para que lo domicilie primero.")
        raise HTTPException(status_code=400,
            detail="El cliente no tiene una tarjeta guardada. Usa \"Enviar enlace tarjeta\" para que la añada primero.")
    pm_types = ["sepa_debit"] if method == "sepa" else ["card"]
    try:
        pi = stripe.PaymentIntent.create(
            amount=int(round(body.amount * 100)), currency="eur", customer=cid,
            payment_method=pm, off_session=True, confirm=True, payment_method_types=pm_types,
            description=f"Cobro · {concept}",
            metadata={"fiscalId": fiscalId, "concept": concept, "kind": "charge_now"})
    except stripe.error.CardError as e:  # noqa
        await log_event("stripe", "error", f"Tarjeta rechazada en cobro ahora · {fiscalId}: {str(e)[:100]}")
        raise HTTPException(status_code=402, detail=f"Tarjeta rechazada: {e.user_message or str(e)}")
    except stripe.error.StripeError as e:  # noqa
        msg = getattr(e, "user_message", None) or str(e)
        await log_event("stripe", "error", f"Error en cobro ahora · {fiscalId}: {msg[:120]}")
        raise HTTPException(status_code=400, detail=f"No se pudo cobrar: {msg[:120]}")

    if pi.status == "succeeded":
        inv = await _create_service_invoice(customer, concept, body.amount, "paid")
        await db.invoices.update_one({"_id": inv["_id"]},
            {"$set": {"chargeStatus": "paid", "stripePaymentIntentId": pi.id}})
        await log_event("stripe", "success",
                        f"Cobro inmediato ({method}) · {concept} · {body.amount:.2f} € · {fiscalId}",
                        {"fiscalId": fiscalId})
        return {"status": "paid", "invoiceId": str(inv["_id"]), "invoiceNumber": inv["invoiceNumber"]}
    if pi.status in ("processing", "requires_action"):
        inv = await _create_service_invoice(customer, concept, body.amount, "pending")
        await db.invoices.update_one({"_id": inv["_id"]},
            {"$set": {"chargeStatus": "processing", "stripePaymentIntentId": pi.id}})
        await log_event("stripe", "info",
                        f"Adeudo SEPA iniciado ({concept}) · {body.amount:.2f} € · {fiscalId} · liquida en días",
                        {"fiscalId": fiscalId})
        return {"status": "processing", "invoiceId": str(inv["_id"]), "invoiceNumber": inv["invoiceNumber"]}
    raise HTTPException(status_code=402, detail=f"El pago quedó en estado {pi.status}")


@api.post("/customers/{fiscalId}/charge-pending")
async def charge_pending(fiscalId: str, body: ChargePendingBody, request: Request):
    """Cobra las FACTURAS PENDIENTES YA EXISTENTES del cliente con su método guardado (NO crea
    facturas nuevas). Tarjeta → cobro inmediato; SEPA → adeudo que liquida en unos días ('en proceso')."""
    await require_perm(request, "billing.manage")
    customer = await db.customers.find_one({"fiscalId": fiscalId})
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    await _stripe_apply()
    if body.method in ("sepa", "card"):
        method = body.method
    else:
        method = "sepa" if (customer.get("recurring") or {}).get("method") == "sepa" else "card"
    cid, pm = await _get_saved_pm_typed(customer, method)
    if not (cid and pm):
        if method == "sepa":
            raise HTTPException(status_code=400,
                detail="El cliente no tiene un mandato SEPA (IBAN) guardado. Usa \"Enviar SEPA\" para que lo domicilie primero.")
        raise HTTPException(status_code=400,
            detail="El cliente no tiene una tarjeta guardada. Usa \"Enviar enlace tarjeta\" para que la añada primero.")
    pm_types = ["sepa_debit"] if method == "sepa" else ["card"]
    invs = await db.invoices.find({"fiscalId": fiscalId, "status": {"$ne": "paid"}}).to_list(1000)
    result = {"total": len(invs), "charged": 0, "processing": 0, "failed": 0, "skipped": 0}
    for inv in invs:
        total = float(inv.get("total", 0) or 0)
        if total <= 0 or inv.get("chargeStatus") in CHARGE_LOCKED:
            result["skipped"] += 1
            continue
        attempts = int(inv.get("chargeAttempts", 0)) + 1
        try:
            st = await _charge_invoice_once(inv, cid, pm, pm_types,
                f"Cobro pendiente · {inv.get('period', '')} · {inv['invoiceNumber']}",
                {"fiscalId": fiscalId, "kind": "charge_pending"}, {"chargeAttempts": attempts})
            result[{"paid": "charged", "processing": "processing", "locked": "skipped"}.get(st, "failed")] += 1
        except Exception:  # noqa
            result["failed"] += 1
    await log_event("billing", "info",
                    f"Cobro de pendientes ({method}) · {fiscalId}: {result['charged']} cobradas · "
                    f"{result['processing']} en proceso · {result['failed']} fallidas", {"fiscalId": fiscalId})
    return {"ok": True, "method": method, **result}


async def _on_card_saved(obj):
    """Al completar el Checkout de 'guardar tarjeta' (setup o payment con envío):
    guarda el método de pago para cobros off-session, marca la tarjeta como domiciliada y,
    si hubo envío de SIM, lo registra como factura pagada. La cuota mensual la cobra el job del día 5."""
    from bson import ObjectId  # noqa
    meta = obj.get("metadata", {}) or {}
    fiscalId = meta.get("fiscalId")
    method = "sepa" if "sepa_debit" in (obj.get("payment_method_types") or []) else "card"
    cid = obj.get("customer")
    pm_id, last4 = None, None
    try:
        if obj.get("setup_intent"):
            si = stripe.SetupIntent.retrieve(obj["setup_intent"])
            pm_id = si.payment_method
        elif obj.get("payment_intent"):
            pi = stripe.PaymentIntent.retrieve(obj["payment_intent"])
            pm_id = pi.payment_method
        if pm_id:
            pm = stripe.PaymentMethod.retrieve(pm_id)
            if getattr(pm, "card", None):
                last4 = pm.card.last4
            elif getattr(pm, "sepa_debit", None):
                last4 = pm.sepa_debit.last4
            if cid:  # fijar como método por defecto para cobros off-session
                stripe.Customer.modify(cid, invoice_settings={"default_payment_method": pm_id})
    except Exception as e:  # noqa
        logger.warning("card_saved retrieve failed: %s", e)
    await db.payment_transactions.update_one(
        {"session_id": obj["id"]},
        {"$set": {"status": "completed", "payment_status": "paid", "updated_at": now_iso()}})
    if fiscalId:
        await db.customers.update_one({"fiscalId": fiscalId}, {"$set": {
            "paymentMethod": "SEPA CORE" if method == "sepa" else "CARD",
            "recurring": {"method": method, "last4": last4, "savedPm": pm_id},
            "cardLink.done": True, "cardLink.doneAt": now_iso()}})
    # envío de SIM cobrado en el momento → factura de servicio pagada + marcar orden
    shipping_now = round(float(meta.get("shippingNow") or 0), 2)
    if shipping_now > 0 and fiscalId:
        cust = await db.customers.find_one({"fiscalId": fiscalId})
        if cust:
            await _create_service_invoice(cust, "Envío de SIM", shipping_now, "paid")
            await db.orders.update_many(
                {"fiscalId": fiscalId, "simType": "physical", "shippingCharged": {"$ne": True}},
                {"$set": {"shippingCharged": True}})
    token = meta.get("applicationToken")
    if token:
        await db.applications.update_one({"token": token}, {"$set": {"paymentStatus": "paid"}})
    label = "tarjeta" if method == "card" else "domiciliación SEPA"
    await log_event("stripe", "success",
                    f"Método de pago guardado ({label}) · {fiscalId}"
                    + (f" · envío {shipping_now:.2f} € cobrado" if shipping_now > 0 else " · 0 € hoy"),
                    {"fiscalId": fiscalId})
    # auto-aprobación (crea la orden real en Likes) si procede
    settings = await get_app_settings()
    if settings.get("autoApprove") and token:
        a = await db.applications.find_one({"token": token})
        if a and a.get("contractCode"):
            try:
                result, order = await _provision_via_likes(a)
                await db.applications.update_one({"token": token},
                    {"$set": {"reviewStatus": "APPROVED", "approvedAt": now_iso(),
                              "autoApproved": True, "likesOrderId": result.get("likesOrderId")}})
                await log_event("order", "info", f"Solicitud auto-aprobada y creada en Likes · {fiscalId}")
            except HTTPException as e:
                await log_event("order", "warning",
                                f"Auto-aprobación no completada ({fiscalId}): {getattr(e, 'detail', e)}")


async def _on_subscription_checkout(obj):
    """Se ejecuta al completar el Checkout de suscripción: guarda datos de cobro recurrente."""
    from bson import ObjectId
    meta = obj.get("metadata", {}) or {}
    fiscalId = meta.get("fiscalId")
    stripe_sub_id = obj.get("subscription")
    method = "sepa" if "sepa_debit" in (obj.get("payment_method_types") or []) else "card"
    await db.payment_transactions.update_one(
        {"session_id": obj["id"]},
        {"$set": {"status": "completed", "payment_status": "paid",
                  "stripe_subscription_id": stripe_sub_id, "updated_at": now_iso()}})
    # obtener método de pago / próxima fecha de cobro
    next_charge = None
    last4 = None
    try:
        ss = stripe.Subscription.retrieve(stripe_sub_id)
        if getattr(ss, "current_period_end", None):
            next_charge = datetime.fromtimestamp(ss.current_period_end, tz=timezone.utc).isoformat()
        elif getattr(ss, "trial_end", None):
            next_charge = datetime.fromtimestamp(ss.trial_end, tz=timezone.utc).isoformat()
        pm_id = getattr(ss, "default_payment_method", None)
        if pm_id:
            pm = stripe.PaymentMethod.retrieve(pm_id)
            if method == "sepa" and getattr(pm, "sepa_debit", None):
                last4 = pm.sepa_debit.last4
            elif getattr(pm, "card", None):
                last4 = pm.card.last4
    except Exception as e:  # noqa
        logger.warning("subscription retrieve failed: %s", e)
    if not next_charge:
        next_charge = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()

    billing = {"enabled": True, "stripeSubscriptionId": stripe_sub_id, "status": "active",
               "method": method, "last4": last4, "failedAttempts": 0,
               "nextChargeDate": next_charge, "remindersSent": [],
               "amount": (await db.payment_transactions.find_one({"session_id": obj["id"]}) or {}).get("amount")}
    # localizar suscripción
    sub = None
    if meta.get("subscriptionId"):
        sub = await db.subscriptions.find_one({"subscriptionId": meta["subscriptionId"]})
    if not sub and fiscalId:
        sub = await db.subscriptions.find_one({"fiscalId": fiscalId}, sort=[("created", -1)])
    if sub:
        billing["amount"] = sum(p.get("price", 0) for p in sub.get("products", [])) or billing["amount"]
        await db.subscriptions.update_one({"subscriptionId": sub["subscriptionId"]},
                                          {"$set": {"billing": billing}})
    if fiscalId:
        await db.customers.update_one({"fiscalId": fiscalId}, {"$set": {
            "paymentMethod": "SEPA CORE" if method == "sepa" else "CARD",
            "recurring": {"method": method, "last4": last4, "stripeSubscriptionId": stripe_sub_id}}})
    # marcar solicitud como pagada
    token = meta.get("applicationToken")
    if token:
        await db.applications.update_one({"token": token}, {"$set": {"paymentStatus": "paid"}})
    label = "tarjeta" if method == "card" else "domiciliación SEPA"
    await log_event("stripe", "success",
                    f"Cobro recurrente configurado ({label}) · {fiscalId} · próx. cobro {next_charge[:10]}",
                    {"fiscalId": fiscalId})
    # auto-aprobación (crea la orden real en Likes)
    settings = await get_app_settings()
    if settings.get("autoApprove") and token:
        a = await db.applications.find_one({"token": token})
        if a and a.get("contractCode"):
            try:
                result, order = await _provision_via_likes(a)
                await db.applications.update_one({"token": token},
                    {"$set": {"reviewStatus": "APPROVED", "approvedAt": now_iso(),
                              "autoApproved": True, "likesOrderId": result.get("likesOrderId")}})
                await log_event("order", "info", f"Solicitud auto-aprobada y creada en Likes · {fiscalId}")
            except HTTPException as e:
                await log_event("order", "warning",
                                f"Auto-aprobación no completada ({fiscalId}): {getattr(e, 'detail', e)}")


# ------------------------- dunning core (reminders / retries / suspension) -------------------------
async def _billing_success(sub):
    customer = await db.customers.find_one({"fiscalId": sub["fiscalId"]})
    amount = sub.get("billing", {}).get("amount") or sum(p.get("price", 0) for p in sub.get("products", []))
    product = {"productName": sub["products"][0]["productName"], "price": amount}
    inv = await _create_invoice(customer, product, status="paid", first=False) if customer else None
    next_charge = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    await db.subscriptions.update_one({"subscriptionId": sub["subscriptionId"]},
        {"$set": {"billing.failedAttempts": 0, "billing.status": "active",
                  "billing.nextChargeDate": next_charge, "billing.remindersSent": []}})
    # reactivar líneas suspendidas por impago
    await db.lines.update_many({"fiscalId": sub["fiscalId"], "suspendReason": "non_payment"},
                              {"$set": {"status": "ACTIVE"}, "$unset": {"suspendReason": ""}})
    name = f"{customer.get('name','')} {customer.get('firstSurname','')}".strip() if customer else sub["fiscalId"]
    await log_event("billing", "success", f"Cobro correcto · {name} · {amount:.2f} €",
                    {"fiscalId": sub["fiscalId"]})
    return {"ok": True}


async def _billing_failed(sub):
    settings = await get_app_settings()
    max_failed = int(settings.get("maxFailed") or BILLING_MAX_FAILED)
    attempts = (sub.get("billing", {}).get("failedAttempts", 0)) + 1
    amount = sub.get("billing", {}).get("amount") or sum(p.get("price", 0) for p in sub.get("products", []))
    customer = await db.customers.find_one({"fiscalId": sub["fiscalId"]})
    name = customer.get("name", "") if customer else sub["fiscalId"]
    await db.subscriptions.update_one({"subscriptionId": sub["subscriptionId"]},
        {"$set": {"billing.failedAttempts": attempts, "billing.status": "past_due"}})
    email = customer.get("email") if customer else None
    if attempts >= max_failed:
        await db.lines.update_many({"fiscalId": sub["fiscalId"], "status": {"$ne": "SUSPENDED"}},
                                  {"$set": {"status": "SUSPENDED", "suspendReason": "non_payment"}})
        await log_event("billing", "error",
                        f"⛔ Líneas SUSPENDIDAS por impago · {name} (intento {attempts}/{max_failed})",
                        {"fiscalId": sub["fiscalId"]})
        await _send_mail_safe("email", email, "Tu línea ha sido suspendida · GoRoky",
                              _mail_suspended(name, amount))
    elif attempts == max_failed - 1:
        await log_event("billing", "warning",
                        f"⚠️ Aviso de suspensión enviado · {name} (intento {attempts}/{max_failed})",
                        {"fiscalId": sub["fiscalId"]})
        await _send_mail_safe("email", email, "⚠️ Mañana tu línea será suspendida · GoRoky",
                              _mail_suspension_warning(name, amount))
    else:
        await log_event("billing", "warning",
                        f"Cobro fallido · {name} (intento {attempts}/{max_failed})",
                        {"fiscalId": sub["fiscalId"]})
        await _send_mail_safe("email", email, "No hemos podido cobrar tu cuota · GoRoky",
                              _mail_payment_failed(name, amount, attempts, max_failed))
    return {"ok": True, "attempts": attempts}


@api.post("/billing/simulate/{subscriptionId}")
async def simulate_charge(subscriptionId: str, body: SimulateBody, request: Request):
    """Simula un cobro (para probar reintentos/suspensión/emails sin esperar a SEPA)."""
    await require_admin(request)
    sub = await db.subscriptions.find_one({"subscriptionId": subscriptionId})
    if not sub:
        raise HTTPException(status_code=404, detail="Suscripción no encontrada")
    if not sub.get("billing", {}).get("enabled"):
        raise HTTPException(status_code=400, detail="Esta suscripción no tiene cobro recurrente activo")
    if body.outcome == "success":
        return await _billing_success(sub)
    return await _billing_failed(sub)


@api.get("/billing/subscriptions")
async def billing_subscriptions(request: Request):
    await require_admin(request)
    subs = await db.subscriptions.find({"billing.enabled": True}).to_list(1000)
    out = []
    for s in subs:
        cust = await db.customers.find_one({"fiscalId": s["fiscalId"]})
        b = s.get("billing", {})
        out.append({"subscriptionId": s["subscriptionId"], "fiscalId": s["fiscalId"],
                    "customerName": f"{cust.get('name','')} {cust.get('firstSurname','')}".strip() if cust else s["fiscalId"],
                    "productName": s["products"][0]["productName"] if s.get("products") else "",
                    "method": b.get("method"), "last4": b.get("last4"), "amount": b.get("amount"),
                    "status": b.get("status"), "failedAttempts": b.get("failedAttempts", 0),
                    "nextChargeDate": b.get("nextChargeDate")})
    return out


@api.get("/billing/payment-status")
async def billing_payment_status(request: Request):
    """Semáforo de cobro por cliente: tarjeta activa / SEPA domiciliado / enlace pendiente / sin método."""
    await require_admin(request)
    # fiscalIds con facturas pendientes cuyo cobro falló
    failed = await db.invoices.distinct("fiscalId", {"status": "pending", "chargeStatus": {"$in": ["failed", "gaveup"]}})
    failed_set = set(failed)
    # fiscalIds con al menos una línea activa (relevantes para cobro)
    active_fids = set(await db.lines.distinct("fiscalId", {"status": "ACTIVE"}))
    customers = await db.customers.find().to_list(20000)
    out = []
    for c in customers:
        rec = c.get("recurring") or {}
        cl = c.get("cardLink") or {}
        if _has_card_on_file(c):
            status, label = "card", "Tarjeta activa"
        elif c.get("paymentMethod") == "SEPA CORE" or c.get("iban"):
            status, label = "sepa", "SEPA domiciliado"
        elif cl.get("sentAt"):
            status, label = "pending", "Enlace enviado (sin completar)"
        else:
            status, label = "none", "Sin método de pago"
        out.append({
            "fiscalId": c["fiscalId"],
            "customerName": f"{c.get('name','')} {c.get('firstSurname','')}".strip(),
            "email": c.get("email"),
            "status": status, "label": label,
            "method": rec.get("method") or (c.get("paymentMethod") if c.get("paymentMethod") not in (None, "NO") else None),
            "last4": rec.get("last4"),
            "iban": c.get("iban"),
            "hasActiveLine": c["fiscalId"] in active_fids,
            "hasFailed": c["fiscalId"] in failed_set,
        })
    order = {"none": 0, "pending": 1, "sepa": 2, "card": 3}
    out.sort(key=lambda x: (not x["hasFailed"], order.get(x["status"], 9), not x["hasActiveLine"]))
    counts = {"card": 0, "sepa": 0, "pending": 0, "none": 0}
    for o in out:
        counts[o["status"]] += 1
    return {"customers": out, "counts": counts, "failed": len(failed_set)}



# ------------------------- SIM shipments -------------------------
@api.get("/shipments")
async def list_shipments(request: Request):
    await require_admin(request)
    ships = await db.shipments.find().sort("created", -1).to_list(500)
    return [clean(s) for s in ships]


@api.put("/shipments/{shipment_id}")
async def update_shipment(shipment_id: str, body: ShipmentUpdate, request: Request):
    await require_admin(request)
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    r = await db.shipments.update_one({"shipmentId": shipment_id}, {"$set": updates})
    if r.matched_count == 0:
        raise HTTPException(status_code=404, detail="Envío no encontrado")
    ship = await db.shipments.find_one({"shipmentId": shipment_id})
    # reflejar en la línea para que el cliente lo vea en su área
    if ship.get("lineNumber"):
        line_set = {k: ship.get(k) for k in ("carrier", "tracking") if ship.get(k) is not None}
        if body.status:
            line_set["shippingStatus"] = body.status
        if line_set:
            await db.lines.update_one({"lineNumber": ship["lineNumber"]}, {"$set": line_set})
    if body.status == "SHIPPED":
        cust = await db.customers.find_one({"fiscalId": ship["fiscalId"]})
        await _send_mail_safe("email", cust.get("email") if cust else None,
            "Tu SIM está en camino · GoRoky",
            emailer.base_template("Tu SIM ya ha sido enviada",
                f"Hola {ship.get('customerName','')},<br><br>Tu tarjeta SIM para la línea "
                f"<b>{ship.get('lineNumber')}</b> ya ha sido enviada.<br><br>"
                + (f"Transportista: <b>{ship.get('carrier','')}</b><br>Seguimiento: <b>{ship.get('tracking','')}</b><br>" if ship.get('tracking') else "")
                + "<br>La recibirás en breve."))
        await log_event("order", "info", f"SIM enviada · línea {ship.get('lineNumber')}")
    return clean(ship)


# ------------------------- scheduler jobs -------------------------
_likes_last_live = None


async def likes_health_job():
    global _likes_last_live
    await asyncio.to_thread(likes_client.get_token)
    live = likes_client.CONNECTION_STATE["live"]
    if live == _likes_last_live:
        return
    _likes_last_live = live
    if live:
        await log_event("likes", "success", "Conexión con Likes Telecom restablecida (datos reales)")
    else:
        # evitar duplicados: no repetir si ya hay un error de Likes en los últimos 60 min
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=60)).isoformat()
        recent = await db.system_events.find_one(
            {"source": "likes", "level": "error", "created_at": {"$gte": cutoff}})
        if not recent:
            await log_event("likes", "error",
                f"Sin conexión con Likes Telecom: {likes_client.CONNECTION_STATE['last_error']}",
                {"hint": "Autoriza la IP de salida en Likes Telecom"})


async def likes_reconcile_job():
    """Sincronización con Likes: UNA vez al día (03:00 UTC). El resto, manual desde el CRM."""
    if not await _job_once("likes_reconcile", datetime.now(timezone.utc).strftime("%Y-%m-%d")):
        return
    if not await asyncio.to_thread(likes_client.get_token):
        return
    try:
        res = await likes_reconcile.reconcile_all(db)
        if res.get("reconciled"):
            await log_event("likes", "success", f"Reconciliación Likes: {res.get('totals')}")
    except Exception as e:  # noqa
        logger.warning("likes_reconcile_job failed: %s", e)



async def billing_daily_job():
    settings = await get_app_settings()
    await _stripe_apply()
    reminder_days = settings.get("reminderDays") or BILLING_REMINDER_DAYS
    today = datetime.now(timezone.utc).date()
    subs = await db.subscriptions.find({"billing.enabled": True}).to_list(2000)
    for sub in subs:
        b = sub.get("billing", {})
        ncd = b.get("nextChargeDate")
        if not ncd:
            continue
        try:
            due = datetime.fromisoformat(ncd).date()
        except Exception:
            continue
        days = (due - today).days
        sent = b.get("remindersSent", [])
        if days in reminder_days and days not in sent:
            customer = await db.customers.find_one({"fiscalId": sub["fiscalId"]})
            amount = b.get("amount") or sum(p.get("price", 0) for p in sub.get("products", []))
            if customer:
                await _send_mail_safe("email", customer.get("email"),
                    f"Recordatorio de pago · GoRoky",
                    _mail_payment_reminder(customer.get("name", ""), amount, days,
                                           _period_label(datetime.now(timezone.utc))))
                if customer.get("contactPhone"):
                    cuando = "hoy" if days == 0 else ("mañana" if days == 1 else f"en {days} días")
                    await send_whatsapp(customer["contactPhone"],
                        f"Hola {customer.get('name', '')} 👋, te recordamos que el cargo de tu cuota GoRoky "
                        f"de {float(amount or 0):.2f} € se realizará {cuando}. "
                        f"Asegúrate de tener saldo/fondos disponibles. ¡Gracias!",
                        config=await _get_whatsapp_cfg())
            await db.subscriptions.update_one({"subscriptionId": sub["subscriptionId"]},
                {"$push": {"billing.remindersSent": days}})
            await log_event("billing", "info",
                f"Recordatorio de pago ({days} días) enviado · {sub['fiscalId']}")

    # alertas de consumo de datos (80% / 100%)
    lines = await db.lines.find({"family": "Mobile", "status": "ACTIVE", "totalGB": {"$gt": 0}}).to_list(5000)
    for l in lines:
        pct = round((l.get("usedGB", 0) / l["totalGB"]) * 100) if l["totalGB"] else 0
        sent = l.get("usageAlertsSent", [])
        customer = None
        for threshold in (80, 100):
            if pct >= threshold and threshold not in sent:
                customer = customer or await db.customers.find_one({"fiscalId": l["fiscalId"]})
                if customer:
                    msg = ("Has consumido todos tus datos" if threshold == 100
                           else f"Has consumido el {threshold}% de tus datos")
                    await _send_mail_safe("email", customer.get("email"),
                        f"Aviso de consumo · línea {l['lineNumber']}",
                        emailer.base_template("Aviso de consumo de datos",
                            f"Hola {customer.get('name','')},<br><br>{msg} de la línea "
                            f"<b>{l['lineNumber']}</b> ({l.get('usedGB')}GB de {l['totalGB']}GB).<br><br>"
                            + ("Puedes contratar un bono de datos para seguir navegando." if threshold == 100 else "")))
                await db.lines.update_one({"lineNumber": l["lineNumber"]},
                                          {"$push": {"usageAlertsSent": threshold}})
                await log_event("billing", "info",
                    f"Alerta de consumo {threshold}% enviada · línea {l['lineNumber']}")


async def _build_line_consumption(line, p_start, p_end):
    """Trae los CDRs de Likes de la línea y los agrupa para el detalle de consumo de la factura.
    Devuelve (consumo_dict, coste_extra)."""
    ln = line.get("lineNumber")
    cdrs = []
    is_fixed = line.get("family") == "Fixed"
    if line.get("source") == "likes" and ln and line.get("family") in ("Mobile", "Fixed"):
        try:
            ym = p_start.strftime("%Y-%m") if is_fixed else None
            live = await asyncio.to_thread(likes_client.get_line_cdrs, ln, ym)
            if isinstance(live, list):
                cdrs = live
        except Exception as e:  # noqa
            logger.warning("get_line_cdrs %s: %s", ln, e)
    if not cdrs:
        cdrs = line.get("cdrs", []) or []
    # filtrar por periodo facturado
    def _in_period(c):
        try:
            d = datetime.fromisoformat(str(c.get("date")).replace("Z", "+00:00")).date()
            return p_start <= d <= p_end
        except Exception:
            return True
    cdrs = [c for c in cdrs if _in_period(c)]
    individual = [c for c in cdrs if (c.get("type") or "").upper() != "DATA"]
    data_bytes = sum(float(c.get("bytes", 0) or 0) for c in cdrs if (c.get("type") or "").upper() == "DATA")
    data_cost = sum(float(c.get("price", 0) or 0) for c in cdrs if (c.get("type") or "").upper() == "DATA")
    extra = round(sum(float(c.get("price", 0) or 0) for c in cdrs), 2)
    if is_fixed:
        # Fijo: Likes da el importe SIN IVA que factura a la marca → se cobra al cliente con IVA
        extra = round(extra * 1.21, 2)
    cons = {"lineNumber": ln, "productName": line.get("productName"),
            "cdrs": individual[:200], "dataBytes": data_bytes, "dataCost": round(data_cost, 2)}
    return cons, extra


async def _build_month_invoice(cust, active_lines, now, p_start, p_end, billed_period, run_key):
    """Construye la factura mensual VENCIDA de un cliente (idéntica a Likes): TV a precio completo,
    resto prorrateado por días, fila de consumo extra y detalle de CDRs por línea."""
    fid = cust["fiscalId"]
    items, consumption = [], []
    for l in active_lines:
        pvp = round(float(await _contract_price(l.get("productId"), l.get("price") or 0)), 2)
        family = l.get("family")
        if family == "Fixed":
            # Fijo de la fibra: su cuota va en la fibra; aquí solo se facturan sus llamadas (consumo extra)
            cons, extra = await _build_line_consumption(l, p_start, p_end)
            if cons.get("cdrs"):
                consumption.append({**cons, "period": billed_period})
            if extra > 0:
                items.append({"description": "Consumo extra · llamadas del fijo", "detail": l.get("lineNumber") or "",
                              "quantity": 1, "amount": extra})
            if pvp <= 0:
                continue
        if pvp <= 0:
            continue
        is_tv = family == "TV"
        if is_tv:
            amount, kind = pvp, "full"   # la TV NO se prorratea
            detail = l.get("subscriptionEmail") or cust.get("email") or ""
        else:
            act = l.get("activationDate") or l.get("created")
            amount, days, kind = _arrears_line_amount(pvp, act, now)
            detail = l.get("lineNumber") or ""
        if kind == "future" or amount <= 0:
            continue
        items.append({"description": l.get("productName", "Cuota mensual"),
                      "detail": detail, "quantity": 1, "amount": amount})
        # detalle de consumo + fila de consumo extra (solo líneas móviles/con CDRs)
        if family != "Fixed" and (family in ("Mobile", "Fibra", "Fiber") or l.get("cdrs")):
            cons, extra = await _build_line_consumption(l, p_start, p_end)
            consumption.append({**cons, "period": billed_period})
            items.append({"description": "Consumo extra", "detail": l.get("lineNumber") or "",
                          "quantity": 1, "amount": round(extra, 2)})
    if not items:
        return None
    total, subtotal, tax = _invoice_totals(items)
    ba = cust.get("billingAddress", {}) or {}
    address = f"{ba.get('street', '')} {ba.get('streetNumber', '')}, {ba.get('postalCode', '')} {ba.get('cityName', '')} ({ba.get('provinceName', '')})".strip()
    number = await _next_invoice_number()
    return {
        "invoiceNumber": number, "fiscalId": fid,
        "customerName": f"{cust['name']} {cust.get('firstSurname', '')}".strip().upper(),
        "customerEmail": cust.get("email"), "customerAddress": address,
        "items": items, "subtotal": subtotal, "tax": tax, "total": total,
        "status": "pending", "date": now.isoformat(), "period": billed_period,
        "billingRunKey": run_key, "dueDate": (now + timedelta(days=30)).isoformat(),
        "paymentMethod": cust.get("paymentMethod", "NO"),
        "consumption": consumption, "kind": "recurring",
    }


async def monthly_invoicing_job(force=False, send_email=True):
    """Día 1: GENERA (y envía por email) la factura VENCIDA del mes anterior de cada cliente con
    líneas activas, idéntica a Likes (TV completa, resto prorrateado, consumo extra y CDRs).
    NO cobra: el cobro se hace el día 5 (`monthly_billing_job`). Idempotente por mes."""
    settings = await get_app_settings()
    invoice_day = int(settings.get("invoiceDay", 1) or 1)
    now = datetime.now(timezone.utc)
    if not force and now.day != invoice_day:
        return {"skipped": True, "reason": f"hoy no es día {invoice_day}"}
    p_start, p_end = _prev_month_bounds(now)
    billed_period = _period_label(datetime(p_start.year, p_start.month, 1, tzinfo=timezone.utc))
    run_key = p_start.strftime("%Y-%m")
    result = {"period": billed_period, "invoiced": 0, "emailed": 0, "skipped": 0}
    customers = await db.customers.find().to_list(20000)
    for cust in customers:
        fid = cust["fiscalId"]
        # idempotente POR PERIODO FACTURADO (no por mes de ejecución): evita duplicados
        if await db.invoices.find_one({"fiscalId": fid, "period": billed_period, "kind": {"$ne": "service"}}):
            result["skipped"] += 1
            continue
        active_lines = await db.lines.find({"fiscalId": fid, "status": "ACTIVE"}).to_list(100)
        if not active_lines:
            result["skipped"] += 1
            continue
        inv = await _build_month_invoice(cust, active_lines, now, p_start, p_end, billed_period, run_key)
        if not inv:
            result["skipped"] += 1
            continue
        res = await db.invoices.insert_one(inv)
        inv["_id"] = res.inserted_id
        result["invoiced"] += 1
        if send_email:
            try:
                await _email_invoice(inv)
                result["emailed"] += 1
            except Exception as e:  # noqa
                logger.warning("email_invoice %s: %s", fid, e)
    await log_event("billing", "info",
                    f"Facturación {billed_period}: {result['invoiced']} facturas generadas · {result['emailed']} enviadas")
    return result


async def monthly_billing_job(force=False):
    """Día {billingDay} (5): COBRA con la tarjeta guardada las facturas VENCIDAS ya emitidas del mes.
    Si no existe la factura del mes (no se generó el día 1), la genera al vuelo y la cobra.
    Los clientes con suscripción de Stripe legacy se omiten (Stripe los cobra vía webhook)."""
    settings = await get_app_settings()
    billing_day = int(settings.get("billingDay", 5) or 5)
    now = datetime.now(timezone.utc)
    if not force and now.day != billing_day:
        return {"skipped": True, "reason": f"hoy no es día {billing_day}"}
    if not force and not await _job_once("monthly_billing", now.strftime("%Y-%m-%d")):
        return {"skipped": True, "reason": "ya ejecutado hoy"}
    await _stripe_apply()
    p_start, p_end = _prev_month_bounds(now)
    billed_period = _period_label(datetime(p_start.year, p_start.month, 1, tzinfo=timezone.utc))
    run_key = p_start.strftime("%Y-%m")
    result = {"period": billed_period, "charged": 0, "processing": 0, "skipped": 0, "failed": 0, "generated": 0}
    customers = await db.customers.find().to_list(20000)
    for cust in customers:
        fid = cust["fiscalId"]
        if (cust.get("recurring") or {}).get("stripeSubscriptionId"):
            result["skipped"] += 1
            continue
        # busca la factura del periodo (cualquier tipo salvo servicio) → nunca duplica
        inv = await db.invoices.find_one({"fiscalId": fid, "period": billed_period, "kind": {"$ne": "service"}})
        if not inv:
            # no se generó el día 1 → generarla ahora
            active_lines = await db.lines.find({"fiscalId": fid, "status": "ACTIVE"}).to_list(100)
            if not active_lines:
                result["skipped"] += 1
                continue
            inv = await _build_month_invoice(cust, active_lines, now, p_start, p_end, billed_period, run_key)
            if not inv:
                result["skipped"] += 1
                continue
            r = await db.invoices.insert_one(inv)
            inv["_id"] = r.inserted_id
            result["generated"] += 1
            try:
                await _email_invoice(inv)
            except Exception:  # noqa
                pass
        if inv.get("status") == "paid" or inv.get("chargeStatus") in CHARGE_LOCKED:
            result["skipped"] += 1
            continue
        total = float(inv.get("total", 0) or 0)
        method = "sepa" if (cust.get("recurring") or {}).get("method") == "sepa" else "card"
        cid, pm = await _get_saved_pm_typed(cust, method)
        if not (cid and pm):
            alt = "card" if method == "sepa" else "sepa"
            cid, pm = await _get_saved_pm_typed(cust, alt)
            if cid and pm:
                method = alt
        if not (cid and pm) or total <= 0:
            result["skipped"] += 1
            continue
        pm_types = ["sepa_debit"] if method == "sepa" else ["card"]
        retry_set = {"chargeAttempts": 1, "nextRetryAt": (now + timedelta(days=CHARGE_RETRY_DAYS)).isoformat()}
        try:
            st = await _charge_invoice_once(inv, cid, pm, pm_types, f"Cuota mensual {billed_period}",
                                            {"fiscalId": fid, "kind": "recurring", "period": billed_period})
            if st == "locked":
                result["skipped"] += 1
            elif st == "paid":
                result["charged"] += 1
            elif st == "processing":
                result["processing"] += 1
            else:
                await db.invoices.update_one({"_id": inv["_id"]}, {"$set": retry_set})
                result["failed"] += 1
        except Exception as e:  # noqa
            await db.invoices.update_one({"_id": inv["_id"]}, {"$set": retry_set})
            result["failed"] += 1
            await log_event("billing", "warning", f"Cobro mensual falló · {fid}: {str(e)[:100]}", {"fiscalId": fid})
    await log_event("billing", "info",
                    f"Cobro mensual {billed_period}: {result['charged']} cobradas · {result['processing']} en proceso (SEPA) · "
                    f"{result['failed']} fallidas · {result['generated']} generadas al vuelo")
    return result


async def card_reminder_job():
    """Reenvía el enlace de tarjeta a clientes que lo recibieron pero aún no la han añadido."""
    now = datetime.now(timezone.utc)
    result = {"reminded": 0}
    pend = await db.customers.find({"cardLink.sentAt": {"$exists": True}}).to_list(20000)
    for cust in pend:
        cl = cust.get("cardLink") or {}
        if _has_card_on_file(cust):
            continue
        if cl.get("remindersSent", 0) >= CARD_REMINDER_MAX:
            continue
        try:
            sent = datetime.fromisoformat(cl["sentAt"])
        except Exception:
            continue
        if (now - sent).days < CARD_REMINDER_DAYS:
            continue
        origin = os.environ.get("FRONTEND_URL", "") or (os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/"))
        try:
            await _send_card_link(cust, origin, send_email=True, is_reminder=True)
            result["reminded"] += 1
        except Exception as e:  # noqa
            logger.warning("card_reminder failed %s: %s", cust.get("fiscalId"), e)
    if result["reminded"]:
        await log_event("stripe", "info", f"Recordatorios de tarjeta enviados: {result['reminded']}")
    return result


@api.post("/billing/run-monthly")
async def run_monthly_billing(request: Request):
    """Ejecuta manualmente el COBRO mensual (día 5) sin esperar a la fecha."""
    await require_admin(request)
    res = await monthly_billing_job(force=True)
    return {"ok": True, **res}


@api.post("/billing/generate-invoices")
async def generate_invoices_endpoint(request: Request):
    """Genera manualmente las facturas del mes anterior (idénticas a Likes) y las envía por email."""
    await require_admin(request)
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    send = body.get("sendEmail", True)
    res = await monthly_invoicing_job(force=True, send_email=send)
    return {"ok": True, **res}


@api.post("/billing/send-invoices")
async def send_invoices_endpoint(request: Request):
    """Envía por email (masivo) las facturas pendientes de un periodo (por defecto el mes en curso)."""
    await require_admin(request)
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    run_key = body.get("runKey") or datetime.now(timezone.utc).strftime("%Y-%m")
    invs = await db.invoices.find({"kind": "recurring", "billingRunKey": run_key}).to_list(20000)
    sent = 0
    for inv in invs:
        if body.get("onlyPending") and inv.get("status") == "paid":
            continue
        try:
            await _email_invoice(inv)
            sent += 1
        except Exception as e:  # noqa
            logger.warning("send_invoice %s: %s", inv.get("invoiceNumber"), e)
    await log_event("billing", "info", f"Envío masivo de facturas ({run_key}): {sent} enviadas")
    return {"ok": True, "sent": sent, "total": len(invs), "runKey": run_key}


async def retry_failed_charges_job(force=False):
    """Reintenta el cobro con tarjeta de las facturas recurrentes cuyo cobro del día 5 falló."""
    now = datetime.now(timezone.utc)
    if not force and not await _job_once("retry_charges", now.strftime("%Y-%m-%d")):
        return {"retried": 0, "charged": 0, "gaveup": 0, "skipped": "ya ejecutado hoy"}
    await _stripe_apply()
    result = {"retried": 0, "charged": 0, "gaveup": 0, "processing": 0}
    q = {"status": "pending", "kind": "recurring", "chargeStatus": "failed",
         "chargeAttempts": {"$lt": CHARGE_RETRY_MAX}}
    invs = await db.invoices.find(q).to_list(20000)
    for inv in invs:
        try:
            nra = datetime.fromisoformat(inv["nextRetryAt"]) if inv.get("nextRetryAt") else now
        except Exception:
            nra = now
        if nra > now:
            continue
        cust = await db.customers.find_one({"fiscalId": inv["fiscalId"]})
        if not cust:
            continue
        cid, pm = await _get_saved_pm(cust)
        attempts = int(inv.get("chargeAttempts", 1)) + 1
        result["retried"] += 1
        if not (cid and pm):
            await db.invoices.update_one({"_id": inv["_id"]},
                {"$set": {"chargeAttempts": attempts,
                          "nextRetryAt": (now + timedelta(days=CHARGE_RETRY_DAYS)).isoformat()}})
            continue
        pm_types = await _pm_types_of(pm)
        try:
            st = await _charge_invoice_once(inv, cid, pm, pm_types, f"Reintento cuota {inv.get('period','')}",
                                            {"fiscalId": inv["fiscalId"], "kind": "recurring_retry"},
                                            {"chargeAttempts": attempts})
            if st == "locked":
                result["retried"] -= 1
                continue
            if st == "processing":
                # SEPA en proceso NO es un fallo: se cierra por webhook/conciliación
                result["processing"] += 1
                continue
            if st == "paid":
                result["charged"] += 1
                await log_event("billing", "success",
                                f"Reintento de cobro correcto · {inv['invoiceNumber']} · {inv['fiscalId']}",
                                {"fiscalId": inv["fiscalId"]})
                continue
            raise Exception("cobro rechazado")
        except Exception as e:  # noqa
            gave = attempts >= CHARGE_RETRY_MAX
            upd = {"chargeAttempts": attempts, "chargeError": str(e)[:150]}
            if gave:
                upd["chargeStatus"] = "gaveup"
                result["gaveup"] += 1
                await log_event("billing", "error",
                                f"Cobro definitivamente fallido tras {attempts} intentos · {inv['invoiceNumber']} · {inv['fiscalId']}",
                                {"fiscalId": inv["fiscalId"]})
            else:
                upd["nextRetryAt"] = (now + timedelta(days=CHARGE_RETRY_DAYS)).isoformat()
            await db.invoices.update_one({"_id": inv["_id"]}, {"$set": upd})
    if result["retried"]:
        await log_event("billing", "info",
                        f"Reintentos de cobro: {result['retried']} · {result['charged']} cobrados · {result['gaveup']} agotados")
    return result


@api.post("/billing/retry-charges")
async def run_retry_charges(request: Request):
    """Reintenta manualmente los cobros con tarjeta fallidos."""
    await require_admin(request)
    res = await retry_failed_charges_job(force=True)
    return {"ok": True, **res}


async def _reconcile_sepa_processing():
    """Concilia con Stripe las facturas SEPA que quedaron 'en proceso': consulta el estado real
    del PaymentIntent y marca la factura como pagada/fallida. Es el respaldo al webhook
    'payment_intent.succeeded' (por si no llega): así el SEPA nunca se queda colgado."""
    await _stripe_apply()
    result = {"checked": 0, "paid": 0, "failed": 0, "stillProcessing": 0, "errors": 0, "unlocked": 0}
    try:
        since = int((datetime.now(timezone.utc) - timedelta(days=60)).timestamp())
        refunds = await asyncio.to_thread(lambda: list(stripe.Refund.list(
            created={"gte": since}, limit=100, expand=["data.charge"]).auto_paging_iter()))
        for rf in refunds:
            if rf.status == "succeeded" and rf.charge and not isinstance(rf.charge, str):
                c = rf.charge
                await _on_charge_refunded({"payment_intent": c.payment_intent, "amount": c.amount,
                                           "amount_refunded": c.amount_refunded, "customer": c.customer,
                                           "description": c.description})
    except Exception as e:  # noqa
        logger.warning("reconcile refunds: %s", e)
    stale = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    for inv in await db.invoices.find({"chargeStatus": "charging", "chargingAt": {"$lt": stale}}).to_list(5000):
        try:
            found = await asyncio.to_thread(stripe.PaymentIntent.search, query=f"metadata['invoiceId']:'{inv['_id']}'")
            pis = [p for p in found.data if p.status in ("succeeded", "processing", "requires_action")]
        except Exception as e:  # noqa
            logger.warning("reconcile charging %s: %s", inv["_id"], e)
            continue
        if pis:
            p = pis[0]
            upd = {"chargeStatus": "paid", "status": "paid"} if p.status == "succeeded" else {"chargeStatus": "processing"}
            await db.invoices.update_one({"_id": inv["_id"]}, {"$set": {**upd, "stripePaymentIntentId": p.id}})
        else:
            await db.invoices.update_one({"_id": inv["_id"]}, {"$set": {"chargeStatus": "failed", "chargeError": "cobro interrumpido"}})
        result["unlocked"] += 1
    invs = await db.invoices.find({
        "chargeStatus": "processing",
        "status": {"$ne": "paid"},
        "stripePaymentIntentId": {"$exists": True, "$nin": [None, ""]},
    }).to_list(20000)
    for inv in invs:
        pi_id = inv.get("stripePaymentIntentId")
        result["checked"] += 1
        try:
            pi = await asyncio.to_thread(stripe.PaymentIntent.retrieve, pi_id)
        except Exception as e:  # noqa
            result["errors"] += 1
            logger.warning("reconcile SEPA retrieve %s: %s", pi_id, e)
            continue
        st = pi.get("status") if isinstance(pi, dict) else getattr(pi, "status", None)
        if st == "succeeded":
            await db.invoices.update_one({"_id": inv["_id"], "status": {"$ne": "paid"}},
                {"$set": {"status": "paid", "chargeStatus": "paid"}})
            result["paid"] += 1
            await log_event("billing", "success",
                            f"SEPA liquidado (conciliado con Stripe) · {inv.get('invoiceNumber')} · {inv.get('fiscalId')}",
                            {"fiscalId": inv.get("fiscalId")})
            # aviso de pago recibido al cliente (best-effort)
            try:
                cust = await db.customers.find_one({"fiscalId": inv.get("fiscalId")})
                if cust and cust.get("email"):
                    _spawn_bg(_send_mail_safe("email", cust["email"], "Pago recibido correctamente",
                        _mail_payment_success(cust.get("name") or "", float(inv.get("total") or 0),
                                              inv.get("invoiceNumber") or "", inv.get("period") or "")))
                if cust and cust.get("contactPhone"):
                    _spawn_bg(send_whatsapp(cust["contactPhone"],
                        f"Hola {cust.get('name') or ''}, hemos recibido tu pago de "
                        f"{float(inv.get('total') or 0):.2f} € (factura {inv.get('invoiceNumber') or ''}). "
                        f"¡Gracias por confiar en GoRoky!", config=await _get_whatsapp_cfg()))
            except Exception:  # noqa
                pass
        elif st in ("canceled", "requires_payment_method"):
            err = (pi.get("last_payment_error") or {}) if isinstance(pi, dict) else (getattr(pi, "last_payment_error", None) or {})
            msg = (err or {}).get("message") if isinstance(err, dict) else ""
            await db.invoices.update_one({"_id": inv["_id"], "status": {"$ne": "paid"}},
                {"$set": {"chargeStatus": "failed", "chargeError": (msg or f"SEPA {st}")[:150]}})
            result["failed"] += 1
            await log_event("billing", "error",
                            f"SEPA rechazado/devuelto (conciliado con Stripe) · {inv.get('invoiceNumber')} · {inv.get('fiscalId')}",
                            {"fiscalId": inv.get("fiscalId")})
        else:
            result["stillProcessing"] += 1
    if result["paid"] or result["failed"]:
        await log_event("billing", "info",
                        f"Conciliación SEPA: {result['paid']} liquidadas · {result['failed']} rechazadas · "
                        f"{result['stillProcessing']} aún en proceso")
    return result


async def reconcile_sepa_job():
    try:
        await _reconcile_sepa_processing()
    except Exception as e:  # noqa
        logger.warning("reconcile_sepa_job failed: %s", e)


@api.get("/billing/monthly-preview")
async def monthly_billing_preview(request: Request):
    """Vista previa (sin cobrar nada) de lo que hará el próximo cobro mensual."""
    await require_perm(request, "billing.manage")
    settings = await get_app_settings()
    billing_day = int(settings.get("billingDay", 5) or 5)
    now = datetime.now(timezone.utc)
    run = now.replace(day=billing_day) if now.day <= billing_day else (now.replace(day=1) + timedelta(days=32)).replace(day=billing_day)
    p_start, _ = _prev_month_bounds(run)
    period = _period_label(datetime(p_start.year, p_start.month, 1, tzinfo=timezone.utc))
    await _stripe_apply()
    sem = asyncio.Semaphore(8)

    async def row(cust):
        fid = cust["fiscalId"]
        name = " ".join(filter(None, [cust.get("name"), cust.get("firstSurname"), cust.get("lastSurname")]))
        r = {"fiscalId": fid, "customerName": name, "period": period, "invoiceNumber": None, "total": 0.0, "method": None}
        if (cust.get("recurring") or {}).get("stripeSubscriptionId"):
            return {**r, "result": "stripe_subscription"}
        invs = await db.invoices.find({"fiscalId": fid, "period": period, "kind": {"$ne": "service"}}).to_list(10)
        if len(invs) > 1:
            r["warning"] = f"{len(invs)} facturas para el mismo mes"
        inv = invs[0] if invs else None
        if not inv:
            if not await db.lines.count_documents({"fiscalId": fid, "status": "ACTIVE"}):
                return {**r, "result": "no_lines"}
            r["invoiceNumber"] = "se generará"
            monthly, _, _ = await _resolve_monthly(fid)
            r["total"] = round(float(monthly or 0), 2)
        else:
            r["invoiceNumber"], r["total"] = inv.get("invoiceNumber"), round(float(inv.get("total", 0) or 0), 2)
            if inv.get("status") == "paid" or inv.get("chargeStatus") == "paid":
                return {**r, "result": "paid"}
            if inv.get("refunded"):
                return {**r, "result": "refunded"}
            if inv.get("chargeStatus") in ("processing", "charging"):
                return {**r, "result": "processing"}
        if r["total"] <= 0:
            return {**r, "result": "zero"}
        method = "sepa" if (cust.get("recurring") or {}).get("method") == "sepa" else "card"
        async with sem:
            cid, pm = await _get_saved_pm_typed(cust, method)
            if not (cid and pm):
                method = "card" if method == "sepa" else "sepa"
                cid, pm = await _get_saved_pm_typed(cust, method)
        if not (cid and pm):
            return {**r, "result": "no_method"}
        return {**r, "method": method, "result": "will_charge"}

    customers = await db.customers.find().to_list(20000)
    rows = await asyncio.gather(*[row(c) for c in customers])
    summary = {}
    for x in rows:
        b = summary.setdefault(x["result"], {"count": 0, "total": 0.0})
        b["count"] += 1
        b["total"] = round(b["total"] + x["total"], 2)
    order = {"will_charge": 0, "no_method": 1, "processing": 2, "refunded": 3, "paid": 4, "zero": 5, "stripe_subscription": 6, "no_lines": 7}
    rows = sorted([x for x in rows if x["result"] != "no_lines"], key=lambda x: (order.get(x["result"], 9), x["customerName"]))
    return {"period": period, "billingDate": run.strftime("%Y-%m-%d"), "summary": summary, "rows": rows,
            "warnings": [x for x in rows if x.get("warning")]}


@api.get("/billing/duplicate-charges")
async def duplicate_charges(request: Request, days: int = 120):
    """Detecta en Stripe clientes cobrados varias veces por el mismo importe en pocos días
    (cobros duplicados). Solo lectura: las devoluciones se hacen desde Stripe."""
    await require_perm(request, "billing.manage")
    await _stripe_apply()
    since = int((datetime.now(timezone.utc) - timedelta(days=max(1, min(days, 400)))).timestamp())
    test_mode = (stripe.api_key or "").startswith("sk_test") or (stripe.api_key or "").startswith("rk_test")
    base = "https://dashboard.stripe.com/" + ("test/" if test_mode else "")

    def fetch():
        out = []
        for pi in stripe.PaymentIntent.list(created={"gte": since}, limit=100,
                                            expand=["data.latest_charge"]).auto_paging_iter():
            if pi.status not in ("succeeded", "processing") or not pi.customer:
                continue
            ch = pi.latest_charge if pi.latest_charge and not isinstance(pi.latest_charge, str) else None
            refunded = int(getattr(ch, "amount_refunded", 0) or 0) if ch else 0
            if refunded >= pi.amount:
                continue
            md = dict(pi.metadata or {})
            out.append({"id": pi.id, "customer": pi.customer, "amount": pi.amount, "created": pi.created,
                        "status": pi.status, "description": pi.description or "", "kind": md.get("kind", ""),
                        "fiscalId": md.get("fiscalId"), "invoiceNumber": md.get("invoiceNumber"),
                        "refunded": refunded / 100, "method": (pi.payment_method_types or [""])[0],
                        "url": f"{base}payments/{pi.id}"})
        return out

    try:
        pis = await asyncio.to_thread(fetch)
    except Exception as e:  # noqa
        raise HTTPException(status_code=400, detail=f"No se pudo consultar Stripe: {str(e)[:150]}")
    by_key = {}
    for p in pis:
        by_key.setdefault((p["customer"], p["amount"]), []).append(p)
    groups = []
    for (cus, amount), items in by_key.items():
        items.sort(key=lambda x: x["created"])
        cluster = [items[0]]
        for it in items[1:] + [None]:
            if it and it["created"] - cluster[-1]["created"] <= 20 * 86400:
                cluster.append(it)
                continue
            if len(cluster) > 1:
                groups.append({"customer": cus, "amount": amount / 100, "charges": cluster})
            cluster = [it] if it else []
    cust_ids = list({g["customer"] for g in groups})
    custs = await db.customers.find({"$or": [{"stripeCustomerId": {"$in": cust_ids}},
                                             {"stripeCustomerId_live": {"$in": cust_ids}},
                                             {"stripeCustomerId_test": {"$in": cust_ids}},
                                             {"recurring.stripeCustomerId": {"$in": cust_ids}}]}).to_list(5000)
    resellers = await db.users.find({"stripeCustomerId": {"$in": cust_ids}, "role": "reseller"}).to_list(500)
    names = {}
    for c in custs:
        for k in (c.get("stripeCustomerId"), c.get("stripeCustomerId_live"), c.get("stripeCustomerId_test"),
                  (c.get("recurring") or {}).get("stripeCustomerId")):
            if k:
                names[k] = (" ".join(filter(None, [c.get("name"), c.get("firstSurname"), c.get("lastSurname")])), c.get("fiscalId"))
    for r in resellers:
        names[r["stripeCustomerId"]] = (f"Revendedor · {r.get('name') or r.get('email')}", None)
    for g in groups:
        nm, fid = names.get(g["customer"], (None, None))
        g["fiscalId"] = fid or next((c["fiscalId"] for c in g["charges"] if c.get("fiscalId")), None)
        g["customerName"] = nm or g["fiscalId"] or g["customer"]
        g["count"] = len(g["charges"])
        g["extraAmount"] = round(g["amount"] * (g["count"] - 1), 2)
        for c in g["charges"]:
            c["created"] = datetime.fromtimestamp(c["created"], tz=timezone.utc).isoformat()
    all_ids = [c["id"] for g in groups for c in g["charges"]]
    canc = {d["_id"]: d for d in await db.payment_cancellations.find({"_id": {"$in": all_ids}}).to_list(5000)}
    for g in groups:
        for c in g["charges"]:
            d = canc.get(c["id"])
            if d:
                c["cancelStatus"] = d.get("status")
                c["cancelLabel"] = REFUND_STATUS_ES.get(d.get("status"), d.get("status"))
    groups.sort(key=lambda g: (-g["count"], -g["extraAmount"]))
    return {"groups": groups, "totalExtra": round(sum(g["extraAmount"] for g in groups), 2),
            "affectedCustomers": len(groups), "scanned": len(pis), "days": days}


async def _on_charge_refunded(ch):
    """Reembolso hecho (desde el CRM o directamente en Stripe). Nunca provoca un nuevo cobro:
    si la factura apuntaba a ese pago y existe otro pago válido, se re-enlaza; si no, se marca 'reembolsada'."""
    pi_id = ch.get("payment_intent")
    if not pi_id or int(ch.get("amount_refunded") or 0) < int(ch.get("amount") or 0):
        return
    prev = await db.payment_cancellations.find_one({"_id": pi_id})
    if not prev:
        cust = await db.customers.find_one({"$or": [{"stripeCustomerId": ch.get("customer")}, {"stripeCustomerId_live": ch.get("customer")},
                                                    {"stripeCustomerId_test": ch.get("customer")}]}) if ch.get("customer") else None
        await db.payment_cancellations.insert_one({
            "_id": pi_id, "piId": pi_id, "action": "refund", "status": "succeeded", "source": "stripe",
            "amount": int(ch.get("amount") or 0) / 100, "description": ch.get("description") or "",
            "customer": ch.get("customer"), "fiscalId": (cust or {}).get("fiscalId"),
            "customerName": " ".join(filter(None, [(cust or {}).get("name"), (cust or {}).get("firstSurname")])) or ch.get("customer"),
            "by": "Stripe", "at": now_iso()})
    elif prev.get("status") != "succeeded":
        await db.payment_cancellations.update_one({"_id": pi_id}, {"$set": {"status": "succeeded"}})
    for inv in await db.invoices.find({"stripePaymentIntentId": pi_id}).to_list(200):
        alt = await _existing_active_pi(inv, ch.get("customer"), exclude_pi=pi_id) if ch.get("customer") else None
        if alt:
            await db.invoices.update_one({"_id": inv["_id"]}, {"$set": {"stripePaymentIntentId": alt.id},
                                                              "$addToSet": {"refundedPis": pi_id}})
        else:
            await db.invoices.update_one({"_id": inv["_id"]}, {"$set": {"refunded": True, "refundedAt": now_iso()},
                                                              "$addToSet": {"refundedPis": pi_id}})
            await log_event("billing", "warning", f"Factura {inv.get('invoiceNumber')} reembolsada en Stripe ({pi_id}). No se volverá a cobrar automáticamente.",
                            {"fiscalId": inv.get("fiscalId")})


REFUND_STATUS_ES = {"pending": "Devolución pendiente", "requires_action": "Devolución pendiente",
                    "succeeded": "Devuelto", "failed": "Devolución fallida", "canceled": "Devolución cancelada",
                    "cancelled_pi": "Cancelado en Stripe"}


class CancelPaymentBody(BaseModel):
    keepPiId: Optional[str] = None
    reason: Optional[str] = "duplicate"


@api.post("/billing/payments/{pi_id}/cancel")
async def cancel_payment(pi_id: str, body: CancelPaymentBody, request: Request):
    """Cancela un cobro en Stripe: si aún no se ha confirmado se cancela el PaymentIntent;
    si está en proceso (SEPA) o cobrado se crea la devolución completa."""
    user = await require_perm(request, "billing.manage")
    if not pi_id.startswith("pi_"):
        raise HTTPException(status_code=400, detail="Identificador de pago no válido")
    prev = await db.payment_cancellations.find_one({"_id": pi_id})
    if prev and prev.get("status") not in ("failed", "canceled"):
        raise HTTPException(status_code=400, detail="Este cobro ya está cancelado o en devolución.")
    await _stripe_apply()
    try:
        pi = await asyncio.to_thread(stripe.PaymentIntent.retrieve, pi_id)
        if pi.status in ("requires_payment_method", "requires_confirmation", "requires_action", "requires_capture"):
            await asyncio.to_thread(lambda: stripe.PaymentIntent.cancel(pi_id, cancellation_reason="duplicate"))
            action, refund_id, status = "cancel", None, "cancelled_pi"
        elif pi.status in ("processing", "succeeded"):
            rf = await asyncio.to_thread(lambda: stripe.Refund.create(
                payment_intent=pi_id, reason="duplicate" if body.reason == "duplicate" else "requested_by_customer",
                metadata={"by": user.get("email", ""), "source": "crm_duplicate"},
                idempotency_key=f"refund-{pi_id}-{(prev or {}).get('attempt', 0) + 1}"))
            action, refund_id, status = "refund", rf.id, rf.status
        else:
            raise HTTPException(status_code=400, detail=f"El cobro está en estado '{pi.status}' y no se puede cancelar.")
    except HTTPException:
        raise
    except Exception as e:  # noqa
        raise HTTPException(status_code=400, detail=f"Stripe no permitió cancelar: {getattr(e, 'user_message', None) or str(e)[:150]}")
    md = dict(pi.metadata or {})
    cust = await db.customers.find_one({"$or": [{"stripeCustomerId": pi.customer}, {"stripeCustomerId_live": pi.customer},
                                                {"stripeCustomerId_test": pi.customer}]}) if pi.customer else None
    name = " ".join(filter(None, [(cust or {}).get("name"), (cust or {}).get("firstSurname"), (cust or {}).get("lastSurname")]))
    doc = {"piId": pi_id, "action": action, "refundId": refund_id, "status": status, "amount": pi.amount / 100,
           "piStatus": pi.status, "description": pi.description or "", "customer": pi.customer,
           "fiscalId": (cust or {}).get("fiscalId") or md.get("fiscalId"), "customerName": name or md.get("fiscalId") or pi.customer,
           "by": user.get("email"), "at": now_iso(), "attempt": (prev or {}).get("attempt", 0) + 1}
    await db.payment_cancellations.update_one({"_id": pi_id}, {"$set": doc}, upsert=True)
    if body.keepPiId:
        await db.invoices.update_many({"stripePaymentIntentId": pi_id}, {"$set": {"stripePaymentIntentId": body.keepPiId}})
    await log_event("billing", "warning", f"Cobro {pi_id} cancelado ({action}) · {pi.amount / 100:.2f} € · {doc['customerName']}",
                    {"fiscalId": doc["fiscalId"]})
    return {"ok": True, **doc, "statusLabel": REFUND_STATUS_ES.get(status, status)}


@api.get("/billing/payment-cancellations")
async def list_payment_cancellations(request: Request):
    await require_perm(request, "billing.manage")
    docs = await db.payment_cancellations.find().sort("at", -1).to_list(500)
    pending = [d for d in docs if d.get("refundId") and d.get("status") in ("pending", "requires_action")]
    if pending:
        await _stripe_apply()
        for d in pending:
            try:
                rf = await asyncio.to_thread(stripe.Refund.retrieve, d["refundId"])
                if rf.status != d["status"]:
                    d["status"] = rf.status
                    await db.payment_cancellations.update_one({"_id": d["_id"]}, {"$set": {"status": rf.status, "checkedAt": now_iso()}})
            except Exception as e:  # noqa
                logger.warning("refund status %s: %s", d["refundId"], e)
    out = []
    for d in docs:
        d.pop("_id", None)
        d["statusLabel"] = REFUND_STATUS_ES.get(d.get("status"), d.get("status"))
        out.append(d)
    return {"items": out, "totalCancelled": round(sum(d["amount"] for d in out if d.get("status") not in ("failed", "canceled")), 2)}


@api.post("/billing/reconcile-sepa")
async def run_reconcile_sepa(request: Request):
    """Actualiza el estado real de los cobros SEPA 'en proceso' consultando a Stripe
    y marca como pagadas las que ya han liquidado."""
    await require_admin(request)
    res = await _reconcile_sepa_processing()
    return {"ok": True, **res}


# ------------------------- REVENDEDORES: cobro SEPA agrupado -------------------------
async def _ensure_stripe_customer_user(u):
    """Customer de Stripe para un REVENDEDOR (doc de db.users), por modo test/live."""
    await _stripe_apply()
    key = stripe.api_key or ""
    mode = "live" if key.startswith("sk_live") else "test"
    field = f"stripeCustomerId_{mode}"
    cid = u.get(field) or (u.get("stripeCustomerId") if mode == "test" else None)
    if cid:
        try:
            c = stripe.Customer.retrieve(cid)
            if not getattr(c, "deleted", False):
                return cid
        except Exception:  # noqa
            pass
    sc = stripe.Customer.create(name=u.get("name", "") or "Revendedor", email=u.get("email"),
                                metadata={"resellerId": str(u["_id"])})
    await db.users.update_one({"_id": u["_id"]}, {"$set": {field: sc.id, "stripeCustomerId": sc.id}})
    return sc.id


async def _on_reseller_mandate_saved(obj):
    """Al completar el revendedor su mandato SEPA (Checkout setup), guarda el método de pago
    en su usuario para poder cobrarle off-session los cargos de sus clientes."""
    meta = obj.get("metadata", {}) or {}
    rid = meta.get("resellerId")
    if not rid:
        return
    cid = obj.get("customer")
    pm_id, last4 = None, None
    try:
        if obj.get("setup_intent"):
            si = stripe.SetupIntent.retrieve(obj["setup_intent"])
            pm_id = si.payment_method
        elif obj.get("payment_intent"):
            pi = stripe.PaymentIntent.retrieve(obj["payment_intent"])
            pm_id = pi.payment_method
        if pm_id:
            pm = stripe.PaymentMethod.retrieve(pm_id)
            if getattr(pm, "sepa_debit", None):
                last4 = pm.sepa_debit.last4
            if cid:
                stripe.Customer.modify(cid, invoice_settings={"default_payment_method": pm_id})
    except Exception as e:  # noqa
        logger.warning("reseller_mandate retrieve failed: %s", e)
    await db.payment_transactions.update_one({"session_id": obj["id"]},
        {"$set": {"status": "completed", "payment_status": "paid", "updated_at": now_iso()}})
    await db.users.update_one({"_id": _OID(rid)}, {"$set": {
        "recurring": {"method": "sepa", "last4": last4, "savedPm": pm_id}, "mandateAt": now_iso()}})
    await log_event("stripe", "success", f"Mandato SEPA de revendedor guardado · {rid}")


@api.get("/resellers")
async def list_resellers(request: Request):
    """Lista de revendedores con nº de clientes asignados y total de facturas pendientes."""
    await require_perm(request, "billing.manage")
    users = await db.users.find({"role": "reseller"}).sort("name", 1).to_list(1000)
    out = []
    for u in users:
        rid = str(u["_id"])
        custs = await db.customers.find({"billingResellerId": rid}).to_list(5000)
        fids = [c["fiscalId"] for c in custs]
        pend = await db.invoices.find({"fiscalId": {"$in": fids}, "status": "pending"}).to_list(20000) if fids else []
        total = round(sum(float(i.get("total", 0) or 0) for i in pend), 2)
        rec = u.get("recurring") or {}
        out.append({"id": rid, "name": u.get("name"), "email": u.get("email"),
                    "iban": u.get("iban"), "mandate": bool(rec.get("savedPm") and rec.get("method") == "sepa"),
                    "last4": rec.get("last4"), "clients": len(fids),
                    "pendingCount": len(pend), "pendingTotal": total})
    return out


@api.get("/resellers/{reseller_id}")
async def reseller_detail(reseller_id: str, request: Request):
    """Detalle de un revendedor: sus clientes asignados y las facturas pendientes de cada uno."""
    await require_perm(request, "billing.manage")
    u = await db.users.find_one({"_id": _OID(reseller_id), "role": "reseller"})
    if not u:
        raise HTTPException(status_code=404, detail="Revendedor no encontrado")
    rid = str(u["_id"])
    custs = await db.customers.find({"billingResellerId": rid}).to_list(5000)
    clients, grand = [], 0.0
    for c in custs:
        invs = await db.invoices.find({"fiscalId": c["fiscalId"], "status": "pending"}).sort("date", -1).to_list(1000)
        ptotal = round(sum(float(i.get("total", 0) or 0) for i in invs), 2)
        grand += ptotal
        clients.append({"fiscalId": c["fiscalId"],
                        "name": f"{c.get('name', '')} {c.get('firstSurname', '')}".strip(),
                        "email": c.get("email"), "pendingCount": len(invs), "pendingTotal": ptotal,
                        "invoices": [clean(i) for i in invs]})
    rec = u.get("recurring") or {}
    return {"reseller": {"id": rid, "name": u.get("name"), "email": u.get("email"), "iban": u.get("iban"),
                         "mandate": bool(rec.get("savedPm") and rec.get("method") == "sepa"), "last4": rec.get("last4")},
            "clients": clients, "pendingTotal": round(grand, 2)}


@api.post("/resellers/{reseller_id}/sepa-link")
async def reseller_sepa_link(reseller_id: str, body: ResellerSepaBody, request: Request):
    """Guarda el IBAN del revendedor y genera el enlace de Stripe donde firma su mandato SEPA (una vez)."""
    await require_perm(request, "billing.manage")
    u = await db.users.find_one({"_id": _OID(reseller_id), "role": "reseller"})
    if not u:
        raise HTTPException(status_code=404, detail="Revendedor no encontrado")
    if body.iban:
        await db.users.update_one({"_id": u["_id"]},
            {"$set": {"iban": body.iban.replace(" ", "").upper().strip()}})
    origin = body.origin_url or os.environ.get("FRONTEND_URL", "")
    meta = {"resellerId": str(u["_id"]), "purpose": "reseller_setup"}
    try:
        cid = await _ensure_stripe_customer_user(u)
        await _stripe_apply()
        session = stripe.checkout.Session.create(
            mode="setup", customer=cid, payment_method_types=["sepa_debit"],
            success_url=f"{origin}/payment/success?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{origin}/payment/cancel", metadata=meta)
    except stripe.error.StripeError as e:  # noqa
        msg = getattr(e, "user_message", None) or str(e)
        raise HTTPException(status_code=400, detail=f"Stripe: {msg[:150]}")
    await db.payment_transactions.insert_one({
        "session_id": session.id, "resellerId": str(u["_id"]), "kind": "reseller_setup",
        "status": "initiated", "payment_status": "pending", "created_at": now_iso(), "updated_at": now_iso()})
    await db.users.update_one({"_id": u["_id"]},
        {"$set": {"sepaLink": {"sentAt": now_iso(), "lastSessionId": session.id}}})
    await log_event("stripe", "info", f"Enlace SEPA de revendedor generado · {u.get('name')}")
    return {"checkout_url": session.url, "session_id": session.id}


@api.post("/resellers/{reseller_id}/charge-pending")
async def reseller_charge_pending(reseller_id: str, request: Request):
    """Cobra EN UN SOLO ADEUDO SEPA al revendedor la suma de TODAS las facturas pendientes
    de sus clientes asignados. Marca esas facturas con el mismo PaymentIntent."""
    await require_perm(request, "billing.manage")
    u = await db.users.find_one({"_id": _OID(reseller_id), "role": "reseller"})
    if not u:
        raise HTTPException(status_code=404, detail="Revendedor no encontrado")
    await _stripe_apply()
    rec = u.get("recurring") or {}
    cid = u.get("stripeCustomerId")
    pm = rec.get("savedPm")
    if not (cid and pm and rec.get("method") == "sepa"):
        raise HTTPException(status_code=400,
            detail="El revendedor no tiene un mandato SEPA firmado. Genera y envíale el enlace SEPA primero.")
    rid = str(u["_id"])
    custs = await db.customers.find({"billingResellerId": rid}).to_list(5000)
    fids = [c["fiscalId"] for c in custs]
    cands = await db.invoices.find({"fiscalId": {"$in": fids}, "status": "pending",
                                    "chargeStatus": {"$nin": CHARGE_LOCKED}}).to_list(20000) if fids else []
    invs = []
    for i in cands:
        if float(i.get("total", 0) or 0) > 0 and await _claim_invoice(i["_id"]):
            invs.append(i)
    if not invs:
        raise HTTPException(status_code=400, detail="No hay facturas pendientes que cobrar a este revendedor.")
    total = round(sum(float(i.get("total", 0) or 0) for i in invs), 2)
    charge_id = str(uuid.uuid4())
    try:
        pi = await asyncio.to_thread(lambda: stripe.PaymentIntent.create(
            amount=int(round(total * 100)), currency="eur", customer=cid,
            payment_method=pm, off_session=True, confirm=True, payment_method_types=["sepa_debit"],
            description=f"Cobro agrupado revendedor {u.get('name')} · {len(invs)} facturas",
            metadata={"resellerId": rid, "kind": "reseller_charge", "invoiceCount": str(len(invs)), "chargeId": charge_id},
            idempotency_key=f"reseller-{charge_id}"))
    except stripe.error.StripeError as e:  # noqa
        await db.invoices.update_many({"_id": {"$in": [i["_id"] for i in invs]}},
                                      {"$set": {"chargeStatus": "failed", "chargeError": str(e)[:150]}})
        msg = getattr(e, "user_message", None) or str(e)
        await log_event("billing", "error", f"Cobro revendedor falló · {u.get('name')}: {msg[:120]}")
        raise HTTPException(status_code=400, detail=f"No se pudo cobrar: {msg[:150]}")
    inv_ids = [i["_id"] for i in invs]
    paid = pi.status == "succeeded"
    set_fields = {"chargeStatus": "paid" if paid else "processing",
                  "stripePaymentIntentId": pi.id, "resellerId": rid, "resellerChargeId": charge_id}
    if paid:
        set_fields["status"] = "paid"
    await db.invoices.update_many({"_id": {"$in": inv_ids}}, {"$set": set_fields})
    # guardar el adeudo agrupado (para historial y recibo PDF)
    await db.reseller_charges.insert_one({
        "chargeId": charge_id, "resellerId": rid, "resellerName": u.get("name"),
        "total": total, "invoiceCount": len(invs), "status": pi.status,
        "paymentIntentId": pi.id, "createdAt": now_iso(),
        "invoices": [{"invoiceNumber": i.get("invoiceNumber"),
                      "customerName": i.get("customerName") or i.get("fiscalId"),
                      "fiscalId": i.get("fiscalId"), "period": i.get("period"),
                      "total": float(i.get("total", 0) or 0)} for i in invs]})
    await log_event("billing", "success" if paid else "info",
        f"Cobro agrupado a revendedor {u.get('name')} · {len(invs)} facturas · {total:.2f} € · {pi.status}")
    # Enviar al revendedor el desglose: email con el recibo PDF adjunto + aviso WhatsApp
    try:
        charge_doc = await db.reseller_charges.find_one({"chargeId": charge_id})
        pdf_bytes = generate_reseller_receipt_pdf(charge_doc)
        pdf_b64 = base64.b64encode(pdf_bytes).decode()
        estado_txt = "cobrado" if paid else "iniciado (SEPA, liquida en unos días)"
        if u.get("email"):
            body_html = emailer.base_template("Recibo de cobro · GoRoky",
                f"Hola {u.get('name') or ''},<br><br>Te adjuntamos el recibo del adeudo agrupado "
                f"<b>{estado_txt}</b> por un total de <b>{total:.2f} €</b> correspondiente a "
                f"<b>{len(invs)} facturas</b> de tus clientes.<br><br>Gracias por tu colaboración.<br>GoRoky")
            _spawn_bg(_send_mail_safe("email", u["email"], "Recibo de cobro · GoRoky", body_html,
                attachments=[{"filename": f"recibo-{charge_id[:8]}.pdf", "content": pdf_b64}]))
        cfg = await _get_whatsapp_cfg()
        wa_to = u.get("phone") or u.get("contactPhone") or u.get("whatsapp")
        if wa_to:
            _spawn_bg(send_whatsapp(wa_to,
                f"Hola {u.get('name') or ''}, hemos {estado_txt} el adeudo agrupado de "
                f"{total:.2f} € ({len(invs)} facturas de tus clientes). Te hemos enviado el recibo PDF por email.",
                config=cfg))
    except Exception as e:  # noqa
        logger.warning("reseller receipt notify failed: %s", e)
    return {"ok": True, "status": pi.status, "invoices": len(invs), "total": total,
            "paymentIntentId": pi.id, "chargeId": charge_id}


@api.get("/resellers/{reseller_id}/charges")
async def reseller_charges(reseller_id: str, request: Request):
    """Historial de adeudos agrupados realizados a un revendedor."""
    await require_perm(request, "billing.manage")
    rows = await db.reseller_charges.find({"resellerId": reseller_id}).sort("createdAt", -1).to_list(500)
    return [clean(r) for r in rows]


@api.get("/resellers/{reseller_id}/clients.pdf")
async def reseller_clients_pdf(reseller_id: str, request: Request):
    """PDF con el listado completo de clientes del revendedor (nombre, email, teléfono, NIF, líneas, fecha de alta)."""
    await require_perm(request, "billing.manage")
    u = await db.users.find_one({"_id": _OID(reseller_id), "role": "reseller"})
    if not u:
        raise HTTPException(status_code=404, detail="Revendedor no encontrado")
    custs = await db.customers.find({"billingResellerId": str(u["_id"])}).sort("created", 1).to_list(10000)
    clients = []
    for c in custs:
        lines = await db.lines.find({"fiscalId": c["fiscalId"]}).to_list(1000)
        line_nums = [str(ln.get("lineNumber") or ln.get("msisdn") or "") for ln in lines if (ln.get("lineNumber") or ln.get("msisdn"))]
        clients.append({
            "name": f"{c.get('name', '')} {c.get('firstSurname', '')} {c.get('lastSurname', '')}".strip(),
            "email": c.get("email"), "phone": c.get("contactPhone"), "fiscalId": c.get("fiscalId"),
            "lines": line_nums, "created": c.get("created")})
    pdf_bytes = generate_reseller_clients_pdf(
        {"name": u.get("name"), "email": u.get("email")}, clients)
    fname = f"clientes-{(u.get('name') or 'revendedor').replace(' ', '_')}.pdf"
    return StreamingResponse(io.BytesIO(pdf_bytes), media_type="application/pdf",
                             headers={"Content-Disposition": f"inline; filename={fname}"})


@api.get("/resellers/charges/{charge_id}/receipt.pdf")
async def reseller_charge_receipt(charge_id: str, request: Request):
    """Recibo PDF-resumen de un adeudo agrupado a un revendedor."""
    await require_perm(request, "billing.manage")
    chg = await db.reseller_charges.find_one({"chargeId": charge_id})
    if not chg:
        raise HTTPException(status_code=404, detail="Cobro no encontrado")
    pdf_bytes = generate_reseller_receipt_pdf(chg)
    return StreamingResponse(io.BytesIO(pdf_bytes), media_type="application/pdf",
                             headers={"Content-Disposition": f"inline; filename=recibo-{charge_id[:8]}.pdf"})


@api.post("/customers/{fiscalId}/reseller")
async def assign_customer_reseller(fiscalId: str, body: AssignResellerBody, request: Request):
    """Asigna (o quita) el revendedor que paga las facturas de este cliente."""
    await require_perm(request, "customers.edit")
    cust = await db.customers.find_one({"fiscalId": fiscalId})
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    rid = body.resellerId or None
    if rid and not await db.users.find_one({"_id": _OID(rid), "role": "reseller"}):
        raise HTTPException(status_code=400, detail="Revendedor no válido")
    await db.customers.update_one({"fiscalId": fiscalId}, {"$set": {"billingResellerId": rid}})
    await log_event("customers", "info",
                    f"Cliente {fiscalId} {'asignado a revendedor ' + rid if rid else 'desasignado de revendedor'}",
                    {"fiscalId": fiscalId})
    return {"ok": True, "billingResellerId": rid}


@api.post("/customers/bulk-reseller")
async def bulk_assign_reseller(body: BulkResellerBody, request: Request):
    """Asigna masivamente varios clientes a un revendedor (o los desasigna si resellerId es nulo)."""
    await require_perm(request, "customers.edit")
    rid = body.resellerId or None
    if rid and not await db.users.find_one({"_id": _OID(rid), "role": "reseller"}):
        raise HTTPException(status_code=400, detail="Revendedor no válido")
    if not body.fiscalIds:
        raise HTTPException(status_code=400, detail="Selecciona al menos un cliente")
    res = await db.customers.update_many({"fiscalId": {"$in": body.fiscalIds}},
                                         {"$set": {"billingResellerId": rid}})
    await log_event("customers", "info",
                    f"{res.modified_count} clientes {'asignados a revendedor ' + rid if rid else 'desasignados'}")
    return {"ok": True, "updated": res.modified_count, "billingResellerId": rid}


# ------------------------- ENVÍO MASIVO DE CORREOS -------------------------
EMAIL_RX = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[a-z]{2,}$", re.I)


async def _bulk_email_recipients(audience, reseller_id, fiscal_ids=None, extra_emails=None):
    """Construye el diccionario {email_lower: nombre} de destinatarios según el público."""
    emails = {}

    def add(email, name):
        if email and "@" in str(email):
            e = str(email).strip().lower()
            if e and e not in emails and EMAIL_RX.match(e):
                emails[e] = name or ""

    for e in (extra_emails or [])[:500]:
        add(e, "")
    if audience == "none":
        return emails
    if audience == "selected":
        for c in await db.customers.find({"fiscalId": {"$in": list(fiscal_ids or [])[:5000]}}).to_list(5000):
            add(c.get("email"), c.get("name"))
    elif audience == "reseller":
        custs = await db.customers.find({"billingResellerId": reseller_id,
                                         "email": {"$nin": [None, ""]}}).to_list(50000)
        for c in custs:
            add(c.get("email"), c.get("name"))
    elif audience == "customers":
        for c in await db.customers.find({"email": {"$nin": [None, ""]}}).to_list(50000):
            add(c.get("email"), c.get("name"))
    else:  # all: clientes del CRM + usuarios del portal + staff
        for c in await db.customers.find({"email": {"$nin": [None, ""]}}).to_list(50000):
            add(c.get("email"), c.get("name"))
        for u in await db.users.find({"email": {"$nin": [None, ""]}}).to_list(50000):
            add(u.get("email"), u.get("name"))
    return emails


async def _run_bulk_email(job_id, recipients, subject, message):
    html_body = (message or "").replace("\n", "<br>")
    html = emailer.base_template(subject, html_body)
    sent, failed = 0, 0
    items = list(recipients.items())
    for i, (email, _name) in enumerate(items):
        try:
            ok = await _send_mail_safe("email", email, subject, html)
            sent += 1 if ok else 0
            failed += 0 if ok else 1
        except Exception:  # noqa
            failed += 1
        if i % 20 == 0:
            await db.bulk_email_jobs.update_one({"_id": job_id}, {"$set": {"sent": sent, "failed": failed}})
        await asyncio.sleep(0.05)
    await db.bulk_email_jobs.update_one({"_id": job_id},
        {"$set": {"sent": sent, "failed": failed, "status": "done", "finishedAt": now_iso()}})
    await log_event("comms", "info", f"Envío masivo completado · {sent} enviados · {failed} fallidos · asunto: {subject[:60]}")


@api.get("/communications/audience-count")
async def audience_count(request: Request, audience: str = "customers", resellerId: Optional[str] = None,
                         fiscalIds: Optional[str] = None, extra: Optional[str] = None):
    """Nº de destinatarios con email para el público elegido (vista previa antes de enviar)."""
    await require_admin(request)
    recips = await _bulk_email_recipients(audience, resellerId, [f for f in (fiscalIds or "").split(",") if f],
                                          [e for e in (extra or "").split(",") if e])
    return {"count": len(recips), "invalid": [e for e in (extra or "").split(",") if e and not EMAIL_RX.match(e.strip())]}


@api.post("/communications/bulk-email")
async def bulk_email(body: BulkEmailBody, request: Request):
    """Envía un correo masivo (plantilla GoRoky) al público elegido. Envía en segundo plano
    por lotes y deja un job con el progreso (enviados/fallidos)."""
    await require_admin(request)
    if not (body.subject or "").strip() or not (body.message or "").strip():
        raise HTTPException(status_code=400, detail="Indica el asunto y el mensaje.")
    recips = await _bulk_email_recipients(body.audience, body.resellerId, body.fiscalIds, body.extraEmails)
    if not recips:
        raise HTTPException(status_code=400, detail="No hay destinatarios con email para ese público.")
    job = {"_id": str(uuid.uuid4()), "total": len(recips), "sent": 0, "failed": 0,
           "status": "sending", "subject": body.subject.strip(), "audience": body.audience,
           "selectedCount": len(body.fiscalIds or []), "extraCount": len(body.extraEmails or []),
           "createdAt": now_iso()}
    await db.bulk_email_jobs.insert_one(job)
    _spawn_bg(_run_bulk_email(job["_id"], recips, body.subject.strip(), body.message))
    await log_event("comms", "info", f"Envío masivo iniciado · {len(recips)} destinatarios · asunto: {body.subject[:60]}")
    return {"ok": True, "jobId": job["_id"], "total": len(recips)}


@api.get("/communications/bulk-email/{job_id}")
async def bulk_email_status(job_id: str, request: Request):
    """Progreso de un envío masivo."""
    await require_admin(request)
    j = await db.bulk_email_jobs.find_one({"_id": job_id})
    if not j:
        raise HTTPException(status_code=404, detail="Envío no encontrado")
    return {"total": j["total"], "sent": j["sent"], "failed": j["failed"], "status": j["status"]}


class WhatsappTestBody(BaseModel):
    number: str
    message: str = "Mensaje de prueba de GoRoky ✅"


@api.post("/communications/whatsapp-test")
async def whatsapp_test(body: WhatsappTestBody, request: Request):
    """Envía un WhatsApp de prueba para verificar la integración."""
    await require_admin(request)
    ok = await send_whatsapp(body.number, body.message, config=await _get_whatsapp_cfg())
    if not ok:
        raise HTTPException(status_code=400,
            detail="No se pudo enviar. Revisa WHATSAPP_API_KEY / WHATSAPP_INSTANCE_NAME y que el número sea válido.")
    return {"ok": True}


@api.get("/communications/history")
async def bulk_email_history(request: Request):
    """Historial de envíos masivos: fecha, asunto, público y resultados."""
    await require_admin(request)
    rows = await db.bulk_email_jobs.find().sort("createdAt", -1).to_list(200)
    labels = {"all": "Todos", "customers": "Clientes", "reseller": "Clientes de revendedor",
              "selected": "Clientes seleccionados", "none": "Solo emails manuales"}

    def aud(r):
        t = labels.get(r.get("audience"), r.get("audience"))
        return t + (f" + {r['extraCount']} email(s) extra" if r.get("extraCount") and r.get("audience") != "none" else "")
    return [{"id": r["_id"], "subject": r.get("subject"), "audience": aud(r),
             "total": r.get("total", 0), "sent": r.get("sent", 0), "failed": r.get("failed", 0),
             "status": r.get("status"), "createdAt": r.get("createdAt")} for r in rows]




@api.post("/billing/charge-all-pending")
async def charge_all_pending(request: Request):
    """Cobra de una vez TODAS las facturas pendientes con el método guardado del cliente
    (tarjeta → cobro inmediato; SEPA → adeudo que liquida en unos días → 'en proceso')."""
    await require_admin(request)
    await _stripe_apply()
    result = {"total": 0, "charged": 0, "processing": 0, "failed": 0, "skipped": 0}
    invs = await db.invoices.find({"status": "pending", "chargeStatus": {"$nin": CHARGE_LOCKED}}).to_list(20000)
    pm_cache = {}
    for inv in invs:
        result["total"] += 1
        fid = inv["fiscalId"]
        if fid not in pm_cache:
            cust = await db.customers.find_one({"fiscalId": fid})
            method, cid, pm = None, None, None
            if cust:
                pref = "sepa" if (cust.get("recurring") or {}).get("method") == "sepa" else "card"
                cid, pm = await _get_saved_pm_typed(cust, pref)
                if pm:
                    method = pref
                else:
                    alt = "card" if pref == "sepa" else "sepa"
                    cid, pm = await _get_saved_pm_typed(cust, alt)
                    if pm:
                        method = alt
            pm_cache[fid] = (cust, cid, pm, method)
        cust, cid, pm, method = pm_cache[fid]
        if not (cust and cid and pm):
            result["skipped"] += 1
            continue
        attempts = int(inv.get("chargeAttempts", 0)) + 1
        pm_types = ["sepa_debit"] if method == "sepa" else ["card"]
        if float(inv.get("total", 0) or 0) <= 0:
            result["skipped"] += 1
            continue
        try:
            st = await _charge_invoice_once(inv, cid, pm, pm_types,
                f"Cobro masivo · {inv.get('period', '')} · {inv['invoiceNumber']}",
                {"fiscalId": fid, "kind": "bulk_charge"}, {"chargeAttempts": attempts})
            result[{"paid": "charged", "processing": "processing", "locked": "skipped"}.get(st, "failed")] += 1
        except Exception:  # noqa
            result["failed"] += 1
    await log_event("billing", "info",
                    f"Cobro masivo: {result['charged']} cobradas · {result['processing']} en proceso (SEPA) · "
                    f"{result['failed']} fallidas · {result['skipped']} sin método")
    return {"ok": True, **result}


@api.post("/billing/dedupe-invoices")
async def dedupe_invoices(request: Request, apply: bool = False):
    """Detecta y (con apply=true) elimina facturas MENSUALES duplicadas del mismo cliente y periodo,
    conservando una por grupo (prioriza la pagada / la más reciente). No toca las facturas de
    servicios puntuales (kind='service'). Con apply=false es solo un simulacro informativo."""
    await require_admin(request)
    invs = await db.invoices.find({"kind": {"$ne": "service"}}).to_list(100000)
    groups = {}
    for i in invs:
        groups.setdefault((i["fiscalId"], i.get("period")), []).append(i)

    def _score(i):
        s = 0
        if i.get("status") == "paid":
            s += 1000
        if i.get("chargeStatus") in ("paid", "processing"):
            s += 500
        return (s, str(i.get("date") or ""))

    to_delete, dup_groups = [], 0
    for arr in groups.values():
        if len(arr) <= 1:
            continue
        dup_groups += 1
        arr.sort(key=_score, reverse=True)
        to_delete.extend(arr[1:])
    result = {
        "duplicateGroups": dup_groups, "toDelete": len(to_delete), "kept": len(groups),
        "paidAmongDeleted": sum(1 for d in to_delete if d.get("status") == "paid"),
        "samples": [d.get("invoiceNumber") for d in to_delete[:15]], "applied": False, "deleted": 0,
    }
    if apply and to_delete:
        r = await db.invoices.delete_many({"_id": {"$in": [d["_id"] for d in to_delete]}})
        result["applied"] = True
        result["deleted"] = r.deleted_count
        await log_event("billing", "warning",
                        f"Facturas duplicadas eliminadas: {r.deleted_count} (conservada 1 por cliente y periodo)")
    return result




@api.post("/billing/sync-stripe-customers")
async def sync_stripe_customers(request: Request):
    """Crea/enlaza en Stripe un Customer por cada cliente del CRM (sincroniza la cartera con Stripe)."""
    await require_admin(request)
    key = (await _stripe_apply()).get("stripeSecretKey") or os.environ.get("STRIPE_SECRET_KEY") or ""
    mode = "live" if (stripe.api_key or "").startswith("sk_live") else "test"
    field = f"stripeCustomerId_{mode}"
    result = {"total": 0, "created": 0, "linked": 0, "updated": 0, "skipped": 0, "errors": 0, "mode": mode}
    customers = await db.customers.find().to_list(20000)
    for cust in customers:
        result["total"] += 1
        fid = cust["fiscalId"]
        name = f"{cust.get('name', '')} {cust.get('firstSurname', '')}".strip()
        email = cust.get("email")
        try:
            existing_id = cust.get(field) or (cust.get("stripeCustomerId") if mode == "test" else None)
            if existing_id:
                # verificar que exista en este modo; si no, se recrea/enlaza abajo
                try:
                    c = stripe.Customer.retrieve(existing_id)
                    if not getattr(c, "deleted", False):
                        stripe.Customer.modify(existing_id, name=name, email=email, metadata={"fiscalId": fid})
                        await db.customers.update_one({"fiscalId": fid}, {"$set": {field: existing_id, "stripeCustomerId": existing_id}})
                        result["updated"] += 1
                        continue
                except Exception:
                    pass  # no existe en este modo → enlazar por email o crear
            # buscar por email para no duplicar
            found = None
            if email:
                res = stripe.Customer.list(email=email, limit=1)
                found = res.data[0] if res and res.data else None
            if found:
                stripe.Customer.modify(found.id, name=name, metadata={"fiscalId": fid})
                await db.customers.update_one({"fiscalId": fid}, {"$set": {field: found.id, "stripeCustomerId": found.id}})
                result["linked"] += 1
            else:
                sc = stripe.Customer.create(name=name, email=email, metadata={"fiscalId": fid})
                await db.customers.update_one({"fiscalId": fid}, {"$set": {field: sc.id, "stripeCustomerId": sc.id}})
                result["created"] += 1
        except Exception as e:  # noqa
            result["errors"] += 1
            await log_event("stripe", "warning", f"Sync Stripe cliente {fid} falló: {str(e)[:100]}", {"fiscalId": fid})
    await log_event("stripe", "success",
                    f"Sincronización con Stripe ({mode}): {result['created']} creados · {result['linked']} enlazados · {result['updated']} actualizados · {result['errors']} errores")
    return {"ok": True, **result}



@api.post("/billing/run-cycle")
async def run_billing_cycle(request: Request):
    await require_admin(request)
    await billing_daily_job()
    await likes_health_job()
    return {"ok": True}


# ------------------------- promotions (banners / popups / offers) -------------------------
def _promo_out(p):
    d = clean(p)
    d["dismissedBy"] = p.get("dismissedBy", [])
    return d


async def _resolve_promo_image(body: PromotionBody, owner="admin"):
    if body.imageData and body.imageData.startswith("data:"):
        fid = await _save_file("promo", body.imageData, owner)
        return f"/api/public/promo-image/{fid}"
    return body.imageUrl or ""


@api.post("/promotions")
async def create_promotion(body: PromotionBody, request: Request):
    await require_admin(request)
    image = await _resolve_promo_image(body)
    doc = {"promoId": str(uuid.uuid4().int)[:10], "title": body.title, "subtitle": body.subtitle,
           "imageUrl": image, "ctaText": body.ctaText, "ctaLink": body.ctaLink,
           "placement": body.placement, "audience": body.audience,
           "audienceFiscalIds": body.audienceFiscalIds or [], "audienceService": body.audienceService,
           "priceBadge": body.priceBadge, "active": body.active,
           "dismissedBy": [], "created": now_iso()}
    await db.promotions.insert_one(doc)
    await log_event("system", "info", f"Promoción creada: «{body.title}» ({body.placement})")
    return _promo_out(doc)


@api.get("/promotions")
async def list_promotions(request: Request):
    await require_admin(request)
    promos = await db.promotions.find().sort("created", -1).to_list(500)
    return [_promo_out(p) for p in promos]


@api.put("/promotions/{promo_id}")
async def update_promotion(promo_id: str, body: PromotionBody, request: Request):
    await require_admin(request)
    image = await _resolve_promo_image(body)
    updates = {"title": body.title, "subtitle": body.subtitle, "imageUrl": image,
               "ctaText": body.ctaText, "ctaLink": body.ctaLink, "placement": body.placement,
               "audience": body.audience, "audienceFiscalIds": body.audienceFiscalIds or [],
               "audienceService": body.audienceService, "priceBadge": body.priceBadge,
               "active": body.active}
    r = await db.promotions.update_one({"promoId": promo_id}, {"$set": updates})
    if r.matched_count == 0:
        raise HTTPException(status_code=404, detail="Promoción no encontrada")
    p = await db.promotions.find_one({"promoId": promo_id})
    return _promo_out(p)


@api.delete("/promotions/{promo_id}")
async def delete_promotion(promo_id: str, request: Request):
    await require_admin(request)
    await db.promotions.delete_one({"promoId": promo_id})
    return {"ok": True}


@api.get("/public/promo-image/{file_id}")
async def public_promo_image(file_id: str):
    try:
        f = await db.files.find_one({"_id": _OID(file_id)})
    except Exception:
        f = None
    # Seguridad: este endpoint es público, solo puede servir imágenes de promociones.
    # Nunca documentos KYC (DNI/selfie/firma) ni otros ficheros sensibles.
    if not f or f.get("kind") != "promo":
        raise HTTPException(status_code=404, detail="Imagen no encontrada")
    data_url = f["dataUrl"]
    if isinstance(data_url, str) and data_url.startswith("data:"):
        header, b64 = data_url.split(",", 1)
        mime = header.split(";")[0].replace("data:", "") or "image/jpeg"
        return StreamingResponse(io.BytesIO(base64.b64decode(b64)), media_type=mime)
    return {"dataUrl": data_url}


@api.get("/me/promotions")
async def my_promotions(request: Request):
    user = await current_user(request)
    fiscalId = user.get("fiscalId")
    lines = await db.lines.find({"fiscalId": fiscalId}).to_list(100) if fiscalId else []
    services = {l.get("family") for l in lines}
    promos = await db.promotions.find({"active": True}).sort("created", -1).to_list(500)
    out = {"banner": [], "popup": [], "offer": []}
    for p in promos:
        aud = p.get("audience", "all")
        if aud == "specific" and fiscalId not in (p.get("audienceFiscalIds") or []):
            continue
        if aud == "service" and p.get("audienceService") not in services:
            continue
        placement = p.get("placement", "banner")
        if placement == "popup" and fiscalId in (p.get("dismissedBy") or []):
            continue
        if placement in out:
            out[placement].append(_promo_out(p))
    return out


@api.post("/me/promotions/{promo_id}/dismiss")
async def dismiss_promotion(promo_id: str, request: Request):
    user = await current_user(request)
    fiscalId = user.get("fiscalId")
    await db.promotions.update_one({"promoId": promo_id}, {"$addToSet": {"dismissedBy": fiscalId}})
    return {"ok": True}


# ------------------------- RBAC (roles y permisos) -------------------------
ALL_PERMISSIONS = [
    "dashboard.view", "alerts.view", "solicitudes.manage", "customers.view", "customers.edit",
    "lines.view", "lines.support", "lines.activate", "docs.upload", "tariffs.manage",
    "catalog.view", "orders.manage", "billing.manage", "installations.manage",
    "portabilities.manage", "shipments.manage", "promotions.manage", "invoices.view",
    "resources.view", "tickets.manage", "settings.manage", "users.manage", "commissions.view",
    "consumption.view",
]
DEFAULT_ROLE_PERMS = {
    "admin": list(ALL_PERMISSIONS),
    "agent": ["dashboard.view", "alerts.view", "customers.view", "customers.edit", "lines.view",
              "lines.support", "tickets.manage", "invoices.view", "catalog.view"],
    "reseller": ["customers.view", "customers.edit", "invoices.view"],
    "client": [],
}


RESELLER_PERMS = {"customers.view", "customers.edit", "invoices.view"}


async def seed_roles(db):
    for role, perms in DEFAULT_ROLE_PERMS.items():
        if not await db.role_permissions.find_one({"_id": role}):
            await db.role_permissions.insert_one({"_id": role, "permissions": perms})
    # Migración única: el revendedor arranca solo con Clientes + Facturas impagadas; luego el admin decide.
    try:
        await db.migrations.insert_one({"_id": "reseller_perms_v2", "at": now_iso()})
        await db.role_permissions.update_one({"_id": "reseller"}, {"$set": {"permissions": sorted(RESELLER_PERMS)}}, upsert=True)
    except DuplicateKeyError:
        pass


async def get_role_perms(role):
    doc = await db.role_permissions.find_one({"_id": role})
    return set(doc["permissions"]) if doc else set(DEFAULT_ROLE_PERMS.get(role, []))


async def require_perm(request, perm):
    user = await current_user(request)
    if user.get("role") == "admin":
        return user
    perms = await get_role_perms(user.get("role"))
    if perm not in perms:
        raise HTTPException(status_code=403, detail="No tienes permiso para esta acción")
    return user


def _scope(user):
    """Filtro de datos: revendedor solo ve lo suyo."""
    if user.get("role") == "reseller":
        return {"ownerId": str(user["_id"])}
    return {}


def _usage_view(line, with_calls=False):
    u = _line_usage(line)
    calls = sorted(u.pop("calls", []), key=lambda c: c.get("date") or "", reverse=True)
    out = {**u, "status": line.get("status"), "fiscalId": line.get("fiscalId"), "callsCount": len(calls),
           "callMinutes": u.get("nationalMinutes", 0)}
    if with_calls:
        out["calls"] = calls[:300]
    return out


@api.get("/consumption")
async def consumption_list(request: Request, q: Optional[str] = None):
    """Consumo de líneas (solo lectura): GB, minutos, SMS. Limitado a los clientes visibles por el usuario."""
    user = await require_perm(request, "consumption.view")
    scope = _cust_scope(user)
    custs = await db.customers.find(scope, {"fiscalId": 1, "name": 1, "firstSurname": 1, "lastSurname": 1}).to_list(20000)
    names = {c["fiscalId"]: " ".join(filter(None, [c.get("name"), c.get("firstSurname"), c.get("lastSurname")])) for c in custs}
    query = {"fiscalId": {"$in": list(names)}} if scope else {}
    if q and q.strip():
        rx = {"$regex": re.escape(q.strip()), "$options": "i"}
        match_f = [f for f, n in names.items() if re.search(re.escape(q.strip()), f"{f} {n}", re.I)]
        query = {"$and": [query, {"$or": [{"lineNumber": rx}, {"fiscalId": {"$in": match_f}}]}]}
    query = {"$and": [query, {"lineNumber": {"$nin": [None, ""]}, "fiscalId": {"$nin": [None, ""]},
                              "status": {"$nin": ["REMOVED", "CANCELED", "CANCELLED"]}}]}
    lines = await db.lines.find(query).sort("lineNumber", 1).to_list(500)
    return [{**_usage_view(ln), "customerName": names.get(ln.get("fiscalId"), "")} for ln in lines]


@api.get("/customers/{fiscalId}/consumption")
async def customer_consumption(fiscalId: str, request: Request):
    user = await require_perm(request, "consumption.view")
    if not await db.customers.find_one({"fiscalId": fiscalId, **_cust_scope(user)}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    lines = await db.lines.find({"fiscalId": fiscalId}).sort("lineNumber", 1).to_list(200)
    return [_usage_view(ln, with_calls=True) for ln in lines]


def _cust_scope(user):
    """Clientes del revendedor: creados por él o asignados por el admin."""
    if user.get("role") == "reseller":
        uid = str(user["_id"])
        return {"$or": [{"ownerId": uid}, {"billingResellerId": uid}]}
    return {}


@api.get("/access/me")
async def access_me(request: Request):
    user = await current_user(request)
    perms = list(ALL_PERMISSIONS) if user.get("role") == "admin" else list(await get_role_perms(user.get("role")))
    return {"role": user.get("role"), "permissions": perms,
            "commissionPerSim": user.get("commissionPerSim", 0), "name": user.get("name")}


@api.get("/roles")
async def list_roles(request: Request):
    await require_perm(request, "users.manage")
    roles = {}
    for r in ["admin", "agent", "reseller", "client"]:
        roles[r] = list(await get_role_perms(r))
    return {"allPermissions": ALL_PERMISSIONS, "roles": roles}


@api.put("/roles/{role}")
async def update_role(role: str, body: dict, request: Request):
    await require_perm(request, "users.manage")
    if role == "admin":
        raise HTTPException(status_code=400, detail="El rol Administrador no se puede modificar")
    perms = [p for p in (body.get("permissions") or []) if p in ALL_PERMISSIONS]
    await db.role_permissions.update_one({"_id": role}, {"$set": {"permissions": perms}}, upsert=True)
    return {"role": role, "permissions": perms}


class StaffCreate(BaseModel):
    email: str
    name: str
    password: str
    role: str
    commissionPerSim: Optional[float] = 0


class StaffUpdate(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None
    commissionPerSim: Optional[float] = None
    active: Optional[bool] = None
    password: Optional[str] = None


@api.get("/users")
async def list_users(request: Request):
    await require_perm(request, "users.manage")
    users = await db.users.find({"role": {"$in": ["admin", "agent", "reseller"]}}).to_list(500)
    return [{"id": str(u["_id"]), "email": u["email"], "name": u.get("name"), "role": u.get("role"),
             "commissionPerSim": u.get("commissionPerSim", 0), "active": u.get("active", True),
             "created_at": u.get("created_at")} for u in users]


@api.post("/users")
async def create_user(body: StaffCreate, request: Request):
    await require_perm(request, "users.manage")
    if body.role not in ["admin", "agent", "reseller"]:
        raise HTTPException(status_code=400, detail="Rol no válido")
    email = body.email.lower()
    if await db.users.find_one({"email": email}):
        raise HTTPException(status_code=400, detail="Este email ya existe")
    doc = {"email": email, "password_hash": hash_password(body.password), "name": body.name,
           "role": body.role, "fiscalId": None, "commissionPerSim": body.commissionPerSim or 0,
           "active": True, "created_at": now_iso()}
    res = await db.users.insert_one(doc)
    await log_event("system", "info", f"Usuario staff creado: {body.name} ({body.role})")
    return {"id": str(res.inserted_id), "email": email, "name": body.name, "role": body.role}


@api.put("/users/{user_id}")
async def update_user(user_id: str, body: StaffUpdate, request: Request):
    await require_perm(request, "users.manage")
    updates = {}
    for k in ["name", "role", "commissionPerSim", "active"]:
        v = getattr(body, k)
        if v is not None:
            updates[k] = v
    if body.password:
        updates["password_hash"] = hash_password(body.password)
    await db.users.update_one({"_id": _OID(user_id)}, {"$set": updates})
    return {"ok": True}


@api.delete("/users/{user_id}")
async def delete_user(user_id: str, request: Request):
    await require_perm(request, "users.manage")
    await db.users.delete_one({"_id": _OID(user_id), "role": {"$ne": "admin"}})
    return {"ok": True}


# ------------------------- comisiones de revendedores -------------------------
@api.get("/commissions")
async def list_commissions(request: Request):
    user = await require_perm(request, "commissions.view")
    q = {} if user.get("role") == "admin" else {"resellerId": str(user["_id"])}
    comms = await db.commissions.find(q).sort("created", -1).to_list(1000)
    total = sum(c.get("amount", 0) for c in comms)
    return {"total": round(total, 2), "count": len(comms), "commissions": [clean(c) for c in comms]}


# ------------------------- settings & email -------------------------
@api.get("/settings")
async def get_settings(request: Request):
    await require_admin(request)
    cfg = await get_app_settings()
    stripe_key = (cfg.get("stripeSecretKey") or "").strip() or os.environ.get("STRIPE_SECRET_KEY", "")
    stripe_mode = cfg.get("stripeMode") or ("live" if stripe_key.startswith("sk_live") else "test")
    return {
        "issuer": {"brand": "GOROKY", "legal": "TRAMILEX GLOBAL SERVICE SL",
                   "cif": "B21796925", "address": "Calle cortina del muelle otr 11, 29015 MALAGA (Málaga)"},
        "likes": {"live": likes_client.CONNECTION_STATE["live"], "error": likes_client.CONNECTION_STATE["last_error"]},
        "emailConfigured": emailer.is_configured(),
        "senderEmail": os.environ.get("SENDER_EMAIL", ""),
        "stripeMode": stripe_mode,
        "stripeConfigured": bool(stripe_key),
        "stripePublishableKey": cfg.get("stripePublishableKey") or "",
        "stripeWebhookConfigured": bool((cfg.get("stripeWebhookSecret") or "").strip() or os.environ.get("STRIPE_WEBHOOK_SECRET", "")),
    }


@api.post("/email/test")
async def email_test(body: EmailTest, request: Request):
    await require_admin(request)
    if not emailer.is_configured():
        raise HTTPException(status_code=400, detail="Email no configurado. Añade tu RESEND_API_KEY.")
    html = emailer.base_template("Email de prueba",
        "Este es un correo de prueba enviado desde tu CRM Goroky Telecom. "
        "Si lo recibes, la integracion de email funciona correctamente.")
    try:
        res = await emailer.send_email(body.email, "Prueba de email - Goroky Telecom", html)
        return {"ok": True, "id": res.get("id") if isinstance(res, dict) else None}
    except Exception as e:  # noqa
        raise HTTPException(status_code=500, detail=f"Error al enviar: {e}")


@api.post("/invoices/{invoice_id}/email")
async def email_invoice(invoice_id: str, request: Request):
    from bson import ObjectId
    user = await current_user(request)
    if not emailer.is_configured():
        raise HTTPException(status_code=400, detail="Email no configurado. Anade tu RESEND_API_KEY.")
    try:
        inv = await db.invoices.find_one({"_id": ObjectId(invoice_id)})
    except Exception:
        inv = None
    if not inv:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    await assert_invoice_access(user, inv)
    to = inv.get("customerEmail")
    if not to:
        raise HTTPException(status_code=400, detail="El cliente no tiene email")
    pdf_bytes = generate_invoice_pdf(inv)
    html = emailer.base_template(
        f"Factura {inv['invoiceNumber']}",
        f"Hola {inv.get('customerName', '')},<br><br>Adjuntamos tu factura <b>{inv['invoiceNumber']}</b> "
        f"por importe de <b>{inv['total']:.2f} EUR</b> correspondiente al periodo {inv.get('period', '')}.<br><br>"
        "Gracias por confiar en Goroky Telecom.")
    try:
        await emailer.send_email(to, f"Tu factura {inv['invoiceNumber']} - Goroky Telecom", html,
                                 attachments=[{"filename": f"{inv['invoiceNumber']}.pdf", "content": list(pdf_bytes)}])
        await db.invoices.update_one({"_id": inv["_id"]}, {"$set": {"emailedAt": now_iso()}})
        return {"ok": True, "to": to}
    except Exception as e:  # noqa
        raise HTTPException(status_code=500, detail=f"Error al enviar: {e}")


# ------------------------- invoices CRUD (crear / editar / eliminar) -------------------------
def _invoice_totals(items):
    total = round(sum(float(i.get("amount", 0) or 0) for i in items), 2)
    subtotal = round(total / 1.21, 2)
    tax = round(total - subtotal, 2)
    return total, subtotal, tax


async def _consumption_for(fiscalId, line_numbers):
    """Consumo (llamadas/SMS/GB) de las líneas indicadas del cliente para adjuntarlo a la factura."""
    if not line_numbers:
        return []
    lines = await db.lines.find({"fiscalId": fiscalId, "lineNumber": {"$in": line_numbers}}).to_list(50)
    return [_line_usage(l) for l in lines]


@api.post("/invoices")
async def create_invoice(body: InvoiceCreateBody, request: Request):
    """Crea una factura manual con conceptos libres (llamadas, costes extra, cuota…) y consumo por línea."""
    await require_perm(request, "billing.manage")
    customer = await db.customers.find_one({"fiscalId": body.fiscalId})
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    items = [i.model_dump() for i in body.items]
    if not items:
        raise HTTPException(status_code=400, detail="Añade al menos un concepto")
    total, subtotal, tax = _invoice_totals(items)
    if total <= 0:
        raise HTTPException(status_code=400, detail="El total de la factura debe ser mayor que 0 €")
    number = await _next_invoice_number()
    ba = customer.get("billingAddress", {}) or {}
    address = f"{ba.get('street', '')} {ba.get('streetNumber', '')}, {ba.get('postalCode', '')} {ba.get('cityName', '')} ({ba.get('provinceName', '')})".strip()
    now = datetime.now(timezone.utc)
    consumption = await _consumption_for(body.fiscalId, body.lineNumbers or [])
    inv = {
        "invoiceNumber": number, "fiscalId": body.fiscalId,
        "customerName": f"{customer['name']} {customer.get('firstSurname', '')}".strip().upper(),
        "customerEmail": customer.get("email"), "customerAddress": address,
        "items": items, "subtotal": subtotal, "tax": tax, "total": total,
        "status": body.status, "date": now.isoformat(),
        "period": body.period or _period_label(now),
        "dueDate": (now + timedelta(days=30)).isoformat(),
        "paymentMethod": customer.get("paymentMethod", "NO"),
        "consumption": consumption, "lineNumbers": body.lineNumbers or [],
        "kind": "manual", "createdManually": True,
    }
    res = await db.invoices.insert_one(inv)
    inv["_id"] = res.inserted_id
    if body.sendEmail:
        await _email_invoice(inv)
    await log_event("billing", "info", f"Factura manual {number} creada · {body.fiscalId}", {"fiscalId": body.fiscalId})
    return clean(inv)


@api.post("/invoices/{invoice_id}/update")
async def update_invoice(invoice_id: str, body: InvoiceUpdateBody, request: Request):
    """Edita una factura NO pagada: conceptos, periodo, consumo, método de pago."""
    from bson import ObjectId
    await require_perm(request, "billing.manage")
    try:
        inv = await db.invoices.find_one({"_id": ObjectId(invoice_id)})
    except Exception:
        inv = None
    if not inv:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if inv.get("status") == "paid":
        raise HTTPException(status_code=400, detail="No se puede editar una factura ya pagada")
    updates = {}
    if body.items is not None:
        items = [i.model_dump() for i in body.items]
        if not items:
            raise HTTPException(status_code=400, detail="La factura debe tener al menos un concepto")
        total, subtotal, tax = _invoice_totals(items)
        if total <= 0:
            raise HTTPException(status_code=400, detail="El total de la factura debe ser mayor que 0 €")
        updates.update({"items": items, "total": total, "subtotal": subtotal, "tax": tax})
    if body.lineNumbers is not None:
        updates["lineNumbers"] = body.lineNumbers
        updates["consumption"] = await _consumption_for(inv["fiscalId"], body.lineNumbers)
    if body.period is not None:
        updates["period"] = body.period
    if body.paymentMethod is not None:
        updates["paymentMethod"] = body.paymentMethod
    if body.status is not None and body.status in ("pending", "paid"):
        updates["status"] = body.status
    if updates:
        await db.invoices.update_one({"_id": inv["_id"]}, {"$set": updates})
    inv = await db.invoices.find_one({"_id": inv["_id"]})
    if body.sendEmail:
        await _email_invoice(inv)
    await log_event("billing", "info", f"Factura {inv['invoiceNumber']} editada · {inv['fiscalId']}", {"fiscalId": inv["fiscalId"]})
    return clean(inv)


@api.delete("/invoices/{invoice_id}")
@api.post("/invoices/{invoice_id}/delete")
async def delete_invoice(invoice_id: str, request: Request):
    """Elimina una factura NO pagada. (Las pagadas no se pueden borrar por trazabilidad contable.)"""
    from bson import ObjectId
    await require_perm(request, "billing.manage")
    try:
        inv = await db.invoices.find_one({"_id": ObjectId(invoice_id)})
    except Exception:
        inv = None
    if not inv:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if inv.get("status") == "paid":
        raise HTTPException(status_code=400, detail="No se puede eliminar una factura ya pagada")
    await db.invoices.delete_one({"_id": inv["_id"]})
    await log_event("billing", "info", f"Factura {inv['invoiceNumber']} eliminada · {inv['fiscalId']}", {"fiscalId": inv["fiscalId"]})
    return {"ok": True, "deleted": inv["invoiceNumber"]}


class BulkPaidBody(BaseModel):
    ids: List[str]


@api.post("/invoices/mark-paid-bulk")
async def mark_invoices_paid_bulk(body: BulkPaidBody, request: Request):
    """Marca varias facturas como pagadas manualmente de una vez."""
    from bson import ObjectId
    user = await require_perm(request, "billing.manage")
    oids = []
    for i in body.ids[:2000]:
        try:
            oids.append(ObjectId(i))
        except Exception:  # noqa
            pass
    if not oids:
        raise HTTPException(status_code=400, detail="No hay facturas seleccionadas")
    invs = await db.invoices.find({"_id": {"$in": oids}, "status": {"$ne": "paid"}}, {"invoiceNumber": 1}).to_list(2000)
    res = await db.invoices.update_many({"_id": {"$in": [i["_id"] for i in invs]}, "status": {"$ne": "paid"}}, {"$set": {
        "status": "paid", "paidManually": True, "paidAt": now_iso(), "paidBy": user.get("email")}})
    await log_event("billing", "success", f"{res.modified_count} facturas marcadas como pagadas manualmente por {user.get('email')}",
                    {"invoices": [i["invoiceNumber"] for i in invs][:200]})
    return {"ok": True, "updated": res.modified_count, "alreadyPaid": len(oids) - len(invs)}


@api.post("/invoices/{invoice_id}/mark-paid")
async def mark_invoice_paid(invoice_id: str, request: Request):
    """Marca una factura como pagada manualmente (cobro por otro medio: efectivo, transferencia, etc.)."""
    from bson import ObjectId
    user = await require_perm(request, "billing.manage")
    try:
        inv = await db.invoices.find_one({"_id": ObjectId(invoice_id)})
    except Exception:
        inv = None
    if not inv:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if inv.get("status") == "paid":
        return {"ok": True, "alreadyPaid": True}
    await db.invoices.update_one({"_id": inv["_id"]}, {"$set": {
        "status": "paid", "paidManually": True, "paidAt": now_iso(), "paidBy": user.get("email")}})
    await log_event("billing", "success",
                    f"Factura {inv['invoiceNumber']} marcada como pagada manualmente · {inv['fiscalId']}",
                    {"fiscalId": inv["fiscalId"]})
    inv = await db.invoices.find_one({"_id": inv["_id"]})
    return clean(inv)


@api.post("/invoices/{invoice_id}/charge")
async def charge_invoice_now(invoice_id: str, request: Request):
    """Reintenta el cobro de una factura concreta al instante con la tarjeta guardada del cliente."""
    from bson import ObjectId
    await require_perm(request, "billing.manage")
    try:
        inv = await db.invoices.find_one({"_id": ObjectId(invoice_id)})
    except Exception:
        inv = None
    if not inv:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if inv.get("status") == "paid":
        raise HTTPException(status_code=400, detail="La factura ya está pagada")
    if inv.get("chargeStatus") in ("processing", "charging"):
        raise HTTPException(status_code=400, detail="Esta factura ya tiene un cobro en curso (SEPA en proceso). No se vuelve a cobrar.")
    if inv.get("refunded"):
        raise HTTPException(status_code=400, detail="Esta factura fue reembolsada en Stripe. Para evitar errores no se vuelve a cobrar automáticamente.")
    customer = await db.customers.find_one({"fiscalId": inv["fiscalId"]})
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    await _stripe_apply()
    cid, pm = await _get_saved_pm(customer)
    if not (cid and pm):
        raise HTTPException(status_code=400,
            detail="El cliente no tiene una tarjeta guardada. Envíale el enlace de tarjeta primero.")
    attempts = int(inv.get("chargeAttempts", 0)) + 1
    pm_types = await _pm_types_of(pm)
    try:
        st = await _charge_invoice_once(inv, cid, pm, pm_types,
            f"Cobro manual · {inv.get('period', '')} · {inv['invoiceNumber']}",
            {"fiscalId": inv["fiscalId"], "kind": "manual_charge"}, {"chargeAttempts": attempts})
        if st == "locked":
            raise HTTPException(status_code=400, detail="Esta factura ya se está cobrando. No se vuelve a cobrar.")
        if st == "processing":
            inv = await db.invoices.find_one({"_id": inv["_id"]})
            return {"ok": True, "status": "processing", "invoice": clean(inv)}
        if st == "paid":
            await log_event("billing", "success",
                            f"Cobro manual correcto · {inv['invoiceNumber']} · {inv['total']:.2f} € · {inv['fiscalId']}",
                            {"fiscalId": inv["fiscalId"]})
            inv = await db.invoices.find_one({"_id": inv["_id"]})
            return {"ok": True, "status": "paid", "invoice": clean(inv)}
        raise Exception("cobro rechazado")
    except stripe.error.CardError as e:  # noqa
        raise HTTPException(status_code=402, detail=f"Tarjeta rechazada: {e.user_message or str(e)}")
    except HTTPException:
        raise
    except Exception as e:  # noqa
        raise HTTPException(status_code=402, detail=f"No se pudo cobrar: {str(e)[:120]}")






# ------------------------- eSIM & acciones de SIM/línea -------------------------
@api.get("/lines/{lineNumber}/esim")
async def get_esim(lineNumber: str, request: Request):
    user = await current_user(request)
    line = await db.lines.find_one({"lineNumber": lineNumber})
    if not line:
        raise HTTPException(status_code=404, detail="Línea no encontrada")
    if user.get("role") == "client" and line["fiscalId"] != user.get("fiscalId"):
        raise HTTPException(status_code=403, detail="No autorizado")
    if not line.get("eSim"):
        raise HTTPException(status_code=400, detail="Esta línea no es eSIM")
    return line.get("esimData") or likes_client.esim_data(line["icc"])


@api.post("/lines/{lineNumber}/sim-duplicate")
async def sim_duplicate(lineNumber: str, request: Request):
    await require_admin(request)
    line = await db.lines.find_one({"lineNumber": lineNumber})
    if not line:
        raise HTTPException(status_code=404, detail="Línea no encontrada")
    is_esim = bool(line.get("eSim"))
    likes_sync = None
    new_icc = None
    if await asyncio.to_thread(likes_client.get_token):
        data, err = await asyncio.to_thread(
            likes_client.change_sim_remote,
            lineNumber, esim=is_esim, esim_email=line.get("eSimEmail"), reason="Others")
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes changeSim %s: %s", lineNumber, err)
        else:
            # tras el cambio, refrescar la SIM real desde Likes
            info = await asyncio.to_thread(likes_client.get_line_info, lineNumber)
            if info and info.get("icc"):
                new_icc = info["icc"]
    if not new_icc:
        import random
        new_icc = "8934" + str(random.randint(10**15, 10**16 - 1))
    upd = {"icc": new_icc}
    if is_esim:
        upd["esimData"] = likes_client.esim_data(new_icc)
    await db.lines.update_one({"lineNumber": lineNumber}, {"$set": upd})
    return {"ok": True, "icc": new_icc, "likesSync": likes_sync}


@api.put("/lines/{lineNumber}/spn")
async def set_spn(lineNumber: str, body: SpnUpdate, request: Request):
    await require_admin(request)
    r = await db.lines.update_one({"lineNumber": lineNumber}, {"$set": {"spn": body.spn}})
    if r.matched_count == 0:
        raise HTTPException(status_code=404, detail="Línea no encontrada")
    likes_sync = None
    if await asyncio.to_thread(likes_client.get_token):
        _d, err = await asyncio.to_thread(likes_client.set_spn_remote, lineNumber, body.spn)
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes spn %s: %s", lineNumber, err)
    return {"ok": True, "spn": body.spn, "likesSync": likes_sync}


@api.get("/lines/{lineNumber}/sim")
async def sim_info(lineNumber: str, request: Request):
    user = await current_user(request)
    line = await db.lines.find_one({"lineNumber": lineNumber})
    if not line:
        raise HTTPException(status_code=404, detail="Línea no encontrada")
    if user.get("role") == "client" and line["fiscalId"] != user.get("fiscalId"):
        raise HTTPException(status_code=403, detail="No autorizado")
    line = await _refresh_line_live(line)
    icc = line.get("icc") or ""
    p = line.get("pins") or {"pin": "3736", "puk": "08792901", "pin2": "5678", "puk2": "12345678"}
    imsi = line.get("imsi") or ("21407" + icc[-10:] if icc else "")
    return {"icc": icc, "imsi": imsi, "pin": p.get("pin"), "pin2": p.get("pin2", ""),
            "puk": p.get("puk"), "puk2": p.get("puk2", ""), "eSim": line.get("eSim", False),
            "spn": line.get("spn", "GOROKY")}


@api.put("/lines/{lineNumber}/credit-limit")
async def set_credit_limit(lineNumber: str, body: CreditLimitBody, request: Request):
    await require_admin(request)
    r = await db.lines.update_one({"lineNumber": lineNumber},
                                  {"$set": {"creditLimit": body.creditLimit, "spendLimit": body.creditLimit}})
    if r.matched_count == 0:
        raise HTTPException(status_code=404, detail="Línea no encontrada")
    likes_sync = None
    if await asyncio.to_thread(likes_client.get_token):
        _d, err = await asyncio.to_thread(likes_client.set_credit_limit_remote, lineNumber, body.creditLimit)
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes credit-limit %s: %s", lineNumber, err)
    return {"ok": True, "creditLimit": body.creditLimit, "likesSync": likes_sync}


# ------------------------- suscripciones avanzadas -------------------------
@api.post("/subscriptions/change-titular")
async def change_titular(body: ChangeTitular, request: Request):
    await require_admin(request)
    sub = await db.subscriptions.find_one({"subscriptionId": body.subscriptionId})
    if not sub:
        raise HTTPException(status_code=404, detail="Suscripción no encontrada")
    newc = await db.customers.find_one({"fiscalId": body.newFiscalId})
    if not newc:
        raise HTTPException(status_code=404, detail="Nuevo titular no encontrado")
    line_numbers = [p.get("lineNumber") for p in sub.get("products", []) if p.get("lineNumber")]
    likes_sync = None
    if await asyncio.to_thread(likes_client.get_token):
        _d, err = await asyncio.to_thread(
            likes_client.change_titular_remote,
            [body.subscriptionId], sub.get("fiscalId"), body.newFiscalId)
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes changeTitular sub %s: %s", body.subscriptionId, err)
    await db.subscriptions.update_one({"subscriptionId": body.subscriptionId}, {"$set": {"fiscalId": body.newFiscalId}})
    if line_numbers:
        await db.lines.update_many({"lineNumber": {"$in": line_numbers}}, {"$set": {"fiscalId": body.newFiscalId}})
    return {"ok": True, "newFiscalId": body.newFiscalId, "likesSync": likes_sync}


@api.get("/subscriptions/{subscriptionId}/optional-products")
async def compatible_optionals(subscriptionId: str, request: Request):
    await current_user(request)
    sub = await db.subscriptions.find_one({"subscriptionId": subscriptionId})
    if not sub:
        raise HTTPException(status_code=404, detail="Suscripción no encontrada")
    fam = sub.get("family")
    opts = await db.tariffs.find({"type": "Optional", "family": fam, "active": True}).to_list(100)
    return [clean(o) for o in opts]


@api.post("/subscriptions/add-optional")
async def add_optional(body: OptionalProductBody, request: Request):
    await require_admin(request)
    sub = await db.subscriptions.find_one({"subscriptionId": body.subscriptionId})
    if not sub:
        raise HTTPException(status_code=404, detail="Suscripción no encontrada")
    prod = await _get_tariff(body.productId)
    if not prod:
        raise HTTPException(status_code=400, detail="Producto no válido")
    products = sub.get("products", [])
    if any(p.get("productId") == body.productId for p in products):
        raise HTTPException(status_code=400, detail="El producto ya está en la suscripción")
    products.append({"productId": prod["productId"], "productName": prod["productName"],
                     "family": prod["family"], "type": "Optional", "status": "ACTIVE",
                     "lineNumber": products[0].get("lineNumber") if products else None,
                     "price": prod["price"], "finalPrice": round(prod["price"] * 1.21, 2)})
    ln = products[0].get("lineNumber") if products else None
    likes_sync = None
    if await asyncio.to_thread(likes_client.get_token):
        likes_pid = prod.get("likesProductId") or prod["productId"]
        _d, err = await asyncio.to_thread(
            likes_client.add_optional_remote,
            body.subscriptionId, sub.get("fiscalId"), likes_pid, prod["family"], line_number=ln)
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes addOptional %s: %s", body.subscriptionId, err)
    await db.subscriptions.update_one({"subscriptionId": body.subscriptionId}, {"$set": {"products": products}})
    return {"ok": True, "productName": prod["productName"], "likesSync": likes_sync}


@api.post("/subscriptions/terminate-optional")
async def terminate_optional(body: OptionalProductBody, request: Request):
    await require_admin(request)
    sub = await db.subscriptions.find_one({"subscriptionId": body.subscriptionId})
    if not sub:
        raise HTTPException(status_code=404, detail="Suscripción no encontrada")
    target = next((p for p in sub.get("products", [])
                   if p.get("productId") == body.productId and p.get("type") == "Optional"), None)
    likes_sync = None
    if target and await asyncio.to_thread(likes_client.get_token):
        likes_pid = target.get("likesProductId") or body.productId
        _d, err = await asyncio.to_thread(
            likes_client.terminate_optional_remote,
            body.subscriptionId, sub.get("fiscalId"), likes_pid,
            target.get("family") or sub.get("family"), line_number=target.get("lineNumber"))
        likes_sync = {"synced": err is None, "error": err}
        if err:
            logger.warning("Likes terminateOptional %s: %s", body.subscriptionId, err)
    products = [p for p in sub.get("products", []) if not (p.get("productId") == body.productId and p.get("type") == "Optional")]
    await db.subscriptions.update_one({"subscriptionId": body.subscriptionId}, {"$set": {"products": products}})
    return {"ok": True, "likesSync": likes_sync}


# ------------------------- instalaciones -------------------------
@api.get("/installations")
async def list_installations(request: Request):
    await require_admin(request)
    items = await db.installations.find().sort("created", -1).to_list(300)
    return [clean(i) for i in items]


@api.get("/installations/{installation_id}")
async def get_installation(installation_id: str, request: Request):
    await require_admin(request)
    inst = await db.installations.find_one({"installationId": installation_id})
    if not inst:
        raise HTTPException(status_code=404, detail="Instalación no encontrada")
    # citas disponibles (mock)
    now = datetime.now(timezone.utc)
    slots = []
    for d in range(1, 6):
        day = now + timedelta(days=d)
        for h in ["09:00-11:00", "11:00-13:00", "16:00-18:00"]:
            slots.append({"date": day.strftime("%Y-%m-%d"), "slot": h})
    inst = clean(inst)
    inst["availableAppointments"] = slots
    return inst


@api.post("/installations/{installation_id}/appointment")
async def set_appointment(installation_id: str, body: dict, request: Request):
    await require_admin(request)
    r = await db.installations.update_one({"installationId": installation_id},
        {"$set": {"appointment": body, "status": "SCHEDULED"}})
    if r.matched_count == 0:
        raise HTTPException(status_code=404, detail="Instalación no encontrada")
    return {"ok": True, "appointment": body}


@api.post("/installations/{installation_id}/cancel")
async def cancel_installation(installation_id: str, body: CancelBody, request: Request):
    await require_admin(request)
    r = await db.installations.update_one({"installationId": installation_id},
        {"$set": {"status": "CANCELLED", "cancelReason": body.reason}})
    if r.matched_count == 0:
        raise HTTPException(status_code=404, detail="Instalación no encontrada")
    return {"ok": True}


# ------------------------- portabilidades -------------------------
@api.get("/portabilities")
async def list_portabilities(request: Request):
    await require_admin(request)
    items = await db.portabilities.find().sort("created", -1).to_list(300)
    return [clean(p) for p in items]


@api.post("/portabilities/{portability_id}/cancel")
async def cancel_portability(portability_id: str, body: CancelBody, request: Request):
    await require_admin(request)
    port = await db.portabilities.find_one({"portabilityId": portability_id})
    if not port:
        raise HTTPException(status_code=404, detail="Portabilidad no encontrada")
    if port.get("type") != "IN":
        raise HTTPException(status_code=400, detail="Solo se pueden cancelar portabilidades entrantes")
    await db.portabilities.update_one({"portabilityId": portability_id},
        {"$set": {"status": "CANCELLED", "cancelReason": body.reason}})
    return {"ok": True}


# ------------------------- recursos de marca -------------------------
@api.get("/resources")
async def list_resources(request: Request):
    await require_admin(request)
    return await asyncio.to_thread(likes_client.get_brand_resources)


@api.get("/resources/download")
async def download_resource(path: str, name: str, request: Request):
    await require_admin(request)
    # En real: GET /getBrandResources devuelve una presigned URL. Mock: CSV generado.
    content = f"# Recurso Goroky (demo)\n# path: {path}\n# archivo: {name}\nfecha,concepto,importe\n2026-06-01,Cuota mayorista,-1250.00\n2026-06-15,Comisiones,340.50\n"
    return StreamingResponse(io.BytesIO(content.encode()), media_type="text/csv",
                             headers={"Content-Disposition": f"attachment; filename={name}"})


# ------------------------- documentación del cliente -------------------------
@api.get("/customers/{fiscalId}/documents")
async def list_documents(fiscalId: str, request: Request):
    await require_admin(request)
    docs = await db.customer_documents.find({"fiscalId": fiscalId}).to_list(50)
    return [{"id": str(d["_id"]), "type": d["type"], "filename": d["filename"],
             "uploadedAt": d["uploadedAt"], "source": d.get("source", "manual")} for d in docs]


@api.get("/customers/{fiscalId}/documents/{doc_id}/download")
async def download_customer_document(fiscalId: str, doc_id: str, request: Request):
    await require_admin(request)
    d = await db.customer_documents.find_one({"_id": _OID(doc_id), "fiscalId": fiscalId})
    if not d:
        raise HTTPException(status_code=404, detail="Documento no encontrado")
    raw = base64.b64decode(d.get("content") or "")
    fname = d.get("filename", "documento")
    media = "application/pdf" if fname.lower().endswith(".pdf") else "application/octet-stream"
    return StreamingResponse(io.BytesIO(raw), media_type=media,
                             headers={"Content-Disposition": f'inline; filename="{fname}"'})


@api.post("/customers/{fiscalId}/documents")
async def upload_document(fiscalId: str, body: DocUpload, request: Request):
    await require_admin(request)
    cust = await db.customers.find_one({"fiscalId": fiscalId})
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    doc = {"fiscalId": fiscalId, "type": body.type, "filename": body.filename,
           "content": body.contentBase64, "uploadedAt": now_iso()}
    res = await db.customer_documents.insert_one(doc)
    # En real: PUT del binario a la uploadURL devuelta por Likes.
    return {"id": str(res.inserted_id), "type": body.type, "filename": body.filename, "uploadedAt": doc["uploadedAt"]}


@api.post("/coverage/address")
async def coverage_address(body: AddressSearch, request: Request):
    await current_user(request)
    return await asyncio.to_thread(likes_client.search_address, body.label)


@api.post("/orders/{order_id}/send-tracking")
async def send_order_tracking(order_id: str, request: Request):
    await require_admin(request)
    order = await db.orders.find_one({"orderId": order_id})
    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    cust = await db.customers.find_one({"fiscalId": order["fiscalId"]})
    to = cust.get("email") if cust else None
    if not emailer.is_configured():
        raise HTTPException(status_code=400, detail="Email no configurado. Añade tu RESEND_API_KEY.")
    if not to:
        raise HTTPException(status_code=400, detail="El cliente no tiene email")
    html = emailer.base_template("Seguimiento de tu pedido",
        f"Hola {order.get('customerName', '')},<br><br>Tu pedido de <b>{order.get('productName', '')}</b> "
        f"para la línea <b>{order.get('lineNumber', '')}</b> está en estado <b>{order.get('status', '')}</b>.<br><br>"
        "Te avisaremos de cualquier novedad. Gracias por confiar en Goroky Telecom.")
    await emailer.send_email(to, "Seguimiento de tu pedido - Goroky Telecom", html)
    return {"ok": True, "to": to}


# ------------------------- portal público de contratación -------------------------
from bson import ObjectId as _OID


async def _save_file(kind, data_url, owner):
    if not data_url:
        return None
    res = await db.files.insert_one({"kind": kind, "dataUrl": data_url,
                                     "owner": owner, "createdAt": now_iso()})
    return str(res.inserted_id)


DEFAULT_SITE_CONTENT = {
    "brandName": "GoRoky",
    "heroBanners": [],   # [{url, link, active}] carrusel de banners del inicio
    "partners": [],      # [{name, logo, active}] logos de red/partners (footer)
    "hero": {
        "badge": "Promo portabilidad",
        "title": "Móvil y fibra que se adaptan",
        "titleHighlight": "a ti",
        "subtitle": "Cámbiate a roky móvil y conserva tu número gratis. Tarifas claras, cobertura nacional y alta 100% online en minutos.",
        "ctaPrimary": "Ver tarifas",
        "ctaSecondary": "Comprobar fibra",
    },
    "plans": {
        "eyebrow": "Tarifas GoRoky",
        "title": "Elige tu tarifa y contrata en minutos",
    },
    "coverage": {
        "eyebrow": "Fibra óptica",
        "title": "¿Llega la fibra a tu casa?",
        "description": "Comprueba la cobertura real de fibra en tu dirección antes de contratar. Disponible en las principales ciudades de España.",
    },
    "trust": [
        {"icon": "Repeat", "title": "Portabilidad gratis", "desc": "Conserva tu número sin coste ni cortes."},
        {"icon": "Zap", "title": "Alta 100% online", "desc": "Firma digital y activación en minutos."},
        {"icon": "Smartphone", "title": "App GoRoky", "desc": "Controla tu consumo y facturas desde el móvil."},
        {"icon": "Headphones", "title": "Atención cercana", "desc": "Soporte real, sin robots que no resuelven."},
    ],
    "cities": ["Madrid", "Barcelona", "Valencia", "Alicante", "Granada", "Málaga",
               "Fuengirola", "Benidorm", "Marbella", "Cádiz", "Cáceres", "Segovia", "Tarancón", "Cuenca"],
    "footer": {
        "description": "GoRoky (soyroky · roky móvil) es tu operador de móvil y fibra. Portabilidad gratis y alta 100% online con cobertura en las principales ciudades de España.",
        "company": "TRAMILEX GLOBAL SERVICE SL · B21796925",
    },
    "legal": {
        "privacy": (
            "POLÍTICA DE PRIVACIDAD\n\n"
            "En GoRoky (marca comercial de TRAMILEX GLOBAL SERVICE SL, CIF B21796925) nos tomamos muy en serio la protección de tus datos personales.\n\n"
            "1. Responsable del tratamiento\n"
            "TRAMILEX GLOBAL SERVICE SL (roky móvil), con CIF B21796925. Correo de contacto: privacidad@rokymovil.com.\n\n"
            "2. Datos que recopilamos\n"
            "Datos identificativos (nombre, apellidos, documento de identidad), de contacto (email, teléfono), de facturación (dirección, IBAN) y de uso del servicio (consumos, líneas contratadas).\n\n"
            "3. Finalidad\n"
            "Gestionar el alta y la prestación de los servicios de telecomunicaciones contratados, la facturación, la atención al cliente y el cumplimiento de obligaciones legales.\n\n"
            "4. Legitimación\n"
            "Ejecución del contrato, cumplimiento de obligaciones legales y, en su caso, tu consentimiento.\n\n"
            "5. Conservación\n"
            "Conservaremos tus datos mientras dure la relación contractual y, posteriormente, durante los plazos legalmente exigidos.\n\n"
            "6. Cesiones\n"
            "Tus datos podrán comunicarse al operador de red mayorista (Likes Telecom) para la activación y portabilidad de las líneas, así como a las administraciones públicas cuando la ley lo exija.\n\n"
            "7. Tus derechos\n"
            "Puedes ejercer tus derechos de acceso, rectificación, supresión, oposición, limitación y portabilidad escribiendo a privacidad@rokymovil.com."
        ),
        "terms": (
            "TÉRMINOS Y CONDICIONES\n\n"
            "Los presentes términos regulan la contratación de los servicios de telecomunicaciones ofrecidos por GoRoky (marca comercial de TRAMILEX GLOBAL SERVICE SL, CIF B21796925).\n\n"
            "1. Objeto\n"
            "La prestación de servicios de telefonía móvil y fibra, así como la portabilidad de líneas, en las condiciones publicadas en cada tarifa.\n\n"
            "2. Contratación\n"
            "El alta se realiza de forma online con firma digital. El cliente declara que los datos facilitados son veraces y que es el titular del documento de identidad aportado.\n\n"
            "3. Precios y facturación\n"
            "Los precios incluyen los impuestos aplicables. No se cobra cuota de alta; en la primera factura se repercute únicamente el envío de la SIM y la parte proporcional de la tarifa hasta el día de facturación. Las cuotas siguientes se facturan de forma mensual.\n\n"
            "4. Portabilidad\n"
            "La portabilidad del número es gratuita y se tramita con el operador donante indicado por el cliente.\n\n"
            "5. Duración y baja\n"
            "El contrato no tiene permanencia salvo que se indique expresamente en la tarifa. El cliente puede solicitar la baja en cualquier momento.\n\n"
            "6. Legislación aplicable\n"
            "Estas condiciones se rigen por la legislación española. Para cualquier controversia, las partes se someten a los juzgados y tribunales que correspondan conforme a derecho."
        ),
    },
}


async def get_site_content():
    doc = await db.site_content.find_one({"_id": "home"})
    if not doc:
        return dict(DEFAULT_SITE_CONTENT)
    doc.pop("_id", None)
    # merge superficial con defaults para nuevas claves
    merged = dict(DEFAULT_SITE_CONTENT)
    merged.update(doc)
    return merged


class SiteContentBody(BaseModel):
    content: dict


@api.get("/public/site-content")
async def public_site_content():
    return await get_site_content()


@api.get("/admin/site-content")
async def admin_site_content_get(request: Request):
    await require_admin(request)
    return await get_site_content()


@api.put("/admin/site-content")
async def admin_site_content_put(body: SiteContentBody, request: Request):
    await require_admin(request)
    await db.site_content.update_one({"_id": "home"}, {"$set": body.content}, upsert=True)
    await log_event("system", "info", "Contenido de la web pública actualizado")
    return await get_site_content()


class BannerUploadBody(BaseModel):
    imageData: str   # data URL (base64)


@api.post("/admin/site-content/upload-banner")
async def admin_site_content_upload_banner(body: BannerUploadBody, request: Request):
    """Sube una imagen de banner del inicio y devuelve su URL pública (se sirve vía promo-image)."""
    await require_admin(request)
    if not body.imageData or not body.imageData.startswith("data:"):
        raise HTTPException(status_code=400, detail="Imagen no válida")
    fid = await _save_file("promo", body.imageData, "site")
    return {"url": f"/api/public/promo-image/{fid}"}


@api.get("/public/catalog")
async def public_catalog():
    items = await db.tariffs.find({"active": True, "type": "Main",
                                   "storefront": {"$ne": False}}).sort("price", 1).to_list(500)
    order = ["Mobile", "Fiber", "M2M", "PBX", "TV", "Satellite", "Bonos", "Paquetes"]
    out = {k: [] for k in order}
    for t in items:
        fam = t.get("family") or "Mobile"
        out.setdefault(fam, [])
        out[fam].append(clean(t))
    # solo devolver familias con productos, respetando el orden
    return {k: v for k, v in out.items() if v}


@api.get("/public/products/{product_id}")
async def public_product(product_id: str):
    t = await db.tariffs.find_one({"productId": product_id, "active": True, "storefront": {"$ne": False}})
    if not t:
        raise HTTPException(status_code=404, detail="Producto no disponible")
    return clean(t)


@api.post("/public/applications")
async def create_application(body: ApplicationCreate):
    body.fiscalId = _norm_fiscal(body.fiscalId)
    if getattr(body, "currentHolderFiscalId", None):
        body.currentHolderFiscalId = _norm_fiscal(body.currentHolderFiscalId)
    if not body.acceptedTerms:
        raise HTTPException(status_code=400, detail="Debes aceptar los términos y condiciones")
    product = await _get_tariff(body.productId)
    if not product:
        raise HTTPException(status_code=400, detail="Producto no válido")
    if not (body.province or "").strip():
        raise HTTPException(status_code=400, detail="La provincia es obligatoria")
    is_port = body.lineType in ("portability", "portability_prepaid")
    if is_port and (not body.donorOperatorId or not body.portMsisdn):
        raise HTTPException(status_code=400, detail="Para portar tu número indica el operador actual y el número a portar")
    token = _secrets.token_urlsafe(24)
    contract_code = "GRK-" + _secrets.token_hex(4).upper()
    front = await _save_file("doc_front", body.docFront, body.fiscalId)
    back = await _save_file("doc_back", body.docBack, body.fiscalId)
    selfie = await _save_file("selfie", body.selfie, body.fiscalId)
    doc = {
        "token": token, "contractCode": contract_code, "status": "PENDING_SIGN",
        "productId": product["productId"], "productName": product["productName"],
        "family": product["family"], "price": product["price"],
        "docType": body.docType, "customerType": body.customerType, "fiscalId": body.fiscalId, "name": body.name,
        "firstSurname": body.firstSurname, "lastSurname": body.lastSurname, "dob": body.dob,
        "address": body.address, "city": body.city, "postalCode": body.postalCode,
        "province": body.province, "iban": body.iban, "bank": body.bank,
        "contactPhone": body.contactPhone, "email": body.email.lower(),
        "acceptedTerms": True, "fileIds": {"front": front, "back": back, "selfie": selfie},
        "paymentMethod": body.paymentMethod, "simType": body.simType, "simIcc": body.simIcc,
        "lineType": body.lineType, "portability": is_port,
        "portabilityType": ("prepaid" if body.lineType == "portability_prepaid" else "postpaid") if is_port else None,
        "donorOperatorId": body.donorOperatorId if is_port else None,
        "portMsisdn": body.portMsisdn if is_port else None,
        "portIcc": body.portIcc if is_port else None,
        "currentHolderName": body.currentHolderName if is_port else None,
        "currentHolderFiscalId": body.currentHolderFiscalId if is_port else None,
        "changeHolder": bool(body.changeHolder) if is_port else False,
        "coverage": body.coverage if product["family"] == "Fiber" else None,
        "paymentStatus": "pending", "reviewStatus": "PENDING_REVIEW",
        "createdAt": now_iso(),
    }
    await db.applications.insert_one(doc)
    if emailer.is_configured():
        try:
            link = f"{os.environ.get('FRONTEND_URL', '')}/firmar/{token}"
            html = emailer.base_template("Firma tu contrato",
                f"Hola {body.name},<br><br>Gracias por contratar <b>{product['productName']}</b>. "
                f"Para completar el alta, firma tu contrato (código <b>{contract_code}</b>) aquí:<br><br>"
                f"<a href='{link}' style='background:#0033ff;color:#fff;padding:10px 18px;border-radius:20px;text-decoration:none'>Firmar contrato</a>")
            await emailer.send_email(body.email, "Firma tu contrato - Goroky Telecom", html)
        except Exception:
            pass
    # Correo "contratación en curso" (recuérdale revisar SPAM para el enlace de firma)
    _spawn_bg(_send_contratacion_en_curso(body.email.lower(), body.name, product["productName"], likes_signature=False))
    return {"token": token, "contractCode": contract_code, "signUrl": f"/firmar/{token}"}


def _app_public_view(app_doc):
    return {"token": app_doc["token"], "contractCode": app_doc["contractCode"],
            "status": app_doc["status"], "productName": app_doc["productName"],
            "family": app_doc["family"], "price": app_doc["price"],
            "name": app_doc["name"], "fiscalId": app_doc["fiscalId"],
            "address": app_doc["address"], "city": app_doc["city"],
            "email": app_doc["email"], "signerName": app_doc.get("signerName"),
            "paymentMethod": app_doc.get("paymentMethod", "sepa"),
            "simType": app_doc.get("simType", "esim"),
            "lineType": app_doc.get("lineType", "new"),
            "portability": bool(app_doc.get("portability")),
            "portMsisdn": app_doc.get("portMsisdn"),
            "donorOperatorId": app_doc.get("donorOperatorId"),
            "paymentStatus": app_doc.get("paymentStatus", "pending"),
            "reviewStatus": app_doc.get("reviewStatus", "PENDING_REVIEW"),
            "rejectReason": app_doc.get("rejectReason", ""),
            "rejectLabel": app_doc.get("rejectLabel", ""),
            "rejectCategory": app_doc.get("rejectCategory", ""),
            "contactPhone": app_doc.get("contactPhone", ""),
            "iban": app_doc.get("iban", ""),
            "docs": {"front": bool((app_doc.get("fileIds") or {}).get("front")),
                     "back": bool((app_doc.get("fileIds") or {}).get("back")),
                     "selfie": bool((app_doc.get("fileIds") or {}).get("selfie"))}}


@api.post("/public/applications/{token}/resubmit")
async def resubmit_application(token: str, body: ResubmitBody):
    a = await db.applications.find_one({"token": token})
    if not a:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada")
    if a.get("reviewStatus") not in ("CHANGES_REQUESTED", "REJECTED"):
        raise HTTPException(status_code=400, detail="Esta solicitud no requiere correcciones")
    file_ids = dict(a.get("fileIds") or {})
    if body.docFront:
        file_ids["front"] = await _save_file("doc_front", body.docFront, a["fiscalId"])
    if body.docBack:
        file_ids["back"] = await _save_file("doc_back", body.docBack, a["fiscalId"])
    if body.selfie:
        file_ids["selfie"] = await _save_file("selfie", body.selfie, a["fiscalId"])
    upd = {"fileIds": file_ids, "reviewStatus": "PENDING_REVIEW", "resubmittedAt": now_iso()}
    if body.iban:
        upd["iban"] = body.iban
    if body.contactPhone:
        upd["contactPhone"] = body.contactPhone
    if body.email:
        upd["email"] = body.email.lower()
    await db.applications.update_one({"token": token},
        {"$set": upd, "$unset": {"rejectReason": "", "rejectCategory": "", "rejectLabel": ""}})
    await db.customers.update_one({"fiscalId": a["fiscalId"]}, {"$set": {"kyc.fileIds": file_ids}})
    order = await db.orders.find_one({"contractNumber": a.get("contractCode")})
    if order:
        await db.orders.update_one({"orderId": order["orderId"]}, {"$set": {"status": "PENDING_REVIEW"}})
    await log_event("order", "info",
                    f"Cliente reenvió documentación corregida · {a.get('name')} ({a.get('fiscalId')})")
    return {"ok": True, "reviewStatus": "PENDING_REVIEW"}


@api.get("/public/applications/{token}")
async def get_application(token: str):
    app_doc = await db.applications.find_one({"token": token})
    if not app_doc:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada")
    return _app_public_view(app_doc)


async def _app_to_contract(app_doc):
    is_port = bool(app_doc.get("portability"))
    donor = None
    if is_port and app_doc.get("donorOperatorId"):
        donor = next((d["Name"] for d in (await asyncio.to_thread(likes_client.get_donor_operators))
                      if d.get("Code") == app_doc["donorOperatorId"]), app_doc["donorOperatorId"])
    price = await _contract_price(app_doc.get("productId"), app_doc.get("price"))
    return {
        "contractNumber": app_doc["contractCode"], "date": app_doc.get("signedAt") or app_doc["createdAt"],
        "customerName": f"{app_doc['name']} {app_doc.get('firstSurname', '')}".strip().upper(),
        "fiscalId": app_doc["fiscalId"],
        "customerAddress": f"{app_doc['address']}, {app_doc['postalCode']} {app_doc['city']} ({app_doc.get('province', '')})".strip(),
        "customerEmail": app_doc["email"], "customerPhone": app_doc["contactPhone"],
        "productName": app_doc["productName"], "family": app_doc["family"],
        "lineNumber": app_doc.get("portMsisdn") or app_doc.get("lineNumber", "Pendiente de asignar"),
        "price": price,
        "portability": is_port, "donorOperator": donor,
        "portMsisdn": app_doc.get("portMsisdn"),
        "currentHolderName": app_doc.get("currentHolderName"),
        "currentHolderFiscalId": app_doc.get("currentHolderFiscalId"),
        "changeHolder": app_doc.get("changeHolder", False),
        "signed": app_doc["status"] in ("SIGNED", "COMPLETED"),
        "signerName": app_doc.get("signerName"), "signatureImage": app_doc.get("signatureImage"),
        "docLabel": {"DNI": "DNI", "NIE": "NIE", "PASSPORT": "PASAPORTE", "RED_CARD": "DOCUMENTO"}.get(app_doc.get("docType"), "NIF/CIF"),
        "nationality": app_doc.get("nationality", "España"),
        "shippingAddress": app_doc.get("shippingAddress") or f"{app_doc['address']}, {app_doc['postalCode']} {app_doc['city']} ({app_doc.get('province', '')})".strip(),
        "products": [{"number": app_doc.get("portMsisdn") or app_doc.get("lineNumber", ""),
                      "name": app_doc["productName"],
                      "permanence": app_doc.get("permanence", ""), "price": price}],
    }


@api.get("/public/applications/{token}/contract.pdf")
async def public_contract_pdf(token: str):
    app_doc = await db.applications.find_one({"token": token})
    if not app_doc:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada")
    tpl = await _get_contract_template()
    ct = await _app_to_contract(app_doc)
    pdf_bytes = generate_contract_pdf(ct, tpl)
    return StreamingResponse(io.BytesIO(pdf_bytes), media_type="application/pdf",
                             headers={"Content-Disposition": f"inline; filename={app_doc['contractCode']}.pdf"})


@api.post("/public/applications/{token}/sign")
async def sign_application(token: str, body: SignBody):
    app_doc = await db.applications.find_one({"token": token})
    if not app_doc:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada")
    if app_doc["status"] == "COMPLETED":
        return {"ok": True, "contractCode": app_doc["contractCode"], "already": True}
    if not body.signerName and not body.signatureImage:
        raise HTTPException(status_code=400, detail="Debes firmar o escribir tu nombre")
    sig_id = await _save_file("signature", body.signatureImage, app_doc["fiscalId"]) if body.signatureImage else None

    is_mobile = app_doc["family"] == "Mobile"
    sim_type = app_doc.get("simType", "esim")
    is_esim = is_mobile and sim_type == "esim"
    is_port = bool(app_doc.get("portability"))
    port_msisdn = app_doc.get("portMsisdn")
    # NO se inventa número de línea: en portabilidad se usa el número real a portar;
    # en alta nueva lo asigna Likes al aprobar el alta. Nada de datos ficticios.
    line_number = port_msisdn if (is_port and port_msisdn) else None
    product = await _get_tariff(app_doc["productId"])

    customer = await db.customers.find_one({"fiscalId": app_doc["fiscalId"]})
    kyc = {"docType": app_doc["docType"], "dob": app_doc.get("dob"),
           "iban": app_doc["iban"], "bank": app_doc.get("bank"),
           "fileIds": app_doc.get("fileIds", {}), "selfieId": app_doc.get("fileIds", {}).get("selfie"),
           "contractCode": app_doc["contractCode"], "signedAt": now_iso(),
           "signatureId": sig_id, "signerName": body.signerName, "applicationToken": token}
    if customer:
        await db.customers.update_one({"fiscalId": app_doc["fiscalId"]}, {"$set": {
            "kyc": kyc, "iban": app_doc["iban"], "contactPhone": app_doc["contactPhone"],
            "email": app_doc["email"],
            "billingAddress": {"street": app_doc["address"], "streetNumber": "",
                               "postalCode": app_doc["postalCode"], "cityName": app_doc["city"],
                               "provinceName": app_doc.get("province", "")}}})
    else:
        await db.customers.insert_one({
            "fiscalId": app_doc["fiscalId"], "customerType": app_doc.get("customerType", "Residential"),
            "fiscalIdType": app_doc.get("docType", "DNI"), "name": app_doc["name"],
            "firstSurname": app_doc.get("firstSurname", ""), "lastSurname": app_doc.get("lastSurname", ""),
            "email": app_doc["email"], "contactPhone": app_doc["contactPhone"],
            "iban": app_doc["iban"], "paymentMethod": "SEPA CORE",
            "billingAddress": {"street": app_doc["address"], "streetNumber": "",
                               "postalCode": app_doc["postalCode"], "cityName": app_doc["city"],
                               "provinceName": app_doc.get("province", "")},
            "kyc": kyc, "created": now_iso()})
    customer = await db.customers.find_one({"fiscalId": app_doc["fiscalId"]})

    invoice = await _create_invoice(customer, product, status="pending")
    donor_name = None
    if is_port and app_doc.get("donorOperatorId"):
        donor_name = next((d["Name"] for d in (await asyncio.to_thread(likes_client.get_donor_operators))
                           if d.get("Code") == app_doc["donorOperatorId"]), app_doc["donorOperatorId"])
    # Orden PENDIENTE DE APROBACIÓN. No se crea línea/SIM ni datos de red: el alta real
    # (nº de línea, ICC, PIN/PUK, SVAs, GB…) se crea y se trae de Likes al aprobar en el CRM.
    await db.orders.insert_one({"orderId": str(uuid.uuid4()), "fiscalId": app_doc["fiscalId"],
             "customerName": f"{app_doc['name']} {app_doc.get('firstSurname', '')}".strip(),
             "status": "PENDING_REVIEW", "channel": "WEB", "price": product["price"],
             "productName": product["productName"], "family": app_doc["family"],
             "productId": product["productId"],
             "lineNumber": line_number, "portability": is_port,
             "donorOperatorId": app_doc.get("donorOperatorId"), "donorOperator": donor_name,
             "portMsisdn": port_msisdn, "portIcc": app_doc.get("portIcc"),
             "simType": sim_type, "eSim": is_esim, "simIcc": app_doc.get("simIcc"),
             "portabilityType": app_doc.get("portabilityType"),
             "currentHolderName": app_doc.get("currentHolderName"),
             "currentHolderFiscalId": app_doc.get("currentHolderFiscalId"),
             "changeHolder": app_doc.get("changeHolder", False),
             "coverage": app_doc.get("coverage"),
             "invoiceNumber": invoice["invoiceNumber"], "invoiceId": str(invoice["_id"]),
             "contractNumber": app_doc["contractCode"], "signed": True, "signedAt": now_iso(),
             "created": now_iso()})

    # Registro de portabilidad (datos reales del solicitante; el estado se espeja de Likes al aprobar)
    if is_port:
        await db.portabilities.insert_one({
            "portabilityId": str(uuid.uuid4().int)[:12], "fiscalId": app_doc["fiscalId"],
            "lineNumber": port_msisdn, "type": "IN", "status": "PENDING_APPROVAL",
            "donorOperatorId": app_doc.get("donorOperatorId"), "donorOperator": donor_name,
            "icc": app_doc.get("portIcc"), "currentHolderName": app_doc.get("currentHolderName"),
            "currentHolderFiscalId": app_doc.get("currentHolderFiscalId"),
            "changeHolder": app_doc.get("changeHolder", False),
            "contractNumber": app_doc["contractCode"], "created": now_iso()})

    await db.applications.update_one({"token": token}, {"$set": {
        "status": "COMPLETED", "signerName": body.signerName, "signatureType": body.signatureType,
        "signatureImage": body.signatureImage, "signatureId": sig_id,
        "signedAt": now_iso(), "lineNumber": line_number}})

    # email: contrato firmado / línea en aprovisionamiento
    if emailer.is_configured():
        try:
            html = emailer.base_template("Tu contrato ha sido firmado",
                f"Hola {app_doc['name']},<br><br>Hemos recibido tu contrato firmado "
                f"(código <b>{app_doc['contractCode']}</b>) para <b>{product['productName']}</b>.<br><br>"
                "Tu línea está ahora en <b>proceso de activación (aprovisionamiento de red)</b>. "
                "Te enviaremos un email en cuanto esté activa.<br><br>Gracias por elegir GoRoky.")
            await emailer.send_email(app_doc["email"], "Contrato firmado - GoRoky Telecom", html)
        except Exception:
            pass

    return {"ok": True, "contractCode": app_doc["contractCode"]}


@api.get("/files/{file_id}")
async def get_file(file_id: str, request: Request):
    await require_admin(request)
    try:
        f = await db.files.find_one({"_id": _OID(file_id)})
    except Exception:
        f = None
    if not f:
        raise HTTPException(status_code=404, detail="Archivo no encontrado")
    data_url = f["dataUrl"]
    if isinstance(data_url, str) and data_url.startswith("data:"):
        header, b64 = data_url.split(",", 1)
        mime = header.split(";")[0].replace("data:", "") or "image/jpeg"
        return StreamingResponse(io.BytesIO(base64.b64decode(b64)), media_type=mime)
    return {"dataUrl": data_url}


@api.get("/customers/{fiscalId}/kyc")
async def get_kyc(fiscalId: str, request: Request):
    await require_admin(request)
    cust = await db.customers.find_one({"fiscalId": fiscalId})
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    kyc = cust.get("kyc")
    order = await db.orders.find_one({"fiscalId": fiscalId, "contractNumber": {"$exists": True}}, sort=[("created", -1)])
    return {"kyc": kyc, "contractOrderId": order["orderId"] if order else None,
            "contractCode": (kyc or {}).get("contractCode"), "signedAt": (kyc or {}).get("signedAt")}



app.include_router(create_auth_router(db))
app.include_router(api)
app.include_router(create_blog_router(db, require_admin))
_build_route_perms()

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=[o for o in os.environ.get("CORS_ORIGINS", "*").split(",")] if os.environ.get("CORS_ORIGINS") != "*" else ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
async def startup():
    await db.users.create_index("email", unique=True)
    await db.customers.create_index("fiscalId", unique=True)
    await db.lines.create_index("lineNumber", unique=True)
    try:
        await db.invoices.create_index([("fiscalId", 1), ("period", 1)], unique=True, name="uniq_recurring_period",
                                       partialFilterExpression={"kind": "recurring"})
    except Exception as e:  # noqa
        logger.warning("No se pudo crear índice único de facturas (hay duplicados previos): %s", e)
    try:
        await seed_admin(db)
        await seed_tariffs(db)
        await seed_likes_tramo1(db)
        await seed_demo(db)
        await seed_promotions(db)
        await seed_roles(db)
    except DuplicateKeyError:
        pass
    try:
        await _reapply_blocked_ips()
    except Exception as e:  # noqa
        logger.warning("reapply blocked ips: %s", e)
    try:
        await _stripe_apply()
    except Exception as e:  # noqa
        logger.warning("stripe config load failed: %s", e)
    # scheduler: recordatorios de pago + salud de integraciones
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.cron import CronTrigger
        global scheduler
        scheduler = AsyncIOScheduler(timezone="UTC")
        scheduler.add_job(billing_daily_job, "interval", hours=12, id="billing_daily", replace_existing=True)
        scheduler.add_job(likes_health_job, "interval", hours=6, id="likes_health", replace_existing=True)
        scheduler.add_job(likes_reconcile_job, CronTrigger(hour=3, minute=0), id="likes_reconcile", replace_existing=True)
        # Facturación mensual automática: se ejecuta cada día a las 06:00 UTC y solo actúa el día de facturación (día 5)
        scheduler.add_job(monthly_invoicing_job, CronTrigger(hour=5, minute=0), id="monthly_invoicing", replace_existing=True)
        scheduler.add_job(monthly_billing_job, CronTrigger(hour=6, minute=0), id="monthly_billing", replace_existing=True)
        # Recordatorio de tarjeta: una vez al día
        scheduler.add_job(card_reminder_job, CronTrigger(hour=9, minute=0), id="card_reminder", replace_existing=True)
        # Reintento de cobros fallidos: una vez al día
        scheduler.add_job(retry_failed_charges_job, CronTrigger(hour=7, minute=0), id="retry_charges", replace_existing=True)
        # Conciliación SEPA con Stripe (respaldo del webhook): cada 6 horas
        scheduler.add_job(reconcile_sepa_job, "interval", hours=6, id="reconcile_sepa", replace_existing=True)
        scheduler.add_job(security_alert_job, "interval", minutes=5, id="security_alert", replace_existing=True)
        scheduler.add_job(security_weekly_report_job, CronTrigger(day_of_week="mon", hour=7, minute=0), id="security_report", replace_existing=True)
        scheduler.start()
    except Exception as e:  # noqa
        logger.warning("scheduler start failed: %s", e)
    await likes_health_job()


@app.on_event("shutdown")
async def shutdown():
    client.close()


# ------------------------- demo seed -------------------------
# Tarifa oficial Likes Telecom — TRAMO 1 (0-249 líneas). Precios SIN IVA.
# price = PVPR sin IVA (se guarda como venta CON IVA = pvpr*1.21, editable);
# costPrice = precio de cesión Tramo 1 SIN IVA.
LIKES_TRAMO1 = [
    {"productId": "LK-MOB-30",     "name": "30 GB acumulables + ilimitadas",            "pvpr": 6.95,  "cost": 4.60, "gb": "30 GB acumulables"},
    {"productId": "LK-MOB-60",     "name": "60 GB acumulables + ilimitadas",            "pvpr": 7.95,  "cost": 5.26, "gb": "60 GB acumulables"},
    {"productId": "LK-MOB-80",     "name": "80 GB + ilimitadas",                        "pvpr": 8.95,  "cost": 5.92, "gb": "80 GB"},
    {"productId": "LK-MOB-100",    "name": "100 GB acumulables + ilimitadas",           "pvpr": 9.95,  "cost": 6.58, "gb": "100 GB acumulables"},
    {"productId": "LK-MOB-150",    "name": "150 GB acumulables + ilimitadas",           "pvpr": 10.95, "cost": 7.24, "gb": "150 GB acumulables"},
    {"productId": "LK-MOB-200",    "name": "200 GB acumulables + ilimitadas",           "pvpr": 14.95, "cost": 9.88, "gb": "200 GB acumulables"},
    {"productId": "LK-MOB-400",    "name": "400 GB + ilimitadas",                       "pvpr": 14.95, "cost": 9.88, "gb": "400 GB"},
    {"productId": "LK-MOB-300",    "name": "300 GB acumulables + ilimitadas",           "pvpr": 19.95, "cost": 13.19, "gb": "300 GB acumulables"},
    {"productId": "LK-MOB-600",    "name": "600 GB + ilimitadas",                       "pvpr": 19.95, "cost": 13.19, "gb": "600 GB"},
    {"productId": "LK-MOB-400AC",  "name": "400 GB acumulables + ilimitadas",           "pvpr": 24.95, "cost": 16.50, "gb": "400 GB acumulables"},
    {"productId": "LK-MOB-B2B",    "name": "GB y llamadas ilimitadas (B2B)",            "pvpr": 24.95, "cost": 16.50, "gb": "Datos y llamadas ilimitadas"},
    {"productId": "LK-MOB-80INT",  "name": "80 GB internacional (1.000 min int.)",      "pvpr": 11.95, "cost": 7.90, "gb": "80 GB · 1.000 min internacionales"},
    {"productId": "LK-MOB-150INT", "name": "150 GB internacional (1.000 min int.)",     "pvpr": 14.95, "cost": 9.88, "gb": "150 GB · 1.000 min internacionales"},
    {"productId": "LK-MOB-200INT", "name": "200 GB internacional (1.000 min int.)",     "pvpr": 19.95, "cost": 13.19, "gb": "200 GB · 1.000 min internacionales"},
]


async def seed_likes_tramo1(db):
    """Carga (idempotente) los planes móviles de Likes Telecom con coste del Tramo 1.
    Al importarlos por primera vez, elimina los planes móviles genéricos de demo."""
    if await db.tariffs.find_one({"productId": "LK-MOB-30"}):
        return
    # limpiar planes móviles principales de demo (1411-1414) para dejar el catálogo Likes limpio
    await db.tariffs.delete_many({"productId": {"$in": ["1411", "1412", "1413", "1414"]}})
    for p in LIKES_TRAMO1:
        doc = {
            "productId": p["productId"], "productName": p["name"], "family": "Mobile", "type": "Main",
            "isRecurringPrice": True,
            "pvpr": p["pvpr"],                                   # PVPR recomendado (sin IVA)
            "price": round(p["pvpr"] * 1.21, 2),                # venta CON IVA (editable)
            "costPrice": p["cost"],                             # cesión Tramo 1 SIN IVA
            "marketingText": [{"title": "Datos", "value": p["gb"]},
                              {"title": "Llamadas", "value": "Ilimitadas"}],
            "active": True, "created": now_iso(),
        }
        await db.tariffs.insert_one(doc)
    logger.info("Likes Tramo 1 plans seeded")


async def seed_tariffs(db):
    if await db.tariffs.count_documents({}) > 0:
        return
    for p in likes_client.MOCK_PRODUCTS:
        doc = dict(p)
        doc["active"] = True
        # Estimación editable del precio de cesión (CON IVA) ~65% del PVP
        doc["costPrice"] = round(p["price"] * 0.65, 2)
        doc["created"] = now_iso()
        await db.tariffs.insert_one(doc)
    logger.info("Tariffs seeded")


async def seed_demo(db):
    import random
    if await db.customers.count_documents({}) > 0:
        return
    prods = {p["productId"]: p for p in likes_client.MOCK_PRODUCTS}

    demo = [
        {"fiscalId": "12345678A", "name": "Juan", "firstSurname": "García", "lastSurname": "López",
         "email": "cliente@goroky.com", "phone": "612345678", "type": "Residential",
         "city": "Madrid", "province": "Madrid", "portal_pw": "Cliente2026!",
         "lines": [("1412", "Mobile"), ("1521", "Fiber")]},
        {"fiscalId": "B87654321", "name": "Innova Soluciones SL", "firstSurname": "", "lastSurname": "",
         "email": "admin@innovasoluciones.es", "phone": "911223344", "type": "Society",
         "city": "Barcelona", "province": "Barcelona", "portal_pw": None,
         "lines": [("1414", "Mobile"), ("1414", "Mobile"), ("1522", "Fiber")]},
        {"fiscalId": "45678912C", "name": "María", "firstSurname": "Fernández", "lastSurname": "Ruiz",
         "email": "maria.fernandez@email.com", "phone": "678912345", "type": "Residential",
         "city": "Valencia", "province": "Valencia", "portal_pw": None,
         "lines": [("1411", "Mobile")]},
    ]

    inv_seq = 0
    for d in demo:
        await db.customers.insert_one({
            "fiscalId": d["fiscalId"], "customerType": d["type"], "name": d["name"],
            "firstSurname": d["firstSurname"], "lastSurname": d["lastSurname"],
            "email": d["email"], "contactPhone": d["phone"],
            "billingAddress": {"street": "Calle Mayor", "streetNumber": "10", "postalCode": "28001",
                               "cityName": d["city"], "provinceName": d["province"]},
            "created": now_iso()})
        if d["portal_pw"]:
            if not await db.users.find_one({"email": d["email"].lower()}):
                await db.users.insert_one({"email": d["email"].lower(),
                    "password_hash": hash_password(d["portal_pw"]),
                    "name": f"{d['name']} {d['firstSurname']}".strip(), "role": "client",
                    "fiscalId": d["fiscalId"], "created_at": now_iso()})
        cust = await db.customers.find_one({"fiscalId": d["fiscalId"]})
        ba = cust.get("billingAddress", {})
        address = f"{ba.get('street','')} {ba.get('streetNumber','')}, {ba.get('postalCode','')} {ba.get('cityName','')} ({ba.get('provinceName','')})"
        cust_mobile_lines = []
        for pid, fam in d["lines"]:
            p = prods[pid]
            ln = ("6" if fam == "Mobile" else "9") + str(random.randint(10000000, 99999999))
            micc = "8934" + str(random.randint(10**15, 10**16 - 1))
            is_mob = fam == "Mobile"
            line = {"lineNumber": ln, "fiscalId": d["fiscalId"], "family": fam, "status": "ACTIVE",
                    "productId": pid, "productName": p["productName"], "price": p["price"],
                    "icc": micc, "spn": "GOROKY", "pins": _sim_pins(),
                    "eSim": is_mob, "esimData": likes_client.esim_data(micc) if is_mob else None,
                    "totalGB": 50 if is_mob else 0,
                    "usedGB": round(random.uniform(3, 45), 1) if is_mob else 0,
                    "creditLimit": 30, "svas": [dict(s) for s in likes_client.DEFAULT_SVAS],
                    "cdrs": _gen_cdrs() if is_mob else [], "created": now_iso()}
            await db.lines.insert_one(line)
            if is_mob:
                cust_mobile_lines.append(line)
            else:
                await db.installations.insert_one({
                    "installationId": str(uuid.uuid4().int)[:12], "fiscalId": d["fiscalId"],
                    "customerName": f"{d['name']} {d['firstSurname']}".strip(), "lineNumber": ln,
                    "productName": p["productName"], "status": random.choice(["PENDING_APPOINTMENT", "SCHEDULED", "COMPLETED"]),
                    "address": f"Calle Mayor 10, {d['city']}", "appointment": None, "created": now_iso()})
            await db.subscriptions.insert_one({
                "subscriptionId": str(uuid.uuid4()), "fiscalId": d["fiscalId"], "family": fam,
                "status": "ACTIVE", "pendingChange": False, "created": now_iso(),
                "products": [{"productId": pid, "productName": p["productName"], "family": fam,
                              "type": "Main", "status": "ACTIVE", "lineNumber": ln,
                              "price": p["price"], "finalPrice": round(p["price"] * 1.21, 2)}]})
        # facturas (una pagada, una pendiente)
        consumption = [_line_usage(l) for l in cust_mobile_lines]
        for i, status in enumerate(["paid", "pending"]):
            inv_seq += 1
            p = prods[d["lines"][0][0]]
            subtotal = round(p["price"] / 1.21, 2)
            base = datetime.now(timezone.utc) - timedelta(days=30 * (1 - i))
            await db.invoices.insert_one({
                "invoiceNumber": f"GRK-{datetime.now().year}-{inv_seq:05d}", "fiscalId": d["fiscalId"],
                "customerName": f"{d['name']} {d['firstSurname']}".strip().upper(), "customerEmail": d["email"],
                "customerAddress": address.strip(),
                "items": [{"description": p["productName"], "detail": "Cuota mensual", "quantity": 1, "amount": p["price"]}],
                "subtotal": subtotal, "tax": round(p["price"] - subtotal, 2), "total": p["price"],
                "status": status, "date": base.isoformat(),
                "period": _period_label(base), "dueDate": (base + timedelta(days=30)).isoformat(),
                "paymentMethod": "SEPA CORE" if status == "paid" else "NO",
                "consumption": consumption})
    # portabilidades de ejemplo
    mobs = await db.lines.find({"family": "Mobile"}).to_list(3)
    for idx, m in enumerate(mobs[:2]):
        await db.portabilities.insert_one({
            "portabilityId": str(uuid.uuid4().int)[:12], "fiscalId": m["fiscalId"],
            "customerName": m["fiscalId"], "lineNumber": m["lineNumber"],
            "type": "IN", "donorOperatorId": "003",
            "status": ["IN_PROGRESS", "COMPLETED"][idx % 2], "created": now_iso()})
    await db.counters.update_one({"_id": "invoice"}, {"$set": {"seq": inv_seq}}, upsert=True)

    logger.info("Demo data seeded")


async def seed_promotions(db):
    if await db.promotions.count_documents({}) == 0:
        await db.promotions.insert_many([
            {"promoId": "promo0001", "title": "Tus favoritos, ¡ahora en rebajas!",
             "subtitle": "Móviles, smartwatches y accesorios con hasta -40%.",
             "imageUrl": "https://images.unsplash.com/photo-1662858557337-48c9ecf07ee0?crop=entropy&cs=srgb&fm=jpg&q=85&w=1200",
             "ctaText": "Ir a la Tienda", "ctaLink": "/contratar", "placement": "banner",
             "audience": "all", "audienceFiscalIds": [], "audienceService": "",
             "priceBadge": "", "active": True, "dismissedBy": [], "created": now_iso()},
            {"promoId": "promo0002", "title": "Fibra 1Gb + Móvil Ilimitado",
             "subtitle": "Todo tu hogar conectado desde 38€/mes.",
             "imageUrl": "https://images.unsplash.com/photo-1522869635100-9f4c5e86aa37?crop=entropy&cs=srgb&fm=jpg&q=85&w=1200",
             "ctaText": "Lo quiero", "ctaLink": "/contratar", "placement": "offer",
             "audience": "all", "audienceFiscalIds": [], "audienceService": "",
             "priceBadge": "Desde 38€", "active": True, "dismissedBy": [], "created": now_iso()},
            {"promoId": "promo0003", "title": "GoRoky TV incluida",
             "subtitle": "+80 canales y las mejores series.",
             "imageUrl": "https://images.unsplash.com/photo-1593359677879-a4bb92f829d1?crop=entropy&cs=srgb&fm=jpg&q=85&w=1200",
             "ctaText": "Añadir TV", "ctaLink": "/contratar", "placement": "offer",
             "audience": "all", "audienceFiscalIds": [], "audienceService": "",
             "priceBadge": "-50%", "active": True, "dismissedBy": [], "created": now_iso()},
            {"promoId": "promo0004", "title": "🎁 Regalo de bienvenida",
             "subtitle": "Contrata una segunda línea y llévate 3 meses gratis. ¡Solo esta semana!",
             "imageUrl": "https://images.unsplash.com/photo-1607082349566-187342175e2f?crop=entropy&cs=srgb&fm=jpg&q=85&w=1200",
             "ctaText": "Aprovechar oferta", "ctaLink": "/contratar", "placement": "popup",
             "audience": "all", "audienceFiscalIds": [], "audienceService": "",
             "priceBadge": "", "active": True, "dismissedBy": [], "created": now_iso()},
        ])

    logger.info("Demo data seeded")
