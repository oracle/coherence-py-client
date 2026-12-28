/*
 * Copyright (c) 2026 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.tangosol.io.pof.PofContext;
import com.tangosol.net.Coherence;
import com.tangosol.net.DistributedCacheService;
import com.tangosol.net.Member;
import com.tangosol.net.NamedCache;
import com.tangosol.util.filter.AlwaysFilter;
import com.tangosol.util.filter.PartitionedFilter;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.concurrent.TimeUnit;

/** Separate two-owner cluster, using the pinned S2 mappings and launcher. */
public final class IndexMember {
    public static void main(String[] args) throws Exception {
        // The second JVM runs the gRPC proxy as well as owning partitions.
        System.setProperty("coherence.distributed.localstorage", "true");
        try (Coherence coherence = Coherence.clusterMember()) {
            coherence.start().get(45, TimeUnit.SECONDS);
            var session = coherence.getSession();
            var pof = (DistributedCacheService) session.getCache("pof-ready").getCacheService();
            var java = (DistributedCacheService) session.getCache("java-ready").getCacheService();
            if (!(pof.getSerializer() instanceof PofContext) || java.getSerializer() instanceof PofContext) {
                throw new AssertionError("Expected distinct POF and Java storage services");
            }
            var local = coherence.getCluster().getLocalMember();
            var input = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
            System.out.println("INTEROP READY");
            String line;
            while ((line = input.readLine()) != null && !line.equals("stop")) {
                if (line.equals("ownership")) {
                    System.out.println("INTEROP OWNERSHIP [" + local.getId() + "," + ownership(pof)
                            + "," + ownership(java) + "]");
                } else if (line.equals("keys pof") || line.equals("keys java")) {
                    System.out.println("INTEROP KEYS " + keys(line.equals("keys pof") ? pof : java, local));
                } else if (line.matches("local (pof|java)-[a-f0-9]+")) {
                    NamedCache<String, Object> cache = session.getCache(line.substring(6));
                    var service = (DistributedCacheService) cache.getCacheService();
                    var filter = new PartitionedFilter<>(AlwaysFilter.INSTANCE(), service.getOwnedPartitions(local));
                    System.out.println("INTEROP LOCAL " + String.join(" ", cache.keySet(filter)));
                } else {
                    throw new IllegalArgumentException(line);
                }
            }
        }
    }

    // Both members must see the same owners and transfer versions, even after the last query.
    private static String ownership(DistributedCacheService service) {
        if (!service.isLocalStorageEnabled() || service.getOwnershipEnabledMembers().size() != 2) {
            return "[]";
        }
        int[][] partitions = new int[service.getPartitionCount()][3];
        for (int i = 0; i < partitions.length; i++) {
            Member primary = service.getPartitionOwner(i);
            Member backup = service.getBackupOwner(i, 1);
            if (primary == null || backup == null) {
                return "[]";
            }
            partitions[i][0] = primary.getId();
            partitions[i][1] = backup.getId();
            partitions[i][2] = service.getOwnershipVersion(i);
        }
        return Arrays.deepToString(partitions);
    }

    private static String keys(DistributedCacheService service, Member local) {
        List<String> keys = new ArrayList<>();
        for (int i = 0; keys.size() < 5 && i < 1000; i++) {
            String key = "k" + i;
            if (local.equals(service.getKeyOwner(key))) {
                keys.add(key);
            }
        }
        return String.join(" ", keys);
    }
}
