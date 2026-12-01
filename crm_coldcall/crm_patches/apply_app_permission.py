#!/usr/bin/env python3
"""Compat patch for CRM app permission check on Frappe v15.

Fixes AttributeError: module 'frappe' has no attribute 'config' in
crm.api.check_app_permission, which causes /crm to 403/blank for agents.
Idempotent; reapply after CRM app reinstall/update.
"""
import pathlib

TARGET = pathlib.Path('/home/frappe/frappe-bench/apps/crm/crm/api/__init__.py')
OLD = '''\tif is_frappe_version("15"):
\t\tallowed_modules = frappe.config.get_modules_from_all_apps_for_user()
\telif is_frappe_version("16", above=True):
\t\tfrom frappe.utils.modules import get_modules_from_all_apps_for_user

\t\tallowed_modules = get_modules_from_all_apps_for_user()

\tallowed_modules = [x["module_name"] for x in allowed_modules]
'''
NEW = '''\ttry:
\t\tfrom frappe.config import get_modules_from_all_apps_for_user
\t\tallowed_modules = get_modules_from_all_apps_for_user()
\texcept Exception:
\t\ttry:
\t\t\tfrom frappe.utils.modules import get_modules_from_all_apps_for_user
\t\t\tallowed_modules = get_modules_from_all_apps_for_user()
\t\texcept Exception:
\t\t\tallowed_modules = []
\tallowed_modules = [x.get("module_name") for x in allowed_modules if isinstance(x, dict)]
'''

def main():
    src = TARGET.read_text()
    if NEW in src:
        print('app-permission patch already applied')
        return
    if OLD not in src:
        raise SystemExit('anchor not found - CRM api/__init__.py changed upstream')
    TARGET.write_text(src.replace(OLD, NEW, 1))
    print('app-permission patch applied')

if __name__ == '__main__':
    main()
