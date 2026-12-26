/*
 * Copyright (c) 2026 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
import com.oracle.coherence.io.json.genson.Genson;
import com.tangosol.io.pof.PofReader;
import com.tangosol.io.pof.PofWriter;
import com.tangosol.io.pof.PortableObject;
import com.tangosol.io.pof.PortableObjectSerializer;
import com.tangosol.io.pof.SimplePofContext;
import com.tangosol.util.ExternalizableHelper;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.List;

public final class GeneratePortable {
    private static final int TYPE_ID = 10003;
    private static final SimplePofContext CONTEXT = new SimplePofContext();
    private static final Genson JSON = new Genson();

    public static final class Sample implements PortableObject {
        private Object[][] calls;

        public Sample() {}

        @Override
        public void readExternal(PofReader in) {
            throw new UnsupportedOperationException("Write-only fixture");
        }

        @Override
        public void writeExternal(PofWriter out) throws IOException {
            for (Object[] call : calls) {
                int index = (int) call[1];
                switch ((String) call[0]) {
                    case "writeInt" -> out.writeInt(index, Integer.parseInt((String) call[2]));
                    case "writeLong" -> out.writeLong(index, Long.parseLong((String) call[2]));
                    case "writeBoolean" -> out.writeBoolean(index, (boolean) call[2]);
                    case "writeString" -> out.writeString(index, (String) call[2]);
                    default -> throw new IllegalArgumentException("Unknown call " + call[0]);
                }
            }
        }
    }

    private static String vector(String id, Object[][] calls) {
        var value = new Sample();
        value.calls = calls;
        var bytes = ExternalizableHelper.toBinary(value, CONTEXT).toByteArray();
        var row = new LinkedHashMap<String, Object>();
        row.put("id", id);
        row.put("calls", calls);
        row.put("framedHex", HexFormat.of().formatHex(bytes));
        return JSON.serialize(row);
    }

    @SuppressWarnings("unchecked")
    public static void main(String[] args) throws IOException {
        CONTEXT.registerUserType(TYPE_ID, Sample.class, new PortableObjectSerializer(TYPE_ID));
        var rows = List.of(
            vector("long-compact", new Object[][] {
                {"writeLong", 0, "1"}, {"writeLong", 1, "0"}, {"writeLong", 2, "-2"},
                {"writeLong", 3, "-1"}, {"writeLong", 4, "1"}, {"writeLong", 5, "22"}, {"writeLong", 6, "23"}
            }),
            vector("first-nonzero-index", new Object[][] {
                {"writeLong", 3, "1"}, {"writeInt", 4, "0"}, {"writeString", 5, null},
                {"writeBoolean", 6, false}, {"writeLong", 7, "1"}
            }),
            vector("int-zero-and-bounds", new Object[][] {
                {"writeInt", 0, "0"}, {"writeInt", 1, "0"}, {"writeInt", 2, "-1"},
                {"writeInt", 3, "1"}, {"writeInt", 4, "22"}, {"writeInt", 5, "23"},
                {"writeInt", 6, "-2147483648"}, {"writeInt", 7, "2147483647"}
            }),
            vector("long-zero-and-bounds", new Object[][] {
                {"writeLong", 0, "0"}, {"writeLong", 1, "-9223372036854775808"},
                {"writeLong", 2, "9223372036854775807"}, {"writeLong", 3, "9007199254740993"}
            }),
            vector("first-false", new Object[][] {
                {"writeBoolean", 0, false}, {"writeBoolean", 1, false}, {"writeBoolean", 2, true}
            }),
            vector("first-true", new Object[][] {
                {"writeBoolean", 2, true}, {"writeBoolean", 3, true}
            }),
            vector("null-and-empty", new Object[][] {
                {"writeString", 0, null}, {"writeString", 1, null}, {"writeString", 2, ""}, {"writeString", 3, "EUR"}
            })
        );
        Files.writeString(Path.of(args[0]), "{\n  \"typeId\": " + TYPE_ID
            + ",\n  \"version\": 0,\n  \"vectors\": [\n    " + String.join(",\n    ", rows) + "\n  ]\n}\n");
    }
}
