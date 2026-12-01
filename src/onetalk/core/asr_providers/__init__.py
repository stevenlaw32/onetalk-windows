# -*- coding: utf-8 -*-
"""多服务商 ASR Provider 注册表。

get_provider(name, credentials) → ASRProvider 实例。
Provider 模块惰性 import（dashscope 等 SDK 只在实际用到时加载）。
register_provider() 供测试注入 FakeProvider（生产代码不调用）。
"""
from .base import (  # noqa: F401  —— 供上层 from asr_providers import ... 使用
    ASRCapabilities, ASREventSink, ASRProvider, ASRSessionConfig, ASRStreamSession,
)

_EXTRA_REGISTRY = {}   # name → factory(credentials) （测试用）


def register_provider(name, factory):
    _EXTRA_REGISTRY[name] = factory


def unregister_provider(name):
    _EXTRA_REGISTRY.pop(name, None)


def get_provider(name, credentials=None):
    """按名称取 Provider 实例。credentials 为该服务商的凭证字典
    （aliyun: {"api_key": ...}；tencent: {"app_id","secret_id","secret_key"}）。
    实例无跨会话状态，每次新建。"""
    if name in _EXTRA_REGISTRY:
        return _EXTRA_REGISTRY[name](credentials or {})
    if name == "aliyun":
        from .aliyun import AliyunProvider
        return AliyunProvider(**(credentials or {}))
    if name == "tencent":
        from .tencent import TencentProvider
        return TencentProvider(**(credentials or {}))
    raise ValueError(f"unknown ASR provider: {name}")
