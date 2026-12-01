# -*- coding: utf-8 -*-
"""config.json 多服务商结构迁移（M2.1）。

目标结构（FullUI多服务商设置改造方案 §3.1）：
    "asr": {
      "provider_primary": "aliyun",  "model_primary":  "fun-asr-...",
      "provider_secondary": "aliyun", "model_secondary": "paraformer-...",
      "providers": {
        "aliyun": {"credentials": {"api_key": "sk-..."}}
      }
    }

⚠️ 与设计稿伪代码（§3.2）的刻意偏差——**非破坏性迁移**：
- 仍受支持的旧顶层字段（provider/api_key/asr_model_*）保留；
- 已移除供应商的 rpa_* 字段和 provider 选择会清理并回退阿里默认模型；
- ~/.onetalk/asr_config.json **不改名 .bak**、不删除。
原因：用户日常使用的旧版正式包仍从旧字段/旧文件读取配置，dev 分支与正式包
共享 ~/.onetalk，破坏性迁移会立刻打断正式包。新代码只读 asr 节（读取入口唯一），
保存接口双写新旧两处维持共存；旧字段的清除推迟到 M4 重新打包切换后（M6 清理）。

迁移为纯函数，便于离线单测（TC-C 组）。
"""
import copy

DEFAULT_MODEL = "fun-asr-realtime-2026-02-28"
DEFAULT_SECONDARY_MODEL = "paraformer-realtime-v2"
REMOVED_RPA_KEYS = (
    "rpa_asr_url",
    "rpa_llm_url",
    "rpa_llm_key",
    "rpa_llm_key_masked",
    "has_rpa_key",
)


def normalize_removed_providers(cfg):
    """Remove persisted RPA selections while preserving unrelated user settings."""
    asr = cfg.get("asr")
    if not isinstance(asr, dict):
        return cfg, False

    changed = False
    result = copy.deepcopy(cfg)
    asr = result["asr"]
    providers = asr.get("providers")
    if isinstance(providers, dict) and "rpa" in providers:
        providers.pop("rpa", None)
        changed = True

    stale_legacy_provider = result.get("provider") == "rpa"
    for key in REMOVED_RPA_KEYS:
        if key in result:
            result.pop(key, None)
            changed = True

    if asr.get("provider_primary") == "rpa":
        asr["provider_primary"] = "aliyun"
        asr["model_primary"] = DEFAULT_MODEL
        result["asr_model_primary"] = DEFAULT_MODEL
        changed = True
    if asr.get("provider_secondary") == "rpa":
        asr["provider_secondary"] = "aliyun"
        asr["model_secondary"] = DEFAULT_SECONDARY_MODEL
        result["asr_model_secondary"] = DEFAULT_SECONDARY_MODEL
        changed = True
    if stale_legacy_provider:
        result["provider"] = asr.get("provider_primary") or "aliyun"
        result["asr_model_primary"] = asr.get("model_primary") or DEFAULT_MODEL
        changed = True
    return (result, True) if changed else (cfg, False)


