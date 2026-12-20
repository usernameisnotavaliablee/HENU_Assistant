"""宿舍剩余电量。可单独以 stdio 启动，也可注册到校园 MCP 服务。"""

import asyncio
import os
import shlex
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from campus_core import electricity_client as ec
from campus_core.electricity_meter import MeterLookupError, parse_meter_text

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
QUERY_SECONDS = 20.0
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="electricity-mcp")


def context_path(env_file=ENV_FILE, *, required=True) -> Path | None:
    """运营者导入的云缴费上下文；相对路径以插件根目录为准。"""
    value = os.environ.get("HENU_ELECTRICITY_CONTEXT", "")
    if not value:
        try:
            lines = env_file.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            lines = ()
        except UnicodeError:
            raise ec.ElectricityInputError(
                "无法按 UTF-8 读取电费配置，请联系管理员。"
            ) from None
        for line in lines:
            key, sep, raw = line.partition("=")
            if sep and key.strip() == "HENU_ELECTRICITY_CONTEXT":
                try:
                    value = (shlex.split(raw, comments=True) or [""])[0]
                except ValueError:
                    raise ec.ElectricityInputError(
                        "电费配置 HENU_ELECTRICITY_CONTEXT 的引号不完整，请联系管理员。"
                    ) from None
    if value.strip():
        return env_file.parent / Path(value.strip()).expanduser()
    if required:
        raise ec.ElectricityInputError("电费查询尚未配置，请联系管理员。")
    return None


async def electricity_query(
    address: Annotated[str, Field(min_length=1, max_length=100, description="宿舍地址，例如 东苑26 638、东苑26638、二斋2301")],
    meter: Literal["aircon", "lighting", "both"] | None = None,
    floor: Annotated[str, Field(min_length=1, max_length=12)] | None = None,
) -> dict[str, Any]:
    """查询宿舍剩余电量。默认查全部可用表，aircon 为空调，lighting 为照明，both 要求双表。
    有重名时请用户确认 candidates 中的地址，再将 command_text 作为 address 重查。
    """
    progress = ec.MeterProgress()
    try:
        room = parse_meter_text(address)
        if floor is not None:
            floor = ec._floor(floor)
            if not floor or (room.floor and room.floor != floor):
                raise MeterLookupError("请指定一个明确的楼层。")
        if meter and room.meter and meter != room.meter:
            raise MeterLookupError("地址和 meter 指定的表型不一致。")
        room = replace(room, meter=meter or room.meter, floor=floor or room.floor)
        query = partial(ec.query_saved, context_path(), room, progress=progress,
                        deadline=time.monotonic() + QUERY_SECONDS)
        future = asyncio.get_running_loop().run_in_executor(_pool, query)
        outcomes = await asyncio.wait_for(future, QUERY_SECONDS)
    except (TimeoutError, ec.ElectricityTimeout):
        outcomes = progress.partial(ec.ElectricityTimeout("电量查询超时。"))
        if not outcomes:
            return {"success": False, "error_code": "electricity_timeout", "msg": "电费查询超时，请稍后再试。"}
    except (MeterLookupError, ec.ElectricityLookupError) as exc:
        return {"success": False, "error_code": "electricity_address", "msg": str(exc),
                "candidates": [asdict(item) for item in exc.candidates]}
    except ec.ElectricityError as exc:
        return {"success": False, "error_code": "electricity_error", "msg": str(exc)}
    except (OSError, RuntimeError):
        return {"success": False, "error_code": "electricity_error", "msg": "暂时无法读取电费配置，请联系管理员。"}
    result = ec.split_readings(outcomes)
    return {"success": bool(result["readings"]), **result}


def register(server: FastMCP):
    server.add_tool(electricity_query, annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))


if __name__ == "__main__":
    server = FastMCP("henu-electricity")
    register(server)
    server.run(transport="stdio")
