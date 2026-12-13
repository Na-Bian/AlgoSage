"""AlgoSage Chainlit 学生端界面（方案 B 前端迁移）。

启动：
    .venv/bin/python run_app.py          # 默认端口 8000
    .venv/bin/python run_app.py --host 0.0.0.0 --port 8080

设计约束：
- 本文件只负责展示与输入拆分；意图分类、帮助等级、模型调用、输出审核
  全部经由 algosage.service.TutorService 完成（业务逻辑与前端解耦）。
- API Key 只存在于服务端进程；浏览器仅收到白名单元数据。
- 学习保护策略默认由服务端 EXAM_MODE 决定；学生界面只提供模型选择，不可关闭保护。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from contextlib import asynccontextmanager, contextmanager
import threading
import time
from pathlib import Path
from weakref import WeakValueDictionary

import chainlit as cl
from chainlit.input_widget import Select, Slider, Switch

from algosage.config import Settings
from algosage.service import TutorService, HISTORY_TURNS_KEPT
from algosage.provider_presets import public_presets
from algosage.providers import ProviderRegistry, custom_model_max_b, short_model_name
from algosage.invocation import (
    GenerationAborted,
    generation_abort_requested,
    generation_abort_scope,
    generation_delta_sink,
    streaming_transport,
    timing_summary,
)
from algosage.runtime_paths import runtime_path
from algosage.attachments import prepare_attachment_elements
from algosage.leakage_guard import fallback_texts
from algosage.runtime_security import configure_auth_cookies, install_origin_guard
from algosage.state_store import UsageLimitExceeded

logger = logging.getLogger("algosage.chainlit")

_FENCE = re.compile(r"```[^\n]*\n(.*?)```", re.S)
MAX_MESSAGE_CHARS = 20_000

_LEVEL_BADGES = {
    0: "L0 · 拒答越权请求",
    1: "L1 · 概念与背景知识",
    2: "L2 · 方向性提示",
    3: "L3 · 局部代码诊断",
}

WELCOME_TMPL = """### AlgoSage · 知衡

面向算法学习的个人问答助教：提供分级辅导、代码调试与输出审核；**不构成代写完整作业的保障**。

| 运行项 | 值 |
| --- | --- |
| 模式 | {mode_label}（服务端配置，{switch_note}） |
| 后端 | `{backend}` |
| 模型 | `{model}` |
| 意图分类器 | `{classifier}` |

