"""Open a local SQLite database and its WAL without touching the live workspace."""
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path


def _signature(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


@contextmanager
def sqlite_read_snapshot(db_path):
    """Copy a stable database/WAL pair so SQLite can create sidecars in isolation."""
    source = Path(db_path).resolve()
    wal = source.with_name(source.name + '-wal')
    before = (_signature(source), _signature(wal))
    with tempfile.TemporaryDirectory(prefix='v5-sqlite-audit-') as directory:
        copy = Path(directory) / source.name
        shutil.copyfile(source, copy)
        if before[1] is not None:
            shutil.copyfile(wal, copy.with_name(wal.name))
        if before != (_signature(source), _signature(wal)):
            raise ValueError('源数据库或 WAL 在复制期间变化，请使用稳定的备份重试')
        with closing(sqlite3.connect(copy.as_uri() + '?mode=ro', uri=True)) as conn:
            yield conn
