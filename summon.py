# -*- coding: utf-8 -*-
r"""阿咬（召唤物）：把 enemy_1123_spsbr / _2 做成可以召唤的小怪。

为什么单独一套：
  现有 SpinePet 用全局 MODEL_FILES，强制加载 build/back/front 三个模型目录；
  这两个敌人模型是**单文件**（xxx.atlas/.png/.skel 平铺），结构不兼容。
  所以这里自己加载一层，只取 Idle/Move/Die 三个动画。

素材：pets\<宠物>\summons\{spsbr,spsbr_2}\enemy_1123_spsbr{,_2}.{atlas,png,skel}
行为：出现(淡入) → 待机/偶尔走两步 → 淡出；点它一下播 Die 再消失。
稀有度：红色那只是「认真阿咬」，权重更低（见 VARIANTS.weight）。
"""
import math
import os
import random

import numpy as np
from PIL import Image
from PySide6.QtCore import Qt, QTimer, QRectF, Signal
from PySide6.QtGui import QImage, QPainter, QCursor, QColor, QPen
from PySide6.QtWidgets import QWidget

from spine38.loader import SkeletonBinary
from spine38.atlas import TextureAtlas, AtlasAttachmentLoaderImpl
from spine38.skeleton import Skeleton
from spine38.animation import apply_animation
from spine38.rasterize_fast import render_skeleton_fast

# dir = summons 下的子目录；weight = 召唤权重；label 用于日志
VARIANTS = {
    "spsbr": {"dir": "spsbr", "base": "enemy_1123_spsbr",
              "weight": 80, "label": "阿咬"},
    "spsbr_2": {"dir": "spsbr_2", "base": "enemy_1123_spsbr_2",
                "weight": 20, "label": "认真的阿咬"},
}

_SPRITE_CACHE = {}


def _unpremultiply(tex):
    """wiki 导出的 PNG 是预乘 alpha，反预乘成直通 alpha（同 pet_engine）。"""
    a = tex[:, :, 3].astype(np.float32)
    rgb = tex[:, :, :3].astype(np.float32)
    mask = a > 0
    rgb[mask] = rgb[mask] * (255.0 / a[mask, None])
    tex[:, :, :3] = np.clip(rgb, 0, 255).astype(np.uint8)
    return tex


class SummonSprite:
    """单个敌人模型的加载 + 按任意时长渲染。"""

    def __init__(self, folder, base):
        with open(os.path.join(folder, base + ".atlas"), encoding="utf-8") as f:
            atlas_text = f.read()
        tex = np.asarray(Image.open(os.path.join(folder, base + ".png"))
                         .convert("RGBA")).copy()
        _unpremultiply(tex)
        self.atlas = TextureAtlas(atlas_text, lambda path: tex)
        with open(os.path.join(folder, base + ".skel"), "rb") as f:
            data = f.read()
        self.sd = SkeletonBinary(AtlasAttachmentLoaderImpl(self.atlas)).read_skeleton_data(data)
        self.skel = Skeleton(self.sd)
        self.anims = {a.name: a for a in self.sd.animations}
        self.bounds = self._union_bounds()

    def anim(self, name):
        return self.anims.get(name) or next(iter(self.anims.values()))

    def duration(self, name):
        a = self.anim(name)
        return a.duration if a else 0.0

    def _union_bounds(self):
        xs, ys = [], []
        n = 8
        for a in self.anims.values():
            for i in range(n):
                self.skel.set_to_setup_pose()
                apply_animation(a, self.skel, a.duration * i / n, True, 1.0)
                self.skel.update_world_transform()
                ox, oy, w, h = self.skel.get_bounds()
                xs += [ox, ox + w]
                ys += [oy, oy + h]
        if not xs:
            return (0.0, 0.0, 1.0, 1.0)
        return (min(xs), min(ys), max(xs), max(ys))

    def render(self, name, t, height_px, mirror=False):
        """渲染成 RGBA 数组；height_px 是目标显示高度（物理像素）。"""
        x0, y0, x1, y1 = self.bounds
        bw, bh = max(1e-3, x1 - x0), max(1e-3, y1 - y0)
        s = float(height_px) / bh
        w = max(1, int(math.ceil(bw * s)) + 2)
        h = max(1, int(math.ceil(bh * s)) + 2)
        out = np.zeros((h, w, 4), dtype=np.uint8)
        self.skel.set_to_setup_pose()
        apply_animation(self.anim(name), self.skel, t, True, 1.0)
        self.skel.update_world_transform()
        render_skeleton_fast(self.skel, self.atlas, out,
                             (s, -x0 * s + 1, -y0 * s + 1))
        if mirror:
            out[:, :, :] = out[:, ::-1, :]
        return out


