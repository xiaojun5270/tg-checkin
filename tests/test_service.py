import asyncio
import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import httpx
from fastapi.testclient import TestClient
from telethon import errors, types

from tg_checkin.app import create_app, ios_bot
from tg_checkin.config import Settings, proxy_settings
from tg_checkin.models import BotInput
from tg_checkin.service import Service, due, notification_bot_label
from tg_checkin.store import Store
from tg_checkin.telegram import LoginProblem, LoginRateLimit, Telegram, evaluate, run_commands


class StoreTests(unittest.TestCase):
    def test_restart_and_uncertain_deduplication(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.sqlite3"
            store = Store(path)
            bot = store.save_bot(BotInput(username="checkin_bot"))
            other = store.save_bot(BotInput(username="other_bot"))
            day = "2026-12-05"
            sent = store.enqueue(bot, "manual", day)
            unsent = store.enqueue(other, "scheduled", day)
            self.assertEqual(store.enqueue(bot, "manual", day), sent)
            self.assertTrue(store.start(sent))
            self.assertTrue(store.start(unsent))
            store.mark_outbound(sent)
            store.db.close()

            store = Store(path)
            try:
                self.assertEqual(store.get_job(sent)["state"], "uncertain")
                self.assertEqual(store.get_job(unsent)["state"], "queued")
                self.assertIsNone(store.enqueue(bot, "scheduled", day))
                self.assertIsNone(store.enqueue(bot, "manual", day))
                self.assertIsNotNone(store.enqueue(bot, "manual", day, allow_uncertain=True))
                store.finish(unsent, "success", {}, "2026-12-06")
                self.assertIsNone(store.enqueue(other, "scheduled", "2026-12-06"))
            finally:
                store.db.close()

    def test_migration_and_weekday(self):
        bot = ios_bot({
            "username": "https://t.me/ExampleBot", "command": " /start ",
            "additionalCommands": ["/checkin", "/start"],
            "scheduleEnabled": True, "scheduleMinute": 480, "weekdays": [1, 2],
        }).model_dump()
        self.assertEqual(bot["username"], "examplebot")
        self.assertEqual(bot["commands"], ["/start", "/checkin"])
        self.assertEqual(bot["weekdays"], [1, 7])
        self.assertFalse(due(bot, datetime(2026, 12, 6, 7, 59)))
        self.assertTrue(due(bot, datetime(2026, 12, 6, 8)))
        self.assertFalse(due(bot, datetime(2026, 12, 5, 8)))

    def test_proxy_format(self):
        proxy = proxy_settings("http://192.168.9.2:3040")
        self.assertEqual((proxy["proxy_type"], proxy["addr"], proxy["port"]), ("http", "192.168.9.2", 3040))
        self.assertEqual(proxy_settings("socks5://user:p%40ss@proxy:1080")["password"], "p@ss")
        self.assertIsNone(proxy_settings(""))
        with self.assertRaises(ValueError):
            proxy_settings("http://proxy:3040/route")


class FakeTelegram:
    def __init__(self, _settings):
        self.account = {"id": 1}
        self.client = SimpleNamespace(session=SimpleNamespace(auth_key=None), disconnect=self.disconnect)
        self.active = 0
        self.peak_active = 0

    async def disconnect(self):
        pass

    async def checkin(self, config, on_outbound):
        on_outbound()
        self.active += 1
        self.peak_active = max(self.active, self.peak_active)
        try:
            await asyncio.sleep(0.025)
            return "success", {"replies": [{"command": config["commands"][0], "response": "ok"}]}
        finally:
            self.active -= 1


class APITests(unittest.TestCase):
    def test_manual_checkin_can_retry_existing_timeouts(self):
        token = "test-only-token"
        headers = {"Authorization": f"Bearer {token}"}
        day = "2026-12-05"
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(token, 1, "0" * 32, Path(directory), ZoneInfo("Asia/Shanghai"))
            store = Store(settings.data_dir / "checkin.sqlite3")
            try:
                previous = {}
                for username, message in (
                    ("reply_timeout_bot", "命令可能已发送，等待 Telegram 回复超时"),
                    ("quiz_timeout_bot", "答题结果待确认，请在 Telegram 中核对"),
                    ("manual_answer_bot", "请在 Telegram 中手动完成签到答题"),
                ):
                    bot = store.save_bot(BotInput(username=username))
                    job = store.enqueue(bot, "manual", day)
                    store.finish(job, "uncertain", {"message": message}, day)
                    self.assertIsNone(store.enqueue(bot, "scheduled", day))
                    previous[username] = (bot["id"], job)
            finally:
                store.db.close()

            with patch.object(Service, "day", return_value=day):
                with TestClient(create_app(settings, FakeTelegram)) as api:
                    single_id, old_single = previous["reply_timeout_bot"]
                    retry = api.post(f"/api/v1/bots/{single_id}/run", headers=headers)
                    self.assertEqual(retry.status_code, 202, retry.text)
                    self.assertNotEqual(retry.json()["job_id"], old_single)

                    quiz_id, old_quiz = previous["quiz_timeout_bot"]
                    manual_id, _ = previous["manual_answer_bot"]
                    batch = api.post("/api/v1/bots/run-all", headers=headers)
                    self.assertEqual(batch.status_code, 202, batch.text)
                    jobs = {job["bot_id"]: job["job_id"] for job in batch.json()["jobs"]}
                    self.assertIn(quiz_id, jobs)
                    self.assertNotEqual(jobs[quiz_id], old_quiz)
                    self.assertEqual(batch.json()["pending_confirmation"], [manual_id])
                    old = api.get(f"/api/v1/jobs/{old_quiz}", headers=headers).json()
                    self.assertEqual(old["state"], "uncertain")

    def test_discovered_avatar_does_not_require_a_saved_bot(self):
        token = "test-only-token"
        headers = {"Authorization": f"Bearer {token}"}
        avatar_id = 9223372036854775801
        path = f"/api/v1/telegram/bots/201/avatar/{avatar_id}"
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(token, 1, "0" * 32, Path(directory), ZoneInfo("Asia/Shanghai"))
            with TestClient(create_app(settings, FakeTelegram)) as api:
                telegram = api.app.state.service.telegram
                telegram.discovered_avatar = AsyncMock(side_effect=[b"test jpeg", None])
                telegram.discover = AsyncMock(return_value=[
                    {"peer_id": 201, "avatar_id": avatar_id}, {"peer_id": 202},
                ])
                candidates = api.get("/api/v1/telegram/bots", headers=headers).json()
                self.assertEqual(candidates[0]["avatar_path"], path)
                self.assertNotIn("avatar_path", candidates[1])
                self.assertEqual(api.get(path).status_code, 401)
                self.assertEqual(api.get("/api/v1/bots", headers=headers).json(), [])
                image = api.get(path, headers=headers)
                self.assertEqual(image.status_code, 200)
                self.assertEqual(image.headers["content-type"], "image/jpeg")
                self.assertEqual(image.content, b"test jpeg")
                telegram.discovered_avatar.assert_awaited_once_with(201, avatar_id)
                self.assertEqual(api.get(path, headers=headers).status_code, 404)

    def test_chinese_panel_and_build_version(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings("test-only-token", 1, "0" * 32, Path(directory), ZoneInfo("Asia/Shanghai"))
            with patch.dict("os.environ", {"TG_BUILD_REVISION": "c7eaa2c"}):
                with TestClient(create_app(settings, FakeTelegram)) as api:
                    page = api.get("/")
                    self.assertEqual(page.status_code, 200)
                    self.assertIn('lang="zh-CN"', page.text)
                    self.assertIn("发送验证码", page.text)
                    self.assertIn("自动识别 Bot", page.text)
                    self.assertEqual(api.get("/panel/panel.js").status_code, 200)
                    self.assertEqual(api.get("/panel/panel.css").status_code, 200)
                    self.assertEqual(api.get("/panel/logo.png").headers["content-type"], "image/png")
                    self.assertEqual(api.get("/docs", follow_redirects=False).headers["location"], "/")
                    self.assertIn("Swagger UI", api.get("/api-docs").text)
                    version = api.get("/version")
                    self.assertEqual(version.json(), {"version": "0.2.8", "revision": "c7eaa2c"})
                    self.assertEqual(version.headers["cache-control"], "no-store")

    def test_auth_and_queue(self):
        token = "test-token-for-local-integration-only"
        headers = {"Authorization": f"Bearer {token}"}
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(token, 1, "0" * 32, Path(directory), ZoneInfo("Asia/Shanghai"))
            with TestClient(create_app(settings, FakeTelegram)) as api:
                self.assertEqual(api.get("/health").status_code, 200)
                self.assertEqual(api.get("/api/v1/bots").status_code, 401)
                for username in ("checkin_bot", "other_bot"):
                    created = api.post("/api/v1/bots", headers=headers, json={"username": username})
                    self.assertEqual(created.status_code, 201, created.text)
                result = api.post("/api/v1/bots/run-all", headers=headers)
                self.assertEqual(result.status_code, 202, result.text)
                jobs = result.json()["jobs"]
                self.assertEqual(len(jobs), 2)
                for job in jobs:
                    for _ in range(100):
                        reply = api.get(f"/api/v1/jobs/{job['job_id']}", headers=headers).json()
                        if reply["state"] == "success":
                            break
                        time.sleep(0.01)
                    self.assertEqual(reply["state"], "success", reply)
                    self.assertNotIn("config", reply)
                self.assertEqual(api.app.state.service.telegram.peak_active, 2)
                invalid = api.post("/api/v1/telegram/login/password", headers=headers, json={
                    "challenge": "", "password": "must-not-be-returned",
                })
                self.assertEqual(invalid.status_code, 422)
                self.assertNotIn("must-not-be-returned", invalid.text)


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    def test_notification_bot_label_prefers_display_name(self):
        cases = [
            ({"username": "madowchat_bot", "config": json.dumps({"name": "madowbot"})}, "madowbot"),
            ({"username": "zzmeb_bot", "config": json.dumps({"name": "  娘口三三  "})}, "娘口三三"),
            ({"username": "madowchat_bot", "config": json.dumps({"name": ""})}, "madowchat_bot"),
            ({"username": "madowchat_bot", "config": json.dumps({"name": "   "})}, "madowchat_bot"),
            ({"username": "@fallback_bot", "config": "invalid-json"}, "fallback_bot"),
        ]
        for job, expected in cases:
            with self.subTest(job=job):
                self.assertEqual(notification_bot_label(job), expected)

    async def test_successful_checkin_forwards_through_harvest(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(
                "test-only-token", 1, "0" * 32, Path(directory), ZoneInfo("Asia/Shanghai"),
                harvest_url="https://harvest.test", harvest_username="test-account", harvest_password="test-password",
            )
            store = Store(settings.data_dir / "jobs.sqlite3")
            try:
                service = Service(settings, store, FakeTelegram(settings))
                bot = store.save_bot(BotInput(name="madowchat", username="madowchat_bot"))
                job_id = store.enqueue(bot, "manual", service.day())
                login_attempts = []
                notification_attempts = []

                def harvest(request):
                    if request.url.path == "/api/token/pair":
                        login_attempts.append(request.method)
                        return httpx.Response(200, json={"data": {"access": f"test-access-{len(login_attempts)}"}})
                    self.assertEqual(request.url.path, "/api/option/test")
                    self.assertEqual(request.url.params["push_type"], "wechat_work_push")
                    self.assertEqual(request.url.params["title"], "madowchat 签到成功")
                    notification_attempts.append(request.headers["authorization"])
                    if request.headers["authorization"] == "Bearer test-access-1":
                        return httpx.Response(401)
                    return httpx.Response(200, json={"code": 0, "succeed": True})

                async_client = httpx.AsyncClient
                with patch("tg_checkin.service.httpx.AsyncClient", side_effect=lambda **kwargs:
                           async_client(transport=httpx.MockTransport(harvest), **kwargs)):
                    await service.execute(store.pending_jobs(1)[0])
                self.assertEqual(login_attempts, ["POST", "POST"])
                self.assertEqual(notification_attempts, ["Bearer test-access-1", "Bearer test-access-2"])
                record = store.get_job(job_id)
                self.assertEqual(record["state"], "success")
                self.assertEqual(record["result"]["notification_status"], "sent")
            finally:
                store.db.close()

    async def test_successful_checkin_forwards_through_webhook(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(
                "test-only-token", 1, "0" * 32, Path(directory), ZoneInfo("Asia/Shanghai"),
                wecom_webhook="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
            )
            store = Store(settings.data_dir / "jobs.sqlite3")
            try:
                service = Service(settings, store, FakeTelegram(settings))
                bot = store.save_bot(BotInput(name="娘口三三", username="zzmeb_bot"))
                job_id = store.enqueue(bot, "manual", service.day())
                payloads = []

                def webhook(request):
                    payloads.append(json.loads(request.content))
                    return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})

                async_client = httpx.AsyncClient
                with patch("tg_checkin.service.httpx.AsyncClient", side_effect=lambda **kwargs:
                           async_client(transport=httpx.MockTransport(webhook), **kwargs)):
                    await service.execute(store.pending_jobs(1)[0])
                self.assertEqual(len(payloads), 1)
                self.assertEqual(payloads[0]["text"]["content"], "娘口三三 签到成功\nok")
                record = store.get_job(job_id)
                self.assertEqual(record["result"]["notification_status"], "sent")
            finally:
                store.db.close()


class LoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.telegram = Telegram(Settings(
            "test-only-token", 1, "0" * 32, Path(directory.name), ZoneInfo("Asia/Shanghai")
        ))
        self.client = self.telegram.client
        self.addAsyncCleanup(self.client.disconnect)
        self.telegram.connect = AsyncMock()
        self.client.is_user_authorized = AsyncMock(return_value=False)
        self.client.session.set_dc(2, "127.0.0.1", 443)

    async def test_login_request_retries_after_dc_migration(self):
        async def switch_dc(dc):
            self.client.session.set_dc(dc, "127.0.0.1", 443)

        self.client._switch_dc = AsyncMock(side_effect=switch_dc)
        migrated = errors.PhoneMigrateError(request=None, capture=3)
        sent = types.auth.SentCode(type=types.auth.SentCodeTypeApp(length=5), phone_code_hash="mock-hash")
        self.client._sender.send = AsyncMock(side_effect=[migrated, sent])

        reply = await self.telegram.login_start("+8600000000000")

        self.assertEqual(reply["state"], "code_required")
        self.assertIn("官方会话", reply["code_hint"])
        self.assertEqual(self.client._sender.send.await_count, 2)
        self.client._switch_dc.assert_awaited_once_with(3)
        self.assertEqual(self.telegram.challenge.code_hash, "mock-hash")

    async def test_login_payment_requirement_is_reported(self):
        response = types.auth.SentCodePaymentRequired(
            store_product="test", phone_code_hash="mock-hash", support_email_address="",
            support_email_subject="", currency="USD", amount=1,
        )
        self.client._sender.send = AsyncMock(return_value=response)
        with self.assertRaisesRegex(LoginProblem, "官方客户端"):
            await self.telegram.login_start("+8600000000000")
        self.assertIsNone(self.telegram.challenge)

    async def test_telegram_wait_prevents_another_code_request(self):
        self.client._sender.send = AsyncMock(side_effect=errors.FloodWaitError(request=None, capture=120))
        for _ in range(2):
            with self.assertRaises(LoginRateLimit) as error:
                await self.telegram.login_start("+8600000000000")
            self.assertGreater(error.exception.retry_after, 0)
            self.assertLessEqual(error.exception.retry_after, 120)
        self.assertEqual(self.client._sender.send.await_count, 1)


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_discovers_older_archived_bots_and_active_usernames(self):
        class Client:
            async def iter_dialogs(self, *, limit, folder):
                dialogs = [
                    SimpleNamespace(entity=types.User(id=i), name="联系人")
                    for i in range(1, 201)
                ]
                dialogs.extend([
                    SimpleNamespace(
                        entity=types.User(
                            id=201, bot=True, username="older_bot", photo=types.UserProfilePhoto(7001, 1)
                        ),
                        name="较早的 Bot",
                    ),
                    SimpleNamespace(
                        entity=types.User(id=202, bot=True, usernames=[
                            types.Username("inactive_alias", active=False),
                            types.Username("archived_bot", active=True),
                        ]),
                        name="归档 Bot",
                    ),
                ])
                if folder == 0:
                    dialogs = dialogs[:-1]
                for dialog in dialogs[:limit]:
                    yield dialog

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        telegram = Telegram(Settings(
            "test-only-token", 1, "0" * 32, Path(directory.name), ZoneInfo("Asia/Shanghai")
        ))
        self.addAsyncCleanup(telegram.client.disconnect)
        client = Client()
        client.download_profile_photo = AsyncMock(return_value=b"small photo")
        telegram.account = {"id": 42}
        telegram.require_client = AsyncMock(return_value=client)
        bots = await telegram.discover()

        self.assertEqual(bots, [
            {"username": "older_bot", "name": "较早的 Bot", "peer_id": 201, "avatar_id": 7001},
            {"username": "archived_bot", "name": "归档 Bot", "peer_id": 202},
        ])
        self.assertIsNone(await telegram.discovered_avatar(202, 7001))
        self.assertIsNone(await telegram.discovered_avatar(201, 9999))
        client.download_profile_photo.assert_not_awaited()
        self.assertEqual(await telegram.discovered_avatar(201, 7001), b"small photo")
        user, = client.download_profile_photo.await_args.args
        self.assertEqual(user.id, 201)
        self.assertEqual(client.download_profile_photo.await_args.kwargs, {"file": bytes, "download_big": False})


class ReplyTests(unittest.IsolatedAsyncioTestCase):
    async def test_answers_sign_in_quiz_directly_or_after_panel(self):
        for open_panel in (False, True):
            with self.subTest(open_panel=open_panel):
                client = SimpleNamespace()
                presses = []
                question = "🧮 签到验证\n\n９ ＋ １ ＝ ？\n\n请选择正确答案，答对后完成签到。"

                async def update(text, buttons=None):
                    await client.receive(SimpleNamespace(message=SimpleNamespace(
                        id=2, edit_date=None, raw_text=text, reply_markup=None, buttons=buttons,
                    )))

                def button(label, action):
                    async def click():
                        presses.append(label)
                        return await action()

                    return SimpleNamespace(
                        text=label, button=types.KeyboardButtonCallback(label, label.encode()), click=click,
                    )

                async def confirm():
                    if open_panel:
                        return SimpleNamespace(message="回答正确，签到成功")
                    await update("回答正确")
                    await update("签到成功")

                async def show_question():
                    await update(question, [[button(label, confirm) for label in ("0", "3", "1", "10")]])

                async def send_message(*_args, **_kwargs):
                    if open_panel:
                        await update("请选择操作", [[button("签到", show_question)]])
                    else:
                        await show_question()
                    return SimpleNamespace(id=1)

                client.add_event_handler = lambda handler, _event: setattr(client, "receive", handler)
                client.remove_event_handler = lambda _handler: None
                client.send_message = send_message
                config = BotInput(username="checkin_bot").model_dump()
                state, result = await run_commands(client, object(), config, lambda: None)

                self.assertEqual(state, "success")
                self.assertEqual(presses, ["签到", "10"] if open_panel else ["10"])
                self.assertIn("签到成功", result["replies"][0]["response"])

    async def test_quiz_does_not_guess_or_resubmit(self):
        for labels, enabled, expected_clicks in [
            (["0", "1"], True, 0),
            (["10", "１０"], True, 0),
            (["10"], False, 0),
            (["10"], True, 1),
        ]:
            with self.subTest(labels=labels, enabled=enabled):
                client = SimpleNamespace()
                click = AsyncMock(side_effect=TimeoutError)
                question = "签到验证\n9 + 1 = ?\n请选择正确答案"

                async def send_message(*_args, **_kwargs):
                    await client.receive(SimpleNamespace(message=SimpleNamespace(
                        id=2, raw_text=question, buttons=[[
                            SimpleNamespace(
                                text=label, button=types.KeyboardButtonCallback(label, b"choice"), click=click,
                            ) for label in labels
                        ]],
                    )))
                    return SimpleNamespace(id=1)

                client.add_event_handler = lambda handler, _event: setattr(client, "receive", handler)
                client.remove_event_handler = lambda _handler: None
                client.send_message = AsyncMock(side_effect=send_message)
                config = BotInput(username="checkin_bot", press_panel=enabled, commands=["/start", "/checkin"]).model_dump()
                state, result = await run_commands(client, object(), config, lambda: None)

                self.assertEqual(state, "uncertain")
                self.assertIn("Telegram", result["message"])
                self.assertEqual(result["replies"][0]["response"], question)
                self.assertEqual(click.await_count, expected_clicks)
                client.send_message.assert_awaited_once()

    async def test_ready_reply_and_multiple_commands(self):
        sent = []

        class Client:
            def add_event_handler(self, function, _event):
                self.handler = function

            def remove_event_handler(self, _function):
                self.handler = None

            async def send_message(self, _entity, command, **_options):
                sent.append(command)
                message_id = len(sent) * 2
                await self.handler(SimpleNamespace(message=SimpleNamespace(
                    id=message_id + 1, raw_text="签到奖励 +1", buttons=None,
                )))
                return SimpleNamespace(id=message_id)

        config = BotInput(username="checkin_bot", commands=["/start", "/checkin"]).model_dump()
        outbound = []
        state, result = await run_commands(Client(), object(), config, lambda: outbound.append(True))
        self.assertEqual(state, "success")
        self.assertEqual(sent, config["commands"])
        self.assertEqual(len(result["replies"]), 2)
        self.assertEqual(len(outbound), 2)
        self.assertEqual(evaluate("签到失败", config), "failed")


if __name__ == "__main__":
    unittest.main()
