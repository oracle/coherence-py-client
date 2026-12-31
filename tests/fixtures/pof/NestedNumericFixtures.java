/*
 * Copyright (c) 2026, Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.oracle.coherence.io.json.JsonObject;
import com.oracle.coherence.io.json.JsonSerializer;
import com.tangosol.io.Serializer;
import com.tangosol.io.pof.ConfigurablePofContext;
import com.tangosol.util.*;
import com.tangosol.util.extractor.*;
import com.tangosol.util.processor.*;
import java.util.*;

/** Supplemental controls using the parent/leaf design checked by the Go peer. */
@SuppressWarnings({"rawtypes", "unchecked"})
public class NestedNumericFixtures {
    private static ValueManipulator path(String name) {
        String[] parts = name.split("\\.");
        ValueExtractor[] all = Arrays.stream(parts).map(UniversalExtractor::new).toArray(ValueExtractor[]::new);
        ValueExtractor read = new ChainedExtractor(all);
        ValueExtractor parent = all.length == 2 ? all[0] : new ChainedExtractor(Arrays.copyOf(all, all.length - 1));
        return new CompositeUpdater(read, new CompositeUpdater(parent, new UniversalUpdater(parts[parts.length - 1])));
    }

    private static JsonObject document() {
        JsonObject child = new JsonObject(Map.of("n", 2, "inner", new JsonObject(Map.of("n", 3))));
        return new JsonObject(Map.of("n", 4, "child", child, "child.n", 8, "child.inner.n", 16));
    }

    public static void main(String[] args) {
        Serializer[] codecs = {new JsonSerializer(), new ConfigurablePofContext("coherence-pof-config.xml")};
        ValueManipulator nested = path("child.n"), deep = path("child.inner.n");
        ValueManipulator literal = new CompositeUpdater(new UniversalExtractor("child.n"), new UniversalUpdater("child.n"));
        ValueManipulator simple = new CompositeUpdater(new UniversalExtractor("n"), new UniversalUpdater("n"));
        Object[][] cases = {
            {"increment", new NumberIncrementor(nested, 1, false), 3, "nested", 3},
            {"incrementOld", new NumberIncrementor(nested, 1, true), 2, "nested", 3},
            {"multiply", new NumberMultiplier(nested, 3, false), 6, "nested", 6},
            {"multiplyOld", new NumberMultiplier(nested, 3, true), 2, "nested", 6},
            {"deepIncrement", new NumberIncrementor(deep, 2, false), 5, "deep", 5},
            {"deepMultiplyOld", new NumberMultiplier(deep, 2, true), 3, "deep", 6},
            {"literal", new NumberIncrementor(literal, 1, false), 9, "literal", 9},
            {"simple", new NumberMultiplier(simple, 3, false), 12, "simple", 12},
            {"wholeOld", new NumberIncrementor((ValueManipulator) null, 1, true), 4, "whole", 5}
        };
        for (Object[] row : cases) {
            StringBuilder line = new StringBuilder((String) row[0]);
            for (Serializer codec : codecs) {
                Binary bytes = ExternalizableHelper.toBinary(row[1], codec);
                InvocableMap.EntryProcessor restored = ExternalizableHelper.fromBinary(bytes, codec);
                String mode = (String) row[3];
                SimpleMapEntry entry = new SimpleMapEntry("one", mode.equals("whole") ? 4 : document());
                Object reply = restored.process(entry);
                if (!Objects.equals(reply, row[2])) throw new AssertionError(row[0] + " reply " + reply);
                if (mode.equals("whole")) {
                    if (!Objects.equals(entry.getValue(), row[4])) throw new AssertionError("whole value");
                } else {
                    JsonObject value = (JsonObject) entry.getValue();
                    JsonObject child = (JsonObject) value.get("child");
                    JsonObject inner = (JsonObject) child.get("inner");
                    if (!Objects.equals(value.get("n"), mode.equals("simple") ? row[4] : 4)
                        || !Objects.equals(child.get("n"), mode.equals("nested") ? row[4] : 2)
                        || !Objects.equals(inner.get("n"), mode.equals("deep") ? row[4] : 3)
                        || !Objects.equals(value.get("child.n"), mode.equals("literal") ? row[4] : 8)
                        || !Objects.equals(value.get("child.inner.n"), 16)) throw new AssertionError(row[0] + " " + value);
                }
                line.append('\t').append(HexFormat.of().formatHex(bytes.toByteArray()));
            }
            System.out.println(line);
        }
    }
}
