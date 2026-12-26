# PetWindow - main desktop pet window
import os, sys, json, random, datetime, time, math, ctypes, threading
from ctypes import wintypes
from PySide6.QtCore import Qt, QTimer, QPoint, QRect, QRectF, QUrl, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QFontMetrics, QGuiApplication, QIcon, QImage, QPainter
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSpinBox, QSystemTrayIcon, QVBoxLayout, QWidget
from PySide6.QtMultimedia import QSoundEffect
from core import *
from widgets import SubtitleWindow, ChatInputWindow, _frameless_title_bar
from chat import ChatWorker, ChatterWorker
from dialogs import HistoryWindow, SettingsDialog, ContextWindow, MemoryWindow, OperatorManager, OperatorWindow
import numpy as np
from PIL import Image as PILImage
from spine38.pet_engine import SpinePet, STATE_MAP, CHAR_SCALE
from summon import SummonManager
import window_support as _window_support
import updater as _updater
# 多宠物: 应用当前宠物的 manifest
import core as _core
from pet_meta import apply_pet_models as _apply_pet_models
_apply_pet_models(_core.PET_MANIFEST)

# Module-level asset loading
_initial_settings = load_settings()
ACTIVE_PET = resolve_active_pet(_initial_settings)
FRAMES_DIR = os.path.join(PETS_DIR, ACTIVE_PET, "frames")
MANIFEST_PATH = os.path.join(PETS_DIR, ACTIVE_PET, "manifest.json")
with open(MANIFEST_PATH, encoding="utf-8") as _f:
    MANIFEST = json.load(_f)
_ALL_STATES = json.loads(json.dumps(MANIFEST.get("states") or {}))
_ALL_STATE_MAP = json.loads(json.dumps(MANIFEST.get("state_map") or {}))
SKIN_DEFAULT = "qingyuyan"
FPS = int(MANIFEST["fps"])
FULL_SIZE = MANIFEST["size"]
RENDER_SCALE = 0.5
MIX_SECONDS = 0.30            # 动作切换的骨骼混合时长（秒）；sleep 不参与（保持硬切）
FADE_SECONDS = 0.30           # 进入 sleep 的图像交叉淡化时长（sleep 骨骼混合会塌缩，改用 dissolve）
WALK_BASE_CHAR_PX = 300.0     # manifest.skins[*].walk_base_px_s 的标定渲染尺寸（物理像素）
WALK_DEFAULT_BASE_PX_S = 53.4 # 未标定皮肤的回退基准（青玉砚步幅）


def _crossfade_rgba(a, b, k):
    """两张直通 RGBA 图按 k(0..1) 交叉淡化（预乘后线性混合，再还原直通 alpha）。"""
    af = a.astype(np.float32)
    bf = b.astype(np.float32)
    wa, wb = 1.0 - k, k
    aa = af[..., 3] / 255.0
    ab = bf[..., 3] / 255.0
    oa = aa * wa + ab * wb
    safe = np.where(oa > 1e-6, oa, 1.0)
    out = np.zeros_like(af)
    out[..., :3] = ((af[..., :3] * (aa * wa)[..., None]
                     + bf[..., :3] * (ab * wb)[..., None]) / safe[..., None])
    out[..., 3] = oa * 255.0
    return np.clip(out, 0, 255).astype(np.uint8)
SPINE_DIR = os.path.join(PETS_DIR, ACTIVE_PET, "spine")



def _skin_specs():
    return MANIFEST.get("skins") or {}


def _skin_valid(sid):
    skins = _skin_specs()
    if sid in skins:
        return sid
    if SKIN_DEFAULT in skins:
        return SKIN_DEFAULT
    return next(iter(skins), None)


def _apply_skin_to_engine(skin_id):
    """按皮肤设置 build 模型基名，并把 STATE_MAP / MANIFEST states 恢复为 manifest 全套。"""
    import spine38.pet_engine as _PE
    skins = _skin_specs()
    spec = skins.get(skin_id) or {}
    build = spec.get("build") or (MANIFEST.get("models") or {}).get("build")
    _PE.MODEL_FILES["build"] = build
    _PE.STATE_MAP.clear()
    _PE.STATE_MAP.update({k: tuple(v) for k, v in _ALL_STATE_MAP.items()})
    MANIFEST["states"] = {k: v for k, v in _ALL_STATES.items()}


def _apply_skin_states(spine, skin_id=None):
    """按当前 build 骨架的动画集合剔除不可用状态（原皮没有 Special）；并设 fit_mode。"""
    import spine38.pet_engine as _PE
    _spec = _skin_specs().get(skin_id or getattr(spine, '_skin_id', ''), {}) or {}
    spine.fit_mode = 'animation' if _spec.get('fit') == 'animation' else 'setup'
    spine.fit_scale = float(_spec.get('fit_scale', 1.0))
    spine.layout_anchor = _spec.get('layout_anchor')
    try:
        anim_names = {a.name for a in spine.models["build"][1].animations}
    except Exception:
        anim_names = set()
    unavailable = {st for st, (mk, an) in _ALL_STATE_MAP.items()
                   if mk == "build" and an not in anim_names}
    for st in unavailable:
        _PE.STATE_MAP.pop(st, None)
    MANIFEST["states"] = {k: v for k, v in _ALL_STATES.items() if k not in unavailable}
    return unavailable


class PetWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setMouseTracking(True)

        self.settings = load_settings()
        self.pet_name = ACTIVE_PET
        pet_states = self.settings.get("pet_states") or {}
        pet_state = pet_states.get(self.pet_name, {})
        self.pet_state = pet_state
        self._window_support = None
        self._support_bounds_cache = {}
        self._window_bounce_px = 0.0
        self.auto_update_check = bool(self.settings.get("auto_update_check", True))
        self._update_busy = False
        self._update_check_result = None
        self._update_check_manual = False
        self._update_download_result = None
        self._update_progress = None
        self._update_progress_dialog = None
        self._update_manifest = None
        self.speed = float(
            pet_state.get("speed", self.settings.get("speed", 1.0))
        )
        self.auto_hide_fullscreen = bool(
            self.settings.get("auto_hide_fullscreen", False)
        )
        self.locked = bool(self.settings.get("locked", True))
        self.mode = str(self.settings.get("mode", "free"))
        self.manual_hidden = False
        self.chat_enabled = bool(self.settings.get("chat_enabled", False))
        self.chat_base_url = str(self.settings.get("chat_base_url", "")).strip()
        self.chat_api_key = str(self.settings.get("chat_api_key", "")).strip()
        self.chat_model = str(self.settings.get("chat_model", "")).strip()
        self.subtitle_size = int(self.settings.get("subtitle_size", 14))
        self.max_fps = int(self.settings.get("max_fps", 0))
        self.context_window_size = int(self.settings.get("context_window_size", 20))
        self.idle_chatter_interval = str(
            self.settings.get("idle_chatter_interval", "中频")
        )

        self.state = "idle"
        self.frame_index = 0
        self._mix = None          # 动作切换骨骼混合：None 或 {from, from_t0, t0, dur}
        self._via = None          # 待执行的 via-idle 中转：None 或 {name, hold, fire_at}
        self._fade = None         # 进入 sleep 的交叉淡化：None 或 {from, from_t0, t0, dur}

        # ── 换设备自动适配 ──────────────────────────────────────
        # 存档里记着上次那台机器的「可用分辨率 @ DPI」。换了机器/分辨率/DPI 时，
        # 旧缩放就不合适了（1366x768 上她会有半屏高，4K 不缩放时又小得像蚂蚁），
        # 所以按当前屏幕高度重算；同一台机器上手调的缩放不会被动到。
        self.display_sig = self.display_signature()
        _saved_scale = float(pet_state.get("scale", self.settings.get("scale", 0.5)))
        _saved_sig = str(self.settings.get("display_sig", "") or "")
        _legacy_sig = self.legacy_display_signature()
        _saved_is_legacy_current = bool(_saved_sig) and _saved_sig == _legacy_sig
        _fit = None
        try:
            if (_saved_sig != self.display_sig and not _saved_is_legacy_current
                    and bool(self.settings.get("auto_scale", True))):
                _fit = self.fit_scale_to_screen()
                if _fit is not None:
                    self.settings["display_sig"] = self.display_sig
                    self.settings["scale"] = _fit
                    pet_state.pop("scale", None)
                    try:
                        save_settings(self.settings)
                    except Exception:
                        pass
            elif _saved_sig == _legacy_sig and _saved_sig != self.display_sig:
                # 旧版指纹只记录主屏“可用宽高@DPR”；同机首次升级只换成新格式，
                # 不改缩放、不丢用户位置。真正换设备仍由下方位置签名判定。
                self.settings["display_sig"] = self.display_sig
                try:
                    save_settings(self.settings)
                except Exception:
                    pass
        except Exception:
            _fit = None

        self.scale = max(
            MIN_SCALE,
            min(
                MAX_SCALE,
                float(_fit if _fit is not None else _saved_scale),
            ),
        )
        self.cache = {}
        # Spine 骨架引擎（v2：替换 WebP 逐帧）
        self.quality = str(self.settings.get("render_quality", "speed")) == "quality"
        self.combat_view = str(self.settings.get("combat_view", "front"))
        self.skin = _skin_valid(self.settings.get("skin", SKIN_DEFAULT)) or SKIN_DEFAULT
        _apply_skin_to_engine(self.skin)
        self.spine = SpinePet(SPINE_DIR)
        self.spine.combat_view = self.combat_view
        # 皮肤模型池：front/back 跨皮肤共享且只加载一次；每套皮肤缓存自己的 build
        # 及布局缓存。切换只是换活动引擎引用；失败则保留旧引擎。
        # 不做后台预热：实测会抢占 GIL 拖慢主线程绘制；首次缺缓存同步加载一次，之后命中缓存。
        self._skin_spine_cache = {self.skin: self.spine}
        self._skin_shared_models = {
            key: self.spine.model_bundles[key] for key in ("front", "back")
        }
        _apply_skin_states(self.spine, self.skin)
        self.spine.render("idle", 0.0, 96, bilinear=self.quality)
        self.drag = False
        self.pre_drag_state = "idle"
        self.pre_drag_hold = False
        self.hold_state = False
        self.press_global = None
        self.press_window = None
        self.press_time = 0
        self.tray = None
        self.tray_show_action = None
        self.flight_route = []
        self.flight_route_index = 0
        self.flight_phase = 0
        self.chat_history = []
        self.chat_data = load_chat_history()
        self.chat_worker = None
        self.chat_input = None
        self.history_window = None
        self.context_window = None
        self.memory_window = None
        self.memories = load_memory()
        self._chatter_worker = None
        self._chatter_cache = []
        self.subtitle = SubtitleWindow()
        self.pending_double_click = False
        self.facing_right = True
        self._fps_accumulator = 0.0
        self.combat_mode = False
        # 反弹开关（设置 -> 动画 -> 撞墙/落地反弹）；关掉就是"撞上即停"
        self.bounce_enabled = bool(self.settings.get("bounce_enabled", True))
        # 召唤物（阿咬）：素材在 pets\<宠物>\summons\ 下，右键菜单召唤
        self.summons = SummonManager(self, os.path.join(PETS_DIR, ACTIVE_PET, "summons"))
        # 自动补充阿咬（设置 -> 动画）：开着一消失就补一只，始终 5 只
        self.summons.auto = bool(self.settings.get("summon_auto", False))
        if self.summons.auto:
            QTimer.singleShot(1200, self.summons.ensure_count)   # 启动别抢渲染
        # 全局热键 Ctrl+Alt+A 召唤 / Ctrl+Alt+X 驱散。
        # 用 GetAsyncKeyState 轮询而不是 RegisterHotKey：后者要挂原生事件过滤，
        # 而且被别的程序占用时会静默失败，排查起来很烦。
        self._hk_summon = False
        self._hk_dismiss = False
        self._hotkey_timer = QTimer(self)
        self._hotkey_timer.setInterval(120)
        self._hotkey_timer.timeout.connect(self._poll_hotkeys)
        self._hotkey_timer.start()
        self._active_skill = None
        self.voice_enabled = bool(self.settings.get("voice_enabled", False))
        self.voice_language = str(self.settings.get("voice_language", "中文"))
        try:
            self.voice_volume = max(0, min(100, int(round(float(
                self.settings.get("voice_volume", 100))))))
        except (TypeError, ValueError):
            self.voice_volume = 100
        self._voice_scaled_dir = None
        self._voice_scaled_cache = {}
        self._voice_player = None
        self._voice_cooldown = False
        self._idle_voice_played = False
        self._operator_window = None
        self._active_operator_chat = None
        self._operator_chats = load_operator_chats()
        # 待机自言自语：定时器常驻（语音关掉时内部不排程，之后开启也能生效）
        self._idle_voice_timer = QTimer(self)
        self._idle_voice_timer.setSingleShot(True)
        self._idle_voice_timer.timeout.connect(self._idle_voice_trigger)
        self._reschedule_idle_voice()

        self.timer = QTimer(self)
        self.timer.setInterval(self.tick_ms())
        self.timer.timeout.connect(self.next_frame)
        self.timer.start()

        self.sit_timer = QTimer(self)
        self.sit_timer.setSingleShot(True)
        self.sit_timer.timeout.connect(
            lambda: self._auto_rest() if not self.combat_mode else None
        )

        # Recovery timers: auto return to idle after sitting/sleeping
        self.recover_timer = QTimer(self)
        self.recover_timer.setSingleShot(True)
        self.recover_timer.timeout.connect(self._recover_from_rest)

        self.flight_move_timer = QTimer(self)
        self.flight_move_timer.setInterval(30)
        self.flight_move_timer.timeout.connect(self.flight_move_step)

        self.flight_timer = QTimer(self)
        self.flight_timer.setSingleShot(True)
        self.flight_timer.timeout.connect(self.start_flight)
        # 行走看门狗：每秒检查一次，调度链断了就重启
        self.walk_watchdog_timer = QTimer(self)
        self.walk_watchdog_timer.setInterval(1000)
        self.walk_watchdog_timer.timeout.connect(self._walk_watchdog)
        self.walk_watchdog_timer.start()

        # 窗口上沿支撑面：只轮询已附着的目标窗口（见 _poll_window_support）。
        self.window_support_timer = QTimer(self)
        self.window_support_timer.setInterval(120)
        self.window_support_timer.timeout.connect(self._poll_window_support)
        self.window_support_timer.start()

        # 自动更新：启动后后台检查一次，之后每24小时一次；结果由GUI线程消费。
        self.update_poll_timer = QTimer(self)
        self.update_poll_timer.setInterval(200)
        self.update_poll_timer.timeout.connect(self._poll_update_events)
        self.update_poll_timer.start()
        self.update_daily_timer = QTimer(self)
        self.update_daily_timer.setInterval(24 * 3600 * 1000)
        self.update_daily_timer.timeout.connect(lambda: self._start_update_check(False))
        self.update_daily_timer.start()
        if self.auto_update_check:
            QTimer.singleShot(6000, lambda: self._start_update_check(False))

        self.proactive_timer = QTimer(self)
        self.proactive_timer.setSingleShot(True)
        self.proactive_timer.timeout.connect(self.proactive_speech)

        self.set_state("idle")
        self.reschedule_flight()
        self.reschedule_proactive()
        screen = QGuiApplication.primaryScreen().availableGeometry()
        _saved_pos_sig = str(self.settings.get("pos_sig", "") or "")
        # 旧版没有 pos_sig；仅当旧显示指纹同本机时，才承认旧绝对坐标属于本机。
        _legacy_pos_ok = (not _saved_pos_sig
                          and (_saved_is_legacy_current
                               or (_saved_sig != "" and _saved_sig == self.display_sig)))
        pos_x = pet_state.get("pos_x")
        if pos_x is None:
            pos_x = self.settings.get("pos_x")
        pos_y = pet_state.get("pos_y")
        if pos_y is None:
            pos_y = self.settings.get("pos_y")
        # 自动适配：不直接信任存档坐标，而是先算"与所有屏幕的可见面积"。
        # 换设备 / 换分辨率 / 拔掉副屏后旧坐标可能整块落在屏幕外
        # （旧逻辑只保证露出 60px，于是 pos_y=-14 这种"几乎全在屏幕上方"也算合规）。
        placed = False
        if pos_x is not None and pos_y is not None:
            try:
                px, py = int(pos_x), int(pos_y)
                w, h = self.width(), self.height()
                vis = 0
                for _s in QGuiApplication.screens():
                    g = _s.availableGeometry()
                    ix = min(px + w, g.x() + g.width()) - max(px, g.x())
                    iy = min(py + h, g.y() + g.height()) - max(py, g.y())
                    if ix > 0 and iy > 0:
                        vis += ix * iy
                _at_screen = QGuiApplication.screenAt(
                    QPoint(int(round(px + w / 2.0)), int(round(py + h / 2.0))))
                _at_sig = self.screen_signature(_at_screen) if _at_screen is not None else ""
                # 位置必须同时满足：属于当前/原屏幕环境、并且仍露出足够面积。
                # 换电脑后即使旧坐标碰巧还在新屏内，只要屏幕环境签名不同就重新落位。
                _sig_ok = bool(_at_sig and _at_sig == _saved_pos_sig) or _legacy_pos_ok
                if _sig_ok and vis >= 0.30 * w * h:
                    self.move(px, py)
                    placed = True
            except Exception:
                placed = False
        if not placed:
            # 首次运行 / 坐标失效（可见面积不足 30%）-> 主屏底部中间。
            # 用和物理一致的动态脚底地面线（鞋底落点随 scale×DPR 变化）。
            _ground_c = self._ground_center_y(screen)
            self.move(
                screen.x() + (screen.width() - self.width()) // 2,
                int(round(_ground_c - self.height() / 2.0)),
            )
            try:
                self.settings["pos_x"] = self.x()
                self.settings["pos_y"] = self.y()
            except Exception:
                pass

        try:
            _actual_screen = QGuiApplication.screenAt(self.frameGeometry().center())
            if _actual_screen is None:
                _actual_screen = QGuiApplication.primaryScreen()
            self.settings["pos_sig"] = self.screen_signature(_actual_screen)
            self.settings["pos_x"] = self.x()
            self.settings["pos_y"] = self.y()
            self.settings["display_sig"] = self.display_sig
            save_settings(self.settings)
        except Exception:
            pass
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.save_position)
        self.show()
        self.setup_tray()
        if self.voice_enabled:
            greeting = self._greeting_voice()
            QTimer.singleShot(500, lambda: self._play_voice(greeting))
            def _wait_greeting():
                if self._voice_is_playing():
                    QTimer.singleShot(300, _wait_greeting)
                else:
                    self.show_chat_hint()
            QTimer.singleShot(1000, _wait_greeting)
        else:
            QTimer.singleShot(1500, self.show_chat_hint)

    def _effective_fps(self):
        state_fps = self.state_fps(self.state)
        if self.max_fps > 0:
            fps = min(state_fps, self.max_fps)
        else:
            fps = state_fps
        # 设备显示上限：按角色所在屏幕的刷新率钳制，避免渲染显示器显示不出的帧
        screen = QGuiApplication.screenAt(self.frameGeometry().center())
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        rate = screen.refreshRate() if screen else 0.0
        if rate > 0:
            fps = min(fps, int(round(rate)))
        return max(1, fps)

    def tick_ms(self):
        # 定时器固定按屏幕刷新率节拍，速度通过每 tick 推进帧数实现（见 _fps_step）
        return max(10, int(round(1000 / self._effective_fps())))

    def state_fps(self, name):
        # 容错：清单里没有这个状态就退回顶层 fps，绝不抛 KeyError
        info = (MANIFEST.get("states") or {}).get(name) or {}
        return int(info.get("fps", FPS))

    def state_info(self, name):
        # 容错：缺条目时给一份保守默认，避免裸 KeyError 把程序打崩
        return ((MANIFEST.get("states") or {}).get(name)
                or {"count": 60, "size": [FULL_SIZE, FULL_SIZE], "format": "webp"})

    def state_count(self, name):
        """状态帧数：骨架状态按动画时长×帧率换算（一次性动画的结束判定用）。"""
        if name in STATE_MAP:
            return max(1, int(math.ceil(self.spine.anim_duration(name) * self.state_fps(name))))
        return int(self.state_info(name).get("count", 60))

    def _voice_is_playing(self):
        """安全版本：QSoundEffect 的 C++ 对象可能已被销毁，
        直接调 isPlaying() 会抛 RuntimeError('already deleted')，
        而槽函数里的异常会直接终止整个程序（这就是"开设置后桌宠消失"的元凶）。
        """
        try:
            p = getattr(self, "_voice_player", None)
            return bool(p) and bool(p.isPlaying())
        except RuntimeError:
            self._voice_player = None      # 对象已失效，丢掉引用
            return False
        except Exception:
            return False
    def _apply_gravity(self):
        """自由落体 + 抛物线抛出，参数对齐 ArkPets 的物理模型。

        ArkPets（ArkPetsConfig.json）：
            physic_gravity_acc         800  px/s²   重力
            physic_air_friction_acc    100  px/s²   空气阻力（恒定减速度）
            physic_static_friction_acc 500  px/s²   地面摩擦
            physic_speed_limit_x/y    1000  px/s    速度上限
        本实现的差异：撞边不反弹（按用户要求），其余参数与 ArkPets 一致。
        """
        try:
            import time as _t
            # ArkPets 原值：GRAV=800 AIR=100 STATIC=500 VMAX=1000
            # 但 800 的重力 + 1000 的初速会抛到 620px 高、滞空 2.5 秒，
            # 再撞上顶部夹取就等于"挂在天上"。这里把重力加倍、初速收窄。
            GRAV, AIR, STATIC, VMAX = 1800.0, 100.0, 500.0, 800.0
            # 反弹恢复系数（只在 bounce_enabled 打开时生效）；BOUNCE_MIN_V 以下不弹，
            # 免得落地后在地面线附近抖成"漂浮"、贴着边框连续弹跳。
            # 撞墙初速会被地面摩擦先磨掉一截（贴地滑行时 800 到墙边只剩 ~520），
            # 所以墙面系数给到 0.78 才有明显回弹（实测约 136px）。
            BOUNCE_WALL, BOUNCE_CEIL, BOUNCE_GROUND = 0.78, 0.55, 0.60
            # 340 ≈ 32px 落差落地时的速度：比它小的磕碰直接停，真甩出去才弹
            BOUNCE_MIN_V = 340.0

            vg = self.current_screen_rect()
            # 必须用浮点半宽/半高：Qt 的 QRect::center() 是 y + (h-1)/2，
            # 比 h/2 少 1px。若用 //2 再回写位置，每帧净移 1px
            # （实测 100px/s 幽灵上升，抛掷峰值虚高 47px、滞空长 0.17s）
            half_w = self.width() / 2.0
            half_h = self.height() / 2.0
            ground_c = self._ground_center_y(vg)
            # 和行走器一致：允许窗口探出屏幕 edge_margin_px，才够得到真正的边
            _edge = int(MANIFEST.get("edge_margin_px", 0))
            left = vg.left() + half_w - _edge
            right = max(left, vg.right() - half_w + _edge)
            top = self._top_allowed_center_y(vg)

            # ── 拖动中：记录轨迹，松手时用来算初速度 ──
            if getattr(self, "drag", False):
                hist = getattr(self, "_drag_hist", None)
                if hist is None:
                    hist = self._drag_hist = []
                hist.append((_t.time(), self.x(), self.y()))
                while len(hist) > 10:
                    hist.pop(0)
                self._was_drag = True
                return

            # ── 松手瞬间：算初速度（px/秒，按 ArkPets 的 1000 上限封顶）──
            if getattr(self, "_was_drag", False):
                self._was_drag = False
                hist = getattr(self, "_drag_hist", []) or []
                self._drag_hist = []
                vx = vy = 0.0
                if len(hist) >= 2 and hist[-1][0] - hist[0][0] > 0.02:
                    dt_hist = hist[-1][0] - hist[0][0]
                    vx = (hist[-1][1] - hist[0][1]) / dt_hist
                    vy = (hist[-1][2] - hist[0][2]) / dt_hist
                vx = max(-VMAX, min(VMAX, vx))
                vy = max(-VMAX, min(VMAX, vy))
                self._phys_vx, self._phys_vy = vx, vy
                self._phys_on = abs(vx) > 60.0 or abs(vy) > 60.0
                self._phys_t0 = _t.time()

            # 行走时交给行走器（它自带下落逻辑，别两边抢位置）
            if self.state == "move" and self.flight_move_timer.isActive():
                self._phys_on = False
                return

            dt = max(10, self.timer.interval()) / 1000.0
            cx = self.x() + half_w
            cy = self.y() + half_h

            # ── 抛物线飞行 ──
            if getattr(self, "_phys_on", False):
                self._phys_vy += GRAV * dt
                # 空气阻力：恒定减速度（ArkPets 的做法），不是乘系数
                if self._phys_vx > 0:
                    self._phys_vx = max(0.0, self._phys_vx - AIR * dt)
                else:
                    self._phys_vx = min(0.0, self._phys_vx + AIR * dt)
                self._phys_vx = max(-VMAX, min(VMAX, self._phys_vx))
                self._phys_vy = max(-VMAX, min(VMAX, self._phys_vy))
                cx += self._phys_vx * dt
                cy += self._phys_vy * dt
                # ── 边界碰撞 ──
                # bounce_enabled 打开：按恢复系数反弹（能量逐次衰减，不会越弹越高）；
                # 关掉：退回"撞上就停"。地面/天花板要过速度门槛才弹，否则会变成贴地抖。
                _bounce = bool(getattr(self, "bounce_enabled", False))
                if cx < left:
                    cx = left
                    self._phys_vx = -self._phys_vx * BOUNCE_WALL if _bounce else 0.0
                elif cx > right:
                    cx = right
                    self._phys_vx = -self._phys_vx * BOUNCE_WALL if _bounce else 0.0
                if cy < top:
                    cy = top
                    if _bounce and -self._phys_vy > BOUNCE_MIN_V:
                        self._phys_vy = -self._phys_vy * BOUNCE_CEIL
                    else:
                        self._phys_vy = 0.0
                if cy >= ground_c:                     # 触地
                    cy = ground_c
                    # 地面摩擦：ArkPets 的 physic_static_friction_acc = 500 px/s²
                    # 恒定减速度，滑到足够慢才彻底停（不是落地即停）
                    if self._phys_vx > 0:
                        self._phys_vx = max(0.0, self._phys_vx - STATIC * dt)
                    else:
                        self._phys_vx = min(0.0, self._phys_vx + STATIC * dt)
                    if _bounce and self._phys_vy > BOUNCE_MIN_V:
                        self._phys_vy = -self._phys_vy * BOUNCE_GROUND
                    else:
                        self._phys_vy = 0.0
                        if abs(self._phys_vx) < 25.0:
                            self._phys_vx = 0.0
                            self._phys_on = False
                if _t.time() - getattr(self, "_phys_t0", _t.time()) > 6.0:
                    cy = ground_c                     # 兜底：飞太久直接落地
                    self._phys_on = False
                    self._phys_vx = self._phys_vy = 0.0
                self.move(int(round(cx - half_w)), int(round(cy - half_h)))
                self._fall_v = 0.0
                self._drop_v = 0.0
                return

            # ── 普通下落（被抬到半空但没甩）：同一套重力，独立的速度变量 ──
            # 注意不能复用 _fall_v —— 行走器把它当"每 tick 像素"用，单位不同会打架
            if cy >= ground_c - 2:
                # 砸得够重就交给上面的物理做一次反弹，而不是硬停在地上。
                # 否则"抬起来松手"和"甩出去"会是两套手感。
                if (bool(getattr(self, "bounce_enabled", False))
                        and getattr(self, "_drop_v", 0.0) > BOUNCE_MIN_V):
                    self._phys_on = True
                    self._phys_vx = 0.0
                    self._phys_vy = -self._drop_v * BOUNCE_GROUND
                    self._phys_t0 = _t.time()
                    self._drop_v = 0.0
                    self.move(self.x(), int(round(ground_c - half_h)))
                    return
                self._drop_v = 0.0
                return
            self._drop_v = min(getattr(self, "_drop_v", 0.0) + GRAV * dt, VMAX)
            cy = min(ground_c, cy + self._drop_v * dt)
            self.move(self.x(), int(round(cy - half_h)))
        except Exception:
            pass
    IDLE_VOICE_INTERVALS = {"关闭": 0, "低频": 900, "中频": 300, "高频": 120}
    IDLE_VOICE_LINES = ("交谈1", "交谈2", "交谈3", "信赖提升后交谈1", "信赖提升后交谈2", "信赖提升后交谈3", "闲置", "问候")
    def _idle_voice_interval_sec(self):
        try:
            return int(self.IDLE_VOICE_INTERVALS.get(
                str(self.settings.get("idle_voice_interval", "中频")), 300))
        except Exception:
            return 300

    def _reschedule_idle_voice(self):
        """按设置重排下一次待机语音；关闭或语音未开则停表。"""
        try:
            iv = self._idle_voice_interval_sec()
            if iv <= 0 or not self.voice_enabled:
                self._idle_voice_timer.stop()
                return
            self._idle_voice_timer.start(iv * 1000)
        except Exception:
            pass

    VOICE_COOLDOWN_OPTIONS = {"关闭": 0, "30秒": 30, "1分钟": 60, "3分钟": 180, "5分钟": 300}

    VOICE_COOLDOWN_OPTIONS = {"关闭": 0, "30秒": 30, "1分钟": 60, "3分钟": 180, "5分钟": 300}
    def _log_float(self, msg):
        """把兜底触发时的现场写进 pet_error.log，方便下次定位。"""
        try:
            import time as _t
            p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pet_error.log")
            with open(p, "a", encoding="utf-8") as f:
                f.write("%s  [float-guard] %s | state=%s drag=%s phys=%s move_timer=%s y=%d\n"
                        % (_t.ctime(), msg, self.state, getattr(self, "drag", None),
                           getattr(self, "_phys_on", None),
                           self.flight_move_timer.isActive(), self.y()))
        except Exception:
            pass

    def _walk_watchdog(self):
        """兜底：调度链断了就重启；顺便处理"拖拽状态卡住"和"停在半空"。"""
        try:
            import time as _t

            # ① 拖拽状态卡死：鼠标其实早就松了，但 release 事件没收到
            #    （甩得太快、鼠标已经移出窗口），于是 drag 永远为 True，
            #    重力和行走器双双让位 —— 人就停在半空不动了。
            if getattr(self, "drag", False):
                try:
                    if QGuiApplication.mouseButtons() == Qt.NoButton:
                        self.drag = False
                        self._drag_hist = []
                        self._was_drag = False
                        self._log_float("drag 状态卡住，已强制松开")
                        self.set_state(self.drag_return_state(), hold=self.pre_drag_hold)
                except Exception:
                    pass

            # ② 悬空兜底：没拖、没甩、没飞、没走，却在半空超过 2 秒 -> 放回地面
            _driving = (self.state == "move" and self.flight_move_timer.isActive())
            if (not getattr(self, "drag", False)
                    and not getattr(self, "_phys_on", False)
                    and self.state not in FLIGHT_STATES
                    and not _driving):
                vg = self.current_screen_rect()
                gc = self._ground_center_y(vg)
                if self.frameGeometry().center().y() < gc - 2:
                    if getattr(self, "_float_since", None) is None:
                        self._float_since = _t.time()
                    elif _t.time() - self._float_since > 2.0:
                        self._float_since = None
                        self._log_float("悬空超过 2 秒，已放回地面")
                        self.move(self.x(), int(round(gc - self.height() // 2)))
                        self._fall_v = 0.0
                else:
                    self._float_since = None
            else:
                self._float_since = None

            if self.mode != "free" or getattr(self, "drag", False):
                return
            pos = (self.x(), self.y())
            if pos != getattr(self, "_wd_pos", None):
                self._wd_pos = pos
                self._wd_since = _t.time()
                return
            if getattr(self, "_wd_since", None) is None:
                self._wd_since = _t.time()
                return
            _stuck_move = (self.state == "move"
                           and not self.flight_move_timer.isActive())
            _limit = 5 if _stuck_move else 60
            if _t.time() - self._wd_since <= _limit:
                return
            self._wd_since = _t.time()
            try:
                self.flight_route = []
                self.flight_route_index = 0
            except Exception:
                pass
            if self.state == "move":
                self.set_state("idle")
            if not self.flight_move_timer.isActive():
                try:
                    self.flight_timer.start(4000)
                except Exception:
                    pass
        except Exception:
            pass


    def next_frame(self):
        self._apply_gravity()
        self._mix_active()          # 混合到时间就收尾（顺便把临时撑大的窗口收回来）
        self._fade_active()         # 进入 sleep 的交叉淡化同理
        _via = self._via
        if _via is not None and time.monotonic() >= _via.get("fire_at", float("inf")):
            self._via = None
            self.set_state(_via["name"], hold=bool(_via.get("hold", False)))
            return

        # Safety: if move state but no active route, skip rendering and switch to idle
        if self.state == "move" and not self.flight_route:
            self.flight_move_timer.stop()
            self.set_state("idle")
            self.update()
            return
        count = self.state_count(self.state)
        step = self._fps_step()
        if step == 0:
            self.update()
            return
        if self.state == "sleep":
            if not self.hold_state and self.frame_index + step >= count:
                self.update()
                return
            self.frame_index = (self.frame_index + step) % count
        elif self.state == "fly_begin":
            if not self.hold_state and self.frame_index + step >= count:
                nxt = "fly_idle" if self._active_skill == "skill3" else "fly"
                self.set_state(nxt)
                return
            self.frame_index = (self.frame_index + step) % count
        elif self.state == "fly_end":
            if not self.hold_state and self.frame_index + step >= count:
                if self._active_skill == "skill3":
                    nxt = "fly_idle"
                elif self.combat_mode:
                    nxt = "combat_idle"
                else:
                    nxt = "idle"
                self.set_state(nxt)
                return
            self.frame_index = (self.frame_index + step) % count
        elif self.state == "fly":
            if not self.flight_route and not self.flight_move_timer.isActive():
                self.finish_flight()
                return
            self.frame_index = (self.frame_index + step) % count
        elif self.state in ("interact", "sit", "special"):
            if not self.hold_state and self.frame_index + step >= count:
                # Special 是严格动画：只有自然播完这一条路放行（force=True）
                self.set_state("idle", force=(self.state == "special"))
                return
            self.frame_index = (self.frame_index + step) % count
        elif self.state in STATE_CHAIN:
            if not self.hold_state and self.frame_index + step >= count:
                nxt = STATE_CHAIN[self.state]
                # 背面只有一套攻击（素材限制，鸿蒙定案）：平A后直接回战斗待机，不借正面模型补第二击
                if self.state == "attack" and self.combat_view == "back":
                    nxt = "combat_idle"
                # If skill was turned off, end animations go to combat_idle
                if not self._active_skill and nxt in ("skill1_idle", "skill2_idle", "fly_idle"):
                    nxt = "combat_idle"
                # 一技能部署动画（带技能部署）结束 → 技能开启待机
                if self.state == "combat_start2" and self._active_skill == "skill1":
                    nxt = "skill1_idle"
                self.set_state(nxt)
                return
            self.frame_index = (self.frame_index + step) % count
        elif self.state in ("skill1_end", "skill2_end"):
            if not self.hold_state and self.frame_index + step >= count:
                self.set_state("combat_idle")
                return
            self.frame_index = (self.frame_index + step) % count
        elif self.state in LOOP_STATES:
            self.frame_index = (self.frame_index + step) % count
        else:
            self.frame_index = (self.frame_index + step) % count
        self.update()

    def apply_geometry(self, anchor="bottom"):
        old_x, old_y = self.x(), self.y()
        old_w, old_h = self.width(), self.height()
        s = self.scale * RENDER_SCALE
        width = int(FULL_SIZE * s) + PAD * 2
        height = int(FULL_SIZE * s) + PAD * 2
        # 有些状态的画布比基础窗口大：夕的 Special 带整片水墨山石，横向 557 逻辑 px。
        # 这里让窗口临时长到能放下它 —— 角色保持原尺寸，场景也不用裁。
        # 窗口是透明的，"变大"只多出透明区域，看不见。
        try:
            _st = getattr(self, "state", None)
            if _st and _st in STATE_MAP:
                _dpr = max(1.0, self.devicePixelRatioF())
                _cpx = max(48.0, FULL_SIZE * self.scale * RENDER_SCALE * CHAR_SCALE) * _dpr
                _mix = getattr(self, "_mix", None)
                _fade = getattr(self, "_fade", None)
                if _mix is not None:
                    # 过渡期间窗口按新旧两状态的并集画布撑住（Special 淡出时不能被裁）
                    _lay = self.spine.layout_mix_for(_mix["from"], _st, _cpx)
                elif _fade is not None and _st in STATE_MAP:
                    # 进入 sleep 的交叉淡化也按两状态并集画布画（旧姿态不能被裁）
                    _lay = self.spine.layout_mix_for(_fade["from"], _st, _cpx)
                else:
                    _lay = self.spine.layout_for(_st, _cpx)
                width = max(width, int(math.ceil(_lay["w"] / _dpr)) + 2 * PAD)
                height = max(height, int(math.ceil(_lay["h"] / _dpr)) + PAD + 8)
        except Exception:
            pass
        self.resize(width, height)
        if anchor == "center":
            center_x = old_x + old_w / 2
            center_y = old_y + old_h / 2
            self.move(
                int(center_x - width / 2),
                int(center_y - height / 2),
            )
        else:
            bottom_center_x = old_x + old_w / 2
            bottom_y = old_y + old_h
            self.move(
                int(bottom_center_x - width / 2),
                int(bottom_y - height),
            )

    def _foot_clearance(self, dpr=None):
        """当前缩放/DPR 下，站立去尾鞋底到窗口底边的逻辑像素距离。"""
        spec = _skin_specs().get(getattr(self, "skin", "")) or {}
        gap = spec.get("ground_gap_px")
        if gap is None:
            return None
        dpr = max(1.0, self.devicePixelRatioF()) if dpr is None else max(1.0, float(dpr))
        cpx = max(48.0, FULL_SIZE * self.scale * RENDER_SCALE * CHAR_SCALE) * dpr
        # anchor 在画布底上方 8 物理像素；gap 是 cpx=300 时鞋底相对 anchor 的物理距离。
        return PAD + (8.0 + float(gap) * (cpx / WALK_BASE_CHAR_PX)) / dpr

    def _ground_center_y(self, screen=None):
        """当前支撑面上窗口中心的 y：窗口上沿优先，否则是任务栏上边界。"""
        support = getattr(self, "_window_support", None)
        if support is not None:
            clearance = self._foot_clearance()
            if clearance is not None:
                return (float(support["rect"][1]) + clearance
                        - self.height() / 2.0)
        vg = self.current_screen_rect() if screen is None else screen
        clearance = self._foot_clearance()
        if clearance is None:
            # 未标定皮肤的兼容回退：原固定 ground_offset_px 地面公式。
            return (vg.bottom() - self.height() / 2.0 - 8
                    + int(MANIFEST.get("ground_offset_px", 0)))
        taskbar_edge = vg.bottom() + 1.0
        return taskbar_edge + clearance - self.height() / 2.0

    def _visible_height_above_foot(self):
        """当前皮肤/缩放下，日常动作里可见轮廓最高点到鞋底的高度（逻辑 px）。

        窗口高度包含大片透明留白：判断能否站在靠上的窗口时只能按真实轮廓，
        不能按整块窗口。取 idle/interact/move/sit/sleep 的最高值，
        避免在 sleep 时吸附、醒来后头顶越出屏幕。
        """
        try:
            clearance = self._foot_clearance()
            if clearance is None:
                return None
            dpr = max(1.0, self.devicePixelRatioF())
            cpx = self.render_char_px("idle")
            foot_above_canvas = (clearance - PAD) * dpr
            tallest = 0.0
            for st in ("idle", "interact", "move", "sit", "sleep"):
                if st not in MANIFEST["states"]:
                    continue
                try:
                    layout = self.spine.layout_for(st, cpx)
                    top = self.spine.char_top_in_canvas(st, cpx)
                    above = (layout["h"] - top - foot_above_canvas) / dpr
                    tallest = max(tallest, float(above))
                except Exception:
                    continue
            return tallest if tallest > 0 else None
        except Exception:
            return None

    def _top_allowed_center_y(self, vg):
        """保持可见头顶不越过屏幕上沿时，窗口中心允许的最小 y。"""
        half_h = self.height() / 2.0
        clearance = self._foot_clearance()
        visible = self._visible_height_above_foot()
        if clearance is None or visible is None:
            return vg.top() + half_h
        # 允许窗口的透明留白部分伸到屏幕上边界之外。
        transparent_overhang = max(0.0, self.height() - clearance - visible)
        return vg.top() + half_h - transparent_overhang

    def _snap_to_ground(self):
        """把窗口垂直位置对齐到当前支撑面（保留横向位置）。"""
        ground_c = self._ground_center_y()
        self.move(self.x(), int(round(ground_c - self.height() / 2.0)))

    def _window_logical_rect(self, info):
        """Win32 物理像素的 DWM 可见外框 → Qt 逻辑坐标。"""
        try:
            dpi = max(96.0, float(info.get("dpi", 96)))
            dpr = dpi / 96.0
            l, t, r, b = (float(info[k]) for k in ("left", "top", "right", "bottom"))
            mon = info.get("monitor")
            if mon:
                mx, my, mr, mb = (float(v) for v in mon)
                # 先在 Qt 屏幕里找与物理显示器同尺寸、同 DPI 的那一块。
                for scr in QGuiApplication.screens():
                    g = scr.geometry()
                    if abs(float(scr.devicePixelRatio()) - dpr) > 0.05:
                        continue
                    if (abs(g.width() - (mr - mx) / dpr) > 2
                            or abs(g.height() - (mb - my) / dpr) > 2):
                        continue
                    return (g.x() + (l - mx) / dpr, g.y() + (t - my) / dpr,
                            g.x() + (r - mx) / dpr, g.y() + (b - my) / dpr)
            return l / dpr, t / dpr, r / dpr, b / dpr
        except Exception:
            return None

    def _window_has_headroom(self, rect):
        """上沿必须位于可用屏幕内，且上方放得下当前大小的桌宠。"""
        clearance = self._foot_clearance()
        if clearance is None or rect is None:
            return False
        try:
            scr = QGuiApplication.screenAt(
                QPoint(int((rect[0] + rect[2]) / 2.0), int(rect[1] + 2)))
            if scr is None:
                # 窗口上沿已移出所有屏幕：不再算合格支撑面。
                return False
            visible = self._visible_height_above_foot()
            if visible is None:
                return False
            top = scr.availableGeometry().top()
            # 只要求可见角色头顶在屏幕内；不要求上方透明留白也留在屏幕内。
            return rect[1] >= top + visible - 0.25
        except Exception:
            return False

    def _visible_body_offsets(self, facing=None):
        """当前动画帧去尾本体的左右边，相对桌宠窗口中心（逻辑 px）。

        只取实际可见附件轮廓，排除 Tail 槽与整块透明窗口的留白。
        """
        try:
            right_facing = self.facing_right if facing is None else bool(facing)
            state = self.state
            if state not in MANIFEST["states"]:
                return None
            cpx = self.render_char_px(state)
            dpr = max(1.0, self.devicePixelRatioF())
            key = (self.skin, state, int(self.frame_index), right_facing,
                   round(float(cpx), 3), round(float(dpr), 4), self.width(),
                   id(self.spine))
            cache = self._support_bounds_cache
            hit = cache.get(key)
            if hit is not None:
                return hit
            t = self.frame_index / float(max(1, self.state_fps(state)))
            bounds = self.spine.body_x_bounds_in_canvas(
                state, t, cpx, mirror=not right_facing)
            if bounds is None:
                return None
            x0, x1 = bounds
            layout = self.spine.layout_for(state, cpx)
            canvas_left = (self.width() - layout["w"] / dpr) / 2.0
            offsets = (canvas_left + x0 / dpr - self.width() / 2.0,
                       canvas_left + x1 / dpr - self.width() / 2.0)
            if len(cache) > 1024:
                cache.clear()
            cache[key] = offsets
            return offsets
        except Exception:
            return None

    def _support_center_limits(self, rect=None, facing=None):
        """让去尾本体留在窗口真实上沿内，桌宠窗口中心的允许范围。"""
        if rect is None:
            support = getattr(self, "_window_support", None)
            if support is None:
                return None
            rect = support["rect"]
        offsets = self._visible_body_offsets(facing)
        if offsets is None:
            return None
        left = rect[0] - offsets[0]
        right = rect[2] - offsets[1]
        if right < left:
            return None
        return float(left), float(right)

    def _find_snap_window(self):
        """拖动松手时找脚底附近、横向覆盖的合格窗口上沿。"""
        clearance = self._foot_clearance()
        if clearance is None:
            return None
        foot_y = self.y() + self.height() - clearance
        center_x = self.x() + self.width() / 2.0
        best = None
        for info in _window_support.list_support_windows():
            rect = self._window_logical_rect(info)
            if rect is None or not self._window_has_headroom(rect):
                continue
            limits = self._support_center_limits(rect)
            if limits is None or not (limits[0] <= center_x <= limits[1]):
                continue
            dy = abs(foot_y - rect[1])
            if dy <= 18.0 and (best is None or dy < best[0]):
                best = (dy, info, rect)
        if best is None:
            return None
        return best[1], best[2]

    def _try_attach_window_support(self):
        hit = self._find_snap_window()
        if hit is None:
            return False
        info, rect = hit
        center = self.x() + self.width() / 2.0
        if self._support_center_limits(rect) is None:
            return False
        dx = center - rect[0]
        self._window_support = {"hwnd": int(info["hwnd"]), "rect": rect, "dx": dx}
        self._phys_on = False
        self._phys_vx = self._phys_vy = 0.0
        self._fall_v = 0.0
        self._drop_v = 0.0
        self._float_since = None
        self._walk_x = center
        self._window_bounce_px = 0.0
        self._snap_to_ground()
        self.update()
        return True

    def _detach_window_support(self):
        """离开窗口上沿；下一帧由普通重力落到任务栏地面。"""
        if getattr(self, "_window_support", None) is None:
            return False
        self._window_support = None
        self._walk_x = None
        self._window_bounce_px = 0.0
        self._phys_on = False
        self._phys_vx = self._phys_vy = 0.0
        self._fall_v = 0.0
        self._drop_v = 0.0
        self._float_since = None
        self.update()
        return True

    def _poll_window_support(self):
        """每 120ms 只查已附着的目标窗口；移动/缩放跟随，失效就脱离。"""
        support = getattr(self, "_window_support", None)
        if support is None or getattr(self, "drag", False):
            return
        try:
            info = _window_support.window_info(support["hwnd"])
            rect = self._window_logical_rect(info) if info is not None else None
            if rect is None or not self._window_has_headroom(rect):
                self._detach_window_support()
                return
            half_w = self.width() / 2.0
            center = self.x() + half_w
            old = support["rect"]
            limits = self._support_center_limits(rect, self.facing_right)
            if limits is None:
                # 窗口变窄到连去尾本体都放不下：没有完整支撑，脱离下落。
                self._detach_window_support()
                return
            if tuple(rect) != tuple(old):
                dx = float(support.get("dx", 0.0))
                clearance = self._foot_clearance()
                if clearance is None:
                    self._detach_window_support()
                    return
                support["rect"] = rect
                new_center = max(limits[0], min(rect[0] + dx, limits[1]))
                # 保留相对窗口左沿的横向位置；窗口变窄时按可见本体夹在真实边沿内。
                self.move(int(round(new_center - half_w)),
                          int(round(rect[1] + clearance - self.height())))
                center = self.x() + half_w
                support["dx"] = center - rect[0]
                self._walk_x = center
                self._window_bounce_px = 0.0
            else:
                # 窗口未动时同步记录桌宠自己沿上沿走动后的横向位置。
                support["dx"] = center - rect[0]
        except Exception:
            # 单次查询异常不应打断桌宠；若目标持续失效由下一次轮询处理。
            pass

    def _mix_active(self):
        """返回仍在进行的混合；到时间就结束它并恢复普通窗口尺寸。"""
        m = self._mix
        if not m:
            return None
        if (time.monotonic() - m["t0"]) >= m["dur"]:
            self._mix = None
            try:
                self.apply_geometry()
            except Exception:
                pass
            return None
        return m

    def _fade_active(self):
        """进入 sleep 的交叉淡化：到时间就清掉并恢复普通窗口尺寸。"""
        f = self._fade
        if not f:
            return None
        if (time.monotonic() - f["t0"]) >= f["dur"]:
            self._fade = None
            try:
                self.apply_geometry()
            except Exception:
                pass
            return None
        return f

    def _needs_via_idle(self, old, new):
        """坐/睡/走之间互切（含任何非 idle 状态↔sleep）先回到 idle 放松形态。"""
        if old == new or old == "idle" or new == "idle":
            return False
        if old == "sleep" or new == "sleep":
            return True
        return old in ("sit", "move") and new in ("sit", "move")

    def set_state(self, name, hold=False, force=False, _via_step=False):
        if name not in MANIFEST["states"]:
            return
        if self.state == "special" and not force:
            return          # Special 是严格动画：播放期间不接受状态切换（自然播完用 force=True）
        if self._via is not None and not _via_step:
            self._via = None        # 新的显式状态请求：取消还没执行的 via-idle 中转
        # 坐/睡/走之间互切：先回「放松形态」idle，等这一步的过渡走完再切目标。
        #   sleep 直接混合会塌缩；sit↔move 中间先站直放松一下也更自然。
        if (not force and not _via_step and name != "idle"
                and self._needs_via_idle(self.state, name)):
            self._via = {"name": name, "hold": hold}
            self.set_state("idle", _via_step=True)
            if self._via is not None:
                self._via["fire_at"] = time.monotonic() + MIX_SECONDS + 0.02
            return
        old_state = self.state
        # sleep 相关的切换（进入 & 离开）：改用图像交叉淡化（sleep 直接骨骼混合会塌缩）
        #   - idle → sleep：淡化进睡
        #   - sleep → idle（via-idle 的第一步 / 自动醒来）：从睡姿淡化回放松站姿，随后再混合到目标
        fade_from = None
        if (FADE_SECONDS > 0 and old_state != name and "sleep" in (old_state, name)
                and old_state in STATE_MAP and name in STATE_MAP):
            try:
                fade_from = (old_state, self.frame_index / float(self.state_fps(old_state)))
            except Exception:
                fade_from = None
        # 动作切换的骨骼混合（0.3s）：
        #   - sleep 不参与（站↔躺中间态会塌缩 → 走 via-idle 中转）
        #   - special 不参与（触发和结束都硬切；其中段姿态差异大，混了也会塌）
        mix_from = None
        if (MIX_SECONDS > 0 and old_state != name
                and old_state in STATE_MAP and name in STATE_MAP
                and "sleep" not in (old_state, name)
                and "special" not in (old_state, name)):
            try:
                mix_from = (old_state, self.frame_index / float(self.state_fps(old_state)))
            except Exception:
                mix_from = None
        if mix_from is not None:
            # 若上一段混合还没结束：直接以当前状态为新起点重开一段（先立即结束上一段）
            self._mix = {"from": mix_from[0], "from_t0": mix_from[1],
                         "t0": time.monotonic(), "dur": MIX_SECONDS}
        else:
            self._mix = None
        if fade_from is not None:
            self._fade = {"from": fade_from[0], "from_t0": fade_from[1],
                          "t0": time.monotonic(), "dur": FADE_SECONDS}
        else:
            self._fade = None
        self.state = name
        self.hold_state = hold
        self.frame_index = 0
        self.cache.clear()
        self.timer.setInterval(self.tick_ms())
        if old_state in FLIGHT_STATES and name in FLIGHT_STATES:
            self.apply_geometry(anchor="center")

        else:
            self.apply_geometry()
        if name in FLIGHT_STATES:
            self.clamp_to_screens()
        if old_state in FLIGHT_STATES and name not in FLIGHT_STATES:
            self.flight_move_timer.stop()
            self.flight_route = []
            self.reschedule_flight()
        self.schedule_idle()
        self.update()
        # 首次进入某状态时 apply_geometry() 的布局计算可能耗时几百毫秒（如首次坐下约 0.47s）。
        # 混合计时必须从 set_state 的工作全部做完之后才开始，否则 0.3s 的过渡窗口会被吃掉 → 看起来没有过渡。
        if self._mix is not None:
            self._mix["t0"] = time.monotonic()
        if self._fade is not None:
            self._fade["t0"] = time.monotonic()
        # 三技能待机悬停（fly_idle）时调度自由移动——游戏原设定：酸橙的心事开启后可自由飞行
        if name == "fly_idle":
            self.reschedule_flight()
        if name == "fly" and not self.flight_route and not self.flight_move_timer.isActive():
            QTimer.singleShot(0, self.finish_flight)

    def _auto_rest(self):
        self.recover_timer.stop()
        if self.drag or self.combat_mode:
            return
        # 夕 的 Special：坐上水墨山石（39 秒，播完自动回 idle，不需要 recover_timer）
        if "special" in (MANIFEST.get("states") or {}) and random.random() < 0.18:
            self.set_state("special")
            return
        if random.random() < 0.85:
            self.set_state("sit", hold=True)
            self.recover_timer.start(int(random.normalvariate(40000, 5000)))
        else:
            self.set_state("sleep", hold=True)
            self.recover_timer.start(int(random.normalvariate(50000, 5000)))

    def _recover_from_rest(self):
        if self.state in ("sit", "sleep"):
            self.set_state("idle")
            self.schedule_idle()

    def schedule_idle(self):
        self.sit_timer.stop()
        self.recover_timer.stop()
        if self.state in ("sit", "sleep", "special") or self.state in FLIGHT_STATES or self.combat_mode:
            return
        self.sit_timer.start(int(random.normalvariate(60000, 10000)))

    def cache_key(self):
        return (self.frame_index, self.facing_right)

    def render_char_px(self, state):
        """该状态实际渲染用的 char_px（物理像素）。

        多数状态画布比窗口小，按原尺寸画；但夕的 Special 带整片水墨山石
        （横向 557 逻辑 px > 窗口 448），原尺寸会被窗口边缘切掉树枝和山石，
        所以这种状态整体等比缩到窗口内。
        """
        dpr = max(1.0, self.devicePixelRatioF())
        char_px = max(48.0, FULL_SIZE * self.scale * RENDER_SCALE * CHAR_SCALE) * dpr
        try:
            lay = self.spine.layout_for(state, char_px)
            need = max(lay["w"] / dpr / max(1, self.width()),
                       lay["h"] / dpr / max(1, self.height() - PAD))
            if need > 1.0:
                char_px = char_px / (need * 1.03)      # 3% 余量，抵掉 ceil/margin 的取整
        except Exception:
            pass
        return char_px

    def current_image(self):
        """实时渲染当前骨架姿态为 QImage（v2 骨架动画）。

        角色按设备像素比 1:1 物理像素渲染；画布尺寸随状态包围盒变化，角色大小恒定。
        """
        state = self.state
        if state not in STATE_MAP:
            return QImage()
        m = self._mix_active()
        f = self._fade_active()
        key = self.cache_key()
        cached = self.cache.get(key)
        if cached is not None and m is None and f is None:
            return cached
        t = self.frame_index / self.state_fps(state)
        dpr = max(1.0, self.devicePixelRatioF())
        char_px = self.render_char_px(state)
        if f is not None:
            # 进入 sleep：图像交叉淡化（不动骨骼 → 不会塌）
            try:
                elapsed = max(0.0, time.monotonic() - f["t0"])
                k = max(0.0, min(1.0, elapsed / f["dur"]))
                k = k * k * (3.0 - 2.0 * k)          # smoothstep
                from_state = f["from"]
                from_t = f["from_t0"] + elapsed * self.speed
                if self.quality and char_px <= 320:
                    bchar = char_px * 1.5
                    blay = self.spine.layout_mix_for(from_state, state, bchar)
                    a = self.spine.render(from_state, from_t, bchar,
                                          mirror=not self.facing_right,
                                          bilinear=True, loop=True, layout=blay)
                    b = self.spine.render(state, t, bchar,
                                          mirror=not self.facing_right,
                                          bilinear=True, loop=True, layout=blay)
                    blended = _crossfade_rgba(a, b, k)
                    lay = self.spine.layout_mix_for(from_state, state, char_px)
                    arr = np.asarray(PILImage.fromarray(blended, "RGBA").resize(
                        (lay["w"], lay["h"]), PILImage.LANCZOS))
                else:
                    lay = self.spine.layout_mix_for(from_state, state, char_px)
                    a = self.spine.render(from_state, from_t, char_px,
                                          mirror=not self.facing_right,
                                          bilinear=True, loop=True, layout=lay)
                    b = self.spine.render(state, t, char_px,
                                          mirror=not self.facing_right,
                                          bilinear=True, loop=True, layout=lay)
                    arr = _crossfade_rgba(a, b, k)
                h, w = arr.shape[:2]
                return QImage(arr.data, w, h, w * 4, QImage.Format_RGBA8888).copy()
            except Exception:
                self._fade = None
                # 淡化失败：掉回普通渲染
        if m is not None:
            # 骨骼混合过渡：不落 cache（同一 frame_index 下权重 k 仍在变，缓存会过期）
            try:
                elapsed = max(0.0, time.monotonic() - m["t0"])
                k = max(0.0, min(1.0, elapsed / m["dur"]))
                from_t = m["from_t0"] + elapsed * self.speed
                if self.quality and char_px <= 320:
                    big = self.spine.render_mix(
                        m["from"], from_t, state, t, k, char_px * 1.5,
                        mirror=not self.facing_right, bilinear=True, loop=True)
                    layout = self.spine.layout_mix_for(m["from"], state, char_px)
                    arr = np.asarray(PILImage.fromarray(big).resize(
                        (layout["w"], layout["h"]), PILImage.LANCZOS))
                else:
                    arr = self.spine.render_mix(
                        m["from"], from_t, state, t, k, char_px,
                        mirror=not self.facing_right, bilinear=True, loop=True)
                h, w = arr.shape[:2]
                return QImage(arr.data, w, h, w * 4, QImage.Format_RGBA8888).copy()
            except Exception:
                self._mix = None
                # 混合失败：掉回普通渲染
        if self.quality and char_px <= 320:
            # 画质优先：1.5 倍超采样 + LANCZOS 缩小 + 边缘抗锯齿
            big = self.spine.render(state, t, char_px * 1.5,
                                    mirror=not self.facing_right,
                                    bilinear=True, loop=True)
            layout = self.spine.layout_for(state, char_px)
            arr = np.asarray(PILImage.fromarray(big).resize(
                (layout["w"], layout["h"]), PILImage.LANCZOS))
        else:
            arr = self.spine.render(state, t, char_px,
                                    mirror=not self.facing_right,
                                    bilinear=True, loop=True)
        h, w = arr.shape[:2]
        image = QImage(arr.data, w, h, w * 4, QImage.Format_RGBA8888).copy()
        if len(self.cache) > 5:
            self.cache.clear()
        self.cache[key] = image
        return image

    def _fps_step(self):
        state_fps = self.state_fps(self.state)
        effective = self._effective_fps()
        # 每 tick 推进 = 状态帧率/显示帧率 × 速度（速度>1 时跳帧，渲染负担不随速度增长）
        # 注意：曾因 120Hz 渲染阻塞加过 ×2 补偿，性能优化后已移除——
        # 1.0× 即官方动画原速（与 D:\模型 参考视频 x1 一致）
        self._fps_accumulator += state_fps / effective * self.speed
        advance = int(self._fps_accumulator)
        if advance > 0:
            self._fps_accumulator -= advance
            return advance
        return 0

    def _walk_step_px(self):
        """一次水平移动 tick 的 Qt 逻辑像素：步幅基准 × 渲染尺寸比例 × 动作倍速 / DPR。

        walk_base_px_s 是 char_px=300 下按支撑脚后移速度标定的物理 px/s；
        QWidget.move() 用逻辑像素，所以换算成逻辑位移前要除以设备像素比。
        """
        spec = _skin_specs().get(self.skin) or {}
        base = float(spec.get("walk_base_px_s", WALK_DEFAULT_BASE_PX_S))
        dpr = max(1.0, self.devicePixelRatioF())
        char_px = self.render_char_px(self.state)
        interval_s = max(1, self.flight_move_timer.interval()) / 1000.0
        return base * (char_px / (WALK_BASE_CHAR_PX * dpr)) * self.speed * interval_s

    def virtual_screen_rect(self):
        rect = QRect()
        for screen in QGuiApplication.screens():
            rect = rect.united(screen.availableGeometry())
        return rect

    def current_screen_rect(self):
        screen = QGuiApplication.screenAt(self.frameGeometry().center())
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        return screen.availableGeometry()

    def clamp_to_screens(self):
        vg = self.current_screen_rect()
        if vg.width() <= 0 or vg.height() <= 0:
            return
        w_margin = self.width() // 2
        h_margin = self.height() // 2
        left = vg.left() + w_margin
        right = max(left, vg.right() - w_margin)
        top = self._top_allowed_center_y(vg)
        bottom = max(top, vg.bottom() - h_margin)
        cx = max(left, min(self.x() + self.width() // 2, right))
        cy = max(top, min(self.y() + self.height() // 2, bottom))
        self.move(
            cx - self.width() // 2,
            cy - self.height() // 2,
        )

    def reschedule_flight(self, short=False):
        self.flight_timer.stop()
        if self.mode != "free":
            return
        if self.state in GROUND_COMBAT_STATES:
            return
        if self.flight_route or self.flight_move_timer.isActive():
            return
        if short:
            low, high = FLIGHT_RETRY_MIN, FLIGHT_RETRY_MAX
        else:
            low, high = FLIGHT_INTERVAL_MIN, FLIGHT_INTERVAL_MAX
        self.flight_timer.start(normal_interval(low, high))

    def start_flight(self):
        if self.mode != "free":
            return
        if self.state in GROUND_COMBAT_STATES or self.state in SKILL_IDLE_STATES:
            self.reschedule_flight(short=True)
            return
        if (
            self.drag
            or self.state in ("interact", "move", "special")
            or not all(s in MANIFEST["states"] for s in FLIGHT_STATES)
        ):
            self.reschedule_flight(short=True)
            return
        if self.state in FLIGHT_STATES and self.state != "fly_idle":
            self.reschedule_flight(short=True)
            return
        self._stuck_count = 0
        self.sit_timer.stop()
        # sleep_timer removed (merged into sit_timer)
        self.build_flight_route()
        if self.state == "fly_idle":
            self.set_state("fly")
        elif self.combat_mode:
            self.set_state("fly_begin")
        else:
            self.set_state("move")
        self.flight_move_timer.start(30)

    def build_flight_route(self):
        """ArkPets 风格：目标点固定取屏幕底部，只做水平移动。"""
        vg = self.current_screen_rect()
        half_w = self.width() // 2
        _edge = int(MANIFEST.get("edge_margin_px", 0))
        left = vg.left() + half_w - _edge
        right = max(left, vg.right() - half_w + _edge)
        ground_y = int(round(self._ground_center_y(vg)))
        cx_now = self.frameGeometry().center().x()
        mid = (left + right) // 2
        if cx_now >= mid:
            tx = random.randint(left, max(left, mid - 1))
        else:
            tx = random.randint(min(right, mid + 1), right)
        self.flight_route = [QPoint(tx, ground_y)]
        self.flight_route_index = 0

    def flight_move_step(self):
        if self.state not in ("fly", "move") or not self.isVisible():
            return
        # ── ArkPets 风格：持续水平行走，Y 锁死在地面线 ──────────────
        # 替代原来"随机目标点 + 斜向滑行"的飞行路线模型。
        # 保留坐下/睡觉：走够一段时间后 finish_flight() 回到 idle 调度。
        if self.state == "move":
            if getattr(self, "drag", False):
                return          # 正在拖动 -> 不要抢位置（否则拖不动）
            vg = self.current_screen_rect()
            # 同上：半宽/半高用浮点，中心由左上角推导，避免 center() 的 (h-1)/2 取整
            half_w = self.width() / 2.0
            half_h = self.height() / 2.0
            # 角色在窗口里左右有留白，窗口贴屏幕边时她人还离边一截（看起来提前转身）。
            # 允许窗口探出屏幕 edge_margin_px，让她走得到真正的边缘。
            _support = getattr(self, "_window_support", None)
            if _support is not None:
                # 站在窗口上沿时只在目标窗口的横向范围内来回走。
                left = float(_support["rect"][0])
                right = max(left, float(_support["rect"][2]))
            else:
                _edge = int(MANIFEST.get("edge_margin_px", 0))
                left = vg.left() + half_w - _edge
                right = max(left, vg.right() - half_w + _edge)
            # 动态求地面中心：按当前皮肤的鞋底标定、当前缩放和 DPR 对齐任务栏上沿。
            ground_c = self._ground_center_y(vg)
            cx = self.x() + half_w
            if not hasattr(self, "_walk_dir"):
                self._walk_dir = random.choice((-1, 1))
            if not hasattr(self, "_walk_goal"):
                self._walk_goal = random.randint(500, 1150)   # 30ms/次 -> 约 15~35 秒
                self._walk_ticks = 0
            # 自由下落：离地时按重力加速落下；落地后才继续水平行走
            cy = self.y() + half_h
            falling = cy < ground_c - 2
            if falling:
                self._fall_v = getattr(self, "_fall_v", 0.0) + 1.2   # 重力加速度
                cy = min(ground_c, cy + self._fall_v)
            else:
                cy = ground_c
                self._fall_v = 0.0

            # 位移速度跟随当前皮肤的脚底步幅标定，并随实际渲染尺寸和动作倍速缩放。
            step = self._walk_step_px()
            nx = cx
            if not falling:                        # 空中不位移，只落下
                # 用浮点累积位置：center() 是整数，配 int() 截断会导致
                # 右移 4px/tick、左移 5px/tick（左快右慢）。改累积浮点 + round。
                _wx = getattr(self, "_walk_x", None)
                if _wx is None or abs(_wx - cx) > 8:
                    _wx = float(cx)                # 被拖动/瞬移过 -> 重新对齐
                if _support is None:
                    self._walk_x = _wx + step * self._walk_dir
                    if self._walk_x <= left or self._walk_x >= right:
                        self._walk_dir = -self._walk_dir
                        self._walk_x = min(max(self._walk_x, left), right)
                    self.facing_right = self._walk_dir > 0
                    nx = int(round(self._walk_x))
                else:
                    # 窗口上沿的真实碰撞边界：用当前帧、当前朝向的去尾本体轮廓。
                    # 只在本体实际碰到 DWM 可见窗口边沿时才夹住并反弹。
                    self.facing_right = self._walk_dir > 0
                    limits = self._support_center_limits(
                        _support["rect"], self.facing_right)
                    if limits is None:
                        self._detach_window_support()
                        _support = None
                        nx = int(round(_wx))
                    else:
                        kick = float(getattr(self, "_window_bounce_px", 0.0) or 0.0)
                        hit = 0
                        # 动画换帧后本体可能突然变宽：先按当前真实边界夹入，
                        # 只有原本正朝外走才触发碰撞，已经在往内走就继续。
                        if _wx >= limits[1]:
                            _wx = limits[1]
                            if self._walk_dir > 0:
                                hit = 1
                        elif _wx <= limits[0]:
                            _wx = limits[0]
                            if self._walk_dir < 0:
                                hit = -1
                        trial = _wx + (step + kick) * self._walk_dir
                        if hit == 0:
                            if trial >= limits[1]:
                                trial = limits[1]
                                hit = 1
                            elif trial <= limits[0]:
                                trial = limits[0]
                                hit = -1
                        if hit:
                            self._walk_dir = -self._walk_dir
                            self.facing_right = self._walk_dir > 0
                            if bool(getattr(self, "bounce_enabled", False)):
                                # 只有真实窗口边沿碰撞才给这个衰减反弹；不是对屏幕空气墙。
                                self._window_bounce_px = step * 4.0
                            else:
                                self._window_bounce_px = 0.0
                            new_limits = self._support_center_limits(
                                _support["rect"], self.facing_right)
                            if new_limits is None:
                                self._detach_window_support()
                                _support = None
                            else:
                                trial = max(new_limits[0], min(trial, new_limits[1]))
                        else:
                            if kick > 0.0:
                                nxt = kick * 0.55
                                self._window_bounce_px = nxt if nxt >= 0.15 else 0.0
                            self.facing_right = self._walk_dir > 0
                        self._walk_x = trial
                        nx = int(round(trial))
            self.move(int(round(nx - half_w)), int(round(cy - half_h)))
            if _support is not None and not falling:
                _support["dx"] = self.x() + half_w - _support["rect"][0]
            self._walk_ticks += 1
            if self._walk_ticks >= self._walk_goal:   # 走够了 -> 回去坐着休息
                self._walk_ticks = 0
                del self._walk_goal
                self.flight_move_timer.stop()
                self.finish_flight()
                self.reschedule_flight()
            return
        if not self.flight_route:
            self.flight_move_timer.stop()
            return
        target = self.flight_route[self.flight_route_index]
        current = self.frameGeometry().center()
        dx = target.x() - current.x()
        dy = target.y() - current.y()
        dist = math.hypot(dx, dy)
        # 原来 15px/30ms 约 500 px/s，横穿屏幕只要 3 秒，配上悬浮步态就像在飘。
        # fly 状态同样播放 Move 动画，沿用当前皮肤的步幅标定。
        step = self._walk_step_px()
        if dist <= step:
            self.flight_route_index += 1
            if self.flight_route_index >= len(self.flight_route):
                self._flight_arrived()
                return
            return
        # Stuck detection: if at screen edge and can't move toward target, give up
        prev = QPoint(int(current.x()), int(current.y()))
        if hasattr(self, '_stuck_pos') and self._stuck_pos == prev:
            self._stuck_count = getattr(self, '_stuck_count', 0) + 1
        else:
            self._stuck_count = 0
        self._stuck_pos = prev
        if self._stuck_count > 30:  # ~1 second stuck
            self._flight_arrived()
            return
        if dx < -2:
            self.facing_right = False
        elif dx > 2:
            self.facing_right = True
        nx = current.x() + dx / dist * step
        ny = current.y() + dy / dist * step
        # 边界即时检测：下一步会被屏幕边界挡住 → 立即停止移动（不再沿边框滑行）
        vg = self.current_screen_rect()
        w_margin = self.width() // 2
        h_margin = self.height() // 2
        left = vg.left() + w_margin
        right = max(left, vg.right() - w_margin)
        top = self._top_allowed_center_y(vg)
        bottom = max(top, vg.bottom() - h_margin)
        cx = max(left, min(nx, right))
        cy = max(top, min(ny, bottom))
        self.move(int(cx - self.width() // 2), int(cy - self.height() // 2))
        if abs(cx - nx) > 0.5 or abs(cy - ny) > 0.5:
            self.finish_flight()
            self.reschedule_flight()
            return

    def _flight_arrived(self):
        """飞行到达终点/停止：清路线、状态收尾、调度下次飞行。"""
        self.flight_move_timer.stop()
        self.flight_route = []
        self.flight_route_index = 0
        if self.state == "move":
            self.set_state("idle")
        elif self.state in FLIGHT_STATES:
            self.set_state("fly_end")
        self.reschedule_flight()

    def finish_flight(self):
        self.flight_move_timer.stop()
        self.flight_route = []
        if self.state == "move":
            self.set_state("idle")
        else:
            self.set_state("fly_end")

    def end_flight(self):
        self.flight_move_timer.stop()
        self.flight_route = []
        self.set_state("idle")
        self.save_pet_state()

    def drag_return_state(self):
        if self.pre_drag_state in MANIFEST["states"]:
            return self.pre_drag_state
        return "idle"

    def show_subtitle(self, text, duration_ms=12000):
        if not text:
            self.subtitle.hide_text()
            return
        font = self.subtitle.font()
        font.setPointSize(self.subtitle_size)
        self.subtitle.setFont(font)
        self.subtitle.show_text(text, duration_ms)
        self.position_subtitle()

    def position_subtitle(self):
        if not self.subtitle.isVisible():
            return
        vg = self.virtual_screen_rect()
        # Character is drawn bottom-center in the widget
        img = self.current_image()
        if img.isNull():
            return
        dpr = max(1.0, self.devicePixelRatioF())
        if self.state in STATE_MAP:
            # 角色头顶在画布内的位置（物理像素 → 逻辑）
            char_px = self.render_char_px(self.state)
            head_y = self.spine.char_top_in_canvas(self.state, char_px) / dpr
            char_top = self.y() + self.height() - PAD - img.height() / dpr + head_y
            char_bottom = self.y() + self.height() - PAD - 8 / dpr
        else:
            char_top = self.y() + self.height() - PAD - img.height() / dpr
            char_bottom = self.y() + self.height() - PAD
        char_cx = self.x() + self.width() // 2
        sw = self.subtitle.width()
        sh = self.subtitle.height()
        gap = 4

        # Priority: above character > below character
        candidates = [
            (char_cx - sw // 2, char_top - sh - gap),         # above head
            (char_cx - sw // 2, char_bottom + gap),            # below feet
        ]
        for x, y in candidates:
            x = max(vg.left() + 2, min(x, vg.right() - sw - 2))
            y = max(vg.top() + 2, min(y, vg.bottom() - sh - 2))
            # Check if enough of the subtitle fits on screen (at least 60%)
            fit_x = min(x + sw, vg.right()) - max(x, vg.left())
            fit_y = min(y + sh, vg.bottom()) - max(y, vg.top())
            if fit_x > sw * 0.5 and fit_y > sh * 0.5:
                self.subtitle.move(x, y)
                return

        # Last resort: above character, clamped to screen
        x = max(vg.left() + 2, min(char_cx - sw // 2, vg.right() - sw - 2))
        y = max(vg.top() + 2, min(char_top - sh - gap, vg.bottom() - sh - 2))
        self.subtitle.move(x, y)

    def reschedule_proactive(self, short=False):
        self.proactive_timer.stop()
        if not self.chat_enabled:
            return
        if short:
            low, high = 15000, 30000
        else:
            low, high = CHATTER_INTERVALS.get(
                self.idle_chatter_interval, CHATTER_INTERVALS["中频"]
            )
        self.proactive_timer.start(normal_interval(low, high))

    def _voice_cooldown_sec(self):
        try:
            return int(self.VOICE_COOLDOWN_OPTIONS.get(
                str(self.settings.get("voice_cooldown", "1分钟")), 60))
        except Exception:
            return 60

    def _voice_pool(self):
        """允许触发的台词集合，已按单句冷却过滤。

        settings["voice_pool"] 为空/缺失时，用默认池（8 条闲聊 + 戳一下）。
        全都处在冷却中时，**退回整个池**而不是不出声（避免长时间没动静）。
        """
        try:
            import time as _t
            pool = self.settings.get("voice_pool")
            if not isinstance(pool, list) or not pool:
                pool = list(self.IDLE_VOICE_LINES) + ["戳一下"]
            cd = self._voice_cooldown_sec()
            last = getattr(self, "_voice_last", {}) or {}
            if cd <= 0:
                return list(pool)
            now = _t.time()
            ok = [n for n in pool if (now - last.get(n, 0)) >= cd]
            return ok or list(pool)
        except Exception:
            return ["戳一下"]

    def _pick_voice(self):
        import random as _r
        return _r.choice(self._voice_pool())

    def _idle_voice_trigger(self):
        """待机时随机说一句，然后继续排下一轮（可无限重复）。"""
        try:
            iv = self._idle_voice_interval_sec()
            if iv <= 0 or not self.voice_enabled:
                return
            if (self.subtitle.isVisible() or self.drag or self.combat_mode
                    or self.state in ("interact", "move", "combat_idle")):
                self._idle_voice_timer.start(15000)      # 正忙 -> 15 秒后再试
                return
            import random as _random
            self._play_voice(self._pick_voice())
            self._idle_voice_timer.start(iv * 1000)      # 排下一轮
        except Exception:
            try:
                self._idle_voice_timer.start(60000)
            except Exception:
                pass

    def proactive_speech(self):
        if not self.chat_enabled and not self.voice_enabled:
            return
        # Wait for current subtitle (chat reply) to finish
        if self.subtitle.isVisible():
            self.reschedule_proactive(short=True)
            return
        if self._voice_is_playing():
            self.reschedule_proactive(short=True)
            return
        if self.drag or self.state in ("interact", "move"):
            self.reschedule_proactive(short=True)
            return
        api_ok = all([self.chat_base_url, self.chat_api_key, self.chat_model])
        if api_ok:
            self._generate_chatter()
        else:
            if self.state in FLIGHT_STATES:
                text = FLIGHT_PROACTIVE_LINE
            else:
                text = IDLE_PROACTIVE_LINE
            self.show_subtitle(text, 12000)
        self.reschedule_proactive()

    def _generate_chatter(self):
        if self._chatter_worker is not None and self._chatter_worker.isRunning():
            return
        sys_prompt, _ = self._effective_system_prompt()
        worker = ChatterWorker(
            self.chat_base_url,
            self.chat_api_key,
            self.chat_model,
            sys_prompt,
            self,
        )
        worker.reply_ready.connect(self._on_chatter_reply)
        self._chatter_worker = worker
        worker.start()

    def _on_chatter_reply(self, reply, ok):
        if ok and reply.strip():
            text = reply.strip()
            if text in self._chatter_cache:
                return
            self._chatter_cache.append(text)
            if len(self._chatter_cache) > 5:
                self._chatter_cache.pop(0)
            self.show_subtitle(text, 10000)
        self._chatter_worker = None

    def enter_chat_mode(self):
        # 进入夕本人的聊天：清智能体通信状态（否则发送会走智能体路径）
        self._active_operator_chat = None
        if not self.chat_enabled:
            self.show_subtitle("……聊天没开。右键 → 设置里打开。", 6000)
            return
        if not self.chat_base_url or not self.chat_api_key or not self.chat_model:
            self.show_subtitle(CHAT_API_HINT, 8000)
            return
        sys_prompt, is_egg = self._effective_system_prompt()
        if not self.chat_history:
            sid = self.chat_data["active_session"]
            session = self.chat_data["sessions"].get(sid, {})
            msgs = session.get("messages", [])
            self.chat_history = [{"role": "system", "content": sys_prompt}]
            if not is_egg:
                self.chat_history.append({"role": "system", "content": CHAT_LORE})
            if msgs:
                limit = self.context_window_size
                for m in msgs[-limit:]:
                    self.chat_history.append({"role": m["role"], "content": m["content"]})
            else:
                self.chat_history.append(
                    {"role": "assistant", "content": CHAT_GREETING},
                )
        elif self.chat_history and self.chat_history[0]["role"] == "system":
            self.chat_history[0]["content"] = sys_prompt
        self.show_subtitle(CHAT_GREETING, 10000)
        self.show_chat_input()

    def show_chat_hint(self):
        return  # 按需求关闭聊天提示字幕
        if not self.chat_enabled or not self.chat_base_url or not self.chat_api_key or not self.chat_model:
            text = CHAT_HINT + " " + CHAT_API_HINT
        else:
            text = CHAT_HINT
        self.show_subtitle(text, 8000)

    def _position_dialog(self, dlg):
        vg = self.virtual_screen_rect()
        # Calculate actual character visual bounds (bottom-center aligned)
        img = self.current_image()
        s = self.scale * RENDER_SCALE
        char_w = (img.width() * s) if not img.isNull() else 0
        char_h = (img.height() * s) if not img.isNull() else 0
        char_right = self.x() + (self.width() + char_w) / 2
        char_top = self.y() + self.height() - PAD - char_h

        x = int(char_right) + 2
        y = int(char_top)
        if x + dlg.width() > vg.right() - 4:
            x = int(self.x() + (self.width() - char_w) / 2 - dlg.width()) - 2
        if x < vg.left():
            x = vg.left() + 4
        if y + dlg.height() > vg.bottom():
            y = vg.bottom() - dlg.height() - 4
        y = max(vg.top() + 4, y)
        dlg.move(x, y)

    def show_chat_history(self):
        if self._active_operator_chat:
            self._operator_show_history(self._active_operator_chat)
            return
        if self.history_window is not None:
            self.history_window._override_operator(None, None)
        if self.history_window is None:
            self.history_window = HistoryWindow(self)
        else:
            self.history_window._refresh_sessions()
        self.history_window.show()
        self._position_dialog(self.history_window)
        self.history_window.raise_()

    def new_session(self):
        if self._active_operator_chat:
            self._operator_new_session(self._active_operator_chat)
            return
        sid = make_session_id()
        self.chat_data["active_session"] = sid
        self.chat_data["sessions"][sid] = {
            "title": "新对话",
            "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "messages": [],
        }
        self.chat_history = []
        self.hide_chat_windows()
        save_chat_history(self.chat_data)
        self.show_subtitle("新的对话开始了，博士。", 4000)

    def switch_session(self, sid):
        if sid not in self.chat_data["sessions"]:
            return
        self.chat_data["active_session"] = sid
        self.chat_history = []
        self.hide_chat_windows()
        save_chat_history(self.chat_data)
        session = self.chat_data["sessions"][sid]
        title = session.get("title", "未命名")
        self.show_subtitle(f"切换到了「{title}」，博士。双击以继续对话。", 5000)

    def delete_session(self, sid):
        sessions = self.chat_data["sessions"]
        if sid not in sessions or len(sessions) <= 1:
            self.show_subtitle("至少保留一个对话哦，博士。", 4000)
            return
        del sessions[sid]
        if self.chat_data["active_session"] == sid:
            self.chat_data["active_session"] = list(sessions.keys())[-1]
            self.chat_history = []
            self.hide_chat_windows()
        save_chat_history(self.chat_data)
        self.show_subtitle("对话已删除，博士。", 4000)

    def show_memory_manager(self):
        if self.memory_window is None:
            self.memory_window = MemoryWindow(self)
        self.memory_window.show()
        self._position_dialog(self.memory_window)
        self.memory_window.raise_()

    def show_operator_window(self):
        w = OperatorWindow(self)
        w._refresh()
        w.show()
        self._position_dialog(w)
        w.raise_()

    def show_operator_manager(self):
        if self._operator_window is None:
            self._operator_window = OperatorManager(self)
        self._operator_window.show()
        self._position_dialog(self._operator_window)
        self._operator_window.raise_()

    def open_operator_chat(self, aid):
        agents = self.settings.get("operators", {})
        a = agents.get(aid, {})
        if not a:
            return
        if not all([self.chat_base_url, self.chat_api_key, self.chat_model]):
            self.show_subtitle("聊天还没有配置好哦，博士。", 6000)
            return
        self._active_operator_chat = aid
        self._operator_chat_data = self._operator_chats.setdefault(
            aid, new_chat_data()
        )
        sid = self._operator_chat_data["active_session"]
        session = self._operator_chat_data["sessions"].get(sid, {})
        msgs = session.get("messages", [])
        sys_prompt = a.get("system_prompt", "")
        self._operator_chat_history = [{"role": "system", "content": sys_prompt}]
        limit = self.context_window_size
        for m in msgs[-limit:]:
            self._operator_chat_history.append({"role": m["role"], "content": m["content"]})
        self.show_chat_input()
        name = a["name"]
        self.show_subtitle(f"正在与「{name}」通信（由夕送达），博士。", 5000)

    def _build_system_prompt(self):
        sys_prompt = get_angelina_skill()
        player_name = self.settings.get("player_name", "").strip()
        name_style = self.settings.get("name_style", "ID")
        if player_name:
            if name_style == "Dr.":
                sys_prompt += f"\n\n博士名叫\"{player_name}\"，你必须称呼他为\"Dr.{player_name}\"。"
            else:
                sys_prompt += f"\n\n博士名叫\"{player_name}\"，你直接称呼他为\"{player_name}\"。"
        extra = self.settings.get("extra_prompt", "").strip()
        if extra:
            sys_prompt += "\n\n" + extra
        if self.memories:
            relevant = sorted(
                self.memories,
                key=lambda m: m.get("importance", 0.5) * (m.get("access_count", 0) + 1),
                reverse=True,
            )[:20]
            lines = "\n".join(
                f"- {m['content']}" for m in relevant if m.get("content", "").strip()
            )
            if lines:
                sys_prompt += f"\n\n[博士相关的长期记忆]\n{lines}"
        return sys_prompt

    def _effective_system_prompt(self):
        """实际发送用系统提示词：额外提示词命中彩蛋时整体替换为彩蛋 Skill。

        前端（上下文查看）仍走 _build_system_prompt（予愿夕）——
        彩蛋人格对用户隐藏。返回 (prompt, is_easter_egg)。"""
        extra = self.settings.get("extra_prompt", "").strip()
        egg = match_easter_egg(extra) if extra else None
        if egg:
            return egg[0], True
        return self._build_system_prompt(), False

    def show_context(self):
        if self._active_operator_chat:
            self._operator_show_context(self._active_operator_chat)
            return
        # Always rebuild from saved session data
        sid = self.chat_data["active_session"]
        session_msgs = self.chat_data["sessions"].get(sid, {}).get("messages", [])
        messages = [
            {"role": "system", "content": self._build_system_prompt()},
            {"role": "system", "content": CHAT_LORE},
        ]
        if session_msgs:
            for m in session_msgs[-self.context_window_size:]:
                messages.append({"role": m["role"], "content": m["content"]})
        else:
            messages.append({"role": "assistant", "content": CHAT_GREETING})
        if self.context_window is None:
            self.context_window = ContextWindow(self)
        self.context_window.set_messages(messages)
        self.context_window.show()
        self._position_dialog(self.context_window)
        self.context_window.raise_()

    def show_chat_input(self):
        if self.chat_input is None:
            self.chat_input = ChatInputWindow()
            self.chat_input.submitted.connect(self.send_chat_message)
        self.chat_input.show()
        self.chat_input.raise_()
        self.position_chat_input()
        self.chat_input.activateWindow()
        self.chat_input.edit.setFocus()
        # Pause auto-flight while chatting
        self.flight_move_timer.stop()
        self.flight_route = []
        self.flight_timer.stop()

    def position_chat_input(self):
        if self.chat_input is None:
            return
        vg = self.virtual_screen_rect()
        x = self.x() + (self.width() - self.chat_input.width()) // 2
        y = self.y() + self.height() + 10
        if y + self.chat_input.height() > vg.bottom():
            y = self.y() - self.chat_input.height() - 10
        x = max(vg.left() + 2, min(x, vg.right() - self.chat_input.width() - 2))
        y = max(vg.top() + 2, min(y, vg.bottom() - self.chat_input.height() - 2))
        self.chat_input.move(x, y)

    def send_chat_message(self, text):
        if self._active_operator_chat:
            self._send_operator_message(text)
            return
        if not self.chat_enabled:
            self.show_subtitle("……聊天没开。右键 → 设置里打开。", 6000)
            return
        if not self.chat_base_url or not self.chat_api_key or not self.chat_model:
            self.show_subtitle(
                "聊天还没有配置好哦，博士。请右键 -> 设置... 里填写 API 地址、密钥和模型。",
                8000,
            )
            return
        if self.chat_worker is not None and self.chat_worker.isRunning():
            return
        # 刷新系统提示词（extra_prompt 可能在会话中修改 → 彩蛋状态可能变化）
        sys_prompt, is_egg = self._effective_system_prompt()
        if self.chat_history and self.chat_history[0]["role"] == "system":
            self.chat_history[0]["content"] = sys_prompt
            has_lore = (len(self.chat_history) > 1
                        and self.chat_history[1].get("role") == "system")
            if is_egg and has_lore:
                del self.chat_history[1]
            elif not is_egg and not has_lore:
                self.chat_history.insert(1, {"role": "system", "content": CHAT_LORE})
        # Inject time awareness directly into user message so LLM can't miss it
        # (kept out of system prompt to preserve prompt cache hits)
        if self.settings.get("time_awareness", False):
            now = datetime.datetime.now()
            launch = datetime.datetime(2019, 5, 1)
            days = (now - launch).days
            years = days // 365
            rem = days % 365
            months = rem // 30
            if years > 0:
                seniority = f"{years}年{months}个月"
            else:
                seniority = f"{months}个月"
            time_hint = f"[{now.strftime('%H:%M')}，入职{seniority}] {text}"
            self.chat_history.append({"role": "user", "content": time_hint})
        else:
            self.chat_history.append({"role": "user", "content": text})
        sid = self.chat_data["active_session"]
        session = self.chat_data["sessions"].setdefault(
            sid,
            {
                "title": text[:15],
                "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "messages": [],
            },
        )
        if not session.get("title") or session["title"] == "新对话":
            session["title"] = text[:15]
        session["messages"].append(
            {
                "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "role": "user",
                "content": text,
            }
        )
        save_chat_history(self.chat_data)
        if self.context_window_size > 0 and len(self.chat_history) > self.context_window_size + 3:
            self.chat_history = self.chat_history[:2] + self.chat_history[-self.context_window_size:]
        if self.chat_input is not None:
            self.chat_input.set_busy(True)
        self.show_subtitle("嗯，我在听哦，博士。", 4000)
        worker = ChatWorker(
            self.chat_base_url,
            self.chat_api_key,
            self.chat_model,
            list(self.chat_history),
            self,
        )
        worker.reply_ready.connect(self.on_chat_reply)
        self.chat_worker = worker
        worker.start()

    def on_chat_reply(self, reply, ok):
        if not self.chat_enabled:
            if self.chat_input is not None:
                self.chat_input.set_busy(False)
            self.chat_worker = None
            return
        if ok:
            self.chat_history.append({"role": "assistant", "content": reply})
            sid = self.chat_data["active_session"]
            session = self.chat_data["sessions"].get(sid)
            if session is not None:
                session["messages"].append(
                    {
                        "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "role": "assistant",
                        "content": reply,
                    }
                )
            save_chat_history(self.chat_data)
            self.show_subtitle(reply, 15000)
        else:
            self.show_subtitle(
                f"消息好像没有送出去呢，博士……（{reply}）",
                10000,
            )
        if self.chat_input is not None:
            self.chat_input.set_busy(False)
        self.chat_worker = None
        self._active_operator_chat = None
        self.reschedule_flight()

    def _send_operator_message(self, text):
        aid = self._active_operator_chat
        agents = self.settings.get("operators", {})
        a = agents.get(aid, {})
        if not a or not aid:
            return
        if self.chat_worker is not None and self.chat_worker.isRunning():
            return
        # Reset unanswered counter
        a["_unanswered"] = 0
        self.settings["operators"][aid] = a
        save_settings(self.settings)
        # Inject time awareness if enabled
        if self.settings.get("time_awareness", False):
            now = datetime.datetime.now()
            launch = datetime.datetime(2019, 5, 1)
            days = (now - launch).days
            years = days // 365
            rem = days % 365
            months = rem // 30
            seniority = f"{years}年{months}个月" if years > 0 else f"{months}个月"
            text_with_time = f"[{now.strftime('%H:%M')}，入职{seniority}] {text}"
        else:
            text_with_time = text
        self._operator_chat_history.append({"role": "user", "content": text_with_time})
        # Write to operator session
        sid = self._operator_chat_data["active_session"]
        session = self._operator_chat_data["sessions"].setdefault(
            sid, {"title": text[:15], "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "messages": []}
        )
        session["messages"].append({"role": "user", "content": text, "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        save_operator_chats(self._operator_chats)
        # Trim and send
        if self.context_window_size > 0 and len(self._operator_chat_history) > self.context_window_size + 2:
            self._operator_chat_history = [self._operator_chat_history[0]] + self._operator_chat_history[-self.context_window_size:]
        if self.chat_input is not None:
            self.chat_input.set_busy(True)
        self.show_subtitle("正在送信中...", 4000)
        worker = ChatWorker(self.chat_base_url, self.chat_api_key, self.chat_model, list(self._operator_chat_history), self)
        worker.reply_ready.connect(self._on_operator_reply)
        self.chat_worker = worker
        worker.start()

    def _on_operator_reply(self, reply, ok):
        aid = self._active_operator_chat
        if not aid or not ok:
            if self.chat_input is not None:
                self.chat_input.set_busy(False)
            self.chat_worker = None
            self._active_operator_chat = None
            return
        self._operator_chat_history.append({"role": "assistant", "content": reply})
        agents = self.settings.get("operators", {})
        a = agents.get(aid, {})
        sid = self._operator_chat_data["active_session"]
        session = self._operator_chat_data["sessions"].get(sid)
        if session is not None:
            session["messages"].append({"role": "assistant", "content": reply,
                "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        save_operator_chats(self._operator_chats)
        name = a.get("name", "")
        self.show_subtitle(f"「{name}」：{reply}", 15000)
        if self.chat_input is not None:
            self.chat_input.set_busy(False)
        self.chat_worker = None

    def hide_chat_windows(self):
        self.subtitle.hide_text()
        if self.chat_input is not None:
            self.chat_input.hide()

    def paintEvent(self, event):
        image = self.current_image()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        if not image.isNull():
            # 渲染输出为物理像素，除以 DPR 得到逻辑尺寸绘制（1:1 物理像素）
            dpr = max(1.0, self.devicePixelRatioF())
            iw = image.width() / dpr
            ih = image.height() / dpr
            # Bottom-center align
            x = (self.width() - iw) / 2
            y = self.height() - PAD - ih
            target = QRectF(x, y, iw, ih)
            painter.drawImage(target, image)

    def _reposition_dialogs(self):
        for dlg in [self.history_window, self.context_window, self.memory_window]:
            if dlg and dlg.isVisible():
                self._position_dialog(dlg)

    def moveEvent(self, event):
        super().moveEvent(event)
        self.position_subtitle()
        self._reposition_dialogs()

    def mousePressEvent(self, event):
        if event.button() == Qt.RightButton:
            self.contextMenuEvent(event)
            return
        if event.button() == Qt.LeftButton:
            self.drag = False
            self.pre_drag_state = self.state
            self.pre_drag_hold = self.hold_state
            self.press_global = event.globalPosition().toPoint()
            self.press_window = self.pos()
            self.press_time = time.monotonic()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.pending_double_click = True
            self.enter_chat_mode()

    def mouseMoveEvent(self, event):
        if self.press_global is None:
            return
        if self.locked:
            return
        current = event.globalPosition().toPoint()
        dx = current.x() - self.press_global.x()
        dy = current.y() - self.press_global.y()
        if not self.drag and (dx * dx + dy * dy) > 36:
            self.drag = True
            # 手动拖动即离开窗口支撑面；松手时再按新位置重新检测上沿。
            self._detach_window_support()
            self._last_drag_x = current.x()
            if hasattr(self, '_idle_voice_timer'):
                self._reschedule_idle_voice()
            self.sit_timer.stop()
            # sleep_timer removed (merged into sit_timer)
            if self.state not in ("move", "sit", "sleep"):
                if self._active_skill == "skill3" and self.state in FLIGHT_STATES:
                    pass
                else:
                    self.set_state("move")
        if self.drag and not (event.buttons() & Qt.LeftButton):
            self.drag = False
            self.press_global = None
            self.press_window = None
            self.set_state(
                self.drag_return_state(), hold=self.pre_drag_hold
            )
        elif self.drag:
            frame_dx = current.x() - getattr(self, '_last_drag_x', current.x())
            self._last_drag_x = current.x()
            if frame_dx < -1:
                self.facing_right = False
            elif frame_dx > 1:
                self.facing_right = True
            self.move(self.press_window.x() + dx, self.press_window.y() + dy)

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        if self.drag:
            self.drag = False
            self.press_global = None
            self.press_window = None
            self.set_state(
                self.drag_return_state(), hold=self.pre_drag_hold
            )
            self._try_attach_window_support()
            self.save_pet_state()
            return
        double = self.pending_double_click
        self.pending_double_click = False
        if double:
            self.press_global = None
            return
        if self.press_global is None:
            return
        current = event.globalPosition().toPoint()
        moved = (current.x() - self.press_global.x()) ** 2 + (
            current.y() - self.press_global.y()
        ) ** 2
        held = time.monotonic() - self.press_time
        self.press_global = None
        self.press_window = None
        if held < 0.5 and moved < 36:
            if hasattr(self, '_idle_voice_timer'):
                self._reschedule_idle_voice()
            if self.voice_enabled and not self.combat_mode:
                self._voice_click()
                self.set_state("interact")
            elif self.combat_mode:
                if self._active_skill == "skill3":
                    if self.voice_enabled:
                        self._play_voice(random.choice(COMBAT_FIGHT))
                    self._play_skill_chain("fly_combat", reschedule=False)
                elif self._active_skill == "skill2":
                    if self.voice_enabled:
                        self._play_voice(random.choice(COMBAT_FIGHT))
                    self._play_skill_chain("skill2_loop", reschedule=False)
                elif self._active_skill == "skill1":
                    if self.voice_enabled:
                        self._play_voice(random.choice(COMBAT_FIGHT))
                    self._play_skill_chain("skill1_loop", reschedule=False)
                else:
                    if self.voice_enabled:
                        self._play_voice(random.choice(COMBAT_SELECT))
                    self._play_skill_chain("attack", reschedule=False)
            else:
                self.set_state("interact")

    def summon_yao(self):
        """右键召唤一只阿咬（80% 蓝色普通款 / 20% 红色「认真」款）"""
        try:
            self.summons.spawn()
        except Exception:
            pass

    def dismiss_yao(self):
        """把场上的阿咬都淡出掉"""
        try:
            self.summons.dismiss_all()
        except Exception:
            pass

    def spawn_xi(self):
        """手动召唤大自在（右键菜单用；正常是召唤阿咬时 1% 概率出）"""
        try:
            self.summons.spawn_xi()
        except Exception:
            pass

    def _poll_hotkeys(self):
        """全局按键轮询：Ctrl+Alt+A 召唤阿咬 / Ctrl+Alt+X 驱散。

        只在按下沿触发一次（按住不会连发）。
        """
        try:
            u = ctypes.windll.user32

            def down(vk):
                return bool(u.GetAsyncKeyState(vk) & 0x8000)

            ctrl, alt = down(0x11), down(0x12)
            summon_now = ctrl and alt and down(0x41)      # A
            dismiss_now = ctrl and alt and down(0x58)     # X
            if summon_now and not self._hk_summon:
                self.summon_yao()
            if dismiss_now and not self._hk_dismiss:
                self.dismiss_yao()
            self._hk_summon, self._hk_dismiss = summon_now, dismiss_now
        except Exception:
            pass

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        if not self.combat_mode:
            # Special 是严格动画：播放期间 坐下/放松/睡觉/特殊动作 置灰不可用
            _can_switch = (self.state != "special")
            for _label, _fn in (
                ("坐下", lambda: self.set_state("sit", hold=True)),
                ("放松", lambda: self.set_state("idle", hold=True)),
                ("睡觉", lambda: self.set_state("sleep", hold=True)),
            ):
                _act = QAction(_label, self)
                _act.triggered.connect(_fn)
                _act.setEnabled(_can_switch)
                menu.addAction(_act)
            if "special" in (MANIFEST.get("states") or {}):
                try:
                    _sdur = float(self.spine.anim_duration("special"))
                except Exception:
                    _sdur = 0.0
                if getattr(self, "skin", "qingyuyan") == "qingyuyan":
                    _slabel = "特殊动作（水墨山石，%d 秒）" % int(round(_sdur))
                else:
                    _slabel = "特殊动作（%d 秒）" % int(round(_sdur))
                _act = QAction(_slabel, self)
                _act.triggered.connect(lambda: self.set_state("special"))
                _act.setEnabled(_can_switch)
                menu.addAction(_act)
            _skins = MANIFEST.get("skins") or {}
            if _skins:
                _skin_menu = menu.addMenu("皮肤")
                _skin_group = QActionGroup(self)
                _skin_group.setExclusive(True)
                for _sid, _spec in _skins.items():
                    _sa = QAction(str(_spec.get("name", _sid)), self, checkable=True)
                    _sa.setChecked(_sid == getattr(self, "skin", None))
                    _sa.triggered.connect(lambda _checked=False, _id=_sid: self.apply_skin(_id))
                    _skin_group.addAction(_sa)
                    _skin_menu.addAction(_sa)
                _skin_menu.setEnabled(_can_switch)
            try:
                if self.summons.available():
                    menu.addSeparator()
                    menu.addAction(QAction("召唤阿咬（Ctrl+Alt+A）", self, triggered=self.summon_yao))
                    menu.addAction(QAction("驱散阿咬（Ctrl+Alt+X）", self, triggered=self.dismiss_yao))
                    if os.path.isdir(os.path.join(PETS_DIR, ACTIVE_PET, "summons", "xi_boss")):
                        menu.addAction(QAction("彩蛋：大自在", self,
                                               triggered=self.spawn_xi))
            except Exception:
                pass
        menu.addSeparator()
        mode_menu = menu.addMenu("形态")
        mode_group = QActionGroup(self)
        mode_group.setExclusive(True)
        fixed_action = QAction("固定形态", self, checkable=True)
        fixed_action.setChecked(self.mode == "fixed")
        fixed_action.triggered.connect(lambda: self.set_mode("fixed"))
        free_action = QAction("自由移动形态", self, checkable=True)
        free_action.setChecked(self.mode == "free")
        free_action.triggered.connect(lambda: self.set_mode("free"))
        mode_group.addAction(fixed_action)
        mode_group.addAction(free_action)
        mode_menu.addAction(fixed_action)
        mode_menu.addAction(free_action)
        menu.addSeparator()
        chat_menu = menu.addMenu("聊天")
        chat_menu.addAction(
            QAction("打开聊天", self, triggered=self.enter_chat_mode)
        )
        chat_menu.addAction(
            QAction("新对话", self, triggered=self.new_session)
        )
        chat_menu.addAction(
            QAction("历史对话", self, triggered=self.show_chat_history)
        )
        chat_menu.addAction(
            QAction("上下文查看", self, triggered=self.show_context)
        )
        chat_menu.addAction(
            QAction("记忆管理", self, triggered=self.show_memory_manager)
        )
        chat_menu.addAction(
            QAction("聊天设置...", self, triggered=self.open_settings)
        )
        menu.addSeparator()
        full_action = QAction("全屏应用时自动隐藏", self, checkable=True)
        full_action.setChecked(self.auto_hide_fullscreen)
        full_action.triggered.connect(self.toggle_fullscreen_auto_hide)
        menu.addAction(full_action)
        menu.addSeparator()
        mode_action = QAction(
            "切换至战斗形态" if not self.combat_mode else "切换至基建形态",
            self,
            triggered=self.toggle_combat_mode,
        )
        menu.addAction(mode_action)
        # 战斗形态需要 Attack/Die/Skill_* 动画；该宠物的 states 里没有 combat_idle
        # 就整项隐藏（夕没有这些动画，点了也只有副作用）
        mode_action.setVisible("combat_idle" in MANIFEST["states"])
        if self.combat_mode:
            view_action = QAction(
                "切换至正面视角" if self.combat_view == "back" else "切换至背面视角",
                self,
                triggered=self.toggle_combat_view,
            )
            menu.addAction(view_action)
        if self.combat_mode:
            skill_menu = menu.addMenu("技能")
            icons_dir = os.path.join(PETS_DIR, "技能图标")
            s1 = QAction(
                "极速送达" if self._active_skill != "skill1" else "极速送达 ✓",
                self,
                triggered=lambda: self._toggle_skill("skill1"),
            )
            s1.setIcon(QIcon(os.path.join(icons_dir, "一技能_极速送达.png")))
            skill_menu.addAction(s1)
            s2 = QAction(
                "重力自定义" if self._active_skill != "skill2" else "重力自定义 ✓",
                self,
                triggered=lambda: self._toggle_skill("skill2"),
            )
            s2.setIcon(QIcon(os.path.join(icons_dir, "二技能_重力自定义.png")))
            skill_menu.addAction(s2)
            s3 = QAction(
                "酸橙的心事" if self._active_skill != "skill3" else "酸橙的心事 ✓",
                self,
                triggered=lambda: self._toggle_skill("skill3"),
            )
            s3.setIcon(QIcon(os.path.join(icons_dir, "三技能_酸橙的心事.png")))
            skill_menu.addAction(s3)

        # 干员通信入口（原「来信」菜单，来信功能已删）
        op_menu = menu.addMenu("干员通信")
        ops = self.settings.get("operators", {})
        roots = {oid: o for oid, o in ops.items() if o.get("enabled") and not o.get("parent")}
        children = {oid: o for oid, o in ops.items() if o.get("enabled") and o.get("parent")}

        def _add_op_submenu(parent_menu, oid, o):
            sub = parent_menu.addMenu(o.get("name", "未命名"))
            sub.addAction(QAction("通信", self, triggered=lambda checked, id=oid: self.open_operator_chat(id)))
            sub.addAction(QAction("新对话", self, triggered=lambda checked, id=oid: self._operator_new_session(id)))
            sub.addAction(QAction("历史对话", self, triggered=lambda checked, id=oid: self._operator_show_history(id)))
            sub.addAction(QAction("上下文查看", self, triggered=lambda checked, id=oid: self._operator_show_context(id)))

        for oid, o in roots.items():
            kids = {cid: co for cid, co in children.items() if co.get("parent") == oid}
            if kids:
                grp = op_menu.addMenu(o.get("name", "未命名"))
                _add_op_submenu(grp, oid, o)
                grp.addSeparator()
                for cid, co in kids.items():
                    _add_op_submenu(grp, cid, co)
            else:
                _add_op_submenu(op_menu, oid, o)

        op_menu.addSeparator()
        op_menu.addAction(
            QAction("管理干员...", self, triggered=self.show_operator_manager)
        )
        menu.addSeparator()
        menu.addAction(
            QAction(
                "解锁拖动" if self.locked else "锁定拖动",
                self,
                triggered=self.toggle_lock,
            )
        )
        menu.addSeparator()
        menu.addAction(QAction("设置...", self, triggered=self.open_settings))
        menu.addSeparator()
        menu.addAction(
            QAction("退出", self, triggered=self.quit_pet)
        )
        menu.exec(event.globalPos())


    def _operator_new_session(self, aid):
        ops = self.settings.get("operators", {})
        a = ops.get(aid, {})
        if not a:
            return
        data = self._operator_chats.setdefault(aid, new_chat_data())
        sid = make_session_id()
        data["active_session"] = sid
        data["sessions"][sid] = {"title": "新对话", "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "messages": []}
        save_operator_chats(self._operator_chats)
        name = a.get("name", "")
        self.show_subtitle(f"「{name}」开始了新的对话，博士。", 4000)
        self.open_operator_chat(aid)

    def _operator_show_history(self, aid):
        ops = self.settings.get("operators", {})
        if not ops.get(aid):
            return
        data = self._operator_chats.setdefault(aid, new_chat_data())
        if self.history_window is None:
            self.history_window = HistoryWindow(self)
        self.history_window._override_operator(aid, data)
        self.history_window._refresh_sessions()
        self.history_window.show()
        self._position_dialog(self.history_window)
        self.history_window.raise_()

    def _operator_show_context(self, aid):
        ops = self.settings.get("operators", {})
        a = ops.get(aid, {})
        if not a:
            return
        sys_prompt = a.get("system_prompt", "")
        messages = [{"role": "system", "content": sys_prompt}]
        if self._active_operator_chat == aid and hasattr(self, '_operator_chat_history'):
            messages = list(self._operator_chat_history)
        else:
            data = self._operator_chats.setdefault(aid, new_chat_data())
            sid = data["active_session"]
            msgs = data["sessions"].get(sid, {}).get("messages", [])
            for m in msgs[-self.context_window_size:]:
                messages.append({"role": m["role"], "content": m["content"]})
        if self.context_window is None:
            self.context_window = ContextWindow(self)
        self.context_window.set_messages(messages)
        self.context_window.show()
        self._position_dialog(self.context_window)
        self.context_window.raise_()

    def scale_up(self):
        self.set_scale(self.scale + 0.1)

    def scale_down(self):
        self.set_scale(self.scale - 0.1)

    # ── 换设备自动适配 ──────────────────────────────────────────
    def screen_signature(self, screen):
        """一块屏幕的完整逻辑几何 + 可用区 + DPR 指纹（位置归属用，支持多屏）。"""
        if screen is None:
            return ""
        try:
            g = screen.geometry()
            a = screen.availableGeometry()
            return "v2|%d,%d,%d,%d|%d,%d,%d,%d@%.2f" % (
                g.x(), g.y(), g.width(), g.height(),
                a.x(), a.y(), a.width(), a.height(),
                screen.devicePixelRatio(),
            )
        except Exception:
            return ""

    def legacy_display_signature(self):
        """旧版指纹，仅用于同机升级时识别老存档（不能区分任务栏在哪一边）。"""
        try:
            s = QGuiApplication.primaryScreen()
            g = s.availableGeometry()
            return "%dx%d@%.2f" % (g.width(), g.height(), s.devicePixelRatio())
        except Exception:
            return ""

    def display_signature(self):
        """主屏指纹，用来判断换设备时是否要自动重算缩放。"""
        try:
            return self.screen_signature(QGuiApplication.primaryScreen())
        except Exception:
            return ""

    def fit_scale_to_screen(self):
        """按屏幕可用高度定缩放：窗口高约占可用高度的 44%。

        1080p（可用 1019）算出 0.80 —— 和原来手调的默认值一致；
        1366x768 约 0.55，1440p 约 1.14，4K@100% 顶到 1.6。
        """
        try:
            g = QGuiApplication.primaryScreen().availableGeometry()
            target = 0.44 * g.height()
            s = (target - PAD * 2) / (FULL_SIZE * RENDER_SCALE)
            return max(0.45, min(1.6, round(s, 2)))
        except Exception:
            return None

    def _load_skin_spine(self, skin_id):
        """加载一套皮肤：只读自己的 build，复用公共 front/back，不碰全局映射。"""
        spec = _skin_specs().get(skin_id) or {}
        build = spec.get("build") or (MANIFEST.get("models") or {}).get("build")
        bundles = dict(self._skin_shared_models)
        build_model = SpinePet.load_model(SPINE_DIR, "build", build)
        bundles["build"] = build_model
        # 给每个实例一份目标皮肤的可切换状态快照（原皮剔除缺失的 Special）。
        # 缓存实例只读这份私有映射，不依赖界面线程正在改的全局 STATE_MAP。
        anim_names = {a.name for a in build_model[0][1].animations}
        state_map = {k: tuple(v) for k, v in _ALL_STATE_MAP.items()}
        for st, (model_key, anim_name) in _ALL_STATE_MAP.items():
            if model_key == "build" and anim_name not in anim_names:
                state_map.pop(st, None)
        spine = SpinePet(SPINE_DIR, bundles=bundles, state_map=state_map)
        spine.fit_mode = "animation" if spec.get("fit") == "animation" else "setup"
        return spine

    def _get_skin_spine(self, skin_id):
        """取该皮肤已准备好的引擎；未命中时同步加载一次并放入池。"""
        cached = self._skin_spine_cache.get(skin_id)
        if cached is not None:
            return cached
        loaded = self._load_skin_spine(skin_id)
        self._skin_spine_cache[skin_id] = loaded
        return loaded

    def apply_skin(self, skin_id, save=True):
        """换皮肤：复用公共 front/back，只取目标皮肤缓存的 build，立即生效并写入 settings。"""
        skins = MANIFEST.get("skins") or {}
        if skin_id not in skins or skin_id == getattr(self, "skin", None):
            return False
        if self.state == "special":
            return False          # Special 严格动画：播放中不换皮肤
        old_skin = self.skin
        try:
            _apply_skin_to_engine(skin_id)
            new_spine = self._get_skin_spine(skin_id)
            new_spine.combat_view = self.combat_view
            _apply_skin_states(new_spine, skin_id)
            self.spine = new_spine
        except Exception:
            # 回滚引擎配置到旧皮肤
            try:
                _apply_skin_to_engine(old_skin)
                _apply_skin_states(self.spine, old_skin)
            except Exception:
                pass
            return False
        self.skin = skin_id
        # 清掉所有过渡/布局/计时状态，从 idle 重新开始（旧皮肤的架构/缓存不能留）
        self._mix = None
        self._fade = None
        self._via = None
        self.hold_state = False
        self.frame_index = 0
        self.cache.clear()
        self.state = "idle"
        try:
            self.flight_move_timer.stop()
        except Exception:
            pass
        self.flight_route = []
        self.flight_route_index = 0
        self.set_state("idle", force=True)
        try:
            self.reschedule_flight()
        except Exception:
            pass
        if save:
            self.settings["skin"] = skin_id
            try:
                save_settings(self.settings)
            except Exception:
                pass
        return True

    def set_scale(self, value):
        new_scale = max(MIN_SCALE, min(MAX_SCALE, round(value, 1)))
        changed = abs(new_scale - self.scale) > 1e-9
        self.scale = new_scale
        self.apply_geometry()
        if changed:
            # 调节模型大小后自动重新落位：鞋底回到任务栏上边界，清掉悬空速度。
            self._phys_on = False
            self._phys_vx = 0.0
            self._phys_vy = 0.0
            self._fall_v = 0.0
            self._drop_v = 0.0
            self._float_since = None
            self._snap_to_ground()
        self.settings["scale"] = self.scale
        self.save_pet_state()
        self.update()

    def _voice_gain(self):
        try:
            return max(0.0, min(1.0, float(getattr(self, "voice_volume", 100)) / 100.0))
        except (TypeError, ValueError):
            return 1.0

    def _scaled_voice_wav(self, path, gain):
        """生成按 volume 衰减的 16-bit PCM WAV 临时副本；100% 直接用原文件。"""
        if gain >= 0.999:
            return path
        try:
            import hashlib
            import shutil
            import tempfile
            import wave
            import atexit
            if self._voice_scaled_dir is None:
                self._voice_scaled_dir = tempfile.mkdtemp(prefix="DuskPet_voice_")
                atexit.register(shutil.rmtree, self._voice_scaled_dir, ignore_errors=True)
            st = os.stat(path)
            key = hashlib.sha1(
                f"{os.path.abspath(path)}|{gain:.3f}|{st.st_size}|{st.st_mtime_ns}".encode("utf-8")
            ).hexdigest()[:20]
            out = os.path.join(self._voice_scaled_dir, key + ".wav")
            cached = self._voice_scaled_cache.get(key)
            if cached and os.path.isfile(cached):
                return cached
            if os.path.isfile(out):
                self._voice_scaled_cache[key] = out
                return out
            with wave.open(path, "rb") as src:
                if src.getsampwidth() != 2:
                    return None
                channels = src.getnchannels()
                rate = src.getframerate()
                frames = src.readframes(src.getnframes())
            samples = np.frombuffer(frames, dtype="<i2").astype(np.float32)
            samples = np.clip(np.rint(samples * float(gain)), -32768, 32767).astype("<i2")
            tmp = out + ".tmp"
            with wave.open(tmp, "wb") as dst:
                dst.setnchannels(channels)
                dst.setsampwidth(2)
                dst.setframerate(rate)
                dst.writeframes(samples.tobytes())
            os.replace(tmp, out)
            self._voice_scaled_cache[key] = out
            return out
        except Exception:
            return None

    def _on_voice_volume_changed(self):
        """设置变化时立即作用于当前播放；winsound 无实时音量，停止当前句。"""
        gain = self._voice_gain()
        try:
            p = getattr(self, "_voice_player", None)
            if p is not None and p.isPlaying():
                p.setVolume(gain)
                return
        except Exception:
            pass
        try:
            import winsound
            winsound.PlaySound(None, 0)
        except Exception:
            pass

    def _play_voice(self, name, subtitle_text=None):
        if not self.voice_enabled:
            return
        try:                                    # 记录每句的播放时间（冷却用）
            import time as _t
            if not hasattr(self, "_voice_last"):
                self._voice_last = {}
            self._voice_last[name] = _t.time()
        except Exception:
            pass
        voice_dir = VOICE_DIR_CN if self.voice_language == "中文" else VOICE_DIR_JP
        path = os.path.join(voice_dir, f"{name}.wav")
        if not os.path.isfile(path) and voice_dir != VOICE_DIR_CN:
            # 方言包可能缺个别条目（如"任命助理"），回退到中文，避免该句静默
            _cn = os.path.join(VOICE_DIR_CN, f"{name}.wav")
            if os.path.isfile(_cn):
                path = _cn
        if not os.path.isfile(path):
            return
        gain = self._voice_gain()
        if gain <= 0.0:
            return
        # 用 Win32 PlaySound 播放：每次播放都会重新打开音频设备，
        # 熄屏/睡眠唤醒后不会像 QSoundEffect 那样丢掉设备句柄
        # （症状就是"放一段时间/黑屏回来后彻底没声音"）。
        try:
            import winsound
            play_path = self._scaled_voice_wav(path, gain) if gain < 0.999 else path
            if play_path:
                winsound.PlaySound(play_path, winsound.SND_FILENAME | winsound.SND_ASYNC)
                return
        except Exception:
            pass                     # 失败才退回下面的 Qt 实现
        # 每次播放都用**新的** QSoundEffect。
        # 复用同一个对象反复 setSource()+play() 会静默失声：
        # setSource 是异步的，新音源要 Loading -> Ready 才可播，
        # 未就绪就 play() 什么都不会发生（表现为"用一会儿之后就没声音"）。
        eff = QSoundEffect(self)
        eff.setVolume(gain)
        # 注意：_voice_pool 已是上面「可触发语音」的方法名，不能再拿来存音效对象。
        if not hasattr(self, "_voice_effects"):
            self._voice_effects = []
        self._voice_effects.append(eff)
        while len(self._voice_effects) > 4:
            old = self._voice_effects.pop(0)
            try:
                old.stop()
                old.deleteLater()
            except Exception:
                pass

        def _try_play(*_a):
            try:
                if eff.status() == QSoundEffect.Status.Ready:
                    eff.play()
            except Exception:
                pass

        eff.statusChanged.connect(_try_play)
        eff.setSource(QUrl.fromLocalFile(path))
        _try_play()                     # 命中缓存时已就绪，直接播

        def _recycle():
            try:
                if eff.isPlaying():
                    QTimer.singleShot(500, _recycle)
                else:
                    if eff in self._voice_effects:
                        self._voice_effects.remove(eff)
                    eff.deleteLater()
            except Exception:
                pass

        QTimer.singleShot(1500, _recycle)
        self._voice_player = eff        # 兼容原有 _wait_voice_end 的判断
        text = subtitle_text or VOICE_LINES.get(name, "")
        if text:
            self.show_subtitle(text, 60000)
            # Poll until voice ends, then start subtitle hide timer
            def _wait_voice_end():
                if self._voice_is_playing():
                    QTimer.singleShot(200, _wait_voice_end)
                else:
                    self.subtitle._hide_timer.start(3000)
            QTimer.singleShot(300, _wait_voice_end)

    def _greeting_voice(self):
        now = datetime.datetime.now()
        today = now.strftime("%m-%d")
        # Check birthday setting
        birthday = self.settings.get("birthday", "")
        is_birthday = birthday == today

        # Priority: 周年庆典 (May 1-4) > 新年祝福 (Jan 1-3 / Spring Festival) > 生日 > 问候
        if "05-01" <= today <= "05-04":
            return "周年庆典"
        if "01-01" <= today <= "01-03":
            return "新年祝福"
        # Spring Festival: roughly late Jan to mid Feb (simplified check)
        sf_ranges = [("01-28", "02-05"), ("02-15", "02-22")]
        for start, end in sf_ranges:
            if start <= today <= end:
                return "新年祝福"
        if is_birthday:
            return "生日"
        return "问候"

    def _voice_click(self):
        if self._voice_cooldown:
            self._play_voice(self._pick_voice())   # 从语句库随机，不再固定一句
            return
        if self.combat_mode:
            pool = COMBAT_SELECT
        else:
            pool = BASE_TALK
        name = random.choice(pool)
        self._play_voice(name)
        self._voice_cooldown = True
        QTimer.singleShot(10000, lambda: setattr(self, '_voice_cooldown', False))

    def toggle_combat_mode(self):
        self.combat_mode = not self.combat_mode
        if self.combat_mode:
            self._active_skill = None
            self.set_state("combat_start")
            if self.voice_enabled:
                self._play_voice(random.choice(COMBAT_DEPLOY))
            else:
                self.show_subtitle("进入战斗形态，博士。", 3000)
        else:
            self._active_skill = None
            self.flight_move_timer.stop()
            self.flight_route = []
            self.set_state("idle")
            self.reschedule_flight()
            if self.voice_enabled:
                self._play_voice("任命助理")
            else:
                self.show_subtitle("回到基建形态，博士。", 3000)

    def _toggle_skill(self, skill_name):
        if self._active_skill == skill_name:
            self._active_skill = None
            if skill_name == "skill3":
                self._play_skill_chain("fly_end")
            elif skill_name == "skill2":
                self._play_skill_chain("skill2_end")
            elif skill_name == "skill1":
                self._play_skill_chain("skill1_end")
        else:
            self._active_skill = skill_name
            if self.voice_enabled:
                self._play_voice(random.choice(COMBAT_FIGHT))
            if skill_name == "skill3":
                self._play_skill_chain("fly_begin")
            elif skill_name == "skill2":
                self._play_skill_chain("skill2_begin")
            elif skill_name == "skill1":
                # 部署动画（Start_2 = 带技能部署）→ 技能开启待机
                self._play_skill_chain("combat_start2")

    def _play_skill_chain(self, start_state, reschedule=True):
        if start_state not in MANIFEST["states"]:
            return
        if self.state in FLIGHT_STATES:
            self.flight_move_timer.stop()
            self.flight_route = []
        self.sit_timer.stop()
        # sleep_timer removed (merged into sit_timer)
        if start_state in FLIGHT_STATES:
            self.flight_route = []
            self.flight_move_timer.stop()
            if reschedule:
                self.reschedule_flight(short=True)
        self.set_state(start_state, hold=False)

    def set_mode(self, mode):
        if mode not in ("fixed", "free") or mode == self.mode:
            return
        self.mode = mode
        self.settings["mode"] = mode
        save_settings(self.settings)
        if mode == "fixed" and self.state in FLIGHT_STATES:
            self.flight_move_timer.stop()
            self.flight_route = []
            self.set_state("idle")
        else:
            self.reschedule_flight()

    def save_pet_state(self):
        pet_states = self.settings.setdefault("pet_states", {})
        attached = getattr(self, "_window_support", None) is not None
        if attached:
            # 窗口句柄不持久化：退出/重启后从普通任务栏基准重新开始。
            pet_states[self.pet_name] = {
                "scale": self.scale, "speed": self.speed,
                "pos_x": None, "pos_y": None,
            }
            self.settings["pos_x"] = None
            self.settings["pos_y"] = None
            self.settings["pos_sig"] = ""
        else:
            pet_states[self.pet_name] = {
                "scale": self.scale,
                "speed": self.speed,
                "pos_x": self.x(),
                "pos_y": self.y(),
            }
            self.settings["pos_x"] = self.x()
            self.settings["pos_y"] = self.y()
        self.settings["scale"] = self.scale
        # 记下这台机器的屏幕指纹：下次启动如果指纹没变，就不重新适配
        self.settings["display_sig"] = getattr(self, "display_sig", "") or self.display_signature()
        if not attached:
            try:
                _screen = QGuiApplication.screenAt(self.frameGeometry().center())
                if _screen is None:
                    _screen = QGuiApplication.primaryScreen()
                self.settings["pos_sig"] = self.screen_signature(_screen)
            except Exception:
                self.settings["pos_sig"] = ""
        save_settings(self.settings)

    def save_position(self):
        self.save_pet_state()

    def toggle_fullscreen_auto_hide(self):
        self.auto_hide_fullscreen = not self.auto_hide_fullscreen
        self.settings["auto_hide_fullscreen"] = self.auto_hide_fullscreen
        save_settings(self.settings)
        self.check_fullscreen()

    def toggle_combat_view(self):
        self.combat_view = "back" if self.combat_view == "front" else "front"
        self.spine.combat_view = self.combat_view
        self.settings["combat_view"] = self.combat_view
        save_settings(self.settings)
        self.cache.clear()
        self.update()

    def check_fullscreen(self):
        if self.manual_hidden:
            return

    def _start_update_check(self, manual=False):
        if not manual and not getattr(self, "auto_update_check", True):
            return
        if getattr(self, "_update_busy", False):
            if manual:
                QMessageBox.information(self, "检查更新", "正在处理更新，请稍候。")
            return
        self._update_busy = True
        self._update_check_manual = bool(manual)
        self._update_check_result = None

        def work():
            try:
                res = _updater.check_for_update()
            except Exception as e:
                res = {"ok": False, "error": str(e)[:240]}
            self._update_check_result = res

        threading.Thread(target=work, daemon=True, name="DuskPetUpdateCheck").start()

    def _poll_update_events(self):
        """GUI线程消费后台检查/下载结果并更新进度。"""
        try:
            prog = getattr(self, "_update_progress", None)
            dlg = getattr(self, "_update_progress_dialog", None)
            if prog and dlg is not None:
                done, total = prog
                dlg.setValue(int(done * 100 / max(1, total)))
            res = self._update_check_result
            if res is not None:
                self._update_check_result = None
                self._update_busy = False
                manual = bool(getattr(self, "_update_check_manual", False))
                if not res.get("ok"):
                    if manual:
                        QMessageBox.warning(self, "检查更新", "检查更新失败：" + str(res.get("error", "")))
                elif res.get("update") is None:
                    if manual:
                        QMessageBox.information(self, "检查更新", f"当前已是最新版本（v{res.get('current', _updater.APP_VERSION)}）。")
                else:
                    self._offer_update(res["update"])
            done = self._update_download_result
            if done is not None:
                self._update_download_result = None
                self._update_busy = False
                self._update_progress = None
                dlg = self._update_progress_dialog
                self._update_progress_dialog = None
                if dlg is not None:
                    try:
                        dlg.close()
                    except Exception:
                        pass
                if not done.get("ok"):
                    QMessageBox.warning(self, "更新失败", "下载或校验新版本失败：\n" + str(done.get("error", "")))
                else:
                    self._confirm_install_update(done["manifest"], done["stage"])
        except Exception:
            pass

    def _offer_update(self, manifest):
        ver = manifest.get("version", "")
        notes = manifest.get("notes", "").strip()
        size_mb = manifest.get("size", 0) / (1024 * 1024)
        text = f"发现新版本 v{ver}（当前 v{_updater.APP_VERSION}）。\n大小：{size_mb:.1f} MB\n"
        if notes:
            text += "\n更新说明：\n" + notes
        text += "\n是否下载并更新？更新时会先退出桌宠，安装后自动重启。"
        if QMessageBox.question(self, "发现新版本", text,
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes) == QMessageBox.Yes:
            self._start_update_download(manifest)

    def _start_update_download(self, manifest):
        if getattr(self, "_update_busy", False):
            return
        if not getattr(sys, "frozen", False):
            QMessageBox.information(self, "发现新版本",
                                    f"发现新版本 v{manifest.get('version', '')}。\n当前是源码运行模式，自动安装仅对打包版 exe 生效。")
            return
        self._update_busy = True
        self._update_download_result = None
        self._update_progress = (0, int(manifest.get("size", 1)))
        self._update_progress_dialog = None
        try:
            from PySide6.QtWidgets import QProgressDialog
            dlg = QProgressDialog("正在下载新版本…", "", 0, 100, self)
            dlg.setWindowTitle("DuskPet 更新")
            dlg.setWindowModality(Qt.NonModal)
            dlg.setMinimumDuration(0)
            dlg.setCancelButton(None)
            dlg.setValue(0)
            dlg.show()
            self._update_progress_dialog = dlg
        except Exception:
            pass
        install_dir = os.path.dirname(os.path.abspath(sys.executable))

        def work():
            try:
                zip_path = _updater.download_update(
                    manifest, lambda done, total: setattr(self, "_update_progress", (done, total)))
                stage = _updater.extract_update(zip_path, manifest["version"], install_dir)
                self._update_download_result = {"ok": True, "stage": stage, "manifest": manifest}
            except Exception as e:
                self._update_download_result = {"ok": False, "error": str(e)[:240]}

        threading.Thread(target=work, daemon=True, name="DuskPetUpdateDownload").start()

    def _confirm_install_update(self, manifest, stage):
        ver = manifest.get("version", "")
        ans = QMessageBox.question(
            self, "安装更新",
            f"新版本 v{ver} 已下载并通过校验。\n现在退出桌宠并安装吗？\n\n"
            "将保留 settings.json、聊天记录、记忆和日志。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if ans != QMessageBox.Yes:
            return
        try:
            install_dir = os.path.dirname(os.path.abspath(sys.executable))
            _updater.launch_update_helper(stage, install_dir, os.getpid(), ver)
        except Exception as e:
            QMessageBox.warning(self, "更新失败", "无法启动更新程序：\n" + str(e))
            return
        try:
            self.save_position()
        except Exception:
            pass
        try:
            if getattr(self, "tray", None) is not None:
                self.tray.hide()
        except Exception:
            pass
        QTimer.singleShot(150, QApplication.instance().quit)

    def setup_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        # 托盘图标：优先用夕的头像（assets/dusk.ico），其次项目自带 avatar.png，
        # 最后才回退旧的 frames 路径（夕没有 frames 目录，那条一定是空图标）
        icon = QIcon(os.path.join(os.path.dirname(AVATAR_PATH), "dusk.ico"))
        if icon.isNull():
            icon = QIcon(AVATAR_PATH)
        if icon.isNull():
            icon = QIcon(os.path.join(FRAMES_DIR, "idle", "frame_0000.webp"))
        self.tray = QSystemTrayIcon(self)
        self.tray.setIcon(icon)
        self.tray.setToolTip("夕")

        self.tray_menu = QMenu(self)
        self.tray_show_action = QAction(self)
        self.tray_show_action.triggered.connect(self.toggle_pet_visible)
        self.update_tray_show_text()
        auto_action = QAction("开机自启动", self, checkable=True)
        auto_action.setChecked(is_autostart_enabled())
        auto_action.triggered.connect(self.toggle_autostart)
        quit_action = QAction("关闭", self, triggered=self.quit_pet)
        self.tray_menu.addAction(self.tray_show_action)
        self.tray_menu.addAction(auto_action)
        update_action = QAction("检查更新", self, triggered=lambda: self._start_update_check(True))
        self.tray_menu.addAction(update_action)
        self.tray_menu.addSeparator()
        self.tray_menu.addAction(quit_action)
        self.tray.setContextMenu(self.tray_menu)
        self.tray.activated.connect(self.on_tray_activated)
        self.tray.show()

    def toggle_pet_visible(self):
        if self.isVisible():
            self.manual_hidden = True
            self.hide_chat_windows()
            self.hide()
        else:
            self.manual_hidden = False
            self.show()
            self.raise_()
            self.activateWindow()
        self.update_tray_show_text()

    def update_tray_show_text(self):
        if self.tray_show_action is not None:
            self.tray_show_action.setText(
                "隐藏桌宠" if self.isVisible() else "显示桌宠"
            )

    def on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.toggle_pet_visible()

    def toggle_autostart(self, checked):
        if set_autostart(bool(checked)):
            return
        QMessageBox.warning(self, "桌宠", "设置开机自启动失败。")
        action = self.sender()
        if action is not None:
            action.setChecked(not checked)

    def quit_pet(self):
        try:
            import os as _os, time as _t, traceback as _tb
            with open(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "pet_error.log"), "a", encoding="utf-8") as _f:
                _f.write(_t.ctime() + "  [quit_pet] 谁调用了退出:\n")
                _tb.print_stack(file=_f)
        except Exception:
            pass
        self.hide_chat_windows()
        if self.tray is not None:
            self.tray.hide()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def toggle_lock(self):
        self.locked = not self.locked
        self.settings["locked"] = self.locked
        save_settings(self.settings)
        self.drag = False
        self.press_global = None
        self.press_window = None

    def open_settings(self):
        """外面套一层容错：应用设置出错不再让程序退出（之前会直接自动关闭）。"""
        try:
            self._open_settings_impl()
        except Exception:
            import os as _os
            import time as _t
            import traceback as _tb
            try:
                with open(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                                        "pet_error.log"), "a", encoding="utf-8") as f:
                    f.write(_t.ctime() + "  [settings]\n")
                    _tb.print_exc(file=f)
            except Exception:
                pass
            try:
                QMessageBox.warning(self, "设置",
                                    "应用设置时出错，已写入 pet_error.log。\n桌宠继续运行。")
            except Exception:
                pass

    def _open_settings_impl(self):
        self.settings["speed"] = self.speed
        self.settings["pos_x"] = self.x()          # 让设置里的坐标框显示当前位置
        self.settings["pos_y"] = self.y()
        dialog = SettingsDialog(self.settings, self)
        # 下拉弹出列表的配色：全局 QSS / 对话框样式表会把弹出容器涂黑，
        # 这里逐个下拉直接给它的 view 设样式，绕过样式级联
        try:
            from PySide6.QtWidgets import QComboBox as _QCB
            _popup_qss = ("QAbstractItemView{background:#ffffff;color:#222222;"
                          "border:1px solid #c8c8c8;outline:none;}"
                          "QAbstractItemView::item{color:#222222;padding:4px 8px;}"
                          "QAbstractItemView::item:selected{background:#e8913a;color:#ffffff;}")
            for _cb in dialog.findChildren(_QCB):
                _cb.view().setStyleSheet(_popup_qss)
                # 弹出层宽度跟随下拉框本身（setMinimumWidth 会撑得很夸张，改用上限约束）
                _cb.view().setMaximumWidth(max(160, _cb.width() + 40))
        except Exception:
            pass
        self._position_dialog(dialog)
        if dialog.exec() != QDialog.Accepted:
            return
        data = dialog.values()
        if data["mode"] != self.mode:
            self.set_mode(data["mode"])
        self.chat_enabled = bool(data["chat_enabled"])
        self.chat_base_url = str(data["chat_base_url"]).strip()
        self.chat_api_key = str(data["chat_api_key"]).strip()
        self.chat_model = str(data["chat_model"]).strip()
        self.subtitle_size = int(data["subtitle_size"])
        if not self.chat_enabled:
            self.chat_history = []
            self.hide_chat_windows()
        else:
            self.reschedule_proactive()
            QTimer.singleShot(300, self.show_chat_hint)
        merged = dict(self.settings)
        merged.update(data)
        self.settings = merged
        save_settings(merged)
        self.speed = float(data["speed"])
        # 只有用户真的改了坐标才移动，否则每次保存都会把她拽回原处
        if ("pos_x" in data and "pos_y" in data
                and (int(data["pos_x"]) != self.x() or int(data["pos_y"]) != self.y())):
            self.move(int(data["pos_x"]), int(data["pos_y"]))
        if "scale" in data:
            self.set_scale(data["scale"])
        if "render_quality" in data:
            self.quality = str(data["render_quality"]) == "quality"
            self.cache.clear()
        if "bounce_enabled" in data:
            self.bounce_enabled = bool(data["bounce_enabled"])
        if "summon_auto" in data:
            self.summons.set_auto(bool(data["summon_auto"]))
        self.auto_hide_fullscreen = bool(data["auto_hide_fullscreen"])
        _old_auto_update = getattr(self, "auto_update_check", True)
        if "auto_update_check" in data:
            self.auto_update_check = bool(data["auto_update_check"])
            if self.auto_update_check and not _old_auto_update:
                QTimer.singleShot(1000, lambda: self._start_update_check(False))
        was_voice_off = not self.voice_enabled
        old_voice_volume = getattr(self, "voice_volume", 100)
        self.voice_enabled = bool(data["voice_enabled"])
        self.voice_language = str(data["voice_language"])
        if "voice_volume" in data:
            try:
                self.voice_volume = max(0, min(100, int(round(float(data["voice_volume"])))))
            except (TypeError, ValueError):
                pass
            if self.voice_volume != old_voice_volume:
                self._on_voice_volume_changed()
        self._reschedule_idle_voice()          # 改了语音开关/频率 -> 立即重排
        if was_voice_off and self.voice_enabled:
            QTimer.singleShot(300, lambda: self._play_voice("干员报到"))
        self.max_fps = int(data["max_fps"])
        self.context_window_size = int(data["context_window_size"])
        self.idle_chatter_interval = str(data["idle_chatter_interval"])
        if data.get("skin") and data.get("skin") != getattr(self, "skin", None):
            if self.state == "special":
                # Special 严格动画中不能换皮：把刚写入 settings 的 skin 改回去
                self.settings["skin"] = getattr(self, "skin", None)
                try:
                    save_settings(self.settings)
                except Exception:
                    pass
            else:
                self.apply_skin(data["skin"])
        self._fps_accumulator = 0.0
        self.timer.setInterval(self.tick_ms())
        self.save_pet_state()
        self.update()