def load_sprite(folder, base):
    """按 (目录, 文件基名) 加载单模型，带缓存。"""
    cache_key = (os.path.abspath(folder), base)
    if cache_key not in _SPRITE_CACHE:
        _SPRITE_CACHE[cache_key] = SummonSprite(folder, base)
    return _SPRITE_CACHE[cache_key]


def get_sprite(summons_dir, key):
    v = VARIANTS[key]
    return load_sprite(os.path.join(summons_dir, v["dir"]), v["base"])


class SummonWindow(QWidget):
    """一只阿咬：独立置顶小窗，自己管出现/游走/淡出/被点死。"""

    gone = Signal(object)     # 淡出结束、即将关闭时发出（自动补充靠它）

    HEIGHT_PX = 80.0          # 显示高度（逻辑像素）——比夕小一圈

    DRIFT_SPEED = (62.0, 92.0)    # 漫游款：每秒飞行像素
    DRIFT_LIFE = (55.0, 70.0)     # 漫游款寿命（约 1 分钟）

    def __init__(self, pet, summons_dir, key, float_mode=False, style=None):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.pet = pet
        self.key = key
        # style: "ground" 地面 / "spin" 悬空自转 / "drift" 悬空漫游撞边反弹
        self.style = style or ("spin" if float_mode else "ground")
        self.float_mode = self.style in ("spin", "drift")   # 是否悬空
        self.sprite = get_sprite(summons_dir, key)
        self.dpr = max(1.0, self.devicePixelRatioF())
        self.anim_name = "Idle"
        self.t = 0.0
        self.phase = "in"
        self.phase_t = 0.0
        if self.style == "drift":
            self.life = random.uniform(*self.DRIFT_LIFE)
        elif self.style == "spin":
            self.life = random.uniform(8.0, 16.0)
        else:
            self.life = random.uniform(14.0, 26.0)
        self.age = 0.0
        self.facing_right = random.random() < 0.5
        self.walk_dir = 0
        self.walk_left = 0.0
        self.next_move_at = random.uniform(1.5, 4.0)
        # 悬空（自转 / 漫游）用的状态
        self.angle = random.uniform(0.0, 360.0)
        self.hover_cx = 0.0
        self.hover_cy = 0.0
        self.drift_dir = random.choice((-1, 1))       # 自转款的横向漂移方向
        self.vx = 0.0                                 # 漫游款的速度矢量
        self.vy = 0.0
        self.fall_v = 0.0
        self.ground_y = 0
        self._img_cache = None
        # 画布尺寸（逻辑），由渲染结果决定一次就固定
        w, h = self._measure()
        self.resize(w, h)
        self._timer = QTimer(self)
        self._timer.setInterval(50)             # 20fps 足够，小怪不用 120
        self._timer.timeout.connect(self._tick)

    # ── 尺寸 / 摆放 ──────────────────────────────────────
    def _measure(self):
        arr = self.sprite.render("Idle", 0.0, self.HEIGHT_PX * self.dpr)
        w = max(1, int(round(arr.shape[1] / self.dpr)))
        h = max(1, int(round(arr.shape[0] / self.dpr)))
        if self.style == "spin":
            # 自转会把画布四角转出窗口，所以窗口用「对角方形」，转多大都不裁
            d = int(math.ceil(math.hypot(w, h))) + 2
            return d, d
        return w, h

    def start(self):
        pet = self.pet
        vg = pet.current_screen_rect()
        half = self.width() / 2.0
        halfh = self.height() / 2.0
        pcx = pet.frameGeometry().center().x()
        side = random.choice((-1, 1))
        cx = pcx + side * random.randint(110, 240)
        cx = max(vg.left() + half + 4, min(cx, vg.right() - half - 4))
        self.ground_y = vg.bottom() - 2
        if self.style == "spin":
            # 飘在半空：中心点离地 120~230px，上下浮 + 自转
            self.hover_cx = cx
            self.hover_cy = self.ground_y - random.randint(120, 230)
            self.move(int(round(cx - half)),
                      int(round(self.hover_cy - halfh)))
        elif self.style == "drift":
            # 漫游：出现在屏幕上半部任意位置，朝随机方向匀速飞
            self.hover_cx = random.uniform(vg.left() + half + 4,
                                           vg.right() - half - 4)
            self.hover_cy = random.uniform(vg.top() + halfh + 4,
                                           self.ground_y - halfh - 120)
            sp = random.uniform(*self.DRIFT_SPEED)
            ang = random.uniform(0.0, 2.0 * math.pi)
            self.vx, self.vy = math.cos(ang) * sp, math.sin(ang) * sp
            self.move(int(round(self.hover_cx - half)),
                      int(round(self.hover_cy - halfh)))
        else:
            self.move(int(round(cx - half)), int(round(self.ground_y - self.height())))
        self.setWindowOpacity(0.0)
        self.show()
        self._timer.start()

    # ── 每帧 ────────────────────────────────────────────
    def _tick_float(self, dt):
        """悬空自转 + 缓慢横漂 + 上下浮"""
        self.angle = (self.angle + 150.0 * dt) % 360.0
        self.t += dt
        half = self.width() / 2.0
        vg = self.pet.current_screen_rect()
        self.hover_cx += self.drift_dir * 26.0 * dt
        if self.hover_cx < vg.left() + half + 2 or self.hover_cx > vg.right() - half - 2:
            self.drift_dir = -self.drift_dir
            self.hover_cx = max(vg.left() + half + 2,
                                min(self.hover_cx, vg.right() - half - 2))
        bob = math.sin(self.age * 1.8) * 9.0
        self.move(int(round(self.hover_cx - half)),
                  int(round(self.hover_cy + bob - self.height() / 2.0)))

    def _tick_float_die(self, dt):
        """被点死：停止自转，往地面掉"""
        self.fall_v += 1400.0 * dt
        self.hover_cy += self.fall_v * dt
        half = self.width() / 2.0
        if self.hover_cy + self.height() / 2.0 >= self.ground_y:
            self.hover_cy = self.ground_y - self.height() / 2.0
            self.fall_v = 0.0
        self.move(int(round(self.hover_cx - half)),
                  int(round(self.hover_cy - self.height() / 2.0)))

    def _tick_drift(self, dt):
        """悬空漫游：匀速直线飞，撞到屏幕四边就反弹；反弹时角度随机偏 ±18°，
        免得在两堵墙之间弹成一条死线的乒乓。"""
        self.t += dt
        half = self.width() / 2.0
        halfh = self.height() / 2.0
        vg = self.pet.current_screen_rect()
        self.hover_cx += self.vx * dt
        self.hover_cy += self.vy * dt
        bounced = False
        if self.hover_cx < vg.left() + half + 2:
            self.hover_cx = vg.left() + half + 2
            self.vx = abs(self.vx)
            bounced = True
        elif self.hover_cx > vg.right() - half - 2:
            self.hover_cx = vg.right() - half - 2
            self.vx = -abs(self.vx)
            bounced = True
        if self.hover_cy < vg.top() + halfh + 2:
            self.hover_cy = vg.top() + halfh + 2
            self.vy = abs(self.vy)
            bounced = True
        elif self.hover_cy > self.ground_y - halfh - 2:
            self.hover_cy = self.ground_y - halfh - 2
            self.vy = -abs(self.vy)
            bounced = True
        if bounced:
            ang = math.atan2(self.vy, self.vx) + random.uniform(-0.31, 0.31)
            sp = max(1.0, math.hypot(self.vx, self.vy))
            self.vx, self.vy = math.cos(ang) * sp, math.sin(ang) * sp
        self.move(int(round(self.hover_cx - half)),
                  int(round(self.hover_cy - halfh)))

    def _tick(self):
        dt = 0.05
        self.phase_t += dt
        if self.phase == "in":
            op = min(1.0, self.phase_t / 0.25)
            self.setWindowOpacity(op)
            if op >= 1.0:
                self.phase = "alive"
                self.phase_t = 0.0
        elif self.phase == "alive":
            self.age += dt
            if self.style == "spin":
                self._tick_float(dt)
                if self.age >= self.life:
                    self._begin_fade()
            elif self.style == "drift":
                self._tick_drift(dt)
                if self.age >= self.life:
                    self._begin_fade()
            elif self.walk_left > 0:                      # 正在走
                step = 90.0 * dt
                dx = self.walk_dir * step
                vg = self.pet.current_screen_rect()
                nx = self.x() + self.width() / 2.0 + dx
                half = self.width() / 2.0
                if nx < vg.left() + half + 2 or nx > vg.right() - half - 2:
                    self.walk_left = 0.0
                    self.walk_dir = -self.walk_dir
                else:
                    self.move(int(self.x() + dx), self.y())
                    self.walk_left -= step
                    self.facing_right = self.walk_dir > 0
                if self.walk_left <= 0:
                    self.anim_name = "Idle"
                    self.next_move_at = self.age + random.uniform(1.5, 4.5)
            else:
                if self.age >= self.next_move_at:
                    self.anim_name = "Move"
                    self.walk_dir = random.choice((-1, 1))
                    self.walk_left = random.uniform(40, 130)
                elif self.age >= self.life:
                    self._begin_fade()
        elif self.phase == "die":
            if self.float_mode:
                self._tick_float_die(dt)
            if self.phase_t >= max(0.6, self.sprite.duration("Die")):
                self._begin_fade()
        elif self.phase == "out":
            op = max(0.0, 1.0 - self.phase_t / 0.45)
            self.setWindowOpacity(op)
            if op <= 0.0:
                self._timer.stop()
                try:
                    self.gone.emit(self)      # 通知管理器：我没了（自动补充用）
                except Exception:
                    pass
                self.close()
                self.deleteLater()
                return
        self.update()

    def _begin_fade(self):
        self.phase = "out"
        self.phase_t = 0.0

    def dismiss(self):
        """外部驱散：直接淡出"""
        if self.phase not in ("out", "die"):
            self._begin_fade()

    def mousePressEvent(self, event):
        # 点它一下：播死亡动画再消失
        if self.phase == "alive":
            self.phase = "die"
            self.phase_t = 0.0
            self.anim_name = "Die"
            self.t = 0.0
            self.walk_left = 0.0
        event.accept()

    def paintEvent(self, event):
        arr = self.sprite.render(self.anim_name, self.t,
                                 self.HEIGHT_PX * self.dpr,
                                 # 这套敌人模型默认朝右（C_Head 在 +159，前腿在 +84~164，
                                 # 后腿在 -247~-157），所以"朝右"时不镜像。
                                 # 和 pet_window 里夕的 `mirror=not facing_right` 同一套约定。
                                 mirror=not self.facing_right)
        h, w = arr.shape[:2]
        img = QImage(arr.data, w, h, w * 4, QImage.Format_RGBA8888).copy()
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            painter.setRenderHint(QPainter.Antialiasing, True)
            iw, ih = w / self.dpr, h / self.dpr
            if self.style == "spin":
                # 悬空那只绕窗口中心自转（窗口是对角方形，所以转多少都不裁角）
                painter.translate(self.width() / 2.0, self.height() / 2.0)
                painter.rotate(self.angle)
                painter.drawImage(QRectF(-iw / 2.0, -ih / 2.0, iw, ih), img)
            else:
                painter.drawImage(QRectF((self.width() - iw) / 2,
                                         self.height() - ih, iw, ih), img)
        finally:
            painter.end()