def migrate_config(cfg, asr_cfg=None, env=None):
    """把旧顶层字段迁移为 asr 节。返回 (new_cfg, changed)。

    cfg:     config.json 解析结果（可为空 dict）
    asr_cfg: ~/.onetalk/asr_config.json 解析结果（可为 None）
    env:     环境变量 dict（取 DASHSCOPE_API_KEY 兜底）

    幂等：已有 "asr" 键只清理已移除的 RPA 选择，其余原样返回。
    api_key 优先级 = asr_config.json > config.json > env——与旧运行时
    get_asr_api_key() 的实际生效优先级一致（asr_config 覆盖全局 Key；
    设计稿伪代码写反了这一层，以旧运行时行为为准）。
    """
    if not isinstance(cfg, dict):
        cfg = {}
    if isinstance(cfg.get("asr"), dict):
        return normalize_removed_providers(cfg)

    cfg = copy.deepcopy(cfg)
    cfg.pop("asr", None)
    asr_cfg = asr_cfg or {}
    env = env or {}

    provider_primary = cfg.get("provider") or "aliyun"
    removed_legacy_rpa = provider_primary == "rpa"
    if removed_legacy_rpa:
        provider_primary = "aliyun"
    model_primary = (
        DEFAULT_MODEL
        if removed_legacy_rpa
        else cfg.get("asr_model_primary") or DEFAULT_MODEL
    )

    model_secondary = cfg.get("asr_model_secondary") or DEFAULT_SECONDARY_MODEL

    api_key = (asr_cfg.get("api_key")
               or cfg.get("api_key")
               or env.get("DASHSCOPE_API_KEY", "")
               or "")

    cfg["asr"] = {
        "provider_primary": provider_primary,
        "provider_secondary": "aliyun",
        "model_primary": model_primary,
        "model_secondary": model_secondary,
        "providers": {
            "aliyun": {"credentials": {"api_key": api_key}},
        },
    }
    if removed_legacy_rpa:
        cfg["provider"] = "aliyun"
        cfg["asr_model_primary"] = DEFAULT_MODEL
    for key in REMOVED_RPA_KEYS:
        cfg.pop(key, None)
    return cfg, True


def sync_legacy_fields_into_asr(cfg, incoming):
    """保存接口的双写辅助：incoming（旧字段命名的部分更新）中出现的
    ASR 相关字段，镜像写入 cfg["asr"] 节，保持新旧两处一致。

    过渡期约定：旧界面（Lite 弹窗 / Full UI 模型栏 / ASR 设置页）仍按旧字段名
    提交；本函数保证 asr 节同步更新，新代码读 asr 节即可拿到最新值。
    返回 cfg（原地修改）。
    """
    asr = cfg.get("asr")
    if not isinstance(asr, dict):
        return cfg
    providers = asr.setdefault("providers", {})

    if incoming.get("api_key"):
        providers.setdefault("aliyun", {}).setdefault("credentials", {})["api_key"] = \
            incoming["api_key"]
    if incoming.get("provider"):
        if incoming["provider"] == "rpa":
            asr["provider_primary"] = "aliyun"
            asr["model_primary"] = DEFAULT_MODEL
        else:
            asr["provider_primary"] = incoming["provider"]
    if incoming.get("asr_model_primary") and incoming.get("provider") != "rpa":
        asr["model_primary"] = incoming["asr_model_primary"]
        # provider 与 model 不匹配时不在写入端猜测，由读取端
        # get_configured_asr_channels() 校验回退兜底
    if incoming.get("asr_model_secondary"):
        asr["model_secondary"] = incoming["asr_model_secondary"]
    return cfg


def sync_asr_into_legacy_fields(cfg):
    """反向双写：asr 节 → 旧顶层字段（provider/api_key/asr_model_*）。

    新接口 /api/asr/config 写入 asr 节后调用，保持旧版正式包读到的旧字段
    与新配置一致（过渡期，M6 随旧字段一起删除）。返回 cfg（原地修改）。
    """
    asr = cfg.get("asr")
    if not isinstance(asr, dict):
        return cfg
    providers = asr.get("providers", {})
    providers.pop("rpa", None)
    if asr.get("provider_primary") == "rpa":
        asr["provider_primary"] = "aliyun"
        asr["model_primary"] = DEFAULT_MODEL
    if asr.get("provider_secondary") == "rpa":
        asr["provider_secondary"] = "aliyun"
        asr["model_secondary"] = DEFAULT_SECONDARY_MODEL
    for key in REMOVED_RPA_KEYS:
        cfg.pop(key, None)
    if asr.get("provider_primary"):
        cfg["provider"] = asr["provider_primary"]
    if asr.get("model_primary"):
        cfg["asr_model_primary"] = asr["model_primary"]
    if asr.get("model_secondary") and asr.get("provider_secondary") == "aliyun":
        cfg["asr_model_secondary"] = asr["model_secondary"]
    aliyun_key = providers.get("aliyun", {}).get("credentials", {}).get("api_key")
    if aliyun_key:
        cfg["api_key"] = aliyun_key
    return cfg
