"""save-default-page · reForge v2 版

在 txt2img / img2img 的工具行 (粘贴 / 清除 / 样式按钮所在的那一排) 下方独占一行,
注入三个按钮:

  💾 保存默认 —— 把当前页面的生成参数写成 ui-config.json 的启动默认值
                (Defaults 页的 /value 键), 同时存为命名预设「页面默认」并设为激活;
                成功后自动重启 UI (与内置 Reload UI 同一流程), 新默认值立即生效。
  ♻️ 恢复默认 —— 自动备份 config.json / ui-config.json 后, 删掉 💾 管理的全部
                参数的默认值键, 并把激活预设重置为 None, 回到出厂默认。
                备份存于扩展目录 backups/<时间戳>/。
  🔄 卸载显存 —— 走 v2 官方接口 sd_models.unload_model_weights(): 主模型 / 文本
                编码器 / VAE 权重移回内存, 面部修复与视觉模型一并卸载, 再清理
                LoRA 权重缓存。不改动 v2 的模型缓存列表; 下次生成自动装回。
                v2 要到首次生成才把模型装进显存, 之前点它只会提示"没有加载中的模型"。

reForge v2 适配点 (对照旧版):
  - 参数组件直接取 modules_forge/user_presets.py 的 tabs[tab]
    (create_ui 开头 user_presets.reset() 清空, bind_script_tab 重新绑定 字段名→组件)。
  - ui-config.json 的键名不自己拼: 运行时从 app 自己的注册表
    demo.ui_loadsave.component_mapping 反查。Sampler / Family 等内建脚本的组件键带
    customscript/<脚本>/ 前缀 (例如 customscript/sampler.py/txt2img/Sampling steps/value),
    按 "tab/标签/value" 拼出来的键对 Steps 等核心参数根本不会生效。
  - v2 启动时不自动套用预设 (demo.load 只同步下拉框), 持久化默认值由 ui-config.json
    承担; 预设「页面默认」只是便于在 Preset 下拉里一键重套。
  - v2 没有"重载 UI"的轻量途径: Defaults 页写明新默认值需重启 UI, 内置 Reload UI
    实际是 shared.state.request_restart() 服务端重建 + 页面轮询刷新。
    本扩展沿用同一流程, 但轮询的是本扩展在 on_app_started 阶段注册的就绪路由,
    确保所有扩展的路由都已挂好再刷新 (v2 自带的 restart_reload 只等端口监听,
    会早几秒刷新导致部分扩展接口 404)。保存 / 恢复失败时不重启, 状态信息留在页面上;
    有生成任务在跑时也不重启, 以免打断生成。
  - 事件在 on_after_component 内就地接线: gradio 6 的 .click 必须在 Blocks 上下文内
    调用; tabs 要等 bind_script_tab 才有数据 —— 每个组件回调都检查就绪条件。
  - gradio 6 细节: Row 没有 min_width 参数; 链式 .then 的 js 参数名是 js (不是 _js),
    且 js 必须返回与 inputs 等长的数组, 否则服务端函数不会被调用。
"""
import gc
import html
import json
import os
import shutil
import time
from pathlib import Path

import gradio as gr

from modules import script_callbacks, sd_models, shared
from modules.ui_components import ToolButton
from modules_forge import user_presets

EXT_DIR = Path(__file__).resolve().parent.parent
BACKUP_ROOT = (EXT_DIR / "backups").resolve()
PRESET_NAME = "页面默认"          # 每次保存覆盖同名预设, 并设为激活
SAVE_SYMBOL = "💾"
RESTORE_SYMBOL = "♻️"
UNLOAD_SYMBOL = "🔄"
SKIP_FIELDS = {"prompt", "negative_prompt"}   # 提示词不作为默认值保存
STATUS_MS = 1500                 # 请求重启前, 让状态信息在页面上停留的时间
READY_ROUTE = "/sdsp_ready"     # 服务重启完成后才存在的路由, 页面轮询它决定何时刷新 (路由路径必须以 / 开头)
# 注入锚点: v2 的工具行 (modules/ui_toprow.py: f"{id_part}_tools",
# 与粘贴/清除/样式按钮同排); txt2img_toprow 是整轮构建的第一个 toprow,
# 用作"新构建开始"的重置标记 (Restart UI 会整轮重建)。
INJECT_ANCHORS = {"txt2img": "txt2img_tools", "img2img": "img2img_tools"}
RESET_ANCHOR = "txt2img_toprow"

