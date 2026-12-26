# -*- coding: utf-8 -*-
"""把当前宠物的 manifest 应用到 spine38 运行时（模型基名 / 状态映射）。

必须**原地**修改 MODEL_FILES 与 STATE_MAP：
pet_window.py 在导入时 `from spine38.pet_engine import SpinePet, STATE_MAP, CHAR_SCALE`
是**按值**引用了 STATE_MAP，如果在这里重新绑定一个新字典，
pet_window 看到的仍是旧字典 —— 症状就是"改了 manifest 却没反应"。
"""


def apply_pet_models(manifest):
    """manifest 的 models / state_map 覆盖到 pet_engine。"""
    if not manifest:
        return False
    try:
        import spine38.pet_engine as PE
    except Exception:
        return False

    models = manifest.get("models")
    if models:
        PE.MODEL_FILES.clear()
        PE.MODEL_FILES.update(models)

    state_map = manifest.get("state_map")
    if state_map:
        PE.STATE_MAP.clear()
        PE.STATE_MAP.update({k: tuple(v) for k, v in state_map.items()})
    return True
