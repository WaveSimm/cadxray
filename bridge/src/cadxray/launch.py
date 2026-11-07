"""FreeCAD 자동 실행 (명세 7.44, M17).

연결이 **거부**됐을 때(FreeCAD가 없거나 서버가 안 떴을 때) 띄울 수 있는지 판정해 응답에
`launch` 블록으로 싣고, 사용자가 허락하면 `launch_freecad` 툴이 띄운다. 기본은 묻기(ask).

설정은 환경변수·CLI 인자만 쓴다(TOML 없음 — Python 3.10엔 tomllib이 없고 브릿지 의존성은 mcp만).
    CADXRAY_LAUNCH            ask(기본) | on | off               --launch
    CADXRAY_FREECAD_EXE       실행 파일 경로(비우면 자동 탐색)      --freecad-exe
    CADXRAY_STARTUP_TIMEOUT   포트가 열릴 때까지 기다리는 초(기본 60)  --startup-timeout

가드(띄우면 안 되는 상황)와 등급:
    process_exists_port_closed  deny   FreeCAD는 떠 있는데 포트가 닫힘 → 서버 미시작·포트 불일치
    port_open_no_response       deny   포트는 열렸는데 응답 없음(대화상자·긴 작업) → 두 번째 인스턴스 금지
    exe_not_found               deny
    addon_missing_in_exe        deny
    exe_ambiguous               warn   launch_freecad(exe=...)로 고른다
    autostart_off               warn   띄워도 Start Server를 직접 눌러야 함
deny는 mode=on과 launch_freecad를 모두 막고, warn은 mode=on만 막는다(명시 호출은 통과).

자식 프로세스는 stdin/stdout/stderr를 끊고(MCP stdio 스트림 보호) 분리해서(DETACHED / 새 세션)
띄운다 — 브릿지가 죽어도 FreeCAD는 남는다. 사실 근거는 docs/api-notes.md 21장.
"""

from __future__ import annotations

import glob
import os
import shutil
import socket
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

MODES = ("ask", "on", "off")
DEFAULT_STARTUP_TIMEOUT = 60.0
CONNECT_TIMEOUT = 2.0
POLL_INTERVAL = 0.5
GRADE_ORDER = {"ok": 0, "info": 1, "warn": 2, "deny": 3}

_config: dict = {"mode": None, "exe": None, "startup_timeout": None}
_info_cache: dict[str, dict] = {}
_launching = False

# Windows: 콘솔 없는 부모(MCP 서버)에서 콘솔 프로그램(freecadcmd·tasklist)을 부르면 창이 깜빡인다 → 숨긴다
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


# --- 설정 -----------------------------------------------------------------------


def default_mode() -> str:
    v = os.environ.get("CADXRAY_LAUNCH", "ask").strip().lower()
    return v if v in MODES else "ask"


def default_exe() -> str | None:
    v = os.environ.get("CADXRAY_FREECAD_EXE", "").strip()
    return v or None


def default_startup_timeout() -> float:
    try:
        return float(os.environ.get("CADXRAY_STARTUP_TIMEOUT", DEFAULT_STARTUP_TIMEOUT))
    except ValueError:
        return DEFAULT_STARTUP_TIMEOUT


def configure(mode: str | None = None, exe: str | None = None, startup_timeout: float | None = None) -> None:
    if mode:
        _config["mode"] = mode if mode in MODES else "ask"
    if exe is not None:
        _config["exe"] = exe or None
    if startup_timeout is not None:
        _config["startup_timeout"] = float(startup_timeout)


def mode() -> str:
    return _config["mode"] or default_mode()


def configured_exe() -> str | None:
    return _config["exe"] or default_exe()


def startup_timeout() -> float:
    return _config["startup_timeout"] or default_startup_timeout()


def is_launching() -> bool:
    return _launching


# --- 실행 파일 탐색 ----------------------------------------------------------------


def _glob_many(patterns: list[str]) -> list[str]:
    out: list[str] = []
    for p in patterns:
        out.extend(glob.glob(os.path.expandvars(os.path.expanduser(p))))
    return out