_buttons = {}   # tab -> {"save","restore","unload","out","flag"}
_wired = set()  # 本次 demo 构建已完成接线的 tab
_stale_tabs = {}  # 本轮构建开始时 tabs 里已有的绑定表; 它被重新赋值前不得拿来接线


# ---------------------------------------------------------------------------
# 路径安全: 读写前就地 resolve + 显式拒绝 .. 穿越; 配置写入限两个已知 json
# ---------------------------------------------------------------------------

def _no_traversal(path):
    """resolve 并显式拒绝 .. 穿越; 返回规范化路径。"""
    safe = Path(path).resolve()
    if ".." in safe.parts or ".." in str(safe):
        raise ValueError(f"blocked path traversal: {path!r}")
    return safe


def _ui_config_path():
    raw = getattr(getattr(shared, "cmd_opts", None), "ui_config_file", None)
    if not raw:
        raise ValueError("ui_config_file is not configured")
    return _no_traversal(raw)


def _config_json_path():
    raw = getattr(shared, "config_filename", None)
    if not raw:
        raise ValueError("config_filename is not configured")
    return _no_traversal(raw)


def _load_json(path, what):
    """读取 JSON 对象; 文件不存在返回 {} (缺失键 = 组件出厂默认), 损坏则报错不覆盖。"""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"{what} 不是有效的 JSON, 未做修改: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{what} 的顶层必须是 JSON 对象, 未做修改")
    return data


def _write_json(path, data):
    """先写临时文件再原子替换, 避免写一半崩溃把配置写坏。"""
    tmp = _no_traversal(path.with_name(path.name + ".sdsp.tmp"))
    tmp.write_text(json.dumps(data, indent=4, ensure_ascii=False), encoding="utf8")
    os.replace(tmp, path)


def _html(text):
    safe = html.escape(str(text)).replace("\n", "<br>")
    return (f'<div class="sdsp-status" '
            f'style="font-size:0.85em;line-height:1.35;opacity:0.92">{safe}</div>')


def _status(text):
    """写入状态区并让它显示出来 (空状态区平时隐藏, 不占工具行高度)。"""
    return gr.update(value=_html(text), visible=True)


# ---------------------------------------------------------------------------
# 字段表与 ui-config 键名
# ---------------------------------------------------------------------------

def _tab_fields(tab):
    """本扩展管理的 (字段名, 组件) 列表: v2 绑定表去掉提示词与空项。"""
    tab_comps = user_presets.tabs.get(tab) or {}
    return [(f, c) for f, c in tab_comps.items()
            if c is not None and f not in SKIP_FIELDS]


def _value_keys(components=()):
    """({id(组件): ui-config '/value' 键}, 未跟踪的组件名列表) —— 取自 app 自己的注册表。

    modules/ui_loadsave.py 在 create_ui 末尾把实例挂到 demo.ui_loadsave;
    component_mapping 的键就是 Defaults 页用的键 (含 customscript/… 前缀等规则)。
    不在表里的组件 ui-config 不跟踪 (do_not_save_to_config / 未注册类型)。
    """
    loadsave = getattr(getattr(shared, "demo", None), "ui_loadsave", None)
    mapping = getattr(loadsave, "component_mapping", None)
    if not isinstance(mapping, dict):
        raise RuntimeError("找不到 ui-config 注册表 (demo.ui_loadsave.component_mapping), 请重启 UI 后重试")
    keys = {id(comp): key for key, comp in mapping.items() if key.endswith("/value")}
    missing = [getattr(c, "elem_id", None) or getattr(c, "label", None) or "?"
               for c in components if id(c) not in keys]
    return keys, missing


