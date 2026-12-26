/*
 * Copyright (c) 2026, Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.tangosol.io.pof.ConfigurablePofContext;
import com.tangosol.util.ExternalizableHelper;
import com.tangosol.util.Filter;
import com.tangosol.util.ValueExtractor;
import com.tangosol.util.aggregator.Count;
import com.tangosol.util.comparator.*;
import com.tangosol.util.extractor.*;
import com.tangosol.util.filter.*;
import com.tangosol.util.processor.ExtractorProcessor;
import java.util.HexFormat;
import java.util.LinkedHashSet;
import java.util.List;

/** Generate and read the common client controls with this release's built-in registrations. */
@SuppressWarnings({"unchecked", "rawtypes"})
public final class ControlFixtures {
    private static final ConfigurablePofContext POF = new ConfigurablePofContext("coherence-pof-config.xml");

    private static void check(String id, Object value) {
        var binary = ExternalizableHelper.toBinary(value, POF);
        Object copy = ExternalizableHelper.fromBinary(binary, POF);
        if (copy.getClass() != value.getClass()) {
            throw new AssertionError(id);
        }
        System.out.println(id + " " + HexFormat.of().formatHex(binary.toByteArray()));
    }

    public static void main(String[] args) {
        var identity = IdentityExtractor.INSTANCE;
        var gt = new GreaterFilter(identity, 10);
        var lt = new LessFilter(identity, 20);
        check("gt", gt);
        check("lt", lt);
        check("all", new AllFilter(new Filter[]{gt, lt}));
        check("any", new AnyFilter(new Filter[]{gt, lt}));
        check("and", new AndFilter(gt, lt));
        check("or", new OrFilter(gt, lt));
        check("xor", new XorFilter(gt, lt));
        check("not", new NotFilter(gt));
        check("between", new BetweenFilter(identity, 10, 20, false, false));
        check("isnull", new IsNullFilter(identity));
        check("isnotnull", new IsNotNullFilter(identity));
        check("forKeys", new InKeySetFilter(gt, new LinkedHashSet<>(List.of("a", "b"))));
        check("forKeysEmpty", new InKeySetFilter(gt, new LinkedHashSet<>()));
        check("forIntKeys", new InKeySetFilter(AlwaysFilter.INSTANCE, new LinkedHashSet<>(List.of(0, 1, 22))));
        check("in", new InFilter(identity, new LinkedHashSet<>(List.of(1, 2))));
        check("equalsNull", new EqualsFilter(identity, null));
        check("equalsLong", new EqualsFilter(identity, 7L));
        check("equalsFalse", new EqualsFilter(identity, false));
        check("lessOrEqual", new LessEqualsFilter(identity, 20));
        check("greaterOrEqual", new GreaterEqualsFilter(identity, 10));
        check("notEqual", new NotEqualsFilter(identity, 10));
        check("mapNoPredicate", new MapEventFilter(0x14));
        check("never", NeverFilter.INSTANCE);
        check("present", PresentFilter.INSTANCE);
        check("universal", new UniversalExtractor("balance"));
        check("chain", new ChainedExtractor(new ValueExtractor[]{
                new UniversalExtractor("owner"), new UniversalExtractor("length()")}));
        check("count", new Count());
        check("safe", SafeComparator.INSTANCE);
        check("safeLast", new SafeComparator(null, false));
        check("safeExtract", new SafeComparator(new ExtractorComparator(new UniversalExtractor("balance"))));
        check("extract", new ExtractorProcessor(new UniversalExtractor("balance")));
        check("inverse", new InverseComparator(new ExtractorComparator(new UniversalExtractor("balance"))));
        check("extractorComparator", new ExtractorComparator(new UniversalExtractor("balance")));
        check("equalsZero", new EqualsFilter(identity, 0));
        check("identity-extractor", identity);
        check("always-filter", AlwaysFilter.INSTANCE);
        check("equals-filter", new EqualsFilter(identity, 7));
        check("universal-extractor", new UniversalExtractor("getName"));
        check("extractor-processor", new ExtractorProcessor(identity));
        check("default", new MapEventFilter(7, AlwaysFilter.INSTANCE));
        check("map-event-remove-always", new MapEventFilter(0x14, AlwaysFilter.INSTANCE));
        check("map-event-upsert-always", new MapEventFilter(0x29, AlwaysFilter.INSTANCE));
        check("map-event-remove-gt10", new MapEventFilter(0x14, gt));
        check("map-event-upsert-gt10", new MapEventFilter(0x29, gt));
    }
}