def find_candidates() -> list[str]:
    """FreeCAD GUI 실행 파일 후보. 설정(exe)이 있으면 그것만(없는 경로면 빈 목록)."""
    fixed = configured_exe()
    if fixed:
        return [fixed] if Path(fixed).is_file() else []
    found: list[str] = []
    for name in ("freecad", "FreeCAD"):
        w = shutil.which(name)
        if w:
            found.append(w)
    if os.name == "nt":
        pats = []
        for var, default in (("ProgramFiles", r"C:\Program Files"), ("ProgramFiles(x86)", r"C:\Program Files (x86)")):
            pats.append(os.path.join(os.environ.get(var, default), "FreeCAD*", "bin", "freecad.exe"))
        la = os.environ.get("LOCALAPPDATA")
        if la:
            pats.append(os.path.join(la, "Programs", "FreeCAD*", "bin", "freecad.exe"))
        found += _glob_many(pats)
    elif sys.platform == "darwin":
        found += _glob_many([
            "/Applications/FreeCAD*.app/Contents/MacOS/FreeCAD",
            "~/Applications/FreeCAD*.app/Contents/MacOS/FreeCAD",
        ])
    else:
        found += _glob_many([
            "/usr/bin/freecad", "/usr/bin/FreeCAD", "/usr/local/bin/freecad",
            "/snap/bin/freecad", "~/.local/bin/freecad",
            "~/Applications/FreeCAD*.AppImage",
            "/var/lib/flatpak/exports/bin/org.freecad.FreeCAD",
            "~/.local/share/flatpak/exports/bin/org.freecad.FreeCAD",
        ])
    out, seen = [], set()
    for f in found:
        if not os.path.isfile(f) or "freecadcmd" in os.path.basename(f).lower():
            continue
        key = os.path.normcase(os.path.realpath(f))
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out


def _console_exe(exe: str) -> str | None:
    """같은 폴더의 콘솔 실행 파일(freecadcmd). 설정 경로를 묻는 데 쓴다 [api-notes 21장]."""
    d = Path(exe).parent
    for name in ("freecadcmd.exe", "FreeCADCmd.exe", "freecadcmd", "FreeCADCmd"):
        p = d / name
        if p.is_file():
            return str(p)
    return None


def _parse_dump_config(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip()
    return out


def exe_info(exe: str) -> dict:
    """{"version", "user_app_data", "console"} — `freecadcmd --dump-config`(0.05 s)로 읽는다. 못 읽으면 None 값."""
    if exe in _info_cache:
        return _info_cache[exe]
    info: dict = {"version": None, "user_app_data": None, "console": _console_exe(exe)}
    if info["console"]:
        try:
            r = subprocess.run(
                [info["console"], "--dump-config"],
                capture_output=True, text=True, errors="replace", timeout=30, creationflags=_NO_WINDOW,
            )
            cfg = _parse_dump_config(r.stdout)
            info["version"] = cfg.get("ExeVersion") or None
            info["user_app_data"] = cfg.get("UserAppData") or None
        except Exception:
            pass
    _info_cache[exe] = info
    return info


def addon_present(info: dict) -> tuple[bool, str | None]:
    """(있는지, 확인한 경로). exe의 UserAppData/Mod 를 보고, 모르면 cli.installed_addons()로 대신한다."""
    uad = info.get("user_app_data")
    if uad:
        mod = Path(uad) / "Mod"
        for name in ("cadxray", "CadXray"):
            p = mod / name
            if p.exists() or p.is_symlink():
                return True, str(p)
        return False, str(mod)
    from . import cli

    found = cli.installed_addons()
    return (True, str(found[0][0])) if found else (False, None)


def _autostart_from_tree(root: ET.Element) -> bool:
    for grp in root.iter("FCParamGroup"):
        if grp.get("Name") != "CadXray":
            continue
        for b in grp.findall("FCBool"):
            if b.get("Name") == "AutoStart":
                return b.get("Value") not in ("0", "false", "False")
    return True  # 항목이 없으면 기본값 켜짐 (settings.get_autostart의 기본과 같다)


def autostart_enabled(info: dict) -> bool | None:
    """user.cfg의 Mod/CadXray/AutoStart. 파일을 못 읽으면 None(모름)."""
    uad = info.get("user_app_data")
    if not uad:
        return None
    cfg = Path(uad) / "user.cfg"
    if not cfg.is_file():
        return None
    try:
        return _autostart_from_tree(ET.parse(cfg).getroot())
    except Exception:
        return None


# --- 상태 진단 ---------------------------------------------------------------------


def process_running() -> bool | None:
    """FreeCAD GUI 프로세스가 있는지(freecadcmd 제외). 못 알아내면 None."""
    try:
        if os.name == "nt":
            r = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq freecad.exe", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, errors="replace", timeout=15, creationflags=_NO_WINDOW,
            )
            return '"freecad.exe"' in r.stdout.lower()
        for name in ("FreeCAD", "freecad"):
            r = subprocess.run(["pgrep", "-x", name], capture_output=True, text=True, timeout=15)
            if r.returncode == 0 and r.stdout.strip():
                return True
        return False
    except Exception:
        return None


def port_open(timeout: float = CONNECT_TIMEOUT) -> bool:
    from . import client

    host, port = client.address()
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


# --- 판정 -------------------------------------------------------------------------


def _reason(code: str, grade: str, message: str) -> dict:
    return {"code": code, "grade": grade, "message": message}


