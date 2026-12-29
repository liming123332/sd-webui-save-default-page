"""save-default-page · reForge v2 版

在 txt2img / img2img 顶栏注入三个按钮:

  💾 保存默认 —— 把当前页面参数写成 ui-config.json 的启动默认值
                (Defaults 页 /value 键), 同时存为命名预设「页面默认」并设为激活。
  ♻️ 恢复默认 —— 自动备份 config.json / ui-config.json 后, 清空 txt2img 与
                img2img 的全部 /value 默认值并把激活预设重置为 None,
                回到出厂默认状态。备份存于扩展目录 backups/<时间戳>/。
  🔄 卸载模型 —— 卸载主模型 / LoRA / 额外网络并清理 GPU 缓存。

reForge v2 适配点 (对照旧版):
  - 参数组件直接取 modules_forge/user_presets.py 的 tabs[tab]
    (bind_script_tab 已完成 字段名→组件 绑定); 旧版依赖的 elem_id 表
    (txt2img_tools / txt2img_sampling ...) 在 v2 已不存在。
  - 选项名 shared.opts.forge_preset 已改为 reForge_preset; 旧版散键
    {arch}_{t2i|i2i}_* 机制被 presets.json 命名预设取代。
  - v2 启动时不自动套用预设, 持久化默认值仍由 ui-config.json 的
    Defaults 页 (/value 键) 承担 —— 本扩展直接在服务端写入这些键。
  - 事件在 on_app_started 接线: UI 构建完成后 tabs 绑定数据才齐全。
"""
import gc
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
# tab -> v2 顶栏容器 elem_id (modules/ui_toprow.py: f"{id_part}_toprow")
TABS = {
    "txt2img": "txt2img_toprow",
    "img2img": "img2img_toprow",
}

_buttons = {}   # tab -> {"save": btn, "restore": btn, "unload": btn, "out": html}
_wired = set()  # 本次 demo 构建已完成接线的 tab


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


# ---------------------------------------------------------------------------
# 💾 保存默认
# ---------------------------------------------------------------------------

def _make_save_fn(tab):
    def _save(*values):
        tab_comps = user_presets.tabs.get(tab, {})
        fields = [f for f, comp in tab_comps.items()
                  if comp is not None and f not in SKIP_FIELDS]
        if len(values) != len(fields):
            return f"⚠️ 组件数量不匹配 ({len(values)} vs {len(fields)}), 请重载 UI 后重试"

        payload = dict(zip(fields, values))
        # capture_from_ui 负责规范化: 剪除模型字段、未开启 Hires 时的 Hires 字段、
        # 等于模型默认值的 shift/ztsnr/mu 等, 得到干净的预设体。
        normalized = user_presets.capture_from_ui(payload, include_models=False)
        try:
            user_presets.upsert_preset(PRESET_NAME, normalized)
            user_presets._persist_active_preset(PRESET_NAME, save_config=True)
        except Exception as e:
            return f"❌ 预设写入失败: {e}"

        comps = [tab_comps[f] for f in fields]
        changed = _write_defaults(tab, fields, comps, values)
        print(f"[save-defaults] {tab}: preset '{PRESET_NAME}' saved "
              f"({len(normalized)} fields), ui-config defaults updated ({changed} keys)")
        return (f"✅ 已保存为默认值并写入预设「{PRESET_NAME}」"
                f"（{len(normalized)} 项参数, ui-config {changed} 键）, 重载 UI 后生效")
    return _save


def _write_defaults(tab, fields, comps, values):
    """把当前值写成 ui-config.json 的 {tab}/{label}/value 默认值。

    键名与 modules/ui_loadsave.py 的 f"{parent}/{label}" 约定一致,
    直接服务端写入, 不再依赖旧版 JS 点击 ui_defaults_apply 的绕路。
    """
    ui_path = _ui_config_path()
    data = _load_json(ui_path)
    changed = 0
    for field, comp, value in zip(fields, comps, values):
        label = getattr(comp, "label", None)
        if not label or ".." in str(label):
            continue
        key = tab + "/" + label + "/value"
        if data.get(key) != value:
            data[key] = value
            changed += 1
    if changed:
        ui_path.write_text(json.dumps(data, indent=4, ensure_ascii=False), encoding="utf8")
    return changed


