import asyncio
import json
import logging
from datetime import datetime

import httpx
from telethon import errors

from .config import Settings
from .store import Store
from .telegram import Telegram, TelegramUnavailable

logger = logging.getLogger(__name__)


def notification_bot_label(job: dict) -> str:
    raw_config = job.get("config")
    config = raw_config if isinstance(raw_config, dict) else {}
    if isinstance(raw_config, str) and raw_config:
        try:
            parsed = json.loads(raw_config)
            if isinstance(parsed, dict):
                config = parsed
        except ValueError:
            config = {}
    name = config.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return str(job.get("username") or config.get("username") or "").strip().lstrip("@")


def due(bot: dict, now: datetime) -> bool:
    return bool(
        bot["enabled"] and bot["schedule"] and now.isoweekday() in bot["weekdays"]
        and now.strftime("%H:%M") >= bot["schedule"]
    )


class Service:
    def __init__(self, settings: Settings, store: Store, telegram: Telegram):
        self.settings = settings
        self.store = store
        self.telegram = telegram
        self.wake = asyncio.Event()
        self.workers: set[asyncio.Task] = set()
        self.harvest_access = ""
        self.harvest_login_lock = asyncio.Lock()

    @property
    def wecom_channel(self) -> str | None:
        if self.settings.wecom_webhook:
            return "webhook"
        if self.settings.harvest_url:
            return "harvest"
        return None

    def day(self) -> str:
        return datetime.now(self.settings.timezone).date().isoformat()

    async def run(self):
        try:
            while True:
                self.wake.clear()
                await self.dispatch()
                try:
                    await asyncio.wait_for(self.wake.wait(), 15)
                except TimeoutError:
                    pass
        finally:
            remaining = list(self.workers)
            for worker in remaining:
                worker.cancel()
            if remaining:
                await asyncio.gather(*remaining, return_exceptions=True)

    async def dispatch(self):
        if self.telegram.account is None and self.telegram.client.session.auth_key is not None:
            try:
                await self.telegram.status()
            except TelegramUnavailable:
                return
        if self.telegram.account is None:
            return
        now = datetime.now(self.settings.timezone)
        day = now.date().isoformat()
        for bot in self.store.list_bots():
            if due(bot, now):
                self.store.enqueue(bot, "scheduled", day)
        available = self.settings.concurrency - len(self.workers)
        for job in self.store.pending_jobs(available):
            worker = asyncio.create_task(self.execute(job), name=f"checkin-{job['id']}")
            self.workers.add(worker)
            worker.add_done_callback(self.worker_done)

    def worker_done(self, task: asyncio.Task):
        self.workers.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("签到任务出错，错误类型 %s", type(task.exception()).__name__)
        self.wake.set()

    async def execute(self, job: dict):
        job_id = job["id"]
        if not self.store.start(job_id):
            return
        if job["trigger"] == "scheduled" and job["day"] != self.day():
            self.store.finish(job_id, "skipped", {"message": "定时任务已过期"})
            return
        outbound = False

        def mark_outbound():
            nonlocal outbound
            if not outbound:
                self.store.mark_outbound(job_id)
                outbound = True

        try:
            state, result = await self.telegram.checkin(json.loads(job["config"]), mark_outbound)
        except asyncio.CancelledError:
            # Startup recovery distinguishes unsent jobs from possibly sent jobs.
            raise
        except errors.FloodWaitError as error:
            state = "uncertain" if outbound else "failed"
            result = {"message": f"Telegram 要求等待 {error.seconds} 秒"}
        except (OSError, TimeoutError, errors.RPCError, TelegramUnavailable) as error:
            state = "uncertain" if outbound else "failed"
            result = {"message": f"Telegram 操作失败（{type(error).__name__}）"}
        except Exception as error:
            logger.error("签到任务 %s 出错，错误类型 %s", job_id, type(error).__name__)
            state = "uncertain" if outbound else "failed"
            result = {"message": "签到任务执行异常"}
        if state == "success":
            result["notification_status"] = "pending" if self.wecom_channel else "not_configured"
        self.store.finish(job_id, state, result, self.day())
        if state == "success" and self.wecom_channel:
            await self.notify_success(job, result)

    async def notify_success(self, job: dict, result: dict):
        lines = [f"{notification_bot_label(job)} 签到成功"]
        lines += [reply["response"] for reply in result.get("replies", [])]
        status, detail = await self.send_wecom(lines[0], "\n".join(lines[1:]) or "签到任务已成功完成")
        result["notification"] = status
        result["notification_status"] = status
        if detail:
            result["notification_detail"] = detail
            logger.warning("签到任务 %s 企业微信转发失败：%s", job["id"], detail)
        self.store.set_notification_result(job["id"], result)

    async def send_wecom(self, title: str, content: str) -> tuple[str, str | None]:
        channel = self.wecom_channel
        if not channel:
            return "not_configured", "请配置企业微信通知渠道"
        try:
            async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
                if channel == "webhook":
                    response = await client.post(self.settings.wecom_webhook, json={
                        "msgtype": "text", "text": {"content": f"{title}\n{content}"[:600]},
                    })
                    response.raise_for_status()
                    result = response.json()
                    if not isinstance(result, dict) or result.get("errcode") != 0:
                        code = result.get("errcode") if isinstance(result, dict) else None
                        detail = f"企业微信拒绝消息（错误码 {code}）" if type(code) is int else "企业微信响应无效"
                        return "failed", detail
                else:
                    await self.send_via_harvest(client, title, content[:600])
        except httpx.HTTPStatusError as error:
            return "failed", f"{'Harvest' if channel == 'harvest' else '企业微信'} 返回 HTTP {error.response.status_code}"
        except httpx.RequestError:
            return "failed", f"连接{' Harvest ' if channel == 'harvest' else '企业微信'}失败"
        except HarvestNotificationError as error:
            return "failed", str(error)
        except (ValueError, TypeError):
            return "failed", "通知接口响应格式无效"
        return "sent", None

    async def harvest_token(self, client: httpx.AsyncClient, rejected: str | None = None) -> str:
        async with self.harvest_login_lock:
            if self.harvest_access and self.harvest_access != rejected:
                return self.harvest_access
            response = await client.post(self.settings.harvest_url + "/api/token/pair", json={
                "username": self.settings.harvest_username,
                "password": self.settings.harvest_password,
            })
            response.raise_for_status()
            result = response.json()
            token = harvest_access_token(result)
            if harvest_rejected(result) or not token:
                raise HarvestNotificationError("Harvest 登录失败，请检查签到服务配置的 Harvest 账号")
            self.harvest_access = token
            return token

    async def send_via_harvest(self, client: httpx.AsyncClient, title: str, content: str):
        url = self.settings.harvest_url + "/api/option/test"
        params = {"title": title, "content": content, "push_type": "wechat_work_push"}
        token = await self.harvest_token(client)
        for attempt in range(2):
            response = await client.get(url, params=params, headers={"Authorization": f"Bearer {token}"})
            if response.status_code == 401 and attempt == 0:
                token = await self.harvest_token(client, rejected=token)
                continue
            response.raise_for_status()
            result = response.json()
            if attempt == 0 and isinstance(result, dict) and str(result.get("code")) == "401":
                token = await self.harvest_token(client, rejected=token)
                continue
            if not isinstance(result, dict) or harvest_rejected(result):
                raise HarvestNotificationError("Harvest 通知接口执行失败，请在 Harvest 检查企业微信渠道")
            return


class HarvestNotificationError(Exception):
    pass


def harvest_rejected(result: object) -> bool:
    return isinstance(result, dict) and (
        result.get("succeed") is False or result.get("code") not in (None, 0, "0")
    )


def harvest_access_token(result: object, depth: int = 0) -> str | None:
    if not isinstance(result, dict) or depth >= 6:
        return None
    for key in ("access", "access_token", "accessToken", "token"):
        token = result.get(key)
        if isinstance(token, str) and token:
            return token
    for key in ("data", "result", "token", "tokens"):
        token = harvest_access_token(result.get(key), depth + 1)
        if token:
            return token
    return None
