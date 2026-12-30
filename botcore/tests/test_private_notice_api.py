"""验证秘书模式与个人 Bark 分别遵守所属模块。"""

import os
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from botcore.models import ModuleSwitch, NetworkSwitch


class PrivateNoticeOverviewApiTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("notice-overview-admin"))

    @patch.dict(os.environ, {"ENABLE_PRIVATE_NOTICE_NETWORK": "0", "ENABLE_BARK_NETWORK": "1"}, clear=True)
    def test_bark_worker_and_secretary_channel_status_are_separate(self):
        response = self.client.get("/api/private-notices/overview/")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["network_enabled"])
        self.assertTrue(response.json()["bark_network_enabled"])
        self.assertTrue(response.json()["bark_worker_enabled"])

    @patch.dict(os.environ, {"ENABLE_PRIVATE_NOTICE_NETWORK": "1", "ENABLE_BARK_NETWORK": "0"}, clear=True)
    def test_private_notice_network_can_run_without_bark(self):
        ModuleSwitch.objects.create(key="bark", enabled=False)
        response = self.client.get("/api/private-notices/overview/")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["network_enabled"])
        self.assertFalse(response.json()["bark_network_enabled"])
        self.assertFalse(response.json()["bark_worker_enabled"])

    @patch.dict(os.environ, ENABLE_BARK_NETWORK="0", ENABLE_PRIVATE_NOTICE_NETWORK="0")
    def test_old_network_rows_do_not_disable_authorized_channels(self):
        url = "/api/private-notices/overview/"
        keys = ["bark_worker_enabled", "network_enabled", "bark_network_enabled"]
        for personal, secretary in [(False, False), (True, False), (True, True), (False, True)]:
            NetworkSwitch.objects.update_or_create(key="bark", defaults={"enabled": personal})
            NetworkSwitch.objects.update_or_create(key="private_notice", defaults={"enabled": secretary})
            result = self.client.get(url).json()
            self.assertEqual([result[key] for key in keys], [True, True, True])
