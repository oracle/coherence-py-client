/*
 * Copyright (c) 2026, Oracle and/or its affiliates.
 *
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.tangosol.io.pof.ConfigurablePofContext;
import com.tangosol.io.pof.reflect.SimplePofPath;
import com.tangosol.util.Binary;
import com.tangosol.util.ExternalizableHelper;
import com.tangosol.util.ValueExtractor;
import com.tangosol.util.extractor.KeyExtractor;
import com.tangosol.util.extractor.MultiExtractor;
import com.tangosol.util.extractor.PofExtractor;
import com.tangosol.util.extractor.PofUpdater;
import com.tangosol.util.extractor.UniversalExtractor;
import com.tangosol.util.filter.EqualsFilter;
import com.tangosol.util.filter.GreaterFilter;
import com.tangosol.util.processor.ExtractorProcessor;
import com.tangosol.util.processor.UpdaterProcessor;
import java.util.HexFormat;

/** Supplemental Java wire examples. See README.md for the command and live model. */
@SuppressWarnings({"rawtypes", "unchecked"})
public final class PathFixtures {
    private static final ConfigurablePofContext POF = new ConfigurablePofContext("coherence-pof-config.xml");

    private static void check(String name, Object control) {
        Binary bytes = ExternalizableHelper.toBinary(control, POF);
        Object copy = ExternalizableHelper.fromBinary(bytes, POF);
        if (copy.getClass() != control.getClass() || !ExternalizableHelper.toBinary(copy, POF).equals(bytes)) {
            throw new AssertionError(name);
        }
        System.out.println(name + " " + HexFormat.of().formatHex(bytes.toByteArray()));
    }

    public static void main(String[] args) {
        var nested = new SimplePofPath(new int[]{0, 1});
        var owner = new PofExtractor(String.class, 0);
        var balance = new PofExtractor(Long.class, 1);
        var keyId = new PofExtractor(Long.class, new SimplePofPath(1), PofExtractor.KEY);
        var key = new KeyExtractor();
        var keyTenant = new KeyExtractor(new UniversalExtractor("tenant"));

        check("pathZero", new SimplePofPath(0));
        check("pathNested", nested);
        check("zero", new PofExtractor(null, 0));
        check("nested", new PofExtractor(null, nested));
        check("owner", owner);
        check("short", new PofExtractor(Short.class, 1));
        check("integer", new PofExtractor(Integer.class, 1));
        check("long", balance);
        check("float", new PofExtractor(Float.class, 1));
        check("double", new PofExtractor(Double.class, 1));
        check("boolean", new PofExtractor(Boolean.class, 1));
        check("octet", new PofExtractor(Byte.class, 1));
        check("binary", new PofExtractor(Binary.class, 1));
        check("nestedLong", new PofExtractor(Long.class, nested));
        check("key", key);
        check("keyTenant", keyTenant);
        check("keyId", keyId);
        check("keyZero", new PofExtractor(null, new SimplePofPath(0), PofExtractor.KEY));
        check("keyNested", new PofExtractor(Integer.class, nested, PofExtractor.KEY));
        check("keyFilter", new EqualsFilter(key, 1L));
        check("idFilter", new EqualsFilter(keyId, 9007199254740993L));
        check("balanceFilter", new GreaterFilter(balance, 41L));
        check("extractKey", new ExtractorProcessor(key));
        check("extractOwner", new ExtractorProcessor(owner));
        check("projection", new ExtractorProcessor(new MultiExtractor(new ValueExtractor[]{keyId, owner, balance})));
        check("updaterZero", new PofUpdater(0));
        check("updaterNested", new PofUpdater(nested));
        check("updateBalance", new UpdaterProcessor(new PofUpdater(1), 43L));
        check("updateNested", new UpdaterProcessor(new PofUpdater(nested), 43L));
        check("updateZero", new UpdaterProcessor(new PofUpdater(1), 0));
        check("updateNull", new UpdaterProcessor(new PofUpdater(0), null));
    }
}
