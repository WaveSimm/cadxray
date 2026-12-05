"""플랜지형 베어링 하우징 — FreeCAD 26.3에서 생긴 기능을 build_features로 쓰는 예제. execute_code에서 exec.

1부 (처음부터 만들기, 문서 BearingHousing): 호출 한 번에 피처 12개
    - 플랜지 양쪽 평면 : pocket + operation: common (원판과 사각형의 겹친 부분만 남긴다)      [26.3]
    - 냉각 핀          : pad + start_offset(바닥 스케치로 z=14에서 시작) → pattern linear Z   [26.3]
    - 장착 구멍        : hole(Ø6.6 관통) → pattern polar
    - 커버 탭          : hole(thread M4 → 'M4x0.7', 깊이 8) → pattern polar
    - 보어·키홈·모따기 : pocket·chamfer, 지름은 Spreadsheet Params
  이어서 값 세 개만 바꿔 장착 구멍 6 → 8개, 핀 4 → 5장. 재질(Aluminum-Generic)을 지정하고 밀도 없이 질량을 잰다.

2부 (이력 없는 부품 고치기, 문서 BearingHousing_step): STEP으로 내보냈다가 다시 가져와 Body의 BaseFeature로 넣고
    defeature로 M4 탭 3개와 키홈을 지운다(면은 반지름·bbox 필터로 고른다).                     [26.3]

1.1에서는 26.3 전용 옵션이 "26.3 이상에서만" 오류로 끝난다 — 이 스크립트는 26.3에서만 돈다.
확인한 값(26.3.0): 1부 부피 91516.67 → 수정 뒤 92326.44 mm³, 질량 249.28 g. 2부 탭 제거 +213.75, 키홈 제거 +936.57 mm³.
"""
import math
import os
import tempfile

import FreeCAD
import Materials
from freecad.cadxray.handlers import rebuild, recompute, shape_features, step_import, util

if util.freecad_version() < (26, 3):
    raise RuntimeError(f"이 예제는 FreeCAD 26.3 이상에서 돕니다(지금은 {util.version_string()}).")

DOC, DOC2 = "BearingHousing", "BearingHousing_step"
for n in (DOC, DOC2):
    if n in FreeCAD.listDocuments():
        FreeCAD.closeDocument(n)


def _ok(r, what):
    if not r["ok"]:
        raise RuntimeError(f"{what}: {r.get('error')}")
    d = r["data"]
    if isinstance(d, dict) and d.get("stopped_at"):
        raise RuntimeError(f"{what}: '{d['stopped_at']}'에서 멈춤 — {d['created'][-1]['status']}")
    return d


# ---------------------------------------------------------------- 1부: 처음부터
FreeCAD.newDocument(DOC)
params = {"flange_d": 90, "flange_t": 8, "hub_d": 50, "hub_h": 30, "bore_d": 25, "fin_d": 58, "mount_d": 6.6}


def circle(d, name):
    return {"circles": [{"center": [0, 0], "diameter": d, "expr": f"Params.{name}", "name": name}]}


features = [
    {"op": "pad", "name": "Flange", "plane": "XY", "position": 0, "profile": circle(90, "flange_d"), "length": "Params.flange_t"},
    # 깎지 않고 겹친 부분만 남긴다 → 원판의 x = ±40 바깥이 잘려 평면이 된다
    {"op": "pocket", "name": "FlangeFlats", "plane": "XY", "position": 8, "profile": {"rect": {"center": [0, 0], "width": 80, "height": 100}},
     "through": True, "operation": "common"},
    {"op": "pad", "name": "Hub", "plane": "XY", "position": 0, "profile": circle(50, "hub_d"), "length": "Params.flange_t + Params.hub_h"},
    # 스케치는 바닥(z=0)에 두고 14 mm 위에서 시작한다
    {"op": "pad", "name": "Fin", "plane": "XY", "position": 0, "profile": circle(58, "fin_d"), "length": 2, "start_offset": 14},
    {"op": "pattern", "name": "Fins", "kind": "linear", "direction": "Z", "occurrences": 4, "spacing": 6},
    {"op": "pocket", "name": "Bore", "plane": "XY", "position": 38, "profile": circle(25, "bore_d"), "through": True},
    {"op": "pocket", "name": "Keyway", "plane": "XY", "position": 38, "profile": {"rect": {"center": [0, 13.5], "width": 6, "height": 6}}, "through": True},
    {"op": "hole", "name": "Mount", "plane": "XY", "position": 8, "profile": {"circles": [{"center": [35, 0]}]}, "diameter": "Params.mount_d", "through": True},
    {"op": "pattern", "name": "MountRing", "kind": "polar", "axis": "Z", "occurrences": 6},
    # 규격만 준다 — 드릴 지름(3.3)은 FreeCAD가 정하고 표시용 나사산이 켜진다
    {"op": "hole", "name": "CoverTap", "plane": "XY", "position": 38, "profile": {"circles": [{"center": [19, 0]}]}, "thread": {"size": "M4"}, "depth": 8},
    {"op": "pattern", "name": "CoverTaps", "kind": "polar", "axis": "Z", "occurrences": 3},
    {"op": "chamfer", "name": "BoreChamfer", "size": 1, "edges": {"curve": "Circle", "radius": 12.5, "center": [0, 0, 38]}},
]
d1 = _ok(rebuild.build_features(body="Housing", doc=DOC, params=params, features=features), "1부")
v_built = d1["volume"]
assert all(c["status"] == "Valid" for c in d1["created"]), d1["created"]

