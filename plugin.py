from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import logging
from pathlib import Path
import re
import sys
import time
from typing import Any

from catgirl.plugins import PluginAction, PluginEvent, PluginResult


VENDOR_DIR = Path(__file__).resolve().parent / "vendor"
if str(VENDOR_DIR) not in sys.path:
    sys.path.insert(0, str(VENDOR_DIR))

import a2s  # noqa: E402


LOGGER = logging.getLogger("catgirl.plugin.steam_server_monitor")
DIGITS_PATTERN = re.compile(r"^\d+$")
GROUP_CONVERSATION_PATTERN = re.compile(r"^qq:\d+:group:(\d+)$")
TIME_WINDOW_PATTERN = re.compile(
    r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$"
)
GROUP_ADMIN_ROLES = {"owner", "admin"}
MAX_WATCHED_PLAYERS_PER_GROUP = 100
MAX_WHITELIST_PLAYERS_PER_GROUP = 100
MAX_PLAYER_NAME_LENGTH = 80
WATCH_ADD_COMMAND = "/关注玩家"
WATCH_REMOVE_COMMAND = "/取消关注玩家"
WATCH_LIST_COMMAND = "/关注玩家列表"
WATCH_CLEAR_COMMAND = "/清空关注玩家"
WHITELIST_ADD_COMMAND = "/添加白名单玩家"
WHITELIST_REMOVE_COMMAND = "/移除白名单玩家"
WHITELIST_LIST_COMMAND = "/白名单玩家列表"
WHITELIST_CLEAR_COMMAND = "/清空白名单玩家"