# ---------------------------------------------------------------------------
# 重启 UI (与内置 Reload UI 同一服务端流程; 页面侧改为等本扩展的就绪路由)
# ---------------------------------------------------------------------------

def _generation_running():
    """shared.state.job 在 begin() 置为任务名、end() 清空, 非空即有生成任务在跑。"""
    try:
        return bool(getattr(shared.state, "job", ""))
    except Exception:
        return False


def _finish_restart(flag):
    """'.then' 的服务端半边: 上一步成功才请求重启 (与内置 Reload UI 相同的调用)。"""
    if str(flag) != "1":
        return
    time.sleep(STATUS_MS / 1000 + 0.5)
    shared.state.request_restart()


def _register_ready_route(demo, app):
    """on_app_started 阶段才注册: 路由出现 = 服务已重建完、各扩展的启动回调已执行。"""
    try:
        app.add_api_route(READY_ROUTE, lambda: {"ok": True}, methods=["GET"], include_in_schema=False)
    except Exception as exc:
        print(f"[save-defaults] ready route not registered: {exc}")


# ---------------------------------------------------------------------------
# 💾 保存默认
# ---------------------------------------------------------------------------

def _save_ui_defaults(components, values):
    """把当前值写成 ui-config.json 默认值; 返回 (写入数, 未跟踪的组件名列表)。"""
    keys, missing = _value_keys(components)
    ui_path = _ui_config_path()
    data = _load_json(ui_path, "ui-config.json")
    changed = 0
    for comp, value in zip(components, values):
        key = keys.get(id(comp))
        if key is None:
            continue
        try:
            json.dumps(value)
        except (TypeError, ValueError):
            continue
        if data.get(key) != value:
            data[key] = value
            changed += 1
    if changed:
        _write_json(ui_path, data)
    return changed, missing


def _restart_note():
    """有生成任务在跑时不自动重启 (request_restart 会打断生成)。"""
    if _generation_running():
        return False, "当前有生成任务在进行, 未自动重启 UI; 任务结束后 Reload UI 或重启生效"
    return True, "正在重启 UI…"


def _make_save_fn(tab, fields, comps):
    def _save(*values):
        try:
            if len(values) != len(comps):
                return _status(f"⚠️ 组件数量不匹配 ({len(values)} vs {len(comps)}), 请重启 UI 后重试"), "0"

            payload = dict(zip(fields, values))
            # capture_from_ui 负责规范化: 剪除模型字段、未开启 Hires 时的 Hires 字段、
            # 等于模型默认值的 shift/ztsnr/mu 等, 得到干净的预设体。
            normalized = user_presets.capture_from_ui(payload, include_models=False)
            notes = []

            try:
                user_presets.upsert_preset(PRESET_NAME, normalized)
                user_presets._persist_active_preset(PRESET_NAME, save_config=True)
                notes.append(f"预设「{PRESET_NAME}」{len(normalized)} 项")
            except Exception as exc:
                notes.append(f"预设写入失败: {exc}")

            try:
                changed, missing = _save_ui_defaults(comps, values)
            except Exception as exc:
                return _status(f"❌ 默认值写入失败: {exc} ({'; '.join(notes)})"), "0"
            notes.append(f"ui-config 默认值 {changed} 键")
            if missing:
                notes.append(f"{len(missing)} 项 ui-config 不跟踪, 仅进了预设")

            restart, tail = _restart_note()
            print(f"[save-defaults] {tab}: saved ({'; '.join(notes)})"
                  + (f"; untracked: {', '.join(missing)}" if missing else ""))
            return _status(f"✅ 已保存为默认值（{'; '.join(notes)}）, {tail}"), ("1" if restart else "0")
        except Exception as exc:
            return _status(f"❌ 保存失败: {exc}"), "0"
    return _save