# ---------------------------------------------------------------------------
# ♻️ 恢复默认 (新增功能)
# ---------------------------------------------------------------------------

def _backup_configs():
    """把 config.json / ui-config.json 复制到 backups/<时间戳>/, 返回 (时间戳, 已备份名)。"""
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
            continue
        dst = _no_traversal(backup_dir / src.name)
        if backup_dir not in dst.parents:
            raise ValueError(f"backup target escaped dir: {dst}")
        shutil.copyfile(src, dst)
        backed_up.append(label)
    return stamp, backed_up


def _restore_defaults():
    """回到出厂默认: 清空 txt2img/img2img 全部 /value 默认键 + 激活预设置 None。

    会把当前 config.json / ui-config.json 备份到扩展目录 backups/<时间戳>/,
    恢复错了可以从备份手工还原。
    """
    stamp, backed_up = _backup_configs()

    # 1. ui-config: 清空两个页签的全部默认值键 (缺失键 = 组件出厂默认)
    removed = 0
    ui_path = _ui_config_path()
    data = _load_json(ui_path)
    for key in [k for k in data
                if k.startswith(("txt2img/", "img2img/")) and k.endswith("/value")]:
        del data[key]
        removed += 1
    if removed:
        ui_path.write_text(json.dumps(data, indent=4, ensure_ascii=False), encoding="utf8")

    # 2. 激活预设重置为 None (预设「页面默认」本身保留, 需要可随时再选)
    try:
        user_presets._persist_active_preset(user_presets.NONE_CHOICE, save_config=True)
        preset_note = "激活预设已重置为 None"
    except Exception as e:
        preset_note = f"激活预设重置失败: {e}"

    print(f"[save-defaults] restore: ui-config -{removed} keys, preset->None, "
          f"backup at backups/{stamp}")
    return (f"♻️ 已恢复出厂默认（清空 {removed} 项默认值, {preset_note}）。\n"
            f"原配置已备份: backups/{stamp}/（{', '.join(backed_up) or '无'}）, 重载 UI 后生效")


# ---------------------------------------------------------------------------
# 🔄 卸载模型
# ---------------------------------------------------------------------------

def _unload_models():
    try:
        print("🔄 开始安全卸载模型...")
        items = []

        # 1. 主模型
        try:
            model = getattr(shared, "sd_model", None)
            if model is not None:
                info = getattr(model, "sd_checkpoint_info", None)
                current = getattr(info, "title", None) or getattr(model, "filename", None) or "当前主模型"
                sd_models.unload_model_weights()
                items.append(f"🎨 主模型: {current}")
            else:
                items.append("ℹ️ 没有已加载的主模型")
        except Exception as e:
            items.append(f"⚠️ 主模型卸载失败: {e}")

        # 2. 多模型缓存列表
        try:
            loaded = getattr(sd_models.model_data, "loaded_sd_models", None)
            if loaded:
                items.append(f"📋 模型缓存 ({len(loaded)} 个)")
                del loaded[:]
        except Exception:
            pass

        # 3. LoRA 与额外网络
        try:
            import networks
            lora_n = len(getattr(networks, "loaded_networks", []) or [])
            if lora_n:
                items.append(f"🌟 LoRA ({lora_n} 个)")
            for attr in ("loaded_networks", "networks_in_memory", "loaded_bundle_embeddings"):
                container = getattr(networks, attr, None)
                if container is not None:
                    container.clear()
        except ImportError:
            pass
        except Exception:
            pass

        try:
            from modules import extra_networks

            class _Dummy:
                pass

            for name, net in list(extra_networks.extra_network_registry.items()):
                try:
                    net.deactivate(_Dummy())
                except Exception:
                    pass
        except Exception:
            pass

        # 4. GPU 缓存 + GC
        try:
            import torch
            if torch.cuda.is_available():
                before = torch.cuda.memory_allocated() / (1024 ** 2)
                torch.cuda.empty_cache()
                torch.cuda.synchronize()
                freed = before - torch.cuda.memory_allocated() / (1024 ** 2)
                if freed > 1:
                    items.append(f"💾 GPU 缓存 (释放 {freed:.1f} MB)")
        except Exception:
            pass
        gc.collect()

        if not items:
            return "ℹ️ 没有发现需要卸载的内容"
        detail = "\n".join(f"  ✅ {i}" for i in items)
        result = f"🎯 模型卸载完成！\n{detail}"
        print(result)
        return result
    except Exception as e:
        msg = f"❌ 卸载模型时出错: {e}"
        print(msg)
        return msg


