from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from simatic_s7_mcp.ot_safety_gate import ApprovalTicketManager


def test_concurrent_ledger_initialization(tmp_path):
    def open_ledger(path):
        manager = ApprovalTicketManager(path)
        barrier.wait(timeout=10)
        conn = manager._connect_db()
        try:
            return conn.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        for i in range(8):
            barrier = Barrier(8)
            paths = [tmp_path / f"ledger-{i}.db"] * 8
            assert list(pool.map(open_ledger, paths)) == ["wal"] * 8