# ---------------------------------------------------------------------------
# ♻️ 恢复默认
# ---------------------------------------------------------------------------

def _backup_configs():
    """把 config.json / ui-config.json 原样复制到 backups/<时间戳>/, 返回 (时间戳, 已备份名)。"""
    stamp = time.strftime("%Y%m%d_%H%M%S")
    if not stamp or ".." in stamp or "/" in stamp or "\\" in stamp:
        raise ValueError(f"blocked invalid backup stamp: {stamp!r}")
    backup_root = _no_traversal(BACKUP_ROOT)
    backup_dir = _no_traversal(backup_root / stamp)
    if backup_root not in backup_dir.parents:
        raise ValueError(f"backup dir escaped root: {backup_dir}")
    backup_dir.mkdir(parents=True, exist_ok=True)

    backed_up = []
    for label, getter in (("config.json", _config_json_path), ("ui-config.json", _ui_config_path)):
        try:
            src = getter()
        except ValueError:
            continue                      # 未配置该文件: 跳过
        if not src.is_file():
            continue
        dst = _no_traversal(backup_dir / src.name)
        if backup_dir not in dst.parents:
            raise ValueError(f"backup target escaped dir: {dst}")
        if dst.exists():                  # 同一秒内重复点击 / 同名文件: 不覆盖旧备份
            dst = _no_traversal(backup_dir / f"{len(backed_up) + 1}_{src.name}")
        shutil.copyfile(src, dst)
        backed_up.append(label)
    return stamp, backed_up


def _restore_defaults():
    try:
        stamp, backed_up = _backup_configs()
    except Exception as exc:
        return _status(f"❌ 备份失败, 未做任何修改: {exc}"), "0"

    try:
        comps = [c for tab in INJECT_ANCHORS for _, c in _tab_fields(tab)]
        keys, _missing = _value_keys(comps)
        drop = {keys[id(c)] for c in comps if id(c) in keys}

        # 缺失键 = 组件出厂默认; 只删 💾 管理的那些参数, 不动 Defaults 页里的其它设置
        ui_path = _ui_config_path()
        data = _load_json(ui_path, "ui-config.json")
        removed = [k for k in data if k in drop]
        for key in removed:
            del data[key]
        if removed:
            _write_json(ui_path, data)

        # 激活预设重置为 None (预设「页面默认」本身保留, 需要可随时再选)
        try:
            user_presets._persist_active_preset(user_presets.NONE_CHOICE, save_config=True)
            preset_note = f"激活预设重置为 {user_presets.NONE_CHOICE}"
        except Exception as exc:
            preset_note = f"激活预设重置失败: {exc}"

        restart, tail = _restart_note()
        print(f"[save-defaults] restore: ui-config -{len(removed)} keys, {preset_note}, "
              f"backup at backups/{stamp}")
        return _status(f"♻️ 已恢复出厂默认：清空 {len(removed)} 项默认值, {preset_note}。\n"
                       f"原配置已备份到 backups/{stamp}/（{', '.join(backed_up) or '无'}）, {tail}"), \
            ("1" if restart else "0")
    except Exception as exc:
        return _status(f"❌ 恢复出错: {exc}\n"
                       f"原文件已原样备份到 backups/{stamp}/。"), "0"


# ---------------------------------------------------------------------------
# 🔄 卸载显存
# ---------------------------------------------------------------------------

def _vram_free_mb():
    """驱动报告的显存空闲量; comfy 后端持有的权重不在 torch 分配器统计里, 不能用 memory_allocated。"""
    try:
        import torch
        if torch.cuda.is_available():
            return torch.cuda.mem_get_info()[0] / (1024 ** 2)
    except Exception:
        pass
    return None


