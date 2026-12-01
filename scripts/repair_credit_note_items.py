"""Repairs E34 item lines corrupted by the legacy inventory-return flow.

Dry-run by default. Use --apply to persist changes.
"""

import argparse
import json
import os

import firebase_admin
from firebase_admin import credentials, firestore


def item_key(item):
    return str(
        item.get("catalogId")
        or item.get("itemId")
        or item.get("id")
        or item.get("code")
        or ""
    ).strip()


def is_e34(data):
    value = str(data.get("ecfType") or "").upper()
    return "E34" in value or value in ("34", "NOTA DE CRÉDITO", "NOTA DE CREDITO")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--company", required=True)
    parser.add_argument("--sandbox", action="store_true", default=False)
    parser.add_argument("--apply", action="store_true", help="Persist repairs")
    args = parser.parse_args()

    credential_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "firebase-adminsdk.json")
    if not firebase_admin._apps:
        firebase_admin.initialize_app(credentials.Certificate(credential_path))
    db = firestore.client()
    collection = "sandbox_invoices" if args.sandbox else "invoices"
    invoices_ref = db.collection("companies").document(args.company).collection(collection)
    docs = list(invoices_ref.stream())
    by_encf = {}
    for doc in docs:
        data = doc.to_dict() or {}
        if data.get("encf"):
            by_encf[str(data["encf"]).strip()] = (doc, data)

    report = []
    for doc in docs:
        note = doc.to_dict() or {}
        if not is_e34(note):
            continue
        reference = (note.get("informationReference") or {}).get("ncfModified") or note.get("ncfModified")
        original_entry = by_encf.get(str(reference or "").strip())
        if not original_entry:
            continue
        original_doc, original = original_entry
        note_items = note.get("items", []) or []
        registered = note.get("inventoryReturns", []) or []
        returned_by_id = {str(item.get("itemId") or "").strip(): item for item in registered if item.get("itemId")}
        for item in note_items:
            if item.get("reingresoStock"):
                returned_by_id.setdefault(item_key(item), {
                    "itemId": item_key(item),
                    "name": item.get("name", ""),
                    "code": item.get("code", ""),
                    "quantityReturned": item.get("quantityReturned", item.get("quantity", 0)),
                    "warehouseId": item.get("warehouseId", ""),
                    "returnReason": item.get("returnReason", ""),
                    "returnCondition": item.get("returnCondition", "disponible"),
                    "returnNotes": item.get("returnNotes", ""),
                })
        if not returned_by_id:
            continue
        returned_ids = set(returned_by_id)
        repaired_items = [item for item in original.get("items", []) if item_key(item) not in returned_ids]
        if not repaired_items:
            continue
        changed = item_key(note_items[0]) != item_key(repaired_items[0]) or len(note_items) != len(repaired_items)
        if not changed:
            continue
        repair = {
            "path": doc.reference.path,
            "encf": note.get("encf", ""),
            "reference": reference,
            "removed_items": [item.get("name", "") for item in note_items],
            "restored_items": [item.get("name", "") for item in repaired_items],
            "returns": list(returned_by_id.values()),
        }
        report.append(repair)
        if args.apply:
            doc.reference.update({"items": repaired_items, "inventoryReturns": list(returned_by_id.values())})

    print(json.dumps({"apply": args.apply, "repairs": report}, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
