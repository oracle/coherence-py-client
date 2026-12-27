/*
 * Copyright (c) 2026 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.tangosol.io.pof.ConfigurablePofContext;
import com.tangosol.util.ExternalizableHelper;
import com.tangosol.util.aggregator.*;
import com.tangosol.util.extractor.*;
import com.tangosol.util.filter.*;
import java.util.HexFormat;

/** Generate the control frames and verify the decoded types with this CE release. */
@SuppressWarnings({"unchecked", "rawtypes"})
public final class AggregationFixtures {
    private static final ConfigurablePofContext POF = new ConfigurablePofContext("coherence-pof-config.xml");

    private static void check(String id, Object value) {
        var binary = ExternalizableHelper.toBinary(value, POF);
        Object copy = ExternalizableHelper.fromBinary(binary, POF);
        if (copy.getClass() != value.getClass()
                || ((value instanceof Number || value instanceof Object[]) && !java.util.Objects.deepEquals(copy, value))) {
            throw new AssertionError(id);
        }
        System.out.println(id + " " + HexFormat.of().formatHex(binary.toByteArray()));
    }

    public static void main(String[] args) {
        var identity = IdentityExtractor.INSTANCE;
        var count = new Count();
        check("min", new ComparableMin(identity));
        check("max", new ComparableMax(identity));
        check("sum", new BigDecimalSum(identity));
        check("average", new BigDecimalAverage(identity));
        check("distinct", new DistinctValues(identity));
        check("top", new TopNAggregator(identity, null, 2));
        check("group", GroupAggregator.createInstance(identity, count));
        check("having", GroupAggregator.createInstance(identity, count, new GreaterFilter(identity, 1)));
        var priority = new PriorityAggregator(count);
        check("priority", priority);
        priority.setSchedulingPriority(1);
        priority.setExecutionTimeoutMillis(-1);
        priority.setRequestTimeoutMillis(2000);
        check("schedule", priority);
        check("reduce", new ReducerAggregator(identity));
        check("composite", new CompositeAggregator(new com.tangosol.util.InvocableMap.EntryAggregator[]{
                count, new BigDecimalSum(identity)}));
        priority.setExecutionTimeoutMillis(1);
        priority.setRequestTimeoutMillis(22);
        check("compact", priority);
        check("largeTop", new TopNAggregator(identity, null, 23));
        var balance = new UniversalExtractor("balance");
        var byBalance = new com.tangosol.util.comparator.ExtractorComparator(balance);
        check("rank", new TopNAggregator(identity, new com.tangosol.util.comparator.InverseComparator(byBalance), 1));
        check("topResult", new Object[]{1L, 0L});
        check("sumResult", new java.math.BigDecimal("12.50"));
        check("averageResult", new java.math.BigDecimal("1.66666667"));
        check("largeResult", new java.math.BigDecimal("-123456789012345678901234567890.1234"));
        // Verify the server's Long conversion independently of the Python reader.
        long large = 1L << 60;
        if (BigDecimalSum.ensureBigDecimal(large + 1).longValueExact() != large) {
            throw new AssertionError("Recheck the large Long aggregation expectation");
        }
        check("record", new QueryRecorder(QueryRecorder.RecordType.EXPLAIN));
        check("emptyDistinct", com.tangosol.util.NullImplementation.getSet());
        check("emptyReduce", com.tangosol.util.NullImplementation.getMap());
    }
}
