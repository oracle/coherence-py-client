/*
 * Copyright (c) 2026 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.tangosol.io.pof.*;
import com.tangosol.util.ExternalizableHelper;
import java.io.IOException;
import java.math.BigInteger;
import java.util.HexFormat;
import java.util.Objects;
import java.util.TimeZone;

/** Additional boundaries for the primitive array, int128 and calendar wire types. */
public final class TypeFixtures {
    private static final SimplePofContext CONTEXT = new SimplePofContext();
    private static final BigInteger LIMIT = BigInteger.ONE.shiftLeft(127);
    private static final RawDate LEAP = new RawDate(2000, 2, 29);
    private static final RawTime OFFSET = new RawTime(12, 34, 56, 123456789, -3, 30);

    private static final RawDateTime LOCAL = new RawDateTime(LEAP, new RawTime(4, 5, 6, 0, false));

    public static final class Fields implements PortableObject {
        public void writeExternal(PofWriter out) throws IOException {
            out.writeBooleanArray(0, new boolean[]{false, true});
            out.writeByteArray(1, new byte[]{-1, 0});
            out.writeShortArray(2, new short[]{-1, 0});
            out.writeIntArray(3, new int[]{-1, 0});
            out.writeLongArray(4, new long[]{Long.MIN_VALUE, Long.MAX_VALUE});
            out.writeFloatArray(5, new float[]{-0.0f, Float.MIN_VALUE});
            out.writeDoubleArray(6, new double[]{Double.NEGATIVE_INFINITY, Double.NaN});
            out.writeCharArray(7, "a\0\u20ac\ud834\udd1e".toCharArray());
            out.writeBigInteger(8, BigInteger.ZERO);
            out.writeBigInteger(9, BigInteger.ONE);
            out.writeRawDate(10, LEAP);
            out.writeRawTime(11, OFFSET);
            out.writeRawDateTime(12, new RawDateTime(LEAP, OFFSET));
            out.writeBooleanArray(13, new boolean[0]);
            out.writeBigInteger(14, null);
            out.writeObject(15, null);
            out.writeRawDateTime(16, LOCAL);
        }

        public void readExternal(PofReader in) throws IOException {
            check("boolean", in.readBooleanArray(0), new boolean[]{false, true});
            check("byte", in.readByteArray(1), new byte[]{-1, 0});
            check("short", in.readShortArray(2), new short[]{-1, 0});
            check("int", in.readIntArray(3), new int[]{-1, 0});
            check("long", in.readLongArray(4), new long[]{Long.MIN_VALUE, Long.MAX_VALUE});
            check("float", in.readFloatArray(5), new float[]{-0.0f, Float.MIN_VALUE});
            check("double", in.readDoubleArray(6), new double[]{Double.NEGATIVE_INFINITY, Double.NaN});
            check("char", in.readCharArray(7), "a\0\u20ac\ud834\udd1e".toCharArray());
            check("zero", in.readBigInteger(8), BigInteger.ZERO);
            check("one", in.readBigInteger(9), BigInteger.ONE);
            check("date", in.readRawDate(10), LEAP);
            check("time", in.readRawTime(11), OFFSET);
            check("timestamp", in.readRawDateTime(12), new RawDateTime(LEAP, OFFSET));
            check("empty", in.readBooleanArray(13), new boolean[0]);
            check("null", in.readBigInteger(14), null);
            check("boxedNull", in.readObject(15), null);
            check("local", in.readRawDateTime(16), LOCAL);
        }
    }

    private static void check(String label, Object actual, Object expected) {
        if (!Objects.deepEquals(actual, expected)) {
            throw new AssertionError(label + ": " + actual);
        }
    }

    private static void output(String label, Object value) {
        var bytes = ExternalizableHelper.toBinary(value, CONTEXT);
        Object back = ExternalizableHelper.fromBinary(bytes, CONTEXT);
        if (!(value instanceof Fields)) {
            check(label, back, value);
        }
        System.out.println(label + " " + HexFormat.of().formatHex(bytes.toByteArray()));
    }

    public static void main(String[] args) {
        TimeZone.setDefault(TimeZone.getTimeZone("UTC"));
        CONTEXT.registerUserType(10006, Fields.class, new PortableObjectSerializer(10006));
        output("emptyBoolean", new boolean[0]);
        output("shortLimits", new short[]{Short.MIN_VALUE, -1, 0, Short.MAX_VALUE});
        output("longLimits", new long[]{Long.MIN_VALUE, -1, 0, 9007199254740993L, Long.MAX_VALUE});
        output("floats", new float[]{-0.0f, 0, Float.MIN_VALUE, Float.POSITIVE_INFINITY, Float.NaN});
        output("doubles", new double[]{-0.0, 0, Double.MIN_VALUE, Double.NEGATIVE_INFINITY, Double.NaN});
        output("chars", new char[]{0, 127, 128, 2047, 2048, 65535, 0xd834, 0xdd1e, 0xd800});
        output("minimum", LIMIT.negate());
        output("maximum", LIMIT.subtract(BigInteger.ONE));
        output("leap", java.sql.Date.valueOf("2000-02-29"));
        output("beforeEpoch", java.sql.Timestamp.valueOf("1969-12-31 23:59:59.999999999"));
        output("oneNano", java.sql.Timestamp.valueOf("2000-02-29 00:00:00.000000001"));
        output("fields", new Fields());
    }
}
