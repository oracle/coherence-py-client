/*
 * Copyright (c) 2026 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.tangosol.io.ByteArrayWriteBuffer;
import com.tangosol.io.pof.PofBufferReader;
import com.tangosol.io.pof.PofBufferWriter;
import com.tangosol.io.pof.PofWriter;
import com.tangosol.io.pof.SimplePofContext;
import com.tangosol.util.Binary;
import com.tangosol.util.ExternalizableHelper;
import com.tangosol.util.SparseArray;

import java.io.IOException;
import java.math.BigInteger;
import java.util.Arrays;
import java.util.HexFormat;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Objects;

/** Generate homogeneous POF containers and verify the result with Java's generic reader. */
public final class UniformFixtures {
    private static final SimplePofContext CONTEXT = new SimplePofContext();

    private static Iterator<String> edits;

    private interface Write {
        void write(PofWriter out) throws IOException;
    }

    private static void check(String name, Object expected, Write write) throws IOException {
        var buffer = new ByteArrayWriteBuffer(128);
        var target = buffer.getBufferOutput();
        target.writeByte(0x15);
        write.write(new PofBufferWriter(target, CONTEXT));
        Binary binary = buffer.toBinary();
        Object decoded = ExternalizableHelper.fromBinary(binary, CONTEXT);
        if (!Objects.deepEquals(expected, decoded)) {
            throw new AssertionError(name + " decoded as " + decoded.getClass() + ": " + decoded);
        }
        if (edits == null) {
            System.out.println(name + " " + HexFormat.of().formatHex(binary.toByteArray()));
            return;
        }

        // Each Python edit updates balance and retains the uniform field verbatim.
        var input = new Binary(HexFormat.of().parseHex(edits.next())).getBufferInput();
        if (input.readUnsignedByte() != 0x15 || input.readPackedInt() != 10002 || input.readPackedInt() != 3) {
            throw new AssertionError("Expected v3 Account for " + name);
        }
        var record = new PofBufferReader.UserTypeReader(input, CONTEXT, 10002, 3);
        if (!"Ada".equals(record.readString(0)) || record.readLong(1) != 43 || !"EUR".equals(record.readString(2))
                || !Objects.deepEquals(expected, record.readObject(3)) || record.readRemainder() != null
                || input.available() != 0) {
            throw new AssertionError("Wrong edited account for " + name);
        }
    }

    public static void main(String[] args) throws IOException {
        edits = args.length == 0 ? null : Arrays.asList(args).iterator();
        var strings = List.of("", "a", "π");
        var numbers = List.of(-1, 0, 1, Integer.MAX_VALUE);
        var longs = List.of(-1L, 0L, 9007199254740993L);
        var chars = List.of('a', '€', (char) 0);
        var flags = List.of(false, true);
        var nullable = Arrays.asList("before", null, "after");
        var array = strings.toArray(new String[0]);
        var withNull = nullable.toArray(new String[0]);
        var sparse = new SparseArray<String>();
        sparse.set(2, "a");
        sparse.set(17, "");
        var map = new LinkedHashMap<String, Long>();
        map.put("a", 0L);
        map.put("b", 9007199254740993L);
        var mixed = new LinkedHashMap<String, Object>();
        mixed.put("", 1);
        mixed.put("a", 1L);
        mixed.put("b", null);

        check("strings", strings, w -> w.writeCollection(-1, strings, String.class));
        check("integers", numbers, w -> w.writeCollection(-1, numbers, Integer.class));
        check("longs", longs, w -> w.writeCollection(-1, longs, Long.class));
        check("chars", chars, w -> w.writeCollection(-1, chars, Character.class));
        check("flags", flags, w -> w.writeCollection(-1, flags, Boolean.class));
        var shorts = List.of((short) -1, (short) 32767);
        var octets = List.of((byte) -1, (byte) 0);
        var floats = List.of(-0.0f, 1.5f);
        var doubles = List.of(Double.NEGATIVE_INFINITY, 1.5);
        var binary = List.of(new Binary(new byte[]{10, 11}), new Binary(new byte[0]));
        var big = List.of(BigInteger.ONE, BigInteger.ONE.shiftLeft(91));
        check("shorts", shorts, w -> w.writeCollection(-1, shorts, Short.class));
        check("octets", octets, w -> w.writeCollection(-1, octets, Byte.class));
        check("floats", floats, w -> w.writeCollection(-1, floats, Float.class));
        check("doubles", doubles, w -> w.writeCollection(-1, doubles, Double.class));
        check("binary", binary, w -> w.writeCollection(-1, binary, Binary.class));
        check("big", big, w -> w.writeCollection(-1, big, BigInteger.class));
        check("binaryArray", binary.toArray(), w -> w.writeObjectArray(-1, binary.toArray(new Binary[0]), Binary.class));
        check("bigArray", big.toArray(), w -> w.writeObjectArray(-1, big.toArray(new BigInteger[0]), BigInteger.class));
        check("empty", List.of(), w -> w.writeCollection(-1, List.<Long>of(), Long.class));
        check("nullable", nullable, w -> w.writeCollection(-1, nullable, String.class));
        check("stringArray", array, w -> w.writeObjectArray(-1, array, String.class));
        check("nullableArray", withNull, w -> w.writeObjectArray(-1, withNull, String.class));
        check("boxed", new int[]{-1, 0, 1, Integer.MAX_VALUE},
                w -> w.writeObjectArray(-1, numbers.toArray(new Integer[0]), Integer.class));
        check("sparse", sparse, w -> w.writeLongArray(-1, sparse, String.class));
        check("keys", mixed, w -> w.writeMap(-1, mixed, String.class));
        check("map", map, w -> w.writeMap(-1, map, String.class, Long.class));
        map.put("c", null);
        check("nullableMap", map, w -> w.writeMap(-1, map, String.class, Long.class));
        if (edits != null && edits.hasNext()) {
            throw new AssertionError("Too many edited records");
        }
    }
}
