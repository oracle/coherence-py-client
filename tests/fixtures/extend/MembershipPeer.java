/*
 * Copyright (c) 2027 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */

package sample;

import com.tangosol.net.CacheFactory;
import com.tangosol.net.DefaultCacheServer;
import com.tangosol.net.NamedCache;
import com.tangosol.net.PartitionedService;

import java.io.BufferedReader;
import java.io.InputStreamReader;

// Keep this peer usable on releases predating NamedCache.isReady and Topics.
public final class MembershipPeer {
    public static void main(String[] args) throws Exception {
        try {
            var factory = CacheFactory.getConfigurableCacheFactory();
            new DefaultCacheServer(factory).startServices();
            NamedCache<Object, Object> cache = factory.ensureCache("available", null);
            NamedCache<Object, Object> empty = factory.ensureCache("no-storage", null);
            if (!((PartitionedService) empty.getCacheService()).getOwnershipEnabledMembers().isEmpty()) {
                throw new AssertionError("unexpected storage owner");
            }
            cache.put("key", 43);
            cache.put("nullable", null);
            cache.put(Integer.valueOf(42), "integer");
            cache.put(Long.valueOf(42), "long");
            System.out.println("READY");
            String command = new BufferedReader(new InputStreamReader(System.in)).readLine();
            if ("verify".equals(command)) {
                var strategy = ((PartitionedService) cache.getCacheService()).getKeyPartitioningStrategy();
                System.err.println("STORAGE nullable=" + strategy.getKeyPartition("nullable")
                        + " absent-355=" + strategy.getKeyPartition("absent-355")
                        + " missing=" + strategy.getKeyPartition("missing")
                        + " presence=" + cache.containsKey("nullable") + "," + cache.containsKey("absent-355"));
                if (strategy.getKeyPartition("nullable") != strategy.getKeyPartition("absent-355")
                        || !cache.containsKey("nullable") || cache.get("nullable") != null
                        || cache.containsKey("absent-355")) {
                    throw new AssertionError("expected mapped null and absent key in one partition");
                }
            } else {
                throw new AssertionError("unexpected command");
            }
            if (!Integer.valueOf(43).equals(cache.get("key"))
                    || !"integer".equals(cache.get(Integer.valueOf(42)))
                    || !"long".equals(cache.get(Long.valueOf(42)))) {
                throw new AssertionError("changed storage or key width");
            }
            System.out.println("VERIFIED");
        } finally {
            CacheFactory.shutdown();
        }
    }
}
