#!/usr/bin/env python3
"""使用本地标签和隔离 Fuwu 制品验证 Vben 版本切换。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import tomllib
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from build_fuwu_release import build_release, source_files


@dataclass(frozen=True)
class ReleaseMatrix:
    baseline: str
    candidate: str
    compatible: str
    corrupt: str
    broken: str
    incompatible: tuple[str, ...] = ()
    baseline_compatible: bool = False


# 历史清单只由对应标签的打包器和托管镜像演练，当前更新器必须保留历史摘要校验。
HISTORY_23 = ReleaseMatrix(
    "1.3.0", "2.3.0", "2.3.1", "2.3.2", "2.3.3",
    ("2.2.0", "2.1.0", "2.0.0", "1.9.0", "1.8.0", "1.7.0", "1.6.0", "1.5.1",
     "1.5.0", "1.4.0", "1.2.0", "1.1.0", "1.0.2", "1.0.0", "0.8.1"),
)
HISTORY_25 = ReleaseMatrix(
    "1.3.0", "2.5.0", "2.5.1", "2.5.2", "2.5.3", ("2.4.0", "2.3.0", *HISTORY_23.incompatible),
)
CURRENT = ReleaseMatrix("2.7.8", "2.7.9", "2.8.0", "2.8.1", "2.8.2", ("2.7.7",), baseline_compatible=True)
FIXTURE_SOURCE = "http://fixture:2000/api/downloads/bot"
RECORD = "Docker version smoke fixture"
RECEIPT_AMOUNT_SUN = 1_200_000
# 首次部署包含依赖安装、迁移和 Web 预加载。外层还需给制品源和 Docker 健康探测留时间。
START_PERIOD_SECONDS = 420
JOB_TIMEOUT_SECONDS = 300


def browser_timeout(scenario: str) -> int:
    jobs = 2 if scenario in {"rollback-retry", "switch"} else 1
    return jobs * JOB_TIMEOUT_SECONDS + 60


def tagged_release(temporary: Path, fixture: Path, frontend_dist: Path, version: str) -> dict:
    revision = subprocess.check_output(
        ["git", "rev-parse", "--verify", f"refs/tags/v{version}^{{commit}}"],
        cwd=ROOT,
        text=True,
    ).strip()
    return fixture_release(temporary, fixture, frontend_dist, version, ROOT, revision)


def candidate_release(
    temporary: Path,
    fixture: Path,
    frontend_dist: Path,
    version: str,
    *,
    revision: str,
    broken_migration: bool = False,
) -> dict:
    source = temporary / f"source-{version}"
    source.mkdir()
    # 合成样本只能改写候选提交的发行文件，不允许掺入未跟踪文件和后续工作树改动。
    files = source_files(ROOT, revision)
    files["frontend/LICENSE"] = files.pop("frontend-dist/LICENSE")
    for relative, (content, mode) in files.items():
        target = source / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        target.chmod(mode)

    project = source / "pyproject.toml"
    definition = project.read_text()
    package = tomllib.loads(definition)["project"]
    project.write_text(
        definition.replace(
            f'version = "{package["version"]}"', f'version = "{version}"', 1
        )
    )
    lock = source / "uv.lock"
    old_entry = f'name = "{package["name"]}"\nversion = "{package["version"]}"'
    lock_content = lock.read_text()
    if lock_content.count(old_entry) != 1:
        raise RuntimeError("Could not identify the local project entry in uv.lock.")
    lock.write_text(
        lock_content.replace(
            old_entry, f'name = "{package["name"]}"\nversion = "{version}"'
        )
    )
    if broken_migration:
        write_broken_migration(source / "botcore/migrations")

    git = ["git", "-C", str(source), "-c", "core.hooksPath=/dev/null"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=Smoke fixture",
            "-c",
            "user.email=smoke@example.invalid",
            "-c",
            "commit.gpgSign=false",
            "commit",
            "-qm",
            "构建隔离版本验收制品",
        ],
        check=True,
    )
    revision = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    return fixture_release(temporary, fixture, frontend_dist, version, source, revision)


def fixture_release(
    temporary: Path, fixture: Path, frontend_dist: Path, version: str, repository: Path, revision: str,
    *, mark_index: bool = True,
) -> dict:
    if mark_index:
        version_dist = temporary / f"frontend-{version}"
        shutil.copytree(frontend_dist, version_dist, symlinks=True)
        index = version_dist / "index.html"
        if index.is_symlink():
            raise RuntimeError("Frontend index cannot be a symbolic link.")
        # 历史及故障样本用标记验证静态首页随运行版本切换。
        html = index.read_text(encoding="utf-8")
        index.write_text(f'<!-- bot-smoke-release:{version} -->\n{html}', encoding="utf-8")
        frontend_dist = version_dist
    destination = fixture / version
    manifest = build_release(
        repository=repository,
        version=version,
        revision=revision,
        output=destination,
        frontend_dist=frontend_dist,
    )
    manifest["assets"]["python"] = asset = manifest["assets"]["python"][0]
    prefix = f"releases/bot/v{version}"
    asset["key"] = f"{prefix}/{asset.pop('path')}"
    manifest["checksums"]["key"] = f"{prefix}/SHA256SUMS"
    manifest["verifiedAt"] = manifest["publishedAt"]
    payload = json.dumps(manifest).encode()
    (destination / "manifest.json").write_bytes(payload)
    entry = {
        key: manifest[key]
        for key in ("version", "releaseId", "revision", "tag", "publishedAt")
    }
    return {
        **entry,
        "manifestKey": f"{prefix}/manifest.json",
        "manifestSha256": hashlib.sha256(payload).hexdigest(),
    }


def smoke_candidate(
    temporary: Path, fixture: Path, frontend_dist: Path, env: dict[str, str], expected: str = CURRENT.candidate,
) -> dict:
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    project = subprocess.check_output(["git", "show", f"{revision}:pyproject.toml"], cwd=ROOT, text=True)
    version = tomllib.loads(project)["project"]["version"]
    if version != expected:
        raise RuntimeError(f"当前提交版本 {version} 与冒烟候选 {expected} 不一致。")
    # 候选必须使用发行流程的原始归档，不能用临时改写版本的样本替代。
    env["BOT_SMOKE_CANDIDATE_INDEX_SHA256"] = hashlib.sha256((frontend_dist / "index.html").read_bytes()).hexdigest()
    release = fixture_release(temporary, fixture, frontend_dist, expected, ROOT, revision, mark_index=False)
    archive = fixture / expected / f"bot-python-{expected}.tar.gz"
    with archive.open("rb") as bundle:
        print(f"候选制品 SHA256 {hashlib.file_digest(bundle, 'sha256').hexdigest()}", flush=True)
    return release


def write_broken_migration(directory: Path) -> None:
    previous = max(directory.glob("[0-9]*.py")).stem
    number = int(previous.split("_", 1)[0]) + 1
    (directory / f"{number:04d}_smoke_failure.py").write_text(
        textwrap.dedent(f"""\
        from django.db import migrations


        def modify_existing_record(apps, schema_editor):
            bot = apps.get_model("botcore", "TelegramBot")
            bot.objects.filter(name={RECORD!r}).update(name="Must be restored")


        def fail(apps, schema_editor):
            raise RuntimeError("Deliberate isolated smoke test failure")


        class Migration(migrations.Migration):
            atomic = False
            dependencies = [("botcore", {previous!r})]
            operations = [
                migrations.RunPython(modify_existing_record),
                migrations.RunPython(fail),
            ]
        """)
    )


def publish_index(fixture: Path, releases: list[dict]) -> None:
    stable = fixture / "stable"
    stable.mkdir(exist_ok=True)
    common = {"channel": "stable", "project": "bot", "schemaVersion": 1}
    (fixture / "versions.json").write_text(json.dumps({**common, "versions": releases}))
    latest = {
        **common,
        **releases[0],
        "immutable": True,
        "verificationSource": "heyue-release-storage",
    }
    pending = stable / "latest.pending"
    pending.write_text(json.dumps(latest))
    pending.replace(stable / "latest.json")


def wait_for_version(base: str, version: str) -> None:
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            with urlopen(f"{base}/deployment-health/", timeout=3) as response:
                status = json.load(response)
                if status.get("version") == version and status.get("status") == "ok":
                    return
        except (OSError, ValueError):
            pass
        time.sleep(1)
    raise RuntimeError(f"Docker did not report a healthy version {version}.")


def smoke(
    port: int, frontend_dist: Path, chrome: str, *, matrix: ReleaseMatrix = CURRENT, image: str = "",
) -> None:
    base = f"http://127.0.0.1:{port}"
    project = f"bot-release-smoke-{secrets.token_hex(6)}"
    env = {
        **{
            key: value for key, value in os.environ.items()
            if not key.startswith(("PRIVATE_NOTICE_", "TRON_", "REDIS_", "COMPOSE_", "BOT_SMOKE_"))
        },
        "BOT_HTTP_PORT": str(port),
        "BOT_INITIAL_VERSION": matrix.baseline,
        "BOT_ALLOW_MAINTENANCE_MIGRATIONS": "1",  # 历史大版本跨越多次不兼容改表。
        "BOT_RELEASE_URL": FIXTURE_SOURCE,
        "BOT_SECRET_KEY": secrets.token_urlsafe(48),
        "BOT_ALLOWED_HOSTS": "",
        "BOT_SMOKE_JOB_TIMEOUT_MS": str(JOB_TIMEOUT_SECONDS * 1000),
        "BOT_SMOKE_RECORD": RECORD,
        "BOT_SMOKE_CANDIDATE": matrix.candidate,
        "BOT_SMOKE_CANDIDATE_INDEX_SHA256": "",
        "CONFIG_ENCRYPTION_KEY": secrets.token_urlsafe(48),
        "DJANGO_SUPERUSER_USERNAME": "smoke-admin",
        "DJANGO_SUPERUSER_EMAIL": "smoke@example.invalid",
        "DJANGO_SUPERUSER_PASSWORD": secrets.token_urlsafe(24),
        "ENABLE_TELEGRAM_NETWORK": "0",
        "ENABLE_USDT_PRICE_NETWORK": "0",
        "ENABLE_PRICE_888_NETWORK": "0",
        "ENABLE_TELEGRAM_ACCOUNT_NETWORK": "0",
        "ENABLE_BARK_NETWORK": "0",
        "ENABLE_PRIVATE_NOTICE_NETWORK": "0",
        "ENABLE_TRON_NETWORK": "0",
        "ENABLE_AWS_LIGHTSAIL_NETWORK": "0",
        "DATABASE_URL": "",
        "REDIS_URL": "",
        "TRON_REDIS_URL": "",
        "TRONGRID_API_KEY": "",
        "BOT_SMOKE_CHROME": chrome,
    }
    run = partial(subprocess.run, cwd=ROOT, env=env, check=True)
    command = [
        "docker",
        "compose",
        "--env-file",
        "/dev/null",
        "-p",
        project,
        "-f",
        "compose.yml",
    ]
    with tempfile.TemporaryDirectory(prefix="bot-release-smoke-") as temporary_dir:
        temporary = Path(temporary_dir)
        served = temporary / "www"
        fixture = served / "api/downloads/bot"
        fixture.mkdir(parents=True)
        candidate = smoke_candidate(temporary, fixture, frontend_dist, env, matrix.candidate)
        baseline = tagged_release(temporary, fixture, frontend_dist, matrix.baseline)
        incompatible = [tagged_release(temporary, fixture, frontend_dist, version) for version in matrix.incompatible]
        synthetic = partial(candidate_release, temporary, fixture, frontend_dist, revision=candidate["revision"])
        compatible = synthetic(matrix.compatible)
        corrupt = synthetic(matrix.corrupt)
        broken = synthetic(matrix.broken, broken_migration=True)
        for release in (baseline, *incompatible, candidate, compatible, corrupt, broken):
            print(f"本地制品 {release['version']} revision={release['revision']}", flush=True)
        corrupted_bundle = fixture / matrix.corrupt / f"bot-python-{matrix.corrupt}.tar.gz"
        corrupted_bundle.write_bytes(b"invalid fixture")
        releases = [candidate, baseline, *incompatible]
        publish_index(fixture, releases)
        override = temporary / "fixture.json"
        override.write_text(
            json.dumps(
                {
                    "services": {
                        "fixture": {
                            "image": "python:3.12-slim",
                            "command": [
                                "python",
                                "-m",
                                "http.server",
                                "2000",
                                "--directory",
                                "/www",
                            ],
                            "volumes": [f"{served}:/www:ro"],
                            "healthcheck": {
                                "test": [
                                    "CMD", "python", "-c",
                                    "from urllib.request import urlopen; "
                                    "urlopen('http://127.0.0.1:2000/api/downloads/bot/versions.json', timeout=2).close()",
                                ],
                                "interval": "1s",
                                "timeout": "3s",
                                "retries": 10,
                            },
                        },
                        "bot": {
                            **({"image": image} if image else {}),
                            "depends_on": {"fixture": {"condition": "service_healthy"}},
                            # 演练中进程退出立即失败，避免自动重启掩盖启动故障。
                            "restart": "no",
                            "healthcheck": {"start_period": f"{START_PERIOD_SECONDS}s", "timeout": "10s"},
                        },
                    }
                }
            )
        )
        compose = [*command, "-f", str(override)]
        try:
            build = ["--no-build", "--pull", "never"] if image else ["--build"]
            run([*compose, "up", "-d", *build, "--wait", "--wait-timeout", str(START_PERIOD_SECONDS + 60), "bot"])
            wait_for_version(base, matrix.baseline)
            print(f"本地 Fuwu 制品 v{matrix.baseline} 已启动。", flush=True)
            manage = [*compose, "exec", "-T"]
            run(
                [
                    *manage,
                    "-e",
                    "DJANGO_SUPERUSER_USERNAME",
                    "-e",
                    "DJANGO_SUPERUSER_EMAIL",
                    "-e",
                    "DJANGO_SUPERUSER_PASSWORD",
                    "bot",
                    "python",
                    "-m",
                    "bot_deploy",
                    "manage",
                    "createsuperuser",
                    "--noinput",
                ],
            )
            shell = [*manage, "bot", "python", "-m", "bot_deploy", "manage", "shell", "-v0", "-c"]
            if matrix.baseline_compatible:
                # 从旧版升级前停用演练库的外部业务。仅运行本地申请审批和合成回执验证。
                run([*shell, textwrap.dedent("""\
                    from botcore.models import ModuleSwitch
                    for key in ("telegram", "accounts", "tron", "bark", "private_notices", "price_888", "usdt_price"):
                        ModuleSwitch.objects.update_or_create(key=key, defaults={"enabled": False})
                """)])
            receipt_ids = run(
                [*shell, textwrap.dedent(f"""\
                    from botcore.commerce.models import ShopAccount
                    from botcore.commerce.recharges import ShopRechargeRequest
                    from botcore.models import (
                        TelegramBot, TelegramBotButton, TelegramBotGroup, TelegramBotUser, TelegramGroup,
                        TelegramGroupMember, TelegramUser, TronTransferEvent,
                    )
                    from botcore.tron.addresses import hex_to_address

                    bot = TelegramBot.objects.create(name={RECORD!r}, enabled=False, telegram_id=10001)
                    user = TelegramUser.objects.create(telegram_id=20002, first_name="升级用户")
                    TelegramBotUser.objects.create(
                        bot=bot, user=user, first_name=user.first_name, message_count=8,
                        private_seen=True, keyboard_digest="legacy",
                    )
                    TelegramBotButton.objects.create(bot=bot, placement="keyboard", module="profile", text="个人中心")
                    TelegramBotButton.objects.create(bot=bot, text="实时 U 价", placement="inline", module="usdt_price")
                    # 升级后仍应保留全局和单机器人计数的差异。
                    group = TelegramGroup.objects.create(
                        telegram_id=-30003, group_type="group", title="升级测试群", message_count=4,
                    )
                    TelegramGroupMember.objects.create(bot=bot, group=group, user=user, message_count=3)
                    TelegramBotGroup.objects.create(
                        bot=bot, group=group, title=group.title, group_type=group.group_type, message_count=3,
                    )
                    account = ShopAccount.objects.create(bot=bot, telegram_bot_id=10001, user=user)
                    tx_id = "ab" * 32
                    address = hex_to_address("41" + "00" * 19 + "01")
                    recharge = ShopRechargeRequest.objects.create(account=account, tx_id=tx_id, receiving_address=address)
                    # 旧库由 0034 迁移生成单号。在已应用 0034 的基线上模拟同结构的历史申请。
                    if hasattr(recharge, "order_number"):
                        recharge.order_number = "RCL" + str(recharge.pk)
                        recharge.save(update_fields=["order_number"])
                    TronTransferEvent.objects.create(
                        tx_id=tx_id, event_index=4, block_number=100, currency="TRX",
                        from_address=hex_to_address("41" + "00" * 20), to_address=address,
                        amount_sun={RECEIPT_AMOUNT_SUN},
                    )
                    print(bot.pk, recharge.pk)
                """)], capture_output=True, text=True,
            ).stdout.split()
            if len(receipt_ids) != 2 or not all(value.isdecimal() and int(value) > 0 for value in receipt_ids):
                raise RuntimeError("未能读取升级前的机器人和充值申请编号。")
            # 按旧申请主键核对升级后的历史订单。
            env["BOT_SMOKE_REVIEW_BOT"] = receipt_ids[0]
            env["BOT_SMOKE_REVIEW_ORDER"] = f"RCL{receipt_ids[1]}"
            browser = [
                "node",
                str(Path(__file__).with_name("docker_smoke_browser.mjs")),
                base,
            ]

            def run_browser(original: str, target: str, scenario: str) -> None:
                run([*browser, original, target, scenario], timeout=browser_timeout(scenario))

            run_browser(matrix.baseline, matrix.candidate, "upgrade")
            run([*shell, textwrap.dedent("""\
                from datetime import timedelta

                from django.utils import timezone
                from botcore.commerce.auto_recharge import credit_confirmed_recharge
                from botcore.commerce.models import ShopLedgerEntry
                from botcore.commerce.recharges import ShopRechargeRequest, confirm_recharge
                from botcore.models import TelegramBotUser, TelegramUser
                from botcore.tron.addresses import hex_to_address
                from botcore.tron.confirmed_receipts import ConfirmedReceipt

                legacy = ShopRechargeRequest.objects.get()
                assert legacy.order_number == f"RCL{legacy.pk}" and not legacy.is_automatic
                assert legacy.status == ShopRechargeRequest.Status.CREDITED
                assert legacy.reviewed_by.is_superuser and legacy.reviewed_by.is_staff and legacy.reviewed_at
                assert confirm_recharge(legacy.pk, event_index=4, reviewed_by=legacy.reviewed_by, verified=True) == legacy
                entry = ShopLedgerEntry.objects.get()
                assert entry.kind == "recharge" and entry.account_id == legacy.account_id
                assert entry.reference == f"tron:{legacy.tx_id}:4" and entry.amount_sun == legacy.amount_sun
                print("历史申请复核", legacy.order_number, legacy.status, entry.kind, entry.amount_sun, "单笔流水")
                # 隔离账本用合成固化凭证验证新订单、余额和待发通知可以一起跨版本保留。
                order = legacy.account.recharges.create(
                    receiving_address=legacy.receiving_address, currency="TRX",
                    requested_amount_sun=1_000_000, expected_amount_sun=1_000_100,
                    expires_at=timezone.now() + timedelta(minutes=30),
                )
                receipt = ConfirmedReceipt(
                    tx_id="cd" * 32, event_index=0, block_number=101, block_timestamp=timezone.now(),
                    currency=order.currency, contract_address="", from_address=hex_to_address("41" + "00" * 20),
                    to_address=order.receiving_address, amount_sun=order.expected_amount_sun,
                )
                first = credit_confirmed_recharge(receipt)
                replay = credit_confirmed_recharge(receipt)
                assert first == order and replay is None

                old = TelegramBotUser.objects.get(user__telegram_id=20002)
                assert old.private_seen and old.message_count == 8
                assert old.first_name == "升级用户" and old.keyboard_digest == "legacy"
                directory = old.bot.groups.get(group__telegram_id=-30003)
                assert directory.title == "升级测试群" and directory.message_count == 3
                assert directory.group.message_count == 4
                button = old.bot.buttons.get(placement="keyboard", module="profile")
                assert button.text == "个人中心" and button.callback_text == "" and button.submenu == {}
                button.callback_text = "欢迎查看个人中心"
                button.submenu = {"home": {"text": "钱包", "row": 1, "position": 1, "enabled": True}}
                button.full_clean()
                button.save()
                shortcut = old.bot.buttons.create(
                    parent=button, placement="keyboard", module="tron_resource",
                    text="资源监听", callback_text="请选择地址",
                )
                shortcut.full_clean()
                monitor = old.bot.buttons.create(
                    row=2, module="tron_monitor", text="地址监控",
                    submenu={"price_888.rate": {"text": "美元汇率", "row": 1, "position": 2, "enabled": False}},
                )
                monitor.full_clean()
                mine = old.bot.buttons.create(parent=monitor, module="price_888_mine", text="我的监控")
                mine.full_clean()
                old.bot.price_888_watches.create(
                    telegram_bot_id=old.bot.telegram_id, user=old.user, no_four=True,
                    currency="USD", threshold="3123.45", triggered=True,
                )
                assert old.bot.buttons.get(placement="inline", module="usdt_price").text == "实时 U 价"
                old.keyboard_digest = "a" * 64
                old.save(update_fields=["keyboard_digest"])
                user = TelegramUser.objects.create(telegram_id=20003)
                new = TelegramBotUser.objects.create(bot=old.bot, user=user)
                assert not new.private_seen
            """)])
            # 基线与候选同迁移图时，先验证正式旧版回退与再次升级，再验证合成版本。
            if matrix.baseline_compatible:
                run_browser(matrix.candidate, matrix.baseline, "rollback-retry")
            releases.insert(0, compatible)
            publish_index(fixture, releases)
            run_browser(matrix.candidate, matrix.compatible, "switch")
            rejected = matrix.incompatible if matrix.baseline_compatible else (matrix.baseline, *matrix.incompatible)
            for target in rejected:
                run_browser(matrix.candidate, target, "incompatible")
            publish_index(fixture, [corrupt, *releases])
            run_browser(matrix.candidate, matrix.corrupt, "corrupt")
            publish_index(fixture, [broken, *releases])
            run_browser(matrix.candidate, matrix.broken, "migration")
            run([*shell, textwrap.dedent(f"""\
                from decimal import Decimal

                from botcore.commerce.models import ShopLedgerEntry
                from botcore.commerce.recharges import ShopRechargeRequest
                from botcore.models import TelegramBotUser

                legacy = ShopRechargeRequest.objects.get(tx_id="ab" * 32)
                assert legacy.order_number == "RCL" + str(legacy.pk) and not legacy.is_automatic
                assert legacy.status == ShopRechargeRequest.Status.CREDITED
                order = ShopRechargeRequest.objects.get(tx_id="cd" * 32)
                assert order.status == ShopRechargeRequest.Status.CREDITED and order.is_automatic
                assert order.account_id == legacy.account_id
                assert order.expected_amount_sun == order.amount_sun == 1_000_100
                assert order.account.trx_balance_sun == order.notification.balance_sun == {RECEIPT_AMOUNT_SUN} + 1_000_100
                assert order.notification.status == "pending" and order.notification.attempts == 0
                assert ShopLedgerEntry.objects.count() == 2
                old = TelegramBotUser.objects.get(user__telegram_id=20002)
                assert old.private_seen and old.message_count == 8
                assert not TelegramBotUser.objects.get(user__telegram_id=20003).private_seen
                assert old.first_name == "升级用户" and old.keyboard_digest == "a" * 64
                directory = old.bot.groups.get(group__telegram_id=-30003)
                assert directory.title == "升级测试群" and directory.message_count == 3
                button = old.bot.buttons.get(placement="keyboard", module="profile")
                assert button.callback_text == "欢迎查看个人中心"
                assert button.submenu == {{"home": {{"text": "钱包", "row": 1, "position": 1, "enabled": True}}}}
                shortcut = old.bot.buttons.get(parent=button, placement="keyboard", module="tron_resource")
                assert shortcut.enabled and shortcut.text == "资源监听" and shortcut.callback_text == "请选择地址"
                monitor = old.bot.buttons.get(module="tron_monitor")
                assert monitor.submenu == {{"price_888.rate": {{"text": "美元汇率", "row": 1, "position": 2, "enabled": False}}}}
                assert old.bot.buttons.get(parent=monitor, module="price_888_mine").text == "我的监控"
                watch = old.bot.price_888_watches.get(
                    telegram_bot_id=old.bot.telegram_id, user=old.user, no_four=True, currency="USD",
                )
                assert watch.enabled and watch.triggered and watch.threshold == Decimal("3123.45")
                price = old.bot.buttons.get(placement="inline", module="usdt_price")
                assert price.text == "实时 U 价" and price.enabled
                print("回退和故障恢复后，+888 按钮、三级预设与订阅、资源监听子按钮、U 价按钮、私聊标记、键盘配置和分机器人目录保留，旧申请和自动订单各入账一次，待发通知保留。")
            """)])
        except (OSError, RuntimeError, subprocess.SubprocessError):
            run([*compose, "logs", "--tail", "100", "bot"], check=False)
            raise
        finally:
            remove_images = [] if image else ["--rmi", "local"]
            run([*compose, "down", "--volumes", "--remove-orphans", *remove_images])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True, type=int, choices=range(2000, 2021))
    parser.add_argument(
        "--frontend-dist", type=Path, default=ROOT / "frontend/apps/web-antd/dist"
    )
    parser.add_argument(
        "--chrome",
        default="",
        help="Chrome path when Playwright Chromium is unavailable",
    )
    parser.add_argument("--image", default="", help="复用预先构建的本地托管镜像，禁止拉取和删除镜像。")
    args = parser.parse_args()
    smoke(args.port, args.frontend_dist.resolve(), args.chrome, image=args.image)


if __name__ == "__main__":
    main()
