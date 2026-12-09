"""Backup/restore rehearsal using only a newly owned disposable PostgreSQL server.

Archives are produced here from synthetic data, never accepted as external input.
The original database is destroyed before recovery from the retained backups.
"""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from foresee.journal import Journal, reconcile
from foresee.postgres import PostgresCatalog
from foresee.postgres_fixture import PostgresFixture
from tools.check_postgres_faults import OwnedServer, FaultHarnessError, docker

ROOT = Path(__file__).resolve().parents[1]


def container_command(server, command, *, data=None, succeeds=True):
    if not server.created:
        raise FaultHarnessError('restore exercise requires its owned container')
    completed = subprocess.run(['docker', 'exec', '-i', server.name, *command], input=data,
                               capture_output=True, timeout=60)
    if (completed.returncode == 0) != succeeds:
        raise FaultHarnessError('unexpected result from disposable ' + command[0])
    return completed.stdout


def dump(server, schema):
    return container_command(server, ['pg_dump', '-U', 'postgres', '-d', 'foresee_fault',
                                      '--format=custom', '--schema=' + schema])


def restore(server, name, archive, *, succeeds=True):
    docker('exec', server.name, 'createdb', '-U', 'postgres', name)
    container_command(server, ['pg_restore', '-U', 'postgres', '-d', name, '--single-transaction',
                              '--exit-on-error', '--no-owner', '--no-privileges'],
                      data=archive, succeeds=succeeds)


def backup_journal(source, destination):
    with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as original:
        with closing(sqlite3.connect(destination)) as copied:
            original.backup(copied)
            if copied.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise AssertionError('journal backup failed integrity check')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', default='postgres:18')
    parser.add_argument('--output', type=Path, required=True, help='new evidence directory; must not exist')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    report = {'scope': 'disposable-postgres-logical-restore', 'status': 'running', 'image': args.image,
              'source_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
              'source_dirty': bool(subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT, text=True).strip()),
              'scenarios': [], 'source_database_removed': False, 'cleanup_complete': False,
              'limitations': ['stopped writers and synthetic rows', 'single server major version',
                              'owner and grants intentionally excluded from restore', 'not point-in-time recovery or physical backup',
                              'checksums detect changes, not authenticity']}
    server = OwnedServer(image=args.image)
    try:
        fixture = PostgresFixture(server.dsn)
        schema = fixture.schema
        journal_path = args.output / 'source-journal.db'
        with closing(PostgresCatalog(server.dsn, schema, target_name='catalog')) as adapter:
            before = adapter.snapshot()
            identity = adapter.target_id
            selection = {'base': {'digest': before.digest}, 'plan': fixture.valid_plan(before)}
            with closing(Journal(journal_path)) as journal:
                run_id = journal.start()
                operation_id = journal.prepare(run_id, adapter, 'restore-exercise', selection)
            saved_journal = args.output / 'prepared-journal.db'
            backup_journal(journal_path, saved_journal)
            old_archive = dump(server, schema)
            (args.output / 'before-commit.dump').write_bytes(old_archive)
            outcome = adapter.commit(selection, 'restore-exercise', operation_id=operation_id)
            if outcome['status'] != 'applied':
                raise AssertionError('source operation did not apply')
            after = adapter.snapshot()
            receipts = fixture.receipts()
            full_archive = dump(server, schema)
            (args.output / 'after-commit.dump').write_bytes(full_archive)
            # The journal stays prepared, representing an unrecorded acknowledgement.
            report['server_version'] = adapter.connection.execute('SHOW server_version').fetchone()['server_version']

        # All original clients are closed. The entire source DB now disappears,
        # so subsequent recovery cannot accidentally read the original receipt.
        docker('exec', server.name, 'dropdb', '-U', 'postgres', 'foresee_fault')
        with psycopg.connect(make_conninfo(server.dsn, dbname='postgres'), autocommit=True) as admin:
            if admin.execute("SELECT 1 FROM pg_database WHERE datname='foresee_fault'").fetchone():
                raise AssertionError('source database still exists')
        report['source_database_removed'] = True

        def exercise(name, archive, expected, expected_snapshot, expected_receipts, replace_identity=False):
            restore(server, name, archive)
            dsn = make_conninfo(server.dsn, dbname=name)
            if replace_identity:
                with psycopg.connect(dsn, autocommit=True) as db:
                    db.execute(sql.SQL('UPDATE {}.foresee_target SET target_id=%s').format(sql.Identifier(schema)),
                               (str(uuid.uuid4()),))
            with closing(PostgresCatalog(dsn, schema)) as restored:
                if not replace_identity and restored.target_id != identity:
                    raise AssertionError('restore lost persistent target identity')
                if restored.snapshot() != expected_snapshot:
                    raise AssertionError('restored catalog differs from expected backup')
                current = restored._execute('SELECT * FROM {foresee_receipts} ORDER BY commit_id').fetchall()
                if current != expected_receipts:
                    raise AssertionError('restored receipts differ from expected backup')
                working_journal = args.output / (name + '-journal.db')
                shutil.copyfile(saved_journal, working_journal)
                states = []
                for _ in range(2):
                    result = reconcile(working_journal, run_id, postgres_targets={'catalog': {'dsn': dsn, 'schema': schema}})
                    run = result['runs'][0]
                    if result['target_writes'] != 0 or run['state'] != expected:
                        raise AssertionError('restored journal reached an unexpected recovery state')
                    if expected == 'reconciled' and run['operations'][0]['status'] != 'applied':
                        raise AssertionError('durable applied receipt was not recovered')
                    states.append(run['state'])
                    if restored.snapshot() != expected_snapshot or restored._execute('SELECT * FROM {foresee_receipts} ORDER BY commit_id').fetchall() != current:
                        raise AssertionError('recovery modified restored data or receipts')
                report['scenarios'].append({'name': name, 'states': states, 'target_writes': 0,
                                             'revision': restored.snapshot().revision, 'receipt_count': len(current)})

        exercise('restore_complete', full_archive, 'reconciled', after, receipts)
        exercise('restore_old_backup', old_archive, 'unresolved', before, [])
        exercise('restore_wrong_identity', full_archive, 'unresolved', after, receipts, replace_identity=True)
        restore(server, 'restore_truncated', full_archive[:len(full_archive) // 2], succeeds=False)
        with psycopg.connect(make_conninfo(server.dsn, dbname='restore_truncated'), autocommit=True) as db:
            if db.execute('SELECT to_regnamespace(%s)', (schema,)).fetchone()[0] is not None:
                raise AssertionError('failed archive left an application schema behind')
        report['scenarios'].append({'name': 'restore_truncated', 'archive_rejected': True, 'application_schema_absent': True})
        report['status'] = 'passed'
    finally:
        server.close()
        report['cleanup_complete'] = True
    report['artifacts'] = {path.name: {'bytes': path.stat().st_size,
                                      'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
                           for path in sorted(args.output.iterdir()) if path.is_file()}
    (args.output / 'summary.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({'status': report['status'], 'scenarios': len(report['scenarios']),
                      'summary': str((args.output / 'summary.json').resolve())}))


if __name__ == '__main__':
    main()
