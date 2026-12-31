# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from typing import Any

import pytest

from coherence import Filters, Processors, pof
from coherence.processor import CompositeProcessor
from coherence.serialization import JSONSerializer, PofSerializer, Serializer


@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
def test_deriving_writes_preserves_previous_controls(codec: Serializer) -> None:
    base = Processors.nop().and_then(Processors.nop())
    wrapper = base.when(Filters.always())
    original = codec.serialize_control(base), codec.serialize_control(wrapper)

    value = pof.Int32(99) if isinstance(codec, PofSerializer) else 99
    left = base.and_then(Processors.conditional_put(Filters.always(), value))
    saved = codec.serialize_control(left)
    right = base.and_then(Processors.conditional_remove(Filters.always()))

    assert (codec.serialize_control(base), codec.serialize_control(wrapper)) == original
    assert codec.serialize_control(left) == saved
    assert codec.serialize_control(right) != saved


def test_each_branch_owns_its_list_and_preserves_nested_steps() -> None:
    first, second = Processors.nop(), Processors.nop()
    base: CompositeProcessor[Any] = CompositeProcessor(first, second)
    nested = Processors.nop().and_then(Processors.nop())
    branch = base.and_then(nested)
    longer = branch.and_then(first)

    assert base.processors == [first, second]
    assert branch.processors == [first, second, nested]
    assert longer.processors == [first, second, nested, first]
    assert longer.processors[2] is nested
    assert branch.processors[0] is first
