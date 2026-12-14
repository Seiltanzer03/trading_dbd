from pathlib import Path
import sqlite3

import pytest

from scripts.run_g1s_p2e_segmented_persistence import _TemporaryRuntime


WORKFLOW = Path('.github/workflows/g1s-p2e-research.yml')


def test_heavy_p2e_is_weekly_or_manual_not_a_deploy_competitor():
    source = WORKFLOW.read_text(encoding='utf-8')
    trigger = source.split('permissions:', 1)[0]
    assert 'push:' not in trigger
    assert 'workflow_dispatch:' in trigger
    assert 'schedule:' in trigger
    assert 'cron: "43 12 * * 0"' in trigger


def test_p2e_restores_verified_cloud_snapshot_before_research():
    source = WORKFLOW.read_text(encoding='utf-8')
    assert 'SSH_PASSWORD' not in source and 'paramiko' not in source
    assert '/opt/seiltanzer' not in source
    assert 'secrets.YC_STORAGE_ACCESS_KEY_ID' in source
    assert 'secrets.YC_STORAGE_SECRET_ACCESS_KEY' in source
    restore = source.index('python scripts/restore_verified_snapshot.py --snapshot-drill')
    experiment = source.index('python scripts/run_g1s_p2e_segmented_persistence.py')
    assert restore < experiment
    assert '--destination "$SOURCE_DB"' in source[restore:experiment]
    assert '--database "$SOURCE_DB"' in source[experiment:]
    assert 'continue-on-error' not in source
    assert 'upload_verified_snapshot' not in source
    assert 'p2e-restore.json' in source.split('uses: actions/upload-artifact')[1]
    assert '.sqlite3' not in source.split('uses: actions/upload-artifact')[1]


def test_frozen_source_cannot_be_mutated_or_created(tmp_path):
    db = tmp_path / 'immutable #1.sqlite3'
    with pytest.raises(sqlite3.OperationalError):
        _TemporaryRuntime(db, immutable=True)
    assert not db.exists()
    writer = _TemporaryRuntime(db)
    writer._conn.execute('CREATE TABLE example(value)')
    writer.close()
    reader = _TemporaryRuntime(db, immutable=True)
    try:
        assert reader._conn.execute('SELECT count(*) FROM example').fetchone()[0] == 0
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            reader._conn.execute('INSERT INTO example VALUES (1)')
    finally:
        reader.close()
    assert list(tmp_path.iterdir()) == [db]
