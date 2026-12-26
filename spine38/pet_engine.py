"""SpinePet — 骨架动画桌宠引擎：三模型加载、状态映射、实时渲染."""
import math
import os

import numpy as np
from PIL import Image

from .loader import SkeletonBinary
from .atlas import TextureAtlas, AtlasAttachmentLoaderImpl
from .skeleton import Skeleton, compute_attachment_vertices
from .animation import apply_animation
from .rasterize_fast import render_skeleton_fast

# 素材文件基名（spine 目录下 build/back/front 三个子目录）
MODEL_FILES = {
    "build": "build_char_1015_aglna2",
    "back": "char_1015_aglna2",
    "front": "char_1015_aglna2",
}

# 状态 → (模型, 动画名)
# build = 基建姿态（日常）；front = 战斗正面（桌宠陪伴场景，角色面对用户）
# back（战斗背面）模型保留加载但暂不映射——未来如需"背面视角"形态可切换
STATE_MAP = {
    "idle": ("build", "Relax"),
    "interact": ("build", "Interact"),
    "move": ("build", "Move"),
    "sit": ("build", "Sit"),
    "sleep": ("build", "Sleep"),
    "combat_idle": ("front", "Idle"),
    "combat_start": ("front", "Start"),
    "combat_start2": ("front", "Start_2"),
    "attack": ("front", "Attack"),
    "attack_down": ("front", "Attack_Down"),
    "skill1_idle": ("front", "Skill_1_Idle"),
    "skill1_loop": ("front", "Skill_1_Loop"),
    "skill1_end": ("front", "Skill_1_End"),
    "skill2_begin": ("front", "Skill_2_Begin"),
    "skill2_takeoff_begin": ("front", "Skill_2_Takeoff_Begin"),
    "skill2_takeoff_loop": ("front", "Skill_2_Takeoff_Loop"),
    "skill2_takeoff_end": ("front", "Skill_2_Takeoff_End"),
    "skill2_loop": ("front", "Skill_2_Loop"),
    "skill2_idle": ("front", "Skill_2_Idle"),
    "skill2_end": ("front", "Skill_2_End"),
    "skill_down_1": ("front", "Skill_Down_1_Loop"),
    "skill_down_2": ("front", "Skill_Down_2_Loop"),
    "fly_begin": ("front", "Skill_3_Begin"),
    "fly_loop": ("front", "Skill_3_Loop"),
    "fly_idle": ("front", "Skill_3_Idle"),
    "fly_combat": ("front", "Skill_3_Combat"),
    "fly_restart": ("front", "Skill_3_Restart_Begin"),
    "fly_end": ("front", "Skill_3_End"),
    "fly": ("front", "Skill_3_Move"),
}

TRANSFORM_SAMPLES = 24  # 每状态包围盒联合采样数（越多越不易漏极端姿态）
CHAR_SCALE = 0.5  # 角色显示尺寸 = FULL_SIZE × scale × RENDER_SCALE × CHAR_SCALE（对齐旧 WebP 版比例）

# 背面模型缺失的动画（切换背面视角时这些状态回退正面模型）
BACK_MISSING_ANIMS = {"attack_down", "skill_down_1", "skill_down_2"}


def _unpremultiply(tex):
    """wiki 导出的 PNG 是预乘 alpha：反预乘成直通 alpha，供直通合成管线使用。

    不做此步会二次变暗——半透明粉色腮红显示成灰色（黑眼圈错觉）。
    """
    a = tex[:, :, 3].astype(np.float32)
    rgb = tex[:, :, :3].astype(np.float32)
    mask = a > 0
    rgb[mask] = rgb[mask] * (255.0 / a[mask, None])
    tex[:, :, :3] = np.clip(rgb, 0, 255).astype(np.uint8)
    return tex


