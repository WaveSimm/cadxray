"""XML-RPC 서버 (127.0.0.1:9877).

메서드는 하나뿐이다: call(tool_name, params_json) -> json_string
툴을 추가해도 RPC 계층은 손대지 않는다 (명세 6.2).
"""

import inspect
import json
import threading
import traceback
import time
from xmlrpc.server import SimpleXMLRPCRequestHandler, SimpleXMLRPCServer

import FreeCAD

from . import main_thread
from .handlers import REGISTRY
from .handlers import util

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9877

_server = None
_thread = None
_bound = (None, None)

# --- 옛 브릿지 안내 -------------------------------------------------------------------
# 브릿지(AI 툴 쪽)와 애드온은 따로 갱신된다. 0.14.2부터 브릿지는 요청마다 HTTP 헤더로 자기 버전을 알린다.
# 헤더가 없으면(0.14.1 이하) 또는 애드온보다 낮으면, 그 브릿지는 스스로 알릴 방법이 없으므로 애드온이 응답에 안내를 붙인다.
# 옛 애드온은 모르는 헤더를 무시하므로 어떤 조합도 깨지지 않는다.
BRIDGE_HEADER = "X-Cadxray-Bridge"
BRIDGE_NOTE_INTERVAL = 600        # ping이 아닌 툴에는 이 간격(초)에 한 번만 붙인다
_ctx = threading.local()
_last_bridge_note = 0.0


class _Handler(SimpleXMLRPCRequestHandler):
    def do_POST(self):
        _ctx.http = True
        _ctx.bridge = self.headers.get(BRIDGE_HEADER)
        try:
            super().do_POST()
        finally:
            _ctx.http = False
            _ctx.bridge = None


def _vtuple(v):
    out = []
    for part in str(v or "").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out)


UPDATE_GUIDE = "https://wavesimm.github.io/cadxray/setup/02-cadxray/#업데이트"
_BRIDGE_UPDATE_COMMAND = "uvx --refresh --from git+https://github.com/WaveSimm/cadxray#subdirectory=bridge cadxray doctor"


def _bridge_note(tool_name):
    """이 요청을 보낸 브릿지가 애드온보다 옛 버전이면 안내(무엇이 옛 것인지 → 방법 → 링크), 아니면 None.
    프로세스 안에서 직접 부른 호출에는 붙이지 않는다."""
    global _last_bridge_note
    if not getattr(_ctx, "http", False):
        return None
    bridge = getattr(_ctx, "bridge", None)
    addon = util.ADDON_VERSION
    if bridge and _vtuple(bridge) >= _vtuple(addon):
        return None            # 브릿지가 더 새 것이면 브릿지 쪽이 알린다
    now = time.time()
    if tool_name != "ping" and now - _last_bridge_note < BRIDGE_NOTE_INTERVAL:
        return None
    _last_bridge_note = now
    seen = f"{bridge}" if bridge else "0.14.1 이하, 버전을 알리지 않음"
    return (f"이 요청을 보낸 브릿지({seen})가 FreeCAD 쪽 애드온({addon})보다 옛 버전입니다 — 업데이트할 수 있습니다. 지금도 동작하지만 AI가 새 옵션을 모릅니다. "
            f"업데이트 방법: ① 터미널에서 실행: {_BRIDGE_UPDATE_COMMAND}. "
            "② AI 툴에서 cadxray를 다시 연결한다(Claude Code: /mcp → Reconnect, 또는 AI 툴을 껐다 켠다). "
            f"자세히: {UPDATE_GUIDE}")


# 툴별 메인 스레드 대기 시간(초). 없으면 기본값.
_DEFAULT_TIMEOUT = 60


def _timeout_for(tool, params):
    if tool == "execute_code":
        try:
            return int(params.get("timeout", 300)) + 10
        except Exception:
            return 310
    if tool == "analyze_shape":
        # bop_check=True는 큰 형상에서 오래 걸린다 [api-notes 12장]
        return 120 if params.get("bop_check") else _DEFAULT_TIMEOUT
    if tool in ("tracked_recompute", "import_step"):
        # 큰 문서의 전체 재계산·큰 STEP 가져오기는 오래 걸릴 수 있다
        return 300
    if tool in ("find_holes", "check_interference"):
        # 수백 면 어셈블리 — common()이 느리다 [api-notes 12장]
        return 120
    if tool in ("classify_faces", "section_profile", "compare_shapes", "align_shapes"):
        # 면 표본 추출·3D fuse·퍼지 불리언 (M7)
        return 120
    if tool == "build_features":
        # 피처마다 recompute — 피처 수에 비례
        return 300
    if tool in ("import_mesh", "analyze_mesh", "open_document", "save_document", "suggest_sketch_fixes", "apply_sketch_fixes"):
        # 큰 메시 읽기·단면 여러 장, 큰 문서 열기·저장 (M9)
        return 180
    if tool in ("check_printability", "suggest_orientation", "apply_print_fixes"):
        # 메시화 + 광선 표본 수천 개, 방향 6개 (M12)
        return 180
    if tool in ("setup_analysis", "run_analysis"):
        # Gmsh 메시 + CalculiX 실행 — 절점 수만 개면 수 분 (M13)
        return 900
    if tool in ("inspect_results", "suggest_reinforcement", "trace_links"):
        return 180
    if tool == "make_drawing":
        # 뷰 투영(Link 27개 어셈블리 5면 ≈ 20초) + PDF 내보내기 (M8)
        return 300
    return _DEFAULT_TIMEOUT


