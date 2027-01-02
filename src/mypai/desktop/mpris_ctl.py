"""Enhanced host MPRIS+ media controller for ``mypai-desktop-bridge``.

Supports:
- Enumerating all active MPRIS players via session D-Bus (with ``playerctl`` fallback)
- Selecting a preferred/active player (or clearing back to smart auto-selection)
- Controlling playback (``play_pause``, ``play``, ``pause``, ``next``, ``previous``, ``status``, ``rescan``)
- Auto-launching a configured allowlisted default audio player when ``play`` / ``play_pause``
  fires with no active MPRIS player (or explicitly via ``launch_default``)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import shutil
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal

from mypai.defaults import ALLOWED_MPRIS_ACTIONS
from mypai.desktop.dictation import (
    DBUS_BUS_NAME,
    DBUS_INTERFACE,
    DBUS_OBJECT_PATH,
    MPRIS_BUS_PREFIX,
    MPRIS_OBJECT_PATH,
    MPRIS_PLAYER_INTERFACE,
    PROPERTIES_INTERFACE,
)

log = logging.getLogger("mypai.desktop.mpris_ctl")

MusicPlaybackStatus = Literal["playing", "paused", "stopped"]

MPRIS_ROOT_INTERFACE = "org.mpris.MediaPlayer2"
VALID_MEDIA_ACTIONS: frozenset[str] = frozenset(ALLOWED_MPRIS_ACTIONS)

MPRIS_ACTION_TO_DBUS_METHOD: dict[str, str] = {
    "play_pause": "PlayPause",
    "play": "Play",
    "pause": "Pause",
    "next": "Next",
    "previous": "Previous",
}
MPRIS_ACTION_TO_PLAYERCTL: dict[str, str] = {
    "play_pause": "play-pause",
    "play": "play",
    "pause": "pause",
    "next": "next",
    "previous": "previous",
}
MPRIS_BROWSER_PLAYERS: frozenset[str] = frozenset(
    {
        "firefox",
        "librewolf",
        "chromium",
        "chrome",
        "google-chrome",
        "brave",
        "vivaldi",
        "opera",
        "edge",
        "waterfox",
        "floorp",
        "zen",
        "plasma-browser-integration",
    }
)
MPRIS_MATCH_RULES: tuple[str, ...] = (
    f"type='signal',interface='{DBUS_INTERFACE}',member='NameOwnerChanged',arg0namespace='org.mpris.MediaPlayer2'",
    f"type='signal',interface='{PROPERTIES_INTERFACE}',member='PropertiesChanged',path='{MPRIS_OBJECT_PATH}',arg0='{MPRIS_PLAYER_INTERFACE}'",
)
SAFE_PLAYER_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")

# Allowlisted local audio/media players for auto-launch (executable name -> candidate binaries/desktop IDs)
ALLOWED_AUDIO_PLAYER_LAUNCHERS: dict[str, tuple[str, ...]] = {
    "tauon": ("tauon", "tauonmb", "com.github.taiko2k.tauonmb.desktop"),
    "tauonmb": ("tauonmb", "tauon", "com.github.taiko2k.tauonmb.desktop"),
    "strawberry": ("strawberry", "org.strawberrymusicplayer.strawberry.desktop"),
    "rhythmbox": ("rhythmbox", "org.gnome.Rhythmbox3.desktop"),
    "lollypop": ("lollypop", "org.gnome.Lollypop.desktop"),
    "amberol": ("amberol", "io.bassi.Amberol.desktop"),
    "gapless": ("g4music", "com.github.neithern.g4music.desktop"),
    "g4music": ("g4music", "com.github.neithern.g4music.desktop"),
    "vlc": ("vlc", "vlc.desktop"),
    "spotify": ("spotify", "spotify.desktop"),
    "elisa": ("elisa", "org.kde.elisa.desktop"),
    "audacious": ("audacious", "audacious.desktop"),
    "deadbeef": ("deadbeef", "deadbeef.desktop"),
    "clementine": ("clementine", "clementine.desktop"),
    "celluloid": ("celluloid", "io.github.celluloid_player.Celluloid.desktop"),
    "mpv": ("mpv", "mpv.desktop"),
}

ALLOWED_AUDIO_PLAYER_DESKTOP_IDS: frozenset[str] = frozenset(
    cand
    for candidates in ALLOWED_AUDIO_PLAYER_LAUNCHERS.values()
    for cand in candidates
    if cand.endswith(".desktop")
)
_ALLOWED_DESKTOP_ID_BY_LOWER: dict[str, str] = {
    desktop_id.lower(): desktop_id for desktop_id in ALLOWED_AUDIO_PLAYER_DESKTOP_IDS
}

CommandRunner = Callable[[list[str], float], Awaitable[tuple[int, str, str]]]
PlayerLauncher = Callable[[list[str]], Awaitable[bool] | bool]


def _unwrap_dbus_variant(value: Any) -> Any:
    while hasattr(value, "signature") and hasattr(value, "value"):
        value = value.value
    return value


def normalize_music_status(raw: str | None) -> MusicPlaybackStatus:
    clean = str(raw or "").strip().lower()
    if clean == "playing":
        return "playing"
    if clean == "paused":
        return "paused"
    return "stopped"


def clean_mpris_player_name(bus_or_name: str) -> str:
    name = str(bus_or_name or "").strip()
    if name.startswith(MPRIS_BUS_PREFIX):
        name = name[len(MPRIS_BUS_PREFIX) :]
    if ".instance" in name:
        name = name.split(".instance", 1)[0]
    return name.strip()


def empty_media_status() -> dict[str, Any]:
    return {"status": "stopped", "player": "", "title": "", "artist": ""}


def validate_player_name(player: str | None) -> str | None:
    if player is None:
        return None
    cleaned = player.strip()
    if not cleaned:
        return None
    if not SAFE_PLAYER_NAME_RE.fullmatch(cleaned) or cleaned.startswith("-"):
        raise ValueError(f"Invalid MPRIS player name: {player!r}")
    return cleaned


def validate_default_audio_player(player: str | None) -> str:
    """Validate a configured default audio player identifier (empty string disables auto-launch)."""
    if player is None:
        return ""
    cleaned = player.strip()
    if not cleaned:
        return ""
    if "\x00" in cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise ValueError(f"Invalid default_audio_player: {player!r}")
    if cleaned.startswith("-"):
        raise ValueError(f"Invalid default_audio_player: {player!r}")
    norm = cleaned.lower()
    if norm in ALLOWED_AUDIO_PLAYER_LAUNCHERS:
        return norm
    allowed_desktop = _ALLOWED_DESKTOP_ID_BY_LOWER.get(norm)
    if allowed_desktop is not None:
        return allowed_desktop
    raise ValueError(
        f"Unsupported default_audio_player {player!r}; use a known player "
        f"({', '.join(sorted(ALLOWED_AUDIO_PLAYER_LAUNCHERS))}) or an allowlisted audio player *.desktop ID"
    )


def pick_best_media_player(
    entries: Sequence[tuple[str, dict[str, Any]]],
    *,
    preferred_player: str | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Select the active MPRIS player, honoring explicit selection and prioritizing dedicated players."""
    if not entries:
        return None
    if preferred_player:
        target = preferred_player.strip().lower()
        for bus_name, info in entries:
            short = str(info.get("player") or "").lower()
            if target in (bus_name.lower(), short):
                return bus_name, info
        # If the previously-shown/selected player closed, fall through to pick the best live player.
    priority = {"playing": 0, "paused": 1, "stopped": 2}

    def _rank(item: tuple[str, dict[str, Any]]) -> tuple[int, int, int, str]:
        info = item[1]
        status_rank = priority.get(str(info.get("status") or "stopped"), 2)
        short = str(info.get("player") or "").strip().lower()
        is_browser = 1 if short in MPRIS_BROWSER_PLAYERS else 0
        has_no_title = 0 if str(info.get("title") or "").strip() else 1
        return (status_rank, is_browser, has_no_title, short)

    return min(entries, key=_rank)


