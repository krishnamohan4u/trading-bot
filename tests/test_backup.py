import tarfile
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import backup


class Backup(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "data" / "bars").mkdir(parents=True)
        (self.tmp / "data" / "proposals.json").write_text("{}")
        (self.tmp / "data" / "bars" / "AAPL.csv").write_text("x")
        (self.tmp / "config.yaml").write_text("a: 1")
        (self.tmp / ".env").write_text("TELEGRAM_BOT_TOKEN=secret")
        self.patches = [patch.object(backup, "REPO", self.tmp), patch.object(backup, "DATA", self.tmp / "data"),
                        patch.object(backup, "BACKUP_DIR", self.tmp / "data" / "backups")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_records_in_secrets_and_price_history_out(self):
        path = backup.make_backup(datetime(2026, 12, 18, 16, 30))
        with tarfile.open(path) as tar:
            names = sorted(tar.getnames())
        self.assertEqual(names, ["config.yaml", "data/proposals.json"])

    def test_keeps_the_last_seven(self):
        for day in range(1, 11):
            backup.make_backup(datetime(2026, 12, day, 16, 30))
        kept = sorted(p.name for p in (self.tmp / "data" / "backups").glob("*.tgz"))
        self.assertEqual(len(kept), 7)
        self.assertEqual(kept[0], "bot-backup-2026-12-04-1630.tgz")

    def test_sent_to_your_chat_and_failure_reported(self):
        ok = MagicMock(); ok.json.return_value = {"ok": True}
        cfg = {"telegram": {"bot_token": "1:x", "chat_id": "7"}}
        with patch("app.backup.requests.post", return_value=ok) as post:
            self.assertIn("sent above", backup.run_backup(cfg))
        self.assertEqual(post.call_args.kwargs["data"]["chat_id"], "7")
        import requests
        with patch("app.backup.requests.post", side_effect=requests.ConnectionError("down")):
            self.assertIn("NOT sent", backup.run_backup(cfg))


if __name__ == "__main__":
    unittest.main()
