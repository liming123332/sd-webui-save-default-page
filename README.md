# sd-webui-save-default-page (reForge v2 版)

在 txt2img / img2img 顶栏注入三个按钮，并把生成参数的默认值管理接入 reForge v2 的
预设系统（`modules_forge/user_presets.py`）。

## 按钮

| 按钮 | 功能 |
|---|---|
| 💾 | **保存默认**：把当前页面参数写成 ui-config.json 的启动默认值（Defaults 页 `/value` 键），同时存为命名预设「页面默认」并设为激活（Preset 下拉里可见，可随时一键重套）。保存后自动重载 UI。 |
| ♻️ | **恢复默认**：自动备份 `config.json` / `ui-config.json` 到本扩展 `backups/<时间戳>/`，然后清空 txt2img 与 img2img 的全部默认值键、把激活预设重置为 `None` —— 回到出厂默认。重载 UI 生效。 |
| 🔄 | **卸载模型**：卸载主模型、LoRA 与额外网络，并清理 GPU 缓存。 |

## reForge v2 适配说明

- v2 的预设系统已重做：`shared.opts.forge_preset` → `reForge_preset`（激活的命名预设），
  旧版散键 `{arch}_{t2i|i2i}_*` 被 `presets.json` 命名预设取代，
  `modules_forge/presets.py` / `on_preset_change` 被 `modules_forge/user_presets.py` 取代。
- 本扩展直接读取 `user_presets.tabs`（`bind_script_tab` 绑定的字段名→组件表）拿参数组件，
  不再依赖旧版 elem_id（`txt2img_tools` 等在 v2 已不存在）。
- v2 启动时不会自动套用预设；持久化默认值仍由 ui-config.json 的 Defaults 页承担，
  本扩展直接在服务端写入这些 `/value` 键。
- 事件在 `on_app_started` 接线（此时字段绑定才齐全）。

## 注意

- 提示词不参与保存/恢复（只管生成参数默认值）。
- 「页面默认」预设可在 Settings 顶部 Preset 下拉随时手动重套；
  ♻️ 只取消激活，不删除该预设。
- 配置文件写入限定为 `config.json` 与 `ui-config.json` 两个白名单文件，
  写入前做 `..` 穿越校验。