def _unload_models():
    """走 v2 官方接口卸载; 不改动 model_data.loaded_sd_models (v2 的卸载语义是移回内存)。"""
    notes = []
    before = _vram_free_mb()
    nothing_loaded = False

    try:
        message = str(sd_models.unload_model_weights())
        nothing_loaded = "no model is currently loaded" in message.lower()
        # v2 首次生成前不把模型装进显存, 此时官方接口的原话就是 "No model is currently loaded"
        notes.append("ℹ️ 主模型: 尚未加载" if nothing_loaded else f"🎨 {message}")
    except Exception as exc:
        notes.append(f"⚠️ 主模型卸载失败: {exc}")

    try:
        import networks  # extensions-builtin/Lora; v2 核心同样以顶层名 networks 导入
        networks.purge_networks_from_memory()
        notes.append("🌟 LoRA 权重缓存已清理")
    except Exception as exc:
        notes.append(f"ℹ️ LoRA 缓存未清理: {exc}")

    gc.collect()
    after = _vram_free_mb()
    freed = None
    if before is not None and after is not None:
        freed = after - before
        notes.append(f"💾 显存释放约 {freed:.0f} MB" if freed >= 1 else "💾 显存无变化")

    if nothing_loaded and (freed is None or freed < 1):
        title = "ℹ️ 当前没有加载中的模型, 无需卸载（首次生成时才会把模型装进显存）"
    else:
        title = "🎯 已从显存卸载所有模型（权重保留在内存, 下次生成自动装回）"
    text = title + "\n" + "\n".join(f"  {n}" for n in notes)
    print(f"[save-defaults] {text}")
    return _status(text)


# ---------------------------------------------------------------------------
# UI 注入与事件接线
# ---------------------------------------------------------------------------

# .then 步骤的前端半边: 上一步成功 (flag == '1') 才在 STATUS_MS 后隐藏页面并轮询就绪路由,
# 路由出现 (= 服务重建完、各扩展路由已挂好) 再刷新; 失败则什么都不做, 状态信息留着。
# gradio 要求 js 返回与 inputs 等长的数组, 否则服务端函数不会被调用。
_RESTART_JS = f"""
function(flag){{
    if (flag !== '1') return [flag];
    setTimeout(function(){{
        if (typeof reforgeDrafts !== 'undefined' && reforgeDrafts && reforgeDrafts.stop) {{
            try {{ reforgeDrafts.stop(); }} catch (e) {{}}
        }}
        for (const child of Array.from(document.body.children)) {{ child.style.display = 'none'; }}
        document.body.insertAdjacentHTML('beforeend',
            '<h1 style="font-family:monospace;margin-top:20%;color:lightgray;text-align:center;">Reloading...</h1>');
        const started = Date.now();
        const poll = function(){{
            if (Date.now() - started > 90000) {{ location.reload(); return; }}
            fetch('{READY_ROUTE.lstrip("/")}', {{cache: 'no-store'}})
                .then(function(r){{
                    if (r.ok) {{ setTimeout(function(){{ location.reload(); }}, 1000); }}
                    else {{ setTimeout(poll, 500); }}
                }})
                .catch(function(){{ setTimeout(poll, 500); }});
        }};
        setTimeout(poll, 2000);
    }}, {STATUS_MS});
    return [flag];
}}
"""

# 工具行 (右侧操作栏, 固定约 320px 宽) 原本就接近占满: 三个按钮挤进同一行会把
# "套用样式" 挤到下一行。这里让按钮排独占一行并排到行尾, 原有按钮布局保持不变。
_SDSP_CSS = """
.sdsp-defaults-line { order: 99; flex-basis: 100%; width: 100%; flex-wrap: wrap; align-items: center; gap: 6px; }
.sdsp-defaults-line .sdsp-defaults-buttons { flex: 0 0 auto; }
.sdsp-defaults-line .sdsp-status { min-width: 0; overflow-wrap: anywhere; }
"""


