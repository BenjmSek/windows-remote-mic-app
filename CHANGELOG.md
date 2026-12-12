# 更新日志

本仓库是 [ZSTDJan/windows-remote-mic-app](https://github.com/ZSTDJan/windows-remote-mic-app)
（GPL-3.0-only）的衍生版本，剥离小米 RC003 支持，仅保留 Google Chromecast 链路。
版本号自 0.2.0 起独立编排，与上游版本号不可比。

## 0.2.10 — 修复左 Win 语音物理键开启音量压制后松开不解除静音

- **现象**：开启音量压制、使用微信输入法时，遥控器语音键按下静音、松开恢复；
  但把语音物理按键设为左 Win 并靠它语音时，按下静音、松开后静音不解除，
  需要再随便按一个键才好。同一个物理键改成左 Alt 则正常，豆包输入法也无此问题。
- **根因**：左 Win 被 Windows 当作开始菜单手势，它的 `WM_KEYUP` 会被系统中的其它
  低级键盘钩子吞掉。三态状态机收不到这个 key-up 边，就一直停在 `PHASE_HOLD`，
  永远不会发 KEY_UP，于是 `voice_shortcut_session.apply(KEY_UP)` 里的
  `restore_playback()` 不被调用，音量压制留下的静音一直挂着。
  「随便按一个键能解除」是因为第二个键触发了 `hold cancelled` 分支，该分支同样
  会走释放链路、补上了那个丢失的 key-up。左 Alt 的 key-up 不会被吞，所以正常。
  证据：`diagnostic-trace.jsonl` 里 `input_physical_state_reconciled
  reason=stale_raw_lwin_owner age_ms=153421`，即左 Win 的按下状态残留 153 秒未清；
  `app.log` 中大量 hold 的结局是 `hold cancelled by vk=0xXX` 而非 `hold released`。
- **修复**（`src/ovb/physical_key_tristate_windows.py`）：仅当被监视的按键是左 Win 时，
  在 hold 成功后启动一个独立的状态轮询（`lwin_physically_up_probe`）：直接双重读取
  `GetAsyncKeyState(VK_LWIN)`（不经会被 physicalizer active 状态挡住的
  `_verified_lwin_is_up`），确认手指已松开且 key-up hook 边迟迟未到时，主动结束 hold
  并释放补发的按键，从而触发静音恢复。左 Alt / 其它按键路径完全不启用该轮询。
  所有正常释放出口（真 key-up、第二键取消、stop）都会让该轮询失效，保证不会重复释放。
  `src/ovb/app.py` 仅在 `voice_physical_key == "lwin"` 时注入 probe。
- **测试**：`tests/test_physical_key_tristate.py` 新增两例——key-up 边丢失时轮询仍能
  释放且后续迟到的 key-up 不重复释放；左 Alt 不启用轮询。`test_physical_key_tristate`
  26 例、`test_voice_shortcut_session` 12 例全绿。

## 0.2.9 — 解除快捷键自动读取的永久阻塞 + 语音页文字调整

修复「自动读取豆包/微信按住型快捷键」在语音会话收尾后永久读不到正确配置的问题，
并调整语音页「语音物理按键」一行的说明文字。

- **解除自动读取的两道阻塞门**：此前只要语音运行时处于 `active` / `finishing`
  （微信还包括 `mic_confirmed` / `receiving_audio`），刷新快捷键就会被拦下。而关闭音频
  发送（`disable_audio_sending`）时 `finishing` 没有复位出口，导致按钮永久失效、永远读到
  上一次的旧值。读输入法配置 + 写本程序快捷键字段都是纯 JSON 操作，与正在收尾的语音
  会话没有资源冲突，因此不再把运行时状态当作读写门槛。
  - 后端 `src/ovb/settings_qt_classes.py` 的 `_voice_hotkey_refresh_blocked()` 只保留真实
    写冲突（设置保存中 / 遥控器选择中 / 按键捕获中 / 程序退出中）。
  - 前端 `src/ovb/qml/VoicePage.qml` 的 `voiceHotkeyRefreshEnabled` 同步移除
    `voiceHotkeyRuntimeBusy`，否则按钮置灰、`onClicked` 根本不触发（只改后端不够）。
- **修复 `finishing` 永久卡住的根因**：关闭音频发送时 `record_audio_result()` 被跳过，
  `runtime_audio_finished` 永远置不上，三态物理按键路径又没有 host close / Chatterfly
  复位出口，状态机永久停在 `finishing`。
  - `src/ovb/voice_shortcut_session.py` 新增 `runtime_audio_expected` 标志：
    `begin_runtime(..., expect_audio_result=False)` 与 `apply(..., expect_audio_result=False)`
    用于「只注入快捷键、不接管音频」的三态物理按键路径；cleanup 成功后直接发布
    `NOT_TESTED`，不再等一个永远不会来的音频结果。
  - `src/ovb/app.py` 的三态 press 调用传 `expect_audio_result=False`。
  - `src/ovb/chromecast_voice_host.py`：关闭音频发送时，成功释放后同样复位成
    `NOT_TESTED`，避免永久停在 `finishing`。
  - 复测：重启并触发语音物理键后，共享内存 `voice_runtime_state=not_tested`，不再卡 `finishing`。
- **语音页文字调整**：`src/ovb/qml/VoicePage.qml` 的「语音物理按键」说明由
  `只接收单一的功能键` 改为 `仅语音按键内单一功能键`，并同步无障碍名称；
  `descriptionNeverElide` 改为 `false`，使状态列/按钮对齐其它设置行。
- **测试契约更新**：`test_voice_shortcut_session.py` / `test_voice_program_qml.py` /
  `test_remote_selection.py` / `test_qt_settings_app.py` / `test_chromecast_voice.py`
  同步新行为（四种运行态均允许刷新、无音频预期解析为 `NOT_TESTED`、语音中读到结果不再丢弃）。
  本机跑测时 12 处失败均为环境缺少 `PySide6`（QML 子进程探测所需），非本次改动回归。

## 0.2.8 — 修正 v1.1.3.7 hook 落点 + 适配微信输入法 3.x

修正 v0.2.7 的一处适配错误：当时用「entry 签名唯一命中」选回调，选中的 `0x829710`
其实是 1.1.3.7 的 **WH_MOUSE_LL 鼠标回调**；注入的 lctrl/lalt 是键盘事件，走的是
`0x828870`（WH_KEYBOARD_LL），hook 从未看见，故语音键失效。

- **豆包 hook 落点**：`src/ovb/doubao_rpc.py` 的 `_DOUBAO_1137_HOOK_LAYOUT` 改为
  `(0x828870, 0x828C41, 0x828C47, 0, 0)`（键盘回调 + 其 forward），签名同步换成键盘回调
  字节。真实 1.1.3.7 二进制逐字节验证通过：entry/forward 命中、rel32 反算 IAT 槽
  `0x18156B0`、静态推断与生成脚本落点一致。从 `SetWindowsHookExW` 的 `idHook`
  （0xD 键盘 / 0xE 鼠标）反推 lpfn，不再用签名唯一性猜回调。
  真机已验证：重启程序后语音键可正常唤起、语音可停、正常打字不受影响。
- **撤销误导性日志**：撤回上一版加的 `Doubao hook did NOT acknowledge injected voice
  keys` 普通 WARNING/INFO。marker 只由豆包进程内兜底改写 #2 产生，而 #1（本进程）通常
  已清掉 INJECTED，#2 不触发是常态，timeout 不能证明 hook 失效。结果只保留在 trace；
  判断豆包是否响应看 OMET（`vk=0xFC` + `extra=0x4F4D4554`）。
- **微信输入法**：`src/ovb/chromecast_wetype_finish.py` 的 `_VERIFIED` 白名单从 3 个构建
  扩到 10 个，补齐上游已验证的 3.0.2.36 / 3.0.2.39 / 3.0.3.6 / 3.0.3.8 / 3.0.3.11 /
  3.0.4.12 / **3.0.4.16** 七个构建，全部沿用 3.x 的标题选择器。新增测试锁定这些哈希。
  注：上游同时为 3.x 增加了窗口标题延迟可见的健壮性处理（`_VoiceWindowTitlePending`），
  属独立改进、非版本适配必需，未移植。
- **搜狗输入法**：`APP_ASAR_SHA256` 与上游一致，无需改动。

未移植项（需授权，避免臆断）：上游对豆包 1.1.3.7 已放弃 Frida hook、改用 .NET 内置虚拟
键盘（`VoiceKeyboard.dll` + HIDMaestro），本程序无该组件、本机无 .NET SDK；签名兼容小票
（`voice_compatibility.py`，通过 GitHub 拉取动态增删白名单）改动较大，均未纳入。

## 0.2.7 — 适配豆包输入法 v1.1.3.7

豆包输入法于 2026-12-11 静默升级到 v1.1.3.7，语音键再次失效（日志
`status=unsupported_version`）。与 1.1.1.13 的"只换哈希、布局不变"不同，这次回调被
**重写**，不是平移：旧 entry/forward 签名在 v1.1.3.7 中 count=0，栈帧从 0xAB0 缩到
0x3B0，CallNextHookEx 的 IAT 槽从 0x16893E8 移到 0x18156B0。上版新增的"同布局自动继承"
因此正确 fail-closed（认不出新模板），需人工静态定位后补显式表项。

纯静态验证（pefile 只读解析，不 attach、不启动输入法）：entry 签名在 `.text` 唯一命中
`0x829710`；该函数的单一 `FF 15` forward 在 `0x82A197`，rel32 反算 IAT 槽 `0x18156B0`
正是唯一的 `user32!CallNextHookEx`；`.pdata` 函数边界 `[0x829710,0x82A1C0)`；
earlyContinue=`forward+6=0x82A19D`。另一处 FF15 属于独立 cleanup 函数，未采用。

改动（全部纯新增，Frida 脚本零改动）：
- `src/ovb/doubao_rpc.py`：新增 `_DOUBAO_1137_HOOK_LAYOUT`；
  `_VERIFIED_IME_SERVICE_BUILDS` / `_VERIFIED_FORWARD_ONLY_SIGNATURES` /
  `_VERIFIED_VOICE_STOP_BUILDS` 各补 1 条 v1.1.3.7 表项（voice-stop 因新 layout 无兄弟
  build、wParam 无法继承，必须显式登记）。
- `tests/test_doubao_rpc.py`：新增 2 例（哈希解析到新 layout + start 用新地址并卸载）。
- `src/ovb/VERSION`：0.2.6 → 0.2.7（窗口标题自动跟随）。

验证：针对性 54 例全过；真机静态闭环全成立（哈希命中、签名逐字节匹配磁盘、
voice-stop 三文件交叉校验、Frida 三地址齐全）。需**重启程序**才会重新挂钩；voice-stop
的 `wParam=1` 仍是静态沿用，真机确认"上一句结束立刻停"。

## 0.2.6 后续修订：同布局自动继承（免逐版加白名单）

新增"静态签名自动继承"层：新哈希不在白名单时，程序用纯标准库 `struct` 解析 PE
（不引入 pefile 依赖），在 `.text` 里找已知 entry 签名必须**唯一**命中，再用该 layout
的相对偏移定位 forward、比对骨架字节（忽略随 IAT 槽变化的 rel32），并由 `FF 15` rel32
反算 IAT 槽、确认落在该 PE 导入表的 `user32!CallNextHookEx` 槽位。四关全过才认定同一模板，
动态注册进内存白名单，Frida 原有的 `hasBytes` + IAT 反算校验照常执行——静态认错也挂不上。
voice-stop 同样支持继承：仅当同目录 `ImeService.exe` 已能解析为已验证 layout 时接受新
rpc.dll，wParam 从同 layout 的已知 build 继承。

效果：豆包将来再做"布局不变、只换哈希"的静默更新，程序自己认，不用改代码、不用加白名单、
不用升版本；只有回调真被重写（如 1.0.0.23 那种）才需要人工静态验证一次。
任何歧义（entry 多处命中、IAT 对不上、非 PE）一律 fail-closed。

- `src/ovb/doubao_rpc.py` —— 新增 `_pe_sections` / `_pe_rva_to_offset` /
  `_pe_import_iat_slots` / `_infer_forward_only_layout`；`_verified_hook_layout` 与
  `_verified_voice_stop_layout` 增加签名继承分支；诊断 trace 增加 `source=hash|signature`。
- `tests/test_doubao_rpc.py` —— 新增 3 例（未列名构建识别、非 PE fail-closed、
  未知 rpc 拒绝边界随继承分支调整）。

真机闭环：临时移除 1.1.1.13 全部白名单条目后，hook layout 与 voice-stop 仍靠签名自动认出，
Frida 脚本的 entry 字节校验与 IAT 反算校验均保留。

## 0.2.6 — 适配豆包输入法 v1.1.1.13

豆包输入法在 2026-12-02 自行静默升级到 v1.1.1.13，新的 `ImeService.exe`
sha256 不在白名单，物理化器判定 `unsupported_version` → adapter lost，语音键失效
（左 Win 与遥控器语音键都在程序内检测成功、但无法唤起豆包语音；静音键正常）。

静态验证（pefile 只读解析，不 attach、不启动输入法）确认：**回调布局没有变** ——
回调 `[0x7ED410,0x7EE927)`、唯一 `FF 15` forward `0x7EE81D`（+0x140D）、
`CallNextHookEx` IAT 槽 `0x16893E8`、entry/forward 字节签名以及 `.pdata` 函数边界和
`sub rsp 0xAB0` 栈帧，全部与 v1.1.1.12 逐字节相同；另一处 `FF 15` 在 cleanup 路径
（已排除）。变的只是三个二进制的哈希。

纯新增，不破坏旧版本：

- `src/ovb/doubao_rpc.py` —— 新增 `_DOUBAO_11113_HOOK_LAYOUT`（与 11112 同值）、
  `_VERIFIED_IME_SERVICE_BUILDS` 与 `_VERIFIED_VOICE_STOP_BUILDS` 各一条。
  Frida 脚本零改动（IAT 槽由 `FF 15` rel32 动态反算）。
- `tests/test_doubao_rpc.py` —— 新增 2 例（哈希解析 + start/unload 生命周期）。
- `src/ovb/VERSION` —— 0.2.5 → 0.2.6（面板标题自动跟随）。

三文件 sha256：`ImeService.exe 18b9ee6f…` / `rpc.dll b8c5184e…` / `tsf-oime-core.dll 1c17c152…`。

验证：针对性 50 例全过；真机静态闭环（哈希命中、entry/forward 字节匹配磁盘、
voice-stop 三文件交叉校验、实际解析到 v1.1.1.13/rpc.dll）全部成立。
**需重启程序**才会重新挂钩；wParam=1 的 voice-stop 快速停止仍待真机确认。

## 0.2.5 — 修复 GitHub issue #5（虚拟线缆 DirectSound 静音）

版本号 `0.2.4` → `0.2.5`（`src/ovb/VERSION`，单一来源，面板标题自动跟随）。三层修复：

1. **根治（选路层）**：`audio_output.py` 新增 `is_reliable_output_endpoint()`，
   把"VB-CABLE + Windows DirectSound"判为不可靠（该组合 `open()`/`write()` 都
   成功、零 underflow，但驱动输出数字静音，本机与报告人机器均实测 rms=0）。
   `resolve_selected_endpoint()` / `select_preferred_output_endpoint()` /
   设置页端点推荐一律排除该组合：保存的 `CABLE Input + DirectSound` 自动降级
   到同名可靠视图（WASAPI 优先，无 WASAPI 则 MME），无任何可靠视图则 fail
   closed 并提示重新选择。真实声卡在 DirectSound 下仍可用，不受影响。
2. **防回归（诊断实证）**：`audio_playback.py` 新增
   `verify_cable_route_with_voice_sink()`，用**真实 `EndpointPlaybackSink` 的格式
   与 stream** 写入已知 chirp、在同 host API 的 CABLE Output 录回做相关分析；
   `check_vb_cable_loopback()` 默认改用它，因此"VB-CABLE 本地通道"测试不再
   出现"自检用自己的格式通过、真实语音路径却静音"的盲区。该验证只在诊断
   子进程里跑，不进入实时开麦路径（避免与识别器争用录音端）。
3. **可诊断**：`EndpointPlaybackSink.resolved_host_api` 暴露实际使用的 host API；
   `voice_audio_session.open()` 日志改记真实值，降级时额外打一条 warning，
   不再把保存的坏值当成实际值写进日志。

测试：`tests/test_audio_output.py` / `tests/test_audio_playback.py` /
`tests/test_qt_settings_app.py` 更新了被 issue #5 证伪的旧契约（CABLE 回退到
DirectSound 不再是合法行为），新增静音复现、降级、真实 sink 格式验证等用例。

## 0.2.4 — 适配豆包输入法 v1.1.1.12

- **适配豆包输入法 v1.1.1.12**：新版 `ImeService.exe` 的 sha256 不在白名单，
  语音键失效。静态验证确认回调并未重写，而是 1.0.0.23 的整体平移：prologue
  逐字节相同、forward 相对入口偏移同为 +0x140D，仅 `.text` 上移约 0xF480、
  `CallNextHookEx` IAT 槽由 `0x15C6420` 移到 `0x16893E8`。
  新增 `_DOUBAO_11112_HOOK_LAYOUT = (0x7ED410, 0x7EE81D, 0x7EE823, 0, 0)`
  （forward-only），并加入 `_VERIFIED_IME_SERVICE_BUILDS` /
  `_VERIFIED_FORWARD_ONLY_SIGNATURES` / `_VERIFIED_VOICE_STOP_BUILDS` 三张白名单。
  Frida 脚本零改动（IAT 槽由脚本动态反算）。登记三文件 sha256：
  `ImeService.exe 68a7642e…`、`rpc.dll 80a93177…`、`tsf-oime-core.dll 6ba1c053…`。
  纯新增，0.9.3.20 / 1.0.0.23 的全部表项与 layout 一字未改。
  静态闭环实测：真 exe 哈希命中表、entry/forward 签名逐字节匹配磁盘、
  voice-stop 三文件交叉校验通过。
  （`src/ovb/doubao_rpc.py`；`tests/test_doubao_rpc.py` 新增 2 例）
  **待真机验证**：需重启程序重新挂钩后试语音开/停与打字；voice-stop 的
  `wParam=1` 仅静态沿用前版，尚未真机确认。
- 版本号 `0.2.3` → `0.2.4`（`src/ovb/VERSION`，单一来源，面板标题/exe 名自动跟随）。
- 全量回归 **3576 例 / 1 失败 / 9 跳过**，唯一失败是 v0.2.2 软降级遗留旧基线失败，
  与本轮改动无交集。

## 0.2.3 后续修订：移植上游 1.0.103 的两项低风险兼容改进

不升版本号（仍为 0.2.3）、不打 tag，仅同步本次本地改动到仓库。

- **蓝牙驱动兼容性**：`chromecast_hid_tap_windows.py` 的 `_constructor_address_offset()`
  新增第 3 种已核实的构造函数 prologue 变体（`4156 4157` → `4155 4156`，
  对应 Windows 蓝牙驱动 `10.0.26100.9818` 的完整寄存器保存形式），改善该驱动下
  谷歌遥控器的服务启动兼容性。纯新增匹配分支：函数签名、返回值域 `{8,24}`、
  `_driver_layout()` 与全部调用方不变；旧两种布局、PDB 匹配、x64/可执行范围、
  选定设备过滤继续保留，拿不到匹配 PDB 时仍 fail-closed 不误伤。
  （与上游 1.0.103 目标函数逐字一致）
- **豆包更新提醒**：语音页「语音程序」选择行下方新增静态提示
  「豆包更新可能导致遥控语音暂时不可用。建议关闭豆包自动更新，确认兼容后再手动更新。」，
  仅在选中豆包输入法时显示（`visible: root.doubaoSelected`）。零 Python/信号依赖，
  文案沿用上游，不宣称每次更新必然失效。
- 测试：新增第三种 prologue 样例与完整性测试；新增 1 例源码契约测试守住提醒的
  作用域、文案与不夸大。最终全量 **3574 例**，唯一失败是 v0.2.2 软降级遗留的
  旧基线失败（`test_doubao_process_physicalizer_failure_prevents_native_key_down`），
  与本次改动无交集。另做了豆包真正选中态 5 种视口离屏实测：提醒可见、有高度、
  内容高 588（+27）滚到底不溢出、零 QML warning。

## 0.2.3

- 适配豆包输入法 **v1.0.0.23**（0.9 → 1.0 跨大版本），**已真机验证可用**：重启程序后
  语音键能开能停、打字不丢键，`app.log` 无 `verified Doubao hook layout changed`。
  该版本回调被重写：`.text` 段
  增大约 2.4 MB，0.9.3.20 的字节签名在新二进制中**零命中**，旧 layout 不可用。
  新 layout `_DOUBAO_10023_HOOK_LAYOUT = (0x7DDD90, 0x7DF19D, 0x7DF1A3, 0, 0)`，
  仍是 forward-only 布局（后两位为 0，无 decision gate / 无栈偏移）。
  定位方法：解析 `user32.dll` 导入表拿到 `CallNextHookEx` 的 IAT 槽位 `0x15C6420`，
  反算全部 `FF 15` 调用点（3 处），再用 `.pdata` 异常表筛出唯一的大栈帧回调
  `[0x7DDD90, 0x7DF2A7)`（0xB0A 字节局部变量）；另两处分别是 1635 字节的 cleanup
  分支与 41 字节的转发 thunk，均排除。
  静态验证四项全过：布局与旧版同构、`FF 15` 反算目标恰为 `0x15C6420`、
  `earlyForward` 签名全文件唯一、`callback` 取 19 字节唯一。
  同步新增 `_VERIFIED_FORWARD_ONLY_SIGNATURES` 与 `_VERIFIED_VOICE_STOP_BUILDS` 表项。
  登记的三文件 sha256：`ImeService.exe fee3566a…`、`rpc.dll de0ab466…`、
  `tsf-oime-core.dll 8fa4b16d…`。voice-stop 沿用 `wParam=1` 绕过「触发后 800ms 内
  抑制停止」，已在真机确认（此前标注为待验证）。
  **纯新增**：0.9.3.20 及更早版本的全部表项与 layout 一字未改，测试也未删。
  （`src/ovb/doubao_rpc.py`；测试 `tests/test_doubao_rpc.py` 新增 2 例，46 例全通过）
- 修复 `tests/test_qt_settings_app.py` 中语音页 `SelectionComboBox` 计数断言
  （0.2.1 把「按键拉起输入法」从设备页搬到语音页，计数 4 → 5，当时漏改）。

## 0.2.2

- 修复重启后第一次按语音键「拉不起输入法」的问题：原 `deliver_voice_hotkey` 在
  `prepare_doubao`（Frida attach 豆包 `ImeService.exe`）失败时直接 `return undelivered()`，
  把「切换 Windows 输入法」整条路径一并丢弃。冷启动时豆包进程尚未加载，于是首次按键
  完全拉不起输入法（且这正是触发 `ImeService.exe` 加载的入口，鸡生蛋死锁）。改为软降级：
  `prepare_doubao` 失败仅告警，继续走 `control.start` 拉输入法；语音物理按键组合键在进程
  加载末段可能末次不完全生效，但输入法已拉起，第二次按即全功能。
  （`src/ovb/voice_shortcut_session.py`）

## 0.2.0

- 对豆包 0.9.3.20 新版本进行适配
- 增加了按键拉起输入法的开关

### 按键拉起输入法（三档下拉菜单）

设备页「通用设置」区内，替代原二态开关：

| 选项 | 行为 |
| --- | --- |
| 持久：拉起并保持 | 按语音键前拉起输入法，结束后**保持**该输入法（原开关打开时的行为，也是默认） |
| 临时：拉起不保持 | 拉起输入法，抬键后延迟 1.5 秒**切回**原来的输入法，留出收音窗口 |
| 关闭：不拉起 | 完全不切换输入法，依赖输入法自身的全局热键 |

选择后无需重启：下一次按语音键即生效。

> 说明：经实测，豆包只在自身输入法处于激活状态时才把语音热键认定为触发信号，
> 因此在输入法未激活（例如英文前台）时，「关闭」档下语音不会响应。
> 如需在该状态下使用语音，请保持本项为「持久」或「临时」。

旧的二态配置 `activate_voice_input_profile` 会自动迁移：`true` → 持久，`false` → 关闭。

### 0.2.0 修订：修复「临时」不切回与微信输入法拉不起

三处实测确认的缺陷，均为**作用范围错配**——代码按「会话默认输入法」判断，
而用户看到和输入的是「焦点窗口的输入法」，两者可以不同：

1. **「临时：拉起不保持」松手不切回**（豆包）
   拉起走定向通道（只改焦点窗口那个线程），但恢复前读的是会话默认值。
   两者都读到同一个未变动的默认值，判定「已经恢复了」→ 什么都没做。
   改为：快照与恢复都走焦点窗口同一作用域。

2. **微信输入法选「拉起」两档都没反应**
   同样原因但表现相反：会话默认就是微信输入法，代码据此判定「已经是了」直接跳过，
   焦点窗口（例如正停在豆包）从未被切换。实测修复前 `switched=False`、焦点窗口仍停在豆包；
   修复后 `switched=True`、焦点窗口到达微信输入法。

3. **「按键拉起输入法」标题被截断**
   该行标题列沿用共享的 72px，而「按键拉起输入法」实测需要 84px，末两字（入法）被省略号吃掉。
   该行标题列单独加宽到 84px。

窗口默认高度 550 → 580：设备页内容实测 556px，原可视 527px，下沿会挡住选项。

> 若焦点窗口无法读取（例如无前台窗口），以上逻辑自动回落到会话默认作用域，行为与修复前一致。

### 0.2.0 修订 2：修复「临时」仍然不切回（STA 嵌套自锁）

上一版改完作用域后，豆包「临时」实测**依旧不切回**。真因与上一条不同：

`prepare()`/`start()` 本身已经把读快照的动作放到 STA 工作线程上执行，而焦点作用域的
读取函数又**自己再派发一次 STA 操作**。单操作锁只有一个，嵌套派发必然失败；
失败被 `except` 静默吞掉后返回 `None`，于是「切回前的原输入法」一直是空值——
**恢复根本没被武装**，后续调度、延迟、切回全都不会发生。

实测（模拟一次完整按下/松开）：

| 阶段 | 修复前 | 修复后 |
|---|---|---|
| 按下的原输入法快照 | `None`（嵌套失败被吞） | `wetype` |
| 按下后焦点窗口 | 豆包输入法 | 豆包输入法 |
| 松开 1.5s 后焦点窗口 | 豆包输入法（**没切回**） | `wetype` ✅ |

改为：读取函数检测到自己已在 STA 工作线程上（线程局部有在途操作）时**直接内联执行**，
只有真正的非 STA 调用方才派发新线程。新增回归用例锁定此行为。

### 0.2.0 修订 3：修复「临时」仍切不回（读取真实诊断日志定位的三个缺陷）

这次依据**真机诊断日志**（`input_profile_target` / `input_profile_restore` 事件）定位，不再靠推断。

1. **定向切换传了空 `hkl`（致命）**
   日志显示按下前的原输入法是**英文键盘布局**：`type=2`、`hkl=0x04090409`、
   `clsid` 与 `guid` 全为零。而定向通道的 `activate()` 把 `hkl` 参数硬编码成 `NULL`。
   键盘布局**只能靠 hkl 辨认**，clsid/guid 全是零，传 NULL 等于无从识别 →
   切换永远无法收敛 → 每次都撞 0.4 秒超时抛 `TimeoutError`。
   改为传入真实 `hkl`。实测：传 `hkl` 后立刻 `CONVERGED`，焦点窗口切回英文布局。

2. **恢复沿用按下的 0.4 秒预算（太紧）**
   按下必须快（豆包紧接着要收快捷键），但恢复发生在抬键 1.5 秒后，没有手势在等。
   0.4 秒对冷启动的切换根本不够。新增独立预算 `_RESTORE_TIMEOUT_SECONDS = 2.0`，
   按下路径仍用 0.4 秒。

3. **兜底逻辑误判「已恢复」（掩盖故障）**
   定向通道失败后回落到会话级路径，后者读**会话默认**判断「是不是已经恢复了」——
   又是跨作用域比较，直接判定跳过。结果日志里 `success=true, switched=false`，
   看起来一切正常，实际窗口纹丝不动。
   改为：定向失败时**不再信任**该判断，兜底强制发起切换。

**实测（真机完整往返）**：英文键盘布局 → 豆包输入法 → 英文键盘布局，`切回成功? True`。
回归 3564 例通过。

### 0.2.0 修订 4：把「按键拉起输入法」移到语音页，并缩短切回延迟

- **「按键拉起输入法」整项从设备页（通用设置区）搬到语音页**：落在「语音程序」区块内、
  「语音物理按键」选项的下方；原先紧接其后的「开启音频压制 / 关闭音频发送」两个开关随之
  整体往下挪。设备页删除该项及其 `KeyNavigation` 引用（改指相邻开关），语音页新增该项并接好
  焦点导航（`backtab`/`tab` 指向「语音物理按键」按钮与「开启音频压制」开关）。
- **删除语音页底部说明**：语音页原先末尾的「按住型录音期间…」段落，以及窗口全局状态条
  空闲时的默认提示「请按页面提示处理黄色或红色状态。」一并去掉，页面更干净。
- **切回延迟 1.5 秒 → 1.0 秒**：`_PROFILE_RESTORE_DELAY_SECONDS` 由 `1.5` 改为 `1.0`
  （`wetype_control_windows.py`）。仍是「抬键后延迟再切回」以保证收音窗口，只是更短。
- 同步更新相关 QML 结构测试：该项在设备页的断言改为「不在设备页、在语音页」；
  UI 测距页表把该项从设备页移到语音页。