async def _default_command_runner(cmd: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        return 124, "", f"Command timed out after {timeout}s"
    return (
        int(proc.returncode or 0),
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


def _default_player_launcher(cmd: list[str]) -> bool:
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except Exception as exc:
        log.warning("Failed to launch audio player %s: %s", cmd, exc)
        return False


class MprisController:
    """Host MPRIS+ controller with multi-player enumeration, selection, and auto-launch."""

    def __init__(
        self,
        *,
        command_runner: CommandRunner | None = None,
        player_launcher: PlayerLauncher | None = None,
        which: Callable[[str], str | None] = shutil.which,
        default_audio_player: str = "",
        selected_player: str | None = None,
    ) -> None:
        self._cmd_runner = command_runner or _default_command_runner
        self._player_launcher = player_launcher or _default_player_launcher
        self._which = which
        self._default_audio_player: str = validate_default_audio_player(default_audio_player)
        self._selected_player: str | None = validate_player_name(selected_player)
        self._last_status: dict[str, Any] = empty_media_status()

    @property
    def selected_player(self) -> str | None:
        return self._selected_player

    @property
    def default_audio_player(self) -> str:
        return self._default_audio_player

    @property
    def last_status(self) -> dict[str, Any]:
        return dict(self._last_status)

    def set_default_audio_player(self, player: str | None) -> str:
        self._default_audio_player = validate_default_audio_player(player)
        return self._default_audio_player

    def set_selected_player(self, player: str | None) -> str | None:
        if player is None or not player.strip() or player.strip().lower() in ("auto", "none"):
            self._selected_player = None
            return None
        self._selected_player = validate_player_name(player)
        return self._selected_player

    async def _list_players_dbus(self, bus: Any) -> list[tuple[str, dict[str, Any]]]:
        from dbus_fast import Message, MessageFlag, MessageType

        list_msg = Message(
            destination=DBUS_BUS_NAME,
            path=DBUS_OBJECT_PATH,
            interface=DBUS_INTERFACE,
            member="ListNames",
            flags=MessageFlag.NO_AUTOSTART,
        )
        reply = await asyncio.wait_for(bus.call(list_msg), timeout=2.0)
        if getattr(reply, "message_type", None) != MessageType.METHOD_RETURN:
            return []
        body = getattr(reply, "body", None) or []
        names = body[0] if body and isinstance(body[0], (list, tuple)) else []
        mpris_names = [
            str(n) for n in names if isinstance(n, str) and n.startswith(MPRIS_BUS_PREFIX)
        ]

        results: list[tuple[str, dict[str, Any]]] = []
        for player_bus in mpris_names:
            try:
                status_msg = Message(
                    destination=player_bus,
                    path=MPRIS_OBJECT_PATH,
                    interface=PROPERTIES_INTERFACE,
                    member="Get",
                    signature="ss",
                    body=[MPRIS_PLAYER_INTERFACE, "PlaybackStatus"],
                    flags=MessageFlag.NO_AUTOSTART,
                )
                s_reply = await asyncio.wait_for(bus.call(status_msg), timeout=2.0)
                if getattr(s_reply, "message_type", None) != MessageType.METHOD_RETURN:
                    continue
                s_body = getattr(s_reply, "body", None) or []
                norm_status = normalize_music_status(
                    str(_unwrap_dbus_variant(s_body[0]) if s_body else "stopped")
                )

                title = ""
                artist = ""
                meta_msg = Message(
                    destination=player_bus,
                    path=MPRIS_OBJECT_PATH,
                    interface=PROPERTIES_INTERFACE,
                    member="Get",
                    signature="ss",
                    body=[MPRIS_PLAYER_INTERFACE, "Metadata"],
                    flags=MessageFlag.NO_AUTOSTART,
                )
                with contextlib.suppress(Exception):
                    m_reply = await asyncio.wait_for(bus.call(meta_msg), timeout=2.0)
                    if getattr(m_reply, "message_type", None) == MessageType.METHOD_RETURN:
                        m_body = getattr(m_reply, "body", None) or []
                        meta = _unwrap_dbus_variant(m_body[0]) if m_body else {}
                        if isinstance(meta, dict):
                            raw_title = _unwrap_dbus_variant(meta.get("xesam:title"))
                            if isinstance(raw_title, str):
                                title = raw_title.strip()
                            raw_artist = _unwrap_dbus_variant(meta.get("xesam:artist"))
                            if isinstance(raw_artist, (list, tuple)):
                                artist = ", ".join(
                                    str(_unwrap_dbus_variant(a)).strip()
                                    for a in raw_artist
                                    if str(_unwrap_dbus_variant(a)).strip()
                                )
                            elif isinstance(raw_artist, str):
                                artist = raw_artist.strip()

                short_name = clean_mpris_player_name(player_bus)
                results.append(
                    (
                        player_bus,
                        {
                            "status": norm_status,
                            "player": short_name,
                            "title": title,
                            "artist": artist,
                        },
                    )
                )
            except Exception:
                continue
        return results

    async def _list_players_playerctl(
        self, *, player: str | None = None
    ) -> list[tuple[str, dict[str, Any]]]:
        playerctl = self._which("playerctl")
        if not playerctl:
            return []
        cmd = [playerctl]
        if player:
            cmd.extend(["-p", player])
        else:
            cmd.append("--all-players")
        cmd.extend(["metadata", "--format", "{{status}}\t{{playerName}}\t{{title}}\t{{artist}}"])
        try:
            rc, stdout, _stderr = await self._cmd_runner(cmd, 3.0)
            if rc != 0 or not stdout.strip():
                return []
            parsed: list[tuple[str, dict[str, Any]]] = []
            for line in stdout.splitlines():
                if not line.strip():
                    continue
                parts = line.split("\t")
                while len(parts) < 4:
                    parts.append("")
                st = normalize_music_status(parts[0])
                pl = clean_mpris_player_name(parts[1])
                parsed.append(
                    (
                        pl,
                        {
                            "status": st,
                            "player": pl,
                            "title": parts[2].strip(),
                            "artist": parts[3].strip(),
                        },
                    )
                )
            return parsed
        except Exception as exc:
            log.debug("playerctl metadata query failed: %s", exc)
            return []

    async def _enumerate_entries(
        self, *, bus: Any | None = None, player: str | None = None
    ) -> list[tuple[str, dict[str, Any]]]:
        if bus is not None and hasattr(bus, "call"):
            try:
                return await self._list_players_dbus(bus)
            except Exception as exc:
                log.debug("D-Bus MPRIS player enumeration failed: %s", exc)
        return await self._list_players_playerctl(player=player)

    def _format_players_list(
        self, entries: Sequence[tuple[str, dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        selected_norm = (self._selected_player or "").lower()
        out: list[dict[str, Any]] = []
        for bus_name, info in entries:
            short = str(info.get("player") or "")
            is_sel = bool(selected_norm and selected_norm in (bus_name.lower(), short.lower()))
            out.append(
                {
                    "bus_name": bus_name,
                    "player": short,
                    "status": str(info.get("status") or "stopped"),
                    "title": str(info.get("title") or ""),
                    "artist": str(info.get("artist") or ""),
                    "selected": is_sel,
                }
            )
        return out

    async def list_players(self, *, bus: Any | None = None) -> list[dict[str, Any]]:
        entries = await self._enumerate_entries(bus=bus)
        return self._format_players_list(entries)

    async def get_status(
        self,
        *,
        bus: Any | None = None,
        player: str | None = None,
    ) -> dict[str, Any]:
        clean_player = validate_player_name(player)
        effective_pref = clean_player or self._selected_player
        entries = await self._enumerate_entries(bus=bus, player=clean_player)
        picked = pick_best_media_player(entries, preferred_player=effective_pref)
        snap = dict(picked[1]) if picked is not None else empty_media_status()
        if clean_player is None:
            self._last_status = snap
        return snap

    def _resolve_launch_command(self, target: str) -> list[str] | None:
        clean = validate_default_audio_player(target)
        if not clean:
            return None
        if clean.endswith(".desktop"):
            gtk_launch = self._which("gtk-launch")
            if gtk_launch:
                return [gtk_launch, clean]
            return None
        candidates = ALLOWED_AUDIO_PLAYER_LAUNCHERS.get(clean, (clean,))
        for cand in candidates:
            if cand.endswith(".desktop"):
                gtk_launch = self._which("gtk-launch")
                if gtk_launch:
                    return [gtk_launch, cand]
            else:
                exe = self._which(cand)
                if exe:
                    return [exe]
        return None

    async def launch_default_player(self, *, player_override: str | None = None) -> dict[str, Any]:
        target_raw = (player_override or "").strip() or self._default_audio_player
        if not target_raw:
            return {
                "ok": False,
                "launched": False,
                "error": "No default_audio_player configured",
            }
        try:
            validated = validate_default_audio_player(target_raw)
        except ValueError as exc:
            return {"ok": False, "launched": False, "error": str(exc)}
        cmd = self._resolve_launch_command(validated)
        if not cmd:
            return {
                "ok": False,
                "launched": False,
                "player": validated,
                "error": f"Configured audio player '{validated}' is not installed on host",
            }
        res = self._player_launcher(cmd)
        launched = bool(await res) if asyncio.iscoroutine(res) else bool(res)
        if not launched:
            return {
                "ok": False,
                "launched": False,
                "player": validated,
                "error": f"Failed to launch audio player '{validated}'",
            }
        return {
            "ok": True,
            "launched": True,
            "launched_player": validated,
            "command": cmd[0],
        }

    async def control(
        self,
        action: str,
        *,
        bus: Any | None = None,
        player: str | None = None,
    ) -> dict[str, Any]:
        norm_action = str(action or "").strip().lower().replace("-", "_")
        if norm_action not in VALID_MEDIA_ACTIONS:
            raise ValueError(
                f"Unsupported media action {action!r}; allowed: {', '.join(sorted(VALID_MEDIA_ACTIONS))}"
            )
        clean_player = validate_player_name(player)

        if norm_action == "players":
            entries = await self._enumerate_entries(bus=bus)
            picked = pick_best_media_player(
                entries, preferred_player=clean_player or self._selected_player
            )
            snap = dict(picked[1]) if picked is not None else empty_media_status()
            self._last_status = snap
            return {
                "ok": True,
                "action": "players",
                "players": self._format_players_list(entries),
                "selected_player": self._selected_player,
                "default_audio_player": self._default_audio_player,
                **snap,
            }

        if norm_action == "select_player":
            self.set_selected_player(player)
            entries = await self._enumerate_entries(bus=bus)
            picked = pick_best_media_player(entries, preferred_player=self._selected_player)
            snap = dict(picked[1]) if picked is not None else empty_media_status()
            self._last_status = snap
            return {
                "ok": True,
                "action": "select_player",
                "selected_player": self._selected_player,
                "players": self._format_players_list(entries),
                "default_audio_player": self._default_audio_player,
                **snap,
            }

        if norm_action == "launch_default":
            launch_res = await self.launch_default_player(player_override=clean_player)
            status = await self.get_status(bus=bus)
            return {
                **status,
                **launch_res,
                "action": "launch_default",
                "default_audio_player": self._default_audio_player,
            }

        if norm_action == "status":
            entries = await self._enumerate_entries(bus=bus, player=clean_player)
            picked = pick_best_media_player(
                entries, preferred_player=clean_player or self._selected_player
            )
            snap = dict(picked[1]) if picked is not None else empty_media_status()
            if clean_player is None:
                self._last_status = snap
            return {
                "ok": True,
                "action": "status",
                "players": self._format_players_list(entries),
                "selected_player": self._selected_player,
                "default_audio_player": self._default_audio_player,
                **snap,
            }

        if norm_action == "rescan":
            mpc = self._which("mpc")
            mpc_updated = False
            if mpc:
                with contextlib.suppress(Exception):
                    rc_mpc, _o, _e = await self._cmd_runner([mpc, "update"], 5.0)
                    mpc_updated = rc_mpc == 0
            status = await self.get_status(bus=bus, player=clean_player)
            return {
                "ok": True,
                "action": "rescan",
                "rescanned": True,
                "mpc_updated": mpc_updated,
                **status,
            }

        effective_pref = clean_player or self._selected_player

        # D-Bus transport control
        if bus is not None and hasattr(bus, "call"):
            try:
                from dbus_fast import Message, MessageFlag, MessageType

                entries = await self._list_players_dbus(bus)
                picked = pick_best_media_player(entries, preferred_player=effective_pref)
                if picked is None:
                    return await self._handle_no_player(norm_action, clean_player)
                target_bus = picked[0]
                method = MPRIS_ACTION_TO_DBUS_METHOD[norm_action]
                msg = Message(
                    destination=target_bus,
                    path=MPRIS_OBJECT_PATH,
                    interface=MPRIS_PLAYER_INTERFACE,
                    member=method,
                    flags=MessageFlag.NO_AUTOSTART,
                )
                reply = await asyncio.wait_for(bus.call(msg), timeout=2.0)
                if getattr(reply, "message_type", None) != MessageType.METHOD_RETURN:
                    err_name = str(getattr(reply, "error_name", "") or "MPRIS call failed")
                    return {
                        "ok": False,
                        "action": norm_action,
                        "error": err_name,
                        **picked[1],
                    }
                status = await self.get_status(bus=bus, player=clean_player)
                return {"ok": True, "action": norm_action, **status}
            except Exception as exc:
                log.debug("D-Bus MPRIS action %s failed: %s", norm_action, exc)

        # playerctl fallback
        playerctl = self._which("playerctl")
        if playerctl:
            verb = MPRIS_ACTION_TO_PLAYERCTL[norm_action]
            cmd = [playerctl]
            if effective_pref:
                cmd.extend(["-p", effective_pref])
            cmd.append(verb)
            rc, _out, err = await self._cmd_runner(cmd, 4.0)
            if rc != 0:
                err_low = err.lower()
                if "no player" in err_low or "could not" in err_low or not err.strip():
                    return await self._handle_no_player(
                        norm_action,
                        clean_player,
                        fallback_error=err.strip() or "No active MPRIS media player found",
                    )
                return {
                    "ok": False,
                    "action": norm_action,
                    "error": err.strip() or f"playerctl exited rc={rc}",
                    **self._last_status,
                }
            status = await self.get_status(bus=bus, player=clean_player)
            return {"ok": True, "action": norm_action, **status}

        return await self._handle_no_player(
            norm_action,
            clean_player,
            fallback_error="No active MPRIS media player found (D-Bus/playerctl unavailable)",
        )

    async def _handle_no_player(
        self,
        norm_action: str,
        clean_player: str | None,
        *,
        fallback_error: str = "No active MPRIS media player found",
    ) -> dict[str, Any]:
        self._last_status = empty_media_status()
        if norm_action in ("play", "play_pause") and (self._default_audio_player or clean_player):
            launch_target = clean_player or self._default_audio_player
            launch_res = await self.launch_default_player(player_override=launch_target)
            if launch_res.get("ok"):
                return {
                    **empty_media_status(),
                    **launch_res,
                    "ok": True,
                    "action": norm_action,
                    "auto_launched": True,
                }
        return {
            "ok": False,
            "no_player": True,
            "action": norm_action,
            "error": fallback_error,
            **empty_media_status(),
        }


__all__ = [
    "ALLOWED_AUDIO_PLAYER_DESKTOP_IDS",
    "ALLOWED_AUDIO_PLAYER_LAUNCHERS",
    "MPRIS_ACTION_TO_DBUS_METHOD",
    "MPRIS_ACTION_TO_PLAYERCTL",
    "MPRIS_BROWSER_PLAYERS",
    "MPRIS_MATCH_RULES",
    "MPRIS_ROOT_INTERFACE",
    "MprisController",
    "MusicPlaybackStatus",
    "SAFE_PLAYER_NAME_RE",
    "VALID_MEDIA_ACTIONS",
    "clean_mpris_player_name",
    "empty_media_status",
    "normalize_music_status",
    "pick_best_media_player",
    "validate_default_audio_player",
    "validate_player_name",
]