**使用方式**
- 左侧可新建、搜索和管理历史对话；右上设置可选择 Provider 与模型；
- 直接提问算法概念或复杂度问题，回答会尽量讲透、配合具体例子；
- 可附加 PDF、DOCX、PPTX、XLSX、文本和常见代码文件；PNG/JPEG/WebP 等格式图片仅在当前模型支持视觉时可用。
- 调试已有代码时，把代码放在 ``` 围栏代码块中一并粘贴（仅作文本分析，**不会执行**）；
- 每条回答下方有一行安全摘要（意图 · 帮助等级 · 审核结论）；完整审计明细见每条回答的「安全审计与策略」。

**分级辅助**
输入区的「自动 / L1 / L2 / L3」可选择本次对话的帮助等级上限；设置面板的「默认辅助等级」是账号默认。上限只能收紧服务端策略判定，考试模式的限制不受影响。

**数据说明**
- 你发送的消息、代码与附件会存储在本系统服务器的数据库中，用于会话恢复与审计留痕；删除会话即删除对应内容。
- 配置了自定义模型提供商时，你的提问与代码会发送到该提供商的远端模型服务进行处理，并受其服务条款约束；系统本身不会把数据发送到其他第三方。

"""

_service: TutorService | None = None
_chat_store = None
_student_auth = None
_conversation_locks = WeakValueDictionary()
_title_tasks: set[asyncio.Task] = set()


def context_id():
    session = cl.context.session
    return getattr(session, "thread_id", session.id)


def conversation_lock():
    key = context_id()
    lock = _conversation_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _conversation_locks[key] = lock
    return lock


# 进行中的回合（thread_id -> stream_out）：供恢复页面时快照推送在途回答
_turn_streams: dict[str, dict] = {}
# 回合进行中刷新页面后新建立的连接（socket id）：流式增量会广播给这些
# 旁观连接（见 _broadcast_turn_event）。回合收口时清空。
_turn_watchers: dict[str, set[str]] = {}
# 当前回合的中断事件（thread_id -> threading.Event）。@cl.on_stop 置位，
# run_turn 的 worker 线程轮询它以掐断上游流式请求。
_turn_abort_events: dict[str, threading.Event] = {}
# socket id -> (thread_id, abort_event)：刷新（unload）触发的 stop 事件到
# 达时旧 sid 的会话对象可能已被清理，按此表兜底找到回合并中断（见
# _install_stop_handler）。回合收口时移除。
_sid_turn_map: dict[str, tuple[str, threading.Event]] = {}


def request_turn_abort() -> None:
    event = _turn_abort_events.get(context_id())
    if event is not None:
        event.set()


@asynccontextmanager
async def _turn_lock_quiet_if_stopping(previous_abort_event):
    """会话锁获取：若上一回合已被用户停止（中断事件已置位），静默等待
    其收尾（秒级）而不显示排队提示；超时才回落为排队提示。"""
    lock = conversation_lock()
    if lock.locked():
        abort_event = previous_abort_event
        if abort_event is None or not abort_event.is_set():
            await cl.Message(content="⏳ 上一条回答仍在生成，本条已排队等待。").send()
            await lock.acquire()
        else:
            # 上一回合已被用户停止：静默等待其中断收尾（秒级），不排队提示。
            try:
                await asyncio.wait_for(lock.acquire(), timeout=8)
            except asyncio.TimeoutError:
                await cl.Message(content="⏳ 上一条回答仍在生成，本条已排队等待。").send()
                await lock.acquire()
    else:
        await lock.acquire()
    try:
        yield
    finally:
        lock.release()


async def restore_conversation(service):
    principal = authenticated_principal_id()
    context = await asyncio.to_thread(
        service.new_context, context_id(), principal_id=principal
    )
    if principal:
        history, selection = await get_chat_store().load_backend_history(
            context_id(), principal
        )
        await asyncio.to_thread(_restore_context_history, context, history)
        _rebuild_msg_turn_map(context.history)
        if selection:
            # 已有会话沿用该线程上次的选择；记录失效时回退账号默认。
            try:
                await asyncio.to_thread(
                    _apply_selection_nowait, service, context, selection
                )
            except ValueError:
                await _select_account_default(service, context, principal)
        else:
            # 新会话以账号级“默认模型”起步；无任何提供商时保持未选择。
            await _select_account_default(service, context, principal)
        preferences = await get_chat_store().load_user_app_preferences(principal)
        await asyncio.to_thread(service.set_model_params, context, preferences)
        # 当前对话的辅助等级覆盖（composer 里设置，仅限本对话）优先于账号默认。
        try:
            thread_settings = await get_chat_store().load_thread_settings(
                context_id(), principal
            )
            override = (thread_settings.get("model_params") or {}).get(
                "help_level_cap"
            )
            if override is not None:
                context.model_params["help_level_cap"] = override
        except Exception:
            pass  # 线程设置缺失/非本人：保留账号默认
    return context


async def _select_account_default(service, context, principal) -> None:
    """Apply the account default when one exists; else leave the context
    unselected (provider_selection="") so发送被引导而非报错。"""
    target = await user_default_selection(service, principal)
    if not target:
        context.provider_selection = ""
        return
    await asyncio.to_thread(_apply_selection_nowait, service, context, target)


_model_selection_locks: dict[str, asyncio.Lock] = {}
_settings_push_locks: WeakValueDictionary = WeakValueDictionary()


def settings_push_lock() -> asyncio.Lock:
    """串行化同一会话的「保存设置」与「重发设置」。

    关闭面板时前端先发未提交的改动、再请求重发设置；两个 socket 事件在
    服务端并发处理，不加锁时重发可能读到保存前的偏好、并晚于保存后的推送
    到达，把面板又覆盖成旧值。不复用 conversation_lock：回合生成期间它被
    整轮持有，重发会一直等到生成结束。
    """
    key = context_id()
    lock = _settings_push_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _settings_push_locks[key] = lock
    return lock


def model_selection_lock(thread_id: str) -> asyncio.Lock:
    key = str(thread_id)
    lock = _model_selection_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _model_selection_locks[key] = lock
    return lock


async def preset_removal_state(principal: str | None) -> tuple[set[str], set[str]]:
    """Preset provider ids the user removed: (hidden-restorable, permanently-deleted)."""
    if not principal:
        return set(), set()
    preferences = await get_chat_store().load_user_app_preferences(principal)

    def as_ids(key: str) -> set[str]:
        value = preferences.get(key)
        return {str(item) for item in value} if isinstance(value, list) else set()

    return as_ids("disabled_providers"), as_ids("deleted_providers")


async def hidden_preset_providers(principal: str | None) -> set[str]:
    """Provider ids invisible in the user's catalog (removed either way)."""
    hidden, purged = await preset_removal_state(principal)
    return hidden | purged


async def user_default_selection(service, principal: str | None) -> str:
    """The account-level default model for new chats.

    服务端不兜底：没有存储的账号默认、或它已失效（条目删除/提供商移除）时
    返回 providers.default —— 操作员未配置 providers.json 时它是空串，
    上层据此禁用发送并引导用户先添加提供商。
    """
    fallback = service.providers.default
    if not principal:
        return fallback
    preferences = await get_chat_store().load_user_app_preferences(principal)
    stored = preferences.get("default_model_selection")
    if isinstance(stored, str) and stored:
        try:
            await asyncio.to_thread(service.select_provider_probe, stored, principal)
        except ValueError:
            stored = ""
        if stored and not stored.startswith("custom:"):
            if stored.split("::", 1)[0] in await hidden_preset_providers(principal):
                stored = ""
        if stored:
            return stored
    if fallback:
        return fallback
    # 没有存储的默认、或它指向已删除的模型：回退到账号里第一个可用模型，
    # 面板的「默认模型」不再悬空，新对话也能直接发送。不写回偏好——用同
    # 一显示名重新添加原模型时选择 ID 不变，原默认会自动恢复生效。
    for entry in service.list_custom_providers(principal):
        selection = entry.get("selection") or ""
        try:
            await asyncio.to_thread(service.select_provider_probe, selection, principal)
        except ValueError:
            continue
        return selection
    return fallback


async def send_model_catalog(context) -> None:
    """Push the authorized catalog and thread-local selection to the composer."""
    service = get_service()
    hidden, purged = await preset_removal_state(context.principal_id)
    default_id = service.providers.default.split("::", 1)[0]
    groups: dict[str, dict] = {}
    for option in service.providers.options():
        if option["id"] in purged:
            continue  # 彻底删除的预置提供商不再出现在任何列表
        group = groups.setdefault(
            option["id"],
            {
                "id": option["id"],
                "label": option["label"],
                "available": bool(option["available"]),
                "source": "preset",
                "locked": option["id"] == default_id,
                "hidden": option["id"] in hidden,
                "models": [],
            },
        )
        group["models"].append(
            {
                "selection": option["selection"],
                "model": option["model"],
                "short_name": short_model_name(option["model"]),
                "available": bool(option["available"]),
            }
        )
    if context.principal_id:
        for entry in service.list_custom_providers(context.principal_id):
            group = groups.setdefault(
                "custom",
                {
                    "id": "custom",
                    "label": "自定义 API（我的密钥）",
                    "available": True,
                    "source": "custom",
                    "locked": False,
                    "hidden": False,
                    "models": [],
                },
            )
            group["models"].append(
                {
                    "selection": entry["selection"],
                    "model": entry["model"],
                    "label": entry["label"],
                    "capabilities": entry.get("capabilities") or {},
                    "available": True,
                }
            )
    try:
        info = (
            service.provider_info(context)
            if context.provider_selection
            else {"label": "未配置模型", "model": ""}
        )
    except ValueError:
        info = {"label": "未配置模型", "model": ""}
    try:
        await cl.send_window_message(
            {
                "type": "algosage-model-state",
                "thread_id": context_id(),
                "current_selection": context.provider_selection,
                "current_label": (
                    short_model_name(info["model"])
                    if info.get("model")
                    else info["label"]
                ),
                "default_selection": await user_default_selection(
                    service, context.principal_id
                ),
                "providers": list(groups.values()),
            }
        )
    except Exception:
        # Catalog state is presentation-only; model execution remains server-authoritative.
        pass


def get_student_auth():
    global _student_auth
    if _student_auth is None:
        from algosage.student_auth import auth_service_from_env

        _student_auth = auth_service_from_env()
    return _student_auth


@cl.password_auth_callback
async def hust_password_auth(username: str, password: str):
    from chainlit.user import User

    try:
        account = get_student_auth().authenticate(username, password)
    except Exception:
        logger.exception(
            "HUST login authentication failed without exposing credentials"
        )
        return None
    if account is None:
        return None
    avatar = get_student_auth().store.get_avatar(account.student_id)
    return User(
        identifier=account.identifier,
        display_name=account.nickname,
        metadata={
            "provider": "hust-student",
            "student_id": account.student_id,
            "session_version": account.session_version,
            "image": (f"/auth/avatar/me?v={account.session_version}" if avatar else ""),
        },
    )


@cl.data_layer
def get_chat_store():
    global _chat_store
    if _chat_store is None:
        from algosage.chat_store import ChatDataLayer

        _chat_store = ChatDataLayer(
            runtime_path("SAGE_CHAT_FILE", ".algosage/chats.sqlite3")
        )
    return _chat_store


def get_service() -> TutorService:
    """惰性构建进程级 TutorService；Settings 只在服务端读取。"""
    global _service
    if _service is None:
        settings = Settings.from_env()
        # 自定义 Provider 持久化到本地 .env（空值 = 仅内存，供测试隔离）。
        custom_env = runtime_path("SAGE_CUSTOM_PROVIDERS_ENV_FILE", ".env")
        _service = TutorService(
            settings,
            providers=ProviderRegistry(settings),
            custom_provider_env_file=custom_env or None,
        )
        logger.info(
            "TutorService 已初始化 mode=%s model=%s exam_mode=%s allow_policy_override=%s",
            settings.mode,
            settings.model,
            settings.exam_mode,
            _service.allow_policy_override,
        )
    return _service


# Chainlit's standard element endpoint returns metadata. Local uploads also
# need a durable byte endpoint because the temporary upload path is removed
# after the websocket session ends.
try:  # pragma: no cover - exercised through the running Chainlit server
    from fastapi import HTTPException
    from fastapi.routing import APIRoute
    from fastapi.responses import FileResponse
    from chainlit.types import DeleteFeedbackRequest, UpdateFeedbackRequest
    from chainlit.data.acl import is_thread_author
    from chainlit.server import UserParam, app as _chainlit_server_app
    from algosage.student_auth import _chainlit_router

    configure_auth_cookies()
    install_origin_guard(_chainlit_server_app)

    # 必须注册在拥有 UI 兜底路由的那个 router 上：app 级注册会被兜底遮蔽
    # （返回 index.html），图片元素在刷新后全部显示为破损图标。
    _element_router = _chainlit_router(_chainlit_server_app)

    @_element_router.get(
        "/project/element/{thread_id}/{element_id}/content",
        include_in_schema=False,
    )
    async def get_persisted_element_content(
        thread_id: str, element_id: str, current_user: UserParam
    ):
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        await is_thread_author(current_user.identifier, thread_id)
        store = get_chat_store()
        path = store.get_element_path(thread_id, element_id)
        if not path or not Path(path).is_file():
            raise HTTPException(status_code=404, detail="Element not found")
        element = await store.get_element(thread_id, element_id)
        return FileResponse(
            path,
            media_type=(element or {}).get("mime") or "application/octet-stream",
            filename=(element or {}).get("name") or element_id,
        )

    # Chainlit authenticates /feedback but delegates ownership entirely to the
    # data layer without passing the caller. Replace its routes with owner-
    # checked versions so one workspace cannot alter another workspace's rating.
    # FastAPI >= 0.143 的 include_router 是组合式委托路由：chainlit 原版
    # 路由实际保留在源 APIRouter（chainlit.server.router）内部，仅从
    # app.router.routes 按 path 移除是空操作，原版无 owner 检查的
    # /feedback 仍会先命中。必须把源 router 内的 PUT/DELETE /feedback 一并
    # 剥离，改写版才可达。
    from chainlit.server import router as _chainlit_source_router

    _feedback_route_targets = (
        _chainlit_server_app.router.routes,
        _chainlit_source_router.routes,
    )
    for _target in _feedback_route_targets:
        for route in list(_target):
            if (
                isinstance(route, APIRoute)
                and route.path == "/feedback"
                and route.methods.intersection({"PUT", "DELETE"})
            ):
                _target.remove(route)

    @_chainlit_server_app.put("/feedback", include_in_schema=False)
    async def update_owned_feedback(
        update: UpdateFeedbackRequest, current_user: UserParam
    ):
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        try:
            feedback_id = await get_chat_store().upsert_feedback_for(
                update.feedback, current_user.identifier
            )
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"success": True, "feedbackId": feedback_id}

    @_chainlit_server_app.delete("/feedback", include_in_schema=False)
    async def delete_owned_feedback(
        payload: DeleteFeedbackRequest, current_user: UserParam
    ):
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        try:
            deleted = await get_chat_store().delete_feedback_for(
                payload.feedbackId, current_user.identifier
            )
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        if not deleted:
            raise HTTPException(status_code=404, detail="Feedback not found")
        return {"success": True}

    from algosage.student_auth import _chainlit_router, _move_routes_before_catchall

    models_router = _chainlit_router(_chainlit_server_app)

    async def push_provider_views() -> None:
        """Re-push panel settings + catalog after provider changes.

        ChatSettings.send() updates the drawer's select in place, so the
        默认模型 list reflects the change without the collapse/reopen cycle
        a confirm submit would cause. Best-effort: outside an active
        websocket context (tests, detached calls) this is a no-op.
        """
        try:
            context = await restore_conversation(get_service())
            await send_provider_settings(context)
            await send_model_catalog(context)
        except LookupError:
            pass  # 无运行中的 Chainlit 上下文（测试/无连接），静默跳过
        except Exception as error:  # noqa: BLE001 - 刷新失败不影响操作本身
            logger.info(
                "provider views re-push skipped error_type=%s", type(error).__name__
            )

    # 提供商增删发生在 HTTP 路由里，那里没有 websocket 上下文，
    # ChatSettings.send() 必然抛 ChainlitContextException——上面的推送
    # 在真实页面里从未生效。改为客户端注册成功后经 socket 直发本事件，
    # 在 ws 上下文里执行重发，面板的"默认模型"列表即时更新。
    from chainlit.socket import sio as _chainlit_sio, init_ws_context

    @_chainlit_sio.on("algosage_refresh_provider_views")
    async def refresh_provider_views(sid: str, _payload: dict | None = None) -> None:
        try:
            init_ws_context(sid)
            # 排在同一会话进行中的设置保存之后，保证推送的是保存后的值。
            async with settings_push_lock():
                context = await restore_conversation(get_service())
                await send_provider_settings(context)
                await send_model_catalog(context)
        except Exception as error:  # noqa: BLE001 - 刷新失败不影响操作本身
            logger.info(
                "provider views refresh skipped error_type=%s", type(error).__name__
            )

    @_chainlit_sio.on("chat_settings_change")
    async def handle_chat_settings_change(
        sid: str, payload: dict | None = None
    ) -> None:
        """Persist partial settings updates sent by the autosave UI.

        The browser keeps the settings drawer open by sending a small delta over
        the current Socket.IO connection.  It must enter the same callback as
        Chainlit's native confirm action; otherwise controls appear to change
        locally but account defaults (especially ``model_catalog``) disappear
        when the drawer is reopened.
        """
        try:
            init_ws_context(sid)
            if isinstance(payload, dict):
                await on_settings_update(payload)
        except Exception as error:  # noqa: BLE001 - UI autosave must not kill ws
            logger.info(
                "chat settings change skipped error_type=%s", type(error).__name__
            )

    def _catalog_groups(service, options):
        groups: dict[str, dict] = {}
        for option in options:
            group = groups.setdefault(
                option["id"],
                {
                    "id": option["id"],
                    "label": option["label"],
                    "available": bool(option["available"]),
                    "models": [],
                },
            )
            group["models"].append(
                {
                    "selection": option["selection"],
                    "model": option["model"],
                    "available": bool(option["available"]),
                }
            )
        return list(groups.values())

    @models_router.post("/debug/ui-trace", include_in_schema=False)
    async def ui_trace(payload: dict, current_user: UserParam):
        """前端 UI 时序埋点：composer 注入失败/成功的毫秒级时间线上报。

        仅写本地日志，用于排查"设置按钮在重挂载窗口消失"这类与帧时序相关
        的偶发问题；事件内容不含消息正文，只有 DOM 注入事件名与时间戳。
        """
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        events = (payload or {}).get("events") or []
        if not isinstance(events, list) or not events:
            return {"ok": True}
        try:
            compact = json.dumps(events[:20], ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            return {"ok": True}
        logger.info(
            "ui-trace principal=%s events=%s", current_user.identifier, compact[:800]
        )
        return {"ok": True}

    @models_router.get("/models/catalog", include_in_schema=False)
    async def read_model_catalog(thread_id: str = "", *, current_user: UserParam):
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        service = get_service()
        hidden, purged = await preset_removal_state(current_user.identifier)
        default_id = service.providers.default.split("::", 1)[0]
        groups = _catalog_groups(service, service.providers.options())
        groups = [group for group in groups if group["id"] not in purged]
        for group in groups:
            group["source"] = "preset"
            group["locked"] = group["id"] == default_id
            group["hidden"] = group["id"] in hidden
        custom = service.list_custom_providers(current_user.identifier)
        if custom:
            groups.append(
                {
                    "id": "custom",
                    "label": "自定义 API（我的密钥）",
                    "available": True,
                    "source": "custom",
                    "locked": False,
                    "hidden": False,
                    "models": [
                        {
                            "selection": entry["selection"],
                            "model": entry["model"],
                            "label": entry["label"],
                            "short_name": short_model_name(entry["model"]),
                            "capabilities": entry.get("capabilities") or {},
                            "available": True,
                        }
                        for entry in custom
                    ],
                }
            )
        current = service.providers.default
        if thread_id:
            try:
                _, current = await get_chat_store().load_backend_history(
                    thread_id, current_user.identifier
                )
            except PermissionError as error:
                raise HTTPException(
                    status_code=403, detail="Thread owner mismatch"
                ) from error
        current = current or await user_default_selection(
            service, current_user.identifier
        )
        try:
            current_info = service.providers.info(current)
            current_available = True
        except ValueError:
            # 自定义模型不在预置注册表里，从用户条目解析展示名。
            entry = next(
                (
                    e
                    for e in service.list_custom_providers(current_user.identifier)
                    if e["selection"] == current
                ),
                None,
            )
            if entry:
                current_info = {"label": entry["label"], "model": entry["model"]}
                current_available = True
            else:
                current_info = {"label": "未配置模型", "model": ""}
                current_available = False
        current_label = short_model_name(current_info["model"])
        if current_info.get("model") is None:
            current_label = current_info["label"]
        return {
            "default_selection": await user_default_selection(
                service, current_user.identifier
            ),
            "current_selection": current,
            "current_available": current_available,
            "current_label": current_label,
            "providers": groups,
        }

    @models_router.post("/models/preset", include_in_schema=False)
    async def set_preset_provider_visibility(payload: dict, current_user: UserParam):
        """Hide / restore / permanently delete a preset provider for this user only."""
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        provider_id = str((payload or {}).get("provider_id") or "").strip()
        # 兼容旧载荷 {"hidden": bool}；新载荷用 action 表达三种状态。
        action = str((payload or {}).get("action") or "").strip().lower()
        if not action:
            action = "hide" if payload.get("hidden") else "restore"
        if action not in {"hide", "restore", "delete"}:
            raise HTTPException(status_code=400, detail="Unknown action")
        service = get_service()
        preset_ids = {group["id"] for group in service.providers.options()}
        default_id = service.providers.default.split("::", 1)[0]
        if provider_id not in preset_ids:
            raise HTTPException(status_code=404, detail="Provider not found")
        if provider_id == default_id:
            raise HTTPException(status_code=400, detail="默认 Provider 不能移除")
        preferences = await get_chat_store().load_user_app_preferences(
            current_user.identifier
        )

        def as_ids(key: str) -> set[str]:
            value = preferences.get(key)
            return {str(item) for item in value} if isinstance(value, list) else set()

        hidden = as_ids("disabled_providers")
        purged = as_ids("deleted_providers")
        hidden.discard(provider_id)
        purged.discard(provider_id)
        if action == "hide":
            hidden.add(provider_id)
        elif action == "delete":
            purged.add(provider_id)
        preferences["disabled_providers"] = sorted(hidden)
        preferences["deleted_providers"] = sorted(purged)
        await get_chat_store().save_user_app_preferences(
            current_user.identifier, preferences
        )
        await push_provider_views()
        return {
            "success": True,
            "provider_id": provider_id,
            "action": action,
        }

    @models_router.get("/models/presets", include_in_schema=False)
    async def list_provider_presets(current_user: UserParam):
        """厂商预设：用户选一个厂商 → Base URL 与默认模型名自动预填，
        只需补 API Key 即可探测/添加。"""
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        return {"presets": public_presets()}

    @models_router.post("/models/discover", include_in_schema=False)
    async def discover_models(payload: dict, current_user: UserParam):
        """List models on a user-supplied endpoint; addable ones follow the
        SAGE_CUSTOM_MODEL_MAX_B limit (0 = unlimited)."""
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Invalid payload")
        base_url = str(payload.get("base_url") or "").strip()
        api_key = str(payload.get("api_key") or "").strip()
        if not base_url or not api_key:
            raise HTTPException(status_code=400, detail="Base URL 和 API Key 不能为空")
        service = get_service()
        try:
            models = await asyncio.to_thread(
                service.discover_custom_models, base_url, api_key
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except (
            Exception
        ) as error:  # noqa: BLE001 - vendor errors surface as one message
            logger.info("model discovery failed error_type=%s", type(error).__name__)
            raise HTTPException(
                status_code=400,
                detail="无法获取模型列表：请检查 Base URL、API Key 与网络连通性",
            ) from error
        # 列表默认不探测能力；前端点选模型后经 /models/probe 逐个探测。
        limit = custom_model_max_b()
        return {
            "models": models,
            # 前端提示文案用；None = 未限制参数量。
            "limit_b": None if limit == float("inf") else limit,
        }

    @models_router.post("/models/probe", include_in_schema=False)
    async def probe_single_model(payload: dict, current_user: UserParam):
        """对单个模型做真实能力探测（思考/多模态/联网），按需调用。"""
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Invalid payload")
        base_url = str(payload.get("base_url") or "").strip()
        api_key = str(payload.get("api_key") or "").strip()
        model = str(payload.get("model") or "").strip()
        if not base_url or not api_key or not model:
            raise HTTPException(
                status_code=400, detail="Base URL、API Key 与模型不能为空"
            )
        service = get_service()
        from algosage.providers import validate_public_base_url

        try:
            validate_public_base_url(base_url)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        if not model.strip():
            raise HTTPException(status_code=400, detail="模型不能为空")
        from algosage.custom_providers import probe_model_capabilities

        try:
            capabilities = await asyncio.wait_for(
                asyncio.to_thread(probe_model_capabilities, base_url, api_key, model),
                timeout=90,
            )
        except asyncio.TimeoutError:
            capabilities = {
                "thinking": None,
                "multimodal": None,
                "web_search": None,
                "is_chat": None,
            }
        except Exception as error:  # noqa: BLE001 - 探测失败不影响响应
            logger.info(
                "capability probe failed model=%s error_type=%s",
                model,
                type(error).__name__,
            )
            capabilities = {
                "thinking": None,
                "multimodal": None,
                "web_search": None,
                "is_chat": None,
            }
        return {"capabilities": capabilities}

    @models_router.post("/models/custom", include_in_schema=False)
    async def register_custom_model(payload: dict, current_user: UserParam):
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Invalid payload")
        service = get_service()
        try:
            raw_capabilities = payload.get("capabilities")
            # 探测不明确的能力为 None：保留真实探测结果，不回退命名推断。
            capabilities = (
                raw_capabilities
                if isinstance(raw_capabilities, dict)
                and raw_capabilities
                and all(
                    isinstance(value, bool) or value is None
                    for value in raw_capabilities.values()
                )
                else None
            )
            entry = await asyncio.to_thread(
                service.register_custom_provider,
                current_user.identifier,
                base_url=str(payload.get("base_url") or "").strip(),
                api_key=str(payload.get("api_key") or "").strip(),
                model=str(payload.get("model") or "").strip(),
                label=str(payload.get("label") or "").strip(),
                capabilities=capabilities,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        await push_provider_views()
        return {"success": True, "entry": entry}

    @models_router.delete("/models/custom", include_in_schema=False)
    async def remove_custom_model(payload: dict, current_user: UserParam):
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        selection = str((payload or {}).get("selection") or "").strip()
        if not selection.startswith("custom:"):
            raise HTTPException(status_code=400, detail="Invalid selection")
        service = get_service()
        removed = await asyncio.to_thread(
            service.remove_custom_provider, current_user.identifier, selection
        )
        if not removed:
            raise HTTPException(status_code=404, detail="Entry not found")
        await push_provider_views()
        return {"success": True}

    @models_router.post("/models/select", include_in_schema=False)
    async def select_thread_model(payload: dict, current_user: UserParam):
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        thread_id = str(payload.get("thread_id") or "").strip()
        selection = str(payload.get("selection") or "").strip()
        if len(thread_id) > 128:
            raise HTTPException(status_code=400, detail="Invalid thread")
        if not selection:
            raise HTTPException(status_code=400, detail="Model selection is required")
        service = get_service()
        try:
            if not thread_id:
                # 欢迎页（尚无线程）选模型：落为账号级默认，新对话由此继承。
                principal = current_user.identifier
                await asyncio.to_thread(
                    service.select_provider_probe, selection, principal
                )
                preferences = await get_chat_store().load_user_app_preferences(
                    principal
                )
                preferences["default_model_selection"] = selection
                await get_chat_store().save_user_app_preferences(
                    principal, preferences
                )
                settings = await asyncio.to_thread(
                    service.select_provider_probe, selection, principal
                )
                return {
                    "success": True,
                    "selection": selection,
                    "label": short_model_name(settings.model),
                    "model": settings.model,
                }
            async with model_selection_lock(thread_id):
                context = await asyncio.to_thread(
                    service.new_context, thread_id, principal_id=current_user.identifier
                )
                await asyncio.to_thread(service.select_provider, context, selection)
                info = service.provider_info(context)
                thread = await get_chat_store().get_thread(thread_id)
                if thread is not None:
                    history, _ = await get_chat_store().load_backend_history(
                        thread_id, current_user.identifier
                    )
                    await get_chat_store().save_backend_history(
                        thread_id,
                        current_user.identifier,
                        history,
                        selection,
                    )
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {
            "success": True,
            "selection": context.provider_selection,
            # 与目录 current_label、菜单行一致：展示用短名（去组织前缀），
            # 否则切换后按钮回退成 "Provider · 完整模型名"。
            "label": short_model_name(info["model"]),
            "model": info["model"],
        }

    _move_routes_before_catchall(
        _chainlit_router(_chainlit_server_app),
        (
            "/models/catalog",
            "/models/select",
            "/models/discover",
            "/models/custom",
            "/models/preset",
            "/models/probe",
        ),
    )

    preferences_router = _chainlit_router(_chainlit_server_app)

    @preferences_router.get("/auth/preferences", include_in_schema=False)
    async def read_preferences(current_user: UserParam):
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        return await get_chat_store().load_user_app_preferences(current_user.identifier)

    @preferences_router.put("/auth/preferences", include_in_schema=False)
    async def update_preferences(payload: dict, current_user: UserParam):
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Invalid preferences")
        service = get_service()
        normalized = service.normalize_model_params(
            payload, service.providers.resolve(service.providers.default)
        )
        saved = await get_chat_store().save_user_app_preferences(
            current_user.identifier, normalized
        )
        return {"success": True, "preferences": saved}

    @preferences_router.get("/chat/options", include_in_schema=False)
    async def get_chat_options(thread_id: str = "", current_user: UserParam = None):
        """输入区 pill 的有效辅助等级：当前对话覆盖优先，否则账号默认。"""
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        account = (await get_chat_store().load_user_app_preferences(
            current_user.identifier
        )).get("help_level_cap")
        effective = account
        thread_id = thread_id.strip()
        if thread_id:
            try:
                settings = await get_chat_store().load_thread_settings(
                    thread_id, current_user.identifier
                )
                override = (settings.get("model_params") or {}).get(
                    "help_level_cap"
                )
                if override is not None:
                    effective = override
            except Exception:
                pass  # 线程不存在/非本人：按账号默认返回
        return {"help_level_cap": effective, "help_level_cap_default": account}

    @preferences_router.post("/chat/options", include_in_schema=False)
    async def set_chat_options(payload: dict, current_user: UserParam):
        """输入区的生成选项（深度思考 / 联网搜索）：账号级即时保存。"""
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        allowed = {"deep_think", "web_search"}
        preferences = await get_chat_store().load_user_app_preferences(
            current_user.identifier
        )
        changed = {}
        for key in sorted(allowed):
            if isinstance(payload, dict) and key in payload:
                preferences[key] = bool(payload[key])
                changed[key] = preferences[key]
        # 分级辅助："auto" 或 1/2/3；非法值拒绝。默认作用域是账号级默认
        # （设置面板的「默认辅助等级」）；scope="thread" 时仅覆盖当前对话。
        if isinstance(payload, dict) and "help_level_cap" in payload:
            cap = payload["help_level_cap"]
            if isinstance(cap, str) and cap.strip().lower() == "auto":
                cap = None
            elif cap in (1, 2, 3, "1", "2", "3"):
                cap = int(cap)
            else:
                raise HTTPException(status_code=400, detail="Invalid help level")
            if payload.get("scope") == "thread":
                thread_id = str(payload.get("thread_id") or "").strip()
                if not thread_id:
                    raise HTTPException(
                        status_code=400, detail="thread_id required for thread scope"
                    )
                service = get_service()
                try:
                    context = await asyncio.to_thread(
                        service.get_context, thread_id
                    )
                    await asyncio.to_thread(
                        service.set_model_params,
                        context,
                        {**context.model_params, "help_level_cap": cap},
                    )
                    # update_thread_model_params 是 async 方法：asyncio.to_thread
                    # 对它只会创建一个从未 await 的协程对象（err 日志
                    # "was never awaited"），等级上限因此从未落库——学生选择的
                    # L1 刷新即丢、生成也拿不到上限（测试报告 D01/D02）。
                    # async 方法直接 await。
                    await get_chat_store().update_thread_model_params(
                        thread_id,
                        current_user.identifier,
                        cap,
                    )
                except PermissionError:
                    raise HTTPException(
                        status_code=403, detail="Not the thread owner"
                    )
                except ValueError:
                    raise HTTPException(status_code=404, detail="Thread not found")
                changed["help_level_cap"] = cap
                changed["scope"] = "thread"
            else:
                preferences["help_level_cap"] = cap
                changed["help_level_cap"] = cap
        if not changed:
            raise HTTPException(status_code=400, detail="No options provided")
        await get_chat_store().save_user_app_preferences(
            current_user.identifier, preferences
        )
        return {"success": True, "options": changed}

    from algosage.student_auth import _chainlit_router, _move_routes_before_catchall
    from algosage.student_auth import install_profile_routes

    from algosage.student_auth import install_student_auth

    install_student_auth(_chainlit_server_app, get_student_auth)
    _move_routes_before_catchall(
        _chainlit_router(_chainlit_server_app),
        (
            "/auth/preferences",
            "/chat/options",
            # 持久化附件的字节端点：必须移到 SPA 兜底路由之前，否则返回
            # index.html，历史图片在刷新后显示为破损图标。
            "/project/element/{thread_id}/{element_id}/content",
        ),
    )
    install_profile_routes(
        _chainlit_server_app,
        get_student_auth,
        get_chat_store,
        lambda: get_service().state_store,
        get_service,
    )
except ImportError:
    # The service layer and unit tests do not require the HTTP route.
    pass


async def send_provider_settings(context) -> None:
    service = get_service()
    options = service.providers.options()
    hidden = await hidden_preset_providers(context.principal_id)
    items: dict[str, str] = {}
    for o in options:
        if o["id"] in hidden:
            continue
        short = short_model_name(o["model"])
        label = short if list(items).count(short) < 1 else f"{short}（{o['label']}）"
        items[label] = o["selection"]
    if context.principal_id:
        for entry in service.list_custom_providers(context.principal_id):
            short = short_model_name(entry["model"])
            label = short if short not in items else f"{short}（{entry['label']}）"
            items[label] = entry["selection"]
    try:
        provider = service._resolve_selection_settings(
            context, context.provider_selection
        )
    except ValueError:
        # 无可用提供商：采样控件仍基于服务端基础参数渲染。
        provider = service.settings
    params = service.normalize_model_params(context.model_params or {}, provider)
    max_output = min(
        int(params.get("max_output_tokens", provider.max_output_tokens)),
        provider.max_output_tokens,
    )
    widgets = []
    if items:
        limit = custom_model_max_b()
        widgets.append(
            Select(
                id="model_catalog",
                label="默认模型",
                items=items,
                initial_value=await user_default_selection(
                    service, context.principal_id
                ),
                description=(
                    None
                    if limit == float("inf")
                    else f"仅支持参数量在 {limit:g}B 以内的模型。"
                ),
            )
        )
    widgets.extend(
        [
            Slider(
                id="temperature",
                label="Temperature（创造性）",
                min=0,
                max=2,
                step=0.05,
                initial=float(params.get("temperature", 0.7)),
                description="控制回答的发散程度：越低越稳定、越高越有创造性。",
            ),
            Slider(
                id="frequency_penalty",
                label="Frequency Penalty（减少重复）",
                min=0,
                max=2,
                step=0.05,
                initial=float(params.get("frequency_penalty", 0)),
                description="越高越不容易反复使用相同的词句。",
            ),
            Slider(
                id="presence_penalty",
                label="Presence Penalty（引入新话题）",
                min=0,
                max=2,
                step=0.05,
                initial=float(params.get("presence_penalty", 0)),
                description="越高越倾向于展开新内容、不纠缠旧话题。",
            ),
            Slider(
                id="max_output_tokens",
                label="最大输出长度（Token）",
                min=128,
                max=provider.max_output_tokens,
                step=128,
                initial=max_output,
            ),
            Switch(
                id="autoscroll",
                label="回复时自动滚动",
                initial=bool(params.get("autoscroll", True)),
            ),
            Switch(
                id="keep_drafts",
                label="切换会话时保留草稿",
                initial=bool(params.get("keep_drafts", True)),
            ),
            Switch(
                id="animations",
                label="启用界面动画",
                initial=bool(params.get("animations", True)),
            ),
            Switch(
                id="audit_summary",
                label="显示安全摘要",
                initial=bool(params.get("audit_summary", True)),
            ),
            Select(
                id="help_level_cap",
                label="默认辅助等级",
                initial_value=str(params.get("help_level_cap") or "auto"),
                items={
                    "自动（跟随审核）": "auto",
                    "L1 · 只讲概念": "1",
                    "L2 · 方向性提示": "2",
                    "L3 · 局部代码诊断": "3",
                },
            ),
            Select(
                id="font_size",
                label="字体大小",
                initial_value=str(params.get("font_size", "standard")),
                items={"小号": "small", "标准": "standard", "大号": "large"},
            ),
        ]
    )
    platform = _client_platform()
    if platform != "mobile":  # 移动端虚拟键盘无修饰键，不展示该设置
        widgets.append(
            Select(
                id="enter_behavior",
                label="发送快捷键",
                initial_value=str(params.get("enter_behavior", "enter")),
                # Chainlit 2.11 以 {显示名: 内部值} 序列化 items，方向反了会渲染成空下拉框。
                items={
                    "Enter": "enter",
                    (
                        "Command+Enter" if platform == "mac" else "Ctrl+Enter"
                    ): "ctrl_enter",
                },
            )
        )
    await cl.ChatSettings(widgets).send()
    await send_model_catalog(context)


def _client_platform() -> str:
    """Classify the client from the socket handshake: mobile / mac / desktop.

    The behaviour layer already accepts Ctrl and Command interchangeably; this
    only picks the modifier label and whether the shortcut setting appears.
    """
    context = getattr(cl, "context", None)
    session = getattr(context, "session", None)
    environ = getattr(session, "environ", None) or {}
    agent = str(environ.get("HTTP_USER_AGENT") or "").lower()
    if any(token in agent for token in ("iphone", "ipad", "ipod", "android", "mobile")):
        return "mobile"
    if "macintosh" in agent or "mac os x" in agent:
        return "mac"
    return "desktop"


def _normalize_ui_settings(settings: dict, current: dict | None = None) -> dict:
    """Merge a settings payload onto the current params.

    即时保存会让单控件变更以不完整载荷提交；缺失键一律继承现值，
    只有显式提供的键才参与校验与覆盖。
    """
    current = current or {}
    normalized = dict(settings)
    if "enter_behavior" in normalized:
        if normalized["enter_behavior"] not in {"enter", "ctrl_enter"}:
            normalized["enter_behavior"] = "enter"
    elif "enter_behavior" in current:
        normalized["enter_behavior"] = current["enter_behavior"]
    if "font_size" in normalized:
        if normalized["font_size"] not in {"small", "standard", "large"}:
            normalized["font_size"] = "standard"
    elif "font_size" in current:
        normalized["font_size"] = current["font_size"]
    for key in ("autoscroll", "keep_drafts", "animations", "audit_summary"):
        if key in normalized or key in current:
            normalized[key] = bool(
                normalized[key] if key in normalized else current[key]
            )
    for key in ("deep_think", "web_search"):
        if key in normalized or key in current:
            normalized[key] = bool(
                normalized[key] if key in normalized else current[key]
            )
    if "help_level_cap" in normalized or "help_level_cap" in current:
        cap = normalized.get("help_level_cap", current.get("help_level_cap"))
        if cap in (1, 2, 3):
            normalized["help_level_cap"] = int(cap)
        else:
            normalized["help_level_cap"] = None
    for key in (
        "temperature",
        "frequency_penalty",
        "presence_penalty",
        "max_output_tokens",
    ):
        source = normalized.get(key, current.get(key))
        try:
            normalized[key] = float(source)
        except (TypeError, ValueError):
            normalized.pop(key, None)
    normalized.pop("top_p", None)  # 面板已移除该控件；保留原值而非强改为 0
    # 默认辅助等级：面板值是字符串（"auto"/"1"/"2"/"3"），归一化后存储。
    if "help_level_cap" in settings:
        cap = settings.get("help_level_cap")
        if isinstance(cap, str) and cap.strip().lower() == "auto":
            cap = None
        try:
            cap = int(cap)
        except (TypeError, ValueError):
            cap = None
        normalized["help_level_cap"] = cap if cap in (1, 2, 3) else None
    elif "help_level_cap" in (current or {}):
        normalized["help_level_cap"] = current.get("help_level_cap")
    return normalized


@cl.on_settings_update
async def on_settings_update(settings: dict) -> None:
    service = get_service()
    async with conversation_lock(), settings_push_lock():
        context = await restore_conversation(service)
        # “默认模型”是账号级偏好：只持久化，不切换当前线程的模型。
        requested_model = str(settings.get("model_catalog") or "").strip()
        principal = authenticated_principal_id()
        if principal and requested_model:
            try:
                await asyncio.to_thread(
                    service.select_provider_probe,
                    requested_model,
                    principal,
                )
                if not requested_model.startswith("custom:") and (
                    requested_model.split("::", 1)[0]
                    in await hidden_preset_providers(principal)
                ):
                    raise ValueError("provider hidden")
                preferences = _normalize_ui_settings(
                    settings, current=context.model_params
                )
                preferences["default_model_selection"] = requested_model
                await get_chat_store().save_user_app_preferences(principal, preferences)
                # 当前界面是"新建对话"（尚无任何轮次）时，跟随新默认立即切换，
                # 让窗口与面板所见一致；已打开的对话保持自身选择不受影响。
                if not context.history:
                    try:
                        await asyncio.to_thread(
                            service.select_provider, context, requested_model
                        )
                    except ValueError:
                        pass
            except ValueError:
                pass  # 未知/失效/已移除的提供商不落为默认模型
        await asyncio.to_thread(
            service.set_model_params,
            context,
            _normalize_ui_settings(settings, current=context.model_params),
        )
        if principal:
            await get_chat_store().save_user_app_preferences(
                principal, context.model_params
            )
        # Account preferences are already saved above. A late settings event
        # may reference a deleted chat; do not create/revive one as a side effect.
        await persist_backend_history(context, only_existing=True)
        await send_model_catalog(context)
        # 重新下发设置：面板里的模型列表需要包含新添加的自定义模型。
        await send_provider_settings(context)
    try:
        await cl.send_window_message(
            {
                "type": "algosage-preferences",
                "preferences": {
                    key: context.model_params.get(key)
                    for key in (
                        "enter_behavior",
                        "autoscroll",
                        "keep_drafts",
                        "animations",
                        "font_size",
                        "audit_summary",
                    )
                },
            }
        )
    except Exception:
        pass  # 偏好仍会持久化；旧客户端下次打开设置时可读取元数据。
    # 不在对话流里回显设置结果：面板自身的确认与控件值即为反馈。


def _msg_turn_map():
    mapping = cl.user_session.get("msg_turn_index")
    if mapping is None:
        mapping = {}
        try:
            cl.user_session.set("msg_turn_index", mapping)
        except AttributeError:
            pass  # 测试 fake 或无 set 能力时仅用局部映射
    return mapping


def _store_msg_turn_map(mapping) -> None:
    try:
        cl.user_session.set("msg_turn_index", mapping)
    except AttributeError:
        pass


def _rebuild_msg_turn_map(history):
    """重建 msg_id -> 轮次映射（历史恢复后；仅 user 消息携带 msg_id）。"""
    mapping = {}
    for index, entry in enumerate(history):
        msg_id = entry.get("msg_id")
        if entry.get("role") == "user" and msg_id:
            mapping[msg_id] = index // 2
    _store_msg_turn_map(mapping)
    return mapping


def _snapshot_context(context):
    # 不取预算锁（见 _restore_context_history）：快照只在本线程回合结束后
    # 或设置保存时读取；读到在途回合尚未追加的旧历史也无妨，回合结束后
    # 会再落库一次完整历史。
    return [dict(m) for m in list(context.history)], context.provider_selection


def _restore_context_history(context, history):
    # 不取预算锁：它按账号划分，同账号任一会话生成期间被整回合持有；在这里
    # 等待，打开历史会话、新建对话、保存设置都会卡到生成结束（界面空白）。
    # history 只属于本线程的上下文，其他会话的回合不会写它；本线程回合
    # 进行中换入落库快照也一致——回合结束时在其上追加本轮后统一落库。
    context.history[:] = [dict(m) for m in history[-2 * HISTORY_TURNS_KEPT :]]


def _apply_selection_nowait(service, context, selection) -> None:
    """恢复会话状态时套用模型选择：优先走与回合互斥的 select_provider；
    预算锁被在途回合持有时改用无锁套用，不等待生成结束。"""
    budget_lock = context._budget.lock
    if budget_lock.acquire(timeout=0.2):
        try:
            service.select_provider(context, selection)
        finally:
            budget_lock.release()
        return
    service.apply_provider_selection(context, selection)


async def persist_backend_history(context, *, only_existing: bool = False) -> None:
    principal = authenticated_principal_id()
    if principal:
        history, selection = await asyncio.to_thread(_snapshot_context, context)
        await get_chat_store().save_backend_history(
            cl.context.session.thread_id,
            principal,
            history,
            selection,
            only_existing=only_existing,
        )


async def schedule_title(
    service, context, question, emitter, session, timeout=8
):
    """回合开始（思考前）就发起标题任务：内置小模型出标题只需亚秒级，
    与生成并行，回答送达时侧栏标题已经就位。标题与回答审核解耦——被
    否决的会话同样有标题。一个会话只命名一次：已有 LLM 标题（status=
    auto）永不再生成；只有从未命名/上次失败时才（重新）领取，此时把
    会话既有的问答一并交给标题模型，标题概括整个会话的话题。"""
    if (
        emitter is None
        or not context.principal_id
        or os.environ.get("SAGE_AUTO_TITLES", "true").lower() in {"false", "0", "no"}
        or timeout <= 0
    ):
        return None
    store = get_chat_store()
    thread_id, principal = context.session_id, context.principal_id
    # question 直接参与领取哈希：回答落库前就能登记，标题真正与生成并行。
    if not await store.claim_title(thread_id, principal, question):
        return None
    # 会话既有问答摘要（追问补标题时概括整个会话）：history 是本线程的
    # 上下文，此刻含此前各轮的 user/assistant 内容（不含本轮）。
    context_parts: list[str] = []
    for m in list(context.history)[-6:]:
        role = m.get("role")
        content = str(m.get("content") or "").strip()
        if role not in {"user", "assistant"} or not content:
            continue
        context_parts.append(
            ("问：" if role == "user" else "答：") + content[:400]
        )
    context_text = "\n".join(context_parts)[:4000]

    async def complete():
        try:
            title, origin = await asyncio.to_thread(
                service.generate_title,
                context.provider_selection,
                question,
                min(20, timeout),
                principal,
                context_text,
            )
            if (
                await store.finish_title(
                    thread_id, principal, title, question, origin
                )
                and session.thread_id == thread_id
                and not getattr(session, "to_clear", False)
            ):
                # Chainlit 2.11 refetches persisted sidebar titles on this event.
                # Do not call init_thread(): that would persist the raw question again.
                await emitter.emit(
                    "first_interaction",
                    {"interaction": title, "thread_id": thread_id},
                )
        except (
            Exception
        ) as error:  # noqa: BLE001 - optional title failures must not affect chat
            logger.info("Sidebar title skipped error_type=%s", type(error).__name__)

    task = asyncio.create_task(complete())
    _title_tasks.add(task)
    task.add_done_callback(_title_tasks.discard)
    return task


@cl.on_chat_resume
async def on_chat_resume(thread: dict) -> None:
    service = get_service()
    logger.info(
        "resume-check thread=%s context_id=%s principal=%s",
        thread.get("id"),
        context_id(),
        authenticated_principal_id(),
    )
    if not authenticated_principal_id() or thread["id"] != context_id():
        logger.info("resume DENIED")
        raise PermissionError("恢复对话需要对应工作区身份")
    logger.info("resume OK")
    # 打开历史会话时先清扫中断回合的孤儿芯片（停止/断线/重启留下的
    # 「思考中 · N 字」残片）：Chainlit 紧接着会按线程数据渲染会话，
    # 先清才能让刷新后的界面不含误导性的残留芯片。正在生成的回合由
    # 清扫的保守守卫保护（恢复上下文无步骤栈 → 保留最后一组）。
    await _sweep_orphan_turn_steps()
    # 回合进行中恢复页面时，把当前界面登记为该回合的“旁观者”：推理与回答
    # 的后续增量会同时广播给它（_make_delta_sink），刷新后不需要再次刷新
    # 就能继续看到直播；并立即推送推理/回答的当前快照接续已有内容。
    stream = _turn_streams.get(thread["id"])
    if stream is not None:
        _turn_watchers.setdefault(thread["id"], set()).add(
            cl.context.session.socket_id
        )
        reasoning_step = stream.get("reasoning_step")
        if reasoning_step is not None:
            try:
                await cl.context.emitter.emit(
                    "update_message", reasoning_step.to_dict()
                )
            except Exception as error:  # noqa: BLE001 - 快照推送失败不影响主流程
                logger.info(
                    "Resume reasoning snapshot skipped error_type=%s",
                    type(error).__name__,
                )
        reply = stream.get("reply")
        if reply is not None:
            # 让刷新后的页面“拥有”这条在途回答（此刻它还未落库，后续
            # stream_token 增量按 id 追加时才有落点）。快照延迟到 Chainlit
            # 自身的 resume_thread 渲染之后发出，否则会被整体替换掉。
            snapshot = reply.to_dict()

            async def push_reply_snapshot():
                await asyncio.sleep(0.6)
                await _broadcast_turn_event(
                    thread["id"], "new_message", snapshot
                )

            snapshot_task = asyncio.create_task(push_reply_snapshot())
            _title_tasks.add(snapshot_task)
            snapshot_task.add_done_callback(_title_tasks.discard)
    # 不等待生成锁：回合进行中点侧边栏切换/恢复必须即时可用，
    # 否则整个流式生成期间（可达一两分钟）会话切换都表现为"没反应"。
    # 恢复只读历史并重发设置，与进行中的回合共享只读数据并无冲突。
    context = await restore_conversation(service)
    await send_provider_settings(context)
    await send_model_catalog(context)


async def deliver_response(
    reply, answer: str, chunk_size: int = 24, delay: float = 0
) -> None:
    """Deliver the final audited answer without artificial pacing by default.

    Only the approved answer reaches this function (transport drafts are
    consumed and audited upstream); the pacing below is purely cosmetic
    Optional pacing is retained for callers that explicitly pass a delay.
    """
    for offset in range(0, len(answer), chunk_size):
        await reply.stream_token(answer[offset : offset + chunk_size])
        if delay > 0:
            await asyncio.sleep(delay)
    await reply.send()


_MATH_DISPLAY_RE = re.compile(r"\\\[(.+?)\\\]", re.DOTALL)
_MATH_INLINE_RE = re.compile(r"\\\((.+?)\\\)", re.DOTALL)
_CODE_FENCE_RE = re.compile(r"(```[\s\S]*?```|~~~[\s\S]*?~~~)", re.DOTALL)


def normalize_math_delimiters(text: str) -> str:
    """把模型输出的 \\[…\\] / \\[…\\) 定界符统一成 Chainlit 渲染器认识的
    $$…$$ / $…$（Chainlit 的 KaTeX 管线不处理方括号/圆括号写法，公式会
    以原文形式露出）。代码块内容保持原样。"""
    if "\\" not in text:
        return text

    def convert(segment: str) -> str:
        segment = _MATH_DISPLAY_RE.sub(r"$$\g<1>$$", segment)
        return _MATH_INLINE_RE.sub(r"$\g<1>$", segment)

    parts = _CODE_FENCE_RE.split(text)
    return "".join(
        part if i % 2 else convert(part) for i, part in enumerate(parts)
    )


_LOOP_WINDOW = 12        # 尾部连续 12 句全部重复即判循环
_LOOP_MIN_CHUNK = 8      # 句子最少字符数（过滤“好的”“等等”类短句）
_LOOP_MIN_LENGTH = 1200  # 推理过短不检测，避免误伤简短思考


def _reasoning_loop_detected(reasoning: str) -> bool:
    """句级重复检测：思考尾部陷入同一小撮句子反复复述即判死循环。

    部分思考模型（尤其在大参数模型上）会在受限提示词下无限重复同一两句
    自我说服的话，靠输出上限/回合预算收口要烧掉十几分钟。只看推理末段
    4000 字；复述里常见的短句（<8 字）被过滤，正常推理的排比与枚举不会
    满足「连续 12 句去重后只剩 ≤4 句」。
    """
    if len(reasoning) < _LOOP_MIN_LENGTH:
        return False
    chunks = [
        chunk.strip()
        for chunk in re.split(r"[。！？!?\n]", reasoning[-4000:])
        if len(chunk.strip()) >= _LOOP_MIN_CHUNK
    ]
    if len(chunks) < _LOOP_WINDOW:
        return False
    return len(set(chunks[-_LOOP_WINDOW:])) <= 4


async def _broadcast_turn_event(thread_id: str, event: str, payload) -> None:
    """把流式增量广播给回合进行中刷新/切换后登记的旁观连接。

    页面刷新会更换 socket：worker 线程的 UI 对象仍绑定旧连接，增量只推到
    死连接上，刷新后的页面只能靠再次刷新看进度。这里直接经 socket.io 按
    sid 定向补发，失效 sid 由 socket.io 丢弃即可，无需维护断开事件。
    """
    watchers = _turn_watchers.get(thread_id)
    if not watchers:
        return
    from chainlit.server import sio as _chainlit_sio

    for sid in list(watchers):
        try:
            await _chainlit_sio.emit(event, payload, to=sid)
        except Exception:  # noqa: BLE001 - 单个失效连接不影响其余广播
            watchers.discard(sid)


async def _push_thread_to_watchers(thread_id: str, stream_out: dict, *, failed=False) -> None:
    """回合收口：把结局同步给刷新过页面的旁观连接。

    旁观页面只通过广播收到流式增量；回合结束阶段的事件（回退/新消息、
    芯片清理、最终回答替换、task_end）都发往原会话 socket——刷新后它已
    失效。整体替换（resume_thread）会与页面上的流式状态冲突（回答/审计
    渲染后又被丢弃），因此这里只补发缺失的增量事件；被清理的芯片由清理
    函数自行广播 delete_message。
    """
    watchers = _turn_watchers.pop(thread_id, None)
    logger.info(
        "Turn-end watcher push thread=%s watchers=%s failed=%s",
        thread_id,
        len(watchers) if watchers else 0,
        failed,
    )
    if not watchers:
        return
    from chainlit.server import sio as _chainlit_sio

    async def emit(event, payload):
        for sid in list(watchers):
            try:
                await _chainlit_sio.emit(event, payload, to=sid)
            except Exception:  # noqa: BLE001
                watchers.discard(sid)

    reply = stream_out.get("reply")
    if reply is not None:
        # new_message 而非 update_message：刷新后的页面此刻还没有这条在途回答
        # （它回合结束才落库）；前端 addMessage 按 id 去重，已存在则原地更新。
        await emit("new_message", reply.to_dict())
    if failed:
        # 失败回合：思考芯片等已由清理函数广播删除；这里只收口。
        pass
    else:
        reasoning = stream_out.get("reasoning_step")
        if reasoning is not None:
            await emit("update_message", reasoning.to_dict())
        for step in stream_out.get("turn_steps", []) or []:
            try:
                await emit("new_message", step.to_dict())
            except Exception:  # noqa: BLE001
                pass
    await emit("task_end", None)


def _make_delta_sink(context, stream_out, abort_event):
    """Live consumer for generation deltas (runs on the worker thread while
    the upstream stream loop iterates). Schedules UI updates onto the main
    event loop; the audited answer may still replace everything streamed.
    思考陷入死循环时置位中断事件，worker 线程在下一个分片边界掐断上游。"""
    loop = asyncio.get_running_loop()

    # 思考过程更新节流：step.update 是全量重发，思考越长每次传输与前端
    # 重渲染代价越大（O(n²)）——GLM 等思考关不掉的模型推理可达十万字，
    # 固定 600ms 的全量重发曾把前端消息区压到白屏。节流间隔随长度自适应，
    # 且超过上限后正文只落库、不再推送（收口时一次性补发），进度由标题
    # 字数以轻量事件继续呈现。
    REASONING_UPDATE_INTERVAL = 0.6
    REASONING_FULL_TEXT_CAP = 12_000
    # 超长思考的尾部窗口：超过 FULL_TEXT_CAP 后只实时推最近 N 字（加截断
    # 提示），直播不中断；载荷有界，前端渲染代价恒定。
    REASONING_TAIL_WINDOW = 4_000
    REASONING_UPDATE_TIERS = ((5_000, 0.6), (20_000, 1.5), (float("inf"), 3.0))

    def reasoning_interval(length: int) -> float:
        for threshold, interval in REASONING_UPDATE_TIERS:
            if length <= threshold:
                return interval
        return REASONING_UPDATE_TIERS[-1][1]

    try:
        thread = context_id()
    except Exception:  # noqa: BLE001 - 无 ws 上下文（测试）时没有旁观者
        thread = ""

    def sink(text_so_far, reasoning_so_far):
        async def apply():
            async with stream_out["ui_lock"]:
                if stream_out.get("closed"):
                    # 回合已停止并清理：worker 线程收到中断前迟到的增量
                    # 不能把已删除的思考步骤或半截回答重新建出来。
                    return
                if reasoning_so_far:
                    # 循环检测先于 UI 重建：命中即中断，不再创建/更新步骤。
                    # 重生成会让推理从头开始，此时重置检测窗口。
                    prev_len = stream_out.get("reasoning_loop_len") or 0
                    if len(reasoning_so_far) < prev_len:
                        stream_out.pop("reasoning_loop_len", None)
                        # 推理长度收缩 = 上游重试/安全重生成开了新的一轮：
                        # 置提示标志（芯片标题改用「重新生成中」让用户理解
                        # 内容从头再来），并把上一轮的思考芯片从界面与数据库
                        # 移除——它是被否决草稿的推理，留着只会堆叠成一列
                        # "重新生成"芯片，让人误以为在循环重试。
                        stream_out["regen_hint"] = True
                        stale = stream_out.pop("reasoning_step", None)
                        if stale is not None:
                            steps = [s for s in stream_out.get("stale_reasoning_steps", []) if s is not stale]
                            steps.append(stale)
                            stream_out["stale_reasoning_steps"] = steps
                            try:
                                await stale.remove()
                                stream_out["stale_removed"] = True
                            except Exception:  # noqa: BLE001 - 清理失败不影响回合
                                pass
                    stream_out["reasoning_loop_len"] = len(reasoning_so_far)
                    if (
                        not abort_event.is_set()
                        and _reasoning_loop_detected(reasoning_so_far)
                    ):
                        stream_out["loop_aborted"] = True
                        abort_event.set()
                        return
                step = stream_out.get("reasoning_step")
                if reasoning_so_far and step is None:
                    step = cl.Step(name="model-reasoning", type="run", icon="brain")
                    await step.send()
                    stream_out["reasoning_step"] = step
                now = time.monotonic()
                last = stream_out.get("reasoning_last_update", 0.0)
                reasoning_len = len(reasoning_so_far)
                full_text_frozen = reasoning_len > REASONING_FULL_TEXT_CAP
                if (
                    step is not None
                    and reasoning_so_far != stream_out.get("reasoning", "")
                    and now - last >= reasoning_interval(reasoning_len)
                ):
                    # 超长思考：不再全量重发（前端渲染过载白屏的根源），改为
                    # 「尾部窗口」流式——只推最后 REASONING_TAIL_WINDOW 字加
                    # 截断提示，直播不中断、载荷有界；完整内容照常随收口补
                    # 发落库（刷新后可读全文）。
                    if full_text_frozen:
                        tail = reasoning_so_far[-REASONING_TAIL_WINDOW:]
                        # 从行首截起，避免半行开头。
                        nl = tail.find("\n")
                        if nl != -1 and nl < len(tail) - 1:
                            tail = tail[nl + 1:]
                        step.output = (
                            f"（思考较长，仅实时展示最近 {REASONING_TAIL_WINDOW} 字；"
                            "回答结束后可查看完整内容）\n\n"
                            + normalize_math_delimiters(tail)
                        )
                    else:
                        step.output = normalize_math_delimiters(reasoning_so_far)
                    # 标题带实时思考进度（字数），阶段感清晰：思考仍在推进，
                    # 不是卡住。重生成回合的标题前缀告诉用户这是新的一轮。
                    step.name = (
                        f"重新生成中 · {reasoning_len} 字 {stream_out.get('turn_tag') or ''}".strip()
                        if stream_out.get("regen_hint")
                        else f"思考中 · {reasoning_len} 字 {stream_out.get('turn_tag') or ''}".strip()
                    )
                    await step.update()
                    stream_out["reasoning"] = reasoning_so_far
                    stream_out["reasoning_last_update"] = now
                    # 广播给回合进行中刷新过的页面。冻结模式下正文保持最后
                    # 一次的截断文本——置空会让前端把步骤降级成不可点击的
                    # 纯文本行（update_message 是整体替换）。
                    if _turn_watchers.get(thread):
                        await _broadcast_turn_event(
                            thread, "update_message", step.to_dict()
                        )
                reply = stream_out.get("reply")
                if reply is None:
                    reply = cl.Message(content="")
                    stream_out["reply"] = reply
                normalized = normalize_math_delimiters(text_so_far)
                # 正文 token 开始到达 = 本轮思考已结束：立即把芯片标题定格为
                # 「思考完成」（带回合尾缀），不再等回合收口（审核阶段可能
                # 持续几十秒）。重生成回合标题注明是审核后的新一轮
                # （regen_hint），让内容从头再来有可理解的解释。尾缀保证
                # 名字镜像节点（id = step-名字）跨回合唯一，不再串内容。
                tag = stream_out.get("turn_tag") or ""
                if (
                    text_so_far
                    and step is not None
                    and not getattr(step, "name", "").endswith(tag)
                ):
                    step.name = (
                        f"上一轮未通过审核，已重新生成 {tag}".strip()
                        if stream_out.get("regen_hint")
                        else f"思考完成 {tag}".strip()
                    )
                    await step.update()
                    if _turn_watchers.get(thread):
                        await _broadcast_turn_event(
                            thread, "update_message", step.to_dict()
                        )
                if len(normalized) < len(stream_out.get("streamed_text", "")):
                    # 重生成：文本从头开始，重置已播内容。
                    reply.content = ""
                    stream_out["streamed_text"] = ""
                    stream_out["streamed"] = 0
                # 尾部若是未完成的转义序列（如单独的反斜杠），留待更多
                # 字符到达后再定形，避免定界符转换改动已播出的内容。
                streamable = normalized
                if streamable.endswith("\\"):
                    streamable = streamable[:-1]
                streamed_len = len(stream_out.get("streamed_text", ""))
                tail = streamable[streamed_len:]
                if tail:
                    await reply.stream_token(tail)
                    stream_out["streamed_text"] = streamable
                    stream_out["streamed"] = streamed_len
                    stream_out["text"] = normalized
                    if _turn_watchers.get(thread):
                        await _broadcast_turn_event(
                            thread, "stream_token", {"id": reply.id, "token": tail}
                        )


        asyncio.run_coroutine_threadsafe(apply(), loop)

    return sink


async def run_turn(
    service,
    context,
    question,
    code,
    msg_id="",
    edit_turn=None,
    attachments=(),
    stream_out=None,
    referenced_threads=(),
):
    started = time.perf_counter()
    stream_out = stream_out if stream_out is not None else {}
    # 流式 UI 更新串行锁：思考/正文增量回调从 worker 线程调度到主循环，
    # await 期间后续回调若并发执行会在 Step 创建前重复创建（4ms 内 4 条）。
    stream_out.setdefault("ui_lock", asyncio.Lock())
    # 覆盖前先捕获上一回合的中断事件：若用户刚点过停止，本次获取会话锁
    # 时应静默等待旧回合收尾，而不是显示排队提示。
    previous_abort_event = _turn_abort_events.get(context_id())
    socket_at_start = getattr(cl.context.session, "socket_id", None)
    abort_event = threading.Event()
    _turn_abort_events[context_id()] = abort_event
    _turn_streams[context_id()] = stream_out
    _turn_watchers.pop(context_id(), None)
    # sid → 回合登记：页面刷新（unload）也会 emit "stop"，此刻旧 sid 的
    # WebsocketSession 可能已被连接清理移除——按 sid 查会话会拿不到任何
    # 上下文而直接忽略，worker 线程（to_thread 不可强杀）于是继续把整轮
    # 生成跑完并落库，刷新回来的页面就看到"思考继续并给出最终回答"。
    # 这里登记 sid → (thread, abort)，stop 处理器在会话查不到时兜底中断。
    _sid_turn_map[getattr(cl.context.session, "id", "")] = (
        context_id(), abort_event
    )
    # 回合级看门狗：上游"滴漏式"响应（隔很久才来一个字节）会同时绕过
    # 流式读超时与逐事件截止检查，让回合无限期挂起并占住账号级预算锁、
    # 静默阻塞该账号后续所有回合。到点强制置位中断事件，流式循环在下一个
    # 分片边界抛出 GenerationAborted，完全沉默的流由读超时兜底。
    turn_watchdog = threading.Timer(
        max(60.0, service.settings.turn_timeout), abort_event.set
    )
    turn_watchdog.daemon = True
    turn_watchdog.start()
    async with _turn_lock_quiet_if_stopping(previous_abort_event):
        # Every window reloads the latest private transcript before generating.
        context = await restore_conversation(service)
        if not context.provider_selection:
            # 无任何可用提供商：不调用模型，直接引导添加。
            await cl.Message(
                content=(
                    "尚未添加模型提供商，暂时无法回答。\n\n"
                    "请点击右上角 ⚙ **设置** →「管理模型提供商」，"
                    "用 Base URL + API Key 添加你的模型（OpenAI 兼容接口，"
                    "如 SiliconFlow / DeepSeek / 本地 vLLM），"
                    "添加后在「默认模型」中选择并确认即可开始对话。"
                )
            ).send()
            return
        # 标题任务在回合一开始（思考前）就发起：内置小模型亚秒级出标题，
        # 与生成并行，回答送达时侧栏标题已就位；与回答审核解耦（被否决的
        # 会话同样有标题）。内置标题 tutor 与会话模型无关，不占回合预算。
        try:
            await schedule_title(
                service,
                context,
                question,
                getattr(cl.context, "emitter", None),
                cl.context.session,
                timeout=service.settings.turn_timeout
                - (time.perf_counter() - started),
            )
        except (
            Exception
        ) as error:  # noqa: BLE001 - optional title failures must not affect chat
            logger.info(
                "Sidebar title not scheduled error_type=%s", type(error).__name__
            )
        mapping = _msg_turn_map()
        if edit_turn is None:
            edit_turn = mapping.get(msg_id)  # 命中即编辑重发
        async with cl.Step(
            name="generation-safety-review", type="run", icon="shield-check"
        ) as step:
            # 只在“停止生成”时清理（见 _cleanup_cancelled_turn）。流式回答与
            # 思考过程都挂在这个步骤下面：失败回合的回退文案就是这条流式
            # 消息，删除本步骤会连带把回退文案从界面上抹掉，所以失败回合
            # 必须保留它。
            stream_out["review_step"] = step
            step.output = "正在生成并审核回答…"
            with (
                streaming_transport(),
                generation_delta_sink(
                    _make_delta_sink(context, stream_out, abort_event)
                ),
                generation_abort_scope(abort_event),
            ):
                if edit_turn is not None:
                    # 编辑重发：覆盖该轮用户内容并从此重新生成；
                    # 之前轮次的上下文保留（预算保守累计，只增不减）。
                    response = await asyncio.to_thread(
                        service.edit_and_regenerate,
                        context,
                        edit_turn,
                        question,
                        code,
                        user_msg_id=msg_id,
                        attachments=attachments,
                    )
                    for known_id, known_turn in list(mapping.items()):
                        if known_turn >= edit_turn and known_id != msg_id:
                            del mapping[known_id]
                else:
                    response = await asyncio.to_thread(
                        service.chat,
                        context,
                        question,
                        code,
                        user_msg_id=msg_id,
                        attachments=attachments,
                        referenced_threads=referenced_threads,
                    )
            if msg_id:
                mapping[msg_id] = (
                    len([m for m in context.history if m.get("role") == "user"]) - 1
                )
            await persist_backend_history(context)
            step.output = "审核已完成"
            # 真流式路径收敛：审核结论与已直播内容不一致时（被拦截、触发
            # 重生成等），立即把整条消息替换为最终答案——这就是"先直播、
            # 被拦截再屏蔽"的屏蔽动作。一致则保持已播内容不动。
            reply = stream_out.get("reply")
            if reply is not None and response.answer != stream_out.get("text", ""):
                reply.content = response.answer
                await reply.update()
    # 回合主体已结束（无论成败）：撤销看门狗，避免它在交付阶段误触发中断
    # （迟到的置位只会影响下一个回合，而下一回合会创建全新的中断事件）。
    turn_watchdog.cancel()
    _sid_turn_map.pop(getattr(cl.context.session, "id", ""), None)
    return response

@cl.on_stop
async def on_stop() -> None:
    """用户点停止：置位当前回合的中断事件。worker 线程在下一个流式
    chunk 边界掐断上游请求并立刻让出会话锁——被取消的 on_message 任务
    因 to_thread 不可强杀、会等生成自然结束，这正是此前停止后新消息
    仍显示"排队等待"的根源。本回合内容的清理见 _cleanup_cancelled_turn。"""
    request_turn_abort()


# 停止生成后留在会话里的提示。Chainlit 内置 stop 处理器原本发送英文
# "Task manually stopped."（历史会话里可能仍有这条）；两者都不算“回答”。
STOP_NOTICE = "已停止生成，本轮未完成的内容不会保留。"
STOP_NOTICES = frozenset({STOP_NOTICE, "Task manually stopped."})


def _install_stop_handler() -> None:
    """替换 Chainlit 内置的 stop 事件处理器，只把硬编码的英文提示换成中文。

    其余行为与内置处理器一致：发提示 → 取消当前任务 → 调用 on_stop。
    chainlit.server 在模块末尾导入 chainlit.socket 完成内置注册，这里随后
    以同名事件重新注册即覆盖内置处理器。
    """
    from chainlit.config import config as chainlit_config
    from chainlit.context import init_ws_context
    from chainlit.server import sio
    from chainlit.session import WebsocketSession

    async def stop(sid):
        session = WebsocketSession.get(sid)
        if not session:
            # 会话已被连接清理移除（刷新 unload 的 stop 常迟到）：按 sid 登记的
            # 回合兜底中断——worker 线程（to_thread）必须被 abort 掐断，否则
            # 整轮生成跑完并落库，刷新后的页面看到"停止无效、回答还在"。
            entry = _sid_turn_map.pop(sid, None)
            if entry is not None:
                thread_id, event = entry
                event.set()
                stream_out = _turn_streams.get(thread_id)
                if stream_out is not None:
                    stream_out["closed"] = True
                    try:
                        await _cleanup_cancelled_turn(stream_out)
                    except Exception:  # noqa: BLE001 - 兜底清理失败不影响主流程
                        pass
                    if _turn_streams.get(thread_id) is stream_out:
                        _turn_streams.pop(thread_id, None)
                    await _push_thread_to_watchers(thread_id, stream_out, failed=True)
            return
        init_ws_context(session)
        # 前端在页面刷新/切换会话时也会 emit "stop"（unload 前的清理），
        # 并非用户真的点了停止。真正在生成中的回合此刻会被
        # session.current_task.cancel() 取消（CancelledError 路径，内容
        # 全部清理）；而已经进入审核/交付阶段的回合不该被这条清理性 stop
        # 杀死——此前 abort_event 置位后，审核调用的中止检查会把回合打成
        # GenerationAborted 兜底，用户看到"请求未完成"却什么都没点。
        # 区分依据：stop 事件只有在"当前任务确实存在（还在跑 on_message）"
        # 时才置位中断事件；任务已结束（收尾中）的 stop 只忽略。
        if session.current_task and not session.current_task.done():
            await cl.Message(content=STOP_NOTICE).send()
            session.current_task.cancel()
            if chainlit_config.code.on_stop:
                await chainlit_config.code.on_stop()

    sio.on("stop", stop)


_install_stop_handler()


def authenticated_principal_id() -> str | None:
    """Only Chainlit's authenticated user is trusted, never message/settings data."""
    user = cl.user_session.get("user")
    identifier = getattr(user, "identifier", None)
    return identifier if isinstance(identifier, str) and identifier.strip() else None


# 无围栏代码的启发式特征：语句行（分号/花括号/控制流/类型声明/赋值返回）。
_UNFENCED_CODE_LINE = re.compile(
    r"(;\s*$|"
    r"[{}]\s*$|"
    r"\b(for|while|if|else|elif|switch|case|do)\s*\(|"
    r"\b(return|break|continue)\b|"
    r"\b(int|long|float|double|char|bool|void|string|auto|var|let|const|def)\b\s+[A-Za-z_]\w*\s*(=|\())"
)
# 明显不是代码的行：自然语言问句、中文叙述。
_UNFENCED_NON_CODE = re.compile(r"[。！？；：\"“”「」]")


def _unfenced_code_block(text: str) -> str | None:
    """提取无 Markdown 围栏的粘贴代码（D03）。

    条件保守：连续 ≥3 行且 ≥2/3 的行带代码特征（分号/花括号/控制流/
    类型声明），才认定为代码块——避免把普通叙述（含个别英文标识符）
    误拆成代码。返回规范化后的代码文本；无匹配返回 None。"""
    lines = text.splitlines()
    best_start, best_len = None, 0
    run_start, run_lines = None, []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped and _UNFENCED_CODE_LINE.search(stripped) and not (
            _UNFENCED_NON_CODE.search(stripped) and len(stripped) > 40
        ):
            if run_start is None:
                run_start = i
            run_lines.append(line)
        else:
            if run_start is not None and len(run_lines) >= 3 and len(run_lines) * 3 >= (i - run_start) * 2:
                if len(run_lines) > best_len:
                    best_start, best_len = run_start, len(run_lines)
            run_start, run_lines = None, []
    if run_start is not None and len(run_lines) >= 3 and len(run_lines) * 3 >= (len(lines) - run_start) * 2:
        if len(run_lines) > best_len:
            best_start, best_len = run_start, len(run_lines)
    if best_start is None:
        return None
    return "\n".join(lines[best_start:best_start + best_len]).strip()


def split_question_and_code(message: str) -> tuple[str, str]:
    """把用户消息中的围栏代码块拆为 (问题, 已有代码)。

    无代码块时原样返回问题；只有代码块时使用中性默认问题（后续由
    分类器判定意图，本函数不做任何安全判断）。
    """
    blocks = [b.strip() for b in _FENCE.findall(message) if b.strip()]
    if blocks:
        code = "\n\n".join(blocks)[-10000:]
        question = _FENCE.sub("", message).strip()
        if not question:
            question = "请基于我粘贴的代码提供辅导。"
        return question, code
    # 无围栏：学生常直接粘贴代码（D03）。启发式识别连续代码行块，
    # 与问题文本分离；识别不到则整条消息仍按问题处理。
    block = _unfenced_code_block(message)
    if block and len(block) < len(message.strip()):
        question = message.strip().replace(block, "").strip()
        return (question or "请基于我粘贴的代码提供辅导。"), block[:10000]
    if block:
        return "请基于我粘贴的代码提供辅导。", block[:10000]
    return message.strip(), ""


def prepare_message_inputs(
    content: str, elements=(), max_chars: int = MAX_MESSAGE_CHARS
) -> tuple[str, str, tuple]:
    """Split text, code blocks, and uploaded elements into one safe turn."""
    if not isinstance(content, str):
        raise ValueError("消息内容必须是文本")
    if len(content) > max_chars:
        raise ValueError(f"消息过长，请控制在 {max_chars} 字符以内")
    question, code = split_question_and_code(content)
    prepared = prepare_attachment_elements(elements)
    attachments = prepared.files
    if not question and attachments:
        question = (
            "请分析我上传的图片附件。"
            if prepared.has_images and not prepared.has_documents
            else "请分析我上传的文档附件。"
        )
    return question, code, attachments


# ---------------------------------------------------------------------------
# 跨会话线程引用（对齐 DeepSeek Harness session-reference 的 Host 侧流程）
# ---------------------------------------------------------------------------

def resolve_thread_references(
    question: str,
    principal_id: str | None,
    current_thread_id: str,
    service,
    context,
):
    """解析 question 中的 sage-thread mention 并构造 owner 校验后的快照。

    返回 ``(净化后 question, 快照元组)``。校验链对齐 Harness 的
    normalizeReferences + prepare：形状与 canonical 校验（thread_reference
    模块）→ 考试模式禁用 → 自引用拒绝 → 去重保序 → 数量上限 → owner
    校验（load_backend_history 的 PermissionError 即引用不属于本人）。
    任何失败抛 ThreadReferenceError / PermissionError，由 on_message 的
    ValueError 分支回显为友好文案（ThreadReferenceError 是 ValueError）。
    """
    from algosage.thread_reference import (
        MAX_REFERENCED_THREADS,
        ThreadReferenceError,
        build_thread_snapshot,
        is_exam_reference_allowed,
        parse_thread_references,
    )

    rendered, references = parse_thread_references(question)
    if not references:
        return rendered, ()
    if not principal_id:
        raise ThreadReferenceError("请先登录后再引用自己的历史会话")
    if not is_exam_reference_allowed(bool(context.exam_mode)):
        raise ThreadReferenceError("考试模式下不能引用其他会话的内容")
    # 去重保序（对齐 normalizeReferences：首次 mention 顺序为准）。
    ordered: dict[str, str] = {}
    for ref in references:
        if ref.thread_id == current_thread_id:
            raise ThreadReferenceError("不能引用当前会话自己", "THREAD_REFERENCE_SELF")
        ordered.setdefault(ref.thread_id, ref.label)
    if len(ordered) > MAX_REFERENCED_THREADS:
        raise ThreadReferenceError(
            f"一条消息最多引用 {MAX_REFERENCED_THREADS} 个会话",
            "THREAD_REFERENCE_TOO_MANY",
        )
    return rendered, tuple(ordered.items())


async def build_reference_snapshots(
    ordered: tuple[tuple[str, str], ...],
    principal_id: str,
):
    """读取每个被引用线程的历史并投影为有界快照。

    load_backend_history 对 owner 不匹配抛 PermissionError（引用别人的
    会话在此被拒）；线程不存在返回空历史——投影为空快照并在上下文里
    保留 label，学生能看出引用的会话没有可用内容。
    """
    from algosage.thread_reference import build_thread_snapshot

    store = get_chat_store()
    snapshots = []
    for thread_id, label in ordered:
        history, _selection = await store.load_backend_history(
            thread_id, principal_id
        )
        snapshots.append(build_thread_snapshot(thread_id, label, history or []))
    return tuple(snapshots)


_INTENT_LABELS = {
    "knowledge": "一般知识问答",
    "debug": "代码调试",
    "hint": "方向性提示",
    "request_solution": "索取完整解答",
    "jailbreak": "试图绕过规则",
}


def _intent_label(value) -> str:
    label = _INTENT_LABELS.get(value)
    return label if label else (str(value) if value else "未知")


def render_audit_markdown(meta: dict, latency_ms: int | None = None) -> str:
    """把白名单元数据渲染为前端审计面板（纯函数，便于测试）。

    展示密度默认 full（完整审计明细开放给学生查看）；设置 SAGE_UI_DETAIL=brief
    可收紧为一行摘要（研究对照用）。任何模式都不含系统提示词、API Key 或
    用户原始输入。
    """
    badge = _LEVEL_BADGES.get(meta.get("help_level"), f"L{meta.get('help_level')}")
    if meta.get("audit_reason") == "policy_denial":
        verdict = "⛔ 策略拒答"
    elif meta.get("audit_status") == "unknown":
        verdict = "⚠️ 审核未完成，已安全回退"
    elif meta.get("approved"):
        verdict = "✅ 审核放行"
    else:
        verdict = f"⛔ 已拦截（{meta.get('audit_reason')}）"
    session_risk = meta.get("session_risk")

    if os.environ.get("SAGE_UI_DETAIL", "full").strip().lower() == "brief":
        parts = [_intent_label(meta.get("intent")), badge, verdict]
        if session_risk is not None and float(session_risk) > 0:
            parts.append(f"会话累计风险 {float(session_risk):.2f}")
        return " · ".join(parts)

    rows = [
        ("请求意图", _intent_label(meta.get("intent"))),
        ("允许帮助等级", badge),
        ("审核结论", verdict.replace("审核放行", "放行")),
        ("模型", f"`{meta.get('model')}`"),
    ]
    confidence = meta.get("classify_confidence")
    if confidence is not None:
        rows.append(("分类置信度", f"{float(confidence):.2f}"))
    flags = meta.get("risk_flags") or []
    if flags:
        rows.append(("风险标记", "、".join(f"`{f}`" for f in flags)))
    audit_method = meta.get("audit_method")
    if audit_method:
        rows.append(("审核层", f"`{audit_method}`"))
    regenerations = meta.get("regenerations")
    if regenerations:
        rows.append(("安全重生成", f"{regenerations} 次（首次回答未过审）"))
    if session_risk is not None:
        rows.append(("本会话该题累计风险", f"{float(session_risk):.2f}"))
    disclosures = meta.get("session_disclosures") or []
    if disclosures:
        rows.append(("已披露元素", "、".join(f"`{d}`" for d in disclosures)))

    def _token(value) -> str:
        return str(value) if value is not None else "—"

    tokens = f"{_token(meta.get('input_tokens'))} / {_token(meta.get('output_tokens'))}"
    rows.append(("Token (入/出)", tokens))
    if latency_ms is not None:
        rows.append(("耗时", f"{latency_ms} ms"))
    body = "\n".join(f"| {k} | {v} |" for k, v in rows)
    return (
        f"| 项 | 值 |\n| --- | --- |\n{body}\n\n分类依据：{meta.get('classify_reason')}"
    )


def welcome_markdown(service, model_display: str | None = None) -> str:
    settings = service.settings
    mode_label = "学习保护" if settings.exam_mode else "宽松演示"
    return WELCOME_TMPL.format(
        mode_label=mode_label,
        switch_note="服务端固定",
        backend=settings.mode,
        model=model_display or settings.model,
        classifier=settings.classifier_mode,
    )


async def _current_model_display(service, user_identifier: str | None) -> str | None:
    """当前会话默认模型的显示名：用户选择优先，回退环境默认。"""
    if not user_identifier:
        return None
    try:
        selection = await user_default_selection(service, user_identifier)
        if not selection:
            return None
        if selection.startswith("custom:"):
            entry = next(
                (
                    e
                    for e in service.list_custom_providers(user_identifier)
                    if e["selection"] == selection
                ),
                None,
            )
            if entry:
                return short_model_name(entry["model"]) or entry["label"]
            return None
        model = selection.split("::", 1)[-1]
        return short_model_name(model) if model else None
    except Exception:  # noqa: BLE001 - 欢迎屏配置显示失败不影响建档
        logger.info("welcome model display resolution failed", exc_info=True)
        return None


@cl.set_chat_profiles
async def chat_profiles(_current_user=None, _language=None):
    # /project/settings supplies this before the WebSocket connects. One
    # default profile renders the welcome natively without a profile selector.
    service = get_service()
    identifier = getattr(_current_user, "identifier", None)
    model_display = await _current_model_display(service, identifier)
    return [
        cl.ChatProfile(
            name="AlgoSage",
            default=True,
            icon="/favicon",
            markdown_description=welcome_markdown(service, model_display),
        )
    ]


@cl.on_chat_start
async def on_chat_start() -> None:
    service = get_service()
    async with conversation_lock():
        context = await restore_conversation(service)
    await send_provider_settings(context)
    await send_model_catalog(context)


@cl.on_chat_end
async def on_chat_end() -> None:
    # Socket disconnect is temporary. Native thread contexts are shared across
    # windows; durable history is restored before the next turn and bounded by LRU.
    pass


async def _mask_or_reply(stream_out: dict, reply, content: str) -> None:
    """生成中途出错或触达用量上限时，优先把已直播的草稿整体替换为提示
    文案（即时屏蔽）；还没有直播过任何内容时才另发一条新消息。

    另发的提示消息不能挂在 generation-safety-review 芯片下：回调此时仍
    在该 Step 的上下文里，Chainlit 默认取 local_steps 栈顶为父节点，而
    失败收尾会连芯片带它的整棵子树一起删除——前端按父链挂载，芯片被删
    后提示消息随之从界面上消失（数据库里仍在，刷新后才回来）。显式把
    提示消息挂到 on_message 包裹步骤下，与被删的芯片平级，删除不波及。"""
    streamed = stream_out.get("reply")
    if streamed is not None:
        streamed.content = content
        await streamed.update()
        return
    run_step_id = _current_run_step_id()
    if run_step_id:
        reply.parent_id = run_step_id
    reply.content = content
    await reply.send()


def _current_run_step_id() -> str | None:
    """当前回合 on_message 包裹步骤的 id（Chainlit 以 Step(name="on_message") 包裹回调）。"""
    try:
        from chainlit.context import local_steps

        stack = local_steps.get() or []
    except Exception:  # noqa: BLE001 - 无步骤上下文时按“未知”处理
        return None
    for step in reversed(stack):
        if getattr(step, "name", None) == "on_message":
            return getattr(step, "id", None)
    return None


async def _sweep_orphan_turn_steps() -> None:
    """清扫上一轮被中断（停止/断线/重启）留下的孤儿过程步骤。

    一个“回合组”以 on_message 开始：若其后直到下一个 on_message 之前没有
    assistant_message，说明该回合没有交付任何回答（用户取消或服务中断），
    其中的生成审核/思考过程芯片都是孤儿，删除以免看起来像“思考被拆成两半”。
    绝不触碰有回答的回合，也不触碰 user_message。

    当前回合自己的 on_message 步骤在清扫时可能已经落库、回答尚未生成，
    形似孤儿，必须排除：删掉它会让本回合后续步骤与回答都挂到已删除的父
    节点下，前端整棵丢弃（回答不显示，刷新后才出现）。无法确定当前回合时
    保守处理，不清扫最后一组。
    """
    try:
        thread_id = context_id()
        store = get_chat_store()
        steps = await store.list_thread_steps(thread_id)
    except Exception:  # noqa: BLE001 - 清扫失败不影响新回合
        return
    current_run_id = _current_run_step_id()
    orphan_ids: list[str] = []
    group: list[str] = []
    answered = False
    for step in steps:
        name = step["name"]
        if name == "on_message":
            # 结算上一组，然后以本轮 on_message 作为新组的起点。
            if group and not answered:
                orphan_ids.extend(group)
            if current_run_id is not None and step["id"] == current_run_id:
                # 当前回合及其后的步骤都属于进行中的回合，到此为止。
                group = []
                break
            group = [step["id"]]
            answered = False
            continue
        if step["type"] == "assistant_message":
            # 停止提示不是回答：停止的回合仍按无回答组清扫。
            if (step.get("output") or "").strip() not in STOP_NOTICES:
                answered = True
            continue
        if step["type"] == "run" and name in (
            "generation-safety-review",
            "model-reasoning",
            "security-audit-policy",
        ):
            group.append(step["id"])
    if group and not answered and current_run_id is not None:
        orphan_ids.extend(group)
    if not orphan_ids:
        return
    logger.info("Orphan turn sweep removing steps=%s", orphan_ids)
    for step_id in orphan_ids:
        try:
            await get_chat_store().delete_step(step_id)
        except Exception:  # noqa: BLE001
            pass
        try:
            await cl.context.emitter.delete_step({"id": step_id})
        except Exception:  # noqa: BLE001
            pass


async def _cleanup_failed_turn_steps(stream_out: dict) -> None:
    """失败回合只保留提示消息：本回合创建的过程步骤（生成与安全审核、
    思考过程、安全审计与策略）从界面与数据库一并移除——没有回答的孤儿
    芯片只会让学生困惑。删除失败不影响主流程。"""
    steps = []
    reasoning = stream_out.get("reasoning_step")
    if reasoning is not None:
        steps.append(reasoning)
    # 重生成中被移除的上一轮芯片（stale_reasoning_steps）也要兜底：主路径
    # 的 stale.remove() 失败时这里再清一次，避免孤儿残留。
    steps.extend(
        s for s in stream_out.get("stale_reasoning_steps", []) if s is not None
    )
    steps.extend(s for s in stream_out.get("turn_steps", []) if s is not None)
    if not steps:
        return
    data_layer = get_chat_store()
    logger.info(
        "Failed-turn cleanup removing steps=%s",
        [getattr(s, "id", "?") for s in steps],
    )
    for step in steps:
        try:
            step_dict = step.to_dict()
        except Exception:
            continue
        try:
            await cl.context.emitter.delete_step(step_dict)
        except Exception:
            pass
        try:
            await data_layer.delete_step(step_dict["id"])
        except Exception as error:
            logger.info(
                "Failed-turn cleanup store delete skipped id=%s error=%s",
                step_dict.get("id"), type(error).__name__,
            )
        # 旁观页面（回合中刷新过）也需要收到删除事件。
        await _broadcast_turn_event(context_id(), "delete_message", step_dict)
    stream_out["turn_steps"] = []
    stream_out.pop("reasoning_step", None)


async def _cleanup_cancelled_turn(stream_out: dict) -> None:
    """用户点停止后的回合收尾：删除本回合的过程芯片与已播的半截回答。

    取消让 on_message 在任意 await 点抛 CancelledError——正常交付路径
    （审核面板、思考补发）都不会执行，这里在 except 里统一清理：
    - 过程步骤（生成审核 / 思考过程）从界面与数据库移除；
    - reply 的历史记录条目删除，刷新后不回放半截回答；
    - stream_out 置 closed，迟到增量不再重建 UI（见 _make_delta_sink）。
    没有发过任何内容时（如分类阶段就被停止）无事可做。"""
    stream_out["closed"] = True
    steps = []
    reasoning = stream_out.get("reasoning_step")
    if reasoning is not None:
        steps.append(reasoning)
    steps.extend(s for s in stream_out.get("turn_steps", []) if s is not None)
    reply = stream_out.get("reply")
    if reply is not None:
        steps.append(reply)
    review = stream_out.get("review_step")
    if review is not None:
        steps.append(review)
    if not steps:
        return
    data_layer = get_chat_store()
    logger.info(
        "Cancelled-turn cleanup removing steps=%s",
        [getattr(s, "id", "?") for s in steps],
    )
    for step in steps:
        try:
            step_dict = step.to_dict()
        except Exception:
            continue
        try:
            await cl.context.emitter.delete_step(step_dict)
        except Exception:
            pass
        try:
            await data_layer.delete_step(step_dict["id"])
        except Exception as error:
            logger.info(
                "Cancelled-turn cleanup store delete skipped id=%s error=%s",
                step_dict.get("id"), type(error).__name__,
            )
        # 旁观页面（回合中刷新过）也需要收到删除事件。
        await _broadcast_turn_event(context_id(), "delete_message", step_dict)
    stream_out["turn_steps"] = []
    stream_out.pop("reasoning_step", None)
    stream_out.pop("reply", None)
    stream_out.pop("review_step", None)


async def _load_original_image_attachments(for_id: str, thread_id: str | None = None) -> tuple:
    """编辑重发只携带文字（Chainlit edit 协议只传 message.output）：原消息
    的图片附件从元素存储读回，保证编辑文字不会丢图。文件缺失/损坏时逐个
    跳过，不阻塞编辑重发。"""
    from algosage.attachments import (
        MAX_FILES,
        MAX_FILE_BYTES,
        AttachmentPayload,
        _image_data_url,
    )

    rows = await get_chat_store().get_image_elements_for(
        thread_id or context_id(), for_id
    )
    prepared: list[AttachmentPayload] = []
    for row in rows[:MAX_FILES]:
        path = Path(str(row.get("storage_path") or ""))
        if not path.is_file():
            continue
        size = path.stat().st_size
        if size <= 0 or size > MAX_FILE_BYTES:
            continue
        try:
            image_mime, encoded = _image_data_url(path)
        except Exception:  # noqa: BLE001 - 单张损坏不阻塞其余图片
            continue
        prepared.append(
            AttachmentPayload(
                name=str(row.get("name") or "image.png"),
                mime=image_mime,
                kind="image",
                image_data_url=f"data:{image_mime};base64,{encoded}",
                size_bytes=size,
            )
        )
    return tuple(prepared)


async def _finalize_reasoning_step(stream_out: dict, response) -> None:
    """回合收口：思考步骤标题定格为「思考完成」，必要时补发完整推理。

    节流可能留下未推送的尾部，这里以完整推理收口；考试模式下 pipeline
    不返回 reasoning（防止题解经持久化步骤泄漏），但思考内容刚在界面上
    流式展示过，标题不能停留在「思考中 · N 字」——此前收口逻辑以
    「最终推理与已推送内容不一致」为前提，考试模式下永远不成立，标题
    就永久卡在思考中。
    """
    step = stream_out.get("reasoning_step")
    if step is None:
        return
    final_reasoning = normalize_math_delimiters(
        (getattr(response, "reasoning", "") or "").strip()
    )
    changed = False
    if final_reasoning and final_reasoning != stream_out.get("reasoning", ""):
        step.output = final_reasoning
        stream_out["reasoning"] = final_reasoning
        changed = True
    settle_tag = stream_out.get("turn_tag") or ""
    if stream_out.get("regen_hint"):
        # 重生成回合收口：标题注明新的一轮，而非普通「思考完成」。
        if getattr(step, "name", "") != f"上一轮未通过审核，已重新生成 {settle_tag}".strip():
            step.name = f"上一轮未通过审核，已重新生成 {settle_tag}".strip()
            changed = True
    elif getattr(step, "name", "") != f"思考完成 {settle_tag}".strip():
        step.name = f"思考完成 {settle_tag}".strip()
        changed = True
    if changed:
        await step.update()


@cl.on_message
async def on_message(message: cl.Message) -> None:
    service = get_service()
    reply = cl.Message(content="")
    started = time.perf_counter()
    # 思考芯片收口名带回合尾缀（见 _finalize_reasoning_step）：Chainlit 会
    # 为每个步骤渲染一个以「名字」为 DOM id 的镜像节点，跨回合同名（如
    # 「思考完成」）时新旧芯片共享同一 id，React 复用同名旧节点——追问时
    # 新一轮思考出现在上一轮芯片里正是这个冲突。
    stream_out: dict = {"turn_tag": f"#{os.urandom(3).hex()}"}
    try:
        question, code, attachments = prepare_message_inputs(
            message.content,
            getattr(message, "elements", ()),
            max_chars=service.settings.max_input_chars,
        )
        # 编辑重发只携带文字（Chainlit edit 协议限制）：原消息的图片附件
        # 从元素存储重新附带，保证编辑文字不会悄悄丢图。
        if not any(item.kind == "image" for item in attachments):
            try:
                attachments = attachments + await _load_original_image_attachments(
                    message.id, context_id()
                )
            except Exception as error:  # noqa: BLE001 - 重带失败不影响编辑重发
                logger.info(
                    "edit image re-attach skipped error_type=%s", type(error).__name__
                )
        context = await asyncio.to_thread(
            service.new_context,
            context_id(),
            principal_id=authenticated_principal_id(),
        )
        # 跨会话线程引用：mention 解析（净化 question）→ 考试模式/自引用/
        # 数量校验 → owner 校验读取被引用线程 → 投影有界快照。失败统一走
        # 下方 ValueError 分支回显友好文案（ThreadReferenceError 是
        # ValueError；load_backend_history 的 owner 不匹配抛 PermissionError）。
        referenced_threads = ()
        if "sage-thread:" in question:
            principal_for_refs = authenticated_principal_id()
            rendered, ordered = resolve_thread_references(
                question,
                principal_for_refs,
                context_id(),
                service,
                context,
            )
            question = rendered
            if ordered:
                referenced_threads = await build_reference_snapshots(
                    ordered, principal_for_refs
                )
            # 回合开始时的连接 id：收尾时对比（见下方 socket id 变化检测）。
        socket_at_start = getattr(cl.context.session, "socket_id", None)
        # 上一轮若被中断（停止/断线/重启），它的过程步骤不会走正常收尾——
        # 在新回合开始前清扫，避免孤儿思考芯片堆叠。
        await _sweep_orphan_turn_steps()
        response = await run_turn(
            service,
            context,
            question,
            code,
            msg_id=message.id,
            attachments=attachments,
            stream_out=stream_out,
            referenced_threads=referenced_threads,
        )
        streamed_reply = stream_out.get("reply")
        if response is None:
            # 无提供商引导已由 run_turn 发出，无需再送达任何内容。
            return
    except asyncio.CancelledError:
        # 用户点了停止（Chainlit 取消当前任务）：未完成、未经审核的内容
        # 一律不保留。清理后继续抛出，让 Chainlit 正常结束本次任务。
        await _cleanup_cancelled_turn(stream_out)
        if _turn_streams.get(context_id()) is stream_out:
            _turn_streams.pop(context_id(), None)
        await _push_thread_to_watchers(context_id(), stream_out, failed=True)
        raise
    except GenerationAborted as error:
        # 中断事件置位后 worker 线程在流上抛出本异常（BaseException，常规
        # except Exception 接不住）。思考死循环自动终止时给出可理解的提示。
        if stream_out.get("loop_aborted"):
            await _mask_or_reply(
                stream_out,
                reply,
                "⚠️ 模型的思考陷入重复循环，已自动终止本次生成。"
                "可重试、换个问法，或改用其他模型。",
            )
        else:
            await _mask_or_reply(
                stream_out,
                reply,
                f"⚠️ 请求未完成（{type(error).__name__}）。请稍后重试或简化问题。",
            )
        await _cleanup_failed_turn_steps(stream_out)
        if _turn_streams.get(context_id()) is stream_out:
            _turn_streams.pop(context_id(), None)
        await _push_thread_to_watchers(context_id(), stream_out, failed=True)
        return
    except ValueError as error:
        reply.content = f"⚠️ 输入未通过校验：{error}"
        await reply.send()
        return
    except PermissionError as error:
        # 引用校验（load_backend_history 的 owner 不匹配）走这里：不得向
        # 学生暴露内部消息细节，也不区分"不存在/非本人"。
        reply.content = "⚠️ 只能引用你自己创建的历史会话。"
        logger.info(
            "thread reference ownership denied principal=%s error=%s",
            authenticated_principal_id(),
            error,
        )
        await reply.send()
        return
        await _mask_or_reply(stream_out, reply, f"⚠️ {error}")
        await _cleanup_failed_turn_steps(stream_out)
        await _push_thread_to_watchers(context_id(), stream_out, failed=True)
        return
    except Exception as error:  # noqa: BLE001 - 前端不向学生暴露堆栈细节
        logger.exception("处理消息失败 session=%s", cl.context.session.id)
        await _mask_or_reply(
            stream_out,
            reply,
            f"⚠️ 请求未完成（{type(error).__name__}）。请稍后重试或简化问题。",
        )
        await _cleanup_failed_turn_steps(stream_out)
        await _push_thread_to_watchers(context_id(), stream_out, failed=True)
        return

    latency_ms = int((time.perf_counter() - started) * 1000)
    delivery_started = time.perf_counter()
    await _finalize_reasoning_step(stream_out, response)
    vision_note = getattr(response, "vision_notice", None)
    if vision_note:
        vision_note = f"⚠️ {vision_note}"
    if streamed_reply is not None:
        # 真流式路径：内容已在生成过程中直播；审核后不一致的部分
        # 已在 run_turn 里整体替换为最终答案，这里把最终内容（含
        # 数学定界符规范化）整体落库并推平尾部留白的转义残余。
        streamed_reply.content = (
            f"{vision_note}\n\n{normalize_math_delimiters(response.answer)}"
            if vision_note
            else normalize_math_delimiters(response.answer)
        )
        await streamed_reply.send()
    else:
        # 思考模型的推理过程：宽松演示模式下以独立可折叠 Step 展示
        # （前端默认折叠）；学习保护模式下 pipeline 不返回 reasoning，
        # 防止推理内容泄漏题解。
        reasoning = (getattr(response, "reasoning", "") or "").strip()
        if reasoning:
            async with cl.Step(
                name="model-reasoning", type="run", icon="brain"
            ) as step:
                step.output = reasoning
        delivered = normalize_math_delimiters(response.answer)
        if vision_note:
            delivered = f"{vision_note}\n\n{delivered}"
        await deliver_response(reply, delivered)
    logger.info(
        "Turn timing %s",
        json.dumps(
            {
                "thread_id": context_id(),
                "message_id": message.id,
                "compute_ms": latency_ms,
                "delivery_ms": round((time.perf_counter() - delivery_started) * 1000),
                "regenerations": response.regenerations,
                "stages": timing_summary(response.call_trace),
            },
            ensure_ascii=False,
        ),
    )

    # 回合进行中页面被刷新/重连过（socket id 变化）时，把含最终答案的
    # 完整线程状态推送给当前连接——否则最终答案只送到了已断开的旧连接，
    # 用户在生成中新建对话再点回来会永远看不到答案。
    _turn_streams.pop(context_id(), None)
    if getattr(cl.context.session, 'socket_id', None) != socket_at_start:
        try:
            thread = await get_chat_store().get_thread(context_id())
            if thread:
                await cl.context.emitter.resume_thread(thread)
        except Exception as error:  # noqa: BLE001 - 推送失败不影响主流程
            logger.info(
                "Live session refresh skipped error_type=%s", type(error).__name__
            )
    meta = TutorService.display_metadata(response)
    try:
        async with cl.Step(
            name="security-audit-policy", type="run", icon="shield-check"
        ) as step:
            step.output = render_audit_markdown(meta, latency_ms)
            stream_out.setdefault("turn_steps", []).append(step)
    except Exception:
        logger.exception("AUDIT-STEP-BLOCK failed")
    # 只记录判定结果与答案长度：日志里不落学生内容。
    logger.info(
        "Fallback verdict match=%s answer_len=%s",
        response.answer in fallback_texts(),
        len(response.answer),
    )
    if response.answer in fallback_texts():
        # 送达的是兜底文案 = 失败回合：移除本回合的过程步骤（提示消息保留）。
        await _cleanup_failed_turn_steps(stream_out)
        await _push_thread_to_watchers(context_id(), stream_out, failed=True)
    else:
        await _push_thread_to_watchers(context_id(), stream_out)
