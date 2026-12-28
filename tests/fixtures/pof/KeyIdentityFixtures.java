/*
 * Copyright (c) 2026 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.tangosol.io.pof.PofReader;
import com.tangosol.io.pof.PofWriter;
import com.tangosol.io.pof.PortableObject;
import com.tangosol.io.pof.PortableObjectSerializer;
import com.tangosol.io.pof.SimplePofContext;
import com.tangosol.util.ExternalizableHelper;
import java.io.IOException;
import java.util.HexFormat;

/** Different key schemas can be readable as the same primitive long. */
public final class KeyIdentityFixtures {
    public static final class Key implements PortableObject {
        private boolean boxed;
        private Long id;

        public void writeExternal(PofWriter out) throws IOException {
            out.writeString(0, "west");
            if (boxed) {
                out.writeObject(1, id);
            } else {
                out.writeLong(1, id);
            }
        }

        public void readExternal(PofReader in) throws IOException {
            if (!"west".equals(in.readString(0))) {
                throw new AssertionError("tenant");
            }
            id = in.readLong(1);
        }
    }

    public static void main(String[] args) {
        var context = new SimplePofContext();
        context.registerUserType(10001, Key.class, new PortableObjectSerializer(10001));
        for (boolean boxed : new boolean[]{false, true}) {
            for (Long id : new Long[]{0L, 1L, 42L, 9007199254740993L, null}) {
                if (id == null && !boxed) {
                    continue;
                }
                var key = new Key();
                key.boxed = boxed;
                key.id = id;
                var bytes = ExternalizableHelper.toBinary(key, context);
                Key decoded = ExternalizableHelper.fromBinary(bytes, context);
                if (decoded.id.longValue() != (id == null ? 0L : id)) {
                    throw new AssertionError(id);
                }
                String name = (boxed ? "boxed" : "primitive") + id;
                System.out.println(name + " " + HexFormat.of().formatHex(bytes.toByteArray()));
            }
        }
    }
}
