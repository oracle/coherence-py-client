/*
 * Copyright (c) 2027 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */

package sample;

import com.tangosol.io.pof.PofReader;
import com.tangosol.io.pof.PofWriter;
import com.tangosol.io.pof.PortableObject;
import com.tangosol.net.CacheFactory;
import com.tangosol.net.DefaultCacheServer;
import com.tangosol.net.NamedCache;
import com.tangosol.net.PartitionedService;
import com.tangosol.net.cache.KeyAssociation;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.IOException;
import java.util.Objects;

public final class Peer {
    public static class Key implements PortableObject {
        String tenant;
        private long id;

        public Key() {}
        Key(String tenant, long id) { this.tenant = tenant; this.id = id; }

        public void readExternal(PofReader in) throws IOException {
            tenant = in.readString(0);
            id = in.readLong(1);
        }

        public void writeExternal(PofWriter out) throws IOException {
            out.writeString(0, tenant);
            out.writeLong(1, id);
        }

        public int hashCode() { return Objects.hash(tenant, id); }
        public boolean equals(Object obj) {
            return obj instanceof Key other && id == other.id && Objects.equals(tenant, other.tenant);
        }
    }

    public static final class Associated extends Key implements KeyAssociation<String> {
        public Associated() {}
        Associated(String tenant, long id) { super(tenant, id); }
        public String getAssociatedKey() { return tenant; }
    }

    // Put one 4 KiB entry in each partition so even the first, randomly
    // selected partition gives the proxy a nonzero size estimate.
    private static void seedPages() {
        NamedCache<Integer, String> pages = CacheFactory.getCache("pages");
        var service = (PartitionedService) pages.getCacheService();
        var strategy = service.getKeyPartitioningStrategy();
        var partitions = new java.util.HashSet<Integer>();
        var rows = new java.util.HashMap<Integer, String>();
        for (int key = 100; key < 50000 && partitions.size() < 257; key++) {
            if (partitions.add(strategy.getKeyPartition(key))) {
                rows.put(key, key + "-" + "x".repeat(4096));
            }
        }
        if (partitions.size() != 257) {
            throw new AssertionError("Incomplete page fixture");
        }
        pages.putAll(rows);

        // A second query must cross the same threshold with keys alone.
        NamedCache<String, Integer> large = CacheFactory.getCache("large-keys");
        var byPartition = new java.util.HashMap<Integer, String>();
        for (int i = 0; i < 50000 && byPartition.size() < 257; i++) {
            String key = i + "-" + "k".repeat(4096);
            byPartition.putIfAbsent(strategy.getKeyPartition(key), key);
        }
        if (byPartition.size() != 257) {
            throw new AssertionError("Incomplete large key fixture");
        }
        var keys = new java.util.HashMap<String, Integer>();
        byPartition.forEach((partition, key) -> keys.put(key, partition));
        large.putAll(keys);
    }

    private static void verifyOperations(String name) {
        NamedCache<String, Object> data = CacheFactory.getCache(name);
        if (data.size() != 5 || !data.containsKey("nullable") || data.get("nullable") != null
                || data.containsKey("missing") || !Long.valueOf(9007199254740993L).equals(data.get("wide"))
                || !Integer.valueOf(42).equals(data.get("changed"))
                || !Integer.valueOf(7).equals(data.get("a")) || !Integer.valueOf(7).equals(data.get("b"))) {
            throw new AssertionError("Unexpected stored operations for " + name + ": " + data.entrySet());
        }
    }

