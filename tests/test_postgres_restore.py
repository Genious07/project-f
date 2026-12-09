"""Local journal backup behavior used by the real PostgreSQL restore rehearsal."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from tools.check_postgres_restore import backup_journal


class RestoreJournalBackupTests(unittest.TestCase):
    def test_wal_backup_copies_committed_state_without_pending_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            source, target = (Path(directory) / name for name in ('source.db', 'backup.db'))
            with closing(sqlite3.connect(source)) as writer:
                writer.execute('PRAGMA journal_mode=WAL')
                writer.execute('CREATE TABLE evidence (state TEXT)')
                writer.execute("INSERT INTO evidence VALUES ('prepared')")
                writer.commit()
                writer.execute("UPDATE evidence SET state='not-yet-committed'")
                backup_journal(source, target)
                writer.rollback()
                writer.execute("UPDATE evidence SET state='later-change'")
                writer.commit()
            with closing(sqlite3.connect(target)) as restored:
                self.assertEqual(restored.execute('SELECT state FROM evidence').fetchone()[0], 'prepared')
                self.assertEqual(restored.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_missing_journal_does_not_create_either_database(self):
        with tempfile.TemporaryDirectory() as directory:
            source, target = (Path(directory) / name for name in ('missing.db', 'backup.db'))
            with self.assertRaises(sqlite3.OperationalError):
                backup_journal(source, target)
            self.assertFalse(source.exists())
            self.assertFalse(target.exists())