def _inject(component, tab):
    with component:
        gr.HTML(f"<style>{_SDSP_CSS}</style>", visible="hidden", elem_id=f"{tab}_sdsp_style")
        with gr.Row(elem_classes=["sdsp-defaults-line"], variant="compact", equal_height=False):
            with gr.Row(elem_classes=["sdsp-defaults-buttons"], variant="compact", equal_height=False):
                save_btn = ToolButton(value=SAVE_SYMBOL, elem_id=f"{tab}_sdsp_save",
                                      tooltip="把当前页面参数保存为默认值（保存后自动重启 UI）")
                restore_btn = ToolButton(value=RESTORE_SYMBOL, elem_id=f"{tab}_sdsp_restore",
                                         tooltip="恢复出厂默认值：清空保存过的默认值（自动备份当前配置）")
                unload_btn = ToolButton(value=UNLOAD_SYMBOL, elem_id=f"{tab}_sdsp_unload",
                                        tooltip="从显存卸载所有模型以释放显存（权重保留在内存）")
            out = gr.HTML("", elem_id=f"{tab}_sdsp_out", visible="hidden")
        # 隐藏标记: 上一步成功与否, 交给 .then 的服务端 / 前端两边判断是否重启
        flag = gr.Textbox(value="0", visible="hidden", elem_id=f"{tab}_sdsp_restart_flag")
    _buttons[tab] = {"save": save_btn, "restore": restore_btn,
                     "unload": unload_btn, "out": out, "flag": flag}


def _after_component(component, **kwargs):
    eid = getattr(component, "elem_id", None)

    # 整轮构建的第一个 toprow = 新构建起点, 清掉上一轮 (Restart UI 重建) 的残留。
    # v2 的 create_ui 开头会 user_presets.reset(); 这里再记下当时残留的绑定表,
    # 防止在本轮 bind_script_tab 之前把事件绑到上一轮的旧组件上。
    if eid == RESET_ANCHOR:
        _buttons.clear()
        _wired.clear()
        _stale_tabs.clear()
        _stale_tabs.update(user_presets.tabs)

    for tab, anchor in INJECT_ANCHORS.items():
        if eid == anchor:
            _inject(component, tab)

    # 就地接线: 本回调由 UI 构建过程调用, 处于 Blocks 上下文内 (gradio 6 的
    # .click 禁止在上下文外调用); 而 user_presets.tabs 要等 ui.py 里的
    # bind_script_tab 才有数据 —— 因此每个组件回调都检查就绪条件,
    # 注入与绑定两者齐备时立即绑定一次。
    for tab in INJECT_ANCHORS:
        btns = _buttons.get(tab)
        if not btns or tab in _wired:
            continue
        tab_comps = user_presets.tabs.get(tab)
        if tab_comps is None or tab_comps is _stale_tabs.get(tab):
            continue
        pairs = [(f, c) for f, c in tab_comps.items()
                 if c is not None and f not in SKIP_FIELDS]
        if not pairs:
            continue
        _wired.add(tab)
        fields = [f for f, _ in pairs]
        comps = [c for _, c in pairs]

        btns["save"].click(
            fn=_make_save_fn(tab, fields, comps),
            inputs=comps,
            outputs=[btns["out"], btns["flag"]],
            show_progress="hidden",
        ).then(fn=_finish_restart, js=_RESTART_JS, inputs=[btns["flag"]], outputs=[],
               show_progress="hidden")

        btns["restore"].click(
            fn=_restore_defaults, inputs=[], outputs=[btns["out"], btns["flag"]],
            show_progress="hidden",
        ).then(fn=_finish_restart, js=_RESTART_JS, inputs=[btns["flag"]], outputs=[],
               show_progress="hidden")

        btns["unload"].click(fn=_unload_models, inputs=[], outputs=[btns["out"]],
                             show_progress="hidden")
        print(f"[save-defaults] wired {tab}: {len(fields)} fields")


script_callbacks.on_after_component(_after_component, name="save-defaults-button-inject")
script_callbacks.on_app_started(_register_ready_route, name="save-defaults-ready-route")
