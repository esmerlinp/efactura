import os
import io
import csv
import json
import uuid
import html
from datetime import datetime, timedelta, timezone
from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify, send_file, make_response, g
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, Border, Side, PatternFill
from openpyxl.utils import get_column_letter
import qrcode
try:
    import platform
    if platform.system() == 'Darwin':
        import ctypes.util
        _orig_find_library = ctypes.util.find_library
        def _mac_find_library(name):
            res = _orig_find_library(name)
            if not res:
                for p in ['/opt/homebrew/lib', '/usr/local/lib']:
                    cand = os.path.join(p, f'lib{name}.dylib')
                    if os.path.exists(cand): return cand
                    cand = os.path.join(p, f'{name}.dylib')
                    if os.path.exists(cand): return cand
            return res
        ctypes.util.find_library = _mac_find_library
    from weasyprint import HTML as WeasyprintHTML
    WEASYPRINT_AVAILABLE = True
    print("✅ WeasyPrint cargado correctamente en invoices.py")
except Exception as e:
    import logging
    logging.exception("Error al cargar WeasyPrint en invoices.py")
    print("❌ ERROR AL CARGAR WEASYPRINT en invoices.py:")
    WEASYPRINT_AVAILABLE = False
import random
from config import Config
from app.services.db_service import DatabaseService, _resolve_company_id, _company_coll, db_firestore
from app.services.pricing_service import PricingService
from app.services.quotation_expiry_service import (
    quotation_expiry,
    apply_expiry_status,
    persist_quotation_vencida,
)
from app.services.mailer import Mailer
from app.utils.client_email import get_client_communication_email
from app.services.dgii import DGIIService
from app.utils.currency import CurrencyService
from app.utils.pdf import pdf_write_options
from app.utils.tax_utils import isr_withholding_options, itbis_withholding_options
from app.services.ecf_emission import EcfEmissionService
from app.utils.country_context import get_current_country
from app.services.dgii_direct import DgiiDirectService
from app.services.recurrence import RecurrenceService
from app.utils.decorators import check_permission, require_permission
from app.utils.module_gate import require_module
from app.utils.ecf_utils import get_ecf_type_short_code
from app.utils.e32_rules import e32_requires_buyer_identification, has_valid_e32_buyer_identifier
from app.brand import get_product_name
from app.models.fiscal_document_type import all_types as _all_fiscal_types, Family as _Family, by_code as _by_code
from app.navigation.resolver import resolve_settings_center


from flask import Blueprint, render_template, request, redirect, url_for, session, jsonify, g
from app.utils.module_gate import module_enabled, get_module_label

web_invoices_bp = Blueprint('web_invoices', __name__)


def _invoice_doc_ref(owner_uid, invoice_id, sandbox=True, company_id=None):
    """Referencia al documento de factura en el ámbito correcto (empresa o legacy)."""
    coll_name = "sandbox_invoices" if sandbox else "invoices"
    coll = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name)
    if coll is None:
        coll = db_firestore.collection("users").document(owner_uid).collection(coll_name)
    return coll.document(invoice_id)


@web_invoices_bp.before_request
def _check_invoices_module_gate():
    if request.endpoint == 'static':
        return None
    if 'user' not in session:
        return None

    path = request.path

    # Rutas globales, de configuración de cuenta, públicas o de soporte que no requieren un módulo comercial específico
    if (path.startswith('/settings') or 
        path.startswith('/onboarding') or 
        path in ('/cambiar-plan', '/cancelar-suscripcion', '/reactivar-suscripcion', '/reports', '/reports/backup-export') or
        path.startswith('/reports/categoria/') or
        path.startswith('/notifications') or
        path.startswith('/invoices/verify/') or
        path.startswith('/invoices/qr/') or
        path.startswith('/invoices/public/') or
        path.startswith('/api/dgii/rnc/') or
        path.startswith('/api/azul/webhook')):
        return None

    # Mapeo a submódulos específicos dentro de web_invoices
    if path.startswith('/inventory'):
        required_mod = 'inventario'
    elif path.startswith('/price-lists'):
        required_mod = 'price_lists'
    elif path.startswith('/quotations') or path.startswith('/api/quotations'):
        required_mod = 'cotizaciones'
    elif path.startswith('/cxc') or path.startswith('/api/ai/draft-collection'):
        required_mod = 'cxc'
    elif path.startswith('/expenses') or path.startswith('/api/expenses') or path.startswith('/api/ai/classify-expense') or path.startswith('/api/ai/receipt-ocr'):
        required_mod = 'gastos'
    elif path.startswith('/items') or path.startswith('/categories') or path.startswith('/units') or path.startswith('/api/quick-create-product'):
        required_mod = 'catalogo'
    elif path.startswith('/reports/export/accounting'):
        required_mod = 'exportacion_contable'
    elif path.startswith('/reports/bi') or path.startswith('/chatbot') or path.startswith('/api/chatbot'):
        required_mod = 'ia_bi'
    elif path.startswith('/reports/rrhh') or path.startswith('/reports/empleados'):
        required_mod = 'nomina'
    elif path.startswith('/api/save-chart-of-accounts'):
        required_mod = 'contabilidad'
    else:
        # FAIL-CLOSED DEFAULT: Cualquier otra ruta funcional en web_invoices requiere e_cf
        required_mod = 'e_cf'

    if required_mod == 'catalogo':
        has_mod = module_enabled('catalogo') or module_enabled('inventario')
    elif required_mod == 'exportacion_contable':
        has_mod = module_enabled('exportacion_contable') or module_enabled('contabilidad')
    else:
        has_mod = module_enabled(required_mod)

    if not has_mod:
        label = get_module_label(required_mod)
        if request.is_json or request.headers.get('Accept') == 'application/json' or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({
                "success": False,
                "error": {
                    "code": "MODULE_DISABLED",
                    "message": f"El módulo '{label}' no está contratado en tu plan actual."
                }
            }), 403
        return render_template(
            'auth/restricted.html',
            feature_name=label,
            required_permission=f"module_{required_mod}",
            custom_message=f"El módulo <strong>{label}</strong> no está incluido en tu plan actual. "
                           "Contacta a soporte para información sobre mejoras de plan."
        ), 403



def _is_credit_debit_note(ecf_type: str) -> bool:
    """Detecta si un ecfType corresponde a una nota de crédito (E34) o débito (E33)."""
    try:
        return _by_code(ecf_type).code in ("E33", "E34")
    except KeyError:
        return False


def _related_fiscal_notes(invoice, all_invoices):
    """Resume las notas E33/E34 relacionadas con una factura original."""
    invoice_id = str(invoice.get("id", ""))
    original_encf = str(invoice.get("encf", "") or "").strip()
    excluded_statuses = {"Borrador", "Anulada", "Rechazada", "Rechazado DGII"}
    related = []

    for candidate in all_invoices or []:
        if str(candidate.get("id", "")) == invoice_id or candidate.get("isDeleted"):
            continue
        ecf_type = str(candidate.get("ecfType", ""))
        if not _is_credit_debit_note(ecf_type):
            continue

        reference = candidate.get("informationReference") or {}
        reference_id = str(candidate.get("referenceInvoiceId", "") or "")
        reference_encf = str(
            reference.get("ncfModified")
            or candidate.get("ncfModified", "")
            or ""
        ).strip()
        if reference_id != invoice_id and (not original_encf or reference_encf != original_encf):
            continue

        try:
            amount = float(candidate.get("netPayable", candidate.get("total", 0)) or 0)
        except (TypeError, ValueError):
            amount = 0.0
        note = dict(candidate)
        note["_note_amount"] = amount
        note["_note_code"] = "E34" if "E34" in ecf_type or ecf_type == "34" else "E33"
        note["_note_active"] = note.get("status") not in excluded_statuses
        related.append(note)

    related.sort(
        key=lambda note: str(note.get("date") or note.get("createdAt") or ""),
        reverse=True,
    )
    total_credited = round(
        sum(note["_note_amount"] for note in related if note["_note_code"] == "E34" and note["_note_active"]),
        2,
    )
    total_debited = round(
        sum(note["_note_amount"] for note in related if note["_note_code"] == "E33" and note["_note_active"]),
        2,
    )
    try:
        original_total = float(invoice.get("netPayable", invoice.get("total", 0)) or 0)
    except (TypeError, ValueError):
        original_total = 0.0
    remaining_credit = round(max(original_total - total_credited, 0.0), 2)

    return {
        "related_notes": related,
        "credit_notes": [note for note in related if note["_note_code"] == "E34"],
        "debit_notes": [note for note in related if note["_note_code"] == "E33"],
        "total_credited": total_credited,
        "total_debited": total_debited,
        "remaining_credit": remaining_credit,
        "fully_credited": remaining_credit <= 0.01,
    }


def _is_consumo(ecf_type: str) -> bool:
    """Detecta si un ecfType corresponde a una factura de consumo (E32)."""
    try:
        return _by_code(ecf_type).code == "E32"
    except KeyError:
        return False


def _log_dgii_emission_to_audit(owner_uid, invoice, res, performed_by_email, performed_by_name="Sistema", company_id=None, sandbox=True, entity_id=None):
    """Registra el resultado de una emisión DGII en el historial de auditoría."""
    try:
        from app.services.audit_service import AuditService
        encf = res.get("encf", invoice.get("encf", ""))
        status = res.get("dgiiStatus") or res.get("status", "")
        mode = res.get("mode", "API")
        success = res.get("success", False)
        error = res.get("message", res.get("error", ""))
        track_id = res.get("trackId", "")
        eid = entity_id or invoice.get("id", "")

        if success:
            if mode == "NO_ECF":
                action = "EMITIDO_SIN_ECF"
                details = f"Documento emitido sin e-CF (sin conexión a DGII). Doc. Interno: {invoice.get('invoiceNumber', '')}"
            else:
                action = "DGII_ACEPTADO"
                details = f"e-NCF: {encf} | TrackID: {track_id} | Modo: {mode}"
                if mode == "FALLBACK":
                    details += " | Emitido en contingencia (pendiente sincronización)"
        else:
            action = "DGII_RECHAZADO"
            details = f"e-NCF: {encf} | Motivo: {error}" if error else f"e-NCF: {encf} | Rechazado por DGII"

        AuditService.log(
            owner_uid=owner_uid,
            action=action,
            module="Invoices",
            entity_id=eid,
            entity_label=f"{invoice.get('ecfType', 'Factura')} - {encf or invoice.get('invoiceNumber', '')}",
            performed_by_name=performed_by_name,
            performed_by_email=performed_by_email,
            after={"dgiiResponse": {"success": success, "status": status, "mode": mode, "encf": encf, "trackId": track_id, "error": error[:300] if error else "", "details": details}},
            sandbox=sandbox,
            company_id=company_id,
        )
    except Exception as e:
        import traceback
        print(f"!!! ERROR _log_dgii_emission_to_audit: {e}")
        traceback.print_exc()


# ═══════════════════════════════════════════════════════════════════════
# ROLES Y PERMISOS — Presets + merge con overrides
# ═══════════════════════════════════════════════════════════════════════

ALL_PERMISSION_KEYS = [
    "canInvoice", "canManageFiscalNotes", "canManageQuotations", "canManagePOS", "canManageRUI",
    "canExpenses", "canClients", "canCreateClient", "canDeleteClient", "canModifySettings",
    "canManageInventory", "canViewDashboard",
    "canManageCXC", "canManageCXP", "canManageContracts",
    "canManageCommissions", "canViewBI", "canViewAuditLog",
    "canAccounting", "isPosSupervisor", "canViewSubscription",
    "canToggleSandbox", "canManageNotes", "canManageSuppliers",
    "canManagePurchaseCXP", "canUseChatbot", "canManageTools",
    "canHR", "canVoidInvoice", "canVoidSupplierInvoice", "canVoidPayment", "canCreateSupplier",
    "canApprovePayments", "canApprovePayroll", "canApproveExpenses",
    "canSupervisePOS", "canAssignApprovers",
    # Permisos granulares de Productos e Inventario
    "canManageCatalog", "canViewInventoryDashboard", "canInventoryKardex",
    "canInventoryReceipts", "canInventoryTransfers", "canInventoryCounts",
    "canInventoryLots", "canManageWarehouses", "canInventoryAdjustments",
    "canManagePriceLists",
    # Permisos granulares de Compras y Proveedores
    "canManagePurchaseOrders", "canApprovePurchaseOrders", "canSelfApprovePurchaseOrders",
    "canManagePurchaseCreditNotes",
    "canManageMinorExpenses", "canManageRecurringExpenses",
    "canManageReceivedECF",
    # Permisos granulares de CRM y Contactos
    "canCRM", "canCRMContacts", "canCRMOpportunities",
    "canCRMActivities", "canCRMReports",
    # Permisos granulares de Finanzas y Tesorería
    "canManageCXCAdvances", "canManageBanks", "canBankReconciliation",
    # Permisos granulares de Contabilidad General
    "canAccountingDashboard", "canAccountingChart", "canAccountingJournal",
    "canAccountingReports", "canAccountingFixedAssets", "canAccountingFiscalPeriods",
    "canAccountingSettings",
    # Permisos granulares de Nómina y Recursos Humanos
    "canHRDashboard", "canHREmployees", "canHRAttendance",
    "canHRVacations", "canHRPayroll", "canHROffboarding",
    "canHRAuthorizations", "canHRDevelopment", "canHRSettings",
    # Permisos granulares de Reportería y Análisis
    "canReportsSales", "canReportsAdmin", "canReportsFinancial",
    "canReportsAccounting", "canReportsFiscal", "canReportsHR",
    "canAccountingExport",
    # Permisos de Operaciones y Portal
    "canManageClientPortal",
    # Permisos de API y Desarrolladores
    "canManageAPI",
    # Permisos granulares de Configuración y Sistema
    "canManageCompanySettings", "canManageTaxes", "canManageUsers",
    "canManageSequences", "canCertifyDGII", "canViewSystemJobs", "canExportData",
]

ROLES_PRESETS = {
    "administrador": {k: True for k in ALL_PERMISSION_KEYS},
    "vendedor": {
        "canInvoice": True, "canManageFiscalNotes": True, "canManageQuotations": True,
        "canManagePOS": True, "canManageRUI": False, "canExpenses": False,
        "canClients": True, "canCreateClient": True, "canDeleteClient": False,
        "canModifySettings": False, "canManageInventory": False,
        "canViewDashboard": True, "canManageCXC": False, "canManageCXP": False,
        "canManageContracts": False, "canManageCommissions": True, "canViewBI": False,
        "canViewAuditLog": False, "canAccounting": False, "isPosSupervisor": False,
        "canViewSubscription": False, "canToggleSandbox": False, "canManageNotes": False,
        "canManageSuppliers": False, "canManagePurchaseCXP": False, "canUseChatbot": False,
        "canManageTools": False, "canHR": False,
        "canVoidInvoice": False, "canVoidSupplierInvoice": False, "canVoidPayment": False, "canCreateSupplier": False,
        "canApprovePayments": False, "canApprovePayroll": False,
        "canApproveExpenses": False, "canSupervisePOS": False,
        "canAssignApprovers": False,
        # Productos e Inventario para Vendedor
        "canManageCatalog": True, "canViewInventoryDashboard": True, "canInventoryKardex": False,
        "canInventoryReceipts": False, "canInventoryTransfers": False, "canInventoryCounts": False,
        "canInventoryLots": False, "canManageWarehouses": False, "canInventoryAdjustments": False,
        "canManagePriceLists": False,
        # Compras y Proveedores para Vendedor
        "canManagePurchaseOrders": False, "canApprovePurchaseOrders": False, "canSelfApprovePurchaseOrders": False,
        "canManagePurchaseCreditNotes": False,
        "canManageMinorExpenses": False, "canManageRecurringExpenses": False,
        "canManageReceivedECF": False,
        # CRM y Contactos para Vendedor
        "canCRM": True, "canCRMContacts": True, "canCRMOpportunities": True,
        "canCRMActivities": True, "canCRMReports": False,
        # Finanzas y Tesorería para Vendedor
        "canManageCXCAdvances": False, "canManageBanks": False, "canBankReconciliation": False,
        # Contabilidad para Vendedor
        "canAccountingDashboard": False, "canAccountingChart": False, "canAccountingJournal": False,
        "canAccountingReports": False, "canAccountingFixedAssets": False, "canAccountingFiscalPeriods": False,
        "canAccountingSettings": False,
        # Nómina y RRHH para Vendedor
        "canHRDashboard": False, "canHREmployees": False, "canHRAttendance": False,
        "canHRVacations": False, "canHRPayroll": False, "canHROffboarding": False,
        "canHRAuthorizations": False, "canHRDevelopment": False, "canHRSettings": False,
        # Reportería para Vendedor
        "canReportsSales": True, "canReportsAdmin": False, "canReportsFinancial": False,
        "canReportsAccounting": False, "canReportsFiscal": False, "canReportsHR": False,
        "canAccountingExport": False, "canManageAPI": False,
        # Operaciones y Portal para Vendedor
        "canManageClientPortal": False,
        # Configuración y Sistema para Vendedor
        "canManageCompanySettings": False, "canManageTaxes": False, "canManageUsers": False,
        "canManageSequences": False, "canCertifyDGII": False, "canViewSystemJobs": False,
        "canExportData": False,
    },
    "contador": {
        "canInvoice": True, "canManageFiscalNotes": True, "canManageQuotations": False,
        "canManagePOS": False, "canManageRUI": True, "canExpenses": True,
        "canClients": False, "canCreateClient": False, "canDeleteClient": False,
        "canModifySettings": False, "canManageInventory": False,
        "canViewDashboard": True, "canManageCXC": True, "canManageCXP": True,
        "canManageContracts": False, "canManageCommissions": False, "canViewBI": True,
        "canViewAuditLog": False, "canAccounting": True, "isPosSupervisor": False,
        "canViewSubscription": False, "canToggleSandbox": False, "canManageNotes": False,
        "canManageSuppliers": True, "canManagePurchaseCXP": True, "canUseChatbot": False,
        "canManageTools": False, "canHR": True,
        "canVoidInvoice": True, "canVoidSupplierInvoice": True, "canVoidPayment": True, "canCreateSupplier": False,
        "canApprovePayments": False, "canApprovePayroll": False,
        "canApproveExpenses": False, "canSupervisePOS": False,
        "canAssignApprovers": False,
        # Productos e Inventario para Contador
        "canManageCatalog": False, "canViewInventoryDashboard": True, "canInventoryKardex": True,
        "canInventoryReceipts": False, "canInventoryTransfers": False, "canInventoryCounts": True,
        "canInventoryLots": False, "canManageWarehouses": False, "canInventoryAdjustments": False,
        "canManagePriceLists": False,
        # Compras y Proveedores para Contador
        "canManagePurchaseOrders": True, "canApprovePurchaseOrders": True, "canSelfApprovePurchaseOrders": False,
        "canManagePurchaseCreditNotes": True,
        "canManageMinorExpenses": True, "canManageRecurringExpenses": True,
        "canManageReceivedECF": True,
        # CRM y Contactos para Contador
        "canCRM": False, "canCRMContacts": True, "canCRMOpportunities": False,
        "canCRMActivities": False, "canCRMReports": False,
        # Finanzas y Tesorería para Contador
        "canManageCXCAdvances": True, "canManageBanks": True, "canBankReconciliation": True,
        # Contabilidad para Contador
        "canAccountingDashboard": True, "canAccountingChart": True, "canAccountingJournal": True,
        "canAccountingReports": True, "canAccountingFixedAssets": True, "canAccountingFiscalPeriods": True,
        "canAccountingSettings": True,
        # Nómina y RRHH para Contador
        "canHRDashboard": True, "canHREmployees": True, "canHRAttendance": False,
        "canHRVacations": False, "canHRPayroll": True, "canHROffboarding": True,
        "canHRAuthorizations": False, "canHRDevelopment": False, "canHRSettings": True,
        # Reportería para Contador
        "canReportsSales": True, "canReportsAdmin": True, "canReportsFinancial": True,
        "canReportsAccounting": True, "canReportsFiscal": True, "canReportsHR": True,
        "canAccountingExport": True, "canManageAPI": False,
        # Operaciones y Portal para Contador
        "canManageClientPortal": False,
        # Configuración y Sistema para Contador
        "canManageCompanySettings": False, "canManageTaxes": True, "canManageUsers": False,
        "canManageSequences": True, "canCertifyDGII": False, "canViewSystemJobs": False,
        "canExportData": True,
    },
    "consulta": {
        "canInvoice": False, "canManageFiscalNotes": False, "canManageQuotations": False,
        "canManagePOS": False, "canManageRUI": False, "canExpenses": False,
        "canClients": False, "canCreateClient": False, "canDeleteClient": False,
        "canModifySettings": False, "canManageInventory": False,
        "canViewDashboard": True, "canManageCXC": False, "canManageCXP": False,
        "canManageContracts": False, "canManageCommissions": False, "canViewBI": True,
        "canViewAuditLog": True, "canAccounting": False, "isPosSupervisor": False,
        "canViewSubscription": False, "canToggleSandbox": False, "canManageNotes": False,
        "canManageSuppliers": False, "canManagePurchaseCXP": False, "canUseChatbot": False,
        "canManageTools": False, "canHR": True,
        "canVoidInvoice": False, "canVoidSupplierInvoice": False, "canVoidPayment": False, "canCreateSupplier": False,
        "canApprovePayments": False, "canApprovePayroll": False,
        "canApproveExpenses": False, "canSupervisePOS": False,
        "canAssignApprovers": False,
        # Productos e Inventario para Consulta
        "canManageCatalog": False, "canViewInventoryDashboard": True, "canInventoryKardex": False,
        "canInventoryReceipts": False, "canInventoryTransfers": False, "canInventoryCounts": False,
        "canInventoryLots": False, "canManageWarehouses": False, "canInventoryAdjustments": False,
        "canManagePriceLists": False,
        # Compras y Proveedores para Consulta
        "canManagePurchaseOrders": False, "canApprovePurchaseOrders": False, "canSelfApprovePurchaseOrders": False,
        "canManagePurchaseCreditNotes": False,
        "canManageMinorExpenses": False, "canManageRecurringExpenses": False,
        "canManageReceivedECF": False,
        # CRM y Contactos para Consulta
        "canCRM": False, "canCRMContacts": False, "canCRMOpportunities": False,
        "canCRMActivities": False, "canCRMReports": False,
        # Finanzas y Tesorería para Consulta
        "canManageCXCAdvances": False, "canManageBanks": False, "canBankReconciliation": False,
        # Contabilidad para Consulta
        "canAccountingDashboard": True, "canAccountingChart": False, "canAccountingJournal": False,
        "canAccountingReports": True, "canAccountingFixedAssets": False, "canAccountingFiscalPeriods": False,
        "canAccountingSettings": False,
        # Nómina y RRHH para Consulta
        "canHRDashboard": True, "canHREmployees": False, "canHRAttendance": False,
        "canHRVacations": False, "canHRPayroll": False, "canHROffboarding": False,
        "canHRAuthorizations": False, "canHRDevelopment": False, "canHRSettings": False,
        # Reportería para Consulta
        "canReportsSales": True, "canReportsAdmin": False, "canReportsFinancial": False,
        "canReportsAccounting": False, "canReportsFiscal": False, "canReportsHR": False,
        "canAccountingExport": False, "canManageAPI": False,
        # Operaciones y Portal para Consulta
        "canManageClientPortal": False,
        # Configuración y Sistema para Consulta
        "canManageCompanySettings": False, "canManageTaxes": False, "canManageUsers": False,
        "canManageSequences": False, "canCertifyDGII": False, "canViewSystemJobs": False,
        "canExportData": False,
    },
}

PERMISSION_GROUPS = [
    {
        "name": "Módulos Principales",
        "perms": ["canViewDashboard"],
        "labels": {
            "canViewDashboard": "Dashboard general",
        },
    },
    {
        "name": "CRM y Contactos",
        "perms": [
            "canCRM",
            "canCRMContacts",
            "canCRMOpportunities",
            "canCRMActivities",
            "canCRMReports",
            "canManageCommissions",
        ],
        "labels": {
            "canCRM": "Acceso general a CRM",
            "canCRMContacts": "Directorio de contactos y clientes (ficha 360°)",
            "canCRMOpportunities": "Pipeline de ventas y oportunidades comerciales",
            "canCRMActivities": "Agenda comercial (llamadas, tareas y reuniones)",
            "canCRMReports": "Dashboard CRM y métricas de conversión",
            "canManageCommissions": "Comisiones y metas de ventas",
        },
    },
    {
        "name": "Ventas y Facturación",
        "perms": [
            "canInvoice",
            "canClients",
            "canCreateClient",
            "canDeleteClient",
            "canManageFiscalNotes",
            "canManageQuotations",
            "canManagePOS",
            "canManageRUI",
            "canManagePriceLists",
            "canVoidInvoice",
        ],
        "labels": {
            "canInvoice": "Facturación electrónica (e-CF)",
            "canClients": "Directorio maestro de clientes (consultar y gestionar)",
            "canCreateClient": "Crear y registrar nuevos clientes",
            "canDeleteClient": "Eliminar clientes del sistema",
            "canManageFiscalNotes": "Notas de crédito y débito",
            "canManageQuotations": "Cotizaciones (crear y gestionar)",
            "canManagePOS": "Punto de Venta (POS / Caja)",
            "canManageRUI": "Registro Único de Ingresos (RUI - Tipo 12)",
            "canManagePriceLists": "Listas de precios y descuentos",
            "canVoidInvoice": "Anular facturas y notas fiscales",
        },
    },
    {
        "name": "Productos e Inventario",
        "perms": [
            "canManageCatalog",
            "canViewInventoryDashboard",
            "canInventoryKardex",
            "canInventoryReceipts",
            "canInventoryTransfers",
            "canInventoryCounts",
            "canInventoryLots",
            "canManageWarehouses",
            "canInventoryAdjustments",
            "canManageInventory",
        ],
        "labels": {
            "canManageCatalog": "Catálogo de productos y servicios",
            "canViewInventoryDashboard": "Tablero y alertas de existencias",
            "canInventoryKardex": "Kardex valorizado (FIFO/PEPS)",
            "canInventoryReceipts": "Recepciones de mercancía",
            "canInventoryTransfers": "Transferencias entre almacenes",
            "canInventoryCounts": "Conteos físicos y mermas",
            "canInventoryLots": "Control de lotes y vencimientos",
            "canManageWarehouses": "Gestión de almacenes",
            "canInventoryAdjustments": "Ajustes manuales de inventario",
            "canManageInventory": "Control general de inventario (maestro)",
        },
    },
    {
        "name": "Compras y Proveedores",
        "perms": [
            "canManagePurchaseCXP",
            "canVoidSupplierInvoice",
            "canVoidPayment",
            "canManagePurchaseOrders",
            "canApprovePurchaseOrders",
            "canSelfApprovePurchaseOrders",
            "canManagePurchaseCreditNotes",
            "canManageSuppliers",
            "canCreateSupplier",
            "canExpenses",
            "canManageMinorExpenses",
            "canManageRecurringExpenses",
            "canManageReceivedECF",
        ],
        "labels": {
            "canManagePurchaseCXP": "Facturas de proveedores y cuentas por pagar (CxP)",
            "canVoidSupplierInvoice": "Anular facturas de proveedores (motivo obligatorio y SoD)",
            "canVoidPayment": "Anular pagos registrados (aprobados o pendientes)",
            "canManagePurchaseOrders": "Órdenes de compra a proveedores",
            "canApprovePurchaseOrders": "Aprobar órdenes de compra a proveedores",
            "canSelfApprovePurchaseOrders": "Auto-aprobar órdenes de compra creadas por el mismo usuario",
            "canManagePurchaseCreditNotes": "Notas de crédito en compras (devoluciones/descuentos)",
            "canManageSuppliers": "Directorio de proveedores y condiciones de pago",
            "canCreateSupplier": "Crear y registrar nuevos proveedores",
            "canExpenses": "Pagos y gastos (comprobantes de egreso)",
            "canManageMinorExpenses": "Gastos menores (comprobantes B13 / compras informales)",
            "canManageRecurringExpenses": "Pagos recurrentes y programados",
            "canManageReceivedECF": "e-CF Recibidos (buzón DGII y aprobación comercial)",
        },
    },
    {
        "name": "Finanzas y Tesorería",
        "perms": [
            "canManageCXC",
            "canManageCXCAdvances",
            "canManageBanks",
            "canBankReconciliation",
            "canManageCXP",
        ],
        "labels": {
            "canManageCXC": "Cuentas por cobrar (CxC)",
            "canManageCXCAdvances": "Anticipos de clientes (registro y aplicación)",
            "canManageBanks": "Bancos y cajas (cuentas, movimientos y transferencias)",
            "canBankReconciliation": "Conciliación bancaria (carga de extractos y cuadre)",
            "canManageCXP": "Cuentas por pagar (CxP general)",
        },
    },
    {
        "name": "Operaciones y Portal",
        "perms": [
            "canManageContracts",
            "canManageClientPortal",
        ],
        "labels": {
            "canManageContracts": "Contratos de servicio y facturación recurrente automática",
            "canManageClientPortal": "Administración del portal de clientes (autoservicio y PIN)",
        },
    },
    {
        "name": "Contabilidad",
        "perms": [
            "canAccounting",
            "canAccountingDashboard",
            "canAccountingChart",
            "canAccountingJournal",
            "canAccountingReports",
            "canAccountingFixedAssets",
            "canAccountingFiscalPeriods",
            "canAccountingSettings",
        ],
        "labels": {
            "canAccounting": "Control general de contabilidad (maestro)",
            "canAccountingDashboard": "Dashboard contable y KPI financieros",
            "canAccountingChart": "Catálogo de cuentas y saldos iniciales",
            "canAccountingJournal": "Entradas de diario y libro diario",
            "canAccountingReports": "Estados financieros y balances oficiales",
            "canAccountingFixedAssets": "Activos fijos y depreciación contable",
            "canAccountingFiscalPeriods": "Períodos fiscales y cierre contable",
            "canAccountingSettings": "Configuración contable y reglas de contabilización",
        },
    },
    {
        "name": "Reportes y Análisis",
        "perms": [
            "canReportsSales",
            "canReportsAdmin",
            "canReportsFinancial",
            "canReportsAccounting",
            "canReportsFiscal",
            "canReportsHR",
            "canAccountingExport",
            "canViewBI",
        ],
        "labels": {
            "canReportsSales": "Reportes de ventas",
            "canReportsAdmin": "Reportes administrativos y compras (CxC, CxP, transacciones)",
            "canReportsFinancial": "Reportes financieros (flujo de caja)",
            "canReportsAccounting": "Reportes contables (estados, balanza y libros)",
            "canReportsFiscal": "Reportes fiscales y DGII (606, 607, 608, 623, IT-1)",
            "canReportsHR": "Reportes de nómina y RRHH (TSS, IR-18, DGTs, vacaciones)",
            "canAccountingExport": "Exportación contable (QuickBooks, Alegra y formatos externos)",
            "canViewBI": "Inteligencia de negocio (BI)",
        },
    },
    {
        "name": "Nómina y Recursos Humanos",
        "perms": [
            "canHR",
            "canHRDashboard",
            "canHREmployees",
            "canHRAttendance",
            "canHRVacations",
            "canHRPayroll",
            "canHROffboarding",
            "canHRAuthorizations",
            "canHRDevelopment",
            "canHRSettings",
        ],
        "labels": {
            "canHR": "Control general de RRHH y Nómina (maestro)",
            "canHRDashboard": "Dashboard de RRHH y métricas de personal",
            "canHREmployees": "Gestión de empleados, ficha 360°, organigrama e incidencias",
            "canHRAttendance": "Control de asistencia y marcas de reloj biométrico",
            "canHRVacations": "Vacaciones, permisos y licencias laborales",
            "canHRPayroll": "Procesamiento de nómina, horas extras, novedades TSS y recibos",
            "canHROffboarding": "Desvinculaciones y cálculo de prestaciones (liquidaciones)",
            "canHRAuthorizations": "Bandeja de autorizaciones de solicitudes de personal",
            "canHRDevelopment": "Evaluaciones de desempeño y capacitaciones",
            "canHRSettings": "Configuración de nómina, posiciones, departamentos y parámetros legales",
        },
    },
    {
        "name": "Configuración y Empresa",
        "perms": [
            "canModifySettings",
            "canManageCompanySettings",
            "canManageTaxes",
            "canManageSequences",
            "canManageUsers",
            "canCertifyDGII",
            "canExportData",
            "canViewSubscription",
        ],
        "labels": {
            "canModifySettings": "Ajustes generales y control maestro de configuración",
            "canManageCompanySettings": "Datos de la empresa, sucursales, proyectos y logo",
            "canManageTaxes": "Configuración de impuestos, tasas ITBIS, retenciones y alertas",
            "canManageSequences": "Secuencias de comprobantes fiscales (NCF / e-NCF)",
            "canManageUsers": "Gestión de equipo, colaboradores y permisos",
            "canCertifyDGII": "Certificación de comprobantes electrónicos (e-CF)",
            "canExportData": "Exportación masiva de datos de empresa (CSV)",
            "canViewSubscription": "Consulta de plan, suscripción y consumo",
        },
    },
    {
        "name": "Sistema y Auditoría",
        "perms": [
            "canViewAuditLog",
            "canViewSystemJobs",
            "canToggleSandbox",
            "canManageNotes",
            "canUseChatbot",
            "isPosSupervisor",
            "canSupervisePOS",
            "canApprovePayments",
            "canApprovePayroll",
            "canApproveExpenses",
            "canManageAPI",
        ],
        "labels": {
            "canViewAuditLog": "Registro de auditoría y trazabilidad de eventos",
            "canViewSystemJobs": "Monitor de procesos y tareas en segundo plano (Jobs)",
            "canToggleSandbox": "Modo de pruebas (Sandbox / Producción)",
            "canManageNotes": "Gestor de notas y recordatorios rápidos",
            "canUseChatbot": "Asistente inteligente con IA",
            "isPosSupervisor": "Supervisor de caja (POS)",
            "canSupervisePOS": "Supervisión avanzada de POS",
            "canApprovePayments": "Aprobar pagos a proveedores",
            "canApprovePayroll": "Autorizar pagos de nómina",
            "canApproveExpenses": "Aprobar gastos de empresa",
            "canManageAPI": "API y Desarrolladores (acceso al portal, documentación y credenciales API REST)",
        },
    },
    {
        "name": "Autorizaciones",
        "perms": ["canAssignApprovers"],
        "labels": {
            "canAssignApprovers": "Asignar usuarios aprobadores y configurar autorizaciones",
        },
    },
    {
        "name": "Activos Fijos",
        "perms": ["canManageTools"],
        "labels": {
            "canManageTools": "Gestión de activos y herramientas",
        },
    },
]

def resolve_permissions(role: str, overrides: dict | None = None) -> dict:
    base = dict(ROLES_PRESETS.get(role, ROLES_PRESETS["consulta"]))
    if overrides:
        for k, v in overrides.items():
            if k in ALL_PERMISSION_KEYS and isinstance(v, bool):
                base[k] = v
    return base

def detect_role_from_permissions(permissions: dict) -> str:
    """Detecta qué preset coincide exactamente con los permisos dados."""
    for role, preset in ROLES_PRESETS.items():
        if all(permissions.get(k) == v for k, v in preset.items()):
            return role
    return "personalizado"

def check_document_limit_exceeded(owner_uid, company_id=None, sandbox=True):
    """
    Verifica si la empresa ha excedido su límite de documentos emitidos.
    Retorna (excedido, mensaje_advertencia_o_error).
    """
    if sandbox:
        return False, ""

    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    if not profile:
        return False, ""

    document_limit = profile.get('documentLimit')
    if not document_limit:
        return False, ""
        
    try:
        document_limit = int(document_limit)
    except ValueError:
        return False, ""
        
    billing_day = profile.get('billingDay', 1)
    stats = DatabaseService.get_invoice_stats(owner_uid, billing_day, company_id=company_id)
    docs_used = stats['prod_current_cycle']
    
    if docs_used >= document_limit:
        from app.utils.plan_limits import is_resource_excess_blocked
        if is_resource_excess_blocked(profile, 'documents'):
            return True, f"Has alcanzado el límite de {document_limit} documentos contratados en tu plan y tienes bloqueada la emisión de comprobantes adicionales en tu suscripción. Puedes habilitar adicionales en Suscripción."
        additional_cost = float(profile.get('additionalDocumentCost', 0.0))
        if additional_cost > 0:
            return False, f"Aviso: Has alcanzado el límite de {document_limit} documentos contratados. Este comprobante tendrá un costo adicional de USD $ {additional_cost:.2f}."
        else:
            return False, f"Aviso: Has alcanzado el límite de {document_limit} documentos contratados en tu plan mensual."
            
    return False, ""


def _company_has_issued_documents(owner_uid, sandbox=True, company_id=None):
    """Retorna True si la empresa tiene al menos un documento emitido (no borrador, no cotización)."""
    invoices = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    for inv in invoices:
        if not inv.get('isQuotation') and inv.get('status') not in ('Borrador', 'Anulada', 'Pagado pero no emitido'):
            return True
    return False


# =========================================================================
# CONTROLADORES DE RUTA - AUTENTICACIÓN
# =========================================================================
# =========================================================================
# CATÁLOGO DE ARTÍCULOS
# =========================================================================
@web_invoices_bp.route('/items')
def list_items():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCatalog'):
        return render_template('auth/restricted.html', feature_name="Catálogo de Productos", required_permission="canManageCatalog"), 403
    owner_uid = session['user']['ownerUID']
    # Use the same company resolution as the contracts module when the session
    # does not carry a selected company (e.g. after quotation conversion).
    company_id = session.get('selected_company_id') or _resolve_company_id(owner_uid)
    sandbox = session.get('is_sandbox_mode', True)
    
    items = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    
    if request.args.get('export') == 'csv':
        import io
        from datetime import datetime
        output = io.StringIO()
        writer = csv.writer(output, quoting=csv.QUOTE_ALL)
        writer.writerow(["Código SKU", "Código de Barra", "Nombre / Descripción", "Categoría", "Tipo", "Medida", "Ubicación Pasillo", "Tasa ITBIS", "Costo Unitario", "Precio Venta", "Existencia/Stock", "Estado"])
        for item in items:
            writer.writerow([
                item.get("code", "S/C"),
                item.get("barcode", ""),
                item.get("name", ""),
                item.get("categoryId", "general"),
                item.get("type", "Bien"),
                item.get("unit", "Unidad"),
                item.get("rackLocation", ""),
                f"{item.get('itbisRate', 0.18):.2%}",
                f"{item.get('costPrice', 0.0):.2f}",
                f"{item.get('price', 0.0):.2f}",
                f"{item.get('totalStock', 0.0):.2f}" if item.get('type', 'Bien') == 'Bien' else "N/A",
                "Activo" if item.get("isActive", True) else "Inactivo"
            ])
        dest = io.BytesIO()
        dest.write(b'\xef\xbb\xbf')  # UTF-8 BOM
        dest.write(output.getvalue().encode('utf-8'))
        dest.seek(0)
        filename = f"catalogo_general_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.csv"
        return send_file(
            dest,
            mimetype="text/csv",
            as_attachment=True,
            download_name=filename
        )

    return render_template('items/list.html', active_page='items', items=items)

@web_invoices_bp.route('/items/new', methods=['GET', 'POST'])
def new_item():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCatalog'):
        return render_template('auth/restricted.html', feature_name="Nuevo Artículo", required_permission="canManageCatalog"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    if request.method == 'POST':
        item_id = str(uuid.uuid4())
        cost_price = float(request.form.get('costPrice') or 0.0)
        pricing_mode = PricingService.normalize_mode(request.form.get('pricingMode', 'amount'))
        markup_percentage = request.form.get('markupPercentage') or None
        if pricing_mode != PricingService.MODE_MARKUP:
            markup_percentage = None
        price = float(PricingService.compute_price(
            cost_price,
            pricing_mode,
            markup_percentage=markup_percentage,
            explicit_price=request.form.get('price'),
        ))
        item_dict = {
            "code": request.form.get('code', ''),
            "barcode": request.form.get('barcode', '').strip(),
            "branchId": request.form.get('branchId') or session.get('selected_branch_id') or 'default-sucursal-principal',
            "costPrice": cost_price,
            "categoryId": request.form.get('categoryId', 'general').strip(),
            "type": request.form.get('type', 'Bien'),
            "name": request.form['name'],
            "price": price,
            "pricingMode": pricing_mode,
            "markupPercentage": markup_percentage,
            "priceSource": request.form.get('priceSource', 'markup' if pricing_mode == 'markup' else 'manual'),
            "priceCalculationBase": 'costPrice' if pricing_mode == 'markup' else '',
            "unit": request.form.get('unit', 'Unidad'),
            "itbisRate": float(request.form.get('itbisRate', 0.18)),
            "minStock": float(request.form.get('minStock') or 0.0),
            "rackLocation": request.form.get('rackLocation', ''),
            "totalStock": 0.0,
            "codigoImpuesto": request.form.get('codigoImpuesto', '').strip(),
            "tasaImpuestoAdicional": float(request.form.get('tasaImpuestoAdicional') or 0.0),
            "gradosAlcohol": float(request.form.get('gradosAlcohol') or 0.0),
            "cantidadReferencia": float(request.form.get('cantidadReferencia') or 0.0),
            "subcantidad": float(request.form.get('subcantidad') or 0.0),
            "precioReferencia": float(request.form.get('precioReferencia') or 0.0),
            "isActive": 'isActive' in request.form or request.form.get('isActive') == 'true',
            "supplierName": request.form.get('supplierName', '').strip(),
            "wholesalePrice": float(request.form.get('wholesalePrice') or 0.0),
            "brand": request.form.get('brand', '').strip(),
            "maxStock": float(request.form.get('maxStock') or 0.0),
            "trackLots": 'trackLots' in request.form or request.form.get('trackLots') == 'true',
            "imageUrl": request.form.get('imageUrl', '').strip()
        }
        
        DatabaseService.save_item(owner_uid, item_id, item_dict, company_id=company_id, sandbox=sandbox)
        flash('Artículo añadido al catálogo de ventas.', 'success')
        return redirect(url_for('web_invoices.list_items'))
        
    categories = DatabaseService.get_categories(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    units = DatabaseService.get_measurement_units(owner_uid, sandbox=sandbox, company_id=company_id)
    dgii_units = DatabaseService.get_dgii_official_units()
    return render_template('items/form.html', active_page='items', item=None, categories=categories, units=units, dgii_units=dgii_units)

@web_invoices_bp.route('/items/<item_id>/edit', methods=['GET', 'POST'])
def edit_item(item_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCatalog'):
        return render_template('auth/restricted.html', feature_name="Editar Artículo", required_permission="canManageCatalog"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    items = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    item = next((it for it in items if it['id'] == item_id), None)
    
    if not item:
        flash('Artículo no encontrado.', 'error')
        return redirect(url_for('web_invoices.list_items'))
        
    if request.method == 'POST':
        cost_price = float(request.form.get('costPrice') or 0.0)
        pricing_mode = PricingService.normalize_mode(
            request.form.get('pricingMode', item.get('pricingMode', 'amount'))
        )
        markup_percentage = request.form.get('markupPercentage') or item.get('markupPercentage')
        if pricing_mode != PricingService.MODE_MARKUP:
            markup_percentage = None
        price = float(PricingService.compute_price(
            cost_price,
            pricing_mode,
            markup_percentage=markup_percentage,
            explicit_price=request.form.get('price', item.get('price')),
        ))
        item_dict = {
            "code": request.form.get('code', ''),
            "barcode": request.form.get('barcode', '').strip(),
            "branchId": request.form.get('branchId') or item.get('branchId') or session.get('selected_branch_id') or 'default-sucursal-principal',
            "costPrice": cost_price,
            "categoryId": request.form.get('categoryId', 'general').strip(),
            "type": request.form.get('type', 'Bien'),
            "name": request.form['name'],
            "price": price,
            "pricingMode": pricing_mode,
            "markupPercentage": markup_percentage,
            "priceSource": request.form.get('priceSource', item.get('priceSource', 'markup' if pricing_mode == 'markup' else 'manual')),
            "priceCalculationBase": 'costPrice' if pricing_mode == 'markup' else '',
            "unit": request.form.get('unit', 'Unidad'),
            "itbisRate": float(request.form.get('itbisRate', 0.18)),
            "minStock": float(request.form.get('minStock') or 0.0),
            "rackLocation": request.form.get('rackLocation', ''),
            "totalStock": float(item.get("totalStock", 0.0)),
            "createdAt": item["createdAt"],
            "codigoImpuesto": request.form.get('codigoImpuesto', '').strip(),
            "tasaImpuestoAdicional": float(request.form.get('tasaImpuestoAdicional') or 0.0),
            "gradosAlcohol": float(request.form.get('gradosAlcohol') or 0.0),
            "cantidadReferencia": float(request.form.get('cantidadReferencia') or 0.0),
            "subcantidad": float(request.form.get('subcantidad') or 0.0),
            "precioReferencia": float(request.form.get('precioReferencia') or 0.0),
            "isActive": 'isActive' in request.form or request.form.get('isActive') == 'true',
            "supplierName": request.form.get('supplierName', '').strip(),
            "wholesalePrice": float(request.form.get('wholesalePrice') or 0.0),
            "brand": request.form.get('brand', '').strip(),
            "maxStock": float(request.form.get('maxStock') or 0.0),
            "trackLots": 'trackLots' in request.form or request.form.get('trackLots') == 'true',
            "imageUrl": request.form.get('imageUrl', '').strip()
        }
        DatabaseService.save_item(owner_uid, item_id, item_dict, company_id=company_id, sandbox=sandbox)
        flash('Artículo del catálogo actualizado.', 'success')
        return redirect(url_for('web_invoices.list_items'))
        
    categories = DatabaseService.get_categories(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    units = DatabaseService.get_measurement_units(owner_uid, sandbox=sandbox, company_id=company_id)
    dgii_units = DatabaseService.get_dgii_official_units()
    return render_template('items/form.html', active_page='items', item=item, categories=categories, units=units, dgii_units=dgii_units)

@web_invoices_bp.route('/items/<item_id>/delete', methods=['POST'])
def delete_item_route(item_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCatalog'):
        return render_template('auth/restricted.html', feature_name="Eliminar Artículo", required_permission="canManageCatalog"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    DatabaseService.delete_item(owner_uid, item_id, company_id=company_id, sandbox=sandbox)
    flash('Artículo eliminado del catálogo.', 'success')
    return redirect(url_for('web_invoices.list_items'))

@web_invoices_bp.route('/items/upload-image', methods=['POST'])
def upload_item_image():
    if 'user' not in session: return jsonify({"success": False, "error": "No autorizado"}), 401
    
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    file = request.files.get('file')
    if not file or not file.filename:
        return jsonify({"success": False, "error": "Archivo no válido"}), 400
        
    try:
        file_data = file.read()
        mime_type = file.mimetype or "image/jpeg"
        filename = f"img_{str(uuid.uuid4())[:8]}_{file.filename}"
        destination_path = f"users/{owner_uid}/item_images/{filename}"
        
        # Guardar en Firebase Storage
        url = DatabaseService.upload_file_to_storage(
            file_data=file_data,
            destination_path=destination_path,
            mime_type=mime_type
        )
        return jsonify({"success": True, "url": url})
    except Exception as e:
        return jsonify({"success": False, "error": html.escape(str(e))}), 500

@web_invoices_bp.route('/items/import-csv', methods=['POST'])
def import_items_csv():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCatalog'):
        return render_template('auth/restricted.html', feature_name="Importar Catálogo CSV", required_permission="canManageCatalog"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    file = request.files.get('csv_file')
    if not file or not file.filename.endswith('.csv'):
        flash('Por favor sube un archivo con formato .csv válido.', 'error')
        return redirect(url_for('web_invoices.list_items'))
        
    try:
        stream = io.StringIO(file.stream.read().decode("utf-8"), newline=None)
        csv_reader = csv.reader(stream)
        
        # Omitir cabecera si existe
        header = next(csv_reader, None)
        
        count = 0
        for row in csv_reader:
            if not row or len(row) < 3: continue
            
            # Formato esperado: code, type, name, price, unit, itbisRate
            code = row[0].strip() if len(row) > 0 else ""
            item_type = row[1].strip() if len(row) > 1 else "Bien"
            name = row[2].strip() if len(row) > 2 else ""
            price = float(row[3].strip()) if len(row) > 3 and row[3].strip() else 0.0
            unit = row[4].strip() if len(row) > 4 else "Unidad"
            itbis_rate = float(row[5].strip()) if len(row) > 5 and row[5].strip() else 0.18
            
            if not name: continue
            
            item_id = str(uuid.uuid4())
            item_dict = {
                "code": code,
                "type": item_type,
                "name": name,
                "price": price,
                "unit": unit,
                "itbisRate": itbis_rate
            }
            DatabaseService.save_item(owner_uid, item_id, item_dict, company_id=company_id, sandbox=sandbox)
            count += 1
            
        flash(f'¡Éxito! Se importaron {count} artículos masivamente al catálogo.', 'success')
    except Exception as e:
        flash(f'Fallo al parsear archivo CSV: {str(e)}', 'error')
        
    return redirect(url_for('web_invoices.list_items'))

@web_invoices_bp.route('/items/download-template')
def download_csv_template():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCatalog'):
        return render_template('auth/restricted.html', feature_name="Descargar Plantilla CSV", required_permission="canManageCatalog"), 403
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["codigo", "tipo_bien_o_servicio", "nombre", "precio", "unidad_medida", "tasa_itbis", "precio_costo", "categoria", "codigo_barra", "codigo_impuesto_selectivo", "tasa_impuesto_selectivo", "proveedor", "precio_mayorista", "marca", "stock_maximo", "imagen_url", "estado"])
    writer.writerow(["PROD-001", "Bien", "Laptop Dell Latitude", "45000.00", "Unidad", "0.18", "35000.00", "Electrónica", "7460123456789", "", "0.0", "Dell SRL", "42000.00", "Dell", "50", "https://example.com/dell.jpg", "Activo"])
    writer.writerow(["SERV-002", "Servicio", "Asesoría Legal por Hora", "3500.00", "Hora", "0.0", "1500.00", "Servicios", "", "", "0.0", "", "3500.00", "", "0", "", "Activo"])
    
    dest = io.BytesIO(output.getvalue().encode('utf-8'))
    return send_file(
        dest,
        mimetype="text/csv",
        as_attachment=True,
        download_name="plantilla_items_vykone.csv"
    )

@web_invoices_bp.route('/inventory/export-stock')
def export_stock_report():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canViewInventoryDashboard'):
        return render_template('auth/restricted.html', feature_name="Reporte de Existencia", required_permission="canViewInventoryDashboard"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    # Obtener almacenes, productos y existencias
    warehouses = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox)
    items = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    stocks = DatabaseService.get_inventory_stock(owner_uid, company_id=company_id, sandbox=sandbox)
    
    # Cruzar datos de existencias para cada item y almacén
    stock_map = {}
    for st in stocks:
        stock_map[f"{st['itemId']}_{st['warehouseId']}"] = st['quantity']
        
    goods = [p for p in items if p.get('type', 'Bien') == 'Bien']
    
    output = io.StringIO()
    writer = csv.writer(output)
    
    headers = ["Codigo SKU", "Nombre / Descripcion", "Categoria", "Marca", "Proveedor Principal", "Ubicacion Pasillo"]
    for wh in warehouses:
        headers.append(f"Stock ({wh.get('name')})")
    headers.extend(["Existencia Total", "Costo Unitario", "Precio Venta", "Valor Total Inventario (Costo)", "Valor Total Inventario (Venta)", "Estado"])
    writer.writerow(headers)
    
    for p in goods:
        qty = float(p.get("totalStock", 0.0))
        cost = float(p.get("costPrice", 0.0))
        price = float(p.get("price", 0.0))
        val_cost = qty * cost
        val_sale = qty * price
        
        row = [
            p.get("code", "S/C"),
            p.get("name", ""),
            p.get("categoryId", "general"),
            p.get("brand", ""),
            p.get("supplierName", ""),
            p.get("rackLocation", ""),
        ]
        # Stock de cada almacén
        for wh in warehouses:
            wh_qty = stock_map.get(f"{p['id']}_{wh['id']}", 0.0)
            row.append(f"{wh_qty:.2f}")
            
        row.extend([
            f"{qty:.2f}",
            f"{cost:.2f}",
            f"{price:.2f}",
            f"{val_cost:.2f}",
            f"{val_sale:.2f}",
            "Activo" if p.get("isActive", True) else "Inactivo"
        ])
        writer.writerow(row)
        
    timestamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
    dest = io.BytesIO()
    dest.write(b'\xef\xbb\xbf')  # UTF-8 BOM
    dest.write(output.getvalue().encode('utf-8'))
    dest.seek(0)
    return send_file(
        dest,
        mimetype="text/csv",
        as_attachment=True,
        download_name=f"inventario_almacen_{timestamp}.csv"
    )


# =========================================================================
# LISTAS DE PRECIOS (PRICE LISTS)
# =========================================================================
@web_invoices_bp.route('/price-lists')
def list_price_lists():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManagePriceLists'):
        return render_template('auth/restricted.html', feature_name="Listas de Precios", required_permission="canManagePriceLists"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    price_lists = DatabaseService.get_price_lists(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    return render_template('price_lists/list.html', active_page='price_lists', price_lists=price_lists)

@web_invoices_bp.route('/price-lists/new', methods=['GET', 'POST'])
def new_price_list():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    if request.method == 'POST':
        list_id = str(uuid.uuid4())
        list_dict = {
            "name": request.form.get('name', '').strip(),
            "description": request.form.get('description', '').strip(),
            "isDefault": 'isDefault' in request.form,
            "isActive": True
        }
        if not list_dict["name"]:
            flash('El nombre de la lista de precios es obligatorio.', 'error')
            return render_template('price_lists/form.html', active_page='price_lists', price_list=None)

        DatabaseService.save_price_list(owner_uid, list_id, list_dict, company_id=company_id, sandbox=sandbox)
        flash('Lista de precios creada exitosamente.', 'success')
        return redirect(url_for('web_invoices.list_price_lists'))

    return render_template('price_lists/form.html', active_page='price_lists', price_list=None)

@web_invoices_bp.route('/price-lists/<list_id>/edit', methods=['GET', 'POST'])
def edit_price_list(list_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    price_list = DatabaseService.get_price_list(owner_uid, list_id, company_id=company_id, sandbox=sandbox)
    if not price_list:
        flash('Lista de precios no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_price_lists'))

    if request.method == 'POST':
        list_dict = {
            "name": request.form.get('name', '').strip(),
            "description": request.form.get('description', '').strip(),
            "isDefault": 'isDefault' in request.form,
            "isActive": 'isActive' in request.form,
            "createdAt": price_list.get("createdAt")
        }
        if not list_dict["name"]:
            flash('El nombre de la lista de precios es obligatorio.', 'error')
            return render_template('price_lists/form.html', active_page='price_lists', price_list=price_list)

        DatabaseService.save_price_list(owner_uid, list_id, list_dict, company_id=company_id, sandbox=sandbox)
        flash('Lista de precios actualizada exitosamente.', 'success')
        return redirect(url_for('web_invoices.list_price_lists'))

    return render_template('price_lists/form.html', active_page='price_lists', price_list=price_list)

@web_invoices_bp.route('/price-lists/<list_id>/delete', methods=['POST'])
def delete_price_list(list_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    DatabaseService.delete_price_list(owner_uid, list_id, company_id=company_id, sandbox=sandbox)
    flash('Lista de precios eliminada.', 'success')
    return redirect(url_for('web_invoices.list_price_lists'))

@web_invoices_bp.route('/price-lists/<list_id>/items', methods=['GET', 'POST'])
def manage_price_list_items(list_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    price_list = DatabaseService.get_price_list(owner_uid, list_id, company_id=company_id, sandbox=sandbox)
    if not price_list:
        flash('Lista de precios no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_price_lists'))

    if request.method == 'POST':
        action = request.form.get('action', '')
        if action == 'apply_bulk_discount':
            bulk_disc = float(request.form.get('bulk_discount_percentage') or 0.0)
            items = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
            count = 0
            for it in items:
                base_p = float(it.get('price') or 0.0)
                calc_p = round(base_p * (1.0 - (bulk_disc / 100.0)), 2)
                p_dict = {
                    "price": calc_p,
                    "basePrice": base_p,
                    "pricingMode": "discount",
                    "discountPercentage": bulk_disc,
                    "costPrice": float(it.get('costPrice') or 0.0),
                    "wholesalePrice": float(it.get('wholesalePrice') or 0.0)
                }
                DatabaseService.save_price_list_item(owner_uid, list_id, it['id'], p_dict, company_id=company_id, sandbox=sandbox)
                count += 1
            flash(f'Descuento del {bulk_disc}% aplicado exitosamente a {count} productos.', 'success')
            return redirect(url_for('web_invoices.manage_price_list_items', list_id=list_id))

        item_id = request.form.get('item_id', '')

        if not item_id:
            flash('Debes seleccionar un producto.', 'error')
        elif request.form.get('delete_price') == '1':
            DatabaseService.delete_price_list_item(owner_uid, list_id, item_id, company_id=company_id, sandbox=sandbox)
            flash('Precio eliminado de la lista.', 'success')
        else:
            pricing_mode = request.form.get('pricingMode', 'fixed')
            discount_pct = float(request.form.get('discountPercentage') or 0.0)
            base_price = float(request.form.get('basePrice') or 0.0)
            cost_price = float(request.form.get('costPrice') or 0.0)
            wholesale_price = float(request.form.get('wholesalePrice') or 0.0)

            # Si no se pasó base_price en el form, obtener del item
            if base_price <= 0.0:
                item_obj = DatabaseService.get_item(owner_uid, item_id, company_id=company_id, sandbox=sandbox)
                if item_obj:
                    base_price = float(item_obj.get('price') or 0.0)

            if pricing_mode == 'discount' or (discount_pct > 0 and 'price' not in request.form):
                pricing_mode = 'discount'
                price = round(base_price * (1.0 - (discount_pct / 100.0)), 2)
            else:
                price = float(request.form.get('price') or 0.0)
                if base_price > 0 and price > 0:
                    discount_pct = round(((base_price - price) / base_price) * 100.0, 2)

            price_dict = {
                "price": price,
                "basePrice": base_price,
                "pricingMode": pricing_mode,
                "discountPercentage": discount_pct,
                "costPrice": cost_price,
                "wholesalePrice": wholesale_price
            }
            DatabaseService.save_price_list_item(owner_uid, list_id, item_id, price_dict, company_id=company_id, sandbox=sandbox)
            flash('Precio asignado exitosamente.', 'success')
        return redirect(url_for('web_invoices.manage_price_list_items', list_id=list_id))

    items = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    price_list_items = DatabaseService.get_price_list_items(owner_uid, list_id, company_id=company_id, sandbox=sandbox)

    # Combinar items con sus precios en la lista
    catalog = []
    for item in items:
        item_copy = dict(item)
        price_data = price_list_items.get(item['id'], {})
        has_price = item['id'] in price_list_items
        item_copy['hasPrice'] = has_price
        item_copy['pricingMode'] = price_data.get('pricingMode', 'fixed')
        item_copy['discountPercentage'] = float(price_data.get('discountPercentage', 0.0))
        base_p = float(item.get('price') or 0.0)
        item_copy['basePrice'] = base_p

        if has_price and item_copy['pricingMode'] == 'discount':
            disc = item_copy['discountPercentage']
            item_copy['listPrice'] = round(base_p * (1.0 - (disc / 100.0)), 2)
        else:
            item_copy['listPrice'] = float(price_data.get('price', base_p if not has_price else 0.0))

        item_copy['listCostPrice'] = float(price_data.get('costPrice') or item.get('costPrice') or 0.0)
        item_copy['listWholesalePrice'] = float(price_data.get('wholesalePrice') or item.get('wholesalePrice') or 0.0)
        catalog.append(item_copy)

    return render_template('price_lists/items.html', active_page='price_lists',
                          price_list=price_list, catalog=catalog)

@web_invoices_bp.route('/price-lists/ajax_get_price', methods=['POST'])
def ajax_get_price_list_price():
    if 'user' not in session: return jsonify({"success": False, "error": "No autorizado"}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    price_list_id = request.form.get('price_list_id', '')
    item_id = request.form.get('item_id', '')

    if not price_list_id or not item_id:
        return jsonify({"success": False, "error": "Faltan parámetros"}), 400

    price_list_items = DatabaseService.get_price_list_items(owner_uid, price_list_id, company_id=company_id, sandbox=sandbox)
    price_data = price_list_items.get(item_id, {})
    pricing_mode = price_data.get('pricingMode', 'fixed')
    discount_pct = float(price_data.get('discountPercentage', 0.0))
    raw_price = float(price_data.get('price', 0.0))

    if pricing_mode == 'discount':
        item_obj = DatabaseService.get_item(owner_uid, item_id, company_id=company_id, sandbox=sandbox)
        base_p = float(item_obj.get('price', 0.0)) if item_obj else float(price_data.get('basePrice', 0.0))
        effective_price = round(base_p * (1.0 - (discount_pct / 100.0)), 2)
    else:
        effective_price = raw_price

    return jsonify({
        "success": True,
        "price": effective_price,
        "pricingMode": pricing_mode,
        "discountPercentage": discount_pct,
        "costPrice": price_data.get('costPrice', 0.0),
        "wholesalePrice": price_data.get('wholesalePrice', 0.0)
    })


@web_invoices_bp.route('/price-lists/ajax_create', methods=['POST'])
def ajax_create_price_list():
    """Endpoint AJAX para crear una lista de precios desde el formulario de documento."""
    if 'user' not in session:
        return jsonify({'success': False, 'error': 'No autorizado'}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    tipo = (data.get('tipo') or '').strip()
    if not name:
        return jsonify({'success': False, 'error': 'El nombre es obligatorio'}), 400
    if not tipo:
        return jsonify({'success': False, 'error': 'El tipo es obligatorio'}), 400
    list_id = str(uuid.uuid4())
    list_dict = {
        'name': name,
        'tipo': tipo,
        'description': (data.get('description') or '').strip(),
        'isDefault': False,
        'isActive': True,
    }
    DatabaseService.save_price_list(owner_uid, list_id, list_dict, company_id=company_id, sandbox=sandbox)
    return jsonify({'success': True, 'id': list_id, 'name': name, 'tipo': tipo})


@web_invoices_bp.route('/categories/ajax_create', methods=['POST'])
def ajax_create_category():
    """Endpoint AJAX para crear una categoría desde el formulario de producto."""
    if 'user' not in session:
        return jsonify({'success': False, 'error': 'No autorizado'}), 401
    if not check_permission('canClients'):
        return jsonify({'success': False, 'error': 'Permiso insuficiente'}), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'success': False, 'error': 'El nombre de la categoría es obligatorio'}), 400

    existing = DatabaseService.get_categories(owner_uid, company_id=company_id, sandbox=sandbox)
    for cat in existing:
        if cat.get('name', '').strip().lower() == name.lower():
            return jsonify({'success': True, 'id': cat['id'], 'name': cat['name'], 'already_existed': True})

    import unicodedata
    import re
    slug = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode('ascii')
    slug = re.sub(r'[^\w\s-]', '', slug).strip().lower()
    slug = re.sub(r'[-\s]+', '-', slug)
    if not slug:
        slug = str(uuid.uuid4())[:8]

    existing_ids = {cat.get("id") for cat in existing}
    if slug in existing_ids:
        slug = f"{slug}-{uuid.uuid4().hex[:4]}"

    branch_id = g.get('branch_id') or session.get('selected_branch_id') or 'default-sucursal-principal'
    project_id = g.get('project_id') if g.get('project_id') != '__no_project__' else None

    cat_dict = {
        'id': slug,
        'name': name,
        'description': (data.get('description') or '').strip(),
        'branchId': branch_id,
        'projectId': project_id,
        'createdAt': datetime.now(timezone.utc).isoformat()
    }
    DatabaseService.save_category(owner_uid, slug, cat_dict, sandbox=sandbox, company_id=company_id)
    return jsonify({'success': True, 'id': slug, 'name': name})


@web_invoices_bp.route('/units/ajax_create', methods=['POST'])
def ajax_create_measurement_unit():
    """Endpoint AJAX para crear una unidad de medida desde el formulario de producto."""
    if 'user' not in session:
        return jsonify({'success': False, 'error': 'No autorizado'}), 401
    if not (check_permission('canManageCatalog') or check_permission('canClients') or check_permission('canManageInventory')):
        return jsonify({'success': False, 'error': 'Permiso insuficiente'}), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    symbol = (data.get('symbol') or '').strip()
    dgii_code = str(data.get('dgiiCode') or '43').strip()

    if not name:
        return jsonify({'success': False, 'error': 'El nombre de la unidad es obligatorio'}), 400

    existing_units = DatabaseService.get_measurement_units(owner_uid, company_id=company_id, sandbox=sandbox)
    for u in existing_units:
        if u.get('name', '').strip().lower() == name.lower():
            display = f"{u['name']} ({u['symbol']})" if u.get('symbol') else u['name']
            return jsonify({
                'success': True,
                'id': u['id'],
                'name': u['name'],
                'symbol': u.get('symbol', ''),
                'dgiiCode': u.get('dgiiCode', '43'),
                'display': display,
                'already_existed': True
            })

    import unicodedata
    import re
    slug = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode('ascii')
    slug = re.sub(r'[^\w\s-]', '', slug).strip().lower()
    slug = re.sub(r'[-\s]+', '-', slug)
    if not slug:
        slug = str(uuid.uuid4())[:8]

    existing_ids = {u.get("id") for u in existing_units}
    if slug in existing_ids:
        slug = f"{slug}-{uuid.uuid4().hex[:4]}"

    unit_dict = {
        'id': slug,
        'name': name,
        'symbol': symbol,
        'dgiiCode': dgii_code,
        'isCustom': True,
        'createdAt': datetime.now(timezone.utc).isoformat()
    }
    DatabaseService.save_measurement_unit(owner_uid, slug, unit_dict, sandbox=sandbox, company_id=company_id)
    display = f"{name} ({symbol})" if symbol else name
    return jsonify({
        'success': True,
        'id': slug,
        'name': name,
        'symbol': symbol,
        'dgiiCode': dgii_code,
        'display': display
    })


@web_invoices_bp.route('/api/quick-create-product', methods=['POST'])
def quick_create_product():
    """Endpoint AJAX para crear un producto rápido desde el formulario de documento."""
    if 'user' not in session:
        return jsonify({'success': False, 'error': 'No autorizado'}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'success': False, 'error': 'El nombre es obligatorio'}), 400
    price = float(data.get('price', 0))
    if price < 0:
        return jsonify({'success': False, 'error': 'El precio no puede ser negativo'}), 400
    item_type = data.get('type', 'Bien')
    itbis_rate = float(data.get('itbisRate', 0.18))
    cost_price = float(data.get('costPrice', 0))
    item_id = str(uuid.uuid4())
    code = data.get('code') or ('ITEM-' + item_id[:6].upper())
    item_dict = {
        'code': code,
        'type': item_type,
        'name': name,
        'price': price,
        'unit': data.get('unit', 'Unidad'),
        'itbisRate': itbis_rate,
        'costPrice': cost_price,
        'categoryId': data.get('categoryId', 'general'),
        'totalStock': 0.0,
        'minStock': 0.0,
        'trackLots': bool(data.get('trackLots', False)),
        'isActive': True,
    }
    DatabaseService.save_item(owner_uid, item_id, item_dict, company_id=company_id, sandbox=sandbox)
    return jsonify({'success': True, 'item': {'id': item_id, 'code': code, 'name': name, 'price': price, 'type': item_type, 'itbisRate': itbis_rate, 'costPrice': cost_price, 'unit': data.get('unit', 'Unidad'), 'trackLots': bool(data.get('trackLots', False))}})


# =========================================================================
# GESTIÓN DE INVENTARIO Y ALMACENES
# =========================================================================
@web_invoices_bp.route('/inventory')
def inventory_dashboard():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canViewInventoryDashboard'):
        return render_template('auth/restricted.html', feature_name="Inventario y Almacén", required_permission="canViewInventoryDashboard"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    # Obtener almacenes, productos y existencias. El catálogo está cacheado;
    # el stock se carga una sola vez y se indexa para evitar consultas N+1.
    warehouses = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox)
    items = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    stocks = DatabaseService.get_inventory_stock(owner_uid, company_id=company_id, sandbox=sandbox)
    
    # Cruzar datos de existencias para cada item y almacén
    stock_map = {}
    for st in stocks:
        stock_map[f"{st['itemId']}_{st['warehouseId']}"] = st['quantity']
        
    items_with_stock = []
    low_stock_alerts = []
    
    for it in items:
        # Solo controlamos inventario para ítems de tipo 'Bien'
        if it.get('type', 'Bien') == 'Bien':
            wh_stocks = {}
            for wh in warehouses:
                wh_stocks[wh['id']] = stock_map.get(f"{it['id']}_{wh['id']}", 0.0)
            
            it['warehouse_stocks'] = wh_stocks
            items_with_stock.append(it)
            
            # Alerta si totalStock es menor o igual a minStock y minStock > 0
            if it.get('totalStock', 0.0) <= it.get('minStock', 0.0) and it.get('minStock', 0.0) > 0:
                low_stock_alerts.append(it)
                
    return render_template(
        'inventario/dashboard.html',
        active_page='inventory',
        warehouses=warehouses,
        items=items_with_stock,
        low_stock_alerts=low_stock_alerts
    )

@web_invoices_bp.route('/inventory/warehouses')
def inventory_warehouses():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageWarehouses'):
        return render_template('auth/restricted.html', feature_name="Almacenes", required_permission="canManageWarehouses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    warehouses = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox)
    return render_template('inventario/almacenes.html', active_page='inventory', warehouses=warehouses)

@web_invoices_bp.route('/inventory/warehouses/new', methods=['GET', 'POST'])
def new_warehouse():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageWarehouses'):
        return render_template('auth/restricted.html', feature_name="Nuevo Almacén", required_permission="canManageWarehouses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    if request.method == 'POST':
        warehouse_id = str(uuid.uuid4())
        wh_dict = {
            "name": request.form['name'],
            "description": request.form.get('description', ''),
            "address": request.form.get('address', ''),
            "branchId": request.form.get('branchId', 'default-sucursal-principal'),
            "projectId": request.form.get('projectId') or session.get('selected_project_id') or None,
            "isDefault": request.form.get('isDefault') == 'true'
        }
        profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
        wh_limit = int(profile.get('warehouseLimit', 0)) if profile else 0
        existing_whs = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox)

        from app.utils.plan_limits import is_resource_excess_blocked
        if is_resource_excess_blocked(profile, 'warehouses') and wh_limit > 0 and len(existing_whs) >= wh_limit:
            flash(f"No se puede registrar el almacén. Has alcanzado el límite de {wh_limit} almacenes contratados en tu plan y tienes bloqueada la creación de almacenes adicionales en tu suscripción. Puedes habilitar adicionales en Suscripción.", 'error')
            return redirect(url_for('web_invoices.inventory_warehouses'))

        DatabaseService.save_warehouse(owner_uid, warehouse_id, wh_dict, company_id=company_id, sandbox=sandbox)
        if wh_limit > 0 and len(existing_whs) >= wh_limit:
            wh_extra_cost = float(profile.get('additionalWarehouseCost', 0.0)) if profile else 0.0
            flash(f"Almacén '{wh_dict['name']}' registrado exitosamente. Has superado el límite base de {wh_limit} almacenes de tu plan (costo adicional: USD ${wh_extra_cost:.2f}/mes).", 'info')
        else:
            flash('Almacén registrado exitosamente.', 'success')
        return redirect(url_for('web_invoices.inventory_warehouses'))
        
    branches = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=sandbox)
    warehouses = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox)
    return render_template('inventario/warehouse_form.html', active_page='inventory', warehouse=None, branches=branches, warehouses=warehouses)

@web_invoices_bp.route('/inventory/warehouses/<warehouse_id>/edit', methods=['GET', 'POST'])
def edit_warehouse(warehouse_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageWarehouses'):
        return render_template('auth/restricted.html', feature_name="Editar Almacén", required_permission="canManageWarehouses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    warehouses = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox)
    warehouse = next((w for w in warehouses if w['id'] == warehouse_id), None)
    if not warehouse:
        flash('Almacén no encontrado.', 'error')
        return redirect(url_for('web_invoices.inventory_warehouses'))
        
    if request.method == 'POST':
        is_default = request.form.get('isDefault') == 'true'
        if warehouse_id == 'default-almacen-principal' and not is_default:
            # Si sólo hay un almacén o es el default del sistema y se intenta desmarcar, verificar si hay otro
            other_defaults = [w for w in warehouses if w['id'] != warehouse_id and w.get('isDefault')]
            if not other_defaults:
                is_default = True
        wh_dict = {
            "name": request.form['name'],
            "description": request.form.get('description', ''),
            "address": request.form.get('address', ''),
            "branchId": request.form.get('branchId', 'default-sucursal-principal'),
            "projectId": request.form.get('projectId') or warehouse.get('projectId') or session.get('selected_project_id') or None,
            "isDefault": is_default,
            "createdAt": warehouse["createdAt"]
        }
        DatabaseService.save_warehouse(owner_uid, warehouse_id, wh_dict, company_id=company_id, sandbox=sandbox)
        flash('Almacén actualizado correctamente.', 'success')
        return redirect(url_for('web_invoices.inventory_warehouses'))
        
    branches = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=sandbox)
    return render_template('inventario/warehouse_form.html', active_page='inventory', warehouse=warehouse, branches=branches, warehouses=warehouses)

@web_invoices_bp.route('/inventory/warehouses/<warehouse_id>/delete', methods=['POST'])
def delete_warehouse_route(warehouse_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageWarehouses'):
        return render_template('auth/restricted.html', feature_name="Eliminar Almacén", required_permission="canManageWarehouses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    # Evitar borrar el almacén predeterminado si es el único
    warehouses = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox)
    if len(warehouses) <= 1:
        flash('Debe mantener al menos un almacén activo en el sistema.', 'error')
        return redirect(url_for('web_invoices.inventory_warehouses'))
        
    DatabaseService.delete_warehouse(owner_uid, warehouse_id, company_id=company_id, sandbox=sandbox)
    flash('Almacén eliminado correctamente.', 'success')
    return redirect(url_for('web_invoices.inventory_warehouses'))

@web_invoices_bp.route('/inventory/transactions')
def inventory_transactions():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canInventoryAdjustments'):
        return render_template('auth/restricted.html', feature_name="Movimientos de Inventario", required_permission="canInventoryAdjustments"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    txs = DatabaseService.get_inventory_transactions(owner_uid, company_id=company_id, sandbox=sandbox)
    items = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    warehouses = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox)
    
    item_map = {it['id']: it['name'] for it in items}
    wh_map = {wh['id']: wh['name'] for wh in warehouses}
    
    for t in txs:
        t['itemName'] = t.get('itemName') or item_map.get(t['itemId'], 'Producto Eliminado')
        t['originWarehouseName'] = t.get('originWarehouseName') or wh_map.get(t['originWarehouseId'], '')
        t['destinationWarehouseName'] = t.get('destinationWarehouseName') or wh_map.get(t['destinationWarehouseId'], '')
        
    return render_template('inventario/movimientos.html', active_page='inventory_transactions', transactions=txs)

@web_invoices_bp.route('/inventory/transactions/new', methods=['GET', 'POST'])
def new_inventory_transaction():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canInventoryAdjustments'):
        return render_template('auth/restricted.html', feature_name="Nuevo Ajuste de Inventario", required_permission="canInventoryAdjustments"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    if request.method == 'POST':
        item_id = request.form['itemId']
        tx_type = request.form['type']
        qty = float(request.form['quantity'])
        reason = request.form['reason']
        notes = request.form.get('notes', '')
        
        items = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
        item = next((it for it in items if it['id'] == item_id), None)
        item_name = item['name'] if item else 'Producto'
        
        warehouses = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox)
        wh_map = {wh['id']: wh['name'] for wh in warehouses}
        
        from app.services.inventory_transaction_service import InventoryTransactionService, InsufficientStockError, InventoryTransactionError
        reference_cost = float(item.get('costPrice', 0.0) or 0.0) if item else 0.0
        unit_cost_raw = request.form.get('unit_cost', '').strip()
        try:
            unit_cost = float(unit_cost_raw) if unit_cost_raw else reference_cost
        except ValueError:
            unit_cost = reference_cost

        lot_choice = request.form.get('lotChoice', 'new')
        enable_lot = request.form.get('enableLot') in ('on', 'true', '1') or 'enableLot' in request.form
        if item and item.get('trackLots'):
            enable_lot = True

        if enable_lot:
            lot_id = request.form.get('lotId', '').strip() if lot_choice == 'existing' else ''
            lot_number = request.form.get('lotNumber', '').strip() if lot_choice == 'new' else ''
            production_date = request.form.get('productionDate', '').strip() if lot_choice == 'new' else ''
            expiration_date = request.form.get('expirationDate', '').strip() if lot_choice == 'new' else ''
            lot_notes = request.form.get('lotNotes', '').strip()
        else:
            lot_id = ''
            lot_number = ''
            production_date = ''
            expiration_date = ''
            lot_notes = ''

        tx_dict = {
            "itemId": item_id,
            "itemName": item_name,
            "type": tx_type,
            "quantity": qty,
            "unitCost": unit_cost,
            "referenceCost": reference_cost,
            "reason": reason,
            "notes": notes,
            "originWarehouseId": request.form.get('originWarehouseId', ''),
            "originWarehouseName": wh_map.get(request.form.get('originWarehouseId', ''), '') if tx_type in ['SALIDA', 'TRANSFERENCIA'] else '',
            "destinationWarehouseId": request.form.get('destinationWarehouseId', ''),
            "destinationWarehouseName": wh_map.get(request.form.get('destinationWarehouseId', ''), '') if tx_type in ['ENTRADA', 'TRANSFERENCIA'] else '',
            "referenceType": "MANUAL_ADJUSTMENT",
            "referenceId": str(uuid.uuid4())[:8],
            "performedBy": session['user']['email'],
            "lotId": lot_id,
            "lotNumber": lot_number,
            "productionDate": production_date,
            "expirationDate": expiration_date,
            "lotNotes": lot_notes,
        }
        
        try:
            res = InventoryTransactionService.execute_transaction(
                owner_uid=owner_uid,
                company_id=company_id,
                tx_dict=tx_dict,
                sandbox=sandbox
            )
            if res:
                flash('Movimiento de inventario registrado y existencias actualizadas exitosamente.', 'success')
            else:
                flash('Fallo al registrar el movimiento de inventario.', 'error')
        except InsufficientStockError as e:
            flash(f'Stock insuficiente: {str(e)}', 'error')
        except InventoryTransactionError as e:
            flash(f'Error en movimiento de inventario: {str(e)}', 'error')
        except Exception as e:
            flash(f'Fallo al registrar el movimiento de inventario: {str(e)}', 'error')
            
        return redirect(url_for('web_invoices.inventory_dashboard'))
        
    items = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    goods = sorted(
        [it for it in items if it.get('type', 'Bien') == 'Bien'],
        key=lambda it: (str(it.get('name', '')).casefold(), str(it.get('code', '')).casefold())
    )
    warehouses = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox)
    
    return render_template(
        'inventario/nueva_transaccion.html',
        active_page='inventory_transactions',
        items=goods,
        warehouses=warehouses,
        selected_item_id=request.args.get('item_id', '')
    )

@web_invoices_bp.route('/inventory/transactions/<tx_id>/reverse', methods=['POST'])
def reverse_inventory_transaction(tx_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canInventoryAdjustments'):
        return render_template('auth/restricted.html', feature_name="Reversión de Inventario", required_permission="canInventoryAdjustments"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    coll_name = "sandbox_inventory_transactions" if sandbox else "inventory_transactions"
    tx_ref = _company_coll(company_id=company_id, owner_uid=owner_uid, coll_name=coll_name).document(tx_id)
    doc = tx_ref.get()
    if not doc.exists:
        flash('Movimiento no encontrado.', 'error')
        return redirect(url_for('web_invoices.inventory_transactions'))

    tx = doc.to_dict() or {}
    if tx.get('reversalTxId'):
        flash('Este movimiento ya fue revertido.', 'warning')
        return redirect(url_for('web_invoices.inventory_transactions'))

    from app.services.inventory_transaction_service import InventoryTransactionService, InsufficientStockError, InventoryTransactionError

    tx_type = str(tx.get('type', 'ENTRADA')).upper()
    qty = float(tx.get('quantity', 0.0) or 0.0)
    unit_cost = float(tx.get('unitCost', 0.0) or 0.0)
    item_id = tx.get('itemId', '')
    item_name = tx.get('itemName', '')

    # Movimiento opuesto
    if tx_type == 'ENTRADA':
        rev_type = InventoryTransactionService.TYPE_SALIDA
        origin_wh = tx.get('destinationWarehouseId', '')
        origin_wh_name = tx.get('destinationWarehouseName', '')
        dest_wh = ''
        dest_wh_name = ''
        rev_reason = 'REVERSION'
    elif tx_type == 'SALIDA':
        rev_type = InventoryTransactionService.TYPE_ENTRADA
        origin_wh = ''
        origin_wh_name = ''
        dest_wh = tx.get('originWarehouseId', '')
        dest_wh_name = tx.get('originWarehouseName', '')
        rev_reason = 'REVERSION'
    elif tx_type == 'TRANSFERENCIA':
        rev_type = InventoryTransactionService.TYPE_TRANSFERENCIA
        origin_wh = tx.get('destinationWarehouseId', '')
        origin_wh_name = tx.get('destinationWarehouseName', '')
        dest_wh = tx.get('originWarehouseId', '')
        dest_wh_name = tx.get('originWarehouseName', '')
        rev_reason = 'TRANSFERENCIA_ENTRE_ALMACENES'
    else:
        flash('Tipo de movimiento no reversible.', 'error')
        return redirect(url_for('web_invoices.inventory_transactions'))

    idempotency_key = InventoryTransactionService.build_idempotency_key(
        company_id=company_id,
        reference_type="TRANSACTION_REVERSAL",
        reference_id=tx_id,
        operation=rev_type
    )

    rev_dict = {
        "itemId": item_id,
        "itemName": item_name,
        "type": rev_type,
        "quantity": qty,
        "unitCost": unit_cost,
        "reason": rev_reason,
        "referenceType": "TRANSACTION_REVERSAL",
        "referenceId": tx_id,
        "idempotencyKey": idempotency_key,
        "originWarehouseId": origin_wh,
        "originWarehouseName": origin_wh_name,
        "destinationWarehouseId": dest_wh,
        "destinationWarehouseName": dest_wh_name,
        "notes": f"Reversión del movimiento {tx_id} ({tx_type})",
        "performedBy": session['user']['email'],
        "lotId": tx.get('lotId', ''),
        "lotNumber": tx.get('lotNumber', ''),
    }

    try:
        res = InventoryTransactionService.execute_transaction(
            owner_uid=owner_uid,
            company_id=company_id,
            tx_dict=rev_dict,
            sandbox=sandbox
        )
        if res:
            try:
                tx_ref.update({
                    "reversalTxId": res.get("id", ""),
                    "reversedBy": session['user']['email'],
                    "reversedAt": datetime.now(timezone.utc).isoformat(),
                })
            except Exception as upd_err:
                print(f"⚠️ Error marcando reversión del movimiento {tx_id}: {upd_err}")
            flash('Movimiento revertido correctamente.', 'success')
        else:
            flash('Fallo al revertir el movimiento.', 'error')
    except InsufficientStockError as e:
        flash(f'Stock insuficiente para revertir: {str(e)}', 'error')
    except InventoryTransactionError as e:
        flash(f'Error al revertir: {str(e)}', 'error')
    except Exception as e:
        flash(f'Fallo al revertir el movimiento: {str(e)}', 'error')

    return redirect(url_for('web_invoices.inventory_transactions'))

# =========================================================================
# MESAS DE EMISIÓN DE COMPROBANTES FISCALES (e-CF)
# =========================================================================
@web_invoices_bp.route('/invoices', strict_slashes=False)
def list_invoices():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Documentos y Facturación", required_permission="canInvoice"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    q = request.args.get('q', '').strip()
    status = request.args.get('status', '').strip()
    start_date = request.args.get('start_date', '').strip()
    end_date = request.args.get('end_date', '').strip()
    per_page = request.args.get('per_page', '5').strip()
    sort = request.args.get('sort', 'date').strip()
    order = request.args.get('order', 'desc').strip()
    if order not in ('asc', 'desc'):
        order = 'desc'
    try:
        page = int(request.args.get('page', 1))
    except ValueError:
        page = 1
        
    invoices = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'), quotations_only=False)
    
    # Incluir gastos E41/E43 como documentos en la misma lista
    all_expenses = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    ecf_expenses = []
    for exp in all_expenses:
        if exp.get("ecfType") in ("E41", "E43") and exp.get("encf"):
            ecf_expenses.append({
                "id": exp["id"],
                "invoiceNumber": exp.get("encf", ""),
                "encf": exp.get("encf", ""),
                "ecfType": "Comprobante de Compras (E41)" if exp.get("ecfType") == "E41" else "Gastos Menores (E43)",
                "ecfShortType": exp.get("ecfType", ""),
                "date": exp.get("date", ""),
                "dueDate": exp.get("dueDate", ""),
                "clientName": exp.get("providerName", "Proveedor"),
                "clientRNC": exp.get("rncEmisor", ""),
                "total": exp.get("amount", 0.0),
                "subtotal": (exp.get("amount", 0.0) or 0.0) - (exp.get("itbisAmount", 0.0) or 0.0),
                "paymentType": exp.get("paymentType", "Contado"),
                "status": "Emitida",
                "isSyncedWithDGII": exp.get("isSyncedWithDGII", False),
                "emisionMode": exp.get("emisionMode", ""),
                "dgiiStatus": exp.get("dgiiStatus") or ("ACCEPTED" if exp.get("isSyncedWithDGII") else ("CONTINGENCY" if exp.get("emisionMode") == "FALLBACK" else "")),
                "xmlSignature": exp.get("xmlSignature", ""),
                "qrCodeURL": exp.get("qrCodeURL", ""),
                "isExpense": True,
                "netPayable": exp.get("amount", 0.0),
                "remainingBalance": 0.0,
                "providerName": exp.get("providerName", ""),
                "rncEmisor": exp.get("rncEmisor", ""),
                "concept": exp.get("concept", ""),
                "notes": exp.get("notes", "")
            })
    all_docs = invoices + ecf_expenses
    # Excluir notas de crédito/débito (tienen su propia sección en /fiscal-notes)
    all_docs = [d for d in all_docs if not _is_credit_debit_note(d.get("ecfType", ""))]
    all_docs.sort(key=lambda d: d.get("date", "") or "", reverse=True)
    
    # Filtrar
    filtered = []
    for inv in all_docs:
        if q:
            q_lower = q.lower()
            if (q_lower not in inv.get('invoiceNumber', '').lower() and 
                q_lower not in inv.get('clientName', '').lower() and 
                q_lower not in inv.get('clientRNC', '').lower() and 
                q_lower not in inv.get('encf', '').lower()):
                continue
        if status:
            if status == "Pendiente DGII":
                if not (
                    (inv.get('emisionMode') == 'FALLBACK' and not inv.get('isSyncedWithDGII') and inv.get('status') != 'Anulada')
                    or inv.get('status') == 'Pendiente DGII'
                    or inv.get('dgiiStatus') in ['PENDING', 'CONTINGENCY']
                ):
                    continue
            elif status == "DGII Aceptado":
                if not (inv.get('isSyncedWithDGII') or inv.get('dgiiStatus') in ['ACCEPTED', 'ACEPTADO', 'ACCEPTED_PREVIOUSLY']):
                    continue
            elif status == "DGII Rechazado":
                if not (inv.get('dgiiStatus') in ['REJECTED', 'RECHAZADO']):
                    continue
            elif status == "Con Saldo Pendiente":
                if not (inv.get('netPayable', 0.0) > 0.0 and inv.get('status') not in ['Anulada', 'Borrador', 'Cobrada', 'Pagado pero no emitido']):
                    continue
            elif inv.get('status') != status:
                continue
        inv_date = inv.get('date', '')[:10]
        if start_date and inv_date < start_date:
            continue
        if end_date and inv_date > end_date:
            continue
        filtered.append(inv)

    # Ordenar por columna (click en encabezados del grid)
    SORT_KEYS = {
        "invoiceNumber": lambda d: str(d.get("invoiceNumber") or "").lower(),
        "clientName": lambda d: str(d.get("clientName") or "").lower(),
        "date": lambda d: str(d.get("date") or ""),
        "dueDate": lambda d: str(d.get("dueDate") or ""),
        "total": lambda d: float(d.get("total") or 0),
        "remainingBalance": lambda d: float(d.get("remainingBalance", d.get("netPayable", 0)) or 0),
        "status": lambda d: str(d.get("status") or "").lower(),
        "dgiiStatus": lambda d: str(d.get("dgiiStatus") or ("ACCEPTED" if d.get("isSyncedWithDGII") else ("CONTINGENCY" if d.get("emisionMode") == "FALLBACK" else ""))).lower(),
        "encf": lambda d: str(d.get("encf") or "").lower(),
        "ecfType": lambda d: str(d.get("ecfType") or "").lower(),
    }
    key_fn = SORT_KEYS.get(sort) or SORT_KEYS["date"]
    try:
        filtered.sort(key=key_fn, reverse=(order == "desc"))
    except Exception:
        filtered.sort(key=lambda d: str(d.get("date") or ""), reverse=True)

    # Exportar a CSV si se solicita
    if request.args.get('export') == 'csv':
        import io
        from datetime import datetime
        output = io.StringIO()
        writer = csv.writer(output, quoting=csv.QUOTE_ALL)
        writer.writerow(["Número de Factura", "Cliente", "RNC", "Fecha", "Fecha Vencimiento", "Subtotal (RD$)", "Total (RD$)", "Pendiente (RD$)", "Estatus", "Estado DGII", "NCF / e-CF", "Tipo e-CF"])
        
        def _get_dgii_status_label(inv_item):
            if inv_item.get("isSyncedWithDGII") or inv_item.get("dgiiStatus") in ("ACCEPTED", "ACEPTADO", "ACCEPTED_PREVIOUSLY"):
                return "Aceptado"
            if inv_item.get("dgiiStatus") in ("REJECTED", "RECHAZADO"):
                return "Rechazado"
            if inv_item.get("dgiiStatus") == "CONTINGENCY" or (inv_item.get("emisionMode") == "FALLBACK" and not inv_item.get("isSyncedWithDGII")):
                return "Contingencia"
            if inv_item.get("dgiiStatus") in ("PENDING", "PENDIENTE") or inv_item.get("status") == "Pendiente DGII" or (inv_item.get("emisionMode") == "API" and not inv_item.get("isSyncedWithDGII") and inv_item.get("encf") and inv_item.get("status") != "Anulada"):
                return "Pendiente"
            if inv_item.get("dgiiStatus") in ("CONDITIONAL", "CONDICIONAL", "ACEPTADO_CONDICIONAL"):
                return "Condicional"
            if inv_item.get("encf"):
                return inv_item.get("dgiiStatus") or "No sincronizado"
            return "N/A"

        for inv in filtered:
            writer.writerow([
                inv.get("invoiceNumber", ""),
                inv.get("clientName", ""),
                inv.get("clientRNC", ""),
                inv.get("date", "")[:10],
                inv.get("dueDate", "")[:10],
                f"{inv.get('subtotal', 0.0):.2f}",
                f"{inv.get('total', 0.0):.2f}",
                f"{inv.get('remainingBalance', inv.get('netPayable', 0.0)):.2f}",
                inv.get("status", ""),
                _get_dgii_status_label(inv),
                inv.get("encf", ""),
                inv.get("ecfType", "")
            ])
        dest = io.BytesIO()
        dest.write(b'\xef\xbb\xbf')  # UTF-8 BOM
        dest.write(output.getvalue().encode('utf-8'))
        dest.seek(0)
        filename = f"documentos_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.csv"
        return send_file(
            dest,
            mimetype="text/csv",
            as_attachment=True,
            download_name=filename
        )
        
    total_items = len(filtered)
    if per_page == 'all':
        per_page_val = max(1, total_items)
    else:
        try:
            per_page_val = int(per_page)
            if per_page_val not in [5, 10, 15, 20]:
                per_page_val = 5
        except ValueError:
            per_page_val = 5
            
    total_pages = max(1, (total_items + per_page_val - 1) // per_page_val)
    if page < 1: page = 1
    if page > total_pages: page = total_pages
    
    start_idx = (page - 1) * per_page_val
    end_idx = start_idx + per_page_val
    paginated_invoices = filtered[start_idx:end_idx]
    
    start_count = ((page - 1) * per_page_val) + 1 if total_items > 0 else 0
    end_count = min(page * per_page_val, total_items)
    
    return render_template(
        'invoices/list.html', 
        active_page='invoices', 
        invoices=paginated_invoices,
        page=page,
        total_pages=total_pages,
        total_items=total_items,
        pages_range=range(1, total_pages + 1),
        has_prev=page > 1,
        has_next=page < total_pages,
        start_count=start_count,
        end_count=end_count,
        per_page=per_page,
        q=q,
        status=status,
        start_date=start_date,
        end_date=end_date,
        sort=sort,
        order=order
    )

@web_invoices_bp.route('/quotations')
def list_quotations():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageQuotations'):
        return render_template('auth/restricted.html', feature_name="Cotizaciones", required_permission="canManageQuotations"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    q = request.args.get('q', '').strip()
    status = request.args.get('status', '').strip()
    start_date = request.args.get('start_date', '').strip()
    end_date = request.args.get('end_date', '').strip()
    per_page = request.args.get('per_page', '10').strip()
    try:
        page = int(request.args.get('page', 1))
    except ValueError:
        page = 1
        
    quotations = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'), quotations_only=True)
    
    # Filtrar
    filtered = []
    for inv in quotations:
        # Cotizaciones comerciales únicamente; las proformas tienen su listado propio.
        if inv.get('documentType') == 'proforma':
            continue
        if inv.get('isQuotation') and apply_expiry_status(inv):
            persist_quotation_vencida(owner_uid, inv.get('id'), sandbox=sandbox, company_id=company_id)
        expiry = quotation_expiry(inv)
        inv['quotationExpired'] = bool(expiry.get('expired'))
        inv['quotationExpiryDate'] = expiry.get('expiry_date') or ''
        if q:
            q_lower = q.lower()
            if (q_lower not in inv.get('invoiceNumber', '').lower() and 
                q_lower not in inv.get('clientName', '').lower() and 
                q_lower not in inv.get('clientRNC', '').lower() and 
                q_lower not in inv.get('encf', '').lower()):
                continue
        if status:
            if status == 'Vencida':
                if not inv.get('quotationExpired'):
                    continue
            elif inv.get('status') != status:
                continue
        inv_date = inv.get('date', '')[:10]
        if start_date and inv_date < start_date:
            continue
        if end_date and inv_date > end_date:
            continue
        filtered.append(inv)

    # Exportar a CSV si se solicita
    if request.args.get('export') == 'csv':
        import io
        from datetime import datetime
        output = io.StringIO()
        writer = csv.writer(output, quoting=csv.QUOTE_ALL)
        writer.writerow(["Número de Cotización", "Cliente", "RNC", "Fecha", "Subtotal (RD$)", "Total (RD$)", "Estatus"])
        for inv in filtered:
            writer.writerow([
                inv.get("invoiceNumber", ""),
                inv.get("clientName", ""),
                inv.get("clientRNC", ""),
                inv.get("date", "")[:10],
                f"{inv.get('subtotal', 0.0):.2f}",
                f"{inv.get('total', 0.0):.2f}",
                "Vencida" if inv.get("quotationExpired") else inv.get("status", "")
            ])
        dest = io.BytesIO()
        dest.write(b'\xef\xbb\xbf')  # UTF-8 BOM
        dest.write(output.getvalue().encode('utf-8'))
        dest.seek(0)
        filename = f"cotizaciones_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.csv"
        return send_file(
            dest,
            mimetype="text/csv",
            as_attachment=True,
            download_name=filename
        )
        
    total_items = len(filtered)
    if per_page == 'all':
        per_page_val = max(1, total_items)
    else:
        try:
            per_page_val = int(per_page)
            if per_page_val not in [5, 10, 15, 20]:
                per_page_val = 10
        except ValueError:
            per_page_val = 10
            
    total_pages = max(1, (total_items + per_page_val - 1) // per_page_val)
    if page < 1: page = 1
    if page > total_pages: page = total_pages
    
    start_idx = (page - 1) * per_page_val
    end_idx = start_idx + per_page_val
    paginated_quotations = filtered[start_idx:end_idx]
    
    start_count = ((page - 1) * per_page_val) + 1 if total_items > 0 else 0
    end_count = min(page * per_page_val, total_items)
    
    return render_template(
        'invoices/list.html', 
        active_page='quotations', 
        invoices=paginated_quotations,
        page=page,
        total_pages=total_pages,
        total_items=total_items,
        pages_range=range(1, total_pages + 1),
        has_prev=page > 1,
        has_next=page < total_pages,
        start_count=start_count,
        end_count=end_count,
        per_page=per_page,
        q=q,
        status=status,
        start_date=start_date,
        end_date=end_date
    )

@web_invoices_bp.route('/proformas')
def list_proformas():
    """Lista documentos preliminares que no son cotizaciones ni facturas fiscales."""
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not check_permission('canManageQuotations'):
        return render_template('auth/restricted.html', feature_name="Proformas", required_permission="canManageQuotations"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    q = request.args.get('q', '').strip().lower()
    status = request.args.get('status', '').strip()
    documents = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox,
                                             branch_id=g.get('branch_id'), project_id=g.get('project_id'),
                                             quotations_only=True, include_all=True)
    proformas = [d for d in documents if d.get('documentType') == 'proforma']
    filtered = [d for d in proformas if (not q or any(q in str(d.get(k, '')).lower() for k in ('invoiceNumber', 'clientName', 'clientRNC'))) and (not status or d.get('status') == status)]
    return render_template('invoices/list.html', active_page='proformas', invoices=filtered,
                           page=1, total_pages=1, total_items=len(filtered), pages_range=range(1, 2),
                           has_prev=False, has_next=False, start_count=1 if filtered else 0,
                           end_count=len(filtered), per_page='all', q=q, status=status,
                           start_date='', end_date='')

@web_invoices_bp.route('/invoices/new', methods=['GET', 'POST'])
@web_invoices_bp.route('/invoices/<invoice_id>/edit', methods=['GET', 'POST'])
def new_invoice_route(invoice_id=None):
    if invoice_id and 'user' in session:
        owner_uid = session['user']['ownerUID']
        company_id = session.get('selected_company_id')
        sandbox = session.get('is_sandbox_mode', True)
        source = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
        if source and source.get('isProfessional'):
            return redirect(url_for('web_invoices.professional_quotation_route', edit=invoice_id))
    return _new_document_helper(invoice_id=invoice_id, is_quotation=False)

@web_invoices_bp.route('/quotations/new', methods=['GET', 'POST'])
@web_invoices_bp.route('/quotations/<invoice_id>/edit', methods=['GET', 'POST'])
def new_quotation_route(invoice_id=None):
    # Redirect professional quotations to the professional wizard
    if invoice_id and 'user' in session:
        owner_uid = session['user']['ownerUID']
        company_id = session.get('selected_company_id')
        sandbox = session.get('is_sandbox_mode', True)
        source = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
        if source and source.get('isProfessional'):
            return redirect(url_for('web_invoices.professional_quotation_route', edit=invoice_id))
    return _new_document_helper(invoice_id=invoice_id, is_quotation=True)

@web_invoices_bp.route('/proformas/new', methods=['GET', 'POST'])
@web_invoices_bp.route('/proformas/<invoice_id>/edit', methods=['GET', 'POST'])
def new_proforma_route(invoice_id=None):
    return _new_document_helper(invoice_id=invoice_id, document_type='proforma')

@web_invoices_bp.route('/invoices/<invoice_id>/update_status', methods=['POST'])
def update_invoice_status_ajax(invoice_id):
    if 'user' not in session: return jsonify({'success': False, 'error': 'No autorizado'}), 401
    if not check_permission('canInvoice'): return jsonify({'success': False, 'error': 'Sin permisos'}), 403
    
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    data = request.json
    new_status = data.get('status')
    
    if not new_status:
        return jsonify({'success': False, 'error': 'Estado no proporcionado'}), 400
        
    DatabaseService.update_invoice_status_simple(owner_uid, invoice_id, new_status, company_id=company_id, sandbox=sandbox)
    return jsonify({'success': True})

def _dgii_status_rate_limited(invoice, min_interval_seconds=5):
    """Evita consultar a la DGII en cada poll del frontend (rate-limit ligero)."""
    last = invoice.get('lastPendingCheckAt') or ''
    if not last:
        return True
    try:
        dt = datetime.fromisoformat(last)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(timezone.utc) - dt).total_seconds()
        return elapsed >= min_interval_seconds
    except (ValueError, TypeError):
        return True

@web_invoices_bp.route('/invoices/<invoice_id>/dgii-status', methods=['GET'])
def invoice_dgii_status(invoice_id):
    """Estado DGII en JSON para el auto-refresh del frontend (sin re-render de página)."""
    if 'user' not in session:
        return jsonify({'success': False, 'error': 'No autorizado'}), 401
    if not check_permission('canInvoice'):
        return jsonify({'success': False, 'error': 'Sin permisos'}), 403

    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        return jsonify({'success': False, 'error': 'Factura no encontrada'}), 404

    dgii_status = str(invoice.get('dgiiStatus') or '').strip().upper()
    status = invoice.get('status') or ''
    is_synced = bool(invoice.get('isSyncedWithDGII'))
    emision_mode = str(invoice.get('emisionMode') or '')
    track_id = invoice.get('trackId') or invoice.get('track_id') or ''

    pending = dgii_status in ('PENDING', 'PENDIENTE') or (
        emision_mode.upper() == 'API' and not is_synced
        and bool(invoice.get('encf')) and status != 'Anulada'
    )

    if pending and track_id and _dgii_status_rate_limited(invoice):
        try:
            from app.services.contingency_sync_service import ContingencySyncService
            company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
            if company:
                invoice['lastPendingCheckAt'] = datetime.now(timezone.utc).isoformat()
                res = DgiiDirectService.check_status(company, track_id, sandbox=sandbox)
                outcome = ContingencySyncService._apply_status_resolution(
                    owner_uid, invoice_id, invoice, res, sandbox=sandbox, company_id=company_id
                )
                if outcome == 'pending':
                    DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)
                refreshed = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
                if refreshed:
                    invoice = refreshed
                    dgii_status = str(invoice.get('dgiiStatus') or '').strip().upper()
                    status = invoice.get('status') or ''
                    is_synced = bool(invoice.get('isSyncedWithDGII'))
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning("Error consultando estado DGII en vivo para %s: %s", invoice_id, e)

    terminal = dgii_status in (
        'ACCEPTED', 'ACEPTADO', 'ACCEPTED_PREVIOUSLY', 'REJECTED', 'RECHAZADO', 'CONTINGENCY'
    )
    return jsonify({
        'success': True,
        'invoiceId': invoice_id,
        'dgiiStatus': dgii_status or 'PENDING',
        'status': status,
        'isSyncedWithDGII': is_synced,
        'emisionMode': emision_mode,
        'terminal': terminal,
        'rejected': dgii_status in ('REJECTED', 'RECHAZADO'),
    })

def _new_document_helper(invoice_id=None, is_quotation=False, document_type=None):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    # Redirect professional quotations to the professional wizard
    if invoice_id:
        owner_uid = session['user']['ownerUID']
        company_id = session.get('selected_company_id')
        sandbox = session.get('is_sandbox_mode', True)
        source = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
        if source and source.get('isProfessional'):
            return redirect(url_for('web_invoices.professional_quotation_route', edit=invoice_id))
    is_preliminary = is_quotation or document_type == 'proforma'
    required_perm = 'canManageQuotations' if is_preliminary else 'canInvoice'
    if not check_permission(required_perm):
        feature_name = "Cotizaciones y Proformas" if is_preliminary else "Emisión de Documentos"
        return render_template('auth/restricted.html', feature_name=feature_name, required_permission=required_perm), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    existing_invoice = None
    if invoice_id:
        existing_invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
        if not existing_invoice:
            flash('Documento no encontrado.', 'error')
            return redirect(url_for('web_invoices.list_invoices'))
        if existing_invoice.get('status') not in ['Borrador', 'Rechazada', 'Rechazado DGII', 'Pagado pero no emitido']:
            flash('Solo se pueden editar documentos en estado Borrador.', 'error')
            return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
    else:
        if request.method == 'GET':
            ref_id = request.args.get('reference_invoice_id')
            if ref_id:
                ref_inv = DatabaseService.get_invoice(owner_uid, ref_id, company_id=company_id, sandbox=sandbox)
                if ref_inv:
                    note_type = request.args.get('note_type', _by_code("E34").code)
                    ecf_type_str = note_type
                    
                    # Clone original document information and items
                    existing_invoice = {
                        "clientId": ref_inv.get("clientId", ""),
                        "clientRNC": ref_inv.get("clientRNC", ""),
                        "clientName": ref_inv.get("clientName") or ref_inv.get("razonSocial", ""),
                        "razonSocial": ref_inv.get("razonSocial") or ref_inv.get("clientName", ""),
                        "currency": ref_inv.get("currency", "DOP"),
                        "exchangeRate": ref_inv.get("exchangeRate", 1.0),
                        "items": ref_inv.get("items", []),
                        "discountRate": ref_inv.get("discountRate", 0.0),
                        "ecfType": ecf_type_str,
                        "incomeType": ref_inv.get("incomeType", "01 - Ingresos por operaciones"),
                        "isQuotation": False,
                        "referencedInvoiceTotal": ref_inv.get("netPayable", 0.0),
                        "informationReference": {
                            "modificationCode": 3,
                            "ncfModified": ref_inv.get("encf", ""),
                            "ncfModifiedDate": ref_inv.get("date", "")[:10] if ref_inv.get("date") else datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                            "reasonForModification": "Corrección de importes"
                        }
                    }
            
            # Clone quotation
            clone_id = request.args.get('clone')
            if clone_id:
                source = DatabaseService.get_invoice(owner_uid, clone_id, company_id=company_id, sandbox=sandbox)
                if source:
                    existing_invoice = source.copy()
                    existing_invoice.pop('id', None)
                    existing_invoice['isQuotation'] = True
                    existing_invoice['status'] = 'Borrador'
                    existing_invoice['encf'] = ''
                    existing_invoice.pop('convertedToInvoiceId', None)
                    existing_invoice.pop('convertedInvoiceNumber', None)
                    existing_invoice.pop('createdAt', None)
                    existing_invoice.pop('createdBy', None)
 
    if existing_invoice:
        is_quotation_route = existing_invoice.get('isQuotation', False)
        document_type = existing_invoice.get('documentType') or ('quotation' if is_quotation_route else 'invoice')
    else:
        is_quotation_route = is_quotation
        document_type = document_type or ('quotation' if is_quotation else 'invoice')
        
    active_page = 'proformas' if document_type == 'proforma' else ('quotations' if is_quotation_route else 'invoices')
    
    if request.method == 'POST':
        idempotency_key = request.headers.get('Idempotency-Key') or request.form.get('idempotency_key')
        if idempotency_key:
            record = DatabaseService.get_idempotency_record(owner_uid, idempotency_key, company_id=company_id, sandbox=sandbox)
            if record and record.get("invoiceId"):
                return redirect(url_for('web_invoices.invoice_detail', invoice_id=record["invoiceId"]))

        # 0. Validar período fiscal abierto (bloquea modificaciones en períodos cerrados)
        from app.services.fiscal_period_service import FiscalPeriodService
        invoice_date = request.form.get('date') or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        try:
            FiscalPeriodService.validate_period_open(owner_uid, invoice_date)
        except ValueError as e:
            flash(str(e), 'error')
            return redirect(request.path)

        # 1. Validar régimen fiscal
        profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
        regimen = DGIIService.normalize_regimen(profile.get("regimenFiscal", "ordinary")) if profile else "ordinary"
        regimen_rules = DGIIService.get_regimen_rules(regimen)
        ecf_code_from_form = request.form.get('ecfType', _by_code("E32").label_with_code)

        # 1. Obtener campos principales
        client_id = request.form.get('clientId')
        ecf_type = ecf_code_from_form
        if document_type == 'quotation':
            ecf_type = "Cotización"
        elif document_type == 'proforma':
            ecf_type = "Proforma"
        elif regimen_rules.get("allowed_ecf_types"):
            ecf_code = ecf_type.split("(")[-1].replace(")", "").strip() if "(" in ecf_type else ecf_type
            if ecf_code not in regimen_rules["allowed_ecf_types"]:
                flash(f'❌ Su régimen ({regimen}) no permite el tipo de comprobante {ecf_type}. Tipos permitidos: {", ".join(regimen_rules["allowed_ecf_types"])}', 'error')
                return redirect(url_for('web_invoices.list_invoices'))
        currency = request.form.get('currency', 'DOP')
        payment_method = request.form.get('paymentMethod', 'Efectivo')
        due_date = request.form['dueDate']
        discount_rate = float(request.form.get('discountRate', 0.0))
        retained_isr_rate = float(request.form.get('retainedISRRate', 0.0))
        retained_itbis_rate = float(request.form.get('retainedITBISRate', 0.0))
        income_type = request.form.get('incomeType', '01 - Ingresos por operaciones')

        # Parse DescuentosORecargos (document-level DGII adjustments)
        descuentos_recargos = []
        dor_idx = 0
        while True:
            tipo_ajuste = request.form.get(f'dor[{dor_idx}][tipo_ajuste]')
            if not tipo_ajuste:
                break
            tipo_valor = request.form.get(f'dor[{dor_idx}][tipo_valor]', '$')
            valor = float(request.form.get(f'dor[{dor_idx}][valor]', '0'))
            descripcion = request.form.get(f'dor[{dor_idx}][descripcion]', '')
            itbis_factor = request.form.get(f'dor[{dor_idx}][itbis_factor]', '1')
            if valor > 0:
                descuentos_recargos.append({
                    'tipo_ajuste': tipo_ajuste,  # D or R
                    'tipo_valor': tipo_valor,     # $ or %
                    'valor': valor,
                    'descripcion': descripcion,
                    'itbis_factor': itbis_factor,  # 1=18%, 2=16%, 3=0%, 4=Exento
                })
            dor_idx += 1
        comentario = request.form.get('comentario', '').strip()
        
        # Parámetros de recurrencia
        is_recurring = request.form.get('isRecurring') == 'true'
        recurrence_interval = request.form.get('recurrenceInterval', 'mensual')
        next_occurrence = request.form.get('nextOccurrenceDate')

        # Parámetros de acuerdos de pago
        agreement_enabled = request.form.get('agreementEnabled') == 'true'
        try:
            installments_count = int(request.form.get('installmentsCount', 1))
        except ValueError:
            installments_count = 1
        agreement_frequency = request.form.get('agreementFrequency', 'mensual')
        try:
            late_fee_percentage = float(request.form.get('lateFeePercentage', 5.0))
        except ValueError:
            late_fee_percentage = 5.0

        # Buscar datos del cliente
        client_name = request.form.get('clientName', '').strip() or "Consumidor Final"
        client_rnc = request.form.get('clientRNC', '')
        client_foreign_tax_id = request.form.get('foreignTaxId', '')
        client_project_id = None
        if client_id:
            clients = DatabaseService.get_clients(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
            client = next((c for c in clients if c['id'] == client_id), None)
            if client:
                client_name = client['razonSocial']
                client_foreign_tax_id = client.get('foreignTaxId', '') or (client.get('rnc', '') if client.get('customer_category') == 'FOREIGN' else '')
                # Cliente extranjero: no propaga su RNC (es su Tax ID); RNCComprador usa fallback de la compañía
                client_rnc = '' if client.get('customer_category') == 'FOREIGN' else client.get('rnc', '')
                client_project_id = client.get('projectId')
                
        # 2. Reconstruir items dinámicos enviados por el cliente en el DOM
        parsed_items = []
        form_keys = request.form.keys()
        
        # Encontrar los índices válidos de items
        item_indices = set()
        for k in form_keys:
            if k.startswith('items['):
                parts = k.split(']')
                idx = parts[0].replace('items[', '')
                if idx.isdigit():
                    item_indices.add(int(idx))
                    
        # Obtener el catálogo para resolver automáticamente si es un Bien o Servicio e Impuestos Adicionales
        catalog = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id')) or []
        catalog_by_id = {it["id"]: it for it in catalog if it.get("id")}
        catalog_by_name = {it["name"].strip().lower(): it for it in catalog if it.get("name")}
        catalog_by_code = {str(it["code"]).strip().lower(): it for it in catalog if it.get("code")}
        catalog_types = {it['name'].lower().strip(): it.get('type', 'Bien') for it in catalog}
        catalog_tax_data = {
            it['name'].lower().strip(): {
                "codigoImpuesto": it.get("codigoImpuesto", ""),
                "tasaImpuestoAdicional": float(it.get("tasaImpuestoAdicional") or 0.0),
                "gradosAlcohol": float(it.get("gradosAlcohol") or 0.0),
                "cantidadReferencia": float(it.get("cantidadReferencia") or 0.0),
                "subcantidad": float(it.get("subcantidad") or 1.0),
                "precioReferencia": float(it.get("precioReferencia") or 0.0),
                "unit": it.get("unit", "Unidad")
            } for it in catalog
        }

        for idx in sorted(item_indices):
            name = request.form.get(f'items[{idx}][name]')
            price = float(request.form.get(f'items[{idx}][price]', 0.0) or 0.0)
            qty = float(request.form.get(f'items[{idx}][quantity]', 1) or 1)
            item_disc = float(request.form.get(f'items[{idx}][discountRate]', 0.0) or 0.0)
            
            if name:
                cat_id_input = (request.form.get(f'items[{idx}][catalog_id]') or request.form.get(f'items[{idx}][id]') or request.form.get(f'items[{idx}][itemId]') or '').strip()
                code_input = (request.form.get(f'items[{idx}][code]') or '').strip()
                
                # Resolver coincidencia en catálogo
                matched_cat_item = None
                if cat_id_input and cat_id_input in catalog_by_id:
                    matched_cat_item = catalog_by_id[cat_id_input]
                elif code_input and code_input.lower() in catalog_by_code:
                    matched_cat_item = catalog_by_code[code_input.lower()]
                elif name.strip().lower() in catalog_by_name:
                    matched_cat_item = catalog_by_name[name.strip().lower()]
                
                catalog_id = matched_cat_item["id"] if matched_cat_item else cat_id_input
                item_code = matched_cat_item.get("code", "") if matched_cat_item else code_input
                if not matched_cat_item and cat_id_input:
                    # El ID del catálogo es la identidad canónica de la línea.
                    # No convertirlo en SKU ni sustituirlo por el nombre.
                    item_code = code_input

                raw_itbis = request.form.get(f'items[{idx}][itbisRate]')
                if raw_itbis is not None and str(raw_itbis).strip() != "":
                    try:
                        itbis_rate = float(raw_itbis)
                    except (ValueError, TypeError):
                        itbis_rate = 0.18
                elif matched_cat_item and matched_cat_item.get("itbisRate") is not None and str(matched_cat_item.get("itbisRate")).strip() != "":
                    try:
                        itbis_rate = float(matched_cat_item["itbisRate"])
                    except (ValueError, TypeError):
                        itbis_rate = 0.18
                else:
                    itbis_rate = 0.18

                if not regimen_rules.get("itbis_enabled", True):
                    itbis_rate = 0.0
                ecf_code_from_type = ecf_type.split("(")[-1].replace(")", "").strip() if "(" in ecf_type else ecf_type
                if ecf_code_from_type in ("E44", "E46"):
                    itbis_rate = 0.0
                
                # Detección inteligente del tipo
                item_type = matched_cat_item.get('type') if matched_cat_item else None
                if not item_type:
                    item_type = catalog_types.get(name.lower().strip())
                if not item_type:
                    if any(x in name.lower() for x in ['asesoria', 'asesoría', 'consultoria', 'consultoría', 'servicio', 'honorarios', 'soporte', 'mantenimiento']):
                        item_type = 'Servicio'
                    else:
                        item_type = 'Bien'
                
                tax_data = catalog_tax_data.get(name.lower().strip(), {})
                unit_val = matched_cat_item.get("unit") if matched_cat_item else tax_data.get("unit", "Unidad")
                
                parsed_items.append({
                    "id": catalog_id or str(uuid.uuid4()),
                    "catalogId": catalog_id,
                    "itemId": catalog_id,
                    "code": item_code,
                    "name": name,
                    "price": price,
                    "quantity": qty,
                    "itbisRate": itbis_rate,
                    "discountRate": item_disc,
                    "type": item_type,
                    "codigoImpuesto": tax_data.get("codigoImpuesto", "") or (matched_cat_item.get("codigoImpuesto", "") if matched_cat_item else ""),
                    "tasaImpuestoAdicional": tax_data.get("tasaImpuestoAdicional", 0.0),
                    "gradosAlcohol": tax_data.get("gradosAlcohol", 0.0),
                    "cantidadReferencia": tax_data.get("cantidadReferencia", 0.0),
                    "subcantidad": tax_data.get("subcantidad", 1.0),
                    "precioReferencia": tax_data.get("precioReferencia", 0.0),
                    "unit": unit_val or "Unidad"
                })

        if not parsed_items:
            flash('Debes añadir al menos una partida a la factura.', 'error')
            return redirect(request.path)

        # Validar existencia por almacén al crear facturas reales (no cotizaciones/proformas).
        # Solo bloquea ítems tipo "Bien" que tengan inventario registrado y no alcancen la cantidad.
        if document_type == 'invoice':
            selected_warehouse_id = request.form.get('warehouseId', '').strip()
            if selected_warehouse_id:
                inventory_stock = DatabaseService.get_inventory_stock(owner_uid, company_id=company_id, sandbox=sandbox) or []
                stock_by_item = {}
                for st in inventory_stock:
                    iid = str(st.get("itemId") or "")
                    wid = str(st.get("warehouseId") or "")
                    if iid and wid:
                        stock_by_item.setdefault(iid, {})[wid] = float(st.get("quantity") or 0.0)
                for it in parsed_items:
                    if it.get("type") != "Bien":
                        continue
                    cid = str(it.get("catalogId") or it.get("id") or "")
                    item_stocks = stock_by_item.get(cid)
                    if item_stocks is None:
                        continue
                    qty = float(it.get("quantity") or 0.0)
                    available = float(item_stocks.get(selected_warehouse_id, 0.0) or 0.0)
                    if available + 1e-9 < qty:
                        flash(f'El producto "{it.get("name")}" no tiene existencia suficiente en el almacén seleccionado (disponible: {available}).', 'error')
                        return redirect(request.path)

        # Calcular totales exactos usando la lógica fiscal dgii_service
        calcs = DGIIService.calculate_invoice_totals(
            parsed_items,
            discount_rate=discount_rate,
            retained_isr_rate=retained_isr_rate,
            retained_itbis_rate=retained_itbis_rate,
            descuentos_recargos=descuentos_recargos
        )
        
        # Determinar si es Cotización o Factura Real
        is_quotation = document_type == 'quotation' or "cotizacion" in request.path or ecf_type == "Cotización"
        is_proforma = document_type == 'proforma' or "proforma" in request.path or ecf_type == "Proforma"
        
        # Generar acuerdo de pagos y cuotas
        agreement = {
            "enabled": agreement_enabled if (not is_quotation and not is_proforma and ecf_type not in ("Cotización", "Proforma")) else False,
            "installmentsCount": installments_count if agreement_enabled else 1,
            "frequency": agreement_frequency,
            "lateFeePercentage": late_fee_percentage
        }
        
        installments = []
        if agreement["enabled"] and agreement["installmentsCount"] > 1:
            base_amount = round(calcs["net_payable"] / agreement["installmentsCount"], 2)
            total_allocated = 0.0
            
            for i in range(agreement["installmentsCount"]):
                inst_num = i + 1
                if inst_num == agreement["installmentsCount"]:
                    inst_amount = round(calcs["net_payable"] - total_allocated, 2)
                else:
                    inst_amount = base_amount
                    total_allocated = round(total_allocated + inst_amount, 2)
                
                if agreement["frequency"] == 'semanal':
                    days_add = 7 * inst_num
                elif agreement["frequency"] == 'quincenal':
                    days_add = 15 * inst_num
                else:  # mensual
                    days_add = 30 * inst_num
                    
                due_date_inst = (datetime.now(timezone.utc) + timedelta(days=days_add)).strftime("%Y-%m-%d")
                
                installments.append({
                    "id": str(uuid.uuid4()),
                    "installmentNumber": inst_num,
                    "amount": inst_amount,
                    "dueDate": due_date_inst,
                    "status": "Pendiente",
                    "paidAmount": 0.0,
                    "remainingBalance": inst_amount
                })
        else:
            # Cuota única
            installments = [{
                "id": "cuota-unica-default",
                "installmentNumber": 1,
                "amount": calcs["net_payable"],
                "dueDate": due_date,
                "status": "Pendiente",
                "paidAmount": 0.0,
                "remainingBalance": calcs["net_payable"]
            }]
            
        if existing_invoice:
            target_invoice_id = invoice_id
            invoice_dict = existing_invoice
            invoice_dict["dueDate"] = due_date
            invoice_dict["clientId"] = client_id
            invoice_dict["clientName"] = client_name
            invoice_dict["clientRNC"] = client_rnc
            invoice_dict["foreignTaxId"] = client_foreign_tax_id
            invoice_dict["ecfType"] = ecf_type
            invoice_dict["retainedISR"] = calcs["retained_isr"]
            invoice_dict["retainedITBIS"] = calcs["retained_itbis"]
            invoice_dict["netPayable"] = calcs["net_payable"]
            invoice_dict["subtotal"] = calcs["subtotal"]
            invoice_dict["totalITBIS"] = calcs["total_itbis"]
            invoice_dict["montoExento"] = calcs["monto_exento"]
            invoice_dict["total"] = calcs["total"]
            invoice_dict["totalISCEspecifico"] = calcs["total_isc_especifico"]
            invoice_dict["totalISCAdValorem"] = calcs["total_isc_advalorem"]
            invoice_dict["totalOtrosImpuestos"] = calcs["total_otros_impuestos"]
            invoice_dict["isQuotation"] = is_quotation or is_proforma
            invoice_dict["documentType"] = document_type
            invoice_dict["notes"] = request.form.get('notes', '')
            invoice_dict["comentario"] = comentario
            invoice_dict["footer"] = request.form.get('footer', '')
            invoice_dict["isRecurring"] = is_recurring
            invoice_dict["recurrenceInterval"] = recurrence_interval
            invoice_dict["nextOccurrenceDate"] = next_occurrence if is_recurring else None
            invoice_dict["currency"] = currency
            invoice_dict["paymentType"] = request.form.get('paymentType') or ("Crédito" if due_date > datetime.now(timezone.utc).strftime("%Y-%m-%d") else "Contado")
            invoice_dict["paymentMethod"] = payment_method
            invoice_dict["warehouseId"] = request.form.get('warehouseId', '')
            invoice_dict["branchId"] = request.form.get('branchId') or session.get('selected_branch_id') or 'default-sucursal-principal'
            invoice_dict["projectId"] = request.form.get('projectId') or client_project_id or session.get('selected_project_id') or None
            invoice_dict["incomeType"] = income_type
            invoice_dict["items"] = calcs["items"]
            # Balances
            invoice_dict["totalPaid"] = float(existing_invoice.get("totalPaid", calcs["net_payable"] if existing_invoice.get("status") == "Cobrada" else 0.0))
            invoice_dict["remainingBalance"] = float(existing_invoice.get("remainingBalance", 0.0 if existing_invoice.get("status") == "Cobrada" else calcs["net_payable"]))
            invoice_dict["paymentAgreement"] = agreement
            invoice_dict["installments"] = installments
            invoice_dict["costCenterId"] = request.form.get('costCenterId', '') or ''
            invoice_dict["priceListId"] = request.form.get('priceListId', '') or ''
            invoice_dict["descuentosRecargos"] = descuentos_recargos
        else:
            random_num = f"{random.randint(1, 999999):06d}"
            inv_number = f"COT-{random_num}" if is_quotation else (f"PRO-{random_num}" if is_proforma else f"FAC-{random_num}")
            target_invoice_id = str(uuid.uuid4())
            form_date = request.form.get('date')
            if form_date:
                inv_date_value = form_date + " " + datetime.now(timezone(timedelta(hours=-4))).strftime("%H:%M:%S")
            else:
                inv_date_value = datetime.now(timezone(timedelta(hours=-4))).strftime("%Y-%m-%d %H:%M:%S")
            invoice_dict = {
                "invoiceNumber": inv_number,
                "date": inv_date_value,
                "dueDate": due_date,
                "clientId": client_id,
                "clientName": client_name,
                "clientRNC": client_rnc,
                "foreignTaxId": client_foreign_tax_id,
                "status": "Borrador",
                "ecfType": ecf_type,
                "encf": "",
                "xmlSignature": "",
                "qrCodeURL": "",
                "isSyncedWithDGII": False,
                "creditedAmount": 0.0,
                "retainedISR": calcs["retained_isr"],
                "retainedITBIS": calcs["retained_itbis"],
                "netPayable": calcs["net_payable"],
                "subtotal": calcs["subtotal"],
                "totalITBIS": calcs["total_itbis"],
                "montoExento": calcs["monto_exento"],
                "total": calcs["total"],
                "totalISCEspecifico": calcs["total_isc_especifico"],
                "totalISCAdValorem": calcs["total_isc_advalorem"],
                "totalOtrosImpuestos": calcs["total_otros_impuestos"],
                "isQuotation": is_quotation or is_proforma,
                "documentType": document_type,
                "isConvertedToInvoice": False,
                "notes": request.form.get('notes', ''),
                "comentario": comentario,
                "footer": request.form.get('footer', ''),
                "isRecurring": is_recurring,
                "recurrenceInterval": recurrence_interval,
                "nextOccurrenceDate": next_occurrence if is_recurring else None,
                "firebasePDFURL": "",
                "firebaseXMLURL": "",
                "currency": currency,
                "paymentType": request.form.get('paymentType') or ("Crédito" if due_date > datetime.now(timezone.utc).strftime("%Y-%m-%d") else "Contado"),
                "paymentMethod": payment_method,
                "incomeType": income_type,
                "customFields": [],
                "exchangeRate": float(request.form.get('exchangeRate', 0) or 0) or CurrencyService.get_rate(currency),
                "warehouseId": request.form.get('warehouseId', ''),
                "branchId": request.form.get('branchId') or session.get('selected_branch_id') or 'default-sucursal-principal',
                "projectId": request.form.get('projectId') or client_project_id or session.get('selected_project_id') or None,
                "items": calcs["items"],
                "totalPaid": 0.0,
                "remainingBalance": calcs["net_payable"],
                "paymentAgreement": agreement,
                "installments": installments,
                "costCenterId": request.form.get('costCenterId', '') or '',
                "priceListId": request.form.get('priceListId', '') or '',
                "descuentosRecargos": descuentos_recargos,
            }
        
        # Guardar información de referencia para Notas de Crédito / Débito (Ley 32-23)
        try:
            _ecf_obj = _by_code(ecf_type)
        except KeyError:
            _ecf_obj = None
        if _ecf_obj and _ecf_obj.code in ("E33", "E34"):
            ref_ncf = request.form.get("refNcfModified", "").strip()
            ref_date = request.form.get("refNcfModifiedDate", "").strip()
            ref_code = request.form.get("refModificationCode", "3")
            ref_reason = request.form.get("refReasonForModification", "").strip() or "Corrección de importes"
            
            if ref_ncf and ref_date:
                invoice_dict["informationReference"] = {
                    "modificationCode": int(ref_code),
                    "ncfModified": ref_ncf,
                    "ncfModifiedDate": ref_date,
                    "reasonForModification": ref_reason
                }
                # Copiar llaves de compatibilidad a nivel superior
                invoice_dict["ncfModified"] = ref_ncf
                invoice_dict["ncfModifiedDate"] = ref_date
                invoice_dict["modificationCode"] = int(ref_code)
                invoice_dict["reasonForModification"] = ref_reason
                
            if request.form.get("referencedInvoiceTotal"):
                invoice_dict["referencedInvoiceTotal"] = float(request.form.get("referencedInvoiceTotal", 0.0))

        if invoice_dict.get("paymentType") == "Crédito" and not is_quotation:
            client = DatabaseService.get_client(owner_uid, client_id, company_id=company_id, sandbox=sandbox)
            credit_limit = float(client.get("creditLimit", 0) or 0) if client else 0
            if credit_limit > 0:
                all_client_invs = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox, include_all=True)
                open_cxc = sum(
                    float(inv.get("remainingBalance", inv.get("netPayable", 0)))
                    for inv in all_client_invs
                    if inv.get("clientId") == client_id
                    and inv.get("status") in ("Emitida", "Vencida", "Parcialmente Cobrada", "Revisión de Pago")
                    and inv.get("paymentType") == "Crédito"
                    and inv.get("id") != target_invoice_id
                )
                projected = open_cxc + invoice_dict.get("netPayable", 0)
                if projected > credit_limit:
                    flash(
                        f'⚠️ El cliente {client_name} excedería su límite de crédito. '
                        f'Límite: RD$ {credit_limit:,.2f} | CxC actual: RD$ {open_cxc:,.2f} | '
                        f'Esta factura: RD$ {invoice_dict.get("netPayable", 0):,.2f} | '
                        f'Total proyectado: RD$ {projected:,.2f}',
                        'error'
                    )
                    return redirect(request.path)

        DatabaseService.save_invoice(owner_uid, target_invoice_id, invoice_dict, company_id=company_id, sandbox=sandbox)
        if idempotency_key:
            DatabaseService.save_idempotency_record(owner_uid, idempotency_key, {
                "response": {
                    "invoiceId": target_invoice_id
                },
                "statusCode": 200,
                "invoiceId": target_invoice_id
            }, company_id=company_id, sandbox=sandbox)
        
        from app.services.audit_service import AuditService, ACTION_CREATE, ACTION_UPDATE, MODULE_FACTURAS, MODULE_COTIZACIONES
        audit_action = ACTION_UPDATE if existing_invoice else ACTION_CREATE
        audit_module = MODULE_COTIZACIONES if is_preliminary else MODULE_FACTURAS
        label_prefix = "Cotización" if is_quotation else ("Proforma" if is_proforma else f"Documento ({invoice_dict.get('ecfType') or 'Factura'})")
        verb = "modificada" if existing_invoice else "creada"
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action=audit_action,
            module=audit_module,
            entity_id=target_invoice_id,
            entity_label=f"{label_prefix} {invoice_dict['invoiceNumber']} {verb} — Cliente: {client_name} (Total: RD$ {calcs['total']:,.2f})",
            user_session=session.get('user', {}),
            before=existing_invoice if existing_invoice else None,
            after={**invoice_dict, "_changes": AuditService.document_changes(existing_invoice, invoice_dict) if existing_invoice else {}},
            sandbox=sandbox
            ,company_id=company_id
        )

        if not existing_invoice and not is_preliminary:
            from app.utils.decorators import record_sod_from_session
            record_sod_from_session('canInvoice', target_invoice_id, 'invoice', company_id=company_id)

        action = request.form.get('action')
        if action == 'emitir_credito' and request.form.get('paymentAmount'):
            action = 'emitir_cobrar'
        if action in ('emitir_credito', 'emitir_cobrar') and not invoice_dict.get('items'):
            flash('Añada al menos un producto o servicio antes de emitir la factura.', 'error')
            return redirect(url_for('web_invoices.invoice_detail', invoice_id=target_invoice_id))
        if action == 'emitir_cobrar' and str(invoice_dict.get('paymentType', '')).strip().lower() != 'contado':
            flash('Solo se puede emitir y cobrar inmediatamente una factura de contado.', 'error')
            return redirect(url_for('web_invoices.invoice_detail', invoice_id=target_invoice_id))
        
        if is_preliminary:
            label = 'Proforma' if is_proforma else 'Cotización'
            flash(f'{label} creada exitosamente como borrador.', 'success')
            return redirect(url_for('web_invoices.list_proformas' if is_proforma else 'web_invoices.list_quotations'))
        elif action in ['emitir_cobrar', 'emitir_credito']:
            exceeded, limit_msg = check_document_limit_exceeded(owner_uid, company_id=company_id, sandbox=sandbox)
            if exceeded:
                flash(limit_msg, 'error')
                return redirect(url_for('web_invoices.list_invoices'))
            elif limit_msg:
                flash(limit_msg, 'warning')

            from app.services.ecf_readiness_service import EcfReadinessService, EcfReadinessError
            try:
                EcfReadinessService.validate_or_raise(owner_uid, company_id=company_id)
            except EcfReadinessError as e:
                flash(f"No es posible emitir comprobantes electrónicos: {str(e)}", 'error')
                return redirect(url_for('web_invoices.list_invoices'))

            company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
            
            # Validar RNCComprador para tipos que DGII lo exige
            rnc_cliente = str(invoice_dict.get("clientRNC", "")).replace("-", "").strip()
            tipos_requieren_rnc = ["31", "33", "34", "41", "44", "45", "47"]
            ecf_short = get_ecf_type_short_code(invoice_dict.get("ecfType", ""))
            # E46 no requiere RNC dominicano (usa RNC de la compañía o identificador extranjero)
            # E32 >= 250K requiere RNC; < 250K no
            is_e32_mayor = ecf_short == "32" and e32_requires_buyer_identification(invoice_dict.get("total", 0))
            if (ecf_short in tipos_requieren_rnc or is_e32_mayor) and not has_valid_e32_buyer_identifier(rnc_cliente):
                flash("Para este tipo de comprobante es obligatorio seleccionar un cliente con RNC válido (9 u 11 dígitos).", "error")
                return redirect(url_for('web_invoices.list_invoices'))

            log_id = None
            try:
                if EcfEmissionService.should_emit_ecf(company):
                    if not invoice_dict.get("encf"):
                        ecf_short = get_ecf_type_short_code(invoice_dict["ecfType"])
                        user_email = session['user']['email']
                        encf, log_id = DatabaseService.consume_next_sequence(owner_uid, ecf_short, user_email, company_id=company_id, sandbox=sandbox)
                        invoice_dict["encf"] = encf
                else:
                    invoice_dict["encf"] = ""
                    
                res = EcfEmissionService.emit_electronic_comprobante(company, invoice_dict, sandbox=sandbox)
                
                if res.get("success"):
                    invoice_dict["encf"] = res.get("encf", invoice_dict.get("encf", ""))
                    invoice_dict["xmlSignature"] = res.get("xmlSignature", "")
                    invoice_dict["qrCodeURL"] = res.get("qrCodeURL", "")
                    invoice_dict["firebasePDFURL"] = res.get("pdfUrl", "")
                    invoice_dict["firebaseXMLURL"] = res.get("xmlUrl", "")
                    invoice_dict["trackId"] = res.get("trackId") or res.get("track_id") or res.get("TrackId") or ""
                    invoice_dict["codigoSeguridad"] = res.get("codigoSeguridad") or invoice_dict.get("codigoSeguridad", "")
                    # FALLBACK = emitido offline, aún pendiente de sincronizar con la DGII
                    invoice_dict["isSyncedWithDGII"] = (res.get("mode") in ("API", "RFCE_API") and res.get("status") != "PENDING")
                    invoice_dict["emisionMode"] = res.get("mode", "API")
                    invoice_dict["isEcf"] = res.get("isEcf", res.get("mode") != "NO_ECF")
                    pending_dgii = res.get("status") == "PENDING" or res.get("mode") == "FALLBACK"
                    invoice_dict["dgiiStatus"] = res.get("dgiiStatus") or ("PENDING" if pending_dgii else "ACCEPTED")
                    invoice_dict["contingencyEmittedAt"] = datetime.now(timezone.utc).isoformat() if res.get("mode") == "FALLBACK" else None
                    
                    if action == 'emitir_cobrar':
                        payment_amount = float(request.form.get('paymentAmount', invoice_dict['netPayable']) or 0)
                        net_payable = float(invoice_dict.get('netPayable', 0) or 0)
                        if payment_amount <= 0 or payment_amount > net_payable + 0.01:
                            flash('El monto recibido debe ser positivo y no superar el neto de la factura.', 'error')
                            return redirect(url_for('web_invoices.invoice_detail', invoice_id=target_invoice_id))
                        invoice_dict["status"] = "Pendiente DGII" if pending_dgii else "Emitida"
                        invoice_dict["paymentDate"] = datetime.now(timezone.utc).isoformat()

                        DatabaseService.save_invoice(owner_uid, target_invoice_id, invoice_dict, company_id=company_id, sandbox=sandbox)
                        
                        # Registrar pago inmediato en subcolección para el historial
                        payment_dict = {
                            "amount": payment_amount,
                            "paymentMethod": request.form.get('paymentMethod') or invoice_dict.get("paymentMethod") or "Efectivo",
                            "bankAccountId": request.form.get('paymentBankAccountId', ''),
                            "referenceNumber": request.form.get('paymentReference', '') or ("Pago en Efectivo" if request.form.get('paymentMethod', invoice_dict.get("paymentMethod")) == "Efectivo" else "Cobro Inmediato"),
                            "paymentDate": request.form.get('paymentDate') or invoice_dict["paymentDate"],
                            "notes": request.form.get('paymentNotes', ''),
                            "registeredBy": session['user']['email']
                        }
                        selected_bank_id = payment_dict.get('bankAccountId')
                        if selected_bank_id:
                            selected_bank = DatabaseService.get_bank_account(owner_uid, selected_bank_id, sandbox=sandbox, company_id=company_id)
                            if not selected_bank:
                                flash('La cuenta seleccionada no pertenece a la empresa actual.', 'error')
                                return redirect(url_for('web_invoices.invoice_detail', invoice_id=target_invoice_id))
                            payment_dict['bank'] = selected_bank.get('name', '')
                        else:
                            client_for_payment = DatabaseService.get_client(owner_uid, invoice_dict.get('clientId', ''), sandbox=sandbox, company_id=company_id) if invoice_dict.get('clientId') else None
                            client_default_id = (client_for_payment or {}).get('defaultIncomeBankAccountId', '')
                            default_account = DatabaseService.get_bank_account(owner_uid, client_default_id, sandbox=sandbox, company_id=company_id) if client_default_id else None
                            if not default_account:
                                default_account = next((account for account in DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox) if account.get('isDefaultIncome')), None)
                            if default_account:
                                payment_dict['bankAccountId'] = default_account.get('id', '')
                                payment_dict['bank'] = default_account.get('name', '')
                            else:
                                fallback_account = DatabaseService.ensure_default_bank_account(owner_uid, company_id, sandbox=sandbox)
                                if fallback_account:
                                    payment_dict['bankAccountId'] = fallback_account.get('id', '')
                                    payment_dict['bank'] = fallback_account.get('name', '')
                        # La factura se guardará al registrar el pago
                        DatabaseService.register_invoice_payment(owner_uid, target_invoice_id, payment_dict, company_id=company_id, sandbox=sandbox)
                        # Generar asiento contable automático
                        from app.services.accounting_service import AccountingService
                        entry = AccountingService.auto_generate_invoice_entry(company_id, invoice_dict, sandbox=sandbox)
                        if entry:
                            flash(f'✅ Asiento contable {entry["number"]} generado automáticamente.', 'info')
                        else:
                            import logging
                            logging.getLogger(__name__).warning(f"Asiento contable no generado para factura {invoice_dict.get('invoiceNumber')}")

                        # Event Bus: notificar emisión de factura cobrada
                        try:
                            from app.events import get_event_bus, InvoiceEmitted
                            get_event_bus().publish(InvoiceEmitted(
                                owner_uid=owner_uid,
                                invoice_id=target_invoice_id,
                                invoice_number=invoice_dict.get("invoiceNumber", ""),
                                invoice_data=invoice_dict,
                                sandbox=sandbox,
                                country=get_current_country(),
                            ))
                        except Exception:
                            pass
                    else:
                        invoice_dict["status"] = "Pendiente DGII" if pending_dgii else "Emitida"
                        invoice_dict["totalPaid"] = 0.0
                        invoice_dict["remainingBalance"] = invoice_dict["netPayable"]
                        DatabaseService.save_invoice(owner_uid, target_invoice_id, invoice_dict, company_id=company_id, sandbox=sandbox)
                        # Generar asiento contable automático para notas de crédito/débito
                        from app.services.accounting_service import AccountingService
                        if _by_code(ecf_type).code in ("E34", "E33"):
                            entry = AccountingService.auto_generate_credit_note_entry(company_id, invoice_dict, sandbox=sandbox)
                        else:
                            entry = AccountingService.auto_generate_invoice_entry(company_id, invoice_dict, sandbox=sandbox)
                        if entry:
                            flash(f'✅ Asiento contable {entry["number"]} generado automáticamente.', 'info')
                        else:
                            import logging
                            logging.getLogger(__name__).warning(f"Asiento contable no generado para {invoice_dict.get('invoiceNumber')}")

                        # Event Bus: notificar emisión de factura
                        try:
                            from app.events import get_event_bus, InvoiceEmitted
                            get_event_bus().publish(InvoiceEmitted(
                                owner_uid=owner_uid,
                                invoice_id=target_invoice_id,
                                invoice_number=invoice_dict.get("invoiceNumber", ""),
                                invoice_data=invoice_dict,
                                sandbox=sandbox,
                                country=get_current_country(),
                            ))
                        except Exception:
                            pass
                    
                    logs = DatabaseService.get_sequence_logs(owner_uid, company_id=company_id, sandbox=sandbox)
                    log = next((l for l in logs if l["encf"] == res.get("encf")), None)
                    if log:
                        # Verificar cuadratura y regla de tolerancia
                        cuadratura = DGIIService.check_tolerancia_cuadratura(invoice_dict["items"], invoice_dict["total"])
                        estado_dgii = "ACCEPTED" if cuadratura["within_tolerance"] else "ACCEPTED_CONDITIONAL"
                        
                        sig_show = res.get("xmlSignature") or res.get("trackId") or "N/A"
                        motivo = f"Aprobado por la DGII. Firma/TrackID: {sig_show[:12]}"
                        if estado_dgii == "ACCEPTED_CONDITIONAL":
                            motivo = f"Aceptado Condicional por tolerancia: {', '.join(cuadratura['warnings'])}"
                        
                        DatabaseService.update_sequence_log(owner_uid, log["id"], {
                            "estado": estado_dgii,
                            "motivo": motivo,
                            "xmlEnviado": json.dumps(res.get("requestPayload"), indent=2) if res.get("requestPayload") else "",
                            "respuestaDGII": json.dumps(res.get("responseBody"), indent=2) if res.get("responseBody") else ""
                        }, company_id=company_id, sandbox=sandbox)
                        
                    _log_dgii_emission_to_audit(owner_uid, invoice_dict, res, session['user']['email'],
                                                 performed_by_name=session['user'].get('name', 'Sistema'),
                                                 company_id=company_id, sandbox=sandbox,
                                                 entity_id=target_invoice_id)
                    msg = f"¡Comprobante emitido con éxito! e-NCF: {res.get('encf')}"
                    if action == 'emitir_cobrar':
                        msg = f"¡Comprobante emitido y cobrado con éxito! e-NCF: {res.get('encf')}"
                    if res.get("mode") == "FALLBACK":
                        msg = f"⚠️ ¡Comprobante emitido en modalidad de contingencia (sin conexión a DGII)! e-NCF: {res.get('encf')}. Recuerde sincronizarlo con la DGII en un plazo máximo de 72 horas."
                    flash(msg, "success")

                    # Notificación automática por correo si fue aceptado por DGII
                    if not pending_dgii:
                        auto_ok, auto_msg = auto_notify_invoice_if_accepted(
                            owner_uid, invoice_dict, company_id=company_id, sandbox=sandbox
                        )
                        if auto_ok:
                            flash("📧 Factura enviada automáticamente al cliente por correo.", "info")
                else:
                    # DGII rechazó — marcar como rechazado, NO como emitido
                    error_msg = res.get('message', res.get('error', 'Error desconocido de DGII'))
                    invoice_dict["status"] = "Rechazado DGII"
                    invoice_dict["dgiiError"] = str(error_msg)[:200]
                    invoice_dict["enviadoADGII"] = True
                    DatabaseService.save_invoice(owner_uid, target_invoice_id, invoice_dict, company_id=company_id, sandbox=sandbox)
                    
                    _log_dgii_emission_to_audit(owner_uid, invoice_dict, res, session['user']['email'],
                                                 performed_by_name=session['user'].get('name', 'Sistema'),
                                                 company_id=company_id, sandbox=sandbox,
                                                 entity_id=target_invoice_id)
                    
                    # Marcar el sequence log como FALLIDO
                    if log_id:
                        DatabaseService.update_sequence_log(owner_uid, log_id, {
                            "estado": "FAILED",
                            "motivo": f"DGII rechazó: {error_msg}",
                            "respuestaDGII": json.dumps(res.get("responseBody"), indent=2) if res.get("responseBody") else ""
                        }, company_id=company_id, sandbox=sandbox)
                    flash(f"❌ DGII rechazó el comprobante: {error_msg}. Corrige y reintenta.", "error")
                    return redirect(url_for('web_invoices.invoice_detail', invoice_id=target_invoice_id))
            except Exception as e:
                # Marcar el sequence log como FALLIDO ante excepción no manejada
                if log_id:
                    DatabaseService.update_sequence_log(owner_uid, log_id, {
                        "estado": "FAILED",
                        "motivo": f"Excepción en emisión: {str(e)}"
                    }, company_id=company_id, sandbox=sandbox)
                err_str = str(e)
                is_no_seq = any(kw in err_str.lower() for kw in ['secuencia', 'agotada', 'expirada', 'no hay una secuencia'])
                if is_no_seq:
                    flash('No hay comprobantes fiscales disponibles. La factura se guardó como borrador. Puede emitirla más tarde desde el detalle.', 'warning')
                else:
                    flash(f"Borrador creado, pero fallo en emisión: {err_str}", "error")
            return redirect(url_for('web_invoices.invoice_detail', invoice_id=target_invoice_id, show_print_options='1' if action == 'emitir_cobrar' else None))
        else:
            flash('Borrador de documento guardado exitosamente.', 'success')
            return redirect(url_for('web_invoices.invoice_detail', invoice_id=target_invoice_id))

    # Cargar catálogo de ítems, clientes y almacenes para alimentar form
    clients = DatabaseService.get_clients(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    catalog = [it for it in DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id')) if it.get('isActive', True)]
    warehouses = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox)
    branches = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=sandbox)
    bank_accounts = DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox)
    default_income_bank_account_id = ''
    selected_client_id = existing_invoice.get('clientId', '') if existing_invoice else ''
    selected_client = DatabaseService.get_client(owner_uid, selected_client_id, company_id=company_id, sandbox=sandbox) if selected_client_id else None
    if selected_client and selected_client.get('defaultIncomeBankAccountId'):
        default_income_bank_account_id = selected_client['defaultIncomeBankAccountId']
    if not default_income_bank_account_id:
        default_income = next((account for account in bank_accounts if account.get('isDefaultIncome')), None)
        default_income_bank_account_id = default_income.get('id', '') if default_income else ''
    selected_bid = g.get('branch_id') or session.get('selected_branch_id')
    projects = DatabaseService.get_projects(owner_uid, company_id=company_id, branch_id=selected_bid, sandbox=sandbox) if selected_bid else []
    active_project_id = session.get('selected_project_id') or ''

    # Existencias por almacén para bloquear selección de productos agotados en el modal
    inventory_stock = DatabaseService.get_inventory_stock(owner_uid, company_id=company_id, sandbox=sandbox) or []
    stock_by_item = {}
    for st in inventory_stock:
        item_id = str(st.get("itemId") or "")
        wh_id = str(st.get("warehouseId") or "")
        if item_id and wh_id:
            stock_by_item.setdefault(item_id, {})[wh_id] = float(st.get("quantity") or 0.0)
    for it in catalog:
        it["warehouse_stocks"] = stock_by_item.get(str(it.get("id") or ""), {})

    catalog_json = json.dumps(catalog)
    clients_json = json.dumps(clients)

    # Cargar listas de precios para integración en facturación
    price_lists = DatabaseService.get_price_lists(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    active_price_lists = [pl for pl in price_lists if pl.get('isActive', True)]
    catalog_by_id = {it['id']: it for it in catalog}
    price_list_prices = {}
    for pl in price_lists:
        if pl.get('isActive', True):
            prices = DatabaseService.get_price_list_items(owner_uid, pl['id'], company_id=company_id, sandbox=sandbox)
            if prices:
                price_list_prices[pl['id']] = {}
                for item_id, price_data in prices.items():
                    mode = price_data.get('pricingMode', 'fixed')
                    disc = float(price_data.get('discountPercentage', 0.0))
                    raw_price = float(price_data.get('price', 0.0))
                    cat_item = catalog_by_id.get(item_id)
                    if mode == 'discount' and cat_item and 'price' in cat_item:
                        base_p = float(cat_item.get('price', 0.0))
                        effective_price = round(base_p * (1.0 - (disc / 100.0)), 2)
                    else:
                        effective_price = raw_price
                    price_list_prices[pl['id']][item_id] = {
                        "price": effective_price,
                        "costPrice": price_data.get('costPrice', 0.0),
                        "wholesalePrice": price_data.get('wholesalePrice', 0.0),
                        "pricingMode": mode,
                        "discountPercentage": disc
                    }
    price_list_prices_json = json.dumps(price_list_prices)

    default_price_list = next((pl for pl in active_price_lists if pl.get('isDefault')), None)
    default_price_list_id = default_price_list['id'] if default_price_list else ''

    # Cargar centros de costo para el formulario de documento
    cost_centers = DatabaseService.get_cost_centers(owner_uid, company_id=company_id, sandbox=sandbox)
    active_cost_centers = [cc for cc in cost_centers if cc.get('isActive', True)]

    _tax_rules = DatabaseService.get_tax_rules(owner_uid, company_id=company_id)
    _isr_withholding_options = isr_withholding_options(_tax_rules)
    _itbis_withholding_options = itbis_withholding_options(_tax_rules)

    default_date = (existing_invoice.get('date', datetime.now(timezone(timedelta(hours=-4))).strftime("%Y-%m-%d %H:%M:%S"))[:10] if existing_invoice else datetime.now(timezone(timedelta(hours=-4))).strftime("%Y-%m-%d"))
    default_due_date = existing_invoice.get('dueDate', (datetime.now(timezone(timedelta(hours=-4))) + timedelta(days=30)).strftime("%Y-%m-%d")) if existing_invoice else (datetime.now(timezone(timedelta(hours=-4))) + timedelta(days=30)).strftime("%Y-%m-%d")

    # --- ECF types: tipos con secuencia activa × régimen del emisor ---
    all_seqs = DatabaseService.get_sequences(owner_uid, company_id=company_id, sandbox=sandbox)
    active_seqs = [s for s in all_seqs
                   if s.get('estado', '').upper() == 'ACTIVA'
                   and not s.get('bloqueadaManualmente', False)
                   and (not g.get('branch_id') or s.get('branchId') == g.get('branch_id'))
                   and (not g.get('project_id') or s.get('projectId') == g.get('project_id'))]
    seq_codes = sorted({s['tipoComprobante'] for s in active_seqs if s.get('tipoComprobante')})

    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    regimen = DGIIService.normalize_regimen(profile.get("regimenFiscal", "ordinary")) if profile else "ordinary"
    regimen_rules = DGIIService.get_regimen_rules(regimen)
    allowed_by_regimen = set(regimen_rules.get("allowed_ecf_types", []))
    _ecf_types = [_by_code(c) for c in seq_codes if c in allowed_by_regimen]
    if existing_invoice:
        current_code = _by_code(existing_invoice.get("ecfType", "E32")).code
        if current_code not in {t.code for t in _ecf_types}:
            _ecf_types.append(_by_code(current_code))

    _sale_codes = ('E31', 'E32', 'E44', 'E45', 'E46')
    _ecf_types = [t for t in _ecf_types if t.code in _sale_codes]
    for code in _sale_codes:
        if code in allowed_by_regimen and code not in {t.code for t in _ecf_types}:
            _ecf_types.append(_by_code(code))

    CLIENT_ECF_RULES = {
        "NORMAL": {"hasRnc": {"def": "E32", "types": ["E31", "E32", "E45"]}, "noRnc": {"def": "E32", "types": ["E32"]}},
        "GOVERNMENT": {"def": "E45", "types": ["E45"]},
        "SPECIAL_REGIME": {"def": "E44", "types": ["E44", "E31"]},
        "FOREIGN": {"def": "E46", "types": ["E46"]},
    }

    return render_template(
        'invoices/new.html',
        active_page=active_page,
        document_type=document_type,
        clients=clients,
        catalog_json=catalog_json,
        clients_json=clients_json,
        default_date=default_date,
        default_due_date=default_due_date,
        warehouses=warehouses,
        branches=branches,
        invoice=existing_invoice,
        price_list_prices_json=price_list_prices_json,
        price_lists=active_price_lists,
        default_price_list_id=default_price_list_id,
        cost_centers=active_cost_centers,
        projects=projects,
        active_project_id=active_project_id,
        ecf_types=_ecf_types,
        available_ecf_codes=[t.code for t in _ecf_types],
        client_ecf_rules=CLIENT_ECF_RULES,
        isr_withholding_options=_isr_withholding_options,
        itbis_withholding_options=_itbis_withholding_options,
        bank_accounts=bank_accounts,
        default_income_bank_account_id=default_income_bank_account_id,
    )


def _get_client_email(owner_uid, invoice, sandbox=True, company_id=None):
    """Retorna el email del cliente de la factura, si está disponible."""
    try:
        explicit_invoice_email = invoice.get("recipient_email") or ""

        # 2. Resolver company_id si no fue pasado
        if not company_id:
            company_id = invoice.get("companyId") or invoice.get("company_id")
        if not company_id:
            try:
                from flask import has_request_context, session
                if has_request_context():
                    company_id = session.get("selected_company_id")
            except Exception:
                pass

        # 3. Buscar en el perfil del cliente por clientId
        client_id = invoice.get("clientId", "")
        if client_id and client_id != "default":
            client = DatabaseService.get_client(owner_uid, client_id, sandbox=sandbox, company_id=company_id)
            if client:
                email = get_client_communication_email(client, invoice, explicit_invoice_email)
                if email and "@" in email:
                    return email

            clients = DatabaseService.get_clients(owner_uid, company_id=company_id, sandbox=sandbox)
            client = next((c for c in clients if c.get("id") == client_id), None)
            if client:
                email = get_client_communication_email(client, invoice, explicit_invoice_email)
                if email and "@" in email:
                    return email

        # 4. Fallback por RNC del comprador/cliente
        client_rnc = (invoice.get("clientRNC") or invoice.get("rncComprador") or "").replace("-", "").strip()
        if client_rnc:
            clients = DatabaseService.get_clients(owner_uid, company_id=company_id, sandbox=sandbox)
            client = next((c for c in clients if (c.get("rnc") or "").replace("-", "").strip() == client_rnc), None)
            if client:
                email = get_client_communication_email(client, invoice, explicit_invoice_email)
                if email and "@" in email:
                    return email
    except Exception as e:
        import logging
        logging.warning(f"Error obteniendo email del cliente: {e}")
        fallback = get_client_communication_email(invoice=invoice, explicit_email=explicit_invoice_email)
        return fallback if "@" in fallback else ""

def _enrich_invoice_totals(invoice):
    """Calcula y agrega totales de impuestos adicionales de forma dinámica para compatibilidad y visualización."""
    if not invoice:
        return invoice

    # Fecha de vencimiento de la secuencia e-NCF (RI DGII §18.2.1): extraerla del
    # XML firmado almacenado para mostrarla en el PDF (excepto E32/E34, ocultos en template).
    if not invoice.get("fechaVencimientoSecuencia"):
        xml_content = invoice.get("xmlContent") or ""
        if xml_content:
            try:
                from app.services.dgii_signer import DgiiSigner
                fvs = DgiiSigner.extract_fecha_vencimiento_secuencia(xml_content)
                if fvs and len(fvs) >= 10:
                    invoice["fechaVencimientoSecuencia"] = f"{fvs[-4:]}-{fvs[3:5]}-{fvs[:2]}"
            except Exception:
                pass
        
    total_propina = 0.0
    total_cdt = 0.0
    total_isc_especifico = 0.0
    total_isc_advalorem = 0.0
    total_otros_selectivos = 0.0
    
    for item in invoice.get("items", []):
        isc_esp = float(item.get("isc_especifico_amount") or 0.0)
        isc_adv = float(item.get("isc_advalorem_amount") or 0.0)
        otros_imp = float(item.get("otros_impuestos_amount") or 0.0)
        cod_imp = str(item.get("codigoImpuesto") or "").strip().zfill(3)
        
        total_isc_especifico += isc_esp
        total_isc_advalorem += isc_adv
        
        if cod_imp == "001":
            total_propina += otros_imp
        elif cod_imp == "002":
            total_cdt += otros_imp
        elif cod_imp in ["003", "004", "005"]:
            total_otros_selectivos += otros_imp
            
    invoice["totalPropina"] = round(total_propina, 2)
    invoice["totalCDT"] = round(total_cdt, 2)
    invoice["totalISCEspecifico"] = round(total_isc_especifico, 2)
    invoice["totalISCAdValorem"] = round(total_isc_advalorem, 2)
    invoice["totalOtrosSelectivos"] = round(total_otros_selectivos, 2)
    invoice["totalISCTotal"] = round(total_isc_especifico + total_isc_advalorem + total_otros_selectivos, 2)
    invoice["totalImpuestosAdicionales"] = round(invoice["totalISCTotal"] + total_propina + total_cdt, 2)
    
    return invoice

import html
from markupsafe import Markup
import re

def _history_timestamp(value):
    """Normaliza timestamps históricos para ordenarlos cronológicamente."""
    if not value:
        return ""
    text = str(value).strip()
    if "T" not in text and len(text) >= 19 and text[10] == " ":
        text = text[:10] + "T" + text[11:]
    return text

def format_mentions(content, users):
    if not content:
        return ""
    escaped_content = html.escape(content)
    sorted_users = sorted(users, key=lambda x: len(x.get("name", "")), reverse=True)
    for u in sorted_users:
        name = u.get("name", "")
        email = u.get("email", "")
        if not name:
            continue
        escaped_name = re.escape(html.escape(name))
        escaped_email = re.escape(html.escape(email))
        pattern = rf"@({escaped_name}|{escaped_email})\b"
        replacement = r'<span class="mention-tag" style="background-color: rgba(124, 58, 237, 0.15); color: var(--accent-purple); font-weight: 600; padding: 2px 6px; border-radius: 4px; border: 1px solid rgba(124, 58, 237, 0.25);">@\1</span>'
        escaped_content = re.sub(pattern, replacement, escaped_content, flags=re.IGNORECASE)
    return Markup(escaped_content)

def process_comment_mentions(owner_uid, content, entity_id, entity_name, entity_type, entity_url_path, sandbox):
    taggable_users = []
    owner_prof = DatabaseService.get_user_profile(owner_uid, company_id=company_id)
    if owner_prof:
        taggable_users.append({
            "uid": owner_uid,
            "name": owner_prof.get("name", "Propietario"),
            "email": owner_prof.get("email", ""),
            "role": "owner"
        })
    team = DatabaseService.get_team_members(owner_uid, company_id=company_id) or []
    for member in team:
        taggable_users.append({
            "uid": member.get("uid"),
            "name": member.get("name", ""),
            "email": member.get("email", ""),
            "role": member.get("role", "collaborator")
        })
        
    for u in taggable_users:
        name = u.get("name", "")
        email = u.get("email", "")
        uid = u.get("uid")
        if not uid or not email:
            continue
            
        if 'user' in session and session['user'].get('uid') == uid:
            continue
            
        escaped_name = re.escape(name)
        escaped_email = re.escape(email)
        pattern = rf"@({escaped_name}|{escaped_email})\b"
        if re.search(pattern, content, re.IGNORECASE):
            notif_id = str(uuid.uuid4())
            
            # Map entity types to display names
            entity_type_display = {
                "invoice": "del documento",
                "expense": "del gasto",
                "contract": "del contrato",
                "shift": "del turno de caja"
            }.get(entity_type, "del documento")

            notif_dict = {
                "id": notif_id,
                "title": "Nueva mención en un comentario",
                "message": f"{session['user'].get('name', session['user']['email'])} te mencionó en un comentario {entity_type_display} {entity_name}.",
                "documentId": entity_id,
                "documentNumber": entity_name,
                "link": f"{entity_url_path}",
                "createdAt": datetime.now(timezone.utc).isoformat(),
                "read": False,
                "type": "mention",
                "sandbox": bool(sandbox)
            }
            DatabaseService.create_user_notification(uid, notif_dict)
            
            from flask import request
            try:
                base_url = request.host_url.rstrip('/')
            except Exception:
                base_url = os.environ.get("PORTAL_BASE_URL", "http://localhost:5001").rstrip('/')
            doc_url = f"{base_url}{entity_url_path}"
            
            from app.services.notifications import NotificationService
            
            # Obtener el nombre comercial de la empresa
            company = DatabaseService.get_company(owner_uid, company_id=company_id) or {}
            issuer_company_name = company.get("tradeName") or company.get("companyName") or get_product_name()
            
            NotificationService.send_mention_notification(
                recipient_email=email,
                recipient_name=name,
                commenter_name=session['user'].get('name', session['user']['email']),
                comment_snippet=content[:150] + ("..." if len(content) > 150 else ""),
                doc_number=entity_name,
                doc_url=doc_url,
                issuer_company_name=issuer_company_name,
                sandbox=sandbox
            )

@web_invoices_bp.route('/notifications/mark-read', methods=['POST'])
def mark_notifications_read():
    if 'user' not in session:
        return jsonify({"success": False, "message": "No autenticado"}), 401
    user_uid = session['user']['uid']
    success = DatabaseService.mark_user_notifications_read(user_uid)
    return jsonify({"success": success})

@web_invoices_bp.route('/invoices/<invoice_id>')
def invoice_detail(invoice_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))

    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Detalle de Factura", required_permission="canInvoice"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Factura no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_invoices'))

    # Reparar proformas antiguas que recibieron pagos antes de separar el
    # estado comercial del estado de cobro. La reparación queda persistida.
    if (
        invoice.get('documentType') == 'proforma'
        and invoice.get('status') in ('Pago parcial', 'Pagada')
        and not invoice.get('convertedToInvoiceId')
    ):
        invoice['paymentStatus'] = invoice.get('status')
        invoice['status'] = 'Aprobada'
        DatabaseService.save_invoice(
            owner_uid, invoice_id, invoice,
            company_id=company_id, sandbox=sandbox
        )

    is_proforma = invoice.get('documentType') == 'proforma'
    
    invoice = _enrich_invoice_totals(invoice)
        
    payments = DatabaseService.get_invoice_payments(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    branches = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=sandbox)
    branch = next((b for b in branches if b['id'] == invoice.get("branchId")), None)
    if not branch and branches:
        branch = branches[0]
        
    # Motor de Mora dinámico
    agreement = invoice.get("paymentAgreement") or {"enabled": False, "lateFeePercentage": 5.0}
    late_fee_percentage = float(agreement.get("lateFeePercentage", 5.0))
    
    total_mora = 0.0
    installments_with_mora = []
    
    hoy = datetime.now(timezone.utc)
    
    for inst in invoice.get("installments", []):
        inst_rem = float(inst.get("remainingBalance", 0.0))
        inst_due_str = inst.get("dueDate", "")
        
        dias_retraso = 0
        mora_cuota = 0.0
        
        if inst.get("status") == "Pendiente" and inst_due_str and not inst.get("moraForgiven"):
            try:
                due_date_dt = datetime.strptime(inst_due_str[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                if hoy > due_date_dt:
                    dias_retraso = (hoy - due_date_dt).days
                    # Recargo mensual de mora calculado por día
                    tasa_diaria = (late_fee_percentage / 100.0) / 30.0
                    mora_cuota = round(inst_rem * tasa_diaria * dias_retraso, 2)
            except Exception as e:
                print(f"Error parseando vencimiento de cuota: {e}")
                
        inst["diasRetraso"] = dias_retraso
        inst["mora"] = mora_cuota
        total_mora += mora_cuota
        
        installments_with_mora.append(inst)
        
    invoice["installments"] = installments_with_mora
    invoice["totalMora"] = round(total_mora, 2)
    invoice["overdue"] = (total_mora > 0.0)
    
    comments = DatabaseService.get_invoice_comments(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    
    # Obtener el historial de auditoría
    try:
        from app.services.audit_service import AuditService
        history_logs = AuditService.get_document_logs(
            owner_uid, invoice, company_id=company_id, sandbox=sandbox
        )

        # Los eventos fiscales se guardan en sequence_logs, no en audit_logs.
        # Integrarlos aquí permite mostrar emisión, respuesta DGII y sincronización.
        sequence_log_id = invoice.get("sequenceLogId") or invoice.get("sequence_log_id")
        sequence_logs = DatabaseService.get_sequence_logs(
            owner_uid, company_id=company_id, sandbox=sandbox
        )
        sequence_log = next(
            (
                log for log in sequence_logs
                if (sequence_log_id and log.get("id") == sequence_log_id)
                or (not sequence_log_id and log.get("encf") == invoice.get("encf"))
            ),
            None,
        )
        if sequence_log:
            sequence_timestamp = sequence_log.get("fechaRegistro") or ""
            history_logs.append({
                "id": f"sequence:{sequence_log.get('id', '')}",
                "action": sequence_log.get("estado", "SEQUENCE"),
                "module": "Secuencias Fiscales",
                "entityId": invoice_id,
                "entityLabel": f"{sequence_log.get('encf') or invoice.get('encf', '')} — {sequence_log.get('motivo', '')}",
                "performedBy": sequence_log.get("usuario", "Sistema"),
                "performedByEmail": sequence_log.get("usuario", ""),
                "timestamp": sequence_timestamp,
                "isSandbox": sandbox,
                "ipAddress": "",
                "userAgent": "",
                "before": {},
                "after": {
                    "sequenceStatus": sequence_log.get("estado", ""),
                    "dgiiResponse": sequence_log.get("respuestaDGII", ""),
                },
            })
            history_logs.sort(key=lambda log: log.get("timestamp", ""), reverse=True)
    except Exception as e:
        print(f"⚠️ Error al obtener logs de auditoría: {e}")
        history_logs = []

    if invoice.get('inventoryReturns') and not any(log.get('action') == 'INVENTORY_RETURN' for log in history_logs):
        history_logs.append({
            'id': f'inventory-return:{invoice_id}',
            'action': 'INVENTORY_RETURN',
            'module': 'Facturas',
            'entityId': invoice_id,
            'entityLabel': f"Devolución de mercancía {invoice.get('invoiceNumber', invoice_id)}",
            'performedBy': 'Sistema',
            'performedByEmail': '',
            'timestamp': invoice.get('createdAt') or invoice.get('date') or '',
            'ipAddress': '',
            'userAgent': '',
            'before': {},
            'after': {'inventoryReturns': invoice.get('inventoryReturns', []), 'source': 'CREDIT_NOTE'},
        })
        history_logs.sort(key=lambda log: log.get('timestamp', ''), reverse=True)

    for log in history_logs:
        log['timestamp'] = _history_timestamp(log.get('timestamp'))
    history_logs.sort(key=lambda log: log.get('timestamp', ''), reverse=True)

    if not any(log.get('action') == 'CREATE' for log in history_logs):
        created_at = invoice.get('createdAt') or invoice.get('date') or ''
        created_by = invoice.get('createdBy') or invoice.get('registeredBy') or 'Sistema'
        history_logs.append({
            'id': f'created-fallback:{invoice_id}',
            'action': 'CREATE',
            'module': 'Facturas',
            'entityId': invoice_id,
            'entityLabel': f"Documento creado: {invoice.get('invoiceNumber', invoice_id)}",
            'performedBy': created_by,
            'performedByEmail': '',
            'timestamp': created_at,
            'ipAddress': '',
            'userAgent': '',
            'before': {},
            'after': {'invoiceNumber': invoice.get('invoiceNumber', ''), 'ecfType': invoice.get('ecfType', ''), 'items': invoice.get('items', [])},
        })
        history_logs.sort(key=lambda log: log.get('timestamp', ''), reverse=True)
        
    # Load taggable users
    taggable_users = []
    owner_prof = DatabaseService.get_user_profile(owner_uid, company_id=company_id)
    if owner_prof:
        taggable_users.append({
            "uid": owner_uid,
            "name": owner_prof.get("name", "Propietario"),
            "email": owner_prof.get("email", ""),
            "role": "owner"
        })
    team = DatabaseService.get_team_members(owner_uid, company_id=company_id) or []
    for member in team:
        taggable_users.append({
            "uid": member.get("uid"),
            "name": member.get("name", ""),
            "email": member.get("email", ""),
            "role": member.get("role", "collaborator")
        })
        
    bank_accounts = DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox)
    projects = DatabaseService.get_projects(owner_uid, company_id=company_id, branch_id=invoice.get('branchId'), sandbox=sandbox) if invoice.get('branchId') else DatabaseService.get_projects(owner_uid, company_id=company_id, sandbox=sandbox)

    invoice = _enrich_invoice_totals(invoice)

    if invoice.get('isQuotation'):
        if apply_expiry_status(invoice):
            persist_quotation_vencida(owner_uid, invoice_id, sandbox=sandbox, company_id=company_id)
        expiry = quotation_expiry(invoice)
        invoice['quotationExpired'] = bool(expiry.get('expired'))
        invoice['quotationExpiryDate'] = expiry.get('expiry_date') or ''

    ecf_type = str(invoice.get('ecfType') or '').upper()
    is_fiscal_note = (
        'E33' in ecf_type or 'E34' in ecf_type
        or 'NOTA DE CRÉDITO' in ecf_type or 'NOTA DE CREDITO' in ecf_type
        or 'NOTA DE DÉBITO' in ecf_type or 'NOTA DE DEBITO' in ecf_type
        or ecf_type in ('33', '34')
    )
    detail_page = (
        'proformas' if invoice.get('documentType') == 'proforma'
        else 'quotations' if invoice.get('isQuotation')
        else 'fiscal_notes' if is_fiscal_note
        else 'invoices'
    )
    warehouses = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox)
    note_summary = _related_fiscal_notes(
        invoice,
        DatabaseService.get_invoices(owner_uid, sandbox=sandbox, company_id=company_id, include_all=True),
    )
    credit_note_return_items = []
    if 'E34' in str(invoice.get('ecfType', '')) or str(invoice.get('ecfType', '')) in ('34', 'Nota de Crédito'):
        from app.services.credit_note_inventory_service import CreditNoteInventoryService
        original = CreditNoteInventoryService.get_reference_invoice(owner_uid, company_id, invoice, sandbox=sandbox)
        if original:
            note_keys = {
                str(item.get('catalogId') or item.get('itemId') or item.get('id') or item.get('code') or '').strip()
                for item in invoice.get('items', [])
            }
            registered_returns = invoice.get('inventoryReturns', []) or []
            registered_keys = {str(item.get('itemId') or '').strip() for item in registered_returns}
            for original_item in original.get('items', []):
                key = str(original_item.get('catalogId') or original_item.get('itemId') or original_item.get('id') or original_item.get('code') or '').strip()
                if key and key not in note_keys and key not in registered_keys:
                    credit_note_return_items.append(original_item)
    return render_template('invoices/detail.html', active_page=detail_page, invoice=invoice, company=company, branch=branch, payments=payments, client_email=_get_client_email(owner_uid, invoice, sandbox=sandbox, company_id=company_id), comments=comments, taggable_users=taggable_users, format_mentions=format_mentions, history_logs=history_logs, bank_accounts=bank_accounts, projects=projects, warehouses=warehouses, credit_note_return_items=credit_note_return_items, show_print_options=request.args.get('show_print_options') == '1', **note_summary)


@web_invoices_bp.route('/invoices/<invoice_id>/credit-note-return', methods=['POST'])
def credit_note_return_to_inventory(invoice_id):
    """Registra explícitamente la devolución física de una E34 al inventario."""
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Devolución de mercancía", required_permission="canInvoice"), 403

    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Nota de crédito no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_invoices'))

    from app.services.credit_note_inventory_service import CreditNoteInventoryService
    if not CreditNoteInventoryService.is_credit_note_e34(invoice):
        flash('La devolución de mercancía solo aplica a notas de crédito E34.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
    if invoice.get('status') == 'Anulada' or invoice.get('dgiiStatus') in ('REJECTED', 'RECHAZADO'):
        flash('No se puede registrar una devolución para una nota anulada o rechazada.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
    if not CreditNoteInventoryService._is_fiscally_accepted(invoice):
        flash('La devolución solo puede registrarse cuando la nota haya sido aceptada por DGII.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    original = CreditNoteInventoryService.get_reference_invoice(
        owner_uid, company_id, invoice, sandbox=sandbox
    )
    return_items = []
    if original:
        note_keys = {
            str(item.get('catalogId') or item.get('itemId') or item.get('id') or item.get('code') or '').strip()
            for item in invoice.get('items', [])
        }
        registered_returns = invoice.get('inventoryReturns', []) or []
        registered_keys = {str(item.get('itemId') or '').strip() for item in registered_returns}
        return_items = [
            item for item in original.get('items', [])
            if str(item.get('catalogId') or item.get('itemId') or item.get('id') or item.get('code') or '').strip()
            not in note_keys and str(item.get('catalogId') or item.get('itemId') or item.get('id') or item.get('code') or '').strip() not in registered_keys
        ]

    warehouse_id = (request.form.get('warehouseId') or '').strip()
    warehouses = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox) or []
    valid_warehouses = {str(w.get('id')) for w in warehouses}
    if warehouse_id not in valid_warehouses:
        flash('Seleccione un almacén válido para recibir la mercancía.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    selected = {}
    allowed_reasons = {'defectuoso', 'equivocado', 'danado', 'no_corresponde', 'exceso', 'vencido', 'cambio_cliente', 'otro'}
    allowed_conditions = {'disponible', 'cuarentena', 'merma'}
    process_items = []
    for item in return_items:
        item_id = str(item.get('catalogId') or item.get('itemId') or item.get('id') or '')
        if not item_id or item.get('type', 'Bien') != 'Bien':
            continue
        try:
            quantity = float(request.form.get(f'quantity_{item_id}', '0') or 0)
        except (TypeError, ValueError):
            quantity = 0.0
        max_quantity = float(item.get('quantity', 0) or 0)
        if quantity < 0 or quantity > max_quantity + 0.0001:
            flash(f'La cantidad a devolver de {item.get("name", "el artículo")} no es válida.', 'error')
            return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        if quantity > 0:
            reason = (request.form.get(f'reason_{item_id}') or '').strip()
            condition = (request.form.get(f'condition_{item_id}') or 'disponible').strip()
            notes = (request.form.get(f'notes_{item_id}') or '').strip()
            if reason not in allowed_reasons or condition not in allowed_conditions or (reason == 'otro' and not notes):
                flash(f'Complete la razón, condición y detalle requerido de {item.get("name", "el artículo")}.', 'error')
                return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
            selected[item_id] = {'quantity': quantity, 'reason': reason, 'condition': condition, 'notes': notes}

    if not selected:
        flash('Seleccione al menos un artículo y una cantidad a devolver.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    for item in return_items:
        item_id = str(item.get('catalogId') or item.get('itemId') or item.get('id') or '')
        return_data = selected.get(item_id)
        item['reingresoStock'] = bool(return_data)
        item['quantityReturned'] = return_data['quantity'] if return_data else 0.0
        if item['reingresoStock']:
            item['warehouseId'] = warehouse_id
            item['returnReason'] = return_data['reason']
            item['returnCondition'] = return_data['condition']
            item['returnNotes'] = return_data['notes']
            process_items.append(item)
    if process_items:
        inventory_returns = invoice.get('inventoryReturns', []) or []
        catalog = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox) or []
        by_code = {str(item.get('code') or '').strip().lower(): item for item in catalog if item.get('code')}
        by_name = {str(item.get('name') or '').strip().lower(): item for item in catalog if item.get('name')}
        by_id = {str(item.get('id')): item for item in catalog if item.get('id')}
        for item in process_items:
            catalog_item = by_id.get(str(item.get('catalogId') or item.get('itemId') or item.get('id') or ''))
            if not catalog_item:
                catalog_item = by_code.get(str(item.get('code') or '').strip().lower()) or by_name.get(str(item.get('name') or '').strip().lower())
            if not catalog_item:
                continue
            canonical_id = str(catalog_item.get('id'))
            item['catalogId'] = canonical_id
            item['itemId'] = canonical_id
            item['id'] = canonical_id
            inventory_returns.append({
                'itemId': canonical_id,
                'name': item.get('name', ''),
                'code': item.get('code', ''),
                'quantityReturned': item.get('quantityReturned', 0),
                'warehouseId': item.get('warehouseId', warehouse_id),
                'returnReason': item.get('returnReason', ''),
                'returnCondition': item.get('returnCondition', 'disponible'),
                'returnNotes': item.get('returnNotes', ''),
            })
        invoice['inventoryReturns'] = inventory_returns
        from app.services.audit_service import AuditService, MODULE_FACTURAS
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action="INVENTORY_RETURN",
            module=MODULE_FACTURAS,
            entity_id=invoice_id,
            entity_label=f"Devolución de mercancía {invoice.get('invoiceNumber', invoice_id)}",
            user_session=session.get('user', {}),
            before=None,
            after={"inventoryReturns": process_items, "source": "CREDIT_NOTE"},
            sandbox=sandbox,
            company_id=company_id,
        )
    invoice['warehouseId'] = warehouse_id
    invoice['id'] = invoice_id

    process_invoice = dict(invoice)
    if process_items:
        process_invoice['items'] = process_items

    transactions = CreditNoteInventoryService.process_credit_note_stock_reentry(
        owner_uid=owner_uid,
        company_id=company_id,
        credit_note_dict=process_invoice,
        sandbox=sandbox,
        default_warehouse_id=warehouse_id,
    )
    if not transactions:
        if not return_items:
            message = 'No se encontraron artículos removidos entre la factura original y esta nota de crédito.'
        elif not any(item.get('reingresoStock') for item in return_items):
            message = 'No se seleccionó una cantidad válida para ningún artículo.'
        else:
            message = 'No se pudo crear el movimiento. Verifique que el artículo exista en el catálogo y que el almacén sea válido.'
        flash(message, 'error')
    else:
        invoice['stockReturnRegistered'] = True
        DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)
        flash('Devolución de mercancía registrada en inventario.', 'success')
    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

@web_invoices_bp.route('/invoices/<invoice_id>/comments/new', methods=['POST'])
def add_invoice_comment(invoice_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    content = request.form.get('content', '').strip()
    if not content:
        flash('El comentario no puede estar vacío.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
    attachment_url = ""
    attachment_name = ""
    
    file = request.files.get('attachment')
    if file and file.filename:
        try:
            file_data = file.read()
            mime_type = file.mimetype or "application/octet-stream"
            filename = f"comment_{invoice_id}_{str(uuid.uuid4())[:8]}_{file.filename}"
            destination_path = f"users/{owner_uid}/comments/{filename}"
            
            attachment_url = DatabaseService.upload_file_to_storage(
                file_data=file_data,
                destination_path=destination_path,
                mime_type=mime_type
            )
            attachment_name = file.filename
        except Exception as e:
            flash(f"Advertencia: No se pudo cargar el archivo adjunto: {html.escape(str(e))}", 'warning')
            
    visible_to_client = request.form.get('visible_to_client') == 'on'

    comment_id = str(uuid.uuid4())
    comment_dict = {
        "content": content,
        "createdBy": session['user']['email'],
        "createdByName": session['user'].get('name', session['user']['email']),
        "createdByUid": session['user']['uid'],
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "attachmentUrl": attachment_url,
        "attachmentName": attachment_name,
        "edited": False,
        "visibleToClient": visible_to_client
    }
    
    DatabaseService.save_invoice_comment(owner_uid, invoice_id, comment_id, comment_dict, company_id=company_id, sandbox=sandbox)
    
    # Process mentions
    try:
        invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox) or {}
        invoice_number = invoice.get('invoiceNumber', invoice_id)
        entity_url = f"/invoices/{invoice_id}?sandbox={'true' if sandbox else 'false'}"
        process_comment_mentions(owner_uid, content, invoice_id, invoice_number, "invoice", entity_url, sandbox)
    except Exception as ex:
        print(f"⚠️ Error al procesar menciones en add_invoice_comment: {ex}")
        
    flash('Comentario agregado exitosamente.', 'success')
    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

@web_invoices_bp.route('/invoices/<invoice_id>/comments/<comment_id>/edit', methods=['POST'])
def edit_invoice_comment(invoice_id, comment_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    comments = DatabaseService.get_invoice_comments(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    comment = next((c for c in comments if c['id'] == comment_id), None)
    if not comment:
        flash('Comentario no encontrado.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
    # Validar permisos
    is_owner = session['user'].get('role') == 'owner'
    is_author = session['user']['uid'] == comment.get('createdByUid')
    if not (is_owner or is_author):
        flash('No tienes permiso para editar este comentario.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
    content = request.form.get('content', '').strip()
    if not content:
        flash('El comentario no puede estar vacío.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
    comment['content'] = content
    comment['edited'] = True
    comment['editedAt'] = datetime.now(timezone.utc).isoformat()
    comment['visibleToClient'] = request.form.get('visible_to_client_edit') == 'on'
    
    file = request.files.get('attachment')
    if file and file.filename:
        try:
            file_data = file.read()
            mime_type = file.mimetype or "application/octet-stream"
            filename = f"comment_{invoice_id}_{str(uuid.uuid4())[:8]}_{file.filename}"
            destination_path = f"users/{owner_uid}/comments/{filename}"
            
            attachment_url = DatabaseService.upload_file_to_storage(
                file_data=file_data,
                destination_path=destination_path,
                mime_type=mime_type
            )
            comment['attachmentUrl'] = attachment_url
            comment['attachmentName'] = file.filename
        except Exception as e:
            flash(f"Advertencia: No se pudo cargar el archivo adjunto: {html.escape(str(e))}", 'warning')
            
    DatabaseService.save_invoice_comment(owner_uid, invoice_id, comment_id, comment, company_id=company_id, sandbox=sandbox)
    
    # Process mentions
    try:
        invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox) or {}
        invoice_number = invoice.get('invoiceNumber', invoice_id)
        entity_url = f"/invoices/{invoice_id}?sandbox={'true' if sandbox else 'false'}"
        process_comment_mentions(owner_uid, content, invoice_id, invoice_number, "invoice", entity_url, sandbox)
    except Exception as ex:
        print(f"⚠️ Error al procesar menciones en edit_invoice_comment: {ex}")
        
    flash('Comentario editado exitosamente.', 'success')
    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))


@web_invoices_bp.route('/invoices/<invoice_id>/comments/<comment_id>/delete', methods=['POST'])
def delete_invoice_comment(invoice_id, comment_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    comments = DatabaseService.get_invoice_comments(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    comment = next((c for c in comments if c['id'] == comment_id), None)
    if not comment:
        flash('Comentario no encontrado.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
    # Validar permisos
    is_owner = session['user'].get('role') == 'owner'
    is_author = session['user']['uid'] == comment.get('createdByUid')
    if not (is_owner or is_author):
        flash('No tienes permiso para eliminar este comentario.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
    DatabaseService.delete_invoice_comment(owner_uid, invoice_id, comment_id, company_id=company_id, sandbox=sandbox)
    flash('Comentario eliminado exitosamente.', 'success')
    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

@web_invoices_bp.route('/invoices/comments/ai-polish', methods=['POST'])
def ai_polish_comment():
    if 'user' not in session:
        return jsonify({"success": False, "message": "No autenticado"}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    data = request.get_json() or {}
    content = data.get("content", "").strip()
    if not content:
        return jsonify({"success": False, "message": "Contenido vacío"}), 400
        
    from app.services.ai_service import AIService
    res = AIService.polish_comment(owner_uid, content)
    if res.get("success"):
        return jsonify({"success": True, "text": res["text"]})
    else:
        return jsonify({"success": False, "message": res.get("message", "Error al procesar con IA")})



@web_invoices_bp.route('/invoices/<invoice_id>/update-project', methods=['POST'])
def update_invoice_project(invoice_id):
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    project_id = request.form.get('projectId', None)
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Documento no encontrado.', 'error')
        return redirect(url_for('web_invoices.list_invoices'))
    if project_id == '__none__':
        invoice['projectId'] = None
    elif project_id:
        invoice['projectId'] = project_id
    else:
        invoice['projectId'] = None
    DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)
    flash('Proyecto actualizado.', 'success')
    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))



@web_invoices_bp.route('/invoices/<invoice_id>/send-receipt', methods=['POST'])
def send_receipt_email(invoice_id):
    """Envía un Recibo de Ingreso por email al cliente."""
    from flask import current_app

    if 'user' not in session:
        return jsonify({"success": False, "message": "No autenticado."}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    data = request.get_json(silent=True) or {}
    recipient_email = (data.get("email") or "").strip()
    if not recipient_email:
        return jsonify({"success": False, "message": "Dirección de email no especificada."}), 400

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        return jsonify({"success": False, "message": "Factura no encontrada."}), 404

    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}

    # Payment data sent from the client
    payment_id      = data.get("paymentId", "")
    payment_date    = data.get("paymentDate", "")
    payment_method  = data.get("paymentMethod", "")
    payment_bank    = data.get("bank", "")
    payment_ref     = data.get("referenceNumber", "")
    payment_amount  = float(data.get("amount", 0.0))

    # Build receipt number (short suffix of payment id)
    receipt_no = (payment_id[-8:].upper() if payment_id else "N/A")

    if not current_app.config.get("SMTP_USER") or not current_app.config.get("SMTP_PASSWORD"):
        return jsonify({"success": False, "message": "El servidor de correo no está configurado. Configura SMTP_USER y SMTP_PASSWORD en el servidor."}), 503

    company_name    = company.get("tradeName") or company.get("companyName", get_product_name())
    company_rnc     = company.get("companyRNC", "")
    company_address = company.get("companyAddress", "")
    company_phone   = company.get("companyPhone", "")
    company_email   = company.get("companyEmail", current_app.config.get("SMTP_USER", ""))

    brand_color     = company.get("colorMarca", "#10b981")

    html_body = f"""
<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8">
  <style>
    body {{ font-family: 'Segoe UI', Arial, sans-serif; background: #f8fafc; color: #1e293b; margin: 0; padding: 0; }}
    .wrapper {{ max-width: 600px; margin: 30px auto; background: #ffffff; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 24px rgba(0,0,0,0.08); }}
    .header {{ background: {brand_color}; padding: 32px 36px; text-align: center; }}
    .header h1 {{ color: #ffffff; font-size: 1.6rem; margin: 0 0 4px; font-weight: 800; letter-spacing: -0.5px; }}
    .header p {{ color: rgba(255,255,255,0.75); font-size: 0.88rem; margin: 0; }}
    .receipt-badge {{ display: inline-block; background: rgba(255,255,255,0.15); border: 1px solid rgba(255,255,255,0.3); color: #fff; padding: 6px 16px; border-radius: 20px; font-size: 0.78rem; font-weight: 700; letter-spacing: 0.08em; text-transform: uppercase; margin-top: 14px; }}
    .body {{ padding: 32px 36px; }}
    .section-label {{ font-size: 0.7rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.1em; color: #94a3b8; margin-bottom: 6px; }}
    .info-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 24px; }}
    .info-item {{ background: #f8fafc; border-radius: 8px; padding: 14px 16px; }}
    .info-item .label {{ font-size: 0.72rem; color: #64748b; margin-bottom: 3px; }}
    .info-item .value {{ font-size: 0.92rem; font-weight: 500; color: #0f172a; }}
    .amount-box {{ background: linear-gradient(135deg, #f0fdf4 0%, #dcfce7 100%); border: 2px solid #16a34a; border-radius: 10px; padding: 20px 24px; text-align: center; margin: 24px 0; }}
    .amount-box .label {{ font-size: 0.78rem; color: #166534; font-weight: 500; text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 6px; }}
    .amount-box .amount {{ font-size: 2.1rem; font-weight: 800; color: #15803d; }}
    .footer-note {{ font-size: 0.78rem; color: #94a3b8; text-align: center; border-top: 1px solid #e2e8f0; padding-top: 20px; margin-top: 24px; line-height: 1.6; }}
  </style>
</head>
<body>
  <div class="wrapper">
    <div class="header">
      {f'<img src="{company.get("logoUrl")}" alt="Logo" style="max-height: 50px; margin-bottom: 15px;">' if company.get("logoUrl") else ''}
      <h1>{company_name}</h1>
      <p>RNC: {company_rnc} &nbsp;|&nbsp; {company_address}</p>
      <span class="receipt-badge">✓ Recibo de Ingreso</span>
    </div>
    <div class="body">
      <p style="font-size:0.92rem; color:#475569; margin-top:0;">Estimado cliente, se confirma el registro del siguiente abono:</p>

      <div class="info-grid">
        <div class="info-item">
          <div class="label">No. Recibo</div>
          <div class="value" style="font-family:monospace;">{receipt_no}</div>
        </div>
        <div class="info-item">
          <div class="label">Fecha de Pago</div>
          <div class="value">{payment_date}</div>
        </div>
        <div class="info-item">
          <div class="label">Factura de Referencia</div>
          <div class="value" style="font-family:monospace;">{invoice.get('invoiceNumber','')}</div>
        </div>
        <div class="info-item">
          <div class="label">Cliente</div>
          <div class="value">{invoice.get('clientName','')}</div>
        </div>
        <div class="info-item">
          <div class="label">Forma de Pago</div>
          <div class="value">{payment_method}</div>
        </div>
        <div class="info-item">
          <div class="label">{"Banco / Referencia" if payment_bank else "Referencia"}</div>
          <div class="value">{(payment_bank + " · " + payment_ref) if payment_bank else (payment_ref or "—")}</div>
        </div>
      </div>

      <div class="amount-box">
        <div class="label">Monto Recibido</div>
        <div class="amount">RD$ {payment_amount:,.2f}</div>
      </div>

      <div class="footer-note">
        Este recibo es un comprobante administrativo de pago emitido por {company_name}.<br>
        Para consultas: {company_phone} &nbsp;|&nbsp; {company_email}<br>
        Emitido el: {datetime.now(timezone.utc).strftime('%d/%m/%Y %H:%M')} UTC
      </div>
    </div>
  </div>
</body>
</html>
"""

    subject = f"Recibo de Pago - Factura {invoice.get('invoiceNumber', '')} | {company_name}"

    success = Mailer.send(
        app=current_app._get_current_object(),
        to_email=recipient_email,
        subject=subject,
        html_body=html_body,
        from_name=company_name,
        category='receipt'
    )

    if success:
        return jsonify({"success": True, "message": f"Recibo enviado exitosamente a {recipient_email}"})
    else:
        return jsonify({"success": False, "message": "Error al enviar el correo."}), 500

def send_invoice_email(owner_uid, invoice, recipient_email, sandbox=True, base_url=None, company_id=None):
    """Función auxiliar para enviar factura electrónica por correo usando SMTP y Weasyprint."""
    try:
        if not company_id:
            company_id = invoice.get('companyId') or invoice.get('company_id')
        if not company_id:
            try:
                from flask import has_request_context, session
                if has_request_context():
                    company_id = session.get('selected_company_id')
            except Exception:
                pass

        company = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
        if not company_id and company.get("id"):
            company_id = company.get("id")

        rnc_emisor = (company.get("companyRNC") or company.get("rnc") or "").replace("-", "").strip()

        from flask import current_app, has_app_context
        if not has_app_context():
            app_to_use = None
            try:
                from app.services.scheduler import _flask_app
                app_to_use = _flask_app
            except Exception:
                pass
            if not app_to_use:
                try:
                    from app import app as root_app
                    app_to_use = root_app
                except Exception:
                    pass
            if not app_to_use:
                try:
                    from app import create_app
                    app_to_use = create_app()
                except Exception:
                    pass
            if app_to_use:
                with app_to_use.app_context():
                    return send_invoice_email(
                        owner_uid=owner_uid,
                        invoice=invoice,
                        recipient_email=recipient_email,
                        sandbox=sandbox,
                        base_url=base_url,
                        company_id=company_id
                    )
            return False, "Contexto de aplicación Flask no disponible."

        app = current_app._get_current_object()
        use_graph = app.config.get("MAIL_USE_GRAPH_API", False)
        if use_graph:
            if not (app.config.get("MAIL_TENANT_ID") and app.config.get("MAIL_CLIENT_ID") and app.config.get("MAIL_CLIENT_SECRET")):
                return False, "Servidor de correo no configurado (Microsoft Graph API)."
        else:
            if not app.config.get("SMTP_USER") or not app.config.get("SMTP_PASSWORD"):
                return False, "Servidor de correo no configurado (SMTP)."

        if not base_url:
            try:
                from flask import has_request_context, request
                if has_request_context():
                    base_url = request.host_url
            except Exception:
                base_url = None

        # 2. Generar XML
        xml_content = invoice.get('xmlContent') or ''
        if not xml_content or not (xml_content.strip().startswith('<?xml') or xml_content.strip().startswith('<ECF') or xml_content.strip().startswith('<eCF')):
            try:
                from app.services.dgii_xml_builder import DgiiXmlBuilder
                from app.services.dgii_signer import DgiiSigner
                raw_xml = DgiiXmlBuilder.build_invoice_xml(company, invoice)
                signed_xml_bytes = DgiiSigner.sign_xml(raw_xml, company)
                xml_content = signed_xml_bytes.decode('utf-8')
            except Exception as e:
                xml_content = invoice.get('xmlContent') or invoice.get('xmlSignature') or ''
                
        if not xml_content:
            return False, "No se pudo generar el XML de la factura."

        # 3. Generar PDF
        import io
        import base64
        import qrcode
        import urllib.parse
        from datetime import datetime

        qr_url = invoice.get("qrCodeURL")
        fecha_firma_str = ""

        if invoice.get("encf") and invoice.get("xmlSignature"):
            xml_content = invoice.get("xmlContent") or ""
            if xml_content:
                try:
                    from app.services.dgii_signer import DgiiSigner
                    fhf_real = DgiiSigner.extract_fecha_hora_firma(xml_content)
                    if fhf_real:
                        fecha_firma_str = fhf_real
                except Exception:
                    pass
            if not fecha_firma_str:
                try:
                    fecha_emision_dt = datetime.strptime(invoice.get("date", "")[:10], "%Y-%m-%d")
                    fecha_firma_str = fecha_emision_dt.strftime("%d-%m-%Y") + " 12:00:00"
                except Exception:
                    pass
            codigo_seg = invoice.get("xmlSignature", "")[:6]
            try:
                qr_url = DgiiDirectService.build_qr_url(company, invoice, codigo_seg) or qr_url
            except Exception:
                pass

        if not qr_url:
            qr_url = "https://dgii.gov.do/validaecf"

        qr = qrcode.QRCode(version=1, box_size=10, border=0)
        qr.add_data(qr_url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        stream = io.BytesIO()
        img.save(stream, format="PNG")
        qr_base64 = base64.b64encode(stream.getvalue()).decode('utf-8')

        branches = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=sandbox)
        branch = next((b for b in branches if b['id'] == invoice.get("branchId")), None)
        if not branch and branches:
            branch = branches[0]

        invoice_enriched = _enrich_invoice_totals(invoice.copy())
        rendered_html = render_template('invoices/pdf.html', invoice=invoice_enriched, company=company, branch=branch, auto_print=False, qr_base64=qr_base64, fecha_firma_str=fecha_firma_str, sandbox=sandbox)
        
        pdf_bytes = None
        if WEASYPRINT_AVAILABLE:
            pdf_bytes = WeasyprintHTML(string=rendered_html, base_url=base_url).write_pdf(**pdf_write_options())
            
        # 4. Construir y enviar correo
        encf = invoice.get('encf', 'N/A')
        company_name = company.get("tradeName") or company.get("companyName", "EMISOR")
        brand_color  = company.get("colorMarca", "#1a365d")
        ecf_type = invoice.get('ecfType', _by_code("E32").label_with_code)
        date_str = invoice.get('date', '')[:10]
        total_str = f"$ {invoice.get('total', 0.0):.2f} {invoice.get('currency', 'DOP')}"
        client_name = invoice.get('clientName') or invoice.get('razonSocial', 'Consumidor Final')

        logo_url = company.get('logoUrl', '')

        html_body = f"""
        <html>
        <head>
            <style>
                body {{ font-family: 'Helvetica Neue', Helvetica, Arial, sans-serif; background-color: #f4f7f6; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 30px auto; background-color: #ffffff; border-radius: 8px; overflow: hidden; box-shadow: 0 4px 15px rgba(0,0,0,0.05); }}
                .header {{ background-color: {brand_color}; color: #ffffff; padding: 30px 40px; text-align: center; }}
                .header h1 {{ margin: 0; font-size: 24px; font-weight: 500; letter-spacing: 1px; }}
                .content {{ padding: 40px; color: #333333; line-height: 1.6; }}
                .greeting {{ font-size: 18px; margin-bottom: 20px; color: #2d3748; }}
                .message {{ margin-bottom: 30px; font-size: 15px; color: #4a5568; }}
                .summary-box {{ background-color: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 20px; margin-bottom: 30px; }}
                .summary-title {{ font-size: 16px; font-weight: 500; color: #2d3748; margin-bottom: 15px; text-transform: uppercase; letter-spacing: 0.5px; border-bottom: 2px solid #e2e8f0; padding-bottom: 10px; }}
                .summary-table {{ width: 100%; border-collapse: collapse; }}
                .summary-table td {{ padding: 10px 0; border-bottom: 1px solid #edf2f7; font-size: 14px; }}
                .summary-table td:first-child {{ color: #718096; font-weight: 500; width: 45%; }}
                .summary-table td:last-child {{ color: #2d3748; font-weight: 500; text-align: right; }}
                .summary-table tr:last-child td {{ border-bottom: none; }}
                .footer {{ background-color: #edf2f7; padding: 20px; text-align: center; font-size: 13px; color: #718096; border-top: 1px solid #e2e8f0; }}
                .verify-link {{ color: #3182ce; text-decoration: none; font-weight: 500; }}
                .verify-link:hover {{ text-decoration: underline; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    {f'<img src="{logo_url}" alt="Logo" style="max-height: 60px; margin-bottom: 15px;">' if logo_url else ''}
                    <h1>{company_name}</h1>
                </div>
                <div class="content">
                    <div class="greeting">Estimado cliente: {client_name},</div>
                    <div class="message">
                        <strong>{company_name}</strong> ha generado un comprobante electrónico utilizando el nuevo sistema de Factura Electrónica de República Dominicana.<br><br>
                        Adjunto podrá descargar un archivo XML el cual está firmado electrónicamente y aceptado en la DGII. Adicionalmente su representación impresa en formato PDF.<br><br>
                        En <a href="{qr_url}" class="verify-link">este enlace</a> podrá verificar la aceptación en la DGII del comprobante electrónico adjunto.
                    </div>

                    <div class="summary-box">
                        <div class="summary-title">Resumen del comprobante electrónico</div>
                        <table class="summary-table">
                            <tr>
                                <td>Tipo de documento</td>
                                <td>{ecf_type}</td>
                            </tr>
                            <tr>
                                <td>Número eCF</td>
                                <td>{encf}</td>
                            </tr>
                            <tr>
                                <td>Fecha de emisión</td>
                                <td>{date_str}</td>
                            </tr>
                            <tr>
                                <td>Estado en DGII</td>
                                <td>Aceptado</td>
                            </tr>
                            <tr>
                                <td>Total Importe</td>
                                <td>{total_str}</td>
                            </tr>
                        </table>
                    </div>
                </div>
                <div class="footer">
                    Este es un mensaje generado automáticamente, por favor no responda a este correo.
                </div>
            </div>
        </body>
        </html>
        """

        subject = f"{ecf_type} No. [{encf}] - [{company_name}]"

        attachments = []
        attachments.append({
            'filename': f"{rnc_emisor}{encf}.xml",
            'data': xml_content.encode('utf-8'),
            'mimetype': 'application/xml'
        })
        if not pdf_bytes and invoice.get('firebasePDFURL'):
            try:
                import requests
                r_pdf = requests.get(invoice['firebasePDFURL'], timeout=10)
                if r_pdf.status_code == 200 and r_pdf.content:
                    pdf_bytes = r_pdf.content
            except Exception:
                pass
        if pdf_bytes:
            attachments.append({
                'filename': f"{encf}.pdf",
                'data': pdf_bytes,
                'mimetype': 'application/pdf'
            })

        success = Mailer.send(
            app=app._get_current_object() if hasattr(app, '_get_current_object') else app,
            to_email=recipient_email,
            subject=subject,
            html_body=html_body,
            from_name=company_name,
            category='invoice',
            attachments=attachments
        )

        if not success:
            return False, "Error al enviar el correo."

        return True, f"Factura enviada exitosamente por correo a {recipient_email}."
    except Exception as e:
        import logging
        logging.exception("Error enviando factura por email")
        print(f"⚠️ Error enviando factura por email: {e}")
        return False, str(e)


def auto_notify_invoice_if_accepted(owner_uid, invoice, company_id=None, sandbox=True, base_url=None):
    """
    Envía automáticamente la factura electrónica (PDF y XML) por correo al cliente
    únicamente si:
    1. El comprobante fue aceptado por la DGII (dgiiStatus in ACCEPTED, ACEPTADO, ACCEPTED_PREVIOUSLY)
       y no se encuentra en estado pendiente, contingencia ni rechazado.
    2. El cliente tiene un correo electrónico registrado en el sistema.
    3. No ha sido enviada previamente de forma automática (evita duplicidad).
    """
    try:
        if not invoice:
            return False, "Factura no especificada."

        # 1. Validar que cuente con eNCF asignado
        encf = invoice.get("encf")
        if not encf:
            return False, "Comprobante sin eNCF asignado."

        # 2. Validar que el estado sea estrictamente ACEPTADO por la DGII
        dgii_status = str(invoice.get("dgiiStatus") or "").strip().upper()
        status_field = str(invoice.get("status") or "").strip()
        emision_mode = str(invoice.get("emisionMode") or "").strip().upper()

        # Descartar estados no aprobados
        if status_field in ("Pendiente DGII", "Rechazado DGII", "Rechazada", "Borrador", "Anulada"):
            return False, f"Documento en estado '{status_field}', no aceptado por DGII."

        if emision_mode == "FALLBACK":
            return False, "Comprobante emitido en contingencia (FALLBACK), aún no aceptado por DGII."

        if dgii_status not in ("ACCEPTED", "ACEPTADO", "ACCEPTED_PREVIOUSLY"):
            if not (invoice.get("isSyncedWithDGII") and dgii_status not in ("PENDING", "REJECTED", "CONTINGENCY")):
                return False, f"Estado DGII '{dgii_status or 'desconocido'}' no es aceptado."

        # 3. Evitar envíos duplicados (idempotencia)
        if invoice.get("emailNotified") or invoice.get("autoEmailNotified"):
            return False, "El comprobante ya fue notificado previamente por correo."

        # 4. Resolver company_id y owner_uid si faltan
        if not company_id:
            company_id = invoice.get("companyId") or invoice.get("company_id")
        if not owner_uid:
            owner_uid = invoice.get("ownerUID")

        # 5. Obtener email del cliente registrado
        recipient_email = _get_client_email(owner_uid, invoice, sandbox=sandbox, company_id=company_id)
        if not recipient_email or "@" not in recipient_email:
            return False, "Cliente no posee correo electrónico registrado en el sistema."

        # 6. Enviar correo usando el servicio centralizado
        success, message = send_invoice_email(
            owner_uid=owner_uid,
            invoice=invoice,
            recipient_email=recipient_email,
            sandbox=sandbox,
            base_url=base_url,
            company_id=company_id
        )

        if success:
            invoice["emailNotified"] = True
            invoice["autoEmailNotified"] = True
            invoice["emailNotifiedAt"] = datetime.now(timezone.utc).isoformat()
            invoice["emailNotifiedTo"] = recipient_email

            inv_id = invoice.get("id")
            if inv_id and owner_uid:
                try:
                    DatabaseService.save_invoice(owner_uid, inv_id, invoice, company_id=company_id, sandbox=sandbox)
                except Exception as save_err:
                    import logging
                    logging.getLogger(__name__).warning("No se pudo marcar emailNotified en Firestore: %s", save_err)

            import logging
            logging.getLogger(__name__).info(
                "📧 Factura %s enviada automáticamente a %s", encf, recipient_email
            )
            return True, f"Factura {encf} enviada automáticamente a {recipient_email}."
        else:
            import logging
            logging.getLogger(__name__).warning(
                "⚠️ Notificación automática de %s a %s falló: %s", encf, recipient_email, message
            )
            return False, message
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception("Error en auto_notify_invoice_if_accepted: %s", exc)
        return False, str(exc)


@web_invoices_bp.route('/invoices/<invoice_id>/notify-email', methods=['POST'])
def notify_invoice_email(invoice_id):
    """Notifica la factura electrónica por email usando SMTP."""
    if 'user' not in session:
        return jsonify({"success": False, "message": "No autenticado."}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        return jsonify({"success": False, "message": "Factura no encontrada."}), 404

    data = request.get_json(silent=True) or {}
    recipient_email = (data.get("email") or "").strip()
    if not recipient_email:
        recipient_email = _get_client_email(owner_uid, invoice, sandbox=sandbox, company_id=company_id)
    if not recipient_email:
        return jsonify({"success": False, "message": "Dirección de correo no especificada."}), 400

    success, message = send_invoice_email(owner_uid, invoice, recipient_email, sandbox=sandbox, base_url=request.host_url, company_id=company_id)
    if success:
        return jsonify({"success": True, "message": message})
    else:
        return jsonify({"success": False, "message": f"Error al enviar el correo: {message}"}), 500

@web_invoices_bp.route('/invoices/<invoice_id>/pay', methods=['POST'])
def pay_invoice_route(invoice_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))

    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Registrar Pago", required_permission="canInvoice"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Factura no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_invoices'))

    if invoice.get('dgiiStatus') in ['REJECTED', 'RECHAZADO']:
        flash('No se puede registrar pagos a una factura cuyo comprobante fiscal fue rechazado por la DGII.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    if invoice.get('status') == 'Anulada':
        flash('No se puede registrar pagos a una factura anulada.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
    before_invoice = invoice.copy()
    remaining_balance = float(invoice.get('remainingBalance', invoice.get('netPayable', 0.0) if invoice.get('status') == 'Cobrada' else 0.0))

    mora_action = request.form.get('moraAction', 'perdonar')
    try:
        mora_amount = float(request.form.get('moraAmount', 0.0))
    except ValueError:
        mora_amount = 0.0

    use_split = request.form.get('splitPayment') == '1'
    payments = []

    if use_split:
        idx = 0
        while True:
            p_key = f"payments[{idx}]"
            p_amount_str = request.form.get(f"{p_key}[amount]", "")
            if not p_amount_str:
                break
            try:
                p_amount = float(p_amount_str)
            except ValueError:
                p_amount = 0.0
            if p_amount <= 0:
                idx += 1
                continue
            p_method = request.form.get(f"{p_key}[paymentMethod]", "Cheque / Transferencia")
            p_bank = request.form.get(f"{p_key}[bank]", "Banco Popular Dominicano") if p_method != 'Efectivo' else 'Caja Efectivo'
            p_ref = request.form.get(f"{p_key}[referenceNumber]", "Abono Registrado") if p_method != 'Efectivo' else 'Pago en Efectivo'
            p_bank_id = request.form.get(f"{p_key}[bankAccountId]", "")
            payments.append({
                "amount": p_amount,
                "paymentMethod": p_method,
                "bank": p_bank,
                "referenceNumber": p_ref,
                "bankAccountId": p_bank_id,
                "paymentDate": datetime.now(timezone.utc).isoformat(),
                "registeredBy": session['user']['email'],
            })
            idx += 1
    else:
        try:
            amount = float(request.form.get('amount', remaining_balance))
        except ValueError:
            amount = 0.0
        if amount <= 0.0:
            flash('El monto a abonar debe ser mayor a cero.', 'error')
            return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        payment_method = request.form.get('paymentMethod', 'Cheque / Transferencia')
        if payment_method == 'Efectivo':
            bank = 'Caja Efectivo'
            reference_number = 'Pago en Efectivo'
        else:
            bank = request.form.get('bank', 'Banco Popular Dominicano')
            reference_number = request.form.get('referenceNumber', 'Abono Registrado')
        bank_account_id = request.form.get('bankAccountId', '')
        payments.append({
            "amount": amount,
            "paymentMethod": payment_method,
            "bank": bank,
            "referenceNumber": reference_number,
            "bankAccountId": bank_account_id,
            "paymentDate": datetime.now(timezone.utc).isoformat(),
            "registeredBy": session['user']['email'],
        })

    if not payments:
        flash('No se especificaron métodos de pago.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    total_payment = sum(p["amount"] for p in payments)
    if total_payment <= 0.0:
        flash('El monto total a abonar debe ser mayor a cero.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    if mora_action == 'cobrar' and mora_amount > 0:
        capital_amount = total_payment - mora_amount
        if capital_amount > remaining_balance + 0.01:
            flash(f'El monto de capital (RD$ {capital_amount:,.2f}) no puede superar el balance pendiente (RD$ {remaining_balance:,.2f}).', 'error')
            return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        effective_total = capital_amount
    else:
        if total_payment > remaining_balance + 0.01:
            flash(f'El monto total del abono (RD$ {total_payment:,.2f}) no puede superar el balance pendiente (RD$ {remaining_balance:,.2f}).', 'error')
            return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        effective_total = total_payment

    all_success = True
    for p in payments:
        payment_dict = {
            "paymentMethod": p["paymentMethod"],
            "bank": p["bank"],
            "referenceNumber": p["referenceNumber"],
            "paymentDate": p["paymentDate"],
            "registeredBy": p["registeredBy"],
            "bankAccountId": p.get("bankAccountId", ""),
            "amount": p["amount"],
        }
        if mora_action == 'cobrar' and mora_amount > 0:
            payment_dict["moraAction"] = "cobrado_separado"
        elif mora_amount > 0:
            payment_dict["moraAction"] = "perdonado"
            payment_dict["moraForgiven"] = mora_amount
            payment_dict["moraForgivenNote"] = request.form.get('moraNote', '').strip() or 'Mora perdonada'
        try:
            DatabaseService.register_invoice_payment(owner_uid, invoice_id, payment_dict, company_id=company_id, sandbox=sandbox)
        except Exception as e:
            all_success = False
            flash(f'Error al registrar cobro ({p["paymentMethod"]}): {str(e)}', 'error')

    if not all_success:
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    new_balance = max(0.0, remaining_balance - effective_total)
    methods_str = ', '.join(f"{p['paymentMethod']} RD$ {p['amount']:,.2f}" for p in payments)
    if new_balance <= 0.01:
        flash(f'¡Factura liquidada al 100%! Pagos: {methods_str}', 'success')
    else:
        flash(f'Abonos registrados: {methods_str}. Pendiente: RD$ {new_balance:,.2f}.', 'success')

    if mora_action == 'cobrar' and mora_amount > 0:
        flash(f'⚠️ Mora de RD$ {mora_amount:,.2f} cobrada. Debe emitir e-CF adicional por recargo.', 'warning')
    elif mora_amount > 0:
        flash(f'🤝 Mora de RD$ {mora_amount:,.2f} perdonada.', 'info')

    try:
        updated_invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
        from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_FACTURAS
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action="PAYMENT",
            module=MODULE_FACTURAS,
            entity_id=invoice_id,
            entity_label=f"Cobro registrado: {methods_str}",
            user_session=session.get('user', {}),
            before=before_invoice,
            after=updated_invoice,
            sandbox=sandbox
        )
    except Exception:
        pass

    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

@web_invoices_bp.route('/invoices/<invoice_id>/forgive-mora', methods=['POST'])
def forgive_mora_route(invoice_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Perdonar Mora", required_permission="canInvoice"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Factura no encontrada.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    agreement = invoice.get("paymentAgreement") or {"enabled": False, "lateFeePercentage": 5.0}
    late_fee_percentage = float(agreement.get("lateFeePercentage", 5.0))
    hoy = datetime.now(timezone.utc)
    total_mora = 0.0
    updated_installments = []

    for inst in invoice.get("installments", []):
        inst_rem = float(inst.get("remainingBalance", 0.0))
        inst_due_str = inst.get("dueDate", "")

        if inst.get("status") == "Pendiente" and inst_due_str and not inst.get("moraForgiven"):
            try:
                due_date_dt = datetime.strptime(inst_due_str[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                if hoy > due_date_dt:
                    dias_retraso = (hoy - due_date_dt).days
                    tasa_diaria = (late_fee_percentage / 100.0) / 30.0
                    mora_cuota = round(inst_rem * tasa_diaria * dias_retraso, 2)
                    total_mora += mora_cuota
            except Exception:
                pass

        if inst.get("status") == "Pendiente":
            inst["moraForgiven"] = True
            inst["moraForgivenAt"] = datetime.now(timezone.utc).isoformat()

        updated_installments.append(inst)

    if total_mora <= 0:
        flash('No hay mora acumulada para perdonar.', 'info')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    inv_ref = _invoice_doc_ref(owner_uid, invoice_id, sandbox=sandbox, company_id=company_id)

    payment_id = str(uuid.uuid4())
    payment_dict = {
        "id": payment_id,
        "ownerUID": owner_uid,
        "amount": 0.0,
        "paymentMethod": "Perdón de Mora",
        "bank": "",
        "referenceNumber": "Mora perdonada",
        "paymentDate": datetime.now(timezone.utc).isoformat(),
        "registeredBy": session['user']['email'],
        "moraAction": "perdonado",
        "moraForgiven": round(total_mora, 2),
        "moraForgivenNote": request.form.get('moraNote', '').strip() or 'Mora perdonada por acuerdo comercial (sin cobro)'
    }

    inv_ref.update({"installments": updated_installments})
    inv_ref.collection("payments").document(payment_id).set(payment_dict)

    try:
        updated_invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
        from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_FACTURAS
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action="PAYMENT",
            module=MODULE_FACTURAS,
            entity_id=invoice_id,
            entity_label=f"Mora perdonada: RD$ {total_mora:,.2f} (sin cobro)",
            user_session=session.get('user', {}),
            before=invoice,
            after=updated_invoice,
            sandbox=sandbox
        )
    except Exception as ae:
        print(f"Error al registrar auditoría de perdón de mora: {ae}")

    flash(f'🤝 Mora de RD$ {total_mora:,.2f} perdonada exitosamente.', 'success')
    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

@web_invoices_bp.route('/invoices/<invoice_id>/pay/advanced', methods=['GET', 'POST'])
def pay_advanced_route(invoice_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Registrar Pago", required_permission="canInvoice"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Factura no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_invoices'))

    if invoice.get('dgiiStatus') in ['REJECTED', 'RECHAZADO']:
        flash('No se puede registrar pagos a una factura cuyo comprobante fiscal fue rechazado por la DGII.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    if invoice.get('status') == 'Anulada':
        flash('No se puede registrar pagos a una factura anulada.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    bank_accounts = DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox)
    cost_centers = DatabaseService.get_cost_centers(owner_uid, company_id=company_id, sandbox=sandbox)
    payments = DatabaseService.get_invoice_payments(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox) or []
    
    receipt_no = len(payments) + 1
    
    if request.method == 'POST':
        bank_account_id = request.form.get('bankAccountId', '')
        payment_date = request.form.get('paymentDate') or datetime.now(timezone.utc).isoformat()
        payment_method = request.form.get('paymentMethod', 'Transferencia')
        cost_center_id = request.form.get('costCenterId', '')
        income_type = request.form.get('incomeType', 'Pago a factura de cliente')
        notes = request.form.get('notes', '')
        
        try:
            monto_recibido = float(request.form.get('monto_recibido', invoice.get('remainingBalance', 0.0)))
            retenciones = float(request.form.get('retenciones', 0.0))
        except ValueError:
            monto_recibido = 0.0
            retenciones = 0.0
            
        remaining_balance = float(invoice.get('remainingBalance', invoice.get('netPayable', 0.0)))
        
        if monto_recibido <= 0:
            flash('El monto recibido debe ser mayor a cero.', 'error')
            return redirect(url_for('web_invoices.pay_advanced_route', invoice_id=invoice_id))
            
        account = next((acc for acc in bank_accounts if acc['id'] == bank_account_id), None)
        bank_name = account['name'] if account else 'Banco General'
        
        payment_dict = {
            "paymentMethod": payment_method,
            "bank": bank_name,
            "referenceNumber": f"Recibo de Caja No. {receipt_no}",
            "paymentDate": payment_date,
            "registeredBy": session['user']['email'],
            "bankAccountId": bank_account_id,
            "amount": monto_recibido,
            "moraAction": "perdonado",
            "moraForgiven": 0.0,
            "costCenterId": cost_center_id,
            "incomeType": income_type,
            "retenciones": retenciones,
            "notes": notes
        }
        
        before_invoice = invoice.copy()
        
        try:
            DatabaseService.register_invoice_payment(owner_uid, invoice_id, payment_dict, company_id=company_id, sandbox=sandbox)
            
            try:
                updated_invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
                from app.services.audit_service import AuditService, MODULE_FACTURAS
                AuditService.log_from_request(
                    owner_uid=owner_uid,
                    action="PAYMENT",
                    module=MODULE_FACTURAS,
                    entity_id=invoice_id,
                    entity_label=f"Cobro avanzado registrado: RD$ {monto_recibido:,.2f} - Recibo No. {receipt_no}",
                    user_session=session.get('user', {}),
                    before=before_invoice,
                    after=updated_invoice,
                    sandbox=sandbox
                )
            except Exception as ae:
                print(f"⚠️ Error al registrar auditoría de cobro avanzado: {ae}")
                
            flash(f"✅ ¡Pago de RD$ {monto_recibido:,.2f} recibido con éxito! Recibo de caja No. {receipt_no} guardado.", "success")
        except Exception as e:
            flash(f"❌ Error al registrar el pago: {str(e)}", "error")
            
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
    default_date = datetime.now(timezone(timedelta(hours=-4))).strftime("%Y-%m-%d")
    
    return render_template(
        'invoices/pay_advanced.html',
        active_page='invoices',
        invoice=invoice,
        company=company,
        bank_accounts=bank_accounts,
        cost_centers=cost_centers,
        receipt_no=receipt_no,
        default_date=default_date
    )


@web_invoices_bp.route('/invoices/<invoice_id>/approve_payment_proof', methods=['POST'])
def approve_payment_proof(invoice_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Aprobar Pago", required_permission="canInvoice"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Factura no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_invoices'))

    if invoice.get('dgiiStatus') in ['REJECTED', 'RECHAZADO']:
        flash('No se puede aprobar pagos a una factura cuyo comprobante fiscal fue rechazado por la DGII.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    if invoice.get('status') == 'Anulada':
        flash('No se puede aprobar pagos a una factura anulada.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
    before_invoice = invoice.copy()
    try:
        amount = float(request.form.get('amount', 0.0))
    except ValueError:
        amount = 0.0
        
    if amount <= 0.0:
        flash('El monto del cobro debe ser mayor a cero.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
    payment_method = request.form.get('paymentMethod', 'Transferencia Bancaria')
    bank = request.form.get('bank', 'Banco Popular Dominicano')
    reference_number = request.form.get('referenceNumber', 'Abono Registrado')
    payment_date = request.form.get('paymentDate') or datetime.now(timezone.utc).isoformat()
    bank_account_id = request.form.get('bankAccountId', '')
    if not bank_account_id:
        flash('Debe seleccionar la cuenta bancaria donde se recibió el cobro.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
    
    payment_dict = {
        "amount": amount,
        "paymentMethod": payment_method,
        "bank": bank,
        "referenceNumber": reference_number,
        "paymentDate": payment_date,
        "registeredBy": session['user']['email'],
        "bankAccountId": bank_account_id
    }

    try:
        # Registrar el pago oficial y recalcular balances
        DatabaseService.register_invoice_payment(owner_uid, invoice_id, payment_dict, company_id=company_id, sandbox=sandbox)
        
        # Eliminar el comprobante pendiente
        from firebase_admin import firestore
        _invoice_doc_ref(owner_uid, invoice_id, sandbox=sandbox, company_id=company_id).update({
            "pendingPaymentProof": firestore.DELETE_FIELD
        })
        
        # Registrar evento de auditoría
        try:
            updated_invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
            from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_FACTURAS
            AuditService.log_from_request(
                owner_uid=owner_uid,
                action="APPROVE_PAYMENT",
                module=MODULE_FACTURAS,
                entity_id=invoice_id,
                entity_label=f"Comprobante de pago aprobado: RD$ {amount:,.2f} ({payment_method} - {bank})",
                user_session=session.get('user', {}),
                before=before_invoice,
                after=updated_invoice,
                sandbox=sandbox
            )
        except Exception as ae:
            print(f"⚠️ Error al registrar auditoría de aprobación de pago: {ae}")
        
        # Notificar al cliente por email e in-app
        try:
            client_id = invoice.get('clientId')
            client_email = invoice.get('clientEmail', '')
            client_name = invoice.get('clientName', 'Cliente')

            if client_email:
                from app.services.notifications import NotificationService
                NotificationService.send_client_payment_notification(
                    owner_uid=owner_uid,
                    company_id=company_id,
                    action='aprobado',
                    invoice=invoice,
                    client_email=client_email,
                    client_name=client_name,
                    sandbox=sandbox
                )

            # Notificación in-app (guardada bajo el owner para que aparezca en el sistema)
            if client_id:
                import uuid as _uuid2
                from app.services.db_service import DatabaseService as _DS
                _DS.create_user_notification(owner_uid, {
                    "id": str(_uuid2.uuid4()),
                    "type": "pago_aprobado",
                    "icon": "✅",
                    "title": f"Pago aprobado — {invoice.get('invoiceNumber', invoice_id)}",
                    "body": f"El pago de {client_name} fue aprobado y registrado exitosamente.",
                    "clientName": client_name,
                    "documentNumber": invoice.get('invoiceNumber', invoice_id),
                    "documentUrl": f"/invoices/{invoice_id}",
                    "createdAt": datetime.now(timezone.utc).isoformat(),
                    "read": False,
                    "sandbox": bool(sandbox)
                })
        except Exception as _ne:
            print(f"⚠️ Error al notificar al cliente sobre aprobación de pago: {_ne}")

        flash('El comprobante de pago ha sido aprobado y el pago ha sido registrado exitosamente.', 'success')

    except Exception as e:
        flash(f'Error al aprobar el pago: {str(e)}', 'error')
        
    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

@web_invoices_bp.route('/invoices/<invoice_id>/reject_payment_proof', methods=['POST'])
def reject_payment_proof(invoice_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Rechazar Pago", required_permission="canInvoice"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Factura no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_invoices'))
        
    before_invoice = invoice.copy()
    rejection_reason = request.form.get('rejectionReason', '').strip()
    
    try:
        from firebase_admin import firestore
        
        # Devolver el estado a "Emitida" (o su estado previo) y eliminar pendingPaymentProof
        total_paid = float(invoice.get('totalPaid', 0.0))
        new_status = "Parcialmente Cobrada" if total_paid > 0.01 else "Emitida"
        
        _invoice_doc_ref(owner_uid, invoice_id, sandbox=sandbox, company_id=company_id).update({
            "status": new_status,
            "pendingPaymentProof": firestore.DELETE_FIELD
        })
        
        # Registrar evento de auditoría
        try:
            updated_invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
            from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_FACTURAS
            AuditService.log_from_request(
                owner_uid=owner_uid,
                action="REJECT_PAYMENT",
                module=MODULE_FACTURAS,
                entity_id=invoice_id,
                entity_label=f"Comprobante de pago rechazado. Motivo: {rejection_reason or 'Sin especificar'}",
                user_session=session.get('user', {}),
                before=before_invoice,
                after=updated_invoice,
                sandbox=sandbox
            )
        except Exception as ae:
            print(f"⚠️ Error al registrar auditoría de rechazo de pago: {ae}")
        
        # Si se especificó un motivo de rechazo, registrarlo como comentario interno
        if rejection_reason:
            visible_to_client = False
            comment_id = str(uuid.uuid4())
            comment_dict = {
                "content": rejection_reason,
                "createdBy": session['user']['email'],
                "createdByName": session['user'].get('name', session['user']['email']),
                "createdByUid": session['user']['uid'],
                "createdAt": datetime.now(timezone.utc).isoformat(),
                "attachmentUrl": "",
                "attachmentName": "",
                "edited": False,
                "visibleToClient": False
            }
            DatabaseService.save_invoice_comment(owner_uid, invoice_id, comment_id, comment_dict, company_id=company_id, sandbox=sandbox)

        # Notificar al cliente por email e in-app
        try:
            client_email = invoice.get('clientEmail', '')
            client_name = invoice.get('clientName', 'Cliente')
            client_id = invoice.get('clientId')

            if client_email:
                from app.services.notifications import NotificationService
                NotificationService.send_client_payment_notification(
                    owner_uid=owner_uid,
                    company_id=company_id,
                    action='rechazado',
                    invoice=invoice,
                    client_email=client_email,
                    client_name=client_name,
                    sandbox=sandbox,
                    rejection_reason=rejection_reason
                )

            if client_id:
                import uuid as _uuid3
                from app.services.db_service import DatabaseService as _DS2
                _DS2.create_user_notification(owner_uid, {
                    "id": str(_uuid3.uuid4()),
                    "type": "pago_rechazado",
                    "icon": "❌",
                    "title": f"Pago rechazado — {invoice.get('invoiceNumber', invoice_id)}",
                    "body": f"Se rechazó el comprobante de {client_name}. Motivo: {rejection_reason}" if rejection_reason else f"Se rechazó el comprobante de {client_name}.",
                    "clientName": client_name,
                    "documentNumber": invoice.get('invoiceNumber', invoice_id),
                    "documentUrl": f"/invoices/{invoice_id}",
                    "createdAt": datetime.now(timezone.utc).isoformat(),
                    "read": False,
                    "sandbox": bool(sandbox)
                })
        except Exception as _ne2:
            print(f"⚠️ Error al notificar al cliente sobre rechazo de pago: {_ne2}")

        flash('El comprobante de pago ha sido rechazado y el estado de la factura ha sido restablecido.', 'warning')

    except Exception as e:
        flash(f'Error al rechazar el pago: {str(e)}', 'error')
        
    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

def _resolve_pending_dgii_inline(company, res, sandbox, invoice_id):
    """Consulta el estado final DGII de una emisión API que quedó PENDING.

    Normaliza `res` para que el flujo de emisión lo trate como terminal:
      - ACCEPTED  -> status/dgiiStatus = ACCEPTED (la factura se marca Emitida)
      - REJECTED  -> success=False con error/message (cae en el branch de rechazo)
      - TIMEOUT   -> sin cambios (sigue PENDING y el job en background lo retoma)
    """
    if not (res.get("success") and res.get("mode") == "API"
            and res.get("status") == "PENDING" and res.get("trackId")):
        return res
    try:
        poll_res = DgiiDirectService.poll_status_until_terminal(
            company,
            res["trackId"],
            sandbox=sandbox,
            max_attempts=Config.WEB_DGII_POLL_MAX_ATTEMPTS,
            max_seconds=Config.WEB_DGII_POLL_MAX_SECONDS,
        )
    except Exception as poll_err:
        import logging
        logging.getLogger(__name__).warning(
            "No se pudo resolver el estado DGII inline para %s: %s",
            invoice_id,
            poll_err,
        )
        return res

    status = str(poll_res.get("dgiiStatus") or "").upper()
    if status == "ACCEPTED":
        res["status"] = "ACCEPTED"
        res["dgiiStatus"] = "ACCEPTED"
    elif status == "REJECTED":
        mensajes = poll_res.get("mensajes") or []
        msgs = "; ".join(m.get("valor", "") for m in mensajes if isinstance(m, dict) and m.get("valor"))
        error_msg = msgs or "DGII rechazó el comprobante"
        res["success"] = False
        res["status"] = "REJECTED"
        res["dgiiStatus"] = "REJECTED"
        res["error"] = error_msg
        res["message"] = error_msg
    return res


@web_invoices_bp.route('/invoices/<invoice_id>/sign', methods=['POST'])
def sign_invoice_route(invoice_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Firmar Comprobante", required_permission="canInvoice"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Factura no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_invoices'))
        
    exceeded, limit_msg = check_document_limit_exceeded(owner_uid, company_id=company_id, sandbox=sandbox)
    if exceeded:
        flash(limit_msg, 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
    elif limit_msg:
        flash(limit_msg, 'warning')
        
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    log_id = None
    
    try:
        # Consumir el siguiente consecutivo del rango fiscal DGII si no se ha asignado
        emit_ecf = EcfEmissionService.should_emit_ecf(company)
        if emit_ecf and not invoice.get("encf"):
            ecf_short = get_ecf_type_short_code(invoice["ecfType"])
            user_email = session['user']['email']
            
            # Bloquear secuencia y generar consecutivo
            encf, log_id = DatabaseService.consume_next_sequence(owner_uid, ecf_short, user_email, company_id=company_id, sandbox=sandbox)
            invoice["encf"] = encf
        elif not emit_ecf:
            invoice["encf"] = ""
            
        # Emitir a través de DGII Direct (con Fallback de contingencia)
        res = EcfEmissionService.emit_electronic_comprobante(company, invoice, sandbox=sandbox)
        res = _resolve_pending_dgii_inline(company, res, sandbox, invoice_id)

        if res.get("success"):
            pending_dgii = res.get("status") == "PENDING" or res.get("mode") == "FALLBACK"
            rem_bal = float(invoice.get("remainingBalance", 0.0))
            tot_paid = float(invoice.get("totalPaid", 0.0))
            if rem_bal <= 0.01 and tot_paid > 0.0:
                invoice["status"] = "Cobrada"
            elif tot_paid > 0.0:
                invoice["status"] = "Parcialmente Cobrada"
            else:
                invoice["status"] = "Pendiente DGII" if pending_dgii else "Emitida"
            invoice["encf"] = res.get("encf", invoice.get("encf", ""))
            invoice["xmlSignature"] = res.get("xmlSignature", "")
            invoice["xmlContent"] = res.get("signedXml") or invoice.get("xmlContent", "")
            invoice["qrCodeURL"] = res.get("qrCodeURL", "")
            invoice["firebasePDFURL"] = res.get("pdfUrl", "")
            invoice["firebaseXMLURL"] = res.get("xmlUrl", "")
            # FALLBACK = emitido offline, aún pendiente de sincronizar con la DGII
            invoice["isSyncedWithDGII"] = (res.get("mode") in ("API", "RFCE_API") and res.get("status") != "PENDING")
            invoice["emisionMode"] = res.get("mode", "API")
            invoice["isEcf"] = res.get("isEcf", res.get("mode") != "NO_ECF")
            invoice["dgiiStatus"] = res.get("dgiiStatus") or ("PENDING" if pending_dgii else "ACCEPTED")
            invoice["inventoryStatus"] = "RESERVED" if pending_dgii else "COMMITTED"
            invoice["accountingStatus"] = "PENDING" if pending_dgii else "POSTED"
            invoice["trackId"] = res.get("trackId") or res.get("track_id") or res.get("TrackId") or invoice.get("trackId", "")
            invoice["codigoSeguridad"] = res.get("codigoSeguridad") or invoice.get("codigoSeguridad", "")
            invoice["contingencyEmittedAt"] = datetime.now(timezone.utc).isoformat() if res.get("mode") == "FALLBACK" else None
            invoice["date"] = datetime.now(timezone(timedelta(hours=-4))).strftime("%Y-%m-%d %H:%M:%S")
            DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)

            if pending_dgii and res.get("mode") == "API" and invoice.get("trackId"):
                try:
                    from app.services.contingency_sync_service import ContingencySyncService
                    ContingencySyncService.spawn_background_check(
                        owner_uid=owner_uid,
                        invoice_id=invoice_id,
                        company=company,
                        sandbox=sandbox,
                        company_id=company_id,
                    )
                except Exception as immediate_check_err:
                    import logging
                    logging.getLogger(__name__).warning(
                        "No se pudo iniciar consulta DGII en background %s: %s",
                        invoice_id,
                        immediate_check_err,
                    )

            _log_dgii_emission_to_audit(owner_uid, invoice, res, session['user']['email'],
                                         performed_by_name=session['user'].get('name', 'Sistema'),
                                         company_id=company_id, sandbox=sandbox)
            
            # Sincronizar en log de auditoría
            logs = DatabaseService.get_sequence_logs(owner_uid, company_id=company_id, sandbox=sandbox)
            log = next((l for l in logs if l["encf"] == res.get("encf")), None)
            if log:
                # Verificar cuadratura y regla de tolerancia
                cuadratura = DGIIService.check_tolerancia_cuadratura(invoice["items"], invoice["total"])
                estado_dgii = "ACCEPTED" if cuadratura["within_tolerance"] else "ACCEPTED_CONDITIONAL"
                
                sig_show = res.get("xmlSignature") or res.get("trackId") or "N/A"
                motivo = f"Aprobado por la DGII. Firma/TrackID: {sig_show[:12]}"
                if estado_dgii == "ACCEPTED_CONDITIONAL":
                    motivo = f"Aceptado Condicional por tolerancia: {', '.join(cuadratura['warnings'])}"
                
                # Guardar actualización
                DatabaseService.update_sequence_log(owner_uid, log["id"], {
                    "estado": estado_dgii,
                    "motivo": motivo,
                    "xmlEnviado": json.dumps(res.get("requestPayload"), indent=2) if res.get("requestPayload") else "",
                    "respuestaDGII": json.dumps(res.get("responseBody"), indent=2) if res.get("responseBody") else ""
                }, company_id=company_id, sandbox=sandbox)
                
            msg = f"¡Comprobante firmado digitalmente con éxito! e-NCF: {res.get('encf')} (Modo: {res.get('mode', 'API')})"
            if res.get("mode") == "NO_ECF":
                msg = f"✅ Factura emitida sin e-CF (sin conexión a DGII). Doc. Interno: {invoice.get('invoiceNumber', '')}"
            elif res.get("mode") == "FALLBACK":
                msg = f"⚠️ ¡Comprobante firmado en modalidad de contingencia (sin conexión a DGII)! e-NCF: {res.get('encf')}. Recuerde sincronizarlo con la DGII en un plazo máximo de 72 horas."
            flash(msg, "success")

            # Efectos posteriores y notificación solo después de aceptación explícita
            if not pending_dgii:
                from app.services.ecf_post_acceptance_service import EcfPostAcceptanceService
                if res.get("mode") == "NO_ECF":
                    EcfPostAcceptanceService.process_no_ecf_invoice(
                        owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox
                    )
                else:
                    post_result = EcfPostAcceptanceService.process_accepted_invoice(
                        owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox
                    )
                    if post_result.get("effects", {}).get("email"):
                        flash("📧 Factura enviada automáticamente al cliente por correo.", "info")
        else:
            error_msg = res.get('message', res.get('error', 'Error desconocido de DGII'))
            invoice["status"] = "Rechazado DGII"
            invoice["dgiiError"] = str(error_msg)[:200]
            invoice["enviadoADGII"] = True
            DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)
            if log_id:
                DatabaseService.update_sequence_log(owner_uid, log_id, {
                    "estado": "FAILED",
                    "motivo": f"DGII rechazó: {error_msg}",
                    "respuestaDGII": json.dumps(res.get("responseBody"), indent=2) if res.get("responseBody") else ""
                }, company_id=company_id, sandbox=sandbox)
            flash(f"Error al certificar comprobante: {error_msg}", "error")
            _log_dgii_emission_to_audit(owner_uid, invoice, res, session['user']['email'],
                                         performed_by_name=session['user'].get('name', 'Sistema'),
                                         company_id=company_id, sandbox=sandbox)
            
    except Exception as e:
        if log_id:
            DatabaseService.update_sequence_log(owner_uid, log_id, {
                "estado": "FAILED",
                "motivo": f"Excepción en emisión: {str(e)}"
            }, company_id=company_id, sandbox=sandbox)
        err_str = str(e)
        is_no_seq = any(kw in err_str.lower() for kw in ['secuencia', 'agotada', 'expirada', 'no hay una secuencia'])
        if is_no_seq:
            flash('No hay comprobantes fiscales disponibles. La factura se guardó como borrador. Puede emitirla más tarde desde el detalle cuando tenga una secuencia activa.', 'warning')
        else:
            flash(f"Fallo en la emisión de comprobante: {err_str}", "error")

    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))


@web_invoices_bp.route('/invoices/<invoice_id>/reemit', methods=['POST'])
def reemit_invoice_route(invoice_id):
    """Reemite un documento en estado 'Rechazado DGII' a la DGII."""
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Reemitir Comprobante", required_permission="canInvoice"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Documento no encontrado.', 'error')
        return redirect(url_for('web_invoices.list_invoices'))

    if invoice.get('status') != 'Rechazado DGII':
        flash('Este documento no está en estado Rechazado DGII.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)

    try:
        res = EcfEmissionService.emit_electronic_comprobante(company, invoice, sandbox=sandbox)
        res = _resolve_pending_dgii_inline(company, res, sandbox, invoice_id)

        if res.get("success"):
            pending_dgii = res.get("status") == "PENDING" or res.get("mode") == "FALLBACK"
            invoice["status"] = "Pendiente DGII" if pending_dgii else "Emitida"
            invoice["xmlSignature"] = res.get("xmlSignature", "")
            invoice["qrCodeURL"] = res.get("qrCodeURL", "")
            invoice["isSyncedWithDGII"] = (res.get("mode") in ("API", "RFCE_API") and res.get("status") != "PENDING")
            invoice["emisionMode"] = res.get("mode", "API")
            invoice["dgiiStatus"] = res.get("dgiiStatus") or ("PENDING" if pending_dgii else "ACCEPTED")
            invoice["trackId"] = res.get("trackId") or res.get("track_id") or res.get("TrackId") or invoice.get("trackId", "")
            invoice["codigoSeguridad"] = res.get("codigoSeguridad") or invoice.get("codigoSeguridad", "")
            invoice["contingencyEmittedAt"] = datetime.now(timezone.utc).isoformat() if res.get("mode") == "FALLBACK" else None
            invoice.pop("dgiiError", None)
            invoice.pop("enviadoADGII", None)

            DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)

            if pending_dgii and res.get("mode") == "API" and invoice.get("trackId"):
                try:
                    from app.services.contingency_sync_service import ContingencySyncService
                    ContingencySyncService.spawn_background_check(
                        owner_uid=owner_uid,
                        invoice_id=invoice_id,
                        company=company,
                        sandbox=sandbox,
                        company_id=company_id,
                    )
                except Exception as immediate_check_err:
                    import logging
                    logging.getLogger(__name__).warning(
                        "No se pudo iniciar consulta DGII en background %s: %s",
                        invoice_id,
                        immediate_check_err,
                    )

            _log_dgii_emission_to_audit(owner_uid, invoice, res, session['user']['email'],
                                         performed_by_name=session['user'].get('name', 'Sistema'),
                                         company_id=company_id, sandbox=sandbox)

            msg = f"¡Comprobante reemitido con éxito! e-NCF: {res.get('encf')} (Modo: {res.get('mode', 'API')})"
            if res.get("mode") == "FALLBACK":
                msg = f"⚠️ Comprobante reemitido en contingencia. Sincronizar con DGII en 72h."
            flash(msg, "success")

            # Notificación automática por correo si fue aceptado por DGII
            if not pending_dgii:
                auto_ok, auto_msg = auto_notify_invoice_if_accepted(
                    owner_uid, invoice, company_id=company_id, sandbox=sandbox
                )
                if auto_ok:
                    flash("📧 Factura enviada automáticamente al cliente por correo.", "info")
        else:
            error_msg = res.get('message', res.get('error', 'Error desconocido de DGII'))
            invoice["dgiiError"] = str(error_msg)[:200]
            DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)
            _log_dgii_emission_to_audit(owner_uid, invoice, res, session['user']['email'],
                                         performed_by_name=session['user'].get('name', 'Sistema'),
                                         company_id=company_id, sandbox=sandbox)
            flash(f"❌ DGII rechazó nuevamente: {error_msg}", "error")

    except Exception as e:
        flash(f"Fallo en la reemisión: {str(e)}", "error")

    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))


@web_invoices_bp.route('/invoices/<invoice_id>/convert', methods=['POST'])
@web_invoices_bp.route('/quotations/<invoice_id>/convert', methods=['POST'])
@web_invoices_bp.route('/proformas/<invoice_id>/convert', methods=['POST'])
def convert_quotation_route(invoice_id):
    """Convierte una cotización o proforma en un comprobante fiscal."""
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Convertir Cotización", required_permission="canInvoice"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Cotización no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_quotations'))

    document_type = invoice.get('documentType') or ('quotation' if invoice.get('isQuotation') else 'invoice')
    if document_type not in ('quotation', 'proforma'):
        flash('Este documento ya es una factura real. No necesita conversión.', 'info')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    if document_type == 'proforma' and invoice.get('status') in ('Pago parcial', 'Pagada'):
        invoice['paymentStatus'] = invoice.get('status')
        invoice['status'] = 'Aprobada'

    if invoice.get('convertedToInvoiceId'):
        flash(f'Esta cotización ya fue convertida a la factura {invoice.get("convertedInvoiceNumber", "")}. No se puede convertir nuevamente.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    target_ecf_type_raw = request.form.get('targetEcfType', _by_code("E32").label_with_code)
    try:
        doc_type_obj = _by_code(target_ecf_type_raw)
        target_ecf_type = doc_type_obj.label_with_code
        target_code = doc_type_obj.code
    except Exception:
        target_code = "E32"
        target_ecf_type = _by_code("E32").label_with_code

    # Validaciones fiscales DGII
    client_rnc = invoice.get('clientRNC', '').strip()
    total = float(invoice.get('total', 0.0) or 0.0)

    if target_code == 'E31' and not client_rnc:
        flash('Las facturas de Crédito Fiscal (E31) siempre requieren el RNC/Cédula del cliente. Edita la cotización y agrega un cliente antes de convertir.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    if target_code == 'E32' and e32_requires_buyer_identification(total) and not has_valid_e32_buyer_identifier(client_rnc):
        flash(f'Por Ley 32-23 de la DGII, las facturas de consumo que superen RD$ 250,000 deben identificar al comprador. El total de esta cotización es RD$ {total:,.2f}. Agrega un cliente con RNC antes de convertir.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    if target_code == 'E45' and not client_rnc:
        flash('Los comprobantes gubernamentales (E45) requieren el RNC de la institución del Estado. Edita la cotización y agrega el RNC antes de convertir.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    # Realizar la conversión
    import copy
    import uuid
    new_invoice_id = str(uuid.uuid4())

    # Recuperar los pagos antes de persistir la conversión. Así se conserva la
    # trazabilidad incluso cuando el documento fuente se actualiza después.
    try:
        source_payments = DatabaseService.get_invoice_payments(
            owner_uid, invoice_id, company_id=company_id, sandbox=sandbox
        ) or []
    except Exception as payment_err:
        print(f"⚠️ Error al leer pagos del documento origen: {payment_err}")
        source_payments = []

    # 1. Crear la nueva factura fiscal (FAC-) a partir de los datos de la cotización
    new_invoice = copy.deepcopy(invoice)
    new_invoice['id'] = new_invoice_id
    random_num = f"{random.randint(1, 999999):06d}"
    new_invoice['invoiceNumber'] = f"FAC-{random_num}"
    new_invoice['ecfType'] = target_ecf_type
    new_invoice['isQuotation'] = False
    new_invoice['isConvertedToInvoice'] = True
    new_invoice['status'] = 'Borrador'  # Queda como borrador hasta firmarse
    new_invoice['quotationId'] = invoice_id if document_type == 'quotation' else new_invoice.get('quotationId', '')
    new_invoice['convertedFromDocumentId'] = invoice_id
    new_invoice['convertedFromDocumentNumber'] = invoice.get('invoiceNumber', '')
    if document_type == 'quotation':
        new_invoice['convertedFromQuotationId'] = invoice_id
        new_invoice['convertedFromQuotationNumber'] = invoice.get('invoiceNumber', '')
    new_invoice['date'] = datetime.now(timezone(timedelta(hours=-4))).strftime("%Y-%m-%d %H:%M:%S")
    new_invoice['createdAt'] = datetime.now(timezone.utc).isoformat()
    new_invoice['updatedAt'] = datetime.now(timezone.utc).isoformat()

    # Los pagos de una proforma son cobros reales ya recibidos. Se heredan en
    # la factura sin volver a crear movimientos bancarios ni asientos de cobro.
    source_total_paid = float(invoice.get('totalPaid', 0.0) or 0.0)
    source_remaining = max(0.0, total - source_total_paid)
    new_invoice['totalPaid'] = source_total_paid
    new_invoice['remainingBalance'] = source_remaining
    new_invoice['paymentStatus'] = (
        'Cobrada' if source_remaining <= 0.01 and source_total_paid > 0.01
        else 'Parcialmente Cobrada' if source_total_paid > 0.01
        else 'Pendiente de pago'
    )
    new_invoice['inheritedPaymentIds'] = []
    new_invoice['inheritedPaidAmount'] = source_total_paid

    # Limpiar campos de emisión / firma previa para el nuevo borrador de factura
    for fld in ('xmlSignature', 'qrCodeURL', 'encf', 'ncf', 'trackId', 'codigoSeguridad', 'dgiiError', 'isSyncedWithDGII', 'contingencyEmittedAt', 'enviadoADGII', 'signedXml', 'convertedToInvoiceId', 'convertedInvoiceNumber'):
        new_invoice.pop(fld, None)
    
    # 2. Auto-crear productos en el catálogo si la partida no existe o no tiene catalogId
    for idx, inv_item in enumerate(new_invoice.get('items', [])):
        catalog_id = inv_item.get('catalogId', '')
        if not catalog_id:
            new_item_id = str(uuid.uuid4())
            new_item = {
                "code": inv_item.get('code', ''),
                "name": inv_item.get('name', 'Partida sin nombre'),
                "price": float(inv_item.get('price', 0)),
                "itbisRate": float(inv_item.get('itbisRate', 0.18)),
                "type": "Servicio",
                "unit": "Unidad",
                "isActive": True,
                "branchId": session.get('selected_branch_id') or 'default-sucursal-principal'
            }
            DatabaseService.save_item(owner_uid, new_item_id, new_item, company_id=company_id, sandbox=sandbox)
            new_invoice['items'][idx]['catalogId'] = new_item_id
        # If catalogId exists, the item already exists in the catalog — leave as is

    # 3. Mantener la cotización original (isQuotation=True) pero actualizar su estado a 'Facturada'
    before_invoice = invoice.copy()
    invoice['status'] = 'Facturada'
    invoice['convertedToInvoiceId'] = new_invoice_id
    invoice['convertedInvoiceNumber'] = new_invoice['invoiceNumber']

    # Guardar primero el documento origen para que la conversión sea observable
    # aunque la persistencia de la nueva factura falle posteriormente.
    DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)
    DatabaseService.save_invoice(owner_uid, new_invoice_id, new_invoice, company_id=company_id, sandbox=sandbox)

    # Mantener trazabilidad de cada pago sin copiarlo ni duplicar caja/banco.
    if source_payments:
        new_invoice['inheritedPaymentIds'] = [p['id'] for p in source_payments if p.get('id')]
        DatabaseService.save_invoice(
            owner_uid, new_invoice_id, new_invoice,
            company_id=company_id, sandbox=sandbox
        )

    # Registrar evento de auditoría en la cotización
    try:
        from app.services.audit_service import AuditService, MODULE_COTIZACIONES
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action="CONVERT_DOCUMENT",
            module=MODULE_COTIZACIONES,
            entity_id=invoice_id,
            entity_label=f"Cotización {invoice['invoiceNumber']} convertida a {target_ecf_type} ({new_invoice['invoiceNumber']})",
            user_session=session.get('user', {}),
            before=before_invoice,
            after=invoice,
            sandbox=sandbox
        )
    except Exception as ae:
        print(f"⚠️ Error al registrar auditoría de conversión de cotización: {ae}")

    # Registrar evento de auditoría en la nueva factura
    try:
        from app.services.audit_service import AuditService, ACTION_CREATE, MODULE_FACTURAS
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action=ACTION_CREATE,
            module=MODULE_FACTURAS,
            entity_id=new_invoice_id,
            entity_label=f"Factura {new_invoice['invoiceNumber']} creada a partir de cotización {invoice['invoiceNumber']}",
            user_session=session.get('user', {}),
            before=None,
            after=new_invoice,
            sandbox=sandbox
        )
    except Exception as ae:
        print(f"⚠️ Error al registrar auditoría de creación de factura convertida: {ae}")

    # 4. Aplicar anticipos activos del cliente automáticamente
    client_id = new_invoice.get('clientId', '')
    applied_msg = ""
    if client_id:
        try:
            active_advances = DatabaseService.get_client_advances(
                owner_uid, company_id=company_id, sandbox=sandbox, client_id=client_id, status="Activo",
                project_id=getattr(g, 'project_id', None)
            )
            if active_advances:
                apply_ids = [a["id"] for a in active_advances]
                result = DatabaseService.apply_client_advances_to_invoice(
                    owner_uid, new_invoice_id, apply_ids, company_id=company_id, sandbox=sandbox
                )
                updated_invoice = DatabaseService.get_invoice(owner_uid, new_invoice_id, company_id=company_id, sandbox=sandbox)
                if updated_invoice:
                    from app.services.accounting_service import AccountingService
                    AccountingService.auto_generate_advance_application_entry(
                        owner_uid, updated_invoice, result["appliedAdvances"], company_id=company_id, sandbox=sandbox
                    )
                applied_msg = f" Se aplicaron {len(result['appliedAdvances'])} anticipos por RD$ {result['totalApplied']:,.2f}."
        except Exception as ae_adv:
            print(f"⚠️ Error al aplicar anticipos en conversión: {ae_adv}")

    source_label = 'proforma' if document_type == 'proforma' else 'cotización'
    flash(f'¡{source_label.capitalize()} convertida exitosamente a {target_ecf_type}! El número de documento es {new_invoice["invoiceNumber"]}.{applied_msg} Procede a firmar digitalmente el comprobante.', 'success')
    return redirect(url_for('web_invoices.invoice_detail', invoice_id=new_invoice_id))

@web_invoices_bp.route('/quotations/<invoice_id>/convert-to-proforma', methods=['POST'])
@web_invoices_bp.route('/proformas/<invoice_id>/convert-to-quotation', methods=['POST'])
def convert_preliminary_document_route(invoice_id):
    """Convierte entre cotización y proforma conservando el documento origen."""
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not check_permission('canManageQuotations'):
        return render_template('auth/restricted.html', feature_name="Convertir documento", required_permission="canManageQuotations"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    source = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not source:
        flash('Documento no encontrado.', 'error')
        return redirect(url_for('web_invoices.list_quotations'))
    source_type = source.get('documentType') or ('quotation' if source.get('isQuotation') else 'invoice')
    target_type = 'proforma' if request.path.endswith('convert-to-proforma') else 'quotation'
    if source_type not in ('quotation', 'proforma') or source_type == target_type:
        flash('La conversión solicitada no es válida para este documento.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
    import copy
    import uuid
    converted = copy.deepcopy(source)
    new_id = str(uuid.uuid4())
    random_num = f"{random.randint(1, 999999):06d}"
    converted['id'] = new_id
    converted['documentType'] = target_type
    converted['isQuotation'] = True
    converted['invoiceNumber'] = f"PRO-{random_num}" if target_type == 'proforma' else f"COT-{random_num}"
    converted['ecfType'] = 'Proforma' if target_type == 'proforma' else 'Cotización'
    converted['status'] = 'Borrador'
    converted['convertedFromDocumentId'] = invoice_id
    converted['convertedFromDocumentNumber'] = source.get('invoiceNumber', '')
    converted.pop('convertedToInvoiceId', None)
    converted.pop('convertedInvoiceNumber', None)
    converted.pop('encf', None)
    converted['encf'] = ''
    converted['xmlSignature'] = ''
    converted['isSyncedWithDGII'] = False
    DatabaseService.save_invoice(owner_uid, new_id, converted, company_id=company_id, sandbox=sandbox)
    source['status'] = 'Convertida'
    source['convertedToDocumentId'] = new_id
    source['convertedToDocumentNumber'] = converted['invoiceNumber']
    DatabaseService.save_invoice(owner_uid, invoice_id, source, company_id=company_id, sandbox=sandbox)
    flash(f"Documento convertido exitosamente a {converted['ecfType']}.", 'success')
    return redirect(url_for('web_invoices.invoice_detail', invoice_id=new_id))


@web_invoices_bp.route('/quotations/<invoice_id>/approve', methods=['POST'])
def approve_quotation_route(invoice_id):
    """Aprueba manualmente una cotización o proforma."""
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageQuotations'):
        return render_template('auth/restricted.html', feature_name="Aprobar Cotización", required_permission="canManageQuotations"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    is_proforma = bool(invoice and invoice.get('documentType') == 'proforma')
    if not invoice or (not invoice.get('isQuotation') and not is_proforma):
        flash('Cotización o proforma no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_quotations'))

    if apply_expiry_status(invoice):
        persist_quotation_vencida(owner_uid, invoice_id, sandbox=sandbox, company_id=company_id)
    if invoice.get('status') == 'Vencida':
        flash('No se puede aprobar una cotización vencida. Emita una nueva cotización o extienda su vigencia.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
    before_invoice = invoice.copy()
    invoice['status'] = 'Aprobada'
    invoice['isQuotation'] = True
    if is_proforma:
        invoice['documentType'] = 'proforma'
    DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)
    
    # Registrar evento de auditoría
    try:
        updated_invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
        from app.services.audit_service import AuditService, MODULE_FACTURAS
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action="APPROVE_QUOTATION",
            module=MODULE_FACTURAS,
            entity_id=invoice_id,
            entity_label=(
                "Proforma aprobada manualmente por administrador"
                if is_proforma else
                "Cotización aprobada manualmente por administrador"
            ),
            user_session=session.get('user', {}),
            before=before_invoice,
            after=updated_invoice,
            sandbox=sandbox
        )
    except Exception as ae:
        print(f"⚠️ Error al registrar auditoría de aprobación manual de cotización: {ae}")

    flash(
        'Proforma aprobada manualmente con éxito.' if is_proforma
        else 'Cotización aprobada manualmente con éxito.',
        'success'
    )
    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

@web_invoices_bp.route('/quotations/<invoice_id>/send-to-client', methods=['POST'])
def send_quotation_to_client(invoice_id):
    """Envía cotización al cliente — por portal (con enlace) o por PDF según el plan."""
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Enviar Cotización", required_permission="canInvoice"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    recipient_email = request.form.get("email", "").strip()
    
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    is_proforma = invoice and invoice.get('documentType') == 'proforma'
    if not invoice or (not invoice.get('isQuotation') and not is_proforma):
        flash('Cotización o proforma no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_quotations'))

    document_label = 'Proforma' if is_proforma else 'Cotización'
        
    if not recipient_email:
        recipient_email = _get_client_email(owner_uid, invoice, sandbox=sandbox, company_id=company_id)
        
    if not recipient_email:
        flash('El cliente no tiene un correo registrado. Especifique un correo de destino.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    company_name = company.get("tradeName") or company.get("companyName", get_product_name())
    
    from flask import current_app as app
    if not app.config.get("SMTP_USER") or not app.config.get("SMTP_PASSWORD"):
        flash('El servidor de correo no está configurado (SMTP).', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
    
    from app.utils.module_gate import module_enabled
    portal_enabled = module_enabled('portal_cliente')
    
    if portal_enabled:
        # ── RUTA PORTAL: enviar enlace de aprobación ──
        client = DatabaseService.get_client(owner_uid, invoice['clientId'], company_id=company_id, sandbox=sandbox)
        if not client or not (client.get('email') or client.get('companyEmail')):
            session['pin_missing_client'] = invoice['clientId']
            return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
        from app.utils.security import build_clients_portal_url
        portal_link = build_clients_portal_url()
        brand_color = company.get("colorMarca", "#1e3a8a")
        
        html_body = f"""
<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8">
  <style>
    body {{ font-family: 'Segoe UI', Arial, sans-serif; background: #f8fafc; color: #1e293b; margin: 0; padding: 0; }}
    .wrapper {{ max-width: 600px; margin: 30px auto; background: #ffffff; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 24px rgba(0,0,0,0.08); }}
    .header {{ background: {brand_color}; padding: 32px 36px; text-align: center; }}
    .header h1 {{ color: #ffffff; font-size: 1.6rem; margin: 0 0 4px; font-weight: 800; }}
    .header p {{ color: rgba(255,255,255,0.75); font-size: 0.88rem; margin: 0; }}
    .body {{ padding: 32px 36px; }}
    .btn-container {{ text-align: center; margin: 30px 0; }}
    .btn-link {{ display: inline-block; background-color: {brand_color}; color: #ffffff !important; padding: 14px 28px; border-radius: 8px; text-decoration: none; font-weight: 700; font-size: 0.95rem; box-shadow: 0 4px 12px rgba(0,0,0,0.1); }}
    .footer-note {{ font-size: 0.78rem; color: #94a3b8; text-align: center; border-top: 1px solid #e2e8f0; padding-top: 20px; margin-top: 24px; }}
  </style>
</head>
<body>
  <div class="wrapper">
    <div class="header">
      {f'<img src="{company.get("logoUrl")}" alt="Logo" style="max-height: 50px; margin-bottom: 15px;">' if company.get("logoUrl") else ''}
      <h1>{document_label}</h1>
      <p>{company_name}</p>
    </div>
    <div class="body">
      <p style="font-size:1.05rem; font-weight: 600; color:#0f172a; margin-top:0;">Estimado cliente ({invoice.get('clientName', '')}):</p>
      <p style="font-size:0.92rem; color:#475569; line-height: 1.6;">
        Hemos preparado una {document_label.lower()} para usted con el número de documento <strong>{invoice.get('invoiceNumber', '')}</strong> por un monto total de <strong>RD$ {invoice.get('total', 0.0):,.2f}</strong>.
      </p>
      <p style="font-size:0.92rem; color:#475569; line-height: 1.6;">
        Puede revisar el documento completo y proceder a su firma y aprobación electrónica certificada haciendo clic en el siguiente botón:
      </p>

      <div style="background:#f1f5f9; border-radius:8px; padding:16px 20px; margin:20px 0; text-align:center;">
        <p style="font-size:0.82rem; color:#64748b; margin:0 0 8px;">Sus credenciales de acceso al portal:</p>
        <p style="font-size:1.15rem; font-weight:700; color:#0f172a; margin:0; letter-spacing:0.15em;">
          RNC/Cédula: {client.get('rnc', '')} &nbsp;·&nbsp; Contraseña inicial: su RNC/Cédula
        </p>
        <p style="font-size:0.78rem; color:#94a3b8; margin:8px 0 0;">Deberá cambiar su contraseña en el primer acceso.</p>
      </div>

      <div class="btn-container">
        <a href="{portal_link}" class="btn-link" target="_blank">Revisar y Firmar {document_label}</a>
      </div>

      <p style="font-size:0.85rem; color:#64748b; text-align: center;">
        Si el botón no funciona, copie y pegue el siguiente enlace en su navegador:<br>
        <a href="{portal_link}" style="color: {brand_color}; word-break: break-all;">{portal_link}</a>
      </p>

      <div class="footer-note">
        Para consultas adicionales, comuníquese con nosotros.<br>
        Generado automáticamente por la plataforma {get_product_name()}.
      </div>
    </div>
  </div>
</body>
</html>
"""
        subject = f"{document_label} {invoice.get('invoiceNumber', '')} | {company_name}"
        success = Mailer.send(app=app._get_current_object(), to_email=recipient_email, subject=subject, html_body=html_body, from_name=company_name, category='noreply')

        if not success:
            flash("Error al enviar correo.", "error")
            return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

        before_invoice = invoice.copy()
        invoice['status'] = 'Pendiente Aut. Cliente'
        DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)

        try:
            updated_invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
            from app.services.audit_service import AuditService, MODULE_FACTURAS
            AuditService.log_from_request(owner_uid=owner_uid, action="SEND_EMAIL", module=MODULE_FACTURAS, entity_id=invoice_id, entity_label=f"Cotización enviada al correo {recipient_email} para aprobación", user_session=session.get('user', {}), before=before_invoice, after=updated_invoice, sandbox=sandbox, company_id=company_id)
        except Exception as ae:
            print(f"⚠️ Error al registrar auditoría de envío de correo: {ae}")

        flash(f"Enlace de aprobación de la {document_label.lower()} enviado con éxito a {recipient_email}.", "success")
    else:
        # ── RUTA PDF: enviar cotización como PDF adjunto (o HTML inline) ──
        import io
        invoice_enriched = _enrich_invoice_totals(invoice.copy())
        branches = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=sandbox)
        branch = next((b for b in branches if b['id'] == invoice.get("branchId")), None)
        if not branch and branches:
            branch = branches[0]
        
        rendered_html = render_template('invoices/pdf.html', invoice=invoice_enriched, company=company, branch=branch, auto_print=False, qr_base64=None, fecha_firma_str='', sandbox=sandbox)
        
        pdf_bytes = None
        if WEASYPRINT_AVAILABLE:
            try:
                pdf_bytes = WeasyprintHTML(string=rendered_html, base_url=request.host_url).write_pdf(**pdf_write_options())
            except Exception as e:
                print(f"⚠️ WeasyPrint falló para cotización PDF: {e}")
        
        brand_color = company.get("colorMarca", "#1e3a8a")
        total_str = f"RD$ {invoice.get('total', 0.0):,.2f}"
        
        html_body = f"""
<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8">
  <style>
    body {{ font-family: 'Segoe UI', Arial, sans-serif; background: #f8fafc; color: #1e293b; margin: 0; padding: 0; }}
    .wrapper {{ max-width: 600px; margin: 30px auto; background: #ffffff; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 24px rgba(0,0,0,0.08); }}
    .header {{ background: {brand_color}; padding: 32px 36px; text-align: center; }}
    .header h1 {{ color: #ffffff; font-size: 1.6rem; margin: 0 0 4px; font-weight: 800; }}
    .header p {{ color: rgba(255,255,255,0.75); font-size: 0.88rem; margin: 0; }}
    .body {{ padding: 32px 36px; }}
    .footer-note {{ font-size: 0.78rem; color: #94a3b8; text-align: center; border-top: 1px solid #e2e8f0; padding-top: 20px; margin-top: 24px; }}
  </style>
</head>
<body>
  <div class="wrapper">
    <div class="header">
      {f'<img src="{company.get("logoUrl")}" alt="Logo" style="max-height: 50px; margin-bottom: 15px;">' if company.get("logoUrl") else ''}
      <h1>{document_label}</h1>
      <p>{company_name}</p>
    </div>
    <div class="body">
      <p style="font-size:1.05rem; font-weight: 600; color:#0f172a; margin-top:0;">Estimado cliente ({invoice.get('clientName', '')}):</p>
      <p style="font-size:0.92rem; color:#475569; line-height: 1.6;">
        Hemos preparado una {document_label.lower()} para usted con el número <strong>{invoice.get('invoiceNumber', '')}</strong> por un monto total de <strong>{total_str}</strong>.
      </p>
      <p style="font-size:0.92rem; color:#475569; line-height: 1.6;">
        Adjunto encontrará el detalle completo de la {document_label.lower()} en formato PDF.
      </p>
      <div class="footer-note">
        Para consultas adicionales, comuníquese con nosotros.<br>
        Generado automáticamente por la plataforma {get_product_name()}.
      </div>
    </div>
  </div>
</body>
</html>
"""
        subject = f"{document_label} {invoice.get('invoiceNumber', '')} | {company_name}"
        
        attachments = []
        if pdf_bytes:
            attachments.append({
                'filename': f"{document_label.lower()}-{invoice.get('invoiceNumber', '')}.pdf",
                'data': pdf_bytes,
                'mimetype': 'pdf'
            })
        
        success = Mailer.send(app=app._get_current_object(), to_email=recipient_email, subject=subject, html_body=html_body, from_name=company_name, category='noreply', attachments=attachments if attachments else None)
        
        if not success:
            flash("Error al enviar correo.", "error")
            return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
        
        try:
            from app.services.audit_service import AuditService, MODULE_FACTURAS
            AuditService.log_from_request(owner_uid=owner_uid, action="SEND_EMAIL", module=MODULE_FACTURAS, entity_id=invoice_id, entity_label=f"Cotización enviada por PDF al correo {recipient_email}", user_session=session.get('user', {}), before=invoice, after=invoice, sandbox=sandbox, company_id=company_id)
        except Exception as ae:
            print(f"⚠️ Error al registrar auditoría de envío de cotización PDF: {ae}")
        
        flash(f"{document_label} enviada con éxito a {recipient_email}.", "success")
        
    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))


@web_invoices_bp.route('/invoices/contract-terms/ai-polish', methods=['POST'])
def contract_terms_ai_polish():
    """Mejora términos contractuales o notas comerciales con IA."""
    if 'user' not in session:
        return jsonify({"success": False, "message": "No autenticado"}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    data = request.get_json() or {}
    content = data.get("content", "").strip()
    context = data.get("context", "")
    content_type = data.get("type", "terms")
    if not content:
        return jsonify({"success": False, "message": "Contenido vacío"}), 400

    from app.services.ai_service import AIService
    res = AIService.polish_contract_terms(owner_uid, content, context, content_type)
    if res.get("success"):
        return jsonify({"success": True, "text": res["text"]})
    else:
        return jsonify({"success": False, "message": res.get("message", "Error al procesar con IA")})


@web_invoices_bp.route('/quotations/<invoice_id>/prepare-contract', methods=['GET'])
def prepare_contract_page(invoice_id):
    """Muestra formulario para preparar un contrato recurrente a partir de una cotización aprobada."""
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not check_permission('canManageContracts'):
        return render_template('auth/restricted.html',
                               feature_name="Preparar Contrato",
                               required_permission="canManageContracts"), 403

    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox   = session.get('is_sandbox_mode', True)

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Cotización no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_quotations'))

    if not invoice.get('isQuotation'):
        flash('Este documento no es una cotización.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    if invoice.get('status') != 'Aprobada':
        flash('Solo se pueden convertir cotizaciones con estado "Aprobada".', 'warning')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    if invoice.get('isConvertedToContract'):
        flash('Esta cotización ya fue convertida a un contrato recurrente.', 'info')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    # Extraer datos profesionales para contexto AI
    pd = invoice.get('professionalData', {})
    scope_lines = []
    if pd.get('subject'):
        scope_lines.append(f"Proyecto: {pd['subject']}")
    if pd.get('scopeIncluded'):
        scope_lines.append("Alcance incluye: " + "; ".join(pd['scopeIncluded']))
    if pd.get('scopeExcluded'):
        scope_lines.append("Alcance NO incluye: " + "; ".join(pd['scopeExcluded']))
    scope_text = "\n".join(scope_lines)

    ai_context_lines = []

    total_amount = sum(
        round(float(item.get('quantity', 1)) * float(item.get('price', 0)) *
              (1 + float(item.get('itbisRate', 0.18))), 2)
        for item in invoice.get('items', [])
    )

    ai_context_lines = [
        f"Cliente: {invoice.get('clientName', '')} (RNC: {invoice.get('clientRNC', '')})",
        f"Cotización: {invoice.get('invoiceNumber', '')}",
        f"Monto total: RD$ {total_amount:,.2f}",
    ]
    if scope_text:
        ai_context_lines.append(scope_text)
    ai_context = "\n".join(ai_context_lines)

    # Pre-llenar términos desde professionalData + notes
    default_terms = ""
    if pd.get('termsAndConditions'):
        default_terms += pd['termsAndConditions'] + "\n\n"
    if pd.get('intellectualProperty'):
        default_terms += "Propiedad Intelectual:\n" + pd['intellectualProperty'] + "\n\n"
    if pd.get('confidentiality'):
        default_terms += "Confidencialidad:\n" + pd['confidentiality'] + "\n\n"
    if pd.get('supportTerms'):
        default_terms += "Soporte Post-Entrega:\n" + pd['supportTerms'] + "\n\n"
    if pd.get('warrantyTerms'):
        default_terms += "Garantía:\n" + pd['warrantyTerms']
    if not default_terms.strip():
        default_terms = invoice.get('notes', '')

    default_notes = invoice.get('notes', '')
    if default_notes and default_notes.strip() == default_terms.strip():
        default_notes = ""

    return render_template(
        'contracts/prepare_contract.html',
        active_page='quotations',
        invoice=invoice,
        default_terms=default_terms,
        default_notes=default_notes,
        default_frequency='mensual',
        default_start_date=datetime.now(timezone.utc).strftime('%Y-%m-%d'),
        total_amount=total_amount,
        ai_context=ai_context,
        pd=pd
    )


@web_invoices_bp.route('/quotations/<invoice_id>/prepare-contract', methods=['POST'])
def prepare_contract_submit(invoice_id):
    """Crea el contrato con los términos modificados por el usuario."""
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not check_permission('canManageContracts'):
        return render_template('auth/restricted.html',
                               feature_name="Preparar Contrato",
                               required_permission="canManageContracts"), 403

    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox   = session.get('is_sandbox_mode', True)

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice or not invoice.get('isQuotation') or invoice.get('status') != 'Aprobada' or invoice.get('isConvertedToContract'):
        flash('No se puede convertir esta cotización.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    terms = request.form.get('contract_terms', '').strip()
    notes = request.form.get('contract_notes', '').strip()
    frequency = request.form.get('frequency', 'mensual')
    start_date = request.form.get('start_date', datetime.now(timezone.utc).strftime('%Y-%m-%d'))
    auto_renew = request.form.get('auto_renew') == 'on'
    auto_send_email = request.form.get('auto_send_email') == 'on'

    # ── Mapear ítems de la cotización a contractLines ─────────────────────────
    contract_lines = []
    total_amount   = 0.0

    for item in invoice.get('items', []):
        qty        = float(item.get('quantity', 1))
        unit_price = float(item.get('price', 0))
        itbis_rate = float(item.get('itbisRate', 0.18))
        subtotal   = round(qty * unit_price, 2)
        itbis_amt  = round(subtotal * itbis_rate, 2)
        line_total = round(subtotal + itbis_amt, 2)
        total_amount += line_total
        contract_lines.append({
            'itemId':      item.get('id', ''),
            'name':        item.get('name', 'Servicio'),
            'code':        item.get('code', 'SERV-REC'),
            'type':        item.get('type', 'Servicio'),
            'quantity':    qty,
            'unitPrice':   unit_price,
            'itbisRate':   itbis_rate,
            'subtotal':    subtotal,
            'itbisAmount': itbis_amt,
            'total':       line_total,
        })

    # ── Construir contrato ────────────────────────────────────────────────────
    from app.services.recurrence import RecurrenceService
    import random

    now_iso       = datetime.now(timezone.utc).isoformat()
    random_num    = f"{random.randint(1, 999999):06d}"
    contract_id   = str(uuid.uuid4())
    contract_num  = f"CONT-{random_num}"

    first_billing = RecurrenceService.calculate_next_date(start_date, frequency)

    combined_notes = terms
    if notes:
        combined_notes += "\n\n--- Notas Comerciales ---\n" + notes

    contract_dict = {
        'id':              contract_id,
        'contractNumber':  contract_num,
        'quotationId':     invoice_id,
        'clientId':        invoice.get('clientId', ''),
        'clientName':      invoice.get('clientName', ''),
        'clientRNC':       invoice.get('clientRNC', ''),
        'status':          'Activo',
        'frequency':       frequency,
        'recurrenceInterval': frequency,
        'startDate':       start_date,
        'nextBillingDate': first_billing,
        'endDate':         '',
        'autoRenew':       auto_renew,
        'autoSendEmail':   auto_send_email,
        'contractLines':   contract_lines,
        'amount':          round(total_amount, 2),
        'itemId':          contract_lines[0]['itemId'] if contract_lines else '',
        'notes':           combined_notes,
        'createdAt':       now_iso,
        'updatedAt':       now_iso,
    }

    DatabaseService.save_contract(owner_uid, contract_id, contract_dict, company_id=company_id, sandbox=sandbox)

    # Confirm the document is readable in the exact context used by the
    # contract detail route before marking the quotation as converted.
    if not DatabaseService.get_contract(owner_uid, contract_id, company_id=company_id, sandbox=sandbox):
        flash('No se pudo guardar el contrato. Intenta nuevamente.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    # ── Marcar cotización como convertida ─────────────────────────────────────
    invoice['isConvertedToContract'] = True
    DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)

    flash(
        f'¡Cotización convertida exitosamente al Contrato Recurrente {contract_num}! '
        f'Primera factura programada para {first_billing}.',
        'success'
    )
    return redirect(url_for('web_operations.contract_detail', contract_id=contract_id))


@web_invoices_bp.route('/quotations/<invoice_id>/convert-to-contract', methods=['POST'])
def convert_quotation_to_contract(invoice_id):
    """Redirige al formulario de preparación de contrato."""
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not check_permission('canManageContracts'):
        return render_template('auth/restricted.html',
                               feature_name="Convertir a Contrato",
                               required_permission="canManageContracts"), 403
    return redirect(url_for('web_invoices.prepare_contract_page', invoice_id=invoice_id))


@web_invoices_bp.route('/invoices/<invoice_id>/qr-image')
def invoice_qr_image(invoice_id):
    if 'user' not in session: return "No autorizado", 401
    if not check_permission('canInvoice'):
        return "Acceso denegado: requiere permiso de facturación", 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        return "Factura no encontrada", 404

    qr_url = invoice.get("qrCodeURL")

    if invoice.get("encf") and invoice.get("xmlSignature"):
        company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
        codigo_seg = invoice.get("xmlSignature", "")[:6]
        try:
            qr_url = DgiiDirectService.build_qr_url(company, invoice, codigo_seg) or qr_url
        except Exception:
            qr_url = qr_url or "https://dgii.gov.do/validaecf"

    if not qr_url:
        qr_url = "https://dgii.gov.do/validaecf"
        
    # Generar código QR PNG en memoria
    qr = qrcode.QRCode(version=1, box_size=10, border=2)
    qr.add_data(qr_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    
    stream = io.BytesIO()
    img.save(stream, format="PNG")
    stream.seek(0)
    
    return send_file(stream, mimetype="image/png")

@web_invoices_bp.route('/invoices/<invoice_id>/pdf')
def invoice_pdf_download(invoice_id):
    """Genera y descarga el PDF de la factura.
    Si WeasyPrint está disponible genera un PDF binario.
    Si no, devuelve el HTML listo para imprimir (el navegador lo convierte a PDF).
    """
    if 'user' not in session: return "No autorizado", 401
    if not check_permission('canInvoice'):
        return "Acceso denegado: requiere permiso de facturación", 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        return "Factura no encontrada", 404

    from app.services.audit_service import AuditService, ACTION_EXPORT, MODULE_FACTURAS, MODULE_COTIZACIONES
    audit_module = MODULE_COTIZACIONES if invoice.get('isQuotation') else MODULE_FACTURAS
    AuditService.log_from_request(
        owner_uid=owner_uid,
        action=ACTION_EXPORT,
        module=audit_module,
        entity_id=invoice_id,
        entity_label=f"PDF Descargado: {invoice.get('invoiceNumber', '')}",
        user_session=session.get('user', {}),
        sandbox=sandbox,
        company_id=company_id,
    )

    invoice = _enrich_invoice_totals(invoice)
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    inv_num = invoice.get('invoiceNumber', invoice_id).replace('/', '-').replace(' ', '_')
    rnc_emisor = (company.get("companyRNC") or "").replace("-", "").replace(" ", "").strip()
    encf = invoice.get("encf") or ""
    pdf_filename = f"{rnc_emisor}{encf}.pdf" if (rnc_emisor and encf) else f"{inv_num}.pdf"

    action = request.args.get('action', 'download')

    import io
    import base64
    import qrcode
    import urllib.parse
    from datetime import datetime

    qr_url = invoice.get("qrCodeURL")
    fecha_firma_str = ""

    if invoice.get("encf") and invoice.get("xmlSignature"):
        xml_content = invoice.get("xmlContent") or ""
        if xml_content:
            try:
                from app.services.dgii_signer import DgiiSigner
                fhf_real = DgiiSigner.extract_fecha_hora_firma(xml_content)
                if fhf_real:
                    fecha_firma_str = fhf_real
            except Exception:
                pass
        if not fecha_firma_str:
            try:
                fecha_emision_dt = datetime.strptime(invoice.get("date", "")[:10], "%Y-%m-%d")
                fecha_emision_str = fecha_emision_dt.strftime("%d-%m-%Y")
            except:
                fecha_emision_str = ""

            if invoice.get("paymentDate"):
                try:
                    dt = datetime.fromisoformat(invoice["paymentDate"].replace('Z', '+00:00'))
                    fecha_firma_str = dt.strftime("%d-%m-%Y %H:%M:%S")
                except:
                    fecha_firma_str = fecha_emision_str + " 12:00:00"
            else:
                fecha_firma_str = fecha_emision_str + " 12:00:00"

        codigo_seg = invoice.get("xmlSignature", "")[:6]
        try:
            qr_url = DgiiDirectService.build_qr_url(company, invoice, codigo_seg)
        except Exception:
            qr_url = qr_url or "https://dgii.gov.do/validaecf"

    if not qr_url:
        qr_url = "https://dgii.gov.do/validaecf"

    qr = qrcode.QRCode(version=1, box_size=10, border=0)
    qr.add_data(qr_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    stream = io.BytesIO()
    img.save(stream, format="PNG")
    qr_base64 = base64.b64encode(stream.getvalue()).decode('utf-8')

    branches = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=sandbox)
    branch = next((b for b in branches if b['id'] == invoice.get("branchId")), None)
    if not branch and branches:
        branch = branches[0]

    if WEASYPRINT_AVAILABLE and action == 'download':
        # Generar PDF binario con WeasyPrint
        rendered_html = render_template('invoices/pdf.html', invoice=invoice, company=company, branch=branch, auto_print=False, qr_base64=qr_base64, fecha_firma_str=fecha_firma_str, sandbox=sandbox)
        pdf_bytes = WeasyprintHTML(string=rendered_html, base_url=request.host_url).write_pdf(**pdf_write_options())
        response = make_response(pdf_bytes)
        response.headers['Content-Type'] = 'application/pdf'
        response.headers['Content-Disposition'] = f'attachment; filename="{pdf_filename}"'
        return response
    else:
        # Fallback sin dependencias externas o si action es 'print':
        # devolver HTML optimizado para impresión y auto-disparar el diálogo Imprimir del navegador
        rendered_html = render_template('invoices/pdf.html', invoice=invoice, company=company, branch=branch, auto_print=True, qr_base64=qr_base64, fecha_firma_str=fecha_firma_str, sandbox=sandbox)
        response = make_response(rendered_html)
        response.headers['Content-Type'] = 'text/html; charset=utf-8'
        return response


@web_invoices_bp.route('/invoices/<invoice_id>/retention-letter')
def invoice_retention_letter(invoice_id):
    if 'user' not in session: return "No autorizado", 401
    if not check_permission('canInvoice'):
        return "Acceso denegado: requiere permiso de facturación", 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        return "Factura no encontrada", 404

    invoice = _enrich_invoice_totals(invoice)
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)

    retained_isr = float(invoice.get('retainedISR', 0) or 0)
    retained_itbis = float(invoice.get('retainedITBIS', 0) or 0)
    if retained_isr <= 0 and retained_itbis <= 0:
        return "Esta factura no tiene retenciones aplicadas", 400

    total_itbis = float(invoice.get('totalITBIS', 0) or 0)
    if total_itbis > 0:
        retention_percent = round((retained_itbis / total_itbis) * 100)
    else:
        retention_percent = 0

    retained_total = retained_isr + retained_itbis
    net_amount = float(invoice.get('total', 0)) - retained_total

    payment_method = invoice.get('paymentMethod', 'transferencia')
    method_labels = {
        'transferencia': 'Transferencia Bancaria',
        'cheque': 'Cheque',
        'efectivo': 'Efectivo',
        'tarjeta': 'Tarjeta de Crédito/Débito',
    }
    payment_method = method_labels.get(payment_method, payment_method.capitalize())

    from datetime import datetime
    now = datetime.now()

    action = request.args.get('action', 'download')
    inv_num = invoice.get('invoiceNumber', invoice_id).replace('/', '-').replace(' ', '_')

    representative_name = session['user'].get('name', '')
    representative_id = session['user'].get('cedula', '')

    if WEASYPRINT_AVAILABLE and action == 'download':
        rendered_html = render_template('invoices/retention_letter.html',
            invoice=invoice, company=company, now=now,
            retained_isr=retained_isr, retained_itbis=retained_itbis,
            retained_total=retained_total, retention_percent=retention_percent,
            net_amount=net_amount, payment_method=payment_method,
            representative_name=representative_name, representative_id=representative_id,
            auto_print=False)
        pdf_bytes = WeasyprintHTML(string=rendered_html, base_url=request.host_url).write_pdf(**pdf_write_options())
        response = make_response(pdf_bytes)
        response.headers['Content-Type'] = 'application/pdf'
        response.headers['Content-Disposition'] = f'attachment; filename="Carta_Retencion_{inv_num}.pdf"'
        return response
    else:
        rendered_html = render_template('invoices/retention_letter.html',
            invoice=invoice, company=company, now=now,
            retained_isr=retained_isr, retained_itbis=retained_itbis,
            retained_total=retained_total, retention_percent=retention_percent,
            net_amount=net_amount, payment_method=payment_method,
            representative_name=representative_name, representative_id=representative_id,
            auto_print=True)
        response = make_response(rendered_html)
        response.headers['Content-Type'] = 'text/html; charset=utf-8'
        return response


@web_invoices_bp.route('/invoices/<invoice_id>/retention-letter/email', methods=['POST'])
def invoice_retention_letter_email(invoice_id):
    if 'user' not in session: return jsonify(success=False, error="No autorizado"), 401
    if not check_permission('canInvoice'):
        return jsonify(success=False, error="Permiso denegado"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        return jsonify(success=False, error="Factura no encontrada"), 404

    invoice = _enrich_invoice_totals(invoice)
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)

    retained_isr = float(invoice.get('retainedISR', 0) or 0)
    retained_itbis = float(invoice.get('retainedITBIS', 0) or 0)
    if retained_isr <= 0 and retained_itbis <= 0:
        return jsonify(success=False, error="Esta factura no tiene retenciones aplicadas"), 400

    total_itbis = float(invoice.get('totalITBIS', 0) or 0)
    retention_percent = round((retained_itbis / total_itbis) * 100) if total_itbis > 0 else 0
    retained_total = retained_isr + retained_itbis
    net_amount = float(invoice.get('total', 0)) - retained_total

    payment_method_raw = invoice.get('paymentMethod', 'transferencia')
    method_labels = {
        'transferencia': 'Transferencia Bancaria',
        'cheque': 'Cheque',
        'efectivo': 'Efectivo',
        'tarjeta': 'Tarjeta de Crédito/Débito',
    }
    payment_method = method_labels.get(payment_method_raw, payment_method_raw.capitalize())

    from datetime import datetime
    now = datetime.now()
    representative_name = session['user'].get('name', '')
    representative_id = session['user'].get('cedula', '')

    rendered_html = render_template('invoices/retention_letter.html',
        invoice=invoice, company=company, now=now,
        retained_isr=retained_isr, retained_itbis=retained_itbis,
        retained_total=retained_total, retention_percent=retention_percent,
        net_amount=net_amount, payment_method=payment_method,
        representative_name=representative_name, representative_id=representative_id,
        auto_print=False)

    pdf_bytes = None
    if WEASYPRINT_AVAILABLE:
        pdf_bytes = WeasyprintHTML(string=rendered_html, base_url=request.host_url).write_pdf(**pdf_write_options())
    else:
        import io
        import weasyprint as _wp
        try:
            pdf_bytes = _wp.HTML(string=rendered_html, base_url=request.host_url).write_pdf(**pdf_write_options())
        except:
            pdf_bytes = rendered_html.encode('utf-8')

    recipient_email = request.form.get('email', '').strip()
    if not recipient_email:
        recipient_email = _get_client_email(owner_uid, invoice, sandbox=sandbox, company_id=company_id)
    if not recipient_email:
        return jsonify(success=False, error="No se encontró correo del cliente. Especifica un correo electrónico."), 400

    try:
        from flask import current_app as app

        if not app.config.get("SMTP_USER") or not app.config.get("SMTP_PASSWORD"):
            return jsonify(success=False, error="Servidor de correo no configurado (SMTP)."), 400

        inv_num = invoice.get('invoiceNumber', invoice_id).replace('/', '-').replace(' ', '_')
        company_name = company.get('companyName', 'Mi Empresa')

        email_html = f"""
        <html><body style="font-family:Arial,sans-serif;padding:20px;">
        <h2 style="color:{company.get('colorMarca', '#10b981')};">Carta de Retención — {company_name}</h2>
        <p>Estimado(a) <strong>{invoice.get('clientName', 'Cliente')}</strong>,</p>
        <p>Adjunto encontrará la Carta de Retención correspondiente a la factura <strong>{invoice.get('invoiceNumber', '')}</strong> por un monto retenido de <strong>RD$ {retained_total:,.2f}</strong>.</p>
        <p>Puede descargar el documento adjunto para sus registros contables.</p>
        <hr>
        <p style="font-size:12px;color:#888;">Este mensaje fue generado automáticamente por {company_name}. Favor no responder a este correo.</p>
        </body></html>
        """

        from app.services.mailer import Mailer
        mailer = Mailer()
        attachments = [{"filename": "Carta_Retencion_{}.pdf".format(inv_num), "data": pdf_bytes, "mimetype": "application/pdf"}] if pdf_bytes else []

        mailer.send(
            app=app._get_current_object(),
            to_email=recipient_email,
            subject=f"Carta de Retención — Factura {invoice.get('invoiceNumber', '')} — {company_name}",
            html_body=email_html,
            from_name=company_name,
            category="Retención",
            attachments=attachments
        )

        return jsonify(success=True, message="Carta de retención enviada correctamente.")
    except Exception as e:
        return jsonify(success=False, error=f"Error al enviar correo: {str(e)}"), 500


@web_invoices_bp.route('/expenses/<expense_id>/retention-letter')
def expense_retention_letter(expense_id):
    if 'user' not in session: return "No autorizado", 401
    if not check_permission('canExpenses'):
        return "Acceso denegado: requiere permiso de gastos", 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    expense = DatabaseService.get_expense(owner_uid, expense_id, company_id=company_id, sandbox=sandbox)
    if not expense:
        return "Gasto no encontrado", 404

    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)

    retained_isr = float(expense.get('isrWithheld', 0) or 0)
    retained_itbis = float(expense.get('itbisWithheld', 0) or 0)
    if retained_isr <= 0 and retained_itbis <= 0:
        return "Este gasto no tiene retenciones aplicadas", 400

    total_itbis = float(expense.get('itbisAmount', 0) or 0)
    retention_percent = round((retained_itbis / total_itbis) * 100) if total_itbis > 0 else 0

    retained_total = retained_isr + retained_itbis
    net_amount = float(expense.get('amount', 0)) - retained_total

    payment_type = expense.get('paymentType', 'Contado')
    method_labels = {
        'Contado': 'Contado / Efectivo',
        'Crédito': 'Crédito',
    }
    payment_method = method_labels.get(payment_type, payment_type)

    from datetime import datetime
    now = datetime.now()

    doc_num = expense.get('encf') or expense.get('ncf') or expense_id
    inv_num = doc_num.replace('/', '-').replace(' ', '_')

    representative_name = session['user'].get('name', '')
    representative_id = session['user'].get('cedula', '')

    invoice_wrapper = {
        'invoiceNumber': doc_num,
        'clientName': expense.get('providerName', 'Proveedor'),
        'clientRNC': expense.get('rncEmisor', ''),
        'total': expense.get('amount', 0),
        'totalITBIS': expense.get('itbisAmount', 0),
        'concept': expense.get('concept', ''),
        'date': expense.get('date', ''),
        'paymentDate': expense.get('date', ''),
    }

    action = request.args.get('action', 'download')

    if WEASYPRINT_AVAILABLE and action == 'download':
        rendered_html = render_template('invoices/retention_letter.html',
            invoice=invoice_wrapper, company=company, now=now,
            retained_isr=retained_isr, retained_itbis=retained_itbis,
            retained_total=retained_total, retention_percent=retention_percent,
            net_amount=net_amount, payment_method=payment_method,
            representative_name=representative_name, representative_id=representative_id,
            auto_print=False)
        pdf_bytes = WeasyprintHTML(string=rendered_html, base_url=request.host_url).write_pdf(**pdf_write_options())
        response = make_response(pdf_bytes)
        response.headers['Content-Type'] = 'application/pdf'
        response.headers['Content-Disposition'] = f'attachment; filename="Carta_Retencion_{inv_num}.pdf"'
        return response
    else:
        rendered_html = render_template('invoices/retention_letter.html',
            invoice=invoice_wrapper, company=company, now=now,
            retained_isr=retained_isr, retained_itbis=retained_itbis,
            retained_total=retained_total, retention_percent=retention_percent,
            net_amount=net_amount, payment_method=payment_method,
            representative_name=representative_name, representative_id=representative_id,
            auto_print=True)
        response = make_response(rendered_html)
        response.headers['Content-Type'] = 'text/html; charset=utf-8'
        return response


@web_invoices_bp.route('/expenses/<expense_id>/retention-letter/email', methods=['POST'])
def expense_retention_letter_email(expense_id):
    if 'user' not in session: return jsonify(success=False, error="No autorizado"), 401
    if not check_permission('canExpenses'):
        return jsonify(success=False, error="Permiso denegado"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    expense = DatabaseService.get_expense(owner_uid, expense_id, company_id=company_id, sandbox=sandbox)
    if not expense:
        return jsonify(success=False, error="Gasto no encontrado"), 404

    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)

    retained_isr = float(expense.get('isrWithheld', 0) or 0)
    retained_itbis = float(expense.get('itbisWithheld', 0) or 0)
    if retained_isr <= 0 and retained_itbis <= 0:
        return jsonify(success=False, error="Este gasto no tiene retenciones aplicadas"), 400

    total_itbis = float(expense.get('itbisAmount', 0) or 0)
    retention_percent = round((retained_itbis / total_itbis) * 100) if total_itbis > 0 else 0
    retained_total = retained_isr + retained_itbis
    net_amount = float(expense.get('amount', 0)) - retained_total

    payment_type = expense.get('paymentType', 'Contado')
    method_labels = {
        'Contado': 'Contado / Efectivo',
        'Crédito': 'Crédito',
    }
    payment_method = method_labels.get(payment_type, payment_type)

    from datetime import datetime
    now = datetime.now()
    representative_name = session['user'].get('name', '')
    representative_id = session['user'].get('cedula', '')

    doc_num = expense.get('encf') or expense.get('ncf') or expense_id
    inv_num = doc_num.replace('/', '-').replace(' ', '_')

    invoice_wrapper = {
        'invoiceNumber': doc_num,
        'clientName': expense.get('providerName', 'Proveedor'),
        'clientRNC': expense.get('rncEmisor', ''),
        'total': expense.get('amount', 0),
        'totalITBIS': expense.get('itbisAmount', 0),
        'concept': expense.get('concept', ''),
        'date': expense.get('date', ''),
        'paymentDate': expense.get('date', ''),
    }

    rendered_html = render_template('invoices/retention_letter.html',
        invoice=invoice_wrapper, company=company, now=now,
        retained_isr=retained_isr, retained_itbis=retained_itbis,
        retained_total=retained_total, retention_percent=retention_percent,
        net_amount=net_amount, payment_method=payment_method,
        representative_name=representative_name, representative_id=representative_id,
        auto_print=False)

    pdf_bytes = None
    if WEASYPRINT_AVAILABLE:
        pdf_bytes = WeasyprintHTML(string=rendered_html, base_url=request.host_url).write_pdf(**pdf_write_options())
    else:
        import io
        import weasyprint as _wp
        try:
            pdf_bytes = _wp.HTML(string=rendered_html, base_url=request.host_url).write_pdf(**pdf_write_options())
        except:
            pdf_bytes = rendered_html.encode('utf-8')

    recipient_email = request.form.get('email', '').strip()
    if not recipient_email:
        recipient_email = expense.get('email', '')  # fallback to expense email if available
    if not recipient_email:
        return jsonify(success=False, error="No se encontró correo del proveedor. Especifica un correo electrónico."), 400

    try:
        from flask import current_app as app

        if not app.config.get("SMTP_USER") or not app.config.get("SMTP_PASSWORD"):
            return jsonify(success=False, error="Servidor de correo no configurado (SMTP)."), 400

        company_name = company.get('companyName', 'Mi Empresa')

        email_html = f"""
        <html><body style="font-family:Arial,sans-serif;padding:20px;">
        <h2 style="color:{company.get('colorMarca', '#10b981')};">Carta de Retención — {company_name}</h2>
        <p>Estimado(a) <strong>{expense.get('providerName', 'Proveedor')}</strong>,</p>
        <p>Adjunto encontrará la Carta de Retención correspondiente al comprobante <strong>{doc_num}</strong> por un monto retenido de <strong>RD$ {retained_total:,.2f}</strong>.</p>
        <p>Puede descargar el documento adjunto para sus registros contables.</p>
        <hr>
        <p style="font-size:12px;color:#888;">Este mensaje fue generado automáticamente por {company_name}. Favor no responder a este correo.</p>
        </body></html>
        """

        from app.services.mailer import Mailer
        mailer = Mailer()
        attachments = [{"filename": "Carta_Retencion_{}.pdf".format(inv_num), "data": pdf_bytes, "mimetype": "application/pdf"}] if pdf_bytes else []

        mailer.send(
            app=app._get_current_object(),
            to_email=recipient_email,
            subject=f"Carta de Retención — Comprobante {doc_num} — {company_name}",
            html_body=email_html,
            from_name=company_name,
            category="Retención",
            attachments=attachments
        )

        return jsonify(success=True, message="Carta de retención enviada correctamente.")
    except Exception as e:
        return jsonify(success=False, error=f"Error al enviar correo: {str(e)}"), 500


@web_invoices_bp.route('/invoices/preview', methods=['POST'])
def invoice_preview_route():
    if 'user' not in session: return "No autorizado", 401
    if not check_permission('canInvoice'):
        return "Acceso denegado: requiere permiso de facturación", 403
        
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    branch_id = request.form.get('branchId')
    branch = {}
    if branch_id:
        branches = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=sandbox) or []
        branch = next((b for b in branches if b['id'] == branch_id), {})
        
    client_id = request.form.get('clientId')
    ecf_type = request.form.get('ecfType', _by_code("E32").label_with_code)
    
    is_quotation = ecf_type == "Cotización"
        
    currency = request.form.get('currency', 'DOP')
    payment_method = request.form.get('paymentMethod', 'Efectivo')
    payment_type = request.form.get('paymentType', 'Crédito')
    due_date = request.form.get('dueDate')
    discount_rate = float(request.form.get('discountRate', 0.0) or 0.0)
    retained_isr_rate = float(request.form.get('retainedISRRate', 0.0) or 0.0)
    retained_itbis_rate = float(request.form.get('retainedITBISRate', 0.0) or 0.0)
    notes = request.form.get('notes', '').strip()
    comentario = request.form.get('comentario', '').strip()
    footer = request.form.get('footer', '').strip()
    
    client_name = request.form.get('clientName', '').strip() or "Consumidor Final"
    client_rnc = request.form.get('clientRNC', '')
    client_contact = ""
    client_email = ""
    client_phone = ""
    client_address = ""
    if client_id:
        clients = DatabaseService.get_clients(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
        client = next((c for c in clients if c['id'] == client_id), None)
        if client:
            client_name = client.get('razonSocial', 'Consumidor Final')
            client_rnc = client.get('rnc', '')
            client_contact = client.get('contactName', '')
            client_email = client.get('email', '')
            client_phone = client.get('phone', '')
            client_address = client.get('address', '')
            
    parsed_items = []
    form_keys = request.form.keys()
    item_indices = set()
    for k in form_keys:
        if k.startswith('items['):
            parts = k.split(']')
            idx = parts[0].replace('items[', '')
            if idx.isdigit():
                item_indices.add(int(idx))
                
    catalog = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id')) or []
    catalog_by_id = {it["id"]: it for it in catalog if it.get("id")}
    catalog_by_name = {it["name"].strip().lower(): it for it in catalog if it.get("name")}
    catalog_by_code = {str(it["code"]).strip().lower(): it for it in catalog if it.get("code")}
    catalog_types = {it['name'].lower().strip(): it.get('type', 'Bien') for it in catalog}
    catalog_tax_data = {
        it['name'].lower().strip(): {
            "codigoImpuesto": it.get("codigoImpuesto", ""),
            "tasaImpuestoAdicional": float(it.get("tasaImpuestoAdicional") or 0.0),
            "gradosAlcohol": float(it.get("gradosAlcohol") or 0.0),
            "cantidadReferencia": float(it.get("cantidadReferencia") or 0.0),
            "subcantidad": float(it.get("subcantidad") or 1.0),
            "precioReferencia": float(it.get("precioReferencia") or 0.0),
            "unit": it.get("unit", "Unidad")
        } for it in catalog
    }

    regimen = DGIIService.normalize_regimen(company.get("regimenFiscal", "ordinary")) if company else "ordinary"
    regimen_rules = DGIIService.get_regimen_rules(regimen)

    for idx in sorted(item_indices):
        name = request.form.get(f'items[{idx}][name]')
        price = float(request.form.get(f'items[{idx}][price]', 0.0) or 0.0)
        qty = int(request.form.get(f'items[{idx}][quantity]', 1) or 1)
        item_disc = float(request.form.get(f'items[{idx}][discountRate]', 0.0) or 0.0)
        
        if name:
            cat_id_input = (request.form.get(f'items[{idx}][catalog_id]') or request.form.get(f'items[{idx}][id]') or request.form.get(f'items[{idx}][itemId]') or '').strip()
            code_input = (request.form.get(f'items[{idx}][code]') or '').strip()
            
            matched_cat_item = None
            if cat_id_input and cat_id_input in catalog_by_id:
                matched_cat_item = catalog_by_id[cat_id_input]
            elif code_input and code_input.lower() in catalog_by_code:
                matched_cat_item = catalog_by_code[code_input.lower()]
            elif name.strip().lower() in catalog_by_name:
                matched_cat_item = catalog_by_name[name.strip().lower()]

            raw_itbis = request.form.get(f'items[{idx}][itbisRate]')
            if raw_itbis is not None and str(raw_itbis).strip() != "":
                try:
                    itbis_rate = float(raw_itbis)
                except (ValueError, TypeError):
                    itbis_rate = 0.18
            elif matched_cat_item and matched_cat_item.get("itbisRate") is not None and str(matched_cat_item.get("itbisRate")).strip() != "":
                try:
                    itbis_rate = float(matched_cat_item["itbisRate"])
                except (ValueError, TypeError):
                    itbis_rate = 0.18
            else:
                itbis_rate = 0.18

            if not regimen_rules.get("itbis_enabled", True):
                itbis_rate = 0.0
            ecf_code_from_type = ecf_type.split("(")[-1].replace(")", "").strip() if "(" in ecf_type else ecf_type
            if ecf_code_from_type in ("E44", "E46"):
                itbis_rate = 0.0
        
        if name:
            item_type = catalog_types.get(name.lower().strip())
            if not item_type:
                if any(x in name.lower() for x in ['asesoria', 'asesoría', 'consultoria', 'consultoría', 'servicio', 'honorarios', 'soporte', 'mantenimiento']):
                    item_type = 'Servicio'
                else:
                    item_type = 'Bien'
            
            tax_data = catalog_tax_data.get(name.lower().strip(), {})
            parsed_items.append({
                "name": name,
                "price": price,
                "quantity": qty,
                "itbisRate": itbis_rate,
                "discountRate": item_disc,
                "type": item_type,
                "codigoImpuesto": tax_data.get("codigoImpuesto", ""),
                "tasaImpuestoAdicional": tax_data.get("tasaImpuestoAdicional", 0.0),
                "gradosAlcohol": tax_data.get("gradosAlcohol", 0.0),
                "cantidadReferencia": tax_data.get("cantidadReferencia", 0.0),
                "subcantidad": tax_data.get("subcantidad", 1.0),
                "precioReferencia": tax_data.get("precioReferencia", 0.0),
                "unit": tax_data.get("unit", "Unidad")
            })

    if not parsed_items:
        return "<h3>Debes añadir al menos una partida a la factura para ver la vista previa.</h3>", 400

    calcs = DGIIService.calculate_invoice_totals(
        parsed_items,
        discount_rate=discount_rate,
        retained_isr_rate=retained_isr_rate,
        retained_itbis_rate=retained_itbis_rate,
        descuentos_recargos=None  # preview no tiene acceso a DOR
    )
    
    invoice_number = "VISTA-PREVIA"
    from datetime import datetime
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    
    invoice = {
        "invoiceNumber": invoice_number,
        "date": now_str,
        "dueDate": due_date,
        "isQuotation": is_quotation,
        "clientName": client_name,
        "clientRNC": client_rnc,
        "clientContact": client_contact,
        "clientEmail": client_email,
        "clientPhone": client_phone,
        "clientAddress": client_address,
        "currency": currency,
        "paymentMethod": payment_method,
        "paymentType": payment_type,
        "items": calcs["items"],
        "subtotal": calcs["subtotal"],
        "totalITBIS": calcs["total_itbis"],
        "totalISCEspecifico": calcs["total_isc_especifico"],
        "totalISCAdValorem": calcs["total_isc_advalorem"],
        "totalOtrosImpuestos": calcs["total_otros_impuestos"],
        "discountAmount": calcs["global_discount"],
        "retainedISR": calcs["retained_isr"],
        "retainedITBIS": calcs["retained_itbis"],
        "total": calcs["total"],
        "netPayable": calcs["net_payable"],
        "notes": notes,
        "comentario": comentario,
        "footer": footer,
        "status": "Borrador",
        "encf": "",
        "xmlSignature": "",
        "emisionMode": "API"
    }

    if WEASYPRINT_AVAILABLE:
        try:
            rendered_html = render_template(
                'invoices/pdf.html',
                invoice=invoice,
                company=company,
                branch=branch,
                auto_print=False,
                qr_base64=None,
                fecha_firma_str=None,
                sandbox=sandbox
            )
            pdf_bytes = WeasyprintHTML(string=rendered_html, base_url=request.host_url).write_pdf(**pdf_write_options())
            response = make_response(pdf_bytes)
            response.headers['Content-Type'] = 'application/pdf'
            response.headers['Content-Disposition'] = 'inline; filename="preview.pdf"'
            return response
        except Exception as e:
            print(f"⚠️ Error al generar preview de PDF con WeasyPrint: {e}")

    rendered_html = render_template(
        'invoices/pdf.html',
        invoice=invoice,
        company=company,
        branch=branch,
        auto_print=True,
        qr_base64=None,
        fecha_firma_str=None,
        sandbox=sandbox
    )
    response = make_response(rendered_html)
    response.headers['Content-Type'] = 'text/html; charset=utf-8'
    return response

@web_invoices_bp.route('/invoices/<invoice_id>/xml')
def invoice_xml_download(invoice_id):
    """Descarga el XML firmado de la factura electrónica (e-CF)."""
    if 'user' not in session: return "No autorizado", 401
    if not check_permission('canInvoice'):
        return "Acceso denegado: requiere permiso de facturación", 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        return "Factura no encontrada", 404

    from app.services.audit_service import AuditService, ACTION_EXPORT, MODULE_FACTURAS
    AuditService.log_from_request(
        owner_uid=owner_uid,
        action=ACTION_EXPORT,
        module=MODULE_FACTURAS,
        entity_id=invoice_id,
        entity_label=f"XML Descargado: {invoice.get('invoiceNumber', '')}",
        user_session=session.get('user', {}),
        sandbox=sandbox
    )

    xml_content = invoice.get('xmlContent') or ''
    
    # Si no tiene el contenido del XML guardado, lo construimos y firmamos dinámicamente 
    # utilizando el perfil de la compañía para que siempre se descargue un XML válido
    if not xml_content or not (xml_content.strip().startswith('<?xml') or xml_content.strip().startswith('<ECF') or xml_content.strip().startswith('<eCF')):
        try:
            from app.services.dgii_xml_builder import DgiiXmlBuilder
            from app.services.dgii_signer import DgiiSigner
            company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
            raw_xml = DgiiXmlBuilder.build_invoice_xml(company, invoice)
            signed_xml_bytes = DgiiSigner.sign_xml(raw_xml, company)
            xml_content = signed_xml_bytes.decode('utf-8')
        except Exception as e:
            # Fallback secundario
            xml_content = invoice.get('xmlContent') or invoice.get('xmlSignature') or ''
            if not xml_content:
                return f"No se pudo generar el XML de comprobante: {str(e)}", 500

    if not xml_content:
        return "No hay XML disponible para este comprobante", 404
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    rnc_emisor = company.get("companyRNC", "").replace("-", "").strip()
    inv_num = invoice.get('invoiceNumber', invoice_id).replace('/', '-').replace(' ', '_')

    response = make_response(xml_content)
    response.headers['Content-Type'] = 'application/xml; charset=utf-8'
    response.headers['Content-Disposition'] = f'attachment; filename="{rnc_emisor}{inv_num}.xml"'
    return response


@web_invoices_bp.route('/expenses/<expense_id>/xml')
def expense_xml_download(expense_id):
    if 'user' not in session: return "No autorizado", 401
    if not check_permission('canExpenses'):
        return "Acceso denegado: requiere permiso de gastos", 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    expense = DatabaseService.get_expense(owner_uid, expense_id, company_id=company_id, sandbox=sandbox)
    if not expense:
        return "Gasto no encontrado", 404

    xml_content = expense.get('xmlContent') or ''

    if not xml_content or not (xml_content.strip().startswith('<?xml') or xml_content.strip().startswith('<ECF')):
        try:
            from app.services.dgii_xml_builder import DgiiXmlBuilder
            from app.services.dgii_signer import DgiiSigner
            company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
            ecf_full_type = "Comprobante de Compras (E41)" if expense.get("ecfType") == "E41" else "Gastos Menores (E43)"
            invoice_payload = _build_expense_ecf_payload(expense, ecf_full_type)
            raw_xml = DgiiXmlBuilder.build_invoice_xml(company, invoice_payload)
            signed_xml_bytes = DgiiSigner.sign_xml(raw_xml, company)
            xml_content = signed_xml_bytes.decode('utf-8')
        except Exception as e:
            xml_content = expense.get('xmlContent') or expense.get('xmlSignature') or ''
            if not xml_content:
                return f"No se pudo generar el XML: {str(e)}", 500

    if not xml_content:
        return "No hay XML disponible para este comprobante", 404

    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    rnc_emisor = company.get("companyRNC", "").replace("-", "").strip()
    encf = expense.get('encf') or expense.get('ncf') or expense_id
    inv_num = encf.replace('/', '-').replace(' ', '_')

    response = make_response(xml_content)
    response.headers['Content-Type'] = 'application/xml; charset=utf-8'
    response.headers['Content-Disposition'] = f'attachment; filename="{rnc_emisor}{inv_num}.xml"'
    return response

@web_invoices_bp.route('/expenses/<expense_id>/pdf')
def expense_pdf_download(expense_id):
    if 'user' not in session: return "No autorizado", 401
    if not check_permission('canExpenses'):
        return "Acceso denegado: requiere permiso de gastos", 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    expense = DatabaseService.get_expense(owner_uid, expense_id, company_id=company_id, sandbox=sandbox)
    if not expense:
        return "Gasto no encontrado", 404

    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    encf = expense.get('encf') or expense.get('ncf') or expense_id
    inv_num = encf.replace('/', '-').replace(' ', '_')

    import io
    import base64
    import qrcode
    import urllib.parse
    from datetime import datetime

    qr_url = expense.get("qrCodeURL")
    fecha_firma_str = ""
    if expense.get("encf"):
        try:
            from app.services.dgii_cert_service import DgiiCertService
            qr_url = DgiiCertService.qr_reparado_con_disco(company, expense, company_id) \
                or expense.get("qrCodeURL")
        except Exception:
            pass
        xml_content = expense.get("xmlContent") or ""
        if not xml_content:
            # Certificación paso 4: los gastos emitidos en las corridas no
            # guardan xmlContent en Firestore; recuperarlo del XML firmado en
            # disco para extraer la FechaHoraFirma real.
            try:
                from app.services.dgii_cert_service import DgiiCertService
                rnc = str(company.get("companyRNC", "")).replace("-", "").strip()
                xml_content = DgiiCertService.find_case_xml_on_disk(
                    company_id, rnc, expense.get("encf", ""))
            except Exception:
                pass
        if xml_content:
            try:
                from app.services.dgii_signer import DgiiSigner
                fhf_real = DgiiSigner.extract_fecha_hora_firma(xml_content)
                if fhf_real:
                    fecha_firma_str = fhf_real
            except Exception:
                pass
        if not fecha_firma_str:
            try:
                fecha_emision_dt = datetime.strptime(expense.get("date", "")[:10], "%Y-%m-%d")
                fecha_firma_str = fecha_emision_dt.strftime("%d-%m-%Y") + " 12:00:00"
            except Exception:
                pass
        if not qr_url:
            codigo_seg = expense.get("xmlSignature", "")[:6]
            try:
                qr_payload = {
                    "encf": expense.get("encf"),
                    "ecfType": expense.get("ecfType", ""),
                    "total": float(expense.get("amount", 0.0) or 0.0),
                    "clientRNC": expense.get("rncEmisor", ""),
                    "date": expense.get("date", ""),
                    "fechaHoraFirma": fecha_firma_str,
                    "xmlContent": xml_content,
                }
                qr_url = DgiiDirectService.build_qr_url(company, qr_payload, codigo_seg) or qr_url
            except Exception:
                pass
        # Persistir la auto-reparación para que futuras descargas/PDFs la usen.
        if qr_url and (qr_url != expense.get("qrCodeURL") or (xml_content and not expense.get("xmlContent"))):
            try:
                expense["qrCodeURL"] = qr_url
                if xml_content:
                    expense["xmlContent"] = xml_content
                DatabaseService.save_expense(owner_uid, expense_id, expense,
                                             company_id=company_id, sandbox=sandbox)
            except Exception:
                pass

    if not qr_url:
        qr_url = "https://dgii.gov.do/validaecf"

    qr = qrcode.QRCode(version=1, box_size=10, border=0)
    qr.add_data(qr_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    stream = io.BytesIO()
    img.save(stream, format="PNG")
    qr_base64 = base64.b64encode(stream.getvalue()).decode('utf-8')

    branches = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=sandbox)
    branch = next((b for b in branches if b['id'] == expense.get("branchId")), None)
    if not branch and branches:
        branch = branches[0]

    if WEASYPRINT_AVAILABLE:
        rendered_html = render_template('expenses/pdf.html', expense=expense, company=company, branch=branch, auto_print=False, qr_base64=qr_base64, fecha_firma_str=fecha_firma_str, sandbox=sandbox)
        pdf_bytes = WeasyprintHTML(string=rendered_html, base_url=request.host_url).write_pdf(**pdf_write_options())
        response = make_response(pdf_bytes)
        response.headers['Content-Type'] = 'application/pdf'
        response.headers['Content-Disposition'] = f'attachment; filename="Gasto_{inv_num}.pdf"'
        return response
    else:
        rendered_html = render_template('expenses/pdf.html', expense=expense, company=company, branch=branch, auto_print=True, qr_base64=qr_base64, fecha_firma_str=fecha_firma_str, sandbox=sandbox)
        response = make_response(rendered_html)
        response.headers['Content-Type'] = 'text/html; charset=utf-8'
        return response

@web_invoices_bp.route('/invoices/<invoice_id>/void', methods=['POST'])
def void_invoice_route(invoice_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Anular Comprobante", required_permission="canInvoice"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    user = session['user']

    from app.utils.decorators import check_sod as check_sod_func
    sod_ok, sod_msg = check_sod_func(owner_uid, user.get('uid', ''), 'canVoidInvoice', invoice_id, 'invoice')
    if not sod_ok:
        flash(sod_msg, 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Factura no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_invoices'))
        
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    
    cancellation_type = request.form.get("cancellation_type", "04").strip()
    cancellation_reason = request.form.get("cancellation_reason", "").strip()

    CANCELLATION_TYPE_LABELS = {
        "01": "Deterioro de Factura Pre-Impresa",
        "02": "Errores de Impresión (Factura Pre-Impresa)",
        "03": "Impresión Defectuosa",
        "04": "Corrección de la Información",
        "05": "Cambio de Productos",
        "06": "Devolución de Productos",
        "07": "Omisión de Productos",
        "08": "Errores en Secuencias de NCF",
        "09": "Por Cese de Operaciones",
        "10": "Pérdida O Hurto De Talonario(S)",
    }
    if cancellation_type not in CANCELLATION_TYPE_LABELS:
        cancellation_type = "04"
    cancellation_label = CANCELLATION_TYPE_LABELS.get(cancellation_type, "Corrección de la Información")

    if not cancellation_reason:
        cancellation_reason = cancellation_label

    # Intentar enviar anulación a DGII
    if invoice.get("encf"):
        canc_dict = {
            "series": invoice["encf"][:3],
            "startSequence": int(invoice["encf"][3:]),
            "endSequence": int(invoice["encf"][3:]),
            "reason": cancellation_reason
        }
        res = EcfEmissionService.emit_cancellation(company, canc_dict, sandbox=sandbox)
        if res.get("success"):
            before_invoice = invoice.copy()
            invoice["status"] = "Anulada"
            invoice["cancellationType"] = cancellation_type
            invoice["cancellationReason"] = cancellation_reason
            invoice["cancelledAt"] = datetime.now(timezone.utc).isoformat()
            DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)

            # Generar asiento contable reverso automático
            try:
                from app.services.accounting_service import AccountingService
                rev_entry = AccountingService.auto_reverse_invoice_entry(
                    owner_uid, before_invoice, company_id=company_id,
                    reason="Anulación de comprobante DGII",
                    user_id=session.get('user', {}).get('uid', 'system'),
                    sandbox=sandbox
                )
                if rev_entry:
                    flash(f'✅ Asiento reverso {rev_entry["number"]} generado.', 'info')
                else:
                    import logging
                    logging.getLogger(__name__).warning(f"No se generó reverso contable para {before_invoice.get('invoiceNumber')}")
            except Exception as e:
                import logging
                logging.getLogger(__name__).error(f"Error al generar reverso contable: {e}")
                flash('⚠️ No se pudo generar el asiento contable reverso. Revise el diario manualmente.', 'warning')

            # Revertir pagos y saldos bancarios
            try:
                payments = DatabaseService.get_invoice_payments(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
                for payment in payments:
                    p_amount = float(payment.get("amount", 0))
                    bank_id = payment.get("bankAccountId", "")
                    if bank_id and p_amount > 0:
                        bank_acc = DatabaseService.get_bank_account(owner_uid, bank_id, company_id=company_id, sandbox=sandbox)
                        if bank_acc:
                            new_balance = max(0, bank_acc.get("currentBalance", 0) - p_amount)
                            DatabaseService.save_bank_account(owner_uid, bank_id, {
                                **bank_acc,
                                "currentBalance": new_balance
                            }, company_id=company_id, sandbox=sandbox)
                    payment["status"] = "reversed"
                    payment["reversedAt"] = datetime.now(timezone.utc).isoformat()
                if payments:
                    invoice["payments"] = payments
            except Exception as rev_err:
                import logging
                logging.getLogger(__name__).error(f"Error al revertir pagos: {rev_err}")

            from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_FACTURAS
            AuditService.log_from_request(
                owner_uid=owner_uid,
                action=ACTION_UPDATE,
                module=MODULE_FACTURAS,
                entity_id=invoice_id,
                entity_label=f"Comprobante anulado y reportado a DGII: {invoice['invoiceNumber']}",
                user_session=session.get('user', {}),
                before=before_invoice,
                after=invoice,
                sandbox=sandbox
            )

            from app.utils.decorators import record_sod_from_session
            record_sod_from_session('canVoidInvoice', invoice_id, 'invoice')

            # Registrar anulación local
            cancellation_code = res.get("cancellationCode", f"CAN-{uuid.uuid4().hex[:8].upper()}")
            DatabaseService.save_cancellation(owner_uid, str(uuid.uuid4()), {
                "series": canc_dict["series"],
                "startSequence": canc_dict["startSequence"],
                "endSequence": canc_dict["endSequence"],
                "reason": canc_dict["reason"],
                "status": "Aceptado",
                "cancellationCode": cancellation_code,
                "responseMessage": res.get("message", "")
            }, company_id=company_id, sandbox=sandbox)
            
            flash(f"Comprobante anulado y reportado a la DGII. Código: {cancellation_code}", "success")
        else:
            flash(f"Fallo al anular comprobante en la API: {res.get('message')}", "error")
    else:
        before_invoice = invoice.copy()
        invoice["status"] = "Anulada"
        invoice["cancellationType"] = cancellation_type
        invoice["cancellationReason"] = cancellation_reason
        invoice["cancelledAt"] = datetime.now(timezone.utc).isoformat()
        DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)

        # Generar asiento contable reverso para borradores si fueron emitidos previamente
        if before_invoice.get("status") not in ("Borrador", "Rechazada", "Pagado pero no emitido"):
            try:
                from app.services.accounting_service import AccountingService
                rev_entry = AccountingService.auto_reverse_invoice_entry(
                    owner_uid, before_invoice, company_id=company_id,
                    reason="Anulación manual",
                    user_id=session.get('user', {}).get('uid', 'system'),
                    sandbox=sandbox
                )
                if rev_entry:
                    flash(f'✅ Asiento reverso {rev_entry["number"]} generado.', 'info')
            except Exception as e:
                import logging
                logging.getLogger(__name__).error(f"Error al generar reverso contable: {e}")

        from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_FACTURAS
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action=ACTION_UPDATE,
            module=MODULE_FACTURAS,
            entity_id=invoice_id,
            entity_label=f"Borrador de factura anulado: {invoice['invoiceNumber']}",
            user_session=session.get('user', {}),
            before=before_invoice,
            after=invoice,
            sandbox=sandbox
        )
        flash('Borrador de factura anulado correctamente.', 'success')
        
    return redirect(url_for('web_invoices.list_invoices'))


@web_invoices_bp.route('/invoices/<invoice_id>/delete', methods=['POST'])
def delete_invoice_route(invoice_id):
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Eliminar Documento", required_permission="canInvoice"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Documento no encontrado.', 'error')
        return redirect(url_for('web_invoices.list_invoices'))

    if invoice.get('status') not in ['Borrador', 'Rechazada', 'Pagado pero no emitido'] and not invoice.get('isQuotation'):
        flash('Solo se pueden eliminar documentos en Borrador o Rechazados.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    before_invoice = invoice.copy()
    DatabaseService.delete_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)

    from app.services.audit_service import AuditService, ACTION_DELETE, MODULE_FACTURAS, MODULE_COTIZACIONES
    audit_module = MODULE_COTIZACIONES if invoice.get('isQuotation') else MODULE_FACTURAS
    entity_label = f"Cotización eliminada: {invoice.get('invoiceNumber', 'N/A')}" if invoice.get('isQuotation') else f"Factura eliminada: {invoice.get('invoiceNumber', 'N/A')}"
    AuditService.log_from_request(
        owner_uid=owner_uid, action=ACTION_DELETE, module=audit_module,
        entity_id=invoice_id, entity_label=entity_label,
        user_session=session.get('user', {}),
        before=before_invoice, sandbox=sandbox
    )

    flash('Documento eliminado.', 'success')
    return redirect(url_for('web_invoices.list_invoices'))


@web_invoices_bp.route('/api/invoices/sync-contingency', methods=['POST'])
def sync_contingency_invoices():
    """
    Sincroniza las facturas emitidas en Modo Contingencia (FALLBACK) con la DGII.
    Busca todas las facturas con isSyncedWithDGII=False y emisionMode=FALLBACK
    e intenta reenviarlas al servicio DGII Direct una vez restablecida la conexión.
    Este endpoint puede ser llamado manualmente desde el Dashboard o por un Cron Job.
    """
    if 'user' not in session:
        return jsonify({"error": "No autorizado"}), 401
    if not check_permission('canInvoice'):
        return jsonify({"error": "Permiso insuficiente"}), 403

    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)

    invoices = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    pending = [
        inv for inv in invoices
        if inv.get('emisionMode') == 'FALLBACK' and not inv.get('isSyncedWithDGII', True)
        and inv.get('status') in ['Emitida', 'Cobrada', 'Pendiente DGII']
    ]

    synced_count = 0
    failed_count = 0
    results = []

    for inv in pending:
        inv_id = inv['id']
        try:
            # Re-emitir a DGII Direct con el mismo encf ya asignado
            full_inv = DatabaseService.get_invoice(owner_uid, inv_id, company_id=company_id, sandbox=sandbox)
            target_invoice = full_inv or inv
            res = EcfEmissionService.emit_electronic_comprobante(company, target_invoice, sandbox=sandbox)
            if res.get("success") and res.get("mode") in ("API", "RFCE_API"):
                target_invoice["isSyncedWithDGII"] = True
                target_invoice["emisionMode"] = "API"
                target_invoice["dgiiStatus"] = res.get("dgiiStatus") or "ACCEPTED"
                target_invoice["xmlSignature"] = res.get("xmlSignature", target_invoice.get("xmlSignature", ""))
                target_invoice["qrCodeURL"] = res.get("qrCodeURL", target_invoice.get("qrCodeURL", ""))
                target_invoice["trackId"] = res.get("trackId") or res.get("track_id") or res.get("TrackId") or target_invoice.get("trackId", "")
                target_invoice["codigoSeguridad"] = res.get("codigoSeguridad") or target_invoice.get("codigoSeguridad", "")
                target_invoice["contingencyEmittedAt"] = None
                if float(target_invoice.get("totalPaid", 0.0)) >= float(target_invoice.get("netPayable", target_invoice.get("total", 0.0))) and float(target_invoice.get("totalPaid", 0.0)) > 0:
                    target_invoice["status"] = "Cobrada"
                elif target_invoice.get("status") == "Pendiente DGII":
                    target_invoice["status"] = "Emitida"
                DatabaseService.save_invoice(owner_uid, inv_id, target_invoice, company_id=company_id, sandbox=sandbox)

                # Registrar en Log de Auditoría que pasó de FALLBACK a sincronizado
                logs = DatabaseService.get_sequence_logs(owner_uid, company_id=company_id, sandbox=sandbox)
                log = next((l for l in logs if l.get("encf") == target_invoice.get("encf")), None)
                if log:
                    cuadratura = DGIIService.check_tolerancia_cuadratura(target_invoice.get("items", []), target_invoice.get("total", 0))
                    estado_dgii = "ACCEPTED" if cuadratura["within_tolerance"] else "ACCEPTED_CONDITIONAL"
                    DatabaseService.update_sequence_log(owner_uid, log["id"], {
                        "estado": estado_dgii,
                        "motivo": f"Regularizado por Sincronización Post-Contingencia. Firma: {res['xmlSignature'][:12] if res.get('xmlSignature') else 'N/A'}",
                        "xmlEnviado": json.dumps(res.get("requestPayload"), indent=2) if res.get("requestPayload") else "",
                        "respuestaDGII": json.dumps(res.get("responseBody"), indent=2) if res.get("responseBody") else ""
                    }, company_id=company_id, sandbox=sandbox)

                if target_invoice.get("isConsolidado") and target_invoice.get("consolidatedInvoiceIds"):
                    pending_children = []
                    for child_id in target_invoice.get("consolidatedInvoiceIds", []):
                        child_inv = DatabaseService.get_invoice(owner_uid, child_id, company_id=company_id, sandbox=sandbox)
                        if child_inv:
                            pending_children.append(child_inv)
                    if pending_children:
                        DatabaseService.mark_invoices_consolidated(
                            owner_uid,
                            target_invoice.get("consolidatedInvoiceIds", []),
                            target_invoice.get("encf", ""),
                            target_invoice.get("invoiceNumber", ""), company_id=company_id,
                            pending_invoices=pending_children,
                            is_synced=True,
                            dgii_status=target_invoice.get("dgiiStatus") or "ACCEPTED",
                            emision_mode=target_invoice.get("emisionMode") or "API",
                            sandbox=sandbox
                        )

                synced_count += 1
                try:
                    target_invoice["id"] = inv_id
                    auto_notify_invoice_if_accepted(owner_uid, target_invoice, company_id=company_id, sandbox=sandbox)
                except Exception as auto_e:
                    print(f"⚠️ Error auto enviando email post-sync batch factura {inv_id}: {auto_e}")
                results.append({"encf": target_invoice.get("encf"), "status": "synced"})
            else:
                failed_count += 1
                results.append({"encf": target_invoice.get("encf"), "status": "still_offline", "mode": res.get("mode")})
        except Exception as e:
            failed_count += 1
            results.append({"encf": inv.get("encf"), "status": "error", "message": str(e)})

    return jsonify({
        "success": True,
        "total_pending": len(pending),
        "synced": synced_count,
        "failed": failed_count,
        "results": results
    })

@web_invoices_bp.route('/invoices/<invoice_id>/sync', methods=['POST'])
def sync_single_invoice_route(invoice_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canInvoice'):
        return render_template('auth/restricted.html', feature_name="Sincronizar Comprobante", required_permission="canInvoice"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Factura no encontrada.', 'error')
        return redirect(url_for('web_invoices.list_invoices'))
        
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    
    try:
        # Factura emitida en modo API cuyo estado DGII quedó PENDING:
        # consultar el resultado final en vez de re-emitir (evita duplicar eNCF).
        if invoice.get("emisionMode") == "API" and invoice.get("dgiiStatus") == "PENDING":
            from app.services.contingency_sync_service import ContingencySyncService
            track_id = invoice.get("trackId") or invoice.get("track_id") or ""
            if not track_id and invoice.get("encf"):
                # Intentar auto-recuperar trackId ante la DGII vía RNC + eNCF
                rnc_emisor = (company or {}).get("companyRNC") or (company or {}).get("rnc") or (company or {}).get("rncNumber") or ""
                rnc_emisor = str(rnc_emisor).replace("-", "").strip()
                if rnc_emisor:
                    t_res = DgiiDirectService.consultar_trackids(company, rnc_emisor, invoice.get("encf"), sandbox=sandbox)
                    if t_res.get("success") and t_res.get("trackIds"):
                        track_id = str(t_res["trackIds"][-1])
                        invoice["trackId"] = track_id
                        DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)

            if not track_id:
                flash('Este comprobante no tiene trackId para consultar su estado.', 'warning')
                return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
            res = DgiiDirectService.check_status(company, track_id, sandbox=sandbox)
            outcome = ContingencySyncService._apply_status_resolution(
                owner_uid, invoice_id, invoice, res, sandbox=sandbox, company_id=company_id
            )
            if outcome == "accepted":
                flash(f"¡Factura {invoice.get('invoiceNumber')} sincronizada: la DGII confirmó el comprobante! e-NCF: {invoice.get('encf')}", 'success')
                if invoice.get("emailNotified"):
                    flash("📧 Factura enviada automáticamente al cliente por correo.", "info")
            elif outcome == "rejected":
                flash(f"La DGII rechazó el comprobante {invoice.get('encf')}: {invoice.get('dgiiError', 'Rechazado')}", 'error')
            else:
                flash('El comprobante sigue PENDING en la DGII. Intente nuevamente más tarde.', 'warning')
            return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

        res = EcfEmissionService.emit_electronic_comprobante(company, invoice, sandbox=sandbox)
        if res.get("success") and res.get("mode") in ("API", "RFCE_API"):
            invoice["isSyncedWithDGII"] = True
            invoice["emisionMode"] = "API"
            invoice["dgiiStatus"] = res.get("dgiiStatus") or "ACCEPTED"
            invoice["xmlSignature"] = res.get("xmlSignature", invoice.get("xmlSignature", ""))
            invoice["qrCodeURL"] = res.get("qrCodeURL", invoice.get("qrCodeURL", ""))
            invoice["trackId"] = res.get("trackId") or res.get("track_id") or res.get("TrackId") or invoice.get("trackId", "")
            invoice["codigoSeguridad"] = res.get("codigoSeguridad") or invoice.get("codigoSeguridad", "")
            invoice["contingencyEmittedAt"] = None
            if res.get("pdfUrl"): invoice["firebasePDFURL"] = res["pdfUrl"]
            if res.get("xmlUrl"): invoice["firebaseXMLURL"] = res["xmlUrl"]
            if float(invoice.get("totalPaid", 0.0)) >= float(invoice.get("netPayable", invoice.get("total", 0.0))) and float(invoice.get("totalPaid", 0.0)) > 0:
                invoice["status"] = "Cobrada"
            elif invoice.get("status") == "Pendiente DGII":
                invoice["status"] = "Emitida"
            
            DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)

            if invoice.get("isConsolidado") and invoice.get("consolidatedInvoiceIds"):
                pending_children = []
                for child_id in invoice.get("consolidatedInvoiceIds", []):
                    child_inv = DatabaseService.get_invoice(owner_uid, child_id, company_id=company_id, sandbox=sandbox)
                    if child_inv:
                        pending_children.append(child_inv)
                if pending_children:
                    DatabaseService.mark_invoices_consolidated(
                        owner_uid,
                        invoice.get("consolidatedInvoiceIds", []),
                        invoice.get("encf", ""),
                        invoice.get("invoiceNumber", ""), company_id=company_id,
                        pending_invoices=pending_children,
                        is_synced=True,
                        dgii_status=invoice.get("dgiiStatus") or "ACCEPTED",
                        emision_mode=invoice.get("emisionMode") or "API",
                        sandbox=sandbox
                    )
            
            # Registrar en Log de Auditoría
            logs = DatabaseService.get_sequence_logs(owner_uid, company_id=company_id, sandbox=sandbox)
            log = next((l for l in logs if l.get("encf") == invoice.get("encf")), None)
            if log:
                cuadratura = DGIIService.check_tolerancia_cuadratura(invoice.get("items", []), invoice.get("total", 0))
                estado_dgii = "ACCEPTED" if cuadratura["within_tolerance"] else "ACCEPTED_CONDITIONAL"
                DatabaseService.update_sequence_log(owner_uid, log["id"], {
                    "estado": estado_dgii,
                    "motivo": f"Regularizado por Sincronización Manual. Firma: {res['xmlSignature'][:12] if res.get('xmlSignature') else 'N/A'}",
                    "xmlEnviado": json.dumps(res.get("requestPayload"), indent=2) if res.get("requestPayload") else "",
                    "respuestaDGII": json.dumps(res.get("responseBody"), indent=2) if res.get("responseBody") else ""
                }, company_id=company_id, sandbox=sandbox)
                
            flash(f"¡Factura {invoice.get('invoiceNumber')} sincronizada con la DGII exitosamente! e-NCF: {invoice.get('encf')}", 'success')
            auto_ok, auto_msg = auto_notify_invoice_if_accepted(owner_uid, invoice, company_id=company_id, sandbox=sandbox)
            if auto_ok:
                flash("📧 Factura enviada automáticamente al cliente por correo.", "info")
        else:
            if str(res.get("dgiiStatus") or "").upper() in ("REJECTED", "RECHAZADO"):
                invoice["isSyncedWithDGII"] = False
                invoice["dgiiStatus"] = "REJECTED"
                invoice["status"] = "Rechazado DGII"
                invoice["emisionMode"] = "API"
                invoice["dgiiError"] = str(res.get("error") or res.get("message") or "DGII rechazó el comprobante")[:200]
                invoice["inventoryStatus"] = "RELEASED"
                invoice["accountingStatus"] = "NOT_APPLIED"
                DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)
                flash(f"DGII rechazó el comprobante: {invoice['dgiiError']}", 'error')
            else:
                flash(f"No se pudo sincronizar: {res.get('message') or 'Sigue en modalidad de contingencia (sin conexión a DGII).'}", 'warning')
    except Exception as e:
        flash(f"Error durante la sincronización: {str(e)}", 'error')
        
    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

# =========================================================================
# CONTROL DE GASTOS Y RENTABILIDAD
# =========================================================================
@web_invoices_bp.route('/expenses')
def list_expenses():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canExpenses'):
        return render_template('auth/restricted.html', feature_name="Control de Gastos", required_permission="canExpenses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    expenses = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    invoices = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    
    # Calcular márgenes y enriquecer con números de facturas
    for exp in expenses:
        inv_id = exp.get("associatedInvoiceId")
        if inv_id:
            inv = next((i for i in invoices if i["id"] == inv_id), None)
            if inv:
                exp["invoice_number"] = inv["invoiceNumber"]
                exp["invoice_total"] = inv["total"]
                
                # Tarjeta de Rentabilidad por Factura/Proyecto:
                # Margen Neto % = ((Ingreso - Costo Gasto) / Ingreso) * 100
                if inv["total"] > 0:
                    exp["margin_pct"] = ((inv["total"] - exp["amount"]) / inv["total"]) * 100
                else:
                    exp["margin_pct"] = 0.0

    # Filtros
    category_filter = request.args.get('category', '').strip()
    start_date = request.args.get('start_date', '').strip()
    end_date = request.args.get('end_date', '').strip()
    search_query = request.args.get('search', '').strip().lower()
    tab = request.args.get('tab', 'all').strip()
    
    filtered_expenses = []
    for exp in expenses:
        if category_filter and exp.get('category') != category_filter:
            continue
        if start_date and exp.get('date', '')[:10] < start_date:
            continue
        if end_date and exp.get('date', '')[:10] > end_date:
            continue
        if search_query:
            concept = exp.get('concept', '').lower()
            ncf = exp.get('ncf', '').lower()
            rnc = exp.get('rncEmisor', '').lower()
            provider = exp.get('providerName', '').lower()
            if search_query not in concept and search_query not in ncf and search_query not in rnc and search_query not in provider:
                continue
        if tab == 'recurring' and not exp.get('isRecurring'):
            continue
        if tab == 'minor' and exp.get('ecfType') != 'E43':
            continue
        filtered_expenses.append(exp)

    # Exportar a CSV si se solicita
    if request.args.get('export') == 'csv':
        import csv
        import io
        output = io.StringIO()
        writer = csv.writer(output, quoting=csv.QUOTE_ALL)
        writer.writerow(["Fecha", "Concepto", "Categoría", "NCF", "RNC Emisor", "Proveedor", "Monto Total (RD$)", "ITBIS (RD$)", "Factura Imputada", "Recurrente", "Estatus Aprobación"])
        for exp in filtered_expenses:
            writer.writerow([
                exp.get("date", "")[:10],
                exp.get("concept", ""),
                exp.get("category", ""),
                exp.get("ncf", ""),
                exp.get("rncEmisor", ""),
                exp.get("providerName", ""),
                f"{exp.get('amount', 0.0):.2f}",
                f"{exp.get('itbisAmount', 0.0):.2f}",
                exp.get("invoice_number", ""),
                "Sí" if exp.get("isRecurring") else "No",
                exp.get("approvalStatus", "")
            ])
            
        dest = io.BytesIO()
        dest.write(b'\xef\xbb\xbf')  # UTF-8 BOM
        dest.write(output.getvalue().encode('utf-8'))
        dest.seek(0)
        
        filename = f"reporte_gastos_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.csv"
        return send_file(
            dest,
            mimetype="text/csv",
            as_attachment=True,
            download_name=filename
        )
                    
    total_items = len(filtered_expenses)
    try:
        page = int(request.args.get('page', 1))
    except ValueError:
        page = 1
    per_page = request.args.get('per_page', '10').strip()
    if per_page == 'all':
        per_page_val = max(1, total_items)
    else:
        try:
            per_page_val = int(per_page)
            if per_page_val not in [10, 25, 50, 100]:
                per_page_val = 10
        except ValueError:
            per_page_val = 10
    total_pages = max(1, (total_items + per_page_val - 1) // per_page_val)
    if page < 1: page = 1
    if page > total_pages: page = total_pages
    start_idx = (page - 1) * per_page_val
    end_idx = start_idx + per_page_val
    paginated = filtered_expenses[start_idx:end_idx]
    start_count = ((page - 1) * per_page_val) + 1 if total_items > 0 else 0
    end_count = min(page * per_page_val, total_items)

    return render_template(
        'expenses/list.html', 
        active_page='expenses', 
        expenses=paginated,
        page=page,
        total_pages=total_pages,
        total_items=total_items,
        pages_range=range(1, total_pages + 1),
        has_prev=page > 1,
        has_next=page < total_pages,
        start_count=start_count,
        end_count=end_count,
        category_filter=category_filter,
        start_date=start_date,
        end_date=end_date,
        search_query=search_query,
        tab=tab
    )

@web_invoices_bp.route('/expenses/api/next-ecf', methods=['GET'])
def expense_next_ecf_api():
    """
    API: Devuelve el próximo número de e-CF disponible para un tipo dado (E41, E43, etc.)
    sin consumirlo. Útil para pre-rellenar el campo NCF en el formulario de gasto.
    Query param: ?tipo=E43
    """
    if 'user' not in session:
        return jsonify({"error": "No autenticado"}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    tipo = request.args.get('tipo', '').upper().strip()

    if not tipo:
        return jsonify({"error": "Parámetro 'tipo' requerido"}), 400

    try:
        sequences = DatabaseService.get_sequences(owner_uid, company_id=company_id, sandbox=sandbox)
        # Buscar la secuencia ACTIVA para ese tipo
        seq = next(
            (s for s in sequences
             if s.get('tipoComprobante', '').upper() == tipo
             and s.get('estado', '').upper() == 'ACTIVA'
             and not s.get('bloqueadaManualmente', False)),
            None
        )
        if not seq:
            return jsonify({"error": f"No hay una secuencia ACTIVA para {tipo}"}), 404

        ultimo = int(seq.get('ultimoConsecutivoUsado', seq.get('secuenciaInicial', 1) - 1))
        siguiente = ultimo + 1
        final = int(seq.get('secuenciaFinal', siguiente))
        disponibles = max(0, final - ultimo)

        if siguiente > final:
            return jsonify({"error": f"La secuencia de {tipo} está AGOTADA"}), 409

        encf = f"{tipo}{siguiente:010d}"
        return jsonify({
            "encf": encf,
            "tipo": tipo,
            "consecutivo": siguiente,
            "disponibles": disponibles,
            "secuenciaFinal": final
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# =========================================================================
# FUNCIONES AUXILIARES PARA EMISIÓN e-CF DE GASTOS (E41 / E43)
# =========================================================================

def _build_expense_ecf_payload(expense_dict, ecf_full_type):
    """
    Adapta un expense_dict al formato invoice_dict que espera EcfEmissionService.
    Usado para emitir E41 (Comprobante de Compras) y E43 (Gastos Menores) desde
    el módulo de gastos.
    """
    is_e43 = "E43" in ecf_full_type or "Gastos Menores" in ecf_full_type
    amount   = float(expense_dict.get("amount", 0.0))
    itbis    = float(expense_dict.get("itbisAmount", 0.0))
    if is_e43:
        itbis = 0.0
    subtotal = round(amount - itbis, 2)
    if subtotal < 0:
        subtotal = amount

    date_str = expense_dict.get("date", datetime.now(timezone.utc).isoformat())
    due_str  = expense_dict.get("dueDate") or date_str

    is_e41 = "E41" in ecf_full_type or "Compras" in ecf_full_type
    ret_isr_val = float(expense_dict.get("isrWithheld", 0.0))
    ret_isr_rate = float(expense_dict.get("retainedISR", 0.0))
    if ret_isr_val <= 0.0 and ret_isr_rate > 0.0:
        ret_isr_val = round(subtotal * ret_isr_rate, 2) if ret_isr_rate <= 1.0 else round(ret_isr_rate, 2)

    ret_itbis_val = float(expense_dict.get("itbisWithheld", 0.0))
    ret_itbis_rate = float(expense_dict.get("retainedITBIS", 0.0))
    if ret_itbis_val <= 0.0 and ret_itbis_rate > 0.0:
        ret_itbis_val = round(itbis * ret_itbis_rate, 2) if ret_itbis_rate <= 1.0 else round(ret_itbis_rate, 2)

    item_dict = {
        "id":        expense_dict.get("id", "item-gasto-1"),
        "code":      "GASTO-01",
        "name":      expense_dict.get("concept", "Gasto Operativo"),
        "type":      "Servicio",
        "quantity":  1,
        "price":     subtotal,
        "subtotal":  subtotal,
        "itbisRate": 0.0 if is_e43 else (round(itbis / subtotal, 4) if subtotal > 0 else 0.0),
        "total":     amount
    }
    if is_e41:
        item_dict["retainedISR"] = ret_isr_val
        item_dict["retainedITBIS"] = ret_itbis_val

    return {
        "id":             expense_dict.get("id", ""),
        "ecfType":        ecf_full_type,
        "encf":           expense_dict.get("encf", "PENDIENTE"),
        "date":           date_str,
        "dueDate":        due_str,
        "clientName":     expense_dict.get("providerName") or "Proveedor Genérico",
        "clientRNC":      expense_dict.get("rncEmisor", ""),
        "paymentType":    expense_dict.get("paymentType", "Contado"),
        "paymentMethod":  "Efectivo",
        "subtotal":       subtotal,
        "totalITBIS":     itbis,
        "total":          amount,
        "netPayable":     amount,
        "retainedITBIS":  ret_itbis_val,
        "retainedISR":    ret_isr_val,
        "notes":          expense_dict.get("notes", ""),
        "invoiceNumber":  expense_dict.get("ecfNumber") or expense_dict.get("ncf", ""),
        "items": [item_dict]
    }


def _build_supplier_invoice_ecf_payload(inv_data):
    """
    Adapta un supplier_invoice dict al formato invoice_dict que espera
    EcfEmissionService, con TODOS los items reales de la factura.
    Usado para emitir E41/E43/E47 desde facturas de proveedor.
    """
    amount   = float(inv_data.get("total", 0.0))
    itbis    = float(inv_data.get("itbis", 0.0))
    subtotal = float(inv_data.get("subtotal", 0.0))
    discount = float(inv_data.get("discount", 0.0))

    date_str = inv_data.get("date", "")
    due_str  = inv_data.get("dueDate") or date_str

    ecf_type_raw = inv_data.get("ecfType", "")
    ecf_type_map = {
        "E41": "Comprobante de Compras (E41)",
        "E43": "Comprobante para Gastos Menores (E43)",
        "E31": "Factura de Crédito Fiscal (E31)",
        "E32": "Factura de Consumo (E32)",
        "E47": "Pagos al Exterior (E47)",
    }
    ecf_type_full = ecf_type_map.get(ecf_type_raw, "Comprobante de Compras (E41)")
    is_e47 = "E47" in ecf_type_raw
    is_e41 = "E41" in ecf_type_raw or "Compras" in ecf_type_full

    ret_isr_rate = float(inv_data.get("retainedISR", 0.0))
    ret_itbis_rate = float(inv_data.get("retainedITBIS", 0.0))

    items = []
    for item in inv_data.get("items", []):
        unit_price    = float(item.get("unitPrice", 0.0))
        qty           = float(item.get("quantity", 0.0))
        item_subtotal = float(item.get("subtotal", 0.0))
        itbis_rate    = 0.0 if is_e47 else float(item.get("itbisRate", 0.0))
        item_data = {
            "name":      item.get("name", "Item"),
            "quantity":  qty,
            "price":     unit_price,
            "subtotal":  item_subtotal,
            "itbisRate": itbis_rate,
            "unit":      item.get("unit", "Unidad"),
            "type":      item.get("type") or ("Servicio" if item.get("accountingAccountId", "") else "producto"),
        }
        if is_e47:
            item_isr_rate = float(inv_data.get("retainedISR", 0.27))
            item_data["retainedISR"] = round(item_subtotal * item_isr_rate, 2)
        elif is_e41:
            item_data["retainedISR"] = round(item_subtotal * ret_isr_rate, 2)
            item_line_itbis = round(item_subtotal * itbis_rate, 2)
            item_data["retainedITBIS"] = round(item_line_itbis * ret_itbis_rate, 2)
        items.append(item_data)

    if not items:
        items = [{
            "name":      inv_data.get("supplierName", "Compra"),
            "quantity":  1,
            "price":     subtotal,
            "subtotal":  subtotal,
            "itbisRate": 0.0 if is_e47 else (round(itbis / subtotal, 4) if subtotal > 0 else 0.0),
            "unit":      "Unidad",
        }]
        if is_e47:
            item_isr_rate = float(inv_data.get("retainedISR", 0.27))
            items[0]["retainedISR"] = round(subtotal * item_isr_rate, 2)
        elif is_e41:
            items[0]["retainedISR"] = round(subtotal * ret_isr_rate, 2)
            items[0]["retainedITBIS"] = round(itbis * ret_itbis_rate, 2)

    payment_map = {"Contado": "Efectivo", "Crédito": "Crédito", "credito_30d": "Crédito"}
    payment_method = payment_map.get(inv_data.get("paymentType", "Contado"), "Efectivo")

    if is_e41:
        retained_isr_total = round(sum(it.get("retainedISR", 0.0) for it in items), 2)
        retained_itbis_total = round(sum(it.get("retainedITBIS", 0.0) for it in items), 2)
    elif is_e47:
        retained_isr_total = round(sum(it.get("retainedISR", 0.0) for it in items), 2)
        retained_itbis_total = 0.0
    else:
        retained_isr_total = round(subtotal * ret_isr_rate, 2)
        retained_itbis_total = round(itbis * ret_itbis_rate, 2)

    payload = {
        "id":                       inv_data.get("id", ""),
        "ecfType":                  ecf_type_full,
        "encf":                     inv_data.get("encf", "PENDIENTE"),
        "date":                     date_str,
        "dueDate":                  due_str,
        "clientRNC":                inv_data.get("supplierRnc", ""),
        "razonSocial":              inv_data.get("supplierName", "Proveedor"),
        "clientName":               inv_data.get("supplierName", "Proveedor"),
        "paymentMethod":            payment_method,
        "paymentType":              inv_data.get("paymentType", "Contado"),
        "subtotal":                 subtotal,
        "totalITBIS":               itbis,
        "total":                    amount,
        "montoExento":              amount if is_e47 else 0.0,
        "retainedITBIS":            retained_itbis_total,
        "retainedISR":              retained_isr_total,
        "items":                    items,
        "invoiceNumber":            inv_data.get("supplierInvoiceNumber", ""),
        "internalInvoiceNumber":    inv_data.get("invoiceNumber", ""),
    }

    if is_e47:
        payload.update({
            "paisDestino":  inv_data.get("paisDestino", "US"),
            "isrAsumido":   inv_data.get("isrAsumido", False),
        })

    return payload


def _update_expense_sequence_log(owner_uid, log_id, emission_res, expense_dict, sandbox):
    """
    Actualiza el log de secuencia (trazabilidad fiscal) con el resultado
    de la emisión del e-CF del gasto (E41 o E43).
    """
    try:
        if not log_id:
            return
        items = expense_dict.get("items") or [{
            "subtotal": expense_dict.get("amount", 0.0),
            "itbisAmount": expense_dict.get("itbisAmount", 0.0)
        }]
        cuadratura = DGIIService.check_tolerancia_cuadratura(items, expense_dict.get("amount", 0.0))
        estado_dgii = "ACCEPTED" if cuadratura["within_tolerance"] else "ACCEPTED_CONDITIONAL"

        sig_show = emission_res.get("xmlSignature") or emission_res.get("trackId") or "N/A"
        motivo   = f"Aprobado (Gasto e-CF). Firma/TrackID: {str(sig_show)[:16]}"
        if estado_dgii == "ACCEPTED_CONDITIONAL":
            motivo = f"Aceptado Condicional: {', '.join(cuadratura.get('warnings', []))}"
        if emission_res.get("mode") == "FALLBACK":
            estado_dgii = "CONTINGENCY"
            motivo = "Emitido en modo contingencia. Pendiente de sincronización con DGII."
        elif emission_res.get("status") == "PENDING":
            estado_dgii = "PENDING"
            motivo = "En proceso de validación por la DGII."

        DatabaseService.update_sequence_log(owner_uid, log_id, {
            "estado":       estado_dgii,
            "motivo":       motivo,
            "xmlEnviado":   json.dumps(emission_res.get("requestPayload"), indent=2) if emission_res.get("requestPayload") else "",
            "respuestaDGII": json.dumps(emission_res.get("responseBody"), indent=2) if emission_res.get("responseBody") else ""
        }, company_id=company_id, sandbox=sandbox)
    except Exception as e:
        print(f"⚠️ Error al actualizar log de secuencia para gasto e-CF: {e}")


@web_invoices_bp.route('/expenses/new', methods=['GET', 'POST'])
def new_expense_route():
    return redirect(url_for('web_invoices.payments_new_route'))
# =========================================================================
# PAGOS / GASTOS — Listado y Creación
# =========================================================================

@web_invoices_bp.route('/expenses/payments')
def payments_list():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canExpenses'):
        return render_template('auth/restricted.html', feature_name="Pagos y Gastos", required_permission="canExpenses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    expenses = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    # Filter: exclude E43 (minor) and recurring
    filtered = [e for e in expenses if e.get('ecfType') != 'E43' and not e.get('isRecurring')]

    category_filter = request.args.get('category', '').strip()
    start_date = request.args.get('start_date', '').strip()
    end_date = request.args.get('end_date', '').strip()
    search_query = request.args.get('search', '').strip().lower()

    for exp in filtered[:]:
        if category_filter and exp.get('category') != category_filter:
            filtered.remove(exp); continue
        if start_date and exp.get('date', '')[:10] < start_date:
            filtered.remove(exp); continue
        if end_date and exp.get('date', '')[:10] > end_date:
            filtered.remove(exp); continue
        if search_query:
            concept = exp.get('concept', '').lower()
            ncf = exp.get('ncf', '').lower()
            rnc = exp.get('rncEmisor', '').lower()
            provider = exp.get('providerName', '').lower()
            if search_query not in concept and search_query not in ncf and search_query not in rnc and search_query not in provider:
                filtered.remove(exp)
                continue

    total_items = len(filtered)
    try:
        page = int(request.args.get('page', 1))
    except ValueError:
        page = 1
    per_page_val = 20
    total_pages = max(1, (total_items + per_page_val - 1) // per_page_val)
    if page < 1: page = 1
    if page > total_pages: page = total_pages
    start_idx = (page - 1) * per_page_val
    paginated = filtered[start_idx:start_idx + per_page_val]
    start_count = ((page - 1) * per_page_val) + 1 if total_items > 0 else 0
    end_count = min(page * per_page_val, total_items)

    total_amount = sum(e.get('amount', 0) for e in filtered)
    paid_amount = sum(e.get('amount', 0) for e in filtered if e.get('cxpStatus') == 'Pagado')
    pending_amount = sum(e.get('amount', 0) for e in filtered if e.get('cxpStatus') == 'Pendiente')
    paid_count = sum(1 for e in filtered if e.get('cxpStatus') == 'Pagado')
    pending_count = sum(1 for e in filtered if e.get('cxpStatus') == 'Pendiente')

    return render_template(
        'expenses/payments_list.html',
        active_page='expenses_payments',
        expenses=paginated,
        page=page, total_pages=total_pages, total_items=total_items,
        has_prev=page > 1, has_next=page < total_pages,
        start_count=start_count, end_count=end_count,
        category_filter=category_filter, start_date=start_date, end_date=end_date,
        search_query=search_query,
        total_amount=total_amount, paid_amount=paid_amount, pending_amount=pending_amount,
        paid_count=paid_count, pending_count=pending_count
    )


@web_invoices_bp.route('/expenses/payments/new', methods=['GET', 'POST'])
def payments_new_route():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canExpenses'):
        return render_template('auth/restricted.html', feature_name="Nuevo Pago", required_permission="canExpenses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    if request.method == 'POST':
        expense_id = str(uuid.uuid4())
        currency = request.form.get('currency', 'DOP')
        exchange_rate = float(request.form.get('exchangeRate', 1.0)) if currency != 'DOP' else 1.0

        account_items = []
        idx = 0
        while True:
            concept = request.form.get(f'account_items[{idx}][concept]')
            if concept is None:
                break
            concept_id = request.form.get(f'account_items[{idx}][concept_id]', '')
            value = float(request.form.get(f'account_items[{idx}][value]', 0) or 0)
            tax = float(request.form.get(f'account_items[{idx}][tax]', 0) or 0)
            qty = int(request.form.get(f'account_items[{idx}][quantity]', 1) or 1)
            obs = request.form.get(f'account_items[{idx}][observations]', '')
            total = float(request.form.get(f'account_items[{idx}][total]', 0) or 0)
            account_items.append({
                'concept': concept, 'concept_id': concept_id, 'value': value, 'tax': tax,
                'quantity': qty, 'observations': obs, 'total': total
            })
            idx += 1

        total_amount = sum(item['total'] for item in account_items)
        amount = total_amount * exchange_rate

        concept_value = account_items[0]['concept'] if account_items else request.form.get('notes', '')
        if not concept_value or not concept_value.strip():
            flash('El concepto del gasto es obligatorio.', 'error')
            return redirect(url_for('web_invoices.payments_new_route'))

        payment_type = 'Contado'
        cxp_status = 'Pagado'

        expense_dict = {
            'supplierType': 'formal',
            'concept': account_items[0]['concept'] if account_items else request.form.get('notes', 'Pago'),
            'category': request.form.get('category', 'Otros Gastos'),
            'currency': currency,
            'exchangeRate': exchange_rate,
            'amountOriginal': total_amount,
            'amount': amount,
            'date': request.form['date'],
            'rncEmisor': request.form.get('rncEmisor', ''),
            'providerName': request.form.get('providerName', ''),
            'ncf': '',
            'isMinorExpense': False,
            'isSyncedWithDGII': False,
            'notes': request.form.get('notes', ''),
            'isRecurring': False,
            'itbisAmountOriginal': 0.0,
            'itbisAmount': 0.0,
            'isITBISDeductible': True,
            'isDeductible': True,
            'ecfType': request.form.get('ecfType', 'Gasto'),
            'cne': '',
            'tipoGastoDGII': '02',
            'includeIn606': request.form.get('includeIn606') == 'true',
            'paymentType': payment_type,
            'paymentMethod': request.form.get('paymentMethod', 'transferencia'),
            'cxpStatus': cxp_status,
            'cxpRemainingBalance': 0.0,
            'approvalStatus': 'Aprobado',
            'dueDate': request.form.get('date', ''),
            'bankAccountId': request.form.get('bankAccountId', ''),
            'retainedISR': float(request.form.get('retainedISRRate', 0) or 0),
            'retainedITBIS': float(request.form.get('retainedITBISRate', 0) or 0),
            'accountItems': account_items,
            'expense_type': 'payment',
            'comentario': request.form.get('comentario', ''),
            "branchId": request.form.get('branchId') or session.get('selected_branch_id') or 'default-sucursal-principal',
            "projectId": request.form.get('projectId') or session.get('selected_project_id') or None,
            "costCenterId": request.form.get('costCenterId', ''),
        }

        ocr_attachment_url = request.form.get('ocr_attachment_url', '').strip()
        ocr_attachment_json_str = request.form.get('ocr_attachment_json', '').strip()
        if ocr_attachment_url:
            import json as json_mod
            try:
                ocr_attachment = json_mod.loads(ocr_attachment_json_str) if ocr_attachment_json_str else {"url": ocr_attachment_url, "type": "factura", "name": "documento_ocr"}
            except Exception:
                ocr_attachment = {"url": ocr_attachment_url, "type": "factura", "name": "documento_ocr"}
            expense_dict['firebaseAttachmentURLs'] = [ocr_attachment_url]
            expense_dict['attachments'] = [ocr_attachment]

        try:
            DatabaseService.save_expense(owner_uid, expense_id, expense_dict, company_id=company_id, sandbox=sandbox)
        except ValueError as ve:
            flash(str(ve), 'error')
            return redirect(url_for('web_invoices.payments_new_route'))

        bank_account_id = expense_dict.get('bankAccountId')
        if bank_account_id:
            try:
                bank_acc = DatabaseService.get_bank_account(owner_uid, bank_account_id, company_id=company_id, sandbox=sandbox)
                if bank_acc:
                    new_balance = bank_acc['currentBalance'] - amount
                    DatabaseService.save_bank_account(owner_uid, bank_account_id, {
                        **bank_acc, 'currentBalance': new_balance
                    }, company_id=company_id, sandbox=sandbox)
            except Exception as e:
                print(f"Error al actualizar saldo de cuenta bancaria: {e}")

        try:
            from app.services.accounting_service import AccountingService
            AccountingService.auto_generate_expense_entry(company_id, expense_dict, sandbox=sandbox)
        except Exception as acc_err:
            from flask import current_app
            current_app.logger.error("Error al generar asiento contable del gasto: %s", acc_err)

        rnc_emisor = request.form.get('rncEmisor', '').strip()
        provider_name = request.form.get('providerName', '').strip()
        if rnc_emisor and provider_name:
            try:
                from app.services.supplier_service import SupplierService
                supplier_id, created = SupplierService.get_or_create_supplier(
                    owner_uid, rnc_emisor, provider_name, sandbox=sandbox, company_id=company_id
                )
                if created:
                    flash('Proveedor registrado automáticamente en el catálogo.', 'info')
            except Exception as supp_err:
                print(f"Error al auto-crear proveedor: {supp_err}")

        # === EMISIÓN ECF 41 (Comprobante de Compras) PARA GASTOS CON PROVEEDOR FORMAL ===
        ecf_type_raw_pay = expense_dict.get("ecfType", "")
        should_emit_41_pay = ecf_type_raw_pay in (
            "E41", "Comprobante de Compras (E41)"
        ) and bool(expense_dict.get("rncEmisor", "").strip())
        if should_emit_41_pay:
            try:
                exceeded_pay, limit_msg_pay = check_document_limit_exceeded(
                    owner_uid, company_id=company_id, sandbox=sandbox
                )
                if not exceeded_pay:
                    user_email_pay = session['user']['email']
                    encf_pay, log_id_pay = DatabaseService.consume_next_sequence(
                        owner_uid, "E41", user_email_pay, company_id=company_id, sandbox=sandbox
                    )
                    expense_dict["encf"]      = encf_pay
                    expense_dict["ecfNumber"] = encf_pay
                    expense_dict["ncf"]       = encf_pay

                    company_pay = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
                    ecf_payload_pay = _build_expense_ecf_payload(expense_dict, "Comprobante de Compras (E41)")
                    ecf_payload_pay["encf"] = encf_pay

                    res_pay = EcfEmissionService.emit_electronic_comprobante(
                        company_pay, ecf_payload_pay, sandbox=sandbox
                    )

                    if res_pay.get("success"):
                        expense_dict["encf"]             = res_pay.get("encf", encf_pay)
                        expense_dict["ecfNumber"]        = res_pay.get("encf", encf_pay)
                        expense_dict["xmlSignature"]     = res_pay.get("xmlSignature", "")
                        expense_dict["qrCodeURL"]        = res_pay.get("qrCodeURL", "")
                        expense_dict["isSyncedWithDGII"] = True
                        expense_dict["emisionMode"]      = res_pay.get("mode", "API")
                        expense_dict["trackId"]          = res_pay.get("trackId", "")
                        try:
                            from app.services.dgii_xml_builder import DgiiXmlBuilder
                            from app.services.dgii_signer import DgiiSigner
                            raw_xml_pay = DgiiXmlBuilder.build_invoice_xml(company_pay, ecf_payload_pay)
                            signed_xml_pay = DgiiSigner.sign_xml(raw_xml_pay, company_pay)
                            expense_dict["xmlContent"] = signed_xml_pay.decode('utf-8')
                        except Exception as xml_e:
                            print(f"Error al generar XML E41 en pago: {xml_e}")
                        DatabaseService.save_expense(owner_uid, expense_id, expense_dict,
                                                     company_id=company_id, sandbox=sandbox)
                        _update_expense_sequence_log(owner_uid, log_id_pay, res_pay, expense_dict, sandbox)
                        flash(f'\u2705 Pago registrado y E41 emitido ante DGII. e-NCF: {expense_dict["encf"]}', 'success')
                    else:
                        DatabaseService.save_expense(owner_uid, expense_id, expense_dict,
                                                     company_id=company_id, sandbox=sandbox)
                        flash(f'\u26a0\ufe0f Pago guardado, pero error al emitir E41: {res_pay.get("message", "Error")}', 'warning')
                elif limit_msg_pay:
                    flash(limit_msg_pay, 'warning')
                    flash('Pago registrado exitosamente.', 'success')
                else:
                    flash('Pago registrado exitosamente.', 'success')
            except Exception as e41_pay:
                print(f"\u274c Error al emitir E41 en pago: {e41_pay}")
                DatabaseService.save_expense(owner_uid, expense_id, expense_dict,
                                             company_id=company_id, sandbox=sandbox)
                flash('\u26a0\ufe0f Pago guardado, pero no se pudo emitir E41. Puede editarlo para reintentar.', 'warning')
        else:
            flash('Pago registrado exitosamente.', 'success')

        return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))

    today_str = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    bank_accounts = DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox)
    accounting_accounts = DatabaseService.get_chart_of_accounts(owner_uid, company_id=company_id)
    tax_rules = DatabaseService.get_tax_rules(owner_uid, company_id=company_id)
    itbis_general = tax_rules.get('itbis', {}).get('general', 0.18)
    itbis_reduced = tax_rules.get('itbis', {}).get('reduced', 0.16)
    selected_bid = g.get('branch_id') or session.get('selected_branch_id')
    projects = DatabaseService.get_projects(owner_uid, company_id=company_id, branch_id=selected_bid, sandbox=sandbox) if selected_bid else []
    active_project_id = session.get('selected_project_id') or ''
    cost_centers = DatabaseService.get_cost_centers(owner_uid, company_id=company_id, sandbox=sandbox)
    active_cost_centers = [cc for cc in cost_centers if cc.get('isActive', True)]
    return render_template(
        'expenses/payments_new.html',
        active_page='expenses_payments',
        today_str=today_str,
        bank_accounts=bank_accounts,
        accounting_accounts=accounting_accounts,
        itbis_general=itbis_general,
        itbis_reduced=itbis_reduced,
        projects=projects,
        active_project_id=active_project_id,
        cost_centers=active_cost_centers,
        isr_withholding_options=isr_withholding_options(tax_rules),
        itbis_withholding_options=itbis_withholding_options(tax_rules),
    )


# =========================================================================
# GASTOS MENORES (E43) — Listado y Creación
# =========================================================================

@web_invoices_bp.route('/expenses/minor')
def minor_list():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageMinorExpenses')):
        return render_template('auth/restricted.html', feature_name="Gastos Menores", required_permission="canManageMinorExpenses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    expenses = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    filtered = [e for e in expenses if e.get('ecfType') == 'E43']

    start_date = request.args.get('start_date', '').strip()
    end_date = request.args.get('end_date', '').strip()
    search_query = request.args.get('search', '').strip().lower()

    for exp in filtered[:]:
        if start_date and exp.get('date', '')[:10] < start_date:
            filtered.remove(exp); continue
        if end_date and exp.get('date', '')[:10] > end_date:
            filtered.remove(exp); continue
        if search_query:
            concept = exp.get('concept', '').lower()
            notes = exp.get('notes', '').lower()
            if search_query not in concept and search_query not in notes:
                filtered.remove(exp)
                continue

    total_items = len(filtered)
    try:
        page = int(request.args.get('page', 1))
    except ValueError:
        page = 1
    per_page_val = 20
    total_pages = max(1, (total_items + per_page_val - 1) // per_page_val)
    if page < 1: page = 1
    if page > total_pages: page = total_pages
    start_idx = (page - 1) * per_page_val
    paginated = filtered[start_idx:start_idx + per_page_val]
    start_count = ((page - 1) * per_page_val) + 1 if total_items > 0 else 0
    end_count = min(page * per_page_val, total_items)

    total_amount = sum(e.get('amount', 0) for e in filtered)
    this_month = datetime.now(timezone.utc).strftime('%Y-%m')
    this_month_expenses = [e for e in filtered if e.get('date', '')[:7] == this_month]
    this_month_amount = sum(e.get('amount', 0) for e in this_month_expenses)
    avg_amount = total_amount / total_items if total_items > 0 else 0

    return render_template(
        'expenses/minor_list.html',
        active_page='expenses_minor',
        expenses=paginated,
        page=page, total_pages=total_pages, total_items=total_items,
        has_prev=page > 1, has_next=page < total_pages,
        start_count=start_count, end_count=end_count,
        start_date=start_date, end_date=end_date, search_query=search_query,
        total_amount=total_amount,
        this_month_amount=this_month_amount, this_month_count=len(this_month_expenses),
        avg_amount=avg_amount
    )


@web_invoices_bp.route('/expenses/minor/new', methods=['GET', 'POST'])
def minor_new_route():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageMinorExpenses')):
        return render_template('auth/restricted.html', feature_name="Nuevo Gasto Menor", required_permission="canManageMinorExpenses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    if request.method == 'POST':
        expense_id = str(uuid.uuid4())
        currency = request.form.get('currency', 'DOP')
        exchange_rate = float(request.form.get('exchangeRate', 1.0)) if currency != 'DOP' else 1.0
        payment_type = request.form.get('paymentType', 'Contado')

        inv_date = request.form.get('date', '')
        today_str = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        if inv_date > today_str:
            flash('La fecha de emisión no puede ser futura.', 'error')
            return redirect(url_for('web_invoices.minor_new_route'))

        due_date = request.form.get('dueDate', '')
        if due_date and due_date < inv_date:
            flash('La fecha de vencimiento no puede ser anterior a la fecha de emisión.', 'error')
            return redirect(url_for('web_invoices.minor_new_route'))

        bank_account_id = request.form.get('bankAccountId', '')
        if payment_type == 'Contado' and not bank_account_id:
            flash('Debe seleccionar una cuenta bancaria para pagos al contado.', 'error')
            return redirect(url_for('web_invoices.minor_new_route'))

        account_items = []
        idx = 0
        subtotal = 0.0
        total_itbis = 0.0
        total_discount = 0.0
        while True:
            concept = request.form.get(f'account_items[{idx}][concept]')
            if concept is None:
                break
            concept_id = request.form.get(f'account_items[{idx}][concept_id]', '')
            value = float(request.form.get(f'account_items[{idx}][value]', 0) or 0)
            tax_raw = request.form.get(f'account_items[{idx}][tax]', '0')
            is_exento = tax_raw == 'exento'
            tax = 0.0 if is_exento else (float(tax_raw or 0))
            qty = float(request.form.get(f'account_items[{idx}][quantity]', 1) or 1)
            discount_pct = float(request.form.get(f'account_items[{idx}][discount]', 0) or 0)
            obs = request.form.get(f'account_items[{idx}][observations]', '')
            total_raw = float(request.form.get(f'account_items[{idx}][total]', 0) or 0)

            line_sub = qty * value
            line_discount = line_sub * (discount_pct / 100.0)
            line_itbis = (line_sub - line_discount) * tax
            line_total = line_sub - line_discount + line_itbis
            subtotal += line_sub
            total_discount += line_discount
            total_itbis += line_itbis

            account_items.append({
                'concept': concept, 'concept_id': concept_id, 'value': value, 'tax': tax,
                'quantity': qty, 'discount': discount_pct, 'observations': obs, 'total': round(line_total, 2)
            })
            idx += 1

        total_amount = sum(item['total'] for item in account_items)
        amount = total_amount * exchange_rate

        concept_value = account_items[0]['concept'] if account_items else request.form.get('notes', '')
        if not concept_value or not concept_value.strip():
            flash('El concepto del gasto es obligatorio.', 'error')
            return redirect(url_for('web_invoices.minor_new_route'))

        is_credit = payment_type == 'Crédito'
        provider_name = request.form.get('providerName') or request.form.get('supplierName', '')
        rnc_emisor = request.form.get('rncEmisor') or request.form.get('supplierRnc', '')

        expense_dict = {
            'supplierType': request.form.get('supplierType', 'informal'),
            'supplierId': request.form.get('supplierId', ''),
            'supplierCedula': request.form.get('supplierCedula', ''),
            'concept': account_items[0]['concept'] if account_items else request.form.get('notes', 'Gasto Menor'),
            'category': request.form.get('category', 'Comida y Restaurantes'),
            'currency': currency,
            'exchangeRate': exchange_rate,
            'amountOriginal': total_amount,
            'amount': amount,
            'subtotal': round(subtotal, 2),
            'itbis': round(total_itbis, 2),
            'discount': round(total_discount, 2),
            'date': inv_date,
            'rncEmisor': rnc_emisor,
            'providerName': provider_name,
            'ncf': '',
            'isMinorExpense': True,
            'isSyncedWithDGII': False,
            'notes': request.form.get('notes', ''),
            'isRecurring': False,
            'itbisAmountOriginal': round(total_itbis, 2),
            'itbisAmount': round(total_itbis * exchange_rate, 2),
            'isITBISDeductible': True,
            'isDeductible': True,
            'ecfType': 'E43',
            'cne': '',
            'tipoGastoDGII': request.form.get('tipoGastoDGII', '02'),
            'paymentType': payment_type,
            'paymentMethod': request.form.get('paymentMethod', 'transferencia'),
            'cxpStatus': 'Pendiente' if is_credit else 'Pagado',
            'cxpRemainingBalance': amount if is_credit else 0.0,
            'approvalStatus': 'Aprobado',
            'dueDate': due_date if is_credit else inv_date,
            'bankAccountId': bank_account_id,
            'accountItems': account_items,
            'expense_type': 'minor',
            'comentario': request.form.get('comentario', ''),
            'retainedISR': float(request.form.get('retainedISRRate', 0.0) or 0.0),
            'retainedITBIS': float(request.form.get('retainedITBISRate', 0.0) or 0.0),
            "branchId": request.form.get('branchId') or session.get('selected_branch_id') or 'default-sucursal-principal',
            "projectId": request.form.get('projectId') or session.get('selected_project_id') or None,
            "costCenterId": request.form.get('costCenterId', ''),
        }

        try:
            DatabaseService.save_expense(owner_uid, expense_id, expense_dict, company_id=company_id, sandbox=sandbox)
        except ValueError as ve:
            flash(str(ve), 'error')
            return redirect(url_for('web_invoices.minor_new_route'))

        try:
            from app.services.accounting_service import AccountingService
            AccountingService.auto_generate_expense_entry(company_id, expense_dict, sandbox=sandbox)
        except Exception as acc_err:
            from flask import current_app
            current_app.logger.error("Error al generar asiento contable del gasto menor: %s", acc_err)

        try:
            ecf_short = 'E43'
            user_email = session['user']['email']
            encf, log_id = DatabaseService.consume_next_sequence(
                owner_uid, ecf_short, user_email, company_id=company_id, sandbox=sandbox
            )
            expense_dict['encf'] = encf
            expense_dict['ecfNumber'] = encf
            expense_dict['ncf'] = encf

            company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
            ecf_full_type = 'Gastos Menores (E43)'
            invoice_payload = _build_expense_ecf_payload(expense_dict, ecf_full_type)
            res = EcfEmissionService.emit_electronic_comprobante(
                company, invoice_payload, sandbox=sandbox
            )
            if res.get('success'):
                expense_dict['encf'] = res.get('encf', encf)
                expense_dict['ecfNumber'] = res.get('encf', encf)
                expense_dict['xmlSignature'] = res.get('xmlSignature', '')
                expense_dict['qrCodeURL'] = res.get('qrCodeURL', '')
                expense_dict['isSyncedWithDGII'] = (res.get('mode', 'API') == 'API')
                expense_dict['emisionMode'] = res.get('mode', 'API')
                expense_dict['trackId'] = res.get('trackId', '')
                DatabaseService.save_expense(owner_uid, expense_id, expense_dict, company_id=company_id, sandbox=sandbox)
                _update_expense_sequence_log(owner_uid, log_id, res, expense_dict, sandbox)
                try:
                    _log_dgii_emission_to_audit(
                        owner_uid, expense_dict, res,
                        performed_by_email=session['user']['email'],
                        performed_by_name=session['user'].get('displayName', 'Usuario'),
                        company_id=company_id, sandbox=sandbox,
                        entity_id=expense_id
                    )
                except Exception as audit_err:
                    print(f"Error al registrar auditoría DGII E43: {audit_err}")
                flash(f'E43 emitido ante DGII: {expense_dict["encf"]}', 'success')
            else:
                try:
                    _log_dgii_emission_to_audit(
                        owner_uid, expense_dict, res,
                        performed_by_email=session['user']['email'],
                        performed_by_name=session['user'].get('displayName', 'Usuario'),
                        company_id=company_id, sandbox=sandbox,
                        entity_id=expense_id
                    )
                except Exception as audit_err:
                    print(f"Error al registrar auditoría DGII E43: {audit_err}")
                if log_id:
                    try:
                        motivo = f"DGII rechazó E43: {res.get('message', 'Error desconocido')}"
                        DatabaseService.update_sequence_log(owner_uid, log_id, {
                            "estado": "FAILED",
                            "motivo": motivo,
                            "respuestaDGII": json.dumps(res.get("responseBody"), indent=2) if res.get("responseBody") else "",
                            "xmlEnviado": json.dumps(res.get("requestPayload"), indent=2) if res.get("requestPayload") else ""
                        }, company_id=company_id, sandbox=sandbox)
                    except Exception as log_err:
                        print(f"Error al actualizar log de secuencia E43 fallido: {log_err}")
                detalle = res.get("error") or res.get("message", "Error")
                print(f"❌ DGII rechazó E43. Detalle: {detalle}")
                print(f"   Status Code DGII: {res.get('statusCode', 'N/A')}")
                print(f"   Response Body: {str(res.get('responseBody', 'N/A'))[:500]}")
                flash(f'Gasto guardado, pero error al emitir E43: {detalle}', 'warning')
        except Exception as e:
            err_str = str(e)
            is_no_seq = any(kw in err_str.lower() for kw in ['secuencia', 'agotada', 'expirada', 'no hay una secuencia'])
            print(f"Error al emitir E43 para gasto menor {expense_id}: {e}")
            if is_no_seq:
                expense_dict['status'] = 'Borrador'
                expense_dict['isSyncedWithDGII'] = False
                try:
                    DatabaseService.save_expense(owner_uid, expense_id, expense_dict, company_id=company_id, sandbox=sandbox)
                except Exception:
                    pass
                flash('No hay comprobantes fiscales disponibles. El gasto se guard\u00f3 como borrador.', 'warning')
            else:
                flash(f'Gasto menor guardado. Error E43: {err_str}', 'warning')

        # Debit bank account only for Contado payments
        if payment_type == 'Contado' and bank_account_id:
            try:
                bank_acc = DatabaseService.get_bank_account(owner_uid, bank_account_id, company_id=company_id, sandbox=sandbox)
                if bank_acc:
                    new_balance = bank_acc['currentBalance'] - amount
                    DatabaseService.save_bank_account(owner_uid, bank_account_id, {
                        **bank_acc, 'currentBalance': new_balance
                    }, company_id=company_id, sandbox=sandbox)
            except Exception as e:
                print(f"Error al actualizar saldo: {e}")

        # Audit log
        try:
            from app.services.audit_service import AuditService, ACTION_CREATE, MODULE_GASTOS
            AuditService.log_from_request(
                owner_uid=owner_uid,
                action=ACTION_CREATE,
                module=MODULE_GASTOS,
                entity_id=expense_id,
                entity_label=f"Gasto Menor E43 · {expense_dict.get('concept', '')}",
                user_session=session.get('user', {}),
                before={},
                after=expense_dict,
                sandbox=sandbox,
                company_id=company_id
            )
        except Exception as audit_err:
            print(f"Error al registrar auditoría del gasto menor: {audit_err}")

        if request.form.get('save_action') == 'save_and_new':
            flash('Gasto menor guardado correctamente. Puedes crear otro.', 'success')
            return redirect(url_for('web_invoices.minor_new_route'))
        return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))

    today    = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    bank_accounts = DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox)
    accounting_accounts = DatabaseService.get_chart_of_accounts(owner_uid, company_id=company_id)
    tax_rules = DatabaseService.get_tax_rules(owner_uid, company_id=company_id)
    itbis_general = tax_rules.get('itbis', {}).get('general', 0.18)
    itbis_reduced = tax_rules.get('itbis', {}).get('reduced', 0.16)
    selected_bid = g.get('branch_id') or session.get('selected_branch_id')
    projects = DatabaseService.get_projects(owner_uid, company_id=company_id, branch_id=selected_bid, sandbox=sandbox) if selected_bid else []
    active_project_id = session.get('selected_project_id') or ''

    suppliers = []
    try:
        from app.services.supplier_service import SupplierService
        from app.services.contact_service import ContactService
        suppliers = SupplierService.get_suppliers(owner_uid, sandbox=sandbox, company_id=company_id)
        suppliers = [
            {
                **supplier,
                "id": supplier.get("id", ""),
                "name": supplier.get("name") or supplier.get("razonSocial") or supplier.get("supplierName", ""),
                "rnc": supplier.get("rnc") or supplier.get("rncEmisor") or supplier.get("supplierRnc", ""),
            }
            for supplier in suppliers
        ]
        seen_ids = {s['id'] for s in suppliers if s.get('id')}
        seen_rncs = {s.get('rnc') for s in suppliers if s.get('rnc')}
        try:
            all_contacts = ContactService.get_contacts(owner_uid, sandbox=sandbox, company_id=company_id)
        except Exception as contact_error:
            print(f"⚠️ Error loading contacts for minor_new (GET): {contact_error}")
            all_contacts = []
        for c in all_contacts:
            cid = c.get('id')
            crnc = c.get('rnc', '')
            if cid and cid not in seen_ids and (not crnc or crnc not in seen_rncs):
                suppliers.append({
                    "id": cid,
                    "rnc": crnc,
                    "name": c.get("razonSocial") or c.get("name") or "",
                    "supplierType": c.get("supplierType", "formal" if crnc else "informal"),
                    "phone": c.get("telefono") or c.get("celular") or "",
                    "email": c.get("email") or "",
                    "isContact": True,
                })
                seen_ids.add(cid)
    except Exception as e:
        print(f"⚠️ Error loading suppliers for minor_new (GET): {e}")
        suppliers = []

    cost_centers = []
    try:
        cost_centers = DatabaseService.get_cost_centers(owner_uid, company_id=company_id, sandbox=sandbox)
    except Exception:
        pass

    e43_sequences = []
    try:
        all_seqs = DatabaseService.get_sequences(owner_uid, company_id=company_id, sandbox=sandbox)
        e43_sequences = [
            {'tipoComprobante': s.get('tipoComprobante', 'E43')}
            for s in all_seqs
            if s.get('tipoComprobante') == 'E43'
            and s.get('estado', '').upper() == 'ACTIVA'
            and not s.get('bloqueadaManualmente', False)
        ]
    except Exception:
        pass

    return render_template(
        'expenses/minor_new.html',
        active_page='expenses_minor',
        today=today,
        bank_accounts=bank_accounts,
        accounting_accounts=accounting_accounts,
        itbis_general=itbis_general,
        itbis_reduced=itbis_reduced,
        suppliers=suppliers,
        cost_centers=cost_centers,
        e43_sequences=e43_sequences,
        projects=projects,
        active_project_id=active_project_id,
        isr_withholding_options=isr_withholding_options(tax_rules),
        itbis_withholding_options=itbis_withholding_options(tax_rules),
    )


# =========================================================================
# PAGOS RECURRENTES — Listado y Creación
# =========================================================================

@web_invoices_bp.route('/expenses/recurring')
def recurring_list():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageRecurringExpenses')):
        return render_template('auth/restricted.html', feature_name="Pagos Recurrentes", required_permission="canManageRecurringExpenses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    expenses = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    filtered = [e for e in expenses if e.get('isRecurring')]

    search_query = request.args.get('search', '').strip().lower()
    frequency_filter = request.args.get('frequency', '').strip()

    for exp in filtered[:]:
        if search_query:
            concept = exp.get('concept', '').lower()
            if search_query not in concept:
                filtered.remove(exp)
                continue
        if frequency_filter and exp.get('recurrenceInterval') != frequency_filter:
            filtered.remove(exp)
            continue

    total_items = len(filtered)
    try:
        page = int(request.args.get('page', 1))
    except ValueError:
        page = 1
    per_page_val = 20
    total_pages = max(1, (total_items + per_page_val - 1) // per_page_val)
    if page < 1: page = 1
    if page > total_pages: page = total_pages
    start_idx = (page - 1) * per_page_val
    paginated = filtered[start_idx:start_idx + per_page_val]
    start_count = ((page - 1) * per_page_val) + 1 if total_items > 0 else 0
    end_count = min(page * per_page_val, total_items)

    total_monthly = sum(e.get('amount', 0) for e in filtered if e.get('recurrenceInterval') == 'mensual')
    now = datetime.now(timezone.utc)
    upcoming = [e for e in filtered if e.get('nextOccurrenceDate') and e['nextOccurrenceDate'][:10] >= now.strftime('%Y-%m-%d')]
    next_due = min((e['nextOccurrenceDate'][:10] for e in upcoming), default=None)
    freq_summary = f"{sum(1 for e in filtered if e.get('recurrenceInterval')=='mensual')}M / {sum(1 for e in filtered if e.get('recurrenceInterval')=='semanal')}S"

    return render_template(
        'expenses/recurring_list.html',
        active_page='expenses_recurring',
        expenses=paginated,
        page=page, total_pages=total_pages, total_items=total_items,
        has_prev=page > 1, has_next=page < total_pages,
        start_count=start_count, end_count=end_count,
        search_query=search_query, frequency_filter=frequency_filter,
        total_monthly=total_monthly, next_due=next_due,
        upcoming_count=len(upcoming), frequency_summary=freq_summary
    )


@web_invoices_bp.route('/expenses/recurring/new', methods=['GET', 'POST'])
def recurring_new_route():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageRecurringExpenses')):
        return render_template('auth/restricted.html', feature_name="Nuevo Pago Recurrente", required_permission="canManageRecurringExpenses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    if request.method == 'POST':
        expense_id = str(uuid.uuid4())
        currency = request.form.get('currency', 'DOP')
        exchange_rate = float(request.form.get('exchangeRate', 1.0)) if currency != 'DOP' else 1.0

        concept_items = []
        idx = 0
        while True:
            concept = request.form.get(f'concept_items[{idx}][concept]')
            if concept is None:
                break
            concept_id = request.form.get(f'concept_items[{idx}][concept_id]', '')
            price = float(request.form.get(f'concept_items[{idx}][price]', 0) or 0)
            tax_raw = (request.form.get(f'concept_items[{idx}][tax]', 0) or 0)
            if str(tax_raw) == 'exento':
                tax = 0.0
            else:
                tax = float(tax_raw)
            qty = int(request.form.get(f'concept_items[{idx}][quantity]', 1) or 1)
            obs = request.form.get(f'concept_items[{idx}][observations]', '')
            total = float(request.form.get(f'concept_items[{idx}][total]', 0) or 0)
            concept_items.append({
                'concept': concept, 'concept_id': concept_id, 'price': price, 'tax': tax,
                'quantity': qty, 'observations': obs, 'total': total
            })
            idx += 1

        total_amount = sum(item['total'] for item in concept_items)
        amount = total_amount * exchange_rate
        tax_amount = sum(float(item['price']) * float(item['tax']) * int(item['quantity']) for item in concept_items)

        concept_value = concept_items[0]['concept'] if concept_items else ''
        if not concept_value or not concept_value.strip():
            flash('El concepto del gasto es obligatorio.', 'error')
            return redirect(url_for('web_invoices.recurring_new_route'))

        is_recurring = True
        recurrence_interval = request.form.get('recurrenceInterval', 'mensual')
        next_occurrence = request.form.get('nextOccurrenceDate')
        recurrence_end_date = request.form.get('recurrenceEndDate')

        expense_dict = {
            'expense_type': 'recurring',
            'concept': concept_items[0]['concept'] if concept_items else 'Pago Recurrente',
            'category': 'Otros Gastos',
            'currency': currency,
            'exchangeRate': exchange_rate,
            'amountOriginal': total_amount,
            'amount': amount,
            'date': request.form.get('nextOccurrenceDate', datetime.now(timezone.utc).strftime('%Y-%m-%d')),
            'rncEmisor': '',
            'providerName': '',
            'ncf': '',
            'isMinorExpense': False,
            'isSyncedWithDGII': False,
            'notes': '',
            'isRecurring': True,
            'recurrenceInterval': recurrence_interval,
            'nextOccurrenceDate': next_occurrence,
            'recurrenceEndDate': recurrence_end_date if recurrence_end_date else None,
            'itbisAmountOriginal': tax_amount,
            'itbisAmount': tax_amount * exchange_rate,
            'isITBISDeductible': True,
            'isDeductible': True,
            'ecfType': _by_code("E31").code,
            'cne': '',
            'tipoGastoDGII': '02',
            'paymentType': 'Contado',
            'cxpStatus': 'Pagado',
            'cxpRemainingBalance': 0.0,
            'approvalStatus': 'Aprobado',
            'dueDate': next_occurrence,
            'bankAccountId': request.form.get('bankAccountId', ''),
            'conceptItems': concept_items,
            'accountItems': [{
                'concept': ci['concept'],
                'concept_id': ci.get('concept_id', ''),
                'value': ci['price'],
                'tax': ci['tax'],
                'quantity': ci['quantity'],
                'observations': ci.get('observations', ''),
                'total': ci['total'],
            } for ci in concept_items],
            "branchId": request.form.get('branchId') or session.get('selected_branch_id') or 'default-sucursal-principal',
            "projectId": request.form.get('projectId') or session.get('selected_project_id') or None
        }

        try:
            DatabaseService.save_expense(owner_uid, expense_id, expense_dict, company_id=company_id, sandbox=sandbox)
        except ValueError as ve:
            flash(str(ve), 'error')
            return redirect(url_for('web_invoices.recurring_new_route'))

        try:
            from app.services.accounting_service import AccountingService
            AccountingService.auto_generate_expense_entry(company_id, expense_dict, sandbox=sandbox)
        except Exception as acc_err:
            from flask import current_app
            current_app.logger.error("Error al generar asiento contable del pago recurrente: %s", acc_err)

        flash('Pago recurrente programado exitosamente.', 'success')
        return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))

    today_str = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    bank_accounts = DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox)
    accounting_accounts = DatabaseService.get_chart_of_accounts(owner_uid, company_id=company_id)
    tax_rules = DatabaseService.get_tax_rules(owner_uid, company_id=company_id)
    itbis_general = tax_rules.get('itbis', {}).get('general', 0.18)
    itbis_reduced = tax_rules.get('itbis', {}).get('reduced', 0.16)
    selected_bid = g.get('branch_id') or session.get('selected_branch_id')
    projects = DatabaseService.get_projects(owner_uid, company_id=company_id, branch_id=selected_bid, sandbox=sandbox) if selected_bid else []
    active_project_id = session.get('selected_project_id') or ''
    return render_template(
        'expenses/recurring_new.html',
        active_page='expenses_recurring',
        today_str=today_str,
        bank_accounts=bank_accounts,
        accounting_accounts=accounting_accounts,
        itbis_general=itbis_general,
        itbis_reduced=itbis_reduced,
        projects=projects,
        active_project_id=active_project_id,
    )


@web_invoices_bp.route('/expenses/<expense_id>/delete', methods=['POST'])
def delete_expense_route(expense_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canExpenses'):
        return render_template('auth/restricted.html', feature_name="Eliminar Gasto", required_permission="canExpenses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    # Obtener el gasto antes de eliminarlo
    before_expense = {}
    try:
        expenses = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
        before_expense = next((e for e in expenses if e['id'] == expense_id), {})
    except Exception:
        pass

    DatabaseService.delete_expense(owner_uid, expense_id, company_id=company_id, sandbox=sandbox)
    
    from app.services.audit_service import AuditService, ACTION_DELETE, MODULE_GASTOS
    AuditService.log_from_request(
        owner_uid=owner_uid,
        action=ACTION_DELETE,
        module=MODULE_GASTOS,
        entity_id=expense_id,
        entity_label=f"Gasto eliminado: {before_expense.get('concept', 'N/A')} (Monto: RD$ {before_expense.get('amount', 0.0):.2f})",
        user_session=session.get('user', {}),
        before=before_expense,
        sandbox=sandbox
    )
    flash('Gasto eliminado.', 'success')
    return redirect(url_for('web_invoices.list_expenses'))

@web_invoices_bp.route('/expenses/delete-multiple', methods=['POST'])
def delete_multiple_expenses_route():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canExpenses'):
        return render_template('auth/restricted.html', feature_name="Eliminar Gasto", required_permission="canExpenses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    expense_ids = request.form.getlist('expense_ids')
    if not expense_ids:
        flash('No se seleccionó ningún gasto para eliminar.', 'warning')
        return redirect(url_for('web_invoices.list_expenses'))

    from app.services.audit_service import AuditService, ACTION_DELETE, MODULE_GASTOS
    expenses = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    deleted_count = 0

    for expense_id in expense_ids:
        before_expense = next((e for e in expenses if e['id'] == expense_id), {})
        if before_expense:
            DatabaseService.delete_expense(owner_uid, expense_id, company_id=company_id, sandbox=sandbox)
            AuditService.log_from_request(
                owner_uid=owner_uid,
                action=ACTION_DELETE,
                module=MODULE_GASTOS,
                entity_id=expense_id,
                entity_label=f"Gasto eliminado (Lote): {before_expense.get('concept', 'N/A')} (Monto: RD$ {before_expense.get('amount', 0.0):.2f})",
                user_session=session.get('user', {}),
                before=before_expense,
                sandbox=sandbox
            )
            deleted_count += 1
            
    flash(f'{deleted_count} gasto(s) eliminado(s) correctamente.', 'success')
    return redirect(url_for('web_invoices.list_expenses'))
@web_invoices_bp.route('/expenses/<expense_id>/edit', methods=['GET', 'POST'])
def edit_expense_route(expense_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canExpenses'):
        return render_template('auth/restricted.html', feature_name="Editar Gasto", required_permission="canExpenses"), 403
        
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    # Obtener el gasto existente
    expenses = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    expense = None
    for exp in expenses:
        if exp['id'] == expense_id:
            expense = exp
            break
            
    if not expense:
        flash('Gasto no encontrado.', 'error')
        return redirect(url_for('web_invoices.list_expenses'))

    already_emitted = bool(expense.get('encf') and expense.get('isSyncedWithDGII'))
    if already_emitted:
        flash('❌ No se puede editar un gasto que ya fue emitido a la DGII.', 'error')
        return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))

    if request.method == 'POST':
        # Procesar MÚLTIPLES archivos nuevos (se agregan a los existentes)
        existing_attachments = expense.get('attachments', [])
        existing_urls = expense.get('firebaseAttachmentURLs', [])
        
        # Si no hay nuevo formato 'attachments' pero sí URLs antiguas, migrar retrocompat.
        if not existing_attachments and existing_urls:
            existing_attachments = [{'url': u, 'type': 'factura', 'name': u.split('/')[-1].split('?')[0]} for u in existing_urls]
        
        attachment_files = request.files.getlist('attachments[]')
        attachment_types = request.form.getlist('attachmentTypes[]')
        
        new_attachments = list(existing_attachments)
        new_attachment_urls = list(existing_urls)
        
        for i, att_file in enumerate(attachment_files):
            if att_file and att_file.filename:
                file_data = att_file.read()
                mime_type = att_file.content_type or "image/jpeg"
                safe_name = att_file.filename.replace(' ', '_')
                dest_path = f"users/{owner_uid}/expenses/{expense_id}/{safe_name}"
                try:
                    public_url = DatabaseService.upload_file_to_storage(file_data, dest_path, mime_type)
                    att_type = attachment_types[i] if i < len(attachment_types) else 'otro'
                    new_attachment_urls.append(public_url)
                    new_attachments.append({'url': public_url, 'type': att_type, 'name': att_file.filename})
                except Exception as e:
                    print(f"⚠️ Error al subir adjunto {att_file.filename}: {e}")
        
        attachment_urls = new_attachment_urls
        attachments = new_attachments

        currency = request.form.get('currency', 'DOP')
        exchange_rate = float(request.form.get('exchangeRate', 1.0)) if currency != 'DOP' else 1.0
        amount_original = float(request.form['amount'])
        amount = amount_original * exchange_rate
        
        is_recurring = request.form.get('isRecurring') == 'true'
        is_deductible = request.form.get('isDeductible') == 'true'
        recurrence_interval = request.form.get('recurrenceInterval', 'mensual')
        next_occurrence = request.form.get('nextOccurrenceDate')
        recurrence_end_date = request.form.get('recurrenceEndDate')
        
        payment_type = request.form.get('paymentType', 'Contado')
        due_date = request.form.get('dueDate', '')
        
        raw_itbis = request.form.get('itbisAmount', '').strip()
        itbis_amount_original = float(raw_itbis) if raw_itbis else (amount_original * 0.18 / 1.18)
        
        cxp_status = expense.get('cxpStatus', 'Pagado')
        if payment_type == 'Crédito' and cxp_status == 'Pagado':
            cxp_status = 'Pendiente'
        elif payment_type == 'Contado':
            cxp_status = 'Pagado'
            
        current_rem = float(expense.get('cxpRemainingBalance', expense.get('amount', 0.0)))
        if payment_type == 'Contado':
            rem_bal = 0.0
        else:
            if amount != expense.get('amount', 0.0):
                rem_bal = amount
            else:
                rem_bal = current_rem

        assigned_approver_id = request.form.get('assignedApproverId', '')
        assigned_approver_name = expense.get('assignedApproverName', '')
        assigned_approver_email = expense.get('assignedApproverEmail', '')
        if assigned_approver_id:
            _team_members = DatabaseService.get_team_members(owner_uid, company_id=company_id)
            _owner_profile = DatabaseService.get_user_profile(owner_uid, company_id=company_id)
            if _owner_profile and not any(m.get('uid') == owner_uid for m in _team_members):
                _team_members.insert(0, {
                    "uid": _owner_profile.get("uid"),
                    "name": f"{_owner_profile.get('name', 'Usuario Principal')} (Tú)",
                    "email": _owner_profile.get("email", "")
                })
            for m in _team_members:
                if m.get('uid') == assigned_approver_id:
                    assigned_approver_name = m.get('name', '')
                    assigned_approver_email = m.get('email', '')
                    break

        concept = request.form.get('concept', '').strip()
        if not concept:
            flash('El concepto del gasto es obligatorio.', 'error')
            return redirect(url_for('web_invoices.edit_expense_route', expense_id=expense_id))

        expense_dict = {
            "supplierType": request.form.get('supplierType', expense.get('supplierType', 'formal')),
            "concept": concept,
            "category": request.form['category'],
            "currency": currency,
            "exchangeRate": exchange_rate,
            "amountOriginal": amount_original,
            "amount": amount,
            "date": request.form['date'],
            "rncEmisor": request.form.get('rncEmisor', ''),
            "providerName": request.form.get('providerName', ''),
            "ncf": request.form.get('ncf', ''),
            "isMinorExpense": "E43" in request.form.get('ncf', '') or "B13" in request.form.get('ncf', ''),
            "isSyncedWithDGII": expense.get('isSyncedWithDGII', False),
            "qrCodeURL": expense.get('qrCodeURL', ''),
            "xmlSignature": expense.get('xmlSignature', ''),
            "notes": request.form.get('notes', ''),
            "isRecurring": is_recurring,
            "recurrenceInterval": recurrence_interval,
            "nextOccurrenceDate": next_occurrence if is_recurring else None,
            "recurrenceEndDate": recurrence_end_date if is_recurring else None,
            "associatedInvoiceId": request.form.get('associatedInvoiceId', ''),
            "itbisAmountOriginal": itbis_amount_original,
            "itbisAmount": itbis_amount_original * exchange_rate,
            "isITBISDeductible": is_deductible,
            "isDeductible": is_deductible,
            "firebaseAttachmentURLs": attachment_urls,
            "attachments": attachments,
            "ecfType": request.form.get('ecfType', _by_code("E31").code),
            "ecfNumber": request.form.get('ncf', ''),
            "cne": request.form.get('cne', ''),
            "tipoGastoDGII": request.form.get('tipoGastoDGII', '02'),
            "includeIn606": request.form.get('includeIn606') == 'true',
            "paymentType": payment_type,
            "cxpStatus": cxp_status,
            "cxpRemainingBalance": rem_bal,
            "approvalStatus": request.form.get('approvalStatus', 'Aprobado'),
            "assignedApproverId": assigned_approver_id,
            "assignedApproverName": assigned_approver_name,
            "assignedApproverEmail": assigned_approver_email,
            "requestedBy": expense.get('requestedBy', session['user'].get('name', 'Usuario')),
            "approvedBy": session['user'].get('name', 'Usuario') if request.form.get('approvalStatus', 'Aprobado') == 'Aprobado' else '',
            "dueDate": due_date,
            "createdAt": expense.get('createdAt'),
            "bankAccountId": request.form.get('bankAccountId', expense.get('bankAccountId', '')),
            "branchId": request.form.get('branchId') or expense.get('branchId') or session.get('selected_branch_id') or 'default-sucursal-principal',
            "projectId": request.form.get('projectId') or expense.get('projectId') or session.get('selected_project_id') or None,
            "costCenterId": request.form.get('costCenterId', expense.get('costCenterId', '')),
        }
        
        try:
            DatabaseService.save_expense(owner_uid, expense_id, expense_dict, company_id=company_id, sandbox=sandbox)
        except ValueError as ve:
            flash(str(ve), 'error')
            return redirect(url_for('web_invoices.edit_expense_route', expense_id=expense_id))

        try:
            from app.services.accounting_service import AccountingService, _accounting_entry_exists
            all_entries = DatabaseService.get_accounting_entries(owner_uid, company_id=company_id, sandbox=sandbox)
            for e in all_entries:
                if e.get("status") != "voided" and e.get("referenceType") == "expense" and e.get("referenceId") == expense_id:
                    AccountingService.void_entry(company_id, e["id"], reason="Regenerado por edición", user_id=session['user']['email'], sandbox=sandbox)
                    break
            AccountingService.auto_generate_expense_entry(company_id, expense_dict, sandbox=sandbox)
        except Exception as acc_err:
            from flask import current_app
            current_app.logger.error("Error al regenerar asiento contable en edición: %s", acc_err)

        # === EMISIÓN e-CF PARA E41/E43 AL EDITAR ===
        # Solo si el gasto aún NO tiene un e-NCF asignado (no re-emisión de documentos ya enviados a la DGII).
        ecf_type_raw_edit = expense_dict.get("ecfType", "")
        already_emitted   = bool(expense_dict.get("encf") and expense_dict.get("isSyncedWithDGII"))
        should_emit_ecf_edit = (
            not already_emitted
            and ecf_type_raw_edit in ("E41", "E43",
                                      "Comprobante de Compras (E41)",
                                      "Gastos Menores (E43)")
        )
        ecf_edit_msg = None
        if should_emit_ecf_edit:
            try:
                ecf_short_edit    = "E41" if "E41" in ecf_type_raw_edit else "E43"
                ecf_full_edit     = "Comprobante de Compras (E41)" if ecf_short_edit == "E41" else "Gastos Menores (E43)"
                user_email_edit   = session['user']['email']

                exceeded_edit, limit_msg_edit = check_document_limit_exceeded(owner_uid, company_id=company_id, sandbox=sandbox)
                if exceeded_edit:
                    ecf_edit_msg = ("warning", limit_msg_edit)
                else:
                    if limit_msg_edit:
                        flash(limit_msg_edit, 'warning')

                    encf_edit, log_id_edit = DatabaseService.consume_next_sequence(
                        owner_uid, ecf_short_edit, user_email_edit, company_id=company_id, sandbox=sandbox
                    )
                    expense_dict["encf"]      = encf_edit
                    expense_dict["ecfNumber"] = encf_edit
                    expense_dict["ncf"]       = encf_edit

                    company_edit   = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
                    inv_payload_ed = _build_expense_ecf_payload(expense_dict, ecf_full_edit)
                    res_edit = EcfEmissionService.emit_electronic_comprobante(
                        company_edit, inv_payload_ed, sandbox=sandbox
                    )

                    if res_edit.get("success"):
                        expense_dict["encf"]             = res_edit.get("encf", encf_edit)
                        expense_dict["ecfNumber"]        = res_edit.get("encf", encf_edit)
                        expense_dict["xmlSignature"]     = res_edit.get("xmlSignature", "")
                        expense_dict["qrCodeURL"]        = res_edit.get("qrCodeURL", "")
                        pending_dgii = res_edit.get("status") == "PENDING"
                        expense_dict["isSyncedWithDGII"] = (res_edit.get("mode", "API") == "API" and not pending_dgii)
                        expense_dict["emisionMode"]      = res_edit.get("mode", "API")
                        expense_dict["trackId"]          = res_edit.get("trackId", "")
                        expense_dict["dgiiStatus"]        = res_edit.get("dgiiStatus") or ("CONTINGENCY" if res_edit.get("mode") == "FALLBACK" else ("PENDING" if pending_dgii else "ACCEPTED"))
                        try:
                            from app.services.dgii_xml_builder import DgiiXmlBuilder
                            from app.services.dgii_signer import DgiiSigner
                            raw_xml = DgiiXmlBuilder.build_invoice_xml(company_edit, inv_payload_ed)
                            signed_xml_bytes = DgiiSigner.sign_xml(raw_xml, company_edit)
                            expense_dict["xmlContent"] = signed_xml_bytes.decode('utf-8')
                        except Exception as xml_err:
                            print(f"⚠️ Error al generar XML para gasto {expense_id}: {xml_err}")
                        DatabaseService.save_expense(owner_uid, expense_id, expense_dict, company_id=company_id, sandbox=sandbox)
                        _update_expense_sequence_log(owner_uid, log_id_edit, res_edit, expense_dict, sandbox)

                        if res_edit.get("mode") == "FALLBACK":
                            ecf_edit_msg = ("warning",
                                f"⚠️ e-CF emitido en contingencia. e-NCF: {expense_dict['encf']}. Sincronizar en máximo 72h.")
                        else:
                            ecf_edit_msg = ("success",
                                f"✅ Gasto actualizado y {ecf_short_edit} emitido ante la DGII. e-NCF: {expense_dict['encf']}")
                    else:
                        error_msg = res_edit.get('message', res_edit.get('error', 'Error desconocido'))
                        expense_dict["dgiiError"] = str(error_msg)[:200]
                        expense_dict["enviadoADGII"] = True
                        DatabaseService.save_expense(owner_uid, expense_id, expense_dict, company_id=company_id, sandbox=sandbox)
                        if log_id_edit:
                            DatabaseService.update_sequence_log(owner_uid, log_id_edit, {
                                "estado": "FAILED",
                                "motivo": f"DGII rechazó: {error_msg}",
                                "respuestaDGII": json.dumps(res_edit.get("responseBody"), indent=2) if res_edit.get("responseBody") else ""
                            }, company_id=company_id, sandbox=sandbox)
                        ecf_edit_msg = ("warning",
                            f"Gasto actualizado, pero error al emitir e-CF: {error_msg}")

            except Exception as e:
                print(f"❌ Error al emitir e-CF en edición de gasto {expense_id}: {e}")
                ecf_edit_msg = ("error",
                    f"Gasto actualizado, pero fallo en la emisión del e-CF: {str(e)}")

        from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_GASTOS
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action=ACTION_UPDATE,
            module=MODULE_GASTOS,
            entity_id=expense_id,
            entity_label=f"Gasto modificado: {expense_dict['concept']} (Monto: RD$ {amount:.2f})",
            user_session=session.get('user', {}),
            before=expense,
            after=expense_dict,
            sandbox=sandbox
        )

        if ecf_edit_msg:
            flash(ecf_edit_msg[1], ecf_edit_msg[0])
        else:
            flash('Gasto operativo actualizado exitosamente.', 'success')
        return redirect(url_for('web_invoices.list_expenses'))
         
    today_str = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    bank_accounts = DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox)
    accounting_accounts = DatabaseService.get_chart_of_accounts(owner_uid, company_id=company_id)
    tax_rules = DatabaseService.get_tax_rules(owner_uid, company_id=company_id)
    itbis_general = tax_rules.get('itbis', {}).get('general', 0.18)
    itbis_reduced = tax_rules.get('itbis', {}).get('reduced', 0.16)
    selected_bid = g.get('branch_id') or session.get('selected_branch_id')
    projects = DatabaseService.get_projects(owner_uid, company_id=company_id, branch_id=selected_bid, sandbox=sandbox) if selected_bid else []
    active_project_id = session.get('selected_project_id') or ''
    cost_centers = DatabaseService.get_cost_centers(owner_uid, company_id=company_id, sandbox=sandbox)
    active_cost_centers = [cc for cc in cost_centers if cc.get('isActive', True)]

    common_vars = {
        'active_page': 'expenses',
        'mode': 'edit',
        'expense': expense,
        'bank_accounts': bank_accounts,
        'accounting_accounts': accounting_accounts,
        'itbis_general': itbis_general,
        'itbis_reduced': itbis_reduced,
        'today': today_str,
        'today_str': today_str,
        'projects': projects,
        'active_project_id': active_project_id,
        'cost_centers': active_cost_centers,
        'suppliers': [],
        'e43_sequences': [],
        'isr_withholding_options': isr_withholding_options(tax_rules),
        'itbis_withholding_options': itbis_withholding_options(tax_rules),
    }

    try:
        from app.services.supplier_service import SupplierService
        from app.services.contact_service import ContactService
        sups = SupplierService.get_suppliers(owner_uid, sandbox=sandbox, company_id=company_id)
        seen_ids = {s['id'] for s in sups if s.get('id')}
        seen_rncs = {s.get('rnc') for s in sups if s.get('rnc')}
        all_contacts = ContactService.get_contacts(owner_uid, sandbox=sandbox, company_id=company_id)
        for c in all_contacts:
            cid = c.get('id')
            crnc = c.get('rnc', '')
            if cid and cid not in seen_ids and (not crnc or crnc not in seen_rncs):
                sups.append({
                    "id": cid,
                    "rnc": crnc,
                    "name": c.get("razonSocial") or c.get("name") or "",
                    "supplierType": c.get("supplierType", "formal" if crnc else "informal"),
                    "phone": c.get("telefono") or c.get("celular") or "",
                    "email": c.get("email") or "",
                    "isContact": True,
                })
                seen_ids.add(cid)
        common_vars['suppliers'] = sups
    except Exception as e:
        print(f"⚠️ Error loading suppliers for minor_new edit: {e}")

    try:
        all_seqs = DatabaseService.get_sequences(owner_uid, company_id=company_id, sandbox=sandbox)
        common_vars['e43_sequences'] = [
            {'tipoComprobante': s.get('tipoComprobante', 'E43')}
            for s in all_seqs
            if s.get('tipoComprobante') == 'E43'
            and s.get('estado', '').upper() == 'ACTIVA'
            and not s.get('bloqueadaManualmente', False)
        ]
    except Exception:
        pass

    if expense.get('isMinorExpense'):
        return render_template('expenses/minor_new.html', **common_vars)
    elif expense.get('isRecurring'):
        return render_template('expenses/recurring_new.html', **common_vars)
    else:
        return render_template('expenses/payments_new.html', **common_vars)

@web_invoices_bp.route('/expenses/<expense_id>/sync', methods=['POST'])
def sync_expense_ecf_route(expense_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canExpenses'):
        return render_template('auth/restricted.html', feature_name="Sincronizar e-CF Gasto", required_permission="canExpenses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    expense = DatabaseService.get_expense(owner_uid, expense_id, company_id=company_id, sandbox=sandbox)
    if not expense:
        flash('Gasto no encontrado.', 'error')
        return redirect(url_for('web_invoices.list_expenses'))

    if expense.get("source") == "received_ecf" or expense.get("receivedEcfId"):
        flash('Este documento fue recibido desde DGII y no puede emitirse nuevamente desde esta empresa.', 'warning')
        return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))

    ecf_type_raw = expense.get("ecfType", "")
    if ecf_type_raw not in ("E41", "E43", "Comprobante de Compras (E41)", "Gastos Menores (E43)"):
        flash('Solo los gastos E41 y E43 pueden sincronizarse con la DGII.', 'warning')
        return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))

    ecf_short = "E41" if "E41" in ecf_type_raw else "E43"
    ecf_full_type = "Comprobante de Compras (E41)" if ecf_short == "E41" else "Gastos Menores (E43)"
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)

    if not expense.get("encf") or expense.get("encf") == "PENDIENTE":
        user_email = session['user']['email']
        new_encf, seq_log_id = DatabaseService.consume_next_sequence(
            owner_uid, ecf_short, user_email, company_id=company_id, sandbox=sandbox
        )
        expense["encf"] = new_encf
        expense["ecfNumber"] = new_encf
        expense["ncf"] = new_encf

    try:
        invoice_payload = _build_expense_ecf_payload(expense, ecf_full_type)
        res = EcfEmissionService.emit_electronic_comprobante(company, invoice_payload, sandbox=sandbox)

        if res.get("success") and res.get("mode") in ("API", "RFCE_API"):
            pending_dgii = res.get("status") == "PENDING"
            expense["isSyncedWithDGII"] = not pending_dgii
            expense["emisionMode"] = "API"
            expense["dgiiStatus"] = res.get("dgiiStatus") or ("PENDING" if pending_dgii else "ACCEPTED")
            expense["trackId"] = res.get("trackId") or res.get("track_id") or res.get("TrackId") or expense.get("trackId", "")
            expense["codigoSeguridad"] = res.get("codigoSeguridad") or expense.get("codigoSeguridad", "")
            expense["xmlSignature"] = res.get("xmlSignature", expense.get("xmlSignature", ""))
            expense["qrCodeURL"] = res.get("qrCodeURL", expense.get("qrCodeURL", ""))
            expense["encf"] = res.get("encf", expense.get("encf", ""))
            try:
                from app.services.dgii_xml_builder import DgiiXmlBuilder
                from app.services.dgii_signer import DgiiSigner
                raw_xml = DgiiXmlBuilder.build_invoice_xml(company, invoice_payload)
                signed_xml_bytes = DgiiSigner.sign_xml(raw_xml, company)
                expense["xmlContent"] = signed_xml_bytes.decode('utf-8')
            except Exception as xml_err:
                print(f"⚠️ Error al generar XML en sync de gasto {expense_id}: {xml_err}")
            DatabaseService.save_expense(owner_uid, expense_id, expense, company_id=company_id, sandbox=sandbox)

            logs = DatabaseService.get_sequence_logs(owner_uid, company_id=company_id, sandbox=sandbox)
            log = next((l for l in logs if l.get("encf") == expense.get("encf")), None)
            if log:
                items = expense.get("items") or [{
                    "subtotal": expense.get("amount", 0.0),
                    "itbisAmount": expense.get("itbisAmount", 0.0)
                }]
                cuadratura = DGIIService.check_tolerancia_cuadratura(items, expense.get("amount", 0.0))
                estado_dgii = "ACCEPTED" if cuadratura["within_tolerance"] else "ACCEPTED_CONDITIONAL"
                if pending_dgii:
                    estado_dgii = "PENDING"
                DatabaseService.update_sequence_log(owner_uid, log["id"], {
                    "estado": estado_dgii,
                    "motivo": f"Regularizado por Sincronización Manual. Firma: {res['xmlSignature'][:12] if res.get('xmlSignature') else 'N/A'}",
                    "xmlEnviado": json.dumps(res.get("requestPayload"), indent=2) if res.get("requestPayload") else "",
                    "respuestaDGII": json.dumps(res.get("responseBody"), indent=2) if res.get("responseBody") else ""
                }, company_id=company_id, sandbox=sandbox)

            if pending_dgii:
                flash(f"Gasto {ecf_short} enviado a la DGII y pendiente de validación. e-NCF: {expense.get('encf')}", 'warning')
            else:
                flash(f"Gasto {ecf_short} sincronizado con la DGII exitosamente! e-NCF: {expense.get('encf')}", 'success')

            try:
                _log_dgii_emission_to_audit(
                    owner_uid, expense, res,
                    performed_by_email=session['user']['email'],
                    performed_by_name=session['user'].get('displayName', 'Usuario'),
                    company_id=company_id, sandbox=sandbox,
                    entity_id=expense_id
                )
            except Exception as audit_err:
                print(f"Error al registrar auditoría DGII sync: {audit_err}")
        else:
            try:
                _log_dgii_emission_to_audit(
                    owner_uid, expense, res,
                    performed_by_email=session['user']['email'],
                    performed_by_name=session['user'].get('displayName', 'Usuario'),
                    company_id=company_id, sandbox=sandbox,
                    entity_id=expense_id
                )
            except Exception as audit_err:
                print(f"Error al registrar auditoría DGII sync: {audit_err}")
            try:
                logs_s = DatabaseService.get_sequence_logs(owner_uid, company_id=company_id, sandbox=sandbox)
                log_s = next((l for l in logs_s if l.get("encf") == expense.get("encf")), None)
                if log_s:
                    DatabaseService.update_sequence_log(owner_uid, log_s["id"], {
                        "estado": "FAILED",
                        "motivo": f"DGII rechazó: {res.get('message', 'Error desconocido')}",
                        "respuestaDGII": json.dumps(res.get("responseBody"), indent=2) if res.get("responseBody") else "",
                        "xmlEnviado": json.dumps(res.get("requestPayload"), indent=2) if res.get("requestPayload") else ""
                    }, company_id=company_id, sandbox=sandbox)
            except Exception as log_err:
                print(f"Error al actualizar log de secuencia sync fallido: {log_err}")
            detalle_sync = res.get("error") or res.get("message", "Error")
            print(f"❌ DGII rechazó E43 sync. Detalle: {detalle_sync}")
            print(f"   Status Code DGII: {res.get('statusCode', 'N/A')}")
            print(f"   Response Body: {str(res.get('responseBody', 'N/A'))[:500]}")
            flash(f"No se pudo sincronizar: {detalle_sync}", 'warning')
    except Exception as e:
        flash(f"Error durante la sincronización: {str(e)}", 'error')

    return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))

@web_invoices_bp.route('/api/expenses/ocr-upload', methods=['POST'])
def api_expenses_ocr_upload():
    if 'user' not in session: return jsonify({"success": False, "error": "No autorizado"}), 401
    
    upload_file = request.files.get('file')
    if not upload_file:
        return jsonify({"success": False, "error": "No se recibió ningún archivo."}), 400
        
    filename = upload_file.filename.lower()
    from app.services.ocr_service import OCRService
    
    if filename.endswith('.xml'):
        xml_content = upload_file.read()
        res = OCRService.process_xml_ecf(xml_content)
    else:
        # En una app real, usaríamos PIL y pytesseract.
        # Aquí procesamos como imagen simulada
        res = OCRService.process_image_ocr(upload_file.read())
        
    return jsonify(res)


@web_invoices_bp.route('/expenses/<expense_id>/approve', methods=['POST'])
def approve_expense_route(expense_id):
    if 'user' not in session: return jsonify({'success': False, 'message': 'No autenticado'}), 401
    user = session.get('user', {})
    if user.get('role') != 'owner' and not check_permission('canApproveExpenses'):
        return jsonify({'success': False, 'message': 'No tienes permiso para aprobar gastos'}), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    expenses = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    expense = next((e for e in expenses if e['id'] == expense_id), None)
    
    if not expense:
        return jsonify({'success': False, 'message': 'Gasto no encontrado'})
        
    expense['approvalStatus'] = 'Aprobado'
    expense['approvedBy'] = session['user'].get('name', 'Usuario')
    
    DatabaseService.save_expense(owner_uid, expense_id, expense, company_id=company_id, sandbox=sandbox)
    if True:
        from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_GASTOS
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action=ACTION_UPDATE,
            module=MODULE_GASTOS,
            entity_id=expense_id,
            entity_label=f"Se aprobó rápidamente el gasto {expense.get('concept', '')}",
            sandbox=sandbox,
            company_id=company_id,
        )
        return jsonify({'success': True, 'message': 'Gasto aprobado correctamente'})
    return jsonify({'success': False, 'message': msg})

@web_invoices_bp.route('/expenses/cxp')
def list_cxp():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCXP'):
        return render_template('auth/restricted.html', feature_name="Cuentas por Pagar (Gastos)", required_permission="canManageCXP"), 403
        
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    expenses = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    
    cxp_list = []
    total_cxp_pending = 0.0
    total_cxp_vencido = 0.0
    
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    
    for exp in expenses:
        if exp.get('approvalStatus') == 'Pendiente':
            continue
            
        if exp.get('paymentType') == 'Crédito':
            due_date = exp.get('dueDate', '')
            status = exp.get('cxpStatus', 'Pendiente')
            rem_bal = float(exp.get('cxpRemainingBalance', exp.get('amount', 0.0)))
            exp['cxpRemainingBalance'] = rem_bal
            
            if status in ['Pendiente', 'Abonado'] and due_date and due_date < today_str:
                status = 'Vencido'
                exp['cxpStatus'] = 'Vencido'
                
            cxp_list.append(exp)
            
            if status in ['Pendiente', 'Abonado', 'Vencido']:
                total_cxp_pending += rem_bal
                if status == 'Vencido' or (due_date and due_date < today_str):
                    total_cxp_vencido += rem_bal

    # Aplicar Filtros
    status_filter = request.args.get('status', '').strip()
    search_query = request.args.get('search', '').strip().lower()
    start_date = request.args.get('start_date', '').strip()
    end_date = request.args.get('end_date', '').strip()

    filtered_cxp = []
    for exp in cxp_list:
        status = exp.get('cxpStatus', 'Pendiente')
        due_date = exp.get('dueDate', '')
        
        if status_filter and status != status_filter:
            continue
            
        if search_query:
            concept = exp.get('concept', '').lower()
            ncf = exp.get('ncf', '').lower()
            rnc = exp.get('rncEmisor', '').lower()
            provider = exp.get('providerName', '').lower()
            if search_query not in concept and search_query not in ncf and search_query not in rnc and search_query not in provider:
                continue
                
        if start_date and due_date < start_date:
            continue
        if end_date and due_date > end_date:
            continue
            
        filtered_cxp.append(exp)

    # Exportar a CSV si se solicita
    if request.args.get('export') == 'csv':
        import csv
        import io
        output = io.StringIO()
        writer = csv.writer(output, quoting=csv.QUOTE_ALL)
        writer.writerow(["Proveedor", "RNC Proveedor", "NCF", "Concepto", "Fecha Emisión", "Fecha Vencimiento", "Estatus", "Monto Total (RD$)", "Balance Pendiente (RD$)"])
        for exp in filtered_cxp:
            writer.writerow([
                exp.get("providerName", "N/A"),
                exp.get("rncEmisor", ""),
                exp.get("ncf", ""),
                exp.get("concept", ""),
                exp.get("date", "")[:10],
                exp.get("dueDate", ""),
                exp.get("cxpStatus", "Pendiente"),
                f"{exp.get('amount', 0.0):.2f}",
                f"{exp.get('cxpRemainingBalance', exp.get('amount', 0.0)):.2f}"
            ])
            
        dest = io.BytesIO()
        dest.write(b'\xef\xbb\xbf')  # UTF-8 BOM
        dest.write(output.getvalue().encode('utf-8'))
        dest.seek(0)
        
        filename = f"cuentas_por_pagar_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.csv"
        return send_file(
            dest,
            mimetype="text/csv",
            as_attachment=True,
            download_name=filename
        )
                    
    return render_template(
        'expenses/cxp.html',
        active_page='expenses_cxp',
        cxp_list=filtered_cxp,
        bank_accounts=DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox),
        total_cxp_pending=total_cxp_pending,
        total_cxp_vencido=total_cxp_vencido,
        today_str=today_str,
        status_filter=status_filter,
        search_query=search_query,
        start_date=start_date,
        end_date=end_date
    )

@web_invoices_bp.route('/expenses/cxp/<expense_id>/pay', methods=['POST'])
def pay_cxp_route(expense_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCXP'):
        return jsonify({"success": False, "message": "No autorizado"}), 403
        
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    data = request.get_json(silent=True) or {}
    amount = float(data.get("amount", 0.0))
    bank_account_id = str(data.get("bankAccountId") or "").strip()
    
    if amount <= 0:
        return jsonify({"success": False, "message": "Monto no válido."}), 400
    if not bank_account_id:
        return jsonify({"success": False, "message": "Debe seleccionar la cuenta bancaria del pago."}), 400
        
    registered_by = session['user'].get('name', 'Usuario Admin')
    success, message = DatabaseService.save_cxp_payment(owner_uid, expense_id, amount, company_id=company_id, registered_by=registered_by, bank_account_id=bank_account_id, sandbox=sandbox, requested_by_uid=session['user'].get('uid', ''))
    
    if success:
        return jsonify({"success": True, "message": message})
    else:
        return jsonify({"success": False, "message": message}), 500

# =========================================================================
# SECUENCIAS FISCALES
# =========================================================================
@web_invoices_bp.route('/sequences')
def list_sequences():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageSequences')):
        return render_template('auth/restricted.html', feature_name="Secuencias Fiscales", required_permission="canManageSequences"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    sequences = DatabaseService.get_sequences(owner_uid, company_id=company_id, sandbox=sandbox)
    sequence_logs = DatabaseService.get_sequence_logs(owner_uid, company_id=company_id, sandbox=sandbox)
    cancellations = DatabaseService.get_cancellations(owner_uid, company_id=company_id, sandbox=sandbox)
    
    default_exp_date = (datetime.now(timezone.utc) + timedelta(days=730)).strftime("%Y-%m-%d") # 2 años
    
    # Alertas del dashboard
    now = datetime.now(timezone.utc)
    low_sequences = [
        s for s in sequences
        if s.get("cantidadDisponible", 0) <= s.get("alertaMinimoDisponible", 0)
        and s.get("estado") == "ACTIVA"
    ]
    expired_count = len([s for s in sequences if s.get("estado") == "EXPIRADA"])
    def _exp_to_dt(v):
        return v.replace(tzinfo=timezone.utc) if isinstance(v, datetime) else datetime.strptime(v[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    def _exp_to_str(v):
        return v.strftime("%Y-%m-%d") if isinstance(v, datetime) else v[:10]
    expiring_soon_count = len([
        s for s in sequences
        if s.get("estado") == "ACTIVA"
        and s.get("fechaExpiracion")
        and _exp_to_str(s["fechaExpiracion"]) > now.strftime("%Y-%m-%d")
        and (_exp_to_dt(s["fechaExpiracion"]) - now).days <= 60
    ])

    _fiscal_types = _all_fiscal_types()
    return render_template(
        'sequences/list.html',
        active_page='sequences',
        sequences=sequences,
        sequence_logs=sequence_logs,
        cancellations=cancellations,
        default_exp_date=default_exp_date,
        low_sequences=low_sequences,
        expired_count=expired_count,
        expiring_soon_count=expiring_soon_count,
        fiscal_types=_fiscal_types,
    )

@web_invoices_bp.route('/sequences/new', methods=['GET', 'POST'])
def new_sequence_route():
    if request.method == 'GET':
        return redirect(url_for('web_invoices.list_sequences'))
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageSequences')):
        return render_template('auth/restricted.html', feature_name="Crear Secuencia Fiscal", required_permission="canManageSequences"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    seq_id = str(uuid.uuid4())
    seq_dict = {
        "tipoComprobante": request.form['tipoComprobante'],
        "prefijo": request.form['tipoComprobante'],
        "secuenciaInicial": int(request.form['secuenciaInicial']),
        "secuenciaFinal": int(request.form['secuenciaFinal']),
        "ultimoConsecutivoUsado": int(request.form['secuenciaInicial']) - 1,
        "alertaMinimoDisponible": int(request.form['alertaMinimoDisponible']),
        "fechaAutorizacion": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "fechaExpiracion": request.form['fechaExpiracion'],
        "numeroAutorizacionDgii": request.form['numeroAutorizacionDgii'],
        "estado": "ACTIVA",
        "ambiente": "SANDBOX" if sandbox else "PRODUCCION",
        "bloqueadaManualmente": False
    }
    
    DatabaseService.save_sequence(owner_uid, seq_id, seq_dict, company_id=company_id, sandbox=sandbox)
    flash('Secuencia fiscal autorizada por la DGII registrada con éxito.', 'success')
    return redirect(url_for('web_invoices.list_sequences'))

@web_invoices_bp.route('/sequences/<seq_id>/toggle-block', methods=['POST'])
def toggle_sequence_block(seq_id):
    if 'user' not in session:
        return jsonify({"success": False, "message": "No autorizado"}), 401
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageSequences')):
        return jsonify({"success": False, "message": "No autorizado"}), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    sequences = DatabaseService.get_sequences(owner_uid, company_id=company_id, sandbox=sandbox)
    seq = next((s for s in sequences if s.get('id') == seq_id), None)
    if not seq:
        return jsonify({"success": False, "message": "Secuencia no encontrada"}), 404

    seq['bloqueadaManualmente'] = not seq.get('bloqueadaManualmente', False)
    DatabaseService.save_sequence(owner_uid, seq_id, seq, company_id=company_id, sandbox=sandbox)

    estado = "bloqueada" if seq['bloqueadaManualmente'] else "desbloqueada"
    return jsonify({"success": True, "message": f"Secuencia {estado} correctamente", "bloqueadaManualmente": seq['bloqueadaManualmente']})

@web_invoices_bp.route('/cancellations/new', methods=['POST'])
def new_cancellation_route():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageSequences')):
        return render_template('auth/restricted.html', feature_name="Anulación de Rangos", required_permission="canManageSequences"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    
    canc_id = str(uuid.uuid4())
    canc_dict = {
        "series": request.form['series'].upper(),
        "startSequence": int(request.form['startSequence']),
        "endSequence": int(request.form['endSequence']),
        "reason": request.form['reason']
    }
    
    res = EcfEmissionService.emit_cancellation(company, canc_dict, sandbox=sandbox)
    
    if res.get("success"):
        DatabaseService.save_cancellation(owner_uid, canc_id, {
            "series": canc_dict["series"],
            "startSequence": canc_dict["startSequence"],
            "endSequence": canc_dict["endSequence"],
            "reason": canc_dict["reason"],
            "status": "Aceptado",
            "cancellationCode": res["cancellationCode"],
            "responseMessage": res["message"]
        }, company_id=company_id, sandbox=sandbox)
        flash(f"¡Anulación de rango procesada exitosamente en la DGII! Código: {res['cancellationCode']}", 'success')
    else:
        flash(f"Fallo al enviar anulación: {res.get('message')}", 'error')
        
    return redirect(url_for('web_invoices.list_sequences'))

# =========================================================================
# CONFIGURACIÓN DE EMPRESA Y EQUIPO
# =========================================================================

@web_invoices_bp.route('/settings')
def settings_center():
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not session.get('selected_company_id'):
        flash('Seleccione una empresa para acceder a su configuración.', 'warning')
        return redirect(url_for('web_auth.select_company'))

    sandbox = session.get('is_sandbox_mode', True)
    environment = Config.DGII_ENVIRONMENT if sandbox else Config.DGII_ENVIRONMENT_PRODUCTION
    is_owner = session.get('user', {}).get('role') == 'owner'

    def can_access(permission):
        return is_owner or check_permission(permission)

    categories = resolve_settings_center(
        active_page='settings_center',
        active_endpoint=request.endpoint,
        check_permission_fn=can_access,
        module_enabled_fn=module_enabled,
        session_data=session,
        environment=environment,
    )
    return render_template(
        'settings/index.html',
        active_page='settings_center',
        settings_categories=categories,
    )

@web_invoices_bp.route('/settings/taxes', methods=['GET', 'POST'])
def tax_settings():
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageTaxes')):
        return render_template('auth/restricted.html', feature_name="Configuración de Impuestos",
                               required_permission="canManageTaxes"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    rules = DatabaseService.get_tax_rules(owner_uid, company_id=company_id)
    config_updated = False

    if request.method == 'POST':
        action = request.form.get('action', 'save')
        if action == 'reset':
            from app.countries.do.tax_rules import DEFAULT_TAX_RULES
            import copy
            rules = copy.deepcopy(DEFAULT_TAX_RULES)
            rules["custom_withholdings"] = []
            rules["updatedBy"] = session.get("user", {}).get("email", "")
            success, error_msg = DatabaseService.save_tax_rules(owner_uid, rules, company_id=company_id)
            if not success:
                flash(f"Error al restaurar: {error_msg}", "error")
            else:
                config_updated = True
        else:
            # ISC rates
            isc = {}
            for codigo, key in [("001", "codigo_001_propina_legal"), ("002", "codigo_002_cdt"),
                                 ("003", "codigo_003_isc_seguros"), ("004", "codigo_004_telecomunicaciones"),
                                 ("005", "codigo_005_primera_placa")]:
                val = request.form.get(f"isc_{codigo}", "")
                if val:
                    isc[key] = float(val) / 100.0

            # RST brackets
            rst_brackets = []
            for i in range(4):
                rate = request.form.get(f"rst_rate_{i}", "")
                fixed = request.form.get(f"rst_fixed_{i}", "")
                if i < 3:
                    limit = request.form.get(f"rst_limit_{i}", "")
                    if limit and rate:
                        rst_brackets.append([float(limit), float(rate) / 100.0, float(fixed or 0)])
                else:
                    if rate:
                        rst_brackets.append([999999999.0, float(rate) / 100.0, float(fixed or 0)])

            existing_custom_withholdings = rules.get("custom_withholdings", []) or []
            rules = {
                "country": request.form.get("country", "RD"),
                "itbis": {
                    "general": float(request.form.get("itbis_general", 0) or 0) / 100.0,
                    "reduced": float(request.form.get("itbis_reduced", 0) or 0) / 100.0,
                },
                "isc": isc,
                "isr_corporate": {
                    "general": float(request.form.get("isr_corporate", 0) or 0) / 100.0,
                    "large_taxpayer": float(request.form.get("isr_large_taxpayer", 0) or 0) / 100.0,
                },
                "withholding_isr": {
                    "goods_services": float(request.form.get("w_isr_goods", 0) or 0) / 100.0,
                    "professional_fees": float(request.form.get("w_isr_professional", 0) or 0) / 100.0,
                    "digital_services_abroad": float(request.form.get("w_isr_digital", 0) or 0) / 100.0,
                    "payments_abroad": float(request.form.get("w_isr_payments", 0) or 0) / 100.0,
                },
                "withholding_itbis": {
                    "corporate_goods": float(request.form.get("w_itbis_corp", 0) or 0) / 100.0,
                    "legal_services": float(request.form.get("w_itbis_legal", 0) or 0) / 100.0,
                    "independent_professionals": float(request.form.get("w_itbis_indep", 0) or 0) / 100.0,
                },
                "rst": {
                    "limit": float(request.form.get("rst_annual_limit", 0) or 0),
                    "brackets": rst_brackets,
                },
                "custom_withholdings": existing_custom_withholdings,
                "updatedBy": session.get("user", {}).get("email", ""),
            }

            custom_items = []
            for index in range(100):
                name = request.form.get(f"custom_name_{index}", "").strip()
                rate = request.form.get(f"custom_rate_{index}", "").strip()
                kind = request.form.get(f"custom_type_{index}", "ISR").upper().strip()
                code = request.form.get(f"custom_code_{index}", "").strip()
                active = request.form.get(f"custom_active_{index}") == "on"
                if not name and not rate:
                    continue
                if not name or kind not in ("ISR", "ITBIS"):
                    flash("Cada retención personalizada requiere nombre y tipo válido.", "error")
                    continue
                try:
                    rate_value = float(rate) / 100.0
                except ValueError:
                    flash(f"La tasa de '{name}' no es válida.", "error")
                    continue
                if rate_value <= 0 or rate_value > 1:
                    flash(f"La tasa de '{name}' debe estar entre 0 y 100%.", "error")
                    continue
                custom_items.append({
                    "code": code or f"custom_{kind.lower()}_{index}",
                    "name": name,
                    "type": kind,
                    "rate": rate_value,
                    "active": active,
                })
            rules["custom_withholdings"] = custom_items
            success, error_msg = DatabaseService.save_tax_rules(owner_uid, rules, company_id=company_id)
            print(f"🔧 tax_settings SAVE: success={success}, error={error_msg}")
            print(f"   rst_annual={rules.get('rst', {}).get('limit')}, brackets_len={len(rules.get('rst', {}).get('brackets', []))}")
            print(f"   rst brackets={rules.get('rst', {}).get('brackets')}")
            if not success:
                flash(f"Error al guardar: {error_msg}", "error")
            else:
                config_updated = True

    rules = DatabaseService.get_tax_rules(owner_uid, company_id=company_id)
    print(f"🔧 tax_settings READ: withholding_isr={rules.get('withholding_isr')}")
    return render_template('settings/taxes.html', active_page='settings',
                           rules=rules, config_updated=config_updated)


@web_invoices_bp.route('/settings/company', methods=['GET', 'POST'])
def company_settings():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageCompanySettings')):
        return render_template('auth/restricted.html', feature_name="Configuración de la Empresa", required_permission="canManageCompanySettings"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    
    if request.method == 'POST':
        # Preservar logoUrl y configuraciones de marca existentes
        existing_profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)

        # ── Validar cambios en RNC, Razón Social o Nombre Comercial si ya hay documentos emitidos ──
        old_rnc = (existing_profile.get('companyRNC') or '').strip()
        old_name = (existing_profile.get('companyName') or '').strip()
        old_trade = (existing_profile.get('tradeName') or '').strip()
        # Los campos RNC/razón social/nombre comercial se deshabilitan en el frontend
        # cuando la empresa ya emitió documentos, por lo que llegan vacíos al POST.
        # Un valor vacío se interpreta como "sin cambios" para no disparar falsos positivos.
        new_rnc = request.form.get('companyRNC', '').strip() or old_rnc
        new_name = request.form.get('companyName', '').strip() or old_name
        new_trade = request.form.get('tradeName', '').strip() or old_trade
        if (new_rnc != old_rnc or new_name != old_name or new_trade != old_trade) and _company_has_issued_documents(owner_uid, sandbox=session.get('is_sandbox_mode', True), company_id=company_id):
            flash(
                'No es posible modificar el RNC ni la Razón Social porque la empresa ya tiene documentos '
                'fiscales emitidos. Para realizar este cambio, contacta al administrador del portal '
                'para un proceso de migración controlada con auditoría.',
                'error'
            )
            return redirect(url_for('web_invoices.company_settings'))
        
        # Procesar certificado nuevo si se carga
        cert_file = request.files.get('certificateFile')
        cert_name = existing_profile.get('certificateName', '')
        cert_ext = existing_profile.get('certificateExtension', '')
        cert_content = existing_profile.get('certificateContent', '')
        
        if cert_file and cert_file.filename:
            import base64
            file_data = cert_file.read()
            filename = cert_file.filename
            ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else 'p12'
            cert_name = filename.rsplit('.', 1)[0]
            cert_ext = f".{ext}"
            cert_content = base64.b64encode(file_data).decode('utf-8')

        cert_password = request.form.get('certificatePassword', '').strip()
        if not cert_password:
            cert_password = existing_profile.get('certificatePassword', '')

        profile_dict = dict(existing_profile or {})
        profile_dict.update({
            "companyName": new_name,
            "companyRNC": new_rnc,
            "companyAddress": request.form.get('companyAddress', ''),
            "companyPhone": request.form.get('companyPhone', ''),
            "companyEmail": request.form.get('companyEmail', ''),
            "tradeName": new_trade,
            "companyType": "associated",
            "province": request.form.get('province', ''),
            "municipality": request.form.get('municipality', ''),
            "country": request.form.get("country", existing_profile.get("country", "DO")),
            "certificateName": cert_name,
            "certificateExtension": cert_ext,
            "certificateContent": cert_content,
            "certificatePassword": cert_password,
            "colorMarca": existing_profile.get('colorMarca', '#10b981'),
            "gradientEnabled": existing_profile.get('gradientEnabled', True),
            "applyColorMarcaUI": existing_profile.get('applyColorMarcaUI', True),
            "applyColorMarcaReports": existing_profile.get('applyColorMarcaReports', True),
            "logoUrl": existing_profile.get('logoUrl', ''),
            "regimenFiscal": DGIIService.normalize_regimen(request.form.get('regimenFiscal', 'General')),
            "rstModality": request.form.get('rstModality', existing_profile.get('rstModality', '')).strip(),
            "openaiApiKey": request.form.get('openaiApiKey', ''),

            "theme": request.form.get('theme', existing_profile.get('theme', 'moderno')),

            "ruiEnabled": request.form.get('ruiEnabled') == 'true',
            "ruiAuthorizationNumber": request.form.get('ruiAuthorizationNumber', '').strip(),
            "ruiAutoGenerate": request.form.get('ruiAutoGenerate') == 'true',
            "ruiAutoGenerateHour": request.form.get('ruiAutoGenerateHour', '23:00').strip(),
            "posToleranceDOP": float(request.form.get('posToleranceDOP') or 0.0),
            "posToleranceUSD": float(request.form.get('posToleranceUSD') or 0.0),
            "certificateSignerName": request.form.get('certificateSignerName', existing_profile.get('certificateSignerName', '')).strip(),
            "certificateSignerPosition": request.form.get('certificateSignerPosition', existing_profile.get('certificateSignerPosition', '')).strip(),
            # DGT / SIRLA / Ministerio de Trabajo
            "rnlNumber": request.form.get('rnlNumber', existing_profile.get('rnlNumber', '')).strip(),
            "economicActivity": request.form.get('economicActivity', existing_profile.get('economicActivity', '')).strip(),
            "propertyValue": float(request.form.get('propertyValue') or existing_profile.get('propertyValue', 0) or 0),
            "insurancePolicy": request.form.get('insurancePolicy', existing_profile.get('insurancePolicy', '')).strip(),
            "employerName": request.form.get('employerName', existing_profile.get('employerName', '')).strip(),
            "employerCedula": request.form.get('employerCedula', existing_profile.get('employerCedula', '')).strip(),
            "representativeName": request.form.get('representativeName', existing_profile.get('representativeName', '')).strip(),
            "representativeCedula": request.form.get('representativeCedula', existing_profile.get('representativeCedula', '')).strip(),
            "sector": request.form.get('sector', existing_profile.get('sector', '')).strip(),
            "plaza": request.form.get('plaza', existing_profile.get('plaza', '')).strip(),
            "fax": request.form.get('fax', existing_profile.get('fax', '')).strip(),
            "zonaFranca": request.form.get('zonaFranca') == 'true',
            "parque": request.form.get('parque', existing_profile.get('parque', '')).strip(),
            "offboardingMode": request.form.get('offboardingMode', existing_profile.get('offboardingMode', 'simple')).strip(),
            "configured": True
        })
        saved = DatabaseService.save_company_profile(owner_uid, profile_dict, company_id=company_id)
        if saved:
            # Refrescar empresas asociadas en sesión para reflejar nombre actualizado en sidebar
            session['user_companies'] = DatabaseService.get_user_companies(session['user']['uid'])
            flash('Ajustes y perfil de empresa actualizados correctamente.', 'success')
        else:
            flash('Error al guardar el perfil. Verifica que los datos no excedan el tamaño permitido.', 'error')
            return redirect(url_for('web_invoices.company_settings'))

        if request.form.get('is_wizard') == 'true':
            # PROCESAR ACTIVOS OPCIONALES DEL WIZARD ONBOARDING
            sandbox = session.get('is_sandbox_mode', True)
            
            # 1. Primer Producto
            w_prod_name = request.form.get('wizard_product_name', '').strip()
            if w_prod_name:
                w_prod_price = float(request.form.get('wizard_product_price') or 0.0)
                w_prod_itbis = float(request.form.get('wizard_product_itbis') or 0.18)
                item_id = str(uuid.uuid4())
                item_dict = {
                    "code": "PROD-001",
                    "type": "Bien",
                    "name": w_prod_name,
                    "price": w_prod_price,
                    "unit": "Unidad",
                    "itbisRate": w_prod_itbis,
                    "minStock": 0.0,
                    "rackLocation": "",
                    "totalStock": 0.0
                }
                DatabaseService.save_item(owner_uid, item_id, item_dict, company_id=company_id, sandbox=sandbox)
                
            # 2. Primer Almacén / Sucursal
            w_branch_name = request.form.get('wizard_branch_name', '').strip()
            if w_branch_name:
                w_branch_code = request.form.get('wizard_branch_code', '').strip() or "001"
                w_branch_address = request.form.get('wizard_branch_address', '').strip() or profile_dict.get("companyAddress", "")
                branch_id = str(uuid.uuid4())
                branch_dict = {
                    "name": w_branch_name,
                    "code": w_branch_code,
                    "address": w_branch_address,
                    "isDefault": True
                }
                DatabaseService.save_branch(owner_uid, branch_id, branch_dict, company_id=company_id, sandbox=sandbox)
                
            # 3. Primer Cliente
            w_client_name = request.form.get('wizard_client_name', '').strip()
            if w_client_name:
                w_client_rnc = request.form.get('wizard_client_rnc', '').strip() or "00300749256"
                w_client_email = request.form.get('wizard_client_email', '').strip()
                client_id = str(uuid.uuid4())
                client_dict = {
                    "rnc": w_client_rnc,
                    "razonSocial": w_client_name,
                    "email": w_client_email,
                    "telefono": "",
                    "direccion": "",
                    "crmNotes": "Cliente creado mediante asistente de Onboarding",
                    "nextContactDate": "",
                    "customer_category": "NORMAL"
                }
                DatabaseService.save_client(owner_uid, client_id, client_dict, company_id=company_id, sandbox=sandbox)
                
            return redirect(url_for('web_invoices.company_settings', onboarding_success='true'))

        return redirect(url_for('web_invoices.company_settings'))
        
    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)

    # Obtener sucursales
    branches = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=session.get('is_sandbox_mode', True))
    # Obtener proyectos
    projects = DatabaseService.get_projects(owner_uid, company_id=company_id, sandbox=session.get('is_sandbox_mode', True), status_filter=None)
    for p in projects:
        p['branchName'] = next((b['name'] for b in branches if b['id'] == p.get('branchId')), '')

    onboarding_success = request.args.get('onboarding_success') == 'true'
    show_wizard = False
    has_issued_documents = _company_has_issued_documents(owner_uid, sandbox=session.get('is_sandbox_mode', True), company_id=company_id)
    sandbox = session.get('is_sandbox_mode', True)
    bank_accounts = DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox)
    accounts_db = DatabaseService.get_chart_of_accounts(owner_uid, company_id=company_id)
    cost_centers = DatabaseService.get_cost_centers(owner_uid, company_id=company_id, sandbox=sandbox)
    active_cost_centers = [cc for cc in cost_centers if cc.get('isActive', True)]
    return render_template('company_settings.html', active_page='settings', profile=profile, branches=branches, projects_list=projects, available_branches=branches, show_wizard=show_wizard, onboarding_success=onboarding_success, has_issued_documents=has_issued_documents, e_cf_provider=Config.E_CF_PROVIDER.lower(), bank_accounts=bank_accounts, accounts=accounts_db, cost_centers=active_cost_centers)

@web_invoices_bp.route('/onboarding', methods=['GET', 'POST'])
def onboarding_wizard():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')

    if not company_id:
        uid = session['user']['uid']
        company_data = {
            "name": "Nueva Empresa",
            "trade_name": "",
            "rnc": "",
            "type": "associated",
            "configured": False,
        }
        company_id = DatabaseService.create_company(owner_uid, company_data)
        if not company_id:
            flash('Error al crear la empresa. Intente de nuevo.', 'error')
            return redirect(url_for('web_dashboard.dashboard'))
        DatabaseService.create_membership(
            uid=uid,
            company_id=company_id,
            role='owner',
            permissions={
                'canManageSettings': True,
                'canManageTeam': True,
                'canManageBilling': True,
                'canManageProducts': True,
                'canExpenses': True,
                'canSales': True,
                'canPOS': True,
            },
            invited_by=''
        )
        session['selected_company_id'] = company_id
        session['selected_owner_uid'] = owner_uid
        session['user']['ownerUID'] = owner_uid
        session.pop('selected_branch_id', None)
        session.pop('available_branches', None)
        session.pop('selected_project_id', None)
        session.pop('available_projects', None)
        session['user_companies'] = DatabaseService.get_user_companies(uid)
    
    if request.method == 'POST':
        existing_profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
        
        cert_file = request.files.get('certificateFile')
        cert_name = existing_profile.get('certificateName', '')
        cert_ext = existing_profile.get('certificateExtension', '')
        cert_content = existing_profile.get('certificateContent', '')
        
        if cert_file and cert_file.filename:
            import base64
            file_data = cert_file.read()
            filename = cert_file.filename
            ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else 'p12'
            cert_name = filename.rsplit('.', 1)[0]
            cert_ext = f".{ext}"
            cert_content = base64.b64encode(file_data).decode('utf-8')

        cert_password = request.form.get('certificatePassword', '').strip()
        if not cert_password:
            cert_password = existing_profile.get('certificatePassword', '')

        profile_dict = dict(existing_profile)
        regimen_normalized = DGIIService.normalize_regimen(request.form.get('regimenFiscal', 'ordinary'))
        use_simulation = request.form.get('useSimulation') == 'true'

        # Defaults inteligentes según régimen fiscal
        if regimen_normalized in ('rst_income', 'rst_purchases', 'rst_agropecuario'):
            defaults = {"defaultEcfType": _by_code("E32").label_with_code, "defaultItbisRate": 0.0}
        elif regimen_normalized == 'ordinary':
            defaults = {"defaultEcfType": _by_code("E31").label_with_code, "defaultItbisRate": 0.18}
        elif regimen_normalized == 'exempt':
            defaults = {"defaultEcfType": _by_code("E32").label_with_code, "defaultItbisRate": 0.0}
        else:
            defaults = {"defaultEcfType": _by_code("E32").label_with_code, "defaultItbisRate": 0.18}

        profile_dict.update({
            "companyName": request.form['companyName'],
            "companyRNC": request.form['companyRNC'],
            "companyAddress": request.form.get('companyAddress', ''),
            "companyPhone": request.form.get('companyPhone', ''),
            "companyEmail": request.form.get('companyEmail', ''),
            "tradeName": request.form.get('tradeName', ''),
            "companyType": "associated",
            "province": request.form.get('province', ''),
            "municipality": request.form.get('municipality', ''),
            "country": request.form.get("country", existing_profile.get("country", "DO")),
            "certificateName": cert_name if not use_simulation else '',
            "certificateExtension": cert_ext if not use_simulation else '',
            "certificateContent": cert_content if not use_simulation else '',
            "certificatePassword": cert_password if not use_simulation else '',
            "regimenFiscal": regimen_normalized,
            "rstModality": request.form.get('rstModality', existing_profile.get('rstModality', '')).strip(),
            "contribuyenteTipo": request.form.get('contribuyenteTipo', 'empresa'),
            "useSimulation": use_simulation,
            "configured": True,
            **defaults
        })
        
        saved = DatabaseService.save_company_profile(owner_uid, profile_dict, company_id=company_id)
        if not saved:
            flash('Error al guardar el perfil durante el onboarding. Intenta de nuevo.', 'error')
            return redirect(url_for('web_invoices.onboarding_wizard'))
        session['user_companies'] = DatabaseService.get_user_companies(session['user']['uid'])
        session['company_context'] = {
            'company_id': company_id,
            'owner_uid': owner_uid,
            'company_name': request.form['companyName'],
            'rnc': request.form['companyRNC'],
            'plan_id': '',
            'plan_name': '',
            'role': 'owner',
            'permissions': {
                'canManageSettings': True, 'canManageTeam': True,
                'canManageBilling': True, 'canManageProducts': True,
                'canExpenses': True, 'canSales': True, 'canPOS': True,
            },
            'is_sandbox': session.get('is_sandbox_mode', False),
            'branch_id': session.get('selected_branch_id'),
        }
        flash('¡Onboarding completado con éxito!', 'success')
        return redirect(url_for('web_dashboard.dashboard'))

    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    return render_template('onboarding_wizard.html', profile=profile)


@web_invoices_bp.route('/onboarding/skip', methods=['POST'])
def onboarding_skip():
    if 'user' not in session:
        return jsonify({"success": False, "error": "No autorizado"}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')

    if not company_id:
        uid = session['user']['uid']
        company_data = {
            "name": "Mi Empresa",
            "trade_name": "",
            "rnc": "000000000",
            "type": "associated",
            "configured": False,
        }
        company_id = DatabaseService.create_company(owner_uid, company_data)
        if not company_id:
            return jsonify({"success": False, "error": "Error al crear la empresa."}), 500
        DatabaseService.create_membership(
            uid=uid,
            company_id=company_id,
            role='owner',
            permissions={
                'canManageSettings': True,
                'canManageTeam': True,
                'canManageBilling': True,
                'canManageProducts': True,
                'canExpenses': True,
                'canSales': True,
                'canPOS': True,
            },
            invited_by=''
        )
        session['selected_company_id'] = company_id
        session['selected_owner_uid'] = owner_uid
        session['user']['ownerUID'] = owner_uid
        session.pop('selected_branch_id', None)
        session.pop('available_branches', None)
        session.pop('selected_project_id', None)
        session.pop('available_projects', None)
        session['user_companies'] = DatabaseService.get_user_companies(uid)

    existing_profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    profile_dict = dict(existing_profile)
    body = request.get_json(silent=True) or {}
    profile_dict.update({
        "companyName": profile_dict.get("companyName") or body.get("companyName", "Mi Empresa"),
        "companyRNC": profile_dict.get("companyRNC") or "000000000",
        "companyType": "associated",
        "country": profile_dict.get("country", "DO"),
        "regimenFiscal": "ordinary",
        "defaultEcfType": "E-CF (E31) – Factura de Crédito Fiscal",
        "defaultItbisRate": 0.18,
        "useSimulation": True,
        "configured": True,
    })

    saved = DatabaseService.save_company_profile(owner_uid, profile_dict, company_id=company_id)
    if not saved:
        return jsonify({"success": False, "error": "Error al guardar el perfil."})
    session['is_sandbox_mode'] = True
    session['user_companies'] = DatabaseService.get_user_companies(session['user']['uid'])
    if session.get('selected_company_id'):
        ctx = DatabaseService.get_company_context(
            session['user']['uid'],
            session['selected_company_id']
        )
        session['company_context'] = ctx
    return jsonify({"success": True})


@web_invoices_bp.route('/settings/company/generate-api-key', methods=['POST'])
def generate_company_api_key():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canModifySettings'):
        return render_template('auth/restricted.html', feature_name="Configuración de la Empresa", required_permission="canModifySettings"), 403
    
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    new_key = DatabaseService.generate_api_key(owner_uid, company_id=company_id)
    if new_key:
        flash('¡Nueva API Key generada con éxito!', 'success')
    else:
        flash('Ocurrió un error al generar la API Key.', 'error')
    return redirect(url_for('web_invoices.company_settings'))

@web_invoices_bp.route('/settings/company/brand', methods=['POST'])
def save_company_brand_settings():
    if 'user' not in session: return jsonify({"error": "No autorizado"}), 401
    if not check_permission('canModifySettings'): return jsonify({"error": "No autorizado"}), 403

    try:
        owner_uid = session['user']['ownerUID']
        company_id = session.get('selected_company_id')
        existing_profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
        if not existing_profile:
            return jsonify({"success": False, "error": "Perfil de empresa no encontrado."}), 404

        if 'colorMarca' in request.form:
            existing_profile['colorMarca'] = request.form.get('colorMarca')
        if 'gradientEnabled' in request.form:
            existing_profile['gradientEnabled'] = request.form.get('gradientEnabled') == 'true'
        if 'applyColorMarcaUI' in request.form:
            existing_profile['applyColorMarcaUI'] = request.form.get('applyColorMarcaUI') == 'true'
        if 'applyColorMarcaReports' in request.form:
            existing_profile['applyColorMarcaReports'] = request.form.get('applyColorMarcaReports') == 'true'
        if 'theme' in request.form:
            existing_profile['theme'] = request.form.get('theme')
            
        logo_file = request.files.get('logoFile')
        if logo_file and logo_file.filename:
            import base64
            file_data = logo_file.read()
            content_type = logo_file.content_type or "image/png"
            original_ext = logo_file.filename.rsplit('.', 1)[-1].lower() if '.' in logo_file.filename else 'png'

            # Normalizar el logo (re-escalar + optimizar) para que sea liviano y
            # siempre quepa en el base64 / Firestore.
            try:
                from app.utils.images import normalize_logo_image
                file_data, mime_type, ext = normalize_logo_image(file_data, content_type)
            except ValueError:
                return jsonify({"success": False, "error": "La imagen no es válida o excede 5 MB."}), 400
            except Exception:
                # Si la normalización falla, usar el archivo original sin bloquear el flujo.
                mime_type = content_type
                ext = original_ext

            dest_path = f"users/{owner_uid}/company/logo_{uuid.uuid4().hex[:8]}.{ext}"
            existing_profile['logoStoragePath'] = dest_path
            existing_profile['logoUrl'] = DatabaseService.upload_file_to_storage(file_data, dest_path, mime_type)
            b64 = base64.b64encode(file_data).decode('utf-8')
            if len(b64) < 800000:
                existing_profile['logoBase64'] = b64
            else:
                existing_profile['logoBase64'] = ''

        if request.form.get('removeLogo') == 'true':
            existing_profile['logoUrl'] = ''
            existing_profile['logoBase64'] = ''
            existing_profile['logoStoragePath'] = ''

        saved = DatabaseService.save_company_profile(owner_uid, existing_profile, company_id=company_id)
        if not saved:
            return jsonify({"success": False, "error": "No se pudo guardar el perfil. Verifica el tamaño del archivo o intenta de nuevo."}), 500

        from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_EMPRESA
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action=ACTION_UPDATE,
            module=MODULE_EMPRESA,
            entity_id=owner_uid,
            entity_label="Configuración de apariencia y marca de empresa actualizada",
            user_session=session.get('user', {}),
            after=existing_profile,
            sandbox=True
        )
        return jsonify({"success": True, "profile": existing_profile})
    except Exception as e:
        print(f"❌ Error en save_company_brand_settings: {e}")
        return jsonify({"success": False, "error": f"Error interno: {str(e)[:200]}"}), 500


@web_invoices_bp.route('/settings/company/certifications', methods=['POST'])
def save_certification_settings():
    if 'user' not in session:
        return jsonify({"error": "No autorizado"}), 401
    if not check_permission('canModifySettings'):
        return jsonify({"error": "No autorizado"}), 403

    try:
        owner_uid = session['user']['ownerUID']
        company_id = session.get('selected_company_id')
        existing_profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
        if not existing_profile:
            return jsonify({"success": False, "error": "Perfil de empresa no encontrado."}), 404

        if 'certificateSignerName' in request.form:
            existing_profile['certificateSignerName'] = request.form.get('certificateSignerName', '').strip()
        if 'certificateSignerPosition' in request.form:
            existing_profile['certificateSignerPosition'] = request.form.get('certificateSignerPosition', '').strip()

        stamp_file = request.files.get('stampFile')
        if stamp_file and stamp_file.filename:
            import base64
            file_data = stamp_file.read()
            mime_type = stamp_file.content_type or "image/png"
            ext = stamp_file.filename.rsplit('.', 1)[-1].lower() if '.' in stamp_file.filename else 'png'
            dest_path = f"users/{owner_uid}/company/stamp_{uuid.uuid4().hex[:8]}.{ext}"
            existing_profile['stampUrl'] = DatabaseService.upload_file_to_storage(file_data, dest_path, mime_type)
            existing_profile['stampStoragePath'] = dest_path
            b64 = base64.b64encode(file_data).decode('utf-8')
            existing_profile['stampBase64'] = b64 if len(b64) < 800000 else ''

        if request.form.get('removeStamp') == 'true':
            existing_profile['stampUrl'] = ''
            existing_profile['stampStoragePath'] = ''
            existing_profile['stampBase64'] = ''

        signature_file = request.files.get('signatureFile')
        if signature_file and signature_file.filename:
            import base64
            file_data = signature_file.read()
            mime_type = signature_file.content_type or "image/png"
            ext = signature_file.filename.rsplit('.', 1)[-1].lower() if '.' in signature_file.filename else 'png'
            dest_path = f"users/{owner_uid}/company/signature_{uuid.uuid4().hex[:8]}.{ext}"
            existing_profile['signatureUrl'] = DatabaseService.upload_file_to_storage(file_data, dest_path, mime_type)
            existing_profile['signatureStoragePath'] = dest_path
            b64 = base64.b64encode(file_data).decode('utf-8')
            existing_profile['signatureBase64'] = b64 if len(b64) < 800000 else ''

        if request.form.get('removeSignature') == 'true':
            existing_profile['signatureUrl'] = ''
            existing_profile['signatureStoragePath'] = ''
            existing_profile['signatureBase64'] = ''

        saved = DatabaseService.save_company_profile(owner_uid, existing_profile, company_id=company_id)
        if not saved:
            return jsonify({"success": False, "error": "No se pudo guardar. Verifica el tamaño del archivo."}), 500

        from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_EMPRESA
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action=ACTION_UPDATE,
            module=MODULE_EMPRESA,
            entity_id=owner_uid,
            entity_label="Configuración de certificaciones laborales actualizada",
            user_session=session.get('user', {}),
            after=existing_profile,
            sandbox=True
        )
        return jsonify({"success": True, "profile": existing_profile})
    except Exception as e:
        print(f"Error en save_certification_settings: {e}")
        return jsonify({"success": False, "error": f"Error interno: {str(e)[:200]}"}), 500


@web_invoices_bp.route('/settings/team', methods=['GET'])
def team_settings():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageUsers')):
        flash('No tienes permisos para administrar usuarios.', 'error')
        return redirect(url_for('web_dashboard.dashboard'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id') or DatabaseService._resolve_company_id(owner_uid)
    team = DatabaseService.get_team_members(owner_uid, company_id=company_id)
    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    user_limit = int(profile.get('userLimit', 2)) if profile else 2
    return render_template('team_settings.html', active_page='team_settings', team=team,
                           user_limit=user_limit,
                           ROLES_PRESETS=ROLES_PRESETS, PERMISSION_GROUPS=PERMISSION_GROUPS)

@web_invoices_bp.route('/settings/team/new', methods=['POST'])
def add_team_member():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageUsers')):
        flash('No tienes permisos para administrar usuarios.', 'error')
        return redirect(url_for('web_invoices.team_settings'))
    
    owner_uid = session['user']['ownerUID']
    company_id = request.form.get('company_id') or session.get('selected_company_id') or DatabaseService._resolve_company_id(owner_uid)
    
    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    inviting_company_name = (profile.get("companyName") or profile.get("name", "Nueva Empresa")) if profile else "Nueva Empresa"
    
    # Resolver límite de usuarios: perfil -> plan de la empresa
    user_limit = None
    if profile:
        user_limit = profile.get('userLimit')
        if user_limit is None:
            plan_id = profile.get('planId') or profile.get('plan_id')
            if plan_id:
                plan_data = DatabaseService.get_plan(plan_id)
                if plan_data and 'userLimit' in plan_data:
                    user_limit = plan_data.get('userLimit')
    if user_limit is None:
        user_limit = 2
    else:
        user_limit = int(user_limit)

    team = DatabaseService.get_team_members(owner_uid, company_id=company_id)
    # len(team) ya incluye al propietario y a los colaboradores registrados
    additional_user_cost = float(profile.get('additionalUserCost', 0.0) or 0.0) if profile else 0.0
    is_exceeding_user_limit = (user_limit > 0 and len(team) >= user_limit)

    from app.utils.plan_limits import is_resource_excess_blocked
    if is_resource_excess_blocked(profile, 'users') and is_exceeding_user_limit:
        flash(f'No se puede crear el usuario. Has alcanzado el límite de {user_limit} colaboradores contratados en tu plan y tienes bloqueada la creación de usuarios adicionales en tu suscripción. Puedes habilitar adicionales en Suscripción.', 'error')
        return redirect(url_for('web_invoices.team_settings'))
    
    name = request.form['name']
    email = request.form['email']
    password = request.form['password']
    
    role = request.form.get('role', 'personalizado')
    permissions = {}
    for k in ALL_PERMISSION_KEYS:
        permissions[k] = k in request.form

    try:
        # Registrar usuario en Firebase Auth & Firestore asociándolo a la empresa activa
        profile = DatabaseService.register_user(
            email=email,
            password=password,
            name=name,
            role="employee",
            owner_uid=owner_uid,
            company_id=company_id
        )
        # Actualizar permisos según rol + overrides (sincroniza también company_memberships)
        DatabaseService.update_employee_permissions(profile['uid'], permissions, role=role, company_id=company_id)
        
        from app.services.audit_service import AuditService, ACTION_CREATE, MODULE_USUARIOS
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action=ACTION_CREATE,
            module=MODULE_USUARIOS,
            entity_id=profile['uid'],
            entity_label=f"Nuevo colaborador registrado: {name} ({email})",
            user_session=session.get('user', {}),
            after={"uid": profile['uid'], "name": name, "email": email, "permissions": permissions},
            sandbox=True
        )
        try:
            from flask import current_app
            if current_app.config.get("SMTP_USER") and current_app.config.get("SMTP_PASSWORD"):
                from app.services.mailer import Mailer
                Mailer.send(
                    app=current_app._get_current_object(),
                    to_email=email,
                    subject=f"{inviting_company_name} — Has sido vinculado como colaborador",
                    html_body=f"<h3>Hola {name},</h3>"
                              f"<p>Has sido vinculado como colaborador de <strong>{inviting_company_name}</strong>.</p>"
                              f"<p>Tu email de acceso es: <strong>{email}</strong></p>"
                              f"<p>Accede al sistema para comenzar a colaborar.</p>",
                    category='notification',
                )
        except Exception:
            pass
        if is_exceeding_user_limit and additional_user_cost > 0:
            flash(f'Colaborador {name} registrado exitosamente. Has superado el límite de {user_limit} usuarios contratados; se aplicará un cargo adicional de USD ${additional_user_cost:,.2f}/mes en tu próxima facturación.', 'warning')
        elif is_exceeding_user_limit:
            flash(f'Colaborador {name} registrado exitosamente. Has superado el límite de {user_limit} usuarios contratados en tu plan.', 'info')
        else:
            flash(f'Colaborador {name} registrado y vinculado exitosamente.', 'success')
    except Exception as e:
        flash(f'Error al registrar colaborador: {str(e)}', 'error')
        
    return redirect(url_for('web_invoices.team_settings'))

@web_invoices_bp.route('/settings/branches/save', methods=['POST'])
def save_branch_route():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageCompanySettings')):
        flash('No tienes permisos.', 'error')
        return redirect(url_for('web_invoices.company_settings'))
    
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    branch_limit = int(profile.get('branchLimit', 0)) if profile else 0
    additional_branch_cost = float(profile.get('additionalBranchCost', 0.0) or 0.0) if profile else 0.0
    is_new = not request.form.get('id')
    is_exceeding_branch_limit = False
    if branch_limit > 0 and is_new:
        branches = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=sandbox)
        if len(branches) >= branch_limit:
            is_exceeding_branch_limit = True

    from app.utils.plan_limits import is_resource_excess_blocked
    if is_resource_excess_blocked(profile, 'branches') and is_exceeding_branch_limit:
        flash(f"No se puede crear la sucursal. Has alcanzado el límite de {branch_limit} sucursales contratadas en tu plan y tienes bloqueada la creación de sucursales adicionales en tu suscripción. Puedes habilitar adicionales en Suscripción.", 'error')
        return redirect(url_for('web_invoices.company_settings'))

    branch_id = request.form.get('id') or str(uuid.uuid4())
    branch_dict = {
        "name": request.form.get('name', ''),
        "code": request.form.get('code', ''),
        "address": request.form.get('address', ''),
        "isDefault": request.form.get('isDefault') == 'true'
    }
    
    DatabaseService.save_branch(owner_uid, branch_id, branch_dict, company_id=company_id, sandbox=sandbox)
    if is_exceeding_branch_limit and additional_branch_cost > 0:
        flash(f"Sucursal '{branch_dict['name']}' guardada correctamente. Has superado el límite de {branch_limit} sucursales contratadas; se aplicará un cargo adicional de USD ${additional_branch_cost:,.2f}/mes en tu próxima facturación.", 'warning')
    elif is_exceeding_branch_limit:
        flash(f"Sucursal '{branch_dict['name']}' guardada correctamente. Has superado el límite de {branch_limit} sucursales contratadas en tu plan.", 'info')
    else:
        flash(f"Sucursal '{branch_dict['name']}' guardada correctamente.", 'success')
    return redirect(url_for('web_invoices.company_settings'))

@web_invoices_bp.route('/settings/branches/<branch_id>/delete', methods=['POST'])
def delete_branch_route(branch_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageCompanySettings')):
        flash('No tienes permisos.', 'error')
        return redirect(url_for('web_invoices.company_settings'))
    
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    # Prevenir eliminar la sucursal predeterminada si es la unica, o si isDefault
    branches = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=sandbox)
    branch = next((b for b in branches if b['id'] == branch_id), None)
    if not branch:
        flash("Sucursal no encontrada.", 'error')
        return redirect(url_for('web_invoices.company_settings'))
        
    if branch.get('isDefault') and len(branches) > 1:
        flash("No puedes eliminar la sucursal principal. Marca otra como principal primero.", 'error')
        return redirect(url_for('web_invoices.company_settings'))
        
    if len(branches) <= 1:
        flash("No puedes eliminar la única sucursal.", 'error')
        return redirect(url_for('web_invoices.company_settings'))

    DatabaseService.delete_branch(owner_uid, branch_id, company_id=company_id, sandbox=sandbox)
    flash("Sucursal eliminada.", 'success')
    return redirect(url_for('web_invoices.company_settings'))

@web_invoices_bp.route('/settings/projects/save', methods=['POST'])
def save_project_route():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageCompanySettings')):
        flash('No tienes permisos.', 'error')
        return redirect(url_for('web_invoices.company_settings'))
    
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    is_new = not request.form.get('project_id')
    project_id = request.form.get('project_id') or str(uuid.uuid4())
    start_date = request.form.get('startDate', '').strip()
    
    # Fecha de inicio obligatoria solo para proyectos nuevos
    if is_new and not start_date:
        flash('La fecha de inicio del proyecto es obligatoria.', 'error')
        return redirect(url_for('web_invoices.company_settings'))
    
    project_dict = {
        "name": request.form.get('name', ''),
        "code": request.form.get('code', ''),
        "description": request.form.get('description', ''),
        "branchId": request.form.get('branchId', ''),
        "isDefault": request.form.get('isDefault') == 'true',
        "status": 'open',
        "startDate": start_date,
        "endDate": request.form.get('endDate', '').strip()
    }
    
    # Si es un proyecto existente, preservar el estado actual (no se cambia desde el formulario)
    if not is_new:
        existing = DatabaseService.get_project(owner_uid, project_id, company_id=company_id, sandbox=sandbox)
        if existing:
            project_dict['status'] = existing.get('status', 'open')
    
    DatabaseService.save_project(owner_uid, project_id, project_dict, company_id=company_id, sandbox=sandbox)
    flash(f"Proyecto '{project_dict['name']}' guardado correctamente.", 'success')
    return redirect(url_for('web_invoices.company_settings'))


@web_invoices_bp.route('/settings/projects/<project_id>/toggle-status', methods=['POST'])
def toggle_project_status(project_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageCompanySettings')):
        flash('No tienes permisos.', 'error')
        return redirect(url_for('web_invoices.company_settings'))
    
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    project = DatabaseService.get_project(owner_uid, project_id, company_id=company_id, sandbox=sandbox)
    if not project:
        flash('Proyecto no encontrado.', 'error')
        return redirect(url_for('web_invoices.company_settings'))
    
    new_status = 'closed' if project.get('status', 'open') == 'open' else 'open'
    project['status'] = new_status
    DatabaseService.save_project(owner_uid, project_id, project, company_id=company_id, sandbox=sandbox)
    
    msg = f"Proyecto '{project['name']}' {'cerrado' if new_status == 'closed' else 'reabierto'} correctamente."
    flash(msg, 'success')
    return redirect(url_for('web_invoices.company_settings'))

@web_invoices_bp.route('/settings/projects/<project_id>/delete', methods=['POST'])
def delete_project_route(project_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageCompanySettings')):
        flash('No tienes permisos.', 'error')
        return redirect(url_for('web_invoices.company_settings'))
    
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    DatabaseService.delete_project(owner_uid, project_id, company_id=company_id, sandbox=sandbox)
    flash("Proyecto eliminado.", 'success')
    return redirect(url_for('web_invoices.company_settings'))

@web_invoices_bp.route('/settings/team/<employee_uid>/permissions', methods=['POST'])
def update_team_member_permissions(employee_uid):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageUsers')):
        flash('No tienes permisos de propietario.', 'error')
        return redirect(url_for('web_invoices.team_settings'))
    
    owner_uid = session['user']['ownerUID']
    if employee_uid == owner_uid:
        flash('Los detalles del propietario no pueden ser modificados.', 'error')
        return redirect(url_for('web_invoices.team_settings'))

    permissions = {}
    for k in ALL_PERMISSION_KEYS:
        permissions[k] = k in request.form

    avatar_file = request.files.get('avatar')
    if avatar_file and avatar_file.filename:
        from werkzeug.utils import secure_filename
        import uuid
        
        filename = secure_filename(avatar_file.filename)
        unique_filename = f"{uuid.uuid4().hex}_{filename}"
        owner_uid = session['user'].get('ownerUID', session['user']['uid'])
        destination_path = f"users/{owner_uid}/avatars/{unique_filename}"
        
        avatar_file.seek(0)
        file_bytes = avatar_file.read()
        content_type = avatar_file.content_type
        
        try:
            profile_image_url = DatabaseService.upload_file_to_storage(
                file_bytes, destination_path, content_type
            )
            # Actualizamos también la URL de la imagen de perfil en el documento
            from app.services.db_service import db_firestore
            db_firestore.collection("users").document(employee_uid).collection("config").document("user_profile").update({
                "profileImageUrl": profile_image_url
            })
        except Exception as e:
            flash(f"Error al subir avatar: {str(e)}", "error")
    
    role = request.form.get('role', '')
    company_id = session.get('selected_company_id')
    if DatabaseService.update_employee_permissions(employee_uid, permissions, role=role or None, company_id=company_id, owner_uid=owner_uid):
        from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_USUARIOS
        AuditService.log_from_request(
            owner_uid=session['user']['ownerUID'],
            action=ACTION_UPDATE,
            module=MODULE_USUARIOS,
            entity_id=employee_uid,
            entity_label=f"Permisos de colaborador actualizados (ID: {employee_uid})",
            user_session=session.get('user', {}),
            after=permissions,
            sandbox=True
        )
        flash('Permisos del colaborador actualizados con éxito.', 'success')
    else:
        flash('Error al actualizar permisos.', 'error')
        
    return redirect(url_for('web_invoices.team_settings'))

@web_invoices_bp.route('/settings/team/<employee_uid>/delete', methods=['POST'])
def delete_team_member_route(employee_uid):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageUsers')):
        flash('No tienes permisos para administrar usuarios.', 'error')
        return redirect(url_for('web_invoices.team_settings'))
    
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id') or DatabaseService._resolve_company_id(owner_uid)

    if employee_uid == owner_uid:
        flash('El propietario de la empresa no puede ser desvinculado.', 'error')
        return redirect(url_for('web_invoices.team_settings'))
    
    if DatabaseService.delete_team_member(owner_uid, employee_uid, company_id=company_id):
        from app.services.audit_service import AuditService, ACTION_DELETE, MODULE_USUARIOS
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action=ACTION_DELETE,
            module=MODULE_USUARIOS,
            entity_id=employee_uid,
            entity_label=f"Colaborador desvinculado (ID: {employee_uid})",
            user_session=session.get('user', {}),
            sandbox=True
        )
        flash('Colaborador desvinculado de tu equipo.', 'success')
    else:
        flash('Error al desvincular colaborador.', 'error')
        
    return redirect(url_for('web_invoices.team_settings'))

# ═══════════════════════════════════════════════════════════════════════
# NUEVAS RUTAS — Detalle de usuario, permisos, estado, reset password
# ═══════════════════════════════════════════════════════════════════════

@web_invoices_bp.route('/settings/team/<employee_uid>', methods=['GET'])
def team_member_detail(employee_uid):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageUsers')):
        flash('No tienes permisos para administrar usuarios.', 'error')
        return redirect(url_for('web_dashboard.dashboard'))
    owner_uid = session['user']['ownerUID']
    if employee_uid == owner_uid:
        flash('Los detalles del propietario no están disponibles desde la gestión de equipo.', 'error')
        return redirect(url_for('web_invoices.team_settings'))
    company_id = session.get('selected_company_id') or DatabaseService._resolve_company_id(owner_uid)
    member = DatabaseService.get_team_member_detail(owner_uid, employee_uid, company_id=company_id)
    if not member:
        flash('Colaborador no encontrado.', 'error')
        return redirect(url_for('web_invoices.team_settings'))
    from app.services.audit_service import AuditService
    activity = AuditService.get_user_recent_activity(owner_uid, employee_uid, limit=10)
    return render_template('user_detail.html', active_page='team_settings', member=member, activity=activity,
                           ROLES_PRESETS=ROLES_PRESETS, PERMISSION_GROUPS=PERMISSION_GROUPS)

@web_invoices_bp.route('/settings/team/<employee_uid>/permissions', methods=['POST'])
def update_team_member_permissions_v2(employee_uid):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageUsers')):
        flash('No tienes permisos para administrar usuarios.', 'error')
        return redirect(url_for('web_invoices.team_settings'))

    owner_uid = session['user']['ownerUID']
    if employee_uid == owner_uid:
        flash('Los detalles del propietario no pueden ser modificados.', 'error')
        return redirect(url_for('web_invoices.team_settings'))

    role = request.form.get('role', 'personalizado')
    permissions = {}
    for k in ALL_PERMISSION_KEYS:
        permissions[k] = k in request.form

    company_id = session.get('selected_company_id') or DatabaseService._resolve_company_id(owner_uid)
    if DatabaseService.update_employee_permissions(employee_uid, permissions, role=role, company_id=company_id, owner_uid=owner_uid):
        from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_USUARIOS
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action=ACTION_UPDATE,
            module=MODULE_USUARIOS,
            entity_id=employee_uid,
            entity_label=f"Permisos de colaborador actualizados (rol: {role})",
            user_session=session.get('user', {}),
            after={"role": role, **permissions},
            sandbox=True,
        )
        flash('Permisos actualizados con éxito.', 'success')
    else:
        flash('Error al actualizar permisos.', 'error')
    return redirect(url_for('web_invoices.team_member_detail', employee_uid=employee_uid))

@web_invoices_bp.route('/settings/team/<employee_uid>/reset-password', methods=['POST'])
def reset_team_member_password(employee_uid):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageUsers')):
        return jsonify({"success": False, "error": "No autorizado"}), 403

    owner_uid = session['user']['ownerUID']
    if employee_uid == owner_uid:
        return jsonify({"success": False, "error": "Los detalles del propietario no pueden modificarse desde la gestión de equipo"}), 403
    company_id = session.get('selected_company_id') or DatabaseService._resolve_company_id(owner_uid)
    member = DatabaseService.get_team_member_detail(owner_uid, employee_uid, company_id=company_id)
    if not member:
        return jsonify({"success": False, "error": "Colaborador no encontrado"}), 404

    email = member.get("email", "")
    if not email:
        return jsonify({"success": False, "error": "El colaborador no tiene correo electrónico"}), 400

    if not Config.FIREBASE_API_KEY:
        return jsonify({"success": False, "error": "Función no disponible"}), 503

    try:
        import requests as http_requests
        url = f"https://identitytoolkit.googleapis.com/v1/accounts:sendOobCode?key={Config.FIREBASE_API_KEY}"
        res = http_requests.post(url, json={
            "requestType": "PASSWORD_RESET",
            "email": email,
        }, timeout=10)
        if res.status_code == 200:
            from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_USUARIOS
            AuditService.log_from_request(
                owner_uid=owner_uid,
                action=ACTION_UPDATE,
                module=MODULE_USUARIOS,
                entity_id=employee_uid,
                entity_label=f"Correo de recuperación enviado a {email}",
                user_session=session.get('user', {}),
                sandbox=True,
            )
            flash(f"Correo de recuperación enviado a {email}.", 'success')
        else:
            flash("Error al enviar el correo de recuperación.", 'error')
    except Exception as e:
        flash(f"Error de conexión: {e}", 'error')

    return redirect(url_for('web_invoices.team_member_detail', employee_uid=employee_uid))

@web_invoices_bp.route('/settings/team/<employee_uid>/toggle-status', methods=['POST'])
def toggle_team_member_status(employee_uid):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageUsers')):
        flash('No tienes permisos para administrar usuarios.', 'error')
        return redirect(url_for('web_invoices.team_settings'))

    owner_uid = session['user']['ownerUID']
    if employee_uid == owner_uid:
        flash('El estado del propietario no puede ser modificado.', 'error')
        return redirect(url_for('web_invoices.team_settings'))
    company_id = session.get('selected_company_id') or DatabaseService._resolve_company_id(owner_uid)
    new_status = request.form.get('status', 'active')
    if new_status not in ('active', 'suspended', 'pending'):
        new_status = 'active'

    if DatabaseService.update_employee_status(owner_uid, employee_uid, new_status, company_id=company_id):
        from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_USUARIOS
        AuditService.log_from_request(
            owner_uid=owner_uid,
            action=ACTION_UPDATE,
            module=MODULE_USUARIOS,
            entity_id=employee_uid,
            entity_label=f"Estado cambiado a {new_status}",
            user_session=session.get('user', {}),
            after={"status": new_status},
            sandbox=True,
        )
        flash(f"Estado actualizado a '{new_status}'.", 'success')
    else:
        flash("Error al actualizar estado.", 'error')

    return redirect(url_for('web_invoices.team_member_detail', employee_uid=employee_uid))

@web_invoices_bp.route('/settings/team/<employee_uid>/activity', methods=['GET'])
def team_member_activity(employee_uid):
    """API endpoint para obtener actividad de un usuario (futura expansión)."""
    if 'user' not in session: return jsonify({"error": "No autorizado"}), 401
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canManageUsers')):
        return jsonify({"error": "No autorizado"}), 403
    if employee_uid == session['user']['ownerUID']:
        return jsonify({"error": "La actividad del propietario no está disponible desde la gestión de equipo"}), 403
    from app.services.audit_service import AuditService
    limit = request.args.get('limit', 10, type=int)
    activity = AuditService.get_user_recent_activity(session['user']['ownerUID'], employee_uid, limit=limit)
    return jsonify({"activity": activity})

@web_invoices_bp.route('/settings/company/export', methods=['POST'])
def export_company_data():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canExportData')):
        return render_template('auth/restricted.html', feature_name="Exportación de Datos", required_permission="canExportData"), 403
    
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    selected_sections = request.form.getlist('sections')
    if not selected_sections:
        flash('Debes seleccionar al menos una sección para exportar.', 'error')
        return redirect(url_for('web_invoices.company_settings'))
    
    import io
    import csv
    import zipfile
    from datetime import datetime
    
    def build_clients_csv():
        output = io.StringIO()
        writer = csv.writer(output, quoting=csv.QUOTE_ALL)
        writer.writerow(["ID", "RNC/Cedula", "Razon Social", "Email", "Telefono", "Direccion", "Notas CRM", "Proximo Contacto", "Creado En"])
        clients = DatabaseService.get_clients(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
        for c in clients:
            writer.writerow([
                c.get("id", ""),
                c.get("rnc", ""),
                c.get("razonSocial", ""),
                c.get("email", ""),
                c.get("telefono", ""),
                c.get("direccion", ""),
                c.get("crmNotes", ""),
                c.get("nextContactDate", ""),
                c.get("createdAt", "")
            ])
        return output.getvalue()

    def build_products_csv():
        output = io.StringIO()
        writer = csv.writer(output, quoting=csv.QUOTE_ALL)
        writer.writerow(["ID", "Codigo", "Tipo", "Nombre", "Precio", "Unidad", "Tasa ITBIS", "Stock Minimo", "Ubicacion Estanteria", "Stock Total", "Creado En", "Precio Costo", "Categoria", "Codigo de Barra", "Codigo Impuesto Selectivo", "Tasa Impuesto Selectivo", "Proveedor", "Precio Mayorista", "Marca", "Stock Maximo", "Imagen URL", "Estado"])
        products = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
        for p in products:
            writer.writerow([
                p.get("id", ""),
                p.get("code", ""),
                p.get("type", ""),
                p.get("name", ""),
                f"{p.get('price', 0.0):.2f}",
                p.get("unit", ""),
                f"{p.get('itbisRate', 0.18):.2f}",
                f"{p.get('minStock', 0.0):.2f}",
                p.get("rackLocation", ""),
                f"{p.get('totalStock', 0.0):.2f}",
                p.get("createdAt", ""),
                f"{p.get('costPrice', 0.0):.2f}",
                p.get("categoryId", "general"),
                p.get("barcode", ""),
                p.get("codigoImpuesto", ""),
                f"{p.get('tasaImpuestoAdicional', 0.0):.2f}",
                p.get("supplierName", ""),
                f"{p.get('wholesalePrice', 0.0):.2f}",
                p.get("brand", ""),
                f"{p.get('maxStock', 0.0):.2f}",
                p.get("imageUrl", ""),
                "Activo" if p.get("isActive", True) else "Inactivo"
            ])
        return output.getvalue()

    def build_quotes_csv():
        output = io.StringIO()
        writer = csv.writer(output, quoting=csv.QUOTE_ALL)
        writer.writerow(["ID", "Numero Cotizacion", "Fecha", "Fecha Vencimiento", "ID Cliente", "Nombre Cliente", "RNC Cliente", "Estado", "Monto Neto a Pagar", "Total ITBIS", "Subtotal", "Total"])
        quotes = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'), quotations_only=True)
        for q in quotes:
            writer.writerow([
                q.get("id", ""),
                q.get("invoiceNumber", ""),
                q.get("date", ""),
                q.get("dueDate", ""),
                q.get("clientId", ""),
                q.get("clientName", ""),
                q.get("clientRNC", ""),
                q.get("status", ""),
                f"{q.get('netPayable', 0.0):.2f}",
                f"{q.get('totalITBIS', 0.0):.2f}",
                f"{q.get('subtotal', 0.0):.2f}",
                f"{q.get('total', 0.0):.2f}"
            ])
        return output.getvalue()

    def build_expenses_csv():
        output = io.StringIO()
        writer = csv.writer(output, quoting=csv.QUOTE_ALL)
        writer.writerow(["ID", "Concepto", "Categoria", "Monto", "Monto ITBIS", "Fecha", "RNC Emisor", "NCF", "Notas", "Recurrente", "Deducible"])
        expenses = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
        for e in expenses:
            writer.writerow([
                e.get("id", ""),
                e.get("concept", ""),
                e.get("category", ""),
                f"{e.get('amount', 0.0):.2f}",
                f"{e.get('itbisAmount', 0.0):.2f}",
                e.get("date", ""),
                e.get("rncEmisor", ""),
                e.get("ncf", ""),
                e.get("notes", ""),
                "Si" if e.get("isRecurring") else "No",
                "Si" if e.get("isDeductible") else "No"
            ])
        return output.getvalue()

    def build_documents_csv():
        output = io.StringIO()
        writer = csv.writer(output, quoting=csv.QUOTE_ALL)
        writer.writerow(["ID", "Numero Documento", "Fecha", "Fecha Vencimiento", "ID Cliente", "Nombre Cliente", "RNC Cliente", "Estado", "Tipo e-CF", "e-NCF", "Sincronizado DGII", "Monto Neto a Pagar", "Total ITBIS", "Subtotal", "Total"])
        documents = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'), quotations_only=False)
        for d in documents:
            writer.writerow([
                d.get("id", ""),
                d.get("invoiceNumber", ""),
                d.get("date", ""),
                d.get("dueDate", ""),
                d.get("clientId", ""),
                d.get("clientName", ""),
                d.get("clientRNC", ""),
                d.get("status", ""),
                d.get("ecfType", ""),
                d.get("encf", ""),
                "Si" if d.get("isSyncedWithDGII") else "No",
                f"{d.get('netPayable', 0.0):.2f}",
                f"{d.get('totalITBIS', 0.0):.2f}",
                f"{d.get('subtotal', 0.0):.2f}",
                f"{d.get('total', 0.0):.2f}"
            ])
        return output.getvalue()

    csv_generators = {
        "clients": ("clientes.csv", build_clients_csv),
        "products": ("productos.csv", build_products_csv),
        "quotes": ("cotizaciones.csv", build_quotes_csv),
        "expenses": ("gastos.csv", build_expenses_csv),
        "documents": ("documentos.csv", build_documents_csv)
    }

    if len(selected_sections) == 1:
        sec = selected_sections[0]
        if sec in csv_generators:
            filename, generator_fn = csv_generators[sec]
            csv_data = generator_fn()
            
            dest = io.BytesIO()
            dest.write(b'\xef\xbb\xbf')
            dest.write(csv_data.encode('utf-8'))
            dest.seek(0)
            
            timestamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
            download_name = f"{filename.split('.')[0]}_{timestamp}.csv"
            
            return send_file(
                dest,
                mimetype="text/csv",
                as_attachment=True,
                download_name=download_name
            )
    
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
        for sec in selected_sections:
            if sec in csv_generators:
                filename, generator_fn = csv_generators[sec]
                csv_data = generator_fn()
                content_bytes = b'\xef\xbb\xbf' + csv_data.encode('utf-8')
                zip_file.writestr(filename, content_bytes)
                
    zip_buffer.seek(0)
    timestamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
    zip_filename = f"export_datos_empresa_{timestamp}.zip"
    
    return send_file(
        zip_buffer,
        mimetype="application/zip",
        as_attachment=True,
        download_name=zip_filename
    )

# =========================================================================================
# REPORTES FISCALES (IT-1, 606, 607)
# =========================================================================
@web_invoices_bp.route('/reports')
def reports_dashboard():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canReports')):
        return render_template('auth/restricted.html', feature_name="Reportes", required_permission="canReports"), 403

    report_categories = get_report_categories()

    return render_template('reports/reports_dashboard.html', active_page='reports',
                           report_categories=report_categories)


def get_report_categories():
    from app.utils.module_gate import module_enabled, report_group_enabled
    from flask import url_for
    all_categories = [
        {
            "key": "ventas",
            "icon": "fa-solid fa-chart-simple",
            "title": "Ventas",
            "count": 6,
            "description": "Monitorea la distribución de tus ventas y obtén información para gestionar tus operaciones comerciales.",
            "category_url": url_for('web_invoices.reports_category', category_key='ventas'),
            "reports": [
                {"title": "Ventas generales", "url": "web_reports_sales.ventas_generales",
                 "enabled": module_enabled('e_cf'),
                 "desc": "Revisa el desempeño de tus ventas para crear estrategias comerciales."},
                {"title": "Ventas por producto/servicio", "url": "web_reports_sales.ventas_por_producto",
                 "enabled": module_enabled('e_cf'),
                 "desc": "Consulta tus ventas detalladas por cada ítem o servicio."},
                {"title": "Ventas por cliente", "url": "web_reports_sales.ventas_por_cliente",
                 "enabled": module_enabled('e_cf'),
                 "desc": "Conoce las ventas asociadas a cada uno de tus clientes."},
                {"title": "Rentabilidad por producto", "url": "web_reports_sales.ventas_rentabilidad",
                 "enabled": module_enabled('e_cf'),
                 "desc": "Conoce la utilidad que generan tus ítems inventariables."},
                {"title": "Ventas por vendedor", "url": "web_reports_sales.ventas_por_vendedor",
                 "enabled": module_enabled('e_cf'),
                 "desc": "Revisa el resumen de las ventas asociadas a cada vendedor/a."},
                {"title": "Estado de cuenta por cliente", "url": "web_reports_sales.ventas_estado_cuenta",
                 "enabled": module_enabled('e_cf'),
                 "desc": "Revisa el detalle de las ventas asociadas a cada cliente."},
            ]
        },
        {
            "key": "administrativos",
            "icon": "fa-solid fa-clipboard-list",
            "title": "Administrativos",
            "count": 8,
            "description": "Haz seguimiento a tus transacciones y obtén información para controlar la salud financiera de tu empresa.",
            "category_url": url_for('web_invoices.reports_category', category_key='administrativos'),
            "reports": [
                {"title": "Cuentas por cobrar", "url": "web_reports_sales.cxc_report",
                 "enabled": module_enabled('cxc'),
                 "desc": "Conoce lo que te deben tus clientes y lleva un control del vencimiento de sus facturas."},
                {"title": "Cuentas por pagar", "url": "web_reports_sales.cxp_report",
                 "enabled": module_enabled('cxp_compras'),
                 "desc": "Conoce las deudas que tienes registradas y lleva un control de tus pagos pendientes."},
                {"title": "Ingresos y compras", "url": "web_reports_sales.admin_ingresos_compras",
                 "enabled": module_enabled('e_cf'),
                 "desc": "Conoce los valores asociados a tus cuentas de ingresos y egresos."},
                {"title": "Valor de inventario", "url": "web_reports_sales.inventory_value_report",
                 "enabled": module_enabled('inventario'),
                 "desc": "Consulta el valor actual, cantidad y costo promedio de tu inventario."},
                {"title": "Transacciones", "url": "web_reports_sales.transactions_report",
                 "enabled": module_enabled('e_cf'),
                 "desc": "Consulta los movimientos de dinero asociados a tus transacciones, sin incluir las transferencias entre bancos."},
                {"title": "Compras", "url": "web_reports_sales.purchases_report",
                 "enabled": module_enabled('cxp_compras'),
                 "desc": "Consulta el detalle de las facturas de compra que tienes registradas en tu contabilidad."},
                {"title": "Reporte anual", "url": "web_reports_sales.admin_reporte_anual",
                 "enabled": module_enabled('e_cf'),
                 "desc": "Conoce el rendimiento que ha tenido tu negocio en cada año."},
            ]
        },
        {
            "key": "financieros",
            "icon": "fa-solid fa-coins",
            "title": "Financieros",
            "count": 1,
            "description": "Analiza los resultados financieros de tu empresa, incluyendo entradas y salidas de efectivo.",
            "category_url": url_for('web_invoices.reports_category', category_key='financieros'),
            "reports": [
                {"title": "Flujo de caja", "url": "web_reports_sales.cash_flow_report",
                 "enabled": module_enabled('e_cf'),
                 "desc": "Revisa la evolución de tus movimientos de efectivo y conoce la liquidez de tu empresa."},
            ]
        },
        {
            "key": "contables",
            "icon": "fa-solid fa-book",
            "title": "Contables",
            "count": 9,
            "description": "Conoce el desempeño contable y el estado económico de tu empresa en todo momento.",
            "category_url": url_for('web_invoices.reports_category', category_key='contables'),
            "reports": [
                {"title": "Exportación contable", "url": "web_invoices.accounting_export_page",
                 "enabled": module_enabled('exportacion_contable') and (session.get('user', {}).get('role') == 'owner' or check_permission('canAccountingExport')),
                 "desc": "Exporta tu información contable para tu sistema externo."},
                {"title": "Estado de resultados", "url": "web_accounting.income_statement",
                 "enabled": module_enabled('contabilidad'),
                 "desc": "Conoce la utilidad o pérdida de tu empresa en un período."},
                {"title": "Estado de situación financiera", "url": "web_accounting.balance_sheet",
                 "enabled": module_enabled('contabilidad'),
                 "desc": "Conoce la situación financiera de tu empresa en un momento dado."},
                {"title": "Balanza de comprobación", "url": "web_accounting.trial_balance",
                 "enabled": module_enabled('contabilidad'),
                 "desc": "Resume los débitos, créditos y saldos de cada cuenta contable."},
                {"title": "Libro Diario", "url": "web_accounting.general_journal",
                 "enabled": module_enabled('contabilidad'),
                 "desc": "Todas las transacciones contables ordenadas cronológicamente."},
                {"title": "Informe de cuentas", "url": "web_accounting.chart_of_accounts",
                 "enabled": module_enabled('contabilidad'),
                 "desc": "Explora el catálogo de cuentas y sus saldos actuales."},
{"title": "Mayor general", "url": "web_accounting.general_ledger",
                 "enabled": module_enabled('contabilidad'),
                 "desc": "Consulta los movimientos y saldos de cada cuenta contable."},
            ]
        },
        {
            "key": "fiscales",
            "icon": "fa-solid fa-file-shield",
            "title": "Fiscales",
            "count": 7,
            "description": "Revisa el detalle de tus impuestos y retenciones para cumplir con tus obligaciones tributarias.",
            "category_url": url_for('web_invoices.reports_category', category_key='fiscales'),
            "reports": [
                {"title": "Reporte 606", "url": "web_reports_606.reporte_606",
                 "enabled": report_group_enabled('fiscales'),
                 "desc": "Compras y gastos del período para tu declaración DGII."},
                {"title": "Reporte 607", "url": "web_reports_607.reporte_607",
                 "enabled": report_group_enabled('fiscales'),
                 "desc": "Ventas del período para tu declaración DGII."},
                {"title": "Reporte 608", "url": "web_reports_608.reporte_608",
                 "enabled": True,
                 "desc": "Reporte de NCF anulados del período para tu declaración DGII."},
                {"title": "Reporte 623", "url": "web_reports_623.reporte_623",
                  "enabled": True,
                  "desc": "Reporte de compras de servicios transfronterizos para tu declaración DGII."},
                {"title": "Formulario IR-17", "url": "web_reports_ir17.ir17_list",
                 "enabled": module_enabled('e_cf'),
                 "desc": "Prepara, valida y descarga la declaración mensual de otras retenciones y retribuciones complementarias."},
                {"title": "Reporte IT1", "url": "web_reports_sales.it1_reports_list",
                 "enabled": module_enabled('e_cf'),
                 "desc": "Crea un reporte con los datos de tu IT-1 y Anexo A para presentarlo en la oficina virtual de la DGII."},
                {"title": "Reporte detallado de impuestos", "url": "web_reports_sales.detailed_taxes_report",
                 "enabled": module_enabled('e_cf'),
                 "desc": "Consulta la base y el valor de tus impuestos generados por cada transacción."},
                {"title": "Impuestos mensuales", "url": "web_reports_sales.monthly_taxes_report",
                 "enabled": True,
                 "desc": "Resumen mensual de impuestos generados, soportados y retenciones para tu declaración DGII."},
                {"title": "Conciliación fiscal", "url": "web_reports_sales.tax_reconciliation_report",
                 "enabled": True,
                 "desc": "Comparativa mes a mes de impuestos y retenciones del año fiscal para detectar discrepancias."},
                {"title": "Impuestos y retenciones", "url": "web_reports_sales.taxes_retentions_report",
                 "enabled": True,
                 "desc": "Conoce el detalle de los impuestos y retenciones asociados a tus compras, ventas y devoluciones."},
            ]
        },
        {
            "key": "empleados",
            "icon": "fa-solid fa-users",
            "title": "Empleados",
            "count": 4,
            "description": "Reportes del personal: aniversarios, cumpleaños, vacaciones, listados y más.",
            "category_url": url_for('web_invoices.reports_category', category_key='empleados'),
            "reports": [
                {"title": "Listado de Aniversarios", "url": "web_invoices.report_anniversary",
                 "enabled": module_enabled('nomina'),
                 "desc": "Empleados que celebran aniversario laboral en una fecha específica."},
                {"title": "Listado de Cumpleaños", "url": "web_invoices.report_birthday",
                 "enabled": module_enabled('nomina'),
                 "desc": "Empleados que celebran cumpleaños en una fecha específica."},
                {"title": "Saldo de Vacaciones", "url": "web_invoices.report_vacation_balance",
                 "enabled": module_enabled('nomina'),
                 "desc": "Días acumulados, tomados y pendientes por empleado."},
                {"title": "Períodos de Vacaciones", "url": "web_invoices.report_vacation_periods",
                 "enabled": module_enabled('nomina'),
                 "desc": "Períodos de vacaciones aprobados por año y mes."},
                {"title": "Acumulado de Vacaciones por Año", "url": "web_invoices.report_vacation_yearly",
                 "enabled": module_enabled('nomina'),
                 "desc": "Desglose por año de servicio del saldo de vacaciones de un empleado."},
            ]
        },
        {
            "key": "nomina",
            "icon": "fa-solid fa-coins",
            "title": "Nómina",
             "count": 20,
            "description": "Reportes detallados de nómina, contribuciones TSS, certificados IR-18, simulaciones y formularios DGT.",
            "category_url": url_for('web_invoices.reports_category', category_key='nomina'),
            "reports": [
                {"title": "Resumen por Departamento", "url": "web_invoices.report_department",
                 "enabled": module_enabled('nomina'),
                 "desc": "Desglose de nómina agrupado por departamento."},
                {"title": "Aportes TSS Mensuales", "url": "web_invoices.report_tss",
                 "enabled": module_enabled('nomina'),
                 "desc": "Aportes mensuales AFP, SFS, SRL e INFOTEP."},
                {"title": "Comparativa de Períodos", "url": "web_invoices.report_comparative",
                 "enabled": module_enabled('nomina'),
                 "desc": "Compara dos períodos de nómina lado a lado."},
                {"title": "Certificados IR-18", "url": "web_invoices.report_ir18_list",
                 "enabled": module_enabled('nomina'),
                 "desc": "Certificados de retenciones ISR por empleado."},
                {"title": "Validación IR-18", "url": "web_invoices.report_ir18_validation",
                 "enabled": module_enabled('nomina'),
                 "desc": "Verifica que los datos estén listos para IR-18."},
                {"title": "Nómina Neta sin Provisiones", "url": "web_invoices.report_net_payroll",
                 "enabled": module_enabled('nomina'),
                 "desc": "Nómina neta excluyendo provisiones."},
                {"title": "Retenciones ISR Nómina", "url": "web_invoices.report_isr_retentions",
                 "enabled": module_enabled('nomina'),
                 "desc": "Retenciones ISR agrupadas por mes."},
                {"title": "Simulador What-If", "url": "web_invoices.report_what_if",
                 "enabled": module_enabled('nomina'),
                 "desc": "Simula cambios salariales y su impacto."},
                {"title": "DGT-3: Personal Fijo", "url": "web_invoices.dgt3_view",
                 "enabled": module_enabled('nomina'),
                 "desc": "Planilla de personal fijo para el Ministerio de Trabajo."},
                {"title": "DGT-4: Cambios en Personal Fijo", "url": "web_invoices.dgt4_view",
                 "enabled": module_enabled('nomina'),
                 "desc": "Altas, bajas y modificaciones del personal fijo."},
                {"title": "DGT-2: Horas Extraordinarias", "url": "web_invoices.dgt2_view",
                 "enabled": module_enabled('nomina'),
                 "desc": "Cartel de horas extraordinarias de trabajo para SIRLA."},
                {"title": "DGT-5: Personal Ocasional", "url": "web_invoices.dgt5_view",
                 "enabled": module_enabled('nomina'),
                 "desc": "Personal móvil u ocasional."},
                {"title": "DGT-11: Comunicación de Ingreso", "url": "web_invoices.dgt11_view",
                 "enabled": module_enabled('nomina'),
                 "desc": "Comunicación de ingreso de trabajadores (estación o temporada)."},
                {"title": "DGT-12: Comunicación de Cese", "url": "web_invoices.dgt12_view",
                 "enabled": module_enabled('nomina'),
                 "desc": "Término de contratos (fecha de salida) para el Ministerio de Trabajo."},
                {"title": "DGT-9: Suspensión", "url": "web_invoices.dgt9_view",
                 "enabled": False,
                 "desc": "Registro de suspensión de contratos."},
                 {"title": "Proyección anual de nómina", "url": "web_invoices.report_payroll_projection",
                  "enabled": module_enabled('nomina'), "desc": "Proyecta mes a mes el costo anual de tu nómina."},
                 {"title": "Proyección de prestaciones laborales", "url": "web_invoices.report_benefits_projection",
                  "enabled": module_enabled('nomina'), "desc": "Detalle de prestaciones laborales por empleado."},
                 {"title": "Proyección de regalía pascual", "url": "web_invoices.report_regalia_projection",
                  "enabled": module_enabled('nomina'), "desc": "Proyecta el salario de navidad por empleado."},
                 {"title": "Proyección anual de AFP", "url": "web_invoices.report_afp_projection",
                  "enabled": module_enabled('nomina'), "desc": "Proyecta los aportes AFP del empleado y empleador."},
                 {"title": "Proyección anual de SFS", "url": "web_invoices.report_sfs_projection",
                  "enabled": module_enabled('nomina'), "desc": "Proyecta los aportes SFS del empleado y empleador."},
                 {"title": "Proyección anual de ISR", "url": "web_invoices.report_isr_projection",
                  "enabled": module_enabled('nomina'), "desc": "Proyecta las retenciones ISR de nómina."},
             ]
        },
        {
            "key": "para_trabajar",
            "icon": "fa-solid fa-briefcase",
            "title": "Para trabajar",
            "count": 2,
            "description": "Exporta la información clave de tu negocio para realizar análisis adicionales.",
            "category_url": url_for('web_invoices.reports_category', category_key='para_trabajar'),
            "reports": [
                {"title": "Importar gastos", "url": "web_invoices.expense_import_page",
                 "enabled": True,
                 "desc": "Importa gastos desde archivos CSV."},
                {"title": "Exportar respaldo", "url": "web_invoices.backup_export",
                 "enabled": True,
                 "desc": "Descarga una copia de seguridad de todos los datos de tu empresa."},
            ]
        },
        {
            "key": "favoritos",
            "icon": "fa-solid fa-star",
            "title": "Favoritos",
            "count": 0,
            "description": "En este espacio vas a encontrar todos los reportes que has marcado como favoritos.",
            "reports": []
        },
    ]

    # Filtrar según los permisos del usuario activo
    if session.get('user', {}).get('role') == 'owner':
        return [c for c in all_categories if _report_group_allowed(c)]

    category_perm_map = {
        "ventas": "canReportsSales",
        "administrativos": "canReportsAdmin",
        "financieros": "canReportsFinancial",
        "contables": "canReportsAccounting",
        "fiscales": "canReportsFiscal",
        "empleados": "canReportsHR",
        "nomina": "canReportsHR",
        "para_trabajar": "canReportsAdmin",
    }
    allowed = []
    for cat in all_categories:
        key = cat.get("key")
        if key == "favoritos":
            allowed.append(cat)
        elif check_permission(category_perm_map.get(key, "canReports")):
            if _report_group_allowed(cat):
                allowed.append(cat)
    return allowed


def _report_group_allowed(cat):
    """Determina si una categoría de reportes está habilitada según el plan."""
    from app.utils.module_gate import report_group_enabled
    key = cat.get("key")
    if key == "favoritos":
        return True
    return report_group_enabled(key)


@web_invoices_bp.route('/reports/categoria/<category_key>')
def reports_category(category_key):
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))

    category_perm_map = {
        "ventas": "canReportsSales",
        "administrativos": "canReportsAdmin",
        "financieros": "canReportsFinancial",
        "contables": "canReportsAccounting",
        "fiscales": "canReportsFiscal",
        "empleados": "canReportsHR",
        "nomina": "canReportsHR",
        "para_trabajar": "canReportsAdmin",
    }
    req_perm = category_perm_map.get(category_key, "canReports")
    if not (session.get('user', {}).get('role') == 'owner' or check_permission(req_perm)):
        return render_template('auth/restricted.html', feature_name=f"Reportes - {category_key.capitalize()}",
                               required_permission=req_perm), 403

    categories = get_report_categories()
    category = next((c for c in categories if c['key'] == category_key), None)
    if not category:
        flash('Categoría de reportes no encontrada o no autorizada.', 'error')
        return redirect(url_for('web_invoices.reports_dashboard'))

    return render_template('reports/categoria.html', active_page='reports',
                           category=category)


@web_invoices_bp.route('/reports/it1')
def it1_diagnostic():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canReportsFiscal')):
        return render_template('auth/restricted.html', feature_name="Diagnóstico de IT-1", required_permission="canReportsFiscal"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    invoices = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    expenses = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    
    real_invoices = [inv for inv in invoices if not inv.get('isQuotation') and inv.get('status') not in ['Anulada', 'Borrador', 'Pagado pero no emitido']]
    
    sales_subtotal = sum(inv['subtotal'] for inv in real_invoices)
    total_itbis_sales = sum(inv['totalITBIS'] for inv in real_invoices)
    total_retained_itbis = sum(inv['retainedITBIS'] for inv in real_invoices)
    total_retained_isr = sum(inv['retainedISR'] for inv in real_invoices)
    
    expenses_subtotal = sum(exp['amount'] - exp['itbisAmount'] for exp in expenses)
    total_itbis_expenses = sum(exp['itbisAmount'] for exp in expenses if exp.get('isITBISDeductible', True))
    
    it1 = {
        "sales_subtotal": sales_subtotal,
        "total_itbis_sales": total_itbis_sales,
        "total_retained_itbis": total_retained_itbis,
        "total_retained_isr": total_retained_isr,
        "expenses_subtotal": expenses_subtotal,
        "total_itbis_expenses": total_itbis_expenses
    }
    
    current_period = datetime.now(timezone.utc).strftime("%Y-%m")
    return render_template('reports/it1.html', active_page='reports', it1=it1, current_period=current_period)


@web_invoices_bp.route('/reports/backup-export', methods=['GET', 'POST'])
def backup_export():
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not check_permission('canReportsAdmin'):
        return render_template('auth/restricted.html', feature_name="Exportar Respaldo", required_permission="canReportsAdmin"), 403

    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox_flag = session.get('is_sandbox_mode', True)

    if request.method == 'GET':
        invoices = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox_flag, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
        real_invoices = [inv for inv in invoices if not inv.get('isQuotation')]
        expenses = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox_flag, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
        clients = DatabaseService.get_clients(owner_uid, company_id=company_id, sandbox=sandbox_flag, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
        items = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox_flag, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
        categories = DatabaseService.get_categories(owner_uid, company_id=company_id, sandbox=sandbox_flag, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
        branches = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=sandbox_flag)
        warehouses = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox_flag)

        entries = []
        accounts = []
        price_lists = []
        cost_centers = []
        try:
            entries = DatabaseService.get_accounting_entries(owner_uid, company_id=company_id, sandbox=sandbox_flag)
        except Exception:
            pass
        try:
            accounts = DatabaseService.get_accounts(owner_uid, company_id=company_id, sandbox=sandbox_flag)
        except Exception:
            pass
        try:
            price_lists = DatabaseService.get_price_lists(owner_uid, company_id=company_id, sandbox=sandbox_flag, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
        except Exception:
            pass
        try:
            cost_centers = DatabaseService.get_cost_centers(owner_uid, company_id=company_id, sandbox=sandbox_flag)
        except Exception:
            pass

        modules = [
            {"key": "invoices", "title": "Ventas (e-CF)", "icon": "fa-file-invoice-dollar", "color": "blue",
             "count": len(real_invoices), "default_selected": True},
            {"key": "expenses", "title": "Gastos", "icon": "fa-receipt", "color": "red",
             "count": len(expenses), "default_selected": True},
            {"key": "clients", "title": "Clientes", "icon": "fa-users", "color": "green",
             "count": len(clients), "default_selected": True},
            {"key": "items", "title": "Art\u00edculos", "icon": "fa-boxes-stacked", "color": "purple",
             "count": len(items), "default_selected": True},
            {"key": "accounting_entries", "title": "Asientos contables", "icon": "fa-book", "color": "amber",
             "count": len(entries), "default_selected": True},
            {"key": "accounts", "title": "Cat\u00e1logo de cuentas", "icon": "fa-list-ol", "color": "cyan",
             "count": len(accounts), "default_selected": False},
            {"key": "branches", "title": "Sucursales", "icon": "fa-building", "color": "blue",
             "count": len(branches), "default_selected": False},
            {"key": "warehouses", "title": "Almacenes", "icon": "fa-warehouse", "color": "purple",
             "count": len(warehouses), "default_selected": False},
            {"key": "categories", "title": "Categor\u00edas", "icon": "fa-tags", "color": "green",
             "count": len(categories), "default_selected": False},
            {"key": "price_lists", "title": "Listas de precios", "icon": "fa-tag", "color": "amber",
             "count": len(price_lists), "default_selected": False},
            {"key": "cost_centers", "title": "Centros de costo", "icon": "fa-chart-pie", "color": "red",
             "count": len(cost_centers), "default_selected": False},
        ]

        return render_template('reports/backup_export.html', active_page='reports',
                               modules=modules, sandbox=sandbox_flag)

    # --- POST: generar y descargar respaldo ---
    selected = request.form.getlist('modules')
    fmt = request.form.get('format', 'json')

    if not selected:
        flash('Selecciona al menos un m\u00f3dulo para exportar.', 'error')
        return redirect(url_for('web_invoices.backup_export'))

    # Recolectar datos
    backup = {
        "metadata": {
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "format": fmt,
            "modules": selected,
        },
        "data": {}
    }

    # Cargar m\u00f3dulos seleccionados
    if 'invoices' in selected:
        invoices = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox_flag, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
        backup["data"]["invoices"] = [inv for inv in invoices if not inv.get('isQuotation')]

    if 'expenses' in selected:
        backup["data"]["expenses"] = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox_flag, branch_id=g.get('branch_id'), project_id=g.get('project_id'))

    if 'clients' in selected:
        backup["data"]["clients"] = DatabaseService.get_clients(owner_uid, company_id=company_id, sandbox=sandbox_flag, branch_id=g.get('branch_id'), project_id=g.get('project_id'))

    if 'items' in selected:
        backup["data"]["items"] = DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox_flag, branch_id=g.get('branch_id'), project_id=g.get('project_id'))

    if 'categories' in selected:
        backup["data"]["categories"] = DatabaseService.get_categories(owner_uid, company_id=company_id, sandbox=sandbox_flag, branch_id=g.get('branch_id'), project_id=g.get('project_id'))

    if 'branches' in selected:
        backup["data"]["branches"] = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=sandbox_flag)

    if 'warehouses' in selected:
        backup["data"]["warehouses"] = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox_flag)

    if 'accounting_entries' in selected:
        try:
            backup["data"]["accounting_entries"] = DatabaseService.get_accounting_entries(owner_uid, company_id=company_id, sandbox=sandbox_flag)
        except Exception:
            backup["data"]["accounting_entries"] = []

    if 'accounts' in selected:
        try:
            backup["data"]["accounts"] = DatabaseService.get_accounts(owner_uid, company_id=company_id, sandbox=sandbox_flag)
        except Exception:
            backup["data"]["accounts"] = []

    if 'price_lists' in selected:
        try:
            backup["data"]["price_lists"] = DatabaseService.get_price_lists(owner_uid, company_id=company_id, sandbox=sandbox_flag, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
        except Exception:
            backup["data"]["price_lists"] = []

    if 'cost_centers' in selected:
        try:
            backup["data"]["cost_centers"] = DatabaseService.get_cost_centers(owner_uid, company_id=company_id, sandbox=sandbox_flag)
        except Exception:
            backup["data"]["cost_centers"] = []

    timestamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')

    if fmt == 'json':
        # Serializar a JSON con manejo de tipos no serializables
        class BackupEncoder(json.JSONEncoder):
            def default(self, obj):
                if isinstance(obj, datetime):
                    return obj.isoformat()
                return str(obj)

        json_str = json.dumps(backup, ensure_ascii=False, indent=2, cls=BackupEncoder)
        dest = io.BytesIO()
        dest.write(b'\xef\xbb\xbf')
        dest.write(json_str.encode('utf-8'))
        dest.seek(0)
        filename = f"respaldo_{timestamp}.json"
        return send_file(dest, mimetype="application/json", as_attachment=True, download_name=filename)

    else:
        # CSV: crear ZIP con un CSV por m\u00f3dulo
        import zipfile
        dest = io.BytesIO()
        with zipfile.ZipFile(dest, 'w', zipfile.ZIP_DEFLATED) as zf:
            for mod_key, records in backup["data"].items():
                if not records:
                    continue
                csv_output = io.StringIO()
                writer = csv.writer(csv_output, quoting=csv.QUOTE_ALL)
                # Encabezados desde el primer registro
                if records:
                    headers = list(records[0].keys())
                    writer.writerow(headers)
                    for rec in records:
                        row = []
                        for h in headers:
                            val = rec.get(h, '')
                            if isinstance(val, (dict, list)):
                                val = json.dumps(val, ensure_ascii=False)
                            row.append(str(val) if val is not None else '')
                        writer.writerow(row)
                zf.writestr(f"{mod_key}.csv", csv_output.getvalue().encode('utf-8-sig'))
        dest.seek(0)
        filename = f"respaldo_{timestamp}.zip"
        return send_file(dest, mimetype="application/zip", as_attachment=True, download_name=filename)


def _parse_period_args():
    now = datetime.now(timezone.utc)
    try:
        year = int(request.args.get('year', now.year))
    except ValueError:
        year = now.year
    try:
        month = int(request.args.get('month', now.month))
    except ValueError:
        month = now.month
    month = max(1, min(12, month))
    return year, month


def _filter_docs_by_period(docs, year, month, date_field='date'):
    prefix = f"{year:04d}-{month:02d}"
    filtered = []
    for d in docs:
        date_val = (d.get(date_field) or d.get('createdAt') or '')[:7]
        if date_val == prefix:
            filtered.append(d)
    return filtered


@web_invoices_bp.route('/reports/607/export')
def report_607_export():
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not check_permission('canReportsFiscal'):
        return render_template('auth/restricted.html', feature_name="Reporte 607", required_permission="canReportsFiscal"), 403

    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    year, month = _parse_period_args()
    fmt = request.args.get('format', 'dgii')

    invoices = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'), quotations_only=False)
    real_invoices = [
        inv for inv in invoices
        if inv.get('status') not in ['Borrador', 'Anulada', 'Consolidada', 'Pagado pero no emitido']
        and (inv.get('emisionMode') == 'NO_ECF'
             or inv.get('isEcf') is False
             or inv.get('dgiiStatus') in ['ACCEPTED', 'ACCEPTED_CONDITIONAL'])
    ]
    filtered = _filter_docs_by_period(real_invoices, year, month)

    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    owner_rnc = (company.get('companyRNC') or '').replace('-', '')

    output = io.BytesIO()

    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    owner_rnc = (company.get('companyRNC') or '').replace('-', '')

    wb = Workbook()

    if fmt == 'dgii':
        ws = wb.active
        ws.title = "Herramienta Formato 607"

        header_font = Font(name="Calibri", bold=True, size=11)
        header_fill = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
        thin_border = Border(
            left=Side(style="thin"),
            right=Side(style="thin"),
            top=Side(style="thin"),
            bottom=Side(style="thin"),
        )
        money_fmt = '#,##0.00'

        period = f"{year:04d}{month:02d}"

        ws.merge_cells("A1:Y1")
        ws["A1"] = "Formato de Envío de Ventas de Bienes y Servicios"
        ws["A1"].font = Font(name="Calibri", bold=True, size=12)

        ws.merge_cells("A2:Y2")
        ws["A2"] = "Herramienta de Distribución Gratuita — Derechos Reservados DGII 2023"
        ws["A2"].font = Font(name="Calibri", size=9, italic=True)

        ws["A4"] = "RNC o Cédula"
        ws["B4"] = owner_rnc
        ws["A5"] = "Periodo"
        ws["B5"] = period
        ws["A6"] = "Cantidad Registros"
        ws["B6"] = len(filtered)

        dgii_headers = [
            "No.",
            "RNC/Cédula o Pasaporte",
            "Tipo Identificación",
            "Número Comprobante Fiscal",
            "Número Comprobante Fiscal Modificado",
            "Tipo de Ingreso",
            "Fecha Comprobante",
            "Fecha de Retención",
            "Monto Facturado",
            "ITBIS Facturado",
            "ITBIS Retenido por Terceros",
            "ITBIS Percibido",
            "Retención Renta por Terceros",
            "ISR Percibido",
            "Impuesto Selectivo al Consumo",
            "Otros Impuestos/Tasas",
            "Monto Propina Legal",
            "Efectivo",
            "Cheque/ Transferencia/ Depósito",
            "Tarjeta Débito/Crédito",
            "Venta a Crédito",
            "Bonos o Certificados de Regalo",
            "Permuta",
            "Otras Formas de Ventas",
            "Estatus",
        ]

        numbering_row = 10
        numbering_font = Font(name="Calibri", size=9)
        for num, col_idx in enumerate(range(2, 25), 1):
            cell = ws.cell(row=numbering_row, column=col_idx, value=num)
            cell.font = numbering_font
            cell.alignment = Alignment(horizontal="center")
            cell.border = thin_border

        header_row = 11
        for col_idx, h in enumerate(dgii_headers, 1):
            cell = ws.cell(row=header_row, column=col_idx, value=h)
            cell.font = header_font
            cell.fill = header_fill
            cell.border = thin_border
            cell.alignment = Alignment(horizontal="center", wrap_text=True)

        data_start_row = header_row + 1
        for i, inv in enumerate(filtered):
            row = data_start_row + i
            seq = i + 1

            rnc_rec = (inv.get('clientRNC') or '').replace('-', '')
            tipo_id = 1 if len(rnc_rec) == 9 else (2 if len(rnc_rec) == 11 else (3 if rnc_rec else ""))

            income_type = (inv.get('incomeType', '01') or '01')
            income_code = income_type.split('-')[0].strip() if isinstance(income_type, str) else str(income_type)
            income_code = income_code.zfill(2)[:2]

            date_str = (inv.get('date') or '')[:10].replace('-', '')

            retention_date = (inv.get('retentionDate') or '').replace('-', '')
            if not retention_date:
                has_retention = float(inv.get('retainedISR', 0)) > 0 or float(inv.get('retainedITBIS', 0)) > 0
                if has_retention:
                    retention_date = date_str

            subtotal = float(inv.get('subtotal', 0))
            total_itbis = float(inv.get('totalITBIS', 0))
            itbis_retenido = float(inv.get('retainedITBIS', 0))
            isr_retenido = float(inv.get('retainedISR', 0))
            isc = float(inv.get('totalISCEspecifico', 0)) + float(inv.get('totalISCAdValorem', 0))
            otros_impuestos = float(inv.get('totalOtrosImpuestos', 0) or 0)
            propina = float(inv.get('propinaLegal', 0))
            total_factura = float(inv.get('total', 0))
            if total_factura == 0:
                total_factura = subtotal + total_itbis + isc + otros_impuestos + propina

            pm = inv.get('paymentMethod', '').lower() if inv.get('paymentMethod') else ''
            efectivo = total_factura if 'efectivo' in pm else 0.00
            transferencia_val = total_factura if pm in ('transferencia', 'cheque', 'deposito') or any(k in pm for k in ('transfer', 'cheque', 'deposito')) else 0.00
            tarjeta = total_factura if 'tarjeta' in pm else 0.00
            credito_val = total_factura if 'credito' in pm else 0.00

            row_data = [
                seq,
                rnc_rec,
                tipo_id,
                inv.get('encf', ''),
                inv.get('ncfModified', ''),
                income_code,
                date_str,
                retention_date,
                subtotal,
                total_itbis,
                itbis_retenido,
                0.00,
                isr_retenido,
                0.00,
                isc,
                otros_impuestos,
                propina,
                efectivo,
                transferencia_val,
                tarjeta,
                credito_val,
                0.00,
                0.00,
                0.00,
                "",
            ]

            for col_idx, val in enumerate(row_data, 1):
                cell = ws.cell(row=row, column=col_idx, value=val)
                cell.border = thin_border
                if col_idx in (9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24):
                    cell.number_format = money_fmt
                    cell.alignment = Alignment(horizontal="right")
                elif col_idx in (2, 4, 5, 7, 8):
                    cell.alignment = Alignment(horizontal="left")
                elif col_idx in (3, 6):
                    cell.alignment = Alignment(horizontal="center")

        col_widths = {
            1: 6, 2: 24, 3: 14, 4: 20, 5: 20, 6: 14,
            7: 15, 8: 15, 9: 15, 10: 15, 11: 15, 12: 15,
            13: 15, 14: 15, 15: 15, 16: 15, 17: 15,
            18: 15, 19: 15, 20: 15, 21: 15, 22: 15,
            23: 15, 24: 15, 25: 15,
        }
        for col, width in col_widths.items():
            ws.column_dimensions[get_column_letter(col)].width = width

    else:
        ws = wb.active
        ws.title = "Reporte 607"

        header_font = Font(name="Calibri", bold=True, size=11)
        header_fill = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
        thin_border = Border(
            left=Side(style="thin"),
            right=Side(style="thin"),
            top=Side(style="thin"),
            bottom=Side(style="thin"),
        )
        money_fmt = '#,##0.00'

        ws["A1"] = f"Reporte 607 — {year:04d}-{month:02d}"
        ws["A1"].font = Font(name="Calibri", bold=True, size=12)
        ws["A3"] = "RNC Emisor"
        ws["B3"] = owner_rnc
        ws["A4"] = "Periodo"
        ws["B4"] = f"{year:04d}{month:02d}"
        ws["A5"] = "Registros"
        ws["B5"] = len(filtered)

        simple_headers = [
            "Fecha",
            "Cliente",
            "RNC",
            "NCF/e-CF",
            "Tipo e-CF",
            "Monto",
            "ITBIS",
            "Ret. ITBIS",
            "Ret. ISR",
            "Estatus",
        ]

        header_row = 7
        for col_idx, h in enumerate(simple_headers, 1):
            cell = ws.cell(row=header_row, column=col_idx, value=h)
            cell.font = header_font
            cell.fill = header_fill
            cell.border = thin_border
            cell.alignment = Alignment(horizontal="center")

        data_start_row = header_row + 1
        for i, inv in enumerate(filtered):
            row = data_start_row + i
            row_data = [
                (inv.get('date') or '')[:10],
                inv.get('clientName', ''),
                (inv.get('clientRNC') or '').replace('-', ''),
                inv.get('encf', ''),
                inv.get('ecfType', ''),
                float(inv.get('total', 0.0)),
                float(inv.get('totalITBIS', 0.0)),
                float(inv.get('retainedITBIS', 0.0)),
                float(inv.get('retainedISR', 0.0)),
                inv.get('status', ''),
            ]
            for col_idx, val in enumerate(row_data, 1):
                cell = ws.cell(row=row, column=col_idx, value=val)
                cell.border = thin_border
                if col_idx in (6, 7, 8, 9):
                    cell.number_format = money_fmt
                    cell.alignment = Alignment(horizontal="right")

    wb.save(output)
    output.seek(0)
    filename = f"reporte_607_{year:04d}{month:02d}_{datetime.now(timezone.utc).strftime('%Y%m%d')}.xlsx"
    return send_file(output, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", as_attachment=True, download_name=filename)


@web_invoices_bp.route('/reports/dgii-tools', methods=['GET'])
def dgii_tools():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canReportsFiscal'):
        return render_template('auth/restricted.html', feature_name="Herramientas DGII", required_permission="canReportsFiscal"), 403
    
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    
    dgii_status = DgiiDirectService.check_dgii_status(company, sandbox=sandbox)
    
    return render_template(
        'reports/dgii_tools.html',
        active_page='reports',
        dgii_status=dgii_status,
        dgii_provider='dgii_direct',
        dgii_sandbox_mode=Config.DGII_SANDBOX_MODE,
        is_sandbox=sandbox
    )

@web_invoices_bp.route('/reports/check-directory-ajax', methods=['POST'])
def check_directory_ajax():
    if 'user' not in session: return jsonify({"success": False, "message": "No autenticado"}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    data = request.get_json(silent=True) or {}
    rnc = data.get("rnc", "").strip()
    if not rnc:
        return jsonify({"success": False, "message": "Debe especificar un RNC válido."}), 400
        
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    res = DGIIService.validate_and_fetch_rnc(rnc)
    return jsonify({
        "success": not res.get("error", True),
        "data": {
            "razonSocial": res.get("razon_social", ""),
            "actividad": res.get("actividad", ""),
            "regimen": res.get("regimen", ""),
            "regimenNormalized": res.get("regimen_normalized", ""),
            "estado": res.get("estado", ""),
            "categoria": res.get("categoria", ""),
            "facturadorElectronico": res.get("facturador_electronico", ""),
            "administracionLocal": res.get("administracion_local", "")
        } if not res.get("error") else None,
        "message": res.get("message", "")
    })

@web_invoices_bp.route('/reports/check-dgii-status-ajax', methods=['POST'])
def check_dgii_status_ajax():
    if 'user' not in session: return jsonify({"success": False, "message": "No autenticado"}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    data = request.get_json(silent=True) or {}
    env = data.get("environment")
    maint = data.get("maintenance")
    
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    res = DgiiDirectService.check_dgii_status(company, sandbox=sandbox)
    return jsonify(res)


@web_invoices_bp.route('/help')
def help_center():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    return render_template('help.html', active_page='help')


@web_invoices_bp.route('/help/<path:module_name>')
def help_module(module_name):
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    # Eliminar extensión .html si viene en la URL (ej. /help/01-onboarding.html)
    if module_name.endswith('.html'):
        module_name = module_name[:-5]
    template = f'help/{module_name}.html'
    return render_template(template, active_page='help')

@web_invoices_bp.route('/api/chatbot/usage', methods=['GET'])
@require_module('ia_bi')
@require_permission('canUseChatbot', 'Asistente IA')
def chatbot_usage_api():
    if 'user' not in session:
        return jsonify({"success": False}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    user_uid = session['user']['uid']
    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    api_key = (profile.get("openaiApiKey") or "").strip()
    using_global_key = not api_key
    if not using_global_key:
        return jsonify({"usage_info": None})
    from app.services.chatbot import DAILY_LIMIT
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        usage_count, last_reset = DatabaseService.get_chatbot_quota(user_uid)
    except Exception as ex:
        print(f"⚠️ chatbot_usage_api: error al leer cuota: {ex}")
        usage_count, last_reset = 0, today_str
    if last_reset != today_str:
        usage_count = 0
    return jsonify({"usage_info": {"used": usage_count, "limit": DAILY_LIMIT}})

@web_invoices_bp.route('/api/chatbot', methods=['POST'])
@require_module('ia_bi')
@require_permission('canUseChatbot', 'Asistente IA')
def chatbot_api():
    if 'user' not in session:
        return jsonify({"success": False, "message": "Debes iniciar sesión para interactuar con el chatbot."}), 401
    
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    user_uid = session['user']['uid']
    sandbox = session.get('is_sandbox_mode', True)
    
    data = request.get_json() or {}
    message = data.get("message", "").strip()
    history = data.get("history", [])
    
    if not message:
        return jsonify({"success": False, "message": "El mensaje no puede estar vacío."}), 400
        
    from app.services.chatbot import ChatbotService
    result = ChatbotService.ask_chatbot(owner_uid, user_uid, message, history, sandbox=sandbox, company_id=company_id)
    return jsonify(result)

@web_invoices_bp.route('/chatbot')
@require_module('ia_bi')
@require_permission('canUseChatbot', 'Asistente IA')
def chatbot_fullscreen():
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    return render_template('chatbot.html', active_page='chatbot')

@web_invoices_bp.route('/suscripcion')
@require_permission('canViewSubscription', 'Suscripción y Consumo')
def client_subscription_page():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    
    plan_name = "Plan Personalizado"
    plan_data = None
    from app.services.db_service import db_firestore
    try:
        plan_id = profile.get('planId')
        if plan_id:
            plan_doc = db_firestore.collection('plans').document(plan_id).get()
            if plan_doc.exists:
                plan_data = plan_doc.to_dict()
                plan_name = plan_data.get('name', 'Plan Registrado')
    except Exception as e:
        print(f"⚠️ Error al obtener plan en suscripción del cliente: {e}")

    billing_day = profile.get('billingDay', 1)
    stats = DatabaseService.get_invoice_stats(owner_uid, billing_day, company_id=company_id)
    payments = DatabaseService.get_payments(company_id, owner_uid=owner_uid)
    user_profile = DatabaseService.get_user_profile(session['user']['uid'])
    created_at = user_profile.get('createdAt') if user_profile else None
    monthly_payment = float(profile.get('monthlyPayment', 0) or 0)
    if plan_data:
        plan_monthly_price = float(plan_data.get('monthlyPrice', plan_data.get('monthlyPayment', 0.0)) or 0.0)
        if plan_monthly_price > 0 and (monthly_payment == 0.0 or not plan_data.get('is_custom', False)):
            monthly_payment = plan_monthly_price
            profile['monthlyPayment'] = plan_monthly_price
    additional_cost = float(profile.get('additionalDocumentCost', 0))
    document_limit = int(profile.get('documentLimit', 0)) if profile.get('documentLimit') else 0
    
    # ── Módulo y límites de recursos contratados vs registrados ──
    active_modules = profile.get('activeModules') or profile.get('active_modules') or []
    has_nomina = 'nomina' in active_modules

    # 1. Empleados
    employee_limit = int(profile.get('employeeLimit', 0) or 0)
    additional_employee_cost = float(profile.get('additionalEmployeeCost', 0.0) or 0.0)
    active_employees_count = 0
    try:
        from app.services import hr_data_service as hr
        active_employees_count = len([e for e in hr.get_employees(company_id, sandbox=sandbox) if e.get('status') != 'inactivo'])
    except Exception as e:
        print(f"⚠️ Error al contar empleados en suscripción: {e}")

    # 2. Usuarios / Colaboradores
    user_limit = int(profile.get('userLimit', 2) or 2)
    additional_user_cost = float(profile.get('additionalUserCost', 0.0) or 0.0)
    team_members_count = 0
    try:
        team_members_count = len(DatabaseService.get_team_members(owner_uid, company_id=company_id))
    except Exception as e:
        print(f"⚠️ Error al contar colaboradores en suscripción: {e}")

    # 3. Sucursales
    branch_limit = int(profile.get('branchLimit', 0) or 0)
    additional_branch_cost = float(profile.get('additionalBranchCost', 0.0) or 0.0)
    branches_count = 0
    try:
        branches_count = len(DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=sandbox))
    except Exception as e:
        print(f"⚠️ Error al contar sucursales en suscripción: {e}")

    # 4. Almacenes
    warehouse_limit = int(profile.get('warehouseLimit', 0) or 0)
    additional_warehouse_cost = float(profile.get('additionalWarehouseCost', 0.0) or 0.0)
    warehouses_count = 0
    try:
        warehouses_count = len(DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=sandbox))
    except Exception as e:
        print(f"⚠️ Error al contar almacenes en suscripción: {e}")

    # 5. Cajas POS
    box_limit = int(profile.get('boxLimit', 0) or 0)
    additional_box_cost = float(profile.get('additionalBoxCost', 0.0) or 0.0)
    boxes_count = 0
    try:
        boxes_count = len(DatabaseService.get_cash_registers(owner_uid, company_id=company_id, sandbox=sandbox))
    except Exception as e:
        print(f"⚠️ Error al contar cajas en suscripción: {e}")

    current_docs = stats.get('prod_current_cycle', stats.get('total_invoices', 0))
    doc_excess = max(0, current_docs - document_limit) if document_limit > 0 else 0
    doc_excess_cost = doc_excess * additional_cost

    emp_excess = max(0, active_employees_count - employee_limit) if employee_limit > 0 else 0
    emp_excess_cost = emp_excess * additional_employee_cost

    user_excess = max(0, team_members_count - user_limit) if user_limit > 0 else 0
    user_excess_cost = user_excess * additional_user_cost

    branch_excess = max(0, branches_count - branch_limit) if branch_limit > 0 else 0
    branch_excess_cost = branch_excess * additional_branch_cost

    warehouse_excess = max(0, warehouses_count - warehouse_limit) if warehouse_limit > 0 else 0
    warehouse_excess_cost = warehouse_excess * additional_warehouse_cost

    box_excess = max(0, boxes_count - box_limit) if box_limit > 0 else 0
    box_excess_cost = box_excess * additional_box_cost

    total_excess_cost = (doc_excess_cost + emp_excess_cost + user_excess_cost +
                         branch_excess_cost + warehouse_excess_cost + box_excess_cost)

    from app.utils.plan_limits import is_resource_excess_blocked

    resource_metrics = {
        'documents': {
            'label': 'Documentos Fiscales (e-CF)',
            'icon': 'fa-solid fa-file-invoice',
            'limit': document_limit,
            'current': current_docs,
            'excess': doc_excess,
            'unit_cost': additional_cost,
            'excess_cost': doc_excess_cost,
            'unit': 'docs',
            'visible': True,
            'blocked': is_resource_excess_blocked(profile, 'documents'),
        },
        'employees': {
            'label': 'Empleados en Nómina',
            'icon': 'fa-solid fa-users-gear',
            'limit': employee_limit,
            'current': active_employees_count,
            'excess': emp_excess,
            'unit_cost': additional_employee_cost,
            'excess_cost': emp_excess_cost,
            'unit': 'empleados',
            'visible': has_nomina or employee_limit > 0 or active_employees_count > 0,
            'blocked': is_resource_excess_blocked(profile, 'employees'),
        },
        'users': {
            'label': 'Usuarios / Colaboradores',
            'icon': 'fa-solid fa-users',
            'limit': user_limit,
            'current': team_members_count,
            'excess': user_excess,
            'unit_cost': additional_user_cost,
            'excess_cost': user_excess_cost,
            'unit': 'usuarios',
            'visible': True,
            'blocked': is_resource_excess_blocked(profile, 'users'),
        },
        'branches': {
            'label': 'Sucursales',
            'icon': 'fa-solid fa-building',
            'limit': branch_limit,
            'current': branches_count,
            'excess': branch_excess,
            'unit_cost': additional_branch_cost,
            'excess_cost': branch_excess_cost,
            'unit': 'sucursales',
            'visible': True,
            'blocked': is_resource_excess_blocked(profile, 'branches'),
        },
        'warehouses': {
            'label': 'Almacenes',
            'icon': 'fa-solid fa-warehouse',
            'limit': warehouse_limit,
            'current': warehouses_count,
            'excess': warehouse_excess,
            'unit_cost': additional_warehouse_cost,
            'excess_cost': warehouse_excess_cost,
            'unit': 'almacenes',
            'visible': True,
            'blocked': is_resource_excess_blocked(profile, 'warehouses'),
        },
        'boxes': {
            'label': 'Cajas POS',
            'icon': 'fa-solid fa-cash-register',
            'limit': box_limit,
            'current': boxes_count,
            'excess': box_excess,
            'unit_cost': additional_box_cost,
            'excess_cost': box_excess_cost,
            'unit': 'cajas',
            'visible': box_limit > 0 or boxes_count > 0 or 'pos' in active_modules,
            'blocked': is_resource_excess_blocked(profile, 'boxes'),
        },
    }

    previous_monthly_payment = profile.get('previous_monthlyPayment')
    previous_additional_document_cost = profile.get('previous_additionalDocumentCost')
    previous_document_limit = profile.get('previous_documentLimit')
    plan_change_date = None
    pcd = profile.get('plan_change_date')
    if pcd:
        try:
            plan_change_date = datetime.strptime(str(pcd)[:10], '%Y-%m-%d')
        except (ValueError, TypeError):
            pass
    
    billing_history = DatabaseService.get_billing_history(
        owner_uid, company_id=company_id, billing_day=billing_day, monthly_payment=monthly_payment,
        additional_document_cost=additional_cost, document_limit=document_limit, created_at=created_at,
        previous_monthly_payment=previous_monthly_payment,
        previous_additional_document_cost=previous_additional_document_cost,
        previous_document_limit=previous_document_limit,
        plan_change_date=plan_change_date,
    )
    storage_used = DatabaseService.get_storage_usage_mb(owner_uid, company_id=company_id)
    storage_limit = profile.get('storageLimitMB', 512) or 512
    storage_addons_gb = float(profile.get('additionalStorageGB', 0) or 0)
    storage_addon_cost = float(profile.get('additionalStorageCost', 0) or 0)
    effective_storage_limit = float(storage_limit) + storage_addons_gb * 1024
    storage_available = max(0.0, effective_storage_limit - storage_used)

    cancel_scheduled = profile.get('cancel_at_period_end', False)
    cancel_date = profile.get('cancel_scheduled_date', '')

    # Calcular prorrateo para el ciclo actual si aplica
    proration_current = None
    if plan_change_date and stats.get('current_cycle_start') and stats.get('current_cycle_end'):
        try:
            cs = datetime.strptime(stats['current_cycle_start'], '%Y-%m-%d')
            ce = datetime.strptime(stats['current_cycle_end'], '%Y-%m-%d')
            if cs <= plan_change_date <= ce:
                total_days = (ce - cs).days + 1
                days_before = max(0, (plan_change_date - cs).days)
                days_after = total_days - days_before
                old_rate = float(previous_monthly_payment or monthly_payment)
                new_rate = monthly_payment
                prorated = round((old_rate * days_before / total_days) + (new_rate * days_after / total_days), 2)
                proration_current = {
                    'old_rate': old_rate,
                    'new_rate': new_rate,
                    'days_before': days_before,
                    'days_after': days_after,
                    'total_days': total_days,
                    'prorated_fee': prorated,
                    'change_date': plan_change_date.strftime('%Y-%m-%d'),
                }
        except (ValueError, TypeError):
            pass

    base_fee = proration_current['prorated_fee'] if proration_current else monthly_payment
    total_projected_bill = base_fee + total_excess_cost

    return render_template('subscription.html', active_page='subscription',
        profile=profile, plan_name=plan_name, stats=stats, payments=payments,
        billing_history=billing_history, storage_used=storage_used, storage_limit=storage_limit,
        storage_addons_gb=storage_addons_gb, storage_addon_cost=storage_addon_cost,
        effective_storage_limit=effective_storage_limit, storage_available=storage_available,
        cancel_scheduled=cancel_scheduled, cancel_date=cancel_date,
        proration_current=proration_current,
        resource_metrics=resource_metrics,
        total_excess_cost=total_excess_cost,
        total_projected_bill=total_projected_bill)

@web_invoices_bp.route('/suscripcion/storage-addon', methods=['POST'])
@require_permission('canViewSubscription', 'Suscripción y Consumo')
def activate_storage_addon():
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    user = session['user']
    permissions = user.get('permissions', {})
    if not permissions.get('canManageStorageAddons', user.get('role') in ('owner', 'admin')):
        flash('No tienes permiso para contratar almacenamiento adicional.', 'error')
        return redirect(url_for('web_invoices.client_subscription_page'))
    try:
        quantity_gb = int(request.form.get('quantity_gb', 0))
    except (TypeError, ValueError):
        quantity_gb = 0
    company_id = session.get('selected_company_id')
    owner_uid = user['ownerUID']
    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    if not profile or quantity_gb < 1 or quantity_gb > 100:
        flash('Selecciona una cantidad válida de 1 a 100 GB.', 'error')
        return redirect(url_for('web_invoices.client_subscription_page'))
    unit_price = float(profile.get('additionalStorageCost', 0) or 0)
    if unit_price <= 0:
        flash('Tu plan no tiene configurado un costo por GB adicional.', 'error')
        return redirect(url_for('web_invoices.client_subscription_page'))
    try:
        addon = DatabaseService.activate_storage_addon(company_id, owner_uid, quantity_gb, unit_price, user.get('uid', owner_uid))
        flash(f"Se habilitaron {addon['quantityGB']} GB. Se agregarán ${addon['monthlyCharge']:.2f} a tu próxima factura.", 'success')
    except Exception as e:
        flash(f'No se pudo habilitar el almacenamiento adicional: {e}', 'error')
    return redirect(url_for('web_invoices.client_subscription_page'))

def _update_profile_fields(owner_uid, updates, company_id=None):
    """Actualiza campos específicos del perfil de empresa en Firestore sin sobrescribir todo."""
    from app.services.db_service import db_firestore, _cached_company_profile
    from app.cache import cache
    try:
        db_firestore.collection('users').document(owner_uid)\
            .collection('config').document('profile').update(updates)
        if company_id:
            company_updates = {}
            key_map = {
                'planId': 'plan_id',
                'plan_version': 'plan_version',
                'cancel_at_period_end': 'cancel_at_period_end',
                'cancel_scheduled_date': 'cancel_scheduled_date',
                'monthlyPayment': 'monthly_payment',
                'documentLimit': 'document_limit',
                'userLimit': 'user_limit',
                'storageLimitMB': 'storage_limit_mb',
                'branchLimit': 'branch_limit',
                'additionalBranchCost': 'additional_branch_cost',
                'warehouseLimit': 'warehouse_limit',
                'additionalWarehouseCost': 'additional_warehouse_cost',
                'employeeLimit': 'employee_limit',
                'additionalEmployeeCost': 'additional_employee_cost',
                'boxLimit': 'box_limit',
                'additionalBoxCost': 'additional_box_cost',
                'additionalDocumentCost': 'additional_document_cost',
                'additionalUserCost': 'additional_user_cost',
                'posEnabled': 'pos_enabled',
                'previous_monthlyPayment': 'previous_monthly_payment',
                'previous_additionalDocumentCost': 'previous_additional_document_cost',
                'previous_documentLimit': 'previous_document_limit',
                'plan_change_date': 'plan_change_date',
            }
            for k, v in updates.items():
                company_updates[key_map.get(k, k)] = v
                company_updates[k] = v
            db_firestore.collection('companies').document(company_id).set(company_updates, merge=True)
        cache.delete_memoized(_cached_company_profile, owner_uid)
    except Exception as e:
        print(f"⚠️ Error actualizando perfil: {e}")

@web_invoices_bp.route('/cambiar-plan', methods=['GET', 'POST'])
@require_permission('canViewSubscription', 'Suscripción y Consumo')
def change_plan_page():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    billing_day = profile.get('billingDay', 1)
    
    if request.method == 'POST':
        new_plan_id = request.form.get('plan_id', '').strip()
        if not new_plan_id:
            flash('Selecciona un plan.', 'error')
            return redirect(url_for('web_invoices.change_plan_page'))
        
        plan_data = DatabaseService.get_plan(new_plan_id)
        if not plan_data:
            flash('El plan seleccionado no existe.', 'error')
            return redirect(url_for('web_invoices.change_plan_page'))
        
        if plan_data.get('is_custom', False) or not plan_data.get('visible_on_landing', True):
            flash('Plan no disponible para cambio.', 'error')
            return redirect(url_for('web_invoices.change_plan_page'))
        
        current_plan_id = profile.get('planId', '')
        if current_plan_id == new_plan_id:
            flash('Ya estás en este plan.', 'info')
            return redirect(url_for('web_invoices.change_plan_page'))
        
        # Verificar uso actual vs límites del plan destino (anti-abuso)
        from datetime import datetime, timezone as _tz
        stats = DatabaseService.get_invoice_stats(owner_uid, billing_day, company_id=company_id)
        current_docs = stats.get('prod_current_cycle', 0)
        
        blocked_reasons = []

        _plan_modules = plan_data.get('modules') or {}
        def _plan_module_enabled(_key):
            _m = _plan_modules.get(_key)
            return bool(_m.get('enabled', False)) if isinstance(_m, dict) else bool(_m)
        
        target_doc_limit = plan_data.get('documentLimit', 0)
        if target_doc_limit > 0 and current_docs > target_doc_limit:
            blocked_reasons.append(f'tienes {current_docs} documentos emitidos este ciclo (límite: {target_doc_limit})')
        
        target_storage = plan_data.get('storageLimitMB', 0)
        if target_storage > 0:
            storage_used = DatabaseService.get_storage_usage_mb(owner_uid, company_id=company_id)
            if storage_used > target_storage:
                blocked_reasons.append(f'tienes {storage_used:.1f} MB de almacenamiento (límite: {target_storage} MB)')
        
        target_user_limit = plan_data.get('userLimit', 0)
        if target_user_limit > 0:
            team = DatabaseService.get_team_members(owner_uid, company_id=company_id)
            current_team = len(team)
            if current_team > target_user_limit:
                blocked_reasons.append(f'tienes {current_team} miembros del equipo (límite: {target_user_limit})')
        
        target_branch_limit = plan_data.get('branchLimit', 0)
        if target_branch_limit > 0:
            branches = DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=False)
            current_branches = len(branches)
            if current_branches > target_branch_limit:
                blocked_reasons.append(f'tienes {current_branches} sucursales (límite: {target_branch_limit})')
        
        target_box_limit = plan_data.get('boxLimit', 0)
        if target_box_limit > 0 and _plan_module_enabled('pos'):
            boxes = DatabaseService.get_cash_registers(owner_uid, company_id=company_id, sandbox=False)
            current_boxes = len(boxes)
            if current_boxes > target_box_limit:
                blocked_reasons.append(f'tienes {current_boxes} cajas registradoras (límite: {target_box_limit})')
        
        target_warehouse_limit = plan_data.get('warehouseLimit', 0)
        if target_warehouse_limit > 0 and _plan_module_enabled('inventario'):
            warehouses = DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=False)
            current_warehouses = len(warehouses)
            if current_warehouses > target_warehouse_limit:
                blocked_reasons.append(f'tienes {current_warehouses} almacenes (límite: {target_warehouse_limit})')

        target_employee_limit = plan_data.get('employeeLimit', 0)
        if target_employee_limit > 0 and _plan_module_enabled('nomina'):
            try:
                from app.services import hr_data_service as hr
                current_employees = len([e for e in hr.get_employees(company_id, sandbox=False) if e.get('status') != 'inactivo'])
            except Exception:
                current_employees = 0
            if current_employees > target_employee_limit:
                blocked_reasons.append(f'tienes {current_employees} empleados activos (límite: {target_employee_limit})')

        if blocked_reasons:
            flash('No puedes cambiar a este plan porque ' + ', '.join(blocked_reasons) + '. Reduce tu consumo antes de cambiar.', 'error')
            return redirect(url_for('web_invoices.change_plan_page'))
        
        new_version = (profile.get('plan_version', 0) or 0) + 1
        updates = {'planId': new_plan_id, 'plan_version': new_version}
        for f in ['documentLimit','userLimit','storageLimitMB',
                  'additionalDocumentCost','additionalUserCost','branchLimit',
                  'additionalBranchCost','warehouseLimit','additionalWarehouseCost',
                  'employeeLimit','additionalEmployeeCost',
                  'boxLimit','additionalBoxCost','posEnabled']:
            if f in plan_data:
                updates[f] = plan_data[f]
        plan_price = plan_data.get('monthlyPrice', plan_data.get('monthlyPayment', 0.0))
        updates['monthlyPayment'] = float(plan_price or 0.0)
        updates['monthly_payment'] = float(plan_price or 0.0)
        if profile.get('cancel_at_period_end'):
            updates['cancel_at_period_end'] = False
            updates['cancel_scheduled_date'] = ''
        
        # Guardar valores anteriores para prorrateo
        if profile.get('monthlyPayment') is not None:
            updates['previous_monthlyPayment'] = profile.get('monthlyPayment')
        if profile.get('additionalDocumentCost') is not None:
            updates['previous_additionalDocumentCost'] = profile.get('additionalDocumentCost')
        if profile.get('documentLimit') is not None:
            updates['previous_documentLimit'] = profile.get('documentLimit')
        updates['plan_change_date'] = datetime.now(_tz.utc).strftime('%Y-%m-%d')
        
        _update_profile_fields(owner_uid, updates, company_id=company_id)
        new_name = plan_data.get('name', 'Nuevo Plan')
        flash(f'¡Plan asignado: {new_name} exitosamente! Los cambios se aplicarán de inmediato.', 'success')
        if not current_plan_id:
            return redirect(url_for('web_dashboard.dashboard'))
        return redirect(url_for('web_invoices.client_subscription_page'))
    
    # GET: mostrar planes con uso actual para referencia visual
    plans = DatabaseService.get_visible_plans()
    current_plan_id = profile.get('planId', '')
    current_plan = next((p for p in plans if p['id'] == current_plan_id), None)
    
    stats = DatabaseService.get_invoice_stats(owner_uid, billing_day, company_id=company_id)
    try:
        from app.services import hr_data_service as hr
        employees_count = len([e for e in hr.get_employees(company_id, sandbox=False) if e.get('status') != 'inactivo'])
    except Exception:
        employees_count = 0
    try:
        warehouses_count = len(DatabaseService.get_warehouses(owner_uid, company_id=company_id, sandbox=False))
    except Exception:
        warehouses_count = 0
    current_usage = {
        'docs': stats.get('prod_current_cycle', 0),
        'storage': DatabaseService.get_storage_usage_mb(owner_uid, company_id=company_id),
        'team': len(DatabaseService.get_team_members(owner_uid, company_id=company_id)),
        'branches': len(DatabaseService.get_branches(owner_uid, company_id=company_id, sandbox=False)),
        'boxes': len(DatabaseService.get_cash_registers(owner_uid, company_id=company_id, sandbox=False)),
        'warehouses': warehouses_count,
        'employees': employees_count,
    }
    
    return render_template('change_plan.html', active_page='subscription',
        plans=plans, current_plan_id=current_plan_id, current_plan=current_plan,
        profile=profile, current_usage=current_usage)

@web_invoices_bp.route('/cancelar-suscripcion', methods=['POST'])
@require_permission('canViewSubscription', 'Suscripción y Consumo')
def cancel_subscription():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    
    if profile.get('status') != 'Activo':
        flash('No puedes cancelar una cuenta que no está activa.', 'error')
        return redirect(url_for('web_invoices.client_subscription_page'))
    
    if profile.get('cancel_at_period_end'):
        flash('Ya tienes una cancelación programada.', 'info')
        return redirect(url_for('web_invoices.client_subscription_page'))
    
    from datetime import datetime, timezone
    import calendar
    billing_day = profile.get('billingDay', 1)
    now = datetime.now(timezone.utc)
    if billing_day <= now.day:
        next_month = now.month + 1
        year = now.year
        if next_month > 12:
            next_month = 1
            year += 1
    else:
        next_month = now.month
        year = now.year
    last_day = calendar.monthrange(year, next_month)[1]
    cancel_day = min(billing_day, last_day)
    cancel_date = datetime(year, next_month, cancel_day, 23, 59, 59, tzinfo=timezone.utc)
    cancel_date_str = cancel_date.strftime('%d/%m/%Y')
    
    _update_profile_fields(owner_uid, {
        'cancel_at_period_end': True,
        'cancel_scheduled_date': cancel_date_str,
    }, company_id=company_id)
    flash(f'Cancelación programada para el {cancel_date_str}. Podrás seguir usando el servicio hasta esa fecha.', 'warning')
    return redirect(url_for('web_invoices.client_subscription_page'))

@web_invoices_bp.route('/reactivar-suscripcion', methods=['POST'])
@require_permission('canViewSubscription', 'Suscripción y Consumo')
def reactivate_subscription():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    
    if not profile.get('cancel_at_period_end'):
        flash('No hay cancelación programada.', 'info')
        return redirect(url_for('web_invoices.client_subscription_page'))
    
    _update_profile_fields(owner_uid, {
        'cancel_at_period_end': False,
        'cancel_scheduled_date': '',
    }, company_id=company_id)
    flash('Suscripción reactivada exitosamente.', 'success')
    return redirect(url_for('web_invoices.client_subscription_page'))

@web_invoices_bp.route('/suscripcion/toggle-recurso-adicional', methods=['POST'])
@require_permission('canViewSubscription', 'Suscripción y Consumo')
def toggle_resource_excess():
    if 'user' not in session:
        return jsonify({'success': False, 'error': 'No autorizado'}), 401

    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id') or DatabaseService._resolve_company_id(owner_uid)
    if not company_id:
        return jsonify({'success': False, 'error': 'Empresa no encontrada'}), 404

    from app.utils.plan_limits import RESOURCE_KEYS, RESOURCE_LABELS
    data = request.get_json(silent=True) or request.form.to_dict()
    resource = data.get('resource')
    blocked = data.get('blocked')
    if isinstance(blocked, str):
        blocked = blocked.lower() in ('true', '1', 'yes', 'on')
    else:
        blocked = bool(blocked)

    if resource not in RESOURCE_KEYS:
        return jsonify({'success': False, 'error': f'Recurso inválido: {resource}'}), 400

    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    controls = dict(profile.get('excess_controls') or {})
    controls[resource] = blocked

    from app.services.db_service import db_firestore, _cached_company_profile
    from app.cache import cache

    try:
        db_firestore.collection('companies').document(company_id).set({
            'excess_controls': controls,
            f'block_excess_{resource}': blocked
        }, merge=True)
        db_firestore.collection('users').document(owner_uid).collection('config').document('profile').set({
            'excess_controls': controls,
            f'block_excess_{resource}': blocked
        }, merge=True)
        cache.delete_memoized(_cached_company_profile, owner_uid)
    except Exception as e:
        print(f"⚠️ Error guardando excess_controls en {company_id}: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

    label = RESOURCE_LABELS.get(resource, resource)
    status_text = "bloqueada" if blocked else "desbloqueada (permitida con costo adicional)"
    return jsonify({
        'success': True,
        'resource': resource,
        'blocked': blocked,
        'message': f'Creación adicional de {label} {status_text}.'
    })


# -------------------------------------------------------------
# CxC (Cuentas por Cobrar) and Payment Promises Module
# -------------------------------------------------------------

@web_invoices_bp.route('/cxc')
def cxc_dashboard():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCXC'):
        return render_template('auth/restricted.html', feature_name="Dashboard CxC", required_permission="canManageCXC"), 403
        
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    # Procesar automáticamente recordatorios programados al abrir el módulo de CxC
    try:
        from app.services.notifications import NotificationService
        NotificationService.process_automatic_reminders(owner_uid, company_id=company_id, sandbox=sandbox)
    except Exception as e:
        print(f"⚠️ Error al procesar recordatorios automáticos en CxC Dashboard: {e}")
        
    # 1. Obtener todas las facturas
    invoices = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'), quotations_only=False)
    
    # 2. Filtrar facturas pendientes o vencidas
    # Estados de cobro: Emitida, Parcialmente Cobrada, Vencida (dinámico en get_invoices)
    cxc_invoices = []
    total_outstanding = 0.0
    total_vencido = 0.0
    total_cobrado_periodo = 0.0
    
    for inv in invoices:
        status = inv.get('status')
        # Si es cobrada, sumar al total cobrado para KPIs
        if status == "Cobrada":
            total_cobrado_periodo += float(inv.get('totalPaid', inv.get('netPayable', 0.0)))
        elif status in ["Emitida", "Parcialmente Cobrada", "Vencida", "Revisión de Pago"]:
            # Excluir Consumidor Final o facturas sin cliente asociado de la cartera de CxC
            client_name = inv.get('clientName', '')
            client_id = inv.get('clientId', '')
            if not client_id or 'consumidor final' in client_name.lower():
                continue
                
            cxc_invoices.append(inv)
            rem_bal = float(inv.get('remainingBalance', inv.get('netPayable', 0.0)))
            total_outstanding += rem_bal
            if status == "Vencida":
                total_vencido += rem_bal
                
    # 3. Obtener promesas de pago
    promises = DatabaseService.get_payment_promises(owner_uid, company_id=company_id, sandbox=sandbox)
    active_promises = [p for p in promises if p.get('estado') == 'Pendiente']
    total_prometido = sum(float(p.get('montoPrometido', 0.0)) for p in active_promises)
    
    # Obtener listado de clientes para el formulario de promesas/búsquedas si es necesario
    clients = DatabaseService.get_clients(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    
    # Exportar a CSV si se solicita
    if request.args.get('export') == 'csv':
        import io
        from datetime import datetime
        output = io.StringIO()
        writer = csv.writer(output, quoting=csv.QUOTE_ALL)
        writer.writerow(["Factura #", "Cliente", "Fecha Emisión", "Fecha Vencimiento", "Total Facturado (RD$)", "Balance Pendiente (RD$)", "Estatus"])
        for inv in cxc_invoices:
            writer.writerow([
                inv.get("invoiceNumber", ""),
                inv.get("clientName", ""),
                inv.get("date", "")[:10],
                inv.get("dueDate", "")[:10],
                f"{inv.get('total', 0.0):.2f}",
                f"{inv.get('remainingBalance', inv.get('netPayable', 0.0)):.2f}",
                inv.get("status", "")
            ])
        dest = io.BytesIO()
        dest.write(b'\xef\xbb\xbf')  # UTF-8 BOM
        dest.write(output.getvalue().encode('utf-8'))
        dest.seek(0)
        filename = f"cxc_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.csv"
        return send_file(
            dest,
            mimetype="text/csv",
            as_attachment=True,
            download_name=filename
        )

    bank_accounts = DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox)

    # Enlace del portal global por factura (recordatorios por WhatsApp)
    from app.utils.security import build_clients_portal_url
    portal_url = build_clients_portal_url()
    for inv in cxc_invoices:
        inv['portalUrl'] = portal_url

    return render_template(
        'cxc/dashboard.html',
        active_page='cxc',
        invoices=cxc_invoices,
        promises=promises,
        clients=clients,
        total_outstanding=total_outstanding,
        total_vencido=total_vencido,
        total_cobrado=total_cobrado_periodo,
        total_prometido=total_prometido,
        active_promises_count=len(active_promises),
        company=company,
        bank_accounts=bank_accounts
    )


@web_invoices_bp.route('/cxc/pay/<invoice_id>', methods=['POST'])
def cxc_quick_pay(invoice_id):
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCXC'):
        flash('No tienes permiso para registrar cobros.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash('Factura no encontrada.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    if invoice.get('dgiiStatus') in ['REJECTED', 'RECHAZADO']:
        flash('No se puede registrar pagos a una factura cuyo comprobante fiscal fue rechazado por la DGII.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    if invoice.get('status') == 'Anulada':
        flash('No se puede registrar pagos a una factura anulada.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    before_invoice = invoice.copy()
    remaining_balance = float(invoice.get('remainingBalance', invoice.get('netPayable', 0.0)))

    try:
        amount = float(request.form.get('amount', remaining_balance))
    except ValueError:
        amount = 0.0

    if amount <= 0.0:
        flash('El monto a cobrar debe ser mayor a cero.', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))
    if amount > remaining_balance + 0.01:
        flash(f'El monto (RD$ {amount:,.2f}) no puede superar el balance pendiente (RD$ {remaining_balance:,.2f}).', 'error')
        return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))

    payment_method = request.form.get('paymentMethod', 'Cheque / Transferencia')
    if payment_method == 'Efectivo':
        bank = 'Caja Efectivo'
        reference_number = 'Pago en Efectivo'
    else:
        bank = request.form.get('bank', 'Banco Popular Dominicano')
        reference_number = request.form.get('referenceNumber', 'Abono Registrado')

    bank_account_id = request.form.get('bankAccountId', '')

    payment_dict = {
        "paymentMethod": payment_method,
        "bank": bank,
        "referenceNumber": reference_number,
        "paymentDate": datetime.now(timezone.utc).isoformat(),
        "registeredBy": session['user']['email'],
        "amount": amount,
        "moraAction": "perdonado",
        "moraForgiven": 0,
        "bankAccountId": bank_account_id
    }

    try:
        DatabaseService.register_invoice_payment(owner_uid, invoice_id, payment_dict, company_id=company_id, sandbox=sandbox)
        new_balance = max(0.0, remaining_balance - amount)
        if new_balance <= 0.01:
            flash('¡Factura liquidada y saldada al 100% con éxito!', 'success')
        else:
            flash(f'¡Abono de RD$ {amount:,.2f} registrado con éxito! Pendiente: RD$ {new_balance:,.2f}.', 'success')

        updated_invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
        from app.services.audit_service import AuditService, MODULE_FACTURAS
        AuditService.log_from_request(
            owner_uid=owner_uid, action="PAYMENT", module=MODULE_FACTURAS,
            entity_id=invoice_id,
            entity_label=f"Cobro rápido CxC: RD$ {amount:,.2f} - {payment_method}",
            user_session=session.get('user', {}),
            before=before_invoice, after=updated_invoice,
            sandbox=sandbox
        )
    except Exception as e:
        flash(f'Error al registrar el cobro: {str(e)}', 'error')

    return redirect(url_for('web_invoices.invoice_detail', invoice_id=invoice_id))


@web_invoices_bp.route('/cxc/settings/reminders', methods=['POST'])
def save_cxc_reminders_settings():
    if 'user' not in session: return jsonify({"success": False, "message": "No autorizado"}), 401
    if not check_permission('canManageCXC'):
        return jsonify({"success": False, "message": "Permiso insuficiente"}), 403
        
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    data = request.get_json(silent=True) or {}
    
    existing_profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    existing_profile['autoRemindersEnabled'] = data.get('enabled') is True or data.get('enabled') == 'true'
    try:
        existing_profile['autoRemindersDays'] = int(data.get('days', 0))
    except ValueError:
        existing_profile['autoRemindersDays'] = 0
    existing_profile['autoRemindersMethod'] = data.get('method', 'email')
    existing_profile['autoRemindersTone'] = data.get('tone', 'formal')
    
    DatabaseService.save_company_profile(owner_uid, existing_profile, company_id=company_id)
    return jsonify({"success": True, "message": "Configuración de recordatorios actualizada correctamente."})

@web_invoices_bp.route('/cxc/promises/add', methods=['POST'])
def add_payment_promise():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCXC'):
        flash("No tienes permiso para gestionar promesas de pago.", "error")
        return redirect(url_for('web_invoices.cxc_dashboard'))
        
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    invoice_id = request.form.get('invoiceId')
    fecha_promesa = request.form.get('fechaPromesa')
    monto_prometido = request.form.get('montoPrometido', 0.0)
    notas = request.form.get('notas', '')
    
    if not invoice_id or not fecha_promesa:
        flash("Factura y fecha de promesa son campos obligatorios.", "error")
        return redirect(url_for('web_invoices.cxc_dashboard'))
        
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        flash("Factura no encontrada.", "error")
        return redirect(url_for('web_invoices.cxc_dashboard'))
        
    promise_id = str(uuid.uuid4())
    promise_dict = {
        "clientId": invoice.get("clientId", ""),
        "clientName": invoice.get("clientName", "Cliente General"),
        "invoiceId": invoice_id,
        "invoiceNumber": invoice.get("invoiceNumber", ""),
        "fechaPromesa": fecha_promesa,
        "montoPrometido": float(monto_prometido),
        "estado": "Pendiente",
        "notas": notas
    }
    
    DatabaseService.save_payment_promise(owner_uid, promise_id, promise_dict, company_id=company_id, sandbox=sandbox)
    
    # Registrar también en el CRM del cliente como interacción programada
    if invoice.get("clientId"):
        interaction_dict = {
            "type": "Promesa de Pago",
            "title": f"Promesa de Pago Registrada",
            "content": f"El cliente prometió pagar RD$ {float(monto_prometido):,.2f} el {fecha_promesa}. Notas: {notas}",
            "date": datetime.now(timezone.utc).isoformat(),
            "nextContactDate": fecha_promesa,
            "completed": False,
            "registeredBy": session['user'].get('name', 'Usuario')
        }
        DatabaseService.save_client_interaction(owner_uid, invoice["clientId"], str(uuid.uuid4()), interaction_dict, company_id=company_id, sandbox=sandbox)
        
    flash("Promesa de pago registrada exitosamente.", "success")
    return redirect(url_for('web_invoices.cxc_dashboard'))

@web_invoices_bp.route('/cxc/promises/<promise_id>/update-status', methods=['POST'])
def update_payment_promise_status(promise_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCXC'):
        return jsonify({"success": False, "message": "No autorizado"}), 403
        
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    data = request.get_json(silent=True) or {}
    new_estado = data.get("estado", "Cumplida") # Cumplida o Incumplida
    
    promises = DatabaseService.get_payment_promises(owner_uid, company_id=company_id, sandbox=sandbox)
    target_promise = None
    for p in promises:
        if p['id'] == promise_id:
            target_promise = p
            break
            
    if not target_promise:
        return jsonify({"success": False, "message": "Promesa no encontrada"}), 404
        
    target_promise['estado'] = new_estado
    DatabaseService.save_payment_promise(owner_uid, promise_id, target_promise, company_id=company_id, sandbox=sandbox)
    
    # Registrar en CRM
    if target_promise.get("clientId"):
        interaction_dict = {
            "type": "CRM",
            "title": f"Promesa de Pago - {new_estado}",
            "content": f"La promesa de pago por RD$ {float(target_promise.get('montoPrometido', 0.0)):,.2f} fue marcada como {new_estado}.",
            "date": datetime.now(timezone.utc).isoformat(),
            "completed": True,
            "registeredBy": session['user'].get('name', 'Usuario')
        }
        DatabaseService.save_client_interaction(owner_uid, target_promise["clientId"], str(uuid.uuid4()), interaction_dict, company_id=company_id, sandbox=sandbox)
        
    return jsonify({"success": True, "message": f"Promesa marcada como {new_estado}."})

@web_invoices_bp.route('/cxc/remind/<invoice_id>/<method>', methods=['POST'])
def send_invoice_cxc_reminder(invoice_id, method):
    if 'user' not in session:
        return jsonify({"success": False, "message": "No autorizado"}), 401
        
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        return jsonify({"success": False, "message": "Factura no encontrada"}), 404
        
    data = request.get_json(silent=True) or {}
    recipient = data.get("recipient", "").strip()
    custom_message = data.get("message", "").strip() or None
    
    if not recipient:
        if method == 'email':
            recipient = invoice.get("clientEmail", "")
        else:
            recipient = invoice.get("clientPhone", "")
            
    if not recipient:
        return jsonify({"success": False, "message": "No se especificó contacto de destino."}), 400
        
    from app.services.notifications import NotificationService
    from app.utils.security import build_clients_portal_url
    portal_url = build_clients_portal_url()
    
    success, message = NotificationService.send_cxc_reminder(
        owner_uid=owner_uid,
        company_id=company_id,
        invoice=invoice,
        recipient_contact=recipient,
        method=method,
        sandbox=sandbox,
        portal_url=portal_url,
        custom_message=custom_message
    )
    
    if success:
        return jsonify({"success": True, "message": message, "portal_url": portal_url})
    else:
        return jsonify({"success": False, "message": message}), 500


@web_invoices_bp.route('/cxc/write-off/<invoice_id>', methods=['POST'])
def cxc_write_off(invoice_id):
    if 'user' not in session:
        return jsonify({"success": False, "message": "No autorizado"}), 401
    if not check_permission('canManageCXC'):
        return jsonify({"success": False, "message": "Permiso insuficiente"}), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
    if not invoice:
        return jsonify({"success": False, "message": "Factura no encontrada"}), 404
    if invoice.get('status') not in ('Vencida', 'Emitida'):
        return jsonify({"success": False, "message": "Solo se pueden castigar facturas vencidas o emitidas"}), 400
    reason = request.form.get('reason', '')
    amount = float(request.form.get('amount', invoice.get('remainingBalance', 0)))
    try:
        from app.services.accounting_service import AccountingService
        accounts = DatabaseService.get_chart_of_accounts(owner_uid, company_id=company_id)
        bad_debt = next((a for a in accounts if 'incobrable' in a.get('name','').lower()), None)
        lines = [{"accountId": bad_debt['id'], "accountCode": bad_debt.get('code',''), "accountName": bad_debt.get('name',''), "debit": amount, "credit": 0, "description": f"Castigo {invoice.get('invoiceNumber','')}"}]
        cxc = next((a for a in accounts if a.get('usage') == 'cxc'), None)
        if cxc:
            lines.append({"accountId": cxc['id'], "accountCode": cxc.get('code',''), "accountName": cxc.get('name',''), "debit": 0, "credit": amount, "description": f"Castigo {invoice.get('invoiceNumber','')}"})
        AccountingService.generate_entry(company_id, {"entryType":"standard","date":datetime.now(timezone.utc).strftime("%Y-%m-%d"),"concept":f"Castigo factura {invoice.get('invoiceNumber','')}","lines":lines,"createdBy":session.get('user',{}).get('name','')}, sandbox=sandbox)
    except (ImportError, StopIteration):
        pass
    invoice['status'] = 'Castigada'
    invoice['remainingBalance'] = 0.0
    invoice['writeOffReason'] = reason
    invoice['writeOffDate'] = datetime.now(timezone.utc).isoformat()
    DatabaseService.save_invoice(owner_uid, invoice_id, invoice, company_id=company_id, sandbox=sandbox)
    return jsonify({"success": True, "message": "Factura castigada"})


# =========================================================================
# ANTICIPOS DE CLIENTES (CLIENT ADVANCES)
# =========================================================================

@web_invoices_bp.route('/cxc/advances')
def cxc_advances_list():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCXCAdvances'):
        return render_template('auth/restricted.html', feature_name="Anticipos de Clientes", required_permission="canManageCXCAdvances"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    project_id = g.get('project_id')
    advances = DatabaseService.get_client_advances(owner_uid, company_id=company_id, sandbox=sandbox, project_id=project_id)
    total_activos = sum(a.get("amount", 0.0) for a in advances if a.get("status") == "Activo")
    total_aplicados = sum(a.get("appliedAmount", 0.0) for a in advances if a.get("status") == "Aplicado")
    clients = DatabaseService.get_clients(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=project_id)
    bank_accounts = DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox)
    client_map = {c.get('id'): c.get('razonSocial', '') for c in clients}
    bank_map = {b.get('id'): b.get('name', '') for b in bank_accounts}
    all_quotations = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=project_id, quotations_only=True)
    quot_map = {q.get('id'): q for q in all_quotations}
    for a in advances:
        if not a.get('clientName'):
            if a.get('clientId') and a['clientId'] in client_map:
                a['clientName'] = client_map[a['clientId']]
            elif a.get('quotationId') and a['quotationId'] in quot_map:
                qt = quot_map[a['quotationId']]
                qt_client_id = qt.get('clientId', '')
                if qt_client_id and qt_client_id in client_map:
                    a['clientName'] = client_map[qt_client_id]
                    a['clientId'] = qt_client_id
        if not a.get('bank') and a.get('bankAccountId') and a['bankAccountId'] in bank_map:
            a['bank'] = bank_map[a['bankAccountId']]
    active_quotations = [q for q in all_quotations if q.get("status") in ("Borrador", "Pendiente Aut. Cliente", "Aprobada") and not q.get("convertedToInvoiceId")]
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    return render_template(
        'cxc/advances_list.html',
        active_page='cxc_advances',
        advances=advances,
        total_activos=total_activos,
        total_aplicados=total_aplicados,
        clients=clients,
        bank_accounts=bank_accounts,
        quotations=active_quotations,
        company=company,
        now=datetime.now(timezone.utc).isoformat()
    )


@web_invoices_bp.route('/cxc/advances/new', methods=['GET', 'POST'])
def cxc_advances_new():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCXCAdvances'):
        return render_template('auth/restricted.html', feature_name="Anticipos de Clientes", required_permission="canManageCXCAdvances"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    project_id = g.get('project_id')
    if request.method == 'POST':
        advance_id = str(uuid.uuid4())
        amount = float(request.form.get('amount', 0))
        if amount <= 0:
            flash('El monto del anticipo debe ser mayor a cero.', 'error')
            return redirect(url_for('web_invoices.cxc_advances_new'))
        payment_method = request.form.get('paymentMethod', 'Efectivo')
        bank_account_id = request.form.get('bankAccountId', '')
        bank_name = request.form.get('bank', '')
        if not bank_name and bank_account_id:
            try:
                bank_acc = DatabaseService.get_bank_account(owner_uid, bank_account_id, company_id=company_id, sandbox=sandbox)
                if bank_acc:
                    bank_name = bank_acc.get('name', '')
            except Exception:
                pass
        client_name = request.form.get('clientName', '')
        client_id = request.form.get('clientId', '')
        if not client_name and client_id:
            try:
                client = DatabaseService.get_client(owner_uid, client_id, company_id=company_id, sandbox=sandbox)
                if client:
                    client_name = client.get('razonSocial', '')
            except Exception:
                pass
        advance_dict = {
            "id": advance_id,
            "clientId": client_id,
            "clientName": client_name,
            "clientRNC": request.form.get('clientRNC', ''),
            "amount": amount,
            "paymentMethod": payment_method,
            "bank": bank_name,
            "bankAccountId": request.form.get('bankAccountId', ''),
            "referenceNumber": request.form.get('referenceNumber', ''),
            "paymentDate": request.form.get('paymentDate', datetime.now(timezone.utc).isoformat()),
            "registeredBy": session['user'].get('email', ''),
            "notes": request.form.get('notes', ''),
            "quotationId": request.form.get('quotationId', ''),
            "quotationNumber": request.form.get('quotationNumber', ''),
            "status": "Activo",
            "branchId": session.get('selected_branch_id', 'default-sucursal-principal'),
            "projectId": request.form.get('projectId') or session.get('selected_project_id') or None,
        }
        try:
            if advance_dict["clientName"]:
                clients = DatabaseService.get_clients(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=project_id)
                matched = [c for c in clients if c.get("razonSocial", "").strip().lower() == advance_dict["clientName"].strip().lower()]
                if matched:
                    advance_dict["clientId"] = matched[0].get("id", advance_dict["clientId"])
                    advance_dict["clientRNC"] = matched[0].get("rnc", advance_dict.get("clientRNC", ""))
            DatabaseService.save_client_advance(owner_uid, advance_id, advance_dict, company_id=company_id, sandbox=sandbox)
            from app.services.accounting_service import AccountingService
            AccountingService.auto_generate_client_advance_entry(company_id, advance_dict, sandbox=sandbox)
            bank_account_id = advance_dict.get("bankAccountId")
            if bank_account_id:
                try:
                    bank_acc = DatabaseService.get_bank_account(owner_uid, bank_account_id, company_id=company_id, sandbox=sandbox)
                    if bank_acc:
                        DatabaseService.save_bank_account(owner_uid, bank_account_id, {
                            **bank_acc,
                            "currentBalance": bank_acc["currentBalance"] + amount
                        }, company_id=company_id, sandbox=sandbox)
                except Exception as bank_err:
                    print(f"⚠️ Error al actualizar saldo bancario: {bank_err}")
            flash(f'¡Anticipo de RD$ {amount:,.2f} registrado con éxito!', 'success')
        except Exception as e:
            flash(f'Error al registrar el anticipo: {str(e)}', 'error')
        return redirect(url_for('web_invoices.cxc_advances_list'))
    clients = DatabaseService.get_clients(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=project_id)
    bank_accounts = DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox)
    quotations = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=project_id, quotations_only=True)
    active_quotations = [q for q in quotations if q.get("status") in ("Borrador", "Pendiente Aut. Cliente", "Aprobada") and not q.get("convertedToInvoiceId")]
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    return render_template(
        'cxc/advances_form.html',
        active_page='cxc_advances_new',
        advance=None,
        clients=clients,
        bank_accounts=bank_accounts,
        quotations=active_quotations,
        company=company
    )


@web_invoices_bp.route('/cxc/advances/<advance_id>/edit', methods=['GET', 'POST'])
def cxc_advances_edit(advance_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCXCAdvances'):
        return render_template('auth/restricted.html', feature_name="Anticipos de Clientes", required_permission="canManageCXCAdvances"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    project_id = g.get('project_id')
    advance = DatabaseService.get_client_advance(owner_uid, advance_id, company_id=company_id, sandbox=sandbox)
    if not advance:
        flash('Anticipo no encontrado.', 'error')
        return redirect(url_for('web_invoices.cxc_advances_list'))
    if advance.get("status") != "Activo":
        flash('Solo se pueden editar anticipos en estado Activo.', 'error')
        return redirect(url_for('web_invoices.cxc_advances_list'))
    if not advance.get("clientName") and advance.get("clientId"):
        try:
            client = DatabaseService.get_client(owner_uid, advance["clientId"], company_id=company_id, sandbox=sandbox)
            if client:
                advance["clientName"] = client.get('razonSocial', '')
        except Exception:
            pass
    if not advance.get("bank") and advance.get("bankAccountId"):
        try:
            bank_acc = DatabaseService.get_bank_account(owner_uid, advance["bankAccountId"], company_id=company_id, sandbox=sandbox)
            if bank_acc:
                advance["bank"] = bank_acc.get('name', '')
        except Exception:
            pass
    if request.method == 'POST':
        amount = float(request.form.get('amount', 0))
        if amount <= 0:
            flash('El monto del anticipo debe ser mayor a cero.', 'error')
            return redirect(url_for('web_invoices.cxc_advances_edit', advance_id=advance_id))
        old_bank_account_id = advance.get("bankAccountId")
        old_amount = float(advance.get("amount", 0))
        client_id = request.form.get('clientId', advance.get("clientId", ""))
        client_name = request.form.get('clientName', advance.get("clientName", ""))
        if not client_name and client_id:
            try:
                client = DatabaseService.get_client(owner_uid, client_id, company_id=company_id, sandbox=sandbox)
                if client:
                    client_name = client.get('razonSocial', '')
            except Exception:
                pass
        bank_account_id = request.form.get('bankAccountId', advance.get("bankAccountId", ""))
        bank_name = request.form.get('bank', advance.get("bank", ""))
        if not bank_name and bank_account_id:
            try:
                bank_acc = DatabaseService.get_bank_account(owner_uid, bank_account_id, company_id=company_id, sandbox=sandbox)
                if bank_acc:
                    bank_name = bank_acc.get('name', '')
            except Exception:
                pass
        advance["clientId"] = client_id
        advance["clientName"] = client_name
        advance["clientRNC"] = request.form.get('clientRNC', advance.get("clientRNC", ""))
        advance["amount"] = amount
        advance["paymentMethod"] = request.form.get('paymentMethod', advance.get("paymentMethod", "Efectivo"))
        advance["bank"] = bank_name
        advance["bankAccountId"] = bank_account_id
        advance["referenceNumber"] = request.form.get('referenceNumber', advance.get("referenceNumber", ""))
        advance["paymentDate"] = request.form.get('paymentDate', advance.get("paymentDate", ""))
        advance["notes"] = request.form.get('notes', advance.get("notes", ""))
        advance["quotationId"] = request.form.get('quotationId', advance.get("quotationId", ""))
        advance["quotationNumber"] = request.form.get('quotationNumber', advance.get("quotationNumber", ""))
        advance["projectId"] = request.form.get('projectId') or session.get('selected_project_id') or advance.get("projectId")
        try:
            if old_bank_account_id and old_bank_account_id != advance.get("bankAccountId"):
                try:
                    old_bank = DatabaseService.get_bank_account(owner_uid, old_bank_account_id, company_id=company_id, sandbox=sandbox)
                    if old_bank:
                        DatabaseService.save_bank_account(owner_uid, old_bank_account_id, {
                            **old_bank,
                            "currentBalance": max(0.0, old_bank["currentBalance"] - old_amount)
                        }, company_id=company_id, sandbox=sandbox)
                except Exception:
                    pass
            DatabaseService.save_client_advance(owner_uid, advance_id, advance, company_id=company_id, sandbox=sandbox)
            new_bank_account_id = advance.get("bankAccountId")
            if new_bank_account_id and new_bank_account_id != old_bank_account_id:
                try:
                    new_bank = DatabaseService.get_bank_account(owner_uid, new_bank_account_id, company_id=company_id, sandbox=sandbox)
                    if new_bank:
                        DatabaseService.save_bank_account(owner_uid, new_bank_account_id, {
                            **new_bank,
                            "currentBalance": new_bank["currentBalance"] + amount
                        }, company_id=company_id, sandbox=sandbox)
                except Exception:
                    pass
            elif new_bank_account_id and new_bank_account_id == old_bank_account_id and amount != old_amount:
                try:
                    bank_acc = DatabaseService.get_bank_account(owner_uid, new_bank_account_id, company_id=company_id, sandbox=sandbox)
                    if bank_acc:
                        DatabaseService.save_bank_account(owner_uid, new_bank_account_id, {
                            **bank_acc,
                            "currentBalance": bank_acc["currentBalance"] - old_amount + amount
                        }, company_id=company_id, sandbox=sandbox)
                except Exception:
                    pass
            flash('¡Anticipo actualizado con éxito!', 'success')
        except Exception as e:
            flash(f'Error al actualizar el anticipo: {str(e)}', 'error')
        return redirect(url_for('web_invoices.cxc_advances_list'))
    clients = DatabaseService.get_clients(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=project_id)
    bank_accounts = DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox)
    quotations = DatabaseService.get_invoices(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=project_id, quotations_only=True)
    active_quotations = [q for q in quotations if q.get("status") in ("Borrador", "Pendiente Aut. Cliente", "Aprobada") and not q.get("convertedToInvoiceId")]
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    return render_template(
        'cxc/advances_form.html',
        active_page='cxc_advances_edit',
        advance=advance,
        clients=clients,
        bank_accounts=bank_accounts,
        quotations=active_quotations,
        company=company
    )


@web_invoices_bp.route('/cxc/advances/<advance_id>/delete', methods=['POST'])
def cxc_advances_delete(advance_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCXCAdvances'):
        flash('No tienes permiso para anular anticipos.', 'error')
        return redirect(url_for('web_invoices.cxc_advances_list'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    advance = DatabaseService.get_client_advance(owner_uid, advance_id, company_id=company_id, sandbox=sandbox)
    if not advance:
        flash('Anticipo no encontrado.', 'error')
        return redirect(url_for('web_invoices.cxc_advances_list'))
    if advance.get("status") == "Aplicado":
        flash('No se puede anular un anticipo que ya fue aplicado a una factura.', 'error')
        return redirect(url_for('web_invoices.cxc_advances_list'))
    try:
        DatabaseService.delete_client_advance(owner_uid, advance_id, company_id=company_id, sandbox=sandbox)
        flash('Anticipo anulado correctamente. El saldo bancario fue revertido.', 'success')
    except Exception as e:
        flash(f'Error al anular el anticipo: {str(e)}', 'error')
    return redirect(url_for('web_invoices.cxc_advances_list'))


@web_invoices_bp.route('/cxc/advances/apply', methods=['POST'])
def cxc_advances_apply():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageCXCAdvances'):
        flash('No tienes permiso para aplicar anticipos.', 'error')
        return redirect(url_for('web_invoices.cxc_advances_list'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    invoice_id = request.form.get('invoiceId', '')
    advance_ids = request.form.getlist('advanceIds')
    if not invoice_id:
        flash('Debe seleccionar una factura.', 'error')
        return redirect(url_for('web_invoices.cxc_advances_list'))
    if not advance_ids:
        flash('Debe seleccionar al menos un anticipo.', 'error')
        return redirect(url_for('web_invoices.cxc_advances_list'))
    try:
        result = DatabaseService.apply_client_advances_to_invoice(owner_uid, invoice_id, advance_ids, company_id=company_id, sandbox=sandbox)
        invoice = DatabaseService.get_invoice(owner_uid, invoice_id, company_id=company_id, sandbox=sandbox)
        if invoice:
            from app.services.accounting_service import AccountingService
            AccountingService.auto_generate_advance_application_entry(company_id, invoice, result["appliedAdvances"], sandbox=sandbox)
        flash(f'¡{len(result["appliedAdvances"])} anticipos aplicados por RD$ {result["totalApplied"]:,.2f}! Nuevo saldo pendiente: RD$ {result["netPayable"]:,.2f}.', 'success')
    except Exception as e:
        flash(f'Error al aplicar anticipos: {str(e)}', 'error')
    return redirect(url_for('web_invoices.cxc_advances_list'))


@web_invoices_bp.route('/expenses/cxp/batch-pay', methods=['POST'])
def cxp_batch_pay():
    if 'user' not in session:
        return jsonify({"success": False, "message": "No autorizado"}), 401
    if not check_permission('canManageCXP'):
        return jsonify({"success": False, "message": "Permiso insuficiente"}), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    eids = request.form.getlist('expense_ids')
    bank_account_id = request.form.get('bankAccountId', '').strip()
    if not eids:
        return jsonify({"success": False, "message": "Selecciona al menos un gasto"}), 400
    if not bank_account_id:
        return jsonify({"success": False, "message": "Selecciona la cuenta bancaria del pago"}), 400
    total, paid = 0.0, 0
    for eid in eids:
        try:
            exp = DatabaseService.get_expense(owner_uid, eid, company_id=company_id, sandbox=sandbox)
            if not exp:
                continue
            rem = float(exp.get('cxpRemainingBalance', exp.get('amount', 0)))
            total += rem
            DatabaseService.save_cxp_payment(owner_uid, eid, rem, company_id=company_id, registered_by=session.get('user',{}).get('name',''), bank_account_id=bank_account_id, sandbox=sandbox, requested_by_uid=session.get('user',{}).get('uid',''))
            paid += 1
        except Exception:
            pass
    return jsonify({"success": True, "paid": paid, "total": total})
# EXPORTACIÓN CONTABLE
# =========================================================================================
from app.services.accounting_export_service import AccountingExportService, EXPORT_FORMATS, DEFAULT_CHART_OF_ACCOUNTS


@web_invoices_bp.route('/reports/export/accounting')
def accounting_export_page():
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canAccountingExport')):
        return render_template('auth/restricted.html', feature_name="Exportación contable", required_permission="canAccountingExport"), 403
    return render_template('reports/accounting_export.html',
                           formats=EXPORT_FORMATS,
                           active_page='reports')


@web_invoices_bp.route('/reports/export/accounting/download', methods=['POST'])
def accounting_export_download():
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not (session.get('user', {}).get('role') == 'owner' or check_permission('canAccountingExport')):
        return jsonify(success=False, error="Permiso denegado"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    export_type = request.form.get('exportType', 'sales')
    fmt = request.form.get('format', 'csv_std')
    date_from = request.form.get('dateFrom', '')
    date_to = request.form.get('dateTo', '')

    real = [inv for inv in all_invoices if not inv.get('isQuotation') and inv.get('status') not in ('Anulada', 'Borrador', 'Pagado pero no emitido')]

    if date_from:
        real = [inv for inv in real if (inv.get('date') or '')[:10] >= date_from]
    if date_to:
        real = [inv for inv in real if (inv.get('date') or '')[:10] <= date_to]

    all_expenses = DatabaseService.get_expenses(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id'))
    real_exp = [exp for exp in all_expenses if exp.get('status') not in ('Anulada',)]
    if date_from:
        real_exp = [exp for exp in real_exp if (exp.get('date') or '')[:10] >= date_from]
    if date_to:
        real_exp = [exp for exp in real_exp if (exp.get('date') or '')[:10] <= date_to]

    from flask import send_file
    if export_type == 'sales':
        buf = AccountingExportService.export_sales(owner_uid, real, fmt=fmt)
        filename = f"contabilidad_ventas_{datetime.now(timezone.utc).strftime('%Y%m%d')}.csv"
    elif export_type == 'expenses':
        buf = AccountingExportService.export_expenses(owner_uid, real_exp, fmt=fmt)
        filename = f"contabilidad_gastos_{datetime.now(timezone.utc).strftime('%Y%m%d')}.csv"
    else:
        flash('❌ Tipo de exportación inválido.', 'error')
        return redirect(url_for('web_invoices.accounting_export_page'))

    return send_file(buf, mimetype="text/csv", as_attachment=True, download_name=filename)


@web_invoices_bp.route('/api/save-chart-of-accounts', methods=['POST'])
def save_chart_of_accounts():
    if 'user' not in session:
        return jsonify(success=False, error="No autorizado"), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    coa = {}
    for key in DEFAULT_CHART_OF_ACCOUNTS:
        val = request.form.get(f'coa_{key}', '').strip()
        if val:
            coa[key] = val
    profile = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    profile["chartOfAccounts"] = coa
    DatabaseService.save_company_profile(owner_uid, profile, company_id=company_id)
    flash('✅ Plan de cuentas actualizado.', 'success')
    return redirect(url_for('web_invoices.accounting_export_page'))


@web_invoices_bp.route('/reports/bi')
def bi_dashboard():
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not check_permission('canViewBI'):
        return render_template('auth/restricted.html', feature_name="Inteligencia de Negocios (BI)", required_permission="canViewBI"), 403
    return redirect(url_for('web_dashboard.dashboard'))


# =========================================================================
# IMPORTACIÓN DE XML DE GASTOS
# =========================================================================

@web_invoices_bp.route('/expenses/import')
def expense_import_page():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canExpenses'):
        return render_template('auth/restricted.html', feature_name="Importar XML", required_permission="canExpenses"), 403
    return render_template('expenses/import.html', active_page='expenses',
                           categories=["Comida y Restaurantes", "Transporte y Combustible",
                                       "Servicios Básicos", "Software y Tecnología",
                                       "Materiales de Oficina", "Alquileres",
                                       "Impuestos y Tasas", "Otros Gastos"])


@web_invoices_bp.route('/expenses/import/preview', methods=['POST'])
def expense_import_preview():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canExpenses'):
        return jsonify({"success": False, "error": "Sin permiso"}), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    xml_file = request.files.get('xml_file')
    pdf_file = request.files.get('pdf_file')

    if not xml_file or not xml_file.filename:
        return jsonify({"success": False, "message": "Debes subir un archivo XML."}), 400

    try:
        xml_bytes = xml_file.read()
    except Exception as e:
        return jsonify({"success": False, "message": f"Error al leer XML: {e}"}), 400

    from app.services.xml_import_service import XMLImportService
    parsed = XMLImportService.parse_ecf_xml(xml_bytes)
    if not parsed.get("success"):
        return jsonify({"success": False, "message": parsed.get("message", "Error al parsear XML")}), 400

    errors = XMLImportService.validate_fiscal_structure(parsed)
    if errors:
        return jsonify({"success": False, "message": "Errores de validación: " + "; ".join(errors)}), 400

    from app.services.supplier_service import SupplierService
    supplier_id, _ = SupplierService.get_or_create_supplier(
        owner_uid, parsed["supplierRnc"], parsed["supplierName"],
        parsed.get("supplierAddress", ""), sandbox=sandbox, company_id=company_id
    )

    from app.services.ai_classifier_service import AIExpenseClassifier
    items_text = XMLImportService.items_to_text(parsed)
    ai_result = AIExpenseClassifier.classify_expense_from_import(
        owner_uid, parsed["supplierName"], parsed["supplierRnc"],
        items_text, parsed["total"], parsed.get("issueDate", ""), parsed["ecfType"]
    )

    duplicate = AIExpenseClassifier.detect_duplicate(
        owner_uid, parsed["supplierRnc"], parsed["total"],
        parsed.get("issueDate", ""), sandbox=sandbox
    )

    import json
    import uuid
    preview_id = str(uuid.uuid4())
    session_data = {
        "parsed": parsed,
        "ai_result": ai_result,
        "supplier_id": supplier_id,
        "items_text": items_text,
        "duplicate": duplicate,
    }
    if 'expense_import_previews' not in session:
        session['expense_import_previews'] = {}
    session['expense_import_previews'][preview_id] = session_data
    session.modified = True

    return jsonify({
        "success": True,
        "preview_id": preview_id,
        "parsed": {
            "encf": parsed.get("encf", ""),
            "ecfType": parsed.get("ecfType", ""),
            "supplierName": parsed.get("supplierName", ""),
            "supplierRnc": parsed.get("supplierRnc", ""),
            "supplierAddress": parsed.get("supplierAddress", ""),
            "issueDate": parsed.get("issueDate", ""),
            "subtotal": parsed.get("subtotal", 0),
            "totalITBIS": parsed.get("totalITBIS", 0),
            "total": parsed.get("total", 0),
            "items": parsed.get("items", []),
        },
        "ai": ai_result,
        "duplicate": duplicate,
        "supplier_id": supplier_id,
        "categories": AIExpenseClassifier.CATEGORIES,
    })


@web_invoices_bp.route('/expenses/import/confirm', methods=['POST'])
def expense_import_confirm():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canExpenses'):
        return jsonify({"success": False, "error": "Sin permiso"}), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    import uuid
    expense_id = str(uuid.uuid4())
    data = request.get_json(force=True) or {}

    preview_id = data.get("preview_id", "")
    encf = data.get("encf", "")
    ecf_type = data.get("ecfType", _by_code("E31").code)
    supplier_rnc = "".join(filter(str.isdigit, str(data.get("supplierRnc", ""))))
    supplier_name = data.get("supplierName", "")
    supplier_address = data.get("supplierAddress", "")
    date = data.get("issueDate", "")
    subtotal = float(data.get("subtotal", 0))
    itbis = float(data.get("totalITBIS", 0))
    total = float(data.get("total", 0))
    category = data.get("category", "Otros Gastos")
    tipo_gasto = data.get("tipoGastoDGII", "02")
    concept = data.get("concept", supplier_name)
    payment_type = data.get("paymentType", "Contado")
    is_recurring = data.get("isRecurring", False)
    recurrence_interval = data.get("recurrenceInterval", "mensual") if is_recurring else ""
    is_deductible = data.get("isDeductible", True)

    # Recuperar datos del preview para el reporte
    ai_result = {}
    duplicate = None
    preview_data = session.get('expense_import_previews', {}).get(preview_id)
    if preview_data:
        ai_result = preview_data.get("ai_result", {})
        duplicate = preview_data.get("duplicate")

    from app.services.supplier_service import SupplierService
    supplier_id, supplier_created = SupplierService.get_or_create_supplier(
        owner_uid, supplier_rnc, supplier_name, supplier_address, sandbox=sandbox, company_id=company_id
    )

    importMeta = {
        "encf": encf,
        "ecfType": ecf_type,
        "supplierName": supplier_name,
        "supplierRnc": supplier_rnc,
        "total": total,
        "itbis": itbis,
        "subtotal": subtotal,
        "date": date[:10] if date else "",
        "concept": concept,
        "category": category,
        "tipoGasto": tipo_gasto,
        "paymentType": payment_type,
        "isDeductible": is_deductible,
        "isRecurring": is_recurring,
        "recurrenceInterval": recurrence_interval,
        "aiConfidence": ai_result.get("confidence", 0),
        "aiCategory": ai_result.get("category", ""),
        "anomalies": ai_result.get("anomalies", []),
        "duplicate": duplicate,
        "supplierCreated": supplier_created,
        "supplierId": supplier_id or "",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    expense_dict = {
        "supplierType": "formal",
        "concept": concept,
        "category": category,
        "currency": "DOP",
        "exchangeRate": 1.0,
        "amountOriginal": total,
        "amount": total,
        "date": date[:10] if date else "",
        "rncEmisor": supplier_rnc,
        "providerName": supplier_name,
        "ncf": encf,
        "isMinorExpense": False,
        "isSyncedWithDGII": False,
        "qrCodeURL": "",
        "xmlSignature": "",
        "notes": f"Importado de XML e-CF. Proveedor: {supplier_name}",
        "isRecurring": is_recurring,
        "recurrenceInterval": recurrence_interval,
        "nextOccurrenceDate": "",
        "recurrenceEndDate": "",
        "associatedInvoiceId": "",
        "itbisAmountOriginal": itbis,
        "itbisAmount": itbis,
        "isITBISDeductible": is_deductible,
        "isDeductible": is_deductible,
        "firebaseAttachmentURLs": [],
        "attachments": [],
        "ecfType": ecf_type,
        "ecfNumber": encf,
        "cne": "",
        "tipoGastoDGII": tipo_gasto,
        "paymentType": payment_type,
        "cxpStatus": "Pagado" if payment_type == "Contado" else "Pendiente",
        "cxpRemainingBalance": 0.0 if payment_type == "Contado" else total,
        "approvalStatus": "Aprobado",
        "requestedBy": session['user'].get('name', 'Usuario'),
        "approvedBy": session['user'].get('name', 'Usuario'),
        "dueDate": "",
        "encf": encf,
        "emisionMode": "",
        "trackId": "",
        "xmlContent": "",
        "supplierId": supplier_id or "",
        "_importMeta": importMeta,
        "branchId": session.get('selected_branch_id') or 'default-sucursal-principal',
        "projectId": session.get('selected_project_id') or None
    }

    try:
        DatabaseService.save_expense(owner_uid, expense_id, expense_dict, company_id=company_id, sandbox=sandbox)
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve)}), 400

    from app.services.audit_service import AuditService, ACTION_CREATE, MODULE_GASTOS
    AuditService.log_from_request(
        owner_uid=owner_uid, action=ACTION_CREATE, module=MODULE_GASTOS,
        entity_id=expense_id,
        entity_label=f"Gasto importado de XML: {concept} (RD$ {total:.2f})",
        user_session=session.get('user', {}), after=expense_dict, sandbox=sandbox
    )

    flash(f'Gasto importado exitosamente. {ecf_type} - {encf}', 'success')
    return jsonify({
        "success": True,
        "expense_id": expense_id,
        "redirect": url_for("web_invoices.expense_import_report", expense_id=expense_id),
    })


@web_invoices_bp.route('/expenses/import/report/<expense_id>')
def expense_import_report(expense_id):
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not check_permission('canExpenses'):
        return render_template('auth/restricted.html', feature_name="Informe de Importación", required_permission="canExpenses"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    from app.services.db_service import DatabaseService
    expense = DatabaseService.get_expense(owner_uid, expense_id, company_id=company_id, sandbox=sandbox)

    if not expense:
        flash('El gasto no fue encontrado.', 'error')
        return redirect(url_for('web_invoices.expense_import_page'))

    report_data = expense.get("_importMeta", {})

    total = report_data.get("total", 0)
    itbis = report_data.get("itbis", 0)

    alerts = []
    if report_data.get("duplicate") and report_data["duplicate"].get("duplicate"):
        d = report_data["duplicate"]
        alerts.append({
            "type": "warning",
            "icon": "fa-triangle-exclamation",
            "title": "Posible gasto duplicado",
            "message": f"Ya existe un gasto similar de {d.get('existingConcept', '')} por RD$ {float(d.get('existingAmount', 0)):,.2f} del {d.get('existingDate', '')}.",
        })
    for anomaly in report_data.get("anomalies", []):
        alerts.append({
            "type": "warning",
            "icon": "fa-triangle-exclamation",
            "title": "Anomalía detectada",
            "message": anomaly,
        })
    ai_conf = report_data.get("aiConfidence", 0)
    if ai_conf and ai_conf < 0.7:
        alerts.append({
            "type": "info",
            "icon": "fa-circle-info",
            "title": "Clasificación con poca confianza",
            "message": f"La IA clasificó este gasto con solo {round(ai_conf * 100)}% de confianza. Revise la categoría y el tipo de gasto asignados.",
        })
    if itbis == 0 and total > 100000:
        alerts.append({
            "type": "info",
            "icon": "fa-circle-info",
            "title": "Monto elevado sin ITBIS",
            "message": "El monto del documento es superior a RD$ 100,000 pero no incluye ITBIS. Verifique si el proveedor está exento.",
        })
    if report_data.get("supplierCreated"):
        alerts.append({
            "type": "info",
            "icon": "fa-building",
            "title": "Nuevo proveedor registrado",
            "message": f"El proveedor {report_data.get('supplierName', '')} fue creado automáticamente durante la importación.",
        })

    return render_template('expenses/import_report.html',
                           expense=expense, report=report_data, alerts=alerts,
                           active_page='expenses')


@web_invoices_bp.route('/api/ai/receipt-ocr', methods=['POST'])
def api_ai_receipt_ocr():
    if 'user' not in session:
        return jsonify({"success": False, "error": "No autorizado"}), 401
    
    file = request.files.get('file')
    if not file:
        return jsonify({"success": False, "error": "No se recibió ningún archivo"}), 400
        
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    file_bytes = file.read()
    
    mime_type = file.mimetype or "image/jpeg"
    filename = file.filename or ""
    if filename.lower().endswith(('.heic', '.heif')):
        mime_type = "image/heic"
        
    from app.services.ai_service import AIService
    res = AIService.analyze_receipt_ocr(owner_uid, file_bytes, mime_type)
    return jsonify(res)


@web_invoices_bp.route('/api/expenses/ocr-with-items', methods=['POST'])
def api_expenses_ocr_with_items():
    if 'user' not in session:
        return jsonify({"success": False, "error": "No autorizado"}), 401

    file = request.files.get('file')
    if not file:
        return jsonify({"success": False, "error": "No se recibio ningun archivo"}), 400

    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    file_bytes = file.read()

    if len(file_bytes) > 6 * 1024 * 1024:
        return jsonify({"success": False, "error": "El archivo excede el tamano maximo de 6MB"}), 400

    mime_type = file.mimetype or "image/jpeg"
    filename = file.filename or ""
    if filename.lower().endswith(('.heic', '.heif')):
        mime_type = "image/heic"

    from app.services.ai_service import AIService
    res = AIService.analyze_receipt_ocr(owner_uid, file_bytes, mime_type)

    if not res.get("success"):
        return jsonify(res)

    extracted = res["data"]

    supplier_info = {"exists": False, "rnc": "", "razon_social": "", "supplier": None}
    rnc_emisor = extracted.get("rncEmisor", "")
    if rnc_emisor and len(rnc_emisor) in [9, 11]:
        from app.services.supplier_service import SupplierService
        existing_supplier = SupplierService.get_supplier_by_rnc(owner_uid, rnc_emisor, sandbox=sandbox, company_id=company_id)
        if existing_supplier:
            supplier_info["exists"] = True
            cr_fields = {"id": existing_supplier.get("id"), "rnc": existing_supplier.get("rnc"),
                         "name": existing_supplier.get("name"), "supplierType": existing_supplier.get("supplierType"),
                         "ecfTypeEmits": existing_supplier.get("ecfTypeEmits"), "creditDays": existing_supplier.get("creditDays")}
            supplier_info["supplier"] = {k: v for k, v in cr_fields.items() if v}
            supplier_info["rnc"] = rnc_emisor
            supplier_info["razon_social"] = existing_supplier.get("name", "")
        else:
            from app.services.dgii import DGIIService
            dgii_res = DGIIService.validate_and_fetch_rnc(rnc_emisor)
            supplier_info["rnc"] = rnc_emisor
            if not dgii_res.get("error"):
                supplier_info["razon_social"] = dgii_res.get("razon_social", "")

    supplier_name = extracted.get("supplierName", "")
    if not supplier_info.get("razon_social") and supplier_name:
        supplier_info["razon_social"] = supplier_name
    elif supplier_name and supplier_info.get("razon_social"):
        pass

    attachment_url = None
    attachment_info = None
    try:
        temp_id = str(uuid.uuid4())
        safe_name = filename.replace(' ', '_') if filename else 'documento_ocr'
        dest_path = f"users/{owner_uid}/expenses/ocr_temp/{temp_id}/{safe_name}"
        upload_mime = mime_type if mime_type != "image/heic" else "image/jpeg"
        public_url = DatabaseService.upload_file_to_storage(file_bytes, dest_path, upload_mime)
        attachment_url = public_url
        attachment_info = {"url": public_url, "type": "factura", "name": safe_name}
    except Exception as e:
        print(f"Error al subir adjunto OCR: {e}")

    return jsonify({
        "success": True,
        "data": extracted,
        "supplier": supplier_info,
        "attachment_url": attachment_url,
        "attachment": attachment_info
    })


@web_invoices_bp.route('/api/ai/classify-expense', methods=['POST', 'GET'])
def api_ai_classify_expense():
    if 'user' not in session:
        return jsonify({"success": False, "error": "No autorizado"}), 401
        
    concept = request.values.get('concept', '').strip()
    if not concept:
        return jsonify({"success": False, "error": "El concepto es requerido"}), 400
        
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    from app.services.ai_service import AIService
    code = AIService.classify_dgii_expense(owner_uid, concept)
    return jsonify({"success": True, "code": code})


@web_invoices_bp.route('/api/ai/draft-collection', methods=['POST'])
def api_ai_draft_collection():
    if 'user' not in session:
        return jsonify({"success": False, "error": "No autorizado"}), 401
        
    if request.is_json:
        data = request.json
    else:
        data = request.form
        
    client_name = data.get('client_name', '').strip()
    amount_str = data.get('amount', '0.00').strip()
    due_date = data.get('due_date', '').strip()
    status = data.get('status', '').strip()
    tone = data.get('tone', 'formal').strip()
    
    try:
        amount = float(amount_str.replace(',', ''))
    except ValueError:
        amount = 0.00
        
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sender_name = session['user'].get('name', session['user'].get('email', 'Usuario'))
    from app.services.ai_service import AIService
    message = AIService.draft_collection_message(owner_uid, client_name, amount, due_date, status, tone, sender_name=sender_name)
    return jsonify({"success": True, "message": message})


@web_invoices_bp.route('/api/invoices/search', methods=['GET'])
def api_search_invoices():
    if 'user' not in session:
        return jsonify({"success": False, "error": "No autorizado"}), 401
    
    q = request.args.get('q', '').strip()
    if not q:
        return jsonify({"success": True, "results": []})
        
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    results = DatabaseService.search_invoices_by_number(owner_uid, q, company_id=company_id, sandbox=sandbox)
    return jsonify({"success": True, "results": results})

@web_invoices_bp.route('/api/dgii/rnc/<rnc>', methods=['GET'])
def web_lookup_rnc(rnc):
    if 'user' not in session:
        return jsonify({"success": False, "error": "No autorizado"}), 401
    try:
        res = DGIIService.validate_and_fetch_rnc(rnc)
        return jsonify(res)
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


def _get_taggable_users(owner_uid, company_id=None):
    taggable_users = []
    owner_prof = DatabaseService.get_user_profile(owner_uid, company_id=company_id)
    if owner_prof:
        taggable_users.append({
            "uid": owner_uid,
            "name": owner_prof.get("name", "Propietario"),
            "email": owner_prof.get("email", ""),
            "role": "owner"
        })
    team = DatabaseService.get_team_members(owner_uid, company_id=company_id) or []
    for member in team:
        taggable_users.append({
            "uid": member.get("uid"),
            "name": member.get("name", ""),
            "email": member.get("email", ""),
            "role": member.get("role", "collaborator")
        })
    return taggable_users


def process_resource_comment_mentions(owner_uid, content, resource_type, resource_id, resource_label, sandbox):
    taggable_users = _get_taggable_users(owner_uid)
    for u in taggable_users:
        name = u.get("name", "")
        email = u.get("email", "")
        uid = u.get("uid")
        if not uid or not email:
            continue
            
        if 'user' in session and session['user'].get('uid') == uid:
            continue
            
        import re
        import html
        escaped_name = re.escape(name)
        escaped_email = re.escape(email)
        pattern = rf"@({escaped_name}|{escaped_email})\b"
        if re.search(pattern, content, re.IGNORECASE):
            notif_id = str(uuid.uuid4())
            
            if resource_type == "expenses":
                link = f"/expenses/{resource_id}?sandbox={'true' if sandbox else 'false'}"
                msg = f"{session['user'].get('name', session['user']['email'])} te mencionó en un comentario del gasto: {resource_label}."
            elif resource_type == "contracts":
                link = f"/contracts/{resource_id}?sandbox={'true' if sandbox else 'false'}"
                msg = f"{session['user'].get('name', session['user']['email'])} te mencionó en un comentario del contrato: {resource_label}."
            elif resource_type == "shifts":
                link = f"/pos/admin/shift/{resource_id}?sandbox={'true' if sandbox else 'false'}"
                msg = f"{session['user'].get('name', session['user']['email'])} te mencionó en un comentario del turno de caja: {resource_label}."
            elif resource_type == "authorizations":
                link = f"/rrhh/authorizations/{resource_id}?sandbox={'true' if sandbox else 'false'}"
                msg = f"{session['user'].get('name', session['user']['email'])} te mencionó en un comentario de la autorización: {resource_label}."
            elif resource_type == "mass_actions":
                link = f"/rrhh/mass-actions/{resource_id}?sandbox={'true' if sandbox else 'false'}"
                msg = f"{session['user'].get('name', session['user']['email'])} te mencionó en un comentario de la acción masiva: {resource_label}."
            else:
                link = f"/invoices/{resource_id}?sandbox={'true' if sandbox else 'false'}"
                msg = f"{session['user'].get('name', session['user']['email'])} te mencionó en un comentario del documento {resource_label}."
                
            notif_dict = {
                "id": notif_id,
                "title": "Nueva mención en un comentario",
                "message": msg,
                "documentId": resource_id,
                "documentNumber": resource_label,
                "link": link,
                "createdAt": datetime.now(timezone.utc).isoformat(),
                "read": False,
                "type": "mention",
                "sandbox": bool(sandbox)
            }
            DatabaseService.create_user_notification(uid, notif_dict)
            
            from flask import request
            try:
                base_url = request.host_url.rstrip('/')
            except Exception:
                base_url = os.environ.get("PORTAL_BASE_URL", "http://localhost:5001").rstrip('/')
            doc_url = f"{base_url}{link}"
            
            from app.services.notifications import NotificationService
            
            # Obtener el nombre comercial de la empresa
            company = DatabaseService.get_company(owner_uid, company_id=company_id) or {}
            issuer_company_name = company.get("tradeName") or company.get("companyName") or get_product_name()
            
            NotificationService.send_mention_notification(
                recipient_email=email,
                recipient_name=name,
                commenter_name=session['user'].get('name', session['user']['email']),
                comment_snippet=content[:150] + ("..." if len(content) > 150 else ""),
                doc_number=resource_label,
                doc_url=doc_url,
                issuer_company_name=issuer_company_name,
                sandbox=sandbox
            )


@web_invoices_bp.route('/expenses/<expense_id>')
def expense_detail(expense_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canExpenses'):
        return render_template('auth/restricted.html', feature_name="Detalle de Gasto", required_permission="canExpenses"), 403
        
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    expense = DatabaseService.get_expense(owner_uid, expense_id, company_id=company_id, sandbox=sandbox)
    if not expense:
        flash('Gasto no encontrado.', 'error')
        return redirect(url_for('web_invoices.list_expenses'))
        
    comments = DatabaseService.get_resource_comments(owner_uid, "expenses", expense_id, company_id=company_id, sandbox=sandbox)
    taggable_users = _get_taggable_users(owner_uid, company_id=company_id)
    
    is_cxp = expense.get('paymentType') == 'Crédito'
    cxp_payments = []
    if is_cxp:
        cxp_payments = DatabaseService.get_cxp_payments(owner_uid, expense_id, company_id=company_id, sandbox=sandbox)

    linked_entry = None
    all_entries = DatabaseService.get_accounting_entries(owner_uid, company_id=company_id, sandbox=sandbox)
    for e in all_entries:
        if e.get("status") != "voided" and e.get("referenceType") == "expense" and e.get("referenceId") == expense_id:
            linked_entry = e
            break

    company = None
    try:
        company = DatabaseService.get_company_profile(owner_uid, company_id=company_id)
    except Exception:
        pass

    bank_accounts = []
    try:
        bank_accounts = DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox)
    except Exception:
        pass

    history_logs = []
    try:
        from app.services.audit_service import AuditService
        history_logs = AuditService.get_entity_logs(owner_uid, expense_id, company_id=company_id)
    except Exception as e:
        print(f"Error al obtener logs de auditoría del gasto: {e}")

    qr_base64 = None
    qr_code_url = ""
    if expense.get('encf'):
        try:
            import qrcode, io, base64
            from app.services.dgii_cert_service import DgiiCertService
            qr_code_url = DgiiCertService.qr_reparado_con_disco(company, expense, company_id) \
                or expense.get('qrCodeURL', '')
            if qr_code_url:
                qr = qrcode.QRCode(version=1, box_size=10, border=0)
                qr.add_data(qr_code_url)
                qr.make(fit=True)
                img = qr.make_image(fill_color="black", back_color="white")
                stream = io.BytesIO()
                img.save(stream, format='PNG')
                qr_base64 = base64.b64encode(stream.getvalue()).decode('utf-8')
                if qr_code_url != expense.get('qrCodeURL'):
                    try:
                        expense["qrCodeURL"] = qr_code_url
                        DatabaseService.save_expense(owner_uid, expense_id, expense,
                                                     company_id=company_id, sandbox=sandbox)
                    except Exception:
                        pass
        except Exception as qr_err:
            print(f"Error al generar QR del gasto {expense_id}: {qr_err}")

    return render_template(
        'expenses/detail.html',
        active_page='expenses',
        expense=expense,
        company=company,
        comments=comments,
        taggable_users=taggable_users,
        is_cxp=is_cxp,
        cxp_payments=cxp_payments,
        can_approve_payments=(session.get('user', {}).get('role') == 'owner') or check_permission('canApprovePayments'),
        format_mentions=format_mentions,
        linked_entry=linked_entry,
        bank_accounts=bank_accounts,
        history_logs=history_logs,
        qr_base64=qr_base64,
        qr_code_url=qr_code_url,
    )


@web_invoices_bp.route('/expenses/<expense_id>/payments/<payment_id>/void', methods=['POST'])
def void_expense_payment(expense_id, payment_id):
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    if not check_permission('canVoidPayment'):
        return render_template('auth/restricted.html', feature_name="Anular pago de gasto", required_permission="canVoidPayment"), 403
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    user = session.get('user', {})
    reason = request.form.get('reason', '').strip()
    if not reason:
        flash('Debe indicar el motivo de la anulación del pago.', 'error')
        return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))

    voided_by = user.get('email') or user.get('name') or 'Usuario'
    ok, message = DatabaseService.void_cxp_payment(
        owner_uid, expense_id, payment_id,
        voided_by=voided_by, reason=reason,
        company_id=company_id, sandbox=sandbox,
    )
    if ok:
        from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_GASTOS
        AuditService.log_from_request(
            owner_uid=owner_uid, action=ACTION_UPDATE, module=MODULE_GASTOS,
            entity_id=expense_id,
            entity_label=f"Pago de gasto anulado: {payment_id} - {reason}",
            user_session=user, sandbox=sandbox,
        )
    flash(message, 'success' if ok else 'error')
    return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))


@web_invoices_bp.route('/expenses/<expense_id>/payments/<payment_id>/approve', methods=['POST'])
def approve_expense_payment(expense_id, payment_id):
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    user = session.get('user', {})
    is_owner = user.get('role') == 'owner'
    if not (is_owner or check_permission('canApprovePayments')):
        return render_template('auth/restricted.html', feature_name="Aprobar pago de gasto", required_permission="canApprovePayments"), 403
    owner_uid = user.get('ownerUID')
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    user_uid = user.get('uid', '')
    notes = request.form.get('notes', '').strip()

    approved_by = user.get('email') or user.get('name') or 'Usuario'
    ok, message = DatabaseService.approve_cxp_payment(
        owner_uid, expense_id, payment_id,
        approved_by=approved_by, approved_by_uid=user_uid, notes=notes,
        company_id=company_id, sandbox=sandbox,
    )
    if ok:
        from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_GASTOS
        AuditService.log_from_request(
            owner_uid=owner_uid, action=ACTION_UPDATE, module=MODULE_GASTOS,
            entity_id=expense_id,
            entity_label=f"Pago de gasto aprobado: {payment_id}",
            user_session=user, sandbox=sandbox,
        )
    flash(message, 'success' if ok else 'error')
    return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))


@web_invoices_bp.route('/expenses/<expense_id>/payments/<payment_id>/reject', methods=['POST'])
def reject_expense_payment(expense_id, payment_id):
    if 'user' not in session:
        return redirect(url_for('web_auth.login'))
    user = session.get('user', {})
    is_owner = user.get('role') == 'owner'
    if not (is_owner or check_permission('canApprovePayments')):
        return render_template('auth/restricted.html', feature_name="Rechazar pago de gasto", required_permission="canApprovePayments"), 403
    owner_uid = user.get('ownerUID')
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    notes = request.form.get('notes', '').strip()
    rejected_by = user.get('email') or user.get('name') or 'Usuario'
    ok, message = DatabaseService.reject_cxp_payment(
        owner_uid, expense_id, payment_id,
        rejected_by=rejected_by, rejected_by_uid=user.get('uid', ''), notes=notes,
        company_id=company_id, sandbox=sandbox,
    )
    if ok:
        from app.services.audit_service import AuditService, ACTION_UPDATE, MODULE_GASTOS
        AuditService.log_from_request(
            owner_uid=owner_uid, action=ACTION_UPDATE, module=MODULE_GASTOS,
            entity_id=expense_id,
            entity_label=f"Pago de gasto rechazado: {payment_id}",
            user_session=user, sandbox=sandbox,
        )
    flash(message, 'success' if ok else 'error')
    return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))


@web_invoices_bp.route('/expenses/<expense_id>/attach', methods=['POST'])
def attach_expense_document(expense_id):
    """Agrega documentos a un gasto existente sin pasar por el flujo de edición completo."""
    if 'user' not in session:
        return jsonify({"success": False, "error": "No autorizado"}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    expense = DatabaseService.get_expense(owner_uid, expense_id, company_id=company_id, sandbox=sandbox)
    if not expense:
        return jsonify({"success": False, "error": "Gasto no encontrado."}), 404

    attachment_files = request.files.getlist('attachments[]')
    attachment_types = request.form.getlist('attachmentTypes[]')

    existing_attachments = expense.get('attachments', [])
    existing_urls = expense.get('firebaseAttachmentURLs', [])

    if not existing_attachments and existing_urls:
        existing_attachments = [{'url': u, 'type': 'otro', 'name': u.split('/')[-1].split('?')[0]} for u in existing_urls]

    new_attachments = list(existing_attachments)
    new_urls = list(existing_urls)
    uploaded_count = 0
    errors = []

    for i, att_file in enumerate(attachment_files):
        if att_file and att_file.filename:
            try:
                file_data = att_file.read()
                mime_type = att_file.content_type or "application/octet-stream"
                safe_name = att_file.filename.replace(' ', '_')
                dest_path = f"users/{owner_uid}/expenses/{expense_id}/{safe_name}"
                public_url = DatabaseService.upload_file_to_storage(file_data, dest_path, mime_type)
                att_type = attachment_types[i] if i < len(attachment_types) else 'otro'
                new_urls.append(public_url)
                new_attachments.append({'url': public_url, 'type': att_type, 'name': att_file.filename})
                uploaded_count += 1
            except Exception as e:
                errors.append(str(e))

    if uploaded_count > 0:
        from app.services.db_service import db_firestore, firebase_initialized
        if firebase_initialized:
            coll_name = "sandbox_expenses" if sandbox else "expenses"
            db_firestore.collection("users").document(owner_uid).collection(coll_name).document(expense_id).update({
                "attachments": new_attachments,
                "firebaseAttachmentURLs": new_urls
            })

    wants_json = request.headers.get('Accept', '').find('application/json') != -1 or request.args.get('format') == 'json'
    if wants_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({
            "success": uploaded_count > 0,
            "uploaded": uploaded_count,
            "errors": errors,
            "attachments": new_attachments,
        })

    if uploaded_count > 0:
        flash(f'{uploaded_count} documento(s) adjuntado(s) exitosamente.', 'success')
    else:
        flash('No se seleccionó ningún archivo válido.', 'warning')
    return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))


@web_invoices_bp.route('/expenses/<expense_id>/attach/<int:att_index>', methods=['POST'])
def detach_expense_document(expense_id, att_index):
    """Elimina un adjunto específico de un gasto por índice."""
    if 'user' not in session:
        return jsonify({"success": False, "error": "No autorizado"}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)

    expense = DatabaseService.get_expense(owner_uid, expense_id, company_id=company_id, sandbox=sandbox)
    if not expense:
        return jsonify({"success": False, "error": "Gasto no encontrado."}), 404

    existing_attachments = expense.get('attachments', [])
    existing_urls = expense.get('firebaseAttachmentURLs', [])

    if not existing_attachments and existing_urls:
        existing_attachments = [{'url': u, 'type': 'otro', 'name': u.split('/')[-1].split('?')[0]} for u in existing_urls]

    if att_index < 0 or att_index >= len(existing_attachments):
        return jsonify({"success": False, "error": "Índice de adjunto inválido."}), 400

    removed = existing_attachments.pop(att_index)
    new_urls = [a['url'] for a in existing_attachments]

    from app.services.db_service import db_firestore, firebase_initialized
    if firebase_initialized:
        coll_name = "sandbox_expenses" if sandbox else "expenses"
        db_firestore.collection("users").document(owner_uid).collection(coll_name).document(expense_id).update({
            "attachments": existing_attachments,
            "firebaseAttachmentURLs": new_urls
        })

    return jsonify({
        "success": True,
        "removed": removed.get('name', 'Documento'),
        "attachments": existing_attachments,
    })


@web_invoices_bp.route('/expenses/<expense_id>/comments/new', methods=['POST'])
def add_expense_comment(expense_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    content = request.form.get('content', '').strip()
    if not content:
        flash('El comentario no puede estar vacío.', 'error')
        return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))
        
    attachment_url = ""
    attachment_name = ""
    file = request.files.get('attachment')
    if file and file.filename:
        try:
            file_data = file.read()
            mime_type = file.mimetype or "application/octet-stream"
            filename = f"comment_expense_{expense_id}_{str(uuid.uuid4())[:8]}_{file.filename}"
            destination_path = f"users/{owner_uid}/comments/{filename}"
            attachment_url = DatabaseService.upload_file_to_storage(file_data, destination_path, mime_type)
            attachment_name = file.filename
        except Exception as e:
            flash(f"Advertencia: No se pudo cargar el archivo adjunto: {html.escape(str(e))}", 'warning')
            
    comment_id = str(uuid.uuid4())
    comment_dict = {
        "content": content,
        "createdBy": session['user']['email'],
        "createdByName": session['user'].get('name', session['user']['email']),
        "createdByUid": session['user']['uid'],
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "attachmentUrl": attachment_url,
        "attachmentName": attachment_name,
        "edited": False
    }
    
    DatabaseService.save_resource_comment(owner_uid, "expenses", expense_id, comment_id, comment_dict, company_id=company_id, sandbox=sandbox)
    
    try:
        expense = DatabaseService.get_expense(owner_uid, expense_id, company_id=company_id, sandbox=sandbox) or {}
        concept = expense.get('concept', 'Gasto')
        process_resource_comment_mentions(owner_uid, content, "expenses", expense_id, concept, sandbox)
    except Exception as ex:
        print(f"⚠️ Error al procesar menciones en add_expense_comment: {ex}")
        
    flash('Comentario agregado exitosamente.', 'success')
    return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))


@web_invoices_bp.route('/expenses/<expense_id>/comments/<comment_id>/edit', methods=['POST'])
def edit_expense_comment(expense_id, comment_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    comments = DatabaseService.get_resource_comments(owner_uid, "expenses", expense_id, company_id=company_id, sandbox=sandbox)
    comment = next((c for c in comments if c['id'] == comment_id), None)
    if not comment:
        flash('Comentario no encontrado.', 'error')
        return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))
        
    is_owner = session['user'].get('role') == 'owner'
    is_author = session['user']['uid'] == comment.get('createdByUid')
    if not (is_owner or is_author):
        flash('No tienes permiso para editar este comentario.', 'error')
        return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))
        
    content = request.form.get('content', '').strip()
    if not content:
        flash('El comentario no puede estar vacío.', 'error')
        return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))
        
    comment['content'] = content
    comment['edited'] = True
    comment['editedAt'] = datetime.now(timezone.utc).isoformat()
    
    file = request.files.get('attachment')
    if file and file.filename:
        try:
            file_data = file.read()
            mime_type = file.mimetype or "application/octet-stream"
            filename = f"comment_expense_{expense_id}_{str(uuid.uuid4())[:8]}_{file.filename}"
            destination_path = f"users/{owner_uid}/comments/{filename}"
            attachment_url = DatabaseService.upload_file_to_storage(file_data, destination_path, mime_type)
            comment['attachmentUrl'] = attachment_url
            comment['attachmentName'] = file.filename
        except Exception as e:
            flash(f"Advertencia: No se pudo cargar el archivo adjunto: {html.escape(str(e))}", 'warning')
            
    DatabaseService.save_resource_comment(owner_uid, "expenses", expense_id, comment_id, comment, company_id=company_id, sandbox=sandbox)
    
    try:
        expense = DatabaseService.get_expense(owner_uid, expense_id, company_id=company_id, sandbox=sandbox) or {}
        concept = expense.get('concept', 'Gasto')
        process_resource_comment_mentions(owner_uid, content, "expenses", expense_id, concept, sandbox)
    except Exception as ex:
        print(f"⚠️ Error al procesar menciones en edit_expense_comment: {ex}")
        
    flash('Comentario modificado.', 'success')
    return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))


@web_invoices_bp.route('/expenses/<expense_id>/comments/<comment_id>/delete', methods=['POST'])
def delete_expense_comment(expense_id, comment_id):
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    
    comments = DatabaseService.get_resource_comments(owner_uid, "expenses", expense_id, company_id=company_id, sandbox=sandbox)
    comment = next((c for c in comments if c['id'] == comment_id), None)
    if not comment:
        flash('Comentario no encontrado.', 'error')
        return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))
        
    is_owner = session['user'].get('role') == 'owner'
    is_author = session['user']['uid'] == comment.get('createdByUid')
    if not (is_owner or is_author):
        flash('No tienes permiso para eliminar este comentario.', 'error')
        return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))
        
    DatabaseService.delete_resource_comment(owner_uid, "expenses", expense_id, comment_id, company_id=company_id, sandbox=sandbox)
    flash('Comentario eliminado.', 'success')
    return redirect(url_for('web_invoices.expense_detail', expense_id=expense_id))


@web_invoices_bp.route('/api/v1/comments/<resource_type>/<resource_id>/<comment_id>/react', methods=['POST'])
def api_toggle_comment_reaction(resource_type, resource_id, comment_id):
    if 'user' not in session: return jsonify({"success": False, "error": "No autorizado"}), 401
    
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    user_uid = session['user']['uid']
    sandbox = session.get('is_sandbox_mode', True)
    
    data = request.json or {}
    emoji = data.get('emoji', '👍')
    
    res = DatabaseService.toggle_comment_reaction(owner_uid, resource_type, resource_id, comment_id, user_uid, emoji, company_id=company_id, sandbox=sandbox)
    if res and res.get("success"):
        return jsonify(res)
    
    return jsonify({"success": False, "error": "Error al actualizar reacción"}), 500

def _parse_bank_accounts(raw_accounts, default_holder='', default_rnc=''):
    if not isinstance(raw_accounts, list):
        return []
    cleaned = []
    for acc in raw_accounts:
        if not isinstance(acc, dict):
            continue
        bank = str(acc.get('bank') or acc.get('name') or '').strip()
        account_number = str(acc.get('accountNumber') or '').strip()
        if not bank and not account_number:
            continue
        cleaned.append({
            "bank": bank,
            "accountNumber": account_number,
            "accountType": str(acc.get('accountType') or acc.get('type') or 'Corriente').strip(),
            "holderName": str(acc.get('holderName') or default_holder or '').strip(),
            "holderRnc": str(acc.get('holderRnc') or default_rnc or '').strip(),
            "currency": str(acc.get('currency') or 'DOP').strip().upper(),
            "notes": str(acc.get('notes') or '').strip(),
        })
    return cleaned

@web_invoices_bp.route('/quotations/new/professional', methods=['GET', 'POST'])
def professional_quotation_route():
    if 'user' not in session: return redirect(url_for('web_auth.login'))
    if not check_permission('canManageQuotations'):
        return render_template('auth/restricted.html', feature_name="Cotización Personalizada", required_permission="canManageQuotations"), 403
    
    if request.method == 'GET':
        owner_uid = session['user']['ownerUID']
        company_id = session.get('selected_company_id')
        sandbox = session.get('is_sandbox_mode', True)
        catalog = [it for it in DatabaseService.get_items(owner_uid, company_id=company_id, sandbox=sandbox, branch_id=g.get('branch_id'), project_id=g.get('project_id')) if it.get('isActive', True)]
        company = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
        bank_accounts_raw = DatabaseService.get_bank_accounts(owner_uid, company_id=company_id, sandbox=sandbox) or []
        company_name = company.get('companyName') or company.get('tradeName') or ''
        company_rnc = company.get('companyRNC') or company.get('rnc') or ''
        bank_accounts_formatted = []
        for ba in bank_accounts_raw:
            b_type = str(ba.get('type') or 'banco').lower()
            if b_type in ('caja', 'efectivo'):
                continue
            name_lower = str(ba.get('name', '')).lower()
            bank_accounts_formatted.append({
                "id": ba.get('id', ''),
                "bank": ba.get('name', ''),
                "accountNumber": ba.get('accountNumber', ''),
                "accountType": 'Ahorros' if 'ahorro' in name_lower else 'Corriente',
                "holderName": company_name,
                "holderRnc": company_rnc,
                "currency": 'USD' if 'usd' in name_lower or '$us' in name_lower else 'DOP',
                "notes": ba.get('description', '')
            })
        
        initial_data_json = 'null'
        edit_id = request.args.get('edit')
        clone_id = request.args.get('clone')
        source_id = edit_id or clone_id
        if source_id:
            source = DatabaseService.get_invoice(owner_uid, source_id, company_id=company_id, sandbox=sandbox)
            if source and source.get('isProfessional'):
                pd = source.get('professionalData', {})
                items_parsed = []
                for i in source.get('items', []):
                    raw_itbis = i.get('itbisRate')
                    itbis_val = float(raw_itbis) if raw_itbis is not None and str(raw_itbis).strip() != '' else 0.18
                    raw_disc = i.get('discountRate', 0)
                    disc_val = float(raw_disc) if raw_disc is not None and str(raw_disc).strip() != '' else 0.0
                    items_parsed.append({
                        "code": i.get('code', ''),
                        "name": i.get('name', ''),
                        "quantity": i.get('quantity', 1),
                        "price": i.get('price', 0),
                        "itbisRate": itbis_val,
                        "discountRate": disc_val,
                        "catalogId": i.get('catalogId', '')
                    })
                initial_data = {
                    "id": source.get('id') if edit_id else None,
                    "isEdit": bool(edit_id),
                    "invoiceNumber": source.get('invoiceNumber') if edit_id else None,
                    "clientId": source.get('clientId', ''),
                    "clientName": source.get('clientName', ''),
                    "clientRNC": source.get('clientRNC', ''),
                    "clientContact": source.get('clientContact', ''),
                    "clientEmail": source.get('clientEmail', ''),
                    "clientPhone": source.get('clientPhone', ''),
                    "clientAddress": source.get('clientAddress', ''),
                    "subject": pd.get('subject', ''),
                    "items": items_parsed,
                    "scopeIncluded": pd.get('scopeIncluded', []),
                    "scopeExcluded": pd.get('scopeExcluded', []),
                    "deliverables": pd.get('deliverables', []),
                    "timeline": pd.get('timeline', []),
                    "paymentSchedule": pd.get('paymentSchedule', []),
                    "bankAccounts": _parse_bank_accounts(pd.get('bankAccounts', []), default_holder=company_name, default_rnc=company_rnc),
                    "validityDays": pd.get('validityDays', 15),
                    "termsAndConditions": pd.get('termsAndConditions', ''),
                    "intellectualProperty": pd.get('intellectualProperty', ''),
                    "confidentiality": pd.get('confidentiality', ''),
                    "supportTerms": pd.get('supportTerms', ''),
                    "warrantyTerms": pd.get('warrantyTerms', ''),
                    "observations": pd.get('observations', ''),
                    "deliveryTimeTotal": pd.get('deliveryTimeTotal', ''),
                    "currency": pd.get('currency', source.get('currency', 'RD$')),
                    "paymentType": pd.get('paymentType', source.get('paymentType', 'Transferencia Bancaria')),
                    "paymentMethod": pd.get('paymentMethod', source.get('paymentMethod', 'Transferencia')),
                    "notes": source.get('notes', ''),
                    "discountRate": source.get('discountRate', 0)
                }
                initial_data_json = json.dumps(initial_data)
        
        return render_template(
            'quotations/professional_new.html',
            catalog_json=json.dumps(catalog),
            initial_data_json=initial_data_json,
            bank_accounts_json=json.dumps(bank_accounts_formatted),
            company_json=json.dumps({
                "name": company_name,
                "rnc": company_rnc,
                "phone": company.get('companyPhone') or company.get('phone') or '',
                "email": company.get('companyEmail') or company.get('email') or ''
            })
        )
    
    # POST - save
    if 'user' not in session:
        return jsonify({"success": False, "message": "No autorizado"}), 401
    if not check_permission('canManageQuotations'):
        return jsonify({"success": False, "message": "Sin permisos"}), 403

    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    data = request.json or {}
    user_display = session['user'].get('displayName', session['user'].get('email', 'Usuario'))

    from app.services.contact_service import ContactService

    client_id = str(data.get('clientId') or '').strip()
    client_name = str(data.get('clientName') or '').strip()
    client_rnc = str(data.get('clientRNC') or '').strip()
    client_email = str(data.get('clientEmail') or '').strip()
    client_phone = str(data.get('clientPhone') or '').strip()
    client_address = str(data.get('clientAddress') or '').strip()

    # A professional quotation must have a CRM client so portal approval can work.
    if client_id:
        existing_contact = ContactService.get_contact(
            owner_uid, client_id, sandbox=sandbox, company_id=company_id
        )
        existing_client = DatabaseService.get_client(
            owner_uid, client_id, company_id=company_id, sandbox=sandbox
        )
        if not existing_contact and not existing_client:
            client_id = ''

    if not client_id and client_name:
        existing_contact = None
        if client_rnc:
            existing_contact = ContactService.get_contact_by_rnc(
                owner_uid, client_rnc, sandbox=sandbox, company_id=company_id
            )

        if existing_contact:
            client_id = existing_contact['id']
        else:
            import random

            client_id = str(uuid.uuid4())
            contact_dict = {
                "types": ["cliente"],
                "rnc": client_rnc,
                "razonSocial": client_name,
                "email": client_email,
                "telefono": client_phone,
                "direccion": client_address,
                "accessPin": "".join(str(random.randint(0, 9)) for _ in range(6)),
                "pipelineStage": "Cliente Activo",
                "crmNotes": "Cliente creado automáticamente desde cotización profesional",
            }
            ContactService.save_contact(
                owner_uid,
                client_id,
                contact_dict,
                sandbox=sandbox,
                company_id=company_id,
            )

    items = []
    for item in data.get('items', []):
        price = float(item.get('price', 0))
        qty = float(item.get('quantity', 1))
        raw_itbis = item.get('itbisRate')
        itbis_rate = float(raw_itbis) if raw_itbis is not None and str(raw_itbis).strip() != '' else 0.0
        raw_discount = item.get('discountRate')
        discount_rate = (float(raw_discount) / 100.0) if raw_discount is not None and str(raw_discount).strip() != '' else 0.0
        subtotal = price * qty
        discount_amt = subtotal * discount_rate
        itbis_amt = (subtotal - discount_amt) * itbis_rate
        total = subtotal - discount_amt + itbis_amt
        items.append({
            "code": item.get('code', ''),
            "name": item.get('name', ''),
            "quantity": qty,
            "price": price,
            "itbisRate": itbis_rate,
            "discountRate": discount_rate,
            "catalogId": item.get('catalogId', ''),
            "subtotal": round(subtotal, 2),
            "discountAmount": round(discount_amt, 2),
            "itbis_amount": round(itbis_amt, 2),
            "total": round(total, 2)
        })

    subtotal = sum(item['subtotal'] for item in items)
    total_itbis = sum(item['itbis_amount'] for item in items)
    total_discount = sum(item['discountAmount'] for item in items)
    total = subtotal + total_itbis - total_discount

    import random
    inv_number = f"COT-{random.randint(1, 999999):06d}"
    now = datetime.now(timezone.utc).isoformat()

    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    company_name = company.get('companyName') or company.get('tradeName') or ''
    company_rnc = company.get('companyRNC') or company.get('rnc') or ''

    professional_data = {
        "subject": data.get('subject', ''),
        "scopeIncluded": data.get('scopeIncluded', []),
        "scopeExcluded": data.get('scopeExcluded', []),
        "deliverables": data.get('deliverables', []),
        "timeline": data.get('timeline', []),
        "paymentSchedule": data.get('paymentSchedule', []),
        "bankAccounts": _parse_bank_accounts(data.get('bankAccounts', []), default_holder=company_name, default_rnc=company_rnc),
        "validityDays": int(data.get('validityDays', 15)),
        "termsAndConditions": data.get('termsAndConditions', ''),
        "intellectualProperty": data.get('intellectualProperty', ''),
        "confidentiality": data.get('confidentiality', ''),
        "supportTerms": data.get('supportTerms', ''),
        "warrantyTerms": data.get('warrantyTerms', ''),
        "observations": data.get('observations', ''),
        "deliveryTimeTotal": data.get('deliveryTimeTotal', ''),
        "currency": data.get('currency', 'RD$'),
        "paymentType": data.get('paymentType', 'Transferencia Bancaria'),
        "paymentMethod": data.get('paymentMethod', 'Transferencia'),
    }

    invoice_dict = {
        "owner_uid": owner_uid,
        "invoiceNumber": inv_number,
        "date": now,
        "dueDate": now,
        "ecfType": "Cotización",
        "isQuotation": True,
        "isProfessional": True,
        "professionalData": professional_data,
        "clientId": client_id,
        "clientName": client_name or 'Cliente',
        "clientRNC": client_rnc,
        "clientContact": data.get('clientContact', ''),
        "clientEmail": client_email,
        "clientPhone": client_phone,
        "clientAddress": client_address,
        "items": items,
        "subtotal": round(subtotal, 2),
        "totalITBIS": round(total_itbis, 2),
        "discountAmount": round(total_discount, 2),
        "total": round(total, 2),
        "netPayable": round(total, 2),
        "currency": data.get('currency', 'RD$'),
        "paymentType": data.get('paymentType', 'Transferencia Bancaria'),
        "paymentMethod": data.get('paymentMethod', 'Transferencia'),
        "notes": data.get('notes', ''),
        "status": "Borrador",
        "createdBy": user_display,
        "createdAt": now,
        "updatedAt": now,
        "isConvertedToInvoice": False,
    }

    existing_id = str(data.get('id') or '').strip()
    invoice_id_to_use = None
    if existing_id:
        existing_doc = DatabaseService.get_invoice(owner_uid, existing_id, company_id=company_id, sandbox=sandbox)
        if existing_doc and existing_doc.get('status') in ('Borrador', 'Rechazada'):
            invoice_id_to_use = existing_id
            inv_number = existing_doc.get('invoiceNumber', inv_number)
            invoice_dict['invoiceNumber'] = inv_number
            invoice_dict['createdAt'] = existing_doc.get('createdAt', now)

    try:
        new_invoice_id = invoice_id_to_use or str(uuid.uuid4())
        invoice_dict['id'] = new_invoice_id
        result = DatabaseService.save_invoice(owner_uid, new_invoice_id, invoice_dict, company_id=company_id, sandbox=sandbox)
        if result and result.get('id'):
            from app.services.audit_service import AuditService
            AuditService.log_from_request(
                owner_uid=owner_uid,
                action="UPDATE" if invoice_id_to_use else "CREATE",
                module="Cotizaciones",
                entity_id=new_invoice_id,
                entity_label=f"Cotización profesional {inv_number} {'actualizada' if invoice_id_to_use else 'creada'}",
                user_session=session.get('user', {}),
                sandbox=sandbox
            )
            return jsonify({"success": True, "id": new_invoice_id, "redirect": url_for('web_invoices.invoice_detail', invoice_id=new_invoice_id)})
        return jsonify({"success": False, "message": "Error al guardar la cotización"}), 500
    except Exception as e:
        return jsonify({"success": False, "message": f"Error: {str(e)}"}), 500

@web_invoices_bp.route('/api/quotations/ai-generate', methods=['POST'])
def ai_generate_quotation():
    if 'user' not in session:
        return jsonify({"success": False, "message": "No autorizado"}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    data = request.json or {}
    context = data.get('context', '')

    if not context.strip():
        return jsonify({"success": False, "message": "Debe proporcionar contexto del proyecto"}), 400

    from app.services.ai_quotation_service import AIQuotationService
    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    result = AIQuotationService.generate_full_quotation(owner_uid, context, company)

    if result.get("success"):
        return jsonify({"success": True, "data": result["data"]})
    return jsonify({"success": False, "message": result.get("message", "Error al generar con IA")}), 500

@web_invoices_bp.route('/api/quotations/ai-suggest-section', methods=['POST'])
def ai_suggest_section():
    if 'user' not in session:
        return jsonify({"success": False, "message": "No autorizado"}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    data = request.json or {}
    section = data.get('section', '')
    context_data = data.get('contextData', {})

    if not section:
        return jsonify({"success": False, "message": "Sección requerida"}), 400

    from app.services.ai_quotation_service import AIQuotationService
    result = AIQuotationService.suggest_section(owner_uid, section, context_data)

    if result.get("success"):
        try:
            import json as json_module
            content = result["content"]
            if content.startswith("```json"):
                content = content[7:]
            if content.startswith("```"):
                content = content[3:]
            if content.endswith("```"):
                content = content[:-3]
            parsed = json_module.loads(content.strip())
            return jsonify({"success": True, "data": parsed})
        except Exception:
            return jsonify({"success": True, "data": {"raw": result["content"]}})
    return jsonify({"success": False, "message": result.get("message", "Error")}), 500

@web_invoices_bp.route('/api/quotations/preview', methods=['POST'])
def quotation_preview():
    """
    Renderiza el mismo template PDF con los datos del formulario para vista previa en vivo.
    Usa el mismo template de PDF que se usará para el documento final.
    """
    if 'user' not in session:
        return jsonify({"error": "No autorizado"}), 401
    owner_uid = session['user']['ownerUID']
    company_id = session.get('selected_company_id')
    sandbox = session.get('is_sandbox_mode', True)
    data = request.json or {}

    company = DatabaseService.get_company_profile(owner_uid, company_id=company_id) or {}
    if not company:
        company = {"companyName": "Mi Empresa", "companyRNC": "", "companyAddress": "", "companyPhone": "", "companyEmail": "", "tradeName": ""}

    items = []
    for item in data.get('items', []):
        price = float(item.get('price', 0))
        qty = float(item.get('quantity', 1))
        raw_itbis = item.get('itbisRate')
        itbis_rate = float(raw_itbis) if raw_itbis is not None and str(raw_itbis).strip() != '' else 0.0
        raw_discount = item.get('discountRate')
        discount_rate = (float(raw_discount) / 100.0) if raw_discount is not None and str(raw_discount).strip() != '' else 0.0
        subtotal = price * qty
        discount_amt = subtotal * discount_rate
        itbis_amt = (subtotal - discount_amt) * itbis_rate
        total = subtotal - discount_amt + itbis_amt
        items.append({
            "code": item.get('code', ''),
            "name": item.get('name', ''),
            "quantity": qty,
            "price": price,
            "itbisRate": itbis_rate,
            "discountRate": discount_rate,
            "catalogId": item.get('catalogId', ''),
            "subtotal": round(subtotal, 2),
            "discountAmount": round(discount_amt, 2),
            "itbis_amount": round(itbis_amt, 2),
            "total": round(total, 2)
        })

    subtotal = sum(item['subtotal'] for item in items)
    total_itbis = sum(item['itbis_amount'] for item in items)
    total_discount = sum(item['discountAmount'] for item in items)
    total = subtotal + total_itbis - total_discount

    import random
    inv_number = f"COT-{random.randint(1, 999999):06d}"

    from datetime import datetime as dt_module
    now = dt_module.now()

    company_name = company.get('companyName') or company.get('tradeName') or ''
    company_rnc = company.get('companyRNC') or company.get('rnc') or ''

    professional_data = {
        "subject": data.get('subject', ''),
        "scopeIncluded": data.get('scopeIncluded', []),
        "scopeExcluded": data.get('scopeExcluded', []),
        "deliverables": data.get('deliverables', []),
        "timeline": data.get('timeline', []),
        "paymentSchedule": data.get('paymentSchedule', []),
        "bankAccounts": _parse_bank_accounts(data.get('bankAccounts', []), default_holder=company_name, default_rnc=company_rnc),
        "validityDays": int(data.get('validityDays', 15)),
        "termsAndConditions": data.get('termsAndConditions', ''),
        "intellectualProperty": data.get('intellectualProperty', ''),
        "confidentiality": data.get('confidentiality', ''),
        "supportTerms": data.get('supportTerms', ''),
        "warrantyTerms": data.get('warrantyTerms', ''),
        "observations": data.get('observations', ''),
        "deliveryTimeTotal": data.get('deliveryTimeTotal', ''),
        "currency": data.get('currency', 'RD$'),
        "paymentType": data.get('paymentType', 'Transferencia Bancaria'),
        "paymentMethod": data.get('paymentMethod', 'Transferencia'),
    }

    invoice = {
        "invoiceNumber": inv_number,
        "date": now.isoformat(),
        "dueDate": now.isoformat(),
        "isQuotation": True,
        "isProfessional": True,
        "professionalData": professional_data,
        "clientName": data.get('clientName', 'Cliente'),
        "clientRNC": data.get('clientRNC', ''),
        "clientContact": data.get('clientContact', ''),
        "clientEmail": data.get('clientEmail', ''),
        "clientPhone": data.get('clientPhone', ''),
        "clientAddress": data.get('clientAddress', ''),
        "items": items,
        "subtotal": round(subtotal, 2),
        "totalITBIS": round(total_itbis, 2),
        "discountAmount": round(total_discount, 2),
        "total": round(total, 2),
        "netPayable": round(total, 2),
        "currency": data.get('currency', 'RD$'),
        "paymentType": data.get('paymentType', 'Transferencia Bancaria'),
        "paymentMethod": data.get('paymentMethod', 'Transferencia'),
        "notes": data.get('notes', ''),
        "status": "Borrador",
        "encf": None,
        "xmlSignature": None,
        "comentario": data.get('comentario', ''),
        "footer": data.get('footer', ''),
    }

    try:
        rendered = render_template('invoices/pdf.html', invoice=invoice, company=company, qr_base64=None, sandbox=sandbox, auto_print=False, fecha_firma_str=None)
        return rendered, 200, {'Content-Type': 'text/html; charset=utf-8'}
    except Exception as e:
        return f"<div style='padding:20px;color:red;'>Error en preview: {str(e)}</div>", 200


if __name__ == '__main__':
    app.run(debug=True, port=5001)


@web_invoices_bp.route('/api/currency/rate/<currency>', methods=['GET'])
def get_currency_rate_api(currency):
    try:
        from app.utils.currency import CurrencyService
        rate = CurrencyService.get_rate(currency)
        return jsonify({"success": True, "currency": currency, "rate": rate})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})
