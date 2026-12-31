/*
 * Copyright (c) 2026 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.tangosol.net.ConfigurableCacheFactory;
import com.tangosol.net.NamedCache;
import com.tangosol.net.PartitionedService;
import com.tangosol.net.cache.ConfigurableCacheMap;
import com.tangosol.net.partition.PartitionSet;
import com.tangosol.util.Base;
import com.tangosol.util.Binary;
import com.tangosol.util.ExternalizableHelper;
import com.tangosol.util.NullImplementation;
import com.tangosol.util.filter.AlwaysFilter;
import com.tangosol.util.filter.PartitionedFilter;

import grpc.client.interop.conversion.Account;
import grpc.client.interop.conversion.LiveMemberFixture;
import grpc.client.interop.recovery.RecoveryCommands;

import java.util.HexFormat;
import java.util.Objects;

/** Java application operations outside the measured codec intervals of the S2 server. */
public final class TypedMember {
    public static void main(String[] args) throws Exception {
        LiveMemberFixture.run(TypedMember::exchange);
    }

    private static String exchange(ConfigurableCacheFactory factory, String line) {
        if (line.startsWith("recovery ")) {
            return "INTEROP RECOVERY " + new RecoveryCommands(factory).execute(line);
        }
        if ("expiry-peer".equals(line)) {
            // Identify the member and implementation independently of the client handshake.
            try {
                var type = Class.forName("com.oracle.coherence.grpc.proxy.common.cache.NamedCacheProxyProtocol");
                var uuid = com.tangosol.net.CacheFactory.getCluster().getLocalMember().getUuid().toByteArray();
                try (var bytes = type.getResourceAsStream("NamedCacheProxyProtocol.class")) {
                    var digest = java.security.MessageDigest.getInstance("SHA-256").digest(bytes.readAllBytes());
                    return "INTEROP EXPIRY-PEER " + HexFormat.of().formatHex(uuid) + " "
                            + HexFormat.of().formatHex(digest);
                }
            } catch (Exception e) {
                throw new IllegalStateException(e);
            }
        }
        String[] args = line.split(" ");
        if (line.matches("(expiry|stored) (pof|java)-[a-f0-9]+ [a-z]+")) {
            NamedCache<Binary, Binary> cache = factory.ensureCache(args[1], NullImplementation.getClassLoader());
            var context = cache.getCacheService().getBackingMapManager().getContext();
            var map = (ConfigurableCacheMap) context.getBackingMapContext(args[1]).getBackingMap();
            var entry = map.getCacheEntry(context.getKeyToInternalConverter().convert(args[2]));
            if (entry == null) {
                throw new AssertionError("Missing backing entry " + args[2]);
            }
            if ("stored".equals(args[0])) {
                var actual = ExternalizableHelper.getUndecorated((Binary) entry.getValue());
                var serializer = cache.getCacheService().getSerializer();
                Object value = ExternalizableHelper.fromBinary(actual, serializer);
                if (value != null && !(value instanceof Integer)) {
                    throw new AssertionError("Unexpected stored type " + value.getClass());
                }
                if (!actual.equals(ExternalizableHelper.toBinary(value, serializer))) {
                    throw new AssertionError("Unexpected stored bytes " + actual);
                }
                return "INTEROP STORED " + Base.getSafeTimeMillis() + " " + entry.getExpiryMillis() + " "
                        + value + " " + HexFormat.of().formatHex(actual.toByteArray());
            }
            return "INTEROP EXPIRY " + Base.getSafeTimeMillis() + " " + entry.getExpiryMillis();
        }
        if (args[0].equals("route") && args[1].matches("(pof|java)-[a-f0-9]+")) {
            return route(factory.ensureCache(args[1], TypedMember.class.getClassLoader()), args);
        }
        if (args[0].equals("arrays") && args[1].matches("(pof|java)-[a-f0-9]+")) {
            NamedCache<String, Object> cache = factory.ensureCache(args[1], TypedMember.class.getClassLoader());
            cache.put("both", new Object[]{0, 1L, null});
            cache.put("one", new Object[]{1L});
            cache.put("int", new Object[]{1});
            cache.put("empty", new Object[0]);
            return "INTEROP ARRAYS " + cache.size();
        }
        if (args[0].equals("s4") && args[1].matches("(pof|java)-s4-[a-f0-9-]+")) {
            NamedCache<String, Object> cache = factory.ensureCache(args[1], TypedMember.class.getClassLoader());
            Object result = switch (args[2]) {
                case "put" -> cache.put("k", Integer.valueOf(args[3]));
                case "remove" -> cache.remove("k");
                case "get" -> cache.get("k");
                case "readAccount" -> {
                    Account value = (Account) cache.get("a");
                    yield value.getOwner() + " " + value.getBalance() + " " + value.getCurrency();
                }
                default -> throw new IllegalArgumentException(line);
            };
            return "INTEROP S4 " + result;
        }
        if (args.length != 5 || !args[1].startsWith("pof-")) {
            throw new IllegalArgumentException(line);
        }
        NamedCache<Object, Account> cache = factory.ensureCache(args[1], TypedMember.class.getClassLoader());
        Object key = switch (args[2]) {
            case "integer" -> Integer.valueOf(1);
            case "long"    -> Long.valueOf(1L);
            case "boolean" -> Boolean.TRUE;
            case "key"     -> PortableFixtures.key();
            default        -> throw new IllegalArgumentException(args[2]);
        };
        Binary encoded = ExternalizableHelper.toBinary(key, cache.getCacheService().getSerializer());
        if (args[0].equals("inspect")) {
            NamedCache<Binary, Binary> raw = factory.ensureCache(args[1], NullImplementation.getClassLoader());
            Binary stored = raw.get(encoded);
            return "INTEROP VALUE " + (stored == null ? "-"
                    : HexFormat.of().formatHex(ExternalizableHelper.getUndecorated(stored).toByteArray()));
        }
        if (!args[0].equals("exchange")) {
            throw new IllegalArgumentException(line);
        }
        Account expected = args[3].equals("-") ? null : account(args[3]);
        Account actual = args[4].equals("-") ? cache.get(key) : cache.put(key, account(args[4]));
        if (!Objects.equals(expected, actual)) {
            throw new AssertionError("Java " + line + " read " + actual + ", expected " + expected);
        }
        return "INTEROP KEY " + HexFormat.of().formatHex(encoded.toByteArray());
    }

