"""log.log stays bounded within a long session, in the same single file."""

import logging

from main_window.log_files import BoundedLogFileHandler


def test_log_rolls_in_place_keeping_the_recent_tail(tmp_path):
    path = tmp_path / "log.log"
    handler = BoundedLogFileHandler(
        str(path), max_bytes=2000, mode="w", encoding="utf-8")
    logger = logging.getLogger("bounded-log-test")
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        for i in range(200):
            logger.info("line %03d %s", i, "x" * 40)
        handler.flush()
    finally:
        handler.close()
        logger.handlers = []

    content = path.read_text(encoding="utf-8")
    assert len(content.encode("utf-8")) <= 2200
    assert "line 199" in content
    assert "line 000" not in content
    # Still one file: no rotated backups.
    assert [p.name for p in tmp_path.iterdir()] == ["log.log"]
