/*
 * Copyright (c) 2026 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.tangosol.io.pof.ConfigurablePofContext;
import com.tangosol.util.ExternalizableHelper;
import com.tangosol.util.extractor.IdentityExtractor;
import com.tangosol.util.filter.BetweenFilter;
import java.util.HexFormat;

/** Check the Java default and each endpoint independently after a POF round trip. */
@SuppressWarnings({"unchecked", "rawtypes"})
public final class BetweenFixtures {
    private static final ConfigurablePofContext POF = new ConfigurablePofContext("coherence-pof-config.xml");

    private static void check(String name, BetweenFilter filter, Object lower, Object upper,
                              boolean includeLower, boolean includeUpper) {
        var binary = ExternalizableHelper.toBinary(filter, POF);
        BetweenFilter decoded = ExternalizableHelper.fromBinary(binary, POF);
        if (decoded.evaluate(lower) != includeLower || decoded.evaluate(upper) != includeUpper) {
            throw new AssertionError(name);
        }
        System.out.println(name + " " + HexFormat.of().formatHex(binary.toByteArray()));
    }

    public static void main(String[] args) {
        var id = IdentityExtractor.INSTANCE;
        check("inclusive", new BetweenFilter(id, 1, 3), 1, 3, true, true);
        check("exclusive", new BetweenFilter(id, 1, 3, false, false), 1, 3, false, false);
        check("lowerOnly", new BetweenFilter(id, 1, 3, true, false), 1, 3, true, false);
        check("upperOnly", new BetweenFilter(id, 1, 3, false, true), 1, 3, false, true);
        check("long", new BetweenFilter(id, 1L, 3L), 1L, 3L, true, true);
    }
}