    private static String route(NamedCache<Object, Integer> cache, String[] args) {
        var service = (PartitionedService) cache.getCacheService();
        var strategy = service.getKeyPartitioningStrategy();
        int count = service.getPartitionCount();
        Object key = switch (args[2]) {
            case "child" -> new AssociationFixtures.Child("anchor", 9007199254740993L);
            case "routed" -> new AssociationFixtures.Routed(17, 9007199254740993L);
            case "integer" -> Integer.valueOf(1);
            case "long" -> Long.valueOf(1);
            case "string" -> "anchor";
            default -> throw new IllegalArgumentException(args[2]);
        };
        int part = strategy.getKeyPartition(key);
        if (args[3].equals("plan")) {
            StringBuilder result = new StringBuilder("INTEROP PLAN " + part);
            for (int i = 0, n = 0; n < 3 && i < 100000; i++) {
                String candidate = "k" + i;
                if (strategy.getKeyPartition(candidate) == part) {
                    result.append(" ").append(candidate);
                    n++;
                }
            }
            for (int i = 0; i < 100000; i++) {
                String candidate = "other" + i;
                if (strategy.getKeyPartition(candidate) != part) {
                    return result + " " + candidate;
                }
            }
            throw new IllegalStateException("No other partition");
        }
        var binary = ExternalizableHelper.toBinary(key, service.getSerializer());
        int natural = binary.calculateNaturalPartition(count);
        if (args[3].equals("put")) {
            cache.put(key, 31);
        }
        if (args[3].equals("remove")) {
            cache.remove(key);
        }
        // Query each partition independently. A successful get alone would miss
        // incorrect placement if the same routing mistake were made on both sides.
        var expected = new PartitionedFilter<>(AlwaysFilter.INSTANCE(), new PartitionSet(count, part));
        var other = new PartitionedFilter<>(AlwaysFilter.INSTANCE(), new PartitionSet(count, natural));
        return "INTEROP ROUTE " + HexFormat.of().formatHex(binary.toByteArray()) + " " + part + " " + natural
                + " " + cache.get(key) + " " + cache.keySet(expected).contains(key) + " " + cache.keySet(other).contains(key);
    }

    private static Account account(String balance) {
        return new Account("Ada", Long.parseLong(balance), "EUR");
    }
}
