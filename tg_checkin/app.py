import asyncio
import os
import secrets
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from telethon import errors

from .config import Settings
from .models import BotInput, LoginCode, LoginPassword, LoginStart
from .service import Service
from .store import Store
from .telegram import LoginProblem, LoginRateLimit, Telegram, TelegramUnavailable


APP_VERSION = "0.2.7"
PANEL_DIR = Path(__file__).with_name("panel")


def create_app(settings: Settings | None = None, telegram_factory=Telegram) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configuration = settings or Settings.from_env()
        configuration.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        store = Store(configuration.data_dir / "checkin.sqlite3")
        try:
            telegram = telegram_factory(configuration)
            service = Service(configuration, store, telegram)
            app.state.service = service
            runner = asyncio.create_task(service.run(), name="telegram-scheduler")
            app.state.runner = runner
            try:
                yield
            finally:
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
                await telegram.client.disconnect()
        finally:
            store.db.close()

    app = FastAPI(
        title="Harvest TG 签到", version=APP_VERSION, lifespan=lifespan,
        docs_url="/api-docs", swagger_ui_oauth2_redirect_url="/api-docs/oauth2-redirect",
    )
    app.mount("/panel", StaticFiles(directory=PANEL_DIR), name="panel")
    scheme = HTTPBearer(auto_error=False)

    @app.get("/", include_in_schema=False)
    async def dashboard():
        return FileResponse(PANEL_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/docs", include_in_schema=False)
    async def old_panel_link():
        return RedirectResponse("/", status_code=302, headers={"Cache-Control": "no-store"})

    @app.get("/version")
    async def version():
        return JSONResponse(
            {"version": APP_VERSION, "revision": os.getenv("TG_BUILD_REVISION") or None},
            headers={"Cache-Control": "no-store"},
        )

    def service(request: Request) -> Service:
        return request.app.state.service

    def authorize(
        current: Annotated[Service, Depends(service)],
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(scheme)],
    ):
        if credentials is None or not secrets.compare_digest(
            credentials.credentials.encode("utf-8"), current.settings.token.encode("utf-8")
        ):
            raise HTTPException(401, "访问令牌无效", headers={"WWW-Authenticate": "Bearer"})

    def get_bot(current: Service, bot_id: int) -> dict:
        bot = current.store.get_bot(bot_id)
        if bot is None:
            raise HTTPException(404, "Bot 不存在")
        return bot

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, error):
        fields = [entry["loc"] for entry in error.errors()]
        return JSONResponse({"detail": "请求参数不正确", "fields": fields}, status_code=422)

    @app.exception_handler(LoginProblem)
    async def login_problem(_request, error):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(LoginRateLimit)
    async def login_rate_limit(_request, error):
        return JSONResponse(
            {"detail": str(error), "retry_after": error.retry_after},
            status_code=429, headers={"Retry-After": str(error.retry_after)},
        )

    @app.exception_handler(TelegramUnavailable)
    async def telegram_unavailable(_request, error):
        return JSONResponse({"detail": str(error)}, status_code=503)

    @app.exception_handler(errors.RPCError)
    async def telegram_error(_request, error):
        if isinstance(error, errors.FloodWaitError):
            return JSONResponse({"detail": "Telegram 请求频率受限"}, 429, {"Retry-After": str(error.seconds)})
        known = {
            "ApiIdInvalidError": "Telegram 拒绝了应用凭据，请检查 TG_API_ID 和 TG_API_HASH",
            "AuthRestartError": "Telegram 要求重新开始授权，请重新申请验证码",
            "PhoneCodeInvalidError": "验证码不正确",
            "PhoneCodeExpiredError": "验证码已过期，请重新发送",
            "PhoneNumberInvalidError": "手机号不正确",
            "PhoneNumberFloodError": "Telegram 暂时限制向此号码发送验证码。请等限制解除后再试。",
            "PhoneNumberBannedError": "Telegram 已封禁此号码",
            "PhoneNumberUnoccupiedError": "此手机号需要先在 Telegram 官方客户端注册",
            "PhoneMigrateError": "Telegram 数据中心切换未完成，请稍后重试",
            "NetworkMigrateError": "Telegram 数据中心切换未完成，请稍后重试",
            "UserMigrateError": "Telegram 数据中心切换未完成，请稍后重试",
            "PasswordHashInvalidError": "两步验证密码不正确",
            "SessionRevokedError": "Telegram 会话已失效",
        }
        return JSONResponse({"detail": known.get(type(error).__name__, "Telegram 拒绝了本次请求")}, 400)

    @app.exception_handler(TimeoutError)
    @app.exception_handler(OSError)
    async def connection_error(_request, _error):
        return JSONResponse({"detail": "Telegram 连接失败，请检查容器网络和代理"}, 503)

    @app.get("/health")
    async def health():
        if app.state.runner.done():
            raise HTTPException(503, "签到调度已停止")
        runner = app.state.service
        database = runner.store.db.execute("SELECT 1").fetchone()
        return {"status": "ok" if database else "error"}

    api = APIRouter(prefix="/api/v1", dependencies=[Depends(authorize)])
    Current = Annotated[Service, Depends(service)]

    @api.get("/notifications/wecom")
    async def wecom_status(current: Current):
        return {"channel": current.wecom_channel}

    @api.post("/notifications/wecom/test")
    async def test_wecom(current: Current):
        status, detail = await current.send_wecom("Harvest TG 签到", "企业微信通知测试")
        if status != "sent":
            raise HTTPException(409 if status == "not_configured" else 502, detail)
        return {"status": status}

    @api.get("/telegram/status")
    async def telegram_status(current: Current):
        result = await current.telegram.status()
        current.wake.set()
        return result

    @api.post("/telegram/login/start")
    async def login_start(payload: LoginStart, current: Current):
        result = await current.telegram.login_start(payload.phone)
        if result["state"] == "authorized":
            current.wake.set()
        return result

    @api.post("/telegram/login/code")
    async def login_code(payload: LoginCode, current: Current):
        result = await current.telegram.login_code(payload.challenge, payload.code)
        current.wake.set()
        return result

    @api.post("/telegram/login/password")
    async def login_password(payload: LoginPassword, current: Current):
        result = await current.telegram.login_password(payload.challenge, payload.password)
        current.wake.set()
        return result

    @api.get("/telegram/bots")
    async def discover(current: Current):
        bots = await current.telegram.discover()
        for bot in bots:
            if "avatar_id" in bot:
                bot["avatar_path"] = f"/api/v1/telegram/bots/{bot['peer_id']}/avatar/{bot['avatar_id']}"
        return bots

    @api.get("/telegram/bots/{peer_id}/avatar/{avatar_id}")
    async def discovered_avatar(peer_id: int, avatar_id: int, current: Current):
        photo = await current.telegram.discovered_avatar(peer_id, avatar_id)
        if not photo:
            raise HTTPException(404, "Bot 暂无头像")
        return Response(photo, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    @api.get("/bots")
    async def list_bots(current: Current):
        return current.store.list_bots()

    @api.post("/bots", status_code=201)
    async def create_bot(payload: BotInput, current: Current):
        try:
            result = current.store.save_bot(payload)
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Bot 已存在") from None
        current.wake.set()
        return result

    @api.post("/bots/import")
    async def import_bots(payload: Annotated[list[BotInput], Body(max_length=200)], current: Current):
        result = current.store.import_bots(payload)
        current.wake.set()
        return result

    @api.post("/bots/import/ios")
    async def import_ios_bots(payload: dict, current: Current):
        values = payload.get("bots")
        if not isinstance(values, list) or len(values) > 200:
            raise HTTPException(422, "需要提供最多 200 个 Bot 的 bots 数组")
        configs = []
        for index, item in enumerate(values):
            try:
                configs.append(ios_bot(item))
            except (KeyError, TypeError, ValueError, ValidationError):
                raise HTTPException(422, f"第 {index + 1} 条 Bot 配置格式不正确") from None
        result = current.store.import_bots(configs)
        current.wake.set()
        return result

    @api.put("/bots/{bot_id}")
    async def update_bot(bot_id: int, payload: BotInput, current: Current):
        get_bot(current, bot_id)
        if current.store.has_active_job(bot_id):
            raise HTTPException(409, "请等待当前签到任务完成")
        try:
            result = current.store.save_bot(payload, bot_id)
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Bot 已存在") from None
        current.wake.set()
        return result

    @api.delete("/bots/{bot_id}", status_code=204)
    async def delete_bot(bot_id: int, current: Current):
        if current.store.has_active_job(bot_id):
            raise HTTPException(409, "请等待当前签到任务完成")
        if not current.store.delete_bot(bot_id):
            raise HTTPException(404, "Bot 不存在")
        return Response(status_code=204)

    @api.get("/bots/{bot_id}/avatar")
    async def avatar(bot_id: int, current: Current):
        bot = get_bot(current, bot_id)
        photo = await current.telegram.avatar(bot["username"])
        if not photo:
            raise HTTPException(404, "Bot 暂无头像")
        return Response(photo, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    @api.post("/bots/{bot_id}/run", status_code=202)
    async def run_bot(bot_id: int, current: Current, allow_uncertain: bool = False):
        if current.telegram.account is None:
            raise HTTPException(409, "请先授权 Telegram 账号")
        bot = get_bot(current, bot_id)
        if not bot["enabled"]:
            raise HTTPException(409, "Bot 已停用")
        job = current.store.enqueue(bot, "manual", current.day(), allow_uncertain)
        if job is None:
            raise HTTPException(409, "上次结果待确认，请核对 Telegram 回复")
        current.wake.set()
        return {"job_id": job}

    @api.post("/bots/run-all", status_code=202)
    async def run_all(current: Current):
        if current.telegram.account is None:
            raise HTTPException(409, "请先授权 Telegram 账号")
        jobs, pending_confirmation = [], []
        for bot in current.store.list_bots():
            if not bot["enabled"]:
                continue
            job = current.store.enqueue(bot, "manual", current.day())
            if job is None:
                pending_confirmation.append(bot["id"])
            else:
                jobs.append({"bot_id": bot["id"], "job_id": job})
        current.wake.set()
        return {"jobs": jobs, "pending_confirmation": pending_confirmation}

    @api.get("/jobs")
    async def history(current: Current, bot_id: int | None = None, before: int | None = None,
                      limit: Annotated[int, Query(ge=1, le=200)] = 50):
        return current.store.history(bot_id, before, limit)

    @api.get("/jobs/{job_id}")
    async def get_job(job_id: int, current: Current):
        job = current.store.get_job(job_id)
        if job is None:
            raise HTTPException(404, "执行记录不存在")
        return job

    app.include_router(api)
    return app


def ios_bot(item: dict) -> BotInput:
    if not isinstance(item, dict):
        raise TypeError("Bot must be an object")
    minute = item.get("scheduleMinute", 480)
    if type(minute) is not int or not 0 <= minute < 1440:
        raise ValueError("invalid scheduleMinute")
    additional = item.get("additionalCommands") or []
    if not isinstance(additional, list):
        raise ValueError("invalid additionalCommands")
    commands = [item.get("command", "/checkin"), *additional]
    if any(not isinstance(command, str) for command in commands):
        raise ValueError("invalid command")
    weekdays = item.get("weekdays", list(range(1, 8)))
    if not isinstance(weekdays, list) or any(type(day) is not int or not 1 <= day <= 7 for day in weekdays):
        raise ValueError("invalid weekdays")
    if not weekdays and not item.get("scheduleEnabled"):
        weekdays = list(range(1, 8))
    return BotInput(
        name=item.get("name", ""),
        username=item["username"],
        commands=list(dict.fromkeys(command.strip() for command in commands if command.strip())),
        enabled=item.get("isEnabled", True),
        schedule=f"{minute // 60:02}:{minute % 60:02}" if item.get("scheduleEnabled") else None,
        weekdays=[(day + 5) % 7 + 1 for day in weekdays],
        success_keywords=item.get("successKeywords", []),
        failure_keywords=item.get("failureKeywords", []),
        press_panel=item.get("automaticallyPressPanelButton") is not False,
        panel_keywords=item.get("panelButtonKeywords") or ["签到"],
        timeout_seconds=item.get("timeoutSeconds", 30),
        retry_count=item.get("retryCount", 1),
    )
