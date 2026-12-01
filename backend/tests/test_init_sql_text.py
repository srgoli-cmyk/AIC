"""Text checks on db/init.sql that need no database."""

from app import db


def test_parallel_maintenance_is_off_before_the_hnsw_indexes():
    # Parallel HNSW builds need shared memory the Docker db container (64MB /dev/shm) lacks.
    sql = db.INIT_SQL.read_text()
    setting = sql.index("SET LOCAL max_parallel_maintenance_workers = 0;")
    assert setting < sql.index("USING hnsw")
