"""Init canvas: копия выгруженного плана -> единый файл анализа.

CHEATSHEET:
  run_skill("init_canvas", params_json={"src": "workspace/plan_clear.dxf",
                                        "dst": "workspace/plan.dxf"})
    -> result.{path, entities, layers}

Все анализаторы конвейера читают и сохраняют ОДИН файл (dst).
Повторный запуск перезаписывает dst свежей копией src (старт с нуля).
"""

import os
import shutil

import ezdxf

SKILL = {
    "name": "init_canvas",
    "description": (
        "Копирует выгруженный из ZCAD план в единый файл холста, "
        "с которым работают все скиллы анализа (читают и сохраняют "
        "тот же файл)."
    ),
    "params": {"src": "workspace/plan_clear.dxf", "dst": "workspace/plan.dxf"},
}


def run(dxf_path: str, params: dict) -> dict:
    src = str(params.get("src") or SKILL["params"]["src"])
    dst = str(params.get("dst") or SKILL["params"]["dst"])
    if not os.path.exists(src):
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": [f"не найден src: {src}"]}
    shutil.copyfile(src, dst)
    doc = ezdxf.readfile(dst)
    msp = doc.modelspace()
    n = sum(1 for _ in msp)
    layers = sorted({e.dxf.layer for e in msp})
    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {"entities": n, "layers": len(layers)},
        "result": {"path": os.path.abspath(dst), "layers": layers},
        "warnings": [],
    }
