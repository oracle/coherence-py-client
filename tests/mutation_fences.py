# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Local mutation fences use request keys even when application encoding edits inputs."""

from copy import deepcopy
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import NearCacheOptions, PofFrame, Session, pof


async def mutation_fences(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-mutation-fences-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    observer: Any = await peer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int
    options = NearCacheOptions(mode="none", ttl=60000, high_units=20)
    reader = await cache.near(options)
    raw = await cache.encoded().near(options) if session.format == "pof" else None
    serializer = cache._serializer
    sentinel = object()
    encode = serializer.serialize
    encode_key = serializer.serialize_key
    encode_keys = serializer.serialize_keys
    cases = (
        ("put", 7, 99, 99),
        ("put", 7, None, None),
        ("put_if_absent", 7, 99, 7),
        ("put_if_absent", None, 99, 99),
        ("put_all", 7, 99, 99),
        ("remove", 7, None, None),
        ("remove_mapping", 7, 7, None),
        ("remove_mapping", 7, 99, 7),
        ("replace", 7, 99, 99),
        ("replace_mapping", 7, 99, 99),
    )
    try:
        for index, (method, initial, operand, expected) in enumerate(cases):
            key: Any = pof.Int32(index) if session.format == "pof" else {"id": index, "tenant": "original"}
            if method == "put_all":
                key = f"bulk-{index}"
            original = deepcopy(key)
            await observer.put(original, None if initial is None else number(initial))
            assert await reader.get(original) == (None if initial is None else number(initial))
            if raw:
                assert await raw.get(original) == PofFrame(encode(None if initial is None else number(initial)))
            entries = {key: sentinel} if method == "put_all" else {}
            calls = 0

            def change() -> None:
                nonlocal calls
                calls += 1
                if entries:
                    entries.clear()
                    entries["redirected"] = number(31)
                elif isinstance(key, dict):
                    key["tenant"] = "changed"
                elif isinstance(key, pof.Int32):
                    object.__setattr__(key, "value", key.value + 1000)

            def value_bytes(value: Any) -> bytes:
                if value is not sentinel:
                    return encode(value)
                change()
                return encode(None if operand is None else number(operand))

            def key_bytes(value: Any) -> bytes:
                frame = encode_key(value)
                if method == "remove" and value is key:
                    change()
                return frame

            with (
                patch.object(serializer, "serialize", value_bytes),
                patch.object(serializer, "serialize_key", key_bytes),
            ):
                if method == "put_all":
                    await cache.put_all(entries)
                elif method == "remove":
                    await cache.remove(key)
                elif method == "replace_mapping":
                    assert await cache.replace_mapping(key, number(7), sentinel)
                else:
                    await getattr(cache, method)(key, sentinel)
            assert calls == 1
            wanted = None if expected is None else number(expected)
            assert await observer.get(original) == wanted
            assert await reader.get(original) == wanted
            if raw:
                stored = await observer.encoded().get(original)
                assert await raw.get(original) == stored
            assert not await observer.contains_key("redirected" if method == "put_all" else key)
        if raw:
            # Encoded values need no application writer; the key writer can still mutate its input.
            for index, method in enumerate(("put", "put_if_absent", "put_all")):
                key = pof.Int32(100 + index)
                original = deepcopy(key)
                await observer.put(original, number(7))
                assert await reader.get(original) == number(7)
                assert await raw.get(original) == PofFrame(encode(number(7)))
                calls = 0

                def encoded_key(value: Any) -> bytes:
                    nonlocal calls
                    frame = encode_key(value)
                    if value is key:
                        calls += 1
                        object.__setattr__(key, "value", key.value + 1000)
                    return frame

                def encoded_keys(values: Any) -> list[bytes]:
                    nonlocal calls
                    frames = encode_keys(values)
                    calls += 1
                    object.__setattr__(key, "value", key.value + 1000)
                    return frames

                with (
                    patch.object(serializer, "serialize_key", encoded_key),
                    patch.object(serializer, "serialize_keys", encoded_keys),
                ):
                    frame = PofFrame(encode(number(99)))
                    facade = cache.encoded()
                    if method == "put_all":
                        await facade.put_all({key: frame})
                    else:
                        await getattr(facade, method)(key, frame)
                assert calls == 1
                expected = number(7 if method == "put_if_absent" else 99)
                assert await observer.get(original) == await reader.get(original) == expected
                assert await raw.get(original) == PofFrame(encode(expected))
        await cache.put("reuse", number(123))
        assert await observer.get("reuse") == await reader.get("reuse") == number(123)
        print(f"verified mutation fences v{session._protocol_version} {session.format} to {service}")
    finally:
        if raw:
            await raw.close()
        await reader.close()
        await observer.release()
        await cache.release()