def assess(situation: str = "refused", exe: str | None = None, timeout: float | None = None) -> dict:
    """연결 실패 응답에 싣는 `launch` 블록.

    situation="refused": 연결 거부(FreeCAD 없음·서버 안 뜸) → 띄울 수 있는지 가드를 평가한다.
    situation="timeout": 포트는 열렸는데 응답 없음 → 띄우지 않는다(deny).
    """
    from . import client

    _, port = client.address()
    m = mode()
    block: dict = {"mode": m, "can_launch": False, "grade": "ok", "reasons": [], "exe": None, "candidates": [], "how": ""}
    reasons: list[dict] = block["reasons"]

    if situation == "timeout":
        if timeout is not None:
            msg = (f"FreeCAD는 떠 있고 포트 {port}도 열려 있지만 {timeout:.0f}초 안에 응답하지 않았습니다. "
                   "저장·복구 대화상자가 떠 있거나 긴 재계산·execute_code가 돌고 있을 수 있습니다. "
                   "FreeCAD 창을 확인해 주세요. 두 번째 FreeCAD는 띄우지 않습니다.")
        else:
            msg = f"FreeCAD는 떠 있고 포트 {port}도 열려 있지만 응답하지 않습니다. FreeCAD 창을 확인해 주세요."
        reasons.append(_reason("port_open_no_response", "deny", msg))
        block["grade"] = "deny"
        block["how"] = "띄울 수 없습니다. 위 사유를 사용자에게 그대로 전하고 FreeCAD 창을 확인하게 하세요."
        return block

    if m == "off":
        block["how"] = "자동 실행이 꺼져 있습니다(CADXRAY_LAUNCH=off). 사용자가 FreeCAD를 직접 켜야 합니다."
        return block

    if process_running():
        reasons.append(_reason(
            "process_exists_port_closed", "deny",
            f"FreeCAD가 이미 실행 중인데 포트 {port}가 닫혀 있습니다. 서버가 안 뜬 것입니다 — "
            "FreeCAD에서 워크벤치 'CAD X-ray' → Start Server를 누르세요(Auto Start가 꺼져 있으면 켜세요). "
            "포트를 바꿨다면 브릿지의 --port를 맞추세요. 두 번째 FreeCAD는 띄우지 않습니다.",
        ))

    if exe:
        cands = [exe] if Path(exe).is_file() else []
        if not cands:
            reasons.append(_reason("exe_not_found", "deny", f"지정한 FreeCAD 실행 파일이 없습니다: {exe}"))
    else:
        cands = find_candidates()
        if not cands:
            hint = f"지정한 경로가 없습니다: {configured_exe()}" if configured_exe() else "자동 탐색에 걸리지 않았습니다"
            reasons.append(_reason(
                "exe_not_found", "deny",
                f"FreeCAD 실행 파일을 찾지 못했습니다({hint}). "
                "환경변수 CADXRAY_FREECAD_EXE(또는 --freecad-exe)에 FreeCAD 실행 파일 경로를 지정해 주세요.",
            ))
    block["candidates"] = cands

    if len(cands) > 1:
        reasons.append(_reason(
            "exe_ambiguous", "warn",
            "FreeCAD 설치가 여러 개 보입니다: " + ", ".join(cands) + ". "
            "어느 것을 띄울지 사용자에게 묻고 launch_freecad(exe=...)로 고르거나, CADXRAY_FREECAD_EXE로 지정해 주세요.",
        ))
    elif len(cands) == 1:
        chosen = cands[0]
        block["exe"] = chosen
        info = exe_info(chosen)
        block["freecad_version"] = info.get("version")
        present, path = addon_present(info)
        if not present:
            where = f"Mod 폴더({path})" if path else "Mod 폴더"
            reasons.append(_reason(
                "addon_missing_in_exe", "deny",
                f"이 FreeCAD({info.get('version') or '버전 모름'})의 {where}에 cadxray 애드온이 없어 띄워도 연결되지 않습니다. "
                "먼저 `cadxray install`을 하세요.",
            ))
        if autostart_enabled(info) is False:
            reasons.append(_reason(
                "autostart_off", "warn",
                "이 FreeCAD의 CAD X-ray Auto Start가 꺼져 있습니다. 띄운 뒤 워크벤치 'CAD X-ray' → Start Server를 "
                "직접 눌러야 연결됩니다(자동 대기는 그 전에 끝날 수 있습니다).",
            ))

    grade = "ok"
    for r in reasons:
        if GRADE_ORDER[r["grade"]] > GRADE_ORDER[grade]:
            grade = r["grade"]
    block["grade"] = grade
    block["can_launch"] = grade != "deny"

    if grade == "deny":
        block["how"] = "띄울 수 없습니다. reasons[].message를 사용자에게 그대로 전하세요."
    elif block["exe"] is None:
        block["how"] = "사용자에게 어느 FreeCAD를 쓸지 물은 뒤 launch_freecad(exe=<candidates 중 하나>)를 부르세요."
    else:
        block["how"] = (
            "FreeCAD가 꺼져 있습니다. 사용자에게 띄울지 물어 허락을 받은 뒤 launch_freecad를 부르세요"
            f"(포트가 열릴 때까지 최대 {startup_timeout():.0f}초 기다립니다). 허락 없이 부르지 않습니다."
        )
    return block


