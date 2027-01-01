# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Public primitive arithmetic against the installed server's alias contract."""

import hashlib
import math
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4
from zipfile import ZipFile

from grpc import RpcError

from coherence import Aggregators as A
from coherence import Extractors as E
from coherence import Filters, Options, Session, pof

FACTORIES = (A.long_min, A.long_max, A.long_sum, A.double_min, A.double_max, A.double_sum, A.double_average)
NAMES = ("LongMin", "LongMax", "LongSum", "DoubleMin", "DoubleMax", "DoubleSum", "DoubleAverage")


def numeric_support(core: Path) -> tuple[bool, bool]:
    # Test evidence only: no product inference from release labels or probing.
    with ZipFile(core) as jar:
        aliases = dict(
            line.split("=", 1)
            for line in jar.read("META-INF/type-aliases.properties").decode().splitlines()
            if "=" in line and not line.startswith("#")
        )
        supported = all(
            aliases.get("aggregator." + name) == "util.aggregator." + name
            and aliases.get("util.aggregator." + name) == "com.tangosol.util.aggregator." + name
            for name in NAMES
        )
        minimum = hashlib.sha256(jar.read("com/tangosol/util/aggregator/DoubleMin.class")).hexdigest()
    return supported, minimum == "e1bac5963b734866c8c6b563f857900f1e222dbd50b6d8f8d915edf00f3f660d"


def _result(value: Any, expected: int | float) -> None:
    if type(value) in (pof.Int64, pof.Float64):
        value = value.value
    assert type(value) is type(expected), (value, expected)
    if isinstance(expected, float) and math.isnan(expected):
        assert math.isnan(value)
    else:
        assert value == expected, (value, expected)
        if isinstance(expected, float) and expected == 0:
            assert math.copysign(1, value) == math.copysign(1, expected)


async def json_primitives(session: Session, service: str, supported: bool, old_minimum: bool) -> None:
    name = f"{service}-json-numeric-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    peer: Session | None = None
    identity = E.identity()
    agents = [factory(identity) for factory in FACTORIES]
    try:
        if not supported:
            if session.format == "pof":
                for agent in agents:
                    assert await cache.aggregate(agent) is None
                await cache.put("positive", pof.Int64(7))
                for factory in (A.long_min, A.long_max, A.long_sum):
                    _result(await cache.aggregate(factory(identity)), 7)
                for factory in (A.double_min, A.double_max, A.double_sum, A.double_average):
                    _result(await cache.aggregate(factory(identity)), 7.0)
                await cache.clear()
            else:
                for agent in agents:
                    try:
                        await cache.aggregate(agent)
                    except Exception as error:
                        assert isinstance(error, RpcError) or type(error) is Exception
                        message = error.details() if isinstance(error, RpcError) else str(error)
                        assert message == "internal gRPC request failed" or any(
                            word in message for word in ("alias", "deserialize", "ClassNotFound", "JSON", "Json")
                        ), str(error)
                    else:
                        raise AssertionError("Unqualified stock alias unexpectedly accepted")
            assert await cache.aggregate(A.count()) == (pof.Int32(0) if session.format == "pof" else 0)
        else:
            # A separate POF writer supplies exact Java Long/double values, including nonfinite values.
            peer = Session(Options(address=session.options.address, ser_format="pof", pof_context=pof.PofContext()))
            writer: Any = await peer.get_cache(name)
            for agent in agents:
                assert await cache.aggregate(agent) is None
                assert await cache.aggregate(A.priority(agent), keys=set()) is None
            assert await cache.aggregate(A.long_sum(identity).and_then(A.double_max(identity))) == [None, None]
            await writer.put("null", None)
            assert await cache.aggregate(A.group_by(E.key(), A.double_max(identity))) == {"null": None}
            wide = 2**60
            await writer.put_all({"a": pof.Int64(wide + 1), "b": pof.Int64(wide)})
            _result(await cache.aggregate(A.long_sum(identity)), 2 * wide + 1)
            _result(await cache.aggregate(A.priority(A.long_min(identity)), keys={"a", "b"}), wide)
            assert await cache.aggregate(A.long_max(identity), filter=Filters.never()) is None
            result = await cache.aggregate(A.long_max(identity).and_then(A.double_sum(identity)))
            _result(result[0], wide + 1)
            _result(result[1], float(2 * wide))
            grouped = await cache.aggregate(A.group_by(E.key(), A.priority(A.long_sum(identity))))
            assert grouped["null"] is None
            _result(grouped["a"], wide + 1)
            _result(grouped["b"], wide)
            await writer.clear()
            await writer.put_all({"a": pof.Int64(2**63 - 1), "b": pof.Int64(1)})
            _result(await cache.aggregate(A.long_sum(identity)), -(2**63))
            await writer.put_all({"a": pof.Float64(-2.5), "b": pof.Float64(1.0)})
            for factory, expected in [
                (A.double_min, -2.5),
                (A.double_max, 1.0),
                (A.double_sum, -1.5),
                (A.double_average, -0.75),
            ]:
                _result(await cache.aggregate(factory(identity)), expected)
            for number in (-0.0, 0.0, -math.inf, math.inf, math.nan):
                await writer.clear()
                await writer.put("a", pof.Float64(number))
                minimum = sys.float_info.max if old_minimum and number == math.inf else number
                _result(await cache.aggregate(A.double_min(identity)), minimum)
                _result(await cache.aggregate(A.double_max(identity)), number)
                result = await cache.aggregate(A.double_max(identity).and_then(A.priority(A.double_min(identity))))
                _result(result[0], number)
                _result(result[1], minimum)
                groups = await cache.aggregate(A.group_by(E.key(), A.double_max(identity)))
                _result(groups["a"], number)
            await writer.release()
        await cache.put("reuse", pof.Int32(43) if session.format == "pof" else 43)
        assert await cache.contains_key("reuse")
        print(
            f"verified json primitives v{session._protocol_version} {session.format} to {service} aliases={supported}"
        )
    finally:
        await cache.destroy()
        if peer is not None:
            await peer.close()