@dataclass(frozen=True)
class ServerSpec:
    label: str
    host: str
    port: int

    @property
    def key(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass
class ServerSnapshot:
    online: bool
    error: str = ""
    server_name: str = ""
    map_name: str = ""
    player_count: int = 0
    max_players: int = 0
    ping_ms: int = 0
    players: list[PlayerSnapshot] | None = None
    player_error: str = ""


@dataclass(frozen=True)
class PlayerSnapshot:
    name: str
    duration_seconds: int


def _clean_inline(value: Any, limit: int = 120) -> str:
    text = " ".join(str(value or "").replace("\x00", "").split())
    return text[:limit]


def _error_text(exc: BaseException) -> str:
    detail = _clean_inline(exc, 200)
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


def parse_servers(raw: str) -> list[ServerSpec]:
    servers: list[ServerSpec] = []
    seen: set[str] = set()
    seen_labels: set[str] = set()
    for line_number, raw_line in enumerate(str(raw).splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 3:
            raise ValueError(f"服务器列表第 {line_number} 行格式错误")
        label, host, port_text = parts
        if not label or not host:
            raise ValueError(f"服务器列表第 {line_number} 行缺少名称或地址")
        try:
            port = int(port_text)
        except ValueError as exc:
            raise ValueError(f"服务器列表第 {line_number} 行端口不是数字") from exc
        if not 1 <= port <= 65535:
            raise ValueError(f"服务器列表第 {line_number} 行端口超出范围")
        server = ServerSpec(_clean_inline(label, 80), _clean_inline(host, 253), port)
        if server.key in seen:
            raise ValueError(f"服务器列表包含重复地址：{server.key}")
        label_key = server.label.casefold()
        if label_key in seen_labels:
            raise ValueError(f"服务器列表包含重复名称：{server.label}")
        seen.add(server.key)
        seen_labels.add(label_key)
        servers.append(server)
    if not servers:
        raise ValueError("服务器列表不能为空")
    return servers


def _parse_group_ids(raw: str, setting_name: str) -> set[str]:
    group_ids: set[str] = set()
    for line_number, raw_line in enumerate(str(raw).splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        for token in re.split(r"[\s,，;；]+", line):
            group_id = token.strip()
            if not group_id:
                continue
            if not DIGITS_PATTERN.fullmatch(group_id):
                raise ValueError(
                    f"{setting_name}第 {line_number} 行包含无效群号：{group_id}"
                )
            group_ids.add(group_id)
    return group_ids


def parse_group_whitelist(raw: str) -> set[str]:
    return _parse_group_ids(raw, "群聊白名单")


def parse_manual_query_only_groups(raw: str) -> set[str]:
    return _parse_group_ids(raw, "仅手动查询群")


def parse_join_leave_only_groups(raw: str) -> set[str]:
    return _parse_group_ids(raw, "仅玩家进出播报群")


def parse_watch_admin_user_ids(raw: str) -> set[str]:
    return _parse_group_ids(raw, "关注名单管理员 QQ")


def parse_group_notification_windows(
    raw: str, whitelist: set[str]
) -> dict[str, list[tuple[int, int]]]:
    windows: dict[str, list[tuple[int, int]]] = {}
    for line_number, raw_line in enumerate(str(raw).splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 2:
            raise ValueError(f"群自动提醒时间段第 {line_number} 行格式错误")
        group_id, raw_window = parts
        if not DIGITS_PATTERN.fullmatch(group_id):
            raise ValueError(f"群自动提醒时间段第 {line_number} 行群号无效")
        if group_id not in whitelist:
            raise ValueError(
                f"群自动提醒时间段第 {line_number} 行群号未加入白名单"
            )
        match = TIME_WINDOW_PATTERN.fullmatch(raw_window)
        if match is None:
            raise ValueError(
                f"群自动提醒时间段第 {line_number} 行时间格式错误，"
                "应为 HH:MM-HH:MM"
            )
        start_hour, start_minute, end_hour, end_minute = map(int, match.groups())
        start = start_hour * 60 + start_minute
        end = end_hour * 60 + end_minute
        window = (start, end)
        if window not in windows.setdefault(group_id, []):
            windows[group_id].append(window)
    return windows


def _time_window_is_active(window: tuple[int, int], minute: int) -> bool:
    start, end = window
    if start == end:
        return True
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def _automatic_notification_allowed(
    conversation_id: str,
    windows: dict[str, list[tuple[int, int]]],
    now: datetime | None = None,
) -> bool:
    match = GROUP_CONVERSATION_PATTERN.fullmatch(conversation_id)
    if match is None:
        return True
    group_windows = windows.get(match.group(1))
    if not group_windows:
        return True
    current = now or datetime.now().astimezone()
    minute = current.hour * 60 + current.minute
    return any(_time_window_is_active(window, minute) for window in group_windows)


def _can_manage_player_lists(settings: dict[str, Any], event: PluginEvent) -> bool:
    metadata = getattr(event, "metadata", {})
    if not isinstance(metadata, dict):
        return False
    sender_role = str(metadata.get("sender_role") or "").strip().casefold()
    if sender_role in GROUP_ADMIN_ROLES:
        return True
    user_id = str(
        getattr(event, "user_id", "") or metadata.get("user_id") or ""
    ).strip()
    return user_id in parse_watch_admin_user_ids(
        str(settings.get("watch_admin_user_ids", ""))
    )


def _validated_player_name(value: Any) -> str:
    name = " ".join(str(value or "").replace("\x00", "").split())
    if not name:
        raise ValueError("玩家名称不能为空")
    if len(name) > MAX_PLAYER_NAME_LENGTH:
        raise ValueError(f"玩家名称不能超过 {MAX_PLAYER_NAME_LENGTH} 个字符")
    return name


def _normalized_group_player_lists(value: Any) -> dict[str, list[str]]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, list[str]] = {}
    for raw_group_id, raw_names in value.items():
        group_id = str(raw_group_id).strip()
        if not DIGITS_PATTERN.fullmatch(group_id) or not isinstance(raw_names, list):
            continue
        names: list[str] = []
        seen: set[str] = set()
        for raw_name in raw_names:
            try:
                name = _validated_player_name(raw_name)
            except ValueError:
                continue
            key = name.casefold()
            if key in seen:
                continue
            names.append(name)
            seen.add(key)
            if len(names) >= MAX_WATCHED_PLAYERS_PER_GROUP:
                break
        if names:
            result[group_id] = names
    return result


def parse_group_server_routes(
    raw: str, servers: list[ServerSpec], whitelist: set[str]
) -> dict[str, set[str]]:
    routes: dict[str, set[str]] = {}
    by_label = {server.label.casefold(): server for server in servers}
    by_key = {server.key.casefold(): server for server in servers}
    all_keys = {server.key for server in servers}

    for line_number, raw_line in enumerate(str(raw).splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 2:
            raise ValueError(f"群服务器绑定第 {line_number} 行格式错误")
        group_id, selector = parts
        if not DIGITS_PATTERN.fullmatch(group_id):
            raise ValueError(f"群服务器绑定第 {line_number} 行群号无效")
        if group_id not in whitelist:
            raise ValueError(f"群服务器绑定第 {line_number} 行群号未加入白名单")
        if not selector:
            raise ValueError(f"群服务器绑定第 {line_number} 行缺少服务器名称")

        if selector == "*":
            routes.setdefault(group_id, set()).update(all_keys)
            continue
        server = by_label.get(selector.casefold()) or by_key.get(selector.casefold())
        if server is None:
            raise ValueError(
                f"群服务器绑定第 {line_number} 行找不到服务器：{selector}"
            )
        routes.setdefault(group_id, set()).add(server.key)
    return routes


def _bot_qq(settings: dict[str, Any]) -> str:
    bot_qq = str(settings.get("bot_qq", "")).strip()
    if not DIGITS_PATTERN.fullmatch(bot_qq):
        raise ValueError("机器人 QQ 必须是纯数字")
    return bot_qq


def notification_conversation_id(settings: dict[str, Any]) -> str:
    bot_qq = _bot_qq(settings)
    target_type = str(settings.get("notification_target_type", "private")).strip()
    target_id = str(settings.get("notification_target_id", "")).strip()
    if target_type not in {"private", "group"}:
        raise ValueError("通知目标类型只能是 private 或 group")
    if not DIGITS_PATTERN.fullmatch(target_id):
        raise ValueError("通知目标号码必须是纯数字")
    return f"qq:{bot_qq}:{target_type}:{target_id}"


def notification_targets(
    settings: dict[str, Any], servers: list[ServerSpec]
) -> dict[str, set[str]]:
    all_keys = {server.key for server in servers}
    targets: dict[str, set[str]] = {}
    manual_only_groups = parse_manual_query_only_groups(
        str(settings.get("manual_query_only_groups", ""))
    )
    join_leave_only_groups = parse_join_leave_only_groups(
        str(settings.get("join_leave_only_groups", ""))
    )
    restricted_groups = manual_only_groups | join_leave_only_groups
    if bool(settings.get("notify_default_target", True)):
        conversation_id = notification_conversation_id(settings)
        match = GROUP_CONVERSATION_PATTERN.fullmatch(conversation_id)
        if match is None or match.group(1) not in restricted_groups:
            targets[conversation_id] = set(all_keys)

    whitelist = parse_group_whitelist(str(settings.get("group_whitelist", "")))
    routes = parse_group_server_routes(
        str(settings.get("group_server_routes", "")), servers, whitelist
    )
    if routes:
        bot_qq = _bot_qq(settings)
        for group_id, server_keys in routes.items():
            if group_id in restricted_groups:
                continue
            conversation_id = f"qq:{bot_qq}:group:{group_id}"
            targets.setdefault(conversation_id, set()).update(server_keys)
    return targets


def join_leave_notification_targets(
    settings: dict[str, Any], servers: list[ServerSpec]
) -> dict[str, set[str]]:
    whitelist = parse_group_whitelist(str(settings.get("group_whitelist", "")))
    routes = parse_group_server_routes(
        str(settings.get("group_server_routes", "")), servers, whitelist
    )
    manual_only_groups = parse_manual_query_only_groups(
        str(settings.get("manual_query_only_groups", ""))
    )
    join_leave_only_groups = parse_join_leave_only_groups(
        str(settings.get("join_leave_only_groups", ""))
    )
    bot_qq = _bot_qq(settings)
    return {
        f"qq:{bot_qq}:group:{group_id}": set(server_keys)
        for group_id, server_keys in routes.items()
        if group_id in join_leave_only_groups and group_id not in manual_only_groups
    }


def configured_group_targets(
    settings: dict[str, Any], servers: list[ServerSpec]
) -> dict[str, set[str]]:
    whitelist = parse_group_whitelist(str(settings.get("group_whitelist", "")))
    routes = parse_group_server_routes(
        str(settings.get("group_server_routes", "")), servers, whitelist
    )
    bot_qq = _bot_qq(settings)
    return {
        f"qq:{bot_qq}:group:{group_id}": set(server_keys)
        for group_id, server_keys in routes.items()
    }


def _event_group_id(event: PluginEvent) -> str | None:
    metadata = getattr(event, "metadata", {})
    if isinstance(metadata, dict):
        raw_group_id = str(metadata.get("group_id") or "").strip()
        if DIGITS_PATTERN.fullmatch(raw_group_id):
            return raw_group_id
    match = GROUP_CONVERSATION_PATTERN.fullmatch(str(event.conversation_id).strip())
    return match.group(1) if match else None


def _watch_command(text: str) -> tuple[str, str] | None:
    if text == WATCH_LIST_COMMAND:
        return "list", ""
    if text == WATCH_CLEAR_COMMAND:
        return "clear", ""
    if text == f"{WATCH_CLEAR_COMMAND} 确认":
        return "clear_confirm", ""
    for command, kind in (
        (WATCH_ADD_COMMAND, "add"),
        (WATCH_REMOVE_COMMAND, "remove"),
    ):
        if text == command:
            return kind, ""
        prefix = command + " "
        if text.startswith(prefix):
            return kind, text[len(prefix) :].strip()
    return None


def _player_whitelist_command(text: str) -> tuple[str, str] | None:
    if text == WHITELIST_LIST_COMMAND:
        return "list", ""
    if text == WHITELIST_CLEAR_COMMAND:
        return "clear", ""
    if text == f"{WHITELIST_CLEAR_COMMAND} 确认":
        return "clear_confirm", ""
    for command, kind in (
        (WHITELIST_ADD_COMMAND, "add"),
        (WHITELIST_REMOVE_COMMAND, "remove"),
    ):
        if text == command:
            return kind, ""
        prefix = command + " "
        if text.startswith(prefix):
            return kind, text[len(prefix) :].strip()
    return None


def group_command_servers(
    settings: dict[str, Any], event: PluginEvent, servers: list[ServerSpec]
) -> tuple[list[ServerSpec], str]:
    group_id = _event_group_id(event)
    if group_id is None:
        return servers, ""

    whitelist = parse_group_whitelist(str(settings.get("group_whitelist", "")))
    routes = parse_group_server_routes(
        str(settings.get("group_server_routes", "")), servers, whitelist
    )
    if group_id not in whitelist:
        return [], "[服务器监控] 本群未加入查询白名单。"
    server_keys = routes.get(group_id, set())
    if not server_keys:
        return [], "[服务器监控] 本群尚未绑定服务器。"
    return [server for server in servers if server.key in server_keys], ""


async def query_server(server: ServerSpec, timeout: float) -> ServerSnapshot:
    started = time.perf_counter()
    try:
        info = await a2s.ainfo((server.host, server.port), timeout=timeout)
    except Exception as exc:
        return ServerSnapshot(online=False, error=_error_text(exc))

    ping_ms = max(0, round((time.perf_counter() - started) * 1000))
    player_snapshots: list[PlayerSnapshot] | None = None
    player_error = ""
    try:
        players = await a2s.aplayers((server.host, server.port), timeout=timeout)
        player_snapshots = []
        for item in players:
            name = _clean_inline(item.name, 80)
            if name:
                player_snapshots.append(
                    PlayerSnapshot(
                        name=name,
                        duration_seconds=max(0, int(float(item.duration))),
                    )
                )
    except Exception as exc:
        player_error = _error_text(exc)

    return ServerSnapshot(
        online=True,
        server_name=_clean_inline(info.server_name, 160),
        map_name=_clean_inline(info.map_name, 100),
        player_count=int(info.player_count),
        max_players=int(info.max_players),
        ping_ms=ping_ms,
        players=player_snapshots,
        player_error=player_error,
    )


async def query_all(servers: list[ServerSpec], timeout: float) -> list[ServerSnapshot]:
    return list(await asyncio.gather(*(query_server(server, timeout) for server in servers)))


def _duration_text(total_seconds: int) -> str:
    seconds = max(0, int(total_seconds))
    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    if days:
        return f"{days}天 {hours}小时 {minutes}分"
    if hours:
        return f"{hours}小时 {minutes}分"
    if minutes:
        return f"{minutes}分 {seconds}秒"
    return f"{seconds}秒"


def _player_names(players: list[PlayerSnapshot]) -> list[str]:
    return [player.name for player in players]


def _players_text(players: list[PlayerSnapshot] | None, error: str = "") -> str:
    if players is None:
        return f"玩家列表：查询失败（{error}）" if error else "玩家列表：不可用"
    if not players:
        return "玩家列表：无"
    return f"玩家列表（{len(players)}）：\n" + "\n".join(
        f"- {player.name} | 在线 {_duration_text(player.duration_seconds)}"
        for player in players
    )


def _sent_at_text() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _with_sent_at(text: str, sent_at: str | None = None) -> str:
    return f"发送时间：{sent_at or _sent_at_text()}\n{text}"


def format_snapshot(server: ServerSpec, snapshot: ServerSnapshot, heading: str) -> str:
    if not snapshot.online:
        return "\n".join(
            [
                f"[{heading}] {server.label}",
                f"地址：{server.key}",
                f"错误：{snapshot.error or '查询超时'}",
            ]
        )
    return "\n".join(
        [
            f"[{heading}] {server.label}",
            f"服务器：{snapshot.server_name or server.label}",
            f"地址：{server.key}",
            f"地图：{snapshot.map_name or '未知'}",
            f"人数：{snapshot.player_count}/{snapshot.max_players}",
            _players_text(snapshot.players, snapshot.player_error),
            f"查询耗时：{snapshot.ping_ms} ms",
        ]
    )


def _changed_players(previous: list[str], current: list[str]) -> tuple[list[str], list[str]]:
    previous_set = set(previous)
    current_set = set(current)
    joined = [name for name in current if name not in previous_set]
    left = [name for name in previous if name not in current_set]
    return joined, left


def _new_player_names(previous: list[str], current: list[str]) -> list[str]:
    previous_keys = {name.casefold() for name in previous}
    return [name for name in current if name.casefold() not in previous_keys]


def _matching_player_names(players: list[str], configured_names: list[str]) -> list[str]:
    configured_keys = {name.casefold() for name in configured_names}
    return [name for name in players if name.casefold() in configured_keys]


def _watch_alert(
    server: ServerSpec,
    snapshot: ServerSnapshot,
    event_name: str,
    watched_names: list[str],
    whitelist_names: list[str] | None = None,
) -> str:
    heading = "特别提醒" if whitelist_names else "关注提醒"
    lines = [f"[{heading}] 关注玩家{event_name}服务器"]
    if whitelist_names:
        lines.append(f"白名单玩家（同服）：{'、'.join(whitelist_names)}")
    lines.extend(
        [
            f"关注玩家：{'、'.join(watched_names)}",
            f"事件：{event_name}",
            f"所在服务器：{server.label}",
            f"服务器名称：{snapshot.server_name or server.label}",
            f"地址：{server.key}",
            f"地图：{snapshot.map_name or '未知'}",
            f"当前人数：{snapshot.player_count}/{snapshot.max_players}",
        ]
    )
    return "\n".join(lines)


def _change_details(previous: dict[str, Any], snapshot: ServerSnapshot) -> list[str]:
    details: list[str] = []
    old_count = previous.get("player_count")
    if isinstance(old_count, int) and old_count != snapshot.player_count:
        details.append(f"人数变化：{old_count} -> {snapshot.player_count}")
    details.extend(_player_change_details(previous, snapshot))
    return details


def _player_change_details(
    previous: dict[str, Any], snapshot: ServerSnapshot
) -> list[str]:
    old_players = previous.get("players")
    if not isinstance(old_players, list) or snapshot.players is None:
        return []
    joined, left = _changed_players(
        [str(item) for item in old_players], _player_names(snapshot.players)
    )
    details: list[str] = []
    if joined:
        details.append("进入：" + "、".join(joined))
    if left:
        details.append("离开：" + "、".join(left))
    return details


def _player_change_notice(
    server: ServerSpec, snapshot: ServerSnapshot, details: list[str]
) -> str:
    return "\n".join(
        [
            f"[玩家进出] {server.label}",
            f"地址：{server.key}",
            *details,
            f"当前人数：{snapshot.player_count}/{snapshot.max_players}",
        ]
    )


class SteamServerMonitorPlugin:
    def __init__(self) -> None:
        self._query_lock = asyncio.Lock()

    def on_startup(self, context, _event: PluginEvent) -> None:
        interval = max(1, int(context.settings.get("check_interval_seconds", 1)))
        context.schedule_interval("steam-a2s-monitor", interval, self.check_servers)

    def on_shutdown(self, context, _event: PluginEvent) -> None:
        context.cancel_schedule("steam-a2s-monitor")

    def _handle_player_list_command(
        self,
        context,
        event: PluginEvent,
        command: tuple[str, str],
        *,
        state_key: str,
        list_label: str,
        add_command: str,
        remove_command: str,
        clear_command: str,
        max_items: int,
    ) -> PluginResult:
        kind, raw_name = command
        group_id = _event_group_id(event)
        if group_id is None:
            return PluginResult(
                actions=[
                    PluginAction(
                        kind="send_text",
                        payload={
                            "conversation_id": event.conversation_id,
                            "text": _with_sent_at(
                                f"[服务器监控] {list_label}指令仅支持群聊。"
                            ),
                        },
                    )
                ],
                consume=True,
            )

        try:
            servers = parse_servers(str(context.settings.get("servers", "")))
            _bound_servers, route_error = group_command_servers(
                context.settings, event, servers
            )
            if route_error:
                message = route_error
            else:
                state = context.state
                player_lists = _normalized_group_player_lists(state.get(state_key))
                names = list(player_lists.get(group_id, []))

                if kind == "list":
                    if names:
                        listing = "\n".join(
                            f"{index}. {name}" for index, name in enumerate(names, 1)
                        )
                        message = (
                            f"[服务器监控] 本群{list_label}（{len(names)}）：\n"
                            f"{listing}"
                        )
                    else:
                        message = f"[服务器监控] 本群尚未配置{list_label}。"
                elif not _can_manage_player_lists(context.settings, event):
                    message = (
                        "[服务器监控] 仅群主、群管理员或已授权的关注名单管理员"
                        f"可以修改{list_label}。"
                    )
                elif kind == "clear":
                    message = f"请发送 {clear_command} 确认 来清空本群{list_label}。"
                elif kind == "clear_confirm":
                    player_lists.pop(group_id, None)
                    state[state_key] = player_lists
                    context.replace_state(state)
                    message = f"[服务器监控] 已清空本群{list_label}。"
                else:
                    try:
                        name = _validated_player_name(raw_name)
                    except ValueError as exc:
                        usage = (
                            f"{add_command} 玩家名称"
                            if kind == "add"
                            else f"{remove_command} 玩家名称"
                        )
                        message = f"[服务器监控] {exc}。用法：{usage}"
                    else:
                        matching = next(
                            (item for item in names if item.casefold() == name.casefold()),
                            None,
                        )
                        if kind == "add":
                            if matching is not None:
                                message = f"[服务器监控] 已存在{list_label}：{matching}"
                            elif len(names) >= max_items:
                                message = (
                                    f"[服务器监控] 本群最多配置 {max_items} 名"
                                    f"{list_label}。"
                                )
                            else:
                                names.append(name)
                                player_lists[group_id] = names
                                state[state_key] = player_lists
                                context.replace_state(state)
                                message = f"[服务器监控] 已添加{list_label}：{name}"
                        elif matching is None:
                            message = f"[服务器监控] 未找到{list_label}：{name}"
                        else:
                            remaining = [
                                item
                                for item in names
                                if item.casefold() != name.casefold()
                            ]
                            if remaining:
                                player_lists[group_id] = remaining
                            else:
                                player_lists.pop(group_id, None)
                            state[state_key] = player_lists
                            context.replace_state(state)
                            message = f"[服务器监控] 已移除{list_label}：{matching}"
        except Exception as exc:
            message = f"[服务器监控配置错误]\n{_error_text(exc)}"

        return PluginResult(
            actions=[
                PluginAction(
                    kind="send_text",
                    payload={
                        "conversation_id": event.conversation_id,
                        "text": _with_sent_at(message),
                    },
                )
            ],
            consume=True,
        )

    def _handle_watch_command(
        self,
        context,
        event: PluginEvent,
        command: tuple[str, str],
    ) -> PluginResult:
        return self._handle_player_list_command(
            context,
            event,
            command,
            state_key="group_player_watchlists",
            list_label="关注玩家",
            add_command=WATCH_ADD_COMMAND,
            remove_command=WATCH_REMOVE_COMMAND,
            clear_command=WATCH_CLEAR_COMMAND,
            max_items=MAX_WATCHED_PLAYERS_PER_GROUP,
        )

    def _handle_player_whitelist_command(
        self,
        context,
        event: PluginEvent,
        command: tuple[str, str],
    ) -> PluginResult:
        return self._handle_player_list_command(
            context,
            event,
            command,
            state_key="group_player_whitelists",
            list_label="白名单玩家",
            add_command=WHITELIST_ADD_COMMAND,
            remove_command=WHITELIST_REMOVE_COMMAND,
            clear_command=WHITELIST_CLEAR_COMMAND,
            max_items=MAX_WHITELIST_PLAYERS_PER_GROUP,
        )

    async def on_user_message(self, context, event: PluginEvent) -> PluginResult:
        text = event.text.strip()
        player_whitelist_command = _player_whitelist_command(text)
        if player_whitelist_command is not None:
            return self._handle_player_whitelist_command(
                context, event, player_whitelist_command
            )
        watch_command = _watch_command(text)
        if watch_command is not None:
            return self._handle_watch_command(context, event, watch_command)
        command = str(context.settings.get("command", "/服务器")).strip() or "/服务器"
        if text not in {command, "/服务器", "/server"}:
            return PluginResult()
        try:
            servers = parse_servers(str(context.settings.get("servers", "")))
            servers, route_error = group_command_servers(
                context.settings, event, servers
            )
            if route_error:
                return PluginResult(
                    actions=[
                        PluginAction(
                            kind="send_text",
                            payload={
                                "conversation_id": event.conversation_id,
                                "text": _with_sent_at(route_error),
                            },
                        )
                    ],
                    consume=True,
                )
            timeout = max(1.0, min(float(context.settings.get("query_timeout_seconds", 4)), 15.0))
            async with self._query_lock:
                snapshots = await query_all(servers, timeout)
            text = _with_sent_at("\n\n".join(
                format_snapshot(server, snapshot, "在线" if snapshot.online else "离线/不可达")
                for server, snapshot in zip(servers, snapshots)
            ))
        except Exception as exc:
            text = _with_sent_at(f"[服务器监控配置错误]\n{_error_text(exc)}")
        return PluginResult(
            actions=[
                PluginAction(
                    kind="send_text",
                    payload={"conversation_id": event.conversation_id, "text": text},
                )
            ],
            consume=True,
        )

    async def check_servers(self, context) -> PluginResult:
        settings = context.settings
        try:
            servers = parse_servers(str(settings.get("servers", "")))
            targets = notification_targets(settings, servers)
            join_leave_targets = join_leave_notification_targets(settings, servers)
            group_targets = configured_group_targets(settings, servers)
            whitelist = parse_group_whitelist(
                str(settings.get("group_whitelist", ""))
            )
            notification_windows = parse_group_notification_windows(
                str(settings.get("group_notification_windows", "")), whitelist
            )
            notification_time = datetime.now().astimezone()
            timeout = max(1.0, min(float(settings.get("query_timeout_seconds", 4)), 15.0))
            failure_threshold = max(
                1, min(int(settings.get("offline_failure_threshold", 3)), 10)
            )
        except Exception as exc:
            LOGGER.error("服务器监控配置无效：%s", _error_text(exc))
            return PluginResult()

        async with self._query_lock:
            snapshots = await query_all(servers, timeout)

        state = context.state
        watchlists = _normalized_group_player_lists(
            state.get("group_player_watchlists")
        )
        player_whitelists = _normalized_group_player_lists(
            state.get("group_player_whitelists")
        )
        server_states = state.get("servers")
        if not isinstance(server_states, dict):
            server_states = {}
            state["servers"] = server_states

        notices: dict[str, str] = {}
        player_change_notices: dict[str, str] = {}
        watch_notices: dict[str, list[str]] = {}
        for server, snapshot in zip(servers, snapshots):
            previous = server_states.get(server.key)
            if not isinstance(previous, dict):
                previous = {}
            previous_status = previous.get("status")

            if not snapshot.online:
                failures = int(previous.get("consecutive_failures", 0)) + 1
                previous["consecutive_failures"] = failures
                previous["last_error"] = snapshot.error
                if previous_status != "offline" and failures >= failure_threshold:
                    previous["status"] = "offline"
                    if previous_status == "online" or bool(settings.get("notify_initial_status", True)):
                        notices[server.key] = (
                            format_snapshot(server, snapshot, "离线")
                            + f"\n连续失败：{failures} 次"
                        )
                server_states[server.key] = previous
                continue

            change_details = _change_details(previous, snapshot)
            player_change_details = _player_change_details(previous, snapshot)
            old_count = previous.get("player_count")
            count_changed = isinstance(old_count, int) and old_count != snapshot.player_count
            old_players = previous.get("players")
            old_player_names = (
                [str(item) for item in old_players]
                if isinstance(old_players, list)
                else []
            )
            current_player_names = (
                _player_names(snapshot.players) if snapshot.players is not None else []
            )
            joined_players = (
                _new_player_names(old_player_names, current_player_names)
                if isinstance(old_players, list) and snapshot.players is not None
                else []
            )
            left_players = (
                _new_player_names(current_player_names, old_player_names)
                if isinstance(old_players, list) and snapshot.players is not None
                else []
            )
            players_changed = (
                isinstance(old_players, list)
                and snapshot.players is not None
                and bool(player_change_details)
            )

            heading = ""
            if previous_status == "offline":
                heading = "恢复"
            elif previous_status is None and bool(settings.get("notify_initial_status", True)):
                heading = "监控启动"
            elif count_changed and bool(settings.get("notify_population_changes", True)):
                heading = "人数变化"
            elif players_changed and bool(settings.get("notify_player_changes", True)):
                heading = "玩家变化"

            if heading:
                notice = format_snapshot(server, snapshot, heading)
                if heading in {"人数变化", "玩家变化"} and change_details:
                    notice += "\n" + "\n".join(change_details)
                notices[server.key] = notice

            if player_change_details:
                player_change_notices[server.key] = _player_change_notice(
                    server, snapshot, player_change_details
                )

            if joined_players or left_players:
                for conversation_id, server_keys in group_targets.items():
                    if server.key not in server_keys:
                        continue
                    match = GROUP_CONVERSATION_PATTERN.fullmatch(conversation_id)
                    group_id = match.group(1) if match else ""
                    configured_whitelist = player_whitelists.get(group_id, [])
                    watched_players = watchlists.get(group_id, [])
                    current_whitelist_names = _matching_player_names(
                        current_player_names, configured_whitelist
                    )
                    previous_whitelist_names = _matching_player_names(
                        old_player_names, configured_whitelist
                    )
                    matched_joined = _matching_player_names(
                        joined_players, watched_players
                    )
                    matched_left = _matching_player_names(
                        left_players, watched_players
                    )
                    if matched_joined:
                        watch_notices.setdefault(conversation_id, []).append(
                            _watch_alert(
                                server,
                                snapshot,
                                "进入",
                                matched_joined,
                                current_whitelist_names or None,
                            )
                        )
                    if matched_left:
                        watch_notices.setdefault(conversation_id, []).append(
                            _watch_alert(
                                server,
                                snapshot,
                                "退出",
                                matched_left,
                                previous_whitelist_names or None,
                            )
                        )

            previous.update(
                {
                    "status": "online",
                    "consecutive_failures": 0,
                    "last_error": "",
                    "server_name": snapshot.server_name,
                    "map_name": snapshot.map_name,
                    "player_count": snapshot.player_count,
                    "max_players": snapshot.max_players,
                    "ping_ms": snapshot.ping_ms,
                }
            )
            if snapshot.players is not None:
                previous["players"] = _player_names(snapshot.players)
            server_states[server.key] = previous

        configured_keys = {server.key for server in servers}
        state["servers"] = {
            key: value for key, value in server_states.items() if key in configured_keys
        }
        state["group_player_watchlists"] = watchlists
        state["group_player_whitelists"] = player_whitelists
        context.replace_state(state)

        if not notices and not player_change_notices and not watch_notices:
            return PluginResult()
        messages: dict[str, list[str]] = {}
        special_messages: dict[str, list[str]] = {}
        sent_at = _sent_at_text()
        for conversation_id, server_keys in targets.items():
            if not _automatic_notification_allowed(
                conversation_id, notification_windows, notification_time
            ):
                continue
            target_notices = [
                notices[server.key]
                for server in servers
                if server.key in server_keys and server.key in notices
            ]
            if target_notices:
                messages.setdefault(conversation_id, []).extend(target_notices)
        for conversation_id, server_keys in join_leave_targets.items():
            if not _automatic_notification_allowed(
                conversation_id, notification_windows, notification_time
            ):
                continue
            target_notices = [
                player_change_notices[server.key]
                for server in servers
                if server.key in server_keys and server.key in player_change_notices
            ]
            if target_notices:
                messages.setdefault(conversation_id, []).extend(target_notices)
        for conversation_id, special_notices in watch_notices.items():
            if not _automatic_notification_allowed(
                conversation_id, notification_windows, notification_time
            ):
                continue
            special_messages.setdefault(conversation_id, []).extend(special_notices)
        return PluginResult(
            actions=[
                PluginAction(
                    kind="send_text",
                    payload={
                        "conversation_id": conversation_id,
                        "text": _with_sent_at("\n\n".join(message_parts), sent_at),
                    },
                )
                for conversation_id, message_parts in messages.items()
            ]
            + [
                PluginAction(
                    kind="send_text",
                    payload={
                        "conversation_id": conversation_id,
                        "text": _with_sent_at("\n\n".join(message_parts), sent_at),
                    },
                )
                for conversation_id, message_parts in special_messages.items()
            ]
        )


plugin = SteamServerMonitorPlugin()