class SummonManager:
    """挂在 PetWindow 上：负责召唤、限量、清理。"""

    MAX_ALIVE = 7
    FLOAT_CHANCE = 0.05        # 彩蛋 A：悬空自转
    DRIFT_CHANCE = 0.02        # 彩蛋 B：悬空漫游（比自转更稀有）
    XI_CHANCE = 0.01           # 彩蛋 D：大自在（比漫游还稀有）

    def __init__(self, pet, summons_dir):
        self.pet = pet
        self.dir = summons_dir
        self.items = []
        self.auto = False       # 设置里的「自动补充阿咬」
        self.paused = False     # 「驱散」后暂停自动补充，直到下次手动召唤
        self._xi = None         # 彩蛋「大自在」只允许一个

    def available(self):
        return os.path.isdir(self.dir) and bool(VARIANTS)

    def pick_variant(self):
        keys = list(VARIANTS)
        weights = [VARIANTS[k]["weight"] for k in keys]
        return random.choices(keys, weights=weights, k=1)[0]

    def pick_style(self):
        """ground 最常见；spin 5%；drift 2%；xi（大自在）1%"""
        r = random.random()
        if r < self.XI_CHANCE:
            return "xi"
        if r < self.XI_CHANCE + self.DRIFT_CHANCE:
            return "drift"
        if r < self.XI_CHANCE + self.DRIFT_CHANCE + self.FLOAT_CHANCE:
            return "spin"
        return "ground"

    def spawn(self, key=None, float_mode=None, style=None):
        if not self.available():
            return None
        key = key or self.pick_variant()
        if style is None and float_mode:
            style = "spin"
        if style is None:
            style = self.pick_style()
        if style == "xi":                 # 大自在不走阿咬的窗口/计数，单独一个
            self.spawn_xi()
            return "xi"
        win = SummonWindow(self.pet, self.dir, key, style=style)
        try:
            win.gone.connect(self._on_gone)
        except Exception:
            pass
        win.start()
        self._avoid_overlap(win)
        self.items.append(win)
        self.paused = False          # 手动召唤 -> 解除「驱散」造成的暂停
        while len(self.items) > self.MAX_ALIVE:
            old = self.items.pop(0)
            try:
                old._timer.stop()
                old.close()
                old.deleteLater()
            except Exception:
                pass
        if self.auto:
            QTimer.singleShot(0, self._refill)
        return key

    def _avoid_overlap(self, win):
        """新召唤物和已存在的挤在一起时，左右让开，避免叠成一只。

        反复推几轮：把一只推开后可能又压到另一只，单轮处理会留下 80px 这种
        刚好重叠一点点的间距。
        """
        if not self.items:
            return
        MIN_GAP = 96.0
        try:
            half = win.width() / 2.0
            vg = self.pet.current_screen_rect()
            for _ in range(6):
                cx = win.x() + win.width() / 2.0
                clash = None
                for other in self.items:
                    ox = other.x() + other.width() / 2.0
                    if abs(cx - ox) < MIN_GAP:
                        clash = ox
                        break
                if clash is None:
                    break
                cx = clash + (MIN_GAP + 12) * (1 if cx >= clash else -1)
                cx = max(vg.left() + half + 4, min(cx, vg.right() - half - 4))
                win.move(int(round(cx - half)), win.y())
        except Exception:
            pass

    def dismiss_all(self):
        """清场，并暂停自动补充（否则刚驱散就又被补满，等于点了没用）。
        手动再召唤一次就会恢复。"""
        self.paused = True
        for w in self.items:
            try:
                w.dismiss()
            except Exception:
                pass
        self.items = [w for w in self.items if is_visible(w)]

    # ── 自动补充 ─────────────────────────────────────────
    def set_auto(self, on):
        """设置里的开关：打开就先把数量补到 MAX_ALIVE"""
        self.auto = bool(on)
        self.paused = False
        if self.auto:
            self.ensure_count()

    def ensure_count(self, n=None):
        """补到 n 只（默认 MAX_ALIVE）"""
        n = self.MAX_ALIVE if n is None else int(n)
        guard = 0
        while len(self.items) < n and guard < n + 3:
            guard += 1
            if not self.available():
                return
            if self.spawn() is None:
                return

    def _on_gone(self, win):
        """某只淡出结束：从清单里去掉，需要的话补一只"""
        try:
            if win in self.items:
                self.items.remove(win)
        except Exception:
            pass
        if self.auto and not self.paused:
            QTimer.singleShot(350, self._refill)     # 稍等一下，别在信号里直接开窗

    def _refill(self):
        if not self.auto or self.paused or not self.available():
            return
        guard = 0
        while len(self.items) < self.MAX_ALIVE and guard < self.MAX_ALIVE + 3:
            guard += 1
            if self.spawn() is None:
                return

    # ── 彩蛋：另一个夕 ───────────────────────────────────
    # ── 彩蛋：大自在 ─────────────────────────────────────
    def spawn_xi(self):
        """同时只允许一个；已有一个时直接忽略"""
        if not self.available() or self._xi is not None:
            return None
        if not os.path.isdir(os.path.join(self.dir, XI["dir"])):
            return None
        try:
            win = XiWindow(self.pet, self.dir)
            win.gone.connect(self._on_xi_gone)
            win.start()
            self._xi = win
            return win
        except Exception:
            self._xi = None
            return None

    def _on_xi_gone(self, win):
        if win is self._xi:
            self._xi = None


