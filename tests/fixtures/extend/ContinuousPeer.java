/*
 * Copyright (c) 2027 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package sample;

import com.tangosol.coherence.component.net.extend.RemoteNamedCache;
import com.tangosol.coherence.component.util.SafeNamedCache;
import com.tangosol.internal.net.ContinuousAggregationDefinition;
import com.tangosol.internal.net.ContinuousAggregationSupport;
import com.tangosol.net.CacheFactory;
import com.tangosol.net.Coherence;
import com.tangosol.net.DefaultConfigurableCacheFactory;
import com.tangosol.net.NamedCache;
import com.tangosol.util.aggregator.Count;
import com.tangosol.util.aggregator.LongSum;
import com.tangosol.util.extractor.IdentityExtractor;
import com.tangosol.util.filter.GreaterFilter;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.util.concurrent.TimeUnit;

/** Independent Java remote definitions and local storage readback on stock CE 26.10. */
public final class ContinuousPeer {
    public static void main(String[] args) throws Exception {
        var factory = new DefaultConfigurableCacheFactory("continuous-client.xml");
        try (Coherence server = Coherence.clusterMember()) {
            server.start().get(45, TimeUnit.SECONDS);
            NamedCache<String, Long> storage = CacheFactory.getCache("available");
            storage.put("wide", 9007199254740993L);
            storage.put("nullable", null);
            storage.put("negative", -1L);
            NamedCache<String, Long> remote = factory.ensureCache("available", null);
            if (!(remote instanceof SafeNamedCache safe) || !(safe.getNamedCache() instanceof RemoteNamedCache))
                throw new AssertionError("Expected remote Extend cache");
            var filter = new GreaterFilter<>(IdentityExtractor.INSTANCE(), 0L);
            var count = remote.addAggregator(filter, new Count<>());
            var sum = new ContinuousAggregationDefinition(filter, new LongSum<>(IdentityExtractor.INSTANCE()));
            var support = (ContinuousAggregationSupport) remote;
            if (!Integer.valueOf(1).equals(count.aggregate())) throw new AssertionError("Java registration");
            System.out.println("READY");
            var input = new BufferedReader(new InputStreamReader(System.in));
            if (!"sum".equals(input.readLine()) || !Integer.valueOf(2).equals(count.aggregate())
                || !Long.valueOf(9007199254741010L).equals(support.aggregateContinuousAggregation(sum))
                || !Long.valueOf(17).equals(storage.get("second"))) throw new AssertionError("shared Python definition");
            remote.put("wide", -1L);
            System.out.println("UPDATED");
            if (!"remove-count".equals(input.readLine()) || !Integer.valueOf(1).equals(count.aggregate()))
                throw new AssertionError("shared definition after release");
            remote.removeAggregator(count);
            System.out.println("REMOVED");
            if (!"verify".equals(input.readLine())) throw new AssertionError("missing final command");
            try {
                support.aggregateContinuousAggregation(sum);
                throw new AssertionError("Python removal missing");
            } catch (RuntimeException expected) {
                System.err.println("Removed sum rejected: " + expected.getClass().getName());
            }
            if (storage.size() != 4 || !storage.containsKey("nullable") || storage.get("nullable") != null
                || !Long.valueOf(-1).equals(remote.get("wide")) || !Long.valueOf(17).equals(storage.get("second")))
                throw new AssertionError("independent final storage");
            System.out.println("VERIFIED");
            factory.dispose();
        } finally {
            factory.dispose();
            CacheFactory.shutdown();
        }
    }
}
