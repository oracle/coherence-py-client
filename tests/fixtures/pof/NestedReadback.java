/*
 * Copyright (c) 2026 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.tangosol.io.pof.SimplePofContext;
import com.tangosol.io.pof.reflect.PofValueParser;
import com.tangosol.util.Binary;

import java.util.HexFormat;
import java.util.Objects;

/** Inspect Python's edited and restored bytes with no application types registered. */
public class NestedReadback {
    private static void verify(String hex, boolean edited) {
        var root = PofValueParser.parse(new Binary(HexFormat.of().parseHex(hex)), new SimplePofContext());
        var items = root.getChild(1);
        var row = items.getChild(1);
        var amounts = row.getChild(1);
        var notes = row.getChild(2);
        if (!"prefix".equals(root.getChild(0).getValue())
                || !"suffix".equals(root.getChild(2).getValue())
                || !Objects.equals(items.getChild(0).getValue(), edited ? "label" : null)
                || row.getTypeId() != 10021
                || !Long.valueOf(-1L).equals(amounts.getChild(0).getValue())
                || !Long.valueOf(edited ? 9007199254740993L : 42L).equals(amounts.getChild(1).getValue())
                || !(edited ? "updated" : "original").equals(notes.getChild(edited ? 7 : 2).getValue())
                || notes.getChild(edited ? 2 : 7).getValue() != null
                || !"last".equals(notes.getChild(17).getValue())
                || !"EUR".equals(row.getChild(9).getValue())) {
            throw new AssertionError("unexpected nested edit " + hex);
        }
    }

    public static void main(String[] args) {
        verify(args[0], true);
        verify(args[1], false);
    }
}