# --- 실행 -------------------------------------------------------------------------


def _spawn(cmd: list[str]) -> subprocess.Popen:
    kwargs: dict = dict(
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        close_fds=True, cwd=str(Path.home()),
    )
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)


def _fail(error: str, code: str, **extra) -> dict:
    out = {"ok": False, "error": error, "error_code": code}
    out.update(extra)
    return out


def launch(file: str | None = None, exe: str | None = None) -> dict:
    """FreeCAD를 띄우고 애드온 포트가 열려 ping이 되기까지 기다린다. 사용자 허락 뒤에만 부른다."""
    global _launching
    from . import client

    t0 = time.time()
    _, port = client.address()

    if port_open():
        r = client.call_raw("ping", timeout=15, allow_launch=False)
        if r.get("ok"):
            data = r.get("data") or {}
            return {
                "ok": True,
                "data": {"launched": False, "reason": "already_running", "addon_ready": True,
                         "freecad_version": data.get("freecad_version")},
                "warnings": ["FreeCAD가 이미 떠 있고 응답합니다. 띄우지 않았습니다."],
                "elapsed_ms": int((time.time() - t0) * 1000),
            }
        return _fail(r.get("error", "응답 없음"), "freecad_busy", launch=assess("timeout", timeout=15))

    if mode() == "off":
        return _fail("자동 실행이 꺼져 있습니다(CADXRAY_LAUNCH=off). 사용자가 FreeCAD를 직접 켜야 합니다.", "launch_disabled")

    if file is not None and not Path(file).is_file():
        return _fail(f"열 파일이 없습니다: {file}", "file_not_found")

    block = assess("refused", exe=exe)
    if block["grade"] == "deny":
        return _fail(" ".join(r["message"] for r in block["reasons"]), block["reasons"][0]["code"], launch=block)
    if block["exe"] is None:
        return _fail("FreeCAD 설치가 여러 개입니다. exe 인자로 하나를 고르세요: " + ", ".join(block["candidates"]),
                     "exe_ambiguous", launch=block)

    cmd = [block["exe"]] + ([str(Path(file).resolve())] if file else [])
    try:
        proc = _spawn(cmd)
    except OSError as e:
        return _fail(f"FreeCAD를 실행하지 못했습니다: {e}", "launch_failed", launch=block)

    warnings = [r["message"] for r in block["reasons"]]
    _launching = True
    try:
        deadline = t0 + startup_timeout()
        while time.time() < deadline:
            rc = proc.poll()
            if rc is not None:
                return _fail(f"FreeCAD가 바로 종료됐습니다(종료 코드 {rc}). 직접 실행해 오류를 확인해 주세요: {cmd[0]}",
                             "launch_failed", data={"launched": True, "pid": proc.pid, "exit_code": rc})
            if port_open(1.0):
                r = client.call_raw("ping", timeout=15, allow_launch=False)
                if r.get("ok"):
                    data = r.get("data") or {}
                    return {
                        "ok": True,
                        "data": {
                            "launched": True, "pid": proc.pid, "exe": cmd[0], "file": cmd[1] if file else None,
                            "addon_ready": True, "elapsed_s": round(time.time() - t0, 1),
                            "freecad_version": data.get("freecad_version"),
                            "documents": data.get("documents"),
                        },
                        "warnings": warnings,
                        "elapsed_ms": int((time.time() - t0) * 1000),
                    }
            time.sleep(POLL_INTERVAL)
    finally:
        _launching = False

    return _fail(
        f"FreeCAD를 띄웠지만(pid {proc.pid}) {startup_timeout():.0f}초 안에 포트 {port}가 열리지 않았습니다. "
        "FreeCAD 창에 복구·저장 대화상자가 떠 있는지, 워크벤치 'CAD X-ray'의 Auto Start가 켜져 있는지 확인해 주세요. "
        "프로세스는 그대로 두었습니다 — 연결되면 ping을 다시 부르면 됩니다.",
        "launch_timeout",
        data={"launched": True, "pid": proc.pid, "exe": cmd[0], "addon_ready": False, "elapsed_s": round(time.time() - t0, 1)},
        warnings=warnings,
    )
