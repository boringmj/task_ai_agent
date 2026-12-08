"""宿主机命令的护栏:授权信封、静态规则、AI 审查、审计、后台任务生命周期。

它只服务 `tools/host.py` 的 `host_shell` / `host_job`,别的工具不 import 它 ——
这样以后要把这套闸门复用到 desktop 的危险动作上时,搬的是整包,而不是从某个工具里抠。
"""
from __future__ import annotations

from .envelope import Envelope, current, from_env, set_envelope, prompt_section
from .rules import Finding, evaluate, worst
from . import audit, jobs

__all__ = [
    "Envelope", "current", "from_env", "set_envelope", "prompt_section",
    "Finding", "evaluate", "worst", "audit", "jobs",
]
