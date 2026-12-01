import os
import json
import uuid
import time
import hashlib
import requests
import traceback
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from werkzeug.security import generate_password_hash, check_password_hash
from config import Config
from app.utils.security import encrypt_field, decrypt_field, sha256_hash
from app.brand import get_product_name

# Intentar inicializar Firebase Admin
firebase_initialized = False
db_firestore = None
firebase_storage_bucket = None

try:
    import firebase_admin
    from firebase_admin import credentials, firestore, storage, auth
    
    # Verificar si ya está inicializado para evitar excepciones
    if not firebase_admin._apps:
        if os.path.exists(Config.FIREBASE_SERVICE_ACCOUNT_JSON):
            cred = credentials.Certificate(Config.FIREBASE_SERVICE_ACCOUNT_JSON)
            if Config.FIREBASE_STORAGE_BUCKET:
                firebase_admin.initialize_app(cred, {
                    'storageBucket': Config.FIREBASE_STORAGE_BUCKET
                })
            else:
                firebase_admin.initialize_app(cred)
        else:
            # Fallback para entornos GCP (App Engine, Cloud Run, etc.) usando credenciales por defecto de la aplicación (ADC)
            if Config.FIREBASE_STORAGE_BUCKET:
                firebase_admin.initialize_app(options={
                    'storageBucket': Config.FIREBASE_STORAGE_BUCKET
                })
            else:
                firebase_admin.initialize_app()
    
    db_firestore = firestore.client()
    if Config.FIREBASE_STORAGE_BUCKET:
        firebase_storage_bucket = storage.bucket()
    firebase_initialized = True
    print("🔥 Firebase Admin SDK inicializado correctamente y conectado a Firestore.")
except Exception as e:
    import logging
    logging.exception("Error al inicializar Firebase Admin SDK")
    print(f"❌ Error al inicializar Firebase Admin SDK: {e}. Operando en MODO LOCAL (SQLite).")


from app.cache import cache


@cache.memoize(timeout=300)
def _cached_company_profile(owner_uid, company_id=None):
    profile = {
        "ownerUID": owner_uid,
        "companyName": "Mi Empresa SRL",
        "tradeName": "Mi Empresa",
        "companyRNC": "132109122",
        "companyType": "associated",
        "companyAddress": "Santo Domingo, RD",
        "province": "Distrito Nacional",
        "municipality": "Santo Domingo de Guzmán",
        "companyPhone": "809-555-0199",
        "companyEmail": "factura@miempresa.com.do",
        "colorMarca": "#10b981",
        "gradientEnabled": False,
        "logoUrl": "",
        "logoBase64": "",
        "regimenFiscal": "ordinary",
        "certificateName": "",
        "certificateExtension": "",
        "certificateContent": "",
        "certificatePassword": "",
        "country": "DO"
    }
    if firebase_initialized:
        try:
            doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config").document("profile").get()
            if doc.exists:
                data = doc.to_dict()
                profile.update(data)
                if profile.get("certificatePassword"):
                    profile["certificatePassword"] = decrypt_field(profile["certificatePassword"])
                if profile.get("certificateContent"):
                    profile["certificateContent"] = decrypt_field(profile["certificateContent"])
                if "regimenFiscal" not in profile:
                    profile["regimenFiscal"] = "General"
            # No persistir: la fuente canónica es companies/{id}, no config/profile.
            # Los defaults en memoria son suficientes como fallback.
        except Exception as e:
            print(f"⚠️ Error al obtener perfil de empresa desde Firestore: {e}")
    return profile


@cache.memoize(timeout=60)
def _cached_user_profile(uid):
    if not firebase_initialized:
        return None
    try:
        try:
            user_record = auth.get_user(uid)
            if user_record.disabled:
                print(f"🚫 get_user_profile: El usuario con UID '{uid}' está inhabilitado en Firebase Auth.")
                return None
        except Exception as e:
            print(f"⚠️ get_user_profile: Error al obtener registro de Firebase Auth para UID '{uid}': {e}")
            return None

        doc = db_firestore.collection("users").document(uid).collection("config").document("user_profile").get()
        if doc.exists:
            data = doc.to_dict()
            perms = data.get("permissions", {})
            two_factor_secret = data.get("two_factor_secret")
            if two_factor_secret:
                two_factor_secret = decrypt_field(two_factor_secret)

            return {
                "uid": uid,
                "ownerUID": data.get("ownerUID", uid),
                "role": data.get("role", "owner"),
                "name": data.get("name", ""),
                "email": data.get("email", ""),
                "phone": data.get("phone", ""),
                "address": data.get("address", ""),
                "default_company_id": data.get("default_company_id", ""),
                "permissions": {
                    "canInvoice": bool(perms.get("canInvoice", True)),
                    "canManageQuotations": bool(perms.get("canManageQuotations", perms.get("canInvoice", True))),
                    "canManageFiscalNotes": bool(perms.get("canManageFiscalNotes", perms.get("canInvoice", True))),
                    "canManageRUI": bool(perms.get("canManageRUI", perms.get("canManagePOS", True))),
                    "canExpenses": bool(perms.get("canExpenses", True)),
                    "canClients": bool(perms.get("canClients", True)),
                    "canCreateClient": bool(perms.get("canCreateClient", perms.get("canClients", True))),
                    "canDeleteClient": bool(perms.get("canDeleteClient", perms.get("canClients", False))),
                    "canModifySettings": bool(perms.get("canModifySettings", True)),
                    "canManageInventory": bool(perms.get("canManageInventory", True)),
                    "canManagePOS": bool(perms.get("canManagePOS", True)),
                    "canViewDashboard": bool(perms.get("canViewDashboard", True)),
                    "canManageCXC": bool(perms.get("canManageCXC", True)),
                    "canManageCXP": bool(perms.get("canManageCXP", True)),
                    "canManageContracts": bool(perms.get("canManageContracts", True)),
                    "canManageCommissions": bool(perms.get("canManageCommissions", True)),
                    "canViewBI": bool(perms.get("canViewBI", True)),
                    "canViewAuditLog": bool(perms.get("canViewAuditLog", False)),
                    "isPosSupervisor": bool(perms.get("isPosSupervisor", False)),
                    "canViewSubscription": bool(perms.get("canViewSubscription", True)),
                    "canToggleSandbox": bool(perms.get("canToggleSandbox", True)),
                    "canManageNotes": bool(perms.get("canManageNotes", True)),
                    "canManageSuppliers": bool(perms.get("canManageSuppliers", True)),
                    "canManagePurchaseCXP": bool(perms.get("canManagePurchaseCXP", True)),
                    "canUseChatbot": bool(perms.get("canUseChatbot", False)),
                    "canAccounting": bool(perms.get("canAccounting", False)),
                    "canAssignApprovers": bool(perms.get("canAssignApprovers", False)),
                    "canManageCatalog": bool(perms.get("canManageCatalog", perms.get("canManageInventory", perms.get("canClients", True)))),
                    "canViewInventoryDashboard": bool(perms.get("canViewInventoryDashboard", perms.get("canManageInventory", True))),
                    "canInventoryKardex": bool(perms.get("canInventoryKardex", perms.get("canManageInventory", True))),
                    "canInventoryReceipts": bool(perms.get("canInventoryReceipts", perms.get("canManageInventory", True))),
                    "canInventoryTransfers": bool(perms.get("canInventoryTransfers", perms.get("canManageInventory", True))),
                    "canInventoryCounts": bool(perms.get("canInventoryCounts", perms.get("canManageInventory", True))),
                    "canInventoryLots": bool(perms.get("canInventoryLots", perms.get("canManageInventory", True))),
                    "canManageWarehouses": bool(perms.get("canManageWarehouses", perms.get("canManageInventory", True))),
                    "canInventoryAdjustments": bool(perms.get("canInventoryAdjustments", perms.get("canManageInventory", True))),
                    "canManagePriceLists": bool(perms.get("canManagePriceLists", perms.get("canManageInventory", perms.get("canInvoice", True)))),
                    "canReportsSales": bool(perms.get("canReportsSales", perms.get("canReports", False))),
                    "canReportsAdmin": bool(perms.get("canReportsAdmin", perms.get("canReports", False))),
                    "canReportsFinancial": bool(perms.get("canReportsFinancial", perms.get("canReports", False))),
                    "canReportsAccounting": bool(perms.get("canReportsAccounting", perms.get("canReports", False))),
                    "canReportsFiscal": bool(perms.get("canReportsFiscal", perms.get("canReports", False))),
                    "canReportsHR": bool(perms.get("canReportsHR", perms.get("canReports", False))),
                    "canAccountingExport": bool(perms.get("canAccountingExport", False)),
                    "canManageAPI": bool(perms.get("canManageAPI", False)),
                    "canManagePurchaseOrders": bool(perms.get("canManagePurchaseOrders", perms.get("canExpenses", True))),
                    "canApprovePurchaseOrders": bool(perms.get("canApprovePurchaseOrders", False)),
                    "canSelfApprovePurchaseOrders": bool(perms.get("canSelfApprovePurchaseOrders", False)),
                    "canManagePurchaseCreditNotes": bool(perms.get("canManagePurchaseCreditNotes", perms.get("canManagePurchaseCXP", True))),
                    "canManageMinorExpenses": bool(perms.get("canManageMinorExpenses", perms.get("canExpenses", True))),
                    "canManageRecurringExpenses": bool(perms.get("canManageRecurringExpenses", perms.get("canExpenses", True))),
                    "canManageReceivedECF": bool(perms.get("canManageReceivedECF", perms.get("canExpenses", True))),
                    "canCRM": bool(perms.get("canCRM", perms.get("canClients", True))),
                    "canCRMContacts": bool(perms.get("canCRMContacts", perms.get("canClients", True))),
                    "canCRMOpportunities": bool(perms.get("canCRMOpportunities", perms.get("canClients", True))),
                    "canCRMActivities": bool(perms.get("canCRMActivities", perms.get("canClients", True))),
                    "canCRMReports": bool(perms.get("canCRMReports", perms.get("canClients", False))),
                    "canManageCXCAdvances": bool(perms.get("canManageCXCAdvances", perms.get("canManageCXC", True))),
                    "canManageBanks": bool(perms.get("canManageBanks", perms.get("canExpenses", True))),
                    "canBankReconciliation": bool(perms.get("canBankReconciliation", perms.get("canManageBanks", perms.get("canExpenses", True)))),
                    "canAccountingDashboard": bool(perms.get("canAccountingDashboard", perms.get("canAccounting", False))),
                    "canAccountingChart": bool(perms.get("canAccountingChart", perms.get("canAccounting", False))),
                    "canAccountingJournal": bool(perms.get("canAccountingJournal", perms.get("canAccounting", False))),
                    "canAccountingReports": bool(perms.get("canAccountingReports", perms.get("canAccounting", perms.get("canReportsAccounting", perms.get("canReports", False))))),
                    "canAccountingFixedAssets": bool(perms.get("canAccountingFixedAssets", perms.get("canAccounting", False))),
                    "canAccountingFiscalPeriods": bool(perms.get("canAccountingFiscalPeriods", perms.get("canAccounting", False))),
                     "canAccountingSettings": bool(perms.get("canAccountingSettings", perms.get("canAccounting", False))),
                     "canCreateInternalServiceDocument": bool(perms.get("canCreateInternalServiceDocument", False)),
                     "canViewInternalServiceDocuments": bool(perms.get("canViewInternalServiceDocuments", False)),
                     "canVoidInternalServiceDocument": bool(perms.get("canVoidInternalServiceDocument", False)),
                     "canDownloadInternalServiceDocument": bool(perms.get("canDownloadInternalServiceDocument", False)),
                    **{k: bool(v) for k, v in perms.items() if k not in (
                        "canInvoice", "canManageQuotations", "canManageFiscalNotes", "canManageRUI", "canExpenses", "canClients", "canCreateClient", "canDeleteClient", "canModifySettings",
                        "canManageInventory", "canManagePOS", "canViewDashboard", "canManageCXC", "canManageCXP",
                        "canManageContracts", "canManageCommissions", "canViewBI", "canViewAuditLog", "isPosSupervisor",
                        "canViewSubscription", "canToggleSandbox", "canManageNotes", "canManageSuppliers",
                        "canManagePurchaseCXP", "canUseChatbot", "canAccounting", "canAssignApprovers",
                        "canManageCatalog", "canViewInventoryDashboard", "canInventoryKardex", "canInventoryReceipts",
                        "canInventoryTransfers", "canInventoryCounts", "canInventoryLots", "canManageWarehouses",
                        "canInventoryAdjustments", "canManagePriceLists",
                        "canReportsSales", "canReportsAdmin", "canReportsFinancial", "canReportsAccounting",
                        "canReportsFiscal", "canReportsHR", "canAccountingExport", "canManageAPI",
                        "canManagePurchaseOrders", "canApprovePurchaseOrders", "canSelfApprovePurchaseOrders", "canManagePurchaseCreditNotes", "canManageMinorExpenses",
                        "canManageRecurringExpenses", "canManageReceivedECF",
                        "canCRM", "canCRMContacts", "canCRMOpportunities", "canCRMActivities", "canCRMReports",
                        "canManageCXCAdvances", "canManageBanks", "canBankReconciliation",
                        "canAccountingDashboard", "canAccountingChart", "canAccountingJournal",
                        "canAccountingReports", "canAccountingFixedAssets", "canAccountingFiscalPeriods",
                         "canAccountingSettings", "canCreateInternalServiceDocument",
                         "canViewInternalServiceDocuments", "canVoidInternalServiceDocument",
                         "canDownloadInternalServiceDocument"
                    )}
                },
                "createdAt": serialize_field(data.get("createdAt")),
                "two_factor_enabled": bool(data.get("two_factor_enabled", False)),
                "two_factor_secret": two_factor_secret,
                "backup_codes": data.get("backup_codes", []),
                "posSupervisorPin": data.get("posSupervisorPin", ""),
                "profileImageUrl": data.get("profileImageUrl")
            }
    except Exception as e:
        print(f"⚠️ Error al obtener perfil desde Firestore: {e}")
    return None


# =========================================================================
# Client storage — single source of truth is the `contacts` collection.
# The legacy `clients` collection is read as a transition fallback only so
# that records not yet migrated keep appearing everywhere.
# =========================================================================

def _client_coll_name(sandbox):
    return "sandbox_contacts" if sandbox else "contacts"


def _client_legacy_coll_name(sandbox):
    return "sandbox_clients" if sandbox else "clients"


def _contact_to_client(doc_id, data, owner_uid):
    """Convierte un documento de `contacts` a la forma legacy de cliente."""
    client = {
        "id": doc_id,
        "branchId": data.get("branchId", "default-sucursal-principal"),
        "projectId": data.get("projectId"),
        "ownerUID": owner_uid,
        "rnc": data.get("rnc", ""),
        "razonSocial": data.get("razonSocial", ""),
        "email": data.get("email", ""),
        "telefono": data.get("telefono", ""),
        "direccion": data.get("direccion", ""),
        "crmNotes": data.get("crmNotes") or data.get("notes", ""),
        "nextContactDate": serialize_field(data.get("nextContactDate")),
        "pipelineStage": data.get("pipelineStage", "Prospecto"),
        "responsibleId": data.get("responsibleId", ""),
        "createdAt": serialize_field(data.get("createdAt")),
        "imageUrl": data.get("imageUrl", ""),
        "accessPin": data.get("accessPin", ""),
        "disableAutoReminders": data.get("disableAutoReminders", False),
    }
    for k, v in data.items():
        if k in client:
            continue
        if k == "types" and isinstance(v, list):
            client[k] = v
        else:
            client[k] = serialize_field(v)
    return client


def _client_to_contact(client_dict):
    """Convierte un dict legacy de cliente a la forma de `contacts`."""
    contact = dict(client_dict)
    contact.pop("id", None)
    contact.pop("ownerUID", None)
    types = contact.get("types")
    if not isinstance(types, list):
        types = []
    if "cliente" not in types:
        types = list(types) + ["cliente"]
    contact["types"] = types
    if "crmNotes" in contact and not contact.get("notes"):
        contact["notes"] = contact["crmNotes"]
    return contact


@cache.memoize(timeout=60)
def _cached_clients(owner_uid, sandbox, company_id=None):
    clients = []
    seen_ids = set()
    if firebase_initialized:
        try:
            canonical = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_coll_name(sandbox))
            if canonical is not None:
                docs = canonical.where(filter=firestore.FieldFilter("types", "array_contains", "cliente")).limit(Config.FIRESTORE_MAX_CLIENTS).get()
                for doc in docs:
                    data = doc.to_dict()
                    if data.get("isDeleted", False):
                        continue
                    clients.append(_contact_to_client(doc.id, data, owner_uid))
                    seen_ids.add(doc.id)

            legacy = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_legacy_coll_name(sandbox))
            if legacy is not None:
                for doc in legacy.limit(Config.FIRESTORE_MAX_CLIENTS).get():
                    if doc.id in seen_ids:
                        continue
                    data = doc.to_dict()
                    if data.get("isDeleted", False):
                        continue
                    client_dict = {
                        "id": doc.id,
                        "branchId": data.get("branchId", "default-sucursal-principal"),
                        "projectId": data.get("projectId"),
                        "ownerUID": owner_uid,
                        "rnc": data.get("rnc", ""),
                        "razonSocial": data.get("razonSocial", ""),
                        "email": data.get("email", ""),
                        "telefono": data.get("telefono", ""),
                        "direccion": data.get("direccion", ""),
                        "crmNotes": data.get("crmNotes", ""),
                        "nextContactDate": serialize_field(data.get("nextContactDate")),
                        "pipelineStage": data.get("pipelineStage", "Prospecto"),
                        "responsibleId": data.get("responsibleId", ""),
                        "createdAt": serialize_field(data.get("createdAt")),
                        "imageUrl": data.get("imageUrl", ""),
                        "accessPin": data.get("accessPin", ""),
                        "disableAutoReminders": data.get("disableAutoReminders", False)
                    }
                    for k, v in data.items():
                        if k not in client_dict:
                            client_dict[k] = serialize_field(v)
                    clients.append(client_dict)
            clients.sort(key=lambda x: x["razonSocial"].lower())
        except Exception as e:
            print(f"⚠️ Error al obtener clientes desde Firestore: {e}")
    return clients


@cache.memoize(timeout=60)
def _cached_expenses(owner_uid, sandbox, company_id=None):
    expenses = []
    if firebase_initialized:
        try:
            coll_name = "sandbox_expenses" if sandbox else "expenses"
            docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).limit(Config.FIRESTORE_MAX_EXPENSES).get()
            for doc in docs:
                data = doc.to_dict()
                dgii_status = data.get("dgiiStatus")
                if not dgii_status:
                    if data.get("emisionMode") == "FALLBACK":
                        dgii_status = "CONTINGENCY"
                    elif data.get("isSyncedWithDGII"):
                        dgii_status = "ACCEPTED"
                    elif data.get("emisionMode") == "API":
                        dgii_status = "PENDING"
                    else:
                        dgii_status = ""
                expenses.append({
                    "id": doc.id,
                    "branchId": data.get("branchId", "default-sucursal-principal"),
                    "projectId": data.get("projectId"),
                    "concept": data.get("concept", ""),
                    "category": data.get("category", ""),
                    "amount": float(data.get("amount", 0.0)),
                    "date": serialize_field(data.get("date")),
                    "rncEmisor": data.get("rncEmisor", ""),
                    "providerName": data.get("providerName", ""),
                    "ncf": data.get("ncf", ""),
                    "isMinorExpense": bool(data.get("isMinorExpense", False)),
                    "isSyncedWithDGII": bool(data.get("isSyncedWithDGII", False)),
                    "qrCodeURL": data.get("qrCodeURL", ""),
                    "xmlSignature": data.get("xmlSignature", ""),
                    "notes": data.get("notes", ""),
                    "isRecurring": bool(data.get("isRecurring", False)),
                    "recurrenceInterval": data.get("recurrenceInterval", "mensual"),
                    "nextOccurrenceDate": serialize_field(data.get("nextOccurrenceDate")),
                    "recurrenceEndDate": serialize_field(data.get("recurrenceEndDate")),
                    "associatedInvoiceId": data.get("associatedInvoiceId", ""),
                    "itbisAmount": float(data.get("itbisAmount", 0.0)),
                    "currency": data.get("currency", "DOP"),
                    "exchangeRate": float(data.get("exchangeRate", 1.0)),
                    "amountOriginal": float(data.get("amountOriginal", 0.0)),
                    "isITBISDeductible": bool(data.get("isITBISDeductible", True)),
                    "isDeductible": bool(data.get("isDeductible", True)),
                    "firebaseAttachmentURLs": data.get("firebaseAttachmentURLs", []),
                    "createdAt": serialize_field(data.get("createdAt")),
                    "ecfType": data.get("ecfType", ""),
                    "ecfNumber": data.get("ecfNumber", ""),
                    "cne": data.get("cne", ""),
                    "tipoGastoDGII": data.get("tipoGastoDGII", ""),
                    "paymentType": data.get("paymentType", "Contado"),
                    "paymentMethod": data.get("paymentMethod", ""),
                    "cxpStatus": data.get("cxpStatus", "Pagado"),
                    "cxpRemainingBalance": float(data.get("cxpRemainingBalance", 0.0)),
                    "approvalStatus": data.get("approvalStatus", "Aprobado"),
                    "requestedBy": data.get("requestedBy", ""),
                    "approvedBy": data.get("approvedBy", ""),
                    "dueDate": serialize_field(data.get("dueDate", "")),
                    "encf": data.get("encf", ""),
                    "emisionMode": data.get("emisionMode", ""),
                    "trackId": data.get("trackId", ""),
                    "xmlContent": data.get("xmlContent", ""),
                    "supplierId": data.get("supplierId", ""),
                    "supplierType": data.get("supplierType", ""),
                    "dgiiStatus": dgii_status,
                    "comentario": data.get("comentario", ""),
                    "bankAccountId": data.get("bankAccountId", ""),
                    "retainedISR": float(data.get("retainedISR", 0.0)),
                    "retainedITBIS": float(data.get("retainedITBIS", 0.0)),
                    "isrWithheld": float(data.get("isrWithheld", 0.0)),
                    "itbisWithheld": float(data.get("itbisWithheld", 0.0)),
                    "ncfModificado": data.get("ncfModificado", ""),
                    "montoServicios": float(data.get("montoServicios", 0.0)),
                    "montoBienes": float(data.get("montoBienes", float(data.get("amount", 0.0)))),
                    "itbisLlevadoCosto": float(data.get("itbisLlevadoCosto", 0.0)),
                    "itbisProporcionalidad": float(data.get("itbisProporcionalidad", 0.0)),
                    "tipoRetencionISR": data.get("tipoRetencionISR", ""),
                    "iscMonto": float(data.get("iscMonto", 0.0)),
                    "otrosImpuestos": float(data.get("otrosImpuestos", 0.0)),
                    "propinaLegal": float(data.get("propinaLegal", 0.0)),
                    "formaPago": data.get("formaPago", "02"),
                    "attachments": data.get("attachments", []),
                    "contactName": data.get("contactName", ""),
                    "accountItems": data.get("accountItems", []),
                    "expense_type": data.get("expense_type", ""),
                })
            expenses.sort(key=lambda x: x["date"] or "", reverse=True)
        except Exception as e:
            print(f"⚠️ Error al obtener gastos desde Firestore: {e}")
    return expenses


@cache.memoize(timeout=60)
def _cached_items(owner_uid, sandbox, company_id=None):
    items = []
    if firebase_initialized:
        try:
            coll_name = "sandbox_items" if sandbox else "items"
            docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).limit(Config.FIRESTORE_MAX_CLIENTS).get()
            for doc in docs:
                data = doc.to_dict()
                items.append({
                    "id": doc.id,
                    "branchId": data.get("branchId", "default-sucursal-principal"),
                    "projectId": data.get("projectId"),  # None = sin proyecto
                    "code": data.get("code", ""),
                    "type": data.get("type", "Bien"),
                    "name": data.get("name", ""),
                    "price": float(data.get("price", 0.0)),
                    "costPrice": float(data.get("costPrice", 0.0)),
                    "avgCost": float(data.get("avgCost", 0.0)),
                    "lastPurchaseCost": float(data.get("lastPurchaseCost", 0.0)),
                    "valuationMethod": data.get("valuationMethod", ""),
                    "barcode": data.get("barcode", ""),
                    "categoryId": data.get("categoryId", "general"),
                    "unit": data.get("unit", "Unidad"),
                    "itbisRate": float(data.get("itbisRate") if data.get("itbisRate") is not None and str(data.get("itbisRate")).strip() != "" else 0.18),
                    "minStock": float(data.get("minStock", 0.0)),
                    "rackLocation": data.get("rackLocation", ""),
                    "totalStock": float(data.get("totalStock", 0.0)),
                    "createdAt": serialize_field(data.get("createdAt")),
                    "codigoImpuesto": data.get("codigoImpuesto", ""),
                    "tasaImpuestoAdicional": float(data.get("tasaImpuestoAdicional", 0.0)),
                    "gradosAlcohol": float(data.get("gradosAlcohol", 0.0)),
                    "cantidadReferencia": float(data.get("cantidadReferencia", 0.0)),
                    "subcantidad": float(data.get("subcantidad", 1.0)),
                    "precioReferencia": float(data.get("precioReferencia", 0.0)),
                    "isActive": bool(data.get("isActive", True)),
                    "supplierName": data.get("supplierName", ""),
                    "wholesalePrice": float(data.get("wholesalePrice", 0.0)),
                    "brand": data.get("brand", ""),
                    "maxStock": float(data.get("maxStock", 0.0)),
                    "imageUrl": data.get("imageUrl", ""),
                    "pricingMode": data.get("pricingMode", "amount"),
                    "markupPercentage": float(data["markupPercentage"]) if data.get("markupPercentage") not in (None, "") and str(data.get("markupPercentage")).strip() != "" else None,
                    "priceSource": data.get("priceSource", ""),
                    "priceCalculationBase": data.get("priceCalculationBase", "")
                })
            items.sort(key=lambda x: x["name"].lower())
        except Exception as e:
            print(f"⚠️ Error al obtener artículos desde Firestore: {e}")
    return items


@cache.memoize(timeout=10)
def _cached_sequences(owner_uid, sandbox, company_id=None):
    seqs = []
    if firebase_initialized:
        try:
            coll_name = "sandbox_sequences" if sandbox else "sequences"
            docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).limit(500).get()
            for doc in docs:
                data = doc.to_dict()
                secuenciaInicial = int(data.get("secuenciaInicial", 1))
                secuenciaFinal = int(data.get("secuenciaFinal", 1))
                ultimoConsecutivoUsado = int(data.get("ultimoConsecutivoUsado", secuenciaInicial - 1))
                seqs.append({
                    "id": doc.id,
                    "branchId": data.get("branchId", "default-sucursal-principal"),
                    "projectId": data.get("projectId"),
                    "tipoComprobante": data.get("tipoComprobante", ""),
                    "prefijo": data.get("prefijo", data.get("tipoComprobante", "")),
                    "secuenciaInicial": secuenciaInicial,
                    "secuenciaFinal": secuenciaFinal,
                    "ultimoConsecutivoUsado": ultimoConsecutivoUsado,
                    "alertaMinimoDisponible": int(data.get("alertaMinimoDisponible", 100)),
                    "fechaAutorizacion": data.get("fechaAutorizacion", ""),
                    "fechaExpiracion": data.get("fechaExpiracion", ""),
                    "numeroAutorizacionDgii": data.get("numeroAutorizacionDgii", ""),
                    "estado": data.get("estado", "ACTIVA"),
                    "ambiente": data.get("ambiente", "SANDBOX"),
                    "bloqueadaManualmente": bool(data.get("bloqueadaManualmente", False)),
                    "creadoEn": serialize_field(data.get("creadoEn")),
                    "cantidadDisponible": max(0, secuenciaFinal - ultimoConsecutivoUsado),
                    "porcentajeUsado": min(1.0, max(0.0, (ultimoConsecutivoUsado - secuenciaInicial + 1) / max(1.0, float(secuenciaFinal - secuenciaInicial + 1))))
                })
            seqs.sort(key=lambda x: x["tipoComprobante"])
        except Exception as e:
            print(f"⚠️ Error al obtener secuencias desde Firestore: {e}")
    return seqs


def _resolve_document_type(data: dict) -> str:
    """Resuelve el tipo documental persistido o lo infiere de campos heredados."""
    doc_type = data.get("documentType")
    if doc_type in ("invoice", "quotation", "proforma"):
        return doc_type
    is_quotation = bool(data.get("isQuotation", False))
    if is_quotation:
        num = str(data.get("invoiceNumber", "") or "")
        if num.startswith("PRO-"):
            return "proforma"
        return "quotation"
    return "invoice"


@cache.memoize(timeout=30)
def _cached_invoices(owner_uid, sandbox, quotations_only, include_all, company_id=None):
    invoices = []
    if firebase_initialized:
        try:
            coll_name = "sandbox_invoices" if sandbox else "invoices"
            coll_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name)
            if include_all:
                docs = coll_ref.limit(Config.FIRESTORE_MAX_INVOICES).get()
            else:
                docs = coll_ref.where(filter=firestore.FieldFilter("isQuotation", "==", quotations_only)).limit(Config.FIRESTORE_MAX_INVOICES).get()

            for doc in docs:
                data = doc.to_dict()
                document_company_id = data.get("companyId") or data.get("company_id")
                if company_id and document_company_id and document_company_id != company_id:
                    continue
                if data.get("isDeleted") and not include_all:
                    continue

                items = []
                for it in data.get("items", []):
                    items.append({
                        "id": it.get("id", ""),
                        "code": it.get("code", ""),
                        "type": it.get("type", "Bien"),
                        "name": it.get("name", ""),
                        "price": float(it.get("price", 0.0)),
                        "quantity": int(it.get("quantity", 1)),
                        "itbisRate": float(it.get("itbisRate") if it.get("itbisRate") is not None and str(it.get("itbisRate")).strip() != "" else 0.18),
                         "discountRate": float(it.get("discountRate", 0.0)),
                         "originalCost": float(it.get("originalCost", 0.0) or 0.0),
                         "unitCost": float(it.get("unitCost", 0.0) or 0.0),
                         "costPrice": float(it.get("costPrice", 0.0) or 0.0),
                         "subtotal": float(it.get("subtotal", 0.0)),
                        "itbisAmount": float(it.get("itbisAmount", it.get("itbis_amount", 0.0))),
                        "total": float(it.get("total", 0.0)),
                        "codigoImpuesto": it.get("codigoImpuesto", ""),
                        "tasaImpuestoAdicional": float(it.get("tasaImpuestoAdicional", 0.0)),
                        "gradosAlcohol": float(it.get("gradosAlcohol", 0.0)),
                        "cantidadReferencia": float(it.get("cantidadReferencia", 0.0)),
                        "subcantidad": float(it.get("subcantidad", 1.0)),
                        "precioReferencia": float(it.get("precioReferencia", 0.0)),
                        "isc_especifico_amount": float(it.get("isc_especifico_amount", it.get("iscEspecificoAmount", 0.0))),
                        "isc_advalorem_amount": float(it.get("isc_advalorem_amount", it.get("iscAdValoremAmount", 0.0))),
                        "otros_impuestos_amount": float(it.get("otros_impuestos_amount", it.get("otrosImpuestosAmount", 0.0)))
                    })

                agreement = data.get("paymentAgreement") or {
                    "enabled": False,
                    "installmentsCount": 1,
                    "frequency": "mensual",
                    "lateFeePercentage": 5.0
                }

                net_payable = float(data.get("netPayable", 0.0))
                status = data.get("status", "Borrador")

                due_date_str = serialize_field(data.get("dueDate"))
                if status in ["Emitida", "Parcialmente Cobrada"] and due_date_str:
                    due_date_clean = due_date_str[:10]
                    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    if due_date_clean < today_str:
                        status = "Vencida"

                total_paid = float(data.get("totalPaid", data.get("netPayable", 0.0) if status == "Cobrada" else 0.0))
                remaining_balance = float(data.get("remainingBalance", 0.0 if status == "Cobrada" else data.get("netPayable", 0.0)))

                # Solo forzar Cobrada si hay pagos registrados y el saldo es 0
                if remaining_balance <= 0.01 and total_paid > 0.01:
                    status = "Cobrada"

                installments = data.get("installments")
                if not installments:
                    installments = [{
                        "id": "cuota-unica-default",
                        "installmentNumber": 1,
                        "amount": net_payable,
                        "dueDate": serialize_field(data.get("dueDate")),
                        "status": "Saldada" if status == "Cobrada" else "Pendiente",
                        "paidAmount": total_paid,
                        "remainingBalance": remaining_balance
                    }]
                else:
                    formatted_installments = []
                    for inst in installments:
                        formatted_installments.append({
                            "id": inst.get("id", str(uuid.uuid4())),
                            "installmentNumber": int(inst.get("installmentNumber", 1)),
                            "amount": float(inst.get("amount", 0.0)),
                            "dueDate": serialize_field(inst.get("dueDate")),
                            "status": inst.get("status", "Pendiente"),
                            "paidAmount": float(inst.get("paidAmount", 0.0)),
                            "remainingBalance": float(inst.get("remainingBalance", 0.0))
                        })
                    installments = formatted_installments

                dgii_status = data.get("dgiiStatus")
                if not dgii_status:
                    if data.get("emisionMode") == "FALLBACK":
                        dgii_status = "CONTINGENCY"
                    elif data.get("isSyncedWithDGII"):
                        dgii_status = "ACCEPTED"
                    elif data.get("status") == "Pendiente DGII":
                        dgii_status = "PENDING"
                    else:
                        dgii_status = ""

                invoices.append({
                    "id": doc.id,
                    "invoiceNumber": data.get("invoiceNumber", ""),
                    "date": serialize_field(data.get("date")),
                    "dueDate": serialize_field(data.get("dueDate")),
                    "clientId": data.get("clientId", ""),
                    "clientName": data.get("clientName", ""),
                    "clientRNC": data.get("clientRNC", ""),
                    "status": status,
                    "ecfType": data.get("ecfType", "Factura de Consumo (E32)"),
                    "encf": data.get("encf", ""),
                    "xmlSignature": data.get("xmlSignature", ""),
                    "qrCodeURL": data.get("qrCodeURL", ""),
                    "trackId": data.get("trackId", ""),
                    "codigoSeguridad": data.get("codigoSeguridad", ""),
                    "isSyncedWithDGII": bool(data.get("isSyncedWithDGII", False)),
                    "emisionMode": data.get("emisionMode", ""),
                    "dgiiStatus": dgii_status,
                    "contingencyEmittedAt": serialize_field(data.get("contingencyEmittedAt")),
                    "creditedAmount": float(data.get("creditedAmount", 0.0)),
                    "retainedISR": float(data.get("retainedISR", 0.0)),
                    "retainedITBIS": float(data.get("retainedITBIS", 0.0)),
                    "netPayable": net_payable,
                    "subtotal": float(data.get("subtotal", 0.0)),
                    "totalITBIS": float(data.get("totalITBIS", 0.0)),
                    "total": float(data.get("total", 0.0)),
                    "isQuotation": bool(data.get("isQuotation", False)),
                    "documentType": _resolve_document_type(data),
                    "isConvertedToInvoice": bool(data.get("isConvertedToInvoice", False)),
                    "notes": data.get("notes", ""),
                    "comentario": data.get("comentario", ""),
                    "footer": data.get("footer", ""),
                    "isRecurring": bool(data.get("isRecurring", False)),
                    "recurrenceInterval": data.get("recurrenceInterval", "mensual"),
                    "nextOccurrenceDate": serialize_field(data.get("nextOccurrenceDate")),
                    "firebasePDFURL": data.get("firebasePDFURL", ""),
                    "firebaseXMLURL": data.get("firebaseXMLURL", ""),
                    "currency": data.get("currency", "DOP"),
                    "paymentType": data.get("paymentType", "Contado"),
                    "paymentMethod": data.get("paymentMethod", "Efectivo"),
                    "incomeType": data.get("incomeType", "01 - Ingresos por operaciones"),
                    "customFields": data.get("customFields", []),
                    "exchangeRate": float(data.get("exchangeRate", 1.0)),
                    "bank": data.get("bank", ""),
                    "referenceNumber": data.get("referenceNumber", ""),
                    "paymentDate": serialize_field(data.get("paymentDate")),
                    "totalPaid": total_paid,
                    "remainingBalance": remaining_balance,
                    "paymentAgreement": agreement,
                    "installments": installments,
                    "branchId": data.get("branchId", "default-sucursal-principal"),
                    "projectId": data.get("projectId"),
                    "createdAt": serialize_field(data.get("createdAt")),
                         "items": items,
                         "pendingPaymentProof": data.get("pendingPaymentProof"),
                    "isProfessional": data.get("isProfessional", False),
                    "professionalData": data.get("professionalData", {}),
                    "registeredBy": data.get("registeredBy", ""),
                    "includeInRui": bool(data.get("includeInRui", True)),
                    "ruiId": data.get("ruiId", ""),
                    "ruiNcf": data.get("ruiNcf", ""),
                    "excludeFromRuiReason": data.get("excludeFromRuiReason", ""),
                    "contractId": data.get("contractId") or data.get("contract_id") or "",
                    "contractNumber": data.get("contractNumber", ""),
                    "occurrenceId": data.get("occurrenceId", "")
                })
            invoices.sort(key=lambda x: x["date"] or "", reverse=True)
        except Exception as e:
            print(f"⚠️ Error al obtener facturas desde Firestore: {e}")
    return invoices


@cache.memoize(timeout=60)
def _cached_contingency_invoices(owner_uid, sandbox, company_id=None):
    invoices = []
    if firebase_initialized:
        try:
            coll_name = "sandbox_invoices" if sandbox else "invoices"
            docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name) \
                .where(filter=firestore.FieldFilter("emisionMode", "==", "FALLBACK")) \
                .limit(500).get()

            for doc in docs:
                data = doc.to_dict()
                if data.get("isDeleted"):
                    continue

                items = []
                for it in data.get("items", []):
                    items.append({
                        "id": it.get("id", ""),
                        "code": it.get("code", ""),
                        "type": it.get("type", "Bien"),
                        "name": it.get("name", ""),
                        "price": float(it.get("price", 0.0)),
                        "quantity": int(it.get("quantity", 1)),
                        "itbisRate": float(it.get("itbisRate") if it.get("itbisRate") is not None and str(it.get("itbisRate")).strip() != "" else 0.18),
                    "discountRate": float(it.get("discountRate", 0.0)),
                    "originalCost": float(it.get("originalCost", 0.0) or 0.0),
                    "unitCost": float(it.get("unitCost", 0.0) or 0.0),
                    "costPrice": float(it.get("costPrice", 0.0) or 0.0),
                    "subtotal": float(it.get("subtotal", 0.0)),
                        "itbisAmount": float(it.get("itbisAmount", it.get("itbis_amount", 0.0))),
                        "total": float(it.get("total", 0.0)),
                        "codigoImpuesto": it.get("codigoImpuesto", ""),
                        "tasaImpuestoAdicional": float(it.get("tasaImpuestoAdicional", 0.0)),
                        "gradosAlcohol": float(it.get("gradosAlcohol", 0.0)),
                        "cantidadReferencia": float(it.get("cantidadReferencia", 0.0)),
                        "subcantidad": float(it.get("subcantidad", 1.0)),
                        "precioReferencia": float(it.get("precioReferencia", 0.0)),
                        "isc_especifico_amount": float(it.get("isc_especifico_amount", it.get("iscEspecificoAmount", 0.0))),
                        "isc_advalorem_amount": float(it.get("isc_advalorem_amount", it.get("iscAdValoremAmount", 0.0))),
                        "otros_impuestos_amount": float(it.get("otros_impuestos_amount", it.get("otrosImpuestosAmount", 0.0)))
                    })

                if data.get("emisionMode") == "FALLBACK" and not data.get("isSyncedWithDGII", True):
                    total_paid = float(data.get("totalPaid", 0.0))
                    net_payable = float(data.get("netPayable", data.get("total", 0.0)))

                    invoices.append({
                        "id": doc.id,
                        "invoiceNumber": data.get("invoiceNumber", ""),
                        "date": serialize_field(data.get("date")),
                        "dueDate": serialize_field(data.get("dueDate")),
                        "clientId": data.get("clientId", ""),
                        "clientName": data.get("clientName", ""),
                        "clientRNC": data.get("clientRNC", ""),
                        "status": data.get("status", "Borrador"),
                        "ecfType": data.get("ecfType", "Factura de Consumo (E32)"),
                        "encf": data.get("encf", ""),
                        "trackId": data.get("trackId", ""),
                        "codigoSeguridad": data.get("codigoSeguridad", ""),
                        "emisionMode": "FALLBACK",
                        "isSyncedWithDGII": False,
                        "contingencyEmittedAt": serialize_field(data.get("contingencyEmittedAt")),
                        "netPayable": net_payable,
                        "subtotal": float(data.get("subtotal", 0.0)),
                        "totalITBIS": float(data.get("totalITBIS", 0.0)),
                        "total": float(data.get("total", 0.0)),
                        "currency": data.get("currency", "DOP"),
                        "paymentMethod": data.get("paymentMethod", "Efectivo"),
                        "paymentType": data.get("paymentType", "Contado"),
                        "totalPaid": total_paid,
                        "syncAttempts": int(data.get("syncAttempts", 0)),
                        "lastSyncAttempt": data.get("lastSyncAttempt", ""),
                        "items": items,
                    })

            invoices.sort(key=lambda x: x["date"] or "", reverse=True)
        except Exception as e:
            print(f"⚠️ Error al obtener facturas en contingencia desde Firestore: {e}")
    return invoices


@cache.memoize(timeout=120)
def _cached_pending_api_invoices(owner_uid, sandbox, company_id=None):
    """Facturas emitidas en modo API que DGII devolvió PENDING en la recepción y
    aún no han sido reconciliadas (status Pendiente DGII). Se reconcilian vía
    consulta de estado (check_status) en lugar de re-emitir (evita duplicar eNCF)."""
    invoices = []
    if firebase_initialized:
        try:
            coll_name = "sandbox_invoices" if sandbox else "invoices"
            docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name) \
                .where(filter=firestore.FieldFilter("dgiiStatus", "==", "PENDING")) \
                .limit(500).get()

            for doc in docs:
                data = doc.to_dict()
                if data.get("isDeleted"):
                    continue
                if data.get("emisionMode") != "API":
                    continue
                if data.get("status") != "Pendiente DGII":
                    continue
                invoices.append({
                    "id": doc.id,
                    "invoiceNumber": data.get("invoiceNumber", ""),
                    "date": serialize_field(data.get("date")),
                    "clientName": data.get("clientName", ""),
                    "clientRNC": data.get("clientRNC", ""),
                    "status": data.get("status", "Borrador"),
                    "ecfType": data.get("ecfType", "Factura de Consumo (E32)"),
                    "encf": data.get("encf", ""),
                    "emisionMode": "API",
                    "isSyncedWithDGII": False,
                    "dgiiStatus": "PENDING",
                    "trackId": data.get("trackId", ""),
                    "xmlSignature": data.get("xmlSignature", ""),
                    "netPayable": float(data.get("netPayable", data.get("total", 0.0))),
                    "total": float(data.get("total", 0.0)),
                    "totalPaid": float(data.get("totalPaid", 0.0)),
                    "pendingSyncAttempts": int(data.get("pendingSyncAttempts", 0)),
                    "lastPendingCheckAt": data.get("lastPendingCheckAt", ""),
                })

            invoices.sort(key=lambda x: x["date"] or "", reverse=True)
        except Exception as e:
            print(f"⚠️ Error al obtener facturas PENDING (API) desde Firestore: {e}")
    return invoices


@cache.memoize(timeout=120)
def _cached_user_notifications(user_uid, limit):
    notifications = []
    if firebase_initialized:
        try:
            docs = db_firestore.collection("users").document(user_uid).collection("notifications").order_by("createdAt", direction="DESCENDING").limit(limit).get()
            for doc in docs:
                data = doc.to_dict()
                data["id"] = doc.id
                notifications.append(data)
        except Exception as e:
            print(f"⚠️ Fallo al obtener notificaciones de usuario de Firestore: {e}")
    return notifications


@cache.memoize(timeout=60)
def _cached_crm_contacts(owner_uid, sandbox):
    from datetime import datetime, timezone
    clients = _cached_clients(owner_uid, sandbox)
    invoices = _cached_invoices(owner_uid, sandbox, quotations_only=False, include_all=False)
    
    real_invoices = [inv for inv in invoices if not inv.get('isQuotation') and inv.get('status') not in ['Anulada', 'Borrador', 'Pagado pero no emitido']]
    
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    crm_contacts = []
    
    for c in clients:
        c_id = c['id']
        c_sales = [inv for inv in real_invoices if inv['clientId'] == c_id]
        total_cxc = sum(inv['netPayable'] for inv in c_sales if inv['status'] in ['Emitida', 'Vencida'])
        
        if (c.get('nextContactDate') and c['nextContactDate'][:10] == today_str) or total_cxc > 0.0:
            contact = c.copy()
            contact['total_cxc'] = total_cxc
            crm_contacts.append(contact)

    return crm_contacts


@cache.memoize(timeout=30)
def _cached_plan(plan_id, plan_version=0):
    if firebase_initialized and plan_id:
        try:
            doc = db_firestore.collection('plans').document(plan_id).get()
            if doc.exists:
                data = doc.to_dict()
                data['id'] = doc.id
                return data
        except Exception as e:
            print(f"⚠️ Error al obtener plan {plan_id} de Firestore: {e}")
    return None


@cache.memoize(timeout=300)
def _cached_associated_companies(uid):
    """Retorna las empresas asociadas al usuario desde company_memberships (fuente de verdad).
    Fallback: companies por owner_uid si no hay memberships."""
    companies = []
    if not firebase_initialized:
        return companies
    try:
        mem_docs = db_firestore.collection("company_memberships") \
            .where(filter=firestore.FieldFilter("uid", "==", uid)) \
            .where(filter=firestore.FieldFilter("status", "==", "active")) \
            .get()
        for mem in mem_docs:
            mem_data = mem.to_dict()
            cid = mem_data.get("company_id", "")
            if cid and not any(c.get("company_id") == cid for c in companies):
                comp = DatabaseService.get_company(cid)
                if comp:
                    companies.append({
                        "company_id": cid,
                        "ownerUID": comp.get("owner_uid", ""),
                        "companyName": comp.get("company_name") or comp.get("name", "Empresa"),
                        "role": mem_data.get("role", "employee"),
                        "logoUrl": comp.get("logo_url", ""),
                        "logoBase64": comp.get("logo_base64", "")
                    })
    except Exception as e:
        print(f"⚠️ Error en consulta de company_memberships: {e}")
    if not companies:
        try:
            owned = DatabaseService.get_companies_by_owner(uid)
            for comp in owned:
                cid = comp.get("id", "")
                if cid and not any(c.get("company_id") == cid for c in companies):
                    companies.append({
                        "company_id": cid,
                        "ownerUID": comp.get("owner_uid", ""),
                        "companyName": comp.get("company_name") or comp.get("name", "Empresa"),
                        "role": "owner",
                        "logoUrl": comp.get("logo_url", ""),
                        "logoBase64": comp.get("logo_base64", "")
                    })
        except Exception as e:
            print(f"⚠️ Error en fallback companies by owner_uid: {e}")
    return companies


def _invalidate_crm_contacts(owner_uid, company_id=None):
    try:
        from app.services.crm_service import CRMService
        CRMService.invalidate_commitments_cache(company_id=company_id)
    except Exception:
        pass
    try:
        cache.delete_memoized(_cached_crm_contacts, owner_uid, True)
        cache.delete_memoized(_cached_crm_contacts, owner_uid, False)
    except Exception as e:
        print(f"⚠️ Error al invalidar caché de CRM para {owner_uid}: {e}")


def _invalidate_clients(owner_uid, company_id=None):
    try:
        cache.delete_memoized(_cached_clients, owner_uid, True, company_id)
        cache.delete_memoized(_cached_clients, owner_uid, False, company_id)
    except Exception as e:
        print(f"⚠️ Error al invalidar caché de clientes para {owner_uid}: {e}")


def _invalidate_expenses(owner_uid, company_id=None):
    try:
        cache.delete_memoized(_cached_expenses, owner_uid, True, company_id)
        cache.delete_memoized(_cached_expenses, owner_uid, False, company_id)
    except Exception as e:
        print(f"⚠️ Error al invalidar caché de gastos para {owner_uid}: {e}")


def _invalidate_items(owner_uid, company_id=None):
    try:
        cache.delete_memoized(_cached_items, owner_uid, True, company_id)
        cache.delete_memoized(_cached_items, owner_uid, False, company_id)
    except Exception as e:
        print(f"⚠️ Error al invalidar caché de ítems para {owner_uid}: {e}")


def _invalidate_sequences(owner_uid, company_id=None):
    try:
        cache.delete_memoized(_cached_sequences, owner_uid, True, company_id)
        cache.delete_memoized(_cached_sequences, owner_uid, False, company_id)
    except Exception as e:
        print(f"⚠️ Error al invalidar caché de secuencias para {owner_uid}: {e}")


def _invalidate_invoices(owner_uid, company_id=None):
    try:
        for sandbox in [True, False]:
            cache.delete_memoized(_cached_contingency_invoices, owner_uid, sandbox, company_id)
            cache.delete_memoized(_cached_pending_api_invoices, owner_uid, sandbox, company_id)
            for quotations_only in [True, False]:
                for include_all in [True, False]:
                    cache.delete_memoized(_cached_invoices, owner_uid, sandbox, quotations_only, include_all, company_id)
    except Exception as e:
        print(f"⚠️ Error al invalidar caché de facturas para {owner_uid}: {e}")


def _invalidate_client_advances(owner_uid):
    pass


def clear_db_cache(pattern=None):
    """Limpia la caché de consultas Firestore. Útil tras operaciones de escritura."""
    cache.clear()


def serialize_field(val):
    """Convierte campos de Firestore (como DatetimeWithNanoseconds o Timestamp) a strings."""
    if val is None:
        return None
    if hasattr(val, "isoformat"):
        return val.isoformat()
    if hasattr(val, "strftime"):
        return val.strftime("%Y-%m-%dT%H:%M:%S")
    return str(val)


import copy
import math


def _deepcopy_dict(d):
    return copy.deepcopy(d)


def _sanitize_for_firestore(obj):
    """Convierte datos no compatibles con Firestore (inf, nan, arrays anidados)."""
    if isinstance(obj, dict):
        return {k: _sanitize_for_firestore(v) for k, v in obj.items()}
    elif isinstance(obj, (list, tuple)):
        if len(obj) == 3 and all(isinstance(x, (int, float)) for x in obj):
            return {"l": float(obj[0]), "r": float(obj[1]), "f": float(obj[2])}
        return [_sanitize_for_firestore(item) for item in obj]
    elif isinstance(obj, float):
        if math.isinf(obj) and obj > 0:
            return 999999999.0
        elif math.isinf(obj) and obj < 0:
            return -999999999.0
        elif math.isnan(obj):
            return 0.0
    return obj


def _restore_inf_values(obj):
    """Restaura maps de brackets a tuplas y 999999999.0 a float('inf')."""
    if isinstance(obj, float) and obj >= 999999999.0:
        return float("inf")
    if isinstance(obj, dict):
        if set(obj.keys()) == {"l", "r", "f"}:
            limit = obj["l"] if obj["l"] < 999999999.0 else float("inf")
            return [limit, float(obj["r"]), float(obj["f"])]
        return {k: _restore_inf_values(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_restore_inf_values(item) for item in obj]
    return obj


# Cache de uso de almacenamiento (1h TTL) para evitar listar blobs repetidamente
_storage_usage_cache = {}
_storage_cache_ttl = 3600  # 1 hora


def _invalidate_storage_cache(owner_uid):
    """Invalida el cache de storage para un owner después de upload/delete."""
    _storage_usage_cache.pop(owner_uid, None)


def _prune_storage_cache():
    """Elimina entradas expiradas del cache de storage."""
    now = time.time()
    expired = [k for k, v in _storage_usage_cache.items() if now - v.get("ts", 0) > _storage_cache_ttl]
    for k in expired:
        _storage_usage_cache.pop(k, None)


def require_company_id(company_id, context="unknown"):
    """Assert de runtime: company_id debe ser un string no vacío.
    Úselo en entry points de servicios críticos (Payroll, TSS, Inventario)
    para detectar llamadas legacy que pasan owner_uid en lugar de company_id."""
    if not company_id or not isinstance(company_id, str):
        import inspect
        caller = inspect.stack()[1]
        raise RuntimeError(
            f"[company_id guard] {context}: se recibió company_id={company_id!r} "
            f"(tipo={type(company_id).__name__}) desde {caller.filename}:{caller.lineno}. "
            "¿Estás pasando owner_uid en lugar de company_id?"
        )

def _resolve_company_id(owner_uid):
    """Resuelve company_id desde owner_uid solo cuando NO es ambiguo.

    Un owner puede tener varias empresas. Adivinar "la más reciente" mezcla
    datos entre empresas distintas; por eso este bridge legacy es fail-closed:
    únicamente resuelve cuando el owner tiene exactamente una empresa.
    Con 0 o >1 empresas devuelve None y el caller debe usar la empresa activa
    de la sesión (selected_company_id) o pasar company_id explícito.
    """
    if not owner_uid:
        return None
    try:
        docs = db_firestore.collection("companies").where(filter=firestore.FieldFilter("owner_uid", "==", owner_uid)).get()
        company_ids = [d.id for d in docs]
        if len(company_ids) == 1:
            return company_ids[0]
        if len(company_ids) > 1:
            print(
                f"⚠️ [_resolve_company_id] owner {owner_uid} tiene "
                f"{len(company_ids)} empresas: se requiere company_id explícito "
                f"(empresa activa de la sesión). No se adivina."
            )
        return None
    except Exception:
        return None

def _resolve_owner_uid(company_id):
    """Resuelve owner_uid desde company_id (lookup directo)."""
    if not company_id:
        return None
    try:
        doc = db_firestore.collection("companies").document(company_id).get()
        if doc.exists:
            return doc.to_dict().get("owner_uid", "")
    except Exception:
        pass
    return None

def _company_coll(*, company_id=None, coll_name=None, owner_uid=None):
    resolved_cid = company_id
    if resolved_cid is None and owner_uid is not None:
        resolved_cid = _resolve_company_id(owner_uid)
    if resolved_cid:
        return db_firestore.collection("companies").document(resolved_cid).collection(coll_name)
    # No usar users/{owner_uid} como sustituto silencioso del ambito de
    # compania. Los callers legacy deben migrar y proporcionar company_id.
    return None


def run_firestore_transaction(func, *args, **kwargs):
    """Ejecuta ``func(transaction, *args, **kwargs)`` dentro de una transacción Firestore.

    Firestore reintenta automáticamente la transacción ante conflictos de
    concurrencia (``Aborted``), garantizando que lecturas y escrituras sobre los
    mismos documentos sean atómicas.
    """
    from google.cloud.firestore import transactional

    transaction = db_firestore.transaction()

    @transactional
    def _run(tx):
        return func(tx, *args, **kwargs)

    return _run(transaction)


# =========================================================================
# CAJA / POS — constantes, excepciones y helpers monetarios
# =========================================================================

CASH_LOCK_ACTIVE = "ACTIVE"
CASH_LOCK_CLOSING = "CLOSING"
CASH_LOCK_CLOSED = "CLOSED"

IDEMPOTENCY_PENDING = "PENDING"
IDEMPOTENCY_COMPLETED = "COMPLETED"
IDEMPOTENCY_FAILED = "FAILED"

# TTL (segundos) de los leases. El lock de caja se renueva en cada venta;
# el de idempotencia permite recuperar operaciones PENDING huérfanas.
CASH_LOCK_LEASE_TTL = 300
IDEMPOTENCY_LEASE_TTL = 120


class CashRegisterOccupiedError(Exception):
    """La caja física ya tiene una sesión activa (OPEN/CLOSING)."""


class CashShiftLockError(Exception):
    """La sesión no está en estado ACTIVE; la operación no puede confirmar."""


class CashIdempotencyConflictError(Exception):
    """La clave de idempotencia está en uso por otra operación en curso."""


class CashAuthorizationError(Exception):
    """Falla al autorizar un movimiento (PIN, SoD o límite)."""


class CashTransferError(Exception):
    """Falla al registrar una transferencia entre cajas."""


# =========================================================================
# Taxonomía de movimientos de caja (Fase 2)
# =========================================================================

CASH_TYPE_SALE = "SALE"
CASH_TYPE_CASH_IN = "CASH_IN"
CASH_TYPE_CASH_OUT = "CASH_OUT"
CASH_TYPE_CASH_DROP = "CASH_DROP"
CASH_TYPE_EXPENSE = "EXPENSE"
CASH_TYPE_FUND_IN = "FUND_IN"
CASH_TYPE_FUND_OUT = "FUND_OUT"
CASH_TYPE_TRANSFER_IN = "TRANSFER_IN"
CASH_TYPE_TRANSFER_OUT = "TRANSFER_OUT"
CASH_TYPE_REFUND = "REFUND"

CASH_MANUAL_TYPES = (
    CASH_TYPE_CASH_IN, CASH_TYPE_CASH_OUT, CASH_TYPE_CASH_DROP,
    CASH_TYPE_EXPENSE, CASH_TYPE_FUND_IN, CASH_TYPE_FUND_OUT,
    CASH_TYPE_TRANSFER_IN, CASH_TYPE_TRANSFER_OUT,
)

# Tipos que aumentan el efectivo esperado
CASH_INFLOW_TYPES = (CASH_TYPE_SALE, CASH_TYPE_CASH_IN, CASH_TYPE_FUND_IN, CASH_TYPE_TRANSFER_IN)
# Tipos que disminuyen el efectivo esperado
CASH_OUTFLOW_TYPES = (
    CASH_TYPE_CASH_OUT, CASH_TYPE_CASH_DROP, CASH_TYPE_EXPENSE,
    CASH_TYPE_FUND_OUT, CASH_TYPE_TRANSFER_OUT, CASH_TYPE_REFUND,
)

# Tipos que SIEMPRE requieren autorización de supervisor (PIN)
CASH_SUPERVISOR_TYPES = (
    CASH_TYPE_CASH_OUT, CASH_TYPE_CASH_DROP, CASH_TYPE_FUND_IN,
    CASH_TYPE_FUND_OUT, CASH_TYPE_TRANSFER_IN, CASH_TYPE_TRANSFER_OUT,
    CASH_TYPE_REFUND,
)
# Tipos con límite configurable (cajero hasta el límite, supervisor por encima)
CASH_LIMIT_TYPES = (CASH_TYPE_CASH_IN, CASH_TYPE_EXPENSE)

# Mapeo retrocompatible de tipos legacy
LEGACY_CASH_TYPE_MAP = {"IN": CASH_TYPE_CASH_IN, "OUT": CASH_TYPE_CASH_OUT}

# Límites monetarios por defecto (por tipo y moneda). `None` = sin límite.
POS_CASH_LIMITS_DEFAULTS = {
    CASH_TYPE_CASH_IN: {"DOP": None, "USD": None},
    CASH_TYPE_EXPENSE: {"DOP": 50000.0, "USD": None},
    CASH_TYPE_CASH_OUT: {"DOP": None, "USD": None},
}

POS_CASH_CURRENCIES = ("DOP", "USD")


def normalize_cash_type(raw_type):
    """Normaliza un tipo de movimiento (incluye el mapeo legacy IN/OUT)."""
    t = str(raw_type or "").strip().upper()
    return LEGACY_CASH_TYPE_MAP.get(t, t)


def _money(value, default="0.00"):
    """Convierte un valor a Decimal de forma segura (evita float para sumas)."""
    try:
        return Decimal(str(value))
    except (TypeError, ValueError, InvalidOperation):
        return Decimal(str(default))


def _money_round(value):
    """Redondea a 2 decimales con ROUND_HALF_UP y devuelve float (para Firestore)."""
    return float(_money(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


class DatabaseService:

    _resolve_company_id = staticmethod(_resolve_company_id)

    @classmethod
    def init_local_db(cls):
        """Verifica la conexión con Firebase y registra el usuario Administrador Demo en la nube si no existe."""
        if not firebase_initialized:
            raise RuntimeError("El SDK de Firebase Admin NO está inicializado. Coloca el archivo firebase-adminsdk.json en la raíz del proyecto para poder operar.")
            
        print("🔥 Firebase Admin SDK verificado exitosamente.")
        
        try:
            demo_email = "propietario@vykcore.com"
            try:
                auth.get_user_by_email(demo_email)
                print(f"👤 Usuario Administrador Demo '{demo_email}' ya está registrado en Firebase Auth.")
            except auth.UserNotFoundError:
                print(f"👤 Registrando Usuario Administrador Demo '{demo_email}' en Firebase Auth...")
                demo_password = os.getenv('DEMO_USER_PASSWORD', 'password123')
                cls.register_user(
                    email=demo_email,
                    password=demo_password,
                    name="Propietario Demo",
                    role="owner"
                )
                print(f"👤 Usuario Administrador Demo '{demo_email}' registrado exitosamente en Firebase Auth y Firestore.")
        except Exception as e:
            print(f"⚠️ Error al inicializar el usuario demo en Firebase: {e}")

    @classmethod
    def firebase_rest_auth(cls, email, password, signup=False):
        """Interactúa con la API REST de Firebase Auth usando la clave de API del cliente."""
        if not Config.FIREBASE_API_KEY:
            return None
        
        endpoint = "signUp" if signup else "signInWithPassword"
        url = f"https://identitytoolkit.googleapis.com/v1/accounts:{endpoint}?key={Config.FIREBASE_API_KEY}"
        payload = {
            "email": email,
            "password": password,
            "returnSecureToken": True
        }
        try:
            response = requests.post(url, json=payload, timeout=10)
            if response.status_code == 200:
                return response.json()
            else:
                print(f"⚠️ Firebase REST Auth {endpoint} error: {response.text}")
        except Exception as e:
            print(f"❌ Error conectando con API REST de Firebase Auth: {e}")
        return None

    @classmethod
    def register_user(cls, email, password, name, role="owner", owner_uid=None, can_manage_own_company=None, company_id=None):
        """Registra un nuevo usuario en Firebase Auth y Firestore vinculándolo a la empresa indicada."""
        uid = str(uuid.uuid4())
        created_at = datetime.now(timezone.utc).isoformat()
        resolved_owner_uid = owner_uid if owner_uid else uid

        if can_manage_own_company is None:
            can_manage_own_company = True if role == "owner" else False

        if not firebase_initialized:
            raise RuntimeError("El SDK de Firebase Admin no está inicializado. No se puede registrar el usuario.")

        # 1. Registrar o recuperar en Firebase Auth
        existing_auth_user = None
        try:
            existing_auth_user = auth.get_user_by_email(email)
            uid = existing_auth_user.uid
            resolved_owner_uid = owner_uid if owner_uid else uid
            print(f"ℹ️ El usuario con email '{email}' ya existe en Firebase Auth con UID '{uid}'. Se asociará esta cuenta.")
        except auth.UserNotFoundError:
            pass
        except Exception as e:
            print(f"⚠️ Error al buscar usuario por email en Firebase Auth: {e}")

        if not existing_auth_user:
            try:
                if Config.FIREBASE_API_KEY:
                    res = cls.firebase_rest_auth(email, password, signup=True)
                    if res:
                        uid = res["localId"]
                        resolved_owner_uid = owner_uid if owner_uid else uid
                    else:
                        # Si falló la API REST, podría ser por email duplicado. Intentar buscarlo de todos modos.
                        try:
                            existing_auth_user = auth.get_user_by_email(email)
                            uid = existing_auth_user.uid
                            resolved_owner_uid = owner_uid if owner_uid else uid
                        except Exception:
                            raise ValueError("No se pudo registrar el usuario a través de la API REST de Firebase y tampoco se encontró por email.")
                else:
                    user_record = auth.create_user(
                        email=email,
                        password=password,
                        display_name=name,
                        uid=uid
                    )
                    uid = user_record.uid
                    resolved_owner_uid = owner_uid if owner_uid else uid
            except Exception as e:
                if "EMAIL_EXISTS" in str(e) or "already in use" in str(e):
                    try:
                        user_record = auth.get_user_by_email(email)
                        uid = user_record.uid
                        resolved_owner_uid = owner_uid if owner_uid else uid
                    except Exception:
                        raise e
                else:
                    raise e


        # Determinar la empresa destino con prioridad:
        # 1) company_id explícito pasado al registrar
        # 2) primera compañía del owner o fallback legacy
        target_company_id = company_id
        if not target_company_id and owner_uid and uid != owner_uid:
            owner_companies = cls.get_companies_by_owner(owner_uid)
            target_company_id = owner_companies[0]["id"] if owner_companies else _resolve_company_id(owner_uid)

        # 2. Guardar/Actualizar perfil del usuario en Firestore sin sobrescribir si ya existe
        doc_ref = db_firestore.collection("users").document(uid).collection("config").document("user_profile")
        doc_snap = doc_ref.get()
        
        if doc_snap.exists:
            existing_data = doc_snap.to_dict()
            # Conservar ownerUID y rol original
            resolved_owner_uid = existing_data.get("ownerUID", uid)
            role = existing_data.get("role", "owner")
            
            current_can_manage = existing_data.get("canManageOwnCompany", can_manage_own_company)
            
            update_fields = {
                "canManageOwnCompany": current_can_manage
            }
            if target_company_id and not existing_data.get("default_company_id"):
                update_fields["default_company_id"] = target_company_id
                existing_data["default_company_id"] = target_company_id

            doc_ref.update(update_fields)
            
            profile_data = existing_data
            profile_data["uid"] = uid
            profile_data["canManageOwnCompany"] = current_can_manage
        else:
            # Crear perfil nuevo para nuevo usuario
            profile_data = {
                "uid": uid,
                "ownerUID": resolved_owner_uid,
                "role": role,
                "name": name,
                "email": email,
                "phone": "",
                "address": "",
                "canManageOwnCompany": can_manage_own_company,
                "permissions": {
                    "canInvoice": True,
                    "canExpenses": True,
                    "canClients": True,
                    "canModifySettings": True,
                    "canManageInventory": True,
                    "canManagePOS": True,
                    "canViewDashboard": True,
                    "canManageCXC": True,
                    "canManageCXP": True,
                    "canManageContracts": True,
                    "canManageCommissions": True,
                    "canViewBI": True,
                    "canViewAuditLog": False,
                    "isPosSupervisor": False,
                    "canViewSubscription": True,
                    "canToggleSandbox": True,
                    "canManageNotes": True,
                    "canManageSuppliers": True,
                    "canManagePurchaseCXP": True,
                    "canUseChatbot": False,
                    "canAccounting": True,
                    "canAccountingDashboard": True,
                    "canAccountingChart": True,
                    "canAccountingJournal": True,
                    "canAccountingReports": True,
                    "canAccountingFixedAssets": True,
                    "canAccountingFiscalPeriods": True,
                    "canAccountingSettings": True,
                    "canManageTools": True,
                    "canHR": True,
                    "canVoidInvoice": False,
                    "canVoidSupplierInvoice": False,
                    "canVoidPayment": False,
                    "canCreateSupplier": True,
                    "canCreateClient": True,
                    "canDeleteClient": False,
                    "canApprovePayments": False,
                    "canApprovePayroll": False,
                    "canApproveExpenses": False,
                    "canSupervisePOS": False,
                    "canAssignApprovers": False,
                },
                "createdAt": created_at,
                "posSupervisorPin": ""
            }
            
            if target_company_id:
                profile_data["default_company_id"] = target_company_id

            # Inicializar su propia empresa
            if can_manage_own_company:
                own_comp = cls.get_company_profile(resolved_owner_uid, company_id=resolved_owner_uid) or {}
                new_comp_id = cls.create_company(resolved_owner_uid, own_comp)
                if new_comp_id:
                    profile_data["default_company_id"] = new_comp_id
                    target_company_id = new_comp_id
                    cls.create_membership(
                        uid=uid,
                        company_id=new_comp_id,
                        role=role,
                        permissions=profile_data.get("permissions", {}),
                        invited_by=""
                    )
                
            doc_ref.set(profile_data)
        
        # Si fue invitado o es colaborador, agregar/asegurar membresía en la empresa correspondiente
        if target_company_id and (owner_uid and uid != owner_uid):
            existing_mem = cls.get_membership(uid, target_company_id)
            if not existing_mem:
                cls.create_membership(
                    uid=uid,
                    company_id=target_company_id,
                    role="employee",
                    permissions=profile_data.get("permissions", {}),
                    invited_by=owner_uid
                )
            else:
                cls.update_membership(
                    uid,
                    target_company_id,
                    {
                        "status": "active",
                        "role": "employee",
                        "permissions": profile_data.get("permissions", {}),
                    }
                )
        
        # Guardar en team si es colaborador (companies/{companyId}/team)
        if owner_uid and target_company_id:
            team_data = {
                "uid": uid,
                "name": name,
                "email": email,
                "role": "employee",
                "permissions": profile_data.get("permissions", {}),
                "createdAt": created_at
            }
            ref = cls._company_team_coll(owner_uid, company_id=target_company_id)
            if ref:
                ref.document(uid).set(team_data)
            
        cache.delete_memoized(_cached_user_profile, uid)
        return profile_data

    @classmethod
    def authenticate_user(cls, email, password):
        """Autentica a un usuario interactuando únicamente con Firebase."""
        if not firebase_initialized:
            raise RuntimeError("El SDK de Firebase Admin no está inicializado.")

        firebase_uid = None
        user_record = None
        
        # 1. Intentar verificar credenciales con Firebase Auth REST API si está activo
        if Config.FIREBASE_API_KEY:
            res = cls.firebase_rest_auth(email, password, signup=False)
            if res:
                firebase_uid = res["localId"]
                print(f"✅ Autenticado exitosamente en Firebase Auth. UID: {firebase_uid}")
                try:
                    user_record = auth.get_user(firebase_uid)
                except Exception as e:
                    print(f"⚠️ Error al obtener UserRecord de Firebase: {e}")
        
        if not firebase_uid:
            # Si FIREBASE_API_KEY está configurado y la REST API falló, no permitir fallback.
            # Pero antes, verificar si el usuario está inhabilitado para dar el mensaje de error adecuado.
            if Config.FIREBASE_API_KEY:
                try:
                    user_record = auth.get_user_by_email(email)
                    if user_record.disabled:
                        raise ValueError("Tu cuenta está inhabilitada.")
                except ValueError:
                    raise
                except Exception:
                    pass
                return None
            else:
                # Fallback seguro para desarrollo/pruebas locales si no hay API Key de Firebase Auth completa:
                # Buscamos en Firebase Auth por el email. Si coincide la contraseña demo y no hay API Key, dejamos entrar.
                try:
                    user_record = auth.get_user_by_email(email)
                    firebase_uid = user_record.uid
                    print("⚠️ FIREBASE_API_KEY no configurado en .env. Saltando verificación de contraseña en Auth.")
                except Exception as e:
                    print(f"⚠️ Error buscando usuario por email: {e}")
                    return None

        # Verificar si la cuenta de Firebase está deshabilitada/inhabilitada
        if user_record and user_record.disabled:
            print(f"🚫 Acceso denegado: El usuario '{email}' está inhabilitado en Firebase Authentication.")
            raise ValueError("Tu cuenta está inhabilitada.")

        # 2. Descargar el perfil del usuario desde Firestore
        try:
            doc = db_firestore.collection("users").document(firebase_uid).collection("config").document("user_profile").get()
            if doc.exists:
                data = doc.to_dict()
                created_at = serialize_field(data.get("createdAt"))
                perms = data.get("permissions", {})
                
                profile = {
                    "uid": firebase_uid,
                    "ownerUID": data.get("ownerUID", firebase_uid),
                    "role": data.get("role", "owner"),
                    "name": data.get("name", ""),
                    "email": email,
                    "phone": data.get("phone", ""),
                    "address": data.get("address", ""),
                    "permissions": {
                        "canInvoice": bool(perms.get("canInvoice", True)),
                        "canManageQuotations": bool(perms.get("canManageQuotations", perms.get("canInvoice", True))),
                        "canManageFiscalNotes": bool(perms.get("canManageFiscalNotes", perms.get("canInvoice", True))),
                        "canManageRUI": bool(perms.get("canManageRUI", perms.get("canManagePOS", True))),
                        "canExpenses": bool(perms.get("canExpenses", True)),
                        "canClients": bool(perms.get("canClients", True)),
                        "canCreateClient": bool(perms.get("canCreateClient", perms.get("canClients", True))),
                        "canDeleteClient": bool(perms.get("canDeleteClient", perms.get("canClients", False))),
                        "canModifySettings": bool(perms.get("canModifySettings", True)),
                        "canManageInventory": bool(perms.get("canManageInventory", True)),
                        "canManagePOS": bool(perms.get("canManagePOS", True)),
                        "canViewDashboard": bool(perms.get("canViewDashboard", True)),
                        "canManageCXC": bool(perms.get("canManageCXC", True)),
                        "canManageCXP": bool(perms.get("canManageCXP", True)),
                        "canManageContracts": bool(perms.get("canManageContracts", True)),
                        "canManageCommissions": bool(perms.get("canManageCommissions", True)),
                        "canViewBI": bool(perms.get("canViewBI", True)),
                        "canViewAuditLog": bool(perms.get("canViewAuditLog", False)),
                        "isPosSupervisor": bool(perms.get("isPosSupervisor", False)),
                        "canViewSubscription": bool(perms.get("canViewSubscription", True)),
                        "canToggleSandbox": bool(perms.get("canToggleSandbox", True)),
                        "canManageNotes": bool(perms.get("canManageNotes", True)),
                        "canManageSuppliers": bool(perms.get("canManageSuppliers", True)),
                        "canManagePurchaseCXP": bool(perms.get("canManagePurchaseCXP", True)),
                        "canUseChatbot": bool(perms.get("canUseChatbot", False)),
                        "canAccounting": bool(perms.get("canAccounting", True)),
                        "canManageTools": bool(perms.get("canManageTools", True)),
                        "canHR": bool(perms.get("canHR", True)),
                        "canVoidInvoice": bool(perms.get("canVoidInvoice", False)),
                        "canVoidSupplierInvoice": bool(perms.get("canVoidSupplierInvoice", False)),
                        "canVoidPayment": bool(perms.get("canVoidPayment", False)),
                        "canCreateSupplier": bool(perms.get("canCreateSupplier", True)),
                        "canApprovePayments": bool(perms.get("canApprovePayments", False)),
                        "canApprovePayroll": bool(perms.get("canApprovePayroll", False)),
                        "canApproveExpenses": bool(perms.get("canApproveExpenses", False)),
                        "canSupervisePOS": bool(perms.get("canSupervisePOS", False)),
                        "canAssignApprovers": bool(perms.get("canAssignApprovers", False)),
                        "canManageCatalog": bool(perms.get("canManageCatalog", perms.get("canManageInventory", perms.get("canClients", True)))),
                        "canViewInventoryDashboard": bool(perms.get("canViewInventoryDashboard", perms.get("canManageInventory", True))),
                        "canInventoryKardex": bool(perms.get("canInventoryKardex", perms.get("canManageInventory", True))),
                        "canInventoryReceipts": bool(perms.get("canInventoryReceipts", perms.get("canManageInventory", True))),
                        "canInventoryTransfers": bool(perms.get("canInventoryTransfers", perms.get("canManageInventory", True))),
                        "canInventoryCounts": bool(perms.get("canInventoryCounts", perms.get("canManageInventory", True))),
                        "canInventoryLots": bool(perms.get("canInventoryLots", perms.get("canManageInventory", True))),
                        "canManageWarehouses": bool(perms.get("canManageWarehouses", perms.get("canManageInventory", True))),
                        "canInventoryAdjustments": bool(perms.get("canInventoryAdjustments", perms.get("canManageInventory", True))),
                        "canManagePriceLists": bool(perms.get("canManagePriceLists", perms.get("canManageInventory", perms.get("canInvoice", True)))),
                        "canReportsSales": bool(perms.get("canReportsSales", perms.get("canReports", False))),
                        "canReportsAdmin": bool(perms.get("canReportsAdmin", perms.get("canReports", False))),
                        "canReportsFinancial": bool(perms.get("canReportsFinancial", perms.get("canReports", False))),
                        "canReportsAccounting": bool(perms.get("canReportsAccounting", perms.get("canReports", False))),
                        "canReportsFiscal": bool(perms.get("canReportsFiscal", perms.get("canReports", False))),
                        "canReportsHR": bool(perms.get("canReportsHR", perms.get("canReports", False))),
                        "canAccountingExport": bool(perms.get("canAccountingExport", False)),
                        "canManageAPI": bool(perms.get("canManageAPI", False)),
                        "canManagePurchaseOrders": bool(perms.get("canManagePurchaseOrders", perms.get("canExpenses", True))),
                        "canApprovePurchaseOrders": bool(perms.get("canApprovePurchaseOrders", False)),
                        "canSelfApprovePurchaseOrders": bool(perms.get("canSelfApprovePurchaseOrders", False)),
                        "canManagePurchaseCreditNotes": bool(perms.get("canManagePurchaseCreditNotes", perms.get("canManagePurchaseCXP", True))),
                        "canManageMinorExpenses": bool(perms.get("canManageMinorExpenses", perms.get("canExpenses", True))),
                        "canManageRecurringExpenses": bool(perms.get("canManageRecurringExpenses", perms.get("canExpenses", True))),
                        "canManageReceivedECF": bool(perms.get("canManageReceivedECF", perms.get("canExpenses", True))),
                        "canCRM": bool(perms.get("canCRM", perms.get("canClients", True))),
                        "canCRMContacts": bool(perms.get("canCRMContacts", perms.get("canClients", True))),
                        "canCRMOpportunities": bool(perms.get("canCRMOpportunities", perms.get("canClients", True))),
                        "canCRMActivities": bool(perms.get("canCRMActivities", perms.get("canClients", True))),
                        "canCRMReports": bool(perms.get("canCRMReports", perms.get("canClients", False))),
                        "canManageCXCAdvances": bool(perms.get("canManageCXCAdvances", perms.get("canManageCXC", True))),
                        "canManageBanks": bool(perms.get("canManageBanks", perms.get("canExpenses", True))),
                        "canBankReconciliation": bool(perms.get("canBankReconciliation", perms.get("canManageBanks", perms.get("canExpenses", True)))),
                        "canAccountingDashboard": bool(perms.get("canAccountingDashboard", perms.get("canAccounting", True))),
                        "canAccountingChart": bool(perms.get("canAccountingChart", perms.get("canAccounting", True))),
                        "canAccountingJournal": bool(perms.get("canAccountingJournal", perms.get("canAccounting", True))),
                        "canAccountingReports": bool(perms.get("canAccountingReports", perms.get("canAccounting", perms.get("canReportsAccounting", perms.get("canReports", True))))),
                        "canAccountingFixedAssets": bool(perms.get("canAccountingFixedAssets", perms.get("canAccounting", True))),
                        "canAccountingFiscalPeriods": bool(perms.get("canAccountingFiscalPeriods", perms.get("canAccounting", True))),
                        "canAccountingSettings": bool(perms.get("canAccountingSettings", perms.get("canAccounting", True))),
                        "canHRDashboard": bool(perms.get("canHRDashboard", perms.get("canHR", True))),
                        "canHREmployees": bool(perms.get("canHREmployees", perms.get("canHR", True))),
                        "canHRAttendance": bool(perms.get("canHRAttendance", perms.get("canHR", True))),
                        "canHRVacations": bool(perms.get("canHRVacations", perms.get("canHR", True))),
                        "canHRPayroll": bool(perms.get("canHRPayroll", perms.get("canHR", True))),
                        "canHROffboarding": bool(perms.get("canHROffboarding", perms.get("canHR", True))),
                        "canHRAuthorizations": bool(perms.get("canHRAuthorizations", perms.get("canHR", True))),
                        "canHRDevelopment": bool(perms.get("canHRDevelopment", perms.get("canHR", True))),
                        "canHRSettings": bool(perms.get("canHRSettings", perms.get("canHR", True))),
                        "canManageClientPortal": bool(perms.get("canManageClientPortal", perms.get("canClients", perms.get("canModifySettings", True)))),
                        "canManageCompanySettings": bool(perms.get("canManageCompanySettings", perms.get("canModifySettings", True))),
                        "canManageTaxes": bool(perms.get("canManageTaxes", perms.get("canModifySettings", True))),
                        "canManageSequences": bool(perms.get("canManageSequences", perms.get("canModifySettings", True))),
                        "canCertifyDGII": bool(perms.get("canCertifyDGII", perms.get("canModifySettings", True))),
                        "canManageUsers": bool(perms.get("canManageUsers", perms.get("canModifySettings", False))),
                        "canViewSystemJobs": bool(perms.get("canViewSystemJobs", perms.get("canViewAuditLog", perms.get("canModifySettings", False)))),
                        "canExportData": bool(perms.get("canExportData", perms.get("canModifySettings", True))),
                        **{k: bool(v) for k, v in perms.items() if k not in (
                            "canInvoice", "canManageQuotations", "canManageFiscalNotes", "canManageRUI", "canExpenses", "canClients", "canCreateClient", "canDeleteClient", "canModifySettings",
                            "canManageInventory", "canManagePOS", "canViewDashboard", "canManageCXC", "canManageCXP",
                            "canManageContracts", "canManageCommissions", "canViewBI", "canViewAuditLog", "isPosSupervisor",
                            "canViewSubscription", "canToggleSandbox", "canManageNotes", "canManageSuppliers",
                            "canManagePurchaseCXP", "canUseChatbot", "canAccounting", "canManageTools", "canHR",
                            "canVoidInvoice", "canVoidSupplierInvoice", "canVoidPayment", "canCreateSupplier", "canApprovePayments", "canApprovePayroll",
                            "canApproveExpenses", "canSupervisePOS", "canAssignApprovers",
                            "canManageCatalog", "canViewInventoryDashboard", "canInventoryKardex", "canInventoryReceipts",
                            "canInventoryTransfers", "canInventoryCounts", "canInventoryLots", "canManageWarehouses",
                            "canInventoryAdjustments", "canManagePriceLists",
                            "canReportsSales", "canReportsAdmin", "canReportsFinancial", "canReportsAccounting",
                            "canReportsFiscal", "canReportsHR", "canAccountingExport", "canManageAPI",
                            "canManagePurchaseOrders", "canApprovePurchaseOrders", "canSelfApprovePurchaseOrders", "canManagePurchaseCreditNotes", "canManageMinorExpenses",
                            "canManageRecurringExpenses", "canManageReceivedECF",
                            "canCRM", "canCRMContacts", "canCRMOpportunities", "canCRMActivities", "canCRMReports",
                            "canManageCXCAdvances", "canManageBanks", "canBankReconciliation",
                            "canAccountingDashboard", "canAccountingChart", "canAccountingJournal",
                            "canAccountingReports", "canAccountingFixedAssets", "canAccountingFiscalPeriods",
                            "canAccountingSettings",
                            "canHRDashboard", "canHREmployees", "canHRAttendance",
                            "canHRVacations", "canHRPayroll", "canHROffboarding",
                            "canHRAuthorizations", "canHRDevelopment", "canHRSettings",
                            "canManageClientPortal",
                            "canManageCompanySettings", "canManageTaxes", "canManageSequences",
                            "canCertifyDGII", "canManageUsers", "canViewSystemJobs", "canExportData"
                        )}
                    },
                    "createdAt": created_at,
                    "two_factor_enabled": bool(data.get("two_factor_enabled", False)),
                    "two_factor_secret": data.get("two_factor_secret"),
                    "backup_codes": data.get("backup_codes", []),
                    "posSupervisorPin": data.get("posSupervisorPin", ""),
                    "profileImageUrl": data.get("profileImageUrl", "")
                }
                return profile
            else:
                profile = {
                    "uid": firebase_uid,
                    "ownerUID": firebase_uid,
                    "role": "owner",
                    "name": email.split('@')[0],
                    "email": email,
                    "phone": "",
                    "address": "",
                    "permissions": {
                        "canInvoice": True,
                        "canManageQuotations": True,
                        "canManageFiscalNotes": True,
                        "canManageRUI": True,
                        "canExpenses": True,
                        "canClients": True,
                        "canModifySettings": True,
                        "canManageInventory": True,
                        "canManagePOS": True,
                        "canViewDashboard": True,
                        "canManageCXC": True,
                        "canManageCXP": True,
                        "canManageContracts": True,
                        "canManageCommissions": True,
                        "canViewBI": True,
                        "canViewAuditLog": True,
                        "isPosSupervisor": False,
                        "canViewSubscription": True,
                        "canToggleSandbox": True,
                        "canManageNotes": True,
                        "canManageSuppliers": True,
                        "canManagePurchaseCXP": True,
                        "canUseChatbot": False,
                        "canAccounting": True,
                        "canManageTools": True,
                        "canHR": True,
                        "canVoidInvoice": False,
                        "canVoidSupplierInvoice": False,
                        "canCreateSupplier": True,
                        "canCreateClient": True,
                        "canDeleteClient": True,
                        "canApprovePayments": False,
                        "canApprovePayroll": False,
                        "canApproveExpenses": False,
                        "canSupervisePOS": False,
                        "canAssignApprovers": False,
                        "canManageCatalog": True,
                        "canViewInventoryDashboard": True,
                        "canInventoryKardex": True,
                        "canInventoryReceipts": True,
                        "canInventoryTransfers": True,
                        "canInventoryCounts": True,
                        "canInventoryLots": True,
                        "canManageWarehouses": True,
                        "canInventoryAdjustments": True,
                        "canManagePriceLists": True,
                        "canReportsSales": True,
                        "canReportsAdmin": True,
                        "canReportsFinancial": True,
                        "canReportsAccounting": True,
                        "canReportsFiscal": True,
                        "canReportsHR": True,
                        "canAccountingExport": True,
                        "canManageAPI": True,
                        "canManagePurchaseOrders": True,
                        "canManagePurchaseCreditNotes": True,
                        "canManageMinorExpenses": True,
                        "canManageRecurringExpenses": True,
                        "canManageReceivedECF": True,
                        "canCRM": True,
                        "canCRMContacts": True,
                        "canCRMOpportunities": True,
                        "canCRMActivities": True,
                        "canCRMReports": True,
                        "canManageCXCAdvances": True,
                        "canManageBanks": True,
                        "canBankReconciliation": True,
                        "canAccountingDashboard": True,
                        "canAccountingChart": True,
                        "canAccountingJournal": True,
                        "canAccountingReports": True,
                        "canAccountingFixedAssets": True,
                        "canAccountingFiscalPeriods": True,
                        "canAccountingSettings": True,
                        "canHRDashboard": True,
                        "canHREmployees": True,
                        "canHRAttendance": True,
                        "canHRVacations": True,
                        "canHRPayroll": True,
                        "canHROffboarding": True,
                        "canHRAuthorizations": True,
                        "canHRDevelopment": True,
                        "canHRSettings": True,
                        "canManageClientPortal": True,
                        "canManageCompanySettings": True,
                        "canManageTaxes": True,
                        "canManageSequences": True,
                        "canCertifyDGII": True,
                        "canManageUsers": True,
                        "canViewSystemJobs": True,
                        "canExportData": True,
                    },
                    "createdAt": datetime.now(timezone.utc).isoformat(),
                    "two_factor_enabled": False,
                    "two_factor_secret": None,
                    "backup_codes": [],
                    "posSupervisorPin": "",
                    "profileImageUrl": ""
                }
                db_firestore.collection("users").document(firebase_uid).collection("config").document("user_profile").set(profile)
                return profile
        except Exception as e:
            print(f"❌ Error al recuperar perfil de Firestore en autenticación: {e}")
            return None

    @classmethod
    def get_user_profile(cls, uid, **kwargs):
        """Retorna el perfil del usuario."""
        import copy
        profile = _cached_user_profile(uid)
        return copy.deepcopy(profile) if profile else None

    @classmethod
    def save_user_2fa_config(cls, uid, secret, enabled, backup_codes=None):
        """Actualiza la configuración de autenticación en dos pasos en Firestore (cifrando secret, hasheando backup codes)."""
        if not firebase_initialized:
            return False
        try:
            encrypted_secret = encrypt_field(secret) if secret else secret
            data = {
                "two_factor_enabled": bool(enabled),
                "two_factor_secret": encrypted_secret
            }
            if backup_codes is not None:
                data["backup_codes"] = [sha256_hash(c) for c in backup_codes]
            db_firestore.collection("users").document(uid).collection("config").document("user_profile").update(data)
            cache.delete_memoized(_cached_user_profile, uid)
            return True
        except Exception as e:
            print(f"⚠️ Fallo al actualizar configuración 2FA en Firestore: {e}")
            return False

    @classmethod
    def save_user_profile(cls, uid, profile_dict):
        """Actualiza el perfil del usuario en Firestore. Lanza excepción si falla."""
        if not firebase_initialized:
            raise RuntimeError("Firebase no está inicializado. No se puede guardar el perfil.")
        db_firestore.collection("users").document(uid).collection("config").document("user_profile").set(profile_dict, merge=True)
        cache.delete_memoized(_cached_user_profile, uid)

    @classmethod
    def _chatbot_quota_ref(cls, uid):
        """Referencia al doc de perfil donde vive la cuota diaria del chatbot."""
        return db_firestore.collection("users").document(uid).collection("config").document("user_profile")

    @classmethod
    def get_chatbot_quota(cls, uid):
        """Lee la cuota diaria del chatbot (chatbotDailyUsageCount / chatbotDailyReset).

        Lee el documento directamente porque esos campos NO forman parte del
        whitelist de `_cached_user_profile`. Retorna (usados, fecha_reset).
        """
        if not firebase_initialized:
            return 0, ""
        doc = cls._chatbot_quota_ref(uid).get()
        data = doc.to_dict() if doc.exists else {}
        data = data or {}
        try:
            count = int(data.get("chatbotDailyUsageCount", 0))
        except (TypeError, ValueError):
            count = 0
        return count, str(data.get("chatbotDailyReset", "") or "")

    @classmethod
    def bump_chatbot_quota(cls, uid, today_str):
        """Incrementa atómicamente la cuota diaria del chatbot y retorna el nuevo conteo.

        Si el reset guardado no es `today_str`, reinicia el contador a 0 antes
        de incrementar. Usa transacción para evitar updates perdidos.
        """
        if not firebase_initialized:
            raise RuntimeError("Firebase no está inicializado. No se puede actualizar la cuota del chatbot.")
        ref = cls._chatbot_quota_ref(uid)
        transaction = db_firestore.transaction()

        @firestore.transactional
        def run_in_transaction(txn):
            doc = ref.get(transaction=txn)
            data = doc.to_dict() if doc.exists else {}
            data = data or {}
            try:
                count = int(data.get("chatbotDailyUsageCount", 0))
            except (TypeError, ValueError):
                count = 0
            if str(data.get("chatbotDailyReset", "") or "") != today_str:
                count = 0
            count += 1
            txn.set(ref, {"chatbotDailyUsageCount": count, "chatbotDailyReset": today_str}, merge=True)
            return count

        return run_in_transaction(transaction)

    @classmethod
    def _company_team_coll(cls, owner_uid, company_id=None):
        """Retorna referencia a companies/{companyId}/team con fallback legacy."""
        cid = company_id or _resolve_company_id(owner_uid)
        if cid:
            return db_firestore.collection("companies").document(cid).collection("team")
        if owner_uid:
            return db_firestore.collection("users").document(owner_uid).collection("team")
        return None

    @classmethod
    def get_team_members(cls, owner_uid, company_id=None):
        """Retorna el listado de miembros del equipo desde companies/{companyId}/team."""
        team = []
        if not firebase_initialized:
            return team
        ref = cls._company_team_coll(owner_uid, company_id=company_id)
        if not ref:
            return team
        try:
            team_docs = ref.get()
            if not team_docs and not company_id and owner_uid:
                legacy_ref = db_firestore.collection("users").document(owner_uid).collection("team")
                legacy_docs = legacy_ref.get()
                if legacy_docs:
                    team_docs = legacy_docs
            team_data_map = {d.id: d.to_dict() for d in team_docs if d.exists}
            if company_id:
                for membership in cls.get_company_members(company_id):
                    member_uid = membership.get("uid")
                    if member_uid and member_uid not in team_data_map:
                        team_data_map[member_uid] = {
                            "uid": member_uid,
                            "role": membership.get("role", "employee"),
                            "permissions": membership.get("permissions", {}),
                            "status": membership.get("status", "active"),
                            "createdAt": membership.get("created_at", ""),
                        }
                        try:
                            ref.document(member_uid).set(team_data_map[member_uid], merge=True)
                        except Exception:
                            pass
            from app.web.invoices import resolve_permissions, detect_role_from_permissions
            for emp_uid in team_data_map:
                emp_doc = db_firestore.collection("users").document(emp_uid).collection("config").document("user_profile").get()
                emp_data = emp_doc.to_dict() if emp_doc.exists else {}
                
                team_member_data = team_data_map[emp_uid]
                
                # Rol y permisos en esta empresa específica:
                role = team_member_data.get("role")
                comp_perms = team_member_data.get("permissions")
                
                # Si falta rol o permisos, o si tiene 'owner' siendo colaborador, consultar membresía
                if not role or (role == "owner" and emp_uid != owner_uid) or not comp_perms:
                    if company_id:
                        mem = cls.get_membership(emp_uid, company_id)
                        if mem:
                            if not role or (role == "owner" and emp_uid != owner_uid):
                                m_role = mem.get("role")
                                if m_role and m_role != "owner":
                                    role = m_role
                            if not comp_perms:
                                comp_perms = mem.get("permissions")
                
                # Un colaborador (emp_uid != owner_uid) nunca puede tener rol 'owner' en esta empresa
                if not role or (role == "owner" and emp_uid != owner_uid):
                    if comp_perms:
                        role = detect_role_from_permissions(comp_perms)
                    else:
                        role = "personalizado"
                    # Auto-sanar en Firestore si estaba guardado como 'owner'
                    try:
                        ref.document(emp_uid).update({"role": role})
                        if company_id:
                            cls.update_membership(emp_uid, company_id, {"role": role})
                    except Exception:
                        pass
                
                if not comp_perms:
                    raw_perms = emp_data.get("permissions", {})
                    overrides = emp_data.get("permissions_overrides", {})
                    if isinstance(raw_perms, dict) and not overrides:
                        overrides = raw_perms
                    comp_perms = resolve_permissions(role, overrides or None)
                
                created_at = team_member_data.get("createdAt", emp_data.get("createdAt", ""))
                if hasattr(created_at, 'strftime'):
                    created_at = created_at.strftime('%Y-%m-%dT%H:%M:%S')
                team.append({
                    "uid": emp_uid,
                    "name": emp_data.get("name") or team_member_data.get("name", ""),
                    "email": emp_data.get("email") or team_member_data.get("email", ""),
                    "profileImageUrl": emp_data.get("profileImageUrl", ""),
                    "role": role,
                    "status": team_member_data.get("status", "active"),
                    "createdAt": created_at,
                    "permissions": comp_perms,
                })
            if owner_uid not in team_data_map:
                owner_doc = db_firestore.collection("users").document(owner_uid).collection("config").document("user_profile").get()
                if owner_doc.exists:
                    owner_data = owner_doc.to_dict()
                    team.insert(0, {
                        "uid": owner_uid,
                        "name": owner_data.get("name", "Propietario"),
                        "email": owner_data.get("email", ""),
                        "profileImageUrl": owner_data.get("profileImageUrl", ""),
                        "role": "owner",
                        "status": "active",
                        "createdAt": owner_data.get("createdAt", ""),
                        "permissions": resolve_permissions("owner", None),
                    })
                else:
                    # Fallback si el propietario no tiene user_profile (ej. creado por portal)
                    team.insert(0, {
                        "uid": owner_uid,
                        "name": "Propietario (Cuenta de Portal)",
                        "email": owner_uid if "@" in owner_uid else "owner@portal",
                        "profileImageUrl": "",
                        "role": "owner",
                        "status": "active",
                        "createdAt": "",
                        "permissions": resolve_permissions("owner", None),
                    })
        except Exception as e:
            print(f"⚠️ Error al obtener miembros del equipo: {e}")
        return team

    @classmethod
    def get_team_member_detail(cls, owner_uid: str, employee_uid: str, company_id=None) -> dict | None:
        """Retorna detalle completo de un miembro del equipo desde companies/{companyId}/team."""
        if not firebase_initialized:
            return None
        try:
            from app.web.invoices import resolve_permissions, detect_role_from_permissions, ROLES_PRESETS
            ref = cls._company_team_coll(owner_uid, company_id=company_id)
            if not ref:
                return None
            team_doc = ref.document(employee_uid).get()
            if not team_doc.exists:
                return None
            team_data = team_doc.to_dict()
            emp_doc = db_firestore.collection("users").document(employee_uid).collection("config").document("user_profile").get()
            emp_data = emp_doc.to_dict() if emp_doc.exists else {}

            role = team_data.get("role")
            comp_perms = team_data.get("permissions")
            if not role or (role == "owner" and employee_uid != owner_uid) or not comp_perms:
                if company_id:
                    mem = cls.get_membership(employee_uid, company_id)
                    if mem:
                        if not role or (role == "owner" and employee_uid != owner_uid):
                            m_role = mem.get("role")
                            if m_role and m_role != "owner":
                                role = m_role
                        if not comp_perms:
                            comp_perms = mem.get("permissions")

            if not role or (role == "owner" and employee_uid != owner_uid):
                if comp_perms:
                    role = detect_role_from_permissions(comp_perms)
                else:
                    role = "personalizado"
                try:
                    ref.document(employee_uid).update({"role": role})
                    if company_id:
                        cls.update_membership(employee_uid, company_id, {"role": role})
                except Exception:
                    pass

            if not comp_perms:
                raw_perms = emp_data.get("permissions", {})
                overrides = emp_data.get("permissions_overrides", {})
                if isinstance(raw_perms, dict) and not overrides:
                    overrides = raw_perms
                comp_perms = resolve_permissions(role, overrides or None)

            overrides = {}
            if role in ROLES_PRESETS:
                preset = ROLES_PRESETS[role]
                overrides = {k: v for k, v in comp_perms.items() if k in preset and v != preset[k]}
            else:
                overrides = comp_perms

            created_at = team_data.get("createdAt", emp_data.get("createdAt", ""))
            if hasattr(created_at, 'strftime'):
                created_at = created_at.strftime('%Y-%m-%dT%H:%M:%S')
            return {
                "uid": employee_uid,
                "name": emp_data.get("name") or team_data.get("name", ""),
                "email": emp_data.get("email") or team_data.get("email", ""),
                "phone": emp_data.get("phone", ""),
                "address": emp_data.get("address", ""),
                "profileImageUrl": emp_data.get("profileImageUrl", ""),
                "role": role,
                "status": team_data.get("status", "active"),
                "createdAt": created_at,
                "permissions": comp_perms,
                "permissions_overrides": overrides or {},
            }
        except Exception as e:
            print(f"⚠️ Error al obtener detalle del miembro del equipo: {e}")
            return None

    @classmethod
    def update_employee_permissions(cls, employee_uid, permissions, role=None, company_id=None, owner_uid=None):
        """Actualiza los permisos de un colaborador.

        Si se especifica role, guarda role + permissions_overrides (solo las diferencias
        respecto al preset). Si no, guarda permissions como dict completo (legacy).

        Si se especifica company_id, también sincroniza la tabla company_memberships.
        """
        if owner_uid and employee_uid == owner_uid:
            return False
        if not firebase_initialized:
            return False
        try:
            from app.web.invoices import ROLES_PRESETS
            effective_role = role or "personalizado"
            if role and role in ROLES_PRESETS:
                preset = ROLES_PRESETS[role]
                overrides = {k: v for k, v in permissions.items() if k in preset and v != preset[k]}
                resolved_perms = dict(preset)
                resolved_perms.update(overrides)
            else:
                overrides = dict(permissions)
                resolved_perms = dict(permissions)

            # Verificar si el usuario es dueño independiente de su propia empresa
            is_independent_owner = False
            try:
                prof_doc = db_firestore.collection("users").document(employee_uid).collection("config").document("user_profile").get()
                if prof_doc.exists:
                    p_data = prof_doc.to_dict()
                    if p_data.get("ownerUID") == employee_uid or p_data.get("canManageOwnCompany"):
                        is_independent_owner = True
            except Exception:
                pass

            # Si NO es dueño de su propia empresa (o no hay company_id), actualizar user_profile
            if not is_independent_owner or not company_id:
                upd_payload = {
                    "role": effective_role,
                    "permissions": resolved_perms,
                    "permissions_overrides": overrides,
                }
                db_firestore.collection("users").document(employee_uid).collection("config").document("user_profile").update(upd_payload)

            if company_id:
                updated = cls.update_membership(employee_uid, company_id, {
                    "permissions": resolved_perms,
                    "role": effective_role,
                })
                if not updated:
                    cls.create_membership(
                        uid=employee_uid,
                        company_id=company_id,
                        role=effective_role,
                        permissions=resolved_perms
                    )
                try:
                    team_ref = cls._company_team_coll(None, company_id=company_id)
                    if team_ref:
                        team_ref.document(employee_uid).set({
                            "role": effective_role,
                            "permissions": resolved_perms,
                        }, merge=True)
                except Exception:
                    pass

            cache.delete_memoized(_cached_user_profile, employee_uid)
            return True
        except Exception as e:
            print(f"⚠️ Fallo al actualizar permisos del empleado: {e}")
            return False

    @classmethod
    def update_employee_status(cls, owner_uid, employee_uid, status, company_id=None):
        """Actualiza el estado de un miembro del equipo en companies/{companyId}/team."""
        if not firebase_initialized:
            return False
        try:
            ref = cls._company_team_coll(owner_uid, company_id=company_id)
            if ref:
                ref.document(employee_uid).update({"status": status})
            return True
        except Exception as e:
            print(f"⚠️ Error al actualizar estado del empleado: {e}")
            return False

    @classmethod
    def delete_team_member(cls, owner_uid, employee_uid, company_id=None):
        """Desvincula un colaborador del equipo desde companies/{companyId}/team."""
        if employee_uid == owner_uid:
            print("⚠️ No se puede desvincular al propietario de la empresa")
            return False
        if not firebase_initialized:
            return False
        try:
            ref = cls._company_team_coll(owner_uid, company_id=company_id)
            if ref:
                ref.document(employee_uid).delete()
            if company_id:
                cls.delete_membership(employee_uid, company_id)
            return True
        except Exception as e:
            print(f"⚠️ Error al eliminar colaborador del equipo: {e}")
            return False

    @classmethod
    def get_company_profile(cls, owner_uid, company_id=None):
        """Obtiene el perfil exclusivamente desde companies/{companyId}."""
        resolved_cid = company_id
        company = None
        if resolved_cid:
            company = cls.get_company(resolved_cid)
        if not company:
            return None

        status_str = company.get("status", "active")
        if status_str == "active":
            status_str = "Activo"
        elif status_str == "cancelled":
            status_str = "Cancelado"
        elif status_str == "suspended":
            status_str = "Suspendido"

        # Resolver datos y límites del plan asociado
        plan_id = company.get("plan_id", company.get("planId", ""))
        plan_version = company.get("plan_version", company.get("planVersion", 0))
        plan_data = cls.get_plan(plan_id, plan_version=plan_version) if plan_id else None

        def _resolve_cost(camel_k, snake_k, plan_k=None):
            pk = plan_k or camel_k
            plan_val = float(plan_data.get(pk, 0.0) or 0.0) if plan_data else 0.0
            val = company.get(camel_k)
            if val is None or val == "":
                val = company.get(snake_k)
            try:
                stored = float(val) if val is not None and val != "" else None
            except (ValueError, TypeError):
                stored = None
            if stored is not None and stored > 0:
                return stored
            return plan_val if plan_val > 0 else (stored if stored is not None else 0.0)

        def _resolve_limit(camel_k, snake_k, default_val):
            val = company.get(camel_k)
            if val is None or val == "":
                val = company.get(snake_k)
            if val is not None and val != "":
                try:
                    return int(val)
                except (ValueError, TypeError):
                    pass
            plan_lim = plan_data.get(camel_k) if plan_data else None
            if plan_lim is not None and plan_lim != "":
                try:
                    return int(plan_lim)
                except (ValueError, TypeError):
                    pass
            return default_val

        user_limit = _resolve_limit("userLimit", "user_limit", 2)
        doc_limit = _resolve_limit("documentLimit", "document_limit", 100)
        storage_limit = _resolve_limit("storageLimitMB", "storage_limit_mb", 512)
        branch_limit = _resolve_limit("branchLimit", "branch_limit", 1)
        box_limit = _resolve_limit("boxLimit", "box_limit", 1)
        warehouse_limit = _resolve_limit("warehouseLimit", "warehouse_limit", 1)
        employee_limit = _resolve_limit("employeeLimit", "employee_limit", 0)

        resolved_monthly_payment = _resolve_cost("monthlyPayment", "monthly_payment", "monthlyPrice")
        resolved_doc_cost = _resolve_cost("additionalDocumentCost", "additional_document_cost")
        resolved_user_cost = _resolve_cost("additionalUserCost", "additional_user_cost")
        resolved_branch_cost = _resolve_cost("additionalBranchCost", "additional_branch_cost")
        resolved_warehouse_cost = _resolve_cost("additionalWarehouseCost", "additional_warehouse_cost")
        resolved_employee_cost = _resolve_cost("additionalEmployeeCost", "additional_employee_cost")
        resolved_box_cost = _resolve_cost("additionalBoxCost", "additional_box_cost")
        resolved_storage_cost = _resolve_cost("additionalStorageCost", "additional_storage_cost")
        try:
            additional_storage_gb = float(company.get("additionalStorageGB", company.get("additional_storage_gb", 0)) or 0)
        except (TypeError, ValueError):
            additional_storage_gb = 0.0

        return {
            "ownerUID": company.get("owner_uid", company.get("ownerUID", owner_uid)),
            "companyName": company.get("company_name") or company.get("name") or company.get("companyName", ""),
            "tradeName": company.get("trade_name", company.get("tradeName", "")),
            "companyRNC": company.get("rnc", company.get("companyRNC", "")),
            "companyType": company.get("type", company.get("companyType", "associated")),
            "companyAddress": company.get("address", company.get("companyAddress", "")),
            "province": company.get("province", ""),
            "municipality": company.get("municipality", ""),
            "companyPhone": company.get("phone", company.get("companyPhone", "")),
            "companyEmail": company.get("email", company.get("companyEmail", "")),
            "colorMarca": company.get("color_marca", company.get("colorMarca", "#10b981")),
            "gradientEnabled": company.get("gradient_enabled", company.get("gradientEnabled", False)),
            "applyColorMarcaUI": company.get("apply_color_marca_ui", company.get("applyColorMarcaUI", True)),
            "applyColorMarcaReports": company.get("apply_color_marca_reports", company.get("applyColorMarcaReports", True)),
            "logoUrl": company.get("logo_url", company.get("logoUrl", "")),
            "logoBase64": company.get("logo_base64", company.get("logoBase64", "")),
            "logoStoragePath": company.get("logo_storage_path", company.get("logoStoragePath", "")),
            "stampUrl": company.get("stamp_url", company.get("stampUrl", "")),
            "stampStoragePath": company.get("stamp_storage_path", company.get("stampStoragePath", "")),
            "stampBase64": company.get("stamp_base64", company.get("stampBase64", "")),
            "signatureUrl": company.get("signature_url", company.get("signatureUrl", "")),
            "signatureStoragePath": company.get("signature_storage_path", company.get("signatureStoragePath", "")),
            "signatureBase64": company.get("signature_base64", company.get("signatureBase64", "")),
            "regimenFiscal": company.get("regimen_fiscal", company.get("regimenFiscal", "ordinary")),
            "theme": company.get("theme", "moderno"),
            "configured": company.get("configured", False),
            "certificateName": company.get("certificate_name", company.get("certificateName", "")),
            "certificateExtension": company.get("certificate_extension", company.get("certificateExtension", "")),
            "certificateContent": company.get("certificate_content", company.get("certificateContent", "")),
            "certificatePassword": company.get("certificate_password", company.get("certificatePassword", "")),
            "apiKey": company.get("api_key", company.get("apiKey", "")),
            "developersEnabled": company.get("developers_enabled", company.get("developersEnabled", False)),
            "planId": plan_id,
            "modules": (plan_data or {}).get("modules", company.get("modules", {})),
            "plan_version": plan_version,
            "status": status_str,
            "userLimit": user_limit,
            "documentLimit": doc_limit,
            "storageLimitMB": storage_limit,
            "additionalStorageGB": additional_storage_gb,
            "additionalStorageCost": resolved_storage_cost,
            "branchLimit": branch_limit,
            "additionalBranchCost": resolved_branch_cost,
            "warehouseLimit": warehouse_limit,
            "additionalWarehouseCost": resolved_warehouse_cost,
            "employeeLimit": employee_limit,
            "additionalEmployeeCost": resolved_employee_cost,
            "boxLimit": box_limit,
            "monthlyPayment": resolved_monthly_payment,
            "additionalDocumentCost": resolved_doc_cost,
            "additionalUserCost": resolved_user_cost,
            "additionalBoxCost": resolved_box_cost,
            "excess_controls": company.get("excess_controls", company.get("excessControls", {})),
            "excessControls": company.get("excess_controls", company.get("excessControls", {})),
            "posEnabled": company.get("pos_enabled", company.get("posEnabled", True)),
            "productionEnabled": company.get("production_enabled", company.get("productionEnabled", True)),
            "sandboxEnabled": company.get("sandbox_enabled", company.get("sandboxEnabled", True)),
            "sandboxIndefinite": company.get("sandbox_indefinite", company.get("sandboxIndefinite", True)),
            "sandboxStartDate": company.get("sandbox_start_date", company.get("sandboxStartDate", "")),
            "sandboxEndDate": company.get("sandbox_end_date", company.get("sandboxEndDate", "")),
            "country": company.get("country", "DO"),
            "billingType": company.get("billing_type", company.get("billingType", "Pago por uso")),
            "billingDay": company.get("billing_day", company.get("billingDay", 1)),
            "cancel_at_period_end": company.get("cancel_at_period_end", company.get("cancelAtPeriodEnd", False)),
            "cancel_scheduled_date": company.get("cancel_scheduled_date", company.get("cancelScheduledDate", "")),
            "previous_monthlyPayment": company.get("previous_monthly_payment", company.get("previousMonthlyPayment", 0)),
            "previous_documentLimit": company.get("previous_document_limit", company.get("previousDocumentLimit", 0)),
            "plan_change_date": company.get("plan_change_date", company.get("planChangeDate", "")),
            "createdBy": company.get("created_by", company.get("createdBy", "")),
            "createdAt": company.get("created_at", company.get("createdAt", "")),
            "updatedBy": company.get("updated_by", company.get("updatedBy", "")),
            "updatedAt": company.get("updated_at", ""),
            "nextCertificateNumber": company.get("next_certificate_number", 1),
            "certificateSignerName": company.get("certificate_signer_name", ""),
            "certificateSignerPosition": company.get("certificate_signer_position", ""),
            "ruiEnabled": company.get("rui_enabled", False),
            "ruiAuthorizationNumber": company.get("rui_authorization_number", ""),
            "ruiAutoGenerate": company.get("rui_auto_generate", False),
            "ruiAutoGenerateHour": company.get("rui_auto_generate_hour", "23:00"),
            "posToleranceDOP": company.get("pos_tolerance_dop", 0.0),
            "posToleranceUSD": company.get("pos_tolerance_usd", 0.0),
            "consolidationEnabled": company.get("consolidation_enabled", False),
            "consolidationThreshold": company.get("consolidation_threshold", 250000.0),
            "contribuyenteTipo": company.get("contribuyente_tipo", "empresa"),
            "useSimulation": company.get("use_simulation", False),
            "emitEcf": bool(company.get("emit_ecf", company.get("emitEcf", True))),
            "defaultEcfType": company.get("default_ecf_type", ""),
            "defaultItbisRate": company.get("default_itbis_rate", 0.18),
            "openaiApiKey": company.get("openai_api_key", ""),
            # DGT / SIRLA / Ministerio de Trabajo
            "rnlNumber": company.get("rnl_number", ""),
            "economicActivity": company.get("economic_activity", ""),
            "propertyValue": float(company.get("property_value", 0) or 0),
            "insurancePolicy": company.get("insurance_policy", ""),
            "employerName": company.get("employer_name", ""),
            "employerCedula": company.get("employer_cedula", ""),
            "representativeName": company.get("representative_name", ""),
            "representativeCedula": company.get("representative_cedula", ""),
            "sector": company.get("sector", ""),
            "plaza": company.get("plaza", ""),
            "fax": company.get("fax", ""),
            "zonaFranca": company.get("zona_franca", False),
            "parque": company.get("parque", ""),
            "offboardingMode": company.get("offboarding_mode", "simple"),
        }

    @classmethod
    def save_company_profile(cls, owner_uid, profile_dict, upload_to_firestore=True, company_id=None):
        """Guarda el perfil de empresa en companies/{companyId} usando merge.
        Mapea camelCase legacy a snake_case del documento."""
        if not (firebase_initialized and upload_to_firestore):
            return False
        if not company_id:
            company_id = _resolve_company_id(owner_uid)
        if not company_id:
            return False

        # Prevenir sobrescribir 'configured' si no viene explícitamente y la empresa ya está configurada
        is_configured = profile_dict.get("configured")
        if is_configured is None:
            # Mantener el valor actual si existe
            existing_company = cls.get_company(company_id)
            if existing_company:
                is_configured = existing_company.get("configured", False)
            else:
                is_configured = False

        update_data = {
            "configured": is_configured,
            "company_name": profile_dict.get("companyName", ""),
            "trade_name": profile_dict.get("tradeName", ""),
            "rnc": profile_dict.get("companyRNC", ""),
            "type": profile_dict.get("companyType", "associated"),
            "address": profile_dict.get("companyAddress", ""),
            "province": profile_dict.get("province", ""),
            "municipality": profile_dict.get("municipality", ""),
            "phone": profile_dict.get("companyPhone", ""),
            "email": profile_dict.get("companyEmail", ""),
            "color_marca": profile_dict.get("colorMarca", "#10b981"),
            "gradient_enabled": profile_dict.get("gradientEnabled", False),
            "apply_color_marca_ui": profile_dict.get("applyColorMarcaUI", True),
            "apply_color_marca_reports": profile_dict.get("applyColorMarcaReports", True),
            "logo_url": profile_dict.get("logoUrl", ""),
            "logo_base64": profile_dict.get("logoBase64", ""),
            "logo_storage_path": profile_dict.get("logoStoragePath", ""),
            "stamp_url": profile_dict.get("stampUrl", ""),
            "stamp_storage_path": profile_dict.get("stampStoragePath", ""),
            "stamp_base64": profile_dict.get("stampBase64", ""),
            "signature_url": profile_dict.get("signatureUrl", ""),
            "signature_storage_path": profile_dict.get("signatureStoragePath", ""),
            "signature_base64": profile_dict.get("signatureBase64", ""),
            "regimen_fiscal": profile_dict.get("regimenFiscal", "ordinary"),
            "theme": profile_dict.get("theme", "moderno"),
            # "configured": is_configured, # Asignado arriba
            "certificate_name": profile_dict.get("certificateName", ""),
            "certificate_extension": profile_dict.get("certificateExtension", ""),
            "certificate_content": profile_dict.get("certificateContent", ""),
            "certificate_password": profile_dict.get("certificatePassword", ""),
            "plan_id": profile_dict.get("planId", ""),
            "plan_version": profile_dict.get("plan_version", 0),
            "pos_enabled": profile_dict.get("posEnabled", True),
            "production_enabled": profile_dict.get("productionEnabled", True),
            "sandbox_enabled": profile_dict.get("sandboxEnabled", True),
            "sandbox_indefinite": profile_dict.get("sandboxIndefinite", True),
            "sandbox_start_date": profile_dict.get("sandboxStartDate", ""),
            "sandbox_end_date": profile_dict.get("sandboxEndDate", ""),
            "country": profile_dict.get("country", "DO"),
            "billing_type": profile_dict.get("billingType", "Pago por uso"),
            "billing_day": profile_dict.get("billingDay", 1),
            "cancel_at_period_end": profile_dict.get("cancel_at_period_end", False),
            "cancel_scheduled_date": profile_dict.get("cancel_scheduled_date", ""),
            "previous_monthly_payment": profile_dict.get("previous_monthlyPayment", 0),
            "previous_document_limit": profile_dict.get("previous_documentLimit", 0),
            "plan_change_date": profile_dict.get("plan_change_date", ""),
            "certificate_signer_name": profile_dict.get("certificateSignerName", ""),
            "certificate_signer_position": profile_dict.get("certificateSignerPosition", ""),
            "rui_enabled": profile_dict.get("ruiEnabled", False),
            "rui_authorization_number": profile_dict.get("ruiAuthorizationNumber", ""),
            "rui_auto_generate": profile_dict.get("ruiAutoGenerate", False),
            "rui_auto_generate_hour": profile_dict.get("ruiAutoGenerateHour", "23:00"),
            "pos_tolerance_dop": profile_dict.get("posToleranceDOP", 0.0),
            "pos_tolerance_usd": profile_dict.get("posToleranceUSD", 0.0),
            "consolidation_enabled": profile_dict.get("consolidationEnabled", False),
            "consolidation_threshold": profile_dict.get("consolidationThreshold", 250000.0),
            "contribuyente_tipo": profile_dict.get("contribuyenteTipo", "empresa"),
            "use_simulation": profile_dict.get("useSimulation", False),
            "default_ecf_type": profile_dict.get("defaultEcfType", ""),
            "default_itbis_rate": profile_dict.get("defaultItbisRate", 0.18),
            "openai_api_key": profile_dict.get("openaiApiKey", ""),
            # DGT / SIRLA / Ministerio de Trabajo
            "rnl_number": profile_dict.get("rnlNumber", ""),
            "economic_activity": profile_dict.get("economicActivity", ""),
            "property_value": float(profile_dict.get("propertyValue", 0) or 0),
            "insurance_policy": profile_dict.get("insurancePolicy", ""),
            "employer_name": profile_dict.get("employerName", ""),
            "employer_cedula": profile_dict.get("employerCedula", ""),
            "representative_name": profile_dict.get("representativeName", ""),
            "representative_cedula": profile_dict.get("representativeCedula", ""),
            "sector": profile_dict.get("sector", ""),
            "plaza": profile_dict.get("plaza", ""),
            "fax": profile_dict.get("fax", ""),
            "zona_franca": profile_dict.get("zonaFranca", False),
            "parque": profile_dict.get("parque", ""),
            "offboarding_mode": profile_dict.get("offboardingMode", "simple"),
        }
        # Persistir la API Key solo si viene en el dict (evita sobrescribir con vacío)
        if "apiKey" in profile_dict:
            update_data["api_key"] = profile_dict.get("apiKey", "")
        camel_to_snake = {
            "monthlyPayment": "monthly_payment",
            "documentLimit": "document_limit",
            "userLimit": "user_limit",
            "storageLimitMB": "storage_limit_mb",
            "branchLimit": "branch_limit",
            "additionalBranchCost": "additional_branch_cost",
            "warehouseLimit": "warehouse_limit",
            "additionalWarehouseCost": "additional_warehouse_cost",
            "employeeLimit": "employee_limit",
            "additionalEmployeeCost": "additional_employee_cost",
            "boxLimit": "box_limit",
            "additionalBoxCost": "additional_box_cost",
            "additionalDocumentCost": "additional_document_cost",
            "additionalUserCost": "additional_user_cost",
            "planId": "plan_id",
            "plan_version": "plan_version",
        }
        for k in ["userLimit", "documentLimit", "storageLimitMB", "branchLimit", "additionalBranchCost", "warehouseLimit", "additionalWarehouseCost", "employeeLimit", "additionalEmployeeCost", "boxLimit", "monthlyPayment", "additionalDocumentCost", "additionalUserCost", "additionalBoxCost"]:
            if k in profile_dict:
                update_data[k] = profile_dict[k]
                snake_k = camel_to_snake.get(k)
                if snake_k:
                    update_data[snake_k] = profile_dict[k]
        if "excess_controls" in profile_dict:
            update_data["excess_controls"] = profile_dict["excess_controls"]
        elif "excessControls" in profile_dict:
            update_data["excess_controls"] = profile_dict["excessControls"]
        result = cls.update_company(company_id, update_data)
        if result and owner_uid:
            try:
                db_firestore.collection("users").document(owner_uid).collection("config").document("profile").set(profile_dict, merge=True)
            except Exception:
                pass
        return result

    # =========================================================================
    # GESTIÓN DE SUCURSALES (BRANCHES)
    # =========================================================================



    @classmethod
    def _company_branches_coll(cls, owner_uid, sandbox, company_id=None):
        """Retorna referencia a companies/{companyId}/{sandbox_}branches con fallback legacy."""
        cid = company_id or _resolve_company_id(owner_uid)
        coll_name = "sandbox_branches" if sandbox else "branches"
        if cid:
            ref = db_firestore.collection("companies").document(cid).collection(coll_name)
            if ref.get():
                return ref
        if owner_uid:
            return db_firestore.collection("users").document(owner_uid).collection(coll_name)
        return None

    @classmethod
    def get_branches(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna la lista de sucursales desde companies/{companyId}/branches."""
        branches = []
        if not firebase_initialized:
            return branches
        ref = cls._company_branches_coll(owner_uid, sandbox, company_id=company_id)
        if not ref:
            return branches
        try:
            docs = ref.get()
            for doc in docs:
                data = doc.to_dict()
                branches.append({
                    "id": doc.id,
                    "name": data.get("name", ""),
                    "code": data.get("code", ""),
                    "address": data.get("address", ""),
                    "isDefault": bool(data.get("isDefault", False)),
                    "createdAt": serialize_field(data.get("createdAt"))
                })
            if not branches:
                default_id = "default-sucursal-principal"
                default_branch = {
                    "id": default_id,
                    "name": "Sucursal Principal",
                    "code": "0001",
                    "address": "Sede Principal",
                    "isDefault": True,
                    "createdAt": datetime.now(timezone.utc).isoformat()
                }
                cls.save_branch(owner_uid, default_id, default_branch, sandbox=sandbox, update_defaults=False, company_id=company_id)
                branches.append(default_branch)
            else:
                branches.sort(key=lambda x: x["name"].lower())
        except Exception as e:
            print(f"⚠️ Error al obtener sucursales: {e}")
        return branches

    @classmethod
    def save_branch(cls, owner_uid, branch_id, branch_dict, sandbox=True, update_defaults=True, company_id=None):
        """Guarda o actualiza una sucursal en companies/{companyId}/branches."""
        branch_dict["id"] = branch_id
        branch_dict["ownerUID"] = owner_uid
        if "createdAt" not in branch_dict or not branch_dict["createdAt"]:
            branch_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        branch_dict["createdAt"] = serialize_field(branch_dict["createdAt"])
        if branch_dict.get("isDefault") and update_defaults:
            for b in cls.get_branches(owner_uid, sandbox=sandbox, company_id=company_id):
                if b["id"] != branch_id and b.get("isDefault"):
                    ref = cls._company_branches_coll(owner_uid, sandbox, company_id=company_id)
                    if ref:
                        try:
                            ref.document(b["id"]).update({"isDefault": False})
                        except Exception:
                            pass
        if firebase_initialized:
            ref = cls._company_branches_coll(owner_uid, sandbox, company_id=company_id)
            if ref:
                try:
                    ref.document(branch_id).set(branch_dict)
                except Exception as e:
                    print(f"⚠️ Fallo al guardar sucursal: {e}")
        return branch_dict

    @classmethod
    def delete_branch(cls, owner_uid, branch_id, sandbox=True, company_id=None):
        """Elimina una sucursal de companies/{companyId}/branches."""
        if firebase_initialized:
            ref = cls._company_branches_coll(owner_uid, sandbox, company_id=company_id)
            if ref:
                try:
                    ref.document(branch_id).delete()
                except Exception as e:
                    print(f"⚠️ Fallo al borrar sucursal: {e}")

    # =========================================================================
    # GESTIÓN DE CLIENTES
    # =========================================================================

    @classmethod
    def get_branches_for_user(cls, owner_uid, user_uid, sandbox=True, company_id=None):
        """Retorna las sucursales a las que un usuario tiene acceso."""
        branches = cls.get_branches(owner_uid, sandbox=sandbox, company_id=company_id)
        user_profile = cls.get_user_profile(user_uid)
        if not user_profile:
            return branches
        role = user_profile.get("role", "owner")
        if role == "owner":
            return branches
        assigned_branches = user_profile.get("assignedBranches", [])
        if assigned_branches:
            return [b for b in branches if b["id"] in assigned_branches]
        return branches

    @classmethod
    def get_default_branch(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna la sucursal por defecto."""
        branches = cls.get_branches(owner_uid, sandbox=sandbox, company_id=company_id)
        for b in branches:
            if b.get("isDefault"):
                return b
        if branches:
            return branches[0]
        return None

    # =========================================================================
    # GESTIÓN DE PROYECTOS (PROJECTS)
    # =========================================================================

    @classmethod
    def get_project(cls, owner_uid, project_id, sandbox=True, company_id=None):
        """Retorna un proyecto individual por su ID."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_projects" if sandbox else "projects"
                doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(project_id).get()
                if doc.exists:
                    data = doc.to_dict()
                    return {
                        "id": doc.id,
                        "branchId": data.get("branchId", ""),
                        "name": data.get("name", ""),
                        "code": data.get("code", ""),
                        "description": data.get("description", ""),
                        "isDefault": bool(data.get("isDefault", False)),
                        "status": data.get("status", "open"),
                        "startDate": data.get("startDate", ""),
                        "endDate": data.get("endDate", ""),
                        "createdAt": serialize_field(data.get("createdAt"))
                    }
            except Exception as e:
                print(f"Error al obtener proyecto desde Firestore: {e}")
        return None

    @classmethod
    def get_projects(cls, owner_uid, branch_id=None, sandbox=True, status_filter="open", company_id=None):
        """Retorna la lista de proyectos, opcionalmente filtrados por sucursal y estado.
        
        Args:
            owner_uid: ID del propietario
            branch_id: Filtrar por sucursal (opcional)
            sandbox: Modo sandbox
            status_filter: "open" (default, solo abiertos), "closed" (solo cerrados), None (todos)
        """
        projects = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_projects" if sandbox else "projects"
                coll = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name)
                if coll is None:
                    return projects
                docs = coll.get()
                for doc in docs:
                    data = doc.to_dict()
                    p_branch_id = data.get("branchId", "")
                    if branch_id and p_branch_id != branch_id:
                        continue
                    p_status = data.get("status", "open")
                    if status_filter is not None and p_status != status_filter:
                        continue
                    projects.append({
                        "id": doc.id,
                        "branchId": p_branch_id,
                        "name": data.get("name", ""),
                        "code": data.get("code", ""),
                        "description": data.get("description", ""),
                        "isDefault": bool(data.get("isDefault", False)),
                        "status": p_status,
                        "startDate": data.get("startDate", ""),
                        "endDate": data.get("endDate", ""),
                        "createdAt": serialize_field(data.get("createdAt"))
                    })
                projects.sort(key=lambda x: x["name"].lower())
            except Exception as e:
                print(f"Error al obtener proyectos desde Firestore: {e}")
        return projects

    @classmethod
    def save_project(cls, owner_uid, project_id, project_dict, sandbox=True, update_defaults=True, company_id=None):
        """Guarda o actualiza un proyecto en Firestore."""
        project_dict["id"] = project_id
        project_dict["ownerUID"] = owner_uid
        if "createdAt" not in project_dict or not project_dict["createdAt"]:
            project_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        project_dict["createdAt"] = serialize_field(project_dict["createdAt"])

        if project_dict.get("isDefault") and update_defaults:
            branch_id = project_dict.get("branchId")
            projects = cls.get_projects(owner_uid, branch_id=branch_id, sandbox=sandbox, status_filter=None, company_id=company_id)
            for p in projects:
                if p["id"] != project_id and p.get("isDefault"):
                    p["isDefault"] = False
                    try:
                        coll_name = "sandbox_projects" if sandbox else "projects"
                        _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(p["id"]).update({"isDefault": False})
                    except Exception:
                        pass

        if firebase_initialized:
            try:
                coll_name = "sandbox_projects" if sandbox else "projects"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(project_id).set(project_dict)
            except Exception as e:
                print(f"Fallo al guardar proyecto en Firestore: {e}")
        return project_dict

    @classmethod
    def delete_project(cls, owner_uid, project_id, sandbox=True, company_id=None):
        """Elimina un proyecto en Firestore."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_projects" if sandbox else "projects"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(project_id).delete()
            except Exception as e:
                print(f"Fallo al borrar proyecto de Firestore: {e}")

    @classmethod
    def get_clients(cls, owner_uid, sandbox=True, branch_id=None, project_id=None, company_id=None):
        """Retorna la lista de clientes del owner, filtrados por sucursal y/o proyecto."""
        import copy
        from app.services.cache_service import CacheService
        request_key = CacheService.make_key(
            "db:request:clients", owner_uid, sandbox, company_id, branch_id, project_id
        )
        clients = CacheService.request_get(request_key)
        if clients is None:
            clients = copy.deepcopy(_cached_clients(owner_uid, sandbox, company_id=company_id))
            CacheService.request_set(request_key, clients)
        else:
            clients = copy.deepcopy(clients)
        if branch_id:
            clients = [c for c in clients if c.get("branchId") == branch_id]
        if project_id == '__no_project__':
            clients = [c for c in clients if not c.get("projectId")]
        elif project_id:
            clients = [c for c in clients if c.get("projectId") == project_id]
        return clients

    @classmethod
    def get_client(cls, owner_uid, client_id, sandbox=True, company_id=None):
        """Retorna un cliente específico por su ID (fuente canónica: contacts)."""
        if firebase_initialized:
            try:
                canonical = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_coll_name(sandbox))
                if canonical is not None:
                    doc = canonical.document(client_id).get()
                    if doc.exists:
                        data = doc.to_dict()
                        if "cliente" in (data.get("types") or []):
                            client = _contact_to_client(doc.id, data, owner_uid)
                            if company_id:
                                client["company_id"] = company_id
                            return client
                legacy = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_legacy_coll_name(sandbox))
                if legacy is not None:
                    doc = legacy.document(client_id).get()
                    if doc.exists:
                        data = doc.to_dict()
                        client_dict = {
                            "id": doc.id,
                            "ownerUID": owner_uid,
                            "rnc": data.get("rnc", ""),
                            "razonSocial": data.get("razonSocial", ""),
                            "email": data.get("email", ""),
                            "telefono": data.get("telefono", ""),
                            "direccion": data.get("direccion", ""),
                            "crmNotes": data.get("crmNotes", ""),
                            "responsibleId": data.get("responsibleId", ""),
                            "nextContactDate": data.get("nextContactDate", ""),
                            "pipelineStage": data.get("pipelineStage", "Prospecto"),
                            "createdAt": serialize_field(data.get("createdAt")),
                            "imageUrl": data.get("imageUrl", ""),
                            "accessPin": data.get("accessPin", ""),
                            "disableAutoReminders": data.get("disableAutoReminders", False),
                            "priceListId": data.get("priceListId", "")
                        }
                        for k, v in data.items():
                            if k not in client_dict:
                                client_dict[k] = v
                        if company_id:
                            client_dict["company_id"] = company_id
                        return client_dict

                # Fallback multi-empresa: si no se pasó company_id explícito y no se encontró
                # en la compañía resuelta por defecto, buscar en las demás empresas asociadas a owner_uid.
                if not company_id and owner_uid:
                    resolved_cid = _resolve_company_id(owner_uid)
                    candidate_cids = []
                    for field in ("owner_uid", "ownerUID"):
                        try:
                            docs = db_firestore.collection("companies").where(filter=firestore.FieldFilter(field, "==", owner_uid)).get()
                            for d in docs:
                                if d.id != resolved_cid and d.id not in candidate_cids:
                                    candidate_cids.append(d.id)
                        except Exception:
                            pass

                    for cid in candidate_cids:
                        cand_coll = db_firestore.collection("companies").document(cid).collection(_client_coll_name(sandbox))
                        doc = cand_coll.document(client_id).get()
                        if doc.exists:
                            data = doc.to_dict()
                            if "cliente" in (data.get("types") or []):
                                client = _contact_to_client(doc.id, data, owner_uid)
                                client["company_id"] = cid
                                return client
                        cand_leg = db_firestore.collection("companies").document(cid).collection(_client_legacy_coll_name(sandbox))
                        doc_leg = cand_leg.document(client_id).get()
                        if doc_leg.exists:
                            data = doc_leg.to_dict()
                            client_dict = {
                                "id": doc_leg.id,
                                "ownerUID": owner_uid,
                                "company_id": cid,
                                "rnc": data.get("rnc", ""),
                                "razonSocial": data.get("razonSocial", ""),
                                "email": data.get("email", ""),
                                "telefono": data.get("telefono", ""),
                                "direccion": data.get("direccion", ""),
                                "crmNotes": data.get("crmNotes", ""),
                                "responsibleId": data.get("responsibleId", ""),
                                "nextContactDate": data.get("nextContactDate", ""),
                                "pipelineStage": data.get("pipelineStage", "Prospecto"),
                                "createdAt": serialize_field(data.get("createdAt")),
                                "imageUrl": data.get("imageUrl", ""),
                                "accessPin": data.get("accessPin", ""),
                                "disableAutoReminders": data.get("disableAutoReminders", False),
                                "priceListId": data.get("priceListId", "")
                            }
                            for k, v in data.items():
                                if k not in client_dict:
                                    client_dict[k] = v
                            return client_dict
            except Exception as e:
                print(f"⚠️ Error al obtener cliente específico desde Firestore: {e}")
        return None

    @classmethod
    def get_client_by_rnc(cls, owner_uid, rnc, sandbox=True, company_id=None):
        """Busca un cliente por su RNC localmente en Firestore (fuente canónica: contacts)."""
        if not firebase_initialized:
            return None
        clean_rnc = str(rnc).replace("-", "").strip()
        if not clean_rnc:
            return None
        try:
            canonical = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_coll_name(sandbox))
            if canonical is not None:
                docs = canonical.where(filter=firestore.FieldFilter("rnc", "==", clean_rnc)).limit(1).get()
                for doc in docs:
                    data = doc.to_dict()
                    if "cliente" in (data.get("types") or []):
                        return _contact_to_client(doc.id, data, owner_uid)

            legacy = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_legacy_coll_name(sandbox))
            if legacy is not None:
                for rnc_variant in (clean_rnc, str(rnc).strip()):
                    docs = legacy.where(filter=firestore.FieldFilter("rnc", "==", rnc_variant)).limit(1).get()
                    for doc in docs:
                        data = doc.to_dict()
                        client_dict = {
                            "id": doc.id,
                            "ownerUID": owner_uid,
                            "rnc": data.get("rnc", ""),
                            "razonSocial": data.get("razonSocial", ""),
                            "email": data.get("email", ""),
                            "telefono": data.get("telefono", ""),
                            "direccion": data.get("direccion", ""),
                            "crmNotes": data.get("crmNotes", ""),
                            "responsibleId": data.get("responsibleId", ""),
                            "nextContactDate": data.get("nextContactDate", ""),
                            "pipelineStage": data.get("pipelineStage", "Prospecto"),
                            "createdAt": serialize_field(data.get("createdAt")),
                            "imageUrl": data.get("imageUrl", ""),
                            "accessPin": data.get("accessPin", ""),
                            "disableAutoReminders": data.get("disableAutoReminders", False)
                        }
                        for k, v in data.items():
                            if k not in client_dict:
                                client_dict[k] = v
                        return client_dict
        except Exception as e:
            print(f"⚠️ Error al obtener cliente por RNC desde Firestore: {e}")
        return None

    @classmethod
    def save_client(cls, owner_uid=None, client_id=None, client_dict=None, sandbox=True, company_id=None):
        """Guarda o actualiza un cliente en Firestore (fuente canónica: contacts)."""
        client_dict["id"] = client_id
        client_dict["ownerUID"] = owner_uid
        client_dict["branchId"] = client_dict.get("branchId", "default-sucursal-principal")
        client_dict["projectId"] = client_dict.get("projectId")
        if "createdAt" not in client_dict or not client_dict["createdAt"]:
            client_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        
        client_dict["nextContactDate"] = serialize_field(client_dict.get("nextContactDate"))
        client_dict["createdAt"] = serialize_field(client_dict.get("createdAt"))
        client_dict["pipelineStage"] = client_dict.get("pipelineStage", "Prospecto")

        if firebase_initialized:
            email = (client_dict.get("email") or "").strip()
            if not email and company_id:
                try:
                    company_profile = cls.get_company_profile(owner_uid, company_id=company_id) or {}
                    email = (
                        company_profile.get("companyEmail")
                        or company_profile.get("email")
                        or ""
                    ).strip()
                except Exception as e:
                    print(f"⚠️ No se pudo resolver el email de la empresa para el cliente: {e}")
                    email = ""
                if email:
                    client_dict["email"] = email

            try:
                contact_dict = _client_to_contact(client_dict)
                contact_dict["id"] = client_id
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_coll_name(sandbox)).document(client_id).set(contact_dict, merge=True)
                _invalidate_clients(owner_uid, company_id=company_id)
                _invalidate_crm_contacts(owner_uid)
            except Exception as e:
                print(f"⚠️ Fallo al respaldar cliente en Firestore: {e}")

            # Link the global customer identity used by the independent portal.
            # Best-effort: never blocks saving the client.
            if company_id and email:
                try:
                    from app.services.customer_account_service import CustomerAccountService

                    if CustomerAccountService.valid_email(email):
                        contact_dict = _client_to_contact(client_dict)
                        contact_dict["id"] = client_id
                        account_id = CustomerAccountService.ensure_for_contact(
                            contact_dict, owner_uid, company_id, sandbox
                        )
                        if account_id:
                            client_dict["customerId"] = account_id
                            _company_coll(
                                company_id=company_id,
                                owner_uid=owner_uid,
                                coll_name=_client_coll_name(sandbox),
                            ).document(client_id).set({"customerId": account_id}, merge=True)
                except Exception as e:
                    print(f"⚠️ No se pudo vincular la identidad global del cliente: {e}")

        return client_dict

    @classmethod
    def update_client_pipeline(cls, owner_uid=None, client_id=None, pipeline_stage=None, sandbox=True, company_id=None):
        """Actualiza la etapa del pipeline CRM de un cliente."""
        if firebase_initialized:
            try:
                canonical = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_coll_name(sandbox))
                canonical.document(client_id).update({
                    "pipelineStage": pipeline_stage,
                    "updatedAt": firestore.SERVER_TIMESTAMP
                })
                legacy = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_legacy_coll_name(sandbox))
                if legacy is not None and legacy.document(client_id).get().exists:
                    legacy.document(client_id).update({
                        "pipelineStage": pipeline_stage,
                        "updatedAt": firestore.SERVER_TIMESTAMP
                    })
                _invalidate_clients(owner_uid, company_id=company_id)
                _invalidate_crm_contacts(owner_uid)
            except Exception as e:
                print(f"⚠️ Fallo al actualizar pipeline de cliente: {e}")

    @classmethod
    def delete_client(cls, owner_uid, client_id, sandbox=True, company_id=None, deleted_by=""):
        """Elimina un cliente en Firestore de forma segura (Soft Delete CRM-08 si posee facturas)."""
        if firebase_initialized:
            try:
                # Verificar si tiene facturas asociadas
                invoices = cls.get_invoices(owner_uid, sandbox=sandbox, company_id=company_id, quotations_only=False, include_all=True)
                has_invoices = any(inv.get("clientId") == client_id for inv in invoices)

                if has_invoices:
                    client = cls.get_client(owner_uid, client_id, sandbox=sandbox, company_id=company_id) or {}
                    client["isDeleted"] = True
                    client["deletedAt"] = datetime.now(timezone.utc).isoformat()
                    client["deletedBy"] = deleted_by or "Sistema"
                    client["estado"] = "Inactivo"
                    cls.save_client(owner_uid, client_id, client, sandbox=sandbox, company_id=company_id)
                else:
                    _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_coll_name(sandbox)).document(client_id).delete()
                    legacy = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_legacy_coll_name(sandbox))
                    if legacy is not None:
                        legacy.document(client_id).delete()

                _invalidate_clients(owner_uid, company_id=company_id)
                _invalidate_crm_contacts(owner_uid, company_id=company_id)
                return True
            except Exception as e:
                print(f"⚠️ Fallo al borrar cliente de Firestore: {e}")
                return False
        return False

    @classmethod
    def get_client_interactions(cls, owner_uid, client_id, sandbox=True, company_id=None):
        """Retorna la lista de comentarios e interacciones de un cliente, ordenados por fecha."""
        interactions = []
        seen_ids = set()
        if firebase_initialized:
            try:
                def _collect(coll_name):
                    docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(client_id).collection("interactions").get()
                    for doc in docs:
                        if doc.id in seen_ids:
                            continue
                        seen_ids.add(doc.id)
                        data = doc.to_dict()
                        interactions.append({
                            "id": doc.id,
                            "type": data.get("type", "Nota"),
                            "content": data.get("content", ""),
                            "date": serialize_field(data.get("date")),
                            "nextContactDate": serialize_field(data.get("nextContactDate")),
                            "completed": bool(data.get("completed", False)),
                            "createdBy": data.get("createdBy", ""),
                            "attachmentUrl": data.get("attachmentUrl", ""),
                            "attachmentName": data.get("attachmentName", ""),
                            "createdAt": serialize_field(data.get("createdAt"))
                        })

                _collect(_client_coll_name(sandbox))
                _collect(_client_legacy_coll_name(sandbox))

                # Ordenar por fecha o createdAt descendente (el más nuevo primero)
                interactions.sort(key=lambda x: x["createdAt"] or x["date"] or "", reverse=True)
            except Exception as e:
                print(f"⚠️ Error al obtener interacciones de cliente desde Firestore: {e}")
        return interactions

    @classmethod
    def save_client_interaction(cls, owner_uid, client_id, interaction_id, interaction_dict, sandbox=True, company_id=None):
        """Guarda una interacción y actualiza el próximo contacto del cliente principal en Firestore."""
        interaction_dict["id"] = interaction_id
        if "createdAt" not in interaction_dict or not interaction_dict["createdAt"]:
            interaction_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        
        interaction_dict["date"] = serialize_field(interaction_dict.get("date"))
        interaction_dict["nextContactDate"] = serialize_field(interaction_dict.get("nextContactDate"))
        interaction_dict["createdAt"] = serialize_field(interaction_dict.get("createdAt"))

        if firebase_initialized:
            try:
                canonical = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_coll_name(sandbox))
                # Guardar en la subcolección
                canonical.document(client_id).collection("interactions").document(interaction_id).set(interaction_dict)
                
                # Si es un seguimiento programado, o si se especificó nextContactDate, actualizar la ficha principal del cliente
                if interaction_dict.get("nextContactDate") and not interaction_dict.get("completed"):
                    canonical.document(client_id).update({
                        "nextContactDate": interaction_dict["nextContactDate"],
                        "notes": interaction_dict.get("content", "")[:100]  # Resumen breve
                    })
            except Exception as e:
                print(f"⚠️ Fallo al respaldar interacción en Firestore: {e}")

        return interaction_dict

    @classmethod
    def delete_client_interaction(cls, owner_uid, client_id, interaction_id, sandbox=True, company_id=None):
        """Elimina una interacción de un cliente."""
        if firebase_initialized:
            try:
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_coll_name(sandbox)).document(client_id).collection("interactions").document(interaction_id).delete()
                legacy = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_legacy_coll_name(sandbox))
                if legacy is not None:
                    legacy.document(client_id).collection("interactions").document(interaction_id).delete()
            except Exception as e:
                print(f"⚠️ Fallo al borrar interacción de Firestore: {e}")

    # =========================================================================
    # GESTIÓN DE CATÁLOGO (ITEMS)
    # =========================================================================

    @classmethod
    def get_items(cls, owner_uid, company_id="", sandbox=True, branch_id=None, project_id=None):
        """Retorna la lista de productos del catálogo, filtrados por sucursal y/o proyecto."""
        owner_uid = _resolve_owner_uid(company_id) or owner_uid
        import copy
        from app.services.cache_service import CacheService
        request_key = CacheService.make_key(
            "db:request:items", owner_uid, sandbox, company_id, branch_id, project_id
        )
        items = CacheService.request_get(request_key)
        if items is None:
            items = copy.deepcopy(_cached_items(owner_uid, sandbox, company_id=company_id))
            CacheService.request_set(request_key, items)
        else:
            items = copy.deepcopy(items)
        if branch_id:
            items = [i for i in items if i.get("branchId") == branch_id]
        if project_id == '__no_project__':
            items = [i for i in items if not i.get("projectId")]
        elif project_id:
            items = [i for i in items if i.get("projectId") == project_id]
        return items

    @classmethod
    def save_item(cls, owner_uid, item_id, item_dict, company_id="", sandbox=True):
        """Guarda o actualiza un producto en el catálogo en Firestore."""
        owner_uid = _resolve_owner_uid(company_id) or owner_uid
        item_dict["id"] = item_id
        item_dict["ownerUID"] = owner_uid
        item_dict["branchId"] = item_dict.get("branchId", "default-sucursal-principal")
        item_dict["projectId"] = item_dict.get("projectId")  # None si no se especifica
        if "createdAt" not in item_dict or not item_dict["createdAt"]:
            item_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        
        item_dict["price"] = float(item_dict.get("price", 0.0))
        item_dict["costPrice"] = float(item_dict.get("costPrice", 0.0))
        item_dict["pricingMode"] = item_dict.get("pricingMode", "amount")
        _mp = item_dict.get("markupPercentage")
        item_dict["markupPercentage"] = float(_mp) if _mp is not None and str(_mp).strip() != "" else None
        item_dict["priceSource"] = item_dict.get("priceSource", "")
        item_dict["priceCalculationBase"] = item_dict.get("priceCalculationBase", "")
        item_dict["avgCost"] = float(item_dict.get("avgCost", 0.0))
        item_dict["lastPurchaseCost"] = float(item_dict.get("lastPurchaseCost", 0.0))
        item_dict["valuationMethod"] = item_dict.get("valuationMethod", "")
        item_dict["barcode"] = item_dict.get("barcode", "")
        item_dict["categoryId"] = item_dict.get("categoryId", "general")
        item_dict["itbisRate"] = float(item_dict.get("itbisRate") if item_dict.get("itbisRate") is not None and str(item_dict.get("itbisRate")).strip() != "" else 0.18)
        item_dict["minStock"] = float(item_dict.get("minStock", 0.0))
        item_dict["rackLocation"] = item_dict.get("rackLocation", "")
        item_dict["totalStock"] = float(item_dict.get("totalStock", 0.0))
        item_dict["createdAt"] = serialize_field(item_dict["createdAt"])
        item_dict["isActive"] = bool(item_dict.get("isActive", True))
        item_dict["supplierName"] = item_dict.get("supplierName", "")
        item_dict["wholesalePrice"] = float(item_dict.get("wholesalePrice", 0.0))
        item_dict["brand"] = item_dict.get("brand", "")
        item_dict["maxStock"] = float(item_dict.get("maxStock", 0.0))
        item_dict["imageUrl"] = item_dict.get("imageUrl", "")

        if firebase_initialized:
            try:
                coll_name = "sandbox_items" if sandbox else "items"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(item_id).set(item_dict)
                _invalidate_items(owner_uid, company_id=company_id)
            except Exception as e:
                print(f"⚠️ Fallo al respaldar producto en Firestore: {e}")

        return item_dict

    @classmethod
    def delete_item(cls, owner_uid, item_id, company_id="", sandbox=True):
        """Elimina un producto del catálogo en Firestore."""
        owner_uid = _resolve_owner_uid(company_id) or owner_uid
        if firebase_initialized:
            try:
                coll_name = "sandbox_items" if sandbox else "items"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(item_id).delete()
                _invalidate_items(owner_uid, company_id=company_id)
            except Exception as e:
                print(f"⚠️ Fallo al borrar producto de Firestore: {e}")

    # =========================================================================
    # GESTIÓN DE CATEGORÍAS (CATEGORIES)
    # =========================================================================
    @classmethod
    def get_categories(cls, owner_uid, sandbox=True, branch_id=None, project_id=None, company_id=None):
        """Retorna la lista de categorías del catálogo, filtradas por sucursal y/o proyecto."""
        categories = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_categories" if sandbox else "categories"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    categories.append({
                        "id": doc.id,
                        "branchId": data.get("branchId", "default-sucursal-principal"),
                        "projectId": data.get("projectId"),
                        "name": data.get("name", ""),
                        "createdAt": serialize_field(data.get("createdAt"))
                    })
                
                # Sembrar categorías por defecto si está vacío
                if not categories:
                    defaults = [
                        {"id": "general", "name": "General"},
                        {"id": "alimentos", "name": "Alimentos y Bebidas"},
                        {"id": "electronica", "name": "Electrónica"},
                        {"id": "servicios", "name": "Servicios"},
                        {"id": "ferreteria", "name": "Ferretería"},
                        {"id": "otros", "name": "Otros"}
                    ]
                    for cat in defaults:
                        cat["createdAt"] = datetime.now(timezone.utc).isoformat()
                        cls.save_category(owner_uid, cat["id"], cat, sandbox=sandbox, company_id=company_id)
                        categories.append(cat)
                
                categories.sort(key=lambda x: x["name"].lower())
            except Exception as e:
                print(f"⚠️ Error al obtener categorías desde Firestore: {e}")
        if branch_id:
            categories = [c for c in categories if c.get("branchId") == branch_id]
        if project_id == '__no_project__':
            categories = [c for c in categories if not c.get("projectId")]
        elif project_id:
            categories = [c for c in categories if c.get("projectId") == project_id]
        return categories

    @classmethod
    def save_category(cls, owner_uid, category_id, category_dict, sandbox=True, company_id=None):
        """Guarda o actualiza una categoría en Firestore."""
        category_dict["id"] = category_id
        category_dict["ownerUID"] = owner_uid
        if "createdAt" not in category_dict or not category_dict["createdAt"]:
            category_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        category_dict["createdAt"] = serialize_field(category_dict["createdAt"])

        if firebase_initialized:
            try:
                coll_name = "sandbox_categories" if sandbox else "categories"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(category_id).set(category_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar categoría en Firestore: {e}")
        return category_dict

    @classmethod
    def get_or_create_category_by_name(cls, owner_uid, name, sandbox=True, company_id=None):
        """Busca una categoría por nombre (insensible a mayúsculas/minúsculas). Si no existe, la crea."""
        name_clean = name.strip()
        if not name_clean:
            return "general"
            
        categories = cls.get_categories(owner_uid, sandbox=sandbox, company_id=company_id)
        
        # Buscar coincidencia exacta insensible a mayúsculas
        for cat in categories:
            if cat["name"].lower() == name_clean.lower():
                return cat["id"]
                
        # Si no existe, crearla
        import unicodedata
        import re
        slug = unicodedata.normalize('NFKD', name_clean).encode('ascii', 'ignore').decode('ascii')
        slug = re.sub(r'[^\w\s-]', '', slug).strip().lower()
        slug = re.sub(r'[-\s]+', '-', slug)
        if not slug:
            slug = str(uuid.uuid4())[:8]
            
        existing_ids = {cat["id"] for cat in categories}
        if slug in existing_ids:
            slug = f"{slug}-{uuid.uuid4().hex[:4]}"
            
        new_cat = {
            "id": slug,
            "name": name_clean,
            "createdAt": datetime.now(timezone.utc).isoformat()
        }
        cls.save_category(owner_uid, slug, new_cat, sandbox=sandbox, company_id=company_id)
        return slug

    # =========================================================================
    # UNIDADES DE MEDIDA (MEASUREMENT UNITS & DGII CATALOG)
    # =========================================================================
    DGII_OFFICIAL_UNITS = [
        {"code": "1", "symbol": "BARR", "label": "1 - Barril (BARR)"},
        {"code": "2", "symbol": "BOL", "label": "2 - Bolsa (BOL)"},
        {"code": "3", "symbol": "BOT", "label": "3 - Bote (BOT)"},
        {"code": "4", "symbol": "BULTO", "label": "4 - Bultos (BULTO)"},
        {"code": "5", "symbol": "BOTELLA", "label": "5 - Botella (BOTELLA)"},
        {"code": "6", "symbol": "CAJ", "label": "6 - Caja/Cajón (CAJ)"},
        {"code": "7", "symbol": "CAJETILLA", "label": "7 - Cajetilla (CAJETILLA)"},
        {"code": "8", "symbol": "CM", "label": "8 - Centímetro (CM)"},
        {"code": "9", "symbol": "CIL", "label": "9 - Cilindro (CIL)"},
        {"code": "10", "symbol": "CONJ", "label": "10 - Conjunto (CONJ)"},
        {"code": "11", "symbol": "CONT", "label": "11 - Contenedor (CONT)"},
        {"code": "12", "symbol": "DÍA", "label": "12 - Día (DÍA)"},
        {"code": "13", "symbol": "DOC", "label": "13 - Docena (DOC)"},
        {"code": "14", "symbol": "FARD", "label": "14 - Fardo (FARD)"},
        {"code": "15", "symbol": "GL", "label": "15 - Galones (GL)"},
        {"code": "16", "symbol": "GRAD", "label": "16 - Grado (GRAD)"},
        {"code": "17", "symbol": "GR", "label": "17 - Gramo (GR)"},
        {"code": "18", "symbol": "GRAN", "label": "18 - Granel (GRAN)"},
        {"code": "19", "symbol": "HOR", "label": "19 - Hora (HOR)"},
        {"code": "20", "symbol": "HUAC", "label": "20 - Huacal (HUAC)"},
        {"code": "21", "symbol": "KG", "label": "21 - Kilogramo (KG)"},
        {"code": "22", "symbol": "kWh", "label": "22 - Kilovatio Hora (kWh)"},
        {"code": "23", "symbol": "LB", "label": "23 - Libra (LB)"},
        {"code": "24", "symbol": "LITRO", "label": "24 - Litro (LITRO)"},
        {"code": "25", "symbol": "LOT", "label": "25 - Lote (LOT)"},
        {"code": "26", "symbol": "M", "label": "26 - Metro (M)"},
        {"code": "27", "symbol": "M2", "label": "27 - Metro Cuadrado (M2)"},
        {"code": "28", "symbol": "M3", "label": "28 - Metro Cúbico (M3)"},
        {"code": "29", "symbol": "MMBTU", "label": "29 - Millones de Unidades Térmicas (MMBTU)"},
        {"code": "30", "symbol": "MIN", "label": "30 - Minuto (MIN)"},
        {"code": "31", "symbol": "PAQ", "label": "31 - Paquete (PAQ)"},
        {"code": "32", "symbol": "PAR", "label": "32 - Par (PAR)"},
        {"code": "33", "symbol": "PIE", "label": "33 - Pie (PIE)"},
        {"code": "34", "symbol": "PZA", "label": "34 - Pieza (PZA)"},
        {"code": "35", "symbol": "ROL", "label": "35 - Rollo (ROL)"},
        {"code": "36", "symbol": "SOBR", "label": "36 - Sobre (SOBR)"},
        {"code": "37", "symbol": "SEG", "label": "37 - Segundo (SEG)"},
        {"code": "38", "symbol": "TANQUE", "label": "38 - Tanque (TANQUE)"},
        {"code": "39", "symbol": "TONE", "label": "39 - Tonelada (TONE)"},
        {"code": "40", "symbol": "TUB", "label": "40 - Tubo (TUB)"},
        {"code": "41", "symbol": "YD", "label": "41 - Yarda (YD)"},
        {"code": "42", "symbol": "YD2", "label": "42 - Yarda cuadrada (YD2)"},
        {"code": "43", "symbol": "UND", "label": "43 - Unidad (UND)"},
        {"code": "44", "symbol": "EA", "label": "44 - Elemento (EA)"},
        {"code": "45", "symbol": "MILLAR", "label": "45 - Millar (MILLAR)"},
        {"code": "46", "symbol": "SAC", "label": "46 - Saco (SAC)"},
        {"code": "47", "symbol": "LAT", "label": "47 - Lata (LAT)"},
        {"code": "48", "symbol": "DIS", "label": "48 - Display (DIS)"},
        {"code": "49", "symbol": "BID", "label": "49 - Bidón (BID)"},
        {"code": "50", "symbol": "RAC", "label": "50 - Ración (RAC)"},
        {"code": "51", "symbol": "Q", "label": "51 - Quintal (Q)"},
        {"code": "52", "symbol": "GRT", "label": "52 - Toneladas de registro bruto (GRT)"},
        {"code": "53", "symbol": "P2", "label": "53 - Pie Cuadrado (P2)"},
        {"code": "54", "symbol": "PAX", "label": "54 - Pasajero (PAX)"},
        {"code": "55", "symbol": "PULG", "label": "55 - Pulgadas (PULG)"},
        {"code": "56", "symbol": "STAY", "label": "56 - Parqueo Barcos En Muelle (STAY)"},
        {"code": "57", "symbol": "BDJ", "label": "57 - Bandeja (BDJ)"},
        {"code": "58", "symbol": "HA", "label": "58 - Hectárea (HA)"},
        {"code": "59", "symbol": "ML", "label": "59 - Mililitro (ML)"},
        {"code": "60", "symbol": "MG", "label": "60 - Miligramo (MG)"},
        {"code": "61", "symbol": "OZ", "label": "61 - Onzas (OZ)"},
        {"code": "62", "symbol": "OZT", "label": "62 - Onzas Troy (OZT)"},
    ]

    STANDARD_MEASUREMENT_UNITS = [
        {"id": "unidad", "name": "Unidad", "symbol": "ud", "dgiiCode": "43"},
        {"id": "caja", "name": "Caja", "symbol": "cj", "dgiiCode": "6"},
        {"id": "libra", "name": "Libra", "symbol": "lb", "dgiiCode": "23"},
        {"id": "kilogramo", "name": "Kilogramo", "symbol": "kg", "dgiiCode": "21"},
        {"id": "gramo", "name": "Gramo", "symbol": "gr", "dgiiCode": "17"},
        {"id": "onza", "name": "Onza", "symbol": "oz", "dgiiCode": "61"},
        {"id": "quintal", "name": "Quintal", "symbol": "q", "dgiiCode": "51"},
        {"id": "tonelada", "name": "Tonelada", "symbol": "tone", "dgiiCode": "39"},
        {"id": "litro", "name": "Litro", "symbol": "lt", "dgiiCode": "24"},
        {"id": "galon", "name": "Galón", "symbol": "gl", "dgiiCode": "15"},
        {"id": "mililitro", "name": "Mililitro", "symbol": "ml", "dgiiCode": "59"},
        {"id": "botella", "name": "Botella", "symbol": "bot", "dgiiCode": "5"},
        {"id": "lata", "name": "Lata", "symbol": "lat", "dgiiCode": "47"},
        {"id": "barril", "name": "Barril", "symbol": "barr", "dgiiCode": "1"},
        {"id": "bidon", "name": "Bidón", "symbol": "bid", "dgiiCode": "49"},
        {"id": "tanque", "name": "Tanque", "symbol": "tq", "dgiiCode": "38"},
        {"id": "paquete", "name": "Paquete", "symbol": "paq", "dgiiCode": "31"},
        {"id": "saco", "name": "Saco", "symbol": "sac", "dgiiCode": "46"},
        {"id": "bulto", "name": "Bulto", "symbol": "bulto", "dgiiCode": "4"},
        {"id": "huacal", "name": "Huacal", "symbol": "huac", "dgiiCode": "20"},
        {"id": "fardo", "name": "Fardo", "symbol": "fard", "dgiiCode": "14"},
        {"id": "display", "name": "Display", "symbol": "dis", "dgiiCode": "48"},
        {"id": "bandeja", "name": "Bandeja", "symbol": "bdj", "dgiiCode": "57"},
        {"id": "bolsa", "name": "Bolsa", "symbol": "bol", "dgiiCode": "2"},
        {"id": "rollo", "name": "Rollo", "symbol": "rol", "dgiiCode": "35"},
        {"id": "sobre", "name": "Sobre", "symbol": "sobr", "dgiiCode": "36"},
        {"id": "docena", "name": "Docena", "symbol": "doc", "dgiiCode": "13"},
        {"id": "millar", "name": "Millar", "symbol": "millar", "dgiiCode": "45"},
        {"id": "pieza", "name": "Pieza", "symbol": "pza", "dgiiCode": "34"},
        {"id": "par", "name": "Par", "symbol": "par", "dgiiCode": "32"},
        {"id": "conjunto", "name": "Conjunto", "symbol": "conj", "dgiiCode": "10"},
        {"id": "metro", "name": "Metro", "symbol": "m", "dgiiCode": "26"},
        {"id": "metro-cuadrado", "name": "Metro Cuadrado", "symbol": "m²", "dgiiCode": "27"},
        {"id": "metro-cubico", "name": "Metro Cúbico", "symbol": "m³", "dgiiCode": "28"},
        {"id": "centimetro", "name": "Centímetro", "symbol": "cm", "dgiiCode": "8"},
        {"id": "pie", "name": "Pie", "symbol": "pie", "dgiiCode": "33"},
        {"id": "pie-cuadrado", "name": "Pie Cuadrado", "symbol": "p²", "dgiiCode": "53"},
        {"id": "yarda", "name": "Yarda", "symbol": "yd", "dgiiCode": "41"},
        {"id": "pulgada", "name": "Pulgada", "symbol": "pulg", "dgiiCode": "55"},
        {"id": "servicio", "name": "Servicio", "symbol": "srv", "dgiiCode": "43"},
        {"id": "hora", "name": "Hora", "symbol": "hr", "dgiiCode": "19"},
        {"id": "dia", "name": "Día", "symbol": "día", "dgiiCode": "12"},
        {"id": "mes", "name": "Mes", "symbol": "mes", "dgiiCode": "43"},
        {"id": "granel", "name": "Granel", "symbol": "gran", "dgiiCode": "18"},
        {"id": "lote", "name": "Lote", "symbol": "lot", "dgiiCode": "25"},
        {"id": "otros", "name": "Otros", "symbol": "", "dgiiCode": "43"},
    ]

    @classmethod
    def get_dgii_official_units(cls):
        """Retorna la tabla oficial de 62 unidades de medida reconocidas por DGII e-CF."""
        return list(cls.DGII_OFFICIAL_UNITS)

    @classmethod
    def get_standard_measurement_units(cls):
        """Retorna las unidades estándar base con formato de presentación."""
        units = []
        for u in cls.STANDARD_MEASUREMENT_UNITS:
            symbol = u.get("symbol", "").strip()
            name = u.get("name", "").strip()
            display = f"{name} ({symbol})" if symbol else name
            units.append({
                "id": u["id"],
                "name": name,
                "symbol": symbol,
                "dgiiCode": u.get("dgiiCode", "43"),
                "display": display,
                "isCustom": False
            })
        return units

    @classmethod
    def get_measurement_units(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna la combinación de unidades base y unidades personalizadas creadas por la empresa."""
        # 1. Base estándar
        base_units = cls.get_standard_measurement_units()
        known_names = {u["name"].lower(): u for u in base_units}
        custom_units = []

        # 2. Unidades personalizadas de Firestore
        if firebase_initialized:
            try:
                coll_name = "sandbox_units" if sandbox else "units"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    name = (data.get("name") or doc.id).strip()
                    if not name:
                        continue
                    symbol = (data.get("symbol") or "").strip()
                    dgii_code = str(data.get("dgiiCode") or "43").strip()
                    display = f"{name} ({symbol})" if symbol else name
                    item = {
                        "id": doc.id,
                        "name": name,
                        "symbol": symbol,
                        "dgiiCode": dgii_code,
                        "display": display,
                        "isCustom": True,
                        "createdAt": serialize_field(data.get("createdAt"))
                    }
                    nl = name.lower()
                    if nl in known_names:
                        # Si fue personalizada sobreescrita, actualizar metadatos
                        known_names[nl].update(item)
                    else:
                        custom_units.append(item)
            except Exception as e:
                print(f"⚠️ Error al obtener unidades de medida personalizadas: {e}")

        # Ordenamiento: 'Unidad' primero, luego el resto ordenado alfabéticamente
        all_units = list(known_names.values()) + custom_units
        first_unit = None
        rest_units = []
        for u in all_units:
            if u["name"].lower() == "unidad":
                first_unit = u
            else:
                rest_units.append(u)
        rest_units.sort(key=lambda x: x["name"].lower())
        return ([first_unit] if first_unit else []) + rest_units

    @classmethod
    def save_measurement_unit(cls, owner_uid, unit_id, unit_dict, sandbox=True, company_id=None):
        """Guarda o actualiza una unidad de medida personalizada en Firestore."""
        unit_dict["id"] = unit_id
        unit_dict["ownerUID"] = owner_uid
        if "createdAt" not in unit_dict or not unit_dict["createdAt"]:
            unit_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        unit_dict["createdAt"] = serialize_field(unit_dict["createdAt"])

        if firebase_initialized:
            try:
                coll_name = "sandbox_units" if sandbox else "units"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(unit_id).set(unit_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar unidad de medida en Firestore: {e}")
        return unit_dict

    # =========================================================================
    # LISTAS DE PRECIOS (PRICE LISTS)
    # =========================================================================
    @classmethod
    def get_price_lists(cls, owner_uid, sandbox=True, branch_id=None, project_id=None, company_id=None):
        """Retorna la lista de listas de precios, filtradas por sucursal y/o proyecto."""
        lists = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_price_lists" if sandbox else "price_lists"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    lists.append({
                        "id": doc.id,
                        "branchId": data.get("branchId", "default-sucursal-principal"),
                        "projectId": data.get("projectId"),
                        "name": data.get("name", ""),
                        "description": data.get("description", ""),
                        "isDefault": bool(data.get("isDefault", False)),
                        "isActive": bool(data.get("isActive", True)),
                        "createdAt": serialize_field(data.get("createdAt"))
                    })
                lists.sort(key=lambda x: x["name"].lower())
            except Exception as e:
                print(f"⚠️ Error al obtener listas de precios desde Firestore: {e}")
        if branch_id:
            lists = [l for l in lists if l.get("branchId") == branch_id]
        if project_id == '__no_project__':
            lists = [l for l in lists if not l.get("projectId")]
        elif project_id:
            lists = [l for l in lists if l.get("projectId") == project_id]
        return lists

    @classmethod
    def get_price_list(cls, owner_uid, list_id, sandbox=True, company_id=None):
        """Retorna una lista de precios específica por su ID."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_price_lists" if sandbox else "price_lists"
                doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(list_id).get()
                if doc.exists:
                    data = doc.to_dict()
                    return {
                        "id": doc.id,
                        "name": data.get("name", ""),
                        "description": data.get("description", ""),
                        "isDefault": bool(data.get("isDefault", False)),
                        "isActive": bool(data.get("isActive", True)),
                        "createdAt": serialize_field(data.get("createdAt"))
                    }
            except Exception as e:
                print(f"⚠️ Error al obtener lista de precios desde Firestore: {e}")
        return None

    @classmethod
    def save_price_list(cls, owner_uid, list_id, list_dict, sandbox=True, company_id=None):
        """Guarda o actualiza una lista de precios en Firestore."""
        list_dict["id"] = list_id
        list_dict["ownerUID"] = owner_uid
        list_dict["branchId"] = list_dict.get("branchId", "default-sucursal-principal")
        list_dict["projectId"] = list_dict.get("projectId", None)
        if "createdAt" not in list_dict or not list_dict["createdAt"]:
            list_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        list_dict["createdAt"] = serialize_field(list_dict["createdAt"])

        if firebase_initialized:
            try:
                coll_name = "sandbox_price_lists" if sandbox else "price_lists"
                # Si se marca como default, quitar default de las demás
                if list_dict.get("isDefault"):
                    existing = cls.get_price_lists(owner_uid, sandbox=sandbox, company_id=company_id)
                    for pl in existing:
                        if pl["id"] != list_id and pl["isDefault"]:
                            _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(pl["id"]).update({"isDefault": False})
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(list_id).set(list_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar lista de precios en Firestore: {e}")
        return list_dict

    @classmethod
    def delete_price_list(cls, owner_uid, list_id, sandbox=True, company_id=None):
        """Elimina una lista de precios y sus precios asociados en Firestore."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_price_lists" if sandbox else "price_lists"
                # Eliminar precios de items asociados
                items_coll = coll_name + "_items"
                item_docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=items_coll).where(filter=firestore.FieldFilter("priceListId", "==", list_id)).get()
                for idoc in item_docs:
                    idoc.reference.delete()
                # Eliminar la lista
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(list_id).delete()
            except Exception as e:
                print(f"⚠️ Fallo al borrar lista de precios de Firestore: {e}")

    @classmethod
    def get_price_list_items(cls, owner_uid, price_list_id, sandbox=True, company_id=None):
        """Retorna los precios de todos los items en una lista de precios."""
        prices = {}
        if firebase_initialized:
            try:
                coll_name = "sandbox_price_lists" if sandbox else "price_lists"
                items_coll = coll_name + "_items"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=items_coll).where(filter=firestore.FieldFilter("priceListId", "==", price_list_id)).get()
                for doc in docs:
                    data = doc.to_dict()
                    prices[data.get("itemId")] = {
                        "id": doc.id,
                        "price": float(data.get("price", 0.0)),
                        "costPrice": float(data.get("costPrice", 0.0)),
                        "wholesalePrice": float(data.get("wholesalePrice", 0.0)),
                        "pricingMode": data.get("pricingMode", "fixed"),
                        "discountPercentage": float(data.get("discountPercentage", 0.0)),
                        "basePrice": float(data.get("basePrice", 0.0)),
                    }
            except Exception as e:
                print(f"⚠️ Error al obtener precios de lista desde Firestore: {e}")
        return prices

    @classmethod
    def save_price_list_item(cls, owner_uid, price_list_id, item_id, price_dict, sandbox=True, company_id=None):
        """Guarda o actualiza el precio de un item en una lista de precios."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_price_lists" if sandbox else "price_lists"
                items_coll = coll_name + "_items"
                doc_id = f"{price_list_id}_{item_id}"
                price_dict["priceListId"] = price_list_id
                price_dict["itemId"] = item_id
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=items_coll).document(doc_id).set(price_dict)
                return doc_id
            except Exception as e:
                print(f"⚠️ Fallo al guardar precio de item en lista: {e}")
        return None

    @classmethod
    def delete_price_list_item(cls, owner_uid, price_list_id, item_id, sandbox=True, company_id=None):
        """Elimina el precio de un item en una lista de precios."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_price_lists" if sandbox else "price_lists"
                items_coll = coll_name + "_items"
                doc_id = f"{price_list_id}_{item_id}"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=items_coll).document(doc_id).delete()
            except Exception as e:
                print(f"⚠️ Fallo al borrar precio de item en lista: {e}")

    # =========================================================================
    # GESTIÓN DE SECUENCIAS FISCALES
    # =========================================================================

    @classmethod
    def get_sequences(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna las secuencias fiscales del owner."""
        import copy
        return copy.deepcopy(_cached_sequences(owner_uid, sandbox, company_id=company_id))

    @classmethod
    def save_sequence(cls, owner_uid, seq_id, seq_dict, sandbox=True, company_id=None):
        """Guarda o actualiza una secuencia fiscal."""
        seq_dict["id"] = seq_id
        seq_dict["ownerUID"] = owner_uid
        if "creadoEn" not in seq_dict or not seq_dict["creadoEn"]:
            seq_dict["creadoEn"] = datetime.now(timezone.utc).isoformat()
        
        seq_dict["secuenciaInicial"] = int(seq_dict["secuenciaInicial"])
        seq_dict["secuenciaFinal"] = int(seq_dict["secuenciaFinal"])
        seq_dict["ultimoConsecutivoUsado"] = int(seq_dict.get("ultimoConsecutivoUsado", seq_dict["secuenciaInicial"] - 1))
        seq_dict["alertaMinimoDisponible"] = int(seq_dict.get("alertaMinimoDisponible", 100))
        seq_dict["bloqueadaManualmente"] = bool(seq_dict.get("bloqueadaManualmente", False))
        seq_dict["creadoEn"] = serialize_field(seq_dict["creadoEn"])

        if firebase_initialized:
            try:
                coll_name = "sandbox_sequences" if sandbox else "sequences"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(seq_id).set(seq_dict)
                _invalidate_sequences(owner_uid, company_id=company_id)
            except Exception as e:
                print(f"⚠️ Fallo al respaldar secuencia en Firestore: {e}")
        return seq_dict

    @classmethod
    def consume_next_sequence(cls, owner_uid, tipo_comprobante, usuario_email, sandbox=True, company_id=None):
        """
        Bloquea y consume el siguiente consecutivo de una secuencia fiscal en Firestore.
        Garantiza consistencia mutua usando transacciones nativas de Firestore.
        Valida período fiscal abierto y fecha de expiración de la secuencia.
        """
        if not firebase_initialized:
            raise RuntimeError("El SDK de Firebase Admin no está inicializado.")

        coll_seq = "sandbox_sequences" if sandbox else "sequences"
        coll_log = "sandbox_sequence_logs" if sandbox else "sequence_logs"

        # Cuando la empresa está configurada para emitir sin e-CF, no se consume
        # secuencia fiscal DGII (no se requiere una secuencia autorizada por la DGII).
        try:
            resolved_cid = company_id or _resolve_company_id(owner_uid)
            comp = cls.get_company(resolved_cid) if resolved_cid else None
            if comp is not None and not bool(comp.get("emit_ecf", True)):
                return "", None
        except Exception:
            pass

        # Validar que exista un período fiscal abierto para el mes actual
        try:
            from app.services.fiscal_period_service import FiscalPeriodService
            today = datetime.now(timezone.utc)
            period_key = f"{today.year}-{today.month:02d}"
            period = FiscalPeriodService.get_period(owner_uid, today.year, today.month)
            if period and period.get("status") == "closed":
                raise ValueError(
                    f"El período fiscal {period_key} está cerrado. "
                    "No se pueden emitir comprobantes en períodos cerrados."
                )
            if not period:
                FiscalPeriodService.ensure_period_exists(owner_uid, today.year, today.month)
        except ValueError:
            raise
        except Exception:
            pass  # Si falla la validación de período, continuar (no blocker)

        transaction = db_firestore.transaction()

        @firestore.transactional
        def run_in_transaction(transaction):
            seq_ref_query = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_seq)\
                .where(filter=firestore.FieldFilter("tipoComprobante", "==", tipo_comprobante))\
                .where(filter=firestore.FieldFilter("estado", "==", "ACTIVA"))\
                .where(filter=firestore.FieldFilter("bloqueadaManualmente", "==", False))\
                .limit(1)
            
            seq_docs = seq_ref_query.get(transaction=transaction)
            if not seq_docs:
                raise ValueError(f"No hay una secuencia fiscal ACTIVA autorizada por la DGII para {tipo_comprobante}.")
            
            seq_doc = seq_docs[0]
            seq_data = seq_doc.to_dict()
            seq_id = seq_doc.id

            secuenciaInicial = int(seq_data.get("secuenciaInicial", 1))
            secuenciaFinal = int(seq_data.get("secuenciaFinal", 1))
            ultimoConsecutivoUsado = int(seq_data.get("ultimoConsecutivoUsado", secuenciaInicial - 1))

            fecha_exp = seq_data.get("fechaExpiracion", "")
            if fecha_exp:
                try:
                    fecha_exp_str = str(fecha_exp)[:10]
                    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    if fecha_exp_str and fecha_exp_str < today_str:
                        transaction.update(_company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_seq).document(seq_id), {
                            "estado": "EXPIRADA"
                        })
                        raise ValueError(f"La secuencia fiscal autorizada para {tipo_comprobante} está EXPIRADA.")
                except ValueError:
                    raise
                except Exception:
                    pass

            next_consecutivo = ultimoConsecutivoUsado + 1
            if next_consecutivo > secuenciaFinal:
                transaction.update(_company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_seq).document(seq_id), {
                    "estado": "AGOTADA"
                })
                raise ValueError(f"La secuencia fiscal autorizada para {tipo_comprobante} se ha AGOTADO.")

            encf = f"{tipo_comprobante}{next_consecutivo:010d}"

            status = "ACTIVA"
            if next_consecutivo >= secuenciaFinal:
                status = "AGOTADA"
            
            transaction.update(_company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_seq).document(seq_id), {
                "ultimoConsecutivoUsado": next_consecutivo,
                "estado": status
            })

            log_id = str(uuid.uuid4())
            fecha_registro = datetime.now(timezone.utc).isoformat()
            
            log_data = {
                "id": log_id,
                "encf": encf,
                "tipoComprobante": tipo_comprobante,
                "consecutivo": next_consecutivo,
                "idSecuenciaOrigen": seq_id,
                "estado": "GENERATED",
                "motivo": "Emisión automatizada",
                "fechaRegistro": fecha_registro,
                "usuario": usuario_email,
                "ambiente": "SANDBOX" if sandbox else "PRODUCCION",
                "xmlEnviado": "",
                "respuestaDGII": "",
                "duracionTransaccionMs": 0
            }
            
            transaction.set(_company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_log).document(log_id), log_data)
            
            return encf, log_id

        try:
            encf, log_id = run_in_transaction(transaction)
            return encf, log_id
        except Exception as e:
            if isinstance(e, ValueError):
                raise e
            raise RuntimeError(f"Error al consumir secuencia en Firestore: {e}")

    @classmethod
    def update_sequence_log(cls, owner_uid, log_id, updates, sandbox=True, company_id=None):
        """Actualiza un log de secuencia específico en Firestore."""
        if firebase_initialized:
            try:
                coll_log = "sandbox_sequence_logs" if sandbox else "sequence_logs"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_log).document(log_id).update(updates)
            except Exception as e:
                print(f"⚠️ Error al actualizar log de secuencia: {e}")

    @classmethod
    def get_sequence_logs(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna el registro histórico inmutable de consecutivos consumidos desde Firestore."""
        logs = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_sequence_logs" if sandbox else "sequence_logs"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    logs.append({
                        "id": doc.id,
                        "encf": data.get("encf", ""),
                        "tipoComprobante": data.get("tipoComprobante", ""),
                        "consecutivo": int(data.get("consecutivo", 0)),
                        "idSecuenciaOrigen": data.get("idSecuenciaOrigen", ""),
                        "estado": data.get("estado", "GENERATED"),
                        "motivo": data.get("motivo", ""),
                        "fechaRegistro": serialize_field(data.get("fechaRegistro")),
                        "usuario": data.get("usuario", ""),
                        "ambiente": data.get("ambiente", ""),
                        "xmlEnviado": data.get("xmlEnviado", ""),
                        "respuestaDGII": data.get("respuestaDGII", ""),
                        "duracionTransaccionMs": int(data.get("duracionTransaccionMs", 0))
                    })
                logs.sort(key=lambda x: x["fechaRegistro"] or "", reverse=True)
            except Exception as e:
                print(f"⚠️ Error al obtener logs de secuencias de Firestore: {e}")
        return logs

    @classmethod
    def get_cancellations(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna el listado de rangos anulados desde Firestore."""
        cancs = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_cancellations" if sandbox else "cancellations"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    cancs.append({
                        "id": doc.id,
                        "idCompany": data.get("idCompany", ""),
                        "series": data.get("series", ""),
                        "startSequence": int(data.get("startSequence", 0)),
                        "endSequence": int(data.get("endSequence", 0)),
                        "reason": data.get("reason", ""),
                    "status": data.get("status", ""),
                    "date": serialize_field(data.get("date")),
                        "responseMessage": data.get("responseMessage", ""),
                        "cancellationCode": data.get("cancellationCode", "")
                    })
                cancs.sort(key=lambda x: x["date"] or "", reverse=True)
            except Exception as e:
                print(f"⚠️ Error al obtener anulaciones desde Firestore: {e}")
        return cancs

    @classmethod
    def save_cancellation(cls, owner_uid, cancellation_id, canc_dict, sandbox=True, company_id=None):
        """Registra una anulación en Firestore."""
        canc_dict["id"] = cancellation_id
        canc_dict["ownerUID"] = owner_uid
        canc_dict["branchId"] = canc_dict.get("branchId", "default-sucursal-principal")
        canc_dict["projectId"] = canc_dict.get("projectId", None)
        if "date" not in canc_dict or not canc_dict["date"]:
            canc_dict["date"] = datetime.now(timezone.utc).isoformat()
        
        canc_dict["startSequence"] = int(canc_dict["startSequence"])
        canc_dict["endSequence"] = int(canc_dict["endSequence"])
        canc_dict["date"] = serialize_field(canc_dict["date"])

        if firebase_initialized:
            try:
                coll_name = "sandbox_cancellations" if sandbox else "cancellations"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(cancellation_id).set(canc_dict)
            except Exception as e:
                print(f"⚠️ Fallo al respaldar anulación en Firestore: {e}")
        return canc_dict

    # =========================================================================
    # GESTIÓN DE FACTURAS (INVOICES)
    # =========================================================================

    @classmethod
    def get_invoices(cls, owner_uid, sandbox=True, quotations_only=False, include_all=False, branch_id=None, project_id=None, company_id=None):
        """Retorna las facturas o cotizaciones de un owner, filtradas por sucursal y/o proyecto."""
        import copy
        from app.services.cache_service import CacheService
        request_key = CacheService.make_key(
            "db:request:invoices", owner_uid, sandbox, quotations_only,
            include_all, company_id, branch_id, project_id,
        )
        invoices = CacheService.request_get(request_key)
        if invoices is None:
            invoices = copy.deepcopy(_cached_invoices(
                owner_uid, sandbox, quotations_only, include_all, company_id=company_id
            ))
            CacheService.request_set(request_key, invoices)
        else:
            invoices = copy.deepcopy(invoices)
        if branch_id:
            invoices = [inv for inv in invoices if inv.get("branchId") == branch_id]
        if project_id == '__no_project__':
            invoices = [inv for inv in invoices if not inv.get("projectId")]
        elif project_id:
            invoices = [inv for inv in invoices if inv.get("projectId") == project_id]
        return invoices

    @classmethod
    def get_contingency_invoices(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna solo facturas en modo contingencia (FALLBACK) no sincronizadas con la DGII."""
        import copy
        return copy.deepcopy(_cached_contingency_invoices(owner_uid, sandbox, company_id=company_id))

    @classmethod
    def get_pending_api_invoices(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna facturas emitidas en modo API con estado PENDING (por reconciliar)."""
        import copy
        return copy.deepcopy(_cached_pending_api_invoices(owner_uid, sandbox, company_id=company_id))

    @classmethod
    def get_invoice(cls, owner_uid, invoice_id, sandbox=True, company_id=None):
        """Retorna una única factura por ID desde Firestore."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_invoices" if sandbox else "invoices"
                doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(invoice_id).get()
                if doc.exists:
                    data = doc.to_dict()
                    if data.get("isDeleted"):
                        return None
                    
                    items = []
                    for it in data.get("items", []):
                        items.append({
                            "id": it.get("id", ""),
                            "catalogId": it.get("catalogId") or it.get("itemId") or it.get("id", ""),
                            "itemId": it.get("itemId") or it.get("catalogId") or it.get("id", ""),
                            "code": it.get("code", ""),
                            "type": it.get("type", "Bien"),
                            "name": it.get("name", ""),
                            "unit": it.get("unit", "Unidad"),
                            "price": float(it.get("price", 0.0)),
                            "quantity": int(it.get("quantity", 1)),
                            "itbisRate": float(it.get("itbisRate") if it.get("itbisRate") is not None and str(it.get("itbisRate")).strip() != "" else 0.18),
                            "discountRate": float(it.get("discountRate", 0.0)),
                            "subtotal": float(it.get("subtotal", 0.0)),
                            "itbisAmount": float(it.get("itbisAmount", it.get("itbis_amount", 0.0))),
                            "total": float(it.get("total", 0.0)),
                            "reingresoStock": bool(it.get("reingresoStock", False)),
                            "originalInvoiceId": it.get("originalInvoiceId", ""),
                            "originalLineId": it.get("originalLineId", ""),
                            "warehouseId": it.get("warehouseId", ""),
                            "quantityReturned": float(it.get("quantityReturned", 0.0) or 0.0),
                            "originalCost": float(it.get("originalCost", 0.0) or 0.0),
                            "returnReason": it.get("returnReason", ""),
                            "returnCondition": it.get("returnCondition", "disponible"),
                            "returnNotes": it.get("returnNotes", ""),
                            "codigoImpuesto": it.get("codigoImpuesto", ""),
                            "tasaImpuestoAdicional": float(it.get("tasaImpuestoAdicional", 0.0)),
                            "gradosAlcohol": float(it.get("gradosAlcohol", 0.0)),
                            "cantidadReferencia": float(it.get("cantidadReferencia", 0.0)),
                            "subcantidad": float(it.get("subcantidad", 1.0)),
                            "precioReferencia": float(it.get("precioReferencia", 0.0)),
                            "isc_especifico_amount": float(it.get("isc_especifico_amount", it.get("iscEspecificoAmount", 0.0))),
                            "isc_advalorem_amount": float(it.get("isc_advalorem_amount", it.get("iscAdValoremAmount", 0.0))),
                            "otros_impuestos_amount": float(it.get("otros_impuestos_amount", it.get("otrosImpuestosAmount", 0.0)))
                        })

                    inventory_returns = []
                    for ret in data.get("inventoryReturns", []) or []:
                        inventory_returns.append({
                            "itemId": ret.get("itemId", ""),
                            "name": ret.get("name", ""),
                            "code": ret.get("code", ""),
                            "quantityReturned": float(ret.get("quantityReturned", 0.0) or 0.0),
                            "warehouseId": ret.get("warehouseId", ""),
                            "returnReason": ret.get("returnReason", ""),
                            "returnCondition": ret.get("returnCondition", "disponible"),
                            "returnNotes": ret.get("returnNotes", ""),
                        })


                    # Cargar acuerdo y cuotas con retrocompatibilidad
                    agreement = data.get("paymentAgreement") or {
                        "enabled": False,
                        "installmentsCount": 1,
                        "frequency": "mensual",
                        "lateFeePercentage": 5.0
                    }
                    
                    net_payable = float(data.get("netPayable", 0.0))
                    status = data.get("status", "Borrador")
                    
                    # Evaluar vencimiento de facturas
                    due_date_str = serialize_field(data.get("dueDate"))
                    if status in ["Emitida", "Parcialmente Cobrada"] and due_date_str:
                        due_date_clean = due_date_str[:10]
                        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                        if due_date_clean < today_str:
                            status = "Vencida"
                            
                    total_paid = float(data.get("totalPaid", data.get("netPayable", 0.0) if status == "Cobrada" else 0.0))
                    remaining_balance = float(data.get("remainingBalance", 0.0 if status == "Cobrada" else data.get("netPayable", 0.0)))

                    if remaining_balance <= 0.01 and total_paid > 0.01:
                        status = "Cobrada"
                    
                    installments = data.get("installments")
                    if not installments:
                        # Generar cuota única retrocompatible
                        installments = [{
                            "id": "cuota-unica-default",
                            "installmentNumber": 1,
                            "amount": net_payable,
                            "dueDate": serialize_field(data.get("dueDate")),
                            "status": "Saldada" if status == "Cobrada" else "Pendiente",
                            "paidAmount": total_paid,
                            "remainingBalance": remaining_balance
                        }]
                    else:
                        # Asegurar tipos correctos
                        formatted_installments = []
                        for inst in installments:
                            formatted_installments.append({
                                "id": inst.get("id", str(uuid.uuid4())),
                                "installmentNumber": int(inst.get("installmentNumber", 1)),
                                "amount": float(inst.get("amount", 0.0)),
                                "dueDate": serialize_field(inst.get("dueDate")),
                                "status": inst.get("status", "Pendiente"),
                                "paidAmount": float(inst.get("paidAmount", 0.0)),
                                "remainingBalance": float(inst.get("remainingBalance", 0.0))
                            })
                        installments = formatted_installments

                    dgii_status = data.get("dgiiStatus")
                    if not dgii_status:
                        if data.get("emisionMode") == "FALLBACK":
                            dgii_status = "CONTINGENCY"
                        elif data.get("isSyncedWithDGII"):
                            dgii_status = "ACCEPTED"
                        elif data.get("status") == "Pendiente DGII":
                            dgii_status = "PENDING"
                        else:
                            dgii_status = ""

                    return {
                        "id": doc.id,
                        "invoiceNumber": data.get("invoiceNumber", ""),
                        "date": serialize_field(data.get("date")),
                        "dueDate": serialize_field(data.get("dueDate")),
                        "clientId": data.get("clientId", ""),
                        "clientName": data.get("clientName", ""),
                        "clientRNC": data.get("clientRNC", ""),
                        "status": status,
                        "ecfType": data.get("ecfType", "Factura de Consumo (E32)"),
                        "encf": data.get("encf", ""),
                        "xmlSignature": data.get("xmlSignature", ""),
                        "xmlContent": data.get("xmlContent", ""),
                        "qrCodeURL": data.get("qrCodeURL", ""),
                        "trackId": data.get("trackId", ""),
                        "codigoSeguridad": data.get("codigoSeguridad", ""),
                        "isSyncedWithDGII": bool(data.get("isSyncedWithDGII", False)),
                        "emisionMode": data.get("emisionMode", ""),
                        "dgiiStatus": dgii_status,
                        "contingencyEmittedAt": serialize_field(data.get("contingencyEmittedAt")),
                        "creditedAmount": float(data.get("creditedAmount", 0.0)),
                        "retainedISR": float(data.get("retainedISR", 0.0)),
                        "retainedITBIS": float(data.get("retainedITBIS", 0.0)),
                        "netPayable": net_payable,
                        "subtotal": float(data.get("subtotal", 0.0)),
                        "totalITBIS": float(data.get("totalITBIS", 0.0)),
                        "total": float(data.get("total", 0.0)),
                        "isQuotation": bool(data.get("isQuotation", False)),
                        "documentType": _resolve_document_type(data),
                        "isConvertedToInvoice": bool(data.get("isConvertedToInvoice", False)),
                        "notes": data.get("notes", ""),
                        "comentario": data.get("comentario", ""),
                        "footer": data.get("footer", ""),
                    "isRecurring": bool(data.get("isRecurring", False)),
                    "recurrenceInterval": data.get("recurrenceInterval", "mensual"),
                    "nextOccurrenceDate": serialize_field(data.get("nextOccurrenceDate")),
                    "contractId": data.get("contractId") or data.get("contract_id") or "",
                    "contractNumber": data.get("contractNumber", ""),
                    "occurrenceId": data.get("occurrenceId", ""),
                        "firebasePDFURL": data.get("firebasePDFURL", ""),
                        "firebaseXMLURL": data.get("firebaseXMLURL", ""),
                        "currency": data.get("currency", "DOP"),
                        "paymentType": data.get("paymentType", "Contado"),
                        "paymentMethod": data.get("paymentMethod", "Efectivo"),
                        "payments": data.get("payments", []),
                        "paidAmount": float(data.get("paidAmount", total_paid)),
                        "creditAmount": float(data.get("creditAmount", remaining_balance)),
                        "discountRate": float(data.get("discountRate", 0.0)),
                        "discountAmount": float(data.get("discountAmount", 0.0)),
                        "globalDiscount": float(data.get("globalDiscount", 0.0)),
                        "incomeType": data.get("incomeType", "01 - Ingresos por operaciones"),
                        "customFields": data.get("customFields", []),
                        "exchangeRate": float(data.get("exchangeRate", 1.0)),
                        "bank": data.get("bank", ""),
                        "referenceNumber": data.get("referenceNumber", ""),
                        "paymentDate": serialize_field(data.get("paymentDate")),
                        "totalPaid": total_paid,
                        "remainingBalance": remaining_balance,
                        "paymentAgreement": agreement,
                        "installments": installments,
                        "branchId": data.get("branchId", "default-sucursal-principal"),
                        "createdAt": serialize_field(data.get("createdAt")),
                        "warehouseId": data.get("warehouseId", ""),
                        "stockReduced": bool(data.get("stockReduced", False)),
                        "isConsolidado": bool(data.get("isConsolidado", False)),
                        "consolidatedInvoiceIds": data.get("consolidatedInvoiceIds", []),
                        "invoiceNumberConsolidado": data.get("invoiceNumberConsolidado", ""),
                        "encfConsolidado": data.get("encfConsolidado", ""),
                         "items": items,
                         "inventoryReturns": inventory_returns,
                         "pendingPaymentProof": data.get("pendingPaymentProof"),
                        "isProfessional": data.get("isProfessional", False),
                        "professionalData": data.get("professionalData", {}),
                        "registeredBy": data.get("registeredBy", ""),
                        "signatureInfo": data.get("signatureInfo"),
                        "includeInRui": bool(data.get("includeInRui", True)),
                        "ruiId": data.get("ruiId", ""),
                        "ruiNcf": data.get("ruiNcf", ""),
                        "excludeFromRuiReason": data.get("excludeFromRuiReason", ""),
                        "informationReference": data.get("informationReference"),
                        "ncfModified": data.get("ncfModified"),
                        "ncfModificado": data.get("ncfModificado"),
                        "modificationCode": data.get("modificationCode"),
                        "reasonForModification": data.get("reasonForModification"),
                        "modificationReason": data.get("modificationReason"),
                        "razonModificacion": data.get("razonModificacion"),
                        "ncfModifiedDate": serialize_field(data.get("ncfModifiedDate"))
                    }
            except Exception as e:
                print(f"⚠️ Error al obtener factura por ID desde Firestore: {e}")
    @classmethod
    def search_invoices_by_number(cls, owner_uid, search_term, sandbox=True, limit=15, company_id=None):
        """Busca facturas específicas por prefijo de número de factura o cliente sin requerir índices complejos."""
        results = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_invoices" if sandbox else "invoices"
                coll_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name)
                
                search_term = search_term.strip()
                if search_term:
                    docs = coll_ref.order_by("invoiceNumber").start_at({"invoiceNumber": search_term}).end_at({"invoiceNumber": search_term + "\uf8ff"}).limit(limit).get()
                    for doc in docs:
                        data = doc.to_dict()
                        if not data.get("isQuotation"):
                            results.append({
                                "id": doc.id,
                                "invoiceNumber": data.get("invoiceNumber", ""),
                                "clientName": data.get("clientName", ""),
                                "total": float(data.get("total", 0.0))
                            })
                            
                    if len(results) < limit:
                        docs2 = coll_ref.order_by("clientName").start_at({"clientName": search_term}).end_at({"clientName": search_term + "\uf8ff"}).limit(limit - len(results)).get()
                        for doc in docs2:
                            data = doc.to_dict()
                            if not data.get("isQuotation") and doc.id not in [r["id"] for r in results]:
                                results.append({
                                    "id": doc.id,
                                    "invoiceNumber": data.get("invoiceNumber", ""),
                                    "clientName": data.get("clientName", ""),
                                    "total": float(data.get("total", 0.0))
                                })
            except Exception as e:
                print(f"⚠️ Error al buscar facturas por número en Firestore: {e}")
        return results

    @classmethod
    def update_invoice_status_simple(cls, owner_uid, invoice_id, new_status, sandbox=True, company_id=None):
        """Actualiza únicamente el estado de una factura (usado en Kanban de Cotizaciones)."""
        try:
            from app.services.state_machine import StateMachineValidator
            validator = StateMachineValidator.for_invoices()
            current = cls.get_invoice(owner_uid, invoice_id, sandbox=sandbox, company_id=company_id)
            if current:
                current_status = current.get("status", "Borrador")
                if current_status != new_status:
                    validator.validate_transition(current_status, new_status, "factura")
        except ImportError:
            pass
        if firebase_initialized:
            try:
                coll_name = "sandbox_invoices" if sandbox else "invoices"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(invoice_id).update({"status": new_status, "updatedAt": firestore.SERVER_TIMESTAMP})
                _invalidate_invoices(owner_uid, company_id=company_id)
                _invalidate_crm_contacts(owner_uid)
            except Exception as e:
                print(f"⚠️ Fallo al actualizar estado de la factura/cotización: {e}")

    @classmethod
    def delete_invoice(cls, owner_uid, invoice_id, sandbox=True, soft_delete=True, company_id=None):
        """Elimina una factura de forma lógica o física."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_invoices" if sandbox else "invoices"
                doc_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(invoice_id)
                if soft_delete:
                    doc_ref.update({
                        "isDeleted": True,
                        "deletedAt": datetime.now(timezone.utc).isoformat(),
                        "status": "Eliminada"
                    })
                else:
                    doc_ref.delete()
                _invalidate_invoices(owner_uid, company_id=company_id)
                _invalidate_crm_contacts(owner_uid)
            except Exception as e:
                print(f"⚠️ Fallo al eliminar factura en Firestore: {e}")

    @classmethod
    def save_invoice(cls, owner_uid, invoice_id, inv_dict, sandbox=True, company_id=None):
        """Guarda o actualiza una factura y sus partidas en Firestore."""
        if not company_id:
            raise ValueError("company_id es obligatorio para guardar una factura")
        inv_dict["id"] = invoice_id
        inv_dict["ownerUID"] = owner_uid
        inv_dict["documentType"] = _resolve_document_type(inv_dict)

        if inv_dict.get("status") not in ("Borrador", "Anulada"):
            try:
                from app.services.fiscal_period_service import FiscalPeriodService
                inv_date = inv_dict.get("date", "")
                if inv_date:
                    FiscalPeriodService.validate_period_open(owner_uid, inv_date)
            except ImportError:
                pass
        
        if "createdAt" not in inv_dict or not inv_dict["createdAt"]:
            inv_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
            
        items = inv_dict.get("items", [])
        
        fs_items = []
        for item in items:
            _price = float(item.get("price", item.get("unitPrice", 0.0)))
            _quantity = float(item.get("quantity", 0.0))
            _subtotal_raw = float(item.get("subtotal_raw", 0.0))
            if _subtotal_raw == 0.0:
                _subtotal_raw = round(_price * _quantity, 2)
            _discount_amount = float(item.get("discount_amount", 0.0))
            if _discount_amount == 0.0:
                _discount_rate = float(item.get("discountRate", 0.0))
                if _discount_rate > 0.0:
                    _discount_amount = round(_subtotal_raw * _discount_rate, 2)
            _reingreso = bool(item.get("reingresoStock", False))
            _orig_cost = float(item.get("originalCost") or item.get("unitCost") or item.get("costPrice") or 0.0)
            _qty_ret = float(item.get("quantityReturned", _quantity if _reingreso else 0.0))
            _catalog_id = item.get("catalogId") or item.get("catalog_id") or item.get("itemId") or item.get("item_id") or item.get("id") or ""
            _item_id = item.get("id")
            if not _item_id or _item_id.startswith("item_") or _item_id.startswith("api_item_"):
                _item_id = _catalog_id or _item_id or str(uuid.uuid4())
            fs_items.append({
                "id": _item_id,
                "catalogId": _catalog_id,
                "itemId": _catalog_id,
                "code": item.get("code", ""),
                "type": item.get("type", "Bien"),
                "name": item["name"],
                "unit": item.get("unit", "Unidad"),
                "price": _price,
                "quantity": _quantity,
                "itbisRate": float(item.get("itbisRate") if item.get("itbisRate") is not None and str(item.get("itbisRate")).strip() != "" else 0.18),
                "discountRate": float(item.get("discountRate", 0.0)),
                "subtotal_raw": _subtotal_raw,
                "discount_amount": _discount_amount,
                "subtotal": float(item["subtotal"]),
                "itbisAmount": float(item.get("itbisAmount", item.get("itbis_amount", 0.0))),
                "total": float(item["total"]),
                "codigoImpuesto": item.get("codigoImpuesto", ""),
                "tasaImpuestoAdicional": float(item.get("tasaImpuestoAdicional", 0.0)),
                "gradosAlcohol": float(item.get("gradosAlcohol", 0.0)),
                "cantidadReferencia": float(item.get("cantidadReferencia", 0.0)),
                "subcantidad": float(item.get("subcantidad", 1.0)),
                "precioReferencia": float(item.get("precioReferencia", 0.0)),
                "isc_especifico_amount": float(item.get("isc_especifico_amount", item.get("iscEspecificoAmount", 0.0))),
                "isc_advalorem_amount": float(item.get("isc_advalorem_amount", item.get("iscAdValoremAmount", 0.0))),
                "otros_impuestos_amount": float(item.get("otros_impuestos_amount", item.get("otrosImpuestosAmount", 0.0))),
                "catalogId": item.get("catalogId") or item.get("itemId") or item.get("id", ""),
                "itemId": item.get("itemId") or item.get("catalogId") or item.get("id", ""),
                "returnReason": item.get("returnReason", ""),
                "returnCondition": item.get("returnCondition", "disponible"),
                "returnNotes": item.get("returnNotes", ""),
                "reingresoStock": _reingreso,
                "originalInvoiceId": item.get("originalInvoiceId", ""),
                "originalLineId": item.get("originalLineId", ""),
                "warehouseId": item.get("warehouseId", ""),
                "quantityReturned": _qty_ret,
                "originalCost": _orig_cost,
                "unitCost": _orig_cost,
                "costPrice": float(item.get("costPrice", _orig_cost) or _orig_cost)
            })
        
        inv_dict["date"] = serialize_field(inv_dict.get("date", ""))
        inv_dict["dueDate"] = serialize_field(inv_dict.get("dueDate", inv_dict.get("date", "")))
        inv_dict["nextOccurrenceDate"] = serialize_field(inv_dict.get("nextOccurrenceDate"))
        inv_dict["createdAt"] = serialize_field(inv_dict.get("createdAt"))

        if not inv_dict.get("dgiiStatus"):
            if inv_dict.get("emisionMode") == "FALLBACK":
                inv_dict["dgiiStatus"] = "CONTINGENCY"
            elif inv_dict.get("isSyncedWithDGII"):
                inv_dict["dgiiStatus"] = "ACCEPTED"
            elif inv_dict.get("status") == "Pendiente DGII":
                inv_dict["dgiiStatus"] = "PENDING"

        # Descontar o reingresar inventario automáticamente
        status = inv_dict.get("status", "Borrador")
        is_quotation = inv_dict.get("isQuotation", False)
        is_preliminary = is_quotation or inv_dict.get("documentType") in ("quotation", "proforma")
        ecf_type = inv_dict.get("ecfType", "")
        from app.services.credit_note_inventory_service import CreditNoteInventoryService
        is_e34 = CreditNoteInventoryService.is_credit_note_e34(inv_dict)
        is_note = "Nota de Crédito" in ecf_type or "Nota de Débito" in ecf_type or is_e34 or "E33" in ecf_type or ecf_type in ('33', '34')
        is_synced = bool(inv_dict.get("isSyncedWithDGII", False))
        existing_stock_reduced = False
        existing_stock_reentered = False
        if firebase_initialized:
            try:
                coll_name = "sandbox_invoices" if sandbox else "invoices"
                coll = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name)
                if coll is None:
                    raise RuntimeError("company_id requerido para verificar stock de factura")
                existing_doc = coll.document(invoice_id).get()
                if existing_doc.exists:
                    doc_data = existing_doc.to_dict()
                    if doc_data.get("stockReduced"):
                        existing_stock_reduced = True
                        inv_dict["stockReduced"] = True
                    if doc_data.get("stockReentered"):
                        existing_stock_reentered = True
                        inv_dict["stockReentered"] = True
            except Exception as e:
                print(f"⚠️ Error al verificar stock reducido en factura {invoice_id}: {e}")

        # Caso 1: Factura de Venta regular -> Descontar stock (SALIDA / VENTA)
        valid_sale_statuses = ["Emitida", "Cobrada", "Pagada", "Vencida", "Parcialmente Cobrada", "Revisión de Pago"]
        if not is_preliminary and not is_note and (is_synced or status in valid_sale_statuses) and status not in ("Borrador", "Anulada", "Rechazada", "Rechazado DGII") and not inv_dict.get("stockReduced") and not existing_stock_reduced:
            wh_id = inv_dict.get("warehouseId")
            if not wh_id:
                wh_id = cls.get_default_warehouse(
                    owner_uid,
                    company_id=company_id,
                    sandbox=sandbox,
                    branch_id=inv_dict.get("branchId")
                )
                inv_dict["warehouseId"] = wh_id
            
            items_catalog = cls.get_items(owner_uid, sandbox=sandbox, company_id=company_id) or []
            catalog_by_id = {cit["id"]: cit for cit in items_catalog if cit.get("id")}
            catalog_by_code = {str(cit["code"]).strip().lower(): cit for cit in items_catalog if cit.get("code")}
            catalog_by_name = {str(cit["name"]).strip().lower(): cit for cit in items_catalog if cit.get("name")}

            for it in fs_items:
                # Resolver artículo de catálogo por ID, catalogId, código o nombre
                matched_item = None
                cand_id = it.get("catalogId") or it.get("itemId") or it.get("id")
                if cand_id and cand_id in catalog_by_id:
                    matched_item = catalog_by_id[cand_id]
                elif it.get("code") and str(it.get("code")).strip().lower() in catalog_by_code:
                    matched_item = catalog_by_code[str(it.get("code")).strip().lower()]
                elif it.get("name") and str(it.get("name")).strip().lower() in catalog_by_name:
                    matched_item = catalog_by_name[str(it.get("name")).strip().lower()]

                item_type = matched_item.get("type", it.get("type", "Bien")) if matched_item else it.get("type", "Bien")
                if matched_item and item_type not in ("Servicio", "service"):
                    real_item_id = matched_item["id"]
                    real_item_name = matched_item.get("name", it.get("name", "Artículo"))
                    from app.services.inventory_transaction_service import InventoryTransactionService
                    idempotency_key = InventoryTransactionService.build_idempotency_key(
                        company_id=company_id,
                        reference_type="INVOICE",
                        reference_id=f"{invoice_id}_{real_item_id}",
                        operation=InventoryTransactionService.TYPE_SALIDA
                    )
                    tx_dict = {
                        "itemId": real_item_id,
                        "itemName": real_item_name,
                        "type": InventoryTransactionService.TYPE_SALIDA,
                        "quantity": float(it["quantity"]),
                        "reason": InventoryTransactionService.REASON_VENTA,
                        "referenceType": "INVOICE",
                        "referenceId": inv_dict.get("invoiceNumber") or invoice_id,
                        "idempotencyKey": idempotency_key,
                        "originWarehouseId": wh_id,
                        "destinationWarehouseId": "",
                        "notes": f"Venta en Factura {inv_dict.get('invoiceNumber')}",
                        "performedBy": f"Sistema {get_product_name()}"
                    }
                    res_tx = InventoryTransactionService.execute_transaction(
                        owner_uid=owner_uid,
                        company_id=company_id,
                        tx_dict=tx_dict,
                        sandbox=sandbox
                    )
                    if res_tx:
                        try:
                            from app.services.inventory_accounting_service import InventoryAccountingService
                            InventoryAccountingService.post_inventory_transaction(
                                company_id=company_id,
                                tx=res_tx,
                                sandbox=sandbox,
                                owner_uid=owner_uid
                            )
                        except Exception as acc_e:
                            print(f"⚠️ Error al contabilizar COGS para factura {invoice_id}: {acc_e}")
            
            inv_dict["stockReduced"] = True

        # Caso 2: Nota de Crédito E34 -> Reingreso físico de mercancía devuelta (ENTRADA / DEVOLUCION_CLIENTE)
        # Las devoluciones físicas de E34 se registran explícitamente desde el
        # detalle de la nota, nunca como efecto secundario de guardar el documento.

        # Caso 3: Anulación de Factura o Nota de Crédito
        elif status == "Anulada":
            if is_e34 and inv_dict.get("stockReentered") and not inv_dict.get("stockReverted"):
                try:
                    CreditNoteInventoryService.revert_credit_note_stock_reentry(
                        owner_uid=owner_uid,
                        company_id=company_id,
                        credit_note_dict=inv_dict,
                        sandbox=sandbox
                    )
                except Exception as e:
                    print(f"⚠️ Error al revertir reingreso de inventario para Nota de Crédito {invoice_id}: {e}")
            elif not is_note and inv_dict.get("stockReduced") and not inv_dict.get("stockReverted"):
                wh_id = inv_dict.get("warehouseId")
                if not wh_id:
                    wh_id = cls.get_default_warehouse(
                        owner_uid,
                        company_id=company_id,
                        sandbox=sandbox,
                        branch_id=inv_dict.get("branchId")
                    )
                    inv_dict["warehouseId"] = wh_id
                    
                for it in fs_items:
                    if it.get("type", "Bien") == "Bien" and it.get("id"):
                        items_catalog = cls.get_items(owner_uid, sandbox=sandbox, company_id=company_id)
                        catalog_ids = {cit["id"] for cit in items_catalog}
                        if it["id"] in catalog_ids:
                            from app.services.inventory_transaction_service import InventoryTransactionService
                            idempotency_key = InventoryTransactionService.build_idempotency_key(
                                company_id=company_id,
                                reference_type="INVOICE_CANCEL",
                                reference_id=f"{invoice_id}_{it['id']}",
                                operation=InventoryTransactionService.TYPE_ENTRADA
                            )
                            tx_dict = {
                                "itemId": it["id"],
                                "itemName": it["name"],
                                "type": InventoryTransactionService.TYPE_ENTRADA,
                                "quantity": float(it["quantity"]),
                                "reason": InventoryTransactionService.REASON_DEVOLUCION_CLIENTE,
                                "referenceType": "INVOICE_CANCEL",
                                "referenceId": inv_dict.get("invoiceNumber") or invoice_id,
                                "idempotencyKey": idempotency_key,
                                "originWarehouseId": "",
                                "destinationWarehouseId": wh_id,
                                "notes": f"Reversión de Venta (Anulación de Factura {inv_dict.get('invoiceNumber')})",
                                "performedBy": f"Sistema {get_product_name()} (Automático)"
                            }
                            res_void_tx = InventoryTransactionService.execute_transaction(
                                owner_uid=owner_uid,
                                company_id=company_id,
                                tx_dict=tx_dict,
                                sandbox=sandbox
                            )
                            if res_void_tx:
                                try:
                                    from app.services.inventory_accounting_service import InventoryAccountingService
                                    InventoryAccountingService.post_inventory_transaction(
                                        company_id=company_id,
                                        tx=res_void_tx,
                                        sandbox=sandbox,
                                        owner_uid=owner_uid
                                    )
                                except Exception as acc_e:
                                    print(f"⚠️ Error al contabilizar reversión de COGS para factura {invoice_id}: {acc_e}")
                            
                inv_dict["stockReverted"] = True


            # Anular siempre la transacción de caja asociada si existe en el turno actual (independiente del stock de productos)
            if firebase_initialized:
                try:
                    coll_txs = "sandbox_cash_transactions" if sandbox else "cash_transactions"
                    txs_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_txs)\
                        .where(filter=firestore.FieldFilter("referenceId", "==", invoice_id)).get()
                    for doc in txs_ref:
                        t_data = doc.to_dict()
                        notes = t_data.get("notes", "")
                        if not notes.startswith("[ANULADA]"):
                            notes = f"[ANULADA] {notes}"
                        doc.reference.update({
                            "status": "VOIDED",
                            "notes": notes
                        })
                except Exception as e:
                    print(f"⚠️ Error al marcar como anulada la transacción de caja asociada: {e}")

        if not is_preliminary and status in ["Emitida", "Cobrada", "Pagada", "Vencida"]:
            client_id = inv_dict.get("clientId")
            if client_id:
                try:
                    client = cls.get_client(owner_uid, client_id, sandbox=sandbox, company_id=company_id)
                    if client:
                        current_stage = client.get("pipelineStage", "Prospecto")
                        if current_stage.lower() in ["prospecto", "en negociación", "en negociacion"]:
                            cls.update_client_pipeline(owner_uid, client_id, "Cliente Activo", sandbox=sandbox, company_id=company_id)
                        try:
                            from app.services.crm_service import CRMService
                            opp_id = inv_dict.get("opportunityId")
                            quote_id = inv_dict.get("quotationId") or inv_dict.get("convertedFromQuotationId")
                            resolved_cid = company_id or _resolve_company_id(owner_uid)
                            if (opp_id or quote_id) and resolved_cid:
                                total_amount = float(inv_dict.get("total") or inv_dict.get("netPayable") or 0.0)
                                CRMService.link_invoice_to_opportunity(
                                    owner_uid=owner_uid,
                                    invoice_id=invoice_id,
                                    invoice_number=inv_dict.get("invoiceNumber", ""),
                                    opportunity_id=opp_id,
                                    quotation_id=quote_id,
                                    sandbox=sandbox,
                                    company_id=resolved_cid,
                                    total_amount=total_amount,
                                )
                        except Exception as crm_err:
                            print(f"⚠️ Error al vincular factura con oportunidad CRM: {crm_err}")
                except Exception as e:
                    print(f"⚠️ Error al actualizar automáticamente el pipelineStage del cliente {client_id}: {e}")

        if is_preliminary:
            try:
                from app.services.crm_service import CRMService
                opp_id = inv_dict.get("opportunityId")
                resolved_cid = company_id or _resolve_company_id(owner_uid)
                if resolved_cid:
                    quote_total = float(inv_dict.get("total") or inv_dict.get("netPayable") or 0.0)
                    CRMService.link_quotation_to_opportunity(
                        owner_uid=owner_uid,
                        quotation_id=invoice_id,
                        quotation_number=inv_dict.get("invoiceNumber", ""),
                        opportunity_id=opp_id,
                        amount=quote_total,
                        sandbox=sandbox,
                        company_id=resolved_cid,
                    )
            except Exception as quote_crm_err:
                print(f"⚠️ Error al sincronizar cotización con oportunidad CRM: {quote_crm_err}")

        if firebase_initialized:
            try:
                coll_name = "sandbox_invoices" if sandbox else "invoices"
                coll = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name)
                if coll is None:
                    raise ValueError("No se pudo resolver la empresa activa")
                coll.document(invoice_id).set(inv_dict)
                _invalidate_invoices(owner_uid, company_id=company_id)
                _invalidate_crm_contacts(owner_uid)
            except Exception as e:
                print(f"⚠️ Fallo al respaldar factura en Firestore: {e}")
        from app.services.cache_service import CacheService
        CacheService.invalidate_dashboard(owner_uid)
        return inv_dict

    @classmethod
    def get_invoice_payments(cls, owner_uid, invoice_id, sandbox=True, company_id=None):
        """Retorna el listado de abonos registrados para una factura."""
        payments = []
        if firebase_initialized:
            try:
                coll_inv = "sandbox_invoices" if sandbox else "invoices"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_inv).document(invoice_id).collection("payments").get()
                for doc in docs:
                    data = doc.to_dict()
                    payments.append({
                        "id": doc.id,
                        "amount": float(data.get("amount", 0.0)),
                        "paymentMethod": data.get("paymentMethod", ""),
                        "bank": data.get("bank", ""),
                        "referenceNumber": data.get("referenceNumber", ""),
                        "paymentDate": serialize_field(data.get("paymentDate")),
                        "registeredBy": data.get("registeredBy", ""),
                        "bankAccountId": data.get("bankAccountId", "")
                    })
                # Ordenar por fecha de pago ascendente
                payments.sort(key=lambda x: x["paymentDate"] or "")
            except Exception as e:
                print(f"⚠️ Error al obtener abonos de factura: {e}")
        return payments

    @classmethod
    def register_invoice_payment(cls, owner_uid, invoice_id, payment_dict, sandbox=True, company_id=None):
        """Registra un abono para una factura o proforma y actualiza sus balances."""
        if not firebase_initialized:
            return None
        try:
            coll_inv = "sandbox_invoices" if sandbox else "invoices"
            
            # Obtener factura actual
            inv_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_inv).document(invoice_id)
            inv_doc = inv_ref.get()
            if not inv_doc.exists:
                raise ValueError("Factura no encontrada.")
            
            inv_data = inv_doc.to_dict()
            if inv_data.get("dgiiStatus") in ["REJECTED", "RECHAZADO"]:
                raise ValueError("No se puede registrar pagos a una factura cuyo comprobante fiscal fue rechazado por la DGII.")
            if inv_data.get("status") == "Anulada":
                raise ValueError("No se puede registrar pagos a un documento anulado.")

            document_type = inv_data.get("documentType") or (
                "quotation" if inv_data.get("isQuotation") else "invoice"
            )
            if document_type == "quotation":
                raise ValueError("Los pagos solo están disponibles para proformas y facturas.")

            net_payable = float(inv_data.get("netPayable", 0.0))
            
            # Si totalPaid o remainingBalance no existen en Firestore para esta factura antigua, inicializarlos con fallbacks
            current_status = inv_data.get("status")
            current_total_paid = float(inv_data.get("totalPaid", net_payable if current_status == "Cobrada" else 0.0))
            
            amount = float(payment_dict["amount"])
            if amount <= 0:
                raise ValueError("El monto del pago debe ser mayor que cero.")
            new_total_paid = current_total_paid + amount
            if new_total_paid > net_payable + 0.01:
                raise ValueError("El pago excede el saldo pendiente del documento.")
            new_remaining_balance = max(0.0, net_payable - new_total_paid)
            if not payment_dict.get("bankAccountId") and company_id:
                fallback_account = cls.ensure_default_bank_account(owner_uid, company_id, sandbox=sandbox)
                if fallback_account:
                    payment_dict["bankAccountId"] = fallback_account.get("id", "")
                    payment_dict.setdefault("bank", fallback_account.get("name", ""))
            
            # Cargar cuotas existentes o generar cuota única retrocompatible
            installments = inv_data.get("installments")
            if not installments:
                installments = [{
                    "id": "cuota-unica-default",
                    "installmentNumber": 1,
                    "amount": net_payable,
                    "dueDate": serialize_field(inv_data.get("dueDate")),
                    "status": "Saldada" if current_status == "Cobrada" else "Pendiente",
                    "paidAmount": current_total_paid,
                    "remainingBalance": float(inv_data.get("remainingBalance", 0.0 if current_status == "Cobrada" else net_payable))
                }]
            
            # Distribución en cascada del abono de forma ordenada
            amount_left_to_allocate = amount
            updated_installments = []
            
            for inst in installments:
                inst_id = inst.get("id") or str(uuid.uuid4())
                inst_num = int(inst.get("installmentNumber", 1))
                inst_amount = float(inst.get("amount", 0.0))
                inst_due = serialize_field(inst.get("dueDate"))
                inst_status = inst.get("status", "Pendiente")
                inst_paid = float(inst.get("paidAmount", 0.0))
                inst_rem = float(inst.get("remainingBalance", inst_amount - inst_paid))
                
                if amount_left_to_allocate > 0 and inst_status == "Pendiente":
                    allocable = min(amount_left_to_allocate, inst_rem)
                    amount_left_to_allocate = max(0.0, amount_left_to_allocate - allocable)
                    inst_paid += allocable
                    inst_rem = max(0.0, inst_rem - allocable)
                    
                    if inst_rem <= 0.01:
                        inst_status = "Saldada"
                        inst_rem = 0.0
                
                updated_installments.append({
                    "id": inst_id,
                    "installmentNumber": inst_num,
                    "amount": inst_amount,
                    "dueDate": inst_due,
                    "status": inst_status,
                    "paidAmount": inst_paid,
                    "remainingBalance": inst_rem
                })
            
            # Registrar el abono en la subcolección
            payment_id = payment_dict.get("id") or str(uuid.uuid4())
            payment_dict["id"] = payment_id
            payment_dict["ownerUID"] = owner_uid
            if "paymentDate" not in payment_dict or not payment_dict["paymentDate"]:
                payment_dict["paymentDate"] = datetime.now(timezone.utc).isoformat()
            payment_dict["paymentDate"] = serialize_field(payment_dict["paymentDate"])
            
            inv_ref.collection("payments").document(payment_id).set(payment_dict)
            if payment_dict.get("bankAccountId"):
                cls.save_bank_movement(owner_uid, payment_dict["bankAccountId"], amount, "income", "invoice_payment", payment_id, f"Cobro {inv_data.get('invoiceNumber', '')}", sandbox=sandbox, company_id=company_id, registered_by=payment_dict.get("registeredBy", ""))

            if document_type == "proforma":
                try:
                    from app.services.accounting_service import AccountingService
                    AccountingService.auto_generate_proforma_payment_entry(
                        company_id or DatabaseService._resolve_company_id(owner_uid),
                        {**inv_data, "id": invoice_id},
                        payment_dict,
                        sandbox=sandbox,
                    )
                except Exception as acc_err:
                    print(f"⚠️ Error al generar asiento de cobro de proforma: {acc_err}")
            
            # Determinar nuevo estado de factura
            if document_type == "proforma":
                if new_remaining_balance <= 0.01:
                    payment_status = "Pagada"
                    new_remaining_balance = 0.0
                else:
                    payment_status = "Pago parcial" if new_total_paid > 0.01 else "Pendiente de pago"
                # La aprobación comercial es independiente del cobro.
                new_status = current_status if current_status == "Aprobada" else "Aprobada"
            elif current_status in ("Borrador", "Pagado pero no emitido"):
                new_status = "Pagado pero no emitido"
            elif current_status == "Emitida" and new_remaining_balance <= 0.01:
                new_status = "Cobrada"
            else:
                if new_remaining_balance <= 0.01:  # tolerancia de centavos
                    new_status = "Cobrada"
                    new_remaining_balance = 0.0
                else:
                    new_status = "Parcialmente Cobrada"

                fiscal_pending = (
                    inv_data.get("dgiiStatus") in ["PENDING", "CONTINGENCY"]
                    or (inv_data.get("emisionMode") == "FALLBACK" and not inv_data.get("isSyncedWithDGII", False))
                )
                if fiscal_pending:
                    new_status = "Pendiente DGII"

                
            # Actualizar ficha principal
            inv_ref.update({
                "totalPaid": new_total_paid,
                "remainingBalance": new_remaining_balance,
                "status": new_status,
                "paymentStatus": payment_status if document_type == "proforma" else inv_data.get("paymentStatus"),
                "paymentMethod": payment_dict["paymentMethod"], # Mostrar el último método usado
                "bank": payment_dict.get("bank", ""),
                "referenceNumber": payment_dict["referenceNumber"],
                "paymentDate": payment_dict["paymentDate"],
                "installments": updated_installments
            })

            # Aplicar inventario si procede y no se ha aplicado
            try:
                ecf_type = inv_data.get("ecfType", "")
                is_note = "Nota de Crédito" in ecf_type or "Nota de Débito" in ecf_type
                if document_type != "proforma" and not inv_data.get("isQuotation", False) and not is_note and inv_data.get("isSyncedWithDGII", False):
                    if not inv_data.get("stockReduced") and new_status in ["Cobrada", "Parcialmente Cobrada", "Emitida", "Vencida"]:
                        wh_id = inv_data.get("warehouseId")
                        if not wh_id:
                            wh_id = cls.get_default_warehouse(
                                owner_uid,
                                company_id=company_id,
                                sandbox=sandbox,
                                branch_id=inv_data.get("branchId")
                            )
                            inv_ref.update({"warehouseId": wh_id})

                        for it in inv_data.get("items", []):
                            if it.get("type", "Bien") == "Bien" and it.get("id"):
                                items_catalog = cls.get_items(owner_uid, sandbox=sandbox, company_id=company_id)
                                catalog_ids = {cit["id"] for cit in items_catalog}
                                if it["id"] in catalog_ids:
                                    from app.services.inventory_transaction_service import InventoryTransactionService
                                    idempotency_key = InventoryTransactionService.build_idempotency_key(
                                        company_id=company_id,
                                        reference_type="INVOICE",
                                        reference_id=f"{invoice_id}_{it['id']}",
                                        operation=InventoryTransactionService.TYPE_SALIDA
                                    )
                                    tx_dict = {
                                        "itemId": it["id"],
                                        "itemName": it.get("name", ""),
                                        "type": InventoryTransactionService.TYPE_SALIDA,
                                        "quantity": float(it.get("quantity", 0)),
                                        "reason": InventoryTransactionService.REASON_VENTA,
                                        "referenceType": "INVOICE",
                                        "referenceId": inv_data.get("invoiceNumber") or invoice_id,
                                        "idempotencyKey": idempotency_key,
                                        "originWarehouseId": wh_id,
                                        "destinationWarehouseId": "",
                                        "notes": f"Venta en Factura {inv_data.get('invoiceNumber')}",
                                        "performedBy": f"Sistema {get_product_name()}"
                                    }
                                    InventoryTransactionService.execute_transaction(
                                        owner_uid=owner_uid,
                                        company_id=company_id,
                                        tx_dict=tx_dict,
                                        sandbox=sandbox
                                    )
                        inv_ref.update({"stockReduced": True})
            except Exception as inv_err:
                print(f"⚠️ Error al aplicar inventario en pago: {inv_err}")
            
            # Actualizar saldo de la cuenta bancaria si se especificó bankAccountId
            bank_account_id = payment_dict.get("bankAccountId")
            if bank_account_id:
                try:
                    bank_acc = cls.get_bank_account(owner_uid, bank_account_id, sandbox=sandbox, company_id=company_id)
                    if bank_acc:
                        new_balance = bank_acc["currentBalance"] + amount
                        cls.save_bank_account(owner_uid, bank_account_id, {
                            **bank_acc,
                            "currentBalance": new_balance
                        }, sandbox=sandbox, company_id=company_id)
                except Exception as bank_err:
                    print(f"⚠️ Error al actualizar saldo de cuenta bancaria: {bank_err}")

            # Generar asiento contable automático al registrar un pago
            try:
                ecf_type = inv_data.get("ecfType", "")
                is_note = "Nota de Crédito" in ecf_type or "Nota de Débito" in ecf_type
                if document_type != "proforma" and not inv_data.get("isQuotation", False) and not is_note and new_status in ("Cobrada", "Pagado pero no emitido"):
                    from app.services.accounting_service import AccountingService
                    entry_company_id = company_id or DatabaseService._resolve_company_id(owner_uid)
                    entry = AccountingService.auto_generate_invoice_entry(entry_company_id, inv_data, sandbox=sandbox)
                    if entry:
                        print(f"✅ Asiento contable {entry.get('number', '')} generado para factura {inv_data.get('invoiceNumber', '')}")
            except Exception as acc_err:
                print(f"⚠️ Error al generar asiento contable en pago: {acc_err}")

            _invalidate_invoices(owner_uid, company_id=company_id)
            _invalidate_crm_contacts(owner_uid)
            return payment_dict
        except Exception as e:
            print(f"❌ Error al registrar abono en Firestore: {e}")
            raise e

    # =========================================================================
    # GESTIÓN DE ANTICIPOS DE CLIENTES (CLIENT ADVANCES)
    # =========================================================================

    @classmethod
    def save_client_advance(cls, owner_uid, advance_id, advance_dict, sandbox=True, company_id=None):
        if not firebase_initialized:
            return None
        try:
            coll_name = "sandbox_client_advances" if sandbox else "client_advances"
            advance_dict["id"] = advance_id
            advance_dict["ownerUID"] = owner_uid
            advance_dict["amount"] = float(advance_dict.get("amount", 0.0))
            advance_dict["appliedAmount"] = float(advance_dict.get("appliedAmount", 0.0))
            if "createdAt" not in advance_dict or not advance_dict.get("createdAt"):
                advance_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
            advance_dict["createdAt"] = serialize_field(advance_dict["createdAt"])
            advance_dict["updatedAt"] = serialize_field(datetime.now(timezone.utc).isoformat())
            advance_dict["projectId"] = advance_dict.get("projectId")
            _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(advance_id).set(advance_dict)
            _invalidate_client_advances(owner_uid)
            return advance_dict
        except Exception as e:
            print(f"❌ Error al guardar anticipo de cliente en Firestore: {e}")
            raise e

    @classmethod
    def get_client_advances(cls, owner_uid, sandbox=True, client_id=None, status=None, project_id=None, quotation_id=None, company_id=None):
        advances = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_client_advances" if sandbox else "client_advances"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    if data.get("isDeleted"):
                        continue
                    data["id"] = doc.id
                    data["amount"] = float(data.get("amount", 0.0))
                    data["appliedAmount"] = float(data.get("appliedAmount", 0.0))
                    advances.append(data)
            except Exception as e:
                print(f"Error al obtener anticipos de clientes: {e}")
        if client_id:
            advances = [a for a in advances if a.get("clientId") == client_id]
        if status:
            advances = [a for a in advances if a.get("status") == status]
        if project_id == '__no_project__':
            advances = [a for a in advances if not a.get("projectId")]
        elif project_id:
            advances = [a for a in advances if a.get("projectId") == project_id]
        if quotation_id:
            advances = [a for a in advances if a.get("quotationId") == quotation_id]
        advances.sort(key=lambda x: x.get("createdAt", ""), reverse=True)
        return advances

    @classmethod
    def get_client_advance(cls, owner_uid, advance_id, sandbox=True, company_id=None):
        if not firebase_initialized:
            return None
        try:
            coll_name = "sandbox_client_advances" if sandbox else "client_advances"
            doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(advance_id).get()
            if doc.exists:
                data = doc.to_dict()
                data["id"] = doc.id
                data["amount"] = float(data.get("amount", 0.0))
                data["appliedAmount"] = float(data.get("appliedAmount", 0.0))
                return data
        except Exception as e:
            print(f"Error al obtener anticipo de cliente: {e}")
        return None

    @classmethod
    def delete_client_advance(cls, owner_uid, advance_id, sandbox=True, company_id=None):
        if not firebase_initialized:
            return None
        try:
            coll_name = "sandbox_client_advances" if sandbox else "client_advances"
            advance = cls.get_client_advance(owner_uid, advance_id, sandbox=sandbox, company_id=company_id)
            if not advance:
                return None
            advance["isDeleted"] = True
            advance["status"] = "Anulado"
            advance["updatedAt"] = serialize_field(datetime.now(timezone.utc).isoformat())
            if advance.get("bankAccountId"):
                try:
                    bank_acc = cls.get_bank_account(owner_uid, advance["bankAccountId"], sandbox=sandbox, company_id=company_id)
                    if bank_acc:
                        new_balance = bank_acc["currentBalance"] - advance["amount"]
                        cls.save_bank_account(owner_uid, advance["bankAccountId"], {
                            **bank_acc,
                            "currentBalance": max(0.0, new_balance)
                        }, sandbox=sandbox, company_id=company_id)
                except Exception as bank_err:
                    print(f"⚠️ Error al revertir saldo de cuenta bancaria: {bank_err}")
            _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(advance_id).set(advance)
            _invalidate_client_advances(owner_uid)
            return advance
        except Exception as e:
            print(f"❌ Error al eliminar anticipo de cliente: {e}")
            raise e

    @classmethod
    def get_client_advance_balance(cls, owner_uid, client_id, sandbox=True, project_id=None, company_id=None):
        advances = cls.get_client_advances(owner_uid, sandbox=sandbox, client_id=client_id, status="Activo", project_id=project_id, company_id=company_id)
        return sum(a.get("amount", 0.0) for a in advances)

    @classmethod
    def apply_client_advances_to_invoice(cls, owner_uid, invoice_id, advance_ids, sandbox=True, company_id=None):
        invoice = cls.get_invoice(owner_uid, invoice_id, sandbox=sandbox, company_id=company_id)
        if not invoice:
            raise ValueError("Factura no encontrada.")
        applied_total = 0.0
        applied_list = []
        for aid in advance_ids:
            advance = cls.get_client_advance(owner_uid, aid, sandbox=sandbox, company_id=company_id)
            if not advance or advance.get("status") != "Activo":
                continue
            amt = advance["amount"]
            advance["status"] = "Aplicado"
            advance["appliedToInvoiceId"] = invoice_id
            advance["appliedToInvoiceNumber"] = invoice.get("invoiceNumber", "")
            advance["appliedAmount"] = amt
            advance["appliedAt"] = datetime.now(timezone.utc).isoformat()
            advance["updatedAt"] = serialize_field(datetime.now(timezone.utc).isoformat())
            cls.save_client_advance(owner_uid, aid, advance, sandbox=sandbox, company_id=company_id)
            applied_total += amt
            applied_list.append({"advanceId": aid, "amount": amt, "clientId": advance.get("clientId", ""), "clientName": advance.get("clientName", "")})
        net_payable = float(invoice.get("netPayable", float(invoice.get("total", 0))))
        existing_applied = invoice.get("appliedAdvances", [])
        net_payable = max(0.0, net_payable - applied_total)
        inv_ref = _company_coll(owner_uid=owner_uid, company_id=company_id, coll_name="sandbox_invoices" if sandbox else "invoices").document(invoice_id)
        inv_ref.update({
            "appliedAdvances": existing_applied + applied_list,
            "netPayable": net_payable,
            "totalPaid": applied_total,
            "remainingBalance": net_payable
        })
        return {"appliedAdvances": applied_list, "totalApplied": applied_total, "netPayable": net_payable}

    # =========================================================================
    # GESTIÓN DE GASTOS Y EGRESOS (EXPENSES)
    # =========================================================================

    @classmethod
    def get_expense(cls, owner_uid, expense_id, sandbox=True, company_id=None):
        """Retorna un gasto específico por ID."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_expenses" if sandbox else "expenses"
                doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(expense_id).get()
                if doc.exists:
                    data = doc.to_dict()
                    data["id"] = doc.id
                    # Montos
                    data["amount"] = float(data.get("amount", 0.0))
                    data["itbisAmount"] = float(data.get("itbisAmount", 0.0))
                    data["amountOriginal"] = float(data.get("amountOriginal", data.get("amount", 0.0)))
                    data["itbisAmountOriginal"] = float(data.get("itbisAmountOriginal", data.get("itbisAmount", 0.0)))
                    data["exchangeRate"] = float(data.get("exchangeRate", 1.0))
                    data["cxpRemainingBalance"] = float(data.get("cxpRemainingBalance", 0.0))
                    # Fechas
                    data["date"] = serialize_field(data.get("date"))
                    data["nextOccurrenceDate"] = serialize_field(data.get("nextOccurrenceDate"))
                    data["recurrenceEndDate"] = serialize_field(data.get("recurrenceEndDate"))
                    data["createdAt"] = serialize_field(data.get("createdAt"))
                    data["dueDate"] = serialize_field(data.get("dueDate", ""))
                    # Campos fiscales / proveedor
                    data["currency"] = data.get("currency", "DOP")
                    data["supplierType"] = data.get("supplierType", "formal")
                    data["providerName"] = data.get("providerName", "")
                    data["rncEmisor"] = data.get("rncEmisor", "")
                    data["ncf"] = data.get("ncf", data.get("ecfNumber", ""))
                    data["ecfType"] = data.get("ecfType", "")
                    data["cne"] = data.get("cne", "")
                    data["tipoGastoDGII"] = data.get("tipoGastoDGII", "02")
                    # Adjuntos
                    data["attachments"] = data.get("attachments", [])
                    data["firebaseAttachmentURLs"] = data.get("firebaseAttachmentURLs", [])
                    # Aprobación / flujo
                    data["approvalStatus"] = data.get("approvalStatus", "Aprobado")
                    data["assignedApproverName"] = data.get("assignedApproverName", "")
                    data["assignedApproverEmail"] = data.get("assignedApproverEmail", "")
                    data["requestedBy"] = data.get("requestedBy", "")
                    data["approvedBy"] = data.get("approvedBy", "")
                    data["encf"] = data.get("encf", data.get("ecfNumber", ""))
                    data["emisionMode"] = data.get("emisionMode", "")
                    data["trackId"] = data.get("trackId", "")
                    data["xmlContent"] = data.get("xmlContent", "")
                    data["supplierId"] = data.get("supplierId", "")
                    dgii_status = data.get("dgiiStatus")
                    if not dgii_status:
                        if data.get("emisionMode") == "FALLBACK":
                            dgii_status = "CONTINGENCY"
                        elif data.get("isSyncedWithDGII"):
                            dgii_status = "ACCEPTED"
                        elif data.get("emisionMode") == "API":
                            dgii_status = "PENDING"
                        else:
                            dgii_status = ""
                    data["dgiiStatus"] = dgii_status
                    return data
            except Exception as e:
                print(f"⚠️ Error al obtener gasto {expense_id} desde Firestore: {e}")
        return None

    @classmethod
    def get_expenses(cls, owner_uid, sandbox=True, branch_id=None, project_id=None, company_id=None):
        """Retorna la lista de gastos desde Firestore (con caché), filtrados por sucursal y/o proyecto."""
        import copy
        from app.services.cache_service import CacheService
        request_key = CacheService.make_key(
            "db:request:expenses", owner_uid, sandbox, company_id, branch_id, project_id
        )
        expenses = CacheService.request_get(request_key)
        if expenses is None:
            expenses = copy.deepcopy(_cached_expenses(owner_uid, sandbox, company_id=company_id))
            CacheService.request_set(request_key, expenses)
        else:
            expenses = copy.deepcopy(expenses)
        if branch_id:
            expenses = [e for e in expenses if e.get("branchId") == branch_id]
        if project_id == '__no_project__':
            expenses = [e for e in expenses if not e.get("projectId")]
        elif project_id:
            expenses = [e for e in expenses if e.get("projectId") == project_id]
        return expenses

    @classmethod
    def save_expense(cls, owner_uid, expense_id, exp_dict, sandbox=True, company_id=None):
        """Guarda o actualiza un gasto en Firestore."""
        exp_dict["id"] = expense_id
        exp_dict["ownerUID"] = owner_uid
        exp_dict["branchId"] = exp_dict.get("branchId", "default-sucursal-principal")
        exp_dict["projectId"] = exp_dict.get("projectId")

        if exp_dict.get("status") not in ("Borrador", "Anulada", None) and exp_dict.get("approvalStatus") != "Borrador":
            try:
                from app.services.fiscal_period_service import FiscalPeriodService
                exp_date = exp_dict.get("date", "")
                if exp_date:
                    FiscalPeriodService.validate_period_open(owner_uid, exp_date, company_id=company_id)
            except ImportError:
                pass

        if "createdAt" not in exp_dict or not exp_dict["createdAt"]:
            exp_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        
        exp_dict["amount"] = float(exp_dict["amount"])
        is_zero_allowed = (
            exp_dict.get("ecfType") in ("34", "E34")
            or bool(exp_dict.get("ncfModificado"))
            or exp_dict.get("source") == "received_ecf"
        )
        if exp_dict["amount"] < 0 or (exp_dict["amount"] == 0 and not is_zero_allowed):
            raise ValueError("El monto del gasto debe ser mayor a cero.")

        exp_dict["itbisAmount"] = float(exp_dict.get("itbisAmount", exp_dict["amount"] * 0.18 / 1.18))
        exp_dict["isMinorExpense"] = bool(exp_dict.get("isMinorExpense", False))
        exp_dict["isSyncedWithDGII"] = bool(exp_dict.get("isSyncedWithDGII", False))
        exp_dict["isRecurring"] = bool(exp_dict.get("isRecurring", False))
        exp_dict["isITBISDeductible"] = bool(exp_dict.get("isITBISDeductible", True))
        exp_dict["isDeductible"] = bool(exp_dict.get("isDeductible", True))

        # Retenciones
        exp_dict["retainedISR"] = float(exp_dict.get("retainedISR", 0.0))
        exp_dict["retainedITBIS"] = float(exp_dict.get("retainedITBIS", 0.0))
        exp_dict["isrWithheld"] = float(exp_dict.get("isrWithheld", 0.0))
        exp_dict["itbisWithheld"] = float(exp_dict.get("itbisWithheld", 0.0))
        
        # Auto-calcular retención ISR según proveedor (Norma 07-2019)
        if exp_dict["retainedISR"] == 0.0 and exp_dict["isrWithheld"] == 0.0:
            try:
                supplier = None
                supplier_id = exp_dict.get("supplierId", "")
                rnc = exp_dict.get("rncEmisor", "")
                if supplier_id:
                    from app.services.supplier_service import SupplierService
                    supplier = SupplierService.get_supplier(owner_uid, supplier_id, sandbox=sandbox, company_id=company_id)
                if not supplier and rnc:
                    from app.services.supplier_service import SupplierService
                    supplier = SupplierService.get_supplier_by_rnc(owner_uid, rnc, sandbox=sandbox, company_id=company_id)
                if supplier:
                    from app.services.tax_engine import TaxEngine
                    engine = TaxEngine(owner_uid=owner_uid, sandbox=sandbox, country="DO")
                    isr_rate = engine.get_withholding_isr_rate_for_supplier(supplier)
                    if isr_rate > 0:
                        total = exp_dict["amount"]
                        exp_dict["retainedISR"] = isr_rate
                        exp_dict["isrWithheld"] = round(total * isr_rate, 2)
            except Exception as e:
                print(f"⚠️ Error al calcular retención ISR automática: {e}")

        # Nuevos campos e-CF y CxP:
        exp_dict["ecfType"] = exp_dict.get("ecfType", "")
        exp_dict["ecfNumber"] = exp_dict.get("ecfNumber", "")
        exp_dict["cne"] = exp_dict.get("cne", "")
        exp_dict["tipoGastoDGII"] = exp_dict.get("tipoGastoDGII", "02")
        exp_dict["paymentType"] = exp_dict.get("paymentType", "Contado")
        exp_dict["cxpStatus"] = exp_dict.get("cxpStatus", "Pagado")
        exp_dict["cxpRemainingBalance"] = float(exp_dict.get("cxpRemainingBalance", 0.0 if exp_dict["paymentType"] == "Contado" else exp_dict["amount"]))
        exp_dict["approvalStatus"] = exp_dict.get("approvalStatus", "Aprobado")
        exp_dict["requestedBy"] = exp_dict.get("requestedBy", "")
        exp_dict["approvedBy"] = exp_dict.get("approvedBy", "")
        exp_dict["dueDate"] = serialize_field(exp_dict.get("dueDate", ""))
        exp_dict["encf"] = exp_dict.get("encf", "")
        exp_dict["emisionMode"] = exp_dict.get("emisionMode", "")
        exp_dict["trackId"] = exp_dict.get("trackId", "")
        exp_dict["xmlContent"] = exp_dict.get("xmlContent", "")
        exp_dict["supplierId"] = exp_dict.get("supplierId", "")
        # Campos DGII 606
        exp_dict["ncfModificado"] = exp_dict.get("ncfModificado", "")
        exp_dict["montoServicios"] = float(exp_dict.get("montoServicios", 0.0))
        exp_dict["montoBienes"] = float(exp_dict.get("montoBienes", exp_dict["amount"]))
        exp_dict["itbisLlevadoCosto"] = float(exp_dict.get("itbisLlevadoCosto", 0.0))
        exp_dict["itbisProporcionalidad"] = float(exp_dict.get("itbisProporcionalidad", 0.0))
        exp_dict["tipoRetencionISR"] = exp_dict.get("tipoRetencionISR", "")
        exp_dict["iscMonto"] = float(exp_dict.get("iscMonto", 0.0))
        exp_dict["otrosImpuestos"] = float(exp_dict.get("otrosImpuestos", 0.0))
        exp_dict["propinaLegal"] = float(exp_dict.get("propinaLegal", 0.0))
        exp_dict["formaPago"] = exp_dict.get("formaPago", "02")
        if not exp_dict.get("dgiiStatus"):
            if exp_dict.get("emisionMode") == "FALLBACK":
                exp_dict["dgiiStatus"] = "CONTINGENCY"
            elif exp_dict.get("isSyncedWithDGII"):
                exp_dict["dgiiStatus"] = "ACCEPTED"
            elif exp_dict.get("emisionMode") == "API":
                exp_dict["dgiiStatus"] = "PENDING"
            else:
                exp_dict["dgiiStatus"] = ""
        
        exp_dict["date"] = serialize_field(exp_dict["date"])
        exp_dict["nextOccurrenceDate"] = serialize_field(exp_dict.get("nextOccurrenceDate"))
        exp_dict["recurrenceEndDate"] = serialize_field(exp_dict.get("recurrenceEndDate"))
        exp_dict["createdAt"] = serialize_field(exp_dict["createdAt"])

        try:
            if not exp_dict.get("approvalRequestId") and exp_dict.get("approvalStatus") in ("", "Aprobado", None):
                from app.services.approval_service import ApprovalService
                exp_dict = ApprovalService.prepare_document_approval(
                    owner_uid=owner_uid,
                    doc_type="expense",
                    doc_id=expense_id,
                    document=exp_dict,
                    amount_field="amount",
                    number_field="ncf",
                    sandbox=sandbox,
                )
        except Exception as approval_err:
            print(f"⚠️ Error al evaluar aprobación de gasto {expense_id}: {approval_err}")

        if firebase_initialized:
            try:
                coll_name = "sandbox_expenses" if sandbox else "expenses"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(expense_id).set(exp_dict)
                if exp_dict.get("paymentType") == "Contado" and exp_dict.get("bankAccountId") and exp_dict.get("approvalStatus") not in ("Pendiente", "Rechazado"):
                    cls.save_bank_movement(owner_uid, exp_dict["bankAccountId"], -float(exp_dict["amount"]), "expense", "cash_expense", expense_id, f"Gasto {exp_dict.get('concept', '')}", sandbox=sandbox, company_id=company_id, registered_by=exp_dict.get("createdBy", ""))
                _invalidate_expenses(owner_uid, company_id=company_id)
            except Exception as e:
                print(f"⚠️ Fallo al respaldar gasto en Firestore: {e}")

        from app.services.cache_service import CacheService
        CacheService.invalidate_dashboard(owner_uid)
        return exp_dict

    @classmethod
    def save_cxp_payment(cls, owner_uid, expense_id, payment_amount, registered_by="Usuario", bank_account_id=None, sandbox=True, company_id=None, requested_by_uid=""):
        """Registra un abono/pago a una cuenta por pagar (gasto a crédito), pendiente de aprobación."""
        if not firebase_initialized:
            return False, "Firebase no inicializado."
        try:
            coll_name = "sandbox_expenses" if sandbox else "expenses"
            doc_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(expense_id)
            doc = doc_ref.get()
            if not doc.exists:
                return False, "Gasto/Factura no encontrado."

            data = doc.to_dict()
            amount = float(data.get("amount", 0.0))
            current_rem = float(data.get("cxpRemainingBalance", amount))
            payment_amount = float(payment_amount or 0)
            if payment_amount <= 0:
                return False, "El monto del pago debe ser mayor a cero."
            pending_sum = 0.0
            for pdoc in doc_ref.collection("cxp_payments").get():
                pd = pdoc.to_dict() or {}
                if str(pd.get("approvalStatus") or "").lower() == "pending":
                    pending_sum += float(pd.get("amount", 0) or 0)
            available = round(current_rem - pending_sum, 2)
            if payment_amount > available:
                return False, f"El monto (RD$ {payment_amount:,.2f}) excede el saldo disponible (RD$ {available:,.2f}) considerando pagos pendientes de aprobación."

            now = datetime.now(timezone.utc)
            payment_date_str = now.strftime("%Y-%m-%d")
            try:
                from app.services.fiscal_period_service import FiscalPeriodService
                FiscalPeriodService.validate_period_open(company_id, payment_date_str, company_id=company_id)
            except ValueError as ve:
                return False, str(ve)

            payment_id = str(uuid.uuid4())
            payment_doc = {
                "id": payment_id,
                "amount": payment_amount,
                "paymentDate": now.isoformat(),
                "registeredBy": registered_by,
                "ownerUID": owner_uid,
                "bankAccountId": bank_account_id or "",
                "approvalStatus": "pending",
                "requestedBy": requested_by_uid or "",
                "requestedByName": registered_by,
                "requestedAt": now.isoformat(),
            }
            doc_ref.collection("cxp_payments").document(payment_id).set(payment_doc)

            _invalidate_expenses(owner_uid, company_id=company_id)
            return True, f"Pago de RD$ {payment_amount:,.2f} registrado y pendiente de aprobación."
        except Exception as e:
            print(f"⚠️ Error en save_cxp_payment: {e}")
            return False, str(e)

    @classmethod
    def _approve_cxp_payment_tx(cls, transaction, owner_uid, expense_id, payment_id,
                                approved_by, approved_by_uid, notes, sandbox, company_id):
        coll_name = "sandbox_expenses" if sandbox else "expenses"
        doc_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(expense_id)
        doc = doc_ref.get(transaction=transaction)
        if not doc.exists:
            raise ValueError("Gasto no encontrado.")
        data = doc.to_dict() or {}
        pay_ref = doc_ref.collection("cxp_payments").document(payment_id)
        pay_doc = pay_ref.get(transaction=transaction)
        if not pay_doc.exists:
            raise ValueError("Pago no encontrado.")
        pay_data = pay_doc.to_dict() or {}
        status = str(pay_data.get("approvalStatus") or "").lower()
        if status == "approved":
            return "already_approved"
        if status != "pending":
            raise ValueError("Solo se puede aprobar un pago pendiente de aprobación.")

        payment_amount = round(float(pay_data.get("amount", 0) or 0), 2)
        total = float(data.get("amount", 0.0))
        current_rem = float(data.get("cxpRemainingBalance", total))
        if payment_amount > current_rem:
            raise ValueError(f"El monto (RD$ {payment_amount:,.2f}) excede el saldo pendiente (RD$ {current_rem:,.2f}).")

        new_rem = max(0.0, current_rem - payment_amount)
        new_status = "Pagado" if new_rem <= 0.01 else "Abonado"

        # Aplicar retención proporcional al pago (gastos usan isrWithheld/itbisWithheld)
        ret_isr_applied = 0.0
        ret_itbis_applied = 0.0
        if total > 0:
            ret_isr_calc = float(data.get("retentionIsrAmount") or data.get("isrWithheld") or 0)
            ret_itbis_calc = float(data.get("retentionItbisAmount") or data.get("itbisWithheld") or 0)
            factor = payment_amount / total
            ret_isr_applied = round(ret_isr_calc * factor, 2)
            ret_itbis_applied = round(ret_itbis_calc * factor, 2)

        expense_update = {
            "cxpRemainingBalance": new_rem,
            "cxpStatus": new_status,
        }
        if ret_isr_applied or ret_itbis_applied:
            expense_update["retentionIsrApplied"] = round(
                float(data.get("retentionIsrApplied", 0) or 0) + ret_isr_applied, 2
            )
            expense_update["retentionItbisApplied"] = round(
                float(data.get("retentionItbisApplied", 0) or 0) + ret_itbis_applied, 2
            )
            expense_update["retentionStatus"] = "applied" if new_rem <= 0.01 else "partial"

        transaction.update(doc_ref, expense_update)
        transaction.update(pay_ref, {
            "approvalStatus": "approved",
            "approvedBy": approved_by,
            "approvedByUid": approved_by_uid or "",
            "approvedAt": datetime.now(timezone.utc).isoformat(),
            "approvalNotes": notes or "",
            "retentionIsrApplied": ret_isr_applied,
            "retentionItbisApplied": ret_itbis_applied,
        })
        return "approved"

    @classmethod
    def approve_cxp_payment(cls, owner_uid, expense_id, payment_id, approved_by="Usuario", approved_by_uid="", notes="", sandbox=True, company_id=None):
        """Aprueba un pago de gasto de forma atómica (estado + saldo) y lo contabiliza."""
        if not firebase_initialized:
            return False, "Firebase no inicializado."
        try:
            coll_name = "sandbox_expenses" if sandbox else "expenses"
            doc_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(expense_id)
            pay_ref = doc_ref.collection("cxp_payments").document(payment_id)
            pay_snap = pay_ref.get()
            if not pay_snap.exists:
                return False, "Pago no encontrado."
            payment_date_str = str((pay_snap.to_dict() or {}).get("paymentDate", "") or "")[:10] or datetime.now(timezone.utc).strftime("%Y-%m-%d")
            try:
                from app.services.fiscal_period_service import FiscalPeriodService
                FiscalPeriodService.validate_period_open(company_id, payment_date_str, company_id=company_id)
            except ValueError as ve:
                return False, str(ve)

            result = run_firestore_transaction(
                cls._approve_cxp_payment_tx, owner_uid, expense_id, payment_id,
                approved_by, approved_by_uid, notes, sandbox, company_id,
            )
            if result == "already_approved":
                return True, "El pago ya estaba aprobado."

            data = doc_ref.get().to_dict() or {}
            pay_data = pay_ref.get().to_dict() or {}
            payment_amount = round(float(pay_data.get("amount", 0) or 0), 2)

            bank_account_id = pay_data.get("bankAccountId", "")
            if bank_account_id:
                try:
                    bank_acc = DatabaseService.get_bank_account(owner_uid, bank_account_id, sandbox=sandbox, company_id=company_id)
                    if bank_acc:
                        new_balance = bank_acc["currentBalance"] - payment_amount
                        DatabaseService.save_bank_account(owner_uid, bank_account_id, {**bank_acc, "currentBalance": new_balance}, sandbox=sandbox, company_id=company_id)
                        DatabaseService.save_bank_movement(owner_uid, bank_account_id, -payment_amount, "expense", "cxp_payment", payment_id, f"Pago CxP {data.get('concept', '')}", sandbox=sandbox, company_id=company_id, registered_by=approved_by)
                except Exception as bank_err:
                    print(f"⚠️ Error al actualizar saldo bancario al aprobar pago de gasto: {bank_err}")

            accounting_entry_id = ""
            accounting_error = ""
            try:
                from app.services.accounting_service import AccountingService, AccountingPostingError
                provider_name = data.get("providerName") or data.get("supplierName") or ""
                entry = AccountingService.auto_generate_cxp_payment_entry(
                    company_id=company_id,
                    payment_id=payment_id,
                    amount=payment_amount,
                    payment_date=payment_date_str,
                    bank_account_id=bank_account_id,
                    payment_method=data.get("paymentMethod", ""),
                    concept=f"Pago gasto {data.get('documentNumber') or data.get('ncf') or ''} - {provider_name}",
                    supplier_id=data.get("supplierId", ""),
                    supplier_name=provider_name,
                    cost_center_id=data.get("costCenterId"),
                    sandbox=sandbox,
                )
                if entry:
                    accounting_entry_id = entry.get("id", "")
            except AccountingPostingError as acc_err:
                accounting_error = str(acc_err)
            except Exception as acc_err:
                accounting_error = str(acc_err)

            pay_ref.update({
                "accountingStatus": "posted" if accounting_entry_id else ("error" if accounting_error else "pending"),
                "accountingEntryId": accounting_entry_id or "",
                "accountingError": accounting_error or "",
            })
            _invalidate_expenses(owner_uid, company_id=company_id)
            msg = f"Pago de RD$ {payment_amount:,.2f} aprobado."
            if accounting_error:
                msg += " ⚠️ El pago no se pudo contabilizar; revise el módulo de contabilidad."
            return True, msg
        except Exception as e:
            print(f"⚠️ Error en approve_cxp_payment: {e}")
            return False, str(e)

    @classmethod
    def reject_cxp_payment(cls, owner_uid, expense_id, payment_id, rejected_by="Usuario", rejected_by_uid="", notes="", sandbox=True, company_id=None):
        """Rechaza un pago de gasto pendiente de aprobación (sin aplicar saldo ni contabilización)."""
        if not firebase_initialized:
            return False, "Firebase no inicializado."
        try:
            coll_name = "sandbox_expenses" if sandbox else "expenses"
            doc_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(expense_id)
            doc = doc_ref.get()
            if not doc.exists:
                return False, "Gasto no encontrado."
            pay_ref = doc_ref.collection("cxp_payments").document(payment_id)
            pay_doc = pay_ref.get()
            if not pay_doc.exists:
                return False, "Pago no encontrado."
            pay_data = pay_doc.to_dict() or {}
            status = str(pay_data.get("approvalStatus") or "").lower()
            if status == "rejected":
                return True, "El pago ya estaba rechazado."
            if status != "pending":
                return False, "Solo se puede rechazar un pago pendiente de aprobación."
            pay_ref.update({
                "approvalStatus": "rejected",
                "rejectedBy": rejected_by,
                "rejectedByUid": rejected_by_uid or "",
                "rejectedAt": datetime.now(timezone.utc).isoformat(),
                "rejectionNotes": notes or "",
            })
            _invalidate_expenses(owner_uid, company_id=company_id)
            return True, "Pago rechazado."
        except Exception as e:
            print(f"⚠️ Error en reject_cxp_payment: {e}")
            return False, str(e)
            
    @classmethod
    def get_cxp_payments(cls, owner_uid, expense_id, sandbox=True, company_id=None):
        """Retorna los abonos activos (no anulados) de una cuenta por pagar."""
        payments = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_expenses" if sandbox else "expenses"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(expense_id).collection("cxp_payments").get()
                for doc in docs:
                    data = doc.to_dict()
                    if str(data.get("status") or "").lower() == "voided":
                        continue
                    payments.append({
                        "id": doc.id,
                        "amount": float(data.get("amount", 0.0)),
                        "paymentDate": data.get("paymentDate", ""),
                        "registeredBy": data.get("registeredBy", ""),
                        "bankAccountId": data.get("bankAccountId", ""),
                        "method": data.get("method", ""),
                        "status": data.get("status", ""),
                        "accountingStatus": data.get("accountingStatus", ""),
                        "accountingEntryId": data.get("accountingEntryId", ""),
                        "approvalStatus": data.get("approvalStatus", ""),
                        "requestedBy": data.get("requestedBy", ""),
                        "requestedByName": data.get("requestedByName", ""),
                        "approvedBy": data.get("approvedBy", ""),
                        "approvedAt": data.get("approvedAt", ""),
                    })
                payments.sort(key=lambda x: x["paymentDate"], reverse=True)
            except Exception as e:
                print(f"⚠️ Error al obtener pagos de CxP: {e}")
        return payments

    @classmethod
    def void_cxp_payment(cls, owner_uid, expense_id, payment_id, voided_by="Usuario", reason="",
                         sandbox=True, company_id=None):
        """Anula un pago de gasto, revierte su asiento contable y restaura el saldo.

        - Reversa el asiento contable ANTES de tocar el pago; si falla, no se anula.
        - Marca el pago como ``voided`` (trazabilidad) en lugar de borrarlo.
        - Idempotente: un pago ya anulado devuelve ok sin duplicar la reversión.
        """
        if not firebase_initialized:
            return False, "Firebase no inicializado."
        try:
            coll_name = "sandbox_expenses" if sandbox else "expenses"
            doc_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(expense_id)
            doc = doc_ref.get()
            if not doc.exists:
                return False, "Gasto no encontrado."
            data = doc.to_dict() or {}
            pay_ref = doc_ref.collection("cxp_payments").document(payment_id)
            pay_doc = pay_ref.get()
            if not pay_doc.exists:
                return False, "Pago no encontrado."
            pay_data = pay_doc.to_dict() or {}
            if str(pay_data.get("status") or "").lower() == "voided":
                return True, "El pago ya estaba anulado."

            amount = round(float(pay_data.get("amount", 0) or 0), 2)
            # Pagos legacy (sin approvalStatus) se consideran aplicados.
            applied = str(pay_data.get("approvalStatus") or "approved").lower() == "approved"

            if not applied:
                # Pago pendiente/rechazado: no se aplicó saldo ni contabilización.
                pay_ref.update({
                    "status": "voided",
                    "voidedAt": datetime.now(timezone.utc).isoformat(),
                    "voidedBy": voided_by,
                    "voidReason": reason or "",
                })
                _invalidate_expenses(owner_uid, company_id=company_id)
                return True, f"Pago pendiente de RD$ {amount:,.2f} cancelado."

            # 1. Reversión contable (antes de tocar el pago)
            try:
                from app.services.accounting_service import AccountingService, AccountingPostingError
                AccountingService.void_cxp_payment_entry(
                    company_id, payment_id,
                    user_id=voided_by,
                    reason=reason or "Anulación de pago de gasto",
                    sandbox=sandbox,
                )
            except AccountingPostingError as acc_err:
                return False, f"No se pudo revertir el asiento contable del pago: {acc_err}"
            except Exception as acc_err:
                return False, f"No se pudo revertir el asiento contable del pago: {acc_err}"

            # Restaurar saldo bancario (crédito)
            bank_account_id = pay_data.get("bankAccountId", "")
            if bank_account_id:
                try:
                    bank_acc = DatabaseService.get_bank_account(owner_uid, bank_account_id, sandbox=sandbox, company_id=company_id)
                    if bank_acc:
                        new_balance = bank_acc["currentBalance"] + amount
                        DatabaseService.save_bank_account(owner_uid, bank_account_id, {**bank_acc, "currentBalance": new_balance}, sandbox=sandbox, company_id=company_id)
                except Exception as bank_err:
                    print(f"⚠️ Error al restaurar saldo bancario al anular pago de gasto: {bank_err}")

            # 2. Restaurar saldo y estado CxP
            total = float(data.get("amount", 0.0))
            current_rem = float(data.get("cxpRemainingBalance", total))
            new_rem = round(current_rem + amount, 2)
            if new_rem >= total - 0.01:
                new_status = "Pendiente"
            else:
                new_status = "Abonado"
            due_date = data.get("dueDate", "")
            today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if new_status in ("Pendiente", "Abonado") and due_date and due_date < today_str:
                new_status = "Vencido"

            # 3. Marcar voided (trazabilidad) y restaurar saldo + revertir retención
            ret_isr_applied = float(pay_data.get("retentionIsrApplied", 0) or 0)
            ret_itbis_applied = float(pay_data.get("retentionItbisApplied", 0) or 0)
            expense_update = {
                "cxpRemainingBalance": new_rem,
                "cxpStatus": new_status,
                "updatedAt": datetime.now(timezone.utc).isoformat(),
            }
            if ret_isr_applied or ret_itbis_applied:
                expense_update["retentionIsrApplied"] = round(
                    float(data.get("retentionIsrApplied", 0) or 0) - ret_isr_applied, 2
                )
                expense_update["retentionItbisApplied"] = round(
                    float(data.get("retentionItbisApplied", 0) or 0) - ret_itbis_applied, 2
                )
                expense_update["retentionStatus"] = "calculated" if new_rem >= total - 0.01 else "partial"
            doc_ref.update(expense_update)
            pay_ref.update({
                "status": "voided",
                "voidedAt": datetime.now(timezone.utc).isoformat(),
                "voidedBy": voided_by,
                "voidReason": reason or "",
            })
            _invalidate_expenses(owner_uid, company_id=company_id)
            return True, f"Pago de RD$ {amount:,.2f} anulado y asiento contable revertido. Nuevo saldo: RD$ {new_rem:,.2f}."
        except Exception as e:
            print(f"⚠️ Error al anular pago de gasto {payment_id}: {e}")
            return False, str(e)

    @classmethod
    def delete_expense(cls, owner_uid, expense_id, sandbox=True, company_id=None):
        """Elimina un gasto en Firestore."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_expenses" if sandbox else "expenses"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(expense_id).delete()
                _invalidate_expenses(owner_uid, company_id=company_id)
            except Exception as e:
                print(f"⚠️ Fallo al borrar gasto de Firestore: {e}")

    # =========================================================================
    # GESTIÓN DE ARCHIVOS EN FIREBASE STORAGE
    # =========================================================================


    @classmethod
    def get_storage_usage_mb(cls, owner_uid, company_id=None):
        """Calcula el espacio consumido por la empresa en Firebase Storage en MB.
        Cacheado por 1 hora para reducir costos de list_blobs()."""
        import time
        cached = _storage_usage_cache.get(owner_uid)
        if cached and (time.time() - cached["ts"]) < _storage_cache_ttl:
            return cached["value"]
        _prune_storage_cache()

        if not firebase_initialized or not firebase_storage_bucket:
            return 15.4

        try:
            total_bytes = 0
            blobs = firebase_storage_bucket.list_blobs(prefix=f"users/{owner_uid}/")
            for blob in blobs:
                total_bytes += blob.size or 0
            company_id = _resolve_company_id(owner_uid)
            if company_id:
                company_blobs = firebase_storage_bucket.list_blobs(prefix=f"companies/{company_id}/")
                for blob in company_blobs:
                    total_bytes += blob.size or 0
            result = round(total_bytes / (1024 * 1024), 2)
            _storage_usage_cache[owner_uid] = {"ts": time.time(), "value": result}
            return result
        except Exception as e:
            print(f"⚠️ Error al calcular uso de almacenamiento para {owner_uid}: {e}")
            return 0.0

    @classmethod
    def upload_file_to_storage(cls, file_data, destination_path, mime_type="application/octet-stream", company_id=None):
        """Sube un archivo (PDF, XML, Ticket) a Firebase Storage y retorna su URL pública."""
        # Validar límite de almacenamiento
        owner_uid = None
        parts = destination_path.split('/')
        if len(parts) > 1 and parts[0] == 'users':
            owner_uid = parts[1]
        elif len(parts) > 1 and parts[0] == 'companies' and company_id:
            owner_uid = _resolve_owner_uid(company_id)
            
        if owner_uid:
            try:
                profile = cls.get_company_profile(owner_uid, company_id=company_id)
                if profile:
                    storage_limit = profile.get('storageLimitMB')
                    storage_limit = float(storage_limit or 0) + (float(profile.get('additionalStorageGB', 0) or 0) * 1024)
                    if storage_limit:
                        current_usage = cls.get_storage_usage_mb(owner_uid)
                        new_file_mb = len(file_data) / (1024 * 1024)
                        if (current_usage + new_file_mb) > float(storage_limit):
                            raise ValueError(f"Límite de almacenamiento excedido. Límite: {storage_limit} MB. Consumo actual: {current_usage:.2f} MB.")
            except ValueError as ve:
                print(f"❌ {ve}")
                raise ve
            except Exception as ex:
                print(f"⚠️ Error validando límite de almacenamiento: {ex}")

        # Directorio local de uploads (fuera de static/ por seguridad)
        if not firebase_initialized or not firebase_storage_bucket:
            from flask import current_app
            uploads_dir = current_app.config.get('UPLOAD_FOLDER', os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), 'uploads'))
            os.makedirs(uploads_dir, exist_ok=True)
            filename = os.path.basename(destination_path)
            local_path = os.path.join(uploads_dir, filename)
            with open(local_path, "wb") as f:
                f.write(file_data)
            return f"/uploads/{filename}"

        try:
            blob = firebase_storage_bucket.blob(destination_path)
            blob.upload_from_string(file_data, content_type=mime_type, timeout=30)
            blob.make_public()
            if owner_uid:
                _invalidate_storage_cache(owner_uid)
            return blob.public_url
        except Exception as e:
            print(f"❌ Error al subir archivo a Firebase Storage: {e}")
            # Fallback a guardado local
            from flask import current_app
            uploads_dir = current_app.config.get('UPLOAD_FOLDER', os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), 'uploads'))
            os.makedirs(uploads_dir, exist_ok=True)
            filename = os.path.basename(destination_path)
            local_path = os.path.join(uploads_dir, filename)
            with open(local_path, "wb") as f:
                f.write(file_data)
            return f"/uploads/{filename}"

    # =========================================================================
    # GESTIÓN DE INVENTARIO Y ALMACENES
    # =========================================================================

    @classmethod
    def get_default_warehouse(cls, owner_uid, company_id="", sandbox=True, branch_id=None):
        """Retorna el ID del almacén predeterminado para una empresa y sucursal."""
        whs = cls.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox)
        if not whs:
            return "default-almacen-principal"

        # 1. Si se especifica branch_id, buscar almacén en esa sucursal
        if branch_id:
            branch_whs = [w for w in whs if w.get("branchId") == branch_id]
            for w in branch_whs:
                if w.get("isDefault") or w.get("id") == "default-almacen-principal":
                    return w["id"]
            if branch_whs:
                return branch_whs[0]["id"]

        # 2. Buscar cualquier almacén con isDefault=True
        for w in whs:
            if w.get("isDefault"):
                return w["id"]

        # 3. Buscar almacén con ID canónico 'default-almacen-principal'
        for w in whs:
            if w.get("id") == "default-almacen-principal":
                return w["id"]

        # 4. Buscar almacén cuyo nombre contenga 'principal' o 'central'
        for w in whs:
            name_lower = (w.get("name") or "").lower()
            if "principal" in name_lower or "central" in name_lower:
                return w["id"]

        # 5. Fallback al primer almacén de la lista
        return whs[0]["id"]

    @classmethod
    def get_warehouses(cls, owner_uid, company_id="", sandbox=True):
        """Retorna la lista de almacenes del owner."""
        owner_uid = _resolve_owner_uid(company_id) or owner_uid
        warehouses = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_warehouses" if sandbox else "warehouses"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    is_def = bool(data.get("isDefault", doc.id == "default-almacen-principal"))
                    warehouses.append({
                        "id": doc.id,
                        "name": data.get("name", ""),
                        "description": data.get("description", ""),
                        "address": data.get("address", ""),
                        "branchId": data.get("branchId", "default-sucursal-principal"),
                        "projectId": data.get("projectId"),
                        "isDefault": is_def,
                        "createdAt": serialize_field(data.get("createdAt"))
                    })
                
                # Crear almacén principal predeterminado si está vacío (UX Onboarding)
                if not warehouses:
                    default_id = "default-almacen-principal"
                    default_wh = {
                        "id": default_id,
                        "name": "Almacén Principal",
                        "description": "Depósito central de existencias predeterminado",
                        "address": "Sede Principal",
                        "branchId": "default-sucursal-principal",
                        "isDefault": True,
                        "createdAt": datetime.now(timezone.utc).isoformat()
                    }
                    cls.save_warehouse(owner_uid, default_id, default_wh, sandbox=sandbox, company_id=company_id)
                    warehouses.append(default_wh)
                else:
                    # El almacén predeterminado siempre va primero, luego alfabético
                    warehouses.sort(key=lambda x: (not x.get("isDefault", False), x["name"].lower()))
            except Exception as e:
                print(f"⚠️ Error al obtener almacenes desde Firestore: {e}")
        return warehouses

    @classmethod
    def save_warehouse(cls, owner_uid, warehouse_id, wh_dict, company_id="", sandbox=True, update_defaults=True):
        """Guarda o actualiza un almacén físico en Firestore."""
        owner_uid = _resolve_owner_uid(company_id) or owner_uid
        wh_dict["id"] = warehouse_id
        wh_dict["ownerUID"] = owner_uid
        wh_dict["branchId"] = wh_dict.get("branchId", "default-sucursal-principal")
        wh_dict["projectId"] = wh_dict.get("projectId", None)
        if "isDefault" not in wh_dict:
            wh_dict["isDefault"] = (warehouse_id == "default-almacen-principal")
        else:
            wh_dict["isDefault"] = bool(wh_dict["isDefault"])
        if "createdAt" not in wh_dict or not wh_dict["createdAt"]:
            wh_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        wh_dict["createdAt"] = serialize_field(wh_dict["createdAt"])

        if firebase_initialized:
            try:
                coll_name = "sandbox_warehouses" if sandbox else "warehouses"
                coll_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name)
                
                # Si este almacén se marca como predeterminado, desmarcar los demás
                if wh_dict.get("isDefault") and update_defaults:
                    existing_docs = coll_ref.get()
                    for doc in existing_docs:
                        if doc.id != warehouse_id and doc.to_dict().get("isDefault"):
                            coll_ref.document(doc.id).update({"isDefault": False})
                            
                coll_ref.document(warehouse_id).set(wh_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar almacén en Firestore: {e}")
        return wh_dict

    @classmethod
    def delete_warehouse(cls, owner_uid, warehouse_id, company_id="", sandbox=True):
        """Elimina un almacén en Firestore."""
        owner_uid = _resolve_owner_uid(company_id) or owner_uid
        if firebase_initialized:
            try:
                coll_name = "sandbox_warehouses" if sandbox else "warehouses"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(warehouse_id).delete()
            except Exception as e:
                print(f"⚠️ Fallo al borrar almacén de Firestore: {e}")

    @classmethod
    def get_inventory_stock(cls, owner_uid, company_id="", sandbox=True):
        """Retorna la lista de existencias por almacén en Firestore."""
        owner_uid = _resolve_owner_uid(company_id) or owner_uid
        stocks = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_inventory_stock" if sandbox else "inventory_stock"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    stocks.append({
                        "id": doc.id,
                        "itemId": data.get("itemId", ""),
                        "warehouseId": data.get("warehouseId", ""),
                        "quantity": float(data.get("quantity", 0.0)),
                        "totalValue": float(data.get("totalValue", 0.0) or 0.0),
                        "unitCost": float(data.get("unitCost", 0.0) or 0.0),
                        "lastPurchaseCost": float(data.get("lastPurchaseCost", 0.0) or 0.0),
                        "updatedAt": serialize_field(data.get("updatedAt"))
                    })
            except Exception as e:
                print(f"⚠️ Error al obtener existencias de Firestore: {e}")
        return stocks

    @classmethod
    def get_inventory_transactions(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna el listado histórico de movimientos de inventario."""
        txs = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_inventory_transactions" if sandbox else "inventory_transactions"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    txs.append({
                        "id": doc.id,
                        "itemId": data.get("itemId", ""),
                        "itemName": data.get("itemName", ""),
                        "type": data.get("type", "ENTRADA"),
                        "quantity": float(data.get("quantity", 0.0)),
                        "originWarehouseId": data.get("originWarehouseId", ""),
                        "originWarehouseName": data.get("originWarehouseName", ""),
                        "originBranchId": data.get("originBranchId", ""),
                        "destinationWarehouseId": data.get("destinationWarehouseId", ""),
                        "destinationWarehouseName": data.get("destinationWarehouseName", ""),
                        "destinationBranchId": data.get("destinationBranchId", ""),
                        "reason": data.get("reason", "AJUSTE_MANUAL"),
                        "referenceId": data.get("referenceId", ""),
                        "referenceType": data.get("referenceType", ""),
                        "source": data.get("source", ""),
                        "sourceDocumentId": data.get("sourceDocumentId", ""),
                        "sourceDocumentNumber": data.get("sourceDocumentNumber", ""),
                        "originalInvoiceId": data.get("originalInvoiceId", ""),
                        "unitCost": float(data.get("unitCost", 0.0) or 0.0),
                        "totalValue": float(data.get("totalValue", 0.0) or 0.0),
                        "reversalTxId": data.get("reversalTxId", ""),
                        "reversedBy": data.get("reversedBy", ""),
                        "notes": data.get("notes", ""),
                        "date": serialize_field(data.get("date")),
                        "performedBy": data.get("performedBy", "")
                    })
                txs.sort(key=lambda x: x["date"] or "", reverse=True)
            except Exception as e:
                print(f"⚠️ Error al obtener transacciones de inventario: {e}")
        return txs

    @classmethod
    def register_inventory_transaction(cls, owner_uid, tx_dict, sandbox=True, company_id=None):
        """
        Adaptador hacia InventoryTransactionService para registrar movimientos de inventario
        de forma atómica, inmutable y con soporte de idempotencia.
        """
        from app.services.inventory_transaction_service import InventoryTransactionService
        return InventoryTransactionService.execute_transaction(
            owner_uid=owner_uid,
            company_id=company_id or "",
            tx_dict=tx_dict,
            sandbox=sandbox
        )

    @classmethod
    def get_company_by_api_key(cls, api_key):
        """Busca una compañía por API Key (busca por hash, con migración lazy de keys legacy)."""
        if not firebase_initialized:
            return None
        try:
            hashed_key = sha256_hash(api_key)
            doc = db_firestore.collection("api_keys").document(hashed_key).get()
            if not doc.exists:
                doc = db_firestore.collection("api_keys").document(api_key).get()
                if doc.exists:
                    data = doc.to_dict()
                    db_firestore.collection("api_keys").document(hashed_key).set(data)
                    db_firestore.collection("api_keys").document(api_key).delete()
            if doc.exists:
                data = doc.to_dict()
                owner_uid = data.get("ownerUID")
                if owner_uid:
                    return cls.get_company_profile(owner_uid, company_id=company_id)
        except Exception as e:
            print(f"⚠️ Error al buscar compañía por API Key: {e}")
        return None

    @classmethod
    def generate_api_key(cls, owner_uid, company_id=None):
        """Genera una nueva API Key única y la guarda hasheada en api_keys y en su perfil."""
        if not firebase_initialized:
            return None
        try:
            new_key = f"ef_{uuid.uuid4().hex}"
            hashed_key = sha256_hash(new_key)

            db_firestore.collection("api_keys").document(hashed_key).set({
                "ownerUID": owner_uid,
                "createdAt": datetime.now(timezone.utc).isoformat()
            })

            company_profile = cls.get_company_profile(owner_uid, company_id=company_id)

            old_key = company_profile.get("apiKey")
            if old_key:
                try:
                    hashed_old = sha256_hash(old_key)
                    db_firestore.collection("api_keys").document(hashed_old).delete()
                except Exception:
                    pass

            company_profile["apiKey"] = new_key
            cls.save_company_profile(owner_uid, company_profile, company_id=company_id)
            return new_key
        except Exception as e:
            print(f"⚠️ Error al generar API Key: {e}")
            return None

    # =========================================================================
    # IDEMPOTENCIA API
    # =========================================================================

    @classmethod
    def get_idempotency_record(cls, owner_uid, key, sandbox=True, company_id=None):
        """Obtiene un registro de idempotencia por key."""
        if not firebase_initialized:
            return None
        try:
            coll_name = "sandbox_idempotency_keys" if sandbox else "idempotency_keys"
            doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(key).get()
            if doc.exists:
                return doc.to_dict()
        except Exception as e:
            print(f"⚠️ Error al obtener idempotency key: {e}")
        return None

    @classmethod
    def save_idempotency_record(cls, owner_uid, key, payload, sandbox=True, company_id=None):
        """Guarda un registro de idempotencia por key con expiración a 24h."""
        if not firebase_initialized:
            return False
        try:
            coll_name = "sandbox_idempotency_keys" if sandbox else "idempotency_keys"
            now = datetime.now(timezone.utc)
            _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(key).set({
                "id": key,
                **payload,
                "createdAt": now.isoformat(),
                "expireAt": (now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).isoformat()
            })
            return True
        except Exception as e:
            print(f"⚠️ Error al guardar idempotency key: {e}")
            return False

    @classmethod
    def _idempotency_coll(cls, sandbox, company_id, owner_uid):
        return _company_coll(
            company_id=company_id, owner_uid=owner_uid,
            coll_name="sandbox_idempotency_keys" if sandbox else "idempotency_keys",
        )

    @classmethod
    def reserve_idempotency_key(cls, owner_uid, key, sandbox=True, company_id=None, lease_ttl=IDEMPOTENCY_LEASE_TTL):
        """Reserva atómicamente una clave de idempotencia con lease.

        Retorna dict con `status`:
          - "RESERVED":  esta ejecución es dueña del PENDING.
          - "COMPLETED": ya terminó; devolver la respuesta guardada.
          - "FAILED":    terminó con error; devolver el error guardado.
          - "IN_PROGRESS": otra ejecución la tiene (lease vivo) → no duplicar.
        Un PENDING con lease vencido se recupera (toma de control).
        """
        if not firebase_initialized:
            return {"status": "RESERVED", "record": None}
        coll = cls._idempotency_coll(sandbox, company_id, owner_uid)
        if coll is None:
            return {"status": "RESERVED", "record": None}
        now = datetime.now(timezone.utc)
        ref = coll.document(key)
        payload = {
            "id": key,
            "status": IDEMPOTENCY_PENDING,
            "leaseOwner": str(uuid.uuid4()),
            "leaseExpiresAt": (now + timedelta(seconds=lease_ttl)).isoformat(),
            "createdAt": now.isoformat(),
        }
        try:
            ref.create(payload)
            return {"status": "RESERVED", "record": payload}
        except Exception as e:
            if not cls._is_already_exists(e):
                print(f"⚠️ Error al reservar idempotency key: {e}")
                return {"status": "RESERVED", "record": payload}
            existing = cls.get_idempotency_record(owner_uid, key, sandbox=sandbox, company_id=company_id) or {}
            st = existing.get("status")
            if st == IDEMPOTENCY_COMPLETED:
                return {"status": "COMPLETED", "record": existing}
            if st == IDEMPOTENCY_FAILED:
                return {"status": "FAILED", "record": existing}
            if cls._lease_expired(existing.get("leaseExpiresAt")):
                try:
                    ref.set(payload)
                    return {"status": "RESERVED", "record": payload}
                except Exception as e2:
                    print(f"⚠️ Error al recuperar idempotency key: {e2}")
            return {"status": "IN_PROGRESS", "record": existing}

    @classmethod
    def complete_idempotency_key(cls, owner_uid, key, payload, sandbox=True, company_id=None, lease_owner=None):
        """Marca COMPLETED una clave reservada y guarda la respuesta (aplanada).

        `payload` usa la misma forma que `save_idempotency_record`:
        {"response": <dict>, "statusCode": int, "invoiceId": str}.

        Si se provee `lease_owner`, la confirmación solo procede si el registro
        sigue siendo propiedad de ese lease (evita que un proceso viejo confirme
        una operación ya recuperada por otro tras el vencimiento del lease).
        """
        if not firebase_initialized:
            return False
        coll = cls._idempotency_coll(sandbox, company_id, owner_uid)
        if coll is None:
            return False
        ref = coll.document(key)
        update_fields = {
            "status": IDEMPOTENCY_COMPLETED,
            "response": payload.get("response"),
            "statusCode": payload.get("statusCode", 200),
            "invoiceId": payload.get("invoiceId"),
            "completedAt": datetime.now(timezone.utc).isoformat(),
        }
        try:
            if lease_owner:
                def _run(txn):
                    snap = cls._transaction_snapshot(txn.get(ref))
                    if not snap.exists:
                        return False
                    existing = snap.to_dict()
                    if existing.get("leaseOwner") != lease_owner:
                        return False  # dueño distinto: no confirmar
                    txn.update(ref, update_fields)
                    return True
                return bool(cls._run_in_transaction(_run))
            ref.update(update_fields)
            return True
        except Exception as e:
            print(f"⚠️ Error al completar idempotency key: {e}")
            return False

    @classmethod
    def fail_idempotency_key(cls, owner_uid, key, error, sandbox=True, company_id=None, lease_owner=None):
        if not firebase_initialized:
            return False
        coll = cls._idempotency_coll(sandbox, company_id, owner_uid)
        if coll is None:
            return False
        ref = coll.document(key)
        update_fields = {
            "status": IDEMPOTENCY_FAILED,
            "error": error,
            "failedAt": datetime.now(timezone.utc).isoformat(),
        }
        try:
            if lease_owner:
                def _run(txn):
                    snap = cls._transaction_snapshot(txn.get(ref))
                    if not snap.exists:
                        return False
                    if snap.to_dict().get("leaseOwner") != lease_owner:
                        return False
                    txn.update(ref, update_fields)
                    return True
                return bool(cls._run_in_transaction(_run))
            ref.update(update_fields)
            return True
        except Exception as e:
            print(f"⚠️ Error al fallar idempotency key: {e}")
            return False

    @classmethod
    def cleanup_expired_idempotency_keys(cls):
        """Elimina todos los registros de idempotencia expirados (>24h)."""
        if not firebase_initialized:
            return
        try:
            today_str = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
            collections = ["idempotency_keys", "sandbox_idempotency_keys"]
            deleted_total = 0
            for coll_name in collections:
                owners = db_firestore.collection("users").get()
                for owner_doc in owners:
                    try:
                        docs = owner_doc.reference.collection(coll_name).where(filter=firestore.FieldFilter("expireAt", "<", today_str)).get()
                        batch = db_firestore.batch()
                        count = 0
                        for doc in docs:
                            batch.delete(doc.reference)
                            count += 1
                        if count > 0:
                            batch.commit()
                            deleted_total += count
                    except Exception:
                        pass
            if deleted_total > 0:
                print(f"🧹 cleanup_expired_idempotency_keys: {deleted_total} registro(s) eliminado(s).")
        except Exception as e:
            print(f"⚠️ Error en cleanup_expired_idempotency_keys: {e}")

    @classmethod
    def get_invoice_stats(cls, owner_uid, billing_day=1, company_id=None):
        """Calcula estadísticas de facturas emitidas en producción y sandbox para el ciclo actual."""
        if not firebase_initialized:
            return {
                'prod_total': 0, 'prod_current_cycle': 0,
                'sandbox_total': 0, 'sandbox_current_cycle': 0,
                'current_cycle_start': None, 'current_cycle_end': None
            }
        
        import datetime
        stats = {
            'prod_total': 0,
            'prod_current_cycle': 0,
            'sandbox_total': 0,
            'sandbox_current_cycle': 0,
            'current_cycle_start': None,
            'current_cycle_end': None
        }
        
        now = datetime.datetime.now()
        try:
            billing_day = int(billing_day) if billing_day else 1
            if billing_day < 1 or billing_day > 28:
                billing_day = 1
        except Exception:
            billing_day = 1
            
        if now.day >= billing_day:
            start_date = datetime.datetime(now.year, now.month, billing_day, 0, 0, 0)
            if now.month == 12:
                end_date = datetime.datetime(now.year + 1, 1, billing_day, 23, 59, 59)
            else:
                end_date = datetime.datetime(now.year, now.month + 1, billing_day, 23, 59, 59)
        else:
            if now.month == 1:
                start_date = datetime.datetime(now.year - 1, 12, billing_day, 0, 0, 0)
            else:
                start_date = datetime.datetime(now.year, now.month - 1, billing_day, 0, 0, 0)
            end_date = datetime.datetime(now.year, now.month, billing_day, 23, 59, 59)
            
        stats['current_cycle_start'] = start_date.strftime('%Y-%m-%d')
        stats['current_cycle_end'] = end_date.strftime('%Y-%m-%d')
        
        def parse_date(date_val):
            if not date_val:
                return None
            if hasattr(date_val, 'year'):
                if hasattr(date_val, 'to_datetime'):
                    try:
                        date_val = date_val.to_datetime()
                    except Exception:
                        pass
                if hasattr(date_val, 'replace'):
                    try:
                        return date_val.replace(tzinfo=None)
                    except Exception:
                        pass
                return date_val
            if isinstance(date_val, str):
                try:
                    return datetime.datetime.fromisoformat(date_val.split('Z')[0].split('+')[0]).replace(tzinfo=None)
                except Exception:
                    try:
                        return datetime.datetime.strptime(date_val[:10], '%Y-%m-%d').replace(tzinfo=None)
                    except Exception:
                        pass
            return None

        # Contar facturas de producción (excluyendo cotizaciones y borradores) — usando caché
        try:
            prod_invoices = _cached_invoices(owner_uid, sandbox=False, quotations_only=False, include_all=False, company_id=company_id)
            for inv in prod_invoices:
                stats['prod_total'] += 1
                doc_date = parse_date(inv.get('date') or inv.get('createdAt'))
                if doc_date and start_date <= doc_date <= end_date:
                    stats['prod_current_cycle'] += 1
        except Exception as e:
            print(f"⚠️ Error counting prod invoices for {owner_uid}: {e}")
            
        # Contar facturas de sandbox (excluyendo cotizaciones y borradores) — usando caché
        try:
            sandbox_invoices = _cached_invoices(owner_uid, sandbox=True, quotations_only=False, include_all=False, company_id=company_id)
            for inv in sandbox_invoices:
                stats['sandbox_total'] += 1
                doc_date = parse_date(inv.get('date') or inv.get('createdAt'))
                if doc_date and start_date <= doc_date <= end_date:
                    stats['sandbox_current_cycle'] += 1
        except Exception as e:
            print(f"⚠️ Error counting sandbox invoices for {owner_uid}: {e}")
            
        return stats

    @classmethod
    def get_payments(cls, company_id, owner_uid=None):
        """Return company and legacy subscription payments without hiding partial failures."""
        if not firebase_initialized:
            return []
        payments = []
        seen = set()

        def read_collection(collection_ref, label):
            try:
                for doc in collection_ref.stream():
                    data = doc.to_dict() or {}
                    data.setdefault('id', doc.id)
                    if data.get('type') == 'Manual' or 'allocations' in data:
                        data.setdefault('currency', 'USD')
                    key = data.get('id') or doc.id
                    if key not in seen:
                        seen.add(key)
                        payments.append(data)
            except Exception as e:
                print(f"❌ Error leyendo pagos {label}: {e}")

        if company_id:
            read_collection(
                db_firestore.collection('companies').document(company_id).collection('payments'),
                f'companies/{company_id}/payments',
            )
        legacy_uid = owner_uid or company_id
        if legacy_uid:
            read_collection(
                db_firestore.collection('users').document(legacy_uid).collection('payments'),
                f'users/{legacy_uid}/payments',
            )

        def payment_sort_key(payment):
            value = payment.get('date') or payment.get('paid_at') or payment.get('created_at')
            if hasattr(value, 'timestamp'):
                try:
                    return value.timestamp()
                except (TypeError, ValueError, OSError):
                    pass
            return str(value or '')

        payments.sort(key=payment_sort_key, reverse=True)
        return payments

    @classmethod
    def get_billing_invoices(cls, company_id, statuses=None):
        """Retorna facturas persistentes de suscripción de una empresa."""
        if not firebase_initialized:
            return []
        try:
            docs = db_firestore.collection('companies').document(company_id)\
                .collection('billing_invoices').stream()
            invoices = []
            for doc in docs:
                invoice = doc.to_dict() or {}
                invoice.setdefault('id', doc.id)
                if statuses and invoice.get('status') not in statuses:
                    continue
                invoices.append(invoice)
            invoices.sort(key=lambda invoice: str(invoice.get('due_date') or invoice.get('period_start') or ''))
            return invoices
        except Exception as e:
            print(f"❌ Error en get_billing_invoices({company_id}): {e}")
            return []

    @classmethod
    def get_billing_history(cls, owner_uid, billing_day=1, monthly_payment=0, additional_document_cost=0, document_limit=0, created_at=None,
                             previous_monthly_payment=None, previous_additional_document_cost=None, previous_document_limit=None, plan_change_date=None, company_id=None):
        """
        Genera el historial de ciclos de facturación, consumo y pagos de los últimos 6 meses.
        Si plan_change_date está dentro de un ciclo, prorratea la cuota mensual.
        """
        import datetime
        if not firebase_initialized:
            return []
            
        history = []
        payments_list = cls.get_payments(company_id, owner_uid=owner_uid)
        persisted_invoices = cls.get_billing_invoices(company_id)
        if persisted_invoices:
            payment_allocations = {}
            for payment in payments_list:
                for allocation in payment.get('allocations', []) or []:
                    invoice_id = allocation.get('invoice_id')
                    if invoice_id:
                        payment_allocations[invoice_id] = payment_allocations.get(invoice_id, 0.0) + float(allocation.get('amount', 0) or 0)

            history = []
            for invoice in persisted_invoices:
                start = str(invoice.get('period_start') or '')
                end = str(invoice.get('period_end') or '')
                allocated = payment_allocations.get(invoice.get('id'), 0.0)
                amount_paid = max(float(invoice.get('amount_paid', 0) or 0), allocated)
                total = float(invoice.get('total', 0) or 0)
                balance_due = max(0.0, round(total - amount_paid, 2))
                status = 'paid' if balance_due <= 0.01 and total > 0 else invoice.get('status', 'open')
                history.append({
                    **invoice,
                    'currency': invoice.get('currency', 'USD'),
                    'period_label': invoice.get('description') or f'{start} - {end}',
                    'start_date': start,
                    'end_date': end,
                    'consumed_docs': invoice.get('usage_snapshot', {}).get('documents', 0),
                    'excess_docs': invoice.get('excess_documents', 0),
                    'amount_paid': round(amount_paid, 2),
                    'balance_due': balance_due,
                    'monthly_fee': invoice.get('monthly_fee', invoice.get('total', 0)),
                    'excess_charge': invoice.get('excess_charges', 0),
                    'total_charge': invoice.get('total', 0),
                    'status': 'Saldado' if status == 'paid' else 'Pendiente',
                    'payment_ref': invoice.get('payment_ref', ''),
                    'payment_date': invoice.get('paid_at'),
                })
            return history
        
        # Obtener todas las facturas de producción (excluyendo cotizaciones y borradores)
        invoices = []
        try:
            prod_docs = db_firestore.collection('users').document(owner_uid).collection('invoices')\
                .where(filter=firestore.FieldFilter('isQuotation', '==', False)).stream()
            for doc in prod_docs:
                data = doc.to_dict()
                if data.get('status') in ('Borrador', 'Pagado pero no emitido'):
                    continue
                invoices.append(data)
        except Exception as e:
            print(f"⚠️ Error al obtener facturas para historial: {e}")
            
        def parse_date(date_val):
            if not date_val:
                return None
            if hasattr(date_val, 'year'):
                if hasattr(date_val, 'to_datetime'):
                    try:
                        date_val = date_val.to_datetime()
                    except Exception:
                        pass
                if hasattr(date_val, 'replace'):
                    try:
                        return date_val.replace(tzinfo=None)
                    except Exception:
                        pass
                return date_val
            if isinstance(date_val, str):
                try:
                    return datetime.datetime.fromisoformat(date_val.split('Z')[0].split('+')[0]).replace(tzinfo=None)
                except Exception:
                    try:
                        return datetime.datetime.strptime(date_val[:10], '%Y-%m-%d').replace(tzinfo=None)
                    except Exception:
                        pass
            return None

        # Calcular los últimos 6 ciclos finalizados
        now = datetime.datetime.now()
        try:
            billing_day = int(billing_day) if billing_day else 1
            if billing_day < 1 or billing_day > 28:
                billing_day = 1
        except Exception:
            billing_day = 1

        current_year = now.year
        current_month = now.month
        
        if now.day >= billing_day:
            anchor_date = datetime.datetime(current_year, current_month, billing_day)
        else:
            if current_month == 1:
                anchor_date = datetime.datetime(current_year - 1, 12, billing_day)
            else:
                anchor_date = datetime.datetime(current_year, current_month - 1, billing_day)

        reg_date = parse_date(created_at)

        # Generar los últimos 6 ciclos finalizados
        for i in range(1, 7):
            year = anchor_date.year
            month = anchor_date.month - i
            while month <= 0:
                month += 12
                year -= 1
                
            cycle_start = datetime.datetime(year, month, billing_day, 0, 0, 0)
            
            next_month = month + 1
            next_year = year
            if next_month > 12:
                next_month -= 12
                next_year += 1
            cycle_end = datetime.datetime(next_year, next_month, billing_day, 23, 59, 59)
            
            # Omitir ciclos que finalizaron antes de la fecha de registro del cliente
            if reg_date and cycle_end < reg_date:
                continue
            
            # Contar documentos en este rango
            count = 0
            for inv in invoices:
                d_date = parse_date(inv.get('date') or inv.get('createdAt'))
                if d_date and cycle_start <= d_date <= cycle_end:
                    count += 1
            
            # Calcular cargos
            excess = max(0, count - document_limit) if document_limit > 0 else 0
            excess_charge = excess * additional_document_cost
            
            # Prorrateo si el cambio de plan ocurrió dentro de este ciclo
            is_prorated = False
            proration_detail = None
            fee_for_cycle = monthly_payment
            
            if (plan_change_date is not None and
                previous_monthly_payment is not None and
                cycle_start <= plan_change_date <= cycle_end):
                is_prorated = True
                total_days = (cycle_end - cycle_start).days + 1
                days_before = max(0, (plan_change_date - cycle_start).days)
                days_after = total_days - days_before
                
                old_rate = float(previous_monthly_payment)
                new_rate = float(monthly_payment)
                
                prorated_fee = (old_rate * days_before / total_days) + (new_rate * days_after / total_days)
                fee_for_cycle = round(prorated_fee, 2)
                
                proration_detail = {
                    'old_rate': old_rate,
                    'new_rate': new_rate,
                    'days_before': days_before,
                    'days_after': days_after,
                    'total_days': total_days,
                }
            
            total_charge = fee_for_cycle + excess_charge
            
            # Buscar si hay algún pago en este periodo
            paid = False
            payment_ref = ""
            payment_date = None
            
            payment_grace_end = cycle_end + datetime.timedelta(days=15)
            for p in payments_list:
                p_date = parse_date(p.get('date'))
                if p_date and (cycle_start <= p_date <= payment_grace_end):
                    paid = True
                    payment_ref = p.get('reference', p.get('method', 'Manual'))
                    payment_date = p_date.strftime('%Y-%m-%d')
                    break
                    
            history.append({
                'period_label': f"{cycle_start.strftime('%B %Y')} ({cycle_start.strftime('%d/%m')} - {cycle_end.strftime('%d/%m')})",
                'start_date': cycle_start.strftime('%Y-%m-%d'),
                'end_date': cycle_end.strftime('%Y-%m-%d'),
                'consumed_docs': count,
                'excess_docs': excess,
                'monthly_fee': fee_for_cycle,
                'excess_charge': excess_charge,
                'total_charge': total_charge,
                'is_prorated': is_prorated,
                'proration_detail': proration_detail,
                'status': 'Saldado' if paid else 'Pendiente',
                'payment_ref': payment_ref,
                'payment_date': payment_date
            })
            
        meses_en = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December']
        meses_es = ['Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio', 'Julio', 'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre']
        for h in history:
            for en, es in zip(meses_en, meses_es):
                h['period_label'] = h['period_label'].replace(en, es)
                h['period_label'] = h['period_label'].replace(en.lower(), es.lower())
                
        return history

    # =========================================================================
    # GESTIÓN DE NOTAS (NOTES)
    # =========================================================================

    @classmethod
    def get_notes(cls, owner_uid, user_uid, sandbox=True, company_id=None):
        """Retorna la lista de notas (compartidas + privadas del usuario)."""
        notes = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_notes" if sandbox else "notes"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    visibility = data.get("visibility", "shared")
                    created_by = data.get("createdBy", "")
                    
                    # Filtrar: Mostrar si es compartida, o si es privada y el creador es el usuario actual
                    if visibility == "shared" or (visibility == "private" and created_by == user_uid):
                        notes.append({
                            "id": doc.id,
                            "title": data.get("title", "Nota sin título"),
                            "content": data.get("content", ""),
                            "visibility": visibility,
                            "createdBy": created_by,
                            "status": data.get("status", "pending"),
                            "priority": data.get("priority", "media"),
                            "dueDate": serialize_field(data.get("dueDate")),
                            "assignedTo": data.get("assignedTo", ""),
                            "entityType": data.get("entityType", ""),
                            "entityId": data.get("entityId", ""),
                            "entityLabel": data.get("entityLabel", ""),
                            "completedAt": serialize_field(data.get("completedAt")),
                            "createdAt": serialize_field(data.get("createdAt")),
                            "updatedAt": serialize_field(data.get("updatedAt"))
                        })
                notes.sort(key=lambda x: x.get("createdAt", ""), reverse=True)
            except Exception as e:
                print(f"⚠️ Error al obtener notas desde Firestore: {e}")
        return notes

    @classmethod
    def save_note(cls, owner_uid, note_id, note_dict, sandbox=True, company_id=None):
        """Guarda o actualiza una nota en Firestore."""
        note_dict["id"] = note_id
        note_dict["ownerUID"] = owner_uid
        if "createdAt" not in note_dict or not note_dict["createdAt"]:
            note_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        
        note_dict["updatedAt"] = datetime.now(timezone.utc).isoformat()
        
        note_dict["createdAt"] = serialize_field(note_dict["createdAt"])
        note_dict["updatedAt"] = serialize_field(note_dict["updatedAt"])
        note_dict["visibility"] = note_dict.get("visibility", "shared")
        note_dict["status"] = note_dict.get("status", "pending")
        note_dict["priority"] = note_dict.get("priority", "media")
        note_dict["dueDate"] = serialize_field(note_dict.get("dueDate"))
        note_dict["assignedTo"] = note_dict.get("assignedTo", "")
        note_dict["entityType"] = note_dict.get("entityType", "")
        note_dict["entityId"] = note_dict.get("entityId", "")
        note_dict["entityLabel"] = note_dict.get("entityLabel", "")
        note_dict["completedAt"] = serialize_field(note_dict.get("completedAt"))

        if firebase_initialized:
            try:
                coll_name = "sandbox_notes" if sandbox else "notes"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(note_id).set(note_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar nota en Firestore: {e}")

        return note_dict

    @classmethod
    def update_note_status(cls, owner_uid, note_id, status, sandbox=True, company_id=None):
        """Actualiza solo el estado de una nota. Si es 'done', registra completedAt."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_notes" if sandbox else "notes"
                update_data = {"status": status}
                if status == "done":
                    update_data["completedAt"] = serialize_field(datetime.now(timezone.utc).isoformat())
                else:
                    update_data["completedAt"] = None
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(note_id).update(update_data)
            except Exception as e:
                print(f"⚠️ Fallo al actualizar estado de nota en Firestore: {e}")

    @classmethod
    def update_note(cls, owner_uid, note_id, update_dict, sandbox=True, company_id=None):
        """Actualiza campos específicos de una nota."""
        if firebase_initialized:
            try:
                clean = {}
                allowed = {"title", "content", "priority", "dueDate", "assignedTo",
                           "entityType", "entityId", "entityLabel", "visibility", "status"}
                for k, v in update_dict.items():
                    if k in allowed:
                        if k in ("dueDate",):
                            clean[k] = serialize_field(v)
                        else:
                            clean[k] = v
                clean["updatedAt"] = serialize_field(datetime.now(timezone.utc).isoformat())
                if clean:
                    coll_name = "sandbox_notes" if sandbox else "notes"
                    _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(note_id).update(clean)
            except Exception as e:
                print(f"⚠️ Fallo al actualizar nota en Firestore: {e}")

    @classmethod
    def delete_note(cls, owner_uid, note_id, sandbox=True, company_id=None):
        """Elimina una nota en Firestore."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_notes" if sandbox else "notes"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(note_id).delete()
            except Exception as e:
                print(f"⚠️ Fallo al borrar nota de Firestore: {e}")

    # =========================================================================
    # GESTIÓN DE CAJA Y TURNOS POS
    # =========================================================================

    @classmethod
    def get_cash_registers(cls, owner_uid, sandbox=True, branch_id=None, project_id=None, company_id=None):
        """Retorna la lista de cajas registradoras de la empresa."""
        registers = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_cash_registers" if sandbox else "cash_registers"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    registers.append({
                        "id": doc.id,
                        "branchId": data.get("branchId", "default-sucursal-principal"),
                        "projectId": data.get("projectId"),
                        "warehouseId": data.get("warehouseId", ""),
                        "name": data.get("name", "Caja"),
                        "status": data.get("status", "CLOSED"),  # OPEN o CLOSED
                        "consolidationMode": data.get("consolidationMode", False),
                        "createdAt": serialize_field(data.get("createdAt"))
                    })
                
                # Crear caja por defecto si está vacía
                if not registers:
                    default_id = "default-caja-principal"
                    default_reg = {
                        "id": default_id,
                        "name": "Caja Principal 01",
                        "status": "CLOSED",
                        "branchId": "default-sucursal-principal",
                        "projectId": None,
                        "warehouseId": "",
                        "createdAt": datetime.now(timezone.utc).isoformat()
                    }
                    cls.save_cash_register(owner_uid, default_id, default_reg, sandbox=sandbox, company_id=company_id)
                    registers.append(default_reg)
                else:
                    registers.sort(key=lambda x: x["name"].lower())
            except Exception as e:
                print(f"⚠️ Error al obtener cajas registradoras: {e}")
        if branch_id:
            registers = [c for c in registers if c.get("branchId") == branch_id]
        if project_id == '__no_project__':
            registers = [c for c in registers if not c.get("projectId")]
        elif project_id:
            registers = [c for c in registers if c.get("projectId") == project_id]
        return registers

    @classmethod
    def save_cash_register(cls, owner_uid, register_id, reg_dict, sandbox=True, company_id=None):
        """Guarda o actualiza una caja registradora en Firestore."""
        reg_dict["id"] = register_id
        reg_dict["ownerUID"] = owner_uid
        reg_dict["branchId"] = reg_dict.get("branchId", "default-sucursal-principal")
        reg_dict["projectId"] = reg_dict.get("projectId", None)
        reg_dict["warehouseId"] = reg_dict.get("warehouseId", "")
        if "createdAt" not in reg_dict or not reg_dict["createdAt"]:
            reg_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        reg_dict["createdAt"] = serialize_field(reg_dict["createdAt"])
        # Normalizar bandera de modo consolidado
        if "consolidationMode" not in reg_dict:
            reg_dict["consolidationMode"] = False

        if firebase_initialized:
            try:
                coll_name = "sandbox_cash_registers" if sandbox else "cash_registers"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(register_id).set(reg_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar caja registradora en Firestore: {e}")
        return reg_dict


    @classmethod
    def get_cash_shifts(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna el listado completo de turnos de caja registrados."""
        shifts = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_cash_shifts" if sandbox else "cash_shifts"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    shift_item = {
                        "id": doc.id,
                        "registerId": data.get("registerId"),
                        "openedByUserId": data.get("openedByUserId"),
                        "openedByUserEmail": data.get("openedByUserEmail", "cajero@vykcore.com"),
                        "openingTime": serialize_field(data.get("openingTime")),
                        "closingTime": serialize_field(data.get("closingTime")),
                        "openingAmount": float(data.get("openingAmount", 0.0)),
                        "closingAmountExpected": float(data.get("closingAmountExpected", 0.0)) if data.get("closingAmountExpected") is not None else None,
                        "closingAmountDeclared": float(data.get("closingAmountDeclared", 0.0)) if data.get("closingAmountDeclared") is not None else None,
                        "difference": float(data.get("difference", 0.0)) if data.get("difference") is not None else None,
                        "status": data.get("status", "CLOSED"),
                        "auditedByUserId": data.get("auditedByUserId"),
                        "auditedByUserEmail": data.get("auditedByUserEmail"),
                        "auditedAt": serialize_field(data.get("auditedAt")),
                        "auditNotes": data.get("auditNotes", "")
                    }
                    # Incluir todos los demás campos personalizados (desgloses, diferencias por moneda, resoluciones, etc.)
                    shift_item.update({k: v for k, v in data.items() if k not in shift_item})
                    shifts.append(shift_item)
                # Ordenar por fecha de apertura descendente
                shifts.sort(key=lambda x: x["openingTime"] or "", reverse=True)
            except Exception as e:
                print(f"⚠️ Error al obtener turnos de caja: {e}")
        return shifts

    @classmethod
    def get_open_shift(cls, owner_uid, user_uid, sandbox=True, company_id=None):
        """Retorna el turno de caja abierto del usuario actual (si existe)."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_cash_shifts" if sandbox else "cash_shifts"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name)\
                    .where(filter=firestore.FieldFilter("openedByUserId", "==", user_uid))\
                    .where(filter=firestore.FieldFilter("status", "in", ["OPEN", "CLOSING", "REOPENED"])).limit(1).get()
                for doc in docs:
                    data = doc.to_dict()
                    return {
                        "id": doc.id,
                        "registerId": data.get("registerId", ""),
                        "openedByUserId": data.get("openedByUserId", ""),
                        "openingTime": serialize_field(data.get("openingTime")),
                        "openingAmount": float(data.get("openingAmount", 0.0)),
                        "status": data.get("status", "OPEN")
                    }
            except Exception as e:
                print(f"⚠️ Error al obtener turno abierto: {e}")
        return None

    @staticmethod
    def _cash_lock_coll_name(sandbox):
        return "sandbox_cash_register_locks" if sandbox else "cash_register_locks"

    @staticmethod
    def _lease_expired(expires_at):
        """True si el lease ya venció (permite toma de control / recuperación)."""
        if not expires_at:
            return False
        try:
            exp = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            return datetime.now(timezone.utc) > exp
        except Exception:
            return False

    @staticmethod
    def _is_already_exists(exc):
        """Detecta el error Firestore de documento ya existente (create conflict)."""
        name = type(exc).__name__
        code = getattr(exc, "code", None)
        return "AlreadyExists" in name or "Conflict" in name or code in (409, 6)

    @classmethod
    def _run_in_transaction(cls, fn):
        """Ejecuta `fn(txn)` dentro de una transacción Firestore.

        Reproduce el patrón de InventoryTransactionService para que también
        funcione en entornos de test donde `firestore.transactional` está mockeado.
        """
        transaction = db_firestore.transaction()
        try:
            from unittest.mock import Mock
            is_mock = isinstance(firestore.transactional, Mock)
        except (ImportError, AttributeError):
            is_mock = False
        if firestore and callable(getattr(firestore, "transactional", None)) and not is_mock:
            result = firestore.transactional(fn)(transaction)
            # Algunas versiones/wrappers de Firestore devuelven el resultado
            # de la transacción como generator. Consumirlo aquí garantiza que
            # el callback termine y que el valor devuelto sea su resultado.
            if hasattr(result, "__next__"):
                return next(result, False)
            return result
        return fn(transaction)

    @staticmethod
    def _transaction_snapshot(value):
        """Normaliza txn.get() de Firestore según la versión del SDK."""
        if hasattr(value, "exists"):
            return value
        if hasattr(value, "__next__"):
            return next(value, None)
        return value

    @classmethod
    def get_cash_register_lock(cls, owner_uid, register_id, sandbox=True, company_id=None):
        """Retorna el lock de ocupación de una caja física (o None)."""
        if not firebase_initialized:
            return None
        try:
            coll = _company_coll(
                company_id=company_id, owner_uid=owner_uid,
                coll_name=cls._cash_lock_coll_name(sandbox),
            )
            if coll is None:
                return None
            doc = coll.document(register_id).get()
            if doc.exists:
                return doc.to_dict()
        except Exception as e:
            print(f"⚠️ Error al obtener lock de caja: {e}")
        return None

    @classmethod
    def get_open_shift_by_register(cls, owner_uid, register_id, sandbox=True, company_id=None):
        """Retorna la sesión activa sobre una caja física (por lock), o None.

        No requiere índice compuesto: se apoya en el documento de lock cuyo ID
        es el `registerId`, creado/eliminado atómicamente en apertura/cierre.
        """
        lock = cls.get_cash_register_lock(owner_uid, register_id, sandbox=sandbox, company_id=company_id)
        if not lock:
            return None
        status = lock.get("status")
        if status not in (CASH_LOCK_ACTIVE, CASH_LOCK_CLOSING):
            return None
        if cls._lease_expired(lock.get("leaseExpiresAt")):
            return None
        return {
            "id": lock.get("shiftId"),
            "registerId": register_id,
            "openedByUserId": lock.get("openedByUserId", ""),
            "status": "OPEN" if status == CASH_LOCK_ACTIVE else "CLOSING",
            "locked": True,
        }

    @classmethod
    def get_pos_cash_limits(cls, owner_uid, company_id=None, sandbox=True):
        """Retorna los límites monetarios de caja por tipo y moneda.

        Devuelve un dict {TIPO: {"DOP": float|None, "USD": float|None}} fusionando
        los valores por defecto con los configurados en la empresa.
        """
        limits = {k: dict(v) for k, v in POS_CASH_LIMITS_DEFAULTS.items()}
        if firebase_initialized:
            cid = company_id or _resolve_company_id(owner_uid)
            company = cls.get_company(cid) if cid else None
            stored = (company or {}).get("pos_cash_limits") or {}
            if isinstance(stored, dict):
                for t, per_currency in stored.items():
                    t = normalize_cash_type(t)
                    if isinstance(per_currency, dict):
                        base = limits.setdefault(t, {"DOP": None, "USD": None})
                        for cur in POS_CASH_CURRENCIES:
                            if cur in per_currency and per_currency[cur] is not None:
                                base[cur] = float(per_currency[cur])
        return limits

    @classmethod
    def save_pos_cash_limits(cls, owner_uid, limits, company_id=None):
        """Guarda los límites de caja en el documento de la empresa (merge)."""
        if not firebase_initialized:
            return False
        cid = company_id or _resolve_company_id(owner_uid)
        if not cid:
            return False
        return bool(cls.update_company(cid, {"pos_cash_limits": limits}))

    @classmethod
    def get_pos_refund_policy(cls, owner_uid, company_id=None):
        """Retorna la política de reembolso (contingencia) de la empresa.

        Devuelve {"allowPendingRefund": bool}. Por defecto False: un reembolso con
        la NC pendiente de DGII queda bloqueado salvo autorización explícita.
        """
        if firebase_initialized:
            cid = company_id or _resolve_company_id(owner_uid)
            company = cls.get_company(cid) if cid else None
            stored = (company or {}).get("pos_refund_policy") or {}
            if isinstance(stored, dict):
                return {"allowPendingRefund": bool(stored.get("allowPendingRefund", False))}
        return {"allowPendingRefund": False}

    @classmethod
    def save_pos_refund_policy(cls, owner_uid, policy, company_id=None):
        """Guarda la política de reembolso en el documento de la empresa (merge)."""
        if not firebase_initialized:
            return False
        cid = company_id or _resolve_company_id(owner_uid)
        if not cid:
            return False
        return bool(cls.update_company(cid, {"pos_refund_policy": policy}))

    @classmethod
    def get_cash_refund(cls, owner_uid, refund_id, sandbox=True, company_id=None):
        """Retorna el documento de una devolución (cash_refunds) por ID."""
        if not firebase_initialized:
            return None
        try:
            coll = _company_coll(
                company_id=company_id, owner_uid=owner_uid,
                coll_name="sandbox_cash_refunds" if sandbox else "cash_refunds",
            )
            if coll is None:
                return None
            doc = coll.document(refund_id).get()
            return doc.to_dict() if doc.exists else None
        except Exception as e:
            print(f"⚠️ Error al obtener devolución {refund_id}: {e}")
            return None

    @classmethod
    def validate_pos_supervisor_pin(cls, owner_uid, company_id, supervisor_uid, pin):
        """Valida el PIN de un supervisor/propietario.

        Retorna dict {valid, name, email} o None si el usuario no es supervisor.
        """
        if not supervisor_uid or not pin:
            return {"valid": False, "name": "", "email": ""}
        try:
            # Propietario de la cuenta
            if supervisor_uid == owner_uid:
                owner_user = cls.get_user_profile(owner_uid, company_id=company_id)
                if owner_user and owner_user.get("posSupervisorPin") == pin:
                    return {
                        "valid": True,
                        "name": owner_user.get("name", "Propietario"),
                        "email": owner_user.get("email", ""),
                    }
                return {"valid": False, "name": "Propietario", "email": ""}

            # Colaborador con rol de supervisor de caja
            team = cls.get_team_members(owner_uid, company_id=company_id) or []
            member = next((m for m in team if m.get("uid") == supervisor_uid), None)
            if member and member.get("permissions", {}).get("isPosSupervisor", False):
                profile = cls.get_user_profile(supervisor_uid)
                if profile and profile.get("posSupervisorPin") == pin:
                    return {
                        "valid": True,
                        "name": profile.get("name", "Supervisor"),
                        "email": profile.get("email", ""),
                    }
                return {"valid": False, "name": profile.get("name", "Supervisor") if profile else "Supervisor", "email": ""}
        except Exception as e:
            print(f"⚠️ Error validando PIN de supervisor: {e}")
        return {"valid": False, "name": "", "email": ""}

    @classmethod
    def open_cash_shift(cls, owner_uid, shift_dict, sandbox=True, company_id=None):
        """Abre un nuevo turno de caja registradora con lock atómico de ocupación."""
        shift_id = shift_dict.get("id") or str(uuid.uuid4())
        shift_dict["id"] = shift_id
        shift_dict["status"] = "OPEN"
        shift_dict["openingTime"] = datetime.now(timezone.utc).isoformat()
        shift_dict["openingAmount"] = float(shift_dict.get("openingAmount", 0.0))
        register_id = shift_dict.get("registerId")
        if not register_id:
            return None

        if not firebase_initialized:
            return shift_dict

        locks_coll = _company_coll(
            company_id=company_id, owner_uid=owner_uid,
            coll_name=cls._cash_lock_coll_name(sandbox),
        )
        shifts_coll = _company_coll(
            company_id=company_id, owner_uid=owner_uid,
            coll_name="sandbox_cash_shifts" if sandbox else "cash_shifts",
        )
        regs_coll = _company_coll(
            company_id=company_id, owner_uid=owner_uid,
            coll_name="sandbox_cash_registers" if sandbox else "cash_registers",
        )
        if locks_coll is None:
            return None

        now = datetime.now(timezone.utc)
        lock_data = {
            "registerId": register_id,
            "shiftId": shift_id,
            "openedByUserId": shift_dict.get("openedByUserId", ""),
            "status": CASH_LOCK_ACTIVE,
            "leaseOwner": shift_id,
            "leaseExpiresAt": (now + timedelta(seconds=CASH_LOCK_LEASE_TTL)).isoformat(),
            "createdAt": now.isoformat(),
            "updatedAt": now.isoformat(),
        }
        lock_ref = locks_coll.document(register_id)

        # 1. Vía rápida: `create()` es atómico y falla si el lock ya existe.
        try:
            lock_ref.create(lock_data)
        except Exception as e:
            if not cls._is_already_exists(e):
                print(f"⚠️ Error al crear lock de caja: {e}")
                return None
            # 2. Lock existente → ocupado, salvo lease vencido (toma de control atómica).
            try:
                def _takeover(txn):
                    snap = cls._transaction_snapshot(txn.get(lock_ref))
                    if not snap.exists:
                        txn.create(lock_ref, lock_data)
                        return True
                    existing = snap.to_dict()
                    if cls._lease_expired(existing.get("leaseExpiresAt")):
                        txn.set(lock_ref, lock_data)
                        return True
                    raise CashRegisterOccupiedError(
                        f"Caja '{register_id}' ocupada por el turno '{existing.get('shiftId')}'."
                    )
                cls._run_in_transaction(_takeover)
            except CashRegisterOccupiedError:
                raise
            except Exception as e2:
                print(f"⚠️ Error al tomar control de lock de caja: {e2}")
                raise CashRegisterOccupiedError(f"Caja '{register_id}' ocupada.")

        # 3. Persistir el turno; si falla, liberar el lock (sin dejar caja bloqueada).
        try:
            shifts_coll.document(shift_id).set(shift_dict)
        except Exception as e:
            try:
                lock_ref.delete()
            except Exception:
                pass
            print(f"⚠️ Error al guardar turno de caja: {e}")
            return None

        try:
            regs_coll.document(register_id).update({"status": "OPEN"})
        except Exception as e:
            print(f"⚠️ Error al actualizar estado de caja: {e}")

        return shift_dict

    @classmethod
    def _lock_shift_closing(cls, owner_uid, register_id, shift_id, sandbox=True, company_id=None):
        """Transición atómica del lock ACTIVE→CLOSING para bloquear ventas."""
        locks_coll = _company_coll(
            company_id=company_id, owner_uid=owner_uid,
            coll_name=cls._cash_lock_coll_name(sandbox),
        )
        if locks_coll is None:
            return
        lock_ref = locks_coll.document(register_id)
        now = datetime.now(timezone.utc).isoformat()

        def _run(txn):
            snap = cls._transaction_snapshot(txn.get(lock_ref))
            if not snap.exists:
                return
            lock = snap.to_dict()
            if lock.get("status") == CASH_LOCK_ACTIVE and lock.get("shiftId") == shift_id:
                txn.update(lock_ref, {"status": CASH_LOCK_CLOSING, "updatedAt": now})

        try:
            cls._run_in_transaction(_run)
        except Exception as e:
            print(f"⚠️ Error al bloquear caja para cierre: {e}")

    @classmethod
    def _finalize_close(cls, owner_uid, shift_id, register_id, update_data, sandbox=True, company_id=None):
        """Escribe el cierre y libera el lock de forma atómica."""
        shifts_coll = _company_coll(
            company_id=company_id, owner_uid=owner_uid,
            coll_name="sandbox_cash_shifts" if sandbox else "cash_shifts",
        )
        regs_coll = _company_coll(
            company_id=company_id, owner_uid=owner_uid,
            coll_name="sandbox_cash_registers" if sandbox else "cash_registers",
        )
        locks_coll = _company_coll(
            company_id=company_id, owner_uid=owner_uid,
            coll_name=cls._cash_lock_coll_name(sandbox),
        )
        shift_ref = shifts_coll.document(shift_id) if shifts_coll else None
        lock_ref = locks_coll.document(register_id) if locks_coll else None

        def _run(txn):
            if shift_ref is not None:
                txn.update(shift_ref, update_data)
            if regs_coll is not None:
                try:
                    txn.update(regs_coll.document(register_id), {"status": "CLOSED"})
                except Exception:
                    pass
            if lock_ref is not None:
                snap = cls._transaction_snapshot(txn.get(lock_ref))
                if snap.exists:
                    txn.delete(lock_ref)

        try:
            cls._run_in_transaction(_run)
        except Exception as e:
            # Fallback no transaccional (compatibilidad con entornos legacy).
            print(f"⚠️ Error en finalización transaccional del cierre: {e}")
            if shift_ref is not None:
                shift_ref.update(update_data)
            if regs_coll is not None:
                try:
                    regs_coll.document(register_id).update({"status": "CLOSED"})
                except Exception:
                    pass
            if lock_ref is not None:
                try:
                    lock_ref.delete()
                except Exception:
                    pass

    @classmethod
    def close_cash_shift(cls, owner_uid, shift_id, declared_amount, sandbox=True, status="CLOSED", supervisor_uid=None, supervisor_email=None, declared_data=None, company_id=None):
        """Cierra el turno de caja especificado y calcula descuadres (Decimal + lock)."""
        if not firebase_initialized:
            return None
        try:
            coll_shifts = "sandbox_cash_shifts" if sandbox else "cash_shifts"
            coll_txs = "sandbox_cash_transactions" if sandbox else "cash_transactions"
            coll_invoices = "sandbox_invoices" if sandbox else "invoices"

            # 1. Obtener datos del turno actual
            shift_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_shifts).document(shift_id)
            shift_doc = shift_ref.get()
            if not shift_doc.exists:
                return None
            shift_data = shift_doc.to_dict()

            # Guard de cierre duplicado: si ya está cerrado, no reescribir.
            existing_status = shift_data.get("status")
            if existing_status in ("CLOSED", "PENDING_AUDIT", "FORCED_CLOSED", "CLOSED_UNDER_REVIEW") and shift_data.get("closingTime"):
                return shift_data

            opening_amount = _money(shift_data.get("openingAmount", 0.0))
            register_id = shift_data.get("registerId")

            # 2. Bloquear ventas (lock ACTIVE→CLOSING) antes de leer movimientos.
            cls._lock_shift_closing(owner_uid, register_id, shift_id, sandbox=sandbox, company_id=company_id)

            # 3. Calcular esperado por método de pago con Decimal.
            tx_docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_txs)\
                .where(filter=firestore.FieldFilter("shiftId", "==", shift_id)).get()

            expected_cash = opening_amount
            expected_card = Decimal("0.00")
            expected_transfer = Decimal("0.00")
            expected_usd = Decimal("0.00")

            for doc in tx_docs:
                t_data = doc.to_dict()
                if t_data.get("status") == "VOIDED":
                    continue
                t_amount = _money(t_data.get("amount", 0.0))
                t_type = normalize_cash_type(t_data.get("type", "SALE"))
                pm = t_data.get("paymentMethod", "Efectivo")
                currency = (t_data.get("currency") or "DOP").upper()

                if t_type == CASH_TYPE_SALE:
                    if "Efectivo USD" in pm:
                        expected_usd += _money(t_data.get("usdAmount", 0.0))
                    elif "Efectivo" in pm:
                        expected_cash += t_amount
                    elif "Tarjeta" in pm:
                        expected_card += t_amount
                    else:
                        expected_transfer += t_amount
                else:
                    # Movimientos no-venta: el canal lo define paymentMethod + moneda.
                    # Un reembolso (REFUND) por tarjeta/transferencia NO reduce el
                    # efectivo esperado: se concilia en su canal correspondiente.
                    if "Tarjeta" in pm:
                        channel = "card"
                    elif "Transferencia" in pm or "Cheque" in pm:
                        channel = "transfer"
                    elif "Efectivo USD" in pm or currency == "USD":
                        channel = "usd"
                    else:
                        channel = "cash"

                    sign = 1 if t_type in CASH_INFLOW_TYPES else (-1 if t_type in CASH_OUTFLOW_TYPES else 0)
                    if channel == "usd":
                        expected_usd += sign * t_amount
                    elif channel == "card":
                        expected_card += sign * t_amount
                    elif channel == "transfer":
                        expected_transfer += sign * t_amount
                    else:
                        expected_cash += sign * t_amount

            # Fallback si no viene declared_data
            if declared_data is None:
                declared_data = {
                    "declaredCash": declared_amount,
                    "declaredCard": 0.0,
                    "declaredTransfer": 0.0,
                    "declaredUSD": 0.0,
                    "usdExchangeRate": 58.50,
                    "cashDenominations": {},
                    "cardLoteNumber": ""
                }

            usd_rate = _money(declared_data.get("usdExchangeRate") or 58.50)
            declared_cash = _money(declared_data.get("declaredCash", 0.0))
            declared_card = _money(declared_data.get("declaredCard", 0.0))
            declared_transfer = _money(declared_data.get("declaredTransfer", 0.0))
            declared_usd = _money(declared_data.get("declaredUSD", 0.0))

            closing_expected = expected_cash + expected_card + expected_transfer + (expected_usd * usd_rate)
            declared_total = _money(declared_amount)
            difference = declared_total - closing_expected

            # Diferencias por canal
            diff_cash = declared_cash - expected_cash
            diff_card = declared_card - expected_card
            diff_transfer = declared_transfer - expected_transfer
            diff_usd = declared_usd - expected_usd

            # 4. Consultar facturas para generar resumen fiscal (e-CF).
            inv_docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_invoices)\
                .where(filter=firestore.FieldFilter("posShiftId", "==", shift_id)).get()

            fiscal_summary = {
                "E31": {"count": 0, "total": 0.0, "itbis": 0.0},
                "E32": {"count": 0, "total": 0.0, "itbis": 0.0},
                "Otros": {"count": 0, "total": 0.0, "itbis": 0.0},
                "Anulados": {"count": 0, "total": 0.0}
            }

            for doc in inv_docs:
                inv_data = doc.to_dict()
                inv_status = inv_data.get("status", "")
                # En modo consolidado las ventas individuales quedan "Consolidada"
                # y ya están incluidas en el documento consolidado → no contarlas aquí.
                if inv_status == "Consolidada":
                    continue
                ecf_type = inv_data.get("ecfType", "")
                total = float(inv_data.get("total", 0.0))
                itbis = float(inv_data.get("totalITBIS", 0.0))

                if inv_status in ("ANULADA", "VOIDED"):
                    fiscal_summary["Anulados"]["count"] += 1
                    fiscal_summary["Anulados"]["total"] += total
                    continue

                if "E31" in ecf_type or "Crédito Fiscal" in ecf_type:
                    fiscal_summary["E31"]["count"] += 1
                    fiscal_summary["E31"]["total"] += total
                    fiscal_summary["E31"]["itbis"] += itbis
                elif "E32" in ecf_type or "Consumo" in ecf_type:
                    fiscal_summary["E32"]["count"] += 1
                    fiscal_summary["E32"]["total"] += total
                    fiscal_summary["E32"]["itbis"] += itbis
                else:
                    fiscal_summary["Otros"]["count"] += 1
                    fiscal_summary["Otros"]["total"] += total
                    fiscal_summary["Otros"]["itbis"] += itbis

            # 5. Guardar cierre. Si hay descuadre, PENDING_AUDIT obligatorio.
            final_status = status
            if abs(difference) > Decimal("0.01"):
                final_status = "PENDING_AUDIT"

            update_data = {
                "status": final_status,
                "closingTime": datetime.now(timezone.utc).isoformat(),
                "closingAmountExpected": _money_round(closing_expected),
                "closingAmountDeclared": _money_round(declared_total),
                "difference": _money_round(difference),

                "declaredCash": _money_round(declared_cash),
                "declaredCard": _money_round(declared_card),
                "declaredTransfer": _money_round(declared_transfer),
                "declaredUSD": _money_round(declared_usd),
                "usdExchangeRate": _money_round(usd_rate),
                "expectedCash": _money_round(expected_cash),
                "expectedCard": _money_round(expected_card),
                "expectedTransfer": _money_round(expected_transfer),
                "expectedUSD": _money_round(expected_usd),
                "differenceCash": _money_round(diff_cash),
                "differenceCard": _money_round(diff_card),
                "differenceTransfer": _money_round(diff_transfer),
                "differenceUSD": _money_round(diff_usd),
                "cashDenominations": declared_data.get("cashDenominations", {}),
                "usdDenominations": declared_data.get("usdDenominations", {}),
                "cardLoteNumber": declared_data.get("cardLoteNumber", ""),

                "fiscalSummary": fiscal_summary
            }

            if supervisor_uid and final_status == "CLOSED":
                update_data["auditedByUserId"] = supervisor_uid
                update_data["auditedByUserEmail"] = supervisor_email
                update_data["auditedAt"] = datetime.now(timezone.utc).isoformat()

            cls._finalize_close(owner_uid, shift_id, register_id, update_data, sandbox=sandbox, company_id=company_id)

            # Retornar objeto completo actualizado
            result = shift_data.copy()
            result.update(update_data)
            return result
        except Exception as e:
            print(f"⚠️ Error al cerrar turno de caja: {e}")
            return None

    @classmethod
    def audit_cash_shift(cls, owner_uid, shift_id, audited_amount, supervisor_uid, supervisor_email, notes="", resolution_type=None, sandbox=True, company_id=None):
        """Audita y finaliza un turno de caja que estaba en PENDING_AUDIT."""
        if not firebase_initialized:
            return None
        try:
            coll_shifts = "sandbox_cash_shifts" if sandbox else "cash_shifts"
            shift_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_shifts).document(shift_id)
            shift_doc = shift_ref.get()
            if not shift_doc.exists:
                return None
            shift_data = shift_doc.to_dict()

            closing_expected = float(shift_data.get("closingAmountExpected", 0.0))
            difference = audited_amount - closing_expected

            update_data = {
                "status": "CLOSED",
                "closingAmountDeclared": audited_amount,
                "difference": difference,
                "auditedByUserId": supervisor_uid,
                "auditedByUserEmail": supervisor_email,
                "auditedAt": datetime.now(timezone.utc).isoformat(),
                "auditNotes": notes,
                "auditResolutionType": resolution_type
            }
            shift_ref.update(update_data)
            return update_data
        except Exception as e:
            print(f"⚠️ Error al auditar turno de caja: {e}")
            return None

    @classmethod
    def initiate_close_cash_shift(cls, owner_uid, shift_id, sandbox=True, company_id=None):
        """Cambia el estado de un turno a CLOSING (lock ACTIVE→CLOSING) mientras se arquea."""
        if not firebase_initialized: return False
        try:
            coll_shifts = "sandbox_cash_shifts" if sandbox else "cash_shifts"
            shift_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_shifts).document(shift_id)
            doc = shift_ref.get()
            if not doc.exists:
                return False
            register_id = doc.to_dict().get("registerId")
            cls._lock_shift_closing(owner_uid, register_id, shift_id, sandbox=sandbox, company_id=company_id)
            shift_ref.update({"status": "CLOSING"})
            return True
        except Exception as e:
            print(f"⚠️ Error al iniciar cierre de caja: {e}")
            return False

    @classmethod
    def take_control_shift(cls, owner_uid, shift_id, supervisor_uid, supervisor_name, reason, comments, sandbox=True, company_id=None):
        """Transfiere el control del turno al supervisor bloqueando al cajero actual."""
        if not firebase_initialized: return False
        try:
            coll_shifts = "sandbox_cash_shifts" if sandbox else "cash_shifts"
            shift_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_shifts).document(shift_id)
            doc = shift_ref.get()
            if not doc.exists: return False
            shift_data = doc.to_dict()
            
            # Guardamos el cajero original si no existía el campo
            original_user = shift_data.get("originalOpenedByUserId", shift_data.get("openedByUserId"))
            
            update_data = {
                "openedByUserId": supervisor_uid,
                "openedByUserEmail": supervisor_name, # Guardamos el nombre o email en el mismo campo para mantener compatibilidad
                "originalOpenedByUserId": original_user,
                "takenOverBySupervisor": True,
                "takenOverReason": reason,
                "takenOverComments": comments,
                "takenOverAt": datetime.now(timezone.utc).isoformat()
            }
            shift_ref.update(update_data)
            return True
        except Exception as e:
            print(f"⚠️ Error al tomar control de turno: {e}")
            return False

    @classmethod
    def force_close_shift(cls, owner_uid, shift_id, supervisor_uid, supervisor_name, reason, comments, sandbox=True, company_id=None):
        """Cierra administrativamente un turno (ej. fallo eléctrico)."""
        if not firebase_initialized: return False
        try:
            coll_shifts = "sandbox_cash_shifts" if sandbox else "cash_shifts"
            coll_regs = "sandbox_cash_registers" if sandbox else "cash_registers"
            shift_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_shifts).document(shift_id)
            doc = shift_ref.get()
            if not doc.exists: return False
            shift_data = doc.to_dict()
            
            update_data = {
                "status": "FORCED_CLOSED",
                "closingTime": datetime.now(timezone.utc).isoformat(),
                "forcedClosedBy": supervisor_uid,
                "forcedClosedReason": reason,
                "forcedClosedComments": comments
            }
            shift_ref.update(update_data)
            
            # Liberar la caja
            register_id = shift_data.get("registerId")
            _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_regs).document(register_id).update({
                "status": "CLOSED"
            })
            try:
                locks_coll = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=cls._cash_lock_coll_name(sandbox))
                if locks_coll is not None:
                    locks_coll.document(register_id).delete()
            except Exception as lock_err:
                print(f"⚠️ Error al liberar lock en cierre forzado: {lock_err}")
            return True
        except Exception as e:
            print(f"⚠️ Error al forzar cierre de turno: {e}")
            return False

    @classmethod
    def close_shift_under_review(cls, owner_uid, shift_id, supervisor_uid, supervisor_name, reason, comments, declared_amount=0.0, sandbox=True, company_id=None):
        """Cierra el turno bajo investigación (diferencias graves)."""
        # Aprovechamos el close_cash_shift normal pero le forzamos el estado a CLOSED_UNDER_REVIEW
        res = cls.close_cash_shift(owner_uid, shift_id, declared_amount, sandbox=sandbox, status="CLOSED_UNDER_REVIEW", supervisor_uid=supervisor_uid, supervisor_email=supervisor_name, company_id=company_id)
        if res:
            try:
                coll_shifts = "sandbox_cash_shifts" if sandbox else "cash_shifts"
                shift_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_shifts).document(shift_id)
                shift_ref.update({
                    "underReviewReason": reason,
                    "underReviewComments": comments
                })
            except Exception:
                pass
        return res

    @classmethod
    def reopen_shift(cls, owner_uid, shift_id, supervisor_uid, supervisor_name, reason, comments, sandbox=True, company_id=None):
        """Reabre un turno (solo del mismo día y no auditado)."""
        if not firebase_initialized: return False
        try:
            coll_shifts = "sandbox_cash_shifts" if sandbox else "cash_shifts"
            coll_regs = "sandbox_cash_registers" if sandbox else "cash_registers"
            shift_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_shifts).document(shift_id)
            doc = shift_ref.get()
            if not doc.exists: return False
            shift_data = doc.to_dict()
            
            # Validar mismo día
            closing_time_str = shift_data.get("closingTime")
            if not closing_time_str:
                return False
                
            closing_date = datetime.fromisoformat(closing_time_str.replace("Z", "+00:00")).date()
            if closing_date != datetime.now(timezone.utc).date():
                return False
                
            # Validar si ya fue auditado
            if shift_data.get("auditedAt"):
                return False

            update_data = {
                "status": "REOPENED", # Lo trataremos igual que OPEN en get_open_shift y otros
                "reopenedBy": supervisor_uid,
                "reopenedReason": reason,
                "reopenedComments": comments,
                "reopenedAt": datetime.now(timezone.utc).isoformat()
            }
            
            # Quitar datos de cierre
            shift_ref.update(update_data)
            
            # Ocupar la caja
            register_id = shift_data.get("registerId")
            _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_regs).document(register_id).update({
                "status": "OPEN"
            })
            try:
                locks_coll = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=cls._cash_lock_coll_name(sandbox))
                if locks_coll is not None:
                    now = datetime.now(timezone.utc)
                    locks_coll.document(register_id).set({
                        "registerId": register_id,
                        "shiftId": shift_id,
                        "openedByUserId": shift_data.get("openedByUserId", ""),
                        "status": CASH_LOCK_ACTIVE,
                        "leaseOwner": shift_id,
                        "leaseExpiresAt": (now + timedelta(seconds=CASH_LOCK_LEASE_TTL)).isoformat(),
                        "createdAt": now.isoformat(),
                        "updatedAt": now.isoformat(),
                    })
            except Exception as lock_err:
                print(f"⚠️ Error al recrear lock en reapertura: {lock_err}")

            return True
        except Exception as e:
            print(f"⚠️ Error al reabrir turno: {e}")
            return False

    @classmethod
    def transfer_shift(cls, owner_uid, shift_id, supervisor_uid, supervisor_name, new_cashier_uid, new_cashier_email, reason, comments, sandbox=True, company_id=None):
        """Transfiere un turno de un cajero a otro."""
        if not firebase_initialized: return False
        try:
            coll_shifts = "sandbox_cash_shifts" if sandbox else "cash_shifts"
            shift_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_shifts).document(shift_id)
            doc = shift_ref.get()
            if not doc.exists: return False
            shift_data = doc.to_dict()
            
            original_user = shift_data.get("originalOpenedByUserId", shift_data.get("openedByUserId"))
            
            update_data = {
                "openedByUserId": new_cashier_uid,
                "openedByUserEmail": new_cashier_email,
                "originalOpenedByUserId": original_user,
                "transferredBySupervisor": supervisor_uid,
                "transferredReason": reason,
                "transferredComments": comments,
                "transferredAt": datetime.now(timezone.utc).isoformat()
            }
            shift_ref.update(update_data)
            return True
        except Exception as e:
            print(f"⚠️ Error al transferir turno: {e}")
            return False

    @classmethod
    def log_shift_incident(cls, owner_uid, shift_id, supervisor_uid, supervisor_name, reason, comments, sandbox=True, company_id=None):
        """Registra una incidencia en el turno sin cerrarlo."""
        if not firebase_initialized: return False
        try:
            coll_shifts = "sandbox_cash_shifts" if sandbox else "cash_shifts"
            shift_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_shifts).document(shift_id)
            
            # Podemos agregarlo como un arreglo de incidencias
            incident = {
                "supervisorId": supervisor_uid,
                "supervisorName": supervisor_name,
                "reason": reason,
                "comments": comments,
                "date": datetime.now(timezone.utc).isoformat()
            }
            shift_ref.update({
                "incidents": firestore.ArrayUnion([incident])
            })
            return True
        except Exception as e:
            print(f"⚠️ Error al registrar incidencia: {e}")
            return False

    @classmethod
    def authorize_shift_extension(cls, owner_uid, shift_id, supervisor_uid, supervisor_name, reason, comments, sandbox=True, company_id=None):
        """Autoriza extender un turno de caja."""
        if not firebase_initialized: return False
        try:
            coll_shifts = "sandbox_cash_shifts" if sandbox else "cash_shifts"
            shift_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_shifts).document(shift_id)
            
            update_data = {
                "extensionAuthorizedBy": supervisor_uid,
                "extensionReason": reason,
                "extensionComments": comments,
                "extensionAuthorizedAt": datetime.now(timezone.utc).isoformat()
            }
            shift_ref.update(update_data)
            return True
        except Exception as e:
            print(f"⚠️ Error al autorizar extensión: {e}")
            return False

    @classmethod
    def get_cash_transactions(cls, owner_uid, shift_id, sandbox=True, company_id=None):
        """Retorna las transacciones asociadas a un turno de caja."""
        txs = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_cash_transactions" if sandbox else "cash_transactions"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name)\
                    .where(filter=firestore.FieldFilter("shiftId", "==", shift_id)).get()
                for doc in docs:
                    data = doc.to_dict()
                    txs.append({
                        "id": doc.id,
                        "shiftId": data.get("shiftId", ""),
                        "type": data.get("type", "SALE"),
                        "amount": float(data.get("amount", 0.0)),
                        "paymentMethod": data.get("paymentMethod", "Efectivo"),
                        "referenceId": data.get("referenceId", ""),
                        "notes": data.get("notes", ""),
                        "status": data.get("status", "ACTIVE"),
                        "date": serialize_field(data.get("date"))
                    })
                txs.sort(key=lambda x: x["date"] or "")
            except Exception as e:
                print(f"⚠️ Error al obtener transacciones de caja: {e}")
        return txs

    @classmethod
    def _register_cash_movements_with_lock(cls, owner_uid, register_id, shift_id, txs, sandbox=True, company_id=None, auth_request_id=None, performer_uid=None):
        """Escribe movimientos de caja en una transacción que valida el lock.

        - El lock debe estar ACTIVE y apuntar al `shift_id`; si no, aborta sin
          escribir nada (levantando CashShiftLockError).
        - Si se provee `auth_request_id`, la autorización se valida y consume
          DENTRO de esta misma transacción (autorización + movimiento atómicos).
        - 'Toca' el lock (updatedAt) para forzar conflicto de escritura con un
          cierre concurrente que escribe CLOSING sobre el mismo documento.
        """
        if not firebase_initialized:
            return True
        if not txs:
            return True
        locks_coll = _company_coll(
            company_id=company_id, owner_uid=owner_uid,
            coll_name=cls._cash_lock_coll_name(sandbox),
        )
        txs_coll = _company_coll(
            company_id=company_id, owner_uid=owner_uid,
            coll_name="sandbox_cash_transactions" if sandbox else "cash_transactions",
        )
        if locks_coll is None or txs_coll is None:
            return False
        # Los turnos creados antes de activar los locks pueden seguir abiertos.
        # Repare el lock solo cuando no existe y el turno coincide; nunca se
        # debe tomar control de una caja perteneciente a otro turno.
        lock_ref = locks_coll.document(register_id)
        try:
            lock_snap = lock_ref.get()
            if not lock_snap.exists:
                shift_coll = _company_coll(
                    company_id=company_id, owner_uid=owner_uid,
                    coll_name="sandbox_cash_shifts" if sandbox else "cash_shifts",
                )
                shift_snap = shift_coll.document(shift_id).get() if shift_coll is not None else None
                if shift_snap is not None and shift_snap.exists:
                    shift_data = shift_snap.to_dict()
                    if shift_data.get("registerId") == register_id and shift_data.get("status") in ("OPEN", "REOPENED"):
                        now = datetime.now(timezone.utc)
                        lock_ref.set({
                            "registerId": register_id,
                            "shiftId": shift_id,
                            "openedByUserId": shift_data.get("openedByUserId", ""),
                            "status": CASH_LOCK_ACTIVE,
                            "leaseOwner": shift_id,
                            "leaseExpiresAt": (now + timedelta(seconds=CASH_LOCK_LEASE_TTL)).isoformat(),
                            "createdAt": now,
                            "updatedAt": now,
                        })

        except Exception as repair_err:
            import logging
            logging.getLogger(__name__).warning(
                "No se pudo reparar lock de caja register=%s shift=%s: %s",
                register_id, shift_id, repair_err,
            )
        now = datetime.now(timezone.utc).isoformat()

        def _run(txn):
            snap = cls._transaction_snapshot(txn.get(lock_ref))
            if not snap.exists:
                # Una vez activado el mecanismo de locks, la ausencia del lock
                # es un error (no una autorización implícita). Los turnos legacy
                # deben migrarse con scripts/backfill_cash_register_locks.py.
                raise CashShiftLockError(
                    "La caja no tiene lock de ocupación. Ejecute el backfill de locks o reabra la caja."
                )
            lock = snap.to_dict()
            if lock.get("status") != CASH_LOCK_ACTIVE or lock.get("shiftId") != shift_id:
                raise CashShiftLockError("La caja no está activa para esta sesión.")

            auth = None
            if auth_request_id:
                from app.services.cash_authorization_service import CashAuthorizationService
                first = txs[0]
                auth = CashAuthorizationService.consume(
                    txn, owner_uid, company_id, sandbox, auth_request_id,
                    first.get("type"), first.get("amount"), first.get("currency"),
                    register_id, shift_id, performer_uid,
                )

            for tx in txs:
                tx["ownerUID"] = owner_uid
                if auth:
                    tx["authorizedBy"] = auth.get("name", "")
                    tx["authorizedByUid"] = auth.get("uid", "")
                    tx["authorizedAt"] = auth.get("authorizedAt", "")
                if "date" not in tx or not tx["date"]:
                    tx["date"] = now
                tx["date"] = serialize_field(tx["date"])
                tx["amount"] = float(tx.get("amount", 0.0))
                tx.setdefault("id", str(uuid.uuid4()))
                txn.set(txs_coll.document(tx["id"]), tx)
            # 'Toca' el lock para forzar conflicto de escritura con un cierre
            # concurrente que escribe CLOSING sobre el mismo documento.
            txn.update(lock_ref, {"updatedAt": now})
            return True

        try:
            return bool(cls._run_in_transaction(_run))
        except (CashShiftLockError, CashAuthorizationError):
            raise
        except Exception as e:
            import logging
            logging.getLogger(__name__).exception(
                "Error al registrar movimientos de caja con lock "
                "(owner=%s company=%s sandbox=%s register=%s shift=%s): %s",
                owner_uid, company_id, sandbox, register_id, shift_id, e,
            )
            return False

    @classmethod
    def register_cash_transaction(cls, owner_uid, tx_dict, sandbox=True, company_id=None, idempotency_key=None, register_id=None, shift_id=None, auth_request_id=None, performer_uid=None):
        """Registra una transacción manual o de venta en la caja registradora.

        Si se provee `idempotency_key` sin `id`, el ID del documento se deriva de
        la clave (determinista), de modo que un reintento sobrescribe el mismo
        documento y no duplica el movimiento.

        Si se proveen `register_id` y `shift_id`, la escritura se protege con el
        lock de ocupación (levanta CashShiftLockError si la caja no está ACTIVE).

        Si se provee `auth_request_id`, la autorización se valida y consume de
        forma atómica con la escritura del movimiento.

        Normaliza la taxonomía (`IN`→`CASH_IN`, `OUT`→`CASH_OUT`) y conserva los
        campos de trazabilidad (`performedBy`, `authorizedBy`, `reason`, ...).
        """
        tx_id = tx_dict.get("id")
        if not tx_id and idempotency_key:
            tx_id = "tx-" + hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:24]
        if not tx_id:
            tx_id = str(uuid.uuid4())
        tx_dict["id"] = tx_id
        tx_dict["ownerUID"] = owner_uid
        tx_dict["type"] = normalize_cash_type(tx_dict.get("type", CASH_TYPE_CASH_IN))
        if idempotency_key:
            tx_dict["idempotencyKey"] = idempotency_key
        if "date" not in tx_dict or not tx_dict["date"]:
            tx_dict["date"] = datetime.now(timezone.utc).isoformat()
        tx_dict["date"] = serialize_field(tx_dict["date"])
        tx_dict["amount"] = float(tx_dict["amount"])
        tx_dict.setdefault("currency", tx_dict.get("currency") or "DOP")
        tx_dict.setdefault("status", "ACTIVE")

        if firebase_initialized:
            if register_id and shift_id:
                ok = cls._register_cash_movements_with_lock(
                    owner_uid, register_id, shift_id, [tx_dict],
                    sandbox=sandbox, company_id=company_id,
                    auth_request_id=auth_request_id, performer_uid=performer_uid,
                )
                return tx_dict if ok else None
            try:
                coll_name = "sandbox_cash_transactions" if sandbox else "cash_transactions"
                coll = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name)
                if coll is None:
                    return None
                coll.document(tx_id).set(tx_dict)
            except Exception as e:
                print(f"⚠️ Fallo al registrar transacción de caja: {e}")
                return None
        return tx_dict

    @classmethod
    def register_sale_cash_transactions(cls, owner_uid, register_id, shift_id, txs, sandbox=True, company_id=None):
        """Registra atómicamente los movimientos de caja de una venta.

        Ver `_register_cash_movements_with_lock`: ninguna venta puede confirmar
        movimientos después de que la sesión pase a CLOSING.
        """
        return cls._register_cash_movements_with_lock(
            owner_uid, register_id, shift_id, txs, sandbox=sandbox, company_id=company_id,
        )

    @classmethod
    def get_pending_consolidation_invoices(cls, owner_uid, shift_id, sandbox=True, company_id=None):
        """Retorna todas las facturas con status PENDING_CONSOLIDATION del turno indicado."""
        invoices = []
        if not firebase_initialized:
            return invoices
        try:
            coll_name = "sandbox_invoices" if sandbox else "invoices"
            docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name)\
                .where(filter=firestore.FieldFilter("posShiftId", "==", shift_id))\
                .where(filter=firestore.FieldFilter("status", "==", "PENDING_CONSOLIDATION")).get()
            for doc in docs:
                data = doc.to_dict()
                invoices.append({
                    "id": doc.id,
                    "invoiceNumber": data.get("invoiceNumber", ""),
                    "date": serialize_field(data.get("date")),
                    "total": float(data.get("total", 0.0)),
                    "subtotal": float(data.get("subtotal", 0.0)),
                    "totalITBIS": float(data.get("totalITBIS", 0.0)),
                    "items": data.get("items", []),
                    "paymentMethod": data.get("paymentMethod", "Efectivo"),
                    "ecfType": data.get("ecfType", ""),
                    "isQuotation": bool(data.get("isQuotation", False)),
                    "warehouseId": data.get("warehouseId", ""),
                    "stockReduced": bool(data.get("stockReduced", False))
                })
        except Exception as e:
            print(f"⚠️ Error al obtener facturas pendientes de consolidación: {e}")
        return invoices

    @classmethod
    def mark_invoices_consolidated(cls, owner_uid, invoice_ids, encf_consolidado, invoice_number_consolidado, pending_invoices=None, is_synced=True, dgii_status=None, emision_mode=None, sandbox=True, company_id=None):
        """Marca masivamente facturas como Consolidada y guarda referencia al ENCF del consolidado."""
        if not firebase_initialized or not invoice_ids:
            return
        try:
            coll_name = "sandbox_invoices" if sandbox else "invoices"
            batch = db_firestore.batch()
            synced_value = bool(is_synced)
            for inv_id in invoice_ids:
                ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(inv_id)
                update_payload = {
                    "status": "Consolidada",
                    "encfConsolidado": encf_consolidado,
                    "invoiceNumberConsolidado": invoice_number_consolidado,
                    "consolidadoAt": datetime.now(timezone.utc).isoformat(),
                    "isSyncedWithDGII": synced_value,
                }
                if dgii_status:
                    update_payload["dgiiStatus"] = dgii_status
                if emision_mode:
                    update_payload["emisionMode"] = emision_mode
                batch.update(ref, update_payload)
            batch.commit()
        except Exception as e:
            print(f"⚠️ Error al marcar facturas como consolidadas: {e}")
            return

        if not synced_value or not pending_invoices:
            return

        try:
            items_catalog = cls.get_items(owner_uid, sandbox=sandbox, company_id=company_id)
            catalog_ids = {cit["id"] for cit in items_catalog}
            default_wh_id = cls.get_default_warehouse(owner_uid, company_id=company_id, sandbox=sandbox)
            coll_name = "sandbox_invoices" if sandbox else "invoices"
            for inv in pending_invoices:
                inv_id = inv.get("id")
                if not inv_id:
                    continue
                if inv.get("stockReduced"):
                    continue
                if inv.get("isQuotation", False):
                    continue
                ecf_type = inv.get("ecfType", "")
                is_note = "Nota de Crédito" in ecf_type or "Nota de Débito" in ecf_type
                if is_note:
                    continue

                wh_id = inv.get("warehouseId") or default_wh_id
                for it in inv.get("items", []):
                    if it.get("type", "Bien") == "Bien" and it.get("id"):
                        if it["id"] in catalog_ids:
                            from app.services.inventory_transaction_service import InventoryTransactionService
                            idempotency_key = InventoryTransactionService.build_idempotency_key(
                                company_id=company_id,
                                reference_type="INVOICE",
                                reference_id=f"{inv_id}_{it['id']}",
                                operation=InventoryTransactionService.TYPE_SALIDA
                            )
                            tx_dict = {
                                "itemId": it["id"],
                                "itemName": it.get("name", ""),
                                "type": InventoryTransactionService.TYPE_SALIDA,
                                "quantity": float(it.get("quantity", 0)),
                                "reason": InventoryTransactionService.REASON_VENTA,
                                "referenceType": "POS_CONSOLIDATION",
                                "referenceId": inv.get("invoiceNumber") or inv_id,
                                "idempotencyKey": idempotency_key,
                                "originWarehouseId": wh_id,
                                "destinationWarehouseId": "",
                                "notes": f"Venta en Factura {inv.get('invoiceNumber')}",
                                "performedBy": f"Sistema {get_product_name()}"
                            }
                            InventoryTransactionService.execute_transaction(
                                owner_uid=owner_uid,
                                company_id=company_id,
                                tx_dict=tx_dict,
                                sandbox=sandbox
                            )

                update_payload = {"stockReduced": True}
                if not inv.get("warehouseId"):
                    update_payload["warehouseId"] = wh_id
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(inv_id).update(update_payload)
        except Exception as e:
            print(f"⚠️ Error al aplicar inventario en consolidación: {e}")

    @classmethod
    def update_cash_register_settings(cls, owner_uid, register_id, settings_dict, sandbox=True, company_id=None):
        """Actualiza campos de configuración de una caja registradora sin sobreescribir todo el documento."""
        if not firebase_initialized:
            return
        try:
            coll_name = "sandbox_cash_registers" if sandbox else "cash_registers"
            _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(register_id).update(settings_dict)
        except Exception as e:
            print(f"⚠️ Error al actualizar configuración de caja: {e}")

    @classmethod
    def get_pos_payment_account_mappings(cls, owner_uid, company_id=None, sandbox=True):
        """Obtiene la configuración POS de cuentas por medio de cobro."""
        if not firebase_initialized:
            return []
        try:
            doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config") \
                .document("pos_payment_accounts").get()
            if not doc.exists:
                return []
            mappings = (doc.to_dict() or {}).get("mappings", [])
            return mappings if isinstance(mappings, list) else []
        except Exception as e:
            print(f"⚠️ Error al obtener configuración de cuentas POS: {e}")
            return []

    @classmethod
    def save_pos_payment_account_mappings(cls, owner_uid, mappings, company_id=None, sandbox=True):
        """Guarda asignaciones POS a cuentas existentes de /banks."""
        payload = {
            "mappings": mappings if isinstance(mappings, list) else [],
            "updatedAt": datetime.now(timezone.utc).isoformat(),
            "ownerUID": owner_uid,
        }
        if firebase_initialized:
            _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config") \
                .document("pos_payment_accounts").set(payload)
        return payload["mappings"]

    @classmethod
    def get_rui_eligible_invoices(cls, owner_uid, business_date, sandbox=True, company_id=None):
        """Retorna facturas elegibles para RUI en una fecha fiscal específica.
        Elegible = Cobrada, includeInRui=True, ruiId vacío, consumidor final, no notas."""
        invoices = []
        if not firebase_initialized:
            return invoices
        try:
            coll = "sandbox_invoices" if sandbox else "invoices"
            business_prefix = str(business_date)[:10]
            docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll)\
                .where(filter=firestore.FieldFilter("status", "==", "Cobrada"))\
                .get()
            for doc in docs:
                data = doc.to_dict()
                inv_date = (data.get("date") or data.get("createdAt") or "")[:10]
                if inv_date != business_prefix:
                    continue
                if data.get("ruiId"):
                    continue
                if not data.get("includeInRui", True):
                    continue
                rnc = (data.get("clientRNC") or "").strip()
                client_id = data.get("clientId") or ""
                is_final = (not rnc or rnc == "000000000" or client_id == "default")
                if not is_final:
                    continue
                ecf = data.get("ecfType", "")
                if "Nota de Crédito" in ecf or "Nota de Débito" in ecf:
                    continue
                if data.get("isQuotation"):
                    continue
                invoices.append(data)
        except Exception as e:
            print(f"⚠️ Error al obtener facturas elegibles para RUI: {e}")
        return invoices

    @classmethod
    def get_fiscal_summary_document(cls, owner_uid, doc_id, sandbox=True, company_id=None):
        """Obtiene un documento de resumen fiscal (RUI) por ID."""
        if not firebase_initialized:
            return None
        try:
            coll = "sandbox_rui_summaries" if sandbox else "rui_summaries"
            doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll).document(doc_id).get()
            if doc.exists:
                data = doc.to_dict()
                data["id"] = doc.id
                return data
        except Exception as e:
            print(f"⚠️ Error al obtener documento RUI {doc_id}: {e}")
        return None

    @classmethod
    def get_fiscal_summary_documents(cls, owner_uid, sandbox=True, document_type=None, estado=None, business_date=None, date_from=None, date_to=None, limit_results=100, company_id=None):
        """Obtiene lista de documentos de resumen fiscal (RUI) con filtros opcionales."""
        results = []
        if not firebase_initialized:
            return results
        try:
            coll = "sandbox_rui_summaries" if sandbox else "rui_summaries"
            col_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll)
            query = col_ref.order_by("businessDate", direction=firestore.Query.DESCENDING).limit(limit_results)
            docs = query.get()
            for doc in docs:
                data = doc.to_dict()
                data["id"] = doc.id
                if document_type and data.get("documentType") != document_type:
                    continue
                if estado and data.get("estado") != estado:
                    continue
                if business_date:
                    bd = str(data.get("businessDate", ""))[:10]
                    if bd != str(business_date)[:10]:
                        continue
                if date_from and (data.get("businessDate") or "")[:10] < str(date_from)[:10]:
                    continue
                if date_to and (data.get("businessDate") or "")[:10] > str(date_to)[:10]:
                    continue
                results.append(data)
        except Exception as e:
            print(f"⚠️ Error al obtener documentos RUI: {e}")
        return results

    @classmethod
    def save_fiscal_summary_document(cls, owner_uid, doc_dict, sandbox=True, company_id=None):
        """Guarda o actualiza un documento de resumen fiscal (RUI).
        Usa ID determinista RUI_{ownerUID}_{businessDate} para unicidad transaccional."""
        doc_id = doc_dict.get("id")
        if not doc_id:
            business_date = str(doc_dict.get("businessDate", ""))[:10]
            doc_id = f"RUI_{owner_uid}_{business_date}"
            doc_dict["id"] = doc_id
        doc_dict["ownerUID"] = owner_uid
        if "createdAt" not in doc_dict or not doc_dict["createdAt"]:
            doc_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        doc_dict["updatedAt"] = datetime.now(timezone.utc).isoformat()
        if firebase_initialized:
            try:
                coll = "sandbox_rui_summaries" if sandbox else "rui_summaries"
                doc_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll).document(doc_id)
                doc_ref.set(doc_dict)
                return doc_dict
            except Exception as e:
                print(f"⚠️ Error al guardar documento RUI: {e}")
                return None
        return doc_dict

    @classmethod
    def cancel_fiscal_summary_document(cls, owner_uid, doc_id, cancelled_by, cancelled_by_email, cancel_reason, replacement_rui_id="", sandbox=True, company_id=None):
        """Anula un documento RUI con trazabilidad completa."""
        if not firebase_initialized:
            return None
        try:
            coll = "sandbox_rui_summaries" if sandbox else "rui_summaries"
            doc_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll).document(doc_id)
            doc = doc_ref.get()
            if not doc.exists:
                return None
            updates = {
                "estado": "ANULADO",
                "cancelledBy": cancelled_by,
                "cancelledByEmail": cancelled_by_email,
                "cancelledAt": datetime.now(timezone.utc).isoformat(),
                "cancelReason": cancel_reason,
                "updatedAt": datetime.now(timezone.utc).isoformat()
            }
            if replacement_rui_id:
                updates["replacementRuiId"] = replacement_rui_id
            doc_ref.update(updates)
            updates["id"] = doc_id
            return updates
        except Exception as e:
            print(f"⚠️ Error al anular documento RUI {doc_id}: {e}")
            return None

    @classmethod
    def mark_invoices_as_rui_included(cls, owner_uid, invoice_ids, rui_id, rui_ncf, sandbox=True, company_id=None):
        """Batch: marca facturas como incluidas en un RUI."""
        if not firebase_initialized or not invoice_ids:
            return False
        try:
            coll = "sandbox_invoices" if sandbox else "invoices"
            batch = db_firestore.batch()
            now = datetime.now(timezone.utc).isoformat()
            for inv_id in invoice_ids:
                ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll).document(inv_id)
                batch.update(ref, {
                    "ruiId": rui_id,
                    "ruiNcf": rui_ncf,
                    "includeInRui": False,
                    "ruiIncludedAt": now,
                    "updatedAt": now,
                })
            batch.commit()
            return True
        except Exception as e:
            print(f"⚠️ Error al marcar facturas como incluidas en RUI: {e}")
            return False

    @classmethod
    def release_invoices_from_rui(cls, owner_uid, rui_id, sandbox=True, company_id=None):
        """Libera facturas de un RUI anulado (resetea ruiId, ruiNcf)."""
        if not firebase_initialized:
            return False
        try:
            coll = "sandbox_invoices" if sandbox else "invoices"
            docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll)\
                .where(filter=firestore.FieldFilter("ruiId", "==", rui_id)).get()
            batch = db_firestore.batch()
            now = datetime.now(timezone.utc).isoformat()
            for doc in docs:
                ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll).document(doc.id)
                batch.update(ref, {
                    "ruiId": "",
                    "ruiNcf": "",
                    "includeInRui": True,
                    "ruiIncludedAt": "",
                    "updatedAt": now,
                })
            batch.commit()
            return True
        except Exception as e:
            print(f"⚠️ Error al liberar facturas de RUI {rui_id}: {e}")
            return False

    @classmethod
    def get_rui_invoice_count(cls, owner_uid, rui_id, sandbox=True, company_id=None):
        """Retorna la cantidad de facturas incluidas en un RUI."""
        if not firebase_initialized:
            return 0
        try:
            coll = "sandbox_invoices" if sandbox else "invoices"
            docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll)\
                .where(filter=firestore.FieldFilter("ruiId", "==", rui_id)).get()
            return len(docs)
        except Exception as e:
            print(f"⚠️ Error al contar facturas en RUI {rui_id}: {e}")
            return 0

    @classmethod
    def save_payment_promise(cls, owner_uid, promise_id, promise_dict, sandbox=True, company_id=None):
        """Guarda o actualiza una promesa de pago en Firestore."""
        promise_dict["id"] = promise_id
        promise_dict["ownerUID"] = owner_uid
        if "createdAt" not in promise_dict or not promise_dict["createdAt"]:
            promise_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        
        if firebase_initialized:
            try:
                coll_name = "sandbox_payment_promises" if sandbox else "payment_promises"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(promise_id).set(promise_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar promesa de pago: {e}")
        return promise_dict

    @classmethod
    def get_payment_promises(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna todas las promesas de pago del owner."""
        promises = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_payment_promises" if sandbox else "payment_promises"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    promises.append({
                        "id": doc.id,
                        "clientId": data.get("clientId", ""),
                        "clientName": data.get("clientName", ""),
                        "invoiceId": data.get("invoiceId", ""),
                        "invoiceNumber": data.get("invoiceNumber", ""),
                        "fechaPromesa": data.get("fechaPromesa", ""),
                        "montoPrometido": float(data.get("montoPrometido", 0.0)),
                        "estado": data.get("estado", "Pendiente"),
                        "notas": data.get("notas", ""),
                        "createdAt": data.get("createdAt", "")
                    })
                promises.sort(key=lambda x: x["fechaPromesa"] or "")
            except Exception as e:
                print(f"⚠️ Error al obtener promesas de pago: {e}")
        return promises

    # =========================================================================
    # GESTIÓN DE CONTRATOS (FACTURACIÓN RECURRENTE)
    # =========================================================================

    @classmethod
    def get_contract(cls, owner_uid, contract_id, sandbox=True, company_id=None):
        """Retorna un contrato específico por ID."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_contracts" if sandbox else "contracts"
                doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(contract_id).get()
                if doc.exists:
                    data = doc.to_dict()
                    data["id"] = doc.id
                    data["branchId"] = data.get("branchId", "default-sucursal-principal")
                    data["projectId"] = data.get("projectId")
                    return data
            except Exception as e:
                print(f"⚠️ Error al obtener contrato {contract_id}: {e}")
        return None

    @classmethod
    def get_contracts(cls, owner_uid, sandbox=True, branch_id=None, project_id=None, company_id=None):
        """Retorna todos los contratos registrados del owner."""
        contracts = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_contracts" if sandbox else "contracts"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    contracts.append({
                        "id": doc.id,
                        "branchId": data.get("branchId", "default-sucursal-principal"),
                        "projectId": data.get("projectId"),
                        "contractNumber": data.get("contractNumber", ""),
                        "clientId": data.get("clientId", ""),
                        "clientName": data.get("clientName", ""),
                        "clientRNC": data.get("clientRNC", ""),
                        "amount": float(data.get("amount", 0.0)),
                        "recurrenceInterval": data.get("recurrenceInterval", "mensual"),
                        "status": data.get("status", "Activo"),
                        "startDate": data.get("startDate", ""),
                        "endDate": data.get("endDate", ""),
                        "nextBillingDate": data.get("nextBillingDate", ""),
                        "notes": data.get("notes", ""),
                        "createdAt": data.get("createdAt", ""),
                        "updatedAt": data.get("updatedAt", "")
                    })
                contracts.sort(key=lambda x: x["contractNumber"] or "")
            except Exception as e:
                print(f"⚠️ Error al obtener contratos: {e}")
        if branch_id:
            contracts = [c for c in contracts if c.get("branchId") == branch_id]
        if project_id == '__no_project__':
            contracts = [c for c in contracts if not c.get("projectId")]
        elif project_id:
            contracts = [c for c in contracts if c.get("projectId") == project_id]
        return contracts

    @classmethod
    def save_contract(cls, owner_uid, contract_id, contract_dict, sandbox=True, company_id=None):
        """Guarda o actualiza un contrato en Firestore con versionado automático."""
        contract_dict["id"] = contract_id
        contract_dict["ownerUID"] = owner_uid
        contract_dict["branchId"] = contract_dict.get("branchId", "default-sucursal-principal")
        contract_dict["projectId"] = contract_dict.get("projectId", None)
        if "createdAt" not in contract_dict or not contract_dict["createdAt"]:
            contract_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        contract_dict["updatedAt"] = datetime.now(timezone.utc).isoformat()
        
        if firebase_initialized:
            try:
                coll_name = "sandbox_contracts" if sandbox else "contracts"
                doc_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(contract_id)
                
                existing = doc_ref.get()
                if existing.exists:
                    old_data = existing.to_dict()
                    if old_data.get("updatedAt") != contract_dict.get("updatedAt"):
                        version = old_data.get("version", 1)
                        contract_dict["version"] = version + 1
                        version_history = old_data.get("versionHistory", [])
                        old_snapshot = dict(old_data)
                        old_snapshot.pop("versionHistory", None)
                        version_history.append({
                            "version": version,
                            "archivedAt": datetime.now(timezone.utc).isoformat(),
                            "data": old_snapshot
                        })
                        contract_dict["versionHistory"] = version_history
                else:
                    if "version" not in contract_dict:
                        contract_dict["version"] = 1
                    if "versionHistory" not in contract_dict:
                        contract_dict["versionHistory"] = []
                
                doc_ref.set(contract_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar contrato: {e}")
        return contract_dict

    @classmethod
    def get_invoices_by_contract(cls, owner_uid, contract_id, sandbox=True, company_id=None):
        """Retorna todas las facturas generadas desde un contrato específico."""
        all_invoices = cls.get_invoices(owner_uid, sandbox=sandbox, company_id=company_id)
        return [
            inv for inv in all_invoices
            if str(inv.get('contractId') or inv.get('contract_id') or '').strip() == str(contract_id).strip()
        ]

    @classmethod
    def delete_contract(cls, owner_uid, contract_id, sandbox=True, company_id=None):
        """Elimina un contrato de Firestore."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_contracts" if sandbox else "contracts"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(contract_id).delete()
            except Exception as e:
                print(f"⚠️ Fallo al eliminar contrato: {e}")

    # =========================================================================
    # COMISIONES Y RENDIMIENTO
    # =========================================================================

    @classmethod
    def get_commission_settings(cls, owner_uid, company_id=None):
        """Retorna la configuración de comisiones de la empresa."""
        settings = {"percentage": 5.0, "payOn": "cobrada"}
        if firebase_initialized:
            try:
                doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config").document("commission_settings").get()
                if doc.exists:
                    data = doc.to_dict()
                    settings.update(data)
            except Exception as e:
                print(f"⚠️ Error al obtener configuración de comisiones: {e}")
        return settings

    @classmethod
    def save_commission_settings(cls, owner_uid, settings_dict, company_id=None):
        """Guarda la configuración de comisiones."""
        if firebase_initialized:
            try:
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config").document("commission_settings").set(settings_dict)
            except Exception as e:
                print(f"⚠️ Error al guardar configuración de comisiones: {e}")
        return settings_dict

    @classmethod
    def get_tax_rules(cls, owner_uid, company_id=None):
        """Retorna la configuración general de impuestos (ITBIS, ISC, ISR, retenciones, RST)."""
        from app.countries.do.tax_rules import DEFAULT_TAX_RULES
        rules = _deepcopy_dict(DEFAULT_TAX_RULES)
        if firebase_initialized:
            try:
                doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config").document("tax_rules").get()
                if doc.exists:
                    data = _restore_inf_values(doc.to_dict())
                    rules.update(data)
            except Exception as e:
                print(f"⚠️ Error al obtener tax_rules: {e}")
        return rules

    @classmethod
    def save_tax_rules(cls, owner_uid, rules_dict, company_id=None):
        """Guarda la configuración general de impuestos. Retorna (éxito, error_msg)."""
        if not firebase_initialized or db_firestore is None:
            return False, "Firebase no está inicializado"
        if not owner_uid:
            return False, "owner_uid vacío"
        try:
            rules_dict["updatedAt"] = datetime.now(timezone.utc).isoformat()
            safe = _sanitize_for_firestore(dict(rules_dict))
            print(f"🔧 db save_tax_rules: rst={safe.get('rst')}")
            _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config").document("tax_rules").set(safe)
            return True, "OK"
        except Exception as e:
            import traceback
            traceback.print_exc()
            return False, str(e)[:200]

    @classmethod
    def get_sales_goals(cls, owner_uid, company_id=None):
        """Retorna las metas de venta mensuales de la empresa."""
        goals = {"monthlyGoal": 500000.0}
        if firebase_initialized:
            try:
                doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config").document("sales_goals").get()
                if doc.exists:
                    data = doc.to_dict()
                    data["branchId"] = data.get("branchId", "default-sucursal-principal")
                    data["projectId"] = data.get("projectId")
                    goals.update(data)
            except Exception as e:
                print(f"⚠️ Error al obtener metas de venta: {e}")
        return goals

    @classmethod
    def save_sales_goals(cls, owner_uid, goals_dict, company_id=None):
        """Guarda las metas de venta de la empresa."""
        goals_dict["branchId"] = goals_dict.get("branchId", "default-sucursal-principal")
        goals_dict["projectId"] = goals_dict.get("projectId", None)
        if firebase_initialized:
            try:
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config").document("sales_goals").set(goals_dict)
            except Exception as e:
                print(f"⚠️ Error al guardar metas de venta: {e}")
        return goals_dict

    # =========================================================================
    # GESTIÓN DOCUMENTAL CENTRALIZADA POR CLIENTE
    # =========================================================================

    @classmethod
    def get_client_documents(cls, owner_uid, client_id, sandbox=True, company_id=None):
        """Obtiene el historial documental de un cliente."""
        docs_list = []
        seen_ids = set()
        if firebase_initialized:
            try:
                def _collect(coll_name):
                    docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(client_id).collection("documents").get()
                    for doc in docs:
                        if doc.id in seen_ids:
                            continue
                        seen_ids.add(doc.id)
                        data = doc.to_dict()
                        docs_list.append({
                            "id": doc.id,
                            "documentType": data.get("documentType", "Contrato Legal"),
                            "name": data.get("name", ""),
                            "url": data.get("url", ""),
                            "uploadedBy": data.get("uploadedBy", "Sistema"),
                            "createdAt": data.get("createdAt", ""),
                            "notes": data.get("notes", "")
                        })

                _collect(_client_coll_name(sandbox))
                _collect(_client_legacy_coll_name(sandbox))

                docs_list.sort(key=lambda x: x["createdAt"] or "", reverse=True)
            except Exception as e:
                print(f"⚠️ Error al obtener documentos del cliente: {e}")
        return docs_list

    @classmethod
    def save_client_document(cls, owner_uid, client_id, doc_id, doc_dict, sandbox=True, company_id=None):
        """Guarda un documento clasificado para un cliente."""
        doc_dict["id"] = doc_id
        if "createdAt" not in doc_dict or not doc_dict["createdAt"]:
            doc_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        
        if firebase_initialized:
            try:
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_coll_name(sandbox)).document(client_id).collection("documents").document(doc_id).set(doc_dict)
            except Exception as e:
                print(f"⚠️ Fallo al respaldar documento de cliente: {e}")
        return doc_dict

    @classmethod
    def delete_client_document(cls, owner_uid, client_id, doc_id, sandbox=True, company_id=None):
        """Elimina un documento del cliente."""
        if firebase_initialized:
            try:
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_coll_name(sandbox)).document(client_id).collection("documents").document(doc_id).delete()
                legacy = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=_client_legacy_coll_name(sandbox))
                if legacy is not None:
                    legacy.document(client_id).collection("documents").document(doc_id).delete()
            except Exception as e:
                print(f"⚠️ Fallo al borrar documento de cliente de Firestore: {e}")

    @classmethod
    def get_associated_companies(cls, uid):
        """Retorna una lista de todas las empresas asociadas al usuario (UID)."""
        return _cached_associated_companies(uid)

    @classmethod
    def get_invoice_comments(cls, owner_uid, invoice_id, sandbox=True, company_id=None):
        """Retorna la lista de comentarios de una factura, ordenados por fecha de creación descendente."""
        comments = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_invoices" if sandbox else "invoices"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(invoice_id).collection("comments").get()
                for doc in docs:
                    data = doc.to_dict()
                    comments.append({
                        "id": doc.id,
                        "content": data.get("content", ""),
                        "createdBy": data.get("createdBy", ""),
                        "createdByName": data.get("createdByName", ""),
                        "createdByUid": data.get("createdByUid", ""),
                        "createdAt": serialize_field(data.get("createdAt")),
                        "attachmentUrl": data.get("attachmentUrl", ""),
                        "attachmentName": data.get("attachmentName", ""),
                        "edited": bool(data.get("edited", False)),
                        "editedAt": serialize_field(data.get("editedAt")),
                        "visibleToClient": bool(data.get("visibleToClient", False))
                    })
                comments.sort(key=lambda x: x["createdAt"] or "", reverse=True)
            except Exception as e:
                print(f"⚠️ Error al obtener comentarios de factura desde Firestore: {e}")
        return comments

    @classmethod
    def save_invoice_comment(cls, owner_uid, invoice_id, comment_id, comment_dict, sandbox=True, company_id=None):
        """Guarda o actualiza un comentario de factura en Firestore."""
        comment_dict["id"] = comment_id
        if "createdAt" not in comment_dict or not comment_dict["createdAt"]:
            comment_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        
        comment_dict["createdAt"] = serialize_field(comment_dict.get("createdAt"))
        if comment_dict.get("editedAt"):
            comment_dict["editedAt"] = serialize_field(comment_dict.get("editedAt"))

        if firebase_initialized:
            try:
                coll_name = "sandbox_invoices" if sandbox else "invoices"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(invoice_id).collection("comments").document(comment_id).set(comment_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar comentario de factura en Firestore: {e}")
        return comment_dict

    @classmethod
    def delete_invoice_comment(cls, owner_uid, invoice_id, comment_id, sandbox=True, company_id=None):
        """Elimina un comentario de factura en Firestore."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_invoices" if sandbox else "invoices"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(invoice_id).collection("comments").document(comment_id).delete()
            except Exception as e:
                print(f"⚠️ Fallo al borrar comentario de factura de Firestore: {e}")

    @classmethod
    def create_user_notification(cls, user_uid, notification_dict):
        """Crea una notificación para un usuario en Firestore."""
        if firebase_initialized:
            try:
                notif_id = notification_dict.get("id") or str(uuid.uuid4())
                notification_dict["id"] = notif_id
                if "createdAt" not in notification_dict:
                    notification_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
                notification_dict["read"] = False
                
                db_firestore.collection("users").document(user_uid).collection("notifications").document(notif_id).set(notification_dict)
                cache.delete_memoized(_cached_user_notifications, user_uid)
                return True
            except Exception as e:
                print(f"⚠️ Fallo al guardar notificación de usuario en Firestore: {e}")
        return False

    @classmethod
    def get_user_notifications(cls, user_uid, limit=10, sandbox=None):
        """Obtiene las últimas notificaciones del usuario de Firestore.

        Si se especifica `sandbox` (bool), solo retorna las notificaciones de ese
        entorno. Las notificaciones sin campo `sandbox` se infieren desde su link
        (?sandbox=true/false); si tampoco tienen dato, se tratan como sandbox.
        """
        import copy
        notifications = copy.deepcopy(_cached_user_notifications(user_uid, limit))
        if sandbox is None:
            return notifications
        sandbox = bool(sandbox)
        return [n for n in notifications if cls._notification_matches_sandbox(n, sandbox)]

    @staticmethod
    def _notification_matches_sandbox(notification, sandbox):
        """Determina si una notificación pertenece al entorno `sandbox` dado."""
        if "sandbox" in notification and notification["sandbox"] is not None:
            return bool(notification["sandbox"]) == sandbox
        for key in ("link", "documentUrl"):
            value = notification.get(key) or ""
            if "sandbox=" in value:
                try:
                    from urllib.parse import urlparse, parse_qs
                    params = parse_qs(urlparse(value).query)
                    vals = params.get("sandbox")
                    if vals:
                        return (vals[0].lower() == "true") == sandbox
                except Exception:
                    pass
        return sandbox is True

    @classmethod
    def mark_user_notifications_read(cls, user_uid):
        """Marca todas las notificaciones pendientes del usuario como leídas."""
        if firebase_initialized:
            try:
                # Obtener notificaciones unread
                docs = db_firestore.collection("users").document(user_uid).collection("notifications").where(filter=firestore.FieldFilter("read", "==", False)).get()
                batch = db_firestore.batch()
                for doc in docs:
                    batch.update(doc.reference, {"read": True})
                batch.commit()
                cache.delete_memoized(_cached_user_notifications, user_uid)
                return True
            except Exception as e:
                print(f"⚠️ Fallo al marcar notificaciones como leídas en Firestore: {e}")
        return False

    @classmethod
    def get_crm_contacts(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna los compromisos CRM agendados para hoy o clientes con cuentas por cobrar."""
        import copy
        try:
            from app.services.crm_service import CRMService
            return copy.deepcopy(CRMService.get_global_commitments(owner_uid, sandbox=sandbox, company_id=company_id))
        except Exception as e:
            print(f"⚠️ Error al obtener compromisos desde CRMService, usando fallback legacy: {e}")
            return copy.deepcopy(_cached_crm_contacts(owner_uid, sandbox))

    @classmethod
    def get_plan(cls, plan_id, plan_version=0):
        """Retorna los datos de un plan (cacheado con invalidación por plan_version)."""
        import copy
        p = _cached_plan(plan_id, plan_version=plan_version)
        return copy.deepcopy(p) if p else None

    @classmethod
    def get_visible_plans(cls):
        """Retorna todos los planes visibles en landing (no custom)."""
        plans = []
        if firebase_initialized:
            try:
                docs = db_firestore.collection('plans').stream()
                for doc in docs:
                    data = doc.to_dict()
                    if data.get('visible_on_landing', True) and not data.get('is_custom', False):
                        data['id'] = doc.id
                        plans.append(data)
                plans.sort(key=lambda p: p.get('monthlyPrice', 0))
            except Exception as e:
                print(f"⚠️ Error al obtener planes visibles: {e}")
        return plans

    @classmethod
    def get_resource_comments(cls, owner_uid, resource_type, resource_id, sandbox=True, company_id=None):
        """Retorna la lista de comentarios de cualquier recurso, ordenados por fecha descendente."""
        comments = []
        if firebase_initialized:
            try:
                coll_map = {
                    "invoices": "sandbox_invoices" if sandbox else "invoices",
                    "shifts": "sandbox_cash_shifts" if sandbox else "cash_shifts",
                    "expenses": "sandbox_expenses" if sandbox else "expenses",
                    "contracts": "sandbox_contracts" if sandbox else "contracts",
                    "purchase_orders": "sandbox_purchase_orders" if sandbox else "purchase_orders",
                    "authorizations": "sandbox_hr_authorization_requests" if sandbox else "hr_authorization_requests",
                    "mass_actions": "sandbox_mass_actions" if sandbox else "mass_actions"
                }
                coll_name = coll_map.get(resource_type)
                if not coll_name:
                    return []
                    
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(resource_id).collection("comments").get()
                for doc in docs:
                    data = doc.to_dict()
                    comments.append({
                        "id": doc.id,
                        "content": data.get("content", ""),
                        "createdBy": data.get("createdBy", ""),
                        "createdByName": data.get("createdByName", ""),
                        "createdByUid": data.get("createdByUid", ""),
                        "createdAt": serialize_field(data.get("createdAt")),
                        "attachmentUrl": data.get("attachmentUrl", ""),
                        "attachmentName": data.get("attachmentName", ""),
                        "edited": bool(data.get("edited", False)),
                        "editedAt": serialize_field(data.get("editedAt")),
                        "reactions": data.get("reactions", {}),
                        "visibleToClient": bool(data.get("visibleToClient", False))
                    })
                comments.sort(key=lambda x: x["createdAt"] or "", reverse=True)
            except Exception as e:
                print(f"⚠️ Error al obtener comentarios de {resource_type} desde Firestore: {e}")
        return comments

    @classmethod
    def save_resource_comment(cls, owner_uid, resource_type, resource_id, comment_id, comment_dict, sandbox=True, company_id=None):
        """Guarda o actualiza un comentario de cualquier recurso en Firestore."""
        comment_dict["id"] = comment_id
        if "createdAt" not in comment_dict or not comment_dict["createdAt"]:
            comment_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        
        comment_dict["createdAt"] = serialize_field(comment_dict.get("createdAt"))
        if comment_dict.get("editedAt"):
            comment_dict["editedAt"] = serialize_field(comment_dict.get("editedAt"))

        if firebase_initialized:
            try:
                coll_map = {
                    "invoices": "sandbox_invoices" if sandbox else "invoices",
                    "shifts": "sandbox_cash_shifts" if sandbox else "cash_shifts",
                    "expenses": "sandbox_expenses" if sandbox else "expenses",
                    "contracts": "sandbox_contracts" if sandbox else "contracts",
                    "purchase_orders": "sandbox_purchase_orders" if sandbox else "purchase_orders",
                    "authorizations": "sandbox_hr_authorization_requests" if sandbox else "hr_authorization_requests",
                    "mass_actions": "sandbox_mass_actions" if sandbox else "mass_actions"
                }
                coll_name = coll_map.get(resource_type)
                if coll_name:
                    _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(resource_id).collection("comments").document(comment_id).set(comment_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar comentario de {resource_type} en Firestore: {e}")
        return comment_dict

    @classmethod
    def toggle_comment_reaction(cls, owner_uid, resource_type, resource_id, comment_id, user_uid, emoji, sandbox=True, company_id=None):
        """Alterna una reacción en un comentario."""
        if firebase_initialized:
            try:
                coll_map = {
                    "invoices": "sandbox_invoices" if sandbox else "invoices",
                    "shifts": "sandbox_cash_shifts" if sandbox else "cash_shifts",
                    "expenses": "sandbox_expenses" if sandbox else "expenses",
                    "contracts": "sandbox_contracts" if sandbox else "contracts",
                    "purchase_orders": "sandbox_purchase_orders" if sandbox else "purchase_orders",
                    "authorizations": "sandbox_hr_authorization_requests" if sandbox else "hr_authorization_requests",
                    "mass_actions": "sandbox_mass_actions" if sandbox else "mass_actions"
                }
                coll_name = coll_map.get(resource_type)
                if coll_name:
                    doc_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(resource_id).collection("comments").document(comment_id)
                    
                    # Usar una transacción simple de lectura y escritura ya que arrayRemove y arrayUnion para diccionarios
                    # anidados puede ser verboso si no sabemos si el campo existe.
                    # Primero leemos:
                    doc = doc_ref.get()
                    if doc.exists:
                        data = doc.to_dict()
                        reactions = data.get("reactions", {})
                        if emoji not in reactions:
                            reactions[emoji] = []
                            
                        # Alternar el usuario
                        if user_uid in reactions[emoji]:
                            reactions[emoji].remove(user_uid)
                            # Si queda vacío, podríamos eliminar la llave, pero lo dejamos por consistencia
                        else:
                            reactions[emoji].append(user_uid)
                            
                        # Guardar de vuelta
                        doc_ref.update({"reactions": reactions})
                        return {"success": True, "reactions": reactions}
            except Exception as e:
                print(f"⚠️ Fallo al actualizar reacción de {resource_type} en Firestore: {e}")
        return {"success": False}

    @classmethod
    def delete_resource_comment(cls, owner_uid, resource_type, resource_id, comment_id, sandbox=True, company_id=None):
        """Elimina un comentario de cualquier recurso en Firestore."""
        if firebase_initialized:
            try:
                coll_map = {
                    "invoices": "sandbox_invoices" if sandbox else "invoices",
                    "shifts": "sandbox_cash_shifts" if sandbox else "cash_shifts",
                    "expenses": "sandbox_expenses" if sandbox else "expenses",
                    "contracts": "sandbox_contracts" if sandbox else "contracts",
                    "purchase_orders": "sandbox_purchase_orders" if sandbox else "purchase_orders",
                    "authorizations": "sandbox_hr_authorization_requests" if sandbox else "hr_authorization_requests",
                    "mass_actions": "sandbox_mass_actions" if sandbox else "mass_actions"
                }
                coll_name = coll_map.get(resource_type)
                if coll_name:
                    _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(resource_id).collection("comments").document(comment_id).delete()
            except Exception as e:
                print(f"⚠️ Fallo al borrar comentario de {resource_type} de Firestore: {e}")

    # =========================================================================
    # GESTIÓN DE BANCOS (BANK ACCOUNTS)
    # =========================================================================

    @classmethod
    def get_bank_accounts(cls, owner_uid, sandbox=True, branch_id=None, project_id=None, company_id=None):
        """Retorna la lista de cuentas bancarias, efectivo y tarjetas."""

        accounts = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_accounts" if sandbox else "bank_accounts"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    accounts.append({
                        "id": doc.id,
                        "branchId": data.get("branchId", "default-sucursal-principal"),
                        "projectId": data.get("projectId"),
                        "name": data.get("name", ""),
                        "type": data.get("type", "banco"),
                        "accountNumber": data.get("accountNumber", ""),
                        "initialBalance": float(data.get("initialBalance", 0.0)),
                        "balanceDate": data.get("balanceDate", ""),
                        "currentBalance": float(data.get("currentBalance", 0.0)),
                        "statementBalance": float(data.get("statementBalance", 0.0)) if data.get("statementBalance") is not None else None,
                        "reconciledBalance": float(data.get("reconciledBalance", 0.0)),
                        "creditLimit": float(data.get("creditLimit", 0.0)),
                        "description": data.get("description", ""),
                        "accountingAccountId": data.get("accountingAccountId", ""),
                        "isDefaultIncome": bool(data.get("isDefaultIncome", False)),
                        "createdAt": serialize_field(data.get("createdAt")),
                        "updatedAt": serialize_field(data.get("updatedAt"))
                    })
                accounts.sort(key=lambda x: x["name"].lower())
            except Exception as e:
                print(f"⚠️ Error al obtener cuentas bancarias desde Firestore: {e}")
        if branch_id:
            accounts = [c for c in accounts if c.get("branchId") == branch_id]
        if project_id == '__no_project__':
            accounts = [c for c in accounts if not c.get("projectId")]
        elif project_id:
            accounts = [c for c in accounts if c.get("projectId") == project_id]
        return accounts

    @classmethod

    def get_bank_account(cls, owner_uid, account_id, sandbox=True, company_id=None):
        """Retorna una cuenta bancaria por ID."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_accounts" if sandbox else "bank_accounts"
                doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(account_id).get()
                if doc.exists:
                    data = doc.to_dict()
                    return {
                        "id": doc.id,
                        "branchId": data.get("branchId", "default-sucursal-principal"),
                        "projectId": data.get("projectId"),
                        "name": data.get("name", ""),
                        "type": data.get("type", "banco"),
                        "accountNumber": data.get("accountNumber", ""),
                        "initialBalance": float(data.get("initialBalance", 0.0)),
                        "balanceDate": data.get("balanceDate", ""),
                        "currentBalance": float(data.get("currentBalance", 0.0)),
                        "statementBalance": float(data.get("statementBalance", 0.0)) if data.get("statementBalance") is not None else None,
                        "reconciledBalance": float(data.get("reconciledBalance", 0.0)),
                        "creditLimit": float(data.get("creditLimit", 0.0)),
                        "description": data.get("description", ""),
                        "accountingAccountId": data.get("accountingAccountId", ""),
                        "isDefaultIncome": bool(data.get("isDefaultIncome", False)),
                        "createdAt": serialize_field(data.get("createdAt")),
                        "updatedAt": serialize_field(data.get("updatedAt"))
                    }
            except Exception as e:
                print(f"⚠️ Error al obtener cuenta bancaria desde Firestore: {e}")
        return None

    @classmethod

    def save_bank_account(cls, owner_uid, account_id, account_dict, sandbox=True, company_id=None):
        """Guarda o actualiza una cuenta bancaria en Firestore."""
        account_dict["id"] = account_id
        account_dict["ownerUID"] = owner_uid
        account_dict["branchId"] = account_dict.get("branchId", "default-sucursal-principal")
        account_dict["projectId"] = account_dict.get("projectId", None)
        if "createdAt" not in account_dict or not account_dict["createdAt"]:
            account_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        account_dict["updatedAt"] = datetime.now(timezone.utc).isoformat()
        account_dict["name"] = account_dict.get("name", "")
        account_dict["type"] = account_dict.get("type", "banco")
        account_dict["accountNumber"] = account_dict.get("accountNumber", "")
        account_dict["initialBalance"] = float(account_dict.get("initialBalance", 0.0))
        account_dict["balanceDate"] = account_dict.get("balanceDate", "")
        account_dict["currentBalance"] = float(account_dict.get("currentBalance", account_dict["initialBalance"]))
        account_dict["creditLimit"] = float(account_dict.get("creditLimit", 0.0))
        account_dict["description"] = account_dict.get("description", "")
        account_dict["accountingAccountId"] = account_dict.get("accountingAccountId", "")
        account_dict["isDefaultIncome"] = bool(account_dict.get("isDefaultIncome", False))
        account_dict["createdAt"] = serialize_field(account_dict["createdAt"])
        account_dict["updatedAt"] = serialize_field(account_dict["updatedAt"])

        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_accounts" if sandbox else "bank_accounts"
                if account_dict["isDefaultIncome"]:
                    existing_accounts = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                    for existing_doc in existing_accounts:
                        if existing_doc.id != account_id and existing_doc.to_dict().get("isDefaultIncome", False):
                            existing_doc.reference.update({"isDefaultIncome": False, "updatedAt": datetime.now(timezone.utc).isoformat()})
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(account_id).set(account_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar cuenta bancaria en Firestore: {e}")
        return account_dict

    @classmethod
    def ensure_default_bank_account(cls, owner_uid, company_id, sandbox=True):
        """Returns the system fallback account, creating it once per company/environment."""
        if not company_id:
            return None
        accounts = cls.get_bank_accounts(owner_uid, sandbox=sandbox, company_id=company_id)
        existing = next((account for account in accounts if account.get("isSystemDefault")), None)
        if existing:
            return existing
        account_id = f"system-default-{('sandbox' if sandbox else 'production')}"
        account = {
            "name": "Cuenta predeterminada",
            "type": "efectivo",
            "accountNumber": "",
            "initialBalance": 0.0,
            "currentBalance": 0.0,
            "description": "Cuenta interna para ingresos y egresos sin cuenta seleccionada.",
            "isSystemDefault": True,
            "isDefaultIncome": True,
            "isDefaultExpense": True,
        }
        cls.save_bank_account(owner_uid, account_id, account, sandbox=sandbox, company_id=company_id)
        return cls.get_bank_account(owner_uid, account_id, sandbox=sandbox, company_id=company_id) or {"id": account_id, **account}

    @classmethod

    def delete_bank_account(cls, owner_uid, account_id, sandbox=True, company_id=None):
        """Elimina una cuenta bancaria de Firestore."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_accounts" if sandbox else "bank_accounts"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(account_id).delete()
            except Exception as e:
                print(f"⚠️ Fallo al borrar cuenta bancaria de Firestore: {e}")

    @classmethod
    def save_bank_adjustment(cls, owner_uid, account_id, amount, reason, sandbox=True, company_id=None, registered_by=""):
        """Registra un ajuste auditable y actualiza el saldo de la cuenta."""
        amount = float(amount)
        reason = str(reason or "").strip()
        if not company_id or not reason or amount == 0:
            raise ValueError("empresa, motivo y monto distinto de cero son obligatorios")
        account = cls.get_bank_account(owner_uid, account_id, sandbox=sandbox, company_id=company_id)
        if not account:
            raise ValueError("cuenta bancaria no encontrada")
        adjustment_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        adjustment = {
            "id": adjustment_id, "accountId": account_id, "amount": amount,
            "reason": reason, "registeredBy": registered_by, "createdAt": now,
            "ownerUID": owner_uid, "companyId": company_id,
        }
        coll_name = "sandbox_bank_adjustments" if sandbox else "bank_adjustments"
        _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(adjustment_id).set(adjustment)
        cls.save_bank_movement(owner_uid, account_id, amount, "adjustment", "bank_adjustment", adjustment_id, reason, sandbox=sandbox, company_id=company_id, registered_by=registered_by)
        cls.save_bank_account(owner_uid, account_id, {**account, "currentBalance": account["currentBalance"] + amount}, sandbox=sandbox, company_id=company_id)
        return adjustment

    @classmethod
    def save_bank_movement(cls, owner_uid, account_id, amount, movement_type, source_type, source_id, description="", sandbox=True, company_id=None, registered_by=""):
        """Registra un movimiento bancario idempotente para nuevas operaciones."""
        if not company_id or not account_id or not source_type or not source_id:
            raise ValueError("empresa, cuenta y origen son obligatorios")
        movement_id = hashlib.sha256(f"{account_id}:{source_type}:{source_id}".encode()).hexdigest()
        coll_name = "sandbox_bank_movements" if sandbox else "bank_movements"
        ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(movement_id)
        if ref.get().exists:
            return ref.get().to_dict()
        movement = {
            "id": movement_id, "accountId": account_id, "amount": float(amount),
            "type": movement_type, "sourceType": source_type, "sourceId": source_id,
            "description": description, "registeredBy": registered_by,
            "createdAt": datetime.now(timezone.utc).isoformat(), "ownerUID": owner_uid,
            "companyId": company_id,
        }
        ref.set(movement)
        return movement

    @classmethod
    def get_bank_movements(cls, owner_uid, account_id, sandbox=True, company_id=None):
        coll_name = "sandbox_bank_movements" if sandbox else "bank_movements"
        try:
            docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).where(filter=firestore.FieldFilter("accountId", "==", account_id)).stream()
            return sorted([doc.to_dict() for doc in docs], key=lambda row: row.get("createdAt", ""), reverse=True)
        except Exception as exc:
            print(f"⚠️ Error al obtener movimientos bancarios: {exc}")
            return []

    @classmethod
    def get_bank_adjustments(cls, owner_uid, account_id, sandbox=True, company_id=None):
        coll_name = "sandbox_bank_adjustments" if sandbox else "bank_adjustments"
        try:
            docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).where(
                filter=firestore.FieldFilter("accountId", "==", account_id)
            ).stream()
            rows = [doc.to_dict() for doc in docs]
            return sorted(rows, key=lambda row: row.get("createdAt", ""), reverse=True)
        except Exception as exc:
            print(f"⚠️ Error al obtener ajustes bancarios: {exc}")
            return []

    # =========================================================================
    # ENTIDADES BANCARIAS (CATÁLOGO DE BANCOS)
    # =========================================================================

    @classmethod
    def get_bank_entities(cls, owner_uid, sandbox=True, company_id=None):
        entities = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_entities" if sandbox else "bank_entities"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    entities.append({
                        "id": doc.id,
                        "name": data.get("name", ""),
                        "bpd_code": data.get("bpd_code", ""),
                        "digi_ver": data.get("digi_ver", "0"),
                        "contract_code": data.get("contract_code", ""),
                        "bpd_service_type": data.get("bpd_service_type", "01"),
                        "active": data.get("active", True),
                        "createdAt": serialize_field(data.get("createdAt")),
                        "updatedAt": serialize_field(data.get("updatedAt")),
                    })
                entities.sort(key=lambda x: x["name"].lower())
            except Exception as e:
                print(f"⚠️ Error al obtener entidades bancarias desde Firestore: {e}")
        return entities

    @classmethod
    def get_bank_entity(cls, owner_uid, entity_id, sandbox=True, company_id=None):
        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_entities" if sandbox else "bank_entities"
                doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(entity_id).get()
                if doc.exists:
                    data = doc.to_dict()
                    return {
                        "id": doc.id,
                        "name": data.get("name", ""),
                        "bpd_code": data.get("bpd_code", ""),
                        "digi_ver": data.get("digi_ver", "0"),
                        "contract_code": data.get("contract_code", ""),
                        "bpd_service_type": data.get("bpd_service_type", "01"),
                        "active": data.get("active", True),
                        "createdAt": serialize_field(data.get("createdAt")),
                        "updatedAt": serialize_field(data.get("updatedAt")),
                    }
            except Exception as e:
                print(f"⚠️ Error al obtener entidad bancaria desde Firestore: {e}")
        return None

    @classmethod
    def get_bank_entity_by_name(cls, owner_uid, name, sandbox=True, company_id=None):
        name_lower = name.lower().strip()
        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_entities" if sandbox else "bank_entities"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).where(filter=firestore.FieldFilter("name", "==", name)).get()
                for doc in docs:
                    data = doc.to_dict()
                    return {
                        "id": doc.id,
                        "name": data.get("name", ""),
                        "bpd_code": data.get("bpd_code", ""),
                        "digi_ver": data.get("digi_ver", "0"),
                        "contract_code": data.get("contract_code", ""),
                        "bpd_service_type": data.get("bpd_service_type", "01"),
                        "active": data.get("active", True),
                        "createdAt": serialize_field(data.get("createdAt")),
                        "updatedAt": serialize_field(data.get("updatedAt")),
                    }
            except Exception as e:
                print(f"⚠️ Error al buscar entidad bancaria por nombre: {e}")
        return None

    @classmethod
    def save_bank_entity(cls, owner_uid, entity_id, entity_dict, sandbox=True, company_id=None):
        entity_dict["id"] = entity_id
        entity_dict["ownerUID"] = owner_uid
        if "createdAt" not in entity_dict or not entity_dict.get("createdAt"):
            entity_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        entity_dict["updatedAt"] = datetime.now(timezone.utc).isoformat()
        entity_dict["name"] = entity_dict.get("name", "").strip()
        entity_dict["bpd_code"] = entity_dict.get("bpd_code", "").strip()
        entity_dict["digi_ver"] = entity_dict.get("digi_ver", "0").strip()
        entity_dict["contract_code"] = entity_dict.get("contract_code", "").strip()
        entity_dict["bpd_service_type"] = entity_dict.get("bpd_service_type", "01").strip()
        entity_dict["active"] = bool(entity_dict.get("active", True))
        entity_dict["createdAt"] = serialize_field(entity_dict["createdAt"])
        entity_dict["updatedAt"] = serialize_field(entity_dict["updatedAt"])
        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_entities" if sandbox else "bank_entities"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(entity_id).set(entity_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar entidad bancaria en Firestore: {e}")
        return entity_dict

    @classmethod
    def delete_bank_entity(cls, owner_uid, entity_id, sandbox=True, company_id=None):
        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_entities" if sandbox else "bank_entities"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(entity_id).delete()
            except Exception as e:
                print(f"⚠️ Fallo al borrar entidad bancaria de Firestore: {e}")

    # =========================================================================
    # TRANSFERENCIAS ENTRE CUENTAS (BANK TRANSFERS)
    # =========================================================================

    @classmethod
    def get_bank_transfers(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna la lista de transferencias entre cuentas."""
        transfers = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_transfers" if sandbox else "bank_transfers"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).order_by("date", direction=firestore.Query.DESCENDING).get()
                for doc in docs:
                    data = doc.to_dict()
                    transfers.append({
                        "id": doc.id,
                        "fromAccountId": data.get("fromAccountId", ""),
                        "toAccountId": data.get("toAccountId", ""),
                        "amount": float(data.get("amount", 0.0)),
                        "date": data.get("date", ""),
                        "description": data.get("description", ""),
                        "incomeNumbering": data.get("incomeNumbering", ""),
                        "expenseNumbering": data.get("expenseNumbering", ""),
                        "createdAt": serialize_field(data.get("createdAt"))
                    })
            except Exception as e:
                print(f"⚠️ Error al obtener transferencias desde Firestore: {e}")
        return transfers

    @classmethod
    def save_bank_transfer(cls, owner_uid, transfer_id, transfer_dict, sandbox=True, company_id=None):
        """Guarda una transferencia y ajusta los balances de las cuentas."""
        transfer_dict["id"] = transfer_id
        transfer_dict["ownerUID"] = owner_uid
        if "createdAt" not in transfer_dict or not transfer_dict["createdAt"]:
            transfer_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        transfer_dict["amount"] = float(transfer_dict.get("amount", 0.0))
        transfer_dict["date"] = transfer_dict.get("date", "")
        transfer_dict["description"] = transfer_dict.get("description", "")
        transfer_dict["incomeNumbering"] = transfer_dict.get("incomeNumbering", "")
        transfer_dict["expenseNumbering"] = transfer_dict.get("expenseNumbering", "")

        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_transfers" if sandbox else "bank_transfers"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(transfer_id).set(transfer_dict)

                # Ajustar balances de cuentas origen y destino
                from_account = cls.get_bank_account(owner_uid, transfer_dict["fromAccountId"], sandbox=sandbox, company_id=company_id)
                to_account = cls.get_bank_account(owner_uid, transfer_dict["toAccountId"], sandbox=sandbox, company_id=company_id)
                if from_account:
                    cls.save_bank_account(owner_uid, transfer_dict["fromAccountId"], {
                        **from_account,
                        "currentBalance": from_account["currentBalance"] - transfer_dict["amount"]
                    }, sandbox=sandbox, company_id=company_id)
                if to_account:
                    cls.save_bank_account(owner_uid, transfer_dict["toAccountId"], {
                        **to_account,
                        "currentBalance": to_account["currentBalance"] + transfer_dict["amount"]
                    }, sandbox=sandbox, company_id=company_id)
                cls.save_bank_movement(owner_uid, transfer_dict["fromAccountId"], -transfer_dict["amount"], "transfer_out", "bank_transfer", transfer_id, transfer_dict.get("description", "Transferencia"), sandbox=sandbox, company_id=company_id)
                cls.save_bank_movement(owner_uid, transfer_dict["toAccountId"], transfer_dict["amount"], "transfer_in", "bank_transfer", transfer_id, transfer_dict.get("description", "Transferencia"), sandbox=sandbox, company_id=company_id)
            except Exception as e:
                print(f"⚠️ Fallo al guardar transferencia en Firestore: {e}")
        return transfer_dict

    @classmethod
    def get_bank_summary(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna resumen de saldos: bancos+efectivo, deuda tarjetas, saldo total."""
        accounts = cls.get_bank_accounts(owner_uid, sandbox=sandbox, company_id=company_id)
        bank_cash_balance = 0.0
        credit_debt = 0.0
        for acc in accounts:
            if acc["type"] in ("banco", "efectivo"):
                bank_cash_balance += acc["currentBalance"]
            elif acc["type"] == "tarjeta":
                credit_debt += abs(acc["currentBalance"]) if acc["currentBalance"] < 0 else acc["currentBalance"]
        return {
            "bankCashBalance": round(bank_cash_balance, 2),
            "creditDebt": round(credit_debt, 2),
            "totalBalance": round(bank_cash_balance - credit_debt, 2)
        }

    # =========================================================================
    # CONCILIACIÓN BANCARIA (BANK RECONCILIATIONS)
    # =========================================================================

    @classmethod
    def get_reconciliations(cls, owner_uid, sandbox=True, company_id=None):
        """Retorna la lista de conciliaciones bancarias."""
        reconciliations = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_reconciliations" if sandbox else "bank_reconciliations"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).order_by("createdAt", direction=firestore.Query.DESCENDING).get()
                for doc in docs:
                    data = doc.to_dict()
                    reconciliations.append({
                        "id": doc.id,
                        "accountId": data.get("accountId", ""),
                        "accountName": data.get("accountName", ""),
                        "startDate": data.get("startDate", ""),
                        "endDate": data.get("endDate", ""),
                        "startBalance": float(data.get("startBalance", 0.0)),
                        "endBalance": float(data.get("endBalance", 0.0)),
                        "calculatedBalance": float(data.get("calculatedBalance", 0.0)),
                        "difference": float(data.get("difference", 0.0)),
                        "status": data.get("status", "pendiente"),
                        "transactionCount": int(data.get("transactionCount", 0)),
                        "reconciledCount": int(data.get("reconciledCount", 0)),
                        "createdAt": serialize_field(data.get("createdAt")),
                        "updatedAt": serialize_field(data.get("updatedAt"))
                    })
            except Exception as e:
                print(f"⚠️ Error al obtener conciliaciones desde Firestore: {e}")
        return reconciliations

    @classmethod
    def get_reconciliation(cls, owner_uid, recon_id, sandbox=True, company_id=None):
        """Retorna una conciliación completa con sus transacciones."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_reconciliations" if sandbox else "bank_reconciliations"
                doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(recon_id).get()
                if doc.exists:
                    data = doc.to_dict()
                    return {
                        "id": doc.id,
                        "accountId": data.get("accountId", ""),
                        "accountName": data.get("accountName", ""),
                        "startDate": data.get("startDate", ""),
                        "endDate": data.get("endDate", ""),
                        "startBalance": float(data.get("startBalance", 0.0)),
                        "endBalance": float(data.get("endBalance", 0.0)),
                        "calculatedBalance": float(data.get("calculatedBalance", 0.0)),
                        "difference": float(data.get("difference", 0.0)),
                        "status": data.get("status", "pendiente"),
                        "transactions": data.get("transactions", []),
                        "transactionCount": int(data.get("transactionCount", 0)),
                        "reconciledCount": int(data.get("reconciledCount", 0)),
                        "createdAt": serialize_field(data.get("createdAt")),
                        "updatedAt": serialize_field(data.get("updatedAt"))
                    }
            except Exception as e:
                print(f"⚠️ Error al obtener conciliación desde Firestore: {e}")
        return None

    @classmethod
    def save_reconciliation(cls, owner_uid, recon_id, recon_dict, sandbox=True, company_id=None):
        """Guarda o actualiza una conciliación bancaria."""
        recon_dict["id"] = recon_id
        recon_dict["ownerUID"] = owner_uid
        if "createdAt" not in recon_dict or not recon_dict["createdAt"]:
            recon_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        recon_dict["updatedAt"] = datetime.now(timezone.utc).isoformat()
        recon_dict["createdAt"] = serialize_field(recon_dict["createdAt"])
        recon_dict["updatedAt"] = serialize_field(recon_dict["updatedAt"])

        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_reconciliations" if sandbox else "bank_reconciliations"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(recon_id).set(recon_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar conciliación en Firestore: {e}")
        return recon_dict

    @classmethod
    def delete_reconciliation(cls, owner_uid, recon_id, sandbox=True, company_id=None):
        """Elimina una conciliación bancaria."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_bank_reconciliations" if sandbox else "bank_reconciliations"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(recon_id).delete()
            except Exception as e:
                print(f"⚠️ Fallo al borrar conciliación de Firestore: {e}")

    # =========================================================================

    # CONTABILIDAD — CHART OF ACCOUNTS
    # =========================================================================
    @classmethod
    def get_chart_of_accounts(cls, owner_uid, company_id=None):
        accounts = []
        if firebase_initialized:
            try:
                coll = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config")
                if coll is None:
                    return accounts
                docs = coll.document("chart_of_accounts").collection("accounts").get()
                for doc in docs:
                    data = doc.to_dict()
                    data["id"] = doc.id
                    accounts.append(data)
            except Exception as e:

                print(f"⚠️ Error al obtener catálogo de cuentas: {e}")
        return accounts

    @classmethod
    def get_account(cls, owner_uid, account_id, company_id=None):
        if firebase_initialized:
            try:
                coll = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config")
                if coll is None:
                    return None
                doc = coll.document("chart_of_accounts").collection("accounts").document(account_id).get()
                if doc.exists:
                    data = doc.to_dict()
                    data["id"] = doc.id
                    return data

            except Exception as e:
                print(f"⚠️ Error al obtener cuenta contable: {e}")
        return None

    @classmethod
    def save_account(cls, owner_uid, account_id, account_dict, company_id=None):
        if firebase_initialized:
            try:
                coll = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config")
                if coll is None:
                    print("⚠️ No se guardó cuenta contable: company_id requerido.")
                    return None
                if "createdAt" not in account_dict or not account_dict["createdAt"]:
                    account_dict["createdAt"] = serialize_field(datetime.now(timezone.utc).isoformat())
                account_dict["updatedAt"] = serialize_field(datetime.now(timezone.utc).isoformat())
                coll.document("chart_of_accounts").collection("accounts").document(account_id).set(account_dict)

                return account_id
            except Exception as e:
                print(f"⚠️ Fallo al guardar cuenta contable: {e}")
        return None

    @classmethod
    def delete_account(cls, owner_uid, account_id, company_id=None):
        if firebase_initialized:
            try:
                coll = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config")
                if coll is None:
                    return False
                coll.document("chart_of_accounts").collection("accounts").document(account_id).delete()
                return True
            except Exception as e:

                print(f"⚠️ Fallo al eliminar cuenta contable: {e}")
        return False

    # =========================================================================
    # CONTABILIDAD — ACCOUNTING ENTRIES (ASIENTOS CONTABLES)
    # =========================================================================
    @classmethod
    def get_accounting_entries(cls, owner_uid, sandbox=True, branch_id=None, project_id=None, company_id=None):
        entries = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_accounting_entries" if sandbox else "accounting_entries"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).order_by("number", direction=firestore.Query.DESCENDING).get()
                for doc in docs:
                    data = doc.to_dict()
                    data["id"] = doc.id
                    data["branchId"] = data.get("branchId", "default-sucursal-principal")
                    data["projectId"] = data.get("projectId")
                    entries.append(data)
            except Exception as e:
                print(f"⚠️ Error al obtener asientos contables: {e}")
        if branch_id:

            entries = [c for c in entries if c.get("branchId") == branch_id]
        if project_id == '__no_project__':
            entries = [c for c in entries if not c.get("projectId")]
        elif project_id:
            entries = [c for c in entries if c.get("projectId") == project_id]
        return entries

    @classmethod
    def get_accounting_entry(cls, owner_uid, entry_id, sandbox=True, company_id=None):
        if firebase_initialized:
            try:
                coll_name = "sandbox_accounting_entries" if sandbox else "accounting_entries"
                doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(entry_id).get()
                if doc.exists:
                    data = doc.to_dict()

                    data["id"] = doc.id
                    data["branchId"] = data.get("branchId", "default-sucursal-principal")
                    data["projectId"] = data.get("projectId")
                    return data
            except Exception as e:
                print(f"⚠️ Error al obtener asiento contable: {e}")
        return None

    @classmethod
    def save_accounting_entry(cls, owner_uid, entry_id, entry_dict, sandbox=True, company_id=None):
        entry_dict["ownerUID"] = owner_uid
        entry_dict["branchId"] = entry_dict.get("branchId", "default-sucursal-principal")
        entry_dict["projectId"] = entry_dict.get("projectId", None)
        if firebase_initialized:
            try:
                coll_name = "sandbox_accounting_entries" if sandbox else "accounting_entries"

                if "createdAt" not in entry_dict or not entry_dict["createdAt"]:
                    entry_dict["createdAt"] = serialize_field(datetime.now(timezone.utc).isoformat())
                entry_dict["updatedAt"] = serialize_field(datetime.now(timezone.utc).isoformat())
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(entry_id).set(entry_dict)
                return entry_id
            except Exception as e:
                print(f"⚠️ Fallo al guardar asiento contable: {e}")
        return None

    @classmethod

    def delete_accounting_entry(cls, owner_uid, entry_id, sandbox=True, company_id=None):
        if firebase_initialized:
            try:
                coll_name = "sandbox_accounting_entries" if sandbox else "accounting_entries"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(entry_id).delete()
                return True
            except Exception as e:
                print(f"⚠️ Fallo al eliminar asiento contable: {e}")
        return False

    @classmethod
    def get_next_entry_number(cls, owner_uid, prefix="A", sandbox=True, company_id=None):
        """Obtiene el siguiente número de asiento contable usando una transacción atómica."""
        if firebase_initialized:
            try:
                transaction = db_firestore.transaction()

                @firestore.transactional
                def run_in_transaction(transaction):
                    counter_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config").document("entry_counter")
                    counter = counter_ref.get(transaction=transaction)
                    if counter.exists:
                        data = counter.to_dict()
                        next_num = data.get("nextNumber", 1)
                    else:
                        next_num = 1
                    transaction.set(counter_ref, {"nextNumber": next_num + 1})

                    return next_num

                next_num = run_in_transaction(transaction)
                return f"{prefix}-{next_num:05d}"
            except Exception as e:
                print(f"⚠️ Error al obtener siguiente número de asiento: {e}")
        return f"{prefix}-{int(datetime.now().timestamp())}"

    # =========================================================================
    # CONTABILIDAD — FIXED ASSETS (ACTIVOS FIJOS)
    # =========================================================================
    @classmethod
    def get_fixed_assets(cls, owner_uid, sandbox=True, branch_id=None, project_id=None, company_id=None):
        assets = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_fixed_assets" if sandbox else "fixed_assets"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    data["id"] = doc.id
                    data["branchId"] = data.get("branchId", "default-sucursal-principal")

                    data["projectId"] = data.get("projectId")
                    assets.append(data)
            except Exception as e:
                print(f"⚠️ Error al obtener activos fijos: {e}")
        if branch_id:
            assets = [c for c in assets if c.get("branchId") == branch_id]
        if project_id == '__no_project__':
            assets = [c for c in assets if not c.get("projectId")]
        elif project_id:
            assets = [c for c in assets if c.get("projectId") == project_id]
        return assets

    @classmethod
    def get_fixed_asset(cls, owner_uid, asset_id, sandbox=True, company_id=None):
        if firebase_initialized:

            try:
                coll_name = "sandbox_fixed_assets" if sandbox else "fixed_assets"
                doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(asset_id).get()
                if doc.exists:
                    data = doc.to_dict()
                    data["id"] = doc.id
                    data["branchId"] = data.get("branchId", "default-sucursal-principal")
                    data["projectId"] = data.get("projectId")
                    return data
            except Exception as e:
                print(f"⚠️ Error al obtener activo fijo: {e}")
        return None

    @classmethod
    def save_fixed_asset(cls, owner_uid, asset_id, asset_dict, sandbox=True, company_id=None):
        asset_dict["ownerUID"] = owner_uid

        asset_dict["branchId"] = asset_dict.get("branchId", "default-sucursal-principal")
        asset_dict["projectId"] = asset_dict.get("projectId", None)
        if firebase_initialized:
            try:
                coll_name = "sandbox_fixed_assets" if sandbox else "fixed_assets"
                if "createdAt" not in asset_dict or not asset_dict["createdAt"]:
                    asset_dict["createdAt"] = serialize_field(datetime.now(timezone.utc).isoformat())
                asset_dict["updatedAt"] = serialize_field(datetime.now(timezone.utc).isoformat())
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(asset_id).set(asset_dict)
                return asset_id
            except Exception as e:
                print(f"⚠️ Fallo al guardar activo fijo: {e}")
        return None

    @classmethod

    def delete_fixed_asset(cls, owner_uid, asset_id, sandbox=True, company_id=None):
        if firebase_initialized:
            try:
                coll_name = "sandbox_fixed_assets" if sandbox else "fixed_assets"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(asset_id).delete()
                return True
            except Exception as e:
                print(f"⚠️ Fallo al eliminar activo fijo: {e}")
        return False

    # =========================================================================

    # CONTABILIDAD — ENTRY TYPES (TIPOS DE ENTRADA DE DIARIO)
    # =========================================================================
    @classmethod
    def get_entry_types(cls, owner_uid, company_id=None):
        types = []
        if firebase_initialized:
            try:
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config").document("entry_types").collection("types").get()
                for doc in docs:

                    data = doc.to_dict()
                    data["id"] = doc.id
                    types.append(data)
            except Exception as e:
                print(f"⚠️ Error al obtener tipos de entrada: {e}")
        return types

    @classmethod
    def save_entry_type(cls, owner_uid, type_id, type_dict, company_id=None):
        if firebase_initialized:
            try:
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config").document("entry_types").collection("types").document(type_id).set(type_dict)

                return type_id
            except Exception as e:
                print(f"⚠️ Fallo al guardar tipo de entrada: {e}")
        return None

    @classmethod
    def delete_entry_type(cls, owner_uid, type_id, company_id=None):
        if firebase_initialized:
            try:
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config").document("entry_types").collection("types").document(type_id).delete()
                return True
            except Exception as e:
                print(f"⚠️ Fallo al eliminar tipo de entrada: {e}")
        return False

    # =========================================================================
    # CONTABILIDAD — ACCOUNTING RULES (REGLAS DE CONTABILIZACIÓN)
    # =========================================================================
    @classmethod
    def get_accounting_rules(cls, owner_uid, company_id=None):
        rules = []
        if firebase_initialized:
            try:
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config").document("accounting_rules").collection("rules").get()
                for doc in docs:
                    data = doc.to_dict()
                    data["id"] = doc.id
                    rules.append(data)
            except Exception as e:
                print(f"⚠️ Error al obtener reglas de contabilización: {e}")
        return rules

    @classmethod
    def save_accounting_rule(cls, owner_uid, rule_id, rule_dict, company_id=None):
        if firebase_initialized:
            try:
                if "createdAt" not in rule_dict or not rule_dict["createdAt"]:
                    rule_dict["createdAt"] = serialize_field(datetime.now(timezone.utc).isoformat())
                rule_dict["updatedAt"] = serialize_field(datetime.now(timezone.utc).isoformat())
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config").document("accounting_rules").collection("rules").document(rule_id).set(rule_dict)
                return rule_id
            except Exception as e:
                print(f"⚠️ Fallo al guardar regla de contabilización: {e}")
        return None

    @classmethod
    def delete_accounting_rule(cls, owner_uid, rule_id, company_id=None):
        if firebase_initialized:
            try:
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="config").document("accounting_rules").collection("rules").document(rule_id).delete()
                return True
            except Exception as e:
                print(f"⚠️ Fallo al eliminar regla de contabilización: {e}")
        return False

    # =========================================================================
    # CENTROS DE COSTO (COST CENTERS)
    # =========================================================================
    @classmethod
    def get_cost_centers(cls, owner_uid, sandbox=True, branch_id=None, project_id=None, company_id=None):
        """Retorna la lista de centros de costo de la empresa."""
        centers = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_cost_centers" if sandbox else "cost_centers"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).get()
                for doc in docs:
                    data = doc.to_dict()
                    centers.append({
                        "id": doc.id,
                        "branchId": data.get("branchId", "default-sucursal-principal"),
                        "projectId": data.get("projectId"),
                        "name": data.get("name", ""),
                        "code": data.get("code", ""),
                        "description": data.get("description", ""),
                        "isActive": bool(data.get("isActive", True)),
                        "createdAt": serialize_field(data.get("createdAt")),
                    })
                centers.sort(key=lambda x: x.get("name", "").lower())
            except Exception as e:
                print(f"⚠️ Error al obtener centros de costo desde Firestore: {e}")
        if branch_id:
            centers = [c for c in centers if c.get("branchId") == branch_id]
        if project_id == '__no_project__':
            centers = [c for c in centers if not c.get("projectId")]
        elif project_id:
            centers = [c for c in centers if c.get("projectId") == project_id]
        return centers

    @classmethod
    def get_cost_center(cls, owner_uid, center_id, sandbox=True, company_id=None):
        """Retorna un centro de costo específico por su ID."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_cost_centers" if sandbox else "cost_centers"
                doc = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(center_id).get()
                if doc.exists:
                    data = doc.to_dict()
                    return {
                        "id": doc.id,
                        "branchId": data.get("branchId", "default-sucursal-principal"),
                        "projectId": data.get("projectId"),
                        "name": data.get("name", ""),
                        "code": data.get("code", ""),
                        "description": data.get("description", ""),
                        "isActive": bool(data.get("isActive", True)),
                        "createdAt": serialize_field(data.get("createdAt")),
                    }
            except Exception as e:
                print(f"⚠️ Error al obtener centro de costo desde Firestore: {e}")
        return None

    @classmethod
    def save_cost_center(cls, owner_uid, center_id, center_dict, sandbox=True, company_id=None):
        """Guarda o actualiza un centro de costo en Firestore."""
        center_dict["id"] = center_id
        center_dict["ownerUID"] = owner_uid
        center_dict["branchId"] = center_dict.get("branchId", "default-sucursal-principal")
        center_dict["projectId"] = center_dict.get("projectId", None)
        if "createdAt" not in center_dict or not center_dict.get("createdAt"):
            center_dict["createdAt"] = datetime.now(timezone.utc).isoformat()
        center_dict["createdAt"] = serialize_field(center_dict["createdAt"])
        if firebase_initialized:
            try:
                coll_name = "sandbox_cost_centers" if sandbox else "cost_centers"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(center_id).set(center_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar centro de costo en Firestore: {e}")
        return center_dict

    @classmethod
    def delete_cost_center(cls, owner_uid, center_id, sandbox=True, company_id=None):
        """Elimina un centro de costo en Firestore."""
        if firebase_initialized:
            try:
                coll_name = "sandbox_cost_centers" if sandbox else "cost_centers"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(center_id).delete()
                return True
            except Exception as e:
                print(f"⚠️ Fallo al eliminar centro de costo de Firestore: {e}")
        return False

    # ═════════════════════════════════════════════════════════════════
    # SoD — Segregación de Funciones
    # ═════════════════════════════════════════════════════════════════

    @classmethod
    def get_sod_actions(cls, owner_uid, user_uid, entity_id=None, entity_type=None, company_id=None):
        """Obtiene acciones SoD de un usuario, opcionalmente filtradas por entidad."""
        actions = []
        if firebase_initialized:
            try:
                coll_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="sod_actions")
                query = coll_ref.where(filter=firestore.FieldFilter("userUID", "==", user_uid))
                if entity_id:
                    query = query.where(filter=firestore.FieldFilter("entityId", "==", entity_id))
                if entity_type:
                    query = query.where(filter=firestore.FieldFilter("entityType", "==", entity_type))
                docs = query.get()
                for doc in docs:
                    data = doc.to_dict()
                    data["id"] = doc.id
                    actions.append(data)
            except Exception as e:
                print(f"⚠️ Error obteniendo acciones SoD: {e}")
        return actions

    @classmethod
    def save_sod_action(cls, owner_uid, action_dict, company_id=None):
        """Guarda una acción SoD en Firestore."""
        action_id = action_dict.get("id", "")
        if not action_id:
            return
        if not company_id:
            print("⚠️ No se guardó acción SoD: company_id requerido.")
            return
        if firebase_initialized:
            try:
                sod_collection = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name="sod_actions")
                if sod_collection is None:
                    raise ValueError("company_id requerido para guardar acción SoD")
                sod_collection.document(action_id).set(action_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar acción SoD: {e}")

    @classmethod
    def get_employee_garnishments(cls, owner_uid, employee_id, sandbox=True, company_id=None):
        """Obtiene embargos activos de un empleado."""
        garnishments = []
        if firebase_initialized:
            try:
                coll_name = "sandbox_garnishments" if sandbox else "garnishments"
                docs = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name) \
                    .where(filter=firestore.FieldFilter("employeeId", "==", employee_id)) \
                    .where(filter=firestore.FieldFilter("status", "==", "active")) \
                    .get()
                for doc in docs:
                    data = doc.to_dict()
                    data["id"] = doc.id
                    garnishments.append(data)
            except Exception as e:
                print(f"⚠️ Error obteniendo embargos: {e}")
        return garnishments

    @classmethod
    def save_garnishment(cls, owner_uid, garnishment_id, garnishment_dict, sandbox=True, company_id=None):
        """Guarda un embargo en Firestore."""
        garnishment_dict["id"] = garnishment_id
        if firebase_initialized:
            try:
                coll_name = "sandbox_garnishments" if sandbox else "garnishments"
                _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(garnishment_id).set(garnishment_dict)
            except Exception as e:
                print(f"⚠️ Fallo al guardar embargo: {e}")
        return garnishment_dict

    # ──────────────────────────────────────────────
    # Multi-Company API (Etapa 1)
    # ──────────────────────────────────────────────

    @classmethod
    def create_company(cls, owner_uid, company_data):
        """Crea una nueva compañía en la colección companies/."""
        if not firebase_initialized:
            return None
        try:
            import uuid
            company_id = company_data.get("id") or str(uuid.uuid4())
            now = datetime.now(timezone.utc).isoformat()

            profile = {
                "id": company_id,
                "owner_uid": owner_uid,
                "company_name": company_data.get("company_name") or company_data.get("name") or company_data.get("companyName", "Nueva Empresa"),
                "trade_name": company_data.get("trade_name", company_data.get("tradeName", "")),
                "rnc": company_data.get("rnc", company_data.get("companyRNC", "")),
                "type": company_data.get("type", company_data.get("companyType", "associated")),
                "status": "active",
                "is_default": False,
                "configured": company_data.get("configured", False),
                "regimen_fiscal": company_data.get("regimen_fiscal", company_data.get("regimenFiscal", "ordinary")),
                "country": company_data.get("country", "DO"),
                "address": company_data.get("address", company_data.get("companyAddress", "")),
                "province": company_data.get("province", ""),
                "municipality": company_data.get("municipality", ""),
                "phone": company_data.get("phone", company_data.get("companyPhone", "")),
                "email": company_data.get("email", company_data.get("companyEmail", "")),
                "color_marca": company_data.get("color_marca", company_data.get("colorMarca", "#10b981")),
                "gradient_enabled": company_data.get("gradient_enabled", company_data.get("gradientEnabled", False)),
                "logo_url": company_data.get("logo_url", company_data.get("logoUrl", "")),
                "logo_base64": company_data.get("logo_base64", company_data.get("logoBase64", "")),
                "stamp_url": company_data.get("stamp_url", company_data.get("stampUrl", "")),
                "signature_url": company_data.get("signature_url", company_data.get("signatureUrl", "")),
                "plan_id": company_data.get("plan_id", company_data.get("planId", "")),
                "plan_version": company_data.get("plan_version", company_data.get("plan_version", 0)),
                "pos_enabled": company_data.get("pos_enabled", company_data.get("posEnabled", True)),
                "production_enabled": company_data.get("production_enabled", company_data.get("productionEnabled", True)),
                "sandbox_enabled": company_data.get("sandbox_enabled", company_data.get("sandboxEnabled", True)),
                "sandbox_indefinite": company_data.get("sandbox_indefinite", company_data.get("sandboxIndefinite", True)),
                "sandbox_start_date": company_data.get("sandbox_start_date", ""),
                "sandbox_end_date": company_data.get("sandbox_end_date", ""),
                "certificate_name": company_data.get("certificate_name", company_data.get("certificateName", "")),
                "certificate_content": company_data.get("certificate_content", company_data.get("certificateContent", "")),
                "certificate_password": company_data.get("certificate_password", company_data.get("certificatePassword", "")),
                "next_certificate_number": company_data.get("next_certificate_number", company_data.get("nextCertificateNumber", 1)),
                "theme": company_data.get("theme", "moderno"),
                "billing_type": company_data.get("billing_type", "Pago por uso"),
                "billing_day": company_data.get("billing_day", 1),
                "created_by": company_data.get("created_by", ""),
                "created_at": now,
                "updated_by": company_data.get("updated_by", ""),
                "updated_at": now,
                "offboarding_mode": "simple",
            }

            db_firestore.collection("companies").document(company_id).set(profile)
            cls.ensure_default_bank_account(owner_uid, company_id, sandbox=True)
            cls.ensure_default_bank_account(owner_uid, company_id, sandbox=False)
            return company_id
        except Exception as e:
            print(f"⚠️ Error al crear compañía en Firestore: {e}")
            return None

    @classmethod
    def get_company(cls, company_id):
        """Obtiene el perfil de una compañía por su ID."""
        if not firebase_initialized or not company_id:
            return None
        try:
            doc = db_firestore.collection("companies").document(company_id).get()
            if doc.exists:
                return doc.to_dict()
        except Exception as e:
            print(f"⚠️ Error al obtener compañía {company_id}: {e}")
        return None

    @staticmethod
    def get_company_by_rnc(rnc):
        """Obtiene una compañía por su RNC (para resolución del receptor e-CF)."""
        if not firebase_initialized or not rnc:
            return None
        rnc_clean = str(rnc).replace("-", "").replace(" ", "").strip()
        if not rnc_clean:
            return None
        try:
            docs = db_firestore.collection("companies").where("rnc", "==", rnc_clean).limit(1).stream()
            for doc in docs:
                data = doc.to_dict() or {}
                data["company_id"] = doc.id
                return data
        except Exception as e:
            print(f"⚠️ Error al buscar compañía por RNC {rnc}: {e}")
        return None

    @classmethod
    def update_company(cls, company_id, update_data):
        """Actualiza el perfil de una compañía usando merge (crea campos si no existen)."""
        if not firebase_initialized:
            return False
        try:
            now = datetime.now(timezone.utc).isoformat()
            update_data["updated_at"] = now
            db_firestore.collection("companies").document(company_id).set(update_data, merge=True)
            return True
        except Exception as e:
            print(f"⚠️ Error al actualizar compañía {company_id}: {e}")
            return False

    @classmethod
    def delete_company(cls, company_id):
        """Desactiva una compañía (soft delete)."""
        if not firebase_initialized:
            return False
        try:
            now = datetime.now(timezone.utc).isoformat()
            db_firestore.collection("companies").document(company_id).update({
                "status": "cancelled",
                "updated_at": now
            })
            return True
        except Exception as e:
            print(f"⚠️ Error al desactivar compañía {company_id}: {e}")
            return False

    @classmethod
    def get_companies_by_owner(cls, owner_uid):
        """Retorna todas las compañías de un owner."""
        if not firebase_initialized:
            return []
        try:
            docs = db_firestore.collection("companies") \
                .where(filter=firestore.FieldFilter("owner_uid", "==", owner_uid)) \
                .get()
            return [doc.to_dict() for doc in docs]
        except Exception as e:
            print(f"⚠️ Error al obtener compañías del owner {owner_uid}: {e}")
            return []

    # ──────────────────────────────────────────────
    # Company Memberships API
    # ──────────────────────────────────────────────

    @classmethod
    def create_membership(cls, uid, company_id, role="employee", permissions=None, invited_by=""):
        """Crea una membresía y mantiene el índice de equipo de la compañía."""
        if not firebase_initialized:
            return None
        try:
            import uuid
            membership_id = str(uuid.uuid4())
            now = datetime.now(timezone.utc).isoformat()

            membership = {
                "id": membership_id,
                "uid": uid,
                "company_id": company_id,
                "role": role,
                "permissions": permissions or {},
                "assigned_branches": [],
                "status": "active",
                "invited_by": invited_by,
                "created_at": now,
                "updated_at": now,
            }

            db_firestore.collection("company_memberships").document(membership_id).set(membership)
            team_ref = cls._company_team_coll(None, company_id=company_id)
            if team_ref:
                team_ref.document(uid).set({
                    "uid": uid,
                    "role": role,
                    "permissions": permissions or {},
                    "status": "active",
                    "createdAt": now,
                }, merge=True)
            return membership_id
        except Exception as e:
            print(f"⚠️ Error al crear membresía: {e}")
            return None

    @classmethod
    def get_membership(cls, uid, company_id):
        """Obtiene la membresía de un usuario en una compañía específica."""
        if not firebase_initialized:
            return None
        try:
            docs = db_firestore.collection("company_memberships") \
                .where(filter=firestore.FieldFilter("uid", "==", uid)) \
                .where(filter=firestore.FieldFilter("company_id", "==", company_id)) \
                .limit(1) \
                .get()
            for doc in docs:
                return doc.to_dict()
        except Exception as e:
            print(f"⚠️ Error al obtener membresía: {e}")
        return None

    @classmethod
    def get_user_companies(cls, uid):
        """Retorna todas las compañías a las que un usuario tiene acceso (versión ligera para sesión)."""
        if not firebase_initialized:
            return []
        try:
            memberships = db_firestore.collection("company_memberships") \
                .where(filter=firestore.FieldFilter("uid", "==", uid)) \
                .where(filter=firestore.FieldFilter("status", "==", "active")) \
                .get()

            companies = []
            for mem in memberships:
                mem_data = mem.to_dict()
                company = cls.get_company(mem_data["company_id"])
                if company:
                    comp_owner_uid = company.get("owner_uid", "")
                    mem_role = mem_data.get("role")
                    if comp_owner_uid == uid:
                        mem_role = "owner"
                    elif mem_role == "owner":
                        mem_role = "personalizado"
                    companies.append({
                        "id": company.get("id", mem_data["company_id"]),
                        "name": company.get("company_name") or company.get("name", ""),
                        "trade_name": company.get("trade_name", ""),
                        "rnc": company.get("rnc", ""),
                        "owner_uid": comp_owner_uid,
                        "is_default": company.get("is_default", False),
                        "configured": company.get("configured", False),
                        "country": company.get("country", ""),
                        "status": company.get("status", "active"),
                        "theme": company.get("theme", ""),
                        "plan_id": company.get("plan_id", ""),
                        "plan_version": company.get("plan_version", 0),
                        "logo_url": company.get("logo_url", ""),
                        "color_marca": company.get("color_marca", ""),
                        "regimen_fiscal": company.get("regimen_fiscal", ""),
                        "pos_enabled": company.get("pos_enabled", True),
                        "production_enabled": company.get("production_enabled", True),
                        "sandbox_enabled": company.get("sandbox_enabled", True),
                        "_membership": {
                            "role": mem_role,
                            "permissions": mem_data.get("permissions", {}),
                            "assigned_branches": mem_data.get("assigned_branches", []),
                        },
                    })
            return companies
        except Exception as e:
            print(f"⚠️ Error al obtener compañías del usuario {uid}: {e}")
            return []

    @classmethod
    def get_company_members(cls, company_id):
        """Retorna todos los miembros de una compañía."""
        if not firebase_initialized:
            return []
        try:
            docs = db_firestore.collection("company_memberships") \
                .where(filter=firestore.FieldFilter("company_id", "==", company_id)) \
                .where(filter=firestore.FieldFilter("status", "==", "active")) \
                .get()
            return [doc.to_dict() for doc in docs]
        except Exception as e:
            print(f"⚠️ Error al obtener miembros de compañía {company_id}: {e}")
            return []

    @classmethod
    def update_membership(cls, uid, company_id, update_data):
        """Actualiza la membresía de un usuario en una compañía."""
        if not firebase_initialized:
            return False
        try:
            now = datetime.now(timezone.utc).isoformat()
            docs = db_firestore.collection("company_memberships") \
                .where(filter=firestore.FieldFilter("uid", "==", uid)) \
                .where(filter=firestore.FieldFilter("company_id", "==", company_id)) \
                .limit(1) \
                .get()
            for doc in docs:
                update_data["updated_at"] = now
                db_firestore.collection("company_memberships").document(doc.id).update(update_data)
                return True
        except Exception as e:
            print(f"⚠️ Error al actualizar membresía: {e}")
        return False

    @classmethod
    def delete_membership(cls, uid, company_id):
        """Elimina (soft delete) la membresía de un usuario en una compañía."""
        if not firebase_initialized:
            return False
        try:
            now = datetime.now(timezone.utc).isoformat()
            docs = db_firestore.collection("company_memberships") \
                .where(filter=firestore.FieldFilter("uid", "==", uid)) \
                .where(filter=firestore.FieldFilter("company_id", "==", company_id)) \
                .limit(1) \
                .get()
            for doc in docs:
                db_firestore.collection("company_memberships").document(doc.id).update({
                    "status": "inactive",
                    "updated_at": now
                })
                return True
        except Exception as e:
            print(f"⚠️ Error al eliminar membresía: {e}")
        return False

    # ──────────────────────────────────────────────
    # CompanyContext helper
    # ──────────────────────────────────────────────

    @classmethod
    def get_company_context(cls, uid, company_id):
        """
        Construye un CompanyContext con la compañía activa y la membresía del usuario.
        Los datos legacy pueden identificar la compañía, pero no sustituyen
        una membresía activa del usuario.

        Returns:
            dict con: company_id, owner_uid, company_name, rnc, role, permissions, is_sandbox, branch_id
            o None si no hay acceso.
        """
        if not company_id or not uid:
            return None

        company = cls.get_company(company_id)
        is_legacy = False
        if not company:
            try:
                legacy_ref = _company_coll(owner_uid=company_id, coll_name="config")
                if legacy_ref:
                    legacy_doc = legacy_ref.document("profile").get()
                    if legacy_doc.exists:
                        legacy_data = legacy_doc.to_dict()
                        company = {
                            "id": company_id,
                            "owner_uid": legacy_data.get("ownerUID", company_id),
                            "name": legacy_data.get("companyName", ""),
                            "rnc": legacy_data.get("companyRNC", ""),
                            "plan_id": legacy_data.get("planId", ""),
                        }
                        is_legacy = True
            except Exception:
                pass
        if not company:
            return None

        membership = cls.get_membership(uid, company_id)
        if membership and membership.get("status") == "active":
            member_role = membership.get("role", "employee")
            member_permissions = membership.get("permissions", {})
            member_owner_uid = membership.get("owner_uid", company.get("owner_uid", ""))
        else:
            return None

        # Si el usuario es el dueño de la compañía, su rol siempre es 'owner'
        if company.get("owner_uid") == uid:
            member_role = "owner"
            member_owner_uid = uid
        elif member_role == "owner":
            # Un colaborador en una empresa ajena no puede ser 'owner'
            team_role = None
            try:
                team_ref = cls._company_team_coll(company.get("owner_uid"), company_id=company_id)
                if team_ref:
                    t_doc = team_ref.document(uid).get()
                    if getattr(t_doc, "exists", False) is True:
                        t_data = t_doc.to_dict() or {}
                        r = t_data.get("role")
                        if r and isinstance(r, str) and r != "owner":
                            team_role = r
                        if not member_permissions and t_data.get("permissions") and isinstance(t_data.get("permissions"), dict):
                            member_permissions = t_data.get("permissions")
            except Exception:
                pass
            if team_role and isinstance(team_role, str):
                member_role = team_role
            elif member_permissions and isinstance(member_permissions, dict):
                from app.web.invoices import detect_role_from_permissions
                member_role = detect_role_from_permissions(member_permissions)
            else:
                member_role = "personalizado"

        from flask import session, has_request_context

        plan_name = ""
        plan_id = company.get("plan_id", "")
        if plan_id:
            try:
                plan_data = cls.get_plan(plan_id)
                if plan_data:
                    plan_name = plan_data.get("name", "")
            except Exception:
                pass

        is_sb = session.get("is_sandbox_mode", False) if has_request_context() else False
        b_id = session.get("selected_branch_id") if has_request_context() else None

        return {
            "company_id": company_id,
            "owner_uid": member_owner_uid,
            "company_name": company.get("company_name") or company.get("name", ""),
            "rnc": company.get("rnc", ""),
            "plan_id": plan_id,
            "plan_name": plan_name,
            "role": member_role,
            "permissions": member_permissions,
            "is_sandbox": is_sb,
            "branch_id": b_id,
        }
