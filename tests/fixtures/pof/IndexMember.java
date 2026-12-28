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
import com.tangosol.net.partition.PartitionEvent;
import com.tangosol.util.extractor.UniversalExtractor;
import com.tangosol.util.filter.AlwaysFilter;
import com.tangosol.util.filter.PartitionedFilter;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HexFormat;
import java.util.List;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.util.concurrent.TimeUnit;

/** Separate two-owner cluster, using the pinned S2 mappings and launcher. */
public final class IndexMember {
    // Delay service registration on the incoming member until the client starts reading.
    public static final class Joining {
        public static void main(String[] args) throws Exception {
            run(true);
        }
    }

    public static void main(String[] args) throws Exception {
        run(false);
    }

    private static void run(boolean joining) throws Exception {
        System.setProperty("coherence.distributed.localstorage", "true");
        try (Coherence coherence = Coherence.clusterMember()) {
            coherence.start().get(45, TimeUnit.SECONDS);
            var input = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
            if (joining) {
                System.out.println("INTEROP READY");
                if (!"join".equals(input.readLine())) {
                    return;
                }
                System.out.println("INTEROP JOIN");
            }
            var session = coherence.getSession();
            var pof = (DistributedCacheService) session.getCache("pof-ready").getCacheService();
            var java = (DistributedCacheService) session.getCache("java-ready").getCacheService();
            if (!(pof.getSerializer() instanceof PofContext) || java.getSerializer() instanceof PofContext) {
                throw new AssertionError("Expected distinct POF and Java storage services");
            }
            var local = coherence.getCluster().getLocalMember();
            var pofCommits = watch(pof);
            var javaCommits = watch(java);
            if (!joining) {
                System.out.println("INTEROP READY");
            }
            String line;
            while ((line = input.readLine()) != null && !line.equals("stop")) {
                if (line.equals("ownership")) {
                    System.out.println("INTEROP OWNERSHIP [" + local.getId() + "," + ownership(pof)
                            + "," + ownership(java) + "]");
                } else if (line.equals("single")) {
                    System.out.println("INTEROP SINGLE " + (single(pof, local) && single(java, local)));
                } else if (line.equals("commits")) {
                    System.out.println("INTEROP COMMITS {\"pof\":" + pofCommits + ",\"java\":" + javaCommits + "}");
                } else if (line.equals("core")) {
                    reportCore();
                } else if (line.matches("index (pof|java)-[a-f0-9]+")) {
                    String name = line.substring(6);
                    System.out.println("INTEROP INDEX " + index(name.startsWith("pof-") ? pof : java, name, local));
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

    private static boolean single(DistributedCacheService service, Member local) {
        return service.getOwnershipEnabledMembers().size() == 1 && service.getOwnedPartitions(local).cardinality() == 257;
    }

    private static ConcurrentLinkedQueue<Long> watch(DistributedCacheService service) {
        var times = new ConcurrentLinkedQueue<Long>();
        service.addPartitionListener(event -> {
            if (event.getId() == PartitionEvent.PARTITION_TRANSMIT_COMMIT) {
                Instant now = Instant.now();
                times.add(now.getEpochSecond() * 1_000_000 + now.getNano() / 1_000);
            }
        });
        return times;
    }

    private static String index(DistributedCacheService service, String name, Member local) {
        var context = service.getBackingMapManager().getContext().getBackingMapContext(name);
        var extractor = new UniversalExtractor<>("balance");
        // getIndexMap(int) can create an empty map, contaminating the #244 observation.
        var scoped = context.getIndexMap(service.getOwnedPartitions(local)).get(extractor);
        if (scoped == null || scoped.isPartial()) {
            return "building";
        }
        var all = context.getIndexMap().get(extractor);
        if (all == null || !scoped.isOrdered() || !all.isOrdered()) {
            throw new AssertionError("Missing or unordered balance index on " + name);
        }
        return all.isPartial() ? "partial" : "complete";
    }

    private static void reportCore() throws Exception {
        Class<?> type = Class.forName("com.tangosol.coherence.component.util.daemon.queueProcessor."
                + "service.grid.partitionedService.PartitionedCache$TransferControl", false,
                IndexMember.class.getClassLoader());
        try (var stream = type.getResourceAsStream("PartitionedCache$TransferControl.class")) {
            byte[] digest = MessageDigest.getInstance("SHA-256").digest(stream.readAllBytes());
            System.out.println("INTEROP CORE " + HexFormat.of().formatHex(digest) + " "
                    + type.getProtectionDomain().getCodeSource().getLocation().toURI().getPath());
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
