/*
 * Copyright (c) 2026 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.tangosol.io.pof.PofBufferReader;
import com.tangosol.io.pof.SimplePofContext;
import com.tangosol.util.Binary;
import java.math.BigDecimal;
import java.util.Arrays;
import java.util.HexFormat;

/** Read the five Account v3 frames edited by the Python v1 binding. */
public final class EvolutionFixtures {
    public static void main(String[] frames) throws Exception {
        if (frames.length != 5) {
            throw new AssertionError("Expected five edited frames");
        }
        for (int i = 0; i < frames.length; ++i) {
            var input = new Binary(HexFormat.of().parseHex(frames[i])).getBufferInput();
            if (input.readUnsignedByte() != 0x15 || input.readPackedInt() != 10002 || input.readPackedInt() != 3) {
                throw new AssertionError("Bad Account header");
            }
            var reader = new PofBufferReader.UserTypeReader(input, new SimplePofContext(), 10002, 3);
            if (!"Ada".equals(reader.readString(0)) || !Long.valueOf(43).equals(reader.readObject(1))) {
                throw new AssertionError("Bad edited Account");
            }
            boolean valid = switch (i) {
                case 0 -> true;
                case 1 -> Long.valueOf(1).equals(reader.readObject(2))
                        && reader.readBoolean(3) && "".equals(reader.readString(4));
                case 2 -> {
                    var nested = reader.createNestedPofReader(3);
                    yield nested.getUserTypeId() == 10003 && nested.getVersionId() == 0 && nested.readInt(0) == -33;
                }
                case 3 -> Arrays.equals(new Object[]{'a', new BigDecimal("12.50")}, reader.readObject(3));
                // A missing property also reads back as null. Check the explicit marker.
                case 4 -> new Binary(new byte[]{5, 0x64}).equals(reader.readRemainder());
                default -> throw new AssertionError();
            };
            if (!valid || reader.readRemainder() != null || input.available() != 0) {
                throw new AssertionError("Unexpected future data in frame " + i);
            }
        }
    }
}
