"""FreeCAD 애드온과 통신하는 XML-RPC 클라이언트.

FreeCAD가 꺼져 있어도 브릿지는 죽지 않는다. 연결에 실패하면 사용자가
무엇을 켜야 하는지 알려주는 봉투를 돌려준다 (명세 3장 원칙 5).
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import xmlrpc.client

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9877
DEFAULT_TIMEOUT = 120.0

_host = DEFAULT_HOST
_port = DEFAULT_PORT


def configure(host: str | None = None, port: int | None = None) -> None:
    global _host, _port
    if host:
        _host = host
    if port:
        _port = int(port)


def default_host() -> str:
    return os.environ.get("CADXRAY_HOST", DEFAULT_HOST)


def default_port() -> int:
    try:
        return int(os.environ.get("CADXRAY_PORT", DEFAULT_PORT))
    except ValueError:
        return DEFAULT_PORT


def address() -> tuple[str, int]:
    return _host, _port


class _TimeoutTransport(xmlrpc.client.Transport):
    """소켓 타임아웃을 지정할 수 있는 Transport."""

    def __init__(self, timeout: float):
        from . import __version__

        # 요청마다 브릿지 버전을 알린다 — 애드온이 옛 브릿지를 알아보고 업데이트를 안내할 수 있게(0.14.2부터).
        # ServerProxy의 headers 인자는 transport를 직접 주면 무시되므로 여기서 넣는다. 옛 애드온은 이 헤더를 무시한다.
        super().__init__(headers=[("X-Cadxray-Bridge", __version__)])
        self._timeout = timeout

    def make_connection(self, host):
        conn = super().make_connection(host)
        conn.timeout = self._timeout
        return conn


def _not_connected() -> dict:
    return {
        "ok": False,
        "error": (
            f"FreeCAD에 연결할 수 없습니다({_host}:{_port}). "
            "FreeCAD를 실행하고 워크벤치 'CAD X-ray'에서 'Start Server'를 누르거나 "
            "자동시작(Auto Start)을 켜 주세요."
        ),
    }


def _busy(timeout: float) -> dict:
    """포트는 열렸는데 응답이 없다 — 대화상자·긴 작업. 띄우지 않는다(7.44)."""
    from . import launch

    return {
        "ok": False,
        "error": (
            f"FreeCAD 응답이 {timeout:.0f}초 안에 오지 않았습니다. "
            "FreeCAD가 무거운 작업 중이거나 멈춰 있을 수 있습니다."
        ),
        "error_code": "freecad_busy",
        "launch": launch.assess("timeout", timeout=timeout),
    }


def _unreachable(tool: str, params: dict, timeout: float, allow_launch: bool) -> dict:
    """연결 거부 봉투. 띄울 수 있는지·어떻게를 `launch` 블록으로 붙이고,
    mode=on이고 가드가 깨끗하면 띄운 뒤 원래 호출을 한 번 다시 한다 (7.44).
    """
    env = _not_connected()
    env["error_code"] = "freecad_unreachable"
    if not allow_launch:
        return env
    from . import launch

    if launch.is_launching():   # launch 안에서 부른 ping — 재진입 방지
        return env
    block = launch.assess("refused")
    env["launch"] = block
    if block["mode"] == "on" and block["can_launch"] and block["exe"] and block["grade"] in ("ok", "info"):
        res = launch.launch()
        if res.get("ok"):
            retry = call_raw(tool, params, timeout, allow_launch=False)
            retry["auto_launched"] = res.get("data")
            return retry
        env["launch"]["auto_launch_error"] = res.get("error")
    return env


def call_raw(tool: str, params: dict | None = None, timeout: float = DEFAULT_TIMEOUT, allow_launch: bool = True) -> dict:
    """툴을 호출하고 응답 봉투(dict)를 그대로 돌려준다.

    params는 dict로 받는다(**kwargs가 아니다). 툴 인자에 `timeout` 같은 이름이
    있어도 이 함수의 인자와 충돌하지 않게 하기 위함이다.
    allow_launch=False면 연결 거부 때 `launch` 블록을 붙이지 않는다(launch 모듈 내부 호출용).
    """
    params = params or {}
    proxy = xmlrpc.client.ServerProxy(
        f"http://{_host}:{_port}",
        allow_none=True,
        transport=_TimeoutTransport(timeout),
    )
    try:
        raw = proxy.call(tool, json.dumps(params, ensure_ascii=False, default=str))
    except (ConnectionRefusedError, socket.gaierror, OSError) as e:
        if isinstance(e, socket.timeout) or isinstance(e, TimeoutError):
            return _busy(timeout)
        return _unreachable(tool, params, timeout, allow_launch)
    except http.client.HTTPException:
        return _unreachable(tool, params, timeout, allow_launch)
    except xmlrpc.client.Fault as e:
        return {"ok": False, "error": f"애드온 오류: {e.faultString}"}

    try:
        return json.loads(raw)
    except Exception as e:
        return {"ok": False, "error": f"응답 파싱 실패: {e}", "raw": str(raw)[:2000]}


def _vtuple(v) -> tuple[int, ...]:
    out = []
    for part in str(v or "").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out)


UPDATE_GUIDE = "https://wavesimm.github.io/cadxray/setup/02-cadxray/#업데이트"
_UVX = "uvx --refresh --from git+https://github.com/WaveSimm/cadxray#subdirectory=bridge cadxray"


def _installed_addon_version(freecad_version) -> str | None:
    """실행 중인 FreeCAD 버전의 Mod 폴더에 깔린 애드온 파일의 버전(못 찾으면 None)."""
    try:
        from . import cli

        item = cli._addon_for_version(cli.installed_addons(), freecad_version)
        return item[1] if item else None
    except Exception:
        return None


def update_info(addon_version, bridge_version=None, installed_version=None) -> dict | None:
    """브릿지와 애드온 버전이 다르면 무엇을 어떻게 올리는지. 같으면 None.

    둘은 따로 갱신된다: 애드온은 FreeCAD Mod 폴더에 복사된 파일(설치 명령을 다시 실행해야 바뀜),
    브릿지는 AI 툴이 uvx로 받아 실행하는 쪽(받아 둔 사본을 계속 쓸 수 있음).
    반환: {"outdated": "addon"|"bridge", "addon_version", "bridge_version", "command", "steps": [...], "guide"}"""
    from . import __version__

    bridge_version = bridge_version or __version__
    if not addon_version or _vtuple(addon_version) == _vtuple(bridge_version):
        return None
    info = {"addon_version": str(addon_version), "bridge_version": str(bridge_version), "guide": UPDATE_GUIDE}
    if _vtuple(addon_version) < _vtuple(bridge_version):
        if installed_version and _vtuple(installed_version) >= _vtuple(bridge_version):
            # 새 파일은 이미 깔려 있고 FreeCAD가 옛 것을 물고 있을 뿐이다 → 다시 설치할 필요 없다
            info.update(outdated="addon", command=None, steps=[f"FreeCAD를 껐다 켠다(새 애드온 {installed_version} 파일은 이미 설치돼 있습니다)"])
        else:
            info.update(outdated="addon", command=f"{_UVX} install",
                        steps=[f"터미널에서 실행: {_UVX} install", "FreeCAD를 껐다 켠다"])
    else:
        info.update(outdated="bridge", command=f"{_UVX} doctor",
                    steps=[f"터미널에서 실행: {_UVX} doctor", "AI 툴에서 cadxray를 다시 연결한다(Claude Code: /mcp → Reconnect, 또는 AI 툴을 껐다 켠다)"])
    return info


def version_note(addon_version, bridge_version=None, installed_version=None) -> str | None:
    """update_info를 사람이 읽는 한 문단으로: 무엇이 옛 것인지 → 방법(번호) → 안내 링크. 같으면 None."""
    info = update_info(addon_version, bridge_version, installed_version)
    if info is None:
        return None
    steps = " ".join(f"{'①②③'[i]} {t}." for i, t in enumerate(info["steps"]))
    if info["outdated"] == "addon":
        head = (f"FreeCAD 쪽 애드온({info['addon_version']})이 브릿지({info['bridge_version']})보다 옛 버전입니다. "
                "새 기능을 부르면 '알 수 없는 op' 같은 오류가 날 수 있습니다.")
    else:
        head = (f"브릿지({info['bridge_version']})가 FreeCAD 쪽 애드온({info['addon_version']})보다 옛 버전입니다. "
                "동작은 하지만 AI가 새 옵션을 모릅니다.")
    return f"{head} 업데이트 방법: {steps} 자세히: {info['guide']}"


def annotate_versions(result: dict) -> dict:
    """ping 응답에 bridge_version을 넣고, 애드온과 다르면 data.update(방법)와 warnings(문장)로 알린다."""
    from . import __version__

    data = result.get("data") if isinstance(result, dict) else None
    if result.get("ok") and isinstance(data, dict):
        data["bridge_version"] = __version__
        info = update_info(data.get("addon_version"))
        if info:
            installed = _installed_addon_version(data.get("freecad_version")) if info["outdated"] == "addon" else None
            info = update_info(data.get("addon_version"), installed_version=installed)
            data.setdefault("update", info)
            if not any("옛 버전" in str(w) for w in result.get("warnings") or []):      # 애드온이 이미 알렸으면 겹치지 않게
                result.setdefault("warnings", []).append(version_note(data.get("addon_version"), installed_version=installed))
    return result


def call(tool: str, params: dict | None = None, timeout: float = DEFAULT_TIMEOUT) -> str:
    """MCP 툴이 그대로 반환할 JSON 문자열."""
    return json.dumps(call_raw(tool, params, timeout), ensure_ascii=False, indent=2)