def _dump(obj, capped=True):
    text = json.dumps(obj, ensure_ascii=False, default=str)
    if capped and len(text.encode("utf-8")) > util.HARD_CAP_BYTES:
        return json.dumps(
            {
                "ok": False,
                "error": f"응답이 하드캡({util.HARD_CAP_BYTES // 1024} KB)을 넘었습니다. "
                         "max_* 파라미터를 줄여서 다시 호출하세요.",
                "size_bytes": len(text.encode("utf-8")),
            },
            ensure_ascii=False,
        )
    return text


def _run(fn, params):
    """메인 스레드에서 핸들러를 부른다. doc을 안 줬는데 문서가 여럿 열려 있으면 어느 문서에 적용했는지 경고로 남긴다.

    26.3은 문서마다 편집 상태가 따로라 여러 문서를 동시에 열어 두고 일한다 — 활성 문서가 사용자가 생각한 것과
    다를 수 있다. 대상은 호출 시작 시점의 활성 문서로 고정된다(util.get_doc)."""
    names = list(FreeCAD.listDocuments().keys())
    active = FreeCAD.ActiveDocument.Name if FreeCAD.ActiveDocument else None
    result = fn(**params)
    try:
        takes_doc = "doc" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        takes_doc = False
    # 실제로 쓴 문서가 활성 문서가 아니면(import_step은 doc 없이 부르면 새 문서를 만든다) 말하지 않는다
    data = result.get("data") if isinstance(result, dict) else None
    used = data.get("document") if isinstance(data, dict) else None
    if isinstance(used, dict):
        used = used.get("name")
    if takes_doc and not params.get("doc") and active and len(names) > 1 and isinstance(result, dict) and result.get("ok") and used in (None, active):
        result.setdefault("warnings", []).append(
            f"doc을 지정하지 않아 활성 문서 '{active}'에 적용했습니다(열린 문서 {len(names)}개). 다른 문서면 doc으로 지정하세요.")
    return result


def call(tool_name, params_json="{}"):
    """브릿지가 부르는 유일한 RPC 메서드. 항상 JSON 문자열을 돌려준다."""
    try:
        params = json.loads(params_json) if params_json else {}
        if not isinstance(params, dict):
            return _dump(util.error("params_json은 JSON 객체여야 합니다."))
    except Exception as e:
        return _dump(util.error(f"params_json 파싱 실패: {e}"))

    fn = REGISTRY.get(tool_name)
    if fn is None:
        return _dump(
            util.error(f"알 수 없는 툴 '{tool_name}'. 사용 가능: {', '.join(sorted(REGISTRY))}")
        )

    # 인자 검증을 먼저 한다 — 메인 스레드에 넘기기 전에 친절한 메시지를 주기 위함.
    try:
        inspect.signature(fn).bind(**params)
    except TypeError as e:
        return _dump(util.error(f"'{tool_name}' 인자 오류: {e}"))

    # params를 클로저로 넘긴다. submit의 `timeout` 인자와 툴 인자 이름이
    # 겹치는 경우(execute_code의 timeout)를 피하기 위함이다.
    try:
        result = main_thread.submit(
            lambda: _run(fn, params), timeout=_timeout_for(tool_name, params)
        )
    except TypeError as e:
        return _dump(util.error(f"'{tool_name}' 인자 오류: {e}"))
    except Exception as e:
        return _dump(util.error(f"'{tool_name}' 실행 실패: {e}", exc=e))

    if not isinstance(result, dict):
        result = util.envelope(result)
    note = _bridge_note(tool_name)
    if note and result.get("ok"):
        result.setdefault("warnings", []).append(note)
    # get_screenshot처럼 base64를 담는 툴은 하드캡에서 제외한다(핸들러가 선언).
    return _dump(result, capped=not getattr(fn, "no_size_cap", False))


def list_tools():
    return json.dumps(sorted(REGISTRY.keys()))


def is_running():
    return _server is not None


def address():
    return _bound


def start(host=DEFAULT_HOST, port=DEFAULT_PORT):
    global _server, _thread, _bound
    if _server is not None:
        FreeCAD.Console.PrintMessage(
            f"[CAD X-ray] 이미 실행 중입니다 ({_bound[0]}:{_bound[1]})\n"
        )
        return True

    try:
        _server = SimpleXMLRPCServer(
            (host, port), requestHandler=_Handler, allow_none=True, logRequests=False
        )
    except OSError as e:
        _server = None
        FreeCAD.Console.PrintError(
            f"[CAD X-ray] 포트 {port}을 열 수 없습니다: {e}\n"
            "  다른 프로그램이 쓰고 있거나 서버가 이미 떠 있습니다.\n"
        )
        return False

    _server.register_function(call, "call")
    _server.register_function(list_tools, "list_tools")
    _server.register_introspection_functions()

    main_thread.start()
    _thread = threading.Thread(target=_server.serve_forever, name="CadXrayRPC", daemon=True)
    _thread.start()
    _bound = (host, port)
    FreeCAD.Console.PrintMessage(
        f"[CAD X-ray] 서버 시작 http://{host}:{port}  (툴 {len(REGISTRY)}개)\n"
    )
    return True


def stop():
    global _server, _thread, _bound
    if _server is None:
        FreeCAD.Console.PrintMessage("[CAD X-ray] 서버가 실행 중이 아닙니다\n")
        return False
    try:
        _server.shutdown()
        _server.server_close()
    except Exception:
        FreeCAD.Console.PrintError(f"[CAD X-ray] 종료 중 오류\n{traceback.format_exc()}")
    _server = None
    _thread = None
    _bound = (None, None)
    main_thread.stop()
    FreeCAD.Console.PrintMessage("[CAD X-ray] 서버 중지\n")
    return True
