"""Native read-only diagnostics under the restricted laboratory identity."""
import contextlib
from types import SimpleNamespace
from mariadb_fixture import NativeCase
from sunhill_nvr import database,system_audit


class NativeAudit317Tests(NativeCase):
    def test_native_system_audit_readonly_schema_size_and_status(self):
        cfg=SimpleNamespace(mariadb=self.target)
        args=SimpleNamespace(deep_db=True,config=self.lab_root/'config.json',hours=24,timeout=900,archive_timeout=3600)
        with contextlib.closing(database.open_readonly(self.target)) as conn:
            rows=system_audit.database_checks(args,cfg,conn)
            by_name={r['name']:r for r in rows}
            for name in ('MariaDB połączenie / rewizja','Schemat / silniki','Kolumny schematu','ROZMIAR BAZY (alokacja InnoDB)','Połączenia MariaDB','Brak wymaganych blokad SQL'):
                self.assertEqual(by_name[name]['status'],'OK',by_name[name])
            self.assertEqual(sum(r['name'].startswith('Tabela ') for r in rows),48)
            self.assertFalse(conn.in_transaction)
            self.assertFalse(any(r['status']=='FAIL' for r in rows),rows)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM recordings').fetchone()[0],0)