def is_visible(w):
    try:
        return w.isVisible()
    except Exception:
        return False


# ── 彩蛋 D：大自在（1517_xi，盘绕的蓝龙）──────────────────────
XI = {
    "dir": "xi_boss",
    "base": "enemy_1517_xi",
    "height": 330.0,          # 逻辑像素，明显比夕大，站中间压场
    "chance": 0.01,           # 比漫游阿咬(2%)更低
    "phase1": 60.0,           # 前一分钟：一阶段（Idle）
    "phase2": 60.0,           # 后一分钟：二阶段（Skill_02_Begin -> Skill_02_Loop）
}

# 攻击行为开关（2026-10-23 关闭）
# 原因：1517_xi 里只有本体动画，没有攻击特效资源（54 槽位/156 骨骼/12 动画里
# 没有任何 fx/effect 槽位，也没有额外的特效贴图），光播 Attack_01 只有动作没有打击感。
# 代码保留完整（_start_action / _end_action / 朝鼠标前冲 / 护盾），
# 以后拿到特效素材，把这里改成 True 就能开。
XI_ATTACK_ENABLED = False


class XiWindow(QWidget):
    """大自在：屏幕中央站 2 分钟。

    模型只有 Idle / Skill_02_* / Revive_01 / Die 这些，没有形态切换的资源，
    所以"两阶段"用动画来区分：
      phase 1（0~60s）   Idle 循环
      phase 2（60~120s） 先播 Skill_02_Begin，再循环 Skill_02_Loop
      结束时            Die -> 淡出
    """

    gone = Signal(object)

    def __init__(self, pet, summons_dir):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.pet = pet
        self.dpr = max(1.0, self.devicePixelRatioF())
        self.sprite = load_sprite(os.path.join(summons_dir, XI["dir"]), XI["base"])
        arr = self.sprite.render("Idle", 0.0, XI["height"] * self.dpr)
        self.resize(max(1, int(round(arr.shape[1] / self.dpr))),
                    max(1, int(round(arr.shape[0] / self.dpr))))
        self.stage = "in"       # in -> alive -> die -> out
        self.phase = 1
        self.anim_name = "Idle"
        self.t = 0.0
        self.elapsed = 0.0
        self.phase_t = 0.0
        # 悬停/游动参数（会动，但很慢）
        self.cx = 0.0                 # 窗口中心 x（浮点，避免整数抖动）
        self.ground_y = 0             # 贴地线的 y
        self.bob_amp = 14.0           # 上下浮动幅度（只向上，0~14px）
        self.bob_w = 1.05             # 浮动的角速度（rad/s，约 6 秒一轮）
        self.drift_speed = 22.0       # 横向游动速度 px/s
        self.drift_dir = random.choice((-1, 1))
        # 打鼠标：偶尔朝鼠标放一次攻击，很少见地起一次护盾
        self.action = None            # None / attack1 / attack2 / skill / shield
        self.action_t = 0.0
        self.next_action_in = random.uniform(6.0, 13.0)
        self.aim_dir = 1              # 攻击朝向：1=右，-1=左
        self.shield_left = 0.0        # 护盾剩余秒数
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._tick)

    def start(self):
        vg = self.pet.current_screen_rect()
        half = self.width() / 2.0
        self.cx = (vg.left() + vg.right()) / 2.0     # 从屏幕正中出发
        self.ground_y = vg.bottom() - 2
        self.move(int(round(self.cx - half)),
                  int(round(self.ground_y - self.height())))
        self.setWindowOpacity(0.0)
        self.show()
        self._timer.start()

    def _dur(self, name):
        try:
            return max(0.1, self.sprite.duration(name))
        except Exception:
            return 1.0

    def _tick(self):
        dt = 0.05
        self.phase_t += dt
        if self.stage == "in":
            op = min(1.0, self.phase_t / 0.8)
            self.setWindowOpacity(op)
            if op >= 1.0:
                self.stage = "alive"
                self.phase_t = 0.0
                self.t = 0.0
        elif self.stage == "alive":
            self.elapsed += dt
            self.t += dt
            # 缓慢横移：撞到屏幕左右边就掉头（不会出屏）
            vg = self.pet.current_screen_rect()
            half = self.width() / 2.0
            self.cx += self.drift_dir * self.drift_speed * dt
            if self.cx < vg.left() + half + 2:
                self.cx = vg.left() + half + 2
                self.drift_dir = 1
            elif self.cx > vg.right() - half - 2:
                self.cx = vg.right() - half - 2
                self.drift_dir = -1
            # 缓慢上下浮（只往上，0~bob_amp，约 6 秒一轮）
            bob = self.bob_amp * (0.5 + 0.5 * math.sin(self.elapsed * self.bob_w))
            # 打鼠标：攻击时朝鼠标方向冲一下
            lunge = 0.0
            if self.action in ("attack1", "attack2", "skill"):
                pr = min(1.0, self.action_t / max(0.01, self._dur(self.anim_name)))
                lunge = math.sin(math.pi * pr) * 26.0 * self.aim_dir
            self.move(int(round(self.cx + lunge - half)),
                      int(round(self.ground_y - self.height() - bob)))
            # 动作调度（XI_ATTACK_ENABLED=False 时整段跳过，只保留下面的漂移/浮沉）
            self.shield_left = max(0.0, self.shield_left - dt)
            if XI_ATTACK_ENABLED:
                if self.action is None:
                    self.next_action_in -= dt
                    if self.next_action_in <= 0:
                        self._start_action()
                else:
                    self.action_t += dt
                    if self.action_t >= self._dur(self.anim_name):
                        self._end_action()
            if self.phase == 1:
                if self.action is None:
                    self.anim_name = "Idle"
                if self.elapsed >= XI["phase1"]:
                    self.phase = 2
                    if self.action is None:
                        self.anim_name = "Skill_02_Begin"
                    self.t = 0.0
            else:
                if (self.action is None and self.anim_name == "Skill_02_Begin"
                        and self.t >= self._dur("Skill_02_Begin")):
                    self.anim_name = "Skill_02_Loop"
                    self.t = 0.0
                if self.elapsed >= XI["phase1"] + XI["phase2"]:
                    self.stage = "die"
                    self.action = None
                    self.anim_name = "Die"
                    self.t = 0.0
                    self.phase_t = 0.0
        elif self.stage == "die":
            self.t += dt
            if self.t >= self._dur("Die"):
                self.stage = "out"
                self.phase_t = 0.0
        elif self.stage == "out":
            op = max(0.0, 1.0 - self.phase_t / 1.0)
            self.setWindowOpacity(op)
            if op <= 0.0:
                self._timer.stop()
                try:
                    self.gone.emit(self)
                except Exception:
                    pass
                self.close()
                self.deleteLater()
                return
        self.update()

    def _start_action(self):
        """挑一个动作：多数是普攻，其次是纬地经天，很少见地起护盾。

        模型没有攻击特效，XI_ATTACK_ENABLED=False 时这里不会被调用；
        代码保留，将来有特效素材改成 True 即可。
        """
        if not XI_ATTACK_ENABLED:
            return
        try:
            p = QCursor.pos()
            self.aim_dir = 1 if p.x() >= (self.x() + self.width() / 2.0) else -1
        except Exception:
            self.aim_dir = 1
        r = random.random()
        if r < 0.15:                       # 破桎而出：加护盾
            self.action = "shield"
            self.anim_name = "Revive_01"
        elif r < 0.40:                     # 纬地经天
            self.action = "skill"
            self.anim_name = "Skill_01_02"
        elif r < 0.70:                     # 普攻一
            self.action = "attack1"
            self.anim_name = "Attack_01"
        else:                              # 普攻二
            self.action = "attack2"
            self.anim_name = "Attack_02"
        self.action_t = 0.0
        self.t = 0.0

    def _end_action(self):
        name = self.action
        self.action = None
        self.anim_name = "Idle" if self.phase == 1 else "Skill_02_Loop"
        self.t = 0.0
        if name == "shield":
            self.shield_left = 8.0         # 护盾亮 8 秒
        self.next_action_in = random.uniform(6.0, 13.0)

    def dismiss(self):
        if self.stage == "alive":
            self.stage = "die"
            self.anim_name = "Die"
            self.t = 0.0
            self.phase_t = 0.0
        elif self.stage == "in":
            self.stage = "out"
            self.phase_t = 0.0

    def mousePressEvent(self, event):
        self.dismiss()
        event.accept()

    def paintEvent(self, event):
        # 这套敌人模型默认朝右（头在 +x），往左游/往左打时都要镜像，否则就是"倒着走"
        mirror = self.drift_dir < 0
        if self.action in ("attack1", "attack2", "skill"):
            mirror = self.aim_dir < 0
        arr = self.sprite.render(self.anim_name, self.t, XI["height"] * self.dpr,
                                 mirror=mirror)
        h, w = arr.shape[:2]
        img = QImage(arr.data, w, h, w * 4, QImage.Format_RGBA8888).copy()
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            iw, ih = w / self.dpr, h / self.dpr
            painter.drawImage(QRectF((self.width() - iw) / 2,
                                     self.height() - ih, iw, ih), img)
            # 护盾：一圈淡青色光环，越接近结束越暗
            if self.shield_left > 0:
                k = min(1.0, self.shield_left / 2.0)
                pen = QPen(QColor(120, 210, 255, int(60 + 120 * k)))
                pen.setWidth(3)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                painter.drawEllipse(QRectF(6, 18, self.width() - 12,
                                           self.height() - 24))
        finally:
            painter.end()