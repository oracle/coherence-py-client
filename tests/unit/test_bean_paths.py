# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import json
from typing import Any

import pytest

from coherence import Processors as P
from coherence import pof
from coherence.processor import PropertyManipulator
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_pof_controls import factories


@pytest.mark.parametrize("path", ["Score", "Child.Score", "Child.Child.Score"])
def test_bean_names(path: str) -> None:
    for prefix in (True, False):
        manipulator = PropertyManipulator(path, prefix)
        for build in (P.increment, P.multiply):
            fields = json.loads(JSONSerializer().serialize_control(build(manipulator, 1))[1:])["manipulator"]
            assert fields == {"@class": "processor.PropertyManipulator", "name": path, "useIsPrefix": prefix}
            assert manipulator.property_name == path


@pytest.mark.parametrize("path", ["", ".A", "A.", "A..B", "A B", "A. B", "A.getB()", "a,b", "A.B)", "A.\nB", None, 12])
def test_bad_bean_names(path: Any) -> None:
    bean = PropertyManipulator("Child.Score")
    bean.property_name = path
    for codec, n in [(JSONSerializer(), 1), (PofSerializer(), pof.Int32(1))]:
        for req in factories(codec):
            for build in (P.increment, P.multiply):
                with pytest.raises(ValueError):
                    req.invoke_request("key", P.priority(build(bean, n)))