# ---------------------------------------------------------------------------
# UI 注入与事件接线
# ---------------------------------------------------------------------------

_RELOAD_JS = """
function(){
    const app = gradioApp();
    const clickById = (id) => { const el = app.getElementById(id); if(el){ el.click(); return true; } return false; };
    if (clickById('settings_reload_ui') || clickById('settings_restart_gradio')) return;
    const btns = app.querySelectorAll('[role=button],button');
    for (const b of btns){
        const t = (b.innerText || '').trim();
        if (t === 'Reload UI' || t === '重载UI'){ b.click(); return; }
    }
}
"""


def _inject(component, tab):
    with component:
        with gr.Row(elem_classes=["sdsp-defaults-buttons"], variant="compact", equal_height=False):
            save_btn = ToolButton(value=SAVE_SYMBOL, elem_id=f"{tab}_sdsp_save",
                                  tooltip="把当前页面参数保存为默认值")
            restore_btn = ToolButton(value=RESTORE_SYMBOL, elem_id=f"{tab}_sdsp_restore",
                                     tooltip="恢复出厂默认值（自动备份当前配置）")
            unload_btn = ToolButton(value=UNLOAD_SYMBOL, elem_id=f"{tab}_sdsp_unload",
                                    tooltip="从缓存和内存中卸载所有模型")
            out = gr.HTML("", elem_id=f"{tab}_sdsp_out")
    _buttons[tab] = {"save": save_btn, "restore": restore_btn,
                     "unload": unload_btn, "out": out}


def _after_component(component, **kwargs):
    eid = getattr(component, "elem_id", None)
    for tab, anchor in TABS.items():
        if eid == anchor:
            _inject(component, tab)


def _wire(demo, *args, **kwargs):
    """UI 构建完成后接线: 此时 user_presets.tabs 已由 bind_script_tab 填好。

    on_app_started 回调会传入 (demo, app), 这里用 *args 兼容两种签名。
    """
    _wired.clear()
    for tab, anchor in TABS.items():
        btns = _buttons.get(tab)
        tab_comps = user_presets.tabs.get(tab)
        if not btns or not tab_comps or tab in _wired:
            continue
        fields = [f for f, comp in tab_comps.items()
                  if comp is not None and f not in SKIP_FIELDS]
        if not fields:
            continue
        _wired.add(tab)

        comps = [tab_comps[f] for f in fields]
        btns["save"].click(
            fn=_make_save_fn(tab),
            inputs=comps,
            outputs=[btns["out"]],
            show_progress="hidden",
        ).then(fn=None, _js=_RELOAD_JS, show_progress="hidden")

        btns["restore"].click(fn=_restore_defaults, inputs=[], outputs=[btns["out"]]) \
            .then(fn=None, _js=_RELOAD_JS, show_progress="hidden")
        btns["unload"].click(fn=_unload_models, inputs=[], outputs=[btns["out"]])
        print(f"[save-defaults] wired {tab}: {len(fields)} fields")


script_callbacks.on_after_component(_after_component, name="save-defaults-button-inject")
script_callbacks.on_app_started(_wire, name="save-defaults-button-wire")
