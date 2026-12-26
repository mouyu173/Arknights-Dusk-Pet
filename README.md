# 夕 · 桌宠（Arknights-Dusk-Pet）

《明日方舟》干员「夕」的 Windows 桌面宠物。三套皮肤、Spine 3.8 实时骨骼动画、中文/方言语音、AI 聊天、桌面行走和物理互动。

> 这是非官方粉丝二创项目，与 Hypergryph / 鹰角网络无隶属关系。角色、立绘、动画、语音等素材版权归其原作者所有，**仅供个人非商业使用**。代码基于 [JNGKZbird/Arknights-Angelina-Pet-YuYuan](https://github.com/JNGKZbird/Arknights-Angelina-Pet-YuYuan)（MIT）及其上游 AstrariaX/Angelina-pet 改造。

## 功能

- **三套皮肤**：青玉砚、染尘烟、原皮，在设置中随时切换
- **实时骨骼动画**：Spine 3.8 运行时，支持待机、交互、行走、坐下、睡眠和特殊演出
- **桌面行走与物理**：自由行走、拖动、抛掷、自由落体；可开关撞墙/落地反弹
- **窗口上沿站立**：把桌宠拖到普通窗口顶边附近，松手后会站在窗口上沿；窗口移动时跟随，窗口缩窄时限制在可见范围内，最小化/关闭后自动落回任务栏
- **任务栏适配**：自动适配屏幕缩放、分辨率和任务栏高度；调整模型大小后脚底自动贴回任务栏上沿
- **语音**：中文/方言语音，支持待机自言自语、语音冷却、可触发语音库和**独立语音音量**（0–100%，0% 静音）
- **AI 聊天**：兼容任意 OpenAI 风格接口（例如 DeepSeek）；可不启用，不影响本地功能
- **自动更新**：启动后自动检查新版本（之后每天一次），也可从托盘“检查更新”手动检查；确认后下载、校验 SHA256 并重启安装，保留个人设置与聊天记录
- **桌面集成**：系统托盘、开机自启、全屏应用自动隐藏、免打扰、自由/固定模式
- **召唤阿咬**：右键菜单或 `Ctrl+Alt+A`；`Ctrl+Alt+X` 驱散

## 系统要求

- Windows 10 / 11 x64
- 使用打包版：不需要安装 Python
- 从源码运行：Python 3.10–3.12

## 获取与运行

### 直接使用打包版

从本仓库的 Releases 页面下载打包压缩包，解压后双击 `DuskPet.exe`。请保留整个程序文件夹（尤其是 `_internal`），不要只移动 exe。

首次运行会在程序目录生成 `settings.json`。桌宠出现后可在系统托盘或右键菜单找到“设置”。

### 从源码运行

在本目录打开终端：

```bat
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe main.py
```

## 基本操作

- **左键单击**：与桌宠互动，可能触发语音
- **按住左键拖动**：移动桌宠；松开若靠近合格窗口的上沿，会吸附站立
- **双击左键**：打开聊天
- **右键**：桌宠菜单 / 设置
- **系统托盘图标**：显示/隐藏、开机自启、退出
- **`Ctrl+Alt+A`**：召唤阿咬
- **`Ctrl+Alt+X`**：驱散阿咬

桌宠默认不会自动“跳到前台窗口”；只有你把它拖到窗口上沿附近并松手才会站上去。窗口最大化或直接贴到屏幕顶部时，上方没有空间，不会吸附。

## 设置说明

从右键菜单或托盘打开“设置”，常用项目如下。

### 角色与外观

- **皮肤**：青玉砚 / 染尘烟 / 原皮
- **角色缩放**：调节模型大小；松开后会自动保持脚底在任务栏上沿
- **显示模式**：固定 / 自由；自由模式会随机行走、坐下、睡觉
- **画质 / 帧率**：按电脑性能选择

### 语音

- **开启语音**：总开关
- **语音音量**：0–100%，只影响桌宠语音，不改变系统音量
- **语音语言**：中文 / 方言
- **待机自言自语 / 语音冷却 / 可触发语句库**：控制什么时候、哪些句子可以自动播放

### 聊天

- **启用聊天**：打开后填入服务地址、模型名和 API 密钥（例如 DeepSeek）
- API 密钥只保存在本地 `settings.json`，本项目不附带密钥，也不会上传你的配置
- 聊天模型使用 OpenAI 风格的 `/chat/completions` 接口
- 不启用聊天时，桌宠的全部本地功能仍可正常使用

### 其他

- 全屏应用自动隐藏、免打扰时段、系统缩放、语言与外观、换设备自动适配等

## 窗口上沿玩法

1. 打开一个普通的非最大化窗口，把它放在桌面中下部，让窗口上方有足够空间容纳桌宠。
2. 拖动桌宠，让脚底靠近窗口顶边，松手吸附。
3. 窗口移动或改变大小时会跟随；窗口太窄或移出屏幕时自动落下。
4. 在窗口上行走碰到**真实可见边沿**时会转向；如开启碰撞反弹，离开边沿时会有一段衰减回弹。
5. 窗口最小化、关闭或退回任务栏时，桌宠按重力落回任务栏上沿。

## 自动更新

- 默认开启：启动约 6 秒后检查一次，之后每 24 小时检查一次；可在设置 → 其他中关闭“自动检查更新”。
- 手动检查：右键托盘图标 → “检查更新”。
- 发现新版本时会显示版本号、更新说明和大小；点击“是”后才开始下载，完成后会再次询问是否退出并安装。
- 更新包下载到本地临时目录，通过文件大小与 SHA256 校验后才解压安装；更新失败会自动回滚并保留旧版本。
- 安装过程会自动退出桌宠，替换程序目录后重新启动；`settings.json`、聊天记录、记忆、日志等个人数据会原样保留。
- 当前版本号显示在程序内的更新模块中（`updater.py` 的 `APP_VERSION`）。

## 个人数据与重置

以下文件在运行时自动生成，属于本机个人数据，已加入 `.gitignore`，请勿提交或分享：

- `settings.json`：设置、坐标、聊天 API 配置（可能含密钥）
- `chat_history.json`、`operator_chats.json`、`memory.json`：聊天与记忆
- `pet_error.log`：错误日志

想恢复初始状态：关闭桌宠，备份后删除 `settings.json`（及相关数据文件），重新启动即可重新生成默认配置。需要保留配置时直接复制这些文件到新目录即可。

## 构建 exe

```bat
.venv\Scripts\python.exe -m pip install pyinstaller
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean DuskPet.spec
```

输出为 `dist\DuskPet\DuskPet.exe`（onedir 模式，需要保留整个 `DuskPet` 文件夹）。

## 目录

```
main.py             程序入口
pet_window.py       桌宠主窗口：动画、移动、支撑面、语音、聊天、托盘
core.py             常量、配置、资源定位
dialogs.py          设置及各类界面
chat.py             AI 聊天请求
spine38/            Spine 3.8 运行时
pets/夕/            三套皮肤模型、语音、召唤物、技能人设
assets/             程序图标
window_support.py   窗口上沿探测
summon.py           召唤物与特殊动画
pet_meta.py         宠物元数据
widgets.py          界面小部件
updater.py          GitHub Releases 自动更新
DuskPet.spec        PyInstaller 构建配置
settings.example.json 配置示例（占位值，不含真实密钥）
```

## 致谢与许可

- 代码采用 MIT 许可，详见 [LICENSE](LICENSE)。
- 上游：[JNGKZbird/Arknights-Angelina-Pet-YuYuan](https://github.com/JNGKZbird/Arknights-Angelina-Pet-YuYuan)（MIT）及 AstrariaX/Angelina-pet。
- 语音与模型素材来源：Ark-Voice（isHarryh）、Ark-Models（isHarryh）及公开的明日方舟素材。
- 《明日方舟》及相关角色、美术、音频版权归 Hypergryph / 鹰角网络所有。
