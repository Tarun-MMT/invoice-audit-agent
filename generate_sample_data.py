import sqlite3
from pathlib import Path
import fitz
from core.gemini_client import BILLS_DIR, CONTRACTS_DIR, DB_PATH
from core.po_ledger import POLedger

def write_pdf(path: Path, lines: list[str]) -> None:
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

def seed_database() -> None:
    if DB_PATH.exists():
        DB_PATH.unlink()
    ledger = POLedger(DB_PATH)
    with sqlite3.connect(DB_PATH) as conn:
        conn.executemany(
            "INSERT INTO purchase_orders VALUES (?, ?, ?, ?, ?)",
            [
                ("PO-2026-101", "Apex Enterprise Supplies Pvt Ltd", "33AABCA4821M1Z5", "2026-11-15", "INR"),
                ("PO-2026-102", "VeloTech Cloud & Infra Ltd", "29AAACV9104K1Z2", "2026-11-28", "INR"),
            ],
        )
        conn.executemany(
            "INSERT INTO po_line_items (po_number, sku, description, approved_qty, approved_unit_price, tax_rate) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("PO-2026-101", "SKU-NET-01", "Managed Gigabit Switch 24-Port", 5, 1200.0, 18.0),
                ("PO-2026-101", "SKU-CAB-04", "Cat6 Shielded Patch Cable Box (100m)", 10, 450.0, 18.0),
                ("PO-2026-102", "SKU-SRV-10", "NVMe Enterprise SSD 2TB", 10, 8500.0, 18.0),
                ("PO-2026-102", "SKU-UPS-02", "Online Rackmount UPS 3kVA", 2, 22000.0, 18.0),
            ],
        )
    ledger.record_approved_invoice(
        invoice_number="INV-APEX-8801",
        po_number="PO-2026-101",
        vendor_name="Apex Enterprise Supplies Pvt Ltd",
        paid_amount=12390.0,
        paid_date="2026-11-20",
    )

def seed_contracts() -> None:
    write_pdf(
        CONTRACTS_DIR / "Apex_Master_Supply_Agreement_2026.pdf",
        [
            "# MASTER SUPPLY AGREEMENT - APEX ENTERPRISE SUPPLIES PVT LTD",
            "Contract ID: MSA-APEX-2026 | Effective: 2026-01-01 to 2026-12-31",
            "Vendor GSTIN: 33AABCA4821M1Z5",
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
        CONTRACTS_DIR / "VeloTech_SLA_and_RateCard_2026.pdf",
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

def seed_sample_bills() -> None:
    # 1. Clean valid bill
    write_pdf(
        BILLS_DIR / "INV-APEX-8842_clean.pdf",
        [
            "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
            "GSTIN: 33AABCA4821M1Z5 | Invoice No: INV-APEX-8842 | Date: 2026-12-02",
            "PO Reference: PO-2026-101 | Currency: INR",
            "",
            "Line Items:",
            "1) SKU-NET-01 | Managed Gigabit Switch 24-Port | Qty: 5 | Unit: 1200.00 | GST 18% | Total: 7080.00",
            "2) SKU-CAB-04 | Cat6 Shielded Patch Cable Box (100m) | Qty: 10 | Unit: 450.00 | GST 18% | Total: 5310.00",
            "",
            "Subtotal: 10500.00 | Total GST (18%): 1890.00 | Grand Total: 12390.00",
        ],
    )

    # 2. Duplicate invoice (already paid in DB)
    write_pdf(
        BILLS_DIR / "INV-APEX-8801_duplicate.pdf",
        [
            "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
            "GSTIN: 33AABCA4821M1Z5 | Invoice No: INV-APEX-8801 | Date: 2026-11-20",
            "PO Reference: PO-2026-101 | Currency: INR",
            "",
            "Line Items:",
            "1) SKU-NET-01 | Managed Gigabit Switch 24-Port | Qty: 5 | Unit: 1200.00 | GST 18% | Total: 7080.00",
            "2) SKU-CAB-04 | Cat6 Shielded Patch Cable Box (100m) | Qty: 10 | Unit: 450.00 | GST 18% | Total: 5310.00",
            "",
            "Subtotal: 10500.00 | Total GST (18%): 1890.00 | Grand Total: 12390.00",
        ],
    )

    # 3. Unit price overcharge on SKU-NET-01 (1450 vs 1200)
    write_pdf(
        BILLS_DIR / "INV-APEX-8850_price_hike.pdf",
        [
            "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
            "GSTIN: 33AABCA4821M1Z5 | Invoice No: INV-APEX-8850 | Date: 2026-12-08",
            "PO Reference: PO-2026-101 | Currency: INR",
            "",
            "Line Items:",
            "1) SKU-NET-01 | Managed Gigabit Switch 24-Port | Qty: 5 | Unit: 1450.00 | GST 18% | Total: 8555.00",
            "2) SKU-CAB-04 | Cat6 Shielded Patch Cable Box (100m) | Qty: 10 | Unit: 450.00 | GST 18% | Total: 5310.00",
            "",
            "Subtotal: 11750.00 | Total GST (18%): 2115.00 | Grand Total: 13865.00",
        ],
    )

    # 4. Unauthorized surcharge (Violates Section 4.2 of VeloTech SLA)
    write_pdf(
        BILLS_DIR / "INV-VELO-3019_surcharge.pdf",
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

    # 5. Quantity mismatch on SKU-SRV-10 (15 billed vs 10 on PO-2026-102)
    write_pdf(
        BILLS_DIR / "INV-VELO-3025_qty_mismatch.pdf",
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

if __name__ == "__main__":
    seed_database()
    seed_contracts()
    seed_sample_bills()
    print(f"Generated SQLite DB at {DB_PATH}, 2 contracts, and 5 test bills!")
