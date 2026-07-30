---
name: odoo-mx-invoice-partner-fix
description: >-
  Use this skill when you need to safely re-associate posted/signed Mexican CFDI invoices
  from an incorrect partner (e.g., VERKADA or a generic foreign customer) to the correct partner
  identified in the CFDI XML, without canceling the invoice or altering its fiscal stamp.
---

# Odoo MX Invoice Partner Fix

When customer invoices are imported in Odoo Mexico, invoices for foreign clients are often mapped to the wrong partner because they share the generic foreign RFC (`XEXX010101000`). If the correct customer record is missing the RFC, Odoo matches the invoice to the first partner it finds with that generic RFC.

Because these invoices are already posted and signed (timbradas) with a valid CFDI UUID, **you must never reset them to draft (`button_draft`) or cancel them**, as this could fiscally cancel the signature at the SAT. Instead, this skill details how to perform a safe direct database update to point the invoice headers and journal items to the correct partner.

## Step-by-Step Procedure

### 1. Identify the Correct Partner
Read the XML attachment linked to the invoice (usually a `.xml` file with mimetype `text/xml` attached to the `account.move` record).
*   Extract the name, RFC, address (zip), fiscal regime, and country from the `<cfdi:Receptor>` node.
*   Example: `<cfdi:Receptor Rfc="XEXX010101000" Nombre="AAM North America, Inc" ...>`

### 2. Verify and Update the Correct Customer Record (`res.partner`)
Search for the correct customer in Odoo. If they already exist but lack their tax details (e.g., empty VAT/RFC), update their record instead of creating a duplicate:
*   **Name:** Exact name from XML (e.g., `AAM North America, Inc`)
*   **Tax ID (VAT):** `XEXX010101000`
*   **Country:** USA (ID `233` in standard Odoo)
*   **Régimen Fiscal (`l10n_mx_edi_fiscal_regime`):** `616` (or as specified in the XML)
*   **Zip (Código Postal):** From the XML (e.g., `44520`)

### 3. Run the Safe SQL Update
Since the Odoo ORM blocks modifying the `partner_id` on posted entries, we must bypass the constraint using a temporary `ir.actions.server` (Server Action) running direct SQL:

```python
# 1. Update invoice header (account.move)
env.cr.execute("""
    UPDATE account_move
    SET partner_id = %s,
        commercial_partner_id = %s,
        partner_shipping_id = %s,
        invoice_partner_display_name = %s
    WHERE id IN %s
""", (correct_partner_id, correct_partner_id, correct_partner_id, 'Correct Partner Name', tuple(invoice_ids)))

# 2. Update journal items (account.move.line)
env.cr.execute("""
    UPDATE account_move_line
    SET partner_id = %s
    WHERE move_id IN %s
""", (correct_partner_id, tuple(invoice_ids)))

# 3. Force Odoo cache clear
env.invalidate_all()
```

### 4. Verification
Verify that all journal items (`account.move.line`) linked to the moves are pointing to the correct partner:
```python
mismatching_lines = env['account.move.line'].search([
    ('move_id', 'in', invoice_ids),
    ('partner_id', '!=', correct_partner_id)
])
if mismatching_lines:
    raise ValueError(f"Inconsistent journal items found: {mismatching_lines.ids}")
```

## Executable Helper Script
An automated script is available in this skill to run the entire update flow:
[fix_invoice_partner.py](./scripts/fix_invoice_partner.py)
