import json
import random
import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import fitz

from core.gemini_client import BILLS_DIR, CONTRACTS_DIR, DATA_DIR, DB_PATH
from core.models import to_money
from core.po_ledger import POLedger

SYNTHETIC_DIR = DATA_DIR / "synthetic_benchmark"


def write_pdf(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 54
    for line in lines:
        if line == "---PAGE_BREAK---":
            page = doc.new_page(width=595, height=842)
            y = 54
            continue
        is_heading = line.startswith("# ")
        text = line[2:] if is_heading else line
        page.insert_text(
            (48, y),
            text,
            fontsize=14 if is_heading else 10.5,
            fontname="helv",
        )
        y += 22 if is_heading else 16
    doc.save(path)
    doc.close()


def write_scanned_invoice_png(path: Path, lines: list[str], dpi: int = 130) -> None:
    """Item #124: Render an invoice as a rasterized scanned PNG image (no selectable text layer)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 54
    for line in lines:
        is_heading = line.startswith("# ")
        text = line[2:] if is_heading else line
        page.insert_text((48, y), text, fontsize=14 if is_heading else 10.5, fontname="helv")
        y += 22 if is_heading else 16
    pix = page.get_pixmap(dpi=dpi)
    pix.save(str(path))
    doc.close()


def seed_database(db_path: Path = DB_PATH, reset: bool = False) -> POLedger:
    """Items #121 & #122: Non-destructive idempotent DB fixture seeding unless reset=True is explicitly requested."""
    if reset and db_path.exists():
        db_path.unlink()
    ledger = POLedger(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executemany(
            "INSERT OR IGNORE INTO purchase_orders (po_number, vendor_name, currency, approved_date, status) VALUES (?, ?, ?, ?, ?)",
            [
                ("PO-2026-101", "Apex Enterprise Supplies Pvt Ltd", "INR", "2026-11-15", "APPROVED"),
                ("PO-2026-102", "VeloTech Cloud & Infra Ltd", "INR", "2026-11-28", "APPROVED"),
            ],
        )
        conn.executemany(
            "INSERT OR IGNORE INTO po_line_items (po_number, sku, description, approved_qty, approved_unit_price, approved_tax_rate) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("PO-2026-101", "SKU-NET-01", "Managed Gigabit Switch 24-Port", 5, "1200.00", 18.0),
                ("PO-2026-101", "SKU-CAB-04", "Cat6 Shielded Patch Cable Box (100m)", 10, "450.00", 18.0),
                ("PO-2026-102", "SKU-SRV-10", "NVMe Enterprise SSD 2TB", 10, "8500.00", 18.0),
                ("PO-2026-102", "SKU-UPS-02", "Online Rackmount UPS 3kVA", 2, "22000.00", 18.0),
            ],
        )

    if not ledger.is_duplicate_invoice("INV-APEX-8801", vendor_name="Apex Enterprise Supplies Pvt Ltd"):
        ledger.record_approved_invoice(
            invoice_number="INV-APEX-8801",
            po_number="PO-2026-101",
            vendor_name="Apex Enterprise Supplies Pvt Ltd",
            paid_amount="12390.00",
            paid_date="2026-11-20",
            settled_by="SEED_SCRIPT",
        )
    return ledger


def seed_contracts(contracts_dir: Path = CONTRACTS_DIR) -> None:
    """Item #122: Generate vendor master agreements separately from database fixtures."""
    write_pdf(
        contracts_dir / "Apex_Master_Supply_Agreement_2026.pdf",
        [
            "# MASTER SUPPLY AGREEMENT - APEX ENTERPRISE SUPPLIES PVT LTD",
            "Contract ID: MSA-APEX-2026 | Effective: 2026-01-01 to 2026-12-31",
            "Vendor GSTIN: 33AABCA4821M1ZU",
            "",
            "# Section 1: Locked Schedule of Rates (INR, Exclusive of 18% GST)",
            "1.1 SKU-NET-01 (Managed Gigabit Switch 24-Port): Fixed unit rate INR 1,200.00.",
            "1.2 SKU-CAB-04 (Cat6 Shielded Patch Cable Box 100m): Fixed unit rate INR 450.00.",
            "1.3 Price Lock Guarantee: Vendor shall not increase unit rates during CY 2026",
            "    without a signed bilateral Purchase Order amendment.",
            "---PAGE_BREAK---",
            "# Section 2: Invoicing, Duplicate Prevention & Dispute Terms",
            "2.1 Every invoice must reference a valid Purchase Order (PO) number.",
            "2.2 Duplicate invoice numbers submitted after settlement are void and non-payable.",
            "2.3 Standard delivery within Tamil Nadu and Puducherry is Free on Board (FOB) destination.",
        ],
    )

    write_pdf(
        contracts_dir / "VeloTech_SLA_and_RateCard_2026.pdf",
        [
            "# VENDOR RATE CARD & SLA - VELOTECH CLOUD & INFRA LTD",
            "Contract ID: MSA-VELO-2026 | Vendor GSTIN: 29AAACV9104K1Z2",
            "",
            "# Section 3: Approved Hardware Pricing (INR, Exclusive of 18% GST)",
            "3.1 SKU-SRV-10 (NVMe Enterprise SSD 2TB): INR 8,500.00 per unit.",
            "3.2 SKU-UPS-02 (Online Rackmount UPS 3kVA): INR 22,000.00 per unit.",
            "---PAGE_BREAK---",
            "# Section 4: Surcharges, Fuel Fees & Quantity Tolerances",
            "4.1 Billed quantities must never exceed the approved Purchase Order quantity.",
            "4.2 Prohibited Surcharges: Express fuel surcharges, rush handling fees, and",
            "    packaging surcharges are strictly disallowed unless pre-approved in writing on the PO.",
            "4.3 Any unapproved surcharge line item shall be rejected in full during AP audit.",
        ],
    )


def seed_sample_bills(bills_dir: Path = BILLS_DIR) -> None:
    """Item #122: Generate the 5 baseline demo bills separately from DB seeding."""
    write_pdf(
        bills_dir / "INV-APEX-8842_clean.pdf",
        [
            "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
            "GSTIN: 33AABCA4821M1ZU | Invoice No: INV-APEX-8842 | Date: 2026-12-02",
            "PO Reference: PO-2026-101 | Currency: INR",
            "",
            "Line Items:",
            "1) SKU-NET-01 | Managed Gigabit Switch 24-Port | Qty: 5 | Unit: 1200.00 | GST 18% | Total: 7080.00",
            "2) SKU-CAB-04 | Cat6 Shielded Patch Cable Box (100m) | Qty: 10 | UOM: PCS | Unit: 450.00 | GST 18% | Total: 5310.00",
            "",
            "Subtotal: 10500.00 | Total GST (18%): 1890.00 | Grand Total: 12390.00",
        ],
    )
    write_pdf(
        bills_dir / "INV-APEX-8801_duplicate.pdf",
        [
            "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
            "GSTIN: 33AABCA4821M1ZU | Invoice No: INV-APEX-8801 | Date: 2026-11-20",
            "PO Reference: PO-2026-101 | Currency: INR",
            "",
            "Line Items:",
            "1) SKU-NET-01 | Managed Gigabit Switch 24-Port | Qty: 5 | Unit: 1200.00 | GST 18% | Total: 7080.00",
            "2) SKU-CAB-04 | Cat6 Shielded Patch Cable Box (100m) | Qty: 10 | Unit: 450.00 | GST 18% | Total: 5310.00",
            "",
            "Subtotal: 10500.00 | Total GST (18%): 1890.00 | Grand Total: 12390.00",
        ],
    )
    write_pdf(
        bills_dir / "INV-APEX-8850_price_hike.pdf",
        [
            "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
            "GSTIN: 33AABCA4821M1ZU | Invoice No: INV-APEX-8850 | Date: 2026-12-08",
            "PO Reference: PO-2026-101 | Currency: INR",
            "",
            "Line Items:",
            "1) SKU-NET-01 | Managed Gigabit Switch 24-Port | Qty: 5 | Unit: 1450.00 | GST 18% | Total: 8555.00",
            "2) SKU-CAB-04 | Cat6 Shielded Patch Cable Box (100m) | Qty: 10 | Unit: 450.00 | GST 18% | Total: 5310.00",
            "",
            "Subtotal: 11750.00 | Total GST (18%): 2115.00 | Grand Total: 13865.00",
        ],
    )
    write_pdf(
        bills_dir / "INV-VELO-3019_surcharge.pdf",
        [
            "# TAX INVOICE - VELOTECH CLOUD & INFRA LTD",
            "GSTIN: 29AAACV9104K1Z2 | Invoice No: INV-VELO-3019 | Date: 2026-12-10",
            "PO Reference: PO-2026-102 | Currency: INR",
            "",
            "Line Items:",
            "1) SKU-SRV-10 | NVMe Enterprise SSD 2TB | Qty: 10 | Unit: 8500.00 | GST 18% | Total: 100300.00",
            "2) FEE-RUSH-99 | Express Fuel & Rush Handling Surcharge | Qty: 1 | Unit: 2500.00 | GST 18% | Total: 2950.00",
            "",
            "Subtotal: 87500.00 | Total GST (18%): 15750.00 | Grand Total: 103250.00",
        ],
    )
    write_pdf(
        bills_dir / "INV-VELO-3025_qty_mismatch.pdf",
        [
            "# TAX INVOICE - VELOTECH CLOUD & INFRA LTD",
            "GSTIN: 29AAACV9104K1Z2 | Invoice No: INV-VELO-3025 | Date: 2026-12-12",
            "PO Reference: PO-2026-102 | Currency: INR",
            "",
            "Line Items:",
            "1) SKU-SRV-10 | NVMe Enterprise SSD 2TB | Qty: 15 | Unit: 8500.00 | GST 18% | Total: 150450.00",
            "2) SKU-UPS-02 | Online Rackmount UPS 3kVA | Qty: 2 | Unit: 22000.00 | GST 18% | Total: 51920.00",
            "",
            "Subtotal: 171500.00 | Total GST (18%): 30870.00 | Grand Total: 202370.00",
        ],
    )


def generate_synthetic_benchmark_suite(
    output_dir: Path = SYNTHETIC_DIR,
    count: int = 105,
    seed: int = 20260101,
) -> list[dict[str, Any]]:
    """Items #123-#130: Deterministically generate >=100 labelled synthetic invoice scenarios across all edge cases."""
    output_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    categories = [
        "clean_match",
        "price_overcharge",
        "quantity_mismatch",
        "duplicate_invoice",
        "cross_vendor_collision",
        "incorrect_gst_rate",
        "incorrect_gst_math",
        "simultaneous_discrepancies",
        "missing_po_evidence",
        "contradictory_or_unknown_contract",
        "scanned_image_invoice",
        "malformed_corrupt_pdf",
    ]

    scenarios: list[dict[str, Any]] = []
    base_date = date(2026, 12, 1)

    for idx in range(1, count + 1):
        cat = categories[(idx - 1) % len(categories)]
        inv_date = (base_date + timedelta(days=rng.randint(1, 25))).isoformat()
        scen_id = f"SYNTH-{idx:03d}-{cat.upper()}"

        if cat == "clean_match":
            qty = rng.randint(1, 5)
            sub = to_money(Decimal("1200.00") * qty)
            tax = to_money(sub * Decimal("0.18"))
            tot = to_money(sub + tax)
            fname = f"{scen_id}.pdf"
            write_pdf(
                output_dir / fname,
                [
                    "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
                    f"GSTIN: 33AABCA4821M1ZU | Invoice No: INV-SYN-{idx:04d} | Date: {inv_date}",
                    "PO Reference: PO-2026-101 | Currency: INR",
                    f"1) SKU-NET-01 | Managed Gigabit Switch 24-Port | Qty: {qty} | Unit: 1200.00 | GST 18% | Total: {tot}",
                    f"Subtotal: {sub} | Total GST (18%): {tax} | Grand Total: {tot}",
                ],
            )
            scenarios.append(
                {
                    "id": scen_id,
                    "file": fname,
                    "category": cat,
                    "is_synthetic": True,
                    "seed": seed,
                    "expected_status": "APPROVED",
                    "expected_flags": [],
                    "expected_overcharge": 0.0,
                    "expected_exposure": 0.0,
                }
            )

        elif cat == "price_overcharge":
            qty = rng.randint(2, 5)
            hike = Decimal(str(rng.choice([150, 250, 400])))
            billed_rate = Decimal("1200.00") + hike
            sub = to_money(billed_rate * qty)
            tax = to_money(sub * Decimal("0.18"))
            tot = to_money(sub + tax)
            overcharge = float(to_money(hike * qty * Decimal("1.18")))
            fname = f"{scen_id}.pdf"
            write_pdf(
                output_dir / fname,
                [
                    "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
                    f"GSTIN: 33AABCA4821M1ZU | Invoice No: INV-SYN-{idx:04d} | Date: {inv_date}",
                    "PO Reference: PO-2026-101 | Currency: INR",
                    f"1) SKU-NET-01 | Managed Gigabit Switch 24-Port | Qty: {qty} | Unit: {billed_rate} | GST 18% | Total: {tot}",
                    f"Subtotal: {sub} | Total GST (18%): {tax} | Grand Total: {tot}",
                ],
            )
            scenarios.append(
                {
                    "id": scen_id,
                    "file": fname,
                    "category": cat,
                    "is_synthetic": True,
                    "seed": seed,
                    "expected_status": "REJECTED",
                    "expected_flags": ["PRICE_OVERCHARGE"],
                    "expected_overcharge": overcharge,
                    "expected_exposure": 0.0,
                }
            )

        elif cat == "quantity_mismatch":
            extra_qty = rng.randint(2, 6)
            billed_qty = 10 + extra_qty
            sub = to_money(Decimal("450.00") * billed_qty)
            tax = to_money(sub * Decimal("0.18"))
            tot = to_money(sub + tax)
            overcharge = float(to_money(Decimal("450.00") * extra_qty * Decimal("1.18")))
            fname = f"{scen_id}.pdf"
            write_pdf(
                output_dir / fname,
                [
                    "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
                    f"GSTIN: 33AABCA4821M1ZU | Invoice No: INV-SYN-{idx:04d} | Date: {inv_date}",
                    "PO Reference: PO-2026-101 | Currency: INR",
                    f"1) SKU-CAB-04 | Cat6 Shielded Patch Cable Box (100m) | Qty: {billed_qty} | Unit: 450.00 | GST 18% | Total: {tot}",
                    f"Subtotal: {sub} | Total GST (18%): {tax} | Grand Total: {tot}",
                ],
            )
            scenarios.append(
                {
                    "id": scen_id,
                    "file": fname,
                    "category": cat,
                    "is_synthetic": True,
                    "seed": seed,
                    "expected_status": "FLAGGED_FOR_REVIEW",
                    "expected_flags": ["QUANTITY_MISMATCH"],
                    "expected_overcharge": overcharge,
                    "expected_exposure": 0.0,
                }
            )

        elif cat == "duplicate_invoice":
            fname = f"{scen_id}.pdf"
            write_pdf(
                output_dir / fname,
                [
                    "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
                    "GSTIN: 33AABCA4821M1ZU | Invoice No: INV-APEX-8801 | Date: 2026-11-20",
                    "PO Reference: PO-2026-101 | Currency: INR",
                    "1) SKU-NET-01 | Managed Gigabit Switch 24-Port | Qty: 5 | Unit: 1200.00 | GST 18% | Total: 7080.00",
                    "Subtotal: 6000.00 | Total GST (18%): 1080.00 | Grand Total: 7080.00",
                ],
            )
            scenarios.append(
                {
                    "id": scen_id,
                    "file": fname,
                    "category": cat,
                    "is_synthetic": True,
                    "seed": seed,
                    "expected_status": "REJECTED",
                    "expected_flags": ["DUPLICATE_INVOICE"],
                    "expected_overcharge": 7080.0,
                    "expected_exposure": 0.0,
                }
            )

        elif cat == "cross_vendor_collision":
            fname = f"{scen_id}.pdf"
            write_pdf(
                output_dir / fname,
                [
                    "# TAX INVOICE - VELOTECH CLOUD & INFRA LTD",
                    f"GSTIN: 29AAACV9104K1Z2 | Invoice No: INV-APEX-8801 | Date: {inv_date}",
                    "PO Reference: PO-2026-102 | Currency: INR",
                    "1) SKU-UPS-02 | Online Rackmount UPS 3kVA | Qty: 1 | Unit: 22000.00 | GST 18% | Total: 25960.00",
                    "Subtotal: 22000.00 | Total GST (18%): 3960.00 | Grand Total: 25960.00",
                ],
            )
            scenarios.append(
                {
                    "id": scen_id,
                    "file": fname,
                    "category": cat,
                    "is_synthetic": True,
                    "seed": seed,
                    "expected_status": "APPROVED",
                    "expected_flags": [],
                    "expected_overcharge": 0.0,
                    "expected_exposure": 0.0,
                }
            )

        elif cat == "incorrect_gst_rate":
            fname = f"{scen_id}.pdf"
            write_pdf(
                output_dir / fname,
                [
                    "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
                    f"GSTIN: 33AABCA4821M1ZU | Invoice No: INV-SYN-{idx:04d} | Date: {inv_date}",
                    "PO Reference: PO-2026-101 | Currency: INR",
                    "1) SKU-NET-01 | Managed Gigabit Switch 24-Port | Qty: 5 | Unit: 1200.00 | GST 28% | Total: 7680.00",
                    "Subtotal: 6000.00 | Total GST (28%): 1680.00 | Grand Total: 7680.00",
                ],
            )
            scenarios.append(
                {
                    "id": scen_id,
                    "file": fname,
                    "category": cat,
                    "is_synthetic": True,
                    "seed": seed,
                    "expected_status": "FLAGGED_FOR_REVIEW",
                    "expected_flags": ["TAX_RATE_MISMATCH"],
                    "expected_overcharge": 600.0,
                    "expected_exposure": 0.0,
                }
            )
        elif cat == "incorrect_gst_math":
            fname = f"{scen_id}.pdf"
            write_pdf(
                output_dir / fname,
                [
                    "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
                    f"GSTIN: 33AABCA4821M1ZU | Invoice No: INV-SYN-{idx:04d} | Date: {inv_date}",
                    "PO Reference: PO-2026-101 | Currency: INR",
                    "1) SKU-NET-01 | Managed Gigabit Switch 24-Port | Qty: 5 | Unit: 1200.00 | GST 18% | Total: 7080.00",
                    "Subtotal: 6000.00 | Total GST (18%): 1950.00 | Grand Total: 7950.00",
                ],
            )
            scenarios.append(
                {
                    "id": scen_id,
                    "file": fname,
                    "category": cat,
                    "is_synthetic": True,
                    "seed": seed,
                    "expected_status": "EXTRACTION_FAILED",
                    "expected_flags": ["EXTRACTION_ERROR"],
                    "expected_overcharge": 0.0,
                    "expected_exposure": 7950.0,
                }
            )

        elif cat == "simultaneous_discrepancies":
            fname = f"{scen_id}.pdf"
            write_pdf(
                output_dir / fname,
                [
                    "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
                    f"GSTIN: 33AABCA4821M1ZU | Invoice No: INV-SYN-{idx:04d} | Date: {inv_date}",
                    "PO Reference: PO-2026-101 | Currency: INR",
                    "1) SKU-NET-01 | Managed Gigabit Switch 24-Port | Qty: 5 | Unit: 1400.00 | GST 18% | Total: 8260.00",
                    "2) SKU-CAB-04 | Cat6 Shielded Patch Cable Box (100m) | Qty: 12 | Unit: 450.00 | GST 18% | Total: 6372.00",
                    "Subtotal: 12400.00 | Total GST (18%): 2232.00 | Grand Total: 14632.00",
                ],
            )
            scenarios.append(
                {
                    "id": scen_id,
                    "file": fname,
                    "category": cat,
                    "is_synthetic": True,
                    "seed": seed,
                    "expected_status": "REJECTED",
                    "expected_flags": ["PRICE_OVERCHARGE", "QUANTITY_MISMATCH"],
                    "expected_overcharge": 2242.0,
                    "expected_exposure": 0.0,
                }
            )

        elif cat == "missing_po_evidence":
            fname = f"{scen_id}.pdf"
            write_pdf(
                output_dir / fname,
                [
                    "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
                    f"GSTIN: 33AABCA4821M1ZU | Invoice No: INV-SYN-{idx:04d} | Date: {inv_date}",
                    "PO Reference: PO-2026-MISSING | Currency: INR",
                    "1) SKU-NET-01 | Managed Gigabit Switch 24-Port | Qty: 2 | Unit: 1200.00 | GST 18% | Total: 2832.00",
                    "Subtotal: 2400.00 | Total GST (18%): 432.00 | Grand Total: 2832.00",
                ],
            )
            scenarios.append(
                {
                    "id": scen_id,
                    "file": fname,
                    "category": cat,
                    "is_synthetic": True,
                    "seed": seed,
                    "expected_status": "INSUFFICIENT_EVIDENCE",
                    "expected_flags": ["PO_NOT_FOUND"],
                    "expected_overcharge": 0.0,
                    "expected_exposure": 2832.0,
                }
            )

        elif cat == "contradictory_or_unknown_contract":
            fname = f"{scen_id}.pdf"
            write_pdf(
                output_dir / fname,
                [
                    "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
                    f"GSTIN: 33AABCA4821M1ZU | Invoice No: INV-SYN-{idx:04d} | Date: {inv_date}",
                    "PO Reference: PO-2026-101 | Currency: INR",
                    "1) SKU-UNLISTED-99 | Custom Rack Mount Kit | Qty: 1 | Unit: 3000.00 | GST 18% | Total: 3540.00",
                    "Subtotal: 3000.00 | Total GST (18%): 540.00 | Grand Total: 3540.00",
                ],
            )
            scenarios.append(
                {
                    "id": scen_id,
                    "file": fname,
                    "category": cat,
                    "is_synthetic": True,
                    "seed": seed,
                    "expected_status": "INSUFFICIENT_EVIDENCE",
                    "expected_flags": ["UNKNOWN_SKU"],
                    "expected_overcharge": 0.0,
                    "expected_exposure": 3540.0,
                }
            )

        elif cat == "scanned_image_invoice":
            fname = f"{scen_id}.png"
            write_scanned_invoice_png(
                output_dir / fname,
                [
                    "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
                    f"GSTIN: 33AABCA4821M1ZU | Invoice No: INV-SCN-{idx:04d} | Date: {inv_date}",
                    "PO Reference: PO-2026-101 | Currency: INR",
                    "1) SKU-CAB-04 | Cat6 Shielded Patch Cable Box (100m) | Qty: 5 | Unit: 450.00 | GST 18% | Total: 2655.00",
                    "Subtotal: 2250.00 | Total GST (18%): 405.00 | Grand Total: 2655.00",
                ],
            )
            scenarios.append(
                {
                    "id": scen_id,
                    "file": fname,
                    "category": cat,
                    "is_synthetic": True,
                    "seed": seed,
                    "expected_status": "APPROVED",
                    "expected_flags": [],
                    "expected_overcharge": 0.0,
                    "expected_exposure": 0.0,
                }
            )

        else:
            fname = f"{scen_id}.pdf"
            (output_dir / fname).write_bytes(b"NOT_A_VALID_PDF_STREAM_CORRUPTED_BYTES_0000")
            scenarios.append(
                {
                    "id": scen_id,
                    "file": fname,
                    "category": cat,
                    "is_synthetic": True,
                    "seed": seed,
                    "expected_status": "PROCESSING_FAILED",
                    "expected_flags": ["PROCESSING_ERROR"],
                    "expected_overcharge": 0.0,
                    "expected_exposure": 0.0,
                }
            )

    manifest_path = output_dir / "synthetic_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "is_synthetic": True,
                "seed": seed,
                "total_scenarios": len(scenarios),
                "scenarios": scenarios,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return scenarios


if __name__ == "__main__":
    seed_database(reset=False)
    seed_contracts()
    seed_sample_bills()
    synth = generate_synthetic_benchmark_suite(count=105, seed=20260101)
    print(
        f"Seeded SQLite DB at {DB_PATH}, 2 contracts, 5 baseline bills, and {len(synth)} deterministic synthetic scenarios!"
    )
