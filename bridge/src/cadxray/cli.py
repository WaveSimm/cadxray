"""cadxray 명령줄.

    cadxray                          MCP 서버 실행 (Claude Code가 부른다)
    cadxray install [--dev] [--dest 경로]   애드온을 FreeCAD에 설치
    cadxray doctor                   무엇이 안 되는지 진단

install은 패키지에 동봉된 애드온(freecad/cadxray + package.xml)을 FreeCAD Mod/cadxray 에 복사한다.
--dev 는 저장소 체크아웃을 심링크로 연결한다(코드를 고치면 바로 반영).
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import sys
from pathlib import Path

from . import client, launch

ADDON_NAME = "cadxray"
LEGACY_ADDON_NAME = "CadXray"
ADDON_PARTS = ("freecad", "package.xml", "LICENSE")
REPO_URL = "https://github.com/WaveSimm/cadxray"
GIT_SPEC = f"git+{REPO_URL}#subdirectory=bridge"


# --- 경로 --------------------------------------------------------------------


def bundled_addon_dir() -> Path | None:
    """휠에 동봉된 애드온 루트(freecad/, package.xml, LICENSE가 있는 폴더)."""
    p = Path(__file__).resolve().parent / "addon"
    return p if (p / "freecad" / "cadxray").is_dir() else None


def repo_addon_dir() -> Path | None:
    """저장소 체크아웃에서 실행 중이면 저장소 루트 (freecad/cadxray 가 있는 곳)."""
    try:
        p = Path(__file__).resolve().parents[3]
    except IndexError:
        return None
    return p if (p / "freecad" / "cadxray").is_dir() else None


def _versioned(base: Path) -> list[Path]:
    """base 아래 버전별 설정 폴더(v26-3, v1-1 …)의 Mod. 새 버전이 앞. 폴더가 없으면 알려진 이름으로."""
    def key(p: Path) -> tuple[int, ...]:
        return tuple(int(x) for x in re.findall(r"\d+", p.name))

    try:
        found = [p for p in base.iterdir() if p.is_dir() and re.fullmatch(r"v\d+-\d+", p.name)]
    except OSError:
        found = []
    names = [p.name for p in sorted(found, key=key, reverse=True)]
    for n in ("v26-3", "v1-1"):
        if n not in names:
            names.append(n)
    return [base / n / "Mod" for n in names]


def mod_candidates() -> list[Path]:
    """OS별 FreeCAD Mod 폴더 후보. 존재하는 것을 앞에 둔다(버전별 폴더는 새 버전부터)."""
    home = Path.home()
    out: list[Path] = []
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support" / "FreeCAD"
        out += _versioned(base) + [base / "Mod"]
    elif os.name == "nt":
        appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
        base = appdata / "FreeCAD"
        out += _versioned(base) + [base / "Mod"]
    else:
        base = home / ".local" / "share" / "FreeCAD"
        flat = home / ".var" / "app" / "org.freecad.FreeCAD" / "data" / "FreeCAD"
        out += _versioned(base) + [base / "Mod", home / ".FreeCAD" / "Mod"]
        out += _versioned(flat) + [flat / "Mod", home / "snap" / "freecad" / "common" / "Mod"]
    existing = [p for p in out if p.is_dir()]
    return existing + [p for p in out if p not in existing]


def addon_version(path: Path) -> str | None:
    try:
        text = (path / "package.xml").read_text(encoding="utf-8")
        m = re.search(r"<version>([^<]+)</version>", text)
        return m.group(1).strip() if m else None
    except Exception:
        return None


def installed_addons() -> list[tuple[Path, str | None, bool]]:
    """(경로, 버전, 심링크 여부) - 존재하는 Mod 폴더 안의 CadXray."""
    out = []
    for mod in mod_candidates():
        for name in (ADDON_NAME, LEGACY_ADDON_NAME):
            target = mod / name
            if target.is_dir() or _is_link(target):
                # 대소문자를 가리지 않는 파일 시스템에서는 cadxray와 CadXray가 같은 폴더다 → 한 번만
                if any(os.path.normcase(str(target)) == os.path.normcase(str(p)) for p, _, _ in out):
                    continue
                out.append((target, addon_version(target), _is_link(target)))
    return out


# --- install --------------------------------------------------------------------


def install_targets() -> list[Path]:
    """--dest 를 안 줬을 때 설치할 Mod 폴더들.

    FreeCAD 버전마다 설정 폴더가 따로다(v1-1, v26-3 …). 여러 버전을 같이 쓰는 PC에서는 **존재하는 버전별 폴더 전부**에 넣는다 —
    한 곳에만 넣으면 다른 버전은 옛 애드온으로 남는다(26.3은 첫 실행 때 1.1의 Mod를 복사해 오므로 옛 사본이 생긴다).
    버전별 폴더가 하나도 없으면 예전처럼 처음 존재하는 후보 하나."""
    existing = [p for p in mod_candidates() if p.is_dir()]
    versioned = [p for p in existing if re.fullmatch(r"v\d+-\d+", p.parent.name)]
    return versioned or existing[:1]


def _is_link(p: Path) -> bool:
    """심링크 또는 Windows junction. junction은 is_symlink()가 False라 따로 본다(rmtree하면 대상까지 지울 수 있다)."""
    isjunction = getattr(os.path, "isjunction", None)
    return p.is_symlink() or bool(isjunction and isjunction(p))


def _remove_existing(old: Path) -> None:
    if not (_is_link(old) or old.exists()):
        return
    print(f"기존 설치를 지웁니다: {old}")
    if old.is_symlink() or old.is_file():
        old.unlink()
    elif _is_link(old):
        os.rmdir(old)            # junction: 연결만 지운다(대상 폴더는 그대로)
    else:
        shutil.rmtree(old)


def _install_one(src: Path, dest_dir: Path, dev: bool) -> tuple[Path, str]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / ADDON_NAME
    for old in (target, dest_dir / LEGACY_ADDON_NAME):   # 0.6 이하의 Mod/CadXray(옛 레이아웃)도 치운다 — 둘 다 있으면 서버가 두 번 뜬다
        _remove_existing(old)

    def copy_parts() -> None:
        # 저장소 루트 전체가 아니라 애드온에 필요한 것만 (freecad/, package.xml, LICENSE)
        target.mkdir(parents=True, exist_ok=True)
        for part in ADDON_PARTS:
            sp = src / part
            if sp.is_dir():
                shutil.copytree(sp, target / part, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            elif sp.is_file():
                shutil.copy2(sp, target / part)

    mode = "복사"
    if dev:
        try:
            target.symlink_to(src, target_is_directory=True)   # 저장소 루트를 통째로 — FreeCAD는 freecad/ 만 본다
            mode = "심링크"
        except (OSError, NotImplementedError) as e:
            print(f"심링크 실패({e}) - 복사로 전환합니다. (Windows는 개발자 모드가 필요합니다)")
            copy_parts()
    else:
        copy_parts()
    return target, mode


def cmd_install(args: argparse.Namespace) -> int:
    if args.dev:
        src = repo_addon_dir()
        if src is None:
            print("--dev 는 저장소 체크아웃(bridge/ 옆에 freecad/cadxray 가 있는 곳)에서만 됩니다.", file=sys.stderr)
            return 1
    else:
        src = bundled_addon_dir() or repo_addon_dir()
        if src is None:
            print("동봉된 애드온을 찾을 수 없습니다. 패키지가 깨졌습니다.", file=sys.stderr)
            return 1

    if args.dest:
        dests = [Path(args.dest).expanduser()]
    else:
        dests = install_targets()
        if not dests:
            print("FreeCAD Mod 폴더를 찾지 못했습니다. FreeCAD를 한 번 실행한 뒤 다시 하거나 --dest 로 지정하세요.")
            for p in mod_candidates():
                print("   후보:", p)
            return 1
        if len(dests) > 1:
            print(f"FreeCAD 설정 폴더가 {len(dests)}개 있어 모두에 설치합니다 (한 곳만 원하면 --dest):")
            for p in dests:
                print("   ", p)

    for dest_dir in dests:
        target, mode = _install_one(src, dest_dir, args.dev)
        print(f"애드온 {mode} 완료: {target}  (버전 {addon_version(target) or '?'})")
    print()
    print("다음 단계:")
    print("  1. FreeCAD를 껐다가 다시 켭니다 - 서버가 자동으로 시작됩니다 (리포트 뷰에 '서버 시작 ... 9877')")
    print("  2. Claude Code에 등록합니다 (한 번만). 이 줄을 그대로 붙여 넣으세요:")
    print()
    print(f"     {register_command()}")
    print()
    print("  3. 확인: cadxray doctor")
    return 0


def register_command() -> str:
    """이 실행 파일이 어떻게 설치됐는지에 따라 알맞은 claude mcp add 명령."""
    repo = repo_addon_dir()
    if repo is not None:
        bridge = repo / "bridge"
        # --no-sync: `uv run`은 버전이 바뀌면 패키지를 다시 깔며 .venv/Scripts/cadxray.exe를 지우려 한다. 다른 AI 툴이 브릿지를
        # 띄워 둔 채면 그 파일이 잠겨 있어(Windows) 새로 띄우는 쪽이 "failed to remove file … cadxray.exe"로 죽는다 [이 PC에서 확인].
        # 의존성을 바꿨을 때만 bridge 폴더에서 `uv sync`를 직접 한다.
        return f'claude mcp add --scope user cadxray -- uv --directory "{bridge}" run --no-sync cadxray'
    return f"claude mcp add --scope user cadxray -- uvx --from {GIT_SPEC} cadxray"


# --- doctor ---------------------------------------------------------------------


def _ok(msg: str) -> None:
    print(f"  [OK] {msg}")


def _bad(msg: str, fix: str | None = None) -> None:
    print(f"  [!!] {msg}")
    if fix:
        print(f"       → {fix}")


def _addon_for_version(found, freecad_version):
    """실행 중인 FreeCAD 버전(예: '26.3.0')의 설정 폴더(v26-3)에 있는 설치. 못 찾으면 첫 번째."""
    if not found:
        return None
    parts = str(freecad_version or "").split(".")
    if len(parts) >= 2:
        tag = f"v{parts[0]}-{parts[1]}"
        for item in found:
            if item[0].parent.parent.name == tag:
                return item
    return found[0]


def cmd_doctor(args: argparse.Namespace) -> int:
    problems = 0
    from . import __version__

    print(f"cadxray doctor  (브릿지 {__version__}, Python {sys.version.split()[0]}, {sys.platform})")
    print()

    print("1. 애드온 설치")
    found = installed_addons()
    if not found:
        problems += 1
        _bad("FreeCAD Mod 폴더에 CadXray 가 없습니다.", "cadxray install")
        for p in mod_candidates()[:3]:
            print(f"       후보 폴더: {p}  ({'있음' if p.is_dir() else '없음'})")
    for path, ver, link in found:
        _ok(f"{path}  버전 {ver or '?'}  {'(심링크 - 개발용)' if link else ''}")
    vers = {v for _, v, _ in found if v}
    if len(vers) > 1:
        problems += 1
        _bad(f"설치된 폴더마다 애드온 버전이 다릅니다({', '.join(sorted(vers))}). FreeCAD 버전에 따라 옛 애드온이 뜹니다.", "cadxray install  (모든 버전 폴더에 다시 설치)")

    print("2. FreeCAD 서버 (127.0.0.1:%d)" % client.default_port())
    host, port = client.default_host(), client.default_port()
    client.configure(host, port)
    s = socket.socket()
    s.settimeout(1.5)
    try:
        s.connect((host, port))
        port_open = True
    except Exception:
        port_open = False
    finally:
        s.close()
    if not port_open:
        problems += 1
        _bad(
            "포트가 닫혀 있습니다 - FreeCAD가 꺼져 있거나 서버가 안 떴습니다.",
            "FreeCAD를 켜세요. 자동시작이 꺼져 있으면 워크벤치 'CAD X-ray' → Start Server",
        )
        b = launch.assess("refused")   # AI가 띄울 수 있는 상황인지 같은 판정을 보여 준다 (7.44)
        if b["mode"] == "off":
            print("       자동 실행: 꺼짐 (CADXRAY_LAUNCH=off)")
        else:
            if b.get("exe"):
                state = "AI가 띄울 수 있습니다" if b["can_launch"] else "띄울 수 없습니다"
                print(f"       자동 실행({b['mode']}): {state} - {b['exe']} (FreeCAD {b.get('freecad_version') or '?'})")
            for r in b["reasons"]:
                _bad(f"자동 실행 {r['grade']}: {r['message']}")
    else:
        r = client.call_raw("ping", timeout=10)
        if r.get("ok"):
            d = r["data"]
            _ok(f"FreeCAD {d.get('freecad_version')}  GUI={d.get('gui')}  애드온 {d.get('addon_version')}  열린 문서 {d.get('documents')}개")
            mine0 = _addon_for_version(found, d.get("freecad_version"))
            info = client.update_info(d.get("addon_version"), installed_version=mine0[1] if mine0 else None)
            if info:
                problems += 1
                which = "FreeCAD 쪽 애드온이" if info["outdated"] == "addon" else "브릿지가"
                _bad(f"{which} 옛 버전입니다 (애드온 {info['addon_version']}, 브릿지 {info['bridge_version']}). 업데이트 방법:")
                for i, step in enumerate(info["steps"], 1):
                    print(f"       {i}. {step}")
                print(f"       자세히: {info['guide']}")
            mine = _addon_for_version(found, d.get("freecad_version"))
            if mine and d.get("addon_version") and mine[1] and d["addon_version"] != mine[1]:
                _bad(f"실행 중인 애드온({d['addon_version']})과 설치된 파일({mine[1]}, {mine[0]})의 버전이 다릅니다.", "FreeCAD를 재시작하세요.")
        else:
            problems += 1
            _bad(f"포트는 열렸지만 ping 실패: {r.get('error')}", "다른 프로그램이 9877을 쓰고 있을 수 있습니다. CAD X-ray → Set Port… 로 바꾸세요.")

    print("3. Claude Code 등록")
    print("     claude mcp list  로 'cadxray' 가 보여야 합니다. 없으면:")
    print(f"     {register_command()}")

    print()
    if problems:
        print(f"문제 {problems}개. 위의 → 를 따라 하세요.")
        return 1
    print("전부 정상입니다. Claude Code에서 '지금 열린 모델 진단해줘' 라고 해 보세요.")
    return 0


# --- main -------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    # Windows 콘솔(cp949)에서 못 찍는 글자가 있어도 죽지 않게
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(prog="cadxray", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default=client.default_host(), help="애드온 서버 주소 (기본 127.0.0.1)")
    parser.add_argument("--port", type=int, default=client.default_port(), help="애드온 서버 포트 (기본 9877)")
    from .server import add_launch_arguments

    add_launch_arguments(parser)
    sub = parser.add_subparsers(dest="cmd")
    p_inst = sub.add_parser("install", help="애드온을 FreeCAD Mod 폴더에 설치")
    p_inst.add_argument("--dev", action="store_true", help="저장소 체크아웃을 심링크로 연결 (개발용)")
    p_inst.add_argument("--dest", help="Mod 폴더 경로를 직접 지정")
    sub.add_parser("doctor", help="설치·연결 상태 진단")
    sub.add_parser("serve", help="MCP 서버 실행 (기본 동작)")

    args = parser.parse_args(argv)
    launch.configure(mode=args.launch, exe=args.freecad_exe, startup_timeout=args.startup_timeout)
    if args.cmd == "install":
        return cmd_install(args)
    if args.cmd == "doctor":
        return cmd_doctor(args)

    from . import server

    client.configure(args.host, args.port)
    server.mcp.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