    public static void main(String[] args) throws Exception {
        try {
            new DefaultCacheServer(CacheFactory.getConfigurableCacheFactory()).startServices();
            NamedCache<Object, Object> cache = CacheFactory.getCache("parcels");
            var key = new Key("shipment", 9000000001L);
            var parcel = new Parcel();
            parcel.name = "original";
            parcel.number = 9000000001L;
            parcel.department = "engineering";
            parcel.tracking = "AB-42";
            parcel.weight = 12;
            parcel.insured = true;
            parcel.destination = new Destination("Zürich");
            cache.put(key, parcel);
            cache.put("nullable", null);
            cache.put("zero", 0);
            if (Boolean.getBoolean("proof.grpc")) {
                // Keep the standalone native proof runnable with only coherence.jar.
                Class<?> controller = Class.forName("com.oracle.coherence.grpc.proxy.common.GrpcServerController");
                Object server = controller.getField("INSTANCE").get(null);
                controller.getMethod("start").invoke(server);
                if (!Integer.getInteger("coherence.grpc.server.port").equals(controller.getMethod("getPort").invoke(server))) {
                    throw new AssertionError("Wrong gRPC proxy port");
                }
            }
            if (Boolean.getBoolean("proof.mixed")) {
                ConsumerPeer.exchange(cache, key, parcel);
                return;
            }
            seedPages();
            TopicPeer.seed();
            NamedCache<Associated, Long> related = CacheFactory.getCache("associated");
            related.put(new Associated("north", 100L), 71L);
            System.out.println("READY");
            var commands = new BufferedReader(new InputStreamReader(System.in));
            QueuePeer.exchange(commands);
            String expected = commands.readLine();
            if (!"updated".equals(expected)) {
                throw new AssertionError("No verification request");
            }
            var result = (Parcel) cache.get(key);
            if (!expected.equals(result.name) || result.weight != 29
                    || result.number != parcel.number || !result.insured
                    || !"engineering".equals(result.department) || !"AB-42".equals(result.tracking)
                    || !parcel.destination.equals(result.destination) || cache.size() != 4
                    || cache.containsKey("nullable") || !Integer.valueOf(0).equals(cache.get("zero"))
                    || !cache.containsKey("python-null") || cache.get("python-null") != null
                    || !"survived".equals(cache.get("written"))) {
                throw new AssertionError("Independent storage readback failed");
            }
            if (related.size() != 2 || !Long.valueOf(73).equals(related.get(new Associated("north", 100L)))
                    || !Long.valueOf(79).equals(related.get(new Associated("north", 200L)))) {
                throw new AssertionError("Unexpected associated storage keys");
            }
            NamedCache<Integer, String> pages = CacheFactory.getCache("pages");
            String marker = "changed-" + "x".repeat(4096);
            long changes = pages.values().stream().filter(marker::equals).count();
            if (pages.size() != 257 || changes == 0 || changes >= pages.size()) {
                throw new AssertionError("Expected a partially applied invocation");
            }
            NamedCache<Object, Object> bundles = CacheFactory.getCache("bundles");
            var left = new Associated("same", 100L);
            var right = new Associated("same", 200L);
            if (bundles.size() != 4 || !Long.valueOf(9007199254740993L).equals(bundles.get(left))
                    || !bundles.containsKey(right) || bundles.get(right) != null
                    || !bundles.containsKey("copy") || bundles.get("copy") != null
                    || !"last".equals(bundles.get("order"))) {
                throw new AssertionError("Unexpected bundled state: " + bundles.entrySet());
            }
            NamedCache<String, String> held = CacheFactory.getCache("held-bundle");
            if (!"later".equals(held.get("one")) || !"applied".equals(held.get("two"))
                    || !"untouched".equals(held.get("other"))) {
                throw new AssertionError("Unexpected state after lost reply: " + held.entrySet());
            }
            NamedCache<String, Integer> recovered = CacheFactory.getCache("held-view");
            if (recovered.size() != 1 || !Integer.valueOf(78).equals(recovered.get("key"))) {
                throw new AssertionError("Guarded write was replayed or read-only transition lost");
            }
            NamedCache<String, Integer> guarded = CacheFactory.getCache("guarded");
            NamedCache<String, Key> records = CacheFactory.getCache("guarded-records");
            if (guarded.size() != 4 || !Integer.valueOf(42).equals(guarded.get("west-1"))
                    || !Integer.valueOf(-2).equals(guarded.get("excluded"))
                    || !Integer.valueOf(77).equals(guarded.get("other"))
                    || !guarded.containsKey("nullable") || guarded.get("nullable") != null
                    || records.size() != 1 || !new Key("east", 42).equals(records.get("item"))) {
                throw new AssertionError("Unexpected guarded writes: " + guarded.entrySet() + records.entrySet());
            }
            verifyOperations("operations");
            if (Boolean.getBoolean("proof.grpc")) {
                verifyOperations("grpc-operations");
            }
            TopicPeer.verify();
            System.out.println("VERIFIED");
        } finally {
            CacheFactory.shutdown();
        }
    }
}