# 수정: 스케치는 그대로 두고 값만
doc = FreeCAD.getDocument(DOC)
doc.MountRing.Occurrences = 8
doc.Fins.Occurrences = 5
doc.Fins.Offset = 5
r = _ok(recompute.tracked_recompute(doc=DOC), "재계산")
assert not r["new_errors"], r["new_errors"]

# 재질을 지정하면 밀도를 안 줘도 질량이 나온다. 26.3에는 이름이 같은 카드가 둘이라 Density가 있는 것을 고른다
al = [m for m in Materials.MaterialManager().Materials.values()
      if m.Name == "Aluminum-Generic" and m.hasPhysicalProperty("Density") and m.getPhysicalValue("Density") is not None][0]
doc.Housing.ShapeMaterial = al
doc.recompute()
mass = _ok(shape_features.get_mass_properties(name="Housing", doc=DOC), "질량")
assert mass["density_source"] == "material:Aluminum-Generic", mass.get("density_source")

# ---------------------------------------------------------------- 2부: STEP으로 받은 부품에서 탭·키홈 지우기
step_path = os.path.join(tempfile.gettempdir(), "cadxray_bearing_housing.step")
doc.Housing.Shape.exportStep(step_path)
FreeCAD.newDocument(DOC2)
imp = _ok(step_import.import_step(path=step_path, doc=DOC2), "STEP 가져오기")
src_doc = FreeCAD.getDocument(DOC2)
src = src_doc.getObject(imp["top_level"][0])
body = src_doc.addObject("PartDesign::Body", "Vendor")
body.BaseFeature = src
src_doc.recompute()
src.Visibility = False
v_step = body.Shape.Volume

d2 = _ok(rebuild.build_features(body="Vendor", doc=src_doc.Name, features=[
    # M4 탭: 반지름 2 이하의 원통(벽)과 원뿔(드릴 끝) — 보어 모따기(원뿔, 반지름 12.5)는 반지름으로 걸러진다
    {"op": "defeature", "name": "RemoveTaps", "faces": {"surface": ["Cylinder", "Cone"], "radius_max": 2, "bbox": {"min": [-21, -19, 28], "max": [21, 19, 38]}}},
    # 키홈: 그 자리 안에 완전히 들어가는 평면 3개
    {"op": "defeature", "name": "RemoveKeyway", "faces": {"surface": "Plane", "bbox": {"min": [-3, 10, 0], "max": [3, 16.5, 38]}}},
]), "2부")
c2 = {c["name"]: c for c in d2["created"]}
tap_volume = math.pi * 1.65 ** 2 * 8          # 원통 부분만(드릴 끝 원뿔 제외)
assert len(c2["RemoveTaps"]["faces"]) == 6 and c2["RemoveTaps"]["volume_after"] - v_step > 3 * tap_volume * 0.99, c2["RemoveTaps"]
assert len(c2["RemoveKeyway"]["faces"]) == 3 and d2["volume"] > c2["RemoveTaps"]["volume_after"], c2["RemoveKeyway"]

_result = {
    "part1": {"document": DOC, "features": len(d1["created"]), "volume_built": v_built, "volume_after_edit": mass["volume_mm3"],
              "mass_g": mass["mass_g"], "density_source": mass["density_source"], "recomputed_on_edit": r["recomputed"]},
    "part2": {"document": src_doc.Name, "step": step_path, "volume_step": round(v_step, 4),
              "taps_filled": round(c2["RemoveTaps"]["volume_after"] - v_step, 4),
              "keyway_filled": round(d2["volume"] - c2["RemoveTaps"]["volume_after"], 4), "volume": d2["volume"]},
}
print(_result)
