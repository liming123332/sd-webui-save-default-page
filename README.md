# sd-webui-save-default-page (reForge v2 版)

在 txt2img / img2img 的工具行（📋 📁 ♻️ 🎨 … 那一行）正下方单独一行、靠右注入三个按钮，
并把生成参数的默认值管理接入 reForge v2 的预设系统（`modules_forge/user_presets.py`）。

## 按钮

| 按钮 | 功能 |
|---|---|
| 💾 | **保存默认**：把当前页面参数写成 ui-config.json 的启动默认值（Defaults 页的 `/value` 键），同时存为命名预设「页面默认」并设为激活（Preset 下拉里可见，可随时手动重套）。保存后自动重载 UI；有生成任务在跑时只保存、不重启，并给出提示。 |
| ♻️ | **恢复出厂默认**：先把 `config.json` / `ui-config.json` 原样备份到本扩展的 `backups/<时间戳>/`，再清空 txt2img 与 img2img 两个页签里 💾 管理的全部默认值键、把激活预设重置为 `None`，然后重载 UI。与默认值无关的其它 ui-config 键不动。 |
| 🔄 | **卸载模型**：走 v2 官方接口 `sd_models.unload_model_weights()` 把主模型权重移回内存（下次生成自动装回），再清 LoRA 权重缓存并 GC；按驱动统计报告释放了多少显存。不重载 UI。首次生成之前模型本来就不在显存里，此时只给提示。 |

按钮下面有一行状态信息，保存/恢复/卸载的结果都显示在那里，平时隐藏不占位。

## reForge v2 适配说明

- v2 的预设系统已重做：`shared.opts.forge_preset` → `reForge_preset`（激活的命名预设），
  旧版散键 `{arch}_{t2i|i2i}_*` 被 `presets.json` 命名预设取代，
  `modules_forge/presets.py` / `on_preset_change` 被 `modules_forge/user_presets.py` 取代。
- 参数组件取自 `user_presets.tabs`（`bind_script_tab` 绑定的字段名 → 组件表）；
  事件在 `on_after_component` 里接线，等该页签的字段绑定齐全后再接，每次 UI 重建都会重新接。
- 写 ui-config 用的键名从 `demo.ui_loadsave.component_mapping`（v2 自己的 Defaults 注册表）查出来，
  与 Defaults 页写的是同一套键；内置脚本组件的键带 `customscript/<脚本>/` 前缀
  （例如 Steps 实际是 `customscript/sampler.py/txt2img/Sampling steps/value`），
  按旧的 `txt2img/Steps/value` 猜是写不生效的。不在注册表里的组件只进预设。
- v2 启动时不会自动套用预设；持久化默认值仍由 ui-config.json 承担。
- 重载走 v2 内置的 `shared.state.request_restart()`（与设置页 Reload UI 同一条路，进程不退出）。
  v2 自带的重载脚本只探测内置 ping，会在扩展路由挂好之前刷新页面，
  导致 `/physton_prompt/*` 之类的请求 404；本扩展自己注册 `/sdsp_ready` 路由，
  页面轮询到它出现（= UI 与扩展路由都已就绪）再刷新，90 秒兜底强刷。
- ♻️ 重启后 v2 的 `dump_defaults()` 会把被清掉的键按出厂值重新写回，最终效果就是出厂默认。
- gradio 6 细节：`Row` 没有 `min_width`；`.then()` 用 `js=` 而不是 `_js=`；
  js 函数必须返回与 inputs 等长的数组，否则服务端函数不会被调用。

## 注意

- 提示词不参与保存/恢复（只管生成参数默认值）。
- 「页面默认」预设可在 Settings 顶部 Preset 下拉随时手动重套；♻️ 只取消激活，不删除该预设。
- 配置文件路径限定为 `config.json` 与 `ui-config.json`（跟随 `--ui-settings-file` / `--ui-config-file`），
  读取前做 `..` 穿越校验；写入先写临时文件再原子替换，JSON 损坏时直接报错、不动原文件。
