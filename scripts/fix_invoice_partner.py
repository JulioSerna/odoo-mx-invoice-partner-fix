#!/usr/bin/env python3
import os
import json
import argparse
import base64
import re
import xmlrpc.client

def load_profiles():
    config_path = os.path.expanduser('~/.config/odoo-mcp/profiles.json')
    if not os.path.exists(config_path):
        raise FileNotFoundError(f"Odoo MCP profiles config not found at: {config_path}")
    with open(config_path, 'r') as f:
        return json.load(f)

def main():
    parser = argparse.ArgumentParser(description="Safely re-associate MX CFDI invoices to correct customer from XML.")
    parser.add_argument("-p", "--profile", required=True, help="Profile name from odoo-mcp config (e.g. drr-staging, drr-production)")
    parser.add_argument("-i", "--invoices", required=True, help="Comma-separated invoice names (e.g. INV/2026/00097,INV/2026/00098)")
    args = parser.parse_args()

    # Load credentials
    profiles_data = load_profiles()
    profile = profiles_data.get('profiles', {}).get(args.profile)
    if not profile:
        print(f"Error: Profile '{args.profile}' not found in odoo-mcp config.")
        return

    url = profile['url']
    db = profile['database']
    username = profile['user']
    password = profile.get('api_key') or profile.get('password')

    if not password:
        print("Error: No password or API key found for this profile.")
        return

    invoice_names = [name.strip() for name in args.invoices.split(',')]

    print(f"Connecting to {url} (DB: {db}) ...")
    common = xmlrpc.client.ServerProxy(f'{url}/xmlrpc/2/common')
    uid = common.authenticate(db, username, password, {})
    models = xmlrpc.client.ServerProxy(f'{url}/xmlrpc/2/object')
    print(f"Authenticated successfully as UID: {uid}")

    # 1. Fetch invoices and check their IDs
    invoices = models.execute_kw(db, uid, password,
        'account.move', 'search_read',
        [[('name', 'in', invoice_names)]],
        {'fields': ['id', 'name', 'partner_id', 'l10n_mx_edi_cfdi_uuid']}
    )

    if not invoices:
        print("Error: No matching invoices found in Odoo.")
        return

    invoice_ids = [inv['id'] for inv in invoices]
    print(f"Found invoices: {', '.join([f'{inv['name']} (ID: {inv['id']})' for inv in invoices])}")

    # 2. Retrieve CFDI Receptor info from XML attachments
    receptor_info = None
    for inv in invoices:
        attachments = models.execute_kw(db, uid, password,
            'ir.attachment', 'search_read',
            [[('res_model', '=', 'account.move'), ('res_id', '=', inv['id']), ('mimetype', '=', 'text/xml')]],
            {'fields': ['name', 'datas']}
        )
        if not attachments:
            print(f"Warning: No XML attachments found for invoice {inv['name']}")
            continue
        
        # Decode and parse first attachment
        try:
            xml_content = base64.b64decode(attachments[0]['datas']).decode('utf-8', errors='ignore')
            # Extract cfdi:Receptor details
            # e.g., <cfdi:Receptor Rfc="XEXX010101000" Nombre="AAM North America, Inc" DomicilioFiscalReceptor="44520" ResidenciaFiscal="USA" RegimenFiscalReceptor="616" UsoCFDI="S01">
            match = re.search(r'<cfdi:Receptor\s+([^>]+)>', xml_content)
            if match:
                attrs = dict(re.findall(r'(\w+)="([^"]+)"', match.group(1)))
                receptor_info = {
                    'name': attrs.get('Nombre'),
                    'vat': attrs.get('Rfc'),
                    'zip': attrs.get('DomicilioFiscalReceptor'),
                    'residency': attrs.get('ResidenciaFiscal'),
                    'regime': attrs.get('RegimenFiscalReceptor'),
                    'usage': attrs.get('UsoCFDI')
                }
                print(f"Parsed Receptor from XML: {receptor_info}")
                break # Assuming all processed invoices belong to the same client
        except Exception as e:
            print(f"Failed to parse XML attachment: {e}")

    if not receptor_info or not receptor_info['name']:
        print("Error: Could not extract customer details from XML attachments.")
        return

    # 3. Find or update the partner
    target_partner_name = receptor_info['name']
    partner_search_name = re.sub(r'(?i)\s+(inc|s\.?a\.?|c\.?v\.?)\b.*$', '', target_partner_name).strip() # Base name search
    
    partners = models.execute_kw(db, uid, password,
        'res.partner', 'search_read',
        [[('name', 'ilike', partner_search_name)]],
        {'fields': ['id', 'name', 'vat']}
    )

    if partners:
        partner_id = partners[0]['id']
        print(f"Found existing partner: {partners[0]['name']} (ID: {partner_id})")
    else:
        # Create partner if not found
        print(f"Partner '{target_partner_name}' not found. Creating a new one...")
        partner_id = models.execute_kw(db, uid, password,
            'res.partner', 'create',
            [{'name': target_partner_name}]
        )
        print(f"Created new partner ID: {partner_id}")

    # Determine US country ID dynamically if needed
    country_id = False
    if receptor_info.get('residency') == 'USA':
        usa = models.execute_kw(db, uid, password,
            'res.country', 'search_read',
            [[('code', '=', 'US')]],
            {'fields': ['id']}
        )
        if usa:
            country_id = usa[0]['id']

    # Update partner with XML tax details
    partner_update = {
        'name': target_partner_name,
        'vat': receptor_info['vat'],
        'zip': receptor_info['zip'],
        'l10n_mx_edi_fiscal_regime': receptor_info['regime']
    }
    if country_id:
        partner_update['country_id'] = country_id

    models.execute_kw(db, uid, password,
        'res.partner', 'write',
        [[partner_id], partner_update]
    )
    print(f"Partner ID {partner_id} details updated.")

    # 4. Get account.move model ID dynamically
    model_rec = models.execute_kw(db, uid, password,
        'ir.model', 'search_read',
        [[('model', '=', 'account.move')]],
        {'fields': ['id']}
    )
    model_id = model_rec[0]['id']

    # 5. Create and run Odoo Server Action with SQL updates
    sql_code = f"""
# Update account_move
env.cr.execute(\"\"\"
    UPDATE account_move
    SET partner_id = {partner_id},
        commercial_partner_id = {partner_id},
        partner_shipping_id = {partner_id},
        invoice_partner_display_name = '{target_partner_name}'
    WHERE id IN {tuple(invoice_ids) if len(invoice_ids) > 1 else f"({invoice_ids[0]})"}
\"\"\")

# Update account_move_line
env.cr.execute(\"\"\"
    UPDATE account_move_line
    SET partner_id = {partner_id}
    WHERE move_id IN {tuple(invoice_ids) if len(invoice_ids) > 1 else f"({invoice_ids[0]})"}
\"\"\")

# Clear cache
env.invalidate_all()
"""

    print("Creating temporary Server Action for SQL updates...")
    action_id = models.execute_kw(db, uid, password,
        'ir.actions.server', 'create',
        [{
            'name': 'SQL Partner Update Skill Action',
            'model_id': model_id,
            'state': 'code',
            'code': sql_code
        }]
    )

    try:
        print("Running SQL updates...")
        models.execute_kw(db, uid, password,
            'ir.actions.server', 'run',
            [[action_id]],
            {'context': {'active_ids': invoice_ids}}
        )
        print("SQL updates executed successfully.")

        # 6. Verify Move Lines
        lines = models.execute_kw(db, uid, password,
            'account.move.line', 'search_read',
            [[('move_id', 'in', invoice_ids)]],
            {'fields': ['id', 'partner_id']}
        )
        mismatches = [l['id'] for l in lines if not l['partner_id'] or l['partner_id'][0] != partner_id]
        if mismatches:
            print(f"Warning: The following journal items did not update correctly: {mismatches}")
        else:
            print("Verification successful: All move lines point to the correct partner.")

    except Exception as e:
        print(f"Error executing server action: {e}")
    finally:
        # Delete temporary action
        models.execute_kw(db, uid, password,
            'ir.actions.server', 'unlink',
            [[action_id]]
        )
        print("Temporary Server Action deleted.")

if __name__ == "__main__":
    main()
