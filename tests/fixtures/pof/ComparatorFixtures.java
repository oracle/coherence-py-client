/*
 * Copyright (c) 2026, Oracle and/or its affiliates.
 *
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.tangosol.io.pof.ConfigurablePofContext;
import com.tangosol.util.Binary;
import com.tangosol.util.ExternalizableHelper;
import com.tangosol.util.ValueExtractor;
import com.tangosol.util.comparator.ChainedComparator;
import com.tangosol.util.comparator.ExtractorComparator;
import com.tangosol.util.comparator.InverseComparator;
import com.tangosol.util.comparator.SafeComparator;
import com.tangosol.util.extractor.ChainedExtractor;
import com.tangosol.util.extractor.UniversalExtractor;
import java.util.Comparator;
import java.util.HexFormat;

/** Supplemental cases for the five comparators already in ControlFixtures.hex. */
@SuppressWarnings({"rawtypes", "unchecked"})
public final class ComparatorFixtures {
    private static final ConfigurablePofContext POF = new ConfigurablePofContext("coherence-pof-config.xml");

    private static void check(String name, Comparator control) {
        Binary bytes = ExternalizableHelper.toBinary(control, POF);
        Object copy = ExternalizableHelper.fromBinary(bytes, POF);
        if (copy.getClass() != control.getClass() || !ExternalizableHelper.toBinary(copy, POF).equals(bytes)) {
            throw new AssertionError(name);
        }
        System.out.println(name + " " + HexFormat.of().formatHex(bytes.toByteArray()));
    }

    public static void main(String[] args) {
        var balance = new ExtractorComparator(new UniversalExtractor("balance"));
        var owner = new ExtractorComparator(new UniversalExtractor("owner"));
        var secondary = new InverseComparator(owner);
        var chain = new ChainedComparator(balance, secondary);
        check("descending", new InverseComparator());
        check("safeExtractLast", new SafeComparator(balance, false));
        check("nestedProperty", new ExtractorComparator(new ChainedExtractor(new ValueExtractor[]{
                new UniversalExtractor("account"), new UniversalExtractor("balance")})));
        check("one", new ChainedComparator(balance));
        check("chain", chain);
        check("chainAscending", new ChainedComparator(balance, owner));
        check("inverseChain", new InverseComparator(chain));
        check("safeChain", new SafeComparator(chain));
        check("nestedChain", new ChainedComparator(new SafeComparator(balance), new ChainedComparator(secondary)));
    }
}
