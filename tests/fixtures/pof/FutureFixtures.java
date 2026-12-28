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
import com.tangosol.io.pof.RawDayTimeInterval;
import com.tangosol.io.pof.RawTimeInterval;
import com.tangosol.io.pof.RawYearMonthInterval;
import com.tangosol.io.pof.SimplePofContext;
import com.tangosol.util.Binary;
import com.tangosol.util.ExternalizableHelper;
import com.tangosol.util.SparseArray;
import java.io.IOException;
import java.math.BigDecimal;
import java.math.BigInteger;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.TimeZone;

/** Generate roots and Account suffixes, or validate the edited v3 records in fixture order. */
public final class FutureFixtures {
    public static final class Account implements PortableObject {
        long balance;
        Object future;

        public void writeExternal(PofWriter out) throws IOException {
            out.setVersionId(3);
            out.writeString(0, "Ada");
            out.writeLong(1, balance);
            out.writeString(2, "EUR");
            out.writeObject(3, future);
        }

        public void readExternal(PofReader in) throws IOException {
            if (in.getVersionId() != 3 || !"Ada".equals(in.readString(0))) {
                throw new AssertionError("Expected Account v3 for Ada");
            }
            balance = in.readLong(1);
            if (!"EUR".equals(in.readString(2))) {
                throw new AssertionError("Currency changed");
            }
            future = in.readObject(3);
        }
    }

    private static Map<String, Object> values() {
        var values = new LinkedHashMap<String, Object>();
        values.put("plain", "abc");
        values.put("nul", "a\0b");
        values.put("emoji", "a🥁b");
        values.put("bmp", "a€b");
        values.put("boolean_array", new boolean[]{true, false});
        values.put("long_array", new long[]{4L, 5000000000L});
        values.put("int_array", new int[]{1, 5});
        values.put("short_array", new short[]{1, 5});
        values.put("float_array", new float[]{1.25f, 2.5f});
        values.put("double_array", new double[]{1.25, 2.5});
        values.put("char_array", new char[]{'a', 'b'});
        values.put("char", '€');
        values.put("char_zero", (char) 0);
        values.put("decimal", new BigDecimal("1234.5600"));
        values.put("bigint", BigInteger.ONE.shiftLeft(91));
        values.put("date", java.sql.Date.valueOf("2026-01-02"));
        values.put("timestamp", java.sql.Timestamp.valueOf("2026-01-02 03:04:05.123"));
        values.put("objarray", new Object[]{"one", 2L, 1.5});
        values.put("list", List.of(1L, 2L));
        values.put("time", java.sql.Time.valueOf("03:04:05"));
        values.put("year_month", new RawYearMonthInterval(2, 3));
        values.put("time_interval", new RawTimeInterval(4, 5, 6, 700));
        values.put("day_time", new RawDayTimeInterval(1, 4, 5, 6, 700));
        values.put("double_nan", Double.NaN);
        values.put("binary", new Binary(new byte[]{1, 2}));
        values.put("byte_array", new byte[]{1, 2});
        values.put("decimal64", new BigDecimal("123456789.00001"));
        values.put("decimal128", new BigDecimal("1234567890123456789.123456789"));
        values.put("negative_bigint", BigInteger.ONE.shiftLeft(112).negate());
        values.put("zero_bigint", BigInteger.ZERO);
        values.put("string_array", new String[]{"a", "b"});
        values.put("mixed_map", Map.of("a", List.of(1, 2L)));
        var sparse = new SparseArray<String>();
        sparse.set(3, "a");
        sparse.set(12, "b");
        values.put("sparse", sparse);
        return values;
    }

    public static void main(String[] edits) {
        TimeZone.setDefault(TimeZone.getTimeZone("UTC"));
        var context = new SimplePofContext();
        context.registerUserType(10002, Account.class, new PortableObjectSerializer(10002));
        var values = values();
        var hex = HexFormat.of();
        if (edits.length != 0 && edits.length != values.size()) {
            throw new AssertionError("Expected one edited Account per future field");
        }
        int i = 0;
        for (var entry : values.entrySet()) {
            String name = entry.getKey();
            Object value = entry.getValue();
            Binary record;
            if (edits.length == 0) {
                Binary root = ExternalizableHelper.toBinary(value, context);
                if (!Objects.deepEquals(value, ExternalizableHelper.fromBinary(root, context))) {
                    throw new AssertionError(name);
                }
                var account = new Account();
                account.balance = 42;
                account.future = value;
                record = ExternalizableHelper.toBinary(account, context);
                System.out.println(name + " " + hex.formatHex(root.toByteArray()));
                System.out.println("suffix_" + name + " " + hex.formatHex(record.toByteArray()));
            } else {
                record = new Binary(hex.parseHex(edits[i++]));
            }
            Account back = ExternalizableHelper.fromBinary(record, context);
            if (back.balance != (edits.length == 0 ? 42 : 43) || !Objects.deepEquals(value, back.future)) {
                throw new AssertionError("Incorrect balance or future field for " + name);
            }
        }
    }
}
