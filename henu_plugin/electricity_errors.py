"""Private operator diagnostics and copyable feedback for electricity queries."""
from functools import cache
import hashlib
import logging
from pathlib import Path
import re
import sys
from traceback import walk_tb
from datetime import datetime, timezone
from uuid import uuid4

from campus_core import electricity_client as ec

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]


@cache
def _source_version(filename):
    try:
        manifest = (ROOT / "manifest.yaml").read_text(encoding="utf-8")
        version = re.search(r"^\s*version:\s*(\S+)", manifest, re.M)[1]
        digest = hashlib.sha256(Path(filename).read_bytes()).hexdigest()[:12]
        return f"{version}/{digest}"
    except (OSError, TypeError):
        return "unknown"


def reply_feedback_id(number=303):
    return f"电费-{number}-{uuid4().hex[:16].upper()}"


def failure(exc, *, registration=False, ticket=None, delivery_unknown=False, feedback_id=None):
    if delivery_unknown:
        number, code, wording = 303, "electricity_reply_unknown", "QQ 回信送达待确认，已保留票据。"
    elif ticket is not None:
        number, code, wording = 302, "electricity_reply_record", "电费回信记录损坏，已留存待管理员处理。"
    elif registration:
        number, code, wording = 101, "electricity_busy", "这次没能排进队列，请联系管理员。"
    elif isinstance(exc, (TimeoutError, ec.ElectricityTimeout)):
        number, code, wording = 102, "electricity_timeout", "本次电费查询超时，请稍后再试。"
        if isinstance(exc, ec.ElectricityTimeout) and "刷新电费登录态" in str(exc):
            wording = str(exc)
    elif isinstance(exc, ec.ElectricityAuthError):
        number, code, wording = 201, "electricity_auth", "电费查询的登录态已失效，请联系管理员重新导入。"
    elif isinstance(exc, PermissionError):
        number, code, wording = 301, "electricity_permission", "机器人缺少文件权限，请联系管理员。"
    else:
        number, code = 999, "electricity_error"
        wording = str(exc) if isinstance(exc, ec.ElectricityError) else "电费查询失败，请联系管理员。"

    feedback = feedback_id or reply_feedback_id(number)
    sites = [(Path(frame.f_code.co_filename), frame.f_code.co_name, line)
             for frame, line in walk_tb(exc.__traceback__)
             if Path(frame.f_code.co_filename).is_relative_to(ROOT)]
    if not sites:
        caller = sys._getframe(1)
        sites.append((Path(caller.f_code.co_filename), caller.f_code.co_name, caller.f_lineno))
    file, _, _ = sites[-1]
    location = " > ".join(f"{p.name}.{name}:{line}" for p, name, line in sites)
    # Only fixed application messages and exception metadata. Never print exception args from I/O.
    log.warning("feedback=%s time=%s version=%s file=%s steps=%s cause=%s errno=%s ticket=%s reason=%s",
                feedback, datetime.now(timezone.utc).isoformat(), _source_version(str(file)),
                file.relative_to(ROOT) if file.is_relative_to(ROOT) else file.name,
                location, type(exc).__name__, getattr(exc, "errno", None), ticket, wording)
    return {"success": False, "error_code": code, "feedback_id": feedback, "msg": wording,
            "reply_text": f"{wording}\n反馈号：{feedback}"}
