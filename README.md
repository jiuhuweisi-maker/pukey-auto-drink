# 酒诡代打 / Pukey Auto-Drink

《酒诡》(Pukey) 的自动化辅助工具：WebView2 控制中心 + Python 视觉/状态机代打 + UE4SS 内存桥。

> 仅用于本地单人练习与自动化技术研究。请自行确认游戏 EULA 与所在平台规则，风险自负。

## 能力概览

- **控制中心 UI**：暗黑红金主题，实时运行日志、手牌/度数/醉意面板、结局路线下拉、自由模式。
- **视觉识别**：模板匹配 + 连通块数字识别 + 可选 OCR（默认关闭以保证帧率）。
- **状态机**：规则弹窗 → 调配 → 对决出牌 → 选杯饮酒 → 发牌/弃牌的严格时序，强状态优先。
- **策略引擎**：11 条路线 / 6 套结局策略，超醉连招四分支、甜点区控血、濒死兜底、低成本斩杀。
- **安全熔断**：弃牌点击预算、点击后静默期、watchdog/3-Strike 与点击互斥，防止点击风暴。

## 目录结构

```
PukeyTrainer.py       控制中心入口（WebView2 + 后台线程）
core/
  bot_engine.py       主状态机、决策、点击闭环
  vision.py           截图/模板/数字识别/点击
  self_heal.py        OCR 自救与坐标纠偏记忆
  endings_data.py     结局与路线数据
ui/                   前端页面（index.html / app.js / style.css）
ue4ss_bridge/         UE4SS Lua 桥（读取游戏内存状态）
assets/ templates/    模板与参考图
tests/                单元测试（unittest）
data/                 本机学习到的点击校准/修复记忆
```

## 快速开始

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt
# 安装 UE4SS 桥（可选，用于读取内存态）
.venv/Scripts/python ue4ss_bridge/install_mod.py
# 启动控制中心
.venv/Scripts/python PukeyTrainer.py
```

- 游戏窗口需为无边框/窗口化，分辨率按 1920×1199 参考系自动缩放。
- 首次使用先在控制中心里逐项标定按钮坐标，再开启代打。
- `DISABLE_OCR` 默认开启（极速模式），需要文字识别时手动关闭。

## 测试

```bash
.venv/Scripts/python -m unittest discover -s tests
```

## 关键设计说明

- **弃牌强状态**：洋红「弃牌」按钮 / `(n/m)` 计数 / 计数文字 / 模板 四重判据，优先于调配与对决。
- **计数读取**：按按钮包围盒动态定位文字行，去掉两侧括号取首尾数字，解决「1/1」细字识别失败。
- **点击安全**：同一弃牌回合总点击预算 10 次；点击后 4 秒静默期内禁止任何兜底点击。
- **日志链路**：后端 `log_version` + 前端按版本重绘 + DOM 上限，杜绝日志“自己停掉”。

## 免责声明

本项目不含游戏本体或任何破解内容，仅通过公开 UI 与内存读取做自动化操作。作者不对使用后果负责。
