"""验证迁库导出和标准 JSON 导入能逐位还原订阅资金时刻。"""

from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from botcore.subscriptions import holds
from botcore.subscriptions.hold_models import SubscriptionHold
from botcore.tests.test_subscription_holds import HoldFixture


class TransferJsonTests(HoldFixture, TestCase):
    def test_round_trip_preserves_microsecond_decision_and_replay(self):
        start = (timezone.now() - timedelta(hours=3)).replace(microsecond=123456)
        with patch("django.utils.timezone.now", return_value=start):
            hold = self.pending()
        manual = holds.expire(hold.operation_id)
        effective = start + timedelta(microseconds=1)
        settled = self.decide(manual, "settle", effective_at=effective)
        with TemporaryDirectory() as directory:
            fixture = Path(directory) / "bot.json"
            call_command(
                "dumpdata", "botcore.SubscriptionHold", format="transfer_json",
                use_natural_foreign_keys=True, use_base_manager=True, output=str(fixture),
            )
            SubscriptionHold.objects.filter(pk=hold.pk).update(effective_at=start)
            call_command("loaddata", str(fixture), verbosity=0)
        row = SubscriptionHold.objects.get(pk=hold.pk)
        self.assertEqual((row.created_at, row.effective_at), (start, effective))
        self.assertEqual((row.deadline, row.resolved_at), (settled.deadline, settled.resolved_at))
        replay = self.decide(manual, "settle", effective_at=effective)
        self.assertEqual(replay.version, settled.version)
        self.check_state(90, 0, 0, 0, 1)