class SpinePet:
    @staticmethod
    def load_model(spine_dir, key, base):
        """加载并预处理单个模型，返回 (models 值, 基准边长, setup 包围盒)。

        结果可由调用方缓存/跨实例复用；Skeleton 是可变渲染状态，同一份同一时间只能
        给一个活动实例使用。不传 bundles 时构造器保持原来的独立加载行为。
        """
        root = os.path.join(spine_dir, key)
        with open(os.path.join(root, base + ".atlas"), encoding="utf-8") as f:
            atlas_text = f.read()
        tex_img = np.asarray(Image.open(os.path.join(root, base + ".png")).convert("RGBA")).copy()
        _unpremultiply(tex_img)
        atlas = TextureAtlas(atlas_text, lambda path: tex_img)
        with open(os.path.join(root, base + ".skel"), "rb") as f:
            data = f.read()
        sd = SkeletonBinary(AtlasAttachmentLoaderImpl(atlas)).read_skeleton_data(data)
        skeleton = Skeleton(sd)
        SpinePet._preconvert_attachments(sd)
        skeleton.set_to_setup_pose()
        skeleton.update_world_transform()
        ox, oy, w, h = skeleton.get_bounds()
        return (skeleton, sd, atlas), max(w, h), (ox, oy, ox + w, oy + h)

    def __init__(self, spine_dir, bundles=None, state_map=None):
        self.combat_view = "front"  # "front" | "back"（战斗视角，用户可切换）
        # 缓存实例传目标皮肤自己的状态映射快照，避免绑定界面线程会整体改动的全局 STATE_MAP。
        # 不传时沿用原来的全局映射，render() 等方法的既有语义不变。
        self._state_map = STATE_MAP if state_map is None else state_map
        # 传 bundles 时复用已加载的模型（换皮肤只重载 build，front/back 跨皮肤共享）；
        # 不传时保持原行为，按全局 MODEL_FILES 独立加载三套模型。
        if bundles is None:
            bundles = {key: self.load_model(spine_dir, key, base)
                       for key, base in MODEL_FILES.items()}
        else:
            bundles = dict(bundles)
        self.model_bundles = bundles
        self.models = {}
        self._model_extent = {}
        self._model_setup_bounds = {}
        for key, (model, extent, setup_bounds) in bundles.items():
            self.models[key] = model
            self._model_extent[key] = extent
            self._model_setup_bounds[key] = setup_bounds
        self.state_info = {}
        self._layout_cache = {}
        self._bounds_cache = {}

    @staticmethod
    def _preconvert_attachments(sd):
        """附件顶点/骨骼数组预转换为 numpy（渲染路径零转换开销）。"""
        for skin in sd.skins:
            for att in skin.attachments.values():
                if (hasattr(att, "vertices") and att.vertices is not None
                        and isinstance(att.vertices, list)):
                    att.vertices = np.asarray(att.vertices, dtype=np.float64)
                if (hasattr(att, "bones") and att.bones is not None
                        and isinstance(att.bones, list)):
                    att.bones = np.asarray(att.bones, dtype=np.int64)

    def _resolve_model(self, state):
        model_key, _ = self._state_map[state]
        # 战斗视角切换：正面/背面动画名一致；背面缺失的动画回退正面模型
        if (model_key == "front" and self.combat_view == "back"
                and state not in BACK_MISSING_ANIMS):
            return "back"
        return model_key

    def _get(self, state):
        model_key = self._resolve_model(state)
        anim_name = self._state_map[state][1]
        skeleton, sd, atlas = self.models[model_key]
        anim = sd.find_animation(anim_name)
        return skeleton, sd, atlas, anim

    def anim_duration(self, state):
        _, _, _, anim = self._get(state)
        return anim.duration if anim else 0.0

    def _state_bounds(self, state):
        """状态包围盒联合（缓存，用于布局与字幕头顶）。"""
        key = (state, self.combat_view)
        cached = self._bounds_cache.get(key)
        if cached is not None:
            return cached
        skeleton, _, _, anim = self._get(state)
        xs = []
        ys = []
        if anim is None or anim.duration <= 0:
            skeleton.set_to_setup_pose()
            skeleton.update_world_transform()
            ox, oy, w, h = skeleton.get_bounds()
            xs = [ox, ox + w]
            ys = [oy, oy + h]
        else:
            n = max(2, TRANSFORM_SAMPLES)
            for i in range(n):
                t = anim.duration * i / n
                skeleton.set_to_setup_pose()
                apply_animation(anim, skeleton, t, True, 1.0)
                skeleton.update_world_transform()
                ox, oy, w, h = skeleton.get_bounds()
                xs.append(ox)
                xs.append(ox + w)
                ys.append(oy)
                ys.append(oy + h)
        cached = (min(xs), min(ys), max(xs), max(ys))
        self._bounds_cache[key] = cached
        return cached

    def _anim_fit_extent(self):
        """animation 适配的缩放基准：非 special 的 build 状态包围盒并集的最大边长。"""
        cached = getattr(self, "_anim_fit_extent_cache", None)
        if cached is not None:
            return cached
        x0 = y0 = x1 = y1 = None
        for st in ("idle", "interact", "move", "sit", "sleep"):
            if self._state_map.get(st, (None, None))[0] != "build":
                continue
            try:
                b = self._state_bounds(st)
            except Exception:
                continue
            if x0 is None:
                x0, y0, x1, y1 = b
            else:
                x0 = min(x0, b[0]); y0 = min(y0, b[1])
                x1 = max(x1, b[2]); y1 = max(y1, b[3])
        extent = max(x1 - x0, y1 - y0) if x0 is not None else self._model_extent.get("build", 1.0)
        self._anim_fit_extent_cache = extent
        return extent

    def layout_for(self, state, char_px, margin=8):
        """状态布局：固定缩放 + 锚定状态包围盒底边，画布覆盖"动画联合 ∪ setup"。

        角色在所有动画下大小恒定；画布尺寸随动画包围盒变化。
        垂直锚定用状态包围盒底边（bottom）：站立时 bottom=setup 脚 → 脚贴底；
        坐下动画腿前伸下探（骨架 y≈-140），bottom 随之降低 → 腿完整显示且
        贴画布底（地面线恒定）。若锚定 setup 底边，坐下时腿会超出画布被裁。
        返回 {"scale", "tx", "ty", "w", "h"}，其中 w/h 为画布像素尺寸。"""
        key = (state, char_px, self.combat_view)
        cached = self._layout_cache.get(key)
        if cached is not None:
            return cached
        model_key = self._resolve_model(state)
        min_x, min_y, max_x, max_y = self._state_bounds(state)
        anchor = getattr(self, "layout_anchor", None)
        if model_key == "build" and anchor is not None:
            # 固定模型空间锚点（manifest skins[*].layout_anchor）：
            # anchor.x 对齐画布横向中心，anchor.y 对齐画布底部内边距。
            # 画布按当前状态的包围盒向四周扩展，锚点不随状态重新居中。
            if getattr(self, "fit_mode", "setup") == "animation":
                scale = char_px / max(self._anim_fit_extent(), 1.0)
            else:
                scale = char_px / max(self._model_extent.get("build", 1.0), 1.0)
            # 本体身高校准倍率（青玉砚独立放大；未配置的皮肤保持 1.0）。
            scale *= max(0.01, float(getattr(self, "fit_scale", 1.0)))
            ax, ay = float(anchor["x"]), float(anchor["y"])
            half_x = max(ax - min_x, max_x - ax)
            left, right = ax - half_x, ax + half_x
            extent_top = max(max_y, ay)
            # 某些姿态（如染尘烟 sit）会伸到固定锚点下方；放大后固定底距不够，
            # 按实际下探像素给画布加安全垫，避免贴底/裁切（不改变上面的锚点值）。
            below_px = max(0.0, (ay - min_y) * scale)
            bottom_pad = margin + below_px
            w = max(1, int(math.ceil((right - left) * scale)) + margin * 2)
            h = max(1, int(math.ceil(bottom_pad + (extent_top - ay) * scale + margin)))
            tx = w / 2 - ax * scale
            ty = bottom_pad - ay * scale
        elif getattr(self, "fit_mode", "setup") == "animation" and model_key == "build":
            # 动画适配（染尘烟 / 原皮）：setup 姿态包围盒异常大，改按「非 special 的 build 状态
            # 包围盒并集的最大边」定缩放，画布只用状态包围盒 → 视觉高度与青玉砚一致。
            scale = char_px / max(self._anim_fit_extent(), 1.0)
            left, right, bottom, top = min_x, max_x, min_y, max_y
            center_x = (left + right) / 2.0
            w = max(1, int(math.ceil((right - left) * scale)) + margin * 2)
            h = max(1, int(math.ceil((top - bottom) * scale)) + margin * 2)
            tx = w / 2 - center_x * scale
            ty = margin - bottom * scale
        else:
            scale = char_px / max(self._model_extent.get(model_key, 1.0), 1.0)
            sx0, sy0, sx1, sy1 = self._model_setup_bounds[model_key]
            left = min(min_x, sx0)
            right = max(max_x, sx1)
            bottom = min(min_y, sy0)
            top = max(max_y, sy1)
            center_x = (sx0 + sx1) / 2.0
            w = max(1, int(math.ceil((right - left) * scale)) + margin * 2)
            h = max(1, int(math.ceil((top - bottom) * scale)) + margin * 2)
            tx = w / 2 - center_x * scale
            ty = margin - bottom * scale
        cached = {"scale": scale, "tx": tx, "ty": ty, "w": w, "h": h}
        self._layout_cache[key] = cached
        return cached

    def char_top_in_canvas(self, state, char_px):
        """角色头顶在画布中的 y 像素（画布 y 向下）。"""
        layout = self.layout_for(state, char_px)
        min_x, min_y, max_x, max_y = self._state_bounds(state)
        return layout["h"] - (max_y * layout["scale"] + layout["ty"])

    def body_x_bounds_in_canvas(self, state, t, char_px, mirror=False):
        """当前帧去尾本体的水平可见包络（画布像素坐标）。

        不包含 Tail 槽、不包含桌宠透明窗口的留白；用于窗口上沿真实边沿碰撞。
        返回 (left, right)；无可用附件时返回 None。
        """
        skeleton, _, _, anim = self._get(state)
        skeleton.set_to_setup_pose()
        if anim is not None:
            apply_animation(anim, skeleton, t, True, 1.0)
        skeleton.update_world_transform()
        xs = []
        for slot in skeleton.draw_order:
            att = slot.attachment
            if att is None or "tail" in str(slot.data.name).lower():
                continue
            try:
                verts = compute_attachment_vertices(
                    slot, att, 0, att.world_vertices_length or 8)
                xs.extend(verts[0::2])
            except Exception:
                continue
        if not xs:
            return None
        layout = self.layout_for(state, char_px)
        x0 = layout["tx"] + min(xs) * layout["scale"]
        x1 = layout["tx"] + max(xs) * layout["scale"]
        if mirror:
            x0, x1 = layout["w"] - x1, layout["w"] - x0
        return float(x0), float(x1)

    def render(self, state, t, char_px, mirror=False, bilinear=False, loop=True, layout=None):
        """渲染状态在时刻 t 的画面，返回 RGBA uint8 数组（尺寸随状态布局变化）。

        char_px：角色目标显示像素（画布按此等比生成）；mirror 水平镜像。
        """
        skeleton, _, atlas, anim = self._get(state)
        if layout is None:
            layout = self.layout_for(state, char_px)
        out = np.zeros((layout["h"], layout["w"], 4), dtype=np.uint8)
        skeleton.set_to_setup_pose()
        apply_animation(anim, skeleton, t, loop, 1.0)
        skeleton.update_world_transform()
        render_skeleton_fast(skeleton, atlas, out,
                             (layout["scale"], layout["tx"], layout["ty"]),
                             bilinear=bilinear)
        if mirror:
            out[:, :, :] = out[:, ::-1, :]
        return out

    def layout_mix_for(self, from_state, to_state, char_px, margin=8):
        """过渡画布：from/to 两状态布局在模型空间上的并集（同一缩放、同一锚点）。

        比单纯取 max(w)、max(h) 更准：一侧可能往左探、另一侧往右探。
        """
        la = self.layout_for(to_state, char_px, margin)
        try:
            lb = self.layout_for(from_state, char_px, margin)
        except Exception:
            return la
        s = la["scale"]
        if abs(lb["scale"] - s) > 1e-12:
            return la
        left = min(-la["tx"] / s, -lb["tx"] / s)
        right = max((la["w"] - la["tx"]) / s, (lb["w"] - lb["tx"]) / s)
        bottom = min(-la["ty"] / s, -lb["ty"] / s)
        top = max((la["h"] - la["ty"]) / s, (lb["h"] - lb["ty"]) / s)
        w = int(math.ceil((right - left) * s)) + 2 * margin
        h = int(math.ceil((top - bottom) * s)) + 2 * margin
        center = (la["w"] / 2.0 - la["tx"]) / s
        tx = w / 2.0 - center * s
        ty = margin - bottom * s
        return {"scale": s, "tx": tx, "ty": ty, "w": w, "h": h}

    def render_mix(self, from_state, from_t, to_state, to_t, weight,
                   char_px, mirror=False, bilinear=False, loop=True):
        """骨骼级混合渲染：旧动画满权重 → 新动画按 weight 插值（复用 alpha 语义）。

        两状态必须落在同一个骨架（夕的 idle/interact/move/sit/special 都是 build）。
        不同模型时无法混合，直接按新状态渲染。
        """
        skeleton, _, atlas, anim_to = self._get(to_state)
        sk_from, _, _, anim_from = self._get(from_state)
        w = max(0.0, min(1.0, float(weight)))
        if sk_from is not skeleton or anim_from is None or anim_to is None:
            return self.render(to_state, to_t, char_px, mirror, bilinear, loop)
        layout = self.layout_mix_for(from_state, to_state, char_px)
        out = np.zeros((layout["h"], layout["w"], 4), dtype=np.uint8)
        skeleton.set_to_setup_pose()
        apply_animation(anim_from, skeleton, from_t, loop, 1.0)
        apply_animation(anim_to, skeleton, to_t, loop, w, reset=False)
        skeleton.update_world_transform()
        render_skeleton_fast(skeleton, atlas, out,
                             (layout["scale"], layout["tx"], layout["ty"]),
                             bilinear=bilinear)
        if mirror:
            out[:, :, :] = out[:, ::-1, :]
        return out
